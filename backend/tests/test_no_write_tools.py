# 서비스 자격 2키 분리 정적 검사 — 읽기 경로가 쓰기 PAT 를 잡지 않는지 소스에서 확인한다(plan §8.2.7·§5.1 원칙 10)
from __future__ import annotations

import ast
from pathlib import Path

from app import config, ra_client

BACKEND_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BACKEND_DIR / "app"

READ_KEY = "HWAXRISK_PORTAL_PAT"
WRITE_KEY = "HWAXRISK_PORTAL_PAT_RW"

# 쓰기 키가 나와도 되는 모듈 — 선언(config)과 RA 인스턴스·보고서 쓰기 채널 하나뿐이다.
WRITE_KEY_ALLOWED = {"config.py", "ra_client.py"}
# 좌석 자유조회·소스 캡처·엔진 호출이 자격을 잡는 읽기 경로(여기에 쓰기 키가 나오면 경계가 무너진다).
READ_PATH_MODULES = ("runner.py", "engine_client.py", "roster.py", "adapters/registry.py")


def _sources() -> dict[str, str]:
    return {str(p.relative_to(APP_DIR)): p.read_text(encoding="utf-8")
            for p in APP_DIR.rglob("*.py")}


def test_write_pat_key_is_declared_and_loadable(tmp_path):
    """선언된 키(필수 SECRET_KEYS · 선택 OPTIONAL_SECRET_KEYS)가 아니면 secrets.env 에 넣어도 로드되지 않아 RA 쓰기가 영구 실패한다.
    두 키는 선택 키다(없으면 그 길만 닫힌다 — 리스크 앱 사람 자격 R5)."""
    assert WRITE_KEY in config.OPTIONAL_SECRET_KEYS and READ_KEY in config.OPTIONAL_SECRET_KEYS
    assert ra_client.WRITE_SECRET_KEY == WRITE_KEY
    path = tmp_path / "secrets.env"
    path.write_text(f"{READ_KEY}=fake-read\n{WRITE_KEY}=fake-rw\n", encoding="utf-8")
    path.chmod(0o600)
    assert config.load_secrets(tmp_path) == {READ_KEY: "fake-read", WRITE_KEY: "fake-rw"}


def test_read_paths_never_reach_for_the_write_pat():
    sources = _sources()
    for name in READ_PATH_MODULES:
        assert name in sources, name
        assert WRITE_KEY not in sources[name], f"{name} 이 쓰기 PAT 를 잡는다 — 읽기 경로는 {READ_KEY} 만 쓴다"


def test_only_the_ra_channel_reads_the_write_pat():
    for name, text in _sources().items():
        if WRITE_KEY in text:
            assert name in WRITE_KEY_ALLOWED, f"{name} 이 쓰기 PAT 를 잡는다(허용: {sorted(WRITE_KEY_ALLOWED)})"


def test_ra_client_from_settings_uses_the_write_key_only():
    """읽기 키만 있는 secrets.env 로는 RA 쓰기 클라이언트가 열리지 않는다(조용한 폴백 규약 그대로)."""
    read_only = ra_client.ra_client_from_settings(config.settings, {READ_KEY: "fake-read-pat-for-test"})
    assert read_only.available is False
    with_write = ra_client.ra_client_from_settings(config.settings, {WRITE_KEY: "fake-rw-pat-for-test"})
    assert with_write.available is True


def test_ra_write_tools_live_on_the_write_channel():
    """쓰기 4종(§8.2.7)은 RaClient 에만 있고 러너·로스터에는 그 이름이 없다."""
    write_tools = ("create_object", "update_object", "add_object_alias", "link_objects")
    tree = ast.parse((APP_DIR / "ra_client.py").read_text(encoding="utf-8"))
    methods = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert set(write_tools) <= methods
    for name in READ_PATH_MODULES:
        text = (APP_DIR / name).read_text(encoding="utf-8")
        for tool in write_tools:
            assert tool not in text, f"{name} 이 RA 쓰기 도구 {tool} 을 부른다"


def test_the_one_sender_is_the_only_module_that_names_the_ra_write_tools():
    """RA 쓰기는 보내는 쪽(ra_client.RaSender, RK-01) 하나뿐이다 — 앱의 다른 모듈은 쓰기 4종의 이름을 적지도 않는다(배선 main.py 포함)."""
    write_tools = ("create_object", "update_object", "add_object_alias", "link_objects")
    named = sorted(name for name, text in _sources().items() if any(tool in text for tool in write_tools))
    assert named == ["ra_client.py"], named


