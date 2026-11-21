# RiskStore — user_version==1·rr_ 표 전수(plan §5.2.2 DDL)+살림 3표·migrate 멱등·기존 DB pre-migrate 사본·코드보다 높은 user_version 예외
from __future__ import annotations

import re
import sqlite3

import pytest

from app.errors import AppError
from app.export import LOCAL_ONLY_TABLES, TABLE_ORDER
from app.risk_store import MIGRATIONS, RiskStore, _DDL_V1_SQL

LATEST = MIGRATIONS[-1][0]

# plan §5.2.2 A~H 의 CREATE TABLE 이름 — 본문에 실린 표는 41개(A 계획 33표 + 소유·수명주기·사람 개입 4 + 계보·출처 2 + 입력·부분 실패 2).
DDL_TABLES = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _DDL_V1_SQL)
HOUSEKEEPING = {"_schema_migrations", "_user_credentials", "_user_prefs"}
# v4(재설계 M2) 가 더한 표 — 검토 단위(WP2) 둘과 셀 원장(WP3b) 다섯(M2.md 5절 #2).
V4_TABLES = {"rr_unit_builds", "rr_units", "rr_expert_reports", "rr_review_cells", "rr_card_verdicts",
             "rr_card_packs", "rr_review_calls"}
# v5(재설계 M3) 가 더한 표 — 쟁점·요약·종합 보고서·완결 확인 넷과 셀 꾸러미의 근거 꾸러미 실호출 하나(M3.md 4.2).
V5_TABLES = {"rr_issues", "rr_summaries", "rr_reports", "rr_close_acks", "rr_unit_live"}
# v7(F2 단면 자리 찾기) 가 더한 표 — 보드 ↔ CAD 변환 등록부(docs/f2-locate-for-section.md 2절).
V7_TABLES = {"rr_board_transforms"}
# v8(판정표 원장 — HWAXPortal docs/request-1117) 가 더한 표 — 틀 · 층 · 판 · 행 · 덮은 칸 · 근거 묶음 · 숫자 원장 · 금지값 · 내보내기 기록.
V8_TABLES = {"rr_ledger_templates", "rr_ledger_layers", "rr_ledger_versions", "rr_ledger_rows", "rr_ledger_cells",
             "rr_evidence_bundles", "rr_ledger_numbers", "rr_ledger_forbidden", "rr_ledger_exports"}
# §5.2 가 '41 표' 로 세는 근거 — 33 표 위에 v1 으로 더해진 8 표.
ADDED_IN_41 = {"rr_project_members", "rr_gate_acks", "rr_registry_status_log", "rr_audit",
               "rr_panel_calls", "rr_cluster_alias", "rr_requirements", "rr_snapshot_jobs"}


def _tables(db_path) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        con.close()
    return {r[0] for r in rows}


def _columns(db_path, table) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        con.close()


def test_ddl_v1_is_the_full_plan_schema():
    # v1 은 정본 §5.2.2 DDL 전문 41표 그대로다 — 뒤 버전이 붙어도 이 집합은 바뀌지 않는다.
    assert MIGRATIONS[0][0] == 1
    assert len(DDL_TABLES) == 41 and len(set(DDL_TABLES)) == 41
    assert all(n.startswith("rr_") for n in DDL_TABLES)
    assert DDL_TABLES[0] == "rr_projects" and DDL_TABLES[-1] == "rr_id_map"
    assert "rr_delta_contrib" in DDL_TABLES
    assert ADDED_IN_41 <= set(DDL_TABLES)


def test_v2_adds_the_brief_call_ledger_and_keeps_v1_data(tmp_path):
    """v2 는 CREATE TABLE 하나다(허용 연산) — 기존 v1 DB 는 데이터를 유지한 채 올라간다."""
    from app.risk_store import MIGRATIONS as MIG

    assert [v for v, _ in MIG][:2] == [1, 2]
    # 허용 연산만 쓴다(plan §5.2.5 (6)) — ALTER 로 CHECK 를 고치는 문장이 없다. 유일 색인은 같은 판이 새로 만든 표에만 건다
    # (빈 표라 이행이 겹친 행으로 죽지 않는다 — 이미 행이 든 표에 걸면 박스마다 성패가 갈린다).
    for version, statements in MIG[1:]:
        created = {t.upper() for t in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(statements))}
        rebuild = REBUILD_STATEMENTS.get(version, ())
        assert [sum(1 for s in statements if s.strip().upper().startswith(head)) for head in rebuild] == [1] * len(rebuild)
        for sql in statements:
            head = sql.strip().upper()
            if rebuild and head.startswith(rebuild):
                continue
            assert head.startswith(("CREATE TABLE IF NOT EXISTS", "ALTER TABLE", "CREATE INDEX IF NOT EXISTS",
                                    "CREATE UNIQUE INDEX IF NOT EXISTS"))
            if head.startswith("ALTER TABLE"):
                assert " ADD COLUMN " in head
            if head.startswith("CREATE UNIQUE INDEX"):
                assert re.match(r"CREATE UNIQUE INDEX IF NOT EXISTS \w+ ON (\w+)", head).group(1) in created, sql

    db = tmp_path / "risk_review.db"
    store = RiskStore(db)
    store.open()
    store.migrate()
    store.execute("INSERT INTO rr_projects(id, owner_sub, code, name, created_at, updated_at)"
                  " VALUES ('P1','u','F7','F7',1,1)")
    store.close()

    again = RiskStore(db)
    again.open()
    again.migrate()
    try:
        assert again.query_one("PRAGMA user_version")["user_version"] == LATEST
        assert again.query_one("SELECT COUNT(*) AS n FROM rr_projects")["n"] == 1
        assert again.query("SELECT name FROM sqlite_master WHERE name = 'rr_brief_calls'", ())
        assert [r["version"] for r in again.query(
            "SELECT version FROM _schema_migrations ORDER BY version", ())] == [v for v, _ in MIG]
    finally:
        again.close()


def test_migrate_creates_v1_tables(risk_store, tmp_path):
    db_path = tmp_path / "risk_review.db"
    assert db_path.exists()
    tables = _tables(db_path)
    rr = {t for t in tables if t.startswith("rr_")}
    # v1 표 41개는 정본 §5.2.2 전문 그대로이고, 뒤 버전이 더한 표(v2 rr_brief_calls · v4 재설계 M2 일곱 · v5 재설계 M3 다섯 · v7 F2 하나)가
    # 그 위에 붙는다.
    assert set(DDL_TABLES) <= rr
    assert len(DDL_TABLES) == 41
    assert rr - set(DDL_TABLES) == {"rr_brief_calls"} | V4_TABLES | V5_TABLES | V7_TABLES | V8_TABLES
    assert HOUSEKEEPING <= tables
    assert tables - rr - HOUSEKEEPING <= {"sqlite_sequence"}
    assert _columns(db_path, "_schema_migrations") == {"version", "applied_at", "app_version"}
    # 평문 열 portal_pat 은 폐기 — 값은 portal_pat_enc(BLOB) 하나뿐이다(plan §8.2.7).
    assert _columns(db_path, "_user_credentials") == {
        "owner_sub", "portal_pat_enc", "pat_sub", "pat_email", "pat_groups_json", "pat_scopes_json",
        "pat_jti", "pat_exp", "revoked_at", "revoked_seen_at", "registered_at"}
    # 자동 등록 스위치·기록(리스크 앱 사람 자격 R1) — 버전 밖 살림 표라 v4 지문(PUSHED_DDL_SHA256)은 그대로다.
    assert _columns(db_path, "_user_prefs") == {
        "owner_sub", "portal_pat_auto", "auto_source", "auto_at", "auto_error", "auto_error_kind", "auto_error_at"}
    assert risk_store.schema_version() == LATEST
    # v1 표 41개는 그대로 있고 v2 가 더한 표가 뒤에 붙는다.
    assert set(DDL_TABLES) <= set(risk_store.tables())


def test_journal_mode_is_wal(risk_store):
    assert risk_store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_migrate_is_idempotent(risk_store, tmp_path):
    before = _tables(tmp_path / "risk_review.db")
    risk_store.migrate()
    risk_store.migrate()
    assert risk_store.schema_version() == LATEST
    assert _tables(tmp_path / "risk_review.db") == before
    con = sqlite3.connect(tmp_path / "risk_review.db")
    try:
        rows = con.execute("SELECT version, app_version FROM _schema_migrations").fetchall()
    finally:
        con.close()
    assert rows == [(v, "0.1.0") for v, _ in MIGRATIONS]
    # 멱등 재적용은 기존 DB 라도 pre-migrate 사본을 만들지 않는다(적용할 버전이 없다).
    assert not list(tmp_path.glob("risk_review.db.pre-migrate-*"))


