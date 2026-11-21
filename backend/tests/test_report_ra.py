# 종합 보고서 → Report Archive 초안의 문 — 기본 꺼짐 · 그 사람의 자격으로만 · 한 판에 초안 하나 · 쪽 나눔 · 이어 보내기(가짜 게이트웨이, 실 네트워크 0)
"""사용자 결정 2026-11-21(문만 짓고 기본은 끈다 — docs/ra-report-draft.md).

dev 에는 RA 가 떠 있지 않다. 가짜는 게이트웨이 MCP(호출 별칭 `reportarchive_<도구>`) 뒤의 RA 보고서 초안 도구 둘이고, 답 꼴은 RA
`mcp_server/server.py`(create_report_draft · update_report_draft)와 `reports/routes.py`(POST · PATCH /api/reports/…/ai-draft)를 읽어 그대로
흉내 낸다(v0.186.3) — 만들기 답 `{report_id, title, page_count, phase, warnings, url}`(+ 태그 안내 next_steps), 미리보기 답
`{dry_run, title, page_count, pages, warnings, note}`, 고치기 답 `{report, warnings, url, mounted_to}`, 거절은 성공 답 안의 `{error}`.
"""
from __future__ import annotations

import dataclasses
import gzip
import json

import httpx
import pytest

import app.mcp_server as srv
from app import common, config, entry, export, identity, ra_client, registry, report_ra, routes, synth
from app.errors import AppError
from tests import factories
from tests.synth import fake_review_engine as fre
from tests.synth import review_rig as rig
from tests.synth.fake_review_engine import FakeReviewEngine

OWNER = factories.OWNER
EDITOR = "editor@example.com"
BOX_RW = "box-write-pat-must-never-carry-a-report"
BOX_READ = "box-read-pat-must-never-carry-a-report"
TARGET = "snap:" + "a" * 32
ALIAS = ra_client.GATEWAY_ALIAS_PREFIX
CREATE, UPDATE = ALIAS + "create_report_draft", ALIAS + "update_report_draft"


