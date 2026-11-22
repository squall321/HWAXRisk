# Claude 입구 — MCP 쓰기 도구의 본체. REST 라우트 함수를 같은 신원으로 감싸 멱등하게 하고, 과제가 어디까지 왔고 무엇이 막혔고 다음에 무엇을 부르나를 한 번에 답한다(PLAN M1 'Claude 입구' · D-23)
"""입구는 둘(웹 화면·Claude)이고 원장은 하나다.

여기 함수는 전부 첫 인자로 /mcp 에 도달한 자격의 `Identity` 를 받아 REST 와 같은 라우트 함수에 그대로 넘긴다 —
소유권·역할 검사는 라우트의 것을 지난다(남의 과제는 E404). 쓰기는 그 신원이 게이트웨이 위임으로 확인됐을 때만 한다
(`require_delegate` — 위임 헤더 없이 접힌 단언·게이트웨이 서비스 세션의 Bearer·신원 없음은 까닭을 말하며 거절한다).
도구가 따로 하는 일은 셋뿐이다.

- 멱등 — 게이트웨이는 같은 호출을 한 번 더 보낼 수 있고(사람별 길의 1회 재시도) Claude 도 되묻는다. 같은 과제 코드·같은
  소스·같은 쌍·같은 대상·같은 Tier 의 살아 있는 잡이면 기존 것을 돌려준다(`created: false`).
- 막힘 안내 — 러너 자격이 없으면 웹의 어디에서 무엇을 누르라는 `fix` 를 붙인다. 비밀(PAT)은 도구 인자로 받지 않는다.
- 길잡이 — `next_step` 이 소스→캡처→리비전→same-as→비교→대상→명단→잡→결과를 걸어 where·blocked·next·facts 를 준다.
"""
from __future__ import annotations

import threading
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, ValidationError

from app import brief, config, identity, planner, provenance, review_cells, review_ops, review_runner, routes, runner
from app import roster as roster_module
from app import units as units_module
from app import state as state_module
from app.adapters import registry as adapters_registry
from app.common import canonical_json, now_epoch
from app.errors import AppError

# 웹 설정 화면의 버튼 이름 — 사람이 화면에서 찾는 글자다(frontend SettingsPage). 앱 서버는 포털 require_csrf 를 넘지 못해
# 사람 대신 PAT 를 발급할 수 없다(context-notes D33) — 그래서 고칠 곳은 늘 이 버튼이다.
SETTINGS_BUTTON = "포털에서 발급해 등록"
LIVE_JOB_STATES = ("queued", "running", "paused")
RUNNING_JOB_STATES = ("queued", "running", "cancelling")
# 캡처가 이 키 없이는 그 소스를 읽지 않는다(mcad.capture 422 · dyna.capture dyna_ref_incomplete). 소스를 지우는 REST 가
# 없으므로 행을 만들기 전에 거절한다. dyna_result 는 캡처 본문의 report_ids 가 ref 를 덮으므로 여기서 요구하지 않는다.
REF_REQUIRED = {"mcad": ("stepforge_project_id",), "dyna": ("session_id", "file_id")}
# 이 프로세스에서 MCP 로 캡처 중인 과제 — 게이트웨이 600초 한도에 끊긴 뒤 같은 캡처를 또 부르면 소스 앱을 두 번 읽고
# UNIQUE(project_id, ir_hash) 경합이 난다. DB 의 running 행은 웹 캡처일 수도, 예외로 끊긴 잔재일 수도 있어 막는 근거로 쓰지 않는다.
_capturing: set[str] = set()
_capturing_lock = threading.Lock()


# ---------------------------------------------------------------- 공통
def web_paths(*, project_id: str | None = None, target_key: str | None = None) -> dict:
    """웹 화면 경로(HashRouter). 앞머리는 이 앱이 떠 있는 프록시 경로(ROOT_PATH)에서 유도한다 — 박지 않는다."""
    root = str(getattr(config.settings, "root_path", "") or "").rstrip("/")
    out = {"settings": f"{root}/#/settings"}
    if project_id:
        out["project"] = f"{root}/#/projects/{quote(str(project_id), safe='')}"
    if target_key:
        out["target"] = f"{root}/#/targets/{quote(str(target_key), safe='')}"
    return out


def fix_register_pat() -> str:
    """러너·명단·dyna 캡처 자격이 없을 때의 고칠 곳 — 자동 등록(Claude 에서 다시 부르기 · 웹 리스크 앱 열기)이 먼저, 안 되면 웹 설정
    화면의 버튼 하나(리스크 앱 사람 자격 R1). 웹 자동 등록은 화면 세션 B35 가 냈다 — 그 길도 말한다(종전에는 화면에 없어 말하지 않았다,
    R2-8)."""
    return ("포털 PAT 는 Claude 에서 hwax_risk 도구를 다시 부르거나 웹 리스크 앱을 열면 저절로 등록된다(자동 등록이 켜져 있을 때 —"
            " Claude 길은 게이트웨이가 그 사람의 PAT 를 좁혀 받아 넘기고, 앱은 그 브라우저의 포털 세션으로 받는다). 안 되면 웹 리스크 앱"
            f" 설정 화면({web_paths()['settings']})에서 '{SETTINGS_BUTTON}' 을 누른다 — 그 브라우저의 포털 세션으로 읽기 전용 PAT 를"
            " 발급해 이 앱에 등록한다. PAT 는 도구 인자로 받지 않는다(게이트웨이·대화 기록에 남는다).")


def _delegated(ident: identity.Identity) -> bool:
    return ident.source == "sso" and ident.delegated and bool(ident.email) and not ident.anonymous


def acting_as(ident: identity.Identity) -> dict:
    """이 호출이 누구로 해석됐나 — 웹 목록은 소유자 것만 보여 주므로, 쓴 것이 누구의 웹 화면에 뜨는지가 이것이다.

    `delegated` 가 참일 때만 쓰기 도구가 쓴다(`require_delegate`).
    """
    out = {"email": ident.email, "source": ident.source, "delegated": _delegated(ident)}
    if ident.source == "sso":
        out["note"] = ("게이트웨이 위임으로 확인된 신원이다 — 쓰기 도구는 이 사람으로 쓰고 이 사람의 웹 목록에 뜬다." if out["delegated"]
                       else "위임 헤더 없이 발급된 단언이라 이 이메일이 지금 부르는 사람인지 확인할 수 없다 — 읽기는 이 이메일의 시야로"
                       " 돌고 쓰기 도구는 거절한다(blocked 의 delegation_required).")
    return out


def _delegation_refusal(ident: identity.Identity) -> tuple[str, dict]:
    """쓰기를 거절하는 까닭(문구)과 기계 판독 칸 — 무엇이 없어서인지를 가르고, 고칠 곳(`fix`)도 그 원인을 따른다(RV-6).

    관리자·서비스 계정으로 떨어지지 않는다. Bearer 는 앱 MCP 를 개인 PAT 로 직접 등록한 사람과 사람별 위임 없이 부른 게이트웨이
    서비스 세션이 같은 모양이라 둘을 함께 말하되, 사람이 스스로 고칠 수 있는 직접 등록을 먼저 말한다.
    """
    root = str(getattr(config.settings, "root_path", "") or "").rstrip("/")
    web = f"그 전에는 웹 리스크 앱({root}/)에서 같은 일을 한다."
    if ident.anonymous or not ident.email:
        why = ("이 호출에는 확인된 신원이 없다 — 게이트웨이가 사람별 위임 단언(X-Heax-Sso-Assertion)을 싣지 않았거나(사람별 위임 없이"
               " 부른 서비스 세션 · 이 앱의 per_user_sso 가 설정되지 않은 박스) 단언의 서명·만료가 맞지 않는다.")
        fix = ("운영자가 게이트웨이의 사람별 위임(per_user_sso.hwax_risk, token_header=X-Heax-Sso-Assertion)과 이 앱의 게이트웨이"
               f" 시크릿이 맞는지 본다. {web}")
    elif ident.source == "sso":
        why = (f"이 호출의 단언({ident.email})은 게이트웨이가 위임 헤더(X-Hwax-Delegate-Email) 없이 받아 온 것이다 — 그 헤더를 보내지"
               " 않는 옛 게이트웨이면 HEAXHub Caddy 가 이메일을 게이트웨이 서비스 토큰의 주인(heax 첫 관리자)으로 덮어, 누가 부르든"
               " 같은 계정이 된다.")
        fix = f"운영자가 게이트웨이를 사람별 위임에 X-Hwax-Delegate-Email 을 싣는 판으로 올린다. {web}"
    else:
        why = (f"이 호출은 Bearer 토큰({ident.email})으로 왔다 — 앱 MCP 를 개인 PAT 로 직접 등록했거나(claude mcp add …"
               " /apps/hwax_risk/mcp --header 'Authorization: Bearer …') 사람별 위임 없이 부른 게이트웨이 서비스 세션(게이트웨이 heax"
               " 토큰 = heax 첫 관리자 PAT)이다. 둘 다 같은 모양이라 누가 부르는지 가를 수 없다.")
        fix = ("직접 등록이면 쓰기·결과 제출은 게이트웨이(hwax) MCP 로 부른다 — 직접 등록은 읽기 전용이다(운영자가 게이트웨이를"
               " 올려도 직접 등록한 길은 계속 거절된다). 게이트웨이를 거쳤는데 이렇다면 운영자가 게이트웨이의 사람별 위임"
               f"(per_user_sso.hwax_risk)이 이 앱에 걸렸는지 본다. {web}")
    detail = {"identity": {"email": ident.email, "source": ident.source, "delegated": bool(ident.delegated)}, "fix": fix}
    return why + " 쓰기 도구는 게이트웨이 위임으로 확인된 신원으로만 쓴다(그 계정으로 대신 쓰지 않는다).", detail


def require_delegate(ident: identity.Identity) -> str:
    """쓰기 도구의 문 — 게이트웨이 위임(X-Hwax-Delegate-Email 로 발급된 단언)으로 확인된 사람의 이메일. 아니면 `delegation_required`.

    읽기는 지금 규칙대로 도달한 신원의 시야로 돈다. 쓰기만 막는 까닭은 접힌 신원으로 쓴 것이 남의 웹 목록에 오르고, 남의 잡을
    되돌릴 수 없게 취소하며, 남의 PAT 로 잡을 돌리기 때문이다(SEC-1·SEC-2).
    """
    if _delegated(ident):
        return str(ident.email)
    why, detail = _delegation_refusal(ident)
    raise AppError("delegation_required", why, 403, detail=detail)


def _delegation_block(ident: identity.Identity) -> dict | None:
    """길잡이의 막힘 — 쓰기가 거절될 신원이면 그 까닭과 고칠 곳(위임 확인된 신원이면 None)."""
    if _delegated(ident):
        return None
    why, detail = _delegation_refusal(ident)
    return _blocked("delegation_required", why, detail["fix"], identity=detail["identity"])


def _body(model: type[BaseModel], **fields: Any) -> Any:
    """REST 본문 모델을 그대로 쓴다 — 검증 실패는 예외 추적이 아니라 REST 와 같은 422 E100 으로 답한다."""
    try:
        return model(**fields)
    except ValidationError as exc:
        reasons = "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors())
        raise AppError("E100", f"인자가 계약에 맞지 않습니다 — {reasons}.", 422) from exc


def _step(tool: str, args: dict, why: str, *, write: bool = True) -> dict:
    return {"tool": tool, "args": args, "write": write, "why": why}


def _blocked(code: str, message: str, fix: str | None = None, **extra: Any) -> dict:
    out: dict[str, Any] = {"code": code, "message": message, **extra}
    if fix:
        out["fix"] = fix
    return out


# ---------------------------------------------------------------- 쓰기 — REST 라우트를 같은 신원으로 감싼다
def create_project(ident: identity.Identity, *, code: str, name: str, classification: str,
                   stage: str | None = None, predecessor_project_id: str | None = None,
                   product_code: str | None = None, adh_scope: dict | None = None) -> dict:
    """`POST /api/projects`. 같은 소유자의 같은 code 는 `UNIQUE(owner_sub, code)` 라 기존 과제를 돌려준다."""
    owner = require_delegate(ident)
    body = _body(routes.ProjectBody, code=code, name=name, classification=classification, stage=stage,
                 predecessor_project_id=predecessor_project_id, product_code=product_code, adh_scope=adh_scope)
    created = True
    try:
        row = routes.create_project(body, ident=ident)
    except AppError as exc:
        found = routes.get_store().query_one(
            "SELECT id FROM rr_projects WHERE owner_sub = ? AND code = ?", (owner, code)) if exc.code == "E409" else None
        if found is None:
            raise
        row, created = routes._project_row(found["id"], owner), False
    out = {**row, "created": created, "acting_as": acting_as(ident), "web": web_paths(project_id=row["id"])}
    if not created:
        differs = [key for key, want in (("name", name), ("stage", stage)) if want is not None and row.get(key) != want]
        if differs:
            out["differs"] = differs       # 같은 code 의 다른 과제를 만들려던 것일 수 있다 — 바꾸지 않고 알린다
    return out


