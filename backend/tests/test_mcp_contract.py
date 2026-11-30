# MCP 공통 계약(HWAXPortal docs/mcp-modernize contract C1 · C3 · C5 · C6) — 실제 list_tools 로 표지 · 인자 설명 · 설명 길이 · 허용값을 단언한다
"""게이트웨이는 앱의 readOnlyHint 를 읽기 판정(루틴 단계 · 읽기 전용 PAT · 쓰기 분류)에 쓴다 — 표지가 틀리면 쓰기가 읽기로 열리거나 읽기가 막힌다.
표지는 도구마다 본체가 실제로 쓰는 것을 코드로 보고 정했다(app/mcp_server.py 의 _ann 머리말). 여기서는 그 판정을 고정하고, 포털 HE팀 운영자 목록 ·
게이트웨이 읽기 목록과 어긋나지 않는지 본다(형제 리포가 곁에 있을 때)."""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import re
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

import app.mcp_server as srv
from app import config, entry, routes

ROOT = Path(__file__).resolve().parents[3]          # 리포 곁(형제 리포가 있는 자리)
HE_TEAM = ROOT / "HWAXPortal" / "infra" / "personas" / "he-team.json"
READ_TOOLS = ROOT / "HWAXMcpGateway" / "read_tools.json"
BACKEND = "heax-hwax_risk"

# 읽기 도구 — 원장 · 잡 · 파일을 바꾸지 않는다(거절 셈 · 열람 감사 · 내보내기 기록은 읽은 기록). 바깥은 게이트웨이 너머 ODB 허브 · StepForge 를 읽는 셋.
READ = {"risk_list_projects", "risk_get_coverage", "risk_list_panels", "risk_get_panel_transcript", "risk_taxonomy", "risk_get_precedents",
        "risk_similar_projects", "risk_get_snapshot", "risk_get_diff", "risk_get_registry", "risk_claims_for_ref", "risk_next_step",
        "risk_get_sameas", "risk_get_units", "risk_get_cells", "risk_get_expert_report", "risk_get_issues", "risk_get_report",
        "risk_find_projects_by_subject", "risk_ledger_overview", "risk_ledger_diff", "risk_ledger_export", "risk_get_evidence_bundle",
        "risk_get_provenance", "risk_numbers_check", "risk_export_report_bundle", "risk_find_ecad_boards", "risk_locate_for_section",
        "risk_propose_board_transform"}
# 쓰기 가운데 있던 값을 덮거나 떼거나 되돌릴 수 없게 끝내는 것(취소 · 다시 저장 · 갈아 쓰기 · 떼기).
DESTRUCTIVE = {"risk_submit_panel_result", "risk_decide_sameas", "risk_job_action", "risk_repersist_panel", "risk_set_ecad_board",
               "risk_set_project_subject", "risk_set_board_transform", "risk_set_item_location", "risk_numbers_put"}
# 같은 인자로 거듭 부르면 또 바뀌는 쓰기(새 행 · 새 층 · 다시 조립하는 동결 · 다시 저장).
NOT_IDEMPOTENT = {"risk_get_brief", "risk_submit_panel_result", "risk_add_finding", "risk_repersist_panel", "risk_ledger_apply_decision",
                  "risk_report_ra_material"}
# 게이트웨이 너머를 부르거나 그 일을 띄우는 도구.
OPEN_WORLD = {"risk_find_ecad_boards", "risk_locate_for_section", "risk_propose_board_transform", "risk_get_brief", "risk_add_source",
              "risk_capture_snapshot", "risk_start_job", "risk_job_action", "risk_set_ecad_board", "risk_set_project_subject",
              "risk_set_board_transform", "risk_ledger_apply_decision"}
DESC_MIN, DESC_MAX = 150, 1500        # contract C1 상한(웹 챗 바인딩 상한 2,400 · 게이트웨이 4,000 보다 넉넉히 아래)


def _all_tools() -> list:
    """기본 도구 + 스위치 뒤 도구(켠 서버에 올려 본다)."""
    tools = list(asyncio.run(srv.mcp.list_tools()))
    fresh = MCPServer("switched")
    srv.register_switched_tools(fresh, dataclasses.replace(config.settings, risk_ra_report_draft=True))
    return tools + list(asyncio.run(fresh.list_tools()))


def test_모든_도구에_네_표지가_참거짓으로_있다():
    for t in _all_tools():
        a = t.annotations
        assert a is not None, t.name
        hints = (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint)
        assert all(isinstance(h, bool) for h in hints), (t.name, hints)