# ---------------------------------------------------------------- 가짜 — 게이트웨이 뒤의 RA 보고서 초안 도구 둘
class FakeRaGateway:
    BLOCK_IDS = ("background", "results", "recommendation", "minutes")
    ITEM_MAX = 2000                          # RA rich_text 항목 상한 — 넘으면 보고서 전체를 거절한다

    def __init__(self, *, templates=(("deliberation", 1),), block_ids=BLOCK_IDS) -> None:
        self.templates = set(templates)
        self.block_ids = tuple(block_ids)
        self.read_only: set[str] = set()     # 읽기 전용 토큰 — 게이트웨이가 조회가 아닌 도구를 거절한다
        self.calls: list[dict] = []          # {tool, args, auth}
        self.reports: dict[int, dict] = {}
        self.fail: list[dict] = []           # 한 번 쓰고 버리는 실패 주입 {tool, page?, dry_run?, kind: gateway|ra|drop_id}
        self._next_id = 58

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))

    def named(self, tool: str) -> list[dict]:
        return [c for c in self.calls if c["tool"] == tool]

    def _ok(self, data) -> httpx.Response:
        result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "structuredContent": data}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    @staticmethod
    def _refuse(text: str) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {
            "isError": True, "content": [{"type": "text", "text": text}]}})

    def _take(self, tool: str, args: dict) -> dict | None:
        for i, rule in enumerate(self.fail):
            if rule["tool"] == tool and rule.get("page", args.get("page")) == args.get("page") \
                    and bool(rule.get("dry_run", args.get("dry_run", False))) == bool(args.get("dry_run", False)):
                return self.fail.pop(i)
        return None

    def _normalize(self, blocks: dict) -> tuple[dict, list[str], str | None]:
        kept, warnings = {}, []
        for block_id, items in (blocks or {}).items():
            if block_id not in self.block_ids:
                warnings.append(f"템플릿에 없는 block_id '{block_id}' — 건너뜀")
                continue
            if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
                warnings.append(f"{block_id}: 'rich_text' content 형식 불일치 — 건너뜀")
                continue
            if any(len(i) > self.ITEM_MAX for i in items):
                return {}, [], "Content invalid — rich_text 항목이 2000자를 넘습니다"
            kept[block_id] = list(items)
        return kept, warnings, None

    def handler(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        if payload["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}, headers={"mcp-session-id": "ra"})
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        tool, args = payload["params"]["name"], payload["params"]["arguments"]
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.calls.append({"tool": tool, "args": args, "auth": token})
        if tool not in (CREATE, UPDATE):
            return self._refuse(f"unknown tool: {tool}")
        if token in self.read_only:
            return self._refuse(f"read_only: '{tool}' — 읽기 전용 토큰(read-only — scopes 에 read 만)은 조회 도구만 부른다.")
        rule = self._take(tool, args)
        if rule is not None and rule["kind"] == "gateway":
            return self._refuse("백엔드 reportarchive 호출 실패: upstream timeout")
        if rule is not None and rule["kind"] == "ra":
            return self._ok({"error": rule.get("text", "Internal server error")})
        return self._ok(self._create(args, token, rule) if tool == CREATE else self._update(args, token))

    def _create(self, args: dict, token: str, rule: dict | None) -> dict:
        if (args["template_id"], args["template_version"]) not in self.templates:
            return {"error": f"Template not found or not visible to this account: {args['template_id']}@{args['template_version']}"}
        kept, warnings, error = self._normalize(args.get("blocks") or {})
        if error:
            return {"error": error}
        if args.get("dry_run"):
            return {"dry_run": True, "title": args["title"], "page_count": 1, "pages": [{"page": 1, "blocks": sorted(kept)}],
                    "warnings": warnings, "note": "만들지 않았습니다. 그대로 생성하려면 dry_run 없이 다시 호출하세요."}
        report_id = self._next_id
        self._next_id += 1
        self.reports[report_id] = {"owner": token, "title": args["title"], "pages": [kept], "tags": args.get("tags"),
                                   "template": (args["template_id"], args["template_version"])}
        out = {"report_id": report_id, "title": args["title"], "page_count": 1, "phase": "drafting", "warnings": warnings,
               "url": f"/w/personal-7/reports/{report_id}",
               "next_steps": [f"이 보고서엔 **기준정보 태그가 없다**. `suggest_report_tags({report_id})` 로 후보를 받아라."]}
        if rule is not None and rule["kind"] == "drop_id":          # 번호를 읽을 수 없는 답 — 초안은 생겼다
            out.pop("report_id")
            out.pop("url")
        return out

    def _update(self, args: dict, token: str) -> dict:
        report = self.reports.get(args["report_id"])
        if report is None:
            return {"error": f"Report not found: {args['report_id']}"}
        if report["owner"] != token:
            return {"error": "이 보고서를 AI로 수정할 권한이 없습니다."}
        kept, warnings, error = self._normalize(args.get("blocks") or {})
        if error:
            return {"error": error}
        index, pages = int(args.get("page", 1)) - 1, report["pages"]
        if index > len(pages):
            return {"error": f"page {index + 1}: 이 보고서엔 {len(pages)}쪽뿐입니다 (이어서 추가하려면 page={len(pages) + 1})."}
        if index == len(pages):
            if not kept:
                return {"error": "추가할 페이지 내용이 없습니다(blocks/extra_blocks 중 하나 필요)."}
            pages.append(kept)
        else:
            pages[index] = {**pages[index], **kept}
        return {"report": {"id": args["report_id"], "title": report["title"], "pages": [{"content": p} for p in pages]},
                "warnings": warnings, "url": f"/w/personal-7/reports/{args['report_id']}", "mounted_to": []}


# ---------------------------------------------------------------- 원장 씨앗 — 조직 공개 과제의 대상과 보고서 판 하나
def _pages(n_pages: int = 3) -> list[dict]:
    first = {"background": ["# 리스크 심사 보고서 v1 [C2] — 대상", "- 완결: C2"], "results": ["## 주의 A 1건", "- 간극이 좁아졌다"],
             "recommendation": ["## 판정 후보: conditional"], "minutes": ["## 쟁점 패널"]}
    pages = [{"page_no": 1, "kind": "summary", "title": "본문", "blocks": first}]
    for n in range(2, n_pages + 1):
        pages.append({"page_no": n, "kind": "domain", "title": f"영역 {n}",
                      "blocks": {"background": [], "results": [f"## 영역 {n}", f"- 영역 {n} 의 행"], "recommendation": [],
                                 "minutes": []}})
    return pages


def _seed(store, *, pages: list[dict] | None = None, code: str = "RAQ 1", org: bool = True, version_no: int = 1,
          level_label: str = "C2 · 잔여 1", title_head: str = "") -> str:
    """대상 하나와 그 보고서 판 — 생산자(synth.assemble_report)가 쓰는 칸 그대로. report_uid 를 돌려준다."""
    project = store.query_one("SELECT id FROM rr_projects WHERE owner_sub = ? AND code = ?", (OWNER, code))
    project_id = project["id"] if project is not None else factories.make_project(store, code=code)
    if org:
        store.execute("UPDATE rr_projects SET mcp_visibility = 'org' WHERE id = ?", (project_id,))
    if store.query_one("SELECT 1 FROM rr_targets WHERE target_key = ?", (TARGET,)) is None:
        store.execute(
            "INSERT INTO rr_targets(target_key, owner_sub, kind, ref_id, project_id, ir_hash, external_sync_json, flow, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (TARGET, OWNER, "snap", "a" * 32, project_id, "h", common.canonical_json(ra_client.empty_sync()), "cells", 1, 1))
    pages = _pages() if pages is None else pages
    uid = f"rp-{version_no:016d}"
    store.execute(
        "INSERT INTO rr_reports(report_uid, target_key, owner_sub, version_no, trigger, flow, level, level_label, narrative_state,"
        " title, counts_json, closure_hash, cells_hash, registry_hash, summary_ids_json, pages_gz, pages_n, content_hash, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (uid, TARGET, OWNER, version_no, "manual", "cells", "C2", level_label, "none",
         f"{title_head}리스크 심사 보고서 v{version_no} [{level_label}] — {TARGET}", "{}", "c", "h", "r", "[]",
         gzip.compress(common.canonical_json(pages).encode("utf-8"), mtime=0), len(pages), f"hash-{version_no}", 100))
    return uid


def _pat(store, email: str, *, scopes: list[str] | None = None, life_s: int = 30 * 86400) -> str:
    """웹 설정 화면이 남기는 것과 같은 자격 행 — 그 사람의 포털 PAT 원문을 돌려준다."""
    token = f"pat-of-{email}"
    store.upsert_credential(email, identity.encrypt_pat(token).decode("ascii"), "sub", email, "[]",
                            common.now_epoch() + life_s, pat_scopes_json=json.dumps(scopes if scopes is not None else ["read", "write"]),
                            pat_jti=f"jti-{email}")
    return token


def _row(store, uid: str) -> dict:
    return dict(store.query_one(
        "SELECT ra_state, ra_report_id, ra_url, ra_pages_sent, ra_pages_total, ra_template, ra_by, ra_at, ra_error FROM rr_reports"
        " WHERE report_uid = ?", (uid,)))


@pytest.fixture
def world(risk_store, monkeypatch, tmp_path):
    """문을 켠 박스 — 박스 비밀에는 쓰기 PAT 와 읽기 PAT 가 둘 다 있다(그것으로 보고서가 나가면 안 된다). 게이트웨이는 가짜다."""
    monkeypatch.setattr(routes, "get_store", lambda: risk_store)
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, data_dir=tmp_path, risk_ra_report_draft=True,
                                                                gateway_mcp="https://gw.test/mcp"))
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"HWAXRISK_PORTAL_PAT={BOX_READ}\nHWAXRISK_PORTAL_PAT_RW={BOX_RW}\n", encoding="utf-8")
    secrets.chmod(0o600)
    fake = FakeRaGateway()
    monkeypatch.setattr(ra_client, "http_client", lambda **_kwargs: fake.client())

    def blocked(*_args, **_kwargs):
        raise AssertionError("이 시험은 외부 호출을 하지 않는다.")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    return {"store": risk_store, "fake": fake, "monkeypatch": monkeypatch}


