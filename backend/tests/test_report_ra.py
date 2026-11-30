# 종합 보고서 → Report Archive 초안의 문(앱 쪽) — 기본 꺼짐 · 재료 내주기와 「보내는 중」 잡기 · 결과 적기(원장) · 앱은 RA 에 쓰지 않는다
"""사용자 결정 2026-11-21(문만 짓고 기본은 끈다) · 11-22(RA 에 쓰는 것은 포털 — 그 사람 명의로. 앱에 쓰기 토큰을 두지 않는다) — docs/ra-report-draft.md.

앱의 몫은 두 창구다 — 재료 내주기(`risk_report_ra_material`)와 결과 적기(`risk_report_ra_record`). 포털이 게이트웨이의 사람별 위임으로 그 사람
신원을 실어 부른다(이 시험의 위임 신원 — `factories.act_as_delegate` 가 앱의 실제 단언 발급으로 만든다). RA 에 쓰는 쪽(포털)의 시험은 포털
리포 `backend/tests/test_risk_report.py` 에 있다. 이 파일의 어떤 시험도 바깥으로 호출하지 않는다 — 앱은 RA 도 게이트웨이도 부르지 않는다.
"""
from __future__ import annotations

import asyncio
import dataclasses
import gzip
import json

import httpx
import pytest

import app.mcp_server as srv
from app import common, config, entry, export, identity, ra_client, registry, report_ra, routes, synth
from app.errors import AppError
from tests import factories
from tests.synth import review_rig as rig
from tests.synth.fake_review_engine import FakeReviewEngine

OWNER = factories.OWNER
EDITOR = "editor@example.com"
VIEWER = "viewer@example.com"
TARGET = "snap:" + "a" * 32
URL = "/w/personal-7/reports/58"


def _delegate(email: str) -> identity.Identity:
    """게이트웨이 위임으로 확인된 그 사람(단언에 위임 표지가 있다) — 포털이 게이트웨이를 거쳐 부를 때의 신원."""
    return identity.Identity(email=email, display_name=None, role=None, organization=None, anonymous=False, source="sso",
                             token=None, delegated=True)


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


def _members(store, **roles: str) -> None:
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (TARGET,))["project_id"]
    routes.put_members(project_id, routes.MembersBody(members=[routes.MemberItem(email=e, role=r) for e, r in
                                                               ((EDITOR, roles.get("editor")), (VIEWER, roles.get("viewer"))) if r]),
                       ident=factories.ident(OWNER))


def _row(store, uid: str) -> dict:
    return dict(store.query_one(
        "SELECT ra_state, ra_report_id, ra_url, ra_pages_sent, ra_pages_total, ra_template, ra_by, ra_at, ra_error FROM rr_reports"
        " WHERE report_uid = ?", (uid,)))


def _audits(store) -> list[dict]:
    return [json.loads(r["after_json"]) for r in store.query(
        "SELECT after_json FROM rr_audit WHERE action = 'report.ra_draft' ORDER BY at, rowid")]


@pytest.fixture
def store(risk_store, monkeypatch, tmp_path):
    """문을 켠 박스 — 박스 비밀에는 쓰기 PAT 와 읽기 PAT 가 둘 다 있다(쓰이면 안 된다). 바깥으로 나가는 호출은 전부 막는다."""
    monkeypatch.setattr(routes, "get_store", lambda: risk_store)
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, data_dir=tmp_path, risk_ra_report_draft=True))
    secrets = tmp_path / "secrets.env"
    secrets.write_text("HWAXRISK_PORTAL_PAT=box-read\nHWAXRISK_PORTAL_PAT_RW=box-write\n", encoding="utf-8")
    secrets.chmod(0o600)

    def blocked(*_args, **_kwargs):
        raise AssertionError("앱은 RA 초안의 두 창구에서 바깥으로 호출하지 않는다.")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.Client, "send", blocked)
    return risk_store


def _material(email: str = OWNER, *, version: int | None = None) -> dict:
    return entry.report_ra_material(_delegate(email), target_key=TARGET, version=version)


def _record(uid: str, email: str = OWNER, **kwargs) -> dict:
    return entry.report_ra_record(_delegate(email), target_key=TARGET, report_uid=uid, **kwargs)