def test_schema_version_persists_across_reopen(tmp_path):
    path = tmp_path / "persist.db"
    s1 = RiskStore(path)
    s1.open()
    s1.migrate()
    s1.close()

    s2 = RiskStore(path)
    s2.open()
    assert s2.schema_version() == LATEST
    s2.migrate()
    assert s2.schema_version() == LATEST
    s2.close()
    assert not list(tmp_path.glob("persist.db.pre-migrate-*"))


def test_existing_db_gets_pre_migrate_copy(tmp_path):
    """기존 DB(user_version 0, 표 없음)에 v1 을 적용하면 적용 직전 사본 risk_review.db.pre-migrate-v0-<ts> 가 남는다.

    이름에 출발 버전이 든다 — 디스크를 비우는 사람이 어느 사본이 옛 코드와 맞는지 이름으로 안다(X2-01)."""
    path = tmp_path / "risk_review.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE legacy_marker(x INTEGER)")
    con.commit()
    con.close()

    store = RiskStore(path)
    store.open()
    assert store.migrate() == LATEST
    store.close()

    copies = list(tmp_path.glob("risk_review.db.pre-migrate-*"))
    assert len(copies) == 1
    assert re.fullmatch(r"risk_review\.db\.pre-migrate-v0-\d+", copies[0].name)
    copy_tables = _tables(copies[0])
    assert "legacy_marker" in copy_tables and not any(t.startswith("rr_") for t in copy_tables)
    assert "legacy_marker" in _tables(path) and "rr_projects" in _tables(path)


def test_fresh_db_has_no_pre_migrate_copy(risk_store, tmp_path):
    assert not list(tmp_path.glob("risk_review.db.pre-migrate-*"))


def test_user_version_above_code_fails(tmp_path):
    path = tmp_path / "future.db"
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version = 99")
    con.commit()
    con.close()

    store = RiskStore(path)
    store.open()
    with pytest.raises(AppError) as exc:
        store.migrate()
    assert exc.value.code == "E300"
    store.close()


def test_every_rr_table_has_owner_sub_or_is_global(risk_store, tmp_path):
    """소유권 규약(§5.2.1) — owner_sub 가 없는 표는 전역 어휘·통계 표뿐이다."""
    db_path = tmp_path / "risk_review.db"
    without = {t for t in DDL_TABLES if "owner_sub" not in _columns(db_path, t)}
    assert without == {"rr_dim_vocab", "rr_delta_priors", "rr_rules", "rr_metrics"}
    assert {"id", "code", "character_status"} <= _columns(db_path, "rr_projects")
    assert {"call_id", "job_id", "snapshot_id", "seq", "channel", "tool"} <= _columns(db_path, "rr_snapshot_calls")


def test_v1_carries_the_plan_column_additions(risk_store, tmp_path):
    """§5.2.2 개정이 기존 표에 더한 열 — 표 8개 신설과 함께 이 패스가 닫아야 할 격차다."""
    db_path = tmp_path / "risk_review.db"
    assert {"classification", "lifecycle", "corpus_excluded", "status", "purged_at", "merged_into",
            "mcp_visibility", "product_code", "product_refs_json",
            "predecessor_product_code"} <= _columns(db_path, "rr_projects")
    assert {"degraded_json", "primary_source", "capture_partial", "app_versions_json",
            "job_id"} <= _columns(db_path, "rr_snapshots")
    assert {"contract_ok", "contract_missing_json", "reused_from_call_id"} <= _columns(db_path, "rr_snapshot_calls")
    assert {"origin", "author_sub", "requirement_ref", "status_source",
            "recall_eligible"} <= _columns(db_path, "rr_findings")
    assert {"status_source", "human_n", "needs_review_json", "rejected",
            "family_key"} <= _columns(db_path, "rr_registry")
    assert {"status_source", "decided_by", "decided_at"} <= _columns(db_path, "rr_coverage")
    assert {"state_by", "state_at", "credential_email"} <= _columns(db_path, "rr_jobs")
    assert {"brief_gz", "brief_hash", "brief_item_hashes_json", "brief_token_hash",
            "brief_token_exp"} <= _columns(db_path, "rr_panels")


def test_credential_value_lives_only_in_portal_pat_enc(risk_store, tmp_path):
    """등록 값은 BLOB 열 하나에만 있고 get_credential 이 문자열로 되돌린다 — 복호는 저장소 밖이다(plan §8.2.7)."""
    pat = "fake.portal.pat"  # 테스트용 가짜 값(저장소는 값을 해석하지 않는다).
    risk_store.upsert_credential("bob@example.com", pat, "u-bob", "bob@example.com", '["cae"]', 1893456000,
                                 pat_scopes_json='["read"]', pat_jti="jti-1")
    row = risk_store.query_one(
        "SELECT portal_pat_enc, pat_scopes_json, pat_jti, revoked_at FROM _user_credentials WHERE owner_sub = ?",
        ("bob@example.com",))
    assert isinstance(row["portal_pat_enc"], bytes) and row["portal_pat_enc"] == pat.encode()
    assert row["pat_scopes_json"] == '["read"]' and row["pat_jti"] == "jti-1" and row["revoked_at"] is None

    got = risk_store.get_credential("bob@example.com")
    assert got["portal_pat"] == pat and "portal_pat_enc" not in got
    assert got["pat_scopes_json"] == '["read"]' and got["revoked_seen_at"] is None
    assert risk_store.delete_credential("bob@example.com") == 1
    assert risk_store.get_credential("bob@example.com") is None


# ---------------------------------------------------------------- 이행 규약과 안전 묶음(WP5a R3 · 반대 검토 X2-01·X2-02)
# 한 번 나간 버전의 DDL 은 고치지 않는다 — cae00 은 그 버전을 이미 적용했고 다시 돌리지 않는다(WP5a 3.2.1 마지막 규약).
# 새 버전을 더하면 그 커밋이 여기에 해시를 같이 적는다(적지 않으면 아래 시험이 붉다).
# 허용 연산(CREATE · ADD COLUMN · CREATE INDEX) 밖의 단 하나 — v5 의 rr_cluster_alias 다시 짓기(소유자별 열쇠, 조합 검토 M7 · D-52).
# 새 표 → 옛 행 옮기기 → 옛 표 지우기 → 이름 돌려주기가 한 판에 하나씩 있어야 하고 그 밖의 문장은 예외가 아니다.
REBUILD_STATEMENTS = {5: ("CREATE TABLE RR_CLUSTER_ALIAS__V5 (", "INSERT INTO RR_CLUSTER_ALIAS__V5(",
                          "DROP TABLE RR_CLUSTER_ALIAS;", "ALTER TABLE RR_CLUSTER_ALIAS__V5 RENAME TO RR_CLUSTER_ALIAS;")}