def test_the_box_write_pat_never_writes_an_ra_report():
    """보고서는 사람 이름이다(사용자 결정 10-31 D-1 — 종합 보고서는 포털 챗 PAT 길, FU-D17). 박스 쓰기 PAT 는 지식 그래프 op 만 쓴다 —
    RA 보고서 쓰기 도구의 이름은 앱 어디에도 없고, 박스 PAT 클라이언트는 보고서 도구를 계약 밖으로 거절한다. 종전에는 그 클라이언트의 계약에
    보고서 초안 갱신이 남아 있어 종합 보고서를 서비스 계정 이름으로 저장하는 코드가 모든 가드를 지났다. 종합 보고서를 RA 초안으로 내보내는
    문(사용자 결정 2026-11-22)도 이 앱이 RA 에 쓰지 않는다 — 쓰는 것은 포털이고 앱은 재료를 내주고 결과를 적을 뿐이다. 게시 · 태그 달기 · 양식으로
    바로 올리기의 이름도 없다."""
    report_writes = ("create_report_draft", "update_report_draft", "publish_report", "add_report_tags", "create_report_from_format",
                     "preview_publish")
    named = sorted(name for name, text in _sources().items() if any(tool in text for tool in report_writes))
    assert named == [], f"{named} 가 RA 보고서 쓰기 도구를 적는다 — 보고서는 사람 이름(포털 길)이다"
    box_client = ra_client.ra_client_from_settings(config.settings, {WRITE_KEY: "fake-rw-pat-for-test"})
    for tool in ("create_report_draft", "update_report_draft", "get_report"):
        assert box_client.call_tool(tool, {"report_id": 1}) == {"ok": False, "error": "tool_not_contracted", "detail": tool}


def _functions(tree: ast.AST) -> dict[str, ast.AST]:
    return {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}


def _names_in(node: ast.AST) -> set[str]:
    return ({n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            | {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)})


# 자격을 집거나 바깥으로 부르는 이름 — 종합 보고서 RA 초안의 두 창구(재료 내주기 · 결과 적기)는 어느 것도 쓰지 않는다.
_CREDENTIAL_OR_CALL = {"_person_pat", "credential_pat", "decrypt_pat", "get_credential", "load_secrets", "ra_client", "RaClient",
                       "McpHttpClient", "clients_from_settings", "ra_client_from_settings", "http_client", "httpx", "WRITE_SECRET_KEY"}


def test_the_ra_draft_windows_hold_no_credential_and_call_nothing_out():
    """종합 보고서를 RA 초안으로 내보내는 문의 앱 쪽(사용자 결정 2026-11-22 — RA 에 쓰는 것은 포털 · 앱에 쓰기 토큰을 두지 않는다)은 자격을
    집지도 바깥으로 부르지도 않는다 — 본체 모듈 report_ra 와 routes 의 두 창구 · 그 문에 사람 PAT · 박스 비밀 · HTTP 클라이언트 · RA 클라이언트의
    이름이 없다. 11-21 에 지었던 앱이 직접 보내는 길(RaReportClient · _ra_report_channel)이 돌아오면 여기서 걸린다."""
    assert not _names_in(ast.parse((APP_DIR / "report_ra.py").read_text(encoding="utf-8"))) & (_CREDENTIAL_OR_CALL | {"identity", "config"})
    routes_fns = _functions(ast.parse((APP_DIR / "routes.py").read_text(encoding="utf-8")))
    for name in ("_ra_draft_gate", "report_ra_material", "report_ra_record"):
        assert not _names_in(routes_fns[name]) & _CREDENTIAL_OR_CALL, name
    everything = "\n".join(_sources().values())
    assert "RaReportClient" not in everything and "_ra_report_channel" not in everything


def test_the_switched_mcp_tools_pass_the_delegate_door():
    """스위치 뒤의 MCP 도구(기본 꺼짐 — @mcp.tool 로 달지 않아 아래 목록 시험에 잡히지 않는다)도 원장을 쓰는 도구라 위임 문을 지난다 — 본문이
    부르는 entry 함수가 require_delegate 를 부른다. 이름은 risk_ 머리다(엔진이 리스크 심사 좌석에게 이름으로 닫는다 — D-18)."""
    import app.mcp_server as srv

    entry_tree = ast.parse((APP_DIR / "entry.py").read_text(encoding="utf-8"))
    gated_entry = {f.name for f in ast.walk(entry_tree)
                   if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and _calls_require_delegate(f)}
    server = _functions(ast.parse((APP_DIR / "mcp_server.py").read_text(encoding="utf-8")))
    assert [name for name, _fn, _enabled in srv.SWITCHED_TOOLS] == ["risk_report_ra_material", "risk_report_ra_record"]
    for name, fn, _enabled in srv.SWITCHED_TOOLS:
        assert fn.__name__ == name and name.startswith("risk_")
        used = {n.attr for n in ast.walk(server[name]) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                and n.value.id == "entry"}
        assert used and used <= gated_entry, (name, used)
        assert not any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool"
                       for d in server[name].decorator_list), f"{name} 은 스위치로만 등록한다"