def _refused(call, *args, **kwargs) -> AppError:
    with pytest.raises(AppError) as raised:
        call(*args, **kwargs)
    return raised.value


# ---------------------------------------------------------------- 스위치 — 기본 꺼짐
def test_the_door_is_off_by_default_and_then_nothing_changes(risk_store, monkeypatch, tmp_path):
    """기본값에서 문은 닫혀 있다 — 두 창구는 409 ra_report_off 이고 MCP 도구는 목록에 없으며 보고서 읽기 답에 ra 칸이 없다(종전 답 그대로).
    쓰기 문이 스위치보다 먼저다 — 남에게는 없는 대상과 같은 404, 보기에게는 403 이다(꺼진 박스에서도 그 대상이 있는지를 흘리지 않는다)."""
    assert config.Settings.__dataclass_fields__["risk_ra_report_draft"].default is False
    assert config.ra_report_draft_enabled() is False and config.ra_report_template() == ("deliberation", 1)
    monkeypatch.setattr(routes, "get_store", lambda: risk_store)
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, data_dir=tmp_path))
    uid = _seed(risk_store)
    _members(risk_store, viewer="viewer")

    for call in (lambda who: _material(who), lambda who: _record(uid, who, report_id=58, pages_sent=1)):
        off = _refused(call, OWNER)
        assert (off.code, off.http_status) == ("ra_report_off", 409) and "HWAXRISK_RA_REPORT_DRAFT" in off.message
        assert (_refused(call, VIEWER).code, _refused(call, "stranger@example.com").http_status) == ("role_insufficient", 404)
    assert _row(risk_store, uid) == dict.fromkeys(_row(risk_store, uid))
    assert "ra" not in routes.report_payload(TARGET, owner_sub=OWNER)
    assert srv.switched_tools(config.settings) == []
    assert not {"risk_report_ra_material", "risk_report_ra_record"} & {t.name for t in asyncio.run(srv.mcp.list_tools())}
    # 켜면 읽기 답에 ra 칸이 선다(보낸 적 없으면 null) — 화면이 단추의 상태를 정한다.
    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, risk_ra_report_draft=True))
    assert routes.report_payload(TARGET, owner_sub=OWNER)["ra"] is None
    assert srv.switched_tools(config.settings) == ["risk_report_ra_material", "risk_report_ra_record"]


def test_the_two_mcp_tools_are_listed_only_when_the_switch_is_on_and_pass_the_delegate_door(store, monkeypatch):
    """두 도구는 켠 박스에서만 등록된다(꺼진 박스의 tools/list 는 종전과 같다 — tests/test_mcp_tools 의 TOOL_NAMES). 원장을 쓰는 도구라 위임으로
    확인된 사람만 부른다 — 박스 신원 · 위임 표지 없는 신원은 delegation_required 다(포털은 게이트웨이의 사람별 위임으로 부른다)."""
    from mcp.server.mcpserver import MCPServer

    fresh = MCPServer("switched")
    assert srv.register_switched_tools(fresh, config.settings) == ["risk_report_ra_material", "risk_report_ra_record"]
    tools = {t.name: t for t in asyncio.run(fresh.list_tools())}
    assert set(tools["risk_report_ra_material"].input_schema["properties"]) == {"target_key", "version"}
    assert set(tools["risk_report_ra_record"].input_schema["properties"]) == {
        "target_key", "report_uid", "report_id", "url", "pages_sent", "error_reason", "error_text", "outcome_unknown"}
    assert all(p.get("description") for t in tools.values() for p in t.input_schema["properties"].values())
    assert srv.register_switched_tools(MCPServer("off"), dataclasses.replace(config.settings, risk_ra_report_draft=False)) == []

    uid = _seed(store)
    for plain in (factories.ident(OWNER), dataclasses.replace(_delegate(OWNER), delegated=False), identity.ANONYMOUS):
        assert _refused(entry.report_ra_material, plain, target_key=TARGET).code == "delegation_required"
        assert _refused(entry.report_ra_record, plain, target_key=TARGET, report_uid=uid, pages_sent=1).code == "delegation_required"
    assert _row(store, uid)["ra_state"] is None
    factories.act_as_delegate(monkeypatch, OWNER)                 # 게이트웨이가 위임 헤더로 받아 온 단언 — 앱의 실제 발급 · 검증을 지난다
    got = asyncio.run(srv.risk_report_ra_material(TARGET))
    assert got["already"] is False and got["report_uid"] == uid and got["ra"]["by"] == OWNER
    done = asyncio.run(srv.risk_report_ra_record(TARGET, uid, report_id=58, url=URL, pages_sent=3))
    assert done["ra"]["state"] == "sent" and done["created"] is True
    audit = store.query_one("SELECT channel, actor, actor_verified FROM rr_audit WHERE action = 'report.ra_draft'")
    assert dict(audit) == {"channel": "mcp", "actor": OWNER, "actor_verified": 0}