def _send(target_key: str = TARGET, *, email: str = OWNER, version: int | None = None) -> dict:
    return routes.post_report_ra_draft(target_key, routes.RaDraftBody(version=version), ident=factories.ident(email))


def _refused(target_key: str = TARGET, **kwargs) -> AppError:
    with pytest.raises(AppError) as raised:
        _send(target_key, **kwargs)
    return raised.value


# ---------------------------------------------------------------- 스위치 — 기본 꺼짐
def test_the_door_is_off_by_default_and_then_nothing_changes(risk_store, monkeypatch, tmp_path):
    """기본값에서 문은 닫혀 있다 — REST 는 409 ra_report_off(게이트웨이에 아무것도 안 나간다), MCP 도구는 목록에 없고, 보고서 읽기 답에
    ra 칸이 없다(종전 답 그대로). 자격이 다 있어도 그렇다."""
    assert config.Settings.__dataclass_fields__["risk_ra_report_draft"].default is False
    assert config.ra_report_draft_enabled() is False and config.ra_report_template() == ("deliberation", 1)
    monkeypatch.setattr(routes, "get_store", lambda: risk_store)
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, data_dir=tmp_path))
    fake = FakeRaGateway()
    monkeypatch.setattr(ra_client, "http_client", lambda **_kwargs: fake.client())
    uid = _seed(risk_store)
    _pat(risk_store, OWNER)

    off = _refused()
    assert (off.code, off.http_status) == ("ra_report_off", 409) and "HWAXRISK_RA_REPORT_DRAFT" in off.message
    assert fake.calls == [] and _row(risk_store, uid)["ra_state"] is None
    assert "ra" not in routes.report_payload(TARGET, owner_sub=OWNER)
    assert "risk_report_to_ra" not in srv.switched_tools(config.settings)
    # 켜면 읽기 답에 ra 칸이 선다(보낸 적 없으면 null) — 화면이 단추의 상태를 정한다.
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, risk_ra_report_draft=True))
    assert routes.report_payload(TARGET, owner_sub=OWNER)["ra"] is None
    assert srv.switched_tools(config.settings) == ["risk_report_to_ra"]


def test_the_mcp_tool_is_listed_only_when_the_switch_is_on_and_passes_the_delegate_door(world, monkeypatch):
    """MCP 도구는 켠 박스에서만 등록된다(꺼진 박스의 tools/list 는 종전과 같다 — tests/test_mcp_tools 의 TOOL_NAMES). 쓰기 도구라 위임으로
    확인된 사람만 부른다 — 박스 신원 · 접힌 신원은 delegation_required 다."""
    import asyncio

    from mcp.server.fastmcp import FastMCP

    assert "risk_report_to_ra" not in {t.name for t in asyncio.run(srv.mcp.list_tools())}     # 이 프로세스는 꺼진 채 떴다
    fresh = FastMCP("switched")
    assert srv.register_switched_tools(fresh, config.settings) == ["risk_report_to_ra"]
    tool = {t.name: t for t in asyncio.run(fresh.list_tools())}["risk_report_to_ra"]
    assert set(tool.inputSchema["properties"]) == {"target_key", "version"}
    assert all(p.get("description") for p in tool.inputSchema["properties"].values())
    assert srv.register_switched_tools(FastMCP("off"), dataclasses.replace(config.settings, risk_ra_report_draft=False)) == []

    uid = _seed(world["store"])
    token = _pat(world["store"], OWNER)
    with pytest.raises(AppError) as plain:
        entry.report_to_ra(factories.ident(OWNER), target_key=TARGET)
    assert plain.value.code == "delegation_required" and world["fake"].calls == []
    factories.act_as_delegate(monkeypatch, OWNER)
    out = asyncio.run(srv.risk_report_to_ra(TARGET))
    assert out["ra"]["state"] == "sent" and out["created"] is True and out["web"]["target"]
    assert {c["auth"] for c in world["fake"].calls} == {token}
    audit = world["store"].query_one("SELECT channel, actor, actor_verified FROM rr_audit WHERE action = 'report.ra_draft'")
    assert dict(audit) == {"channel": "mcp", "actor": OWNER, "actor_verified": 0}
    assert _row(world["store"], uid)["ra_by"] == OWNER