PUSHED_DDL_SHA256 = {
    1: "95298128f33e533a21a9bbdfb4aab46a9f0af096585f1e5932cc035887e09492",
    2: "162c36361ed98a7fb6d8cc195ab0e1c0fabe1ef448ec7e785f2311e2843bfea5",
    3: "a20f49f302e0c92292d7792a9a990b4d8c809b1f3eb0dce9b609bb0879b35e39",
    # v4 — 리스크 심사 재설계 M2(dev 배선 리허설 통과 뒤 2026-10-12 push). 이제 고치지 않는다 — 바꿀 것은 v5 로.
    4: "f44b1630c19df06f0929485782c55253edf8a765858c1c30a824cb31b119c0b5",
    # v5 는 2026-10-15 main 에 올라 굳었다(재설계 M3 단계 D 리허설 a27e569 통과 뒤) — 블록을 고치지 않는다. 바꿀 것은 v6 에 넣는다.
    5: "25350889b546df9140150e8b55c7f1d1ebbe701fbf6e46ee91897db75fb89b13",
    # v6 은 2026-11-02 main 에 올라 굳었다(과제 인사이트 그래프 M2b — rr_projects.sp_task 와 색인) — 블록을 고치지 않는다. 바꿀 것은 v7 에 넣는다
    # (재설계 M4 의 rr_reports.ra_* 는 v9 — v7 은 F2 가, v8 은 판정표 원장이 먼저 썼다).
    6: "339620c3fedb4d8e000ff87ecd9789f078a2a65c669edb45aa03723fb410e791",
    # v7 은 2026-11-02 main 에 올라 굳었다(F2 단면 자리 찾기 — rr_board_transforms · rr_findings / rr_registry.location_json) — 블록을 고치지
    # 않는다. 바꿀 것은 v8 에 넣는다(재설계 M4 의 ra_* 는 v9 — context-notes R-3).
    7: "1fc7eadfdaa4f509c8a150669d3d735869110bbf14939e417a9364c6016bd646",
    # v8 — 판정표 원장(HWAXPortal docs/request-1117 RK-01 ~ RK-05). 판을 더하는 커밋이 해시를 같이 적는다 — main 에 오르는 날 굳고 그 뒤로는 고치지
    # 않는다. 바꿀 것은 v9 에 넣는다(재설계 M4 의 rr_reports.ra_* 도 v9).
    8: "8bc7b692591776f474116e485ebfd06354a2be0996ee1c0ad8951357bd88cf31",
    # v9 — 종합 보고서 판을 RA 초안으로 보낸 기록(rr_reports.ra_* 아홉 칸 — 사용자 결정 2026-11-21, docs/ra-report-draft.md). 판을 더하는 커밋이
    # 해시를 같이 적는다 — main 에 오르는 날 굳고 그 뒤로는 고치지 않는다. 바꿀 것은 v10 에 넣는다.
    9: "f7a5b33b90e365bc3022428091ab4021c82e8b6f0ef6c36803feb25676babcee",
}
SHARED_TABLES = {"rr_dim_vocab", "rr_delta_priors", "rr_rules", "rr_metrics"}


def _ddl_sha(statements) -> str:
    import hashlib

    return hashlib.sha256("\n".join(statements).encode("utf-8")).hexdigest()


def test_every_version_keeps_the_ddl_it_shipped_with():
    assert {v: _ddl_sha(s) for v, s in MIGRATIONS} == PUSHED_DDL_SHA256


def test_every_table_of_every_version_follows_the_conventions(risk_store, tmp_path):
    """전 버전의 rr_ 표 — owner_sub 가 있거나 공용 표 넷 · 박스 지역 표(반출 제외) 중 하나 · 전부 PK · v1 뒤에 더한 표에는
    CHECK 가 없다. 박스 지역 표는 정말로 owner_sub 가 없고 반출 표 목록에 들지 않는다(면제가 넓어지지 않게)."""
    db_path = tmp_path / "risk_review.db"
    created = {v: re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(s)) for v, s in MIGRATIONS}
    tables = [t for names in created.values() for t in names]
    assert tables and len(tables) == len(set(tables))
    assert LOCAL_ONLY_TABLES and LOCAL_ONLY_TABLES <= set(tables) and not LOCAL_ONLY_TABLES & SHARED_TABLES
    con = sqlite3.connect(db_path)
    try:
        for table in tables:
            info = con.execute(f"PRAGMA table_info({table})").fetchall()
            cols = {row[1] for row in info}
            assert any(row[5] for row in info), f"{table} 에 PK 가 없다 — 들여오기가 500 이다"
            assert table in SHARED_TABLES or table in LOCAL_ONLY_TABLES or "owner_sub" in cols, table
            if table in LOCAL_ONLY_TABLES:
                assert "owner_sub" not in cols and table not in TABLE_ORDER, table
            else:
                assert table in TABLE_ORDER, f"{table} 이 반출 표 목록에 없다"
    finally:
        con.close()
    for version, statements in MIGRATIONS[1:]:
        assert not any("CHECK(" in s.upper().replace(" ", "") for s in statements), (
            f"v{version} — 어휘 열에 CHECK 를 걸면 어휘 확장이 허용 연산 밖이 된다")


def _v_next(monkeypatch, *statements: str) -> int:
    """코드에 아직 없는 다음 버전을 시험 안에서만 물린다."""
    from app import risk_store as store_module

    nxt = LATEST + 1
    monkeypatch.setattr(store_module, "MIGRATIONS", [*MIGRATIONS, (nxt, list(statements))])
    return nxt


def _latest_db(path) -> None:
    store = RiskStore(path)
    store.open()
    store.migrate()
    store.execute("INSERT INTO rr_projects(id, owner_sub, code, name, created_at, updated_at)"
                  " VALUES ('P1','u','F7','F7',1,1)")
    store.close()


def test_a_failing_migration_retried_leaves_one_copy(tmp_path, monkeypatch):
    """허브는 헬스가 안 오면 45초마다 다시 띄운다 — 실패하는 이행을 세 번 돌려도 사본은 하나다(X2-01)."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    _latest_db(db)
    _v_next(monkeypatch, "ALTER TABLE rr_no_such_table ADD COLUMN x TEXT")
    clock = iter(range(1_800_000_000, 1_800_100_000, 45))           # 다시 띄울 때마다 45초가 흐른다
    monkeypatch.setattr(store_module.time, "time", lambda: float(next(clock)))
    for _ in range(3):
        store = RiskStore(db)
        store.open()
        with pytest.raises(AppError) as exc:
            store.migrate()
        assert exc.value.code == "E300" and f"v{LATEST + 1}" in exc.value.message
        assert store.schema_version() == LATEST
        store.close()
    copies = sorted(p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*"))
    assert len(copies) == 1 and re.fullmatch(rf"risk_review\.db\.pre-migrate-v{LATEST}-\d+", copies[0]), copies


def test_a_db_changed_since_its_copy_gets_a_new_copy(tmp_path, monkeypatch):
    """같은 출발 버전이어도 그 뒤에 쓴 것이 있으면 옛 사본으로 대신하지 않는다(되돌린 DB 위에서 다시 오르는 경우)."""
    import os

    db = tmp_path / "risk_review.db"
    _latest_db(db)
    stale = tmp_path / f"risk_review.db.pre-migrate-v{LATEST}-1000"
    stale.write_bytes(b"older")
    os.utime(stale, ns=(1_000_000_000, 1_000_000_000))
    _v_next(monkeypatch, "ALTER TABLE rr_panels ADD COLUMN probe_x TEXT")
    store = RiskStore(db)
    store.open()
    try:
        assert store.migrate() == LATEST + 1
    finally:
        store.close()
    copies = sorted(tmp_path.glob(f"risk_review.db.pre-migrate-v{LATEST}-*"))
    assert len(copies) == 2 and stale in copies
    fresh = next(p for p in copies if p != stale)
    con = sqlite3.connect(fresh)
    try:
        assert con.execute("SELECT COUNT(*) FROM rr_projects").fetchone()[0] == 1
        assert con.execute("PRAGMA user_version").fetchone()[0] == LATEST
    finally:
        con.close()


def test_two_stores_raising_one_db_at_once_both_succeed_with_one_copy(tmp_path, monkeypatch):
    """겹쳐 뜬 둘째 프로세스가 같은 이행을 다시 돌리지 않는다 — ADD COLUMN 은 두 번 돌면 죽는다(X2-02)."""
    import threading
    import time as time_module

    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    _latest_db(db)
    nxt = _v_next(monkeypatch, "ALTER TABLE rr_panels ADD COLUMN probe_y TEXT")
    real_copy = store_module.shutil.copy2
    first_copy_started = threading.Event()

    def slow_copy(src, dst, *args, **kwargs):           # 첫째가 사본을 뜨는 동안 둘째가 들어온다.
        first_copy_started.set()
        time_module.sleep(0.5)
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(store_module.shutil, "copy2", slow_copy)
    results: dict[str, object] = {}

    def run(name: str) -> None:
        store = RiskStore(db)
        store.open()
        try:
            results[name] = store.migrate()
        except Exception as exc:  # noqa: BLE001 — 실패를 결과로 모은다.
            results[name] = exc
        finally:
            store.close()

    first = threading.Thread(target=run, args=("first",))
    first.start()
    assert first_copy_started.wait(5)
    second = threading.Thread(target=run, args=("second",))
    second.start()
    first.join(10)
    second.join(10)
    assert results == {"first": nxt, "second": nxt}
    assert len(list(tmp_path.glob("risk_review.db.pre-migrate-*"))) == 1
    assert "probe_y" in _columns(db, "rr_panels")


def test_prune_keeps_the_newest_two_of_each_kind(tmp_path):
    from app.risk_store import prune_backups

    db = tmp_path / "risk_review.db"
    db.write_bytes(b"live")
    names = [f"risk_review.db.pre-migrate-v1-{ts}" for ts in (100, 300, 200)]
    names += ["risk_review.db.pre-migrate-50"]                      # 옛 이름(출발 버전 없음)도 같은 갈래다
    names += [f"risk_review.db.pre-merge-{ts}" for ts in ("20260901-000000Z", "20261001-000000Z", "20260915-000000Z")]
    names += ["risk_review.db.pre-migrate-v1-400.tmp", "other.db.pre-merge-20200101-000000Z"]
    for name in names:
        (tmp_path / name).write_bytes(b"x")
    removed = prune_backups(db)
    left = sorted(p.name for p in tmp_path.iterdir() if p.name != "risk_review.db")
    assert left == ["other.db.pre-merge-20200101-000000Z",
                    "risk_review.db.pre-merge-20260915-000000Z", "risk_review.db.pre-merge-20261001-000000Z",
                    "risk_review.db.pre-migrate-v1-200", "risk_review.db.pre-migrate-v1-300"]
    assert sorted(removed) == sorted(set(names) - set(left))


def test_prune_does_not_remove_a_copy_of_the_version_being_raised(tmp_path):
    from app.risk_store import prune_backups

    db = tmp_path / "risk_review.db"
    db.write_bytes(b"live")
    for name in ("risk_review.db.pre-migrate-v2-10", "risk_review.db.pre-migrate-v3-20",
                 "risk_review.db.pre-migrate-v3-30"):
        (tmp_path / name).write_bytes(b"x")
    prune_backups(db, protect_version=2)
    assert sorted(p.name for p in tmp_path.glob("*.pre-migrate-*")) == [
        "risk_review.db.pre-migrate-v2-10", "risk_review.db.pre-migrate-v3-20", "risk_review.db.pre-migrate-v3-30"]


def test_no_room_for_the_copy_stops_before_raising(tmp_path, monkeypatch):
    """사본을 뜰 자리가 없으면 복사도 이행도 하지 않고 사유를 말하며 멈춘다 — 반쯤 쓴 사본을 남기지 않는다."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    _latest_db(db)
    _v_next(monkeypatch, "ALTER TABLE rr_panels ADD COLUMN probe_z TEXT")
    monkeypatch.setattr(store_module.shutil, "disk_usage",
                        lambda _path: store_module.shutil._ntuple_diskusage(10**9, 10**9 - 10, 10))
    store = RiskStore(db)
    store.open()
    try:
        with pytest.raises(AppError) as exc:
            store.migrate()
        assert exc.value.code == "E300" and "여유" in exc.value.message
        assert store.schema_version() == LATEST
    finally:
        store.close()
    assert not list(tmp_path.glob("risk_review.db.pre-migrate-*"))