# ---------------------------------------------------------------- 내주기 — 재료와 「보내는 중」
def test_the_material_is_everything_the_portal_needs_and_claims_the_send(store):
    """재료 — 제목 · 태그 · 템플릿 · RA 쪽 전부와 원장. 내주면서 「보내는 중」 을 잡는다(보낸 사람 · 보낼 쪽 수 · 템플릿을 적는다). 이 호출은
    RA 에 아무것도 보내지 않고(바깥 호출 0) 감사 행도 서지 않는다 — RA 에 실린 것이 아직 없다."""
    uid = _seed(store)
    got = _material()
    assert got == {
        "target_key": TARGET, "report_uid": uid, "version": 1, "already": False,
        "title": f"심의 — [리스크심사 RAQ 1 {TARGET}] 종합 보고서 v1 [C2 · 잔여 1]",
        "tags": ["리스크심사", "종합보고서", f"hwax:target:{TARGET}"], "template": {"id": "deliberation", "version": 1},
        "pages": report_ra.ra_pages(_pages()), "pages_total": 3,
        "ra": {"state": "sending", "report_id": None, "url": None, "pages_sent": None, "pages_total": 3,
               "template": "deliberation@1", "by": OWNER, "at": got["ra"]["at"], "error": None}}
    assert _row(store, uid) == {"ra_state": "sending", "ra_report_id": None, "ra_url": None, "ra_pages_sent": None,
                                "ra_pages_total": 3, "ra_template": "deliberation@1", "ra_by": OWNER, "ra_at": got["ra"]["at"],
                                "ra_error": None}
    assert _audits(store) == []
    assert routes.report_payload(TARGET, owner_sub=OWNER)["ra"] == got["ra"]


def test_long_items_are_split_and_a_crowded_block_spills_onto_more_pages_without_losing_text(store):
    """RA 는 항목 하나가 2,000자를 넘으면 보고서 전체를 거절한다 — 항목은 1,900자에서 나누고(줄 경계 먼저), 블록 하나에 한 쪽 180개까지만
    실어 넘치면 다음 쪽으로 넘긴다. 빈 블록 · 빈 글은 싣지 않는다. 블록마다 실린 글을 차례로 이으면 원문과 같다(버리는 글이 없다)."""
    long_line = "가" * 4100                                           # 한 줄이 상한을 넘는다 — 그 줄만 자른다
    many = [f"- 전문가 {i:03d} 의 색인 줄" for i in range(400)]
    pages = [{"page_no": 1, "kind": "summary", "title": "본문",
              "blocks": {"background": ["머리", long_line, "   "], "results": ["첫 줄\n둘째 줄"], "recommendation": [], "minutes": many}},
             {"page_no": 2, "kind": "domain", "title": "빈 쪽", "blocks": {b: [] for b in synth.BLOCKS}}]
    _seed(store, pages=pages)
    got = _material()
    sent = got["pages"]
    assert sent == report_ra.ra_pages(pages) and got["pages_total"] == len(sent) == 3
    assert all(len(item) <= registry.RICH_TEXT_LIMIT for page in sent for items in page.values() for item in items)
    assert all(0 < len(items) <= report_ra.ITEMS_PER_BLOCK == 180 for page in sent for items in page.values())
    assert [sorted(page) for page in sent] == [["background", "minutes", "results"], ["minutes"], ["minutes"]]
    assert "".join(i for page in sent for i in page.get("background", ())) == "머리" + long_line
    assert [i for page in sent for i in page.get("minutes", ())] == many
    assert sent[0]["results"] == ["첫 줄\n둘째 줄"]