def add_source(ident: identity.Identity, *, project_id: str, kind: str, ref: dict, app_key: str | None = None,
               bridge_declared: bool = False) -> dict:
    """`POST /api/projects/{id}/sources`. 같은 소스는 같은 행이고, 같은 kind 의 다른 소스는 거절한다.

    캡처는 kind 마다 첫 행만 쓰고(`capture_all`, `ORDER BY kind, id` — id 는 uuid) 소스를 지우는 REST 가 없다. 둘째 행이
    생기면 어느 쪽이 캡처될지 uuid 순서가 정하고 되돌릴 길이 없다.
    """
    require_delegate(ident)
    # 그 과제의 편집자 이상이 붙인다 — 웹 라우트와 같은 문(MB-14). 남은 없는 과제와 같은 404, 보기는 403 이다.
    routes._project_row(project_id, routes._project_writer(project_id, ident))
    if kind not in routes.SOURCE_KINDS:
        raise AppError("E100", f"kind 는 {list(routes.SOURCE_KINDS)} 중 하나여야 합니다 — {kind!r}.", 422)
    if kind == "ecad":
        # 같은 kind 검사(source_kind_taken)보다 먼저다 — 고칠 곳은 다른 소스 행이 아니라 보드 찾기 · 붙이기 길이다.
        raise routes.ecad_board_route_error(project_id)
    ref = dict(ref or {})
    missing = [key for key in REF_REQUIRED.get(kind, ()) if not ref.get(key)]
    if missing:
        raise AppError("E100", f"{kind} ref 에 {'·'.join(missing)} 가 없습니다 — 캡처가 이 소스를 읽지 못합니다."
                       " 소스는 지울 수 없어 잘못 붙이면 이 과제의 그 종류 캡처가 막힙니다.", 422)
    if app_key is None:
        # 웹이 고르는 값과 같게 — 게이트웨이 실측(`/meta/adapters`)이 먼저고, 못 읽으면 어댑터 기본값이다.
        kind_root = kind.split("_")[0]
        found = next((a for a in adapters_registry.discover_adapters(token=ident.token) if a["kind"] == kind_root), None)
        app_key = (found or {}).get("app_key") or adapters_registry.default_app_key(kind)
    same_kind = [s for s in routes._project_sources(project_id) if s["kind"] == kind]
    wanted = canonical_json(ref)

    def matches(source: dict) -> bool:
        return source["app_key"] == app_key and canonical_json(source["ref"]) == wanted

    existed = next((s for s in same_kind if matches(s)), None)
    if same_kind and existed is None:
        raise AppError("source_kind_taken",
                       f"이 과제에는 이미 {kind} 소스가 있습니다 — 캡처는 종류마다 하나만 읽고 소스는 지울 수 없습니다. 새 리비전이"
                       " 소스 앱의 다른 프로젝트에 있으면 risk_create_project(predecessor_project_id=이 과제) 로 새 과제를 만들어"
                       " 거기에 붙입니다.", 409, detail={"existing": same_kind})
    out = routes.add_source(project_id, _body(routes.SourceBody, kind=kind, app_key=app_key, ref=ref,
                                              bridge_declared=bridge_declared), ident=ident)
    row = next(s for s in routes._project_sources(project_id) if s["kind"] == kind and matches(s))
    return {**out, "source": row, "created": existed is None}


def find_ecad_boards(ident: identity.Identity, *, query: str) -> dict:
    """`GET /api/ecad/boards` — ODB 허브 find_job 후보(최대 10, truncated). 고르는 것은 사람이다.

    읽기지만 쓰기와 같은 문을 지난다 — 찾는 까닭이 붙이기(쓰기)다. 게이트웨이 자격은 캡처와 같다 — 그 사람의 등록된 포털 PAT
    하나이고, 없거나 곧 끝나면 게이트웨이를 부르지 않고 409 ecad_pat_absent 다. 박스의 읽기 PAT(HWAXRISK_PORTAL_PAT)로 내려가지
    않는다 — 내려가면 게이트웨이의 plat:odbhub 문을 그 사람이 아니라 서비스 계정으로 지난다(사용자 결정 10-31, context-notes EC-27).
    """
    owner = require_delegate(ident)
    out = routes.ecad_board_candidates(query, owner_sub=owner)
    return {**out, "note": "후보를 사용자에게 보이고 사용자가 고른 job_id 로 risk_set_ecad_board 를 부른다 — 같은 모델의 다른 판이"
                           " 함께 나올 수 있어 모델 이름만으로 고르지 않는다."}


def set_ecad_board(ident: identity.Identity, *, project_id: str, odb_job_id: str | None) -> dict:
    """`PUT · DELETE /api/projects/{id}/ecad-board` — job_id 를 주면 find_job 으로 확인한 뒤 붙이고(바꾸고), null 이면 뗀다."""
    require_delegate(ident)
    if odb_job_id is None:
        out = routes.delete_ecad_board(project_id, ident=ident)
    else:
        out = routes.put_ecad_board(project_id, _body(routes.EcadBoardBody, odb_job_id=odb_job_id), ident=ident)
    return {**out, "web": web_paths(project_id=project_id)}


def set_project_subject(ident: identity.Identity, *, project_id: str, sp_task: str | None,
                        round: str | None = None) -> dict:  # noqa: A002 — 계약의 인자 이름(포털 docs/project-insight-graph contracts §9)
    """`PUT /api/projects/{id}/sp-subject` — 과제의 SP 과제 key(그 사람의 PAT 로 부른 풀이의 결과 행에서만) · 차수를 달거나 뗀다. 같은 값을 다시
    보내면 changed=false 다(풀이는 다시 부른다 — key 가 지금도 살아 있는지가 근거다)."""
    require_delegate(ident)
    out = routes.put_sp_subject(project_id, _body(routes.SpSubjectBody, sp_task=sp_task, round=round), ident=ident)
    return {**out, "web": web_paths(project_id=project_id)}


def report_ra_material(ident: identity.Identity, *, target_key: str, version: int | None = None) -> dict:
    """종합 보고서 판을 RA 초안으로 만들 재료를 내주고 「보내는 중」 을 잡는다(사용자 결정 2026-11-22 — RA 에 쓰는 것은 포털이다, 기본 꺼짐).
    이 앱은 RA 에 아무것도 보내지 않는다."""
    require_delegate(ident)
    return routes.report_ra_material(target_key, version=version, ident=ident)


def report_ra_record(ident: identity.Identity, *, target_key: str, report_uid: str, report_id: int | None = None,
                     url: str | None = None, pages_sent: int | None = None, error_reason: str | None = None,
                     error_text: str | None = None, outcome_unknown: bool = False) -> dict:
    """포털이 RA 에 쓴 결과를 원장에 적는다 — 재료를 받아 간 그 사람만."""
    require_delegate(ident)
    body = _body(routes.RaRecordBody, report_uid=report_uid, report_id=report_id, url=url, pages_sent=pages_sent,
                 error_reason=error_reason, error_text=error_text, outcome_unknown=outcome_unknown)
    return routes.report_ra_record(target_key, body, ident=ident)


def _visible(email: str, project_id: str) -> None:
    """위임으로 확인된 그 사람이 MCP 로 그 과제를 보는가 — 아니면 `not_visible`(읽기 문 mcp_scope_owner — 소유 · 구성원 · 조직 공개)."""
    routes.mcp_scope_owner("project", project_id, {"kind": "user", "email": email})


def locate_for_section(ident: identity.Identity, *, project_id: str, finding_id: str | None = None, target_key: str | None = None,
                       cluster_key: str | None = None, refdes: str | None = None, net: str | None = None, x: float | None = None,
                       y: float | None = None, side: str | None = None, odb_job_id: str | None = None,
                       stepforge_project_id: str | None = None) -> dict:
    """`GET /api/projects/{id}/locate` 와 같은 함수 — 읽기지만 ODB 허브를 그 사람의 PAT 로 부르므로 위임으로 확인된 신원만 받는다(F2)."""
    email = require_delegate(ident)
    _visible(email, project_id)
    visible = set(routes.visible_projects({"kind": "user", "email": email}))
    return routes.locate_payload(project_id, email, reads=visible.__contains__, finding_id=finding_id, target_key=target_key,
                                 cluster_key=cluster_key, refdes=refdes, net=net, x=x, y=y, side=side, odb_job_id=odb_job_id,
                                 stepforge_project_id=stepforge_project_id)


def propose_board_transform(ident: identity.Identity, *, project_id: str, odb_job_id: str | None = None,
                            stepforge_project_id: str | None = None, board_body: str | None = None) -> dict:
    """`GET /api/projects/{id}/board-transforms/proposal` 와 같은 함수 — 쓰지 않는다. 그 사람의 PAT 로 ODB 허브 · StepForge 를 읽는다. 적기의 앞
    단계라 웹과 같이 편집자 이상이다(보기 role_insufficient — MCP 신원에는 관리자 역할이 없다)."""
    email = require_delegate(ident)
    _visible(email, project_id)
    routes.require_role(project_id, email, "editor")
    return routes.board_transform_proposal(project_id, email, odb_job_id=odb_job_id, stepforge_project_id=stepforge_project_id,
                                           board_body=board_body)


def set_board_transform(ident: identity.Identity, *, project_id: str, remove: bool = False, odb_job_id: str | None = None,
                        stepforge_project_id: str | None = None, board_body: str | None = None, mirror_x: bool | None = None,
                        mirror_y: bool | None = None, offset_x: float | None = None, offset_y: float | None = None,
                        top_face: str | None = None, source: str = "manual", force: bool = False, reason: str | None = None) -> dict:
    """`PUT · DELETE /api/projects/{id}/board-transforms` — 적을 때는 이 박스에서 그 사람의 PAT 로 검증한 뒤(못 지나면 force + 사유로만), remove 면
    뗀다. 빠진 값은 REST 본문 모델이 422 로 말한다."""
    require_delegate(ident)
    if remove:
        out = routes.delete_board_transform(project_id, odb_job_id=odb_job_id, stepforge_project_id=stepforge_project_id, ident=ident)
    else:
        out = routes.put_board_transform(project_id, _body(
            routes.BoardTransformBody, odb_job_id=odb_job_id, stepforge_project_id=stepforge_project_id, board_body=board_body,
            mirror_x=mirror_x, mirror_y=mirror_y, offset_x=offset_x, offset_y=offset_y, top_face=top_face, source=source, force=force,
            reason=reason), ident=ident)
    return {**out, "web": web_paths(project_id=project_id)}


def set_item_location(ident: identity.Identity, *, project_id: str, part: str | None, point: dict | None,
                      finding_id: str | None = None, target_key: str | None = None, cluster_key: str | None = None) -> dict:
    """`PUT /api/projects/{id}/item-location` — 리스크 항목의 위치(CAD 몸체 경로 · MCAD 점 mm)를 달거나(둘 다 null 이면) 뗀다."""
    require_delegate(ident)
    out = routes.put_item_location(project_id, _body(routes.ItemLocationBody, finding_id=finding_id, target_key=target_key,
                                                     cluster_key=cluster_key, part=part, point=point), ident=ident)
    return {**out, "web": web_paths(project_id=project_id)}


def running_snapshot_jobs(project_id: str) -> list[dict]:
    rows = routes.get_store().query(
        "SELECT id, label, started_at FROM rr_snapshot_jobs WHERE project_id = ? AND state = 'running'"
        " ORDER BY created_at DESC, rowid DESC", (project_id,))
    return [dict(r) for r in rows]


def capture_snapshot(ident: identity.Identity, *, project_id: str, label: str | None = None,
                     kinds: list[str] | None = None, report_ids: list[int] | None = None,
                     detect_result_file_id: str | None = None, allow_large: bool = False) -> dict:
    """`POST /api/projects/{id}/snapshots`(동기 캡처). 같은 내용이면 앱이 기존 스냅샷을 돌려준다(reused)."""
    require_delegate(ident)
    routes._project_row(project_id, routes._project_writer(project_id, ident))     # 편집자 이상 — 웹 동결과 같은 문(MB-14)
    body = _body(routes.SnapshotBody, label=label, kinds=list(kinds or []), report_ids=report_ids,
                 detect_result_file_id=detect_result_file_id, allow_large=allow_large)
    with _capturing_lock:
        if project_id in _capturing:
            raise AppError("capture_running", "이 과제의 캡처가 이미 돌고 있습니다 — 같은 호출을 다시 보내지 말고 risk_next_step"
                           " 으로 끝났는지 확인하세요.", 409, detail={"running_jobs": running_snapshot_jobs(project_id)})
        _capturing.add(project_id)
    try:
        out = routes.create_snapshot(project_id, body, ident=ident)
    finally:
        with _capturing_lock:
            _capturing.discard(project_id)
    return {**out, "web": web_paths(project_id=project_id)}


def ack_gate(ident: identity.Identity, *, snapshot_id: str, gate: str, reason: str,
             gates_hash: str | None = None) -> dict:
    """`POST /api/snapshots/{id}/gates/{gate}/ack` — upsert 라 같은 ack 는 한 행이다."""
    require_delegate(ident)
    return routes.post_gate_ack(snapshot_id, gate, _body(routes.GateAckBody, reason=reason, gates_hash=gates_hash),
                                ident=ident)


def get_sameas(ident: identity.Identity, *, base_snapshot_id: str, target_snapshot_id: str) -> dict:
    """`GET /api/sameas` — 두 스냅샷을 다 읽는 사람(각 스냅샷 과제의 구성원 — 웹과 같은 문, MB-1)이 연다."""
    routes._require_user(ident)
    return routes.get_sameas(base=base_snapshot_id, target=target_snapshot_id, ident=ident)


def decide_sameas(ident: identity.Identity, *, base_snapshot_id: str, target_snapshot_id: str,
                  decisions: list[dict]) -> dict:
    """`POST /api/sameas/decide` 의 confirm|reject — scope·pair_key 는 비교가 원장을 읽는 열쇠와 같게 여기서 채운다.

    `diff.create_diff`·`get_sameas` 는 `('pair', 정렬한 두 project_id 를 '|' 로 이은 것)` 으로 원장을 읽는다. 호출자가 그
    열쇠를 손으로 짓게 두면 한 글자만 어긋나도 결정이 아무 비교에도 닿지 않는다(오류 없이).
    """
    owner = require_delegate(ident)
    # 두 스냅샷은 읽는 사람이면 열쇠를 짓는다 — 결정을 받을지(두 과제의 주인 · 편집자)는 웹 라우트의 문이 정한다(MB-13).
    base = routes._snapshot_row(base_snapshot_id, routes._snapshot_reader(base_snapshot_id, owner))
    target = routes._snapshot_row(target_snapshot_id, routes._snapshot_reader(target_snapshot_id, owner))
    pair_key = "|".join(sorted([str(base["project_id"]), str(target["project_id"])]))
    items = []
    for item in decisions or []:
        decision = (item or {}).get("decision") if isinstance(item, dict) else None
        if decision not in ("confirm", "reject"):
            raise AppError("E100", f"decision 은 confirm|reject 여야 합니다 — {decision!r}.", 422)
        items.append({"decision": decision, "scope": "pair", "pair_key": pair_key,
                      "a_stable": item.get("a_stable"), "b_stable": item.get("b_stable"),
                      "snapshot_id": target_snapshot_id, "evidence": item.get("evidence")})
    if not items:
        raise AppError("E100", "decisions 가 비었습니다 — [{a_stable, b_stable, decision}] 를 하나 이상 주세요.", 422)
    return routes.post_sameas_decide(items, ident=ident)