def test_v3_is_the_three_panel_result_columns_and_a_v2_db_rises_to_it(tmp_path):
    """v3 는 rr_panels 의 세 열뿐이다(PLAN 4절 C-2) — 행이 든 v2 DB 가 옛 행을 그대로 둔 채 오르고, 출발 버전 사본이 하나 남는다."""
    from app import risk_store as store_module

    assert [v for v, _ in MIGRATIONS][:3] == [1, 2, 3]
    assert MIGRATIONS[2][1] == [s for s in MIGRATIONS[2][1] if s.upper().startswith("ALTER TABLE RR_PANELS ADD COLUMN")]
    db = tmp_path / "risk_review.db"
    v2 = RiskStore(db)
    v2.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:2]
        assert v2.migrate() == 2
        v2.execute("INSERT INTO rr_projects(id, owner_sub, code, name, created_at, updated_at)"
                   " VALUES ('P1','u','F7','F7',1,1)")
    finally:
        store_module.MIGRATIONS = original
        v2.close()
    assert "result_gz" not in _columns(db, "rr_panels")

    v3 = RiskStore(db)
    v3.open()
    try:
        store_module.MIGRATIONS = original[:3]
        assert v3.migrate() == 3
        assert v3.query_one("SELECT COUNT(*) AS n FROM rr_projects")["n"] == 1
    finally:
        store_module.MIGRATIONS = original
        v3.close()
    assert {"result_gz", "result_hash", "result_saved_at"} <= _columns(db, "rr_panels")
    copies = [p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*")]
    assert len(copies) == 1 and copies[0].startswith("risk_review.db.pre-migrate-v2-")


# ---------------------------------------------------------------- v4 — 재설계 M2 의 한 블록(M2.md 5절 #2)
# 열 이름은 걸음 계획(m2-wp2 걸음 3 · m2-wp3b S1)의 것이다. 바꾸면 C2 의 생산자·소비자가 함께 바뀌어야 하므로 여기에 못 박는다.
# cq_chars 는 걸음 계획의 열 목록에 없지만 '반출은 cq 를 200자로 줄이고 원래 길이를 적는다' 가 들여온 박스에 남으려면
# 열이 있어야 한다(없으면 들여오기가 모르는 열로 422 다).
V4_COLUMNS = {
    "rr_unit_builds": {
        "target_key", "rev", "owner_sub", "status", "builder_version", "input_hash", "source_hash", "caps_json",
        "blocked_by", "stats_json", "invariants_json", "unit_ids_json", "reason", "error", "built_by", "built_at"},
    "rr_units": {
        "target_key", "unit_id", "owner_sub", "project_id", "rev_first", "kind", "reviewable", "scope_key", "title",
        "digest", "unit_hash", "cids_json", "n_changes", "n_parts", "context_json", "flags_json", "lines_gz",
        "summary_gz", "summary_sha", "summary_chars", "evidence_gz", "evidence_sha", "evidence_chars",
        "evidence_status", "evidence_json", "builder_version", "created_at"},
    "rr_expert_reports": {
        "target_key", "agent_key", "owner_sub", "domain", "rank_in_domain", "tier", "review_order", "review_id",
        "state", "lease_owner", "claimed_at", "run_id", "not_before", "pack_hash", "pack_status", "pack_error",
        "pack_attempts", "pack_frozen_at", "card_basis", "plan_json", "limits_rev", "sweep_state", "sweep_json",
        "cells_total", "report_gz", "report_hash", "report_bytes", "summary_md", "revision", "opinion_id",
        "findings_n", "coverage_status", "model", "prompt_rev", "norm_rev", "verify_rev", "stats_json", "error",
        "finalized_at", "created_at", "updated_at"},
    "rr_review_cells": {
        "target_key", "unit_id", "agent_key", "owner_sub", "domain", "unit_seq", "state", "route", "route_forced",
        "route_json", "basis", "run_id", "lease_owner", "heartbeat_at", "priority", "tries", "charged",
        "infra_streak", "not_before", "error_code", "error_class", "error", "knob", "credential_kind", "model",
        "llm_calls", "tokens_in", "tokens_out", "elapsed_ms", "truncated", "rows_expected", "rows_missing", "stamp",
        "soft_over", "cards_expected", "cards_judged", "n_fail", "n_warning", "n_ok", "n_na", "n_undetermined",
        "n_disputed", "n_flipped", "n_offcard", "offcard_state", "offcard_capped", "quote_ok", "quote_n", "refs_ok",
        "refs_n", "bg_full_n", "bg_title_only_n", "unit_hash", "pack_hash", "input_hash", "prompt_rev",
        "verify_rev", "extras_json", "mechs_json", "handoffs_json", "sample_json", "status_source", "decided_by",
        "decided_at", "decide_note", "reopened_n", "started_at", "finished_at", "created_at", "updated_at"},
    "rr_card_verdicts": {
        "target_key", "unit_id", "agent_key", "record_id", "variant", "owner_sub", "alias", "card_id", "section_id",
        "text_sha", "applies", "judgement", "cq", "cq_chars", "lines_json", "refs_json", "why", "need", "sev",
        "mech", "mech_free", "path", "check_kind", "check_text", "conds_json", "checks_json", "quote_ok", "refs_ok",
        "check_disagree", "grade", "is_effective", "agree", "split", "revised_from", "deck_id", "call_id",
        "created_at", "updated_at"},
    "rr_card_packs": {
        "agent_key", "pack_key", "pack_hash", "norm_rev", "role_sha", "cards_total", "checkable_n", "chars_total",
        "unrenderable_n", "manifest_json", "pack_gz", "source", "fetched_at"},
    "rr_review_calls": {
        "call_id", "target_key", "agent_key", "unit_id", "owner_sub", "run_id", "kind", "variant", "deck_id",
        "page_no", "seq", "state", "outcome_class", "cards_json", "request_hash", "input_sha", "prompt_chars",
        "tokens_in", "tokens_out", "output_truncated", "finish_reason", "soft_over", "attempts", "queued_ms",
        "llm_ms", "rows_expected", "rows_missing", "bad_lines", "stamp", "dropped_over_cap", "bg_dropped", "model",
        "prompt_rev", "norm_rev", "limits_rev", "credential_kind", "result_gz", "result_sha256", "quality_json",
        "error_code", "error_infra", "error_retryable", "error", "started_at", "duration_ms"},
}
V4_PRIMARY_KEYS = {
    "rr_unit_builds": ["target_key", "rev"], "rr_units": ["target_key", "unit_id"],
    "rr_expert_reports": ["target_key", "agent_key"], "rr_review_cells": ["target_key", "unit_id", "agent_key"],
    "rr_card_verdicts": ["target_key", "unit_id", "agent_key", "record_id", "variant"],
    "rr_card_packs": ["agent_key", "pack_key"], "rr_review_calls": ["call_id"],
}
# rr_claim_refs.quote_chars 는 cq_chars 와 같은 까닭이다 — 반출이 card: 인용을 200자로 줄일 때 원래 길이를 적을 자리(M2.md 5절 #18).
V4_ADDED_COLUMNS = {"rr_targets": {"flow"}, "rr_jobs": {"mode", "hold_code", "hold_until", "hold_n"},
                    "rr_findings": {"unit_id", "source_kind", "source_id", "agent_key"}, "rr_claim_refs": {"quote_chars"}}
V4_INDEXES = {
    "ix_rr_expert_reports_state": ("rr_expert_reports", ["target_key", "state", "review_order"]),
    "ix_rr_expert_reports_review": ("rr_expert_reports", ["review_id"]),
    "ix_rr_cells_state": ("rr_review_cells", ["target_key", "state"]),
    "ix_rr_cells_agent": ("rr_review_cells", ["target_key", "agent_key", "unit_seq"]),
    "ix_rr_verdicts_eff": ("rr_card_verdicts", ["target_key", "agent_key", "is_effective", "judgement"]),
    "ix_rr_verdicts_unit": ("rr_card_verdicts", ["target_key", "unit_id", "is_effective"]),
    "ix_rr_review_calls_cell": ("rr_review_calls", ["target_key", "agent_key", "unit_id", "started_at"]),
    "ix_rr_review_calls_run": ("rr_review_calls", ["run_id", "started_at"]),
}


def test_v4_is_the_m2_block_with_the_step_plans_column_names(risk_store, tmp_path):
    """v4 하나에 단위 표 둘 · 셀 원장 표 다섯 · rr_targets.flow · rr_jobs 열 넷 · rr_findings 열 넷이 다 있고 그 밖은 없다.
    rr_roster.input_gaps_json 은 v4 가 아니다(M3 의 v5)."""
    assert [v for v, _ in MIGRATIONS][:4] == [1, 2, 3, 4]
    v4 = MIGRATIONS[3][1]
    assert set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(v4))) == V4_TABLES == set(V4_COLUMNS)
    altered: dict[str, set[str]] = {}
    for sql in v4:
        hit = re.match(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", sql)
        if hit:
            altered.setdefault(hit.group(1), set()).add(hit.group(2))
    assert altered == V4_ADDED_COLUMNS
    assert set(re.findall(r"CREATE INDEX IF NOT EXISTS (\w+)", "\n".join(v4))) == set(V4_INDEXES)

    db = tmp_path / "risk_review.db"
    for table, cols in V4_COLUMNS.items():
        assert _columns(db, table) == cols, table
    con = sqlite3.connect(db)
    try:
        for table, keys in V4_PRIMARY_KEYS.items():
            info = con.execute(f"PRAGMA table_info({table})").fetchall()
            assert [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])] == keys, table
        for name, (table, cols) in V4_INDEXES.items():
            assert [r[2] for r in con.execute(f"PRAGMA index_info({name})").fetchall()] == cols, name
            assert con.execute("SELECT tbl_name FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0] == table
    finally:
        con.close()
    for table, cols in V4_ADDED_COLUMNS.items():
        assert cols <= _columns(db, table)
    assert "input_gaps_json" not in _columns(db, "rr_roster")


def test_a_v3_db_rises_to_v4_once_with_one_v3_copy(tmp_path):
    """행이 든 v3 DB 가 옛 행을 그대로 둔 채 v4 로 오르고 출발 버전 사본(pre-migrate-v3-*) 하나만 남는다. 두 번째 기동은
    아무것도 하지 않는다. 실제 패널 결과가 든 v3 원장은 tests/rr/test_v4_upgrade.py 가 본다."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    v3 = RiskStore(db)
    v3.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:3]
        assert v3.migrate() == 3
        v3.execute("INSERT INTO rr_projects(id, owner_sub, code, name, created_at, updated_at)"
                   " VALUES ('P1','u','F7','F7',1,1)")
    finally:
        store_module.MIGRATIONS = original
        v3.close()
    assert not V4_TABLES & _tables(db) and "flow" not in _columns(db, "rr_targets")

    for _ in range(2):
        store = RiskStore(db)
        store.open()
        try:
            store_module.MIGRATIONS = original[:4]
            assert store.migrate() == 4
            assert store.query_one("SELECT COUNT(*) AS n FROM rr_projects")["n"] == 1
        finally:
            store_module.MIGRATIONS = original
            store.close()
        copies = [p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*")]
        assert len(copies) == 1 and copies[0].startswith("risk_review.db.pre-migrate-v3-"), copies
    assert V4_TABLES <= _tables(db) and "flow" in _columns(db, "rr_targets")
    con = sqlite3.connect(tmp_path / copies[0])
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        con.close()


# ---------------------------------------------------------------- v5 — 재설계 M3 의 한 블록(M3.md 4.2)
# 열 이름은 M3.md 4.2 의 DDL 그대로다(셀 꾸러미 C3-1 의 rr_unit_live 문장 포함). 바꾸면 쟁점·종합·셀 걸음의 생산자·소비자가 함께
# 바뀌어야 하므로 여기에 못 박는다 — 단계 D 리허설이 표 모양을 바꾸라고 하면 블록 주인(S3-1)이 블록과 이 표를 같이 고친다.
V5_COLUMNS = {
    "rr_issues": {
        "issue_id", "target_key", "owner_sub", "anchor_cluster_key", "unit_id", "types_json", "p_class", "priority",
        "rank", "basis_json", "basis_hash", "seats_json", "state", "state_reason", "outcome", "outcome_json",
        "panel_id", "attempts", "charged", "selected_round", "cells_hash", "reraised_json", "status_source",
        "decided_by", "decided_at", "reason", "created_at", "updated_at"},
    "rr_summaries": {
        "summary_id", "target_key", "owner_sub", "scope_kind", "scope_key", "input_hash", "input_chars", "n_rows",
        "state", "state_reason", "output_json", "checks_json", "attempts", "charged", "infra_streak", "not_before",
        "run_id", "call_id", "model", "prompt_rev", "error_code", "error", "created_at", "finished_at", "updated_at"},
    "rr_reports": {
        "report_uid", "target_key", "owner_sub", "version_no", "trigger", "flow", "level", "level_label",
        "narrative_state", "title", "counts_json", "closure_hash", "cells_hash", "registry_hash", "summary_ids_json",
        "pages_gz", "pages_n", "content_hash", "created_at"},
    "rr_close_acks": {
        "target_key", "item", "ack_at", "owner_sub", "ack_by", "ack_reason", "basis_n", "basis_hash", "revoked_by",
        "revoked_at"},
    "rr_unit_live": {
        "target_key", "unit_id", "owner_sub", "status", "plan_json", "lines_gz", "live_sha", "live_chars",
        "credential_kind", "credential_email", "gaps_json", "attempts", "not_before", "frozen_at", "created_at",
        "updated_at"},
}
V5_PRIMARY_KEYS = {"rr_issues": ["issue_id"], "rr_summaries": ["summary_id"], "rr_reports": ["report_uid"],
                   "rr_close_acks": ["target_key", "item", "ack_at"], "rr_unit_live": ["target_key", "unit_id"]}
V5_ADDED_COLUMNS = {
    "rr_jobs": {"chain_json"}, "rr_panels": {"kind", "issue_id"},
    "rr_registry": {"support_experts", "support_domains", "support_units", "support_verified", "attention", "issue_id",
                    "issue_state"},
    "rr_targets": {"level_label", "closure_json", "closure_at"}}
# 이름 → (표, 열, 유일한가)
V5_INDEXES = {
    "ix_rr_panels_kind": ("rr_panels", ["target_key", "kind", "status"], False),
    "ix_rr_registry_attention": ("rr_registry", ["target_key", "attention", "priority"], False),
    "ux_rr_issues_anchor": ("rr_issues", ["target_key", "anchor_cluster_key"], True),
    "ix_rr_issues_state": ("rr_issues", ["target_key", "state", "rank"], False),
    "ix_rr_summaries_scope": ("rr_summaries", ["target_key", "scope_kind", "scope_key", "created_at"], False),
    "ix_rr_cluster_alias_owner_new": ("rr_cluster_alias", ["owner_sub", "new_cluster_key"], False),
}
# 넣지 않기로 한 것(M3.md 4.2 끝 · 5절 #43) — 다른 걸음이 슬쩍 더하면 계약 밖이다.
V5_LEFT_OUT = {"rr_roster": {"input_gaps_json"}, "rr_review_cells": {"input_gap_json", "route_det", "route_llm",
                                                                      "audit_kind", "audit_result"},
               "rr_reports": {"ra_entity_id", "ra_report_id"}, "rr_summaries": {"n_rows_omitted"}}
# v9 가 rr_reports 에 더한 칸(RA 초안 기록 — 사용자 결정 2026-11-21). 앞 판의 시험은 이 칸을 뺀 모양을 본다(v5 가 넣지 않기로 했던
# ra_report_id 는 v9 가 제 판에서 더했다 — 앞 판의 블록이 바뀐 것이 아니다).
V9_REPORT_COLUMNS = {"ra_state", "ra_report_id", "ra_url", "ra_pages_sent", "ra_pages_total", "ra_template", "ra_by", "ra_at",
                     "ra_error"}
LATER_COLUMNS = {"rr_reports": V9_REPORT_COLUMNS}


def test_v5_is_the_m3_block_with_the_contract_column_names(risk_store, tmp_path):
    """v5 하나에 새 표 다섯 · 새 열 열셋(rr_jobs 1 · rr_panels 2 · rr_registry 7 · rr_targets 3) · 새 색인 여섯과 rr_cluster_alias 의
    소유자별 다시 짓기(열쇠 (owner_sub, old_cluster_key) — 조합 검토 M7)가 있고 그 밖은 없다. rr_panels.kind 는 NOT NULL DEFAULT
    'coverage' 라 옛 패널 행이 coverage 로 읽힌다. 넣지 않기로 한 열·표는 없다."""
    assert [v for v, _ in MIGRATIONS][:5] == [1, 2, 3, 4, 5]
    v5 = MIGRATIONS[4][1]
    assert set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(v5))) == V5_TABLES == set(V5_COLUMNS)
    altered: dict[str, set[str]] = {}
    for sql in v5:
        hit = re.match(r"ALTER TABLE (\w+) ADD COLUMN (\w+)", sql)
        if hit:
            altered.setdefault(hit.group(1), set()).add(hit.group(2))
    assert altered == V5_ADDED_COLUMNS and sum(len(c) for c in altered.values()) == 13
    assert set(re.findall(r"CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)", "\n".join(v5))) == set(V5_INDEXES)
    assert not {"rr_cell_audits", "rr_post_runs"} & set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)",
                                                                    "\n".join(s for _, ss in MIGRATIONS for s in ss)))

    db = tmp_path / "risk_review.db"
    for table, cols in V5_COLUMNS.items():
        assert _columns(db, table) - LATER_COLUMNS.get(table, set()) == cols, table
    con = sqlite3.connect(db)
    try:
        for table, keys in V5_PRIMARY_KEYS.items():
            info = con.execute(f"PRAGMA table_info({table})").fetchall()
            assert [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])] == keys, table
        for name, (table, cols, unique) in V5_INDEXES.items():
            assert [r[2] for r in con.execute(f"PRAGMA index_info({name})").fetchall()] == cols, name
            assert con.execute("SELECT tbl_name FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0] == table
            assert {r[1]: r[2] for r in con.execute(f"PRAGMA index_list({table})")}[name] == int(unique), name
        # rr_reports 의 판 번호는 대상 안에서 하나다(UNIQUE(target_key, version_no)).
        assert any(r[2] == 1 and [c[2] for c in con.execute(f"PRAGMA index_info({r[1]})")] == ["target_key", "version_no"]
                   for r in con.execute("PRAGMA index_list(rr_reports)")), "rr_reports 의 판 번호 유일 제약이 없다"
        alias = con.execute("PRAGMA table_info(rr_cluster_alias)").fetchall()
        assert [r[1] for r in sorted((r for r in alias if r[5]), key=lambda r: r[5])] == ["owner_sub", "old_cluster_key"]
        kind = next(r for r in con.execute("PRAGMA table_info(rr_panels)") if r[1] == "kind")
        assert (kind[3], kind[4]) == (1, "'coverage'")                    # NOT NULL · 기본값
    finally:
        con.close()
    for table, cols in V5_ADDED_COLUMNS.items():
        assert cols <= _columns(db, table)
    for table, cols in V5_LEFT_OUT.items():
        assert not cols & (_columns(db, table) - LATER_COLUMNS.get(table, set())), table
    assert not any("ADD COLUMN ra_" in sql or " ra_report_id" in sql for sql in v5)
    # rr_jobs.mode 의 넓힌 어휘는 굳은 v4 주석 대신 러너 상수에 있다(M3.md 4.1) — NULL 은 panels 로 읽힌다.
    from app import runner

    assert runner.JOB_MODES == ("panels", "reviews", "issues", "synth")
    assert "COALESCE(mode, 'panels')" in runner.PANEL_JOBS_SQL


def test_v5_moves_the_v4_cluster_aliases_to_their_owners(tmp_path):
    """조합 검토 M7 — v4 원장의 별칭 행은 v5 다시 짓기에서 값 그대로 그 owner_sub 의 별칭으로 옮겨진다(철회 표기 포함). 그 뒤 열쇠는
    (owner_sub, old_cluster_key) 라 다른 소유자가 같은 옛 키에 제 별칭을 세울 수 있고, 같은 소유자는 두 번 세우지 못한다."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    cols = ("old_cluster_key, new_cluster_key, owner_sub, reason, evidence_json, decided_by, decided_at, revoked_by,"
            " revoked_at")
    rows = [("ck:a", "ck:b", "alice@x", "cluster_merge", "{}", "alice@x", 1, None, None),
            ("ck:c", "ck:d", "bob@x", "taxonomy_major", '{"by":"code"}', "bob@x", 2, "bob@x", 3)]
    v4 = RiskStore(db)
    v4.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:4]
        assert v4.migrate() == 4
        for row in rows:
            v4.execute(f"INSERT INTO rr_cluster_alias({cols}) VALUES (?,?,?,?,?,?,?,?,?)", row)
    finally:
        store_module.MIGRATIONS = original
        v4.close()
    store = RiskStore(db)
    store.open()
    try:
        assert store.migrate() == LATEST
        assert [tuple(r) for r in store.query(f"SELECT {cols} FROM rr_cluster_alias ORDER BY rowid")] == rows

        def added(owner: str) -> bool:
            try:
                store.execute(f"INSERT INTO rr_cluster_alias({cols}) VALUES ('ck:a','ck:z',?,'cluster_merge','{{}}',?,4,NULL,NULL)",
                              (owner, owner))
            except sqlite3.IntegrityError:
                return False
            return True

        assert (added("bob@x"), added("alice@x")) == (True, False)
    finally:
        store.close()