def test_the_template_is_the_apps_box_setting_and_rides_the_material(store, monkeypatch):
    """템플릿 id · 판은 이 앱의 박스 손잡이가 정본이다(HWAXRISK_RA_REPORT_TEMPLATE · _VERSION) — 재료에 실어 주고 포털이 그대로 쓴다."""
    monkeypatch.setattr(config, "settings", dataclasses.replace(
        config.settings, risk_ra_report_template="sys.hwax.deliberation", risk_ra_report_template_version=3))
    uid = _seed(store)
    got = _material()
    assert got["template"] == {"id": "sys.hwax.deliberation", "version": 3}
    assert got["ra"]["template"] == "sys.hwax.deliberation@3" == _row(store, uid)["ra_template"]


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


def test_a_private_or_purged_project_gives_no_material_and_claims_nothing(store):
    """비공개 과제(기본값)의 보고서는 RA 에 올리지 않는다(지금 관례 — 재설계 권고값). 폐기된 과제의 판(쪽이 비워졌다)도 내주지 않는다.
    없는 대상은 404, 판이 바뀌었으면 409 다. 어느 경우에도 「보내는 중」 을 잡지 않는다."""
    uid = _seed(store, org=False)
    withheld = _refused(_material)
    assert (withheld.code, withheld.http_status) == ("ra_report_withheld", 409) and "조직 공개" in withheld.message
    store.execute("UPDATE rr_projects SET mcp_visibility = 'org', status = 'purged'")
    assert _refused(_material).code == "project_purged"
    store.execute("UPDATE rr_projects SET status = 'active'")
    assert (_refused(_material, version=7).code, _refused(_material, version=7).http_status) == ("report_version_moved", 409)
    store.execute("UPDATE rr_reports SET pages_gz = ?, pages_n = 0 WHERE report_uid = ?", (gzip.compress(b"[]", mtime=0), uid))
    assert _refused(_material).code == "ra_report_empty"
    assert _row(store, uid)["ra_state"] is None
    assert _refused(entry.report_ra_material, _delegate(OWNER), target_key="snap:" + "b" * 32).http_status == 404


def test_only_an_editor_or_the_owner_takes_the_material(store):
    uid = _seed(store)
    assert _refused(_material, EDITOR).http_status == 404             # 구성원이 아니면 없는 대상과 같다
    _members(store, editor="editor", viewer="viewer")
    assert _refused(_material, VIEWER).code == "role_insufficient" and _row(store, uid)["ra_state"] is None
    got = _material(EDITOR)
    assert got["ra"]["by"] == EDITOR and _row(store, uid)["ra_by"] == EDITOR


# ---------------------------------------------------------------- 적기 — 포털이 RA 에 쓴 결과
def test_the_draft_number_is_recorded_first_and_the_last_page_closes_the_send(store):
    """포털은 초안을 만든 직후 번호를 먼저 적는다(그 뒤에 끊겨도 초안을 잃지 않는다 — 상태는 「보내는 중」 그대로). 마지막 쪽까지 실렸다고
    적으면 sent 다. 감사 행은 RA 에 실린 쪽이 늘었을 때만 선다(번호를 적을 때 한 줄 · 마지막 쪽에 한 줄)."""
    uid = _seed(store)
    _material()
    first = _record(uid, report_id=58, url=URL, pages_sent=1)
    assert first == {"target_key": TARGET, "report_uid": uid, "version": 1, "created": True,
                     "ra": {"state": "sending", "report_id": 58, "url": URL, "pages_sent": 1, "pages_total": 3,
                            "template": "deliberation@1", "by": OWNER, "at": first["ra"]["at"], "error": None}}
    assert _record(uid)["ra"] == {**first["ra"], "at": _row(store, uid)["ra_at"]} and len(_audits(store)) == 1   # 늘지 않은 적기 — 감사 없음
    last = _record(uid, pages_sent=3)
    assert last["created"] is False and last["ra"]["state"] == "sent" and last["ra"]["report_id"] == 58 and last["ra"]["url"] == URL
    assert _audits(store) == [
        {"report_uid": uid, "version": 1, "ra_report_id": 58, "state": "sending", "pages_sent": 1, "pages_total": 3,
         "template": "deliberation@1"},
        {"report_uid": uid, "version": 1, "ra_report_id": 58, "state": "sent", "pages_sent": 3, "pages_total": 3,
         "template": "deliberation@1"}]
    assert routes.report_payload(TARGET, owner_sub=OWNER)["ra"] == last["ra"]
    # 답을 잃고 같은 사실을 다시 적어도 같은 답이다(새 감사 행 없음).
    assert _record(uid, report_id=58, pages_sent=3)["ra"] == last["ra"] and len(_audits(store)) == 2


