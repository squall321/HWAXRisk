# 기동 3점(plan §8.2.10) — /api/health 정확한 3키 · POST /mcp initialize 200(세션 번호 없음 — stateless) · GET / text/html — 와 /api/meta 계열·옛 경로 404
from __future__ import annotations

import importlib
from pathlib import Path

import httpx

from app import config
from app.adapters import registry as adapters_registry
from app.config import settings
from app.mcp_server import mcp

from app.risk_store import MIGRATIONS as _MIGRATIONS

LATEST_SCHEMA = _MIGRATIONS[-1][0]


def test_health_exact_three_keys(client, monkeypatch):
    """정상 상태의 health 는 3키 고정이다(plan §5.2.5 (6))."""
    from app import main

    monkeypatch.setattr(main, "health_warnings", lambda: [])
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "app_version": settings.app_version, "schema_version": LATEST_SCHEMA}


def test_health_reports_backup_unencrypted_without_an_age_key(client, monkeypatch):
    """age 공개키가 없으면 백업 사본이 평문으로 나간다 — health warnings 로 드러낸다(plan §5.2.5 (3a) ③)."""
    from app import main

    monkeypatch.setattr(config, "backup_key", lambda *a, **k: "")
    assert main.health_warnings() == ["backup_unencrypted"]
    assert client.get("/api/health").json()["warnings"] == ["backup_unencrypted"]

    monkeypatch.setattr(config, "backup_key", lambda *a, **k: "age1examplerecipient")
    assert main.health_warnings() == []
    assert "warnings" not in client.get("/api/health").json()


def test_health_answers_while_another_thread_holds_the_store(client):
    """헬스는 저장소 락을 잡지 않는다 — 반출·병합이 락을 몇 초 쥐어도 허브의 2초 탐침이 실패하지 않는다(WP5a R1·P-11)."""
    import threading
    import time

    from app.risk_store import get_store

    store = get_store()
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        with store.tx():
            holding.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holding.wait(5)
    try:
        t0 = time.monotonic()
        r = client.get("/api/health")
        elapsed = time.monotonic() - t0
    finally:
        release.set()
        holder.join(5)
    assert r.status_code == 200 and r.json()["schema_version"] == LATEST_SCHEMA
    assert elapsed < 0.2, f"헬스가 저장소 락을 {elapsed:.2f}초 기다렸다"


def test_health_keeps_the_last_vocab_warning_while_the_store_is_busy(client, monkeypatch):
    """락을 못 잡은 순간의 경고는 직전 값이다 — '못 읽었다' 를 '경고 없음' 으로 바꾸지 않는다."""
    import threading

    from app import main, routes
    from app.risk_store import get_store

    monkeypatch.setattr(config, "backup_key", lambda *a, **k: "age1examplerecipient")
    monkeypatch.setattr(routes, "vocab_recompute_pending", lambda store: True)
    assert main.health_warnings() == ["vocab_recompute_pending"]

    store = get_store()
    holding, release = threading.Event(), threading.Event()

    def hold() -> None:
        with store.tx():
            holding.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert holding.wait(5)
    try:
        monkeypatch.setattr(routes, "vocab_recompute_pending", lambda store: False)
        assert main.health_warnings() == ["vocab_recompute_pending"]
    finally:
        release.set()
        holder.join(5)
    assert main.health_warnings() == []


def test_store_connections_wait_for_another_writer(risk_store):
    """같은 DB 를 다른 프로세스가 쓸 수 있다(허브가 겹쳐 띄운 둘째) — 기본 5초 대신 30초 기다린다."""
    assert risk_store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000