def test_a_v4_db_rises_to_v5_once_with_one_v4_copy(tmp_path):
    """행이 든 v4 DB 가 옛 행을 그대로 둔 채 v5 로 오르고 출발 버전 사본(pre-migrate-v4-*) 하나만 남는다. 두 번째 기동은
    아무것도 하지 않는다. 옛 패널 행의 kind 는 coverage, 옛 행의 새 열은 비어 있다. M2 검토 루프가 채운 v4 원장은
    tests/rr/test_v5_upgrade.py 가 본다."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    v4 = RiskStore(db)
    v4.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:4]
        assert v4.migrate() == 4
        v4.execute("INSERT INTO rr_projects(id, owner_sub, code, name, created_at, updated_at)"
                   " VALUES ('P1','u','F7','F7',1,1)")
    finally:
        store_module.MIGRATIONS = original
        v4.close()
    assert not V5_TABLES & _tables(db) and "kind" not in _columns(db, "rr_panels")

    for _ in range(2):
        store = RiskStore(db)
        store.open()
        try:
            store_module.MIGRATIONS = original[:5]
            assert store.migrate() == 5
            assert store.query_one("SELECT COUNT(*) AS n FROM rr_projects")["n"] == 1
        finally:
            store_module.MIGRATIONS = original
            store.close()
        copies = [p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*")]
        assert len(copies) == 1 and copies[0].startswith("risk_review.db.pre-migrate-v4-"), copies
    assert V5_TABLES <= _tables(db)
    for table, cols in V5_ADDED_COLUMNS.items():
        assert cols <= _columns(db, table), table
    con = sqlite3.connect(tmp_path / copies[0])
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 4
    finally:
        con.close()


# ---------------------------------------------------------------- v6 — 과제 인사이트 그래프 M2b(포털 docs/project-insight-graph contracts §9)
def test_v6_is_one_sp_task_column_and_its_index_on_projects(risk_store, tmp_path):
    """v6 은 rr_projects.sp_task(TEXT · 기본값 없음 — 모르면 NULL) 한 칸과 그 색인 하나다. 차수는 새 칸 없이 stage 를 읽을 때 정규화하므로
    차수 칸(sp_round 따위)이 없다. 재설계 M4 가 v6 에 두기로 적었던 rr_reports.ra_* 는 여기 없다(v9)."""
    assert [v for v, _ in MIGRATIONS][:6] == [1, 2, 3, 4, 5, 6]
    v6 = MIGRATIONS[5][1]
    assert v6 == ["ALTER TABLE rr_projects ADD COLUMN sp_task TEXT;          -- SP 허브 plm_task key(운영 허브는 과제명 — 과제코드가"
                  " 아니다). 모르면 NULL",
                  "CREATE INDEX IF NOT EXISTS ix_rr_projects_sp_task ON rr_projects(sp_task);"]
    db = tmp_path / "risk_review.db"
    con = sqlite3.connect(db)
    try:
        column = next(r for r in con.execute("PRAGMA table_info(rr_projects)") if r[1] == "sp_task")
        assert (column[2], column[3], column[4]) == ("TEXT", 0, None)              # 형 · NOT NULL 아님 · 기본값 없음
        assert [r[2] for r in con.execute("PRAGMA index_info(ix_rr_projects_sp_task)")] == ["sp_task"]
        assert {r[1]: r[2] for r in con.execute("PRAGMA index_list(rr_projects)")}["ix_rr_projects_sp_task"] == 0
    finally:
        con.close()
    assert not {"sp_round", "round"} & _columns(db, "rr_projects")
    assert not any("rr_reports" in sql for sql in v6)                             # ra_* 는 이 판의 것이 아니다(v9)


def test_a_v5_db_rises_to_v6_once_with_one_v5_copy(tmp_path):
    """행이 든 v5 DB 가 옛 과제 행을 그대로 둔 채 v6 으로 오르고 출발 버전 사본(pre-migrate-v5-*) 하나만 남는다. 두 번째 기동은 아무것도
    하지 않는다. 옛 과제의 sp_task 는 비어 있다(NULL — 확인된 과제가 없다)."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    v5 = RiskStore(db)
    v5.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:5]
        assert v5.migrate() == 5
        v5.execute("INSERT INTO rr_projects(id, owner_sub, code, name, stage, created_at, updated_at)"
                   " VALUES ('P1','u','F7','F7','dv1',1,1)")
    finally:
        store_module.MIGRATIONS = original
        v5.close()
    assert "sp_task" not in _columns(db, "rr_projects")

    for _ in range(2):
        store = RiskStore(db)
        store.open()
        try:
            store_module.MIGRATIONS = original[:6]
            assert store.migrate() == 6
            row = store.query_one("SELECT id, code, stage, sp_task FROM rr_projects")
            assert dict(row) == {"id": "P1", "code": "F7", "stage": "dv1", "sp_task": None}
        finally:
            store_module.MIGRATIONS = original
            store.close()
        copies = [p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*")]
        assert len(copies) == 1 and copies[0].startswith("risk_review.db.pre-migrate-v5-"), copies
    con = sqlite3.connect(tmp_path / copies[0])
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 5
    finally:
        con.close()


# ---------------------------------------------------------------- v7 — F2 단면 자리 찾기(docs/f2-locate-for-section.md)
V7_TRANSFORM_COLUMNS = {
    "project_id", "odb_job_id", "stepforge_project_id", "owner_sub", "board_body_path", "mirror_x", "mirror_y", "offset_x",
    "offset_y", "top_face", "board_z_min", "board_z_max", "source", "status", "error_mm", "verify_json", "reason", "created_by",
    "created_at", "updated_by", "updated_at"}


def test_v7_is_the_board_transform_registry_and_one_location_column_on_findings_and_registry(risk_store, tmp_path):
    """v7 은 변환 등록부 한 표(과제 · ODB 보드 · StepForge 과제가 열쇠, 주인 열 · 검증 칸은 NULL 허용)와 finding · 등록부 묶음의 위치 한 칸씩
    (TEXT · 기본값 없음)이다 — 허용 연산만이고 CHECK 가 없다. 재설계 M4 의 rr_reports.ra_* 는 여기 없다(v9)."""
    assert [v for v, _ in MIGRATIONS][:7] == [1, 2, 3, 4, 5, 6, 7]
    v7 = MIGRATIONS[6][1]
    assert [s.split("(")[0].split()[:6] for s in v7] == [
        ["CREATE", "TABLE", "IF", "NOT", "EXISTS", "rr_board_transforms"],
        ["ALTER", "TABLE", "rr_findings", "ADD", "COLUMN", "location_json"],
        ["ALTER", "TABLE", "rr_registry", "ADD", "COLUMN", "location_json"]]
    db = tmp_path / "risk_review.db"
    assert _columns(db, "rr_board_transforms") == V7_TRANSFORM_COLUMNS
    con = sqlite3.connect(db)
    try:
        info = {r[1]: r for r in con.execute("PRAGMA table_info(rr_board_transforms)")}
        assert [name for name, r in sorted(info.items(), key=lambda kv: kv[1][5]) if r[5]] == [
            "project_id", "odb_job_id", "stepforge_project_id"]
        nullable = {name for name, r in info.items() if not r[3]}
        assert {"status", "error_mm", "verify_json", "reason"} <= nullable       # 들여온 행은 이 박스의 검증이 없다
        assert not {"board_body_path", "mirror_x", "top_face", "board_z_min", "owner_sub"} & nullable
        for table in ("rr_findings", "rr_registry"):
            column = next(r for r in con.execute(f"PRAGMA table_info({table})") if r[1] == "location_json")
            assert (column[2], column[3], column[4]) == ("TEXT", 0, None), table
    finally:
        con.close()
    assert "rr_board_transforms" in TABLE_ORDER and "rr_board_transforms" not in LOCAL_ONLY_TABLES
    assert not any("rr_reports" in sql for sql in v7)                             # ra_* 는 이 판의 것이 아니다(v9)


def test_a_v6_db_rises_to_v7_once_with_one_v6_copy(tmp_path):
    """행이 든 v6 DB 가 옛 finding · 등록부 행을 그대로 둔 채 v7 로 오르고 출발 버전 사본(pre-migrate-v6-*) 하나만 남는다. 두 번째 기동은
    아무것도 하지 않는다. 옛 행의 위치는 비어 있고 등록부는 빈 표다."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    v6 = RiskStore(db)
    v6.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:6]
        assert v6.migrate() == 6
        v6.execute("INSERT INTO rr_registry(target_key, cluster_key, owner_sub, merged_json) VALUES ('snap:s1','ck1','u','{}')")
        v6.execute("INSERT INTO rr_findings(finding_id, claim_uid, target_key, project_id, owner_sub, direction, cluster_key,"
                   " finding_json) VALUES ('f1','snap:s1#H1','snap:s1','P1','u','risk','ck1','{}')")
    finally:
        store_module.MIGRATIONS = original
        v6.close()
    assert "location_json" not in _columns(db, "rr_findings") and "rr_board_transforms" not in _tables(db)

    for _ in range(2):
        store = RiskStore(db)
        store.open()
        try:
            store_module.MIGRATIONS = original[:7]
            assert store.migrate() == 7
            assert dict(store.query_one("SELECT finding_id, cluster_key, location_json FROM rr_findings")) == {
                "finding_id": "f1", "cluster_key": "ck1", "location_json": None}
            assert dict(store.query_one("SELECT cluster_key, location_json FROM rr_registry")) == {
                "cluster_key": "ck1", "location_json": None}
            assert store.query_one("SELECT COUNT(*) AS n FROM rr_board_transforms")["n"] == 0
        finally:
            store_module.MIGRATIONS = original
            store.close()
        copies = [p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*")]
        assert len(copies) == 1 and copies[0].startswith("risk_review.db.pre-migrate-v6-"), copies


V8_KEYS = {
    "rr_ledger_templates": ["target_key", "kind", "version"],
    "rr_ledger_layers": ["layer_id"],
    "rr_ledger_versions": ["target_key", "version"],
    "rr_ledger_rows": ["target_key", "version", "code"],
    "rr_ledger_cells": ["target_key", "version", "seq"],
    "rr_evidence_bundles": ["bundle_id"],
    "rr_ledger_numbers": ["target_key", "name", "revision"],
    "rr_ledger_forbidden": ["target_key", "code", "value_text"],
    "rr_ledger_exports": ["export_id"],
}


def test_v8_is_the_ledger_block_of_new_tables_only(risk_store, tmp_path):
    """v8 은 판정표 원장의 새 표 아홉과 색인 셋뿐이다(허용 연산 — 옛 표를 건드리지 않는다). 표마다 대상 열쇠 · 주인 열이 있고(반출 · 들여오기 ·
    회수가 대상의 과제를 따른다) 반출 표 목록 끝에 붙는다. 재설계 M4 의 rr_reports.ra_* 는 여기 없다(v9 — context-notes R-3)."""
    assert [v for v, _ in MIGRATIONS][:8] == [1, 2, 3, 4, 5, 6, 7, 8]
    v8 = MIGRATIONS[7][1]
    assert all(s.startswith(("CREATE TABLE IF NOT EXISTS ", "CREATE INDEX IF NOT EXISTS ")) for s in v8), v8
    assert sum(s.startswith("CREATE INDEX") for s in v8) == 3
    assert set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(v8))) == V8_TABLES == set(V8_KEYS)
    db = tmp_path / "risk_review.db"
    con = sqlite3.connect(db)
    try:
        for table, keys in V8_KEYS.items():
            info = con.execute(f"PRAGMA table_info({table})").fetchall()
            assert [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])] == keys, table
            assert {"target_key", "owner_sub"} <= {r[1] for r in info}, table
    finally:
        con.close()
    assert set(TABLE_ORDER[-len(V8_TABLES):]) == V8_TABLES and not LOCAL_ONLY_TABLES & V8_TABLES
    assert not any("rr_reports" in sql for sql in v8)                             # ra_* 는 이 판의 것이 아니다(v9)


def test_a_v7_db_rises_to_v8_once_with_one_v7_copy(tmp_path):
    """행이 든 v7 DB 가 옛 행을 그대로 둔 채 v8 로 오르고 출발 버전 사본(pre-migrate-v7-*) 하나만 남는다. 두 번째 기동은 아무것도 하지 않는다.
    새 표는 빈 표다."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    v7 = RiskStore(db)
    v7.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:7]
        assert v7.migrate() == 7
        v7.execute("INSERT INTO rr_registry(target_key, cluster_key, owner_sub, merged_json) VALUES ('snap:s1','ck1','u','{}')")
    finally:
        store_module.MIGRATIONS = original
        v7.close()
    assert not V8_TABLES & _tables(db)

    for _ in range(2):
        store = RiskStore(db)
        store.open()
        try:
            store_module.MIGRATIONS = original[:8]
            assert store.migrate() == 8
            assert store.query_one("SELECT cluster_key FROM rr_registry")["cluster_key"] == "ck1"
            assert all(store.query_one(f"SELECT COUNT(*) AS n FROM {t}")["n"] == 0 for t in V8_TABLES)
        finally:
            store_module.MIGRATIONS = original
            store.close()
        copies = [p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*")]
        assert len(copies) == 1 and copies[0].startswith("risk_review.db.pre-migrate-v7-"), copies


# ---------------------------------------------------------------- v9 — 종합 보고서 판의 RA 초안 기록(docs/ra-report-draft.md)
def test_v9_is_nine_nullable_ra_columns_on_reports_and_nothing_else(risk_store, tmp_path):
    """v9 는 rr_reports 에 RA 초안 기록 아홉 칸을 더할 뿐이다(허용 연산 ADD COLUMN — 새 표 · 색인 없음). 칸은 전부 NULL 허용 · 기본값 없음이라
    옛 판은 '보낸 적 없다' 로 읽힌다. 설계서의 자동 전송 칸(ra_attempts · ra_next_at)과 ra_entity_id 는 없다 — 저절로 보내지 않는다. 그 칸들은
    이 박스의 것이라 반출 · 들여오기에 싣지 않는다."""
    from app import export

    assert [v for v, _ in MIGRATIONS][:9] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    v9 = MIGRATIONS[8][1]
    assert all(sql.startswith("ALTER TABLE rr_reports ADD COLUMN ra_") for sql in v9) and len(v9) == 9
    assert {re.match(r"ALTER TABLE rr_reports ADD COLUMN (\w+)", sql).group(1) for sql in v9} == V9_REPORT_COLUMNS
    assert V9_REPORT_COLUMNS == set(export.REPORT_RA_COLUMNS)
    db = tmp_path / "risk_review.db"
    con = sqlite3.connect(db)
    try:
        info = {r[1]: r for r in con.execute("PRAGMA table_info(rr_reports)")}
    finally:
        con.close()
    assert V9_REPORT_COLUMNS <= set(info)
    assert all((info[c][3], info[c][4]) == (0, None) for c in V9_REPORT_COLUMNS)           # NOT NULL 아님 · 기본값 없음
    assert {info[c][2] for c in ("ra_report_id", "ra_pages_sent", "ra_pages_total", "ra_at")} == {"INTEGER"}
    assert not {"ra_entity_id", "ra_attempts", "ra_next_at"} & set(info)
    assert export._EXPORT_SKIP_COLUMNS["rr_reports"] == export._IMPORT_DROP_COLUMNS["rr_reports"] == export.REPORT_RA_COLUMNS


def test_a_v8_db_rises_to_v9_once_with_one_v8_copy(tmp_path):
    """행이 든 v8 DB 가 옛 보고서 판을 그대로 둔 채 v9 로 오르고 출발 버전 사본(pre-migrate-v8-*) 하나만 남는다. 두 번째 기동은 아무것도 하지
    않는다. 옛 판의 RA 칸은 전부 비어 있다(보낸 적 없다)."""
    from app import risk_store as store_module

    db = tmp_path / "risk_review.db"
    v8 = RiskStore(db)
    v8.open()
    original = store_module.MIGRATIONS
    try:
        store_module.MIGRATIONS = original[:8]
        assert v8.migrate() == 8
        v8.execute("INSERT INTO rr_reports(report_uid, target_key, owner_sub, version_no, trigger, flow, level, level_label,"
                   " narrative_state, title, counts_json, closure_hash, cells_hash, registry_hash, pages_gz, pages_n, content_hash,"
                   " created_at) VALUES ('rp-1','snap:s1','u',1,'manual','cells','C2','C2','none','t','{}','c','h','r',x'00',1,'x',1)")
    finally:
        store_module.MIGRATIONS = original
        v8.close()
    assert not V9_REPORT_COLUMNS & _columns(db, "rr_reports")

    for _ in range(2):
        store = RiskStore(db)
        store.open()
        try:
            assert store.migrate() == 9
            row = dict(store.query_one("SELECT * FROM rr_reports"))
            assert (row["report_uid"], row["version_no"], row["title"]) == ("rp-1", 1, "t")
            assert all(row[c] is None for c in V9_REPORT_COLUMNS)
        finally:
            store.close()
        copies = [p.name for p in tmp_path.glob("risk_review.db.pre-migrate-*")]
        assert len(copies) == 1 and copies[0].startswith("risk_review.db.pre-migrate-v8-"), copies