def test_the_same_report_is_never_drafted_twice(store):
    """다 실린 판의 재료를 다시 청하면 already 가 참이고 재료가 없다 — 원장의 초안 번호와 만든 사람만 돌려준다(아무것도 잡지 않는다). 다른
    편집자가 청해도 같다(초안은 만든 사람의 RA 개인 공간에 있다)."""
    uid = _seed(store)
    _members(store, editor="editor")
    _material()
    done = _record(uid, report_id=58, url=URL, pages_sent=3)
    for who in (OWNER, EDITOR):
        again = _material(who)
        assert again == {"target_key": TARGET, "report_uid": uid, "version": 1, "already": True, "ra": done["ra"]}
    assert _row(store, uid)["ra_state"] == "sent" and len(_audits(store)) == 1
    assert _refused(_record, uid, EDITOR, report_id=99, pages_sent=3).code == "ra_report_not_claimed"


def test_a_new_version_gets_its_own_draft(store):
    _seed(store)
    _material()
    _record("rp-0000000000000001", report_id=58, pages_sent=3)
    second_uid = _seed(store, version_no=2)
    assert _refused(_material, version=1).code == "report_version_moved"
    second = _material(version=2)
    assert (second["report_uid"], second["already"], second["ra"]["report_id"]) == (second_uid, False, None)
    assert _record(second_uid, report_id=71, pages_sent=3)["ra"]["report_id"] == 71
    assert [(r["version_no"], r["ra_report_id"], r["ra_state"]) for r in store.query(
        "SELECT version_no, ra_report_id, ra_state FROM rr_reports ORDER BY version_no")] == [(1, 58, "sent"), (2, 71, "sent")]


def test_only_the_person_who_took_the_material_records(store):
    """적는 것은 재료를 받아 간(「보내는 중」 을 잡은) 그 사람뿐이다 — 다른 편집자 · 재료를 받지 않은 주인 · 보기 · 남은 적지 못한다. 그 대상의
    판이 아닌 report_uid 도 받지 않는다."""
    uid = _seed(store)
    _members(store, editor="editor", viewer="viewer")
    assert _refused(_record, uid, report_id=58, pages_sent=1).code == "ra_report_not_claimed"      # 아무도 재료를 받지 않았다
    _material(EDITOR)
    other = _refused(_record, uid, OWNER, report_id=58, pages_sent=1)
    assert (other.code, other.http_status, other.detail["by"]) == ("ra_report_not_claimed", 409, EDITOR)
    assert _refused(_record, uid, VIEWER, report_id=58, pages_sent=1).code == "role_insufficient"
    assert _refused(_record, uid, "stranger@example.com", report_id=58, pages_sent=1).http_status == 404
    # 다른 대상의 판 — 그 판을 잡은 사람이어도 이 대상의 문으로는 적지 못한다(문은 대상마다 선다 — 그 대상의 편집자 판정을 지나야 한다).
    other_key = "snap:" + "b" * 32
    store.execute("INSERT INTO rr_targets(target_key, owner_sub, kind, ref_id, project_id, ir_hash, external_sync_json, flow, created_at,"
                  " updated_at) SELECT ?, 'other@example.com', kind, ?, project_id, ir_hash, external_sync_json, flow, 1, 1 FROM rr_targets"
                  " WHERE target_key = ?", (other_key, "b" * 32, TARGET))
    store.execute("INSERT INTO rr_reports(report_uid, target_key, owner_sub, version_no, trigger, flow, level, level_label,"
                  " narrative_state, title, counts_json, closure_hash, cells_hash, registry_hash, summary_ids_json, pages_gz, pages_n,"
                  " content_hash, created_at, ra_state, ra_by, ra_at, ra_pages_total) SELECT 'rp-other', ?, 'other@example.com',"
                  " version_no, trigger, flow, level, level_label, narrative_state, title, counts_json, closure_hash, cells_hash,"
                  " registry_hash, summary_ids_json, pages_gz, pages_n, 'hash-other', created_at, 'sending', ?, ra_at, 3 FROM rr_reports"
                  " WHERE report_uid = ?", (other_key, EDITOR, uid))
    assert _refused(_record, "rp-other", EDITOR, report_id=58, pages_sent=1).code == "report_absent"
    assert _refused(_record, "rp-no-such-version", EDITOR, report_id=58, pages_sent=1).code == "report_absent"
    assert _row(store, "rp-other")["ra_report_id"] is None
    assert _row(store, uid)["ra_report_id"] is None and _audits(store) == []
    assert _record(uid, EDITOR, report_id=58, pages_sent=1)["ra"]["by"] == EDITOR