# ---------------------------------------------------------------- 자격 — 그 사람의 것만
def test_without_the_persons_own_credential_nothing_is_sent_and_the_reason_is_said(world):
    """박스에 쓰기 PAT 가 있어도 그것으로 보내지 않는다(사람 자격 — 서비스 계정으로 내려가지 않는다). 그 사람의 등록 PAT 가 없으면
    409 ra_pat_absent, 읽기 전용이면 409 ra_pat_read_only 이고 게이트웨이에 아무것도 나가지 않는다. 원장도 그대로다."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store)
    absent = _refused()
    assert (absent.code, absent.http_status) == ("ra_pat_absent", 409) and "서비스" in absent.message
    _pat(store, OWNER, scopes=["read"])
    read_only = _refused()
    assert (read_only.code, read_only.http_status) == ("ra_pat_read_only", 409)
    assert "HWAXRISK_PAT_REQUIRE_READ_ONLY" in read_only.message
    _pat(store, OWNER, life_s=60)                                   # 곧 끝나는 PAT 도 없는 것과 같다
    assert _refused().code == "ra_pat_absent"
    assert fake.calls == [] and _row(store, uid) == dict.fromkeys(_row(store, uid))
    assert store.query_one("SELECT COUNT(*) AS n FROM rr_audit WHERE action = 'report.ra_draft'")["n"] == 0


def test_a_gateway_read_only_refusal_is_the_same_reason_and_leaves_no_claim(world):
    """등록 때의 scopes 를 모르는 옛 자격 행(빈 목록)은 미리 가르지 못한다 — 게이트웨이의 읽기 전용 거절(read_only:)을 같은 까닭으로 말하고
    원장을 보낸 적 없는 상태로 돌린다(곧바로 다시 부를 수 있다)."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store)
    token = _pat(store, OWNER, scopes=[])
    fake.read_only.add(token)
    refused = _refused()
    assert (refused.code, refused.http_status) == ("ra_pat_read_only", 409) and refused.detail["reason"] == "read_only"
    row = _row(store, uid)
    assert row["ra_state"] is None and row["ra_report_id"] is None and row["ra_error"].startswith("read_only:")
    assert fake.reports == {} and [c["tool"] for c in fake.calls] == [CREATE] and fake.calls[0]["args"]["dry_run"] is True


def test_every_call_carries_only_the_callers_own_pat(world):
    """나간 호출의 Authorization 은 전부 부른 사람의 포털 PAT 다 — 박스 쓰기 · 읽기 PAT 도, 과제 주인의 PAT 도 아니다(편집자가 부르면
    편집자의 것). 부른 도구는 초안 만들기 · 고치기 둘뿐이다 — 태그 달기 · 게시는 사람 확인이 필요한 부류라 부르지 않는다."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store)
    _pat(store, OWNER)
    editor_token = _pat(store, EDITOR)
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (TARGET,))["project_id"]
    routes.put_members(project_id, routes.MembersBody(members=[routes.MemberItem(email=EDITOR, role="editor")]),
                       ident=factories.ident(OWNER))
    out = _send(email=EDITOR)
    assert out["ra"]["by"] == EDITOR and _row(store, uid)["ra_by"] == EDITOR
    assert {c["auth"] for c in fake.calls} == {editor_token}
    assert {c["tool"] for c in fake.calls} == {CREATE, UPDATE}
    assert fake.reports[out["ra"]["report_id"]]["owner"] == editor_token
    sent = json.dumps([c["args"] for c in fake.calls], ensure_ascii=False)
    assert "entity_ids" not in sent and "boards" not in sent and "publish" not in sent


def test_a_viewer_or_a_stranger_cannot_send(world):
    store, fake = world["store"], world["fake"]
    _seed(store)
    _pat(store, EDITOR)
    assert _refused(email=EDITOR).http_status == 404                 # 구성원이 아니면 없는 대상과 같다
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (TARGET,))["project_id"]
    routes.put_members(project_id, routes.MembersBody(members=[routes.MemberItem(email=EDITOR, role="viewer")]),
                       ident=factories.ident(OWNER))
    assert (_refused(email=EDITOR).code, fake.calls) == ("role_insufficient", [])


# ---------------------------------------------------------------- 보내기 — 미리보기 · 만들기 · 쪽 잇기 · 원장
def test_a_send_previews_creates_page_one_then_adds_the_rest_and_writes_the_ledger(world):
    """첫 호출은 미리보기(dry_run)로 경고를 본 뒤 1쪽으로 초안을 만들고 2쪽부터 차례로 붙인다. 원장(rr_reports.ra_*)에 초안 번호 · 주소 ·
    보낸 쪽 수 · 템플릿 · 보낸 사람이 남고, 감사 한 줄이 선다. 답은 원장 그대로다."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store)
    token = _pat(store, OWNER)
    out = _send(version=1)

    assert [(c["tool"], c["args"].get("dry_run", False), c["args"].get("page")) for c in fake.calls] == [
        (CREATE, True, None), (CREATE, False, None), (UPDATE, False, 2), (UPDATE, False, 3)]
    created = fake.named(CREATE)[1]["args"]
    assert (created["template_id"], created["template_version"]) == ("deliberation", 1)
    assert created["tags"] == ["리스크심사", "종합보고서", f"hwax:target:{TARGET}"]
    assert set(created) == {"template_id", "template_version", "title", "blocks", "tags"}
    report_id = out["ra"]["report_id"]
    assert fake.reports[report_id]["pages"] == report_ra.ra_pages(_pages()) and len(fake.reports) == 1
    assert out == {"target_key": TARGET, "report_uid": uid, "version": 1, "created": True, "warnings": [],
                   "ra": {"state": "sent", "report_id": report_id, "url": f"/w/personal-7/reports/{report_id}", "pages_sent": 3,
                          "pages_total": 3, "template": "deliberation@1", "by": OWNER, "at": out["ra"]["at"], "error": None}}
    assert _row(store, uid) == {"ra_state": "sent", "ra_report_id": report_id, "ra_url": f"/w/personal-7/reports/{report_id}",
                                "ra_pages_sent": 3, "ra_pages_total": 3, "ra_template": "deliberation@1", "ra_by": OWNER,
                                "ra_at": out["ra"]["at"], "ra_error": None}
    audit = [dict(r) for r in store.query("SELECT scope, subject_id, actor, channel, actor_verified, after_json FROM rr_audit"
                                          " WHERE action = 'report.ra_draft'")]
    assert len(audit) == 1 and (audit[0]["scope"], audit[0]["subject_id"], audit[0]["actor"]) == ("target", TARGET, OWNER)
    assert json.loads(audit[0]["after_json"]) == {"report_uid": uid, "version": 1, "ra_report_id": report_id, "state": "sent",
                                                  "pages_sent": 3, "pages_total": 3, "template": "deliberation@1"}
    assert token not in json.dumps(out) and token not in json.dumps(audit, ensure_ascii=False)
    assert routes.report_payload(TARGET, owner_sub=OWNER)["ra"] == out["ra"]