def test_boot_refuses_a_credential_margin_at_or_above_the_registration_floor():
    """패널 자격 여유가 PAT 등록 하한 이상이면 기동을 막는다 — 등록이 받아 준 PAT 를 패널이 거절하게 된다.

    문구가 값과 손잡이 둘, 고치는 길을 말한다.
    """
    import dataclasses

    import pytest

    from app import main, routes

    main.check_credential_chain(config.settings)                              # 기본값은 통과한다(47400 < 86400)
    assert config.credential_margin_s(config.settings) < routes.PAT_MIN_REMAINING_S == 86400
    day_long = dataclasses.replace(config.settings, risk_panel_timeout_s=86400)
    with pytest.raises(RuntimeError) as exc:
        main.check_credential_chain(day_long)
    assert "패널 자격 여유 90600초가 PAT 등록 하한 86400초 이상" in str(exc.value)
    assert "HWAXRISK_PANEL_TIMEOUT_S 86400" in str(exc.value) and "HWAXRISK_CREDENTIAL_MARGIN_S" in str(exc.value)
    # 어디에 적는지도 말한다 — SIF 가 cleanenv 라, 문구를 보고 셸에서 export 하거나 .env 에 적으면 아무 일도 없다.
    assert "매니페스트(.portal/manifest.yaml) launch.env" in str(exc.value) and "cleanenv" in str(exc.value)
    # 엔진 자리 대기 예산도 여유에 든다 — 그것만 올려도 막히고, 문구가 그 손잡이를 값과 함께 말한다.
    with pytest.raises(RuntimeError) as exc:
        main.check_credential_chain(dataclasses.replace(config.settings, risk_engine_busy_max_wait_s=43200))
    assert "패널 자격 여유 87000초" in str(exc.value) and "HWAXRISK_ENGINE_BUSY_MAX_WAIT_S 43200" in str(exc.value)
    assert "HWAXRISK_PANEL_TIMEOUT_S 43200" in str(exc.value)
    # 여유를 하한 아래로 따로 정하면 긴 벽시계로도 뜬다. 하한과 같은 값은 안 된다(등록 직후의 PAT 가 거절된다).
    main.check_credential_chain(dataclasses.replace(day_long, risk_credential_margin_s=86399))
    with pytest.raises(RuntimeError):
        main.check_credential_chain(dataclasses.replace(day_long, risk_credential_margin_s=86400))


def test_boot_says_so_when_the_stream_silence_limit_is_off(caplog):
    """줄 사이 침묵 한도를 0 으로 끈 박스는 기동 때 그 결과를 듣는다 — 값은 막지 않는다(0 은 허용된 값이다).

    패널 벽시계는 프레임이 올 때만 본다. 침묵 한도가 꺼져 있으면, 닫히지 않은 채 조용해진 연결에서는 프레임도 읽기
    타임아웃도 오지 않아 벽시계가 켜져 있어도 그 패널이 러너 자리와 타깃 순서를 재기동 때까지 붙든다(실소켓
    재현 — 벽시계 3초를 다섯 배 넘겨도 그대로였다). 엔진은 제 한도를 끄면 기동 로그에 적는데 이 앱에는 그 말이 없었다.
    """
    import dataclasses
    import logging

    from app import main

    def boot(**limits) -> list[logging.LogRecord]:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="hwax_risk.main"):
            main.warn_stream_limits_off(dataclasses.replace(config.settings, **limits))
        return [r for r in caplog.records if r.name == "hwax_risk.main"]

    # 기본값과, 벽시계만 끈 박스는 조용하다 — 죽은 스트림은 침묵 한도가 잡는다.
    assert boot() == [] and boot(risk_panel_timeout_s=0) == []
    # 침묵 한도만 껐다 — 경고 한 줄이 손잡이·벽시계 값·결과·기본값·적는 자리를 말한다.
    (record,) = boot(risk_engine_read_timeout_s=0)
    text = record.getMessage()
    assert record.levelno == logging.WARNING
    assert "HWAXRISK_ENGINE_READ_TIMEOUT_S=0" in text and "HWAXRISK_PANEL_TIMEOUT_S 43200" in text
    assert "재기동" in text and "54000" in text and "launch.env" in text
    # 둘 다 껐다 — 패널을 끊는 것이 하나도 없다.
    (record,) = boot(risk_engine_read_timeout_s=0, risk_panel_timeout_s=0)
    assert record.levelno == logging.ERROR
    assert "HWAXRISK_ENGINE_READ_TIMEOUT_S=0" in record.getMessage() and "HWAXRISK_PANEL_TIMEOUT_S=0" in record.getMessage()