def test_what_is_recorded_is_checked_against_the_ledger(store):
    """적는 값의 검사 — 실린 쪽 수는 줄지 않고 보낼 쪽 수를 넘지 않는다 · 초안 번호 없이 실린 쪽을 적지 못한다 · 이미 적힌 번호를 다른 번호로
    바꾸지 않는다 · 주소는 꼴이 맞고 그 번호일 때만 싣는다(아니면 비워 둔다)."""
    uid = _seed(store)
    _material()
    assert _refused(_record, uid, pages_sent=1).code == "E100"                                    # 번호 없이 실린 쪽
    assert _refused(_record, uid, report_id=58, pages_sent=4).code == "E100"                      # 보낼 쪽 수를 넘는다
    assert _refused(_record, uid, report_id=-1, pages_sent=1).code == "E100"
    assert _row(store, uid)["ra_report_id"] is None
    assert _record(uid, report_id=58, url="/w/personal-7/reports/59", pages_sent=2)["ra"]["url"] is None    # 다른 번호의 주소
    assert _record(uid, url="https://evil.example/w/x/reports/58")["ra"]["url"] is None                    # 꼴이 아니다
    assert _refused(_record, uid, pages_sent=1).code == "E100"                                    # 줄어든다
    conflict = _refused(_record, uid, report_id=77, pages_sent=2)
    assert (conflict.code, conflict.http_status) == ("ra_report_id_conflict", 409)
    assert _record(uid, url=URL)["ra"]["url"] == URL and _row(store, uid)["ra_report_id"] == 58


# ---------------------------------------------------------------- 끊김 — 이어 보내기 · 만든 사람만 · 결과를 모를 때
def test_a_failure_midway_keeps_the_draft_and_only_its_author_resumes(store):
    """쪽을 붙이다 멈추면 원장은 partial(초안 번호 · 실린 쪽 2 · 까닭)로 남는다. 같은 사람이 재료를 다시 받으면 원장이 이어 보낼 자리(초안 번호 ·
    실린 쪽 수)를 말한다. 다른 사람은 받지 못한다 — 초안이 만든 사람의 RA 개인 공간에 있다(409 ra_report_other_author)."""
    uid = _seed(store, pages=_pages(4))
    _members(store, editor="editor")
    _material()
    _record(uid, report_id=58, url=URL, pages_sent=1)
    failed = _record(uid, pages_sent=2, error_reason="transient", error_text="Report Archive 오류(HTTP 502)")
    assert (failed["ra"]["state"], failed["ra"]["pages_sent"], failed["ra"]["error"]) == (
        "partial", 2, "transient: Report Archive 오류(HTTP 502)")
    other = _refused(_material, EDITOR)
    assert (other.code, other.http_status, other.detail["by"]) == ("ra_report_other_author", 409, OWNER)
    again = _material()
    assert (again["already"], again["ra"]["state"], again["ra"]["report_id"], again["ra"]["pages_sent"], again["pages_total"]) == (
        False, "sending", 58, 2, 4)
    assert again["ra"]["error"] is None and "orphan_possible" not in again
    assert _record(uid, pages_sent=4)["ra"]["state"] == "sent"
    assert [a["pages_sent"] for a in _audits(store)] == [1, 2, 4]