def test_표지는_코드로_확인한_판정_그대로다():
    tools = {t.name: t.annotations for t in _all_tools()}
    assert len(tools) == 54
    assert {n for n, a in tools.items() if a.read_only_hint} == READ
    writes = set(tools) - READ
    assert {n for n in writes if tools[n].destructive_hint} == DESTRUCTIVE
    assert {n for n in writes if not tools[n].idempotent_hint} == NOT_IDEMPOTENT
    assert {n for n, a in tools.items() if a.open_world_hint} == OPEN_WORLD
    for n in READ:          # 읽기는 파괴 · 반복 효과가 없다(스펙 — 읽기면 두 표지는 뜻이 없지만 게이트웨이는 destructiveHint 를 먼저 본다)
        assert tools[n].destructive_hint is False and tools[n].idempotent_hint is True, n


def test_쓰기라고_적은_도구는_쓰기_표지이고_읽기_전용이라고_적은_도구는_읽기다():
    """설명 머리의 '쓰기:' · '읽기 전용' 과 표지가 같은 말을 한다(게이트웨이는 표지를, 사람은 설명을 읽는다)."""
    for t in _all_tools():
        head = t.description.strip()[:120]
        if "쓰기:" in head or "쓰기(" in head:
            assert t.annotations.read_only_hint is False, t.name
        if "읽기 전용" in head:
            assert t.annotations.read_only_hint is True, t.name


def test_패널_브리프는_이름과_달리_원장에_동결을_적는다():
    """risk_get_brief 는 부를 때마다 브리프를 조립해 동결(UPDATE rr_panels)하고 품질 칸을 적는다 — 읽기 표지를 달면 읽기 전용 PAT · 루틴 단계가
    원장을 쓴다."""
    src = inspect.getsource(routes.brief_by_token)
    assert "freeze_brief" in src and "store.tx()" in src
    ann = {t.name: t.annotations for t in _all_tools()}["risk_get_brief"]
    assert ann.read_only_hint is False and ann.destructive_hint is False


def test_HE팀_리스크_운영자_목록과_어긋나지_않는다():
    """운영자 writes · confirm(선택 칸 포함)의 도구는 쓰기 표지다 — 읽기 표지면 update-all §6 이 '읽기를 쓰기로' 를 띄운다."""
    if not HE_TEAM.exists():
        pytest.skip(f"형제 리포 없음: {HE_TEAM}")
    spec = json.loads(HE_TEAM.read_text(encoding="utf-8"))
    (p,) = [x for x in spec["personas"] if x["key"] == "he-expert-risk"]
    gated = {*p["writes"], *p["confirm"], *(t for o in p.get("optional") or [] for t in (o.get("writes") or []) + (o.get("confirm") or []))}
    ann = {t.name: t.annotations for t in _all_tools()}
    assert gated and gated <= set(ann), sorted(gated - set(ann))
    assert not [n for n in gated if ann[n].read_only_hint], "운영자 목록의 쓰기를 읽기로 표시했다"


def test_게이트웨이_읽기_목록과_닫기_목록과_어긋나지_않는다():
    if not READ_TOOLS.exists():
        pytest.skip(f"형제 리포 없음: {READ_TOOLS}")
    doc = json.loads(READ_TOOLS.read_text(encoding="utf-8"))
    mine = lambda key: [k.split(":", 1)[1] for k in doc.get(key) or [] if k.startswith(BACKEND + ":")]  # noqa: E731
    ann = {t.name: t.annotations for t in _all_tools()}
    assert all(ann[n].read_only_hint for n in mine("tools")), mine("tools")
    assert not [n for n in mine("deny") if ann[n].read_only_hint], mine("deny")


def test_설명_길이는_계약_범위_안이고_이력_번호를_싣지_않는다():
    history = re.compile(r"(20\d\d-\d\d-\d\d|\b\d{1,2}-\d{2} (?:결정|사용자)|\b[A-Z]{1,4}-D?\d{1,3}\b|실측)")    # 게이트웨이 품질 카드의 셈
    for t in _all_tools():
        d = t.description.strip()
        assert DESC_MIN <= len(d) <= DESC_MAX, (t.name, len(d))
        assert not history.search(d), (t.name, history.search(d).group(0))
        assert "heaxhwax_risk_" not in d, t.name           # 설명에 게이트웨이 접두 이름을 박지 않는다(C9)


def test_모든_인자에_설명이_있다_스위치_뒤_도구까지():
    for t in _all_tools():
        for arg, prop in (t.input_schema.get("properties") or {}).items():
            assert str(prop.get("description") or "").strip(), f"{t.name}.{arg}"


def _schema(tool: str, arg: str) -> dict:
    return {t.name: t for t in _all_tools()}[tool].input_schema["properties"][arg]