def create_diff(ident: identity.Identity, *, base_snapshot_id: str, target_snapshot_id: str) -> dict:
    """`POST /api/diffs` — 같은 쌍은 저장된 비교를 돌려준다(앱이 원래 멱등이다)."""
    require_delegate(ident)
    # 같은 쌍의 비교는 하나다(유일 열쇠 — 편집자가 만들면 과제 주인의 행이다, MB-14). 받을지는 웹 라우트의 문이 정하고 그 뒤에만 답한다.
    existed = routes.get_store().query_one(
        "SELECT id FROM rr_diffs WHERE base_snapshot_id = ? AND target_snapshot_id = ?",
        (base_snapshot_id, target_snapshot_id)) is not None
    out = routes.create_diff(_body(routes.DiffBody, base_snapshot_id=base_snapshot_id,
                                   target_snapshot_id=target_snapshot_id), ident=ident)
    return {**out, "created": not existed}


def _target_summary(target_key: str) -> dict:
    store = routes.get_store()
    summary = planner.coverage_summary(store, target_key)
    plan = planner.tier_plan(store, target_key) if summary["roster_size"] else None
    return {"roster_size": summary["roster_size"], "deferred": plan["deferred"] if plan else 0,
            "tier_plan": plan["tiers"] if plan else None, "cost_estimate": plan["cost_estimate"] if plan else None}


def open_target(ident: identity.Identity, *, kind: str, ref_id: str, consent: bool = False, flow: str | None = None,
                reason: str | None = None) -> dict:
    """`POST /api/targets`. 이미 연 내 대상이면 그것이고, 명단이 비었으면 그 자리에서 최초 고정을 다시 시도한다.

    라우트는 kind·동의·참조 소유·G6 을 먼저 보고 '이미 열린 타깃' 409 를 마지막에 낸다 — 그래서 기존 대상을 돌려주는
    갈래도 같은 검사를 다 지난 뒤다. 명단이 비는 것은 자격이 없어 게이트웨이를 못 물었을 때다(roster_source unavailable).
    `flow` 는 심사 방식이다(D-24) — 새 대상은 그 방식으로 열고(없으면 panels), 이미 연 내 대상인데 방식이 다르면 웹과 같은
    바꾸기 함수(`POST /targets/{key}/flow`)를 지난다(감사 channel mcp). None 이면 방식을 건드리지 않는다.
    """
    require_delegate(ident)
    body = _body(routes.TargetBody, kind=kind, ref_id=ref_id, consent=consent, flow=flow or "panels")
    try:
        out = {**routes.create_target(body, ident=ident), "created": True}
    except AppError as exc:
        if exc.code != "E409":
            raise
        key = f"{kind}:{ref_id}"
        row = routes._target_row(key, routes._target_writer(key, ident))      # 편집자 이상 — 연 대상(MB-14)
        out = {"target_key": key, "created": False, "superseded_by": row["superseded_by"], "flow": row["flow"]}
        if flow is not None and flow != row["flow"]:
            change = routes.post_target_flow(key, _body(routes.FlowBody, to=flow, reason=reason), ident=ident)
            out.update({"flow": change["flow"], "flow_change": change})
        if planner.coverage_summary(routes.get_store(), key)["roster_size"] == 0:
            out["roster_refresh"] = routes.refresh_roster(key, routes.RosterBody(), ident=ident)
        out.update(_target_summary(key))
    row = routes._target_row(out["target_key"], routes._target_writer(out["target_key"], ident))
    return {**out, "web": web_paths(project_id=row["project_id"], target_key=out["target_key"])}