def test_a_definite_refusal_releases_the_claim_and_an_unknown_outcome_keeps_it(store):
    """초안이 서기 전의 확실한 거절(권한 · 템플릿)은 보낸 적 없는 상태로 돌린다 — 곧바로 다시 받을 수 있다. 초안을 만드는 호출의 결과를 모르면
    (불통 · 시간 초과) 「보내는 중」 으로 남긴다 — 곧바로 다시 만들면 초안이 둘이 된다. 그 표시가 새것인 동안 둘째 청은 409 이고, 낡으면
    (CLAIM_STALE_S) 다시 잡되 앞 시도가 RA 에 초안을 남겼을 수 있다고 말한다(orphan_possible)."""
    uid = _seed(store)
    _material()
    refused = _record(uid, error_reason="rejected", error_text="Template not found or not visible to this account")
    assert (refused["ra"]["state"], refused["ra"]["report_id"]) == (None, None) and refused["ra"]["error"].startswith("rejected: Template")
    assert "orphan_possible" not in _material()                       # 곧바로 다시 — 남은 초안이 있을 수 없다

    unknown = _record(uid, error_reason="transient", error_text="ReadTimeout", outcome_unknown=True)
    assert (unknown["ra"]["state"], unknown["ra"]["report_id"], unknown["ra"]["error"]) == ("sending", None, "transient: ReadTimeout")
    busy = _refused(_material)
    assert (busy.code, busy.http_status, busy.detail["by"]) == ("ra_report_in_progress", 409, OWNER)
    assert str(report_ra.CLAIM_STALE_S // 60) in busy.message
    store.execute("UPDATE rr_reports SET ra_at = ra_at - ? WHERE report_uid = ?", (report_ra.CLAIM_STALE_S + 1, uid))
    taken = _material()
    assert taken["orphan_possible"] is True and taken["ra"]["state"] == "sending" and taken["ra"]["error"] is None
    assert _audits(store) == []                                       # RA 에 실린 것으로 적힌 것이 없다


def test_a_send_in_progress_is_not_started_twice(store):
    uid = _seed(store)
    _members(store, editor="editor")
    _material()
    for who in (OWNER, EDITOR):
        busy = _refused(_material, who)
        assert (busy.code, busy.detail["by"]) == ("ra_report_in_progress", OWNER)
    assert _row(store, uid)["ra_by"] == OWNER


# ---------------------------------------------------------------- 제목 — 엔진의 D-18 거름이 알아보는 머리
def test_the_draft_title_carries_the_head_the_engines_prior_report_filter_recognizes(store):
    """리스크 심사 좌석은 같은 과제의 앞 판정을 보지 않는다(D-18). 엔진은 좌석의 RA 보고서 검색에서 제목으로 거른다 — 과제를 알면 제목에
    '[리스크심사 <과제코드> ' 가 있는 것, 모르면 제목이 '심의 — ' 로 시작하는 것. 재료의 제목은 두 머리를 다 싣는다(과제 코드에 공백이 있어도)
    — 포털은 그 제목을 그대로 쓴다. 앱이 지은 판 제목('리스크 심사 보고서 v…')만으로는 그 거름에 걸리지 않는다."""
    _seed(store, code="S26 Ultra", title_head="[가설 단계] ", level_label="C2(closed) · 잔여 2")
    title = _material()["title"]
    assert title == f"심의 — [리스크심사 S26 Ultra {TARGET}] [가설 단계] 종합 보고서 v1 [C2(closed) · 잔여 2]"
    assert title.startswith(report_ra.ENGINE_TITLE_HEAD) and f"[리스크심사 S26 Ultra {TARGET}]" in title and len(title) <= 255
    # 긴 완결 표기는 꼬리에서 줄인다 — 머리(거름이 읽는 곳)는 그대로다.
    long_title = report_ra.ra_title(store, TARGET, {"version_no": 3, "level_label": "가" * 400, "title": "x"})
    assert len(long_title) == 255 and long_title.startswith(f"심의 — [리스크심사 S26 Ultra {TARGET}] 종합 보고서 v3 [")


# ---------------------------------------------------------------- 스키마 v9 · 반출 · 폐기
def test_the_ledger_columns_stay_in_this_box(store, tmp_path):
    """RA 초안 번호는 이 박스의 RA · 보낸 사람의 개인 공간의 것이다 — 반출에 싣지 않고 들여오기도 받지 않는다(받는 박스에서 '이미 보냈다' 로
    읽히지 않게)."""
    uid = _seed(store)
    _material()
    _record(uid, report_id=58, url=URL, pages_sent=3)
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


def test_a_purge_says_which_ra_drafts_stay_behind(store):
    """과제를 폐기해도 RA 초안은 만든 사람의 RA 개인 공간에 남는다(앱이 지우지 못한다) — 폐기 보고서의 남는 것(remaining)에 초안 번호와 만든
    사람을 적는다. 보낸 초안이 없는 과제의 폐기 보고서에는 그 줄이 없다(종전 그대로)."""
    uid = _seed(store)
    project_id = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (TARGET,))["project_id"]
    bare = factories.make_project(store, code="RAQ-BARE")
    untouched = routes.purge_project(bare, routes.PurgeBody(code="RAQ-BARE", reason="시험"), ident=factories.ident(OWNER))
    assert "ra_report_drafts" not in {r["layer"] for r in untouched["purge_report"]["remaining"]}
    _material()
    sent = _record(uid, report_id=58, url=URL, pages_sent=3)
    purged = routes.purge_project(project_id, routes.PurgeBody(code="RAQ 1", reason="시험"), ident=factories.ident(OWNER))
    row = next(r for r in purged["purge_report"]["remaining"] if r["layer"] == "ra_report_drafts")
    assert (row["reason"], row["count"], row["drafts"]) == ("personal_space", 1, [{"report_id": 58, "by": OWNER}])
    assert _material() == {"target_key": TARGET, "report_uid": uid, "version": 1, "already": True, "ra": sent["ra"]}