# (도구, 인자, 코드가 받는 값) — 허용값은 검사하는 코드의 상수에서 읽는다. 선택 인자는 null 도 싣는다.
ENUMS = [
    ("risk_taxonomy", "part", routes.TAXONOMY_PARTS),
    ("risk_get_snapshot", "part", routes.SNAPSHOT_PARTS),
    ("risk_get_diff", "part", routes.DIFF_PARTS),
    ("risk_create_project", "classification", routes.CLASSIFICATIONS),
    ("risk_add_source", "kind", routes.SOURCE_KINDS),
    ("risk_ack_gate", "gate", routes.GATE_KEYS),
    ("risk_add_finding", "direction", routes.HUMAN_DIRECTIONS),
    ("risk_add_finding", "severity", (*routes.HUMAN_SEVERITIES, None)),
    ("risk_add_finding", "judgement", (*routes.HUMAN_JUDGEMENTS, None)),
    ("risk_add_finding", "domain", (*routes.human_domains(), None)),
    ("risk_job_action", "action", (*routes.JOB_ACTIONS, *entry._DISPOSE_ACTIONS)),
    ("risk_ledger_put_template", "kind", srv.ledger_module.TEMPLATE_KINDS),
    ("risk_ledger_export", "fmt", srv.ledger_module.EXPORT_FORMATS),
    ("risk_set_board_transform", "source", routes.TRANSFORM_SOURCES),
]


@pytest.mark.parametrize("tool,arg,values", ENUMS, ids=[f"{t}.{a}" for t, a, _ in ENUMS])
def test_허용값은_검사하는_코드의_값과_같다(tool, arg, values):
    assert _schema(tool, arg)["enum"] == list(values)


def test_상수가_없는_허용값은_검사하는_줄과_같다():
    assert 'engine not in ("mcp", "web")' in inspect.getsource(routes.complete_panel) and srv._ENGINES == ("mcp", "web")
    assert 'body.kind not in ("snap", "diff")' in inspect.getsource(routes.create_target) and set(srv._TARGET_KINDS) == {"snap", "diff"}
    assert 'decision not in ("confirm", "reject")' in inspect.getsource(entry.decide_sameas) and srv._SAMEAS_DECISIONS == ("confirm", "reject")
    assert set(srv._MECHANISM_VALUES) >= {routes.HUMAN_UNCLASSIFIED, *srv.taxonomy.mechanism_majors()}
    assert len(srv._MECHANISM_VALUES) == len(set(srv._MECHANISM_VALUES)) <= 100       # 100 을 넘으면 enum 대신 찾는 도구를 적는다(C3)


def test_허용값은_스키마에만_있고_밖의_값은_앱의_오류_그대로다():
    """enum 은 클라이언트 안내다 — 서버는 종전대로 앱 함수가 거절하고 앱의 오류 낱말 · 허용값을 준다(SDK 의 칸 검증 글이 아니다)."""
    res = asyncio.run(srv.mcp.call_tool("risk_taxonomy", {"part": "nope"}))
    assert res.is_error is False                    # 앱의 거절은 정상 결과의 오류 dict 다(isError 아님)
    body = json.loads(res.content[0].text)
    assert body["error"] == "E100" and "nope" in body["message"]


def test_객체_인자는_칸_꼴을_싣는다():
    """자유형이던 객체 인자(contract C5) — 코드가 읽는 칸을 스키마에 싣는다. 판정표 층의 rows 만 열쇠가 원장 코드라 예를 싣는다."""
    assert set(_schema("risk_add_source", "ref")["properties"]) == {*(k for ks in entry.REF_REQUIRED.values() for k in ks), "detect_job_id",
                                                                    "report_ids"}
    assert set(_schema("risk_start_job", "scope")["properties"]) == set(srv.review_runner.SCOPE_KEYS)
    assert set(_schema("risk_job_action", "filter")["properties"]) == {k for k in srv.review_cells.SELECTOR_FILTER_KEYS if k != "job_id"}
    assert _schema("risk_set_item_location", "point")["required"] == ["x", "y", "z"]
    assert set(_schema("risk_create_project", "adh_scope")["properties"]) == {"team", "group"}
    for tool, arg in (("risk_ledger_put_template", "body"), ("risk_build_evidence_bundle", "template"),
                      ("risk_ledger_apply_decision", "decision_json"), ("risk_ledger_apply_decision", "mapping")):
        assert _schema(tool, arg)["properties"], (tool, arg)
    assert _schema("risk_ledger_put_layer", "rows")["examples"]
    for tool, arg in (("risk_submit_panel_result", "turns"), ("risk_submit_panel_result", "evidence_omitted"), ("risk_add_finding", "cites"),
                      ("risk_decide_sameas", "decisions"), ("risk_numbers_put", "numbers"), ("risk_numbers_put", "forbidden")):
        assert _schema(tool, arg)["items"]["properties"], (tool, arg)
    assert _schema("risk_decide_sameas", "decisions")["items"]["properties"]["decision"]["enum"] == ["confirm", "reject"]
