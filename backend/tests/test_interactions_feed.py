# 포털 상호작용 원장의 읽기 창구(HWAXPortal docs/interaction-data S7) — 문(503 · 401 · 403) · 끝난 잡과 보고서 판의 항목 · 커서 · 크기 · 폐기
"""입력은 생산자다 — 원장은 가짜 검토 엔진의 M2 루프 · S3-6 쟁점 선정 · S3-7 쟁점 패널(가짜 쟁점 패널 엔진) · 사슬이 세운 보고서 판이고, 잡은
review_runner.create_review_job · runner.cancel_job 이 만든다(test_issue_report_routes 와 같은 길). 창구는 실제 라우트를 TestClient 로 부른다.

포털이 시험에 쓰는 표본 쪽(tests/fixtures/interactions/feed_page.json)은 이 창구가 실제로 낸 쪽을 줄인 것이다 — 표본의 칸 모양이 지금
feed() 의 칸 모양과 같은지 여기서 본다(포털 시험은 그 표본으로 수집기를 돌린다 — 둘이 함께 틀리지 않게)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import closure, config, interactions_feed as feed_module, issues, registry, review_runner, routes, runner, synth
from app.main import app
from tests import factories
from tests.synth import fake_review_engine as fre
from tests.synth import review_rig as rig
from tests.synth.fake_review_engine import FakeReviewEngine
from tests.synth.issue_panel_engine import IssuePanelEngine

OWNER = rig.OWNER
SECRET = "ix-feed-test-secret"
FAR = 4_000_000_000                       # 시험의 '지금' — 리그 시계가 실제 시각보다 앞서 가도 다 끝난 지 오래다
CARDS = {c["alias"]: c for c in fre.load("pack_ok.json")["cards"]}
SAMPLE = Path(__file__).resolve().parent / "fixtures" / "interactions" / "feed_page.json"
DATA_KEYED = {"by_state", "counts", "scope"}   # 칸 이름이 데이터인 사전(상태 · 수 · 범위) — 모양 대조에서 뺀다


@pytest.fixture
def store(risk_store, monkeypatch, tmp_path):
    rig.configure(monkeypatch, risk_store, tmp_path, risk_issue_panel_cap=2, risk_issue_panel_hard_cap=2)
    monkeypatch.setattr(feed_module, "get_store", lambda: risk_store)
    return risk_store


def _secret(tmp_path, value: str = SECRET) -> None:
    """rig.configure 가 둔 secrets.env 에 비밀 한 줄을 더한다(운영과 같은 파일 · 0600)."""
    path = tmp_path / "secrets.env"
    path.write_text(path.read_text(encoding="utf-8") + f"HWAXRISK_INTERACTIONS_SECRET={value}\n", encoding="utf-8")
    path.chmod(0o600)


def _ledger(store) -> str:
    """검토 잡(끝남) → 등록부 → 쟁점 선정 → 쟁점 잡(끝남) — 사슬이 보고서 판을 세운다."""
    key = rig.target(store)
    job_id = rig.job(store, key)
    fake = FakeReviewEngine(rig.packs())
    fake.verdicts = {str(CARDS["K01"]["record_id"]): ("yes", "FAIL")}
    fake.mechs = {str(CARDS["K01"]["record_id"]): ("interface.clearance", "")}
    rig.Rig(store, fake).finish(job_id)
    registry.merge(store, key)
    issues.select_issues(store, key, selected_round=1, cells_hash=closure.closing_hash(store, key))
    issues.create_issues_job(store, key, owner_sub=OWNER, requester_sub=OWNER)
    engine = IssuePanelEngine(store, {"*": {"severity": "중대", "judgement": "FAIL"}})
    while (job := runner.claim_next_job(store, config.settings, engine=engine)) is not None:
        if runner.run_panel(store, config.settings, engine, job)["status"] == "no_panel":
            break
    return key


def _cancelled(store, memo: str, *, seed: int | None = None) -> str:
    """메모를 단 검토 잡을 세우고 사람이 취소한다 — 잡 id."""
    key = rig.target(store, seed=seed)
    rig.pat(store)
    job_id = review_runner.create_review_job(store, key, owner_sub=OWNER, requester_sub=OWNER, consent=True, consent_source="web",
                                             user_memo=memo, settings=config.settings)["job_id"]
    runner.cancel_job(store, job_id, by=OWNER)
    return job_id


def _all(store, **kw) -> list[dict]:
    out, since, after = [], 0.0, ""
    for _ in range(100):
        page = feed_module.feed(store, since, after, now=FAR, **kw)
        out += page["items"]
        since, after = page["next_since"], page["next_after"]
        if page["complete"]:
            return out
    raise AssertionError("100쪽 안에 끝나지 않았다")


# ---------------------------------------------------------------- 문
def test_the_door_is_off_without_a_secret_then_401_then_403_for_a_person(store, tmp_path):
    """비밀이 비면 503(데이터 없음) · 틀리면 401 · 사람 신원 머리나 허브 세션 쿠키가 실리면 403. 허브 관문이 싣는 X-Heax-User-Email 과
    관문 토큰(Authorization)은 사람 표지가 아니다 — 관문을 지난 서비스 호출에도 실린다."""
    _ledger(store)
    c = TestClient(app)
    url = "/api/internal/interactions"
    off = c.get(url, headers={feed_module.SECRET_HEADER: SECRET})
    assert off.status_code == 503 and off.json()["error"]["code"] == "interactions_off" and "items" not in off.json()
    _secret(tmp_path)
    assert c.get(url).status_code == 401
    bad = c.get(url, headers={feed_module.SECRET_HEADER: SECRET + "x"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "interactions_secret_mismatch"
    ok_h = {feed_module.SECRET_HEADER: SECRET}
    for human in ({"x-hwax-user": OWNER}, {"x-hwax-delegate-email": OWNER}, {"x-heax-sso-assertion": "rrsso_x"}):
        got = c.get(url, headers={**ok_h, **human})
        assert got.status_code == 403 and got.json()["error"]["code"] == "service_only", human
    c.cookies.set(feed_module.HUMAN_COOKIE, "hub-session")
    assert c.get(url, headers=ok_h).status_code == 403
    c.cookies.clear()
    hub = {**ok_h, "X-Heax-User-Email": "svc@example.com", "Authorization": "Bearer heax_pat_gate"}
    r = c.get(url, headers=hub, params={"limit": 50})
    assert r.status_code == 200 and r.json()["contract"] == feed_module.CONTRACT
    assert c.get(url, headers=ok_h, params={"since": -1}).status_code == 422
    assert c.get(url, headers=ok_h, params={"limit": 0}).status_code == 422


def test_the_secret_is_read_from_secrets_env_only(tmp_path, monkeypatch):
    """비밀은 secrets.env 에서만 읽는다 — 환경변수로 준 값은 없는 것이다(이 앱의 '파일에서만 읽는 키' 규칙)."""
    monkeypatch.setenv("HWAXRISK_INTERACTIONS_SECRET", "from-env")
    assert config.interactions_secret(tmp_path) == ""
    (tmp_path / "secrets.env").write_text("HWAXRISK_INTERACTIONS_SECRET=from-file\n", encoding="utf-8")
    (tmp_path / "secrets.env").chmod(0o600)
    assert config.interactions_secret(tmp_path) == "from-file"
    assert "HWAXRISK_INTERACTIONS_SECRET" in config.OPTIONAL_SECRET_KEYS


# ---------------------------------------------------------------- 항목
def test_a_finished_review_chain_comes_out_as_job_and_report_items(store):
    """끝난 검토 잡은 셀 수 · 전문가 요약 · 항목, 끝난 쟁점 잡은 패널 표지(포털 대화 id — 결정문은 그 대화에 있어 싣지 않는다) · 쟁점 결과 ·
    항목, 보고서 판은 웹 · MCP 가 읽는 것과 같은 마크다운이다. 요청자 · 메모 · 대상 · 과제가 붙고 토큰은 어디에도 없다."""
    key = _ledger(store)
    items = _all(store)
    jobs = {i["mode"]: i for i in items if i["kind"] == "job"}
    reports = [i for i in items if i["kind"] == "report"]
    assert {"reviews", "issues"} <= set(jobs) and reports
    rv = jobs["reviews"]
    assert rv["state"] == "completed" and rv["requester"] == OWNER and rv["llm"] == "glm" and rv["credential"] in ("owner", "requester")
    assert rv["target"]["target_key"] == key and rv["target"]["flow"] == "cells" and rv["project"]["code"]
    assert rv["cells"]["total"] > 0 and sum(rv["cells"]["by_state"].values()) == rv["cells"]["total"]
    assert rv["experts"] and all(e["agent_key"] for e in rv["experts"])
    assert rv["findings_total"] >= 1 and all(f["source_kind"] == "card_review" and f["agent_key"] for f in rv["findings"]), \
        "카드 대조 항목은 출처 칸(전문가의 review_id)으로 잡에 묶인다"
    assert {f["source_id"] for f in rv["findings"]} <= {r["review_id"] for r in store.query(
        "SELECT review_id FROM rr_expert_reports WHERE run_id = ?", (rv["job_id"],))}
    iss = jobs["issues"]
    assert iss["panels"] and iss["panels_by"] == "window" and all(p["kind"] == "issue" for p in iss["panels"])
    assert all(p["conv_id"] and p["decision"] is None for p in iss["panels"]), "포털 대화가 있는 패널은 결정문 대신 대화 id 만"
    assert iss["issues"] and {i["outcome"] for i in iss["issues"]} - {None}, "쟁점 패널이 낸 결과"
    assert iss["findings"] and {f["panel_id"] for f in iss["findings"]} <= {p["panel_id"] for p in iss["panels"]}
    assert {f["judgement"] for f in iss["findings"]} == {"FAIL"}, "가짜 쟁점 패널 엔진이 낸 판정"
    assert iss["chain"] is None or "root_job_id" in iss["chain"]
    newest = max(reports, key=lambda r: r["version_no"])
    src = synth.report_source(store, key)
    assert newest["report_uid"] == src["report_uid"] and newest["text"]["text"] == synth.render_report_md(src, part="full")
    assert newest["text"]["truncated"] is False and newest["owner"] == OWNER
    blob = json.dumps(items, ensure_ascii=False)
    assert rig.SERVICE_PAT not in blob and "pat-" + OWNER not in blob, "자격 원문은 싣지 않는다"
    order = [(i["at"], i["key"]) for i in items]
    assert order == sorted(order) and len({k for _, k in order}) == len(order), "(시각, 열쇠) 차례 · 겹침 없음"


def test_the_sample_page_the_portal_tests_with_has_the_shape_the_feed_makes(store):
    """포털 시험의 표본 쪽은 이 창구의 실제 쪽을 줄인 것이다 — 칸 이름(항목 · 대상 · 과제 · 패널 · 쟁점 · 셀 · 전문가 · 항목 · 글)이 같아야
    한다. 칸을 더하거나 바꾸면 표본도 다시 떠서 포털 시험이 새 꼴을 보게 한다."""
    _ledger(store)
    _cancelled(store, "힌지 쪽 간섭을 먼저 봐 주세요.", seed=7)        # 표본을 뜬 차림 그대로(검토 · 쟁점 사슬 + 메모 달린 취소 잡)
    real = feed_module.feed(store, 0.0, "", 50, now=FAR)
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    assert set(sample) == set(real) and sample["contract"] == feed_module.CONTRACT

    def merge(a, b):
        """칸 모양 둘을 합친다 — 사전은 칸마다, 목록은 원소 모양을 합친 하나, 값(None · 빈 목록)은 모양이 있는 쪽이 이긴다."""
        if isinstance(a, dict) and isinstance(b, dict):
            return {k: merge(a.get(k), b.get(k)) for k in {*a, *b}}
        if isinstance(a, list) and isinstance(b, list):
            return [merge(a[0] if a else None, b[0] if b else None)] if (a or b) else []
        return a if isinstance(a, (dict, list)) and (a or not isinstance(b, (dict, list))) else b

    def shape(v):
        if isinstance(v, dict):
            return {k: shape(x) for k, x in v.items()}
        if isinstance(v, list):
            out = None
            for x in v:
                out = merge(out, shape(x))
            return [out] if out is not None else []
        return None

    def keys_of(kind, page):
        out: dict = {}
        for it in page["items"]:
            if it["kind"] == kind:
                out = merge(out, shape(it))
        return out

    def same(want, got, path):
        if path.rsplit(".", 1)[-1] in DATA_KEYED:
            return
        if isinstance(want, dict) and isinstance(got, dict):
            assert set(want) == set(got), (path, set(want) ^ set(got))
            for k in want:
                same(want[k], got[k], f"{path}.{k}")
        elif isinstance(want, list) and isinstance(got, list) and want and got:
            same(want[0], got[0], f"{path}[]")
    for kind in ("job", "report"):
        want, got = keys_of(kind, sample), keys_of(kind, real)
        assert want, f"표본에 {kind} 의 칸 모양이 없다"
        if kind == "job":
            assert all(want[k] for k in ("panels", "issues", "findings", "experts", "memo", "cells")), "표본이 패널 · 쟁점 · 항목 · 전문가 · 메모 · 셀을 다 보인다"
        same(want, got, kind)


def test_a_cancelled_job_with_a_huge_memo_is_clipped_with_its_full_size_and_sha(store):
    """사람이 취소한 잡도 끝난 잡이다. 메모가 상한을 넘으면 앞부분만 · 원래 크기 · 전체 sha256 · truncated."""
    memo = "가" * (feed_module.MEMO_MAX + 7)
    job_id = _cancelled(store, memo)
    it = next(i for i in _all(store) if i["kind"] == "job" and i["job_id"] == job_id)
    assert it["state"] == "cancelled" and it["state_by"] == OWNER
    assert it["memo"]["truncated"] is True and len(it["memo"]["text"]) == feed_module.MEMO_MAX
    assert it["memo"]["chars"] == len(memo) and it["memo"]["sha256"] == __import__("hashlib").sha256(memo.encode()).hexdigest()


# ---------------------------------------------------------------- 커서 · 크기 · 폐기
def test_the_cursor_moves_past_a_crowded_second_and_waits_until_settled(store):
    """한 초에 limit 보다 많이 몰려도 (시각, 열쇠) 커서가 민다 — 한 번에 하나씩 받아도 전부 한 번씩. 끝난 지 SETTLE_S 가 안 된 것은 아직 내지
    않는다(시각을 잡고 커밋하기까지의 틈)."""
    _ledger(store)
    every = _all(store)
    # 끝난 잡 · 판을 한 초에 몬다(커서 시험을 위해 시각만 옮긴다 — 행은 생산자가 만든 그대로).
    store.execute("UPDATE rr_jobs SET updated_at = 1800000000 WHERE state IN ('completed', 'failed', 'cancelled')")
    store.execute("UPDATE rr_reports SET created_at = 1800000000")
    seen, since, after = [], 0.0, ""
    for _ in range(len(every) + 2):
        page = feed_module.feed(store, since, after, 1, now=FAR)
        seen += [i["key"] for i in page["items"]]
        assert page["next_since"] in (since, 1800000000)
        since, after = page["next_since"], page["next_after"]
        if page["complete"]:
            break
    assert sorted(seen) == sorted(i["key"] for i in every) and len(seen) == len(set(seen))
    assert feed_module.feed(store, 0.0, "", 50, now=1800000000 + feed_module.SETTLE_S - 1)["items"] == []
    assert feed_module.feed(store, 0.0, "", 50, now=1800000000 + feed_module.SETTLE_S)["items"]


def test_a_page_stops_at_its_size_budget_and_the_next_page_goes_on(store, monkeypatch):
    _ledger(store)
    every = _all(store)
    monkeypatch.setattr(feed_module, "PAGE_MAX_CHARS", 1)
    first = feed_module.feed(store, 0.0, "", 50, now=FAR)
    assert len(first["items"]) == 1 and first["complete"] is False, "적어도 한 항목 · 남았다고 말한다"
    assert [i["key"] for i in _all(store)] == [i["key"] for i in every]


def test_a_purged_project_is_not_fed(store):
    """폐기(회수)한 과제의 대상은 잡도 판도 내지 않는다 — 원문을 비운 과제를 다른 원장으로 옮기지 않는다."""
    key = _ledger(store)
    assert _all(store)
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (key,))["project_id"]
    code = store.query_one("SELECT code FROM rr_projects WHERE id = ?", (project_id,))["code"]
    with factories.routes_store(store):
        routes.purge_project(project_id, routes.PurgeBody(code=code, reason="시험 회수"), ident=factories.ident(OWNER))
    assert _all(store) == []


def _purge(store, key: str) -> str:
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (key,))["project_id"]
    code = store.query_one("SELECT code FROM rr_projects WHERE id = ?", (project_id,))["code"]
    with factories.routes_store(store):
        routes.purge_project(project_id, routes.PurgeBody(code=code, reason="시험 회수"), ident=factories.ident(OWNER))
    return project_id


def test_a_purged_project_is_handed_to_the_portal_as_a_purge_entry_after_settling(store):
    """폐기 전하기(HWAXPortal docs/interaction-data IX-24) — 폐기 전에 옮긴 줄을 포털이 지우도록 쪽마다 폐기 목록을 싣는다. 과제 id · 폐기
    시각 · 그 과제의 대상 열쇠, 폐기한 지 SETTLE_S 가 지난 뒤에만 · (폐기 시각, 과제 id) 커서로 한 번씩."""
    key = _ledger(store)
    before = feed_module.feed(store, 0.0, "", 50, now=FAR)
    assert before["purged"] == [] and before["purged_complete"] is True
    assert (before["next_purged_since"], before["next_purged_after"]) == (0.0, "")
    project_id = _purge(store, key)
    at = store.query_one("SELECT purged_at FROM rr_projects WHERE id = ?", (project_id,))["purged_at"]
    assert feed_module.feed(store, 0.0, "", 50, now=at + feed_module.SETTLE_S - 1)["purged"] == [], "폐기한 지 SETTLE_S 가 안 됐다"
    page = feed_module.feed(store, 0.0, "", 50, now=FAR)
    assert page["items"] == [] and page["complete"] is True
    assert page["purged"] == [{"project_id": project_id, "purged_at": at, "target_keys": [key], "target_keys_truncated": False}]
    assert (page["next_purged_since"], page["next_purged_after"]) == (at, project_id)
    again = feed_module.feed(store, 0.0, "", 50, now=FAR, purged_since=page["next_purged_since"], purged_after=page["next_purged_after"])
    assert again["purged"] == [] and again["purged_complete"] is True, "받은 자리 뒤에는 없다"
    # 표본 쪽(포털 시험)의 폐기 항목도 같은 칸이다
    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    assert sample["purged"] and set(sample["purged"][0]) == set(page["purged"][0])


def test_purge_entries_page_by_purged_at_and_project_id(store, monkeypatch):
    """한 쪽에 PURGED_MAX 개 — 같은 시각에 몰려도 과제 id 가 커서를 민다. 대상이 많으면 앞부분 · target_keys_truncated."""
    keys = [_ledger(store)]
    keys.append(rig.target(store, seed=11))
    ids = sorted(_purge(store, k) for k in keys)
    store.execute("UPDATE rr_projects SET purged_at = 1800000000 WHERE status = 'purged'")
    monkeypatch.setattr(feed_module, "PURGED_MAX", 1)
    monkeypatch.setattr(feed_module, "PURGED_TARGETS_MAX", 0)
    seen, ps, pa = [], 0.0, ""
    for _ in range(5):
        page = feed_module.feed(store, 0.0, "", 50, now=FAR, purged_since=ps, purged_after=pa)
        seen += [p["project_id"] for p in page["purged"]]
        assert all(p["target_keys"] == [] and p["target_keys_truncated"] for p in page["purged"])
        ps, pa = page["next_purged_since"], page["next_purged_after"]
        if page["purged_complete"]:
            break
    assert seen == ids


def test_the_route_takes_the_purge_cursor(store, tmp_path):
    key = _ledger(store)
    project_id = _purge(store, key)
    store.execute("UPDATE rr_projects SET purged_at = 1000 WHERE id = ?", (project_id,))     # 오래전에 폐기 — 지금 시계로도 SETTLE_S 가 지났다
    _secret(tmp_path)
    c = TestClient(app)
    h = {feed_module.SECRET_HEADER: SECRET}
    got = c.get("/api/internal/interactions", headers=h).json()
    assert [p["project_id"] for p in got["purged"]] == [project_id]
    nxt = c.get("/api/internal/interactions", headers=h, params={"purged_since": got["next_purged_since"],
                                                                   "purged_after": got["next_purged_after"]}).json()
    assert nxt["purged"] == []
    assert c.get("/api/internal/interactions", headers=h, params={"purged_since": -1}).status_code == 422
    assert c.get("/api/internal/interactions", headers=h, params={"purged_after": "x" * 201}).status_code == 422