def test_the_lifespan_runs_the_stream_limit_warning(tmp_path, monkeypatch, caplog, risk_store):
    """기동 절차(lifespan)가 실제로 그 경고를 낸다 — 함수만 있고 부르는 곳이 없으면 운영자는 끝내 못 본다.

    lifespan 은 한 프로세스에서 한 번만 돌 수 있어(MCP 세션 매니저) 그 부분과 러너만 대역으로 바꾸고 나머지는 실물로 돈다.
    """
    import asyncio
    import contextlib
    import dataclasses
    import logging
    import types

    from app import main

    class _Mcp:
        class session_manager:
            @staticmethod
            @contextlib.asynccontextmanager
            async def run():
                yield

    class _Runner:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, data_dir=tmp_path, risk_engine_read_timeout_s=0))
    # 박스 자격은 갖춘 박스다 — 필수 키가 없으면 그 경고(박스 자격 missing_required)가 따로 하나 더 뜬다.
    (tmp_path / "secrets.env").write_text("HWAXRISK_CRED_KEY=" + "k" * 43 + "=\n", encoding="utf-8")
    (tmp_path / "secrets.env").chmod(0o600)
    monkeypatch.setattr(main, "mcp", _Mcp)
    monkeypatch.setattr(main, "RiskRunner", _Runner)
    monkeypatch.setattr(main, "get_store", lambda: risk_store)
    monkeypatch.setattr(main, "close_store", lambda: None)

    async def boot() -> None:
        async with main._lifespan(types.SimpleNamespace(state=types.SimpleNamespace())):
            pass

    with caplog.at_level(logging.WARNING, logger="hwax_risk.main"):
        asyncio.run(boot())
    assert [r.levelname for r in caplog.records if r.name == "hwax_risk.main"] == ["WARNING"]


def test_the_lifespan_warns_when_the_cred_key_is_the_dev_fallback(tmp_path, monkeypatch, caplog, risk_store):
    """cred.key 폴백은 동작하므로 화면만 보면 아무 일도 없다 — 기동 로그가 WARNING 으로 '같은 값을 secrets.env 로 옮기라' 와
    그 명령을 말한다(값은 싣지 않는다). 판정은 secrets_valid 에도 그대로 간다."""
    import asyncio
    import contextlib
    import dataclasses
    import logging
    import types

    from app import main

    class _Mcp:
        class session_manager:
            @staticmethod
            @contextlib.asynccontextmanager
            async def run():
                yield

    class _Runner:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.delenv("HWAXRISK_CRED_KEY", raising=False)
    monkeypatch.delenv("HWAXRISK_CRED_KEY_PATH", raising=False)
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, data_dir=tmp_path))
    key = config.load_cred_key(tmp_path)                    # 앱이 만든 개발용 폴백
    monkeypatch.setattr(main, "mcp", _Mcp)
    monkeypatch.setattr(main, "RiskRunner", _Runner)
    monkeypatch.setattr(main, "get_store", lambda: risk_store)
    monkeypatch.setattr(main, "close_store", lambda: None)
    state = types.SimpleNamespace()

    async def boot() -> None:
        async with main._lifespan(types.SimpleNamespace(state=state)):
            pass

    with caplog.at_level(logging.INFO, logger="hwax_risk.main"):
        asyncio.run(boot())
    warned = [r for r in caplog.records if r.name == "hwax_risk.main" and r.levelno == logging.WARNING]
    assert len(warned) == 1 and "cred_key_dev_fallback" in warned[0].getMessage()
    text = warned[0].getMessage()
    assert config.CRED_KEY_MOVE_COMMAND in text and "새 키를 만들어 넣으면" in text and f"데이터 디렉터리 {tmp_path}" in text
    assert key.decode() not in caplog.text
    assert state.secrets_valid is False


