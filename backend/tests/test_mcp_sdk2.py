# MCP SDK 2.x 두 세대 — 옛 세대(initialize · 세션 없음)와 2026-07-28 세대(요청마다 _meta · 머리 셋)가 같은 /mcp 에서 같은 목록 · 표지 · 거절 꼴을 내는지 전송 줄에서 본다
"""HWAXPortal docs/mcp-modernize M1 2단계. 게이트웨이 · 포털은 옛 세대로 initialize 한 뒤 세션 머리 없이 부르고, 새 클라이언트(SDK 2.x
Client)는 initialize 없이 요청마다 _meta 를 싣는다. 판정은 파이썬 객체(2.x 는 snake_case 칸)가 아니라 전선 JSON 열쇠로 한다 — 게이트웨이가
읽는 것은 그 열쇠다(readOnlyHint 를 읽기 판정에 쓴다)."""
from __future__ import annotations

import json

import pytest

MODERN = "2026-07-28"
HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
TOOL_COUNT = 52                      # 기본 도구(스위치 뒤 둘은 RA 초안 문을 켠 박스에만 — tests/test_report_ra.py)
READ_ONLY_COUNT = 29                 # tests/test_mcp_contract.py 의 READ 와 같은 수


def _envelope(r) -> dict:
    assert r.status_code == 200, r.text[:300]
    data = [ln[6:] for ln in r.text.splitlines() if ln.startswith("data: ")]
    env = json.loads(data[-1]) if data else r.json()
    assert "error" not in env, env
    return env


def _rpc(client, method: str, params: dict | None = None, *, modern: bool = False) -> dict:
    """옛 세대(기본 — 게이트웨이 · 포털처럼 세션 머리 없이) 또는 2026-07-28 세대(요청마다 _meta · 머리 셋)."""
    hdr, params = dict(HDR), dict(params or {})
    if modern:
        hdr |= {"MCP-Protocol-Version": MODERN, "Mcp-Method": method, **({"Mcp-Name": params["name"]} if "name" in params else {})}
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    r = client.post("/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert "mcp-session-id" not in r.headers          # 어느 세대든 세션을 쥐지 않는다
    return _envelope(r)["result"]


def _tools(client, *, modern: bool = False) -> dict:
    return {t["name"]: t for t in _rpc(client, "tools/list", modern=modern)["tools"]}


def _call(client, name: str, args: dict, *, modern: bool = False) -> dict:
    return _rpc(client, "tools/call", {"name": name, "arguments": args}, modern=modern)


@pytest.mark.parametrize("version", ["2024-11-05", "2025-06-18"])
def test_옛_세대는_initialize_뒤_세션_머리_없이_목록을_받는다(client, version):
    """포털 mcp_call 은 2024-11-05, 게이트웨이(1.x 클라이언트)는 그 뒤 판으로 initialize 한다. 서버는 세션 번호를 내지 않고 세션 머리 없는
    tools/list 도 받는다(stateless)."""
    r = client.post("/mcp", headers=HDR, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "portal-like", "version": "1"}}})
    assert "mcp-session-id" not in r.headers
    init = _envelope(r)["result"]
    assert init["protocolVersion"] == version and init["serverInfo"]["name"] == "hwax-risk"
    assert init["instructions"].startswith("HWAX Risk Review")
    assert len(_tools(client)) == TOOL_COUNT


def test_새_세대도_같은_자리에서_같은_목록_설명_스키마_표지를_낸다(client):
    old, new = _tools(client), _tools(client, modern=True)
    assert set(new) == set(old) and len(new) == TOOL_COUNT
    for name in old:
        for key in ("description", "inputSchema", "annotations"):
            assert new[name].get(key) == old[name].get(key), (name, key)
        assert "outputSchema" not in new[name] and "outputSchema" not in old[name], name     # 이 앱은 구조화 출력이 없다(본문 JSON 글)


@pytest.mark.parametrize("modern", [False, True])
def test_전선_표지는_camelCase_넷이고_도구마다_빠짐이_없다(client, modern):
    """2.x 파이썬 칸은 read_only_hint 등이지만 전선 열쇠는 readOnlyHint 등 그대로다 — 게이트웨이가 읽는 것은 이 열쇠다."""
    tools = _tools(client, modern=modern)
    with_ann = {n: t["annotations"] for n, t in tools.items() if t.get("annotations")}
    assert len(with_ann) == TOOL_COUNT                                   # 표지 단 도구 수가 줄지 않았다
    for name, ann in with_ann.items():
        assert set(ann) == set(HINTS), (name, ann)                       # snake_case 열쇠 · 빠진 표지 없음
        assert all(isinstance(ann[h], bool) for h in HINTS), (name, ann)
    assert sum(1 for a in with_ann.values() if a["readOnlyHint"]) == READ_ONLY_COUNT


@pytest.mark.parametrize("modern", [False, True])
def test_앱의_거절은_정상_결과이고_본문이_JSON_으로_시작한다(client, modern):
    """앱 거절(볼 수 없는 id · 어휘 밖 값)은 isError 가 아닌 결과의 오류 dict 다 — 2.x 의 'Error executing tool <이름>: ' 머리가 붙지 않는다."""
    for name, args, code in (("risk_get_units", {"target_key": "diff:nope", "part": "manifest"}, "not_visible"),
                             ("risk_taxonomy", {"part": "nope"}, "E100")):
        res = _call(client, name, args, modern=modern)
        assert res.get("isError") is False, res
        text = res["content"][0]["text"]
        assert text.startswith("{"), text[:200]
        assert json.loads(text)["error"] == code
        if modern:
            assert res.get("resultType") == "complete"


@pytest.mark.parametrize("modern", [False, True])
def test_인자_검증_실패는_SDK_의_isError_이고_칸_이름을_말한다(client, modern):
    """스키마 밖 값(동의는 JSON true 만)은 도구에 닿기 전에 SDK 가 막는다 — 앱 거절과 달리 isError 이고 글은 SDK 머리로 시작한다."""
    res = _call(client, "risk_start_job", {"target_key": "diff:d1", "consent_external": "true"}, modern=modern)
    assert res.get("isError") is True, res
    text = res["content"][0]["text"]
    assert text.startswith("Error executing tool risk_start_job: ") and "consent_external" in text
