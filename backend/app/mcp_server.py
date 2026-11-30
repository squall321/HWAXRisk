# hwax-risk MCP 서버(SDK 2.x MCPServer · 세션 없음) — 도구 52종(발견 7 + 원장 7 + Claude 입구 12 + 검토 단위 1 + 카드 대조 검토 2 + 쟁점·종합 2 + ECAD 보드 2 + 과제 주제 2 + 단면 자리 4 + 판정표 원장 13)은 REST 와 같은 함수를 부르는 접점이다(§6.11, LLM 을 부르지 않는다)
from __future__ import annotations

import contextvars
import logging
import typing
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Annotated, Any

import anyio
import pydantic_core
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field, StrictBool

from app import (brief, common, config, entry, expert_report, issues, planner, registry, review_cells, review_runner, routes, runner,
                 sp_subject, synth, taxonomy, units)
from app import board_transform as board_transform_module
from app import ledger as ledger_module
from app import ledger_numbers as ledger_numbers_module
from app import ledger_entry, ledger_routes
from app import report_ra
from app import provenance as provenance_module
from app import locate as locate_module
from app.adapters import dyna as dyna_adapter
from app.adapters import ecad as ecad_adapter
from app.errors import AppError

log = logging.getLogger("hwax_risk.mcp")

_INSTRUCTIONS = """HWAX Risk Review — 설계 리스크 심사 앱의 MCP 서버. 심의 엔진이 아니라 원장 접점이다(LLM 을 부르지 않는다).

시작은 risk_list_projects 다 — 나머지 도구가 전부 id(project_id·snapshot_id·diff_id·target_key·panel_id)를
인자로 받는데, 그 id 를 알아낼 길이 이것뿐이다.

발견: risk_list_projects(과제·타깃·최근 스냅샷 id) · risk_similar_projects · risk_get_precedents(선례)
조회: risk_get_snapshot(part=ir|state|nodes|edges|calls|rule_hits) · risk_get_diff(part=lines 는 변경 줄 전부 — 크면 limit·offset 으로 나눠) ·
      risk_get_registry · risk_claims_for_ref · risk_get_coverage(진행판·좌석) · risk_list_panels · risk_get_panel_transcript ·
      risk_get_units(카드 대조의 검토 단위 — 목록·요약·줄·동결 근거, 크면 next_offset 으로 나눠) ·
      risk_get_cells(카드 대조 셀 격자 — 전문가 × 단위의 상태·판정 수, 크면 next_offset 으로 나눠) ·
      risk_get_expert_report(전문가 보고서 — 마크다운 쪽, next_page 로 이어 받으며 쪽을 다 이으면 part='full' 과 같다) ·
      risk_get_issues(카드 대조 대상의 쟁점 — 유형·등급·상태·결과·분포, 쟁점 패널은 웹 러너가 돌린다 — Claude 에서는 지켜본다) ·
      risk_get_report(종합 보고서 판 — 완결 표기·잔여·영역 요약·쟁점 결과, part=summary|domains|mechanisms|appendix|full 의 쪽)
어휘: risk_taxonomy — severity·judgement·direction·mechanism·domain 의 허용값(추측해서 넣으면 422 다)
심사: risk_get_brief(열쇠는 brief_token, tier 'A' 는 웹 전용 — 결과를 낼 신원에게만 연다) · risk_submit_panel_result(engine='mcp' 는
      evidence_only 등급) · risk_add_finding — 둘 다 쓰기라 아래 신원 규칙을 따르고 actor 는 신원이 아니다(표기)

입구(Claude 에서 과제를 올리고 심사를 시작한다 — 심사는 앱 러너가 돌리고 결과는 웹에 그대로 보인다): risk_next_step 부터.
어디까지 왔고 무엇이 막혔고(고칠 곳 포함) 다음에 무엇을 부르나를 한 번에 준다. 쓰기는 risk_create_project · risk_add_source ·
risk_capture_snapshot · risk_ack_gate · risk_decide_sameas · risk_create_diff · risk_open_target · risk_start_job ·
risk_job_action · risk_repersist_panel 이고, 무엇을 어디에 쓸지 사용자에게 확인한 뒤 부른다. 같은 호출을 두 번 해도 같은 행이다. 신원은 도달한
자격이 정한다(자칭 actor 없음) — 쓰기는 게이트웨이 위임으로 확인된 신원일 때만 하고, 아니면 delegation_required 로 까닭을 말한다.
동의 인자(consent)는 사용자에게 받은 뒤에만 true 로 준다 — risk_next_step 의 next 는 그것을 채워 주지 않는다.
카드 대조(flow='cells') 대상의 검토는 risk_start_job(mode='reviews', scope={agents:[…]}) 하나로 세운다 — 범위의 전문가는
risk_next_step 의 facts.review_order(영역마다 영역 안 순위 1~3 의 영역·순위·tier·입력 결손 — 전부는
risk_get_coverage(order_offset=0) 쪽)를 보고 사용자가 고른다(코드가 고르지 않는다). 지켜보기는
risk_get_coverage(review 칸) · risk_get_cells, 결과는 risk_get_expert_report 다.
단면 자리(F2 — CAD 그림을 보고서로): risk_locate_for_section(읽기 — 항목 · refdes · 넷 · 보드 좌표를 MCAD 점 · 몸체 · 단면 둘로, 평면마다 F1
section_pair_view 에 그대로 부를 인자 f1.calls) · risk_propose_board_transform(읽기 — 보드 ↔ CAD 변환 후보) · risk_set_board_transform ·
risk_set_item_location(쓰기). 넷 다 위임으로 확인된 신원의 등록된 포털 PAT 로 ODB 허브 · StepForge 를 읽는다.
판정표 원장(HWAXPortal docs/request-1117 — 대상마다): risk_ledger_overview(시작) · risk_ledger_put_template(칸 정의 columns · facts 틀 ·
결정 칸 대응 decision_map — 과제 고유 칸은 이 틀로만) · risk_ledger_put_layer · risk_ledger_build(층을 order 차례로 덮어 판 — 덮은 앞 값이 남는다) ·
risk_ledger_diff · risk_ledger_export(csv · json, 첫 줄 보안 문구) · risk_build_evidence_bundle(심의 근거 묶음 — 색인 맨 앞 · 칸별 상한 · 가림 ·
엔진 상한 거절) · risk_get_evidence_bundle(evidence 를 deliberate_start 에 그대로) · risk_ledger_apply_decision(결정 → 층, 칸 상태 · 표결 대조) ·
risk_numbers_put · risk_numbers_check · risk_export_report_bundle(facts · 그림 · 출처 · 숫자 참조) · risk_get_provenance(원천의 단계 신호 · 판 ·
환경 · 개수와 모르는 칸). 쓰기는 대상의 편집자 이상이고 위임 신원만이다. 등급 · 유형 · 주의 · 판정 표기는 risk_taxonomy(part='labels').
PAT 는 인자로 받지 않는다 — 러너 자격은 웹 설정 화면에서 등록한다."""

# SDK 2.x 는 옛 세대(initialize — 게이트웨이 · 포털)와 2026-07-28 세대(요청마다 _meta)를 같은 자리에서 받는다(HWAXPortal docs/mcp-modernize
# M1 2단계). 전송 인자(세션 없음 · 경로 · transport_security)는 생성자가 아니라 streamable_http_app() 에 준다 — http_app() 이 그 한 곳이다.
mcp = MCPServer("hwax-risk", instructions=_INSTRUCTIONS)

# 이번 /mcp 요청(starlette Request) — 2.x 에는 1.x 의 mcp.get_context() 가 없고 요청은 도구가 Context 인자로 받아야 보인다. 도구 52종의
# 시그니처를 그대로 두려고 서버 미들웨어(_remember_request)가 처리기 둘레에서 이 칸에 담는다. 동기 도구는 2.x 가 일꾼 스레드에서 부르는데
# anyio 가 컨텍스트를 함께 넘긴다. 요청 밖(직접 함수 호출 · 시험)이면 None 이다. 서버 미들웨어는 2.x 에서 provisional 이다(마이너 판에서 꼴이
# 바뀔 수 있다 — 바뀌면 두 세대 신원 시험 tests/test_mcp_entry.py 둘이 붉어진다). 게이트웨이 2.x 도 같은 자리(처리기 둘레)에서 문맥을 세운다.
_REQUEST: contextvars.ContextVar[Any] = contextvars.ContextVar("hwax_risk_mcp_request", default=None)


async def _remember_request(ctx: Any, call_next: Any) -> Any:
    token = _REQUEST.set(getattr(ctx, "request", None))
    try:
        return await call_next(ctx)
    finally:
        _REQUEST.reset(token)


mcp.middleware.append(_remember_request)