def test_mcp_initialize_is_stateless_without_session_header(client):
    """SDK 2.x · stateless — initialize 는 200 이고 세션 번호를 내지 않는다(게이트웨이 · 포털은 세션 머리 없이 다시 부른다)."""
    r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                         "clientInfo": {"name": "pytest", "version": "0"}}},
        headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
    )
    assert r.status_code == 200
    assert "mcp-session-id" not in r.headers


def test_index_is_html(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")


def test_old_paths_are_gone(client):
    for path in ("/health", "/api/v1/meta", "/api/v1/health", "/api/meta"):
        assert client.get(path).status_code == 404, path


def _reload_main_with_base_dir(monkeypatch, base_dir: Path):
    """config.BASE_DIR 을 바꾼 채 app.main 을 다시 import 해 '/' 마운트 분기를 다시 결정한 FastAPI 앱을 돌려준다.

    import 시점에 `_FRONTEND_DIST.is_dir()` 로 마운트가 결정되므로 reload 가 필요하다. reload 는 공유 `mcp` 의
    session_manager 를 새로 만들므로(SDK 2.x — 저수준 서버의 칸) 세션 client 픽스처(run() 1회 제약)와 충돌하지 않게 호출자가 원상복구한다.
    """
    import app.main as main_mod

    monkeypatch.setattr(config, "BASE_DIR", base_dir)
    return importlib.reload(main_mod).app


def test_index_serves_dist_or_placeholder(monkeypatch, tmp_path):
    """단일 실행에서 두 분기를 모두 고정한다 — dist 있음 → dist/index.html, dist 없음 → app/static 플레이스홀더."""
    from fastapi.testclient import TestClient

    import app.main as main_mod

    orig_app = main_mod.app
    orig_session_manager = mcp._lowlevel_server._session_manager
    try:
        fake_root = tmp_path / "with_dist"
        fake_index = fake_root / "frontend" / "dist" / "index.html"
        fake_index.parent.mkdir(parents=True)
        fake_index.write_text("<!doctype html><title>fake dist</title>", encoding="utf-8")
        with_dist = _reload_main_with_base_dir(monkeypatch, fake_root)
        # lifespan 없이(GET / 만) 친다 — MCP session_manager.run() 을 두 번 열지 않기 위해서다.
        r = TestClient(with_dist).get("/")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        assert r.text == fake_index.read_text(encoding="utf-8")

        no_dist = _reload_main_with_base_dir(monkeypatch, tmp_path / "without_dist")
        r = TestClient(no_dist).get("/")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        assert "P0" in r.text
        # 서브패스(/apps/hwax_risk) 아래에서도 동작하도록 상대 링크(api/health)를 쓴다.
        assert "api/health" in r.text and "api/v1" not in r.text and "api/meta\"" not in r.text
        for name in ("risk_get_snapshot", "risk_submit_panel_result"):
            assert name in r.text
    finally:
        monkeypatch.undo()
        importlib.reload(main_mod)
        main_mod.app = orig_app
        mcp._lowlevel_server._session_manager = orig_session_manager


def test_meta_taxonomy(client):
    r = client.get("/api/meta/taxonomy")
    assert r.status_code == 200
    body = r.json()
    assert body["taxonomy_version"] == "1.2"                    # 1.1 change_kind 두 종(R-32) · 1.2 메커니즘 14종(재설계 M3 D-34)
    axes = body["axes"]
    assert {"mechanism", "change_kind", "trigger_condition", "severity_judgement",
            "detectability", "evidence_grade", "precedent", "direction", "status"} <= set(axes)
    assert axes["severity_judgement"] == {"경미": ["OK", "WARNING"], "중대": ["WARNING", "FAIL"], "치명": ["FAIL"]}
    # 메커니즘 → 영역 배정표도 함께 준다 — 사람이 훑고 승인하는 표이고 승인 문(review_status)이 같이 보인다(재설계 M3 S3-2).
    owners = body["mech_owners"]
    assert owners["review_status"] in ("draft", "approved") and owners["taxonomy_version"] == "1.2"
    assert [row["code"] for row in owners["rows"]] == [m["code"] for m in axes["mechanism"]]


def _tools_map_client(payload, status_code=200):
    """게이트웨이 `/tools-map` 을 흉내 낸다 — 시험은 실제 게이트웨이를 때리지 않는다."""
    def handler(request):
        assert request.url.path.endswith("/tools-map")
        return httpx.Response(status_code, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _full_map():
    """mcad·dyna 가 요구하는 도구를 다 갖춘 지도(ecad 4종은 일부러 뺀다)."""
    from app.adapters import dyna as dyna_adapter
    from app.adapters import mcad

    out = {name: "heax-step_forge" for name in mcad.REQUIRED_TOOLS}
    out.update({name: "heax-kooremapper_mcp" for name in dyna_adapter.REQUIRED_TOOLS})
    return {"map": out}


def test_meta_adapters_reports_what_the_gateway_actually_has(client):
    """plan §8.2.3 응답 모양 + 게이트웨이 실측 — 도구가 다 보이면 `ready`·`tools_ok` 다."""
    adapters_registry.reset_discovery_cache()
    http = _tools_map_client(_full_map())
    try:
        rows = {r["kind"]: r for r in adapters_registry.discover_adapters(client=http, force=True)}
    finally:
        http.close()

    assert rows["mcad"]["status"] == "ready" and rows["mcad"]["tools_ok"] is True
    assert rows["mcad"]["app_key"] == "heax-step_forge"
    assert rows["dyna"]["status"] == "ready" and rows["dyna"]["tools_ok"] is True
    # ecad 도 실측이다 — 이 지도에는 odb-hub 백엔드가 없어 unavailable 이고 빠진 도구를 말한다(종전에는 늘 contract_only).
    assert rows["ecad"]["status"] == "unavailable" and rows["ecad"]["tools_ok"] is False
    assert rows["ecad"]["app_key"] == "odb-hub" and "find_job" in rows["ecad"]["tools_missing"]
    assert set(rows["mcad"]) == {"kind", "app_key", "status", "tools_ok", "tools_missing",
                                 "gateway_error", "warnings", "choices"}


def test_meta_adapters_falls_back_when_the_gateway_cannot_be_read(client):
    """'도구가 없다' 와 '못 물어봤다' 를 섞지 않는다 — 못 읽으면 planned 로 남고 사유가 실린다."""
    adapters_registry.reset_discovery_cache()
    http = _tools_map_client({}, status_code=503)
    try:
        rows = {r["kind"]: r for r in adapters_registry.discover_adapters(client=http, force=True)}
    finally:
        http.close()
        adapters_registry.reset_discovery_cache()

    assert rows["mcad"]["status"] == "planned" and rows["mcad"]["tools_ok"] is False
    assert rows["mcad"]["gateway_error"] == "http_503"
    # 폴백에서도 app_key 는 고정 목록 값을 유지한다 — 화면이 빈칸을 보이지 않게.
    assert rows["mcad"]["app_key"] == "heax-step_forge"


def test_meta_adapters_route_shape(client):
    """라우트 자체의 봉투 — `{apps:[…]}`(클라이언트 `AdapterList` 와 같은 모양)."""
    # 캐시를 먼저 채워 라우트가 게이트웨이를 때리지 않게 한다(시험에 외부 HTTP 실호출은 없다).
    http = _tools_map_client(_full_map())
    try:
        adapters_registry.discover_adapters(client=http, force=True)
    finally:
        http.close()

    body = client.get("/api/meta/adapters").json()

    assert list(body) == ["apps"]
    assert [a["kind"] for a in body["apps"]] == ["mcad", "dyna", "ecad"]
    assert body["apps"][0]["tools_ok"] is True


def test_meta_vocab_lists_runtime_assets(client):
    r = client.get("/api/meta/vocab")
    assert r.status_code == 200
    text = str(r.json())
    for name in ("character-vocab", "seat-contract", "rules-seed", "adjacency", "character-seed-rules", "mech-owners"):
        assert name in text, f"{name} 가 /meta/vocab 응답에 없다"
    assert "1.0" in text or "version" in text.lower()


def test_meta_vocab_carries_the_promotable_axes(client):
    """자유 태그 승격 화면의 축 선택지는 서버가 준다 — 통제 어휘를 화면이 따로 갖지 않게(§7.7)."""
    axes = client.get("/api/meta/vocab").json()["promotable_axes"]

    assert axes == sorted(axes) and "char:structure" in axes and "char:constraint" in axes
    # 값 목록이 없는 축은 선택지에 없다 — 서버 가드(axis_not_promotable)와 같은 판정이다.
    assert "char:interface" not in axes


# ---------------------------------------------------------------- 카드 대조 검토의 시간 한도 사슬(재설계 M2.md 4.5)
def test_boot_refuses_an_inverted_review_chain_and_names_the_knob():
    """프레임 사이 침묵 한도가 호출 벽시계보다 길거나 검토 자격 여유(벽시계 + 600)가 PAT 등록 하한 이상이면 기동하지 않는다.

    문구가 손잡이 이름과 값, 적는 자리(knobs.env)를 말한다. 0 은 끈 것이라 견주지 않는다.
    """
    import dataclasses

    import pytest

    from app import main

    main.check_review_chain(config.settings)                                  # 기본값은 통과한다(300 ≤ 18000, 18600 < 86400)
    with pytest.raises(RuntimeError) as exc:
        main.check_review_chain(dataclasses.replace(config.settings, risk_review_read_timeout_s=20000))
    text = str(exc.value)
    assert "HWAXRISK_REVIEW_READ_TIMEOUT_S 20000" in text and "HWAXRISK_REVIEW_CALL_TIMEOUT_S 18000" in text
    assert "knobs.env" in text
    with pytest.raises(RuntimeError) as exc:
        main.check_review_chain(dataclasses.replace(config.settings, risk_review_call_timeout_s=86000))
    assert "검토 자격 여유 86600초가 PAT 등록 하한 86400초 이상" in str(exc.value)
    assert "HWAXRISK_REVIEW_CALL_TIMEOUT_S 86000" in str(exc.value)
    # 끈 한도(0)는 견주지 않는다 — 벽시계를 끄면 여유는 기본 벽시계로 셈한다.
    main.check_review_chain(dataclasses.replace(config.settings, risk_review_call_timeout_s=0,
                                                risk_review_read_timeout_s=20000))
    main.check_review_chain(dataclasses.replace(config.settings, risk_review_read_timeout_s=0))
    main.check_review_chain(dataclasses.replace(config.settings, risk_review_call_timeout_s=85799))


def test_boot_refuses_negative_review_time_limits_and_inverted_unit_sizes():
    """시간 한도는 음수가 아니고(접근자는 음수를 '끔' 으로 읽어 실제와 /api/meta/runtime 이 갈린다), 단위 목표·작은 묶음은 단위
    상한 이하다 — 뒤집히면 모든 빌드가 불변식 U3 에 걸려 cells 로 열리는 대상이 없다(RC-5). 같은 값은 통과한다."""
    import dataclasses

    import pytest

    from app import main

    def refused(**values) -> str:
        with pytest.raises(RuntimeError) as exc:
            main.check_review_chain(dataclasses.replace(config.settings, **values))
        return str(exc.value)

    assert "HWAXRISK_REVIEW_CALL_TIMEOUT_S -1: 음수" in refused(risk_review_call_timeout_s=-1)
    assert "HWAXRISK_REVIEW_READ_TIMEOUT_S -5: 음수" in refused(risk_review_read_timeout_s=-5)
    text = refused(risk_unit_max_lines=10, risk_unit_target_lines=20, risk_units_small_lines=5)
    assert "HWAXRISK_UNIT_TARGET_LINES 20 > HWAXRISK_UNIT_MAX_LINES 10" in text and "knobs.env" in text
    assert "HWAXRISK_UNITS_SMALL_LINES" not in text
    assert "HWAXRISK_UNITS_SMALL_LINES 30 > HWAXRISK_UNIT_MAX_LINES 25" in refused(risk_unit_max_lines=25,
                                                                                    risk_units_small_lines=30)
    main.check_review_chain(dataclasses.replace(config.settings, risk_unit_max_lines=20, risk_unit_target_lines=20,
                                                risk_units_small_lines=20))


def test_the_lifespan_refuses_to_start_on_an_inverted_review_chain(tmp_path, monkeypatch, risk_store):
    """기동 절차가 실제로 그 검사를 부른다 — 함수만 있고 부르는 곳이 없으면 뒤집힌 박스가 그대로 뜬다."""
    import asyncio
    import contextlib
    import dataclasses
    import types

    import pytest

    from app import main

    class _Mcp:
        class session_manager:
            @staticmethod
            @contextlib.asynccontextmanager
            async def run():
                yield

    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, data_dir=tmp_path, risk_review_read_timeout_s=99999))
    monkeypatch.setattr(main, "mcp", _Mcp)
    monkeypatch.setattr(main, "get_store", lambda: risk_store)
    monkeypatch.setattr(main, "close_store", lambda: None)

    async def boot() -> None:
        async with main._lifespan(types.SimpleNamespace(state=types.SimpleNamespace())):
            pass

    with pytest.raises(RuntimeError) as exc:
        asyncio.run(boot())
    assert "HWAXRISK_REVIEW_READ_TIMEOUT_S 99999" in str(exc.value)
    assert not (tmp_path / "runner.lock").exists()                           # 잠금을 쥐기 전에 멈춘다