def test_the_same_report_is_never_drafted_twice(world):
    """같은 판을 다시 보내라고 하면 원장의 초안 번호를 돌려줄 뿐 아무것도 부르지 않는다(created false · 감사 줄 없음). 자격이 없는 사람이
    불러도 번호는 본다 — 누가 만들었는지와 함께(초안은 만든 사람의 RA 개인 공간에 있다)."""
    store, fake = world["store"], world["fake"]
    _seed(store)
    _pat(store, OWNER)
    first = _send()
    n_calls = len(fake.calls)
    again = _send()
    assert again == {**first, "created": False} and len(fake.calls) == n_calls and len(fake.reports) == 1
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (TARGET,))["project_id"]
    routes.put_members(project_id, routes.MembersBody(members=[routes.MemberItem(email=EDITOR, role="editor")]),
                       ident=factories.ident(OWNER))
    other = _send(email=EDITOR)                                      # 등록한 PAT 가 없는 편집자
    assert other["ra"] == first["ra"] and other["created"] is False and len(fake.calls) == n_calls
    assert store.query_one("SELECT COUNT(*) AS n FROM rr_audit WHERE action = 'report.ra_draft'")["n"] == 1


def test_a_new_version_gets_its_own_draft_and_a_moved_version_is_409(world):
    store, fake = world["store"], world["fake"]
    _seed(store)
    _pat(store, OWNER)
    first = _send()
    _seed(store, version_no=2)
    moved = _refused(version=1)
    assert (moved.code, moved.http_status) == ("report_version_moved", 409)
    second = _send(version=2)
    assert second["version"] == 2 and second["created"] is True and second["ra"]["report_id"] != first["ra"]["report_id"]
    assert len(fake.reports) == 2


def test_long_items_are_split_and_a_crowded_block_spills_onto_more_pages_without_losing_text(world):
    """RA 는 항목 하나가 2,000자를 넘으면 보고서 전체를 거절한다 — 항목은 1,900자에서 나누고(줄 경계 먼저), 블록 하나에 한 쪽 180개까지만
    실어 넘치면 다음 쪽으로 넘긴다. 빈 블록은 싣지 않는다. 블록마다 실린 글을 차례로 이으면 원문과 같다(버리는 글이 없다)."""
    store, fake = world["store"], world["fake"]
    long_line = "가" * 4100                                           # 한 줄이 상한을 넘는다 — 그 줄만 자른다
    many = [f"- 전문가 {i:03d} 의 색인 줄" for i in range(400)]
    pages = [{"page_no": 1, "kind": "summary", "title": "본문",
              "blocks": {"background": ["머리", long_line, "   "], "results": ["첫 줄\n둘째 줄"], "recommendation": [], "minutes": many}},
             {"page_no": 2, "kind": "domain", "title": "빈 쪽", "blocks": {b: [] for b in synth.BLOCKS}}]
    _seed(store, pages=pages)
    _pat(store, OWNER)
    out = _send()

    sent = fake.reports[out["ra"]["report_id"]]["pages"]
    assert sent == report_ra.ra_pages(pages) and out["ra"]["pages_total"] == len(sent) == 3
    assert all(len(item) <= registry.RICH_TEXT_LIMIT for page in sent for items in page.values() for item in items)
    assert all(0 < len(items) <= report_ra.ITEMS_PER_BLOCK == 180 for page in sent for items in page.values())
    assert [sorted(page) for page in sent] == [["background", "minutes", "results"], ["minutes"], ["minutes"]]
    assert "".join(i for page in sent for i in page.get("background", ())) == "머리" + long_line
    assert [i for page in sent for i in page.get("minutes", ())] == many
    assert sent[0]["results"] == ["첫 줄\n둘째 줄"]


def test_the_template_is_the_boxs_setting(world, monkeypatch):
    """템플릿 id · 판은 박스 설정이다(HWAXRISK_RA_REPORT_TEMPLATE · _VERSION — 박스가 RA 에 스스로 등록한 형식으로 바꾼다)."""
    store, fake = world["store"], world["fake"]
    fake.templates = {("sys.hwax.deliberation", 3)}
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, risk_ra_report_template="sys.hwax.deliberation", risk_ra_report_template_version=3))
    uid = _seed(store)
    _pat(store, OWNER)
    out = _send()
    assert out["ra"]["template"] == "sys.hwax.deliberation@3" == _row(store, uid)["ra_template"]
    assert {(c["args"]["template_id"], c["args"]["template_version"]) for c in fake.named(CREATE)} == {("sys.hwax.deliberation", 3)}


def test_the_template_knob_is_read_from_the_box_and_a_bad_name_stops_the_boot(tmp_path):
    values, sources = config.load_review_knobs(tmp_path, {})
    assert (values["risk_ra_report_draft"], values["risk_ra_report_template"], values["risk_ra_report_template_version"]) == (
        False, "deliberation", 1)
    (tmp_path / config.KNOBS_FILENAME).write_text(
        "HWAXRISK_RA_REPORT_DRAFT=1\nHWAXRISK_RA_REPORT_TEMPLATE=sys.hwax.deliberation  # 박스가 등록한 형식\n"
        "HWAXRISK_RA_REPORT_TEMPLATE_VERSION=2\n", encoding="utf-8")
    values, sources = config.load_review_knobs(tmp_path, {})
    assert (values["risk_ra_report_draft"], values["risk_ra_report_template"], values["risk_ra_report_template_version"]) == (
        True, "sys.hwax.deliberation", 2)
    assert dict(sources)["HWAXRISK_RA_REPORT_TEMPLATE"] == config.KNOBS_FILENAME
    for bad in ("템플릿", "a b", "x" * 65):
        with pytest.raises(RuntimeError, match="HWAXRISK_RA_REPORT_TEMPLATE"):
            config.load_review_knobs(tmp_path, {"HWAXRISK_RA_REPORT_TEMPLATE": bad})
    with pytest.raises(RuntimeError, match="HWAXRISK_RA_REPORT_TEMPLATE_VERSION"):
        config.load_review_knobs(tmp_path, {"HWAXRISK_RA_REPORT_TEMPLATE_VERSION": "0"})
    assert set(config.ra_report_knobs()) == {k.env for k in config.RA_REPORT_KNOBS} <= {k.env for k in config.BOX_KNOBS}