def start_job(ident: identity.Identity, *, target_key: str, tier: str | None = None, consent: bool = False,
              modifiers: list[str] | None = None, user_memo: str | None = None, concurrency: int = 1,
              mode: str = "panels", scope: dict | None = None, llm: str | None = None,
              consent_external: Any = None, exclude_evidence: list[str] | None = None) -> dict:
    """`POST /api/targets/{key}/jobs`. 같은 대상·같은 Tier 의 살아 있는 잡이 있으면 그것을 돌려준다.

    라우트는 부를 때마다 잡 행을 하나 더 만든다(중복 검사 없음). 역할 검사는 라우트와 같은 함수로 먼저 한다 — 살아 있는
    잡을 돌려주는 갈래가 남의 대상의 잡을 흘리지 않게. `mode='reviews'` 는 카드 대조 검토 잡이다(`_start_review_job`).
    `llm`·`consent_external` 은 REST 본문과 같다(Claude 길 X-2 — claude 는 검토 잡 · 패널 잡, 동의는 사람이 한 뒤에만 true).
    `exclude_evidence` 도 REST 본문과 같다(B31 — 패널 잡의 브리프에서 뺄 항목 키). 살아 있는 잡을 돌려주기 전에 값을 검사하고, 그 잡의
    제외와 다르면 `differs` 에 'exclude_evidence' 를 싣는다(바꾸지 않는다 — 취소한 뒤 새로). 돌려주는 살아 있는 잡이 빼는 항목은 늘
    `exclude_evidence` 로 싣는다(BL-12 — 빼지 않는 잡은 칸이 없다). 돌려주는 살아 있는 패널 잡은 도는 자리 수(`runner.job_slots`)를
    `concurrency` 로 싣고, 청한 `concurrency` 로 새 잡이 받을 자리 수가 그와 다르면 `differs` 에 'concurrency' 를 싣는다(바꾸지 않는다 —
    취소한 뒤 새로, OI-4). 같으면서 청한 값보다 적게 돌면 그 까닭을 `concurrency_note` 로 싣는다(잡 만들기 답과 같은 글).
    """
    require_delegate(ident)
    store = routes.get_store()
    target = store.query_one("SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    if target is None:
        raise AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    routes._target_editor(target_key, target, ident)      # 남 · 남이 매단 대상은 없는 대상과 같은 답(남 숨김 훑기 · MB-20)
    web = web_paths(project_id=target["project_id"], target_key=target_key)
    if mode == "reviews":
        return _start_review_job(ident, store, target_key, web, tier=tier, consent=consent, modifiers=modifiers,
                                 user_memo=user_memo, concurrency=concurrency, scope=scope, llm=llm,
                                 consent_external=consent_external, exclude_evidence=exclude_evidence)
    # 판단 LLM 칸(llm · consent_external)을 준 패널 잡 요청은 살아 있는 잡을 돌려주기 전에 본문을 검증한다(XR-14 — 검토 잡과 같은 차례).
    # 살아 있는 잡을 돌려줄 때 고른 판단 LLM 이 그 잡과 다르면 differs 에 'llm' 을 싣는다(바꾸지 않는다 — 검토 잡과 같다). 동의 칸 검사는
    # 잡을 만들 때다(살아 있는 잡을 돌려주는 갈래는 아무것도 보내지 않는다).
    llm_fields = {**({"llm": llm} if llm is not None else {}),
                  **({"consent_external": consent_external} if consent_external is not None else {})}
    # 뺄 항목도 살아 있는 잡을 돌려주기 전에 본다 — 틀린 값을 준 호출이 살아 있는 잡을 받아 '받아들여졌다' 고 읽지 않게(B31).
    excluded = brief.check_exclude(exclude_evidence) if exclude_evidence is not None else None
    extra = {**llm_fields, **({"exclude_evidence": exclude_evidence} if exclude_evidence is not None else {})}
    # 범위 밖 concurrency 도 살아 있는 잡을 돌려주기 전에 본다 — 도구 스키마가 1 ~ 2 를 싣고 검사는 본문(JobBody)이 한다(CC-33).
    body = (_body(routes.JobBody, tier=tier, concurrency=concurrency, modifiers=modifiers, user_memo=user_memo,
                  consent=consent, mode=mode, **({"scope": scope} if scope is not None else {}), **extra)
            if llm_fields or not 1 <= concurrency <= runner.MAX_JOB_CONCURRENCY else None)
    live = store.query_one(
        "SELECT id, tier, state, pause_reason, panels_done, panels_total, error, credential_email, params_json, concurrency"
        f" FROM rr_jobs WHERE target_key = ? AND tier = ? AND {runner.PANEL_JOBS_SQL}"
        f" AND state IN ({','.join('?' for _ in LIVE_JOB_STATES)})"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1", (target_key, tier, *LIVE_JOB_STATES))
    if live is not None:
        params = routes._loads(live["params_json"], {})
        # 살아 있는 잡이 브리프에서 빼는 항목도 판단 LLM 칸처럼 싣는다 — 빼지 않은 호출이 그 잡을 받아 '보통 브리프로 돈다' 고 읽지
        # 않게, 다른 값을 준 호출이 differs 와 함께 무엇이 살아 있는지 보게(BL-12). 빼지 않는 잡은 칸이 없다(종전 응답 그대로).
        # 동시 실행은 그 잡이 실제로 도는 자리 수다(runner.job_slots — 러너가 집을 때 읽는 값, OI-4).
        runs = runner.job_slots(dict(live))
        out = {"job_id": live["id"], "created": False,
               **{k: live[k] for k in live.keys() if k not in ("id", "params_json", "concurrency")},
               "concurrency": runs, **routes.job_llm_view(params),
               **({"exclude_evidence": list(params["exclude_evidence"])} if params.get("exclude_evidence") else {}),
               "web": web}
        differs = []
        if llm is not None and runner.job_llm({"llm": llm}) != runner.job_llm(params):
            differs.append("llm")                 # 고른 판단 LLM 이 살아 있는 잡과 다르다 — 바꾸지 않는다(그 잡을 취소한 뒤 새로)
        if excluded is not None and excluded != list(params.get("exclude_evidence") or ()):
            differs.append("exclude_evidence")    # 뺄 항목이 살아 있는 잡과 다르다 — 바꾸지 않는다(그 잡을 취소한 뒤 새로)
        # 청한 동시 실행을 새 잡이 받을 자리 수로 견준다(같은 job_slots — 박스의 전역 자리 · claude 1 로 죈 값). 판단 LLM 을 주지 않은
        # 호출은 살아 있는 잡의 판단 LLM 으로 본다(위 llm 칸처럼 준 것만 견준다). 다르면 differs — 바꾸지 않는다(그 잡을 취소한 뒤 새로).
        asked = int(concurrency)
        would = runner.job_slots({"concurrency": asked, "params": {"llm": llm} if llm is not None else params})
        if would != runs:
            differs.append("concurrency")
        elif asked > runs:
            # 새로 만들어도 이 자리 수다 — 까닭은 잡 만들기 답의 concurrency_note 와 같은 글이다(말없이 죄지 않는다, CC-5).
            out["concurrency_note"] = (runner.CLAUDE_CONCURRENCY_NOTE if runner.job_llm(params) else
                                       f"동시 {asked} 를 청했지만 잡 상한({runner.MAX_JOB_CONCURRENCY})과 박스의 전역 자리 수"
                                       f"(HWAXRISK_CONCURRENCY {int(config.settings.risk_concurrency)})로 묶여 동시 {runs} 로 돈다")
        if differs:
            out["differs"] = differs
        return out
    if body is None:
        body = _body(routes.JobBody, tier=tier, concurrency=concurrency, modifiers=modifiers, user_memo=user_memo,
                     consent=consent, mode=mode, **({"scope": scope} if scope is not None else {}), **extra)
    return {**_create_job(ident, target_key, body), "created": True, "web": web}


def _create_job(ident: identity.Identity, target_key: str, body: Any) -> dict:
    """라우트로 잡을 세운다 — 자격이 없으면 웹 설정 화면의 고칠 곳(`fix`)을 붙인다."""
    try:
        return routes.create_job(target_key, body, ident=ident)
    except AppError as exc:
        if exc.code == "pat_unavailable":
            raise AppError(exc.code, exc.message, exc.http_status, detail={**exc.detail, "fix": fix_register_pat()}) from exc
        raise


def _start_review_job(ident: identity.Identity, store: Any, target_key: str, web: dict, *, tier: str | None,
                      consent: bool, modifiers: list[str] | None, user_memo: str | None, concurrency: int,
                      scope: dict | None, llm: str | None = None, consent_external: Any = None,
                      exclude_evidence: list[str] | None = None) -> dict:
    """검토 잡 — 같은 대상의 살아 있는 검토 잡이 있으면 그것을 돌려준다(`created: false` — 범위가 다르면 `differs: ['scope']`,
    판단 LLM 이 다르면 `differs` 에 'llm', 바꾸지 않는다). 패널 칸은 준 것만 본문에 싣는다 — 주면 본문 검증이 422 로 까닭을 말한다
    (조용히 버리지 않는다). 본문 검증은 살아 있는 잡을 돌려주기 전에 한다(claude 의 동의 칸 검사는 잡을 만들 때 — 살아 있는 잡을
    돌려주는 갈래는 아무것도 보내지 않는다)."""
    fields: dict[str, Any] = {"mode": "reviews", "user_memo": user_memo, "consent": consent}
    for name, value, unset in (("scope", scope, None), ("tier", tier, None), ("modifiers", modifiers, None),
                               ("concurrency", concurrency, 1), ("llm", llm, None),
                               ("consent_external", consent_external, None), ("exclude_evidence", exclude_evidence, None)):
        if value != unset:
            fields[name] = value
    body = _body(routes.JobBody, **fields)
    live = store.query_one(
        "SELECT id, state, hold_code, hold_until, error, credential_email, params_json FROM rr_jobs"
        f" WHERE target_key = ? AND mode = 'reviews' AND state IN ({','.join('?' for _ in LIVE_JOB_STATES)})"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1", (target_key, *LIVE_JOB_STATES))
    if live is not None:
        params = routes._loads(live["params_json"], {})
        have = params.get("scope") or {}
        out = {"job_id": live["id"], "created": False, "mode": "reviews", "scope": have,
               **{k: live[k] for k in ("state", "hold_code", "hold_until", "error", "credential_email")},
               **routes.job_llm_view(params), "web": web}
        differs = (["scope"] if scope is not None and canonical_json(scope) != canonical_json(have) else [])
        if llm is not None and (runner.job_llm({"llm": llm}) != runner.job_llm(params)):
            differs.append("llm")                 # 고른 판단 LLM 이 살아 있는 잡과 다르다 — 바꾸지 않는다(그 잡을 취소한 뒤 새로)
        if differs:
            out["differs"] = differs
        return out
    return {**_create_job(ident, target_key, body), "created": True, "web": web}


# 이미 그 상태면 할 일이 없는 조작 — 러너는 이 경우 409 를 내지만 입구는 같은 호출을 두 번 받을 수 있다.
_ALREADY = {"pause": ("paused",), "resume": ("queued", "running")}


# 실패 셀 처분(재설계 M3 C3-4) — 새 도구 없이 risk_job_action 의 두 갈래로(REST POST …/cells/retry · …/cells/skip 와 같은 함수).
_DISPOSE_ACTIONS = {"retry_failed": "retry", "skip_failed": "skip"}


def job_action(ident: identity.Identity, *, job_id: str, action: str, reason: str | None = None,
               filter: dict | None = None, consent: bool = False) -> dict:
    """`POST /api/jobs/{id}/{action}`(pause|resume|cancel). 이미 그 상태면 그대로 돌려준다(`changed: false`). `changed` 는 잡 행(상태 · 보류
    코드)이 바뀌었는가이고 라우트가 감사 행을 쓰는 그 판정이다(`routes.job_control` — 행이 섰으면 참, 그때만 참, 사용자 결정 10-31).

    `retry_failed`·`skip_failed` 는 그 검토 잡이 찍은(run_id) 셀 가운데 `failed` 를 다시 열거나 사유와 함께 넘긴다 — `filter`
    ({agent_key?, unit_id?, domain?, error_code?, state?})로 좁히고 job_id 는 이 잡으로 못 박는다. 응답은 REST 처분과 같다
    (`review_runner.dispose_cells`). 넘김은 사유(4~300자)가 필수다. 다시의 `consent` 는 REST 와 같은 뜻이다(사람이 동의한 뒤에만
    true — 반대 검토 MEDIUM 13). 재개의 `consent` 는 다시 연 셀의 몫(consent_extra)의 동의다(REST 재개의 consent 와 같다 — 4차
    MEDIUM 2 · D-49). 쓰기다 — 위임 단언 없는 Bearer 는 delegation_required."""
    require_delegate(ident)
    if consent and action not in ("retry_failed", "resume"):
        raise AppError("E100", "consent 는 retry_failed(다시가 세울 잡의 동의)와 resume(다시 연 셀 몫의 동의)의 칸이다.", 422)
    store = routes.get_store()
    if action in _DISPOSE_ACTIONS:
        job = store.query_one("SELECT target_key, mode FROM rr_jobs WHERE id = ?", (job_id,))
        if job is None or job["mode"] != review_runner.MODE:
            raise routes._not_visible(job_id)
        try:
            routes._editable_target(job["target_key"], ident)
        except AppError as exc:
            # 남의 잡 — 없는 잡과 같은 답(not_visible)이다. 라우트의 404 글은 대상 열쇠를 싣는다(재설계 M3 C3-13).
            if exc.http_status == 404:
                raise routes._not_visible(job_id) from None
            raise
        if filter is not None and not isinstance(filter, dict):
            raise AppError("cells_selector_invalid", "filter 는 객체다.", 422)
        selector = {**(filter or {}), "job_id": job_id}
        if _DISPOSE_ACTIONS[action] == "retry":
            return routes.post_cells_retry(job["target_key"],
                                           routes.CellsRetryBody(filter=selector, reason=reason, consent=consent), ident=ident)
        return routes.post_cells_skip(job["target_key"], routes.CellsSkipBody(filter=selector, reason=reason or ""),
                                      ident=ident)
    if reason is not None or filter is not None:
        raise AppError("E100", "reason·filter 는 retry_failed·skip_failed 의 칸이다.", 422)
    try:
        out, changed = routes.job_control(job_id, action, consent=consent, ident=ident)
    except AppError as exc:
        # 라우트가 소유를 확인한 뒤에야 E100(상태 전이 불가)이 난다 — 여기서 상태를 읽어 돌려줘도 남의 잡을 흘리지 않는다.
        row = store.query_one("SELECT state, pause_reason FROM rr_jobs WHERE id = ?", (job_id,))
        if exc.code != "E100" or row is None or row["state"] not in _ALREADY.get(action, ()):
            raise
        return {"job_id": job_id, "state": row["state"], "pause_reason": row["pause_reason"], "changed": False}
    return {**out, "changed": changed}


def repersist_panel(ident: identity.Identity, *, panel_id: str, discard: bool = False) -> dict:
    """`POST /api/panels/{id}/repersist`(discard=1 이면 포기) — 원장에 앉히지 못해 엔진 결과가 패널에 남은 패널을 다시 앉힌다.

    다시 저장을 기다리는 패널이 남은 타깃은 새 패널을 편성하지 않는다(RR-ADV-1). 이 길이 REST 뿐이라 Claude 로 돌린 심사는
    저장이 한 번 실패하면 Claude 에서 풀 수 없었다(10-11 dev 실주행 — 7B 의장 출력의 모양 오류로 첫 패널이 persist_error).
    """
    require_delegate(ident)
    return routes.post_panel_repersist(panel_id, discard=discard, ident=ident)


# ---------------------------------------------------------------- 길잡이 — 어디까지 왔고 무엇이 막혔고 다음에 무엇을 부르나
def _credentials(store: Any, ident: identity.Identity, owner: str) -> dict:
    """자격 현황 — 값은 싣지 않고 있음·쓸 수 있음·남은 수명만. 규칙은 각 소비처의 것을 그대로 부른다.

    `owner` 는 과제 주인이다(구성원이 부르면 부른 사람과 다르다 — OI-3). 등록 · 캡처 칸은 부른 사람의 등록이고(동결은 시작한 사람의 PAT 로
    읽는다 — MB-14), 러너는 잡 주인(과제 주인)과 요청자(부른 사람), 명단은 대상 주인(과제 주인)의 것이다 — 각 소비처의 규칙 그대로다."""
    secrets = config.load_secrets(config.settings.data_dir)
    row = store.get_credential(ident.email)
    usable = row is not None and identity.credential_pat(row) is not None
    left = int(row.get("pat_exp") or 0) - now_epoch() if row is not None else None
    runner_credential, runner_note = runner.resolve_credential_with_note(store, None, owner, ident.email)
    # 캡처의 REST 채널 — create_snapshot 과 같은 함수·같은 순서다(R2): caller_token(웹 호출자의 heax 토큰) · user_pat_gateway(게이트웨이
    # 위임 호출이고 그 사람의 포털 PAT 로 게이트웨이 REST 다리) · service_pat · None.
    gateway_pat, gateway_why, gateway_code = (
        adapters_registry.gateway_rest_pat(row, margin_s=runner.CREDENTIAL_MARGIN_S) if _delegated(ident) else (None, None, None))
    capture_rest = adapters_registry.rest_channel_kind(
        heax_token=ident.token, gateway_pat=gateway_pat, service_pat=secrets.get("HWAXRISK_HEAX_SERVICE_PAT"))
    bridge_closed = capture_rest != "user_pat_gateway" and gateway_why is not None
    if bridge_closed and gateway_code == adapters_registry.GATEWAY_PAT_NO_SITE_AUDIENCE:
        gateway_why = f"{gateway_why} — {FIX_BRIDGE_AUDIENCE}"
    return {
        "portal_pat": {"registered": row is not None, "usable": usable, "seconds_left": left,
                       "revoked_at": row.get("revoked_at") if row is not None else None},
        "runner": runner_credential,
        "runner_note": runner_note,
        "roster": bool(roster_module.credential(store, owner)),
        "capture_rest": capture_rest,
        # 위임 호출인데 게이트웨이 REST 다리를 못 쓰는 까닭과 그 code(no_pat · short_life · no_site_audience — 쓰거나 위임 호출이 아니면
        # None). no_site_audience 는 Claude 에서 다시 불러도 고쳐지지 않아 까닭 뒤에 고칠 길을 붙인다.
        "capture_rest_note": gateway_why if bridge_closed else None,
        "capture_rest_code": gateway_code if bridge_closed else None,
        # 캡처의 MCP 채널 — create_snapshot 과 같은 규칙(남은 수명 > CREDENTIAL_MARGIN_S 인 본인 PAT → 서비스 PAT).
        "capture_mcp": ("user_pat" if usable and left is not None and left > runner.CREDENTIAL_MARGIN_S
                        else "service_pat" if secrets.get("HWAXRISK_PORTAL_PAT") else None),
    }


def _gate_view(gates: dict) -> dict:
    return {key: {"pass": g.get("pass"), "reason": g.get("reason"), "count": g.get("count"), "effect": g.get("effect"),
                  "ack_by": g.get("ack_by")} for key, g in sorted(gates.items()) if isinstance(g, dict)}


def _snapshots(store: Any, project_id: str) -> list[dict]:
    """최신이 앞이다. 같은 초에 찍힌 둘은 rowid(넣은 순서)로 가른다 — uuid 순서는 무작위다. 과제 주인의 행만이다(하위 표의 owner_sub 는
    과제 주인의 복제 — 남이 그 과제 id 를 적어 매단 행은 과제 상세 · 구성원 읽기처럼 싣지 않는다, MB-1 · OI-3)."""
    rows = store.query(
        "SELECT s.id AS id, s.created_at AS created_at, s.node_count AS node_count, s.edge_count AS edge_count,"
        " s.capture_partial AS capture_partial, s.degraded_json AS degraded_json, j.label AS label,"
        " st.gates_json AS gates_json, st.blocked AS blocked FROM rr_snapshots s"
        " JOIN rr_projects p ON p.id = s.project_id AND p.owner_sub = s.owner_sub"
        " LEFT JOIN rr_snapshot_jobs j ON j.id = s.job_id LEFT JOIN rr_states st ON st.snapshot_id = s.id"
        " WHERE s.project_id = ? ORDER BY s.created_at DESC, s.rowid DESC", (project_id,))
    out = []
    for row in rows:
        gates = routes._loads(row["gates_json"], {})
        # 차단 판정은 create_target 과 같다 — 게이트 판정이 우선이고, 판정이 없는데 blocked 열이 서 있으면 단위 불일치다.
        reason = state_module.blocked_reason(gates) or ("unit_mismatch" if row["blocked"] else None)
        out.append({"id": row["id"], "label": row["label"], "created_at": row["created_at"],
                    "node_count": row["node_count"], "edge_count": row["edge_count"],
                    "partial": bool(row["capture_partial"]), "degraded": routes._loads(row["degraded_json"], []),
                    "blocked_reason": reason, "gates": _gate_view(gates)})
    return out


def _snapshot_jobs(store: Any, project_id: str) -> list[dict]:
    """그 과제의 동결 잡 — 과제 주인의 행만이다(편집자가 시작한 동결도 과제 주인의 행이다 — MB-14, `_snapshots` 와 같은 거름)."""
    rows = store.query(
        "SELECT j.id AS id, j.label AS label, j.state AS state, j.snapshot_id AS snapshot_id, j.error_json AS error_json,"
        " j.started_at AS started_at, j.finished_at AS finished_at FROM rr_snapshot_jobs j"
        " JOIN rr_projects p ON p.id = j.project_id AND p.owner_sub = j.owner_sub"
        " WHERE j.project_id = ? ORDER BY j.created_at DESC, j.rowid DESC", (project_id,))
    return [{**{k: row[k] for k in row.keys() if k != "error_json"}, "error": routes._loads(row["error_json"], {}) or None}
            for row in rows]


_CAPTURE_FIX = {
    "model_too_large": "모델이 상한을 넘는다 — 그래도 동결하려면 사용자 확인 뒤 risk_capture_snapshot(allow_large=true).",
    "detect_not_done": "StepForge 의 계면 검출 잡이 끝나지 않았다 — 소스 앱에서 검출을 마친 뒤 다시 캡처한다.",
    "source_unreachable": ("읽을 소스가 없다 — 소스가 없으면 risk_add_source(ECAD 보드는 risk_set_ecad_board)로 붙이고, 붙은 ECAD"
                           " 보드를 못 읽었으면 잡 오류의 reason(ecad_board_not_found · ecad_tools_missing 등)을 고친 뒤 다시"
                           " 캡처한다. 요청 kinds 가 붙은 소스를 뺐으면 kinds 를 비운다."),
}


# 게이트웨이 REST 다리가 step-forge 청중이 없어 닫혔을 때 고칠 길. Claude 에서 다시 불러도 고쳐지지 않는다 — 게이트웨이는 Claude 에
# 넣은 PAT 의 청중을 넘는 PAT 를 바꿔 받지 않는다(context-notes C-10). 그래서 '다시 부르면' 을 약속하지 않는다.
FIX_BRIDGE_AUDIENCE = ("포털 토큰 화면에서 step-forge 를 포함한(모든 청중) 포털 PAT 를 새로 발급해 Claude 에 넣는다 — 그러면 다음 Claude"
                       " 호출에서 이 앱에 등록된 PAT 가 저절로 바뀐다")


def bridge_failure_text(bridge: dict) -> str:
    """게이트웨이 REST 다리가 마지막 캡처에서 실패한 것 — HTTP 상태(전송 오류면 그 오류)와 무엇을 볼지."""
    status = bridge.get("http_status")
    got = f"HTTP {status} 으로 답했다" if status else f"닿지 못했다({bridge.get('error')})"
    return (f"마지막 캡처에서 게이트웨이 REST 다리(step-forge)가 {got} — 401·403 이면 그 사람의 PAT·포털 권한을, 404 면 게이트웨이의"
            " step-forge 사이트를, 5xx·전송 오류면 게이트웨이·StepForge 가 살아 있는지를 본다. 서비스 자격(HWAXRISK_HEAX_SERVICE_PAT)이"
            " 있으면 그 호출은 그것으로 다시 읽는다")


def last_bridge_failure(snapshot_jobs: list[dict], snapshot_id: str | None = None) -> dict | None:
    """캡처 잡이 남긴 다리 실패(error_json.rest_bridge — REST 를 끝내 못 읽은 캡처만 남긴다). `snapshot_id` 를 주면 그 스냅샷을 낸
    가장 최근 잡, 아니면 가장 최근 잡(실패한 캡처 포함)이다. `snapshot_jobs` 는 최신이 앞이다(_snapshot_jobs)."""
    job = next((j for j in snapshot_jobs if snapshot_id is None or j.get("snapshot_id") == snapshot_id), None)
    bridge = ((job or {}).get("error") or {}).get("rest_bridge")
    return bridge if isinstance(bridge, dict) else None


def _fix_gate_blocked(reason: str | None, project_id: str, *, rest_code: str | None = None,
                      bridge: dict | None = None) -> str:
    """G6 차단의 고칠 곳. unit_unknown 이면 REST 를 읽을 길을 말한다 — `rest_code` 는 위임 호출이 게이트웨이 REST 다리를 못 쓰는
    까닭(adapters.registry.GATEWAY_PAT_*)이고 그에 따라 고칠 길이 다르다. `bridge` 는 그 캡처에서 다리가 실패한 HTTP 상태다(BEH-2)."""
    if reason == state_module.UNKNOWN_BLOCKING_REASON:
        if bridge:
            how = bridge_failure_text(bridge) + ". 고친 뒤 risk_capture_snapshot 을 다시 부른다."
        elif rest_code == adapters_registry.GATEWAY_PAT_NO_SITE_AUDIENCE:
            how = ("그 사람의 등록된 포털 PAT 에 step-forge 청중이 없어 게이트웨이 REST 다리가 닫혀 있다 — " + FIX_BRIDGE_AUDIENCE
                   + ". 그 뒤 risk_capture_snapshot 을 다시 부른다.")
        else:
            how = ("Claude(게이트웨이 위임)로 캡처하면 그 사람의 등록된 포털 PAT 로 게이트웨이 REST(step-forge)를 읽는다. 그 PAT 는 남은"
                   " 수명이 캡처 여유를 넘고 aud 에 step-forge 가 있어야 한다 — 없거나 곧 끝나면 Claude 에서 다시 부를 때 저절로"
                   " 등록·갱신된다(웹 설정 화면에서 직접 등록할 수도 있다). 다만 Claude 길로 받는 PAT 는 Claude 에 넣은 PAT"
                   " 의 청중을 넘지 못한다 — 그 PAT 에 step-forge 가 없으면 " + FIX_BRIDGE_AUDIENCE + ". 그 뒤 risk_capture_snapshot 을"
                   " 다시 부른다.")
        return (f"mcad 를 REST(/tree)로 읽지 못해 단위를 검문할 수 없었다 — {how} 아니면 웹 과제 화면"
                f"({web_paths(project_id=project_id)['project']})에서 다시 캡처하거나(로그인 토큰으로 REST 를 읽는다), 운영자가 앱"
                " secrets.env 에 HWAXRISK_HEAX_SERVICE_PAT 를 넣은 뒤 risk_capture_snapshot 을 다시 부른다.")
    return "소스 앱에서 단위를 mm 로 맞추거나 모델 크기 불일치를 고친 뒤 risk_capture_snapshot 을 다시 부른다. G6 은 ack 로 넘길 수 없다."


def _rest_channel_absent(project_id: str, why: str | None = None, rest_code: str | None = None) -> dict:
    return _blocked(
        "rest_channel_absent",
        "이 호출에는 소스 앱 REST 를 읽을 자격이 없다 — 게이트웨이 REST 다리(그 사람의 포털 PAT)를 못 쓰고"
        + (f"({why})" if why else "") + ", 게이트웨이를 거친 호출에는 웹 로그인 토큰이 없으며, 이 박스에는 서비스 자격"
        "(HWAXRISK_HEAX_SERVICE_PAT)도 없다. Claude 에서 캡처하면 mcad 가 MCP 폴백으로 읽혀 G6 이 unit_unknown 으로 막힌다.",
        _fix_gate_blocked(state_module.UNKNOWN_BLOCKING_REASON, project_id, rest_code=rest_code))


# 카드 대조(flow='cells')가 꺼진 박스의 길잡이 메모 — 대상을 열기 전 두 방식을 나란히 보이는 자리에서 cells 걸음 대신 쓴다.
REVIEW_OFF_NOTE = ("카드 대조(flow='cells' — 전문가별로 자기 지식카드를 단위마다 대조)는 이 박스에서 꺼져 있다 — 데이터 디렉터리의"
                   " knobs.env 에 HWAXRISK_REVIEW_ENABLED=1 을 적고 앱을 다시 띄우면 켜진다.")


# 동의는 사람이 하는 것이다 — 길잡이가 consent 를 채워 주면 next 를 그대로 따르는 에이전트가 묻지 않고 동의한 것이 되고, 원장에는
# 웹과 똑같이 '동의함' 이 남는다(SEC-4). 그래서 args 에 넣지 않고 why 로 받으라고만 말한다.
_CONSENT_WHY = " 동의는 사용자에게 받은 뒤에만 consent=true 를 더해 부른다(길잡이는 채워 주지 않는다)."


def _job_step(target_key: str, tier: str, plan_tiers: list[dict]) -> dict:
    row = next((t for t in plan_tiers if t["tier"] == tier), {})
    args: dict[str, Any] = {"target_key": target_key, "tier": tier}
    why = (f"Tier {tier} — 패널 {row.get('panels')}건 · LLM 호출 {row.get('llm_calls_low')}~{row.get('llm_calls_high')}회 추정."
           " Tier 는 누적이다(A 도메인 대표 → B → C 전원). 비용을 사용자에게 보이고 확인받은 뒤 부른다.")
    if tier == "C":
        why += _CONSENT_WHY
    return _step("risk_start_job", args, why)


# 보기 구성원에게 길잡이가 쓰기 걸음 대신 주는 막힘의 고칠 곳(OI-3).
VIEWER_FIX = "과제 주인에게 편집자 권한을 청하거나, 그 걸음을 과제 주인 · 편집자에게 부탁한다(웹 과제 화면의 멤버 탭)."


def _viewer_steps(steps: list[dict], blocked: list[dict]) -> list[dict]:
    """보기 구성원의 걸음 — 쓰기 걸음(write)은 편집자 이상만 한다(편집자 쓰기 규칙 MB-14 — 따라가면 403 role_insufficient 다). 그 걸음은 빼고
    무엇을 뺐는지 막힘 하나로 말한다(조용히 빼지 않는다). 읽기 걸음은 그대로다."""
    writes = [s for s in steps if s["write"]]
    if writes and not any(b["code"] == "role_insufficient" for b in blocked):
        tools = list(dict.fromkeys(s["tool"] for s in writes))
        blocked.append(_blocked("role_insufficient", f"이 과제의 보기 구성원이다 — 다음 걸음({' · '.join(tools)})은 쓰기라 과제 주인 ·"
                                " 편집자만 한다.", VIEWER_FIX, role="viewer", tools=tools))
    return [s for s in steps if not s["write"]]


def next_step(ident: identity.Identity, *, project_id: str | None = None) -> dict:
    """과제 하나의 단계를 걸어 where·blocked·next·facts 를 준다. project_id 가 없으면 내 과제(소유 ∪ 구성원) 목록이다. 읽기 전용이다.

    구성원(편집자 · 보기)도 연다(사용자 결정 11-01 · OI-3) — 웹 구성원 읽기와 같은 문(`routes._project_reader`)으로 그 과제 주인의 행을
    걷고 남은 종전대로 없는 과제와 같은 404 다. 걸음은 부른 사람이 할 수 있는 것만 싣는다 — 쓰기는 편집자 이상이라 보기에게는 쓰기 걸음
    대신 `role_insufficient` 막힘이다(`_viewer_steps`). 답의 `project.my_role` 이 부른 사람의 역할이다."""
    email = routes._require_user(ident)
    store = routes.get_store()
    head = {"acting_as": acting_as(ident)}
    # 쓰기가 거절될 신원이면 그것이 첫 막힘이다 — next 의 쓰기 단계를 따라가도 delegation_required 로 막힌다.
    refusal = _delegation_block(ident)
    if not project_id:
        # 소유 ∪ 구성원(편집자 · 보기 행 — owner 는 과제 행의 주인 열만 정한다, project_role 과 같은 판정) — 웹 과제 목록과 같은 범위다.
        projects = [dict(r) for r in store.query(
            "SELECT p.id AS id, p.code AS code, p.name AS name, p.stage AS stage, p.created_at AS created_at,"
            " CASE WHEN p.owner_sub = ? THEN 'owner' ELSE m.role END AS my_role FROM rr_projects p"
            " LEFT JOIN rr_project_members m ON m.project_id = p.id AND m.email = ? AND m.role IN ('viewer', 'editor')"
            " WHERE p.owner_sub = ? OR m.role IS NOT NULL ORDER BY p.created_at DESC, p.rowid DESC", (email, email, email))]
        steps = [_step("risk_next_step", {"project_id": p["id"]}, f"{p['code']} 가 어디까지 왔는지", write=False)
                 for p in projects]
        steps.append(_step("risk_create_project", {"code": "<과제 코드>", "name": "<과제 이름>",
                                                   "classification": "<internal|confidential>"},
                           "새 과제 — 코드·이름·등급(반출 경계)을 사용자에게 받아 만든다."))
        return {**head, "projects": projects, "web": web_paths(), "blocked": [refusal] if refusal else [], "next": steps}

    # 구성원이면 과제 주인, 아니면 부른 사람이다 — 남은 _project_row 가 종전과 같은 404 를 낸다(남과 없는 과제가 같은 답).
    owner = routes._project_reader(project_id, email)
    project = routes._project_row(project_id, owner)
    role = "owner" if owner == email else routes.project_role(project_id, email)
    sources = routes._project_sources(project_id)
    snapshots = _snapshots(store, project_id)
    creds = _credentials(store, ident, owner)
    facts: dict[str, Any] = {"sources": sources, "snapshots": snapshots,
                             "snapshot_jobs": _snapshot_jobs(store, project_id), "credentials": creds}
    # 마지막 캡처에서 다리를 골랐는데 다리도 서비스 PAT 도 REST 를 못 읽었으면 그 HTTP 상태를 말한다(BEH-2).
    last_bridge = last_bridge_failure(facts["snapshot_jobs"])
    if last_bridge and creds["capture_rest"] == "user_pat_gateway":
        creds["capture_rest_note"] = bridge_failure_text(last_bridge)
    blocked: list[dict] = [refusal] if refusal else []
    notes: list[str] = []
    web = web_paths(project_id=project_id)

    def answer(where: str, steps: list[dict]) -> dict:
        if role == "viewer":
            steps = _viewer_steps(steps, blocked)
        return {**head, "project": {**{k: project[k] for k in ("id", "code", "name", "stage", "predecessor_project_id")},
                                    "my_role": role},
                "web": web, "where": where, "blocked": blocked, "next": steps, "notes": notes, "facts": facts,
                # 원천의 출처 표지(RK-06) — 가장 새 스냅샷(없으면 원천 카드)의 앱 키 · 단계 신호 · 판 · 환경 · 개수와 경고.
                "provenance": provenance.project_provenance(store, project_id)}

    # 1. 소스
    if not sources:
        return answer("sources", [
            _step("risk_add_source", {"project_id": project_id, "kind": "mcad",
                                      "ref": {"stepforge_project_id": "<StepForge 프로젝트 id>"}},
                  "설계(STEP)는 StepForge 에 올라가 있어야 한다. 계면 검출 잡 id 를 ref.detect_job_id 로 주면 간섭·간극까지 온다."),
            _step("risk_add_source", {"project_id": project_id, "kind": "dyna",
                                      "ref": {"session_id": "<DynaForge 세션 id>", "file_id": "<K 파일 id>"}},
                  "해석 모델(K 파일)은 그 사람의 DynaForge 세션에 있어야 한다 — 세션은 본인 PAT 로만 읽힌다."),
        ])
    kinds = [s["kind"] for s in sources]
    for kind in sorted({k for k in kinds if kinds.count(k) > 1}):
        notes.append(f"{kind} 소스가 {kinds.count(kind)}개다 — 캡처는 앞의 하나만 읽는다(어느 것인지는 facts.sources 의 순서).")
    for source in sources:
        missing = [key for key in REF_REQUIRED.get(source["kind"], ()) if not (source["ref"] or {}).get(key)]
        if missing:
            blocked.append(_blocked("source_ref_incomplete", f"{source['kind']} 소스 ref 에 {'·'.join(missing)} 가 없어 캡처가"
                                    " 그 소스를 읽지 못한다.", "소스는 지울 수 없다 — 새 과제를 만들어 바른 ref 로 붙인다.",
                                    source_id=source["id"]))
    if {"dyna", "dyna_result"} & set(kinds) and creds["capture_mcp"] != "user_pat":
        notes.append("dyna 는 사람별 세션이라 본인 PAT 가 있어야 읽힌다 — 없으면 dyna 가 빈 채 캡처된다. " + fix_register_pat())
    if "ecad" in kinds and creds["capture_mcp"] != "user_pat":
        notes.append("ECAD 보드는 본인 PAT 로만 읽는다(박스 읽기 PAT 로 내려가지 않는다) — 없으면 보드가 빈 채(ecad_pat_absent) 캡처되고,"
                     " 보드만 붙은 과제는 스냅샷이 서지 않는다. " + fix_register_pat())
    capture_blockers = ([_rest_channel_absent(project_id, creds["capture_rest_note"], creds["capture_rest_code"])]
                        if "mcad" in kinds and creds["capture_rest"] is None else [])

    # 2. 캡처
    with _capturing_lock:
        capturing = project_id in _capturing
    if capturing:
        return answer("capture", [_step("risk_next_step", {"project_id": project_id},
                                        "이 과제의 캡처가 지금 돌고 있다 — 끝난 뒤 다시 본다.", write=False)])
    if any(j["state"] == "running" for j in facts["snapshot_jobs"]):
        notes.append("running 으로 남은 캡처 잡이 있다 — 웹에서 도는 중이거나 끊긴 잡이다(앱이 재기동하면 failed 로 닫힌다).")
    if not snapshots:
        last = facts["snapshot_jobs"][0] if facts["snapshot_jobs"] else None
        if last and last["state"] == "failed" and last["error"]:
            code = last["error"].get("code") or last["error"].get("stage")
            blocked.append(_blocked("capture_failed", str(last["error"].get("message") or code), _CAPTURE_FIX.get(code),
                                    job_id=last["id"], error=last["error"]))
        blocked.extend(capture_blockers)
        steps = [] if capture_blockers else [_step("risk_capture_snapshot", {"project_id": project_id},
                                                   "소스를 읽어 스냅샷을 동결한다(수십 초~수 분).")]
        return answer("capture", steps or [_step("risk_next_step", {"project_id": project_id},
                                                 "웹에서 캡처한 뒤 다시 본다.", write=False)])
    latest = snapshots[0]
    if latest["blocked_reason"]:
        blocked.append(_blocked("gate_blocked", "최신 스냅샷이 G6(단위·크기)으로 막혔다 — 변경 비교도 심사 대상도 열리지 않는다.",
                                _fix_gate_blocked(latest["blocked_reason"], project_id, rest_code=creds["capture_rest_code"],
                                                  bridge=last_bridge_failure(facts["snapshot_jobs"], latest["id"])),
                                reason=latest["blocked_reason"],
                                snapshot_id=latest["id"]))
        blocked.extend(capture_blockers)
        return answer("capture", [] if capture_blockers else [
            _step("risk_capture_snapshot", {"project_id": project_id}, "원인을 고친 뒤 다시 캡처한다.")])
    for key, gate in latest["gates"].items():
        if gate["pass"] is False and not gate["ack_by"]:
            notes.append(f"{key} 실패({gate['effect']}) — 진행을 막지 않는다. 사유를 남기려면 risk_ack_gate.")

    # 3. 리비전 — 변경 비교의 앞 스냅샷. 같은 과제의 앞 캡처가 먼저고, 없으면 계보 과제의 최신 캡처다.
    base = snapshots[1] if len(snapshots) > 1 else None
    if base is None and project.get("predecessor_project_id"):
        # 계보 과제도 과제 주인의 것이어야 한다 — diff 가 두 스냅샷의 주인이 같기를 요구한다(diff._load_ir · pair_owners_differ). 구성원은
        # 그 과제도 읽어야 한다 — 대응표 · 비교는 두 과제를 다 읽는 사람이 연다(MB-2). 못 읽으면 그 과제의 스냅샷을 싣지 않는다(OI-3).
        predecessor = project["predecessor_project_id"]
        if store.query_one("SELECT id FROM rr_projects WHERE id = ? AND owner_sub = ?", (predecessor, owner)) is not None:
            if owner == email or routes.project_role(predecessor, email) is not None:
                base = next(iter(_snapshots(store, predecessor)), None)
            else:
                notes.append("계보 과제(앞 리비전)를 읽을 수 없어 변경 비교 단계를 건너뛴다 — 비교와 대응표는 두 과제를 다 읽는 구성원이"
                             " 본다(그 과제 주인에게 구성원 권한을 청한다).")
    targets = [dict(r) for r in store.query(
        "SELECT target_key, kind, ref_id, superseded_by, roster_frozen_at, level, flow, created_at FROM rr_targets"
        " WHERE project_id = ? AND owner_sub = ? ORDER BY created_at DESC, rowid DESC", (project_id, owner))]
    facts["targets"] = targets
    if base is None:
        target_key = f"snap:{latest['id']}"
        if not any(t["target_key"] == target_key for t in targets):
            blocked.extend(capture_blockers)
            return answer("revision", [
                *([] if capture_blockers else [_step(
                    "risk_capture_snapshot", {"project_id": project_id},
                    "변경 심사에는 두 리비전이 필요하다 — 소스 앱에 새 리비전을 올린 뒤 같은 과제를 다시 캡처한다. 소스 앱의"
                    " 프로젝트가 바뀌었으면 risk_create_project(predecessor_project_id=이 과제) 로 새 과제를 만든다.")]),
                _step("risk_open_target", {"kind": "snap", "ref_id": latest["id"]},
                      "변경 없이 지금 설계를 심사한다(현황 심사)." + _CONSENT_WHY),
            ])
    else:
        facts["pair"] = {"base_snapshot_id": base["id"], "target_snapshot_id": latest["id"]}
        if base["blocked_reason"]:
            blocked.append(_blocked("gate_blocked", "비교의 앞 스냅샷이 G6 으로 막혀 변경 비교를 만들 수 없다.",
                                    _fix_gate_blocked(base["blocked_reason"], project_id, rest_code=creds["capture_rest_code"],
                                                      bridge=last_bridge_failure(facts["snapshot_jobs"], base["id"])),
                                    reason=base["blocked_reason"], snapshot_id=base["id"]))
            return answer("diff", [])
        diff = store.query_one(
            "SELECT id, stats_json FROM rr_diffs WHERE base_snapshot_id = ? AND target_snapshot_id = ? AND owner_sub = ?",
            (base["id"], latest["id"], owner))
        pair_args = {"base_snapshot_id": base["id"], "target_snapshot_id": latest["id"]}
        if diff is None:
            # 4. same-as — 비교는 만들 때의 원장으로 굳는다(같은 쌍은 저장본을 돌려준다). 확정은 비교 전에 해야 반영된다.
            pending = routes.get_sameas(base=base["id"], target=latest["id"], ident=ident)["pending_n"]
            facts["sameas_pending"] = pending
            if pending:
                return answer("sameas", [
                    _step("risk_get_sameas", pair_args, f"대응을 정하지 못한 부품 {pending}건 — 표를 읽는다.", write=False),
                    _step("risk_decide_sameas", {**pair_args, "decisions": [
                        {"a_stable": "<a_stable>", "b_stable": "<b_stable>", "decision": "confirm|reject"}]},
                          "사용자가 고른 대응을 확정한다 — 비교를 만든 뒤에는 반영되지 않는다."),
                    _step("risk_create_diff", pair_args, "확정 없이 진행한다 — 남은 대응은 G2 로 표기된다."),
                ])
            # 5. 변경 비교
            return answer("diff", [_step("risk_create_diff", pair_args, "앞·뒤 리비전의 변경을 비교한다.")])
        facts["diff"] = {"id": diff["id"], "counts": routes._loads(diff["stats_json"], {})}
        target_key = f"diff:{diff['id']}"

    # 6. 심사 대상
    kind, ref_id = target_key.split(":", 1)
    target = next((t for t in targets if t["target_key"] == target_key), None)
    if target is None:
        live = [t["target_key"] for t in targets if t["superseded_by"] is None]
        if live:
            notes.append(f"살아 있는 대상 {', '.join(live)} 은 새 대상을 열면 닫힌다(superseded) — 등록부는 변경에 따라 승계된다.")
        # 두 방식을 나란히 보인다(D-24) — 고르는 것은 사람이다. 패널 방식이 기본이라 첫 걸음의 인자는 종전 그대로다.
        steps = [_step("risk_open_target", {"kind": kind, "ref_id": ref_id},
                       "심사 대상을 열고 전문가 명단을 고정한다 — 방식은 panels(영역을 섞은 전문가 패널 3라운드, 기본)다."
                       + _CONSENT_WHY)]
        if kind == "diff":
            if config.review_enabled():
                steps.append(_step("risk_open_target", {"kind": kind, "ref_id": ref_id, "flow": "cells"},
                                   "같은 대상을 cells(전문가별 카드 대조 — 변경을 단위로 나눠 전문가마다 자기 지식카드로 판정)로"
                                   " 연다. 두 방식 가운데 사용자가 고른다." + _CONSENT_WHY))
            else:
                notes.append(REVIEW_OFF_NOTE)
        return answer("target", steps)
    web.update(web_paths(project_id=project_id, target_key=target_key))
    facts["target"] = target

    # 7. 명단
    coverage = routes.coverage_payload(target_key, owner_sub=owner)
    facts["coverage"] = {k: coverage[k] for k in ("roster_size", "by_status", "by_domain", "unseated_n", "strong",
                                                  "level", "close_level")}
    # RA·AIDataHub 반영의 실제 상태(보류 · 꺼짐 · 멈춤 · 대기, AIDataHub 는 sender_unwired) — 결과가 RA 에 있으리라 읽지 않게(R3 · U-4 · RK-01).
    facts["external_sync"] = coverage["external_sync"]
    if coverage["roster_size"] == 0:
        fix = (fix_register_pat() + " 그 뒤 risk_open_target 을 같은 인자로 다시 부르면 명단을 받는다." if not creds["roster"]
               else "게이트웨이 전문가 조회가 비어 돌아왔다 — risk_open_target 을 같은 인자로 다시 부르면 명단을 다시 받는다.")
        blocked.append(_blocked("roster_empty", "전문가 명단이 비어 잡을 만들 수 없다.", fix))
        return answer("roster", [_step("risk_open_target", {"kind": kind, "ref_id": ref_id},
                                       "명단을 다시 받는다(이미 연 대상이면 그것을 돌려주고 명단만 고정한다)." + _CONSENT_WHY)])
    plan_tiers = planner.tier_plan(store, target_key)["tiers"]
    facts["tier_plan"] = plan_tiers

    # 8. 잡
    job = coverage["job"]
    facts["job"] = job
    # 엔진 결과가 다시 저장을 기다리는 패널 — 그 전에는 재개해도·새 잡을 세워도 이 타깃은 편성되지 않는다(RR-ADV-1).
    # 다시 저장은 risk_repersist_panel(MCP) 이고 웹 REST 경로도 함께 적는다(화면 버튼은 아직 없다).
    waiting = runner.awaiting_repersist(store, target_key)
    repersist_steps = [
        _step("risk_repersist_panel", {"panel_id": p["id"]},
              f"패널 #{p['panel_no']} 의 엔진 결과를 다시 앉힌다 — 원인을 고친 뒤에(같은 결과로 되풀이해 실패하면 discard=true 로 포기).")
        for p in waiting]
    if waiting:
        paths = " · ".join(f"POST /api/panels/{p['id']}/repersist" for p in waiting)
        blocked.append(_blocked(
            runner.REPERSIST_PENDING_CODE,
            f"엔진 결과가 다시 저장을 기다리는 패널이 {len(waiting)}건 있다 — {runner.REPERSIST_FIRST}(새 잡도 기다린다).",
            f"원인을 고친 뒤 risk_repersist_panel(panel_id) 로 다시 앉힌다(웹 REST 는 {paths}). 같은 결과로 다시 저장이"
            " 되풀이해 실패하면 discard=true(REST 는 ?discard=1)로 포기한다 — 엔진 결과는 패널에 남고 좌석은 다음 패널에서 다시 돈다.",
            panels=[p["id"] for p in waiting]))
    if target.get("flow") == "cells":
        return _cells_answer(answer, store, ident, owner, target_key, project_id, coverage, repersist_steps, facts, blocked,
                             notes)
    jobs = [dict(r) for r in store.query(
        f"SELECT tier, state FROM rr_jobs WHERE target_key = ? AND {runner.PANEL_JOBS_SQL}"
        " ORDER BY created_at DESC, rowid DESC", (target_key,))]
    done_tiers = {j["tier"] for j in jobs if j["state"] == "completed"}
    next_tier = next((t["tier"] for t in plan_tiers if t["panels"] and t["tier"] not in done_tiers), None)
    watch = [_step("risk_get_coverage", {"target_key": target_key, "with_seats": False}, "진행판(좌석 상태·완결 레벨).",
                   write=False),
             _step("risk_next_step", {"project_id": project_id}, "단계·막힘을 다시 본다.", write=False)]
    if job is not None and job["state"] in RUNNING_JOB_STATES:
        if str(job.get("error") or "").startswith("pat_unavailable"):
            blocked.append(_blocked("pat_unavailable", "러너가 이 잡을 돌릴 자격이 없어 줄에서 집지 않는다.", fix_register_pat(),
                                    job_id=job["id"]))
        return answer("running", [*repersist_steps, *watch])
    if job is not None and job["state"] == "paused":
        reason = job.get("pause_reason")
        if reason == "daily_cap":
            notes.append("하루 패널 상한에 걸려 멈췄다 — 자정 뒤 저절로 다시 줄을 선다.")
            return answer("paused", watch)
        why = {"restart": "앱이 재기동해 도는 패널을 닫고 잡을 멈췄다 — 재개하면 이어 돈다.",
               "diminishing": "최근 패널이 새 리스크를 거의 내지 않아 멈췄다 — 더 돌릴지 사용자에게 묻는다."}.get(
            reason, "멈춘 잡이다 — 재개하면 이어 돈다.")
        if waiting:
            # 종전에는 '재개하면 이어 돈다' 만 말해 그대로 따르면 다른 패널이 그 좌석을 가져가 결과를 잃었다.
            why = f"멈춘 잡이다 — {runner.REPERSIST_FIRST}(blocked 의 {runner.REPERSIST_PENDING_CODE})."
        return answer("paused", [*repersist_steps, _step("risk_job_action", {"job_id": job["id"], "action": "resume"}, why),
                                 *watch])
    if job is not None and job["state"] == "completed" and next_tier is None:
        return answer("done", [
            _step("risk_get_registry", {"target_key": target_key}, "판정 등록부 — 웹 대상 화면과 같은 원장이다.", write=False),
            _step("risk_list_panels", {"target_key": target_key}, "돈 패널 목록(발언·결정문은 risk_get_panel_transcript).",
                  write=False)])
    if job is not None and job["state"] in ("failed", "cancelled"):
        notes.append(f"마지막 잡 {job['id']} 는 {job['state']} 다" + (f" — {job['error']}" if job.get("error") else "") + ".")
    if next_tier is None:
        # 패널이 있는 Tier 를 전부 마쳤다 — 명단이 비지 않으면 도메인 rank 1 은 미뤄지지 않아 Tier A 패널이 늘 1건 이상이다.
        return answer("done", [_step("risk_get_registry", {"target_key": target_key}, "판정 등록부.", write=False)])
    if creds["runner"] is None:
        blocked.append(_blocked("pat_unavailable", creds["runner_note"] or "러너 자격이 없다 — 잡을 만들 수 없다.",
                                fix_register_pat()))
    steps = [_job_step(target_key, next_tier, plan_tiers)]
    if job is not None and job["state"] == "completed":
        steps.insert(0, _step("risk_get_registry", {"target_key": target_key}, "지금까지의 판정 등록부.", write=False))
        return answer("done", steps)
    return answer("job", steps)


# 검토 잡 보류(review_ops.HOLD_CODES)의 고칠 곳 — 길잡이가 막힘(blocked)의 fix 에 싣는다. 자동 재개 코드는 무엇을 기다리는지 말한다.
REVIEW_HOLD_FIX: dict[str, str] = {
    "ctx_too_small": "이 박스의 LLM 창이 한 호출에 실을 것보다 작다(앱은 단위를 다시 쪼개지 않는다 — D-22). 운영자가 에이전트 서버의"
                     " LLM 창(LLM_CONTEXT_TOKENS·모델)을 키운 뒤 risk_job_action(action='resume') 으로 재개한다.",
    "ctx_unknown": "에이전트 서버가 LLM 창 크기를 모른다(창 출처 fallback 이 600초 넘게 이어졌다). 운영자가 에이전트 서버에"
                   " LLM_CONTEXT_TOKENS 를 적거나 LLM 서버가 창을 알리게 하면, 창 출처가 server·env 로 돌아오는 대로 저절로 재개한다.",
    "agent_outdated": "에이전트 서버·포털에 카드 대조 경로(/agent/card-review/*)가 없다 — 운영자가 둘을 카드 대조가 든 판으로 올린다."
                      " 300초마다 저절로 다시 본다.",
    "contract": "앱과 엔진의 요청 계약이 어긋났다(판 어긋남·모르는 칸·서버와 앱의 인용 대조 불일치 상한) — 운영자가 에이전트 서버와"
                " 리스크 앱의 판을 맞춘 뒤 risk_job_action(action='resume') 으로 재개한다. 무엇이 어긋났는지는 message 에 있다.",
    "llm_misconfigured": "에이전트 서버의 LLM 설정(키·모델 이름)이 틀렸다 — 운영자가 고친 뒤 risk_job_action(action='resume') 으로"
                         " 재개한다.",
    "llm_outage": "LLM·에이전트 서버·포털이 불안정해 차단기가 열렸다 — hold_until 에 저절로 반쯤 열어 다시 본다(첫 호출이 성공하면"
                  " 이어 돈다).",
    "content_fail_rate": "최근 호출의 절반 이상이 내용 탓으로 실패해 차단기가 열렸다 — risk_get_cells(state='failed') 로 실패 까닭을"
                         " 보고 고친 뒤 risk_job_action(action='resume') 으로 재개한다.",
    "aidh_unreachable": "범위 안 전문가 모두 카드 묶음을 받지 못했다(AIDataHub·도구 서버) — hold_until 에 저절로 다시 본다.",
    # 다시 연 셀의 몫(반대 검토 4차 MEDIUM 2 · D-49) — 진행판 review.job.progress.reopened_extra 가 셀 수 · 추정 호출을 준다
    "consent_extra": "다시 연 셀(넓힘 · 넘김 · 보충 표본 · 살아 있는 잡에 얹은 다시)의 추정 호출이 동의받은 몫의 여유를 넘었다 — 그 셀 수와"
                     " 비용(review.job.progress.reopened_extra)을 사용자에게 보이고 동의를 받은 뒤에만 risk_job_action(action='resume',"
                     " consent=true) 로 이어 간다. 동의하지 않으면 risk_job_action(action='skip_failed', filter={'state': 'pending'},"
                     " reason=…) 로 그 셀을 넘긴다(여유 안으로 돌아오면 잡이 이어 돈다).",
    "max_calls": "이 잡의 호출 추정 합이 HWAXRISK_REVIEW_MAX_CALLS 를 넘는다 — 동의로는 풀리지 않는다. 동의를 기다리는 셀을"
                 " risk_job_action(action='skip_failed', filter={'state': 'pending'}, reason=…) 로 넘기거나, 운영자가 상한을 올린 뒤"
                 " risk_job_action(action='resume') 으로 재개한다.",
    # Claude 길(X-2) — 판단 LLM 이 잡 주인의 Claude Code 워크플로다
    "external_worker": "잡 주인의 Claude Code 워크플로 hwax-risk-claude 가 과제를 집지 않았거나 답하지 않았다(엔진의 기다림 한도"
                       " EXTERNAL_LLM_WAIT_S · 답 한도 EXTERNAL_LLM_ANSWER_S 를 넘겼다 — 차감은 없다). 잡 주인(반출에 동의한 사람)의"
                       " Claude Code 에서 그 사람의 PAT 로 워크플로 hwax-risk-claude 를 (다시) 돌린 뒤 risk_job_action(action='resume')"
                       " 으로 재개한다 — 시계로 저절로 재개하지 않는다.",
    "external_config": "외부 응답자(Claude) 길의 설정 문제다 — 에이전트 서버가 그 길을 열지 않았거나(EXTERNAL_LLM_ENABLED · 값이 틀려"
                       " 닫힘) 포털 중계가 llm · consent_external · 신원 칸을 엔진에 넘기지 않았다(무엇인지는 message 에 있다). 운영자가"
                       " 고친 뒤 risk_job_action(action='resume') 으로 재개하거나, 잡을 취소하고 llm 없이(GLM) 다시 만든다.",
}
# Claude 길(X-2) — 도는 claude 잡의 길잡이 메모. 셀 호출 · 쟁점 패널 · 요약이 잡 주인의 과제 줄에서 워크플로를 기다린다.
CLAUDE_WORKFLOW_NOTE = ("이 잡은 판단 LLM 이 Claude(외부, 사용자 신고 모델)다 — 엔진 호출이 잡 주인({who})의 과제 줄에서 그 사람의 Claude"
                        " Code 워크플로 hwax-risk-claude 가 집어 답하기를 기다린다. 워크플로를 돌리고 있지 않으면 잡 주인의 Claude Code"
                        " 에서 그 사람의 PAT 로 돌린다(돌지 않으면 기다림 한도 뒤 보류 external_worker 로 멈춘다 — 차감은 없다).")
REVIEW_DISABLED_FIX = ("데이터 디렉터리의 knobs.env 에 HWAXRISK_REVIEW_ENABLED=1 을 적고 앱을 다시 띄운다 — 꺼져 있는 동안 검토 잡은"
                       " 새 선점·새 호출을 내지 않는다(도는 호출은 끝까지 간다).")
REVIEW_LIVE_STATES = ("queued", "running", "paused", "cancelling")
REVIEW_FINALIZED = ("ready", "partial", "blocked")


def _review_hold_fix(code: str | None) -> str:
    if code == "credential":
        return (fix_register_pat() + " 등록한 뒤 risk_job_action(action='resume') 으로 재개한다 — 카드 대조 검토는 사용자 PAT 로만 돌고"
                " 서비스 계정으로 내려가지 않는다.")
    return REVIEW_HOLD_FIX.get(str(code), "잡 error(message)의 까닭을 고친 뒤 risk_job_action(action='resume') 으로 재개한다.")


def _review_start_step(target_key: str) -> dict:
    """검토 잡 걸음 — 범위의 전문가는 사람이 고른다(M2.md 5절 #11 — 길잡이가 채우지 않는다). 동의도 채우지 않는다(SEC-4)."""
    return _step("risk_start_job", {"target_key": target_key, "mode": "reviews", "scope": {"agents": ["<agent_key>", "…"]}},
                 "카드 대조 검토 잡을 세운다 — 범위의 전문가는 facts.review_order(영역마다 영역 안 순위 1~3 — 영역 · 영역 안 순위 ·"
                 " tier · 입력 결손 · 묶음을 얼린 뒤의 카드 수, 전부는 risk_get_coverage(order_offset=0) 가 쪽으로 준다)를 보고 사용자가"
                 " 고른다(scope 를 빼면 로스터 전원 — 입력 결손 전문가도 들고 그 셀은 입력 결손 호출로 닫힌다, M2 파일럿은 영역마다 대표"
                 " 한 명 — 영역 안 순위 1). 범위 밖 셀은 pending 으로 남아 다음 잡이 돌 수 있다. 잡을 만들면"
                 " 호출 수 추정(calls_estimate)이 나오고 HWAXRISK_REVIEW_CONSENT_CALLS 를 넘으면 동의가 필요하다 — 범위와 비용을 사용자에게"
                 " 보이고 확인받은 뒤 부른다." + _CONSENT_WHY)


def _cells_answer(answer, store: Any, ident: identity.Identity, owner: str, target_key: str, project_id: str,
                  coverage: dict, repersist_steps: list[dict], facts: dict, blocked: list[dict], notes: list[str]) -> dict:
    """카드 대조(flow='cells') 대상의 길잡이 — Tier 패널 잡은 받지 않는다(runner.panel_job_gate). 단위가 서 있지 않으면
    `units_unbuildable` 이 막힘이다. 검토 순서(`facts.review_order` — 영역마다 영역 안 순위 1~3 의 영역 · 순위 · tier · 입력 결손 ·
    얼린 묶음의 카드 수, `facts.review_order_page` 가 전체 셈과 전부를 받는 자리)를 늘 싣고(M2.md 5절 #24 · R3B-1), 검토 잡 전이면 risk_start_job(mode='reviews', scope) 걸음을, 검토 잡이 있으면 지켜볼 도구(진행판 review
    칸 · 셀 격자 · 전문가 보고서)와 보류의 막힘·고칠 곳을 준다. `facts.review_job` 은 진행판의 review.job 이다."""
    units_state = coverage["units"]
    review = coverage.get("review") or {}
    order = list(review.get("order") or [])
    job = review.get("job")
    facts["units"] = units_state
    # 영역마다 앞 순위만 싣는다 — 로스터 전원을 실으면 359명 대상에서 이 답이 MCP 결과 상한을 넘는다(R3B-1). 전부는
    # risk_get_coverage(order_offset=0) 쪽이다.
    brief = routes.review_order_brief(order)
    facts["review_order"] = brief["order"]
    facts["review_order_page"] = brief["order_page"]
    facts["review_job"] = routes.mcp_job_brief(job)       # 범위 · 워커는 수와 앞 몇(반대 검토 MEDIUM 12)
    # 완결 표기(캐시)와 사슬 — 지금 도는(없으면 마지막) 쟁점·종합 잡, 마지막 보고서 판의 머리(재설계 M3 S3-5 · 3.11).
    facts["level_label"] = coverage.get("level_label")
    for name in ("stage", "report"):
        if coverage.get(name) is not None:
            facts[name] = coverage[name]
    _reraised_note(store, target_key, notes)
    # 거르기 · 실패 셀 · 입력 결손 — 목록이 아니라 셈이다(359명 대상에서도 답이 짧게, 재설계 M3 C3-8). 진행판 review 칸과 같은 수다.
    flt = review.get("filter") or {}
    if flt:
        facts["filter"] = {k: flt.get(k) for k in ("mode", "approved", "would_filter", "filtered", "audited", "widened", "off")}
        facts["filter"]["audit"] = {k: (flt.get("audit") or {}).get(k) for k in ("risk_miss", "upper95", "floor_met")}
    failed = store.query("SELECT error_code, COUNT(*) AS n FROM rr_review_cells WHERE target_key = ? AND state = 'failed'"
                         " GROUP BY error_code ORDER BY error_code", (target_key,))
    if failed:
        facts["failed_cells"] = {"n": sum(int(r["n"]) for r in failed),
                                 "by_code": {str(r["error_code"] or "unknown"): int(r["n"]) for r in failed}}
    if (review.get("noinput") or {}).get("cells"):
        facts["no_input"] = dict(review["noinput"])
    if units_state.get("status") not in units_module.OPEN_STATUSES:
        blocked.append(_blocked(
            "units_unbuildable", f"이 카드 대조 대상의 검토 단위가 서 있지 않다(빌드 {units_state.get('status')}).",
            f"웹 REST POST /api/targets/{target_key}/units 로 다시 세우거나, 검토 잡이 서기 전이면 risk_open_target 에"
            " flow='panels' 를 주어 패널 방식으로 되돌린다.", units=units_state))
    notes.append("이 대상은 카드 대조(cells) 방식이다 — Tier 패널 잡은 받지 않는다. 검토 잡은 risk_start_job(mode='reviews', scope)"
                 " 하나로 세운다.")
    live = job is not None and job["state"] in REVIEW_LIVE_STATES
    if not config.review_enabled():
        blocked.append(_blocked("review_disabled", "카드 대조 검토가 이 박스에서 꺼져 있다(HWAXRISK_REVIEW_ENABLED) — "
                                + ("검토 잡이 새 호출을 내지 않고 기다린다." if live else "검토 잡을 만들 수 없다."),
                                REVIEW_DISABLED_FIX))
    finalized = [r["agent_key"] for r in order if r.get("state") in REVIEW_FINALIZED]
    # 셀 격자는 로스터 전원 × 단위라(359명 × 60단위면 2만 칸) 거르지 않으면 앞 행이 범위 밖 전문가의 대기 칸이다 — 검토 잡이 있으면
    # 그 잡 범위의 셀로 거르고, 실패한 셀이 있으면 그것만 보는 걸음을 더한다(R3B-12).
    cells_args = {"target_key": target_key, **({"job_id": job["id"]} if job is not None else {})}
    watch = [_step("risk_get_coverage", {"target_key": target_key, "with_seats": False},
                   "진행판의 review 칸 — 셀·전문가 상태, 카드 폭포, 품질 요약, 잡(단계·보류·도는 호출의 마지막 신호).", write=False),
             _step("risk_get_cells", cells_args,
                   "셀 격자 — " + ("이 검토 잡 범위의 " if job is not None else "") + "전문가 × 단위의 상태·판정 수·실패 까닭"
                   "(agent_key·state 로 더 거른다).", write=False)]
    scope_cells = ((review.get("cells") or {}).get("in_scope") or {}) if job is not None else {}
    failed_n = int(((scope_cells.get("by_state") or {}).get("failed")) or 0)
    dispose: list[dict] = []
    if failed_n:
        watch.append(_step("risk_get_cells", {**cells_args, "state": "failed"},
                           f"이 검토 잡 범위에서 실패로 끝난 셀 {failed_n}개와 그 까닭(error_code).", write=False))
        if job["state"] not in REVIEW_LIVE_STATES:
            # 끝난 잡의 실패 셀 — 사람이 처분한다(재설계 M3 C3-4). 다시는 범위를 잡은 검토 잡을 세우고, 넘김은 사유가 필수다.
            dispose = [_step("risk_job_action", {"job_id": job["id"], "action": "retry_failed"},
                             f"실패 셀 {failed_n}개를 다시 연다(까닭을 고친 뒤 — 같은 까닭이면 같은 실패다). 그 셀들로 검토 잡이 선다"
                             " — 호출 추정이 동의 문턱을 넘으면 consent_required 로 돌아온다." + _CONSENT_WHY),
                       _step("risk_job_action", {"job_id": job["id"], "action": "skip_failed", "reason": "<4~300자 사유>"},
                             "다시 돌리지 않을 실패 셀을 사유와 함께 넘긴다 — 그 전문가가 다시 마감되고 보고서에 '넘김 — 사유' 로 남는다.")]
    if finalized:
        names = ", ".join(finalized[:9]) + (" …" if len(finalized) > 9 else "")
        watch.append(_step("risk_get_expert_report", {"target_key": target_key, "agent_key": finalized[0]},
                           f"마감한 전문가 {len(finalized)}명({names})의 보고서 — agent_key 를 바꿔 부른다. part='summary' 부터,"
                           " part='full' 이 전부이고 next_page 로 이어 받는다.", write=False))
    watch.append(_step("risk_next_step", {"project_id": project_id}, "단계·막힘을 다시 본다.", write=False))
    if live:
        # 다시 연 셀 몫이 넘었으면 보류 코드와 상관없이 동의 막힘을 보인다(사람이 멈췄거나 자격 보류가 덮어도 — M3 묶음 검토 M4 · D-52)
        extra = (job.get("progress") or {}).get("reopened_extra") or {}
        if extra.get("hold") and extra["hold"] != job.get("hold_code"):
            blocked.append(_blocked(str(extra["hold"]), review_runner.reopen_hold_message(extra),
                                    _review_hold_fix(extra["hold"]), job_id=job["id"]))
        if job["state"] == "paused":
            code = job.get("hold_code")
            if code == "user":
                return answer("paused", [*repersist_steps, _step(
                    "risk_job_action", {"job_id": job["id"], "action": "resume"},
                    "사람이 멈춘 검토 잡이다 — 재개하면 끊긴 호출부터 차감 없이 이어 돈다."), *watch])
            rule = review_ops.HOLD_CODES.get(str(code))
            blocked.append(_blocked(str(code or "paused"), job.get("error") or f"검토 잡이 보류({code})로 멈췄다.",
                                    _review_hold_fix(code), job_id=job["id"], hold_until=job.get("hold_until")))
            if rule is not None and rule.auto:
                notes.append(f"보류 {code} 는 저절로 재개한다" + (f"(hold_until {job['hold_until']})" if job.get("hold_until")
                                                            else "(조건이 돌아오면)") + ".")
                return answer("paused", [*repersist_steps, *watch])
            return answer("paused", [*repersist_steps, _step(
                "risk_job_action", {"job_id": job["id"], "action": "resume"},
                "blocked 의 fix 를 고친 뒤 재개한다 — 고치지 않고 재개하면 같은 까닭으로 다시 멈춘다."), *watch])
        waiting = job.get("waiting") or {}
        if job.get("llm") == runner.LLM_CLAUDE:
            notes.append(CLAUDE_WORKFLOW_NOTE.format(who=(job.get("consent_external") or {}).get("by") or "동의한 사람"))
        if waiting.get("reason"):
            notes.append(f"검토 잡이 기다린다 — {waiting['reason']}" + (f": {waiting['note']}" if waiting.get("note") else "") + ".")
        if job.get("phase") in REVIEW_PHASE_NOTES:
            notes.append(REVIEW_PHASE_NOTES[job["phase"]])
        return answer("running", [*repersist_steps, *watch])
    stage = coverage.get("stage")
    if stage is not None and stage["state"] in REVIEW_LIVE_STATES:
        return _chain_answer(answer, target_key, project_id, stage, repersist_steps, blocked, notes)
    steps = [*repersist_steps, *dispose]
    if job is not None:
        notes.append(f"마지막 검토 잡 {job['id']} 는 {job['state']} 다" + (f" — {job['error']}" if job.get("error") else "") + ".")
    # 거르기가 꺼졌는데 거른 셀이 남았다(넓힘과 다시 열기 사이에 잡이 죽었거나 취소됐다) — 대기 셀은 0 이라 아래 '남은 셀' 걸음이
    # 서지 않고, 막음 잔여의 확인만 남으면 그 셀은 검토 없이 닫힌다. 아무 범위의 검토 잡이 그 잡 끝 정리로 그 셀을 다시 연다.
    # 진행판의 잔여(coverage.qualifiers)는 사슬 끝에 얼린 사본일 수 있어 원장에서 바로 센다(잔여 표기와 같은 셈).
    flt = review_cells.closure_cells(store, target_key)["filtered"]
    stranded = int(flt.get("n") or 0) if flt.get("off") else 0
    if config.review_enabled() and units_state.get("status") in units_module.OPEN_STATUSES:
        credential, why = review_runner.review_credential(store, None, owner, ident.email)
        if credential is None:
            blocked.append(_blocked("pat_unavailable", f"카드 대조 검토는 사용자 PAT 로만 돈다 — {why}.", fix_register_pat()))
        left = int(store.query_one("SELECT COUNT(*) AS n FROM rr_review_cells WHERE target_key = ? AND state = 'pending'",
                                   (target_key,))["n"] or 0)
        if job is None or left or stranded:
            steps.append(_review_start_step(target_key))
            if job is not None and left:
                notes.append(f"범위 밖으로 남은 셀이 {left}개다 — 범위를 넓혀 새 검토 잡으로 이어 돈다.")
            if stranded:
                notes.append(f"거르기가 꺼졌는데(넓힌 영역 셋 이상) 거른 셀 {stranded}개가 검토 없이 남았다 — 검토 잡을 하나"
                             " 돌리면(범위는 아무것이나) 그 잡의 끝 정리가 그 셀을 다시 열어 본다. 잔여 '거름' 을 확인으로 닫으면 그"
                             " 셀은 검토 없이 닫힌다.")
        elif stage is None and job["state"] == "completed" and not _chain_marked(store, job["id"]):
            steps.append(_pre_m3_chain_step(target_key, job["id"], notes))
    if job is None:
        steps.append(_step("risk_get_units", {"target_key": target_key},
                           "검토 단위 목록(전문가가 카드로 대조할 변경 묶음).", write=False))
    report = coverage.get("report")
    if report is not None:
        steps.append(_step("risk_get_report", {"target_key": target_key, "part": "summary"},
                           f"종합 보고서 v{report['version_no']}({report['trigger']}) — 완결 표기·잔여·수·쟁점 결과. part='full'"
                           " 이 전부이고 next_page 로 이어 받는다.", write=False))
        _code_only_notes(store, target_key, notes)
    if stage is not None:
        # 사슬이 끝났다(살아 있는 쟁점·종합 잡 없음) — 막음 잔여는 사람이 확인해야 다음 레벨로 오른다(MCP 경로의 확인은 없다).
        pending = [q for q in coverage.get("qualifiers") or () if q.get("blocking") and not q.get("acked")]
        if pending:
            blocked.append(_blocked(
                "residual_unacked", f"막음 잔여 {len(pending)}종이 확인을 기다린다 — {' · '.join(q['label'] for q in pending)}.",
                "웹 화면에서 소유자·관리자가 확인한다(사유 필수) — 잔여와 basis_hash 는 REST GET"
                f" /api/targets/{target_key}/closure 가 준다. Claude 경로의 확인은 없다.",
                items=[q["item"] for q in pending]))
    return answer("done" if job is not None and job["state"] == "completed" and not stranded else "review", [*steps, *watch])


# 검토 잡의 단계(진행판 phase)마다 길잡이가 덧붙이는 말 — live 는 근거 꾸러미 실호출(B 층, 재설계 M3 C3-12)이다.
REVIEW_PHASE_NOTES = {
    "live": "검토 잡이 근거 꾸러미 실호출(B 층) 단계다 — 단위마다 실데이터를 얼리는 중이고, 끝나면 카드 묶음 · 셀 호출이 선다.",
}


def _chain_answer(answer, target_key: str, project_id: str, stage: dict, repersist_steps: list[dict], blocked: list[dict],
                  notes: list[str]) -> dict:
    """사슬 단계(S3-5)가 살아 있는 cells 대상의 길잡이 — 쟁점 잡이면 risk_get_issues, 종합 잡이면 진행판을 지켜본다. 멈췄으면 재개가
    맨 앞이다(앱 재기동으로 멈춘 잡은 M4 전에는 저절로 재개하지 않는다). 자격이 없어 집히지 않는 잡은 그 막힘을 준다."""
    mode = stage["mode"]
    what = ("쟁점 잡(쟁점 패널을 한 줄로 — 웹 러너가 돈다)" if mode == "issues"
            else "종합 잡(영역 요약 → 과제 종합 → 보고서 판)")
    watch = ([_step("risk_get_issues", {"target_key": target_key},
                    "쟁점 목록 — 상태 · 등급 · 결과(유지 · 하향 · 상향 · 기각 · 불명)와 원래 분포.", write=False)]
             if mode == "issues" else
             [_step("risk_get_coverage", {"target_key": target_key, "with_seats": False},
                    "진행판 — 지금 도는 사슬 단계(stage) · 마지막 보고서 판(report) · 완결 표기.", write=False)])
    watch.append(_step("risk_next_step", {"project_id": project_id}, "단계·막힘을 다시 본다.", write=False))
    error = str(stage.get("error") or "")
    if error.startswith("pat_unavailable"):
        blocked.append(_blocked("pat_unavailable", f"{what} {stage['job_id']} 를 돌릴 사용자 PAT 가 없다 — {error}",
                                fix_register_pat() + " 등록하면 러너가 그 잡을 이어 집는다.", job_id=stage["job_id"]))
    if stage["state"] == "paused":
        hold = stage.get("hold_code")
        blocked.append(_blocked("chain_paused", error or f"{what} 이 멈췄다.",
                                REVIEW_HOLD_FIX[hold] if hold in ("external_worker", "external_config") else
                                "까닭을 고친 뒤 risk_job_action(action='resume') 으로 재개한다 — 앱 재기동으로 멈춘 잡은 M4 전에는"
                                " 저절로 재개하지 않는다(결과가 저장된 패널은 다시 저장이 먼저다).", job_id=stage["job_id"],
                                hold_code=hold, pause_reason=stage.get("pause_reason")))
        return answer(mode, [*repersist_steps, _step("risk_job_action", {"job_id": stage["job_id"], "action": "resume"},
                                                     f"멈춘 {what} 을 재개한다."), *watch])
    if stage.get("llm") == runner.LLM_CLAUDE and stage["state"] in ("queued", "running"):
        notes.append(CLAUDE_WORKFLOW_NOTE.format(who=(stage.get("consent_external") or {}).get("by") or "동의한 사람"))
    if stage.get("advice") == "issue_yield_low":
        notes.append("최근 쟁점 패널 다섯이 전부 기각·불명이다(issue_yield_low) — 남은 쟁점을 계속 돌릴지 사람이 정한다(멈추려면"
                     " risk_job_action(action='pause')).")
    notes.append(f"{what} {stage['job_id']} 가 {stage['state']} 다 — 끝나면 사슬이 다음 단계(쟁점 → 종합 → 보고서 판)를 저절로 세운다.")
    return answer(mode, [*repersist_steps, *watch])


def _chain_marked(store: Any, job_id: str) -> bool:
    from app import chain  # noqa: PLC0415 — chain 은 종합·쟁점을 거쳐 무겁다.

    return chain.chain_marked(store, job_id)


def _pre_m3_chain_step(target_key: str, job_id: str, notes: list[str]) -> dict:
    """M2 코드가 세운 검토 잡(사슬 표지 없음) 뒤에는 쟁점 → 종합이 저절로 서지 않는다(review1 M8 — 조정자 결정: 사람이 길잡이에서
    시작한다). 검토 잡을 한 번 세우면 셀이 다 닫혀 있어 검토 호출 없이 곧바로 끝나고, 그 잡(표지가 있다)의 끝에서 사슬이 선다."""
    notes.append(f"마지막 검토 잡 {job_id} 는 M2 시절 잡이라(사슬 표지 없음) 쟁점 → 종합이 저절로 서지 않았다 — 이어 돌리려면 사람이"
                 " 아래 risk_start_job 걸음으로 시작한다. 종합만 다시 내려면 웹 화면이나 REST POST"
                 f" /api/targets/{target_key}/report {{refresh_summaries:true}} 다.")
    return _step("risk_start_job", {"target_key": target_key, "mode": "reviews"},
                 "검토 잡을 한 번 세워 사슬을 시작한다 — 셀이 다 닫혀 있어 검토 호출 없이 곧바로 끝나고, 그 끝에서 쟁점 선정 → 쟁점 패널 →"
                 " 종합 → 보고서 판이 저절로 선다. 쟁점 패널 · 영역 요약은 엔진 호출이 든다 — 사용자에게 보이고 확인받은 뒤 부른다.")


def _reraised_note(store: Any, target_key: str, notes: list[str]) -> None:
    """패널이 판정한 뒤 근거가 바뀌었는데 상한에 자리가 없어 다시 돌지 못한 결과 쟁점(review1 H3 — 조정자 결정) — 표기와 다시 올리는
    길(사람의 결정은 상한 밖이어도 된다)과 넘기는 길(완결 잔여 issues_reraised 확인)."""
    from app import registry  # noqa: PLC0415 — registry 는 무겁다.

    rows = store.query("SELECT issue_id FROM rr_issues WHERE target_key = ? AND reraised_json IS NOT NULL"
                       " AND state IN ('resolved', 'inconclusive') ORDER BY issue_id", (target_key,))
    if not rows:
        return
    ids = [r["issue_id"] for r in rows]
    shown = ", ".join(ids[:10]) + (f" 외 {len(ids) - 10}건" if len(ids) > 10 else "")
    notes.append(f"쟁점 {len(ids)}건 — {registry.REARGUE_LABEL}(상한에 자리가 없어 다시 돌지 않았다): {shown}. 다시 토의하려면 웹"
                 " 화면이나 REST PUT /api/issues/<issue_id> {action:'queue', reason} 로 올린다(사람의 결정은 상한 밖이어도 된다)."
                 " 넘기려면 완결 잔여 issues_reraised 를 소유자·관리자가 확인한다.")


def _code_only_notes(store: Any, target_key: str, notes: list[str]) -> None:
    """서술 없이 닫힌 요약(code_only — 행 0 인 영역은 빼고)의 까닭을 한 줄로."""
    from app import synth  # noqa: PLC0415 — synth 는 등록부·완결을 거쳐 무겁다.

    held = [f"{r['scope_key'] if r['scope_kind'] == 'domain' else '과제 종합'} {r['state_reason']}"
            for r in synth.latest_summaries(store, target_key)
            if r["state"] == "code_only" and r["state_reason"] != "no_rows"]
    if held:
        notes.append(f"서술 없이 표만 선 요약 {len(held)}건 — " + " · ".join(held) + "(까닭은 보고서 그 쪽의 '서술 없음' 에 있다).")
