# 리프 500 · 계면 2,000 합성 소스의 캡처 시간(plan §9.2 통과 기준 '500파트 누락 0 · ≤10 s') — 가짜 StepForge 위에서 동결 한 번이 10초 안
"""포털 docs/design-risk-review checklist 117 의 dev 몫(HWAXRisk checklist '성능 실측 캡처').

소스는 가짜다 — StepForge REST · 게이트웨이 MCP 의 응답 꼴(tests/test_adapters.py 의 정찰 실측 꼴)을 리프 500 · 계면 2,000 으로 지어
`httpx.MockTransport` 로 준다. 그 위에서 도는 것은 전부 실제 생산자다 — 어댑터(mcad) · IR 조립 · 게이트 · 저장(`routes.create_snapshot` 한 번).
그래서 이 시험이 재는 것은 앱 쪽 몫(읽은 응답을 IR 로 얼리는 시간)이고, 소스 앱이 답하는 시간은 들어 있지 않다 — 실제 StepForge 로 재는 것은
cae00 실측 몫으로 남는다. 잰 값은 context-notes 에 적는다.
"""
from __future__ import annotations

import json
import time

import httpx
import pytest

from app import identity, routes
from app.adapters import mcad
from app.adapters import registry as adapters_registry
from app.adapters.base import RestGetClient
from app.ra_client import McpHttpClient

OWNER = "scale@example.com"
N_PARTS, N_IFACES, N_ASSEMBLIES = 500, 2_000, 10
CAPTURE_BUDGET_S = 10.0
SF_PROJECT = "5ca1e500000000000000001"
APP_KEY = "heax-step_forge"
BASE = f"/apps/step_forge/api/projects/{SF_PROJECT}"
TOL = {"tied_gap": 0.05, "clearance_gap": 1.0, "tied_area": 1.0, "tied_width": 0.05}


def synthetic_source(n_parts: int = N_PARTS, n_ifaces: int = N_IFACES) -> tuple[dict, dict]:
    """(REST 경로 → 본문, MCP 도구 → 답) — 리프마다 제 shape_def · world_transform, 계면은 네 종류를 고르게. 결정적이다."""
    root = "/scale-500/a.step"
    nodes = [{"id": "n0", "parent_id": None, "kind": "file", "name": "a.step", "path": root, "depth": 1, "seq": 0,
              "shape_def_id": None, "transform": None, "world_transform": None, "auto_named": False, "color": None}]
    for a in range(N_ASSEMBLIES):
        nodes.append({"id": f"a{a}", "parent_id": "n0", "kind": "assembly", "name": f"ASM_{a:02d}", "path": f"{root}/ASM_{a:02d}",
                      "depth": 2, "seq": len(nodes), "shape_def_id": None, "transform": None, "world_transform": None,
                      "auto_named": False, "color": None})
    shape_defs: dict[str, dict] = {}
    parts: list[dict] = []
    for i in range(n_parts):
        a, name = i % N_ASSEMBLIES, f"PART_{i:04d}"
        path = f"{root}/ASM_{a:02d}/{name}"
        dx, dy, dz = 10.0 + (i % 7), 5.0 + (i % 5), 0.5 + (i % 9) * 0.1
        shape_defs[f"s{i}"] = {
            "kind": "solid", "bbox": [0, 0, 0, dx, dy, dz], "volume": dx * dy * dz, "area": 2 * (dx * dy + dy * dz + dx * dz),
            "centroid": [dx / 2, dy / 2, dz / 2], "material": "AL6061" if i % 3 else "PC", "density": None, "density_unit": None,
            "instance_count": 1, "has_geometry": 1, "solid_count": 1, "construction_only": False,
            "xcaf_entry": f"0:1:1:{i + 1}", "step_file": "a.step"}
        nodes.append({"id": f"p{i}", "parent_id": f"a{a}", "kind": "instance", "name": name, "path": path, "depth": 3,
                      "seq": len(nodes), "shape_def_id": f"s{i}", "transform": None,
                      "world_transform": [[1, 0, 0, float(i % 25) * 12.0], [0, 1, 0, float(i // 25) * 8.0], [0, 0, 1, float(a)],
                                          [0, 0, 0, 1]],
                      "auto_named": False, "color": None})
        parts.append({"id": f"p{i}", "shape_def_id": f"s{i}", "name": name, "path": path, "kind": "solid",
                      "bbox": [0, 0, 0, dx, dy, dz], "volume": dx * dy * dz})
    tree = {"project": "scale-500", "unit_system": "mm",
            "files": [{"relpath": "a.step", "sha256": "5" * 64, "size_bytes": 1 << 20, "schema_ap": "AUTOMOTIVE_DESIGN",
                       "header_unit": "millimetre"}],
            "nodes": nodes, "shape_defs": shape_defs,
            "summary": {"files": 1, "shape_defs": n_parts, "nodes": len(nodes), "assemblies": N_ASSEMBLIES,
                        "instances": n_parts, "leaf_instances": n_parts, "max_depth": 3, "auto_named_nodes": 0,
                        "auto_named_defs": 0, "defs_without_geometry": 0, "warnings": 0},
            "warnings": []}
    ifaces: list[dict] = []
    counts = {kind: 0 for kind in mcad.IFACE_KINDS}
    step = 1
    while len(ifaces) < n_ifaces:                  # 걸음(step)마다 다른 짝 — 같은 짝이 두 번 나오지 않는다(걸음 < 리프 수)
        for i in range(n_parts):
            if len(ifaces) >= n_ifaces:
                break
            j, kind = (i + step) % n_parts, mcad.IFACE_KINDS[len(ifaces) % len(mcad.IFACE_KINDS)]
            counts[kind] += 1
            ifaces.append({"id": len(ifaces) + 1, "node_a": f"p{i}", "node_b": f"p{j}", "name_a": f"PART_{i:04d}",
                           "name_b": f"PART_{j:04d}", "kind": kind, "min_gap": 0.3 if kind == "clearance" else 0.0,
                           "contact_area_est": 12.5, "band_width": 0.05,
                           "penetration_depth": 0.02 if kind == "interference" else None,
                           "penetration_volume": 0.4 if kind == "interference" else None, "cross_file": 0,
                           "status": "confirmed", "note": ""})
        step += 1
    rest = {BASE: {"id": SF_PROJECT, "name": "scale-500", "tol_config": TOL},
            f"{BASE}/tree": tree,
            f"{BASE}/artifacts/graph/": {"nodes": [], "edges": [], "orphans": [], "counts": counts, "scope": None},
            f"{BASE}/parts": {"parts": parts},
            f"{BASE}/interfaces": {"counts": counts, "interfaces": ifaces}}
    tools = {"job_status": {"status": "done", "finished_at": 1756590000, "params": {**TOL, "scope": None}},
             "interface_graph": {"counts": counts, "orphans": [], "edges": []},
             "part_mesh_map": {"counts": {}, "parts": [], "total": 0, "truncated": False, "omitted": 0}}
    return rest, tools


def _channels(rest: dict, tools: dict) -> dict:
    """`clients_from_settings` 의 반환 꼴 — 전송은 MockTransport 뿐이다(소켓으로 나가는 호출 0)."""
    def mcp_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        if payload["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}, headers={"mcp-session-id": "scale"})
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        name = payload["params"]["name"]
        if name not in tools:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {
                "isError": True, "content": [{"type": "text", "text": f"unknown tool: {name}"}]}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": tools[name]}})

    def rest_handler(request: httpx.Request) -> httpx.Response:
        body = rest.get(request.url.path)
        return httpx.Response(404, json={"detail": "not found"}) if body is None else httpx.Response(200, json=body)

    return {"mcp": McpHttpClient("https://gw.test/mcp", headers={"Authorization": "Bearer portal-pat"},
                                 client=httpx.Client(transport=httpx.MockTransport(mcp_handler))),
            "rest": RestGetClient("https://heax.test", "service-pat",
                                  client=httpx.Client(transport=httpx.MockTransport(rest_handler))),
            "portal_pat": "portal-pat", "service_pat": "service-pat"}


@pytest.fixture
def wired(risk_store, monkeypatch):
    """라우트가 이 시험의 빈 DB 를 보고, 소스 등록이 묻는 어댑터 발견은 도구가 다 보이는 답을 미리 받아 둔다(외부 호출 0)."""
    def blocked(*_args, **_kwargs):
        raise AssertionError("캡처 규모 시험은 외부 호출을 하지 않는다.")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(routes, "get_store", lambda: risk_store)
    found = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"map": {name: APP_KEY for name in mcad.REQUIRED_TOOLS}})))
    try:
        adapters_registry.discover_adapters(client=found, force=True)
    finally:
        found.close()
    return risk_store