def test_meta_runtime_shows_the_knobs_and_their_sources_to_admins_only(tmp_path, monkeypatch):
    """GET /api/meta/runtime — 관리자에게 손잡이 값·출처, 러너 잠금, 스키마·앱 판을 보인다. 관리자가 아니면 403 이다."""
    import dataclasses
    import types

    import pytest

    from app import identity, routes
    from app.errors import AppError
    from app.runlock import RunnerLock

    (tmp_path / "knobs.env").write_text("HWAXRISK_REVIEW_ENABLED=1\n", encoding="utf-8")
    loaded = config.load_settings(env={"HWAXRISK_DATA_DIR": str(tmp_path), "HWAXRISK_UNITS_MAX": "70"})
    monkeypatch.setattr(config, "settings", dataclasses.replace(loaded, db_path=settings.db_path))
    lock = RunnerLock(tmp_path)
    assert lock.acquire()
    request = types.SimpleNamespace(app=types.SimpleNamespace(state=types.SimpleNamespace(runner_lock=lock)))

    def who(role: str | None) -> identity.Identity:
        return identity.Identity(email="ops@example.com", display_name="운영", role=role, organization=None,
                                 anonymous=False, source="cookie")
    try:
        body = routes.get_runtime(request, ident=who("admin"))
        with pytest.raises(AppError) as exc:
            routes.get_runtime(request, ident=who("user"))
    finally:
        lock.release()
    assert exc.value.http_status == 403
    assert body["knobs"]["HWAXRISK_REVIEW_ENABLED"] == {"value": True, "source": "knobs.env"}
    assert body["knobs"]["HWAXRISK_UNITS_MAX"] == {"value": 70, "source": "env"}
    assert body["knobs"]["HWAXRISK_REVIEW_CALL_TIMEOUT_S"] == {"value": 18000, "source": "default"}
    assert set(body["knobs"]) == {k.env for k in config.BOX_KNOBS}
    assert body["knobs"]["HWAXRISK_PAT_RENEW_BEFORE_S"] == {"value": 7 * 86400, "source": "default"}
    assert body["knobs_file"] == str(tmp_path / "knobs.env") and body["data_dir"] == str(tmp_path)
    assert body["runner_lock"]["held"] is True and body["runner_lock"]["holder"]["boot_id"] == lock.boot_id
    assert body["schema_version"] == LATEST_SCHEMA and body["app_version"] == settings.app_version