# ---------------------------------------------------------------- 생산자 경유 — 실제 종합 보고서 판
def test_a_real_synthesis_report_comes_out_whole(risk_store, monkeypatch, tmp_path):
    """합성 원장의 실제 판(synth.assemble_report — 본문 · 영역 쪽 · 메커니즘 · 부록)이 그대로 재료가 된다. 블록마다 실린 글을 이으면 그 판의
    글과 같고, 항목 상한을 지킨다."""
    rig.configure(monkeypatch, risk_store, tmp_path, risk_ra_report_draft=True)
    key = rig.target(risk_store)
    job_id = rig.job(risk_store, key)
    rig.Rig(risk_store, FakeReviewEngine(rig.packs())).finish(job_id)
    registry.merge(risk_store, key)
    synth.assemble_report(risk_store, key, trigger="manual")
    risk_store.execute("UPDATE rr_projects SET mcp_visibility = 'org'")
    report = synth.report_source(risk_store, key)

    got = entry.report_ra_material(_delegate(OWNER), target_key=key)
    sent = got["pages"]
    assert got["version"] == report["version_no"] and len(sent) == got["pages_total"] >= 4
    for block in synth.BLOCKS:
        stored = [chunk for page in report["pages"] for item in page["blocks"].get(block) or ()
                  for chunk in registry.split_rich_text(str(item)) if chunk.strip()]
        assert [item for page in sent for item in page.get(block, ())] == stored, block
    assert all(len(item) <= 2000 for page in sent for items in page.values() for item in items)
    code = risk_store.query_one("SELECT p.code AS code FROM rr_targets t JOIN rr_projects p ON p.id = t.project_id"
                                " WHERE t.target_key = ?", (key,))["code"]
    assert got["title"].startswith(f"심의 — [리스크심사 {code} {key}] ")