def http_app():
    """main.py 가 Route('/mcp') 를 메인 라우터에 이식하는 ASGI 앱 — 세션을 쥐지 않는다(세션 번호를 내지 않고 세션 머리 없는 호출도 받는다).

    loopback 바인드 + Caddy 경계 전제로 Host 검증(DNS rebinding 보호)은 끈다(LaminateAnalyzerMCP 선례 — 2.x 는 host 가 127.0.0.1 이면
    기본으로 켠다). 경로 '/mcp' 의 Route 를 메인 라우터에 옮기면 exact /mcp 로 매칭된다(Mount('/mcp') 는 trailing slash 없는 /mcp 를 307 으로
    돌려 MCP 클라이언트가 못 따라간다 — 실측). 부를 때마다 새 세션 매니저를 짓는다(run() 은 매니저마다 한 번).
    """
    return mcp.streamable_http_app(stateless_http=True, streamable_http_path="/mcp",
                                   transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

# 조회 상한(plan §8.2.5 표) — nodes/edges 500 · diff events 500 · 등록부 200 · 주장 100. 한 번에 주는 양이다 — 넘치면
# next_offset 을 offset 으로 주어 나머지를 받는다(diff lines 는 상한 없이 거른 것 전부다).
NODE_LIMIT = 500
EVENT_LIMIT = 500
REGISTRY_LIMIT = 200
CLAIM_LIMIT = 100
# 유사 과제 k 의 상한 — risk_similar_projects 가 1 과 이 값 사이로 죈다(인자 설명도 이 값을 읽는다).
SIMILAR_K_MAX = 20
# 검토 단위 조회 한 번의 글자 예산(항목의 압축 JSON 으로 센 첫 값) — 자르지 않고 나눈다(next_offset). 실제로 나가는 글은 SDK
# 가 들여쓰기 2 JSON 으로 낸 것이라 압축 셈보다 약 1.3배 길다 — _fit_wire 가 그 글을 재서 MCP_RESULT_CHARS 안에 들 때까지 줄인다.
UNITS_PAGE_CHARS = 20000
# Claude Code 가 MCP 결과로 받는 글의 상한(약 25,000토큰)을 글자로 보수 환산한 값 — 넘으면 본문 대신 'result exceeds maximum
# allowed tokens' 를 받는다(tests/test_mcp_brief_relay.py 의 CLAUDE_MCP_RESULT_CHARS 와 같은 값).
MCP_RESULT_CHARS = 25_000


def _request() -> Any:
    """이번 /mcp 요청(starlette Request). 요청 밖(직접 함수 호출·테스트)이면 None 이다."""
    return _REQUEST.get()


def _caller() -> dict:
    """이번 /mcp 요청의 caller(§8.2.5 ①) — 도달한 Authorization 만 신원이고 자칭 `actor` 는 신원이 아니다."""
    # 요청 밖에서는 열지 않는다 — service 는 조직 공개 과제만 본다.
    return routes.mcp_caller(_request())


def _guarded(fn, *args: Any, **kwargs: Any) -> dict:
    """REST 와 같은 함수를 부르고 AppError 는 dict 오류로 눕힌다(MCP 도구는 예외 대신 JSON 을 돌려준다).

    `detail` 은 REST 본문이 최상위에 싣는 기계 판독 칸이다(409 gate_blocked 의 {gates, reason} · model_too_large 의
    크기 · gates_hash_stale 의 현재 해시 · 입구의 고칠 곳 `fix`). 종전에는 버려 MCP 호출자가 '왜' 를 몰랐다.
    """
    try:
        return fn(*args, **kwargs)
    except AppError as exc:
        out = {"error": exc.code, "message": exc.message}
        if exc.detail:
            out["detail"] = exc.detail
        return out
    except Exception:  # noqa: BLE001 — 게이트웨이 세션을 끊지 않는다.
        # 상세(SQL 문·경로·다른 사용자 키)는 로그에만 남긴다 — 응답은 인증 경계 밖으로 나간다.
        log.exception("MCP 도구 실패: %s", getattr(fn, "__name__", fn))
        return {"error": "internal_error", "message": "내부 오류 — 서버 로그를 확인하세요."}


def _scoped(kind: str, key: str, fn, *args: Any, **kwargs: Any) -> dict:
    """읽기 4종 공통 — caller 범위 밖이면 `{error:'not_visible'}`, 안이면 그 행 owner 로 REST 와 같은 함수를 부른다."""
    def call() -> dict:
        owner_sub = routes.mcp_scope_owner(kind, key, _caller())
        return fn(*args, owner_sub=owner_sub, **kwargs)

    return _guarded(call)


async def _entry(fn, **kwargs: Any) -> dict:
    """입구 12종 공통 — 이 요청의 신원으로 `entry` 본체를 부르되, 본체는 스레드에서 돈다.

    async 도구는 이벤트 루프 위에서 돈다(동기 도구는 2.x 가 일꾼 스레드로 보내지만 1.x 는 루프 위에서 불렀다). 캡처(수십 초~수 분)·명단 조회
    (최대 540초)가 루프를 붙들면 그동안 /api/health·REST·다른 MCP 호출이 멎고, HEAXHub 의 2초 헬스 검사가 앱을 다시
    띄운다(작업 지시서 A-13). 요청 객체만 루프에서 집고 신원 해석부터 스레드에서 한다.
    """
    request = _request()

    def call() -> dict:
        return fn(routes.mcp_identity(request), **kwargs)

    call.__name__ = getattr(fn, "__name__", "entry")
    return await anyio.to_thread.run_sync(lambda: _guarded(call))


def _max_len(model: Any, field: str) -> int:
    """REST 본문 모델이 그 칸에 건 글자 상한(`Field(max_length=…)`) — 인자 설명에 수를 손으로 옮겨 적지 않는다."""
    return next(m.max_length for m in model.model_fields[field].metadata if getattr(m, "max_length", None) is not None)


def _literal(model: Any, field: str) -> tuple[str, ...]:
    """REST 본문 모델의 Literal 칸이 받는 값(꼭 그 값만 받는다)."""
    return tuple(a for a in typing.get_args(model.model_fields[field].annotation) if isinstance(a, str))


# 읽기 · 쓰기 표지(HWAXPortal docs/mcp-modernize contract C6) — 도구마다 본체가 실제로 쓰는 것을 코드로 보고 정했다(tests/test_mcp_contract.py 가
# 고정한다). 읽기는 원장 · 잡 · 파일을 바꾸지 않는 도구다 — 범위 밖 거절 셈(rr_metrics) · 관리자 열람 감사 · 내보내기 기록(rr_ledger_exports — 누가
# 어느 판을 냈나)은 읽은 사실의 기록이라 읽기로 본다. 패널 브리프(risk_get_brief)는 이름과 달리 브리프 동결 · 패널 품질을 원장에 적어 쓰기다.
# 바깥(openWorldHint)은 게이트웨이 너머 ODB 허브 · StepForge · DynaForge · SP 풀이 · 심의 엔진을 부르거나 그 일을 띄우는 도구다.
# destructiveHint 는 있던 값을 덮거나 떼거나 되돌릴 수 없게 끝내는 쓰기다(취소 · 다시 저장 · 갈아 쓰기 · 떼기). idempotentHint 는 같은 인자로
# 거듭 불러도 더 바뀌는 것이 없는가다(같은 행을 돌려주는 쓰기 — 설명의 '같은 호출은 한 행').
def _ann(*, read: bool, destructive: bool = False, idempotent: bool = True, world: bool = False) -> ToolAnnotations:
    # 2.x 칸 이름(snake_case)으로 만든다 — 전송 줄은 그대로 readOnlyHint · destructiveHint · idempotentHint · openWorldHint 다.
    return ToolAnnotations(read_only_hint=read, destructive_hint=destructive, idempotent_hint=idempotent, open_world_hint=world)


_READ = _ann(read=True)
_READ_WORLD = _ann(read=True, world=True)


def _enum(values: Sequence[Any], *, optional: bool = False) -> dict:
    """허용값을 인자 스키마(enum)에만 싣는다(contract C3) — 검사는 종전대로 REST 와 같은 함수가 한다. 밖의 값은 앱의 422 · detail.allowed 그대로다
    (SDK 의 칸 검증 글로 바꾸지 않는다 — _CONCURRENCY_RANGE 와 같은 까닭). 코드가 꼭 그 값만 받는 칸에만 단다 — 대소문자를 맞추거나 모르는 값을
    버리는 칸(side · round · modifiers · 등록부 거름)에는 달지 않는다(지금 받는 값을 클라이언트가 막게 된다). 선택 인자는 null 도 싣는다."""
    vals = list(values)
    return {"enum": [*vals, None] if optional else vals}


def _items(*, typed: bool = True, **props: dict) -> dict:
    """객체 목록 인자의 항목 꼴(contract C5) — 스키마에만 싣고 검사는 앱이 한다(모르는 칸도 종전대로 받는다 — additionalProperties). 형이 `list` 뿐인
    인자(항목 형을 적지 않았다)는 typed=False — 항목 형을 새로 세우지 않고 칸 꼴만 싣는다."""
    head = {"type": "object", "additionalProperties": True} if typed else {}
    return {"items": {**head, "properties": props}}


# 인자 설명(inputSchema 의 description) — 클라이언트 LLM 은 도구 설명과 함께 인자마다 이 글을 본다(게이트웨이 인자 설명 점수판, 포털
# docs/improvement-1015 6번). 상한 · 허용값은 코드 상수에서 읽는다 — 손으로 적은 수는 낡는다. 긴 규칙은 도구 설명을 가리킨다.
# 상수가 없거나 뜻을 붙이느라 손으로 적은 허용값(잡 조작 · 심사 방식 · 발언 stance · 등록부 상태 …)은
# tests/test_mcp_arg_descriptions.py 가 코드의 값과 맞춘다. 동의 인자(consent · consent_external)는 사용자에게 받은 뒤에만 참이다.
_A_DOMAIN_CODE = "risk_taxonomy 의 domain — 예 xd · sim"
_A_TARGET_KEY = "심사 대상 열쇠 'diff:<diff_id>' · 'snap:<snapshot_id>'(risk_list_projects 의 targets · risk_open_target 응답의 target_key)."
_A_PROJECT_ID = "과제 id(risk_list_projects 의 projects[].id · risk_create_project 응답의 id)."
_A_SNAPSHOT_ID = ("스냅샷 id(risk_list_projects 의 last_snapshot_id · risk_next_step 의 facts.snapshots[].id · risk_capture_snapshot "
                  "응답의 snapshot_id).")
_A_DIFF_ID = "변경 비교 id(risk_create_diff 응답의 diff_id · risk_next_step 의 facts.diff.id · 대상 열쇠 'diff:<id>' 의 뒤)."
_A_PANEL_ID = "패널 id(risk_list_panels 의 panels[].id)."
_A_NEXT_OFFSET = "건너뛸 행 수(0부터) — 앞 응답의 next_offset 을 그대로 준다."
_A_REPORT_PAGE = "받을 쪽(1부터) — 앞 응답의 next_page 를 준다. 범위 밖이면 422 다."
_A_REPORT_VERSION = "둘째 쪽부터 첫 쪽 응답의 version 을 준다 — 그사이 판이 바뀌었으면 409 report_version_moved 이고 처음 쪽부터 다시 받는다."
# 발견 · 조회
_A_WITH_SEATS = "거짓이면 좌석 행 없이 진행판의 수만 준다."
_A_COV_DOMAIN = f"좌석 행을 이 영역 코드({_A_DOMAIN_CODE})로 거른다. 진행판의 수는 거르지 않는다."
_A_ORDER_OFFSET = (f"카드 대조 대상의 검토 순서 전부를 이 자리(0부터)부터 쪽으로 받는다 — 좌석 행 없이, 다음 쪽은 next_order_offset 이다. "
                   f"비우면 영역마다 앞 순위(최대 1~{routes.REVIEW_ORDER_TOP})만 싣고, 검토 순서가 없는 대상(패널 방식)에 주면 422 다.")
_A_SEAT_OFFSET = f"건너뛸 좌석 행 수(0부터) — 앞 응답의 next_seat_offset 을 준다. 한 쪽은 MCP 결과 상한({MCP_RESULT_CHARS:,}자) 안이다."
_A_PANEL_KIND = "패널 종류로 거른다 — coverage(좌석을 채우는 패널) · issue(쟁점 패널). 비우면 전부다."
_A_TAX_PART = f"볼 쪽 — {' · '.join(routes.TAXONOMY_PARTS)}(무엇이 드는지는 도구 설명). 그 밖은 422 다."
_A_TAX_OFFSET = "mechanism · mech_owners 의 행을 건너뛸 수(0부터) — 앞 응답의 next_offset 을 준다. index · maps · labels 에는 쓰지 않는다."
_A_SIMILAR_K = f"과제 수 — 벡터 · 서술 경로와 합친 목록(merged)에 건다(계보 · subject 경로는 아니다). 1~{SIMILAR_K_MAX} 사이로 죈다."
_A_SNAP_PART = f"볼 쪽 — {' · '.join(routes.SNAPSHOT_PARTS)}. nodes · edges 는 한 번에 최대 {NODE_LIMIT}행씩 준다."
_A_SNAP_OFFSET = "nodes · edges 의 행을 건너뛸 수(0부터) — truncated 면 응답의 next_offset 을 준다. 다른 쪽에는 쓰지 않는다."
_A_DIFF_PART = f"볼 쪽 — {' · '.join(routes.DIFF_PARTS)}. lines 는 브리프 변경 목록(E2)과 같은 줄이다."
_A_CHANGE_KIND = (f"lines 만 — 변경 종류로 거른다(쉼표로 여럿). 값은 {' · '.join(brief.KIND_PRIORITY)} 이고 응답의 by_kind 열쇠와 "
                  "같다.")
_A_DIFF_Q = "lines 만 — 줄 글(이름으로 바꾼 뒤)에 든 부분 문자열로 거른다(대소문자 무시)."
_A_DIFF_OFFSET = "lines · events 를 건너뛸 수(0부터 — lines 는 거른 목록 안의 자리) — 앞 응답의 next_offset 을 준다."
_A_DIFF_LIMIT = (f"lines · events 의 한 번 몫. 비우면 lines 는 거른 것 전부, events 는 {EVENT_LIMIT}건이다 — 변경이 많으면 limit 으로 "
                 "나눠 받는다(MCP 결과 상한).")
_A_REG_STATUS = ("등록부 상태로 거른다 — open · rejected_in_panel · verified · dismissed · mitigated · superseded 가운데 하나"
                 "(정확히 같은 값).")
_A_REG_SEVERITY = f"심각도로 거른다 — {' · '.join(routes.HUMAN_SEVERITIES)}(risk_taxonomy 의 severity)."
_A_REG_DOMAIN = f"영역 코드로 거른다 — 제기 원자의 영역이나 대표의 소유 영역({_A_DOMAIN_CODE})."
_A_REG_OFFSET = (f"건너뛸 행 수(0부터) — 앞 쪽의 next_offset 을 준다. 한 쪽은 최대 {REGISTRY_LIMIT}행이고 MCP 결과 상한을 넘으면 더 "
                 "줄인다. ledger_rev 가 앞 쪽과 다르면 0 부터 다시 받는다.")
_A_ATTENTION = f"주의 등급으로 거른다 — {' · '.join(registry.ATTENTION_ORDER)}(쉼표로 여럿, 대소문자 무시)."
_A_REG_UNIT = "이 검토 단위가 제기에 든 행만(risk_get_units 의 unit_id)."
_A_REF = (f"참조 하나 '<스킴>:<본문>'(대괄호는 있어도 된다) — 스킴은 {' · '.join(common.REF_SCHEMES)} 이고 p · e · c 는 소문자 16진 "
          "12자리다(예 p:0123456789ab). 문법에 맞지 않으면 422 다.")
_A_CLAIM_OFFSET = f"건너뛸 주장 수(0부터) — 한 번에 최대 {CLAIM_LIMIT}건이고 truncated 면 응답의 next_offset 을 준다."
# 심사 — 브리프 · 결과 제출 · 사람 finding
_A_BRIEF_TARGET = "토큰을 받은 패널 방식 대상의 열쇠('diff:<id>' · 'snap:<id>'). 카드 대조 대상은 422 cells_flow_web_only 다."
_A_BRIEF_TOKEN = ("패널 브리프 열쇠 — 사용자가 웹 앱 화면(REST GET /api/targets/{key}/brief 의 panels[].brief_token)에서 복사해 준다. "
                  "그 패널 하나에만 맞고, 박스 설정 HWAXRISK_BRIEF_TOKEN_TTL_S 초가 지나면 brief_token_invalid 다.")
_A_BRIEF_TIER = f"Tier({' · '.join(planner.TIERS)}) — A 대표 패널은 웹 러너 전용이라 tier_a_web_only 를 돌려준다."
_A_SUBMIT_PANEL = ("결과를 낼 패널 id — risk_get_brief 응답의 panels[0].panel_id. 내 패널이고 planned · running(다시 내기는 done · "
                   "error)이어야 한다.")
_A_ENGINE = ("엔진 표기 — mcp(Claude 에서 돈 심의 — 좌석 도구 호출 경로가 없어 evidence_only 등급) · web. 그 밖은 422 이고, 다시 내면 "
             "처음 저장한 값이 남는다.")
_A_DECISION = ("의장 결정문 전문 — 끝의 ```json 펜스(없으면 마지막 중괄호 블록)에 schema 가 'risk_spec' 인 객체가 있어야 판정 원자가 "
               "앉는다. 못 읽으면 좌석 의견만 남고 spec_parse_failed 로 표시된다.")
_A_TURNS = ("좌석 발언 [{persona(좌석 키), round, say, position?, stance?}] — persona 가 빈 항목은 세지 않고 stance 는 agree · "
            "conditional · oppose · abstain(그 밖은 conditional)이다. 엔진 심의면 deliberate_transcript(full=true) 의 발언을 옮긴다.")
_A_REPORT_ID = "심의가 Report Archive 에 남긴 보고서 id(정수, 선택) — 패널 행에 적는다."
_A_SUBMIT_ACTOR = ("자칭 표기(필수, 신원이 아니다) — 패널 · 좌석 의견의 품질 칸(actor)에 표기로만 남고 actor_verified 는 거짓이다. "
                   "소유는 게이트웨이 위임으로 확인된 신원이 정한다.")
_A_MODEL = "심의에 쓴 모델 이름(호출자 신고, 선택) — mcp 결과에서 비우면 unknown 으로 적는다."
_A_OMITTED = "좌석에 못 간 근거 [{source, text}](선택) — 패널 품질의 engine_withheld 줄로 남는다."
_A_CLAIM = f"주장(필수, 최대 {_max_len(routes.HumanFindingBody, 'claim')}자) — 비면 422 다."
_A_CITES = ("인용 [{ref, quote}] — ref 가 든 항목이 1건 이상이어야 한다(아니면 422 cites_required). ref 문법은 risk_claims_for_ref 의 "
            "ref 와 같고, 문법 밖 ref 는 dangling 으로 남는다.")
_A_FINDING_ACTOR = "옛 계약의 자칭 표기(필수) — 받기만 하고 쓰지 않는다. 작성자는 게이트웨이 위임으로 확인된 신원이다."
_A_DIRECTION = f"방향 — {' · '.join(routes.HUMAN_DIRECTIONS)}."
_A_FINDING_DOMAIN = (f"영역 코드(선택) — {' · '.join(routes.human_domains())} 가운데 하나다(risk_taxonomy 의 domain). 밖의 값은 422 "
                     "taxonomy_invalid 이고 detail.allowed 가 허용값이다.")
_A_MECHANISM = (f"메커니즘 — 대분류 {' · '.join(taxonomy.mechanism_majors())} · {routes.HUMAN_UNCLASSIFIED}(기본) 가운데 하나이거나 "
                "코드('<대분류>.<세부>', risk_taxonomy 의 mechanism 행 code — 대분류와 세부로 나눠 적는다)다. 밖의 값은 422 taxonomy_invalid "
                "이고 detail 이 허용값(allowed · codes)을 준다. 세부 · 대상 · 변경 종류와 함께 등록부 묶음 열쇠(cluster_key)가 된다.")
_A_MECH_DETAIL = ("메커니즘 세부(선택, 같은 행의 detail — 예 cte_mismatch). mechanism 을 코드로 주면 비우거나 그 코드의 세부와 같게 준다"
                  "(다르면 422 taxonomy_invalid).")
_A_FINDING_CHANGE = "변경 종류(선택, risk_taxonomy 의 change_kind — 예 dimension · topology)."
_A_SUBJECT_KEY = ("대상 열쇠(선택) — 패널 finding 과 같은 꼴(부품 ckey · 두 ckey 를 '|' 로 이은 계면 · asm:<조립 키> · dim:<치수 이름>)"
                  "이면 같은 등록부 행으로 묶인다. 풀지 않고 그대로 쓴다.")
_A_SUBJECT_NAMES = "대상 이름(선택, 표시용) — ckey 로 풀지 않고 그대로 적는다."
_A_SEVERITY = f"심각도 — {' · '.join(routes.HUMAN_SEVERITIES)}(비우면 경미)."
_A_JUDGEMENT = f"판정 — {' · '.join(routes.HUMAN_JUDGEMENTS)}(비우면 undetermined)."
_A_WARRANT = "논거(선택) — 인용이 주장을 어떻게 받치는지 적는다."
# Claude 입구
_A_NEXT_PROJECT = ("과제 id(risk_list_projects 의 projects[].id) — 내 과제이거나 내가 구성원(편집자 · 보기)인 과제다. 비우면 그 과제 목록"
                   "(projects[].my_role)과 새 과제 만들기 안내를 준다.")
_A_CODE = (f"과제 코드(필수, 최대 {_max_len(routes.ProjectBody, 'code')}자) — 같은 사람이 같은 코드를 다시 보내면 기존 과제를 "
           "돌려준다(created:false).")
_A_NAME = f"과제 이름(필수, 최대 {_max_len(routes.ProjectBody, 'name')}자)."
_A_CLASSIFICATION = f"등급 — {' · '.join(routes.CLASSIFICATIONS)}(필수 — 반출 경계라 사용자가 고른다)."
_A_STAGE = "개발 단계(선택) — 웹 폼의 규약은 pre · dv · pv · pra · mp 뒤에 1 · 2 · 3 · r 을 붙인 꼴(예 dv2)이고, 이 도구는 검사하지 않는다."
_A_PREDECESSOR = ("앞 리비전 과제의 id(선택, risk_list_projects 의 id) — 부른 사람이 구성원인 과제여야 한다(아니면 E404). 이 과제에 앞 "
                  "캡처가 없으면 길잡이가 그 과제(내 것)의 최신 스냅샷을 비교의 앞으로 쓴다.")
_A_PRODUCT_CODE = "제품 코드(선택) — 브리프의 현장(VOC) 근거를 이 코드로 찾는다. 비우면 앞 과제(내 것)의 코드를 [전작] 으로 쓴다."
_A_ADH_SCOPE = "AIDataHub 범위 {team, group}(선택) — 사용자가 확인한 값을 과제 행에 그대로 적고 자동으로 채우지 않는다."
_A_SOURCE_KIND = (f"소스 종류 — {' · '.join(k for k in routes.SOURCE_KINDS if k != 'ecad')}(ecad 보드는 이 도구가 아니라 "
                  "risk_find_ecad_boards 로 찾아 risk_set_ecad_board 로 붙인다 — 주면 422 ecad_board_route). 과제마다 종류당 하나이고 "
                  "다른 소스면 409 source_kind_taken 이다(소스는 지울 수 없다).")
_A_SOURCE_REF = ("소스 위치 객체 — " + " · ".join(f"{kind} {{{', '.join(keys)}}}" for kind, keys in entry.REF_REQUIRED.items())
                 + " 는 필수 키다(빠지면 422). mcad 는 detect_job_id(계면 검출 잡)를, dyna_result 는 report_ids[] 를 받는다.")
_A_APP_KEY = "소스 앱의 허브 앱 키(선택) — 비우면 게이트웨이 실측(/meta/adapters), 못 읽으면 어댑터 기본값으로 웹과 같게 고른다."
_A_BRIDGE = "'브리지 선언' 표기 — 소스 행에 그대로 적히기만 하고 지금 코드는 캡처 · 대응표 계산에 쓰지 않는다."
_A_LABEL = "스냅샷 이름표(선택) — 비우면 snap-<epoch 초> 다."
_A_KINDS = "읽을 소스 종류 목록(값은 risk_add_source 의 kind) — 비우면 붙은 소스 전부를 읽는다."
_A_REPORT_IDS = (f"dyna_result 소스로 읽을 결과 리포트 id(선택, 최대 {dyna_adapter.MAX_REPORTS}건 — 넘으면 앞의 것만 "
                 "읽는다) — 주면 소스 ref 의 report_ids 를 덮는다.")
_A_DETECT_FILE = ("dyna 소스의 검출(detect) 결과 파일 id(선택, 그 DynaForge 세션 안) — 소스 ref 에 없을 때 써서 기하 간섭 엣지를 더 "
                  "읽는다.")
_A_ALLOW_LARGE = ("참이면 리프(MCAD 리프 + ECAD 부품) · 계면 수가 박스 상한(HWAXRISK_MAX_LEAF · HWAXRISK_MAX_INTERFACES)을 넘어도 "
                  "동결한다 — 거짓이면 넘을 때 409 model_too_large 다(detail 이 leaf_mcad · leaf_ecad 로 나눠 말한다). 사용자 확인 뒤에만 "
                  "참으로 준다.")
_A_GATE = (f"게이트 — {' · '.join(k for k in routes.GATE_KEYS if k != 'G6')} 가운데 통과하지 않은 것(pass 가 false · null). G6 · "
           "차단 게이트는 422 gate_blocking, 통과한 게이트는 422 gate_passing 이다.")
_A_GATE_REASON = f"사유(필수, 최대 {routes.GATE_ACK_REASON_MAX}자) — 공백뿐이면 422 reason_required 다."
_A_GATES_HASH = ("읽은 게이트 판정의 지문(선택) — 주면 그사이 재계산됐을 때 409 gates_hash_stale 로 막는다(지금 값은 그 오류의 "
                 "detail.gates_hash · 앞 ack 응답의 gates_hash).")
_A_BASE_SNAP = "앞 리비전의 스냅샷 id(risk_next_step 의 facts.pair.base_snapshot_id) — 내 스냅샷이어야 한다."
_A_TARGET_SNAP = "새 리비전의 스냅샷 id(risk_next_step 의 facts.pair.target_snapshot_id) — 내 스냅샷이어야 한다."
_A_DECISIONS = ("확정할 대응 [{a_stable, b_stable, decision}](1건 이상) — a_stable · b_stable 은 risk_get_sameas 의 pairs 행 그대로, "
                "decision 은 confirm · reject 다. evidence 를 더하면 함께 남는다.")
_A_OPEN_KIND = "대상 종류 — diff(변경 심사, ref_id 는 diff_id) · snap(현황 심사, ref_id 는 snapshot_id)."
_A_REF_ID = "kind 가 가리키는 id — diff 면 risk_create_diff 의 diff_id, snap 이면 스냅샷 id 다. 대상 열쇠는 '<kind>:<ref_id>' 가 된다."
_A_OPEN_CONSENT = ("사용자가 이 대상을 열기로 동의한 뒤에만 true — 이미 연 대상을 돌려받을 때도 true 여야 한다(아니면 422). 자동으로 "
                   "채우지 않는다(risk_next_step 의 next 도 채워 주지 않는다).")
_A_FLOW = ("심사 방식 — panels(영역을 섞은 패널 3라운드) · cells(전문가별 카드 대조). 새 대상은 비우면 panels 로 열고, 이미 연 대상은 "
           "비우면 그대로 두며 다르게 주면 방식을 바꾼다.")
_A_FLOW_REASON = (f"이미 연 대상의 방식을 바꿀 때 감사에 남는 사유(선택, 최대 {_max_len(routes.FlowBody, 'reason')}자). 새 대상을 열 "
                  "때는 쓰지 않는다.")
_A_TIER = (f"패널 Tier — {' · '.join(planner.TIERS)}(mode=panels 에 필수, 누적이다 — A 영역 대표 → B → C 전원). mode=reviews 에 주면 "
           "422 다.")
_A_JOB_CONSENT = ("사용자가 범위와 비용에 동의한 뒤에만 true — Tier C 와, 호출 추정이 박스 문턱(HWAXRISK_REVIEW_CONSENT_CALLS)을 넘는 "
                  "검토 잡에 든다. 자동으로 채우지 않는다.")
_A_MODIFIERS = (f"얹을 심의 층(mode=panels 만) — {' · '.join(planner.MODIFIER_WHITELIST)} 가운데이고, 밖의 이름은 버리며 "
                f"{' · '.join(planner.DEFAULT_MODIFIERS)} 은 늘 든다. 검토 잡에 비지 않은 목록을 주면 422 다.")
_A_USER_MEMO = ("잡에 남기는 사람 메모(선택) — 패널 잡이면 좌석 브리프의 M 항목으로 간다. 자르지 않고 저장하고, 브리프 상한을 넘으면 "
                "앞부분만 가며 응답의 user_memo_cut 이 알린다.")
_A_CONCURRENCY = (f"패널 잡이 함께 돌릴 패널 수(mode=panels 만) — 1 ~ {runner.MAX_JOB_CONCURRENCY}(밖이면 422)이고 박스 상한"
                  "(HWAXRISK_CONCURRENCY)으로 더 죄며 llm=claude 잡은 1 이다(줄였으면 답의 concurrency_note). 박스의 자리 수는 늘지 않아 둘째 패널은"
                  " 다른 잡이 자리를 기다리지 않을 때만 돈다. 살아 있는 잡을 돌려주면 그 잡이 도는 자리 수를 concurrency 로 싣고, 새 잡이"
                  " 받을 자리 수가 그와 다르면 differs 에 concurrency 를 싣는다(바꾸지 않는다 — 취소한 뒤 새로). 검토 잡에 1 이 아닌 값을"
                  " 주면 422 다.")
# 스키마의 범위(1 ~ 2) — 검사는 REST 와 같은 JobBody 가 한다(검토 잡에 준 값에는 '패널 잡의 칸' 이라는 까닭이 먼저 서게 — SDK 의 칸
# 검증은 일반 글이다, HWAXRisk context-notes CC-33).
_CONCURRENCY_RANGE = {"minimum": 1, "maximum": runner.MAX_JOB_CONCURRENCY}
_A_MODE = "잡 종류 — panels(Tier 패널 잡) · reviews(카드 대조 대상의 전문가별 검토 잡 — 범위는 scope)."
_A_SCOPE = (f"검토 잡의 범위(mode=reviews 만) — {{{', '.join(review_runner.SCOPE_KEYS)}}} 칸마다 비지 않은 목록이고 칸끼리는 AND, 뺀 "
            "칸은 전부다. 전문가는 risk_next_step 의 facts.review_order 를 보고 사용자가 고르며, 모르는 칸 · 이 대상에 없는 값은 422 "
            "scope_invalid 다.")
_A_LLM = (f"판단 LLM — {' · '.join(runner.LLM_CHOICES)}(비우면 glm). claude 는 mode=reviews · panels 둘 다 받고 consent_external 이 "
          "든다(반출 경고는 도구 설명). 사슬이 잇는 쟁점 · 종합 잡도 같은 선택과 동의를 물려받는다(쟁점 잡은 그 사슬이 고른 쟁점만 — 다른 "
          "사람의 GLM 일 · 사람이 올린 쟁점 · 보고서 다시 내기는 GLM 잡으로 간다). 같은 Tier 의 살아 있는 패널 잡이 판단 LLM 이 다르면 그 잡을 "
          "돌려주며 differs 에 llm 을 싣는다.")
_A_EXCLUDE_EVIDENCE = (f"패널 잡(mode=panels)의 브리프에서 뺄 항목 키(선택) — {' · '.join(brief.EXCLUDABLE_ITEMS)} 가운데이고 더할 수는 "
                       "없다. 필수 E0 · E0c · E1 · 잡 메모 M · 그 밖의 값은 422 exclude_evidence_invalid 이고 검토 잡에 주면 422 다. 사용자가 "
                       "고른 것만 준다(잡에 남고 감사 한 행이 선다). 살아 있는 잡을 돌려줄 때는 그 잡이 빼는 항목을 exclude_evidence 로 싣고"
                       "(빼지 않는 잡은 칸이 없다) 준 값과 다르면 differs 에 exclude_evidence 를 싣는다.")
_A_CONSENT_EXTERNAL = ("Claude 반출 동의 — 반출 사실(도구 설명)을 사용자에게 보이고 동의를 받은 뒤에만 JSON true 를 준다(글자 'true' · "
                       "1 은 거절한다). 자동으로 채우지 않는다.")
_A_JOB_ID = ("잡 id — risk_start_job 응답의 job_id · risk_get_coverage 의 job.id(패널 잡) · review.job.id(검토 잡) · risk_next_step "
             "의 facts.job.id.")
_A_ACTION = ("조작 — pause(일시정지) · resume(재개) · cancel(취소 — 되돌릴 수 없다) · retry_failed · skip_failed(검토 잡의 failed "
             "셀을 다시 열거나 사유와 함께 넘긴다).")
_A_ACTION_REASON = (f"retry_failed · skip_failed 의 사유 — {routes.REASON_MIN}~{routes.REASON_MAX}자이고 skip_failed 에는 필수다. 다른 "
                    "action 에 주면 422 다.")
_A_CELL_FILTER = ("retry_failed · skip_failed 의 셀 거름 {"
                  + ", ".join(f"{k}?" for k in review_cells.SELECTOR_FILTER_KEYS if k != "job_id")
                  + f"}}(state 는 {' · '.join(review_cells.CELL_STATES)} 가운데) — job_id 는 이 잡으로 못 박힌다. 다른 action 에 주면 "
                  "422 다.")
_A_ACTION_CONSENT = ("retry_failed · resume 의 동의 — consent_required 를 받으면 범위와 비용을 사용자에게 보이고 동의를 받은 뒤에만 "
                     "true 로 다시 부른다(자동으로 채우지 않는다). 다른 action 에 주면 422 다.")
_A_REPERSIST_PANEL = f"다시 앉힐 패널 id — risk_next_step 의 blocked({runner.REPERSIST_PENDING_CODE}) 의 panels 에 있다."
_A_DISCARD = "참이면 다시 저장을 포기한다 — 엔진 결과는 패널에 남고 좌석은 다음 패널에서 다시 돈다. 같은 결과로 되풀이해 실패할 때만 쓴다."
# 카드 대조 — 검토 단위 · 셀 · 전문가 보고서
_A_UNITS_UNIT = "검토 단위 id(part='manifest' 의 units[].unit_id) — summary · lines · evidence 에 필수이고 manifest 에 주면 422 다."
_A_UNITS_PART = ("manifest(활성 빌드의 단위 목록) · summary(그 단위의 요약 글) · lines(변경 줄 — 소유 + 문맥) · evidence(동결 근거). "
                 "그 밖은 422 다.")
_A_UNITS_OFFSET = (f"건너뛸 항목 수(0부터 — manifest 는 단위, 나머지는 줄 · 근거 행) — 앞 응답의 next_offset 을 준다. 한 번에 약 "
                   f"{UNITS_PAGE_CHARS:,}자다.")
_A_CELL_AGENT = "이 전문가 키의 셀만(risk_get_coverage 의 review.order · 좌석 행의 agent_key)."
_A_CELL_UNIT = "이 검토 단위의 셀만(risk_get_units 의 unit_id)."
_A_CELL_STATE = f"셀 상태로 거른다 — {' · '.join(review_cells.CELL_STATES)}. 그 밖은 422 다."
_A_CELL_LIMIT = (f"한 번에 줄 행 수 — 1~{routes.CELL_LIST_LIMIT_MAX} 사이로 죄고, MCP 결과 상한({MCP_RESULT_CHARS:,}자)을 넘으면 더 "
                 "줄인다(남은 것은 next_offset).")
_A_CELL_JOB = "그 검토 잡 범위의 셀만 — risk_start_job(mode='reviews') 응답의 job_id · risk_get_coverage 의 review.job.id."
_A_EXPERT_AGENT = ("전문가 키(필수, risk_get_coverage 의 review.order · 좌석 행의 agent_key) — 그 전문가 보고서가 마감됐어야 한다"
                   "(아니면 E404).")
_A_EXPERT_PART = f"보고서 부분 — {' · '.join(expert_report.PARTS)}(무엇이 드는지는 도구 설명). 그 밖은 422 다."
_A_EXPERT_UNIT = "한 단위의 줄만(선택, risk_get_units 의 unit_id) — 그 보고서 범위에 없는 단위면 E404 다."
# 쟁점 · 종합 보고서
_A_ISSUE_STATE = "쟁점 상태로 거른다(쉼표로 여럿 — 값은 도구 설명의 상태 목록이고 모르는 값은 0건이다)."
_A_P_CLASS = f"쟁점 등급 — {' · '.join(issues.P_ORDER)} 가운데 하나."
_A_ISSUE_LIMIT = (f"한 번에 줄 행 수 — 1~{routes.ISSUE_LIST_MAX} 사이로 죄고, MCP 결과 상한({MCP_RESULT_CHARS:,}자)을 넘으면 더 줄인다"
                  "(남은 것은 next_offset).")
_A_ISSUE_OFFSET = "건너뛸 행 수(0부터, 쟁점 id 순) — 앞 쪽의 next_offset 을 준다. ledger_rev 가 앞 쪽과 다르면 0 부터 다시 받는다."
_A_SYNTH_PART = f"보고서 부분 — {' · '.join(synth.PARTS)}(무엇이 드는지는 도구 설명). 그 밖은 422 다."
# ECAD 보드(ODB 허브 — 포털 docs/design-risk-review/ecad-1031 ER-01)
_A_ECAD_QUERY = (f"찾을 말(1~{routes.ECAD_QUERY_MAX}자) — 과제 · 모델 · 파일 이름이나 ODB 허브 job_id 다. 후보는 최대 "
                 f"{ecad_adapter.SEARCH_MAX}개이고 더 있으면 truncated 가 참이다.")
_A_ECAD_JOB_ID = ("붙일 보드의 ODB 허브 job_id(16자리 16진) — risk_find_ecad_boards 후보 가운데 사용자가 고른 것을 그대로 준다. null 이면 "
                  "과제의 보드를 뗀다.")
# 과제 주제 — SP 과제 key · 차수(포털 docs/project-insight-graph contracts §9, 과제 인사이트 그래프 M2b)
_A_SP_TASK = (f"붙일 SP 허브 과제 key(최대 {sp_subject.SP_TASK_MAX}자) — find_plm_task 결과 행의 key 를 글자 그대로 준다(운영 허브는 과제명 — "
              "과제코드가 아니다). 앱이 그 사람의 포털 PAT 로 풀이를 다시 불러 같은 key 의 살아 있는 행이 꼭 하나일 때만 적고(아니면 "
              "sp_task_not_confirmed), null 이면 과제의 key 를 뗀다.")
_A_ROUND = (f"차수(선택) — {' · '.join(sp_subject.STAGES)} 가운데 하나다(전각 · 공백 · 대소문자만 맞춘다 — 'dv' · '2차' · 'C2' 는 422 "
            "round_invalid). 주면 과제의 stage 에 코드로 적고, 비우면 stage 는 그대로다.")
_A_FIND_SP_TASK = "SP 허브 과제 key 로 거른다(글자 그대로 — risk_set_project_subject 로 단 key). 비우면 과제를 가리지 않는다."
_A_FIND_ROUND = (f"차수로 거른다 — {' · '.join(sp_subject.STAGES)} 가운데 하나이거나 {sp_subject.ROUND_UNKNOWN}(차수 모름 — stage 가 꼴이 "
                 "아닌 과제만)다. 비우면 모든 차수이고, 그 밖은 422 round_invalid 다.")
_A_ARTIFACT_KIND = (f"설계 자료 종류 — {' · '.join(routes.SUBJECT_ARTIFACTS)}(mcad 는 StepForge project_id · ecad 는 ODB 허브 job_id · cae 는 "
                    "DynaForge 리포트 id — dyna_result 원천의 report_ids). artifact_id 와 함께 준다.")
_A_ARTIFACT_ID = "설계 자료 열쇠(대소문자 무시) — 과제에 붙은 원천의 열쇠와 견준다. artifact_kind 와 함께 준다."
# 단면 자리 찾기(F2 — docs/f2-locate-for-section.md)
_A_LOC_FINDING = ("리스크 항목의 finding id(risk_add_finding 응답 · 등록부 행의 merged.finding_ids) — 이 과제 대상의 finding 이다. 항목 · refdes · net · "
                  "x+y 가운데 하나만 준다.")
_A_LOC_TARGET = "등록부 묶음의 대상 열쇠('snap:<id>' · 'diff:<id>') — cluster_key 와 함께 준다(이 과제의 대상)."
_A_LOC_CLUSTER = "등록부 묶음 열쇠(risk_get_registry 행의 cluster_key) — target_key 와 함께 준다."
_A_LOC_REFDES = (f"보드 부품 refdes(최대 {routes.LOCATE_REFDES_MAX}자) — ODB 허브 get_part_detail 로 좌표 · 면을 그 사람의 PAT 로 읽는다.")
_A_LOC_NET = (f"넷 이름(최대 {routes.LOCATE_NET_MAX}자) — ODB 허브 get_net 의 핀 좌표 bbox 로 자리를 정한다(핀 좌표가 없으면 unknown "
              "net_pins_absent).")
_A_LOC_X = "보드 좌표 x(ODB 좌표계, mm) — y 와 함께 준다."
_A_LOC_Y = "보드 좌표 y(ODB 좌표계, mm) — x 와 함께 준다."
_A_LOC_SIDE = (f"보드 좌표의 면 — {' · '.join(board_transform_module.SIDES)}(선택, x · y 와 함께만). 주면 z 는 그 면이 닿는 CAD 면이고 비우면 보드 "
               "두께 가운데다.")
_A_LOC_ODB = "ODB 허브 job_id(16자리 16진, 선택) — 비우면 과제에 붙은 ECAD 보드다."
_A_LOC_CAD = (f"StepForge project_id(선택, 최대 {routes.LOCATE_CAD_ID_MAX}자) — 비우면 과제의 기구 CAD 원천이다. 등록된 변환은 (보드, CAD 과제) "
              "쌍마다다.")
_A_TF_BODY_PROPOSE = (f"CAD 보드 몸체 경로(StepForge 트리 경로, 선택, 최대 {locate_module.PATH_MAX}자) — 비우면 ODB 외곽 크기에 맞는 몸체 후보를 "
                      "최근 스냅샷에서 주고, 주면 뒤집기 넷마다의 변환 후보와 검증을 준다.")
_A_TF_REMOVE = "참이면 그 (보드, CAD 과제) 쌍의 등록을 뗀다 — 다른 값은 보지 않는다. 거짓(기본)이면 적거나 바꾼다."
_A_TF_BODY = (f"CAD 보드 몸체 경로(StepForge 트리 경로, 최대 {locate_module.PATH_MAX}자) — risk_propose_board_transform 의 board_body_candidates "
              "에서 고른다. 적을 때 필수다.")
_A_TF_MIRROR_X = "x 를 뒤집는가 — 참이면 x_CAD = offset_x − x_ODB, 거짓이면 x_CAD = x_ODB + offset_x 다(JSON 참 · 거짓만)."
_A_TF_MIRROR_Y = "y 를 뒤집는가 — 참이면 y_CAD = offset_y − y_ODB, 거짓이면 y_CAD = y_ODB + offset_y 다(JSON 참 · 거짓만)."
_A_TF_OFFSET_X = "x 원점(mm) — 변환식의 offset_x 다(예 82.13)."
_A_TF_OFFSET_Y = "y 원점(mm) — 변환식의 offset_y 다(예 2.82)."
_A_TF_FACE = (f"ODB top 면이 닿는 CAD 보드 몸체의 면 — {' · '.join(board_transform_module.FACES)}(zmax 위 면 · zmin 아래 면). 한 축만 뒤집으면 "
              "zmin, 아니면 zmax 여야 검증을 지난다(손대칭).")
_A_TF_SOURCE = f"출처 — {' · '.join(routes.TRANSFORM_SOURCES)}(제안 후보를 그대로 적으면 proposed)."
_A_TF_FORCE = ("검증을 지나지 못한 변환을 그래도 적는다 — 사용자가 거절 까닭을 보고 확인한 뒤에만 참으로 주고 자동으로 채우지 않는다(reason "
               "필수 · status forced · 감사에 남는다).")
_A_TF_REASON = f"강제로 적는 사유(최대 {routes.TRANSFORM_REASON_MAX}자) — force 가 참이면 필수이고 감사 행에 남는다."
_A_ITEM_FINDING = "위치를 달 finding id(risk_add_finding 응답 · 등록부 행의 merged.finding_ids) — target_key+cluster_key 와 둘 중 하나만 준다."
_A_ITEM_PART = (f"항목 위치의 CAD 몸체 경로(StepForge 트리 경로, 최대 {locate_module.PATH_MAX}자) — point 와 둘 다 null 이면 위치를 뗀다.")
_A_ITEM_POINT = "항목 위치의 MCAD 점 {x, y, z, unit} — 길이는 mm 이고 unit 은 mm 만 받는다. part 와 둘 다 null 이면 위치를 뗀다."
_A_FIND_LIMIT = (f"한 번에 줄 과제 수 — 1~{routes.SUBJECT_LIMIT_MAX} 사이로 죄고(기본 {routes.SUBJECT_LIMIT_DEFAULT}), MCP 결과 상한"
                 f"({MCP_RESULT_CHARS:,}자)을 넘으면 더 줄인다(남은 것은 next_offset).")

# 인자 스키마의 허용값 · 항목 꼴(contract C3 · C4 · C5) — 값은 검사하는 코드의 상수에서 읽고, 상수가 없는 셋(엔진 표기 · 대상 종류 · same-as 결정)은
# 검사하는 줄과 같은 값을 여기 둔다(tests/test_mcp_contract.py 가 그 줄과 맞춘다). 스키마에만 싣는다 — 검사 · 거절 글은 앱 그대로다.
_ENGINES: tuple[str, ...] = ("mcp", "web")                      # routes.complete_panel 의 engine 검사
_TARGET_KINDS: tuple[str, ...] = ("diff", "snap")               # routes.create_target 의 kind 검사
_SAMEAS_DECISIONS: tuple[str, ...] = ("confirm", "reject")      # entry.decide_sameas 의 decision 검사
_MECHANISM_VALUES: tuple[str, ...] = (routes.HUMAN_UNCLASSIFIED, *taxonomy.mechanism_majors(),
                                      *(str(row["code"]) for row in taxonomy.load_taxonomy()["axes"]["mechanism"]))
_X_PAGE = {"minimum": 1}                                        # 쪽은 1부터 — 범위 밖은 앱의 422(pages_total 은 detail)
_X_ADH_SCOPE = {"properties": {
    "team": {"type": "string", "description": "AIDataHub 팀 — 사용자가 확인한 값 그대로 적는다."},
    "group": {"type": "string", "description": "AIDataHub 그룹 — 사용자가 확인한 값 그대로 적는다."}}}
_X_SOURCE_REF = {"properties": {
    "stepforge_project_id": {"type": "string", "description": "kind=mcad 의 필수 — StepForge 과제 id."},
    "detect_job_id": {"type": "string", "description": "kind=mcad 선택 — StepForge 계면 검출 잡 id(주면 간섭 · 간극까지 읽는다)."},
    "session_id": {"type": "string", "description": "kind=dyna 의 필수 — DynaForge 세션 id(본인 세션)."},
    "file_id": {"type": "string", "description": "kind=dyna 의 필수 — 그 세션의 덱 파일 id."},
    "report_ids": {"type": "array", "description": "kind=dyna_result — DynaForge 결과 리포트 id 목록(캡처의 report_ids 가 덮는다)."}}}
_X_SCOPE = {"properties": {
    "agents": {"type": "array", "items": {"type": "string"},
               "description": "전문가 키 목록 — risk_next_step 의 facts.review_order 에서 사용자가 고른다."},
    "domains": {"type": "array", "items": {"type": "string"}, "description": "영역 코드 목록 — 이 대상의 검토 순서에 있는 영역만."},
    "tiers": {"type": "array", "items": {"type": "string", "enum": list(planner.TIERS)}, "description": "Tier 목록."},
    "unit_ids": {"type": "array", "items": {"type": "string"}, "description": "검토 단위 id 목록(risk_get_units 의 unit_id)."}}}
_X_CELL_FILTER = {"properties": {
    "agent_key": {"type": "string", "description": "이 전문가 키의 셀만."},
    "unit_id": {"type": "string", "description": "이 검토 단위의 셀만."},
    "domain": {"type": "string", "description": "이 영역 코드의 셀만."},
    "error_code": {"type": "string", "description": "이 실패 까닭 코드의 셀만."},
    "state": {"type": "string", "enum": list(review_cells.CELL_STATES), "description": "셀 상태."}}}
_X_ITEM_POINT = {"required": ["x", "y", "z"], "properties": {
    "x": {"type": "number", "description": "MCAD x(mm)."},
    "y": {"type": "number", "description": "MCAD y(mm)."},
    "z": {"type": "number", "description": "MCAD z(mm)."},
    "unit": {"type": "string", "description": "길이 단위 — mm 만 받는다(비우면 mm, 다른 값은 422 unit_unsupported)."}}}
_X_TURNS = _items(
    persona={"type": "string", "description": "좌석 키 — 비면 그 항목은 세지 않는다."},
    round={"type": "integer", "description": "라운드(1부터)."},
    say={"type": "string", "description": "발언 글."},
    position={"type": "string", "description": "입장 요지(선택)."},
    stance={"type": "string", "description": "agree · conditional · oppose · abstain(그 밖은 conditional)."})
_X_OMITTED = _items(source={"type": "string", "description": "근거 출처 표기."},
                    text={"type": "string", "description": "좌석에 못 간 까닭 한 줄."})
_X_CITES = _items(ref={"type": "string", "description": "참조 '<스킴>:<본문>'(risk_claims_for_ref 의 ref 문법)."},
                  quote={"type": "string", "description": "인용 글(선택)."})
_X_DECISIONS = _items(
    a_stable={"description": "risk_get_sameas 의 pairs 행 a_stable 그대로."},
    b_stable={"description": "risk_get_sameas 의 pairs 행 b_stable 그대로."},
    decision={"type": "string", "enum": list(_SAMEAS_DECISIONS), "description": "confirm · reject."},
    evidence={"description": "결정 근거(선택) — 함께 남는다."})


@mcp.tool(annotations=_READ)
def risk_list_projects() -> dict:
    """여기서 시작한다(읽기 전용) — 부른 사람이 볼 수 있는 심사 과제 목록 {projects[]} 을 쪽 없이 전부 준다, 과제마다 id · code · name · stage · targets(심사 대상 열쇠 target_key — 'diff:<id>' · 'snap:<id>') · last_snapshot_id · 원천(sources — kind · app_key · status) · 커버리지 · 완결 level · my_role(내 역할 — 서비스 · 조직 공개로만 보이면 null)이다, 다른 도구가 받는 id(project_id · snapshot_id · diff_id · target_key)를 여기서 얻는다, 과제 하나가 어디까지 왔고 다음에 무엇을 부를지는 risk_next_step(project_id), SP 과제 key · 차수로 찾기는 risk_find_projects_by_subject 다."""
    # 다른 도구가 전부 id 를 인자로 받는데 그 id 를 알아낼 길이 이것뿐이다(발견 도구 부재가 나머지를 잠근다).
    def listing() -> dict:
        caller = _caller()
        # 카드의 my_role 은 부른 사람의 역할이다 — service · 조직 공개로만 보이는 과제는 null.
        return routes.projects_payload(project_ids=routes.visible_projects(caller), viewer=caller.get("email"))

    return _guarded(listing)


@mcp.tool(annotations=_READ)
def risk_get_coverage(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                      with_seats: Annotated[bool, Field(description=_A_WITH_SEATS)] = True,
                      domain: Annotated[str | None, Field(description=_A_COV_DOMAIN)] = None,
                      order_offset: Annotated[int | None, Field(description=_A_ORDER_OFFSET)] = None,
                      seat_offset: Annotated[int, Field(description=_A_SEAT_OFFSET)] = 0) -> dict:
    """심사 진행판 — 도메인별 상태·미착석 수·완결 레벨·잡 상태와 좌석 행(with_seats=False 면 카운트만, 좌석이 많으면 seat_offset 부터 한 번에 약 2만 5천 자씩 주고 next_seat_offset 으로 이어 받는다), 카드 대조 대상의 review 칸은 검토 순서를 영역마다 영역 안 순위 1~3 만 싣고(review.order_page 에 전체 셈) order_offset 을 주면 그 자리부터 검토 순서 전부를 쪽으로 준다(좌석 행 없이, next_order_offset 으로 이어 받는다), 완결 잔여(qualifiers)의 목록 칸(미토의 쟁점 문장 · 몰린 칸 · 쟁점 id 따위)은 앞 5개와 수(<칸>_n)만 준다(전부는 웹 REST GET /api/targets/{key}/closure)."""
    # '더 돌려야 하나, 끝났나' 의 근거. 등록부는 판정 행만 주고 좌석이 몇 개 비었는지는 말하지 않는다.
    # 359명 로스터에서 검토 순서 전부(약 9만 자)·좌석 행 전부(약 12만 자)는 MCP 결과 상한을 넘어 본문을 잃는다(R3B-1) — 둘 다
    # 자르지 않고 쪽으로 나눈다. REST 진행판은 전부를 싣는다.
    def call() -> dict:
        owner_sub = routes.mcp_scope_owner("target", target_key, _caller())
        out = routes.coverage_payload(target_key, owner_sub=owner_sub)
        review = out.get("review")
        if review is not None and review.get("job") is not None:
            review["job"] = routes.mcp_job_brief(review["job"])     # 범위 · 워커는 수와 앞 몇(반대 검토 MEDIUM 12)
        if out.get("qualifiers") is not None:
            out["qualifiers"] = routes.mcp_qualifiers(out["qualifiers"])     # 잔여의 목록 칸도 앞 몇과 수(review1 M9)
        if order_offset is not None:
            if review is None:
                raise AppError("E100", "order_offset 은 카드 대조 대상의 검토 순서 쪽이다 — 이 대상에는 검토 순서가 없다.", 422)
            full = list(review["order"])
            return _fit_list(lambda take: {**out, "review": {**review, **routes.review_order_page(full, order_offset, take)}},
                             len(full), lambda page: len(page["review"]["order"]))
        seats = routes.seats_payload(target_key, domain, owner_sub=owner_sub)["seats"] if with_seats else []

        def seat_page(take: int) -> dict:
            skip = max(0, int(seat_offset))
            rows = seats[skip:skip + take]
            page = {**out, "seats": rows}
            if skip or skip + len(rows) < len(seats):
                page["seats_page"] = {"total": len(seats), "offset": skip, "shown": len(rows)}
                if skip + len(rows) < len(seats):
                    page["next_seat_offset"] = skip + len(rows)
            return page

        # 359명에서는 좌석을 한 줄로 줄여도 진행판의 나머지(검토 순서 요약 · 품질 칸)만으로 상한을 넘는다(재설계 M3 C3-11 — 운영처럼
        # 품질 칸을 꽂은 규모 시험에서 26,579자) — 검토 순서 요약을 영역마다 앞 순위 3 → 2 → 1 명으로 줄인다(_fit_guide 와 같은
        # 규칙, 전부는 order_offset 쪽).
        full = list(review["order"]) if review is not None else []
        for top in range(routes.REVIEW_ORDER_TOP, 0, -1):
            if review is not None:
                review.update(routes.review_order_brief(full, top=top))
            page = _fit_list(seat_page, len(seats), lambda page: len(page["seats"])) if with_seats else out
            if review is None or _wire_chars(page) <= MCP_RESULT_CHARS:
                break
        return page

    return _guarded(call)


@mcp.tool(annotations=_READ)
def risk_list_panels(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                     kind: Annotated[str | None, Field(description=_A_PANEL_KIND)] = None) -> dict:
    """이 대상에서 이미 돈 패널 목록(읽기 전용) — {target_key, panels[]} 이고 패널마다 id · 좌석 · 라운드 · 엔진 · 상태 · 품질 · 모델 · 보고서 id · kind(coverage 좌석을 채우는 패널 · issue 쟁점 패널) · 쟁점 패널이면 issue_id 다, panel_id 의 출처라 좌석 발언 · 결정문은 risk_get_panel_transcript(panel_id), 진행판은 risk_get_coverage 로 본다, kind 로 거르고 패널 차례로 전부 준다."""
    def panels(key: str, *, owner_sub: str) -> dict:
        return routes.panels_payload(key, owner_sub=owner_sub, kind=kind)

    return _scoped("target", target_key, panels, target_key)


@mcp.tool(annotations=_READ)
def risk_get_panel_transcript(panel_id: Annotated[str, Field(description=_A_PANEL_ID)]) -> dict:
    """패널 한 건의 좌석 발언 · 결정문 · risk_spec 조회(읽기 전용) — {panel_id, decision_text, turns[], risk_spec(못 읽었으면 null)} 을 준다, panel_id 는 risk_list_panels 에서 얻는다, Claude 보충 회차(risk_get_brief → risk_submit_panel_result) 전에 읽어 이미 제기된 것을 다시 내지 않게 하고, 그 대상의 판정 행 전체는 risk_get_registry 로 본다."""
    return _scoped("panel", panel_id, routes.panel_transcript_payload, panel_id)


@mcp.tool(annotations=_READ)
def risk_taxonomy(part: Annotated[str, Field(description=_A_TAX_PART, json_schema_extra=_enum(routes.TAXONOMY_PARTS))] = "index",
                  offset: Annotated[int, Field(description=_A_TAX_OFFSET)] = 0) -> dict:
    """통제 어휘 — severity·judgement·direction·domain 등 허용값(추측해 넣으면 422 다), part='index' 는 메커니즘 밖의 축 전부·어휘 색인·메커니즘 → 영역 배정표의 머리(review_status — 승인 전이면 draft), part='mechanism' 은 메커니즘 행, 'mech_owners' 는 배정표 행(owners·related), 'maps' 는 동의어·실패 사상, 'labels' 는 축별 표기 규칙(등급 [등급 A조] · 증거 유형 유형① · 주의 등급 주의 A · 판정 SP 키 VRD-COND 꼴 — 근거 묶음 · 보고 묶음이 이 표시 글만 쓴다)이고, 행 쪽은 약 2만 5천 자씩 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(자르지 않는다)."""
    def call() -> dict:
        if part in ("mechanism", "mech_owners"):
            total = routes.taxonomy_payload(part, offset=0)["total"]
            return _fit_rows(lambda take: routes.taxonomy_payload(part, offset=offset, limit=take), max(1, total))
        return routes.taxonomy_payload(part, offset=offset)

    return _guarded(call)


@mcp.tool(annotations=_READ)
def risk_get_precedents(diff_id: Annotated[str, Field(description=_A_DIFF_ID)]) -> dict:
    """선례 조회(읽기 전용) — 이 변경 비교(diff)의 대상과 같은 subject 의 과거 판정과 델타 선례(이 변경이 전에도 문제였나)를 {delta_priors, clusters(다른 과제의 등록부 묶음), rule_hits, pattern_candidates[{pattern_id, status, n_projects, precision}]} 로 준다, 다른 과제의 행은 그 비교의 주인과 부른 사람이 둘 다 볼 수 있는 과제의 것만이다, 변경의 위험을 설명할 때 risk_get_diff(part='summary') 다음에 부르고, 비슷한 과제 찾기는 risk_similar_projects 다."""
    # 다른 과제의 행은 소유자와 실제로 부른 사람 둘 다 볼 수 있는 과제의 것만이다(D46) — 범위 판정 · 쓰기는 그대로 소유자로 돈다(D44).
    return _scoped("diff", diff_id, lambda d, *, owner_sub: routes.brief_module.precedents(
        routes.get_store(), d, owner_sub=owner_sub, caller_projects=set(routes.visible_projects(_caller()))), diff_id)


@mcp.tool(annotations=_READ)
def risk_similar_projects(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                          k: Annotated[int, Field(description=_A_SIMILAR_K)] = 5) -> dict:
    """비슷한 과제 top-k(읽기 전용) — 네 경로를 섞지 않고 따로 준다 — {lineage(앞 리비전 계보), vector(스냅샷 벡터), text(서술), subject(같은 subject), merged(경로를 가중 합친 목록 — k 는 벡터 · 서술 경로와 이것에 건다), corpus_n, reason{vector, text}(경로가 비었으면 그 까닭)}, MCP 길은 서술 검색(AIDataHub)을 부르지 않아 text 는 비고 reason.text 가 까닭을 말한다, 다른 과제는 그 과제의 주인과 부른 사람이 둘 다 볼 수 있는 것만이다, 같은 변경의 과거 판정은 risk_get_precedents 다."""
    # 다른 과제는 소유자와 실제로 부른 사람 둘 다 볼 수 있는 것만이다(D46) — 구성원이 소유자만 보는 과제를 알게 되지 않는다.
    return _scoped("project", project_id, lambda pid, *, owner_sub: routes.brief_module.similar_projects(
        routes.get_store(), pid, max(1, min(SIMILAR_K_MAX, int(k))), owner_sub=owner_sub,
        caller_projects=set(routes.visible_projects(_caller()))), project_id)


@mcp.tool(annotations=_READ)
def risk_get_snapshot(snapshot_id: Annotated[str, Field(description=_A_SNAPSHOT_ID)],
                      part: Annotated[str, Field(description=_A_SNAP_PART, json_schema_extra=_enum(routes.SNAPSHOT_PARTS))],
                      offset: Annotated[int, Field(description=_A_SNAP_OFFSET)] = 0) -> dict:
    """스냅샷 조회(part ∈ ir|state|nodes|edges|calls|rule_hits, nodes·edges 는 한 번에 500 + truncated 이고 next_offset 을 offset 으로 주면 이어 받는다), 답마다 provenance(원천의 앱 키 · 단계 신호 · 판 · 환경 · 개수와 모르는 칸의 까닭 · 경고 — risk_get_provenance 와 같은 꼴)가 붙는다."""
    limit = NODE_LIMIT if part in ("nodes", "edges") else None

    def call(key: str, *, owner_sub: str) -> dict:
        out = routes.snapshot_part(key, part, owner_sub=owner_sub, limit=limit, offset=offset)
        return _fit_provenance({**out, "provenance": ledger_routes.snapshot_provenance(key)})

    return _scoped("snapshot", snapshot_id, call, snapshot_id)


@mcp.tool(annotations=_READ)
def risk_get_diff(diff_id: Annotated[str, Field(description=_A_DIFF_ID)],
                  part: Annotated[str, Field(description=_A_DIFF_PART, json_schema_extra=_enum(routes.DIFF_PARTS))],
                  change_kind: Annotated[str | None, Field(description=_A_CHANGE_KIND)] = None,
                  q: Annotated[str | None, Field(description=_A_DIFF_Q)] = None,
                  offset: Annotated[int, Field(description=_A_DIFF_OFFSET)] = 0,
                  limit: Annotated[int | None, Field(description=_A_DIFF_LIMIT)] = None) -> dict:
    """diff 조회(part ∈ diff|summary|events|lines) — lines 는 브리프 변경 목록과 같은 줄 전부라 변경이 많으면 limit·offset 으로 나눠 받는다(Claude Code 는 MCP 결과가 약 25,000토큰을 넘으면 본문 대신 파일 저장 안내를 준다), change_kind(쉼표로 여럿)·q(이름·코드)로 거르고 offset 은 0 부터, events 는 한 번에 ≤500 이고 next_offset 으로 이어 받는다."""
    if part == "events" and limit is None:
        limit = EVENT_LIMIT
    return _scoped("diff", diff_id, routes.diff_part, diff_id, part, limit=limit, offset=offset,
                   change_kind=change_kind, q=q)


@mcp.tool(annotations=_READ)
def risk_get_registry(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                      status: Annotated[str | None, Field(description=_A_REG_STATUS)] = None,
                      severity: Annotated[str | None, Field(description=_A_REG_SEVERITY)] = None,
                      domain: Annotated[str | None, Field(description=_A_REG_DOMAIN)] = None,
                      offset: Annotated[int, Field(description=_A_REG_OFFSET)] = 0,
                      attention: Annotated[str | None, Field(description=_A_ATTENTION)] = None,
                      unit_id: Annotated[str | None, Field(description=_A_REG_UNIT)] = None) -> dict:
    """타깃 등록부(rr_registry 행 한 번에 최대 200 + verdict 후보) 조회, status·severity·domain·attention(주의 등급 A·B·C·D — 쉼표로 여럿)·unit_id 로 거르고 한 번에 약 2만 5천 자 안에서 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(자르지 않는다), 쪽은 (family_key, cluster_key) 순이고 쪽마다 ledger_rev(거른 목록 전체의 지문)가 오니 앞 쪽과 다르면 그사이 원장이 바뀐 것이라 offset 0 부터 다시 받는다, 카드 대조 대상의 행에는 지지 수 넷(전문가·영역·단위·검증)·주의 등급·쟁점 상태와 merged.claimed(hold 전 주장값)·distribution 이 있다, 행에 merged_json 은 없고(merged 와 같은 내용) 한 행이 혼자 상한을 넘으면 merged 의 긴 목록을 앞 몇 개와 원래 길이(merged.lists_total)로 준다(전부는 웹 REST GET /api/targets/{key}/registry), 답에 그 대상 스냅샷의 provenance(원천 출처 표지 — risk_get_provenance 꼴)가 붙는다."""
    def rows(key: str, *, owner_sub: str) -> dict:
        def page(take: int, keep: int | None = None) -> dict:
            out = routes.registry_payload(key, owner_sub=owner_sub, status=status, severity=severity, domain=domain,
                                          attention=attention, unit_id=unit_id, limit=take, offset=offset)
            return {**out, "rows": [_registry_row(r, keep) for r in out["rows"]], "provenance": shown["provenance"]}

        def fit() -> dict:
            out = _fit_rows(page, REGISTRY_LIMIT)
            for keep in REGISTRY_LIST_KEEP:
                if _wire_chars(out) <= MCP_RESULT_CHARS:
                    break
                out = page(len(out["rows"]), keep)      # 한 행이 혼자 넘는다 — 그 행의 긴 목록을 줄인다(next_offset 은 그대로)
            return out

        # 출처 표지(RK-06)는 첫 쪽에 전부, 뒤 쪽 · 와이어가 모자란 쪽에는 짧은 꼴(경고 코드 · 검사 상태 — 전부는 risk_get_provenance)이다.
        full = ledger_routes.target_provenance(key)
        shown = {"provenance": full if not offset else provenance_module.brief(full)}
        out = fit()
        if _wire_chars(out) > MCP_RESULT_CHARS and shown["provenance"] is full and full is not None:
            shown["provenance"] = provenance_module.brief(full)
            out = fit()
        return out

    return _scoped("target", target_key, rows, target_key)


# 등록부 MCP 행 — merged_json 은 merged 와 같은 내용이라 빼고(행 길이의 4할), 한 행이 혼자 와이어를 넘으면 merged 의 긴 목록(원자 id ·
# 제기자 · 인용 …)을 앞 몇 개로 줄이고 원래 길이를 merged.lists_total 에 적는다(review1 H5 — 359명에서 제기자 240명 행 하나가 4만 자라
# 본문과 next_offset 을 함께 잃었다). 전부는 REST GET /api/targets/{key}/registry 다(행 모양 그대로).
REGISTRY_LIST_KEEP: tuple[int, ...] = (20, 5, 1, 0)


def _registry_row(row: dict, keep: int | None) -> dict:
    out = {k: v for k, v in row.items() if k != "merged_json"}
    merged = row.get("merged")
    if keep is None or not isinstance(merged, dict):
        return out
    slim, totals = {}, {}
    for name, value in merged.items():
        if isinstance(value, list) and len(value) > keep:
            slim[name], totals[name] = value[:keep], len(value)
        else:
            slim[name] = value
    return {**out, "merged": {**slim, "lists_total": totals} if totals else slim}


@mcp.tool(annotations=_READ)
def risk_claims_for_ref(ref: Annotated[str, Field(description=_A_REF)],
                        offset: Annotated[int, Field(description=_A_CLAIM_OFFSET)] = 0) -> dict:
    """참조 하나에 앵커된 주장 목록(읽기 전용) — ref('<스킴>:<본문>', 예 p:0123456789ab)를 인용한 패널 판정 · 사람 finding 의 주장을 부른 사람이 볼 수 있는 과제 안에서 한 번에 최대 100건 준다(truncated 면 next_offset 을 offset 으로 주고 이어 받는다 — 자르지 않는다), 부품 · 계면 · 변경 하나가 어디서 문제로 지목됐나를 볼 때 쓰고, 대상 하나의 판정 행 전체는 risk_get_registry 다."""
    # 단일 id 가 아니라 역색인이라 문지기 대신 caller 가 보는 과제 집합으로 결과를 좁힌다(§8.2.5 ②).
    return _guarded(lambda: routes.claims_for_ref(
        ref, limit=CLAIM_LIMIT, projects=routes.visible_projects(_caller()), offset=offset))


@mcp.tool(annotations=_ann(read=False, idempotent=False, world=True))
def risk_get_brief(target_key: Annotated[str, Field(description=_A_BRIEF_TARGET)],
                   brief_token: Annotated[str, Field(description=_A_BRIEF_TOKEN)],
                   tier: Annotated[str, Field(description=_A_BRIEF_TIER, json_schema_extra=_enum(planner.TIERS))] = "B") -> dict:
    """토큰의 패널 브리프 1건 받기(panels[0].delib_opts.evidence 가 근거 E0~E9 이고 항목의 result_chars 는 옮겨 적기 대조용 원문 길이, 옛 한도에 잘린 것은 brief_clipped·brief_notice) — 열쇠는 brief_token(사용자가 웹 화면에서 복사해 준다)이고 결과를 낼 수 있는 신원(게이트웨이 위임으로 확인된 그 대상 과제의 주인 · 편집자)에게만 열며 tier='A' 는 웹 전용이다, 부를 때마다 그 패널의 브리프를 지금 조립해 원장에 동결(덮어씀)하고 패널 품질 칸을 적으므로 읽기 도구가 아니다, 결과는 panels[0].panel_id 로 risk_submit_panel_result 에 낸다."""
    if tier == "A":
        return {"error": "tier_a_web_only"}

    def call() -> dict:
        # 토큰의 쓰임은 이 신원의 결과 제출(risk_submit_panel_result)뿐이다 — 제출이 거절될 신원이면 동결·패널 품질을 쓰기 전에
        # 제출과 같은 코드로 거절한다. 종전에는 토큰만 대조해 브리프를 내주고, 몇 시간 심의 뒤 제출에서야 거절됐다(RV-1).
        ident = routes.mcp_identity(_request())
        entry.require_delegate(ident)
        # 그다음은 UI·REST 가 발급한 토큰 대조다 — 불일치·만료는 {error:'brief_token_invalid'}(§8.2.5), 결과를 낼 수 없는 신원(남)의 패널
        # 토큰은 E404 · 보기는 role_insufficient(제출과 같은 문 — 그 대상 과제의 주인 · 편집자, MB-14).
        return routes.brief_by_token(target_key, brief_token, tier, writer=ident)

    return _guarded(call)


@mcp.tool(annotations=_ann(read=False, destructive=True, idempotent=False))
def risk_submit_panel_result(
    panel_id: Annotated[str, Field(description=_A_SUBMIT_PANEL)],
    engine: Annotated[str, Field(description=_A_ENGINE, json_schema_extra=_enum(_ENGINES))],
    decision_text: Annotated[str, Field(description=_A_DECISION)],
    turns: Annotated[list[dict], Field(description=_A_TURNS, json_schema_extra=_X_TURNS)],
    report_id: Annotated[int | None, Field(description=_A_REPORT_ID)] = None,
    *,
    actor: Annotated[str, Field(description=_A_SUBMIT_ACTOR)],
    model: Annotated[str | None, Field(description=_A_MODEL)] = None,
    evidence_omitted: Annotated[list[dict] | None, Field(description=_A_OMITTED, json_schema_extra=_X_OMITTED)] = None,
) -> dict:
    """패널 결과 제출 — 쓰기: 낼 패널 · 결정문을 사용자에게 확인한 뒤 부른다, REST POST /api/panels/{id}/complete 와 같은 함수이고 게이트웨이 위임으로 확인된 그 대상 과제의 주인 · 편집자만 낸다, panel_id 는 risk_get_brief 의 panels[0].panel_id · 좌석 발언은 엔진 심의면 deliberate_transcript(full=true) 에서 옮긴다, 결정문의 risk_spec 이 판정 원자로 앉고(못 읽으면 spec_parse_failed) 다시 내면(done · error 패널) 그 패널의 판정이 새로 선다, actor 는 미검증 표기이고 evidence_omitted=[{source,text}] 는 좌석에 못 간 근거다, 쟁점 패널은 issue_panel_web_only 다."""
    def call() -> dict:
        # 소유권은 도달한 위임 신원이 정한다 — 자칭 actor 를 열쇠로 쓰면 남이 actor=<소유자> 로 남의 패널을 종결한다(SEC-5).
        ident = routes.mcp_identity(_request())
        entry.require_delegate(ident)
        # 그 대상 과제의 주인 · 편집자가 낸다(웹 제출과 같은 문 — MB-14). 남의 패널은 없는 패널과 같다 — 종류도 말하지 않는다(남 숨김 훑기).
        owner_sub = routes._panel_writer(panel_id, ident)
        routes._panel_row(panel_id, owner_sub)
        # 쟁점 패널(M3 S3-7)은 웹 러너가 돌리고 고쳐 다시 내는 것도 웹·REST 다 — Claude 에서는 지켜본다(risk_get_issues).
        if routes.panel_kind(panel_id) == "issue":
            return {"error": "issue_panel_web_only",
                    "message": "쟁점 패널은 웹 러너가 돌린다 — Claude 에서는 risk_get_issues 로 지켜본다."}
        return routes.complete_panel(
            panel_id, engine=engine, decision_text=decision_text, turns=list(turns or []),
            report_id=report_id, conv_id=None, events=None, model=model,
            # 심의가 좌석에 주지 못한 근거(본문 없음 · 건수 · 예산 초과). 종전엔 받을 자리가 없어 오케스트레이터의
            # 반환값에만 남았고, 얹어 보내도 말없이 버려졌다. 웹 러너가 엔진 카드를 적는 자리에 같이 남긴다.
            evidence_omitted=evidence_omitted,
            # actor 는 호출자 신고값이라 quality_json 표기로만 남고 회수 격리(actor_verified=false)도 종전 그대로다(§6.11).
            actor=actor, actor_verified=False, owner_sub=owner_sub,
        )

    return _guarded(call)


@mcp.tool(annotations=_ann(read=False, idempotent=False))
def risk_add_finding(
    target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
    claim: Annotated[str, Field(description=_A_CLAIM)],
    cites: Annotated[list[dict], Field(description=_A_CITES, json_schema_extra=_X_CITES)],
    *,
    actor: Annotated[str, Field(description=_A_FINDING_ACTOR)],
    direction: Annotated[str, Field(description=_A_DIRECTION, json_schema_extra=_enum(routes.HUMAN_DIRECTIONS))] = "risk",
    domain: Annotated[str | None, Field(description=_A_FINDING_DOMAIN, json_schema_extra=_enum(routes.human_domains(), optional=True))] = None,
    mechanism: Annotated[str, Field(description=_A_MECHANISM, json_schema_extra=_enum(_MECHANISM_VALUES))] = "unclassified",
    mechanism_detail: Annotated[str | None, Field(description=_A_MECH_DETAIL)] = None,
    change_kind: Annotated[str | None, Field(description=_A_FINDING_CHANGE)] = None,
    subject_key: Annotated[str | None, Field(description=_A_SUBJECT_KEY)] = None,
    subject_names: Annotated[list[str] | None, Field(description=_A_SUBJECT_NAMES)] = None,
    severity: Annotated[str | None, Field(description=_A_SEVERITY, json_schema_extra=_enum(routes.HUMAN_SEVERITIES, optional=True))] = None,
    judgement: Annotated[str | None, Field(description=_A_JUDGEMENT, json_schema_extra=_enum(routes.HUMAN_JUDGEMENTS, optional=True))] = None,
    warrant: Annotated[str | None, Field(description=_A_WARRANT)] = None,
) -> dict:
    """사람 finding 등록 — 쓰기: 어느 대상에 어떤 주장 · 인용 · 어휘를 넣을지 사용자에게 확인한 뒤 부른다, REST POST /api/targets/{key}/findings 와 같은 함수이고 부를 때마다 새 행이다, 작성자는 게이트웨이 위임으로 확인된 신원이고 actor 는 신원이 아니다, 통제 어휘(direction · domain · mechanism · severity · judgement)는 risk_taxonomy 의 허용값만이고 밖의 값은 422 taxonomy_invalid 와 허용값이다, 인용 0건은 422 cites_required 다, 들어간 행은 risk_get_registry 에서 본다."""
    body = routes.HumanFindingBody(
        direction=direction, domain=domain, mechanism=mechanism, mechanism_detail=mechanism_detail,
        change_kind=change_kind, subject_key=subject_key, subject_names=list(subject_names or []),
        severity=severity, judgement=judgement, claim=claim, warrant=warrant, cites=list(cites or []),
    )

    def call() -> dict:
        # 작성자·소유권은 도달한 위임 신원이다 — actor 는 옛 계약이라 받지만 쓰지 않는다(SEC-5).
        ident = routes.mcp_identity(_request())
        entry.require_delegate(ident)
        return routes.create_human_finding(target_key, body, ident=ident)

    return _guarded(call)


# ================================================================ Claude 입구(PLAN M1 · context-notes D-23)
# 실사용 팀은 Claude 에서 MCP 로 심의를 돌린다. 위 14종은 읽기와 결과 제출뿐이라 Claude 에서는 과제를 올리거나 심사를 시작할
# 수 없었고, 그래서 Claude 로 돈 심사가 원장에 한 건도 없었다. 아래 12종은 웹 화면이 부르는 REST 라우트를 같은 신원으로
# 감싼다(남의 과제는 라우트의 소유권 검사가 막는다). 심사는 앱의 러너가 돌리고 Claude 는 시작하고 지켜본다.
# 신원은 도달한 자격(게이트웨이 위임 단언·개인 Bearer)이고 자칭 actor 는 없다. 쓰기는 그 가운데 게이트웨이 위임으로 확인된
# 단언(X-Hwax-Delegate-Email 로 발급)일 때만 한다(entry.require_delegate). 비밀(PAT)은 인자로 받지 않는다.
# 같은 호출을 두 번 해도 같은 행이다 — 게이트웨이의 사람별 길은 실패하면 한 번 더 부른다.
@mcp.tool(annotations=_READ)
async def risk_next_step(project_id: Annotated[str | None, Field(description=_A_NEXT_PROJECT)] = None) -> dict:
    """Claude 입구의 길잡이(읽기 전용) — 과제가 어느 단계(소스·캡처·리비전·same-as·비교·심사 대상·명단·잡·결과)이고 무엇이 막혔는지(고칠 곳 fix)와 다음에 부를 도구·인자(next)를 한 번에 준다, project_id 없이 부르면 내 과제 목록이고 acting_as 는 이 호출이 누구로 해석됐는지다, 과제 구성원(편집자 · 보기)도 부를 수 있고 project.my_role 이 내 역할이다 — 보기에게는 쓰기 걸음 대신 role_insufficient 막힘이 선다(쓰기는 과제 주인 · 편집자만), 과제를 주면 provenance(원천 출처 표지 — risk_get_provenance 꼴)가 붙는다."""
    return _fit_guide(await _entry(entry.next_step, project_id=project_id))


@mcp.tool(annotations=_ann(read=False))
async def risk_create_project(code: Annotated[str, Field(description=_A_CODE)],
                              name: Annotated[str, Field(description=_A_NAME)],
                              classification: Annotated[str, Field(description=_A_CLASSIFICATION, json_schema_extra=_enum(routes.CLASSIFICATIONS))],
                              stage: Annotated[str | None, Field(description=_A_STAGE)] = None,
                              predecessor_project_id: Annotated[str | None, Field(description=_A_PREDECESSOR)] = None,
                              product_code: Annotated[str | None, Field(description=_A_PRODUCT_CODE)] = None,
                              adh_scope: Annotated[dict | None, Field(description=_A_ADH_SCOPE, json_schema_extra=_X_ADH_SCOPE)] = None) -> dict:
    """심사 과제 만들기 — 쓰기: 사용자에게 과제 코드·이름·등급(classification=internal|confidential, 반출 경계)을 확인한 뒤 부른다, 웹 POST /api/projects 와 같은 함수이고 호출자 소유라 그 사람의 웹 과제 목록에 그대로 뜬다, 같은 code 를 다시 보내면 기존 과제를 돌려준다(created:false), 새 리비전이 소스 앱의 다른 프로젝트면 predecessor_project_id 로 앞 과제를 잇는다."""
    return await _entry(entry.create_project, code=code, name=name, classification=classification, stage=stage,
                        predecessor_project_id=predecessor_project_id, product_code=product_code,
                        adh_scope=adh_scope)


@mcp.tool(annotations=_ann(read=False, world=True))
async def risk_add_source(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                          kind: Annotated[str, Field(description=_A_SOURCE_KIND, json_schema_extra=_enum(routes.SOURCE_KINDS))],
                          ref: Annotated[dict, Field(description=_A_SOURCE_REF, json_schema_extra=_X_SOURCE_REF)],
                          app_key: Annotated[str | None, Field(description=_A_APP_KEY)] = None,
                          bridge_declared: Annotated[bool, Field(description=_A_BRIDGE)] = False) -> dict:
    """과제에 소스 연결 — 쓰기: 어느 과제에 어떤 소스를 붙일지 사용자에게 확인한 뒤 부른다, kind=mcad ref={stepforge_project_id, detect_job_id?}(StepForge) · dyna ref={session_id, file_id}(DynaForge, 본인 세션) · dyna_result ref={report_ids[]}, 같은 소스는 기존 행을 돌려주고 같은 kind 의 다른 소스는 거절한다(캡처는 종류마다 하나만 읽고 소스는 지울 수 없다), 내가 구성원인 다른 과제에 같은 소스가 이미 붙어 있으면 막지 않고 duplicate_of[{project_id, code, owner_sub, created_at}] 로 알린다(사용자에게 보인다)."""
    return await _entry(entry.add_source, project_id=project_id, kind=kind, ref=ref, app_key=app_key,
                        bridge_declared=bridge_declared)


@mcp.tool(annotations=_ann(read=False, world=True))
async def risk_capture_snapshot(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                                label: Annotated[str | None, Field(description=_A_LABEL)] = None,
                                kinds: Annotated[list[str] | None, Field(description=_A_KINDS, json_schema_extra={"items": {"type": "string", "enum": list(routes.SOURCE_KINDS)}})] = None,
                                report_ids: Annotated[list[int] | None, Field(description=_A_REPORT_IDS)] = None,
                                detect_result_file_id: Annotated[str | None, Field(description=_A_DETECT_FILE)] = None,
                                allow_large: Annotated[bool, Field(description=_A_ALLOW_LARGE)] = False) -> dict:
    """소스를 읽어 스냅샷 동결 — 쓰기: 어느 과제를 캡처할지 사용자에게 확인한 뒤 부른다, 수십 초~수 분 걸리고 같은 내용이면 기존 스냅샷을 돌려준다(reused), 게이트 결과(blocked·gates_summary)를 함께 준다, 게이트웨이 시간 한도에 끊기면 다시 부르지 말고 risk_next_step 으로 확인한다."""
    return await _entry(entry.capture_snapshot, project_id=project_id, label=label, kinds=kinds,
                        report_ids=report_ids, detect_result_file_id=detect_result_file_id, allow_large=allow_large)


@mcp.tool(annotations=_ann(read=False))
async def risk_ack_gate(snapshot_id: Annotated[str, Field(description=_A_SNAPSHOT_ID)],
                        gate: Annotated[str, Field(description=_A_GATE, json_schema_extra=_enum(routes.GATE_KEYS))],
                        reason: Annotated[str, Field(description=_A_GATE_REASON)],
                        gates_hash: Annotated[str | None, Field(description=_A_GATES_HASH)] = None) -> dict:
    """실패한 비차단 게이트(G1~G5·G7)에 사유 남기기 — 쓰기: 사유를 사용자에게 확인한 뒤 부른다, 진행을 막지 않는 표기라 판정 pass 는 그대로이고 G6(단위·크기)은 차단이라 ack 할 수 없다(소스를 고쳐 재캡처), 같은 ack 는 한 행이다, 어느 게이트가 실패했는지는 risk_capture_snapshot 응답(gates_summary) · risk_next_step 의 facts 에 있다."""
    return await _entry(entry.ack_gate, snapshot_id=snapshot_id, gate=gate, reason=reason, gates_hash=gates_hash)


@mcp.tool(annotations=_READ)
async def risk_get_sameas(base_snapshot_id: Annotated[str, Field(description=_A_BASE_SNAP)],
                          target_snapshot_id: Annotated[str, Field(description=_A_TARGET_SNAP)]) -> dict:
    """두 스냅샷 사이 같은 부품 대응표(읽기 전용) — 정하지 못한(pending)·충돌·퍼지 매칭 행과 a_stable·b_stable 을 준다, 두 스냅샷 id 는 risk_next_step 의 facts.pair 에서 얻고, risk_decide_sameas 전에 읽어 사용자에게 보인다(확정한 대응은 그 뒤 risk_create_diff 의 비교에 반영된다), 두 스냅샷 과제의 구성원만 연다."""
    return await _entry(entry.get_sameas, base_snapshot_id=base_snapshot_id, target_snapshot_id=target_snapshot_id)


@mcp.tool(annotations=_ann(read=False, destructive=True))
async def risk_decide_sameas(base_snapshot_id: Annotated[str, Field(description=_A_BASE_SNAP)],
                             target_snapshot_id: Annotated[str, Field(description=_A_TARGET_SNAP)],
                             decisions: Annotated[list[dict], Field(description=_A_DECISIONS, json_schema_extra=_X_DECISIONS)]) -> dict:
    """same-as 확정 — 쓰기: 어느 대응을 confirm|reject 할지 사용자에게 확인한 뒤 부른다, decisions=[{a_stable, b_stable, decision}] 이고 열쇠(scope·pair_key)는 도구가 채운다, 변경 비교를 만들기 전에 해야 그 비교에 반영된다, 같은 결정은 다시 보내도 한 행이다."""
    return await _entry(entry.decide_sameas, base_snapshot_id=base_snapshot_id,
                        target_snapshot_id=target_snapshot_id, decisions=decisions)


@mcp.tool(annotations=_ann(read=False))
async def risk_create_diff(base_snapshot_id: Annotated[str, Field(description=_A_BASE_SNAP)],
                           target_snapshot_id: Annotated[str, Field(description=_A_TARGET_SNAP)]) -> dict:
    """두 스냅샷의 변경 비교 만들기 — 쓰기: 어느 두 스냅샷(base=이전 리비전·target=새 리비전)을 비교할지 사용자에게 확인한 뒤 부른다, 같은 쌍이면 저장된 비교를 돌려주고(created:false) G6 으로 막힌 스냅샷이면 gate_blocked 다, 답의 diff_id 로 risk_open_target(kind='diff') 를 열고 변경 줄은 risk_get_diff 로 본다."""
    return await _entry(entry.create_diff, base_snapshot_id=base_snapshot_id, target_snapshot_id=target_snapshot_id)


@mcp.tool(annotations=_ann(read=False))
async def risk_open_target(kind: Annotated[str, Field(description=_A_OPEN_KIND, json_schema_extra=_enum(_TARGET_KINDS))],
                           ref_id: Annotated[str, Field(description=_A_REF_ID)],
                           consent: Annotated[bool, Field(description=_A_OPEN_CONSENT)] = False,
                           flow: Annotated[str | None, Field(description=_A_FLOW, json_schema_extra=_enum(_literal(routes.TargetBody, 'flow'), optional=True))] = None,
                           reason: Annotated[str | None, Field(description=_A_FLOW_REASON)] = None) -> dict:
    """심사 대상 열기 — 쓰기: 무엇을 어느 방식으로 심사할지 사용자에게 확인한 뒤 부른다(동의를 받아 consent=true), kind=diff(변경 심사, ref_id=diff_id)|snap(현황 심사, ref_id=snapshot_id), flow=panels(영역을 섞은 패널 3라운드, 기본)|cells(전문가별 카드 대조 — 단위가 안 서면 panels 로 열고 flow_fallback 에 까닭), 전문가 명단을 고정하고 Tier 별 패널 수를 준다, 이미 연 내 대상이면 그것을 돌려주고(flow 가 다르면 방식을 바꾼다 — reason 은 감사에 남는다) 명단이 비었으면 그 자리에서 다시 받는다."""
    return await _entry(entry.open_target, kind=kind, ref_id=ref_id, consent=consent, flow=flow, reason=reason)


@mcp.tool(annotations=_ann(read=False, world=True))
async def risk_start_job(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                         tier: Annotated[str | None, Field(description=_A_TIER, json_schema_extra=_enum(planner.TIERS, optional=True))] = None,
                         consent: Annotated[bool, Field(description=_A_JOB_CONSENT)] = False,
                         modifiers: Annotated[list[str] | None, Field(description=_A_MODIFIERS)] = None,
                         user_memo: Annotated[str | None, Field(description=_A_USER_MEMO)] = None,
                         concurrency: Annotated[int, Field(description=_A_CONCURRENCY, json_schema_extra=_CONCURRENCY_RANGE)] = 1,
                         mode: Annotated[str, Field(description=_A_MODE, json_schema_extra=_enum(_literal(routes.JobBody, 'mode')))] = "panels",
                         scope: Annotated[dict | None, Field(description=_A_SCOPE, json_schema_extra=_X_SCOPE)] = None,
                         llm: Annotated[str | None, Field(description=_A_LLM, json_schema_extra=_enum(_literal(routes.JobBody, 'llm'), optional=True))] = None,
                         consent_external: Annotated[StrictBool | None, Field(description=_A_CONSENT_EXTERNAL)] = None,
                         exclude_evidence: Annotated[list[str] | None, Field(description=_A_EXCLUDE_EVIDENCE, json_schema_extra={"items": {"type": "string", "enum": list(brief.EXCLUDABLE_ITEMS)}})] = None) -> dict:
    """심사 잡 시작 — 쓰기: 범위와 비용(패널 수·LLM 호출 추정)을 사용자에게 확인한 뒤 부른다. 필수 target_key, mode=panels(기본)는 tier 도. 함정 — Tier C 와 호출 추정이 큰 검토는 consent=true 가 들고, 같은 대상의 살아 있는 잡(panels 는 같은 Tier)이 있으면 새로 만들지 않고 그것을 돌려준다(청한 값과 다른 칸은 differs — 바꾸지 않는다, 취소한 뒤 새로). 자격이 없으면 웹 설정 화면에서 등록하라는 fix 로 답한다. mode=panels 의 Tier 는 누적이다(A 도메인 대표 → B → C 전원). mode=reviews 는 카드 대조 대상의 전문가별 검토이고 범위는 scope 다(전문가는 risk_next_step 의 facts.review_order 를 보고 사용자가 고른다). 심사는 앱 러너가 돌리고 결과는 웹에 그대로 보인다. llm=claude 는 판단 LLM 이 사용자 본인의 Claude Code 워크플로 hwax-risk-claude 다: 이 잡의 지식카드·설계 변경 원문과, 사슬이 이어 도는 쟁점 패널·종합 요약의 입력(이 대상 전체의 등록부 행·쟁점·요약 — 다른 사람의 검토 결과도 든다)이 Claude(외부)로 나갑니다(패널 잡은 그 패널의 브리프 · 좌석 조회 결과) — 사용자에게 보이고 동의를 받은 뒤에만 consent_external=true(없으면 consent_external_required · 길이 닫혔으면 external_llm_unavailable). 잡은 동의한 사람의 PAT 로만 돌고 그 사람이 워크플로를 돌려야 나아간다(멈추면 보류 external_worker)."""
    return await _entry(entry.start_job, target_key=target_key, tier=tier, consent=consent, modifiers=modifiers,
                        user_memo=user_memo, concurrency=concurrency, mode=mode, scope=scope, llm=llm,
                        consent_external=consent_external, exclude_evidence=exclude_evidence)


@mcp.tool(annotations=_ann(read=False, destructive=True, world=True))
async def risk_job_action(job_id: Annotated[str, Field(description=_A_JOB_ID)],
                          action: Annotated[str, Field(description=_A_ACTION, json_schema_extra=_enum((*routes.JOB_ACTIONS, *entry._DISPOSE_ACTIONS)))],
                          reason: Annotated[str | None, Field(description=_A_ACTION_REASON)] = None,
                          filter: Annotated[dict | None, Field(description=_A_CELL_FILTER, json_schema_extra=_X_CELL_FILTER)] = None,
                          consent: Annotated[bool, Field(description=_A_ACTION_CONSENT)] = False) -> dict:
    """심사 잡 일시정지·재개·취소(action=pause|resume|cancel)와 검토 잡의 실패 셀 처분(action=retry_failed|skip_failed) — 쓰기: 사용자에게 확인한 뒤 부른다(취소는 되돌릴 수 없다), 이미 그 상태면 그대로 돌려주고(changed:false), 앱 재기동으로 멈춘 잡은 resume 해야 이어 돈다. 처분은 그 잡이 찍은 failed 셀을 다시 열거나 사유 reason(4~300자, 넘김은 필수)과 함께 넘긴다 — filter{agent_key?, unit_id?, domain?, error_code?} 로 좁히고, 응답 keys 는 50개까지이고 keys_total 이 전부의 수다. 다시가 세울 검토 잡의 호출 추정이 동의 문턱을 넘으면 consent_required 다 — 범위와 비용을 사용자에게 보이고 동의를 받은 뒤에만 consent=true 로 다시 부른다(REST 의 consent 와 같은 뜻, retry_failed · resume 만). 검토 잡이 다시 연 셀의 몫을 넘어 멈췄으면(hold consent_extra — 진행판 reopened_extra 가 셀 수 · 추정 호출을 준다) 재개에도 같은 동의가 든다, 동의하지 않으면 skip_failed 에 filter={'state':'pending'} 로 그 셀을 넘기고(여유 안이면 잡이 이어 돈다), 잡 상한(hold max_calls)은 동의로 풀리지 않는다."""
    return await _entry(entry.job_action, job_id=job_id, action=action, reason=reason, filter=filter, consent=consent)


@mcp.tool(annotations=_ann(read=False, destructive=True, idempotent=False))
async def risk_repersist_panel(panel_id: Annotated[str, Field(description=_A_REPERSIST_PANEL)],
                               discard: Annotated[bool, Field(description=_A_DISCARD)] = False) -> dict:
    """저장 실패한 패널 다시 저장 — 쓰기: 사용자에게 확인한 뒤 부른다, 엔진 결과는 남았는데 원장에 앉히지 못해 persist_error 로 닫힌 패널을 그 결과로 다시 앉힌다(risk_next_step 의 blocked repersist_pending 이 panel_id 를 준다), 그 전에는 재개해도 이 대상에 새 패널이 편성되지 않는다, 같은 결과로 되풀이해 실패하면 discard=true 로 포기한다(엔진 결과는 패널에 남고 좌석은 다음 패널에서 다시 돈다)."""
    return await _entry(entry.repersist_panel, panel_id=panel_id, discard=discard)


# ================================================================ 검토 단위(재설계 M2 U5 — 카드 대조의 단위, 읽기)
def _wire_chars(out: Any) -> int:
    """SDK 가 이 결과로 실제로 내는 글의 글자 수 — 구조화 출력이 없는 도구의 dict 는 들여쓰기 2 JSON text 블록 하나다
    (mcp.server.mcpserver.utilities.func_metadata._convert_to_content 와 같은 직렬화 — 1.x 의 fastmcp 판과 같다)."""
    return len(pydantic_core.to_json(out, fallback=str, indent=2).decode())


def _fit_wire(page: Callable[[int], dict]) -> dict:
    """`page(글자 예산)` 의 와이어 글이 MCP_RESULT_CHARS 안에 들 때까지 예산을 줄여 다시 나눈다(RC-2) — 머리 칸(stats·invariants)과
    들여쓰기까지 실제로 나가는 글로 잰다. 자르지 않는다 — 항목 하나가 혼자 넘으면 그 하나는 싣는다(예산 1 은 한 항목 쪽이다)."""
    budget = UNITS_PAGE_CHARS
    out = page(budget)
    size = _wire_chars(out)
    while size > MCP_RESULT_CHARS and budget > 1:
        budget = max(1, budget * MCP_RESULT_CHARS // size - 1)
        out = page(budget)
        size = _wire_chars(out)
    return out


@mcp.tool(annotations=_READ)
def risk_get_units(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                   unit_id: Annotated[str | None, Field(description=_A_UNITS_UNIT)] = None,
                   part: Annotated[str, Field(description=_A_UNITS_PART, json_schema_extra=_enum(('manifest', *units.UNIT_PARTS)))] = "manifest",
                   offset: Annotated[int, Field(description=_A_UNITS_OFFSET)] = 0) -> dict:
    """검토 단위 조회(카드 대조가 전문가마다 도는 단위) — part='manifest' 는 활성 빌드의 단위 목록(seq·종류·제목·목록 글·변경 줄 수), unit_id 와 part ∈ summary|lines|evidence 는 그 단위의 요약 글·변경 줄(소유 + 문맥)·동결 근거이고, 한 번에 약 2만 자씩 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(자르지 않는다), 단위가 없는 대상은 status 'none' 이다."""
    def manifest(key: str, *, owner_sub: str) -> dict:
        if unit_id:
            raise AppError("E100", "unit_id 를 주면 part 는 summary|lines|evidence 중 하나다.", 422)
        return _fit_wire(lambda budget: routes.units_payload(key, owner_sub=owner_sub, offset=offset,
                                                             budget_chars=budget))

    def one(key: str, *, owner_sub: str) -> dict:
        if not unit_id:
            raise AppError("E100", f"part={part!r} 는 unit_id 가 필요하다 — 목록은 part='manifest' 다.", 422)
        return _fit_wire(lambda budget: routes.unit_payload(key, unit_id, part, owner_sub=owner_sub, offset=offset,
                                                            budget_chars=budget))

    return _scoped("target", target_key, manifest if part == "manifest" else one, target_key)


# ================================================================ 카드 대조 검토(재설계 M2 S12 — 셀 격자 · 전문가 보고서, 읽기)
def _fit_rows(page: Callable[[int], dict], limit: int) -> dict:
    """`page(행 수)` 의 와이어 글이 MCP_RESULT_CHARS 안에 들 때까지 행 수를 줄인다 — 줄인 만큼은 next_offset 으로 이어 받는다(자르지
    않는다). 행 하나가 혼자 넘으면 그 하나는 싣는다."""
    take = max(1, min(int(limit), routes.CELL_LIST_LIMIT_MAX))
    out = page(take)
    size = _wire_chars(out)
    while size > MCP_RESULT_CHARS and len(out["rows"]) > 1:
        n = len(out["rows"])
        take = max(1, min(n - 1, n * MCP_RESULT_CHARS // size))
        out = page(take)
        size = _wire_chars(out)
    return out


def _fit_list(page: Callable[[int], dict], total: int, shown: Callable[[dict], int]) -> dict:
    """`page(행 수)` 의 와이어 글이 MCP_RESULT_CHARS 안에 들 때까지 행 수를 줄인다(R3B-1 — 진행판의 검토 순서 쪽·좌석 행). 줄인 만큼은
    다음 offset 으로 이어 받는다(자르지 않는다). 행 하나가 혼자 넘으면 그 하나는 싣는다."""
    take = max(1, int(total))
    out = page(take)
    size = _wire_chars(out)
    while size > MCP_RESULT_CHARS and shown(out) > 1:
        n = shown(out)
        take = max(1, min(n - 1, n * MCP_RESULT_CHARS // size))
        out = page(take)
        size = _wire_chars(out)
    return out


def _fit_guide(out: dict) -> dict:
    """길잡이 답이 MCP_RESULT_CHARS 를 넘으면 facts.review_order 를 영역마다 앞 순위 2명 → 1명으로 줄인다(R3B-1 — 영역이 많은
    로스터). 줄인 셈은 facts.review_order_page 에 적고, 전부는 risk_get_coverage(order_offset=0) 쪽이다."""
    facts = out.get("facts") if isinstance(out, dict) else None
    if not isinstance(facts, dict) or not isinstance(facts.get("review_order"), list):
        return _fit_provenance(out)
    rows, meta = facts["review_order"], dict(facts.get("review_order_page") or {})
    top = int(meta.get("top_per_domain") or routes.REVIEW_ORDER_TOP)
    while _wire_chars(out) > MCP_RESULT_CHARS and top > 1:
        top -= 1
        rows = [r for r in rows if isinstance(r.get("rank_in_domain"), int) and r["rank_in_domain"] <= top]
        meta.update(shown=len(rows), top_per_domain=top)
        if len(rows) < int(meta.get("total") or 0):
            meta["next_order_offset"] = 0
        out = {**out, "facts": {**facts, "review_order": rows, "review_order_page": meta}}
    return _fit_provenance(out)


def _fit_provenance(out: dict) -> dict:
    """답이 MCP_RESULT_CHARS 를 넘으면 출처 표지를 짧은 꼴(경고 코드 · 검사 상태 — 전부는 risk_get_provenance)로 바꾼다(RK-06)."""
    if isinstance(out, dict) and isinstance(out.get("provenance"), dict) and not out["provenance"].get("brief") \
            and _wire_chars(out) > MCP_RESULT_CHARS:
        return {**out, "provenance": provenance_module.brief(out["provenance"])}
    return out


@mcp.tool(annotations=_READ)
def risk_get_cells(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                   agent_key: Annotated[str | None, Field(description=_A_CELL_AGENT)] = None,
                   unit_id: Annotated[str | None, Field(description=_A_CELL_UNIT)] = None,
                   state: Annotated[str | None, Field(description=_A_CELL_STATE, json_schema_extra=_enum(review_cells.CELL_STATES, optional=True))] = None,
                   limit: Annotated[int, Field(description=_A_CELL_LIMIT)] = 200,
                   offset: Annotated[int, Field(description=_A_NEXT_OFFSET)] = 0,
                   job_id: Annotated[str | None, Field(description=_A_CELL_JOB)] = None) -> dict:
    """카드 대조 셀 조회(읽기 전용) — 격자(전문가 × 검토 단위)의 셀마다 상태·무엇으로 봤나(basis)·판정 수(n_fail·n_warning…)·카드 수·절단·인용 대조·실패 까닭을 검토 순서로 준다, agent_key·unit_id·state·job_id(그 검토 잡 범위의 셀만 — 로스터 전원 격자에서 지켜볼 셀)로 거르고, 한 번에 약 2만 자 안에서 limit 행까지 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(자르지 않는다), 판정 행 자체는 risk_get_expert_report 가 준다."""
    def cells(key: str, *, owner_sub: str) -> dict:
        return _fit_rows(lambda take: routes.cells_payload(key, owner_sub=owner_sub, agent_key=agent_key, unit_id=unit_id,
                                                           state=state, limit=take, offset=offset,
                                                           columns=routes.CELL_BRIEF_COLUMNS, job_id=job_id), limit)

    return _scoped("target", target_key, cells, target_key)


def _page_fragments(page: dict) -> int:
    return sum(len(texts) for texts in (page.get("blocks") or {}).values())


def _report_page_chars(meta: dict, report: dict, *, part: str, unit_id: str | None) -> int:
    """MCP 쪽의 글자 크기 — 이 보고서의 쪽 전부가 와이어(들여쓰기 2 JSON) MCP_RESULT_CHARS 안에 들 때까지 줄인다. 쪽 번호가 부르는
    쪽마다 달라지지 않게 쪽 전부로 정한다(같은 보고서면 같은 크기). 조각 하나가 혼자 넘는 쪽은 자르지 않고 그대로 둔다."""
    chars = expert_report.PAGE_CHARS
    while True:
        pages = routes.expert_report_render(report, part=part, unit_id=unit_id, page_chars=chars)
        over = [size for n, page in enumerate(pages, start=1) if _page_fragments(page) > 1
                and (size := _wire_chars(routes.expert_report_envelope(meta, pages, n, part=part, unit_id=unit_id)))
                > MCP_RESULT_CHARS]
        if not over or chars <= 1:
            return chars
        chars = max(1, min(chars - 1, chars * MCP_RESULT_CHARS // max(over) - 1))


@mcp.tool(annotations=_READ)
def risk_get_expert_report(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                           agent_key: Annotated[str, Field(description=_A_EXPERT_AGENT)],
                           part: Annotated[str, Field(description=_A_EXPERT_PART, json_schema_extra=_enum(expert_report.PARTS))] = "summary",
                           unit_id: Annotated[str | None, Field(description=_A_EXPERT_UNIT)] = None,
                           page: Annotated[int, Field(description=_A_REPORT_PAGE, json_schema_extra=_X_PAGE)] = 1,
                           version: Annotated[int | None, Field(description=_A_REPORT_VERSION)] = None) -> dict:
    """전문가 보고서 읽기(읽기 전용) — 카드 대조 검토가 마감 때 조립한 전문가 한 명의 보고서를 마크다운 쪽으로 준다, part=summary(머리·본 범위·올린 finding·검토 품질)|units(단위별 분석·카드 밖 지적·넘김·필요 정보·메커니즘)|cards(카드 점검표·배경 카드·판정 못 한 카드)|full, unit_id 로 한 단위만, 한 쪽은 약 2만 5천 자 안이고 next_page 를 page 로 주어 이어 받는다(본문을 자르지 않는다 — 쪽을 차례로 이으면 그 part 전체다), 둘째 쪽부터는 첫 쪽 응답의 version 을 version 으로 주면 그사이 다시 마감돼 판이 바뀐 경우 report_version_moved 로 알려 다른 판의 쪽이 섞이지 않는다(그때는 처음 쪽부터 다시), 카드 인용은 판정당 200자이고 원래 길이를 적는다."""
    def report(key: str, *, owner_sub: str) -> dict:
        meta, body = routes.expert_report_source(key, agent_key, owner_sub=owner_sub)
        routes.check_report_version(meta, version)
        chars = _report_page_chars(meta, body, part=part, unit_id=unit_id)
        pages = routes.expert_report_render(body, part=part, unit_id=unit_id, page_chars=chars)
        return routes.expert_report_envelope(meta, pages, page, part=part, unit_id=unit_id)

    return _scoped("target", target_key, report, target_key)


# ================================================================ 쟁점 · 종합 보고서(재설계 M3 S3-10 — 읽기 둘)
ISSUE_LIMIT = 100


@mcp.tool(annotations=_READ)
def risk_get_issues(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                    state: Annotated[str | None, Field(description=_A_ISSUE_STATE)] = None,
                    p_class: Annotated[str | None, Field(description=_A_P_CLASS)] = None,
                    limit: Annotated[int, Field(description=_A_ISSUE_LIMIT)] = ISSUE_LIMIT,
                    offset: Annotated[int, Field(description=_A_ISSUE_OFFSET)] = 0) -> dict:
    """쟁점 목록(읽기 전용, 카드 대조 대상) — 쟁점마다 유형(held_fail·solo_severe·split_verdict)·등급(P1~P3)·순위·상태(queued·planned·running·resolved·inconclusive·untried_cap·withdrawn·skipped)·결과(upheld·downgraded·escalated·rejected·undetermined)·원래 분포(제기·반대 수, 주장 판정별)·좌석과 상한(cap.base·hard·run)을 준다, state(쉼표로 여럿)·p_class 로 거르고 한 번에 약 2만 5천 자 안에서 limit 행까지 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(자르지 않는다), 쪽은 쟁점 id 순이고 쪽마다 ledger_rev(거른 목록 전체의 지문)가 오니 앞 쪽과 다르면 그사이 원장이 바뀐 것이라 offset 0 부터 다시 받는다, 쟁점은 웹 러너가 돌린다 — Claude 에서는 지켜본다(올리기·건너뛰기는 웹 화면)."""
    def rows(key: str, *, owner_sub: str) -> dict:
        return _fit_rows(lambda take: routes.issues_payload(key, owner_sub=owner_sub, state=state, p_class=p_class,
                                                            limit=take, offset=offset), limit)

    return _scoped("target", target_key, rows, target_key)


def _synthesis_page_chars(meta: dict, report: dict, *, part: str) -> int:
    """종합 보고서 MCP 쪽의 글자 크기 — 그 판의 쪽 전부가 와이어 MCP_RESULT_CHARS 안에 들 때까지 줄인다(같은 판이면 같은 크기, 조각
    하나가 혼자 넘는 쪽은 자르지 않는다 — risk_get_expert_report 와 같은 규칙)."""
    chars = routes.REPORT_PAGE_CHARS
    while True:
        pages = routes.report_render(report, part=part, page_chars=chars)
        over = [size for n, page in enumerate(pages, start=1) if _page_fragments(page) > 1
                and (size := _wire_chars(routes.report_envelope(meta, pages, n, part=part))) > MCP_RESULT_CHARS]
        if not over or chars <= 1:
            return chars
        chars = max(1, min(chars - 1, chars * MCP_RESULT_CHARS // max(over) - 1))


@mcp.tool(annotations=_READ)
def risk_get_report(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                    part: Annotated[str, Field(description=_A_SYNTH_PART, json_schema_extra=_enum(synth.PARTS))] = "summary",
                    version: Annotated[int | None, Field(description=_A_REPORT_VERSION)] = None,
                    page: Annotated[int, Field(description=_A_REPORT_PAGE, json_schema_extra=_X_PAGE)] = 1) -> dict:
    """종합 보고서 읽기(읽기 전용, 카드 대조 대상) — 그 판(rr_reports — 앱 사본이 정본)의 마크다운 쪽, part=summary(완결 표기·잔여·수·종합 서술·주의 A·B·쟁점 결과·미토의 쟁점·품질 블록)|domains(영역 15쪽 — 영역 요약 서술과 행)|mechanisms|appendix(전문가 색인)|full, 한 쪽은 약 2만 5천 자 안이고 next_page 를 page 로 주어 이어 받는다(본문을 자르지 않는다 — 쪽을 다 이으면 그 part 전체다), 둘째 쪽부터는 첫 쪽 응답의 version 을 주면 그사이 새 판이 서도 report_version_moved 로 알려 다른 판의 쪽이 섞이지 않는다, 판이 없으면 report_absent(웹 화면이나 REST 로 만든다)."""
    def report(key: str, *, owner_sub: str) -> dict:
        meta, body = routes.report_source(key, owner_sub=owner_sub)
        routes.check_report_version(meta, version)
        if part not in synth.PARTS:
            raise AppError("E100", f"part 는 {list(synth.PARTS)} 가운데 하나다 — {part!r}.", 422)
        chars = _synthesis_page_chars(meta, body, part=part)
        return routes.report_envelope(meta, routes.report_render(body, part=part, page_chars=chars), page, part=part)

    return _scoped("target", target_key, report, target_key)


# ================================================================ ECAD 보드(ODB 허브 — 포털 docs/design-risk-review/ecad-1031 ER-01)
# 과제의 ECAD 보드는 사람이 고른다 — 찾기는 find_job 후보를 보일 뿐이고, 붙이기는 그 job_id 가 find_job 에 있을 때만 적는다.
@mcp.tool(annotations=_READ_WORLD)
async def risk_find_ecad_boards(query: Annotated[str, Field(description=_A_ECAD_QUERY)]) -> dict:
    """ECAD 보드 찾기(읽기 전용) — ODB 허브 find_job(과제 · 모델 · 파일 이름이나 job_id)의 후보(job_id · project · model · board_type · revision · 이름 · 파일 · 올린 시각, 최대 10개 · truncated)를 준다, 같은 모델의 다른 판이 함께 나올 수 있으니 후보를 사용자에게 보이고 사용자가 고른 job_id 로 risk_set_ecad_board 를 부른다(모델 이름만으로 고르지 않는다), 게이트웨이 위임으로 확인된 신원의 등록된 포털 PAT 로만 찾는다(박스 읽기 PAT 로 내려가지 않는다 — 없거나 곧 끝나면 ecad_pat_absent)."""
    return await _entry(entry.find_ecad_boards, query=query)


@mcp.tool(annotations=_ann(read=False, destructive=True, world=True))
async def risk_set_ecad_board(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                              odb_job_id: Annotated[str | None, Field(description=_A_ECAD_JOB_ID)]) -> dict:
    """과제에 ECAD 보드 붙이기 · 바꾸기 · 떼기 — 쓰기: risk_find_ecad_boards 의 후보를 사용자에게 보이고 사용자가 고른 job_id 와 과제를 확인한 뒤 부른다, 그 job_id 가 find_job 에 실제로 있을 때만 붙이고(없으면 ecad_board_not_found — 확인과 이후 캡처는 그 사람의 포털 PAT 로만 하고 없거나 곧 끝나면 ecad_pat_absent) odb_job_id=null 이면 뗀다, 카드는 과제마다 한 장이라 다른 보드를 주면 바꾼다(감사 한 줄), 이미 동결된 스냅샷은 그대로이고 다음 risk_capture_snapshot 부터 보드 · 적층 · 분류된 부품을 읽는다(부품 좌표 · 넷은 아직 없다 — 표지로 남는다)."""
    return await _entry(entry.set_ecad_board, project_id=project_id, odb_job_id=odb_job_id)


# ================================================================ 과제 주제(포털 docs/project-insight-graph contracts §9 — 과제 인사이트 그래프 M2b)
# 과제에 SP 허브 과제 key · 차수를 단다 — 포털 과제 보기가 (과제, 차수) 칸에 이 과제를 싣는다. key 는 앱이 그 사람의 PAT 로 부른 풀이의 결과
# 행에서만 적는다(웹 PUT /api/projects/{id}/sp-subject 와 같은 함수). 이름이 risk_ 로 시작한다 — 리스크 심사 좌석에는 닿지 않는다(D-18 — 엔진이
# 리스크 앱 도구를 이름으로 막는다).
@mcp.tool(annotations=_ann(read=False, destructive=True, world=True))
async def risk_set_project_subject(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                                   sp_task: Annotated[str | None, Field(description=_A_SP_TASK)],
                                   round: Annotated[str | None, Field(description=_A_ROUND)] = None) -> dict:  # noqa: A002
    """과제에 SP 과제(허브 과제 key)와 차수 달기 · 바꾸기 · 떼기 — 쓰기: 어느 과제에 어떤 SP 과제 key · 차수를 달지 사용자에게 확인한 뒤 부른다, key 는 find_plm_task 결과 행의 key 그대로이고 앱이 그 사람의 포털 PAT 로 풀이를 다시 불러 글자 그대로 같은 살아 있는 행이 꼭 하나일 때만 적는다(아니면 sp_task_not_confirmed 와 까닭 · PAT 가 없거나 곧 끝나면 sp_pat_absent), sp_task=null 이면 뗀다, 차수는 개발 단계 코드(pre · dv1 ~ dv3 · dvr · pv1 ~ pv3 · pvr · pra · mp)로 과제의 stage 에 적고 비우면 그대로다(꼴이 아니면 round_invalid), 과제 주인 · 편집자만 하고 바뀌면 감사 한 줄이며 포털 과제 보기가 (과제, 차수) 칸에 이 과제를 싣는다."""
    return await _entry(entry.set_project_subject, project_id=project_id, sp_task=sp_task, round=round)


@mcp.tool(annotations=_READ)
def risk_find_projects_by_subject(sp_task: Annotated[str | None, Field(description=_A_FIND_SP_TASK)] = None,
                                  round: Annotated[str | None, Field(description=_A_FIND_ROUND)] = None,  # noqa: A002
                                  artifact_kind: Annotated[str | None, Field(description=_A_ARTIFACT_KIND, json_schema_extra=_enum(tuple(routes.SUBJECT_ARTIFACTS), optional=True))] = None,
                                  artifact_id: Annotated[str | None, Field(description=_A_ARTIFACT_ID)] = None,
                                  limit: Annotated[int, Field(description=_A_FIND_LIMIT)] = routes.SUBJECT_LIMIT_DEFAULT,
                                  offset: Annotated[int, Field(description=_A_NEXT_OFFSET)] = 0) -> dict:
    """과제 주제(SP 과제 key · 차수 · 설계 자료)로 내 시야의 리스크 심사 과제 찾기(읽기 전용) — 부른 사람이 MCP 로 볼 수 있는 과제(소유 · 구성원 · 조직 공개, 위임 신원이 없으면 조직 공개만)를 sp_task(글자 그대로) · round(차수 코드, unknown 은 차수 모름만) · artifact_kind+artifact_id(mcad StepForge project_id · ecad ODB 허브 job_id · cae DynaForge 리포트 id)로 거르고, 셋 다 비우면 SP 과제가 달린 과제 전부다(설계 자료로 찾을 때만 SP 과제 없는 과제도 든다), 답의 caller(user|service)와 과제마다 내 역할 · 차수(stage 의 정규화) · 지금 대상(대체되지 않은 것 — 판정 후보 · 확정)과 주의 등급 차례의 등록부 앞 5행(risk_get_registry 와 같은 문 · 상태 낱말 그대로)과 그 수를 주며, 한 번에 약 2만 5천 자 안에서 limit 과제까지 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다, 폐기된 과제는 없다."""
    def call() -> dict:
        caller = _caller()
        want = max(1, min(routes.SUBJECT_LIMIT_MAX, int(limit)))
        return _fit_list(lambda take: routes.subject_projects_payload(
            caller, sp_task=sp_task, round=round, artifact_kind=artifact_kind, artifact_id=artifact_id, limit=min(take, want),
            offset=offset), want, lambda page: len(page["projects"]))

    return _guarded(call)


# ================================================================ 단면 자리 찾기(F2 — docs/f2-locate-for-section.md)
# 항목 · refdes · 넷 · 보드 좌표를 MCAD 점 · 몸체 · 단면 둘로(평면마다 F1 section_pair_view 에 그대로 부를 인자 f1.calls). 보드 ↔ CAD 변환은 과제마다 (보드, CAD 과제)
# 쌍으로 등록하고 적을 때 이 박스에서 검증한다. 넷 다 위임으로 확인된 신원의 등록된 포털 PAT 로 ODB 허브 · StepForge 를 읽는다(박스 PAT 로 내려가지
# 않는다). 이름이 risk_ 로 시작한다 — 리스크 심사 좌석에는 닿지 않는다(D-18 — 엔진 _risk_designated_refusal 의 app 갈래가 이름으로 닫는다).
@mcp.tool(annotations=_READ_WORLD)
async def risk_locate_for_section(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                                  finding_id: Annotated[str | None, Field(description=_A_LOC_FINDING)] = None,
                                  target_key: Annotated[str | None, Field(description=_A_LOC_TARGET)] = None,
                                  cluster_key: Annotated[str | None, Field(description=_A_LOC_CLUSTER)] = None,
                                  refdes: Annotated[str | None, Field(description=_A_LOC_REFDES)] = None,
                                  net: Annotated[str | None, Field(description=_A_LOC_NET)] = None,
                                  x: Annotated[float | None, Field(description=_A_LOC_X)] = None,
                                  y: Annotated[float | None, Field(description=_A_LOC_Y)] = None,
                                  side: Annotated[str | None, Field(description=_A_LOC_SIDE)] = None,
                                  odb_job_id: Annotated[str | None, Field(description=_A_LOC_ODB)] = None,
                                  stepforge_project_id: Annotated[str | None, Field(description=_A_LOC_CAD)] = None) -> dict:
    """단면 자리 찾기(읽기 전용) — 리스크 항목(finding_id 또는 target_key+cluster_key) · refdes · net · 보드 좌표(x+y, side 선택) 가운데 하나를 받아 MCAD 점(mcad {x, y, z, unit mm}) · 그 자리의 CAD 몸체(body.path, 확신할 때만) · 단면 둘(planes — 긴 축 평면 먼저, 항목마다 {axis, offset, unit mm} 이고 axis 는 평면 법선) · window_mm · 평면마다 F1 section_pair_view 에 그대로 부를 인자 f1.calls(점 [x, y, z] 목록 · axis · window_mm · 몸체는 highlight — projects 에 견줄 다른 판을 더해 2 ~ 6개, offset 은 넘기지 않는다)와 변환 근거(transform — 식 · 상태 · 오차) · 원천 출처 표지(provenance — risk_get_provenance 꼴)를 준다, 자리를 못 정하면 status unknown 과 reason{code, message, fix}(변환 미등록 transform_missing 이면 risk_propose_board_transform → risk_set_board_transform), 보드 · CAD 과제는 비우면 과제의 원천이고 ODB 허브는 위임으로 확인된 신원의 PAT 로만 부른다(없으면 locate_pat_absent)."""
    return _fit_provenance(await _entry(entry.locate_for_section, project_id=project_id, finding_id=finding_id, target_key=target_key,
                                        cluster_key=cluster_key, refdes=refdes, net=net, x=x, y=y, side=side, odb_job_id=odb_job_id,
                                        stepforge_project_id=stepforge_project_id))


@mcp.tool(annotations=_READ_WORLD)
async def risk_propose_board_transform(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                                       odb_job_id: Annotated[str | None, Field(description=_A_LOC_ODB)] = None,
                                       stepforge_project_id: Annotated[str | None, Field(description=_A_LOC_CAD)] = None,
                                       board_body: Annotated[str | None, Field(description=_A_TF_BODY_PROPOSE)] = None) -> dict:
    """보드 ↔ CAD 변환 제안(읽기 전용 · 편집자 이상 — 적기의 앞 단계) — 몸체 경로가 없으면 ODB 외곽 크기 · 두께에 맞는 CAD 보드 몸체 후보(board_body_candidates)를, 있으면 뒤집기 넷마다 고정홀 짝 · 외곽으로 가장 잘 맞춘 변환(식 · 원점 · 면)과 검증(오차 · 짝 · 모호함 · 까닭)을 검증을 지난 것부터 준다, 쓰지 않는다 — 고른 후보는 사용자에게 보이고 확인을 받아 risk_set_board_transform(source=proposed)으로 적는다, 지금 등록(current)도 함께 싣고 ODB 허브 · StepForge 는 위임으로 확인된 신원의 PAT 로만 읽는다."""
    return await _entry(entry.propose_board_transform, project_id=project_id, odb_job_id=odb_job_id,
                        stepforge_project_id=stepforge_project_id, board_body=board_body)


@mcp.tool(annotations=_ann(read=False, destructive=True, world=True))
async def risk_set_board_transform(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                                   remove: Annotated[StrictBool, Field(description=_A_TF_REMOVE)] = False,
                                   odb_job_id: Annotated[str | None, Field(description=_A_LOC_ODB)] = None,
                                   stepforge_project_id: Annotated[str | None, Field(description=_A_LOC_CAD)] = None,
                                   board_body: Annotated[str | None, Field(description=_A_TF_BODY)] = None,
                                   mirror_x: Annotated[StrictBool | None, Field(description=_A_TF_MIRROR_X)] = None,
                                   mirror_y: Annotated[StrictBool | None, Field(description=_A_TF_MIRROR_Y)] = None,
                                   offset_x: Annotated[float | None, Field(description=_A_TF_OFFSET_X)] = None,
                                   offset_y: Annotated[float | None, Field(description=_A_TF_OFFSET_Y)] = None,
                                   top_face: Annotated[str | None, Field(description=_A_TF_FACE, json_schema_extra=_enum(board_transform_module.FACES, optional=True))] = None,
                                   source: Annotated[str, Field(description=_A_TF_SOURCE, json_schema_extra=_enum(routes.TRANSFORM_SOURCES))] = "manual",
                                   force: Annotated[StrictBool, Field(description=_A_TF_FORCE)] = False,
                                   reason: Annotated[str | None, Field(description=_A_TF_REASON)] = None) -> dict:
    """보드 ↔ CAD 변환 적기 · 바꾸기 · 떼기 — 쓰기: 어느 과제의 어느 (보드, CAD 과제)에 어떤 식(뒤집기 · 원점 mm · 면)을 적을지 사용자에게 보이고 확인한 뒤 부른다, 적기 전에 이 박스에서 그 사람의 PAT 로 ODB 외곽 · 고정홀과 CAD 보드 몸체를 읽어 검증하고(손대칭 · 평면 · 크기 · 자리 · 구멍 · 뒤집기 모호함, 상한 0.5 mm) 못 지나면 transform_unverified(까닭 · 오차)로 적지 않는다 — force=true 와 reason 으로만 적고(status forced) 감사에 남는다, remove=true 면 뗀다, 과제 주인 · 편집자만 한다."""
    return await _entry(entry.set_board_transform, project_id=project_id, remove=remove, odb_job_id=odb_job_id,
                        stepforge_project_id=stepforge_project_id, board_body=board_body, mirror_x=mirror_x,
                        mirror_y=mirror_y, offset_x=offset_x, offset_y=offset_y, top_face=top_face, source=source, force=force,
                        reason=reason)


@mcp.tool(annotations=_ann(read=False, destructive=True))
async def risk_set_item_location(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                                 part: Annotated[str | None, Field(description=_A_ITEM_PART)],
                                 point: Annotated[dict | None, Field(description=_A_ITEM_POINT, json_schema_extra=_X_ITEM_POINT)],
                                 finding_id: Annotated[str | None, Field(description=_A_ITEM_FINDING)] = None,
                                 target_key: Annotated[str | None, Field(description=_A_LOC_TARGET)] = None,
                                 cluster_key: Annotated[str | None, Field(description=_A_LOC_CLUSTER)] = None) -> dict:
    """리스크 항목 위치 달기 · 떼기 — 쓰기: 어느 항목(finding_id 또는 target_key+cluster_key)에 어떤 CAD 몸체 경로 · MCAD 점(mm)을 달지 사용자에게 확인한 뒤 부른다, part 와 point 가 둘 다 null 이면 뗀다, risk_locate_for_section 이 이 위치를 먼저 써서 바로 단면 둘을 낸다, 과제 주인 · 편집자만 하고 바뀌면 감사 한 줄이다(패널을 다시 저장하면 그 패널의 finding 은 새로 서서 위치가 사라진다)."""
    return await _entry(entry.set_item_location, project_id=project_id, part=part, point=point, finding_id=finding_id,
                        target_key=target_key, cluster_key=cluster_key)


# ================================================================ 판정표 원장(RK-01 — HWAXPortal docs/request-1117)
# 칸 정의는 대상마다 데이터로 등록한다(과제 고유 칸을 코드에 박지 않는다). 판 = 기준 판 + 덮어쓰기 층(차례대로 덮고 덮은 앞 값을 칸마다 남긴다), 행
# 열쇠는 코드다. 읽기는 다른 읽기 도구와 같은 문(mcp_scope_owner — 소유 · 구성원 · 조직 공개), 쓰기는 위임으로 확인된 신원의 편집자 이상이다.
_A_LEDGER_VERSION = "판정표 판 번호(1부터 — risk_ledger_overview 의 versions[].version · risk_ledger_build 응답의 version)."
_A_LEDGER_VERSION_OPT = "판정표 판 번호 — 비우면 가장 새 판이다(risk_ledger_overview 의 latest_version)."
_A_LEDGER_KIND = (f"틀 종류 — {' · '.join(ledger_module.TEMPLATE_KINDS)}(columns 는 칸 정의 · facts 는 보고 묶음 틀 · decision_map 은 결정 칸 → "
                  "원장 칸 대응). 그 밖은 422 다.")
_A_LEDGER_BODY = ("틀 몸 — columns 는 {columns: [{name, order, grade?, sp_key?, axis?, figure?}], notice?, code_label?}(칸 이름에 판정 낱말을 "
                  "쓰면 422), facts 는 {keys: [{key, from}]}(from 은 원장 칸 · @code · @version · @sources · @figures · @numbers · null), "
                  "decision_map 은 {fields: {결정 칸 경로: 원장 칸}, code_field?, items?} 이다.")
_A_LAYER_NAME = f"층 이름(최대 {ledger_module.NAME_MAX}자) — 예 '기준 행' · '수정 반영'."
_A_LAYER_ORDER = "덮는 차례(정수) — 작은 차례가 먼저 덮고 큰 차례가 이긴다. 한 번 짓기 안에서 겹치면 422 다."
_A_LAYER_ROWS = "덮을 값 {코드: {칸: 값}} — 칸은 칸 정의에 있는 이름만, 값은 글 · 수 · 참거짓 · null(null 은 그 칸을 비운다)."
_A_LAYER_SOURCE = f"그 층의 원천 파일 이름(최대 {ledger_module.SOURCE_FILE_MAX}자) — 사람이 준 글자 그대로 남는다. 비워도 된다."
_A_BUILD_LAYERS = (f"덮을 층 목록(최대 {ledger_module.BUILD_LAYERS_MAX}개) — risk_ledger_put_layer 의 layer_id 이거나 그 자리에서 쌓을 "
                   "{name, order, rows, source_file} 객체다. 차례는 order 가 정한다(목록 차례가 아니다).")
_A_BUILD_BASE = "기준 판 번호 — 그 판의 행 위에 덮는다. 비우면 빈 표에서 짓는다."
_A_BUILD_COLSET = "칸 정의 판 번호 — 비우면 가장 새 칸 정의다."
_A_DIFF_BASE = "견줄 판 번호 — 비우면 그 판의 기준 판이다."
_A_EXPORT_FMT = f"내보낼 꼴 — {' · '.join(ledger_module.EXPORT_FORMATS)}(csv 는 첫 줄이 보안 문구이고 둘째 줄이 칸 머리다)."
_A_LEDGER_OFFSET = f"건너뛸 행 수(0부터) — 앞 응답의 next_offset 을 준다. 한 쪽은 MCP 결과 상한({MCP_RESULT_CHARS:,}자) 안이다."
_A_EXPORT_RAW = ("참이면 csv 글 칸을 원장 그대로 낸다(원본 판정표와 바이트까지 견줄 때만 — 수식으로 읽힐 칸을 막지 않는다). 거짓(기본)이면 =, +, @ 로 "
                 "시작하거나 - 뒤가 수가 아닌 글 칸 앞에 ' 를 붙인다. json 에는 쓰지 않는다.")
_X_LEDGER_BODY = {"properties": {
    "columns": {"type": "array", "description": "kind=columns — 칸 정의 [{name, order, grade?, sp_key?, axis?, figure?}](칸 이름에 판정 낱말을 쓰면 422).",
                "items": {"type": "object", "additionalProperties": True, "properties": {
                    "name": {"type": "string", "description": "칸 이름."},
                    "order": {"type": "integer", "description": "칸 차례."},
                    "grade": {"description": "등급 칸인가(선택)."},
                    "sp_key": {"description": "SP 사전 키 칸인가(선택)."},
                    "axis": {"description": "표기 축(선택 — risk_taxonomy(part='labels') 의 축)."},
                    "figure": {"description": "그림 칸인가(선택)."}}}},
    "notice": {"type": "string", "description": "kind=columns 선택 — 내보내기 첫 줄 보안 문구."},
    "code_label": {"type": "string", "description": "kind=columns 선택 — 코드 칸의 머리 이름."},
    "keys": {"type": "array", "description": "kind=facts — [{key, from}](from 은 원장 칸 · @code · @version · @sources · @figures · @numbers · null).",
             "items": {"type": "object", "additionalProperties": True, "properties": {
                 "key": {"type": "string", "description": "facts 키."},
                 "from": {"description": "값을 가져올 원장 칸 · @code · @version · @sources · @figures · @numbers · null."}}}},
    "fields": {"type": "object", "description": "kind=decision_map — {결정 칸 경로: 원장 칸}."},
    "code_field": {"type": "string", "description": "kind=decision_map 선택 — 결정 항목 안에서 원장 코드를 쥔 경로(기본 code)."},
    "items": {"description": "kind=decision_map 선택 — risk_spec 의 항목 목록 경로(기본 ['findings'])."}}}
_X_LAYER_ROWS = {"examples": [{"R-001": {"등급": "A", "메모": None}}]}       # 열쇠가 원장 코드라 칸 이름을 미리 적을 수 없다 — 예만 싣는다
_X_BUILD_LAYERS = {"items": {"anyOf": [
    {"type": "string", "description": "risk_ledger_put_layer 의 layer_id."},
    {"type": "object", "additionalProperties": True, "description": "그 자리에서 쌓을 층.", "properties": {
        "name": {"type": "string", "description": "층 이름."},
        "order": {"type": "integer", "description": "덮는 차례."},
        "rows": {"type": "object", "description": "덮을 값 {코드: {칸: 값}}."},
        "source_file": {"description": "원천 파일 이름(선택)."}}}]}}


def _actor() -> str:
    return str(_caller().get("email") or "service")


# 판정표 · 묶음 읽기는 그 대상의 구성원만이다(사용자 결정 11-17 — REST 와 같은 문 · 같은 거절, mcp_scope_owner 의 조직 공개로 넓히지 않는다). 신원이
# 없으면 REST 와 같은 401 unauthorized, 구성원이 아니면 REST 와 같은 404 다. 본체는 스레드에서 돈다(반대 검토 L3 — 표 전부를 읽는 읽기가 이벤트
# 루프를 붙들지 않게). 요청 객체만 루프에서 집는다(_entry 와 같다).
LIST_CAP = 200


async def _member_read(fn: Callable[[str, str, str], dict], target_key: str | None = None, *, bundle_id: str | None = None) -> dict:
    request = _request()

    def call() -> dict:
        caller = routes.mcp_caller(request)
        if caller.get("kind") != "user" or not caller.get("email"):
            raise AppError("unauthorized", "인증된 사용자만 호출할 수 있습니다 — 판정표 · 묶음은 그 대상의 구성원만 읽는다(조직 공개로 열리지 않는다).", 401)
        key = target_key
        if bundle_id is not None:
            key = ledger_routes.bundle_target(bundle_id)
            if key is None:
                raise ledger_routes._bundle_missing(bundle_id)
        return fn(str(key), routes._target_reader(str(key), caller["email"]), caller["email"])

    call.__name__ = getattr(fn, "__name__", "member_read")
    return await anyio.to_thread.run_sync(lambda: _guarded(call))


def _cap_lists(out: dict, keys: Sequence[str], cap: int = LIST_CAP, *, fits: Callable[[dict], bool] | None = None,
               newest: bool = False) -> dict:
    """쪽마다 되풀이되는 요약 목록(쪽으로 나누지 않는 칸)을 `cap` 개로 자르고 원래 수를 <칸>_total 에 적는다 — newest 면 목록 뒤(가장 새 것) `cap`
    개를 두고 버린 옛 것의 수를 <칸>_older_omitted 에 적는다(반대 검토 2차 7). `fits` 를 주면 그것이 참이 될 때까지 가장 긴 목록을 반씩 더 줄인다 —
    무엇으로 잴지는 부르는 쪽이 정한다(반대 검토 2차 1 · 2 — 쪽으로 나누는 칸까지 같이 재면 요약 목록이 먼저 빈다). 이미 <칸>_total 이 적힌 답은 그
    수를 원래 수로 쓴다. 전부는 REST 답이다."""
    lists = {k: out[k] for k in keys if isinstance(out.get(k), list)}
    totals = {k: int(out.get(f"{k}_total") or len(v)) for k, v in lists.items()}
    keep = {k: min(len(v), cap) for k, v in lists.items()}

    def shaped() -> dict:
        got = dict(out)
        for k, n in keep.items():
            got[k] = lists[k][len(lists[k]) - n:] if newest else lists[k][:n]
            if n < totals[k]:
                got[f"{k}_total"] = totals[k]
                if newest:
                    got[f"{k}_older_omitted"] = totals[k] - n
        return got

    got = shaped()
    while fits is not None and not fits(got) and any(n > 0 for n in keep.values()):
        k = max(keep, key=keep.get)
        keep[k] //= 2
        got = shaped()
    return got


def _wire_fits(out: dict) -> bool:
    return _wire_chars(out) <= MCP_RESULT_CHARS


def _cite_brief(cite: Any) -> Any:
    """쪽 답의 인용 형식 — scope.codes 를 그 수로 줄인다(전부는 쪽 없는 답 · REST)."""
    if not isinstance(cite, dict) or not isinstance((cite.get("scope") or {}).get("codes"), list):
        return cite
    scope = dict(cite["scope"])
    scope["codes_n"] = len(scope.pop("codes"))
    return {**cite, "scope": scope}


@mcp.tool(annotations=_READ)
async def risk_ledger_overview(target_key: Annotated[str, Field(description=_A_TARGET_KEY)]) -> dict:
    """판정표 원장 한눈(읽기 전용) — 틀 종류별 판(columns · facts · decision_map) · 판정표 판 목록(기준 판 · 칸 정의 판 · 행 수 · 등급 바뀐 코드 수) · 판에 아직 쓰지 않은 층(used false) · 근거 묶음 · 숫자 원장 수 · 최근 내보내기를 준다(판 · 층 · 묶음 목록은 가장 새 200개까지이고 — 와이어에 맞게 더 줄일 때도 옛 것부터 버린다 — 줄였으면 <칸>_total 과 버린 옛 것의 수 <칸>_older_omitted, 전부는 REST), 판정표 도구의 시작이다(칸 정의가 없으면 risk_ledger_put_template(kind='columns') 부터), 그 대상의 구성원만 읽는다(조직 공개로 열리지 않는다)."""
    return await _member_read(lambda key, owner, _email: _cap_lists(ledger_routes.overview_payload(key, owner_sub=owner),
                                                                    ("layers", "bundles", "versions"), newest=True,
                                                                    fits=_wire_fits), target_key)


@mcp.tool(annotations=_ann(read=False))
async def risk_ledger_put_template(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                                   kind: Annotated[str, Field(description=_A_LEDGER_KIND, json_schema_extra=_enum(ledger_module.TEMPLATE_KINDS))],
                                   body: Annotated[dict, Field(description=_A_LEDGER_BODY, json_schema_extra=_X_LEDGER_BODY)]) -> dict:
    """판정표 틀 한 판 적기 — 쓰기: 칸 정의(칸 이름 · 차례 · 등급 칸 · SP 사전 키 칸 · 표기 축 · 그림 칸)나 facts 틀 · 결정 칸 대응을 사용자에게 보이고 확인한 뒤 부른다, 과제 고유 칸은 코드가 아니라 이 틀로만 들어간다, 같은 몸이면 지금 판을 돌려주고(created false) 다르면 새 판(version 이 하나 오른다)이다, 칸 이름에 판정 낱말(FAIL · 치명 따위)이 들면 422 다(좌석이 칸 이름을 판정으로 인용한다), 대상의 편집자 이상만 한다."""
    return await _entry(ledger_entry.put_template, target_key=target_key, kind=kind, body=body)


@mcp.tool(annotations=_ann(read=False))
async def risk_ledger_put_layer(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                                name: Annotated[str, Field(description=_A_LAYER_NAME)],
                                order: Annotated[int, Field(description=_A_LAYER_ORDER)],
                                rows: Annotated[dict, Field(description=_A_LAYER_ROWS, json_schema_extra=_X_LAYER_ROWS)],
                                source_file: Annotated[str | None, Field(description=_A_LAYER_SOURCE)] = None) -> dict:
    """덮어쓰기 층 하나 쌓기 — 쓰기: 어떤 행 · 칸을 어떤 차례로 덮을지 사용자에게 확인한 뒤 부른다, 판은 아직 바뀌지 않고 risk_ledger_build 가 층 차례대로 덮는다, 칸 정의에 없는 칸은 ledger_unknown_columns(422)다, 같은 (이름 · 차례 · 원천 · 행)이면 그 층을 돌려준다(created false), 답의 layer_id 를 risk_ledger_build 의 layers 에 준다, 대상의 편집자 이상만 한다."""
    return await _entry(ledger_entry.put_layer, target_key=target_key, name=name, order=order, rows=rows, source_file=source_file)


@mcp.tool(annotations=_ann(read=False))
async def risk_ledger_build(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                            layers: Annotated[list, Field(description=_A_BUILD_LAYERS, json_schema_extra=_X_BUILD_LAYERS)],
                            base_version: Annotated[int | None, Field(description=_A_BUILD_BASE)] = None,
                            colset_version: Annotated[int | None, Field(description=_A_BUILD_COLSET)] = None) -> dict:
    """판정표 판 짓기 — 쓰기: 기준 판과 덮을 층 차례를 사용자에게 보이고 확인한 뒤 부른다, 층을 order 차례로 덮어(같은 칸이면 뒤 층이 이긴다) 새 판을 세우고 덮은 칸마다 그 앞 값을 남긴다, 답은 판 번호 · 행 수(행으로 센다 — 파일 줄이 아니다) · 층마다 덮은 칸 · 바뀐 칸 · 새 코드 수 · 등급이 바뀐 코드(두 판에 다 있는 코드)다, 같은 (기준 판 · 층 · 칸 정의 판)이면 지은 판을 돌려준다(created false), 대상의 편집자 이상만 한다."""
    return await _entry(ledger_entry.build, target_key=target_key, layers=layers, base_version=base_version,
                        colset_version=colset_version)


@mcp.tool(annotations=_READ)
async def risk_ledger_diff(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                           version: Annotated[int, Field(description=_A_LEDGER_VERSION)],
                           base: Annotated[int | None, Field(description=_A_DIFF_BASE)] = None,
                           offset: Annotated[int, Field(description=_A_LEDGER_OFFSET)] = 0) -> dict:
    """판정표 두 판 비교(읽기 전용) — 바뀐 칸(code · column · before · after — 칸 정의 차례 · 코드 차례) · 든 · 빠진 코드 · 바뀐 코드 수 · 바뀐 칸 수 · 등급 칸과 등급이 바뀐 코드 수(두 판에 다 있는 코드만)를 준다, 수는 늘 전부이고 changes 는 와이어 상한 안에서 쪽으로 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(자르지 않는다 — 든 · 빠진 · 등급 바뀐 코드 목록은 쪽마다 앞 200개와 <칸>_total, 전부는 REST), 빈 칸(null · 빈 글)은 서로 같다, 그 대상의 구성원만 읽는다."""
    def call(key: str, owner_sub: str, _email: str) -> dict:
        full = ledger_routes.diff_payload(key, version, base, owner_sub=owner_sub)
        changes, start = full["changes"], max(0, int(offset or 0))

        def page(head: dict, take: int) -> dict:
            rows = changes[start:start + take]
            out = {**head, "changes": rows, "offset": start}
            if start + len(rows) < len(changes):
                out["next_offset"] = start + len(rows)
            return out

        # 요약 목록은 앞 200개로 자를 뿐이고, 바뀐 칸 하나만 실은 쪽도 넘칠 때만 더 줄인다 — 바뀐 칸 전부와 같이 재지 않는다(반대 검토 2차 1).
        head = _cap_lists(full, ("codes_added", "codes_removed", "grade_changed_codes"), fits=lambda got: _wire_fits(page(got, 1)))
        return _fit_list(lambda take: page(head, take), max(1, len(changes) - start), lambda out: len(out["changes"]))

    return await _member_read(call, target_key)


@mcp.tool(annotations=_READ)
async def risk_ledger_export(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                             version: Annotated[int | None, Field(description=_A_LEDGER_VERSION_OPT)] = None,
                             fmt: Annotated[str, Field(description=_A_EXPORT_FMT, json_schema_extra=_enum(ledger_module.EXPORT_FORMATS))] = "json",
                             offset: Annotated[int, Field(description=_A_LEDGER_OFFSET)] = 0,
                             raw: Annotated[StrictBool, Field(description=_A_EXPORT_RAW)] = False) -> dict:
    """판정표 판 내보내기(읽기 · 기록 한 줄) — csv(text 의 첫 줄이 보안 문구 · 둘째 줄이 칸 머리 · 이어 코드 차례의 행) 또는 json(table 의 첫 칸 notice · columns · rows)이고 값은 원장 그대로다(표기 규칙을 입히지 않는다 — csv 는 수식으로 읽힐 글 칸 앞에 ' 를 붙이고 그 수를 formula_guarded 에 적는다, raw=true 면 붙이지 않는다), 행은 와이어 상한 안에서 쪽으로 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(쪽마다 보안 문구 · 칸 머리가 앞에 선다), 누가 어느 판을 냈는지 내보내기 기록(export_id)이 남는다, 그 대상의 구성원만 읽는다."""
    def call(key: str, owner_sub: str, actor: str) -> dict:
        table = ledger_routes.export_table_for(key, version, owner_sub=owner_sub)       # 표는 한 번만 읽는다(쪽을 재는 동안 다시 읽지 않는다 — L3)
        start = max(0, int(offset or 0))
        out = _fit_list(lambda take: ledger_routes.export_page(key, version, fmt, owner_sub=owner_sub, offset=start, limit=take,
                                                               table=table, raw=raw),
                        max(1, len(table["rows"]) - start), lambda page: page["page_rows"])
        return ledger_routes.note_page(out, owner_sub=owner_sub, actor=actor)

    return await _member_read(call, target_key)


# ================================================================ 근거 묶음(RK-02 — contracts §1)
_A_BUNDLE_TEMPLATE = ("묶음 틀 {name, caps{칸: 자}, total_cap} — caps 의 칸은 칸 정의에 등록된 이름만(그 밖은 bundle_unknown_fields 422), 칸 하나가 "
                      "근거 항목 하나이고 상한은 그 항목 글 전체의 자수다. 틀 차례로 채우며 합 상한이 남은 만큼만 다음 칸에 준다.")
_A_BUNDLE_VERSION = "실을 판정표 판 번호 — 비우면 가장 새 판이다."
_A_BUNDLE_CODES = "실을 행 코드 목록 — 비우면 그 판의 행 전부다(그 판에 없는 코드는 422). 색인이 실은 코드 전부를 적는다."
_A_BUNDLE_MASK = ("늘 참이다 — 묶음은 칸 값의 개인정보 꼴(메일 · 전화 · 사설 IP · 주민번호 · 표지 붙은 사번)을 [가림:…] 으로 늘 가리고 끌 수 없다(false 는 "
                  "bundle_mask_required 422 — 사용자 결정 11-17, 게이트웨이는 이 묶음을 다시 가리지 않는다).")
_A_BUNDLE_ID = "근거 묶음 id(eb_… — risk_build_evidence_bundle 응답의 bundle_id · risk_ledger_overview 의 bundles[].bundle_id)."
_A_BUNDLE_OFFSET = (f"비우면 evidence 전부를 한 번에 준다(엔진 · deliberate_start 에 그대로 넣는 길 — contracts §1). 숫자를 주면 그 항목(0부터)부터 "
                    f"MCP 결과 상한({MCP_RESULT_CHARS:,}자) 안의 쪽이고 남으면 next_offset 이다(Claude 에서 직접 읽을 때).")
_X_BUNDLE_TEMPLATE = {"properties": {
    "name": {"type": "string", "description": "묶음 틀 이름."},
    "caps": {"type": "object", "description": "{칸 이름: 그 칸 항목 글 전체의 상한(자)} — 칸은 칸 정의에 등록된 이름만(그 밖은 bundle_unknown_fields 422)."},
    "total_cap": {"description": "합 상한(자) — 틀 차례로 채우며 남은 만큼만 다음 칸에 준다."}}}


@mcp.tool(annotations=_ann(read=False))
async def risk_build_evidence_bundle(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                                     template: Annotated[dict, Field(description=_A_BUNDLE_TEMPLATE, json_schema_extra=_X_BUNDLE_TEMPLATE)],
                                     version: Annotated[int | None, Field(description=_A_BUNDLE_VERSION)] = None,
                                     codes: Annotated[list[str] | None, Field(description=_A_BUNDLE_CODES)] = None,
                                     mask: Annotated[StrictBool, Field(description=_A_BUNDLE_MASK)] = True) -> dict:
    """심의 근거 묶음 만들기 — 쓰기: 어느 판의 어느 행 · 칸을 어떤 상한으로 실을지 사용자에게 보이고 확인한 뒤 부른다, 판정표 행을 엔진 근거 항목 꼴({source, tool, args, result, key})로 묶고 맨 앞은 늘 색인(실은 행 코드 전부 · 판 · 칸 정의 판 · 묶음 id · 본문 지문 · '이 목록 밖의 행은 싣지 않았다 — 없다는 뜻이 아니다')이다, 칸 값은 표기 규칙(등급 [등급 A조] · 유형① · 주의 A · VRD-COND)으로 적고 개인정보 꼴은 늘 가린다(끌 수 없다 — 이 앱이 묶음 가림의 유일한 자리다), 엔진 상한(항목 수 · 합 자수 — 넘으면 bundle_too_many_items · bundle_too_large 422 와 넘은 값 · 상한)을 넘으면 만들지 않는다, 답은 bundle_id(eb_ 머리) · fingerprint · items_n · total_chars · 칸별 자수와 잘림 · masked_n · limits · 인용 형식 cite(source_kind risk_bundle)이고 같은 입력이면 같은 묶음이다(created false), 대상의 편집자 이상만 한다."""
    return await _entry(ledger_entry.build_bundle, target_key=target_key, template=template, version=version, codes=codes, mask=mask)


@mcp.tool(annotations=_READ)
async def risk_get_evidence_bundle(bundle_id: Annotated[str, Field(description=_A_BUNDLE_ID)],
                                   offset: Annotated[int | None, Field(description=_A_BUNDLE_OFFSET)] = None) -> dict:
    """근거 묶음 받기(읽기 전용) — {bundle_id, target_key, version, fingerprint, cite, evidence} 이고 evidence 를 고치지 않고 deliberate_start(evidence=…) 에 넣는다(지문은 sha256(json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))) — 받는 쪽이 다시 재어 같은지 본다), 묶음의 개인정보는 이 앱이 이미 가렸다(늘 가린다), 묶음이 커서 Claude 에서 직접 읽으면 offset 으로 쪽을 받는다(그때는 그 쪽의 항목만이라 지문을 다시 재지 않고 cite.scope 의 코드는 수만 싣는다), 그 대상의 구성원만 연다(REST 와 같은 문 — 조직 공개로 열리지 않고, 남 · 없는 묶음은 같은 404)."""
    def call(_key: str, owner_sub: str, _email: str) -> dict:
        full = ledger_routes.bundle_payload(bundle_id, owner_sub=owner_sub)
        if offset is None:
            return full
        start = max(0, int(offset))
        items = full["evidence"]

        def page(take: int) -> dict:
            rows = items[start:start + take]
            out = {**full, "cite": _cite_brief(full.get("cite")), "evidence": rows, "offset": start, "items_n": len(items), "paged": True}
            if start + len(rows) < len(items):
                out["next_offset"] = start + len(rows)
            return out

        return _fit_list(page, max(1, len(items) - start), lambda out: len(out["evidence"]))

    return await _member_read(call, bundle_id=bundle_id)


# ================================================================ 원천의 출처 표지(RK-06)
_A_PROV_SNAPSHOT = "볼 스냅샷 id — 비우면 그 과제의 가장 새 스냅샷이다(스냅샷이 없으면 원천 카드만 본다). 그 과제의 스냅샷이 아니면 404 다."


@mcp.tool(annotations=_READ)
def risk_get_provenance(project_id: Annotated[str, Field(description=_A_PROJECT_ID)],
                        snapshot_id: Annotated[str | None, Field(description=_A_PROV_SNAPSHOT)] = None) -> dict:
    """원천의 출처 표지(읽기 전용) — mcad(StepForge 과제 id · 이름 · 검출 잡 · 단계 신호 · 앱 판) · dyna(앱 키 — 게이트웨이 list_tool_apps 이름 · 환경 env — 게이트웨이 낱말 dev · prod · unknown · 덱 파일 · 읽은 요소 수 · 덱 파트 수와 요소가 있는 파트 수) · ecad(ODB job_id · 보드 이름 · revision)를 앱이 실제로 가진 값만 싣고, 원천 앱이 내지 않는 칸(StepForge 단계 · 판, 덱에 적힌 요소 수 · 덱 판)은 null 과 unknown 의 까닭, 그 앱이 내줘야 할 것은 needs 다, warnings 는 이른 사본(검출 흔적 없음 · 계면 0) · 빈 앱 키 · 옛 앱 키 · 운영 아닌 env · 요소 없는 파트 · 판 불일치이고 checks 는 검사마다 ok · warn · unknown 이다, 좌석 · 사람이 MCAD 를 null 로 읽거나 개발 박스의 덱을 운영으로 읽기 전에 본다."""
    return _scoped("project", project_id, ledger_routes.provenance_payload, project_id, snapshot_id)


# ================================================================ 결정 → 판정표 층(RK-03 — contracts §3)
_A_DEC_JSON = ("결정 JSON — 엔진 deliberate_result(view='decision_json') 답 전체나 그 안의 decision_json({risk_spec, votes{tally}, cites}). decision_text · "
               "job_id 와 함께 주지 않는다.")
_A_DEC_TEXT = "결정문 글 — 마지막 ```json 펜스(없으면 끝의 균형 중괄호)의 schema 가 risk_spec 인 객체를 읽는다. 표결은 모른다고 말한다."
_A_DEC_JOB = ("심의 잡 id(deliberate_start 의 job_id) — 앱이 부른 사람의 포털 PAT 로 게이트웨이 deliberate_result 를 읽는다(decision_json 꼴이 없으면 "
              "summary 의 결정문 글 · 표결).")
_A_DEC_MAPPING = ("칸 대응 {fields: {결정 칸 경로: 원장 칸}, code_field?, items?} — 비우면 등록된 decision_map 틀이다. code_field(기본 code)가 결정 항목 "
                  "안에서 원장 코드를 쥔 경로, items(기본 ['findings'])가 risk_spec 의 항목 목록이다.")
_A_DEC_MAP_VERSION = "등록된 decision_map 틀의 판 — 비우면 가장 새 판이다(mapping 을 주면 쓰지 않는다)."
_A_DEC_VERSION = "앞 값을 견줄 판정표 판 — 비우면 가장 새 판이다(판이 없으면 앞 값이 모두 빈 칸이다)."
_A_DEC_LAYER_NAME = f"쌓을 층 이름(최대 {ledger_module.NAME_MAX}자) — 비우면 '결정 반영 <job_id 또는 입력 종류>' 다."
_A_DEC_LAYER_ORDER = "쌓을 층의 차례 — 비우면 이 대상 층 가운데 가장 큰 차례 + 10 이다(가장 늦게 덮는다)."
_X_DEC_JSON = {"properties": {
    "decision_json": {"type": "object", "description": "deliberate_result(view='decision_json') 답 전체를 줄 때의 안쪽 결정 — {risk_spec, votes, cites}."},
    "risk_spec": {"description": "의장 결정의 risk_spec 객체(항목 목록 findings 와 칸)."},
    "votes": {"description": "표결 — {tally: {…}}. 합의 문장 대조(consistency)에 쓴다."},
    "cites": {"description": "근거 인용 수 · 목록."}}}
_X_DEC_MAPPING = {"properties": {
    "fields": {"type": "object", "description": "{결정 칸 경로: 원장 칸}."},
    "code_field": {"type": "string", "description": "결정 항목 안에서 원장 코드를 쥔 경로(기본 code)."},
    "items": {"description": "risk_spec 의 항목 목록 경로(기본 ['findings'])."}}}


@mcp.tool(annotations=_ann(read=False, idempotent=False, world=True))
async def risk_ledger_apply_decision(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                                     decision_json: Annotated[dict | None, Field(description=_A_DEC_JSON, json_schema_extra=_X_DEC_JSON)] = None,
                                     decision_text: Annotated[str | None, Field(description=_A_DEC_TEXT)] = None,
                                     job_id: Annotated[str | None, Field(description=_A_DEC_JOB)] = None,
                                     mapping: Annotated[dict | None, Field(description=_A_DEC_MAPPING, json_schema_extra=_X_DEC_MAPPING)] = None,
                                     mapping_version: Annotated[int | None, Field(description=_A_DEC_MAP_VERSION)] = None,
                                     version: Annotated[int | None, Field(description=_A_DEC_VERSION)] = None,
                                     layer_name: Annotated[str | None, Field(description=_A_DEC_LAYER_NAME)] = None,
                                     layer_order: Annotated[int | None, Field(description=_A_DEC_LAYER_ORDER)] = None) -> dict:
    """결정 → 판정표 층 — 쓰기: 어느 결정(결정 JSON · 결정문 글 · 심의 job_id 가운데 하나)을 어느 칸 대응으로 옮길지 사용자에게 확인한 뒤 부른다, 결정 항목마다 code_field 가 원장 코드이고 칸마다 상태(filled 앞 값이 비었거나 같다 · conflict 앞 값과 다르다 — 층에 싣고 표시 · empty 값이 비었다 · no_source 결정에 그 칸이 없다)와 상태별 수 · 표결 집계 · 합의 문장 대조(consistency — '전원 합의' 꼴인데 조건부 · 반대가 있으면 match=false)를 주고 채운 칸을 덮어쓰기 층 하나(origin decision)로 쌓는다, 판은 아직 바뀌지 않으니 risk_ledger_build 로 덮는다, 패널 결과 다시 저장의 길은 쓰지 않아 등록부 · 항목 위치를 건드리지 않는다, 대상의 편집자 이상만 한다(job_id 는 부른 사람의 PAT — 없으면 decision_pat_absent)."""
    return await _entry(ledger_entry.apply_decision, target_key=target_key, decision_json=decision_json, decision_text=decision_text,
                        job_id=job_id, mapping=mapping, mapping_version=mapping_version, version=version, layer_name=layer_name,
                        layer_order=layer_order)


# ================================================================ 숫자 원장 · 금지값 점검(RK-04)
_A_NUMBERS = (f"숫자 행 목록(최대 {ledger_numbers_module.NUMBERS_MAX:,}개) [{{name, value, unit?, definition?, revision?, source_file?, line?, "
              "metric_key?}}] — value 는 수, (name, revision)이 겹치면 422, metric_key 는 MET-STRESS 꼴이다. 지금 원장을 통째로 갈아 쓴다.")
_A_FORBIDDEN = (f"금지값 목록(최대 {ledger_numbers_module.FORBIDDEN_MAX:,}개) [{{code, value, unit?, reason}}] — code 는 원장 코드이거나 '*'(모든 코드), "
                "reason 은 필수다. 비우면 금지값이 없다.")
_A_CHECK_TEXT = "점검할 글(결정문 · 보고서 초안 따위) — bundle_id 와 함께 주지 않는다. 줄마다 그 줄에 나온 원장 코드를 금지값의 코드로 본다."
_A_CHECK_BUNDLE = "점검할 근거 묶음 id(eb_ … — 그 대상의 묶음만) — 칸 항목의 'R-001 | 값' 줄은 그 줄의 코드를 안다. text 와 함께 주지 않는다."
_A_CHECK_CODE = "모든 줄을 이 코드의 글로 보고 금지값을 견준다 — 비우면 줄마다 그 줄의 코드다."
_X_NUMBERS = _items(
    typed=False,
    name={"type": "string", "description": "수의 이름 — (name, revision)이 겹치면 422."},
    value={"type": "number", "description": "값(수)."},
    unit={"description": "단위(선택 — MPa · mm · s 따위)."},
    definition={"description": "정의(선택)."},
    revision={"description": "리비전(선택)."},
    source_file={"description": "출처 파일(선택)."},
    line={"description": "출처 줄(선택)."},
    metric_key={"description": "지표 키(선택 — MET-STRESS 꼴)."})
_X_FORBIDDEN = _items(
    typed=False,
    code={"type": "string", "description": "원장 코드 또는 '*'(모든 코드)."},
    value={"description": "쓰면 안 되는 값."},
    unit={"description": "단위(선택)."},
    reason={"type": "string", "description": "까닭(필수)."})


@mcp.tool(annotations=_ann(read=False, destructive=True))
async def risk_numbers_put(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                           numbers: Annotated[list, Field(description=_A_NUMBERS, json_schema_extra=_X_NUMBERS)],
                           forbidden: Annotated[list | None, Field(description=_A_FORBIDDEN, json_schema_extra=_X_FORBIDDEN)] = None) -> dict:
    """숫자 원장 · 금지값 적기 — 쓰기: 어떤 수(이름 · 값 · 단위 · 정의 · 리비전 · 출처 파일 · 줄 · 지표 키)와 코드별 금지값(까닭 필수)을 적을지 사용자에게 보이고 확인한 뒤 부른다, 그 대상의 원장을 통째로 갈아 쓰고 같은 몸이면 바꾸지 않는다(changed false), 대상의 편집자 이상만 한다."""
    return await _entry(ledger_entry.put_numbers, target_key=target_key, numbers=numbers, forbidden=forbidden)


@mcp.tool(annotations=_READ)
async def risk_numbers_check(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                             text: Annotated[str | None, Field(description=_A_CHECK_TEXT)] = None,
                             bundle_id: Annotated[str | None, Field(description=_A_CHECK_BUNDLE)] = None,
                             code: Annotated[str | None, Field(description=_A_CHECK_CODE)] = None) -> dict:
    """글 · 근거 묶음의 수 점검(읽기 전용 — 쓰지 않는다) — 숫자 원장과 대조해 원장에 없는 수(not_in_ledger — 작은 정수까지 센다) · 금지값 쓰임(forbidden — 코드 '*' 는 어디서나, 아니면 그 코드의 줄에서) · 단위 불일치(unit_mismatch — 같은 값에 다른 단위) · 원장에 없는 id 꼴(unknown_ids — 원장 코드 · 지표 키와 같은 머리인데 없는 R-… · MET-…)의 수(counts)와 위치(where · col · 앞뒤 글, 목록마다 앞 500개 — 와이어가 모자라면 더 줄이고 shown_per_list 에 적는다)를 준다, 코드 · 키 꼴 낱말 속 숫자는 수로 세지 않는다, 그 대상의 구성원만 부른다."""
    def call(key: str, owner_sub: str, _email: str) -> dict:
        body = entry._body(ledger_routes.NumbersCheckBody, text=text, bundle_id=bundle_id, code=code)
        return _fit_findings(ledger_routes.numbers_check_payload(key, body, owner_sub=owner_sub))

    return await _member_read(call, target_key)


_CHECK_LISTS = ("not_in_ledger", "forbidden", "unit_mismatch", "unknown_ids")


def _fit_findings(out: dict) -> dict:
    """점검 답이 MCP_RESULT_CHARS 를 넘으면 목록마다 앞 몇 개로 줄인다 — 수(counts)는 늘 전부이고, 줄인 것은 shown_per_list 에 적는다(전부는 REST
    POST /api/targets/{key}/numbers/check)."""
    keep = max((len(out.get(k) or []) for k in _CHECK_LISTS), default=0)
    while _wire_chars(out) > MCP_RESULT_CHARS and keep > 1:
        keep = max(1, keep // 2)
        out = {**out, **{k: (out.get(k) or [])[:keep] for k in _CHECK_LISTS}, "shown_per_list": keep}
    return out


# ================================================================ 보고 묶음(RK-05)
_RB_LISTS = ("figures", "sources", "numbers")
_A_FACTS_VERSION = "facts 틀의 판 — 비우면 가장 새 판이다(틀이 없으면 ledger_facts_template_missing 409)."
_A_RB_OFFSET = f"건너뛸 코드 수(0부터) — 앞 응답의 next_offset 을 준다. facts 는 MCP 결과 상한({MCP_RESULT_CHARS:,}자) 안의 쪽이다."


@mcp.tool(annotations=_READ)
async def risk_export_report_bundle(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                                    version: Annotated[int | None, Field(description=_A_LEDGER_VERSION_OPT)] = None,
                                    template_version: Annotated[int | None, Field(description=_A_FACTS_VERSION)] = None,
                                    offset: Annotated[int, Field(description=_A_RB_OFFSET)] = 0) -> dict:
    """판정표 판 → 보고 묶음(읽기 · 기록 한 줄) — 첫 칸 notice(보안 문구) · report_bundle_id(rb_ 머리 — 같은 판 · 같은 틀이면 같은 id) · 인용 형식 cite(source_kind risk_report_bundle) · 코드마다 facts(등록된 facts 틀의 키 전부 — 값이 없으면 null 이고 null_reasons 에 까닭) · 그림 참조(figures) · 그 코드를 덮은 층(sources — 판 · 층 · 원천 파일) · 숫자 원장 참조(numbers)와 표기 규칙 검사(label_check — 단독 대문자 A ~ J 수)를 준다, facts 는 와이어 상한 안에서 쪽으로 주어 남으면 next_offset 을 offset 으로 주고 이어 받는다(머리 · 수 · 지문은 쪽마다 같다), 쪽 답의 그림은 그 쪽 코드의 것 전부(한 쪽에 200개까지 — 넘칠 코드부터는 다음 쪽) · 출처 층 · 숫자 참조는 첫 쪽에만(200개까지와 <칸>_total) · cite.scope 의 코드는 수만이다(전부는 REST), 그리기는 ReportArchive 몫이다, 그 대상의 구성원만 읽는다."""
    def call(key: str, owner_sub: str, actor: str) -> dict:
        full = ledger_routes.report_bundle_payload(key, version, template_version, owner_sub=owner_sub)
        start = max(0, int(offset or 0))

        per_code = Counter(f["code"] for f in full["figures"])

        def page(take: int) -> dict:
            rows, figures_n = [], 0
            for r in full["facts"][start:start + take]:
                # 그림은 그 쪽 코드의 것을 다 싣는다 — 한 쪽의 그림이 200개를 넘을 코드부터는 다음 쪽이다(코드 하나가 혼자 넘으면 그 하나는 싣는다).
                if rows and figures_n + per_code[r["code"]] > LIST_CAP:
                    break
                rows.append(r)
                figures_n += per_code[r["code"]]
            codes = {r["code"] for r in rows}
            # 출처 층 · 숫자 참조는 첫 쪽에만(뒤 쪽은 수만) · 인용 형식의 코드는 수만(반대 검토 M5). 여기서는 200개로 자를 뿐이다 — 와이어에 맞추는
            # 것은 facts 쪽 수다(반대 검토 2차 2 — 쪽 안에서 줄이면 facts 를 자르기 전에 그림 · 출처 · 숫자가 빈다).
            out = {**full, "facts": rows, "offset": start, "cite": _cite_brief(full["cite"]),
                   "figures": [f for f in full["figures"] if f["code"] in codes],
                   "sources": full["sources"] if start == 0 else [], "numbers": full["numbers"] if start == 0 else []}
            if start:
                out["sources_total"], out["numbers_total"] = len(full["sources"]), len(full["numbers"])
            if start + len(rows) < len(full["facts"]):
                out["next_offset"] = start + len(rows)
            return _cap_lists(out, _RB_LISTS)

        out = _fit_list(page, max(1, len(full["facts"]) - start), lambda got: len(got["facts"]))
        out = _cap_lists(out, _RB_LISTS, fits=_wire_fits)      # facts 하나만 실은 쪽도 넘칠 때만 줄인다(한 번)
        return ledger_routes.note_report_bundle(out, owner_sub=owner_sub, actor=actor)

    return await _member_read(call, target_key)


# ---------------------------------------------------------------- 스위치 뒤의 도구(기본 꺼짐 — 꺼진 박스의 tools/list 는 종전과 같다)
# 종합 보고서 판을 Report Archive 초안으로 내보내는 두 창구(사용자 결정 2026-11-21 · 11-22 — docs/ra-report-draft.md). RA 에 쓰는 것은 포털이고
# (그 사람의 RA 연결로) 이 앱은 재료를 내주고 결과를 적을 뿐이다 — 앱에 쓰기 토큰이 없다. HWAXRISK_RA_REPORT_DRAFT 가 켜진 박스에서만 등록한다
# (기동 때 한 번 읽는다). 이름이 risk_ 로 시작한다 — 리스크 심사 좌석에는 닿지 않는다(D-18 — 엔진이 리스크 앱 도구를 변경 · 스냅샷 둘만 열고
# 나머지를 이름으로 막는다). 둘 다 원장을 쓰는 도구라 위임으로 확인된 사람만 부른다(entry.require_delegate).
_A_RA_VERSION = ("내줄 종합 보고서 판(risk_get_report 응답의 version) — 주면 지금 판과 같을 때만 내준다(다르면 409 report_version_moved)."
                 " 비우면 지금 판이다.")
_A_RA_REPORT_UID = "적을 보고서 판(risk_report_ra_material 응답의 report_uid)."
_A_RA_REPORT_ID = "RA 가 준 초안 번호(1 이상) — 초안을 만든 직후 먼저 적는다. 이미 적힌 번호와 다르면 409 ra_report_id_conflict 다."
_A_RA_URL = "RA 가 준 초안 주소(/w/<공간>/reports/<번호>) — 꼴이 맞고 번호가 초안 번호와 같을 때만 적힌다."
_A_RA_PAGES_SENT = "RA 에 실린 쪽 수(0 이상 pages_total 이하 — 줄어들지 않는다). pages_total 과 같고 까닭이 없으면 다 실린 것이다."
_A_RA_ERROR_REASON = "멈춘 까닭 낱말(40자까지 — 예 rejected · unauthorized · transient). 멈추지 않았으면 비운다."
_A_RA_ERROR_TEXT = f"멈춘 까닭 글({report_ra.ERROR_MAX}자까지)."
_A_RA_UNKNOWN = ("초안을 만드는 호출의 결과를 모른다(불통 · 시간 초과)는 표시 — 참이면 초안 번호가 없어도 「보내는 중」 으로 남긴다(곧바로 다시"
                 " 만들면 초안이 둘이 될 수 있다).")


async def risk_report_ra_material(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                                  version: Annotated[int | None, Field(description=_A_RA_VERSION)] = None) -> dict:
    """종합 보고서 판을 Report Archive 초안으로 만들 재료 받기 — 쓰기(원장에 「보내는 중」 을 잡는다): 포털이 사람이 누른 호출에서 부른다, 그 대상의 지금 종합 보고서 판을 RA 초안으로 만들 재료를 준다 — title(그대로 쓴다 — 리스크 심사 좌석의 보고서 검색 거름이 읽는 머리가 들어 있다) · tags · template{id, version} · pages(쪽마다 {블록: [글…]} — 1쪽으로 초안을 만들고 2쪽부터 차례로 붙인다) · pages_total · ra(원장 — report_id 가 있으면 그 초안의 pages_sent 다음 쪽부터 잇는다), 이 앱은 RA 에 아무것도 보내지 않는다 — 받은 쪽이 그 사람의 RA 연결로 쓰고 결과를 risk_report_ra_record 로 적는다, 한 판에 초안 하나다 — 이미 다 실린 판이면 already 가 참이고 재료가 없다(ra.report_id 가 그 초안), 보내는 중인 판은 409 ra_report_in_progress · 다른 사람이 만들다 멈춘 초안은 409 ra_report_other_author, 비공개 과제는 내주지 않는다(ra_report_withheld), 포털의 창구다 — Claude 에서 손으로 부르지 않는다(답이 보고서 전체 쪽이라 MCP 결과 상한 밖이고, 받고 적지 않으면 그 판이 한동안 보내는 중으로 잡힌다 — 풀려면 risk_report_ra_record 에 error_reason 을 적는다), 편집자 이상만 부른다."""
    return await _entry(entry.report_ra_material, target_key=target_key, version=version)


async def risk_report_ra_record(target_key: Annotated[str, Field(description=_A_TARGET_KEY)],
                                report_uid: Annotated[str, Field(description=_A_RA_REPORT_UID)],
                                report_id: Annotated[int | None, Field(description=_A_RA_REPORT_ID, json_schema_extra={"minimum": 1})] = None,
                                url: Annotated[str | None, Field(description=_A_RA_URL)] = None,
                                pages_sent: Annotated[int | None, Field(description=_A_RA_PAGES_SENT, json_schema_extra={"minimum": 0})] = None,
                                error_reason: Annotated[str | None, Field(description=_A_RA_ERROR_REASON)] = None,
                                error_text: Annotated[str | None, Field(description=_A_RA_ERROR_TEXT)] = None,
                                outcome_unknown: Annotated[StrictBool, Field(description=_A_RA_UNKNOWN)] = False) -> dict:
    """Report Archive 초안으로 보낸 결과 적기 — 쓰기(원장): risk_report_ra_material 로 재료를 받아 간 그 사람만 적는다(아니면 409 ra_report_not_claimed), 사실만 준다 — 초안 번호(report_id) · 주소(url) · RA 에 실린 쪽 수(pages_sent) · 멈춘 까닭(error_reason · error_text), 상태는 앱이 정한다 — 까닭 없이 전부 실렸으면 sent · 덜 실렸으면 보내는 중 그대로(초안을 만든 직후 번호를 먼저 적어 둔다), 까닭이 있고 초안이 섰으면 partial(만든 사람이 다음 쪽부터 잇는다) · 초안이 없고 확실한 거절이면 보낸 적 없는 상태 · 초안이 없는데 결과를 모르면(outcome_unknown) 보내는 중으로 남는다, 감사 행은 실린 쪽이 늘었을 때만 선다, 편집자 이상만 부른다."""
    return await _entry(entry.report_ra_record, target_key=target_key, report_uid=report_uid, report_id=report_id, url=url,
                        pages_sent=pages_sent, error_reason=error_reason, error_text=error_text, outcome_unknown=outcome_unknown)


SWITCHED_TOOLS: tuple[tuple[str, Any, Any], ...] = (
    ("risk_report_ra_material", risk_report_ra_material, config.ra_report_draft_enabled),
    ("risk_report_ra_record", risk_report_ra_record, config.ra_report_draft_enabled),
)
# 스위치 뒤 도구의 표지 — 둘 다 원장을 쓴다(재료 받기는 판에 「보내는 중」 을 잡고 적기는 결과를 적는다). RA 에 쓰는 것은 포털이라 바깥은 아니다.
SWITCHED_ANNOTATIONS: dict[str, ToolAnnotations] = {
    "risk_report_ra_material": _ann(read=False, idempotent=False),
    "risk_report_ra_record": _ann(read=False),
}


def switched_tools(cfg: Any = None) -> list[str]:
    """그 설정에서 등록될 스위치 뒤의 도구 이름."""
    return [name for name, _fn, enabled in SWITCHED_TOOLS if enabled(cfg)]


def register_switched_tools(server: MCPServer, cfg: Any = None) -> list[str]:
    """스위치가 켜진 도구만 그 서버에 등록한다 — 등록한 이름을 돌려준다."""
    names = switched_tools(cfg)
    for name, fn, _enabled in SWITCHED_TOOLS:
        if name in names:
            server.tool(annotations=SWITCHED_ANNOTATIONS[name])(fn)
    return names


register_switched_tools(mcp)
