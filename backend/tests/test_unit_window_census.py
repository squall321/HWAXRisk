# 단위 창 측정 스크립트(backend/scripts/unit_window_census.py) — 실제 생산자로 세운 원장을 하위 프로세스로 재고, 읽기만 했는지 본다
"""포털 docs/risk-200k W-D22 — '운영 단위 크기 분포'(cae00 측정)의 한 줄 명령.

원장은 실제 생산자(합성 40건 쌍 → 캡처 · diff → create_target(flow='cells'))로 세운다. 스크립트는 하위 프로세스로 돌린다 — 엔진
모듈과 앱 모듈을 그 프로세스만 들이므로 이 시험 세션의 sys.path · sys.modules 가 엔진 이름으로 섞이지 않는다. 엔진 리포가 곁에
없으면(SIF 빌드) 건너뛴다 — 곁에 있는데 건너뛰면 건너뜀 예산이 붉힌다(tests/skip_budget.py SIBLING_ONLY).

잰 단위 크기는 앱이 계획 요청에 싣는 body_chars(`review_runner.unit_size(units.review_payload(…))`)와 같아야 한다 — 다르면 측정이 운영의
문턱 판정과 다른 것을 센다.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app import review_runner, units
from tests.conftest import BACKEND_DIR, FIXTURES_DIR, REPO_ROOT
from tests.synth import review_rig as rig

SCRIPT = BACKEND_DIR / "scripts" / "unit_window_census.py"
ENGINE = REPO_ROOT.parent / "HWAXAgentServer"
LIMITS_1M = json.loads((FIXTURES_DIR / "card_review" / "contract" / "limits_1m.json").read_text(encoding="utf-8"))


@pytest.fixture
def ledger(risk_store, monkeypatch, tmp_path):
    if not (ENGINE / "card_review.py").is_file():
        pytest.skip(f"엔진 리포가 곁에 없다(../HWAXAgentServer) — {ENGINE}")
    rig.configure(monkeypatch, risk_store, tmp_path)
    key = rig.target(risk_store)
    risk_store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return risk_store, key


def _run(db: Path, tmp_path: Path, *args: str) -> tuple[int, dict | None, str]:
    out = tmp_path / "units.json"
    env = {k: v for k, v in os.environ.items() if k not in ("HWAXRISK_DATA_DIR", "HEAX_DATA_DIR")}
    proc = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db), "--engine", str(ENGINE), "--out", str(out), *args],
                          capture_output=True, text=True, timeout=300, env=env, check=False)
    body = json.loads(out.read_text(encoding="utf-8")) if proc.returncode == 0 else None
    return proc.returncode, body, proc.stderr


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "-"


def test_census_measures_what_the_plan_sends_and_buckets_by_the_window(ledger, tmp_path):
    store, key = ledger
    rc, body, err = _run(store.db_path, tmp_path, "--windows", "w16=16384:0,1M=1048576:0", "--per-unit")
    assert rc == 0, err
    want = {u["unit_id"]: review_runner.unit_size(units.review_payload(store, key, u["unit_id"], rig.SEAL), LIMITS_1M)
            for u in units.load_units(store, key, reviewable_only=True)}
    got = {r["unit_id"]: r["chars"] for r in body["per_unit"] if r["target_key"] == key}
    assert got == want and body["units"] == len(want) > 0, (got, want)
    assert body["targets"] == {"selected": 1, "measured": 1, "skipped": []}
    for w in body["windows"]:
        out = body["by_window"][w["name"]]
        assert sum(out[b] for b in ("within", "soft_over", "paged")) == len(want)
        assert out["within"] == sum(1 for n in got.values() if n <= w["unit_body_max"])
        assert out["paged"] == sum(1 for n in got.values() if n > w["unit_room"])
        assert len(out["paged_units"]) == out["paged"] and all(p["pages_min"] >= 2 for p in out["paged_units"])
    assert body["by_window"]["1M"]["within"] == len(want), "1M 에서 합성 단위는 모두 몫 안이다"
    w16 = next(w for w in body["windows"] if w["name"] == "w16")
    assert w16["unit_room"] < max(got.values()), "16K 에서는 합성 단위가 홀로 자리를 넘어 '쪽' 으로 센다(쪽 셈이 돈다)"
    assert body["by_window"]["w16"]["paged"] >= 1


def test_census_reads_only_and_carries_no_unit_text(ledger, tmp_path):
    store, key = ledger
    db = store.db_path
    before = {p: _sha(Path(f"{db}{p}")) for p in ("", "-wal")}
    rc, body, err = _run(db, tmp_path)
    assert rc == 0, err
    assert {p: _sha(Path(f"{db}{p}")) for p in ("", "-wal")} == before, "원장을 고쳤다"
    titles = [u["title"] for u in units.load_units(store, key, reviewable_only=True) if u["title"]]
    text = json.dumps(body, ensure_ascii=False)
    assert titles and not any(t in text for t in titles), "단위 제목(부품 이름)이 측정 결과에 실렸다"
    assert '"title"' not in text and '"text"' not in text
    assert [w["name"] for w in body["windows"]] == ["1M", "200k", "200k-32k"]


def test_census_cannot_measure_without_a_ledger_or_with_an_engine_older_than_unit_pages(tmp_path):
    if not (ENGINE / "card_review.py").is_file():
        pytest.skip(f"엔진 리포가 곁에 없다(../HWAXAgentServer) — {ENGINE}")
    rc, _body, err = _run(tmp_path / "none.db", tmp_path)
    assert rc == 2 and "원장 파일이 없다" in err
    old = tmp_path / "old-engine"
    old.mkdir()
    (old / "card_review.py").write_text("API_REV = 'cr-1'\nLIMITS_FORMULA_REV = 'cr-l2'\ndef limits(*a, **k):\n    return {}\n",
                                        encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("HWAXRISK_DATA_DIR", "HEAX_DATA_DIR")}
    proc = subprocess.run([sys.executable, str(SCRIPT), "--db", str(tmp_path / "none.db"), "--engine", str(old)],
                          capture_output=True, text=True, timeout=120, env=env, check=False)
    assert proc.returncode == 2 and "엔진이 이 측정보다 낡았다" in proc.stderr and "unit_room" in proc.stderr