# ---------------------------------------------------------------- 막힘 — 템플릿 · 공개 범위 · 폐기
def test_a_preview_warning_stops_before_anything_is_created(world):
    """RA 는 형식이 맞지 않는 블록을 경고만 내고 조용히 버린다 — 미리보기에 경고가 있으면 만들지 않는다(409 ra_template_mismatch, 경고를
    그대로 싣는다). 템플릿이 그 계정에 보이지 않을 때의 RA 거절도 만들지 않고 까닭을 말한다. 둘 다 원장을 보낸 적 없는 상태로 돌린다."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store)
    _pat(store, OWNER)
    fake.block_ids = ("background", "results")                      # 박스의 형식에 블록 둘이 없다
    mismatch = _refused()
    assert (mismatch.code, mismatch.http_status) == ("ra_template_mismatch", 409)
    assert sorted(mismatch.detail["warnings"]) == ["템플릿에 없는 block_id 'minutes' — 건너뜀",
                                                   "템플릿에 없는 block_id 'recommendation' — 건너뜀"]
    fake.templates = set()
    missing = _refused()
    assert (missing.code, missing.http_status) == ("ra_send_failed", 502) and missing.detail["reason"] == "rejected"
    assert "Template not found" in missing.message
    assert fake.reports == {} and all(c["args"]["dry_run"] is True for c in fake.calls)
    row = _row(store, uid)
    assert (row["ra_state"], row["ra_report_id"]) == (None, None) and row["ra_error"].startswith("rejected:")
    assert store.query_one("SELECT COUNT(*) AS n FROM rr_audit WHERE action = 'report.ra_draft'")["n"] == 0


def test_a_private_or_purged_project_is_not_sent(world):
    """비공개 과제(기본값)의 보고서는 RA 에 올리지 않는다(지금 관례 — 재설계 권고값). 폐기된 과제의 판(쪽이 비워졌다)도 보내지 않는다.
    게이트웨이에 아무것도 나가지 않는다."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store, org=False)
    _pat(store, OWNER)
    withheld = _refused()
    assert (withheld.code, withheld.http_status) == ("ra_report_withheld", 409) and "조직 공개" in withheld.message
    store.execute("UPDATE rr_projects SET mcp_visibility = 'org', status = 'purged'")
    assert _refused().code == "project_purged"
    store.execute("UPDATE rr_projects SET status = 'active'")
    store.execute("UPDATE rr_reports SET pages_gz = ?, pages_n = 0 WHERE report_uid = ?", (gzip.compress(b"[]", mtime=0), uid))
    assert _refused().code == "ra_report_empty"
    assert fake.calls == [] and _row(store, uid)["ra_state"] is None
    with pytest.raises(AppError) as absent:
        routes.post_report_ra_draft("snap:" + "b" * 32, routes.RaDraftBody(), ident=factories.ident(OWNER))
    assert absent.value.http_status == 404


def test_a_purge_says_which_ra_drafts_stay_behind(world):
    """과제를 폐기해도 RA 초안은 만든 사람의 RA 개인 공간에 남는다(앱이 지우지 못한다) — 폐기 보고서의 남는 것(remaining)에 초안 번호와 만든
    사람을 적는다. 보낸 초안이 없는 과제의 폐기 보고서에는 그 줄이 없다(종전 그대로)."""
    store = world["store"]
    _seed(store)
    _pat(store, OWNER)
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (TARGET,))["project_id"]
    bare = factories.make_project(store, code="RAQ-BARE")
    untouched = routes.purge_project(bare, routes.PurgeBody(code="RAQ-BARE", reason="시험"), ident=factories.ident(OWNER))
    assert "ra_report_drafts" not in {r["layer"] for r in untouched["purge_report"]["remaining"]}
    sent = _send()
    purged = routes.purge_project(project_id, routes.PurgeBody(code="RAQ 1", reason="시험"), ident=factories.ident(OWNER))
    row = next(r for r in purged["purge_report"]["remaining"] if r["layer"] == "ra_report_drafts")
    assert (row["reason"], row["count"], row["drafts"]) == ("personal_space", 1, [{"report_id": sent["ra"]["report_id"], "by": OWNER}])
    assert _send()["ra"] == sent["ra"]                               # 폐기 뒤에도 원장의 초안 번호는 읽힌다(새로 보내지는 않는다)