def test_a_500_part_2000_interface_source_freezes_within_ten_seconds_and_drops_nothing(wired, monkeypatch):
    store = wired
    ident = identity.Identity(email=OWNER, display_name="규모", role="user", organization="qa", anonymous=False,
                              source="bearer")
    rest, tools = synthetic_source()
    assert len(rest[f"{BASE}/parts"]["parts"]) == N_PARTS and len(rest[f"{BASE}/interfaces"]["interfaces"]) == N_IFACES
    monkeypatch.setattr(adapters_registry, "clients_from_settings", lambda *a, **k: _channels(rest, tools))
    project_id = routes.create_project(
        routes.ProjectBody(code="SCALE500", name="캡처 규모", stage="DV1", classification="internal"), ident=ident)["id"]
    routes.add_source(project_id, routes.SourceBody(kind="mcad", app_key=APP_KEY,
                                                    ref={"stepforge_project_id": SF_PROJECT, "detect_job_id": "01JDET"}),
                      ident=ident)

    started = time.perf_counter()
    out = routes.create_snapshot(project_id, routes.SnapshotBody(label="DV1"), ident=ident)
    seconds = time.perf_counter() - started

    # 빨리 끝난 실패 · 부분 캡처는 통과가 아니다 — 끝까지 얼렸고 잘린 것이 없는지 먼저 본다.
    assert out["job_state"] == "done" and out["partial"] is False and out["reused"] is False, out
    assert not {"parts_truncated", "interfaces_truncated", "tree_truncated", "mcp_degraded"} & set(out["degraded"]), out
    sid = out["snapshot_id"]
    names = {row["name"] for row in store.query("SELECT name FROM rr_ir_nodes WHERE snapshot_id = ? AND kind = 'part'", (sid,))}
    assert names == {f"PART_{i:04d}" for i in range(N_PARTS)}                      # 누락 0 — 리프 500 이 전부 노드다
    by_family = {row["kind_family"]: row["n"] for row in store.query(
        "SELECT kind_family, COUNT(*) AS n FROM rr_ir_edges WHERE snapshot_id = ? GROUP BY kind_family", (sid,))}
    assert by_family.get("iface") == N_IFACES, by_family                             # 계면 2,000 이 전부 엣지다
    assert seconds < CAPTURE_BUDGET_S, {"seconds": seconds, "budget_s": CAPTURE_BUDGET_S}