def test_the_sender_holds_only_the_box_write_pat():
    """배경 잡의 자격은 박스 쓰기 PAT 하나다(사용자 결정 10-31 D-1 (가)) — ra_client 는 읽기 PAT 키 · 사람의 등록 PAT(_user_credentials ·
    복호)를 잡지 않는다. 시험 test_ra_sender 가 게이트웨이 대역으로 실제 나간 Authorization 이 쓰기 PAT 뿐인지 본다."""
    tree = ast.parse((APP_DIR / "ra_client.py").read_text(encoding="utf-8"))
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert READ_KEY not in strings
    assert not [s for s in strings if "_user_credentials" in s or "portal_pat_enc" in s]
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not names & {"identity", "credential_pat", "decrypt_pat", "unverified_claims", "upsert_credential"}
    imported = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    assert "identity" not in imported


# ---------------------------------------------------------------- MCP 쓰기 도구 목록(재설계 M2 S12 — 바뀌지 않는다)
# 게이트웨이 위임 신원(entry.require_delegate)으로만 쓰는 도구. S12 의 검토 잡은 새 도구가 아니라 risk_start_job(mode='reviews')
# 이고(M2.md 4.7), 새로 든 risk_get_cells·risk_get_expert_report 는 읽기다. risk_get_brief 는 읽기지만 결과를 낼 신원에게만 열어
# 같은 문을 지난다(RV-1).
# ECAD 1단계(포털 docs/design-risk-review/ecad-1031 ER-01)가 둘을 더했다 — 보드 붙이기(쓰기)와, 그 사람의 PAT 로 게이트웨이를 부르는
# 보드 찾기(읽기지만 같은 문). 과제 인사이트 그래프 M2b 가 과제 주제 달기(쓰기 — 그 사람의 PAT 로 풀이를 부른다)를 더했다.
# F2 단면 자리 찾기가 넷을 더했다 — 변환 적기 · 항목 위치(쓰기)와, 그 사람의 PAT 로 ODB 허브 · StepForge 를 읽는 위치 찾기 · 변환 제안(읽기지만
# 같은 문).
MCP_WRITE_TOOLS = frozenset({
    "risk_submit_panel_result", "risk_add_finding", "risk_create_project", "risk_add_source", "risk_capture_snapshot",
    "risk_ack_gate", "risk_decide_sameas", "risk_create_diff", "risk_open_target", "risk_start_job", "risk_job_action",
    "risk_repersist_panel", "risk_set_ecad_board", "risk_set_project_subject", "risk_set_board_transform",
    "risk_set_item_location"})
DELEGATE_GATED_READS = frozenset({"risk_get_brief", "risk_find_ecad_boards", "risk_locate_for_section",
                                  "risk_propose_board_transform"})
REVIEW_READERS = ("risk_get_units", "risk_get_cells", "risk_get_expert_report")


def _calls_require_delegate(fn: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and ((isinstance(n.func, ast.Name) and n.func.id == "require_delegate")
                                            or (isinstance(n.func, ast.Attribute) and n.func.attr == "require_delegate"))
               for n in ast.walk(fn))


def _delegate_gated_tools() -> set[str]:
    """MCP 도구 가운데 위임 문을 지나는 것 — 본문이 require_delegate 를 부르거나, 그 문을 지나는 entry 함수를 부른다."""
    entry_tree = ast.parse((APP_DIR / "entry.py").read_text(encoding="utf-8"))
    gated_entry = {f.name for f in ast.walk(entry_tree)
                   if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and _calls_require_delegate(f)}
    out: set[str] = set()
    for fn in ast.parse((APP_DIR / "mcp_server.py").read_text(encoding="utf-8")).body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool"
                   for d in fn.decorator_list):
            continue
        used = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                and n.value.id == "entry"}
        if _calls_require_delegate(fn) or used & gated_entry:
            out.add(fn.name)
    return out


def test_the_mcp_write_tools_are_the_same_and_the_review_readers_do_not_pass_the_write_door():
    gated = _delegate_gated_tools()
    assert gated == MCP_WRITE_TOOLS | DELEGATE_GATED_READS
    assert not gated & set(REVIEW_READERS)