# ---------------------------------------------------------------- 끊김 — 이어 보내기 · 만든 사람만 · 결과를 모를 때
def test_a_failure_midway_keeps_the_draft_and_the_same_person_resumes_from_the_next_page(world):
    """3쪽에서 끊기면 원장은 partial(초안 번호 · 보낸 쪽 2)로 남고 502 가 그 상태를 싣는다. 같은 사람이 다시 부르면 3쪽부터만 잇는다(새 초안을
    만들지 않는다). 다른 사람은 잇지 못한다 — 초안이 만든 사람의 RA 개인 공간에 있다(409 ra_report_other_author)."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store, pages=_pages(4))
    owner_token = _pat(store, OWNER)
    _pat(store, EDITOR)
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (TARGET,))["project_id"]
    routes.put_members(project_id, routes.MembersBody(members=[routes.MemberItem(email=EDITOR, role="editor")]),
                       ident=factories.ident(OWNER))
    fake.fail.append({"tool": UPDATE, "page": 3, "kind": "gateway"})
    failed = _refused()
    assert (failed.code, failed.http_status, failed.detail["reason"]) == ("ra_send_failed", 502, "transient")
    row = _row(store, uid)
    report_id = row["ra_report_id"]
    assert (row["ra_state"], row["ra_pages_sent"], row["ra_pages_total"], row["ra_by"]) == ("partial", 2, 4, OWNER)
    assert failed.detail["ra"]["report_id"] == report_id and row["ra_error"].startswith("transient:")
    assert len(fake.reports[report_id]["pages"]) == 2

    other = _refused(email=EDITOR)
    assert (other.code, other.http_status) == ("ra_report_other_author", 409) and other.detail["by"] == OWNER

    before = len(fake.calls)
    done = _send()
    assert [(c["tool"], c["args"].get("page")) for c in fake.calls[before:]] == [(UPDATE, 3), (UPDATE, 4)]
    assert {c["auth"] for c in fake.calls} == {owner_token}
    assert done["ra"]["state"] == "sent" and done["ra"]["report_id"] == report_id and done["created"] is False
    assert fake.reports[report_id]["pages"] == report_ra.ra_pages(_pages(4)) and len(fake.reports) == 1
    assert _row(store, uid)["ra_error"] is None
    assert [json.loads(r["after_json"])["pages_sent"] for r in store.query(
        "SELECT after_json FROM rr_audit WHERE action = 'report.ra_draft' ORDER BY at, rowid")] == [2, 4]


def test_a_send_in_progress_is_not_started_twice_and_a_dead_one_can_be_taken_over_with_a_warning(world):
    """보내는 중(sending) 표시가 새것이면 둘째 호출은 409 ra_report_in_progress 다(초안이 둘 생기지 않게). 만들기 답을 잃어 결과를 모르는
    시도는 sending 으로 남고, 그 표시가 낡으면(CLAIM_STALE_S) 다시 잡을 수 있다 — 그때는 앞 시도가 RA 에 초안을 남겼을 수 있다고 말한다
    (orphan_possible)."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store)
    _pat(store, OWNER)
    fake.fail.append({"tool": CREATE, "dry_run": False, "kind": "gateway"})     # 만들기의 답을 잃었다 — 생겼는지 모른다
    unknown = _refused()
    assert (unknown.code, unknown.detail["reason"]) == ("ra_send_failed", "transient")
    row = _row(store, uid)
    assert (row["ra_state"], row["ra_report_id"]) == ("sending", None) and str(report_ra.CLAIM_STALE_S // 60) in unknown.message

    busy = _refused()
    assert (busy.code, busy.http_status) == ("ra_report_in_progress", 409) and busy.detail["by"] == OWNER
    assert len(fake.named(CREATE)) == 2                              # 미리보기 하나 · 만들기 하나 — 둘째 호출은 부르지 않았다

    store.execute("UPDATE rr_reports SET ra_at = ra_at - ? WHERE report_uid = ?", (report_ra.CLAIM_STALE_S + 1, uid))
    out = _send()
    assert out["ra"]["state"] == "sent" and out["orphan_possible"] is True and len(fake.reports) == 1
    assert json.loads(store.query_one("SELECT after_json FROM rr_audit WHERE action = 'report.ra_draft'")["after_json"])[
        "orphan_possible"] is True


def test_a_reply_without_a_report_number_is_an_unknown_outcome_not_a_second_draft(world):
    """만들기는 됐는데 답에서 번호를 읽지 못하면(RA 답 꼴이 바뀌었다) 결과를 모르는 것이다 — 곧바로 다시 만들지 않는다."""
    store, fake = world["store"], world["fake"]
    uid = _seed(store)
    _pat(store, OWNER)
    fake.fail.append({"tool": CREATE, "dry_run": False, "kind": "drop_id"})
    lost = _refused()
    assert (lost.code, lost.detail["reason"]) == ("ra_send_failed", "no_report_id") and len(fake.reports) == 1
    assert _row(store, uid)["ra_state"] == "sending" and _refused().code == "ra_report_in_progress"
    assert len(fake.reports) == 1


@pytest.mark.parametrize("made, want", [({"report_id": 58}, 58), ({"report": {"id": 7}}, 7), ({"id": "9"}, 9), ({"title": "x"}, None)])
def test_the_report_number_is_read_from_the_three_reply_shapes(made, want):
    """RA 저장 답의 보고서 번호 — 최상위 report_id(배포본 실측) · report.id · id 셋을 다 받는다(엔진 _ra_report_id 와 같은 셋)."""
    assert ra_client.report_id_of(made) == want


# ---------------------------------------------------------------- 제목 — 엔진의 D-18 거름이 알아보는 머리
def test_the_draft_title_carries_the_head_the_engines_prior_report_filter_recognizes(world):
    """리스크 심사 좌석은 같은 과제의 앞 판정을 보지 않는다(D-18). 엔진은 좌석의 RA 보고서 검색에서 제목으로 거른다 — 과제를 알면 제목에
    '[리스크심사 <과제코드> ' 가 있는 것, 모르면 제목이 '심의 — ' 로 시작하는 것. 종합 보고서 초안의 제목은 두 머리를 다 싣는다(과제 코드에
    공백이 있어도). 앱이 지은 판 제목('리스크 심사 보고서 v…')만으로는 그 거름에 걸리지 않는다."""
    store, fake = world["store"], world["fake"]
    _seed(store, code="S26 Ultra", title_head="[가설 단계] ", level_label="C2(closed) · 잔여 2")
    _pat(store, OWNER)
    out = _send()
    title = fake.reports[out["ra"]["report_id"]]["title"]
    assert title == f"심의 — [리스크심사 S26 Ultra {TARGET}] [가설 단계] 종합 보고서 v1 [C2(closed) · 잔여 2]"
    assert title.startswith(report_ra.ENGINE_TITLE_HEAD) and f"[리스크심사 S26 Ultra {TARGET}]" in title and len(title) <= 255
    # 긴 완결 표기는 꼬리에서 줄인다 — 머리(거름이 읽는 곳)는 그대로다.
    long_title = report_ra.ra_title(store, TARGET, {"version_no": 3, "level_label": "가" * 400, "title": "x"})
    assert len(long_title) == 255 and long_title.startswith(f"심의 — [리스크심사 S26 Ultra {TARGET}] 종합 보고서 v3 [")


# ---------------------------------------------------------------- 채널 — 박스 클라이언트와 섞이지 않는다
def test_the_report_channel_names_only_the_two_draft_tools_and_the_box_client_still_refuses_them():
    """보고서 채널(RaReportClient)의 계약은 초안 만들기 · 고치기 둘뿐이다. 박스 쓰기 PAT 클라이언트는 그 둘을 계약 밖으로 거절한다 — 두 채널의
    도구가 겹치지 않는다."""
    assert ra_client.RA_REPORT_TOOLS == ("create_report_draft", "update_report_draft")
    assert not set(ra_client.RA_REPORT_TOOLS) & set(ra_client.RA_WRITE_TOOLS + ra_client.RA_READ_TOOLS)
    box = ra_client.ra_client_from_settings(config.settings, {ra_client.WRITE_SECRET_KEY: "fake-rw"})
    for tool in ra_client.RA_REPORT_TOOLS:
        assert box.call_tool(tool, {}) == {"ok": False, "error": "tool_not_contracted", "detail": tool}
    empty = ra_client.RaReportClient("https://gw.test/mcp", None)
    assert empty.available is False
    assert empty.create_draft(template_id="deliberation", template_version=1, title="t", blocks={}, tags=[]) == {
        "ok": False, "code": "unavailable", "text": "그 사람의 포털 PAT 가 없다", "retry": False}


# ---------------------------------------------------------------- 스키마 v9 · 반출
def test_the_ledger_columns_stay_in_this_box(world, tmp_path):
    """RA 초안 번호는 이 박스의 RA · 보낸 사람의 개인 공간의 것이다 — 반출에 싣지 않고 들여오기도 받지 않는다(받는 박스에서 '이미 보냈다' 로
    읽히지 않게)."""
    store, _fake = world["store"], world["fake"]
    uid = _seed(store)
    _pat(store, OWNER)
    _send()
    assert set(export.REPORT_RA_COLUMNS) == {c for c in _row(store, uid)} and export.REPORT_RA_COLUMNS == report_ra.LEDGER_COLUMNS
    body = "".join(export.iter_lines(store, OWNER, 0))
    lines = [json.loads(line) for line in body.splitlines()[1:]]
    report_row = next(line["row"] for line in lines if line["table"] == "rr_reports")
    assert not set(report_row) & set(export.REPORT_RA_COLUMNS) and "report_uid" in report_row

    from app.risk_store import RiskStore

    other = RiskStore(tmp_path / "other.db")
    other.open()
    try:
        other.migrate()
        forged = body.replace('"report_uid":', '"ra_report_id":99,"ra_state":"sent","report_uid":', 1)
        assert forged != body
        result = export.import_jsonl(other, OWNER, forged)
        assert result["ra_drafts_dropped"] == 1
        row = other.query_one("SELECT ra_state, ra_report_id FROM rr_reports WHERE report_uid = ?", (uid,))
        assert dict(row) == {"ra_state": None, "ra_report_id": None}
    finally:
        other.close()


# ---------------------------------------------------------------- 생산자 경유 — 실제 종합 보고서 판
def test_a_real_synthesis_report_goes_through_whole(risk_store, monkeypatch, tmp_path):
    """합성 원장의 실제 판(synth.assemble_report — 본문 · 영역 쪽 · 메커니즘 · 부록)이 그대로 초안이 된다. 블록마다 실린 글을 이으면 그 판의
    글과 같고, 항목 상한을 지킨다."""
    rig.configure(monkeypatch, risk_store, tmp_path, risk_ra_report_draft=True, gateway_mcp="https://gw.test/mcp")
    fake = FakeRaGateway()
    monkeypatch.setattr(ra_client, "http_client", lambda **_kwargs: fake.client())
    key = rig.target(risk_store)
    job_id = rig.job(risk_store, key)
    rig.Rig(risk_store, FakeReviewEngine(rig.packs())).finish(job_id)
    registry.merge(risk_store, key)
    synth.assemble_report(risk_store, key, trigger="manual")
    risk_store.execute("UPDATE rr_projects SET mcp_visibility = 'org'")
    _pat(risk_store, OWNER)
    report = synth.report_source(risk_store, key)

    out = routes.post_report_ra_draft(key, routes.RaDraftBody(), ident=factories.ident(OWNER))
    sent = fake.reports[out["ra"]["report_id"]]["pages"]
    assert out["ra"]["state"] == "sent" and out["version"] == report["version_no"] and len(sent) == out["ra"]["pages_total"] >= 4
    for block in synth.BLOCKS:
        stored = [chunk for page in report["pages"] for item in page["blocks"].get(block) or ()
                  for chunk in registry.split_rich_text(str(item)) if chunk.strip()]
        assert [item for page in sent for item in page.get(block, ())] == stored, block
    assert all(len(item) <= FakeRaGateway.ITEM_MAX for page in sent for items in page.values() for item in items)
    code = risk_store.query_one("SELECT p.code AS code FROM rr_targets t JOIN rr_projects p ON p.id = t.project_id"
                                " WHERE t.target_key = ?", (key,))["code"]
    assert fake.reports[out["ra"]["report_id"]]["title"].startswith(f"심의 — [리스크심사 {code} {key}] ")
    _ = fre
