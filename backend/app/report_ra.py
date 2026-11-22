# 종합 보고서 판을 Report Archive 초안으로 내보내는 문의 앱 쪽 — 재료 내주기(쪽 투영 · 제목 · 태그 · 보내는 중 잡기)와 결과 적기(원장 rr_reports.ra_*)
"""사용자 결정 2026-11-21(문만 짓고 기본은 끈다 — `HWAXRISK_RA_REPORT_DRAFT`) · 11-22(포털이 그 사람 명의로 RA 에 쓴다 — docs/ra-report-draft.md).

**이 앱은 RA 에 쓰지 않는다.** 쓰기 자격을 두지 않는다 — 앱이 받는 사람 PAT 는 읽기 전용이라 게이트웨이가 쓰기를 거절한다(11-21 에 지었던
앱이 직접 보내는 길은 걷었다). RA 에 쓰는 것은 포털이다(`/보고서` · 발표자료와 같은 길 — 그 사람의 RA 연결). 이 모듈은 두 창구의 본체다.

- 내주기(`material`) — 그 판을 RA 초안으로 만들 재료: 제목(엔진의 D-18 거름이 읽는 머리 둘) · 태그 · 템플릿 · RA 쪽 전부. 내주면서 「보내는 중」
  을 잡는다 — 한 판에 초안 하나 · 낡은 「보내는 중」 은 다시 잡는다 · 초안이 선 판은 만든 사람만 잇는다.
- 적기(`record`) — 포털이 RA 에 쓴 결과를 원장에 적는다: 초안 번호 · 주소 · 실린 쪽 수 · 멈춘 까닭. 재료를 받아 간 그 사람만 적는다. 상태는 앱이
  적힌 사실에서 정한다(부르는 쪽이 상태 낱말을 주지 않는다).

앱 사본(rr_reports)이 정본이고 RA 초안은 그 투영이다. 저절로 보내지 않는다 — 사람이 포털 화면에서 누른 호출일 때만 포털이 두 창구를 그 사람
신원(게이트웨이 위임)으로 부른다. 꼴은 재설계 설계서(HWAXPortal docs/risk-review-redesign/reference/spec-wp4-issues-synthesis.md 3.8.4 · 3.8.5)를
따른다 — RA `deliberation` 템플릿의 블록 넷(background · results · recommendation · minutes)에 글 목록을 싣고, 항목은 1,900자에서 나누며(RA 는
항목 하나가 2,000자를 넘으면 보고서 전체를 거절한다), 블록 하나에 한 쪽 180개까지 실어 넘치면 다음 쪽으로 넘긴다.
"""
from __future__ import annotations

import gzip
import json
import math
import re
from typing import Any, Mapping, Sequence

from app import common, registry
from app.errors import AppError

BLOCKS: tuple[str, ...] = ("background", "results", "recommendation", "minutes")
# 블록 하나에 한 쪽이 싣는 항목 수(설계서 3.8.4 — 엔진은 200 · 400 까지 싣는다. RA 서버의 블록당 상한은 확인하지 못했다).
ITEMS_PER_BLOCK = 180
# RA 보고서 제목 상한(RA AiDraftCreate.title max_length).
TITLE_MAX = 255
# 엔진이 RA 에 남기는 심의 보고서 제목의 머리(HWAXAgentServer deliberation._RA_TITLE_HEAD). 리스크 심사 좌석의 RA 보고서 검색은 제목으로 거른다
# (D-18 — _risk_hide_prior_panels) — 과제를 알면 제목에 '[리스크심사 <과제코드> ' 가 있는 것, 모르면 이 머리로 시작하는 것을 좌석에게 주지
# 않는다. 종합 보고서 초안은 같은 과제의 판정을 통째로 싣고 있어 그 거름에 걸려야 한다 — 제목이 두 머리를 다 싣는다. 글자를 바꾸려면 그
# 리포와 같이 바꾼다(tests/test_parity.py 가 엔진 소스와 견준다).
ENGINE_TITLE_HEAD = "심의 — "
# 앱이 지은 판 제목 앞의 표지(synth.assemble_report — 근거 등급이 전부 경험칙일 때).
HEURISTIC_HEAD = "[가설 단계] "
TAGS: tuple[str, ...] = ("리스크심사", "종합보고서")
# 보내는 중(sending) 표시가 이보다 오래되면 죽은 시도로 보고 다시 잡게 한다(초) — 포털이 RA 호출 하나를 기다리는 한도보다 넉넉히 길다.
CLAIM_STALE_S = 900
# 원장 칸(rr_reports — 스키마 v9). 이 박스의 RA · 보낸 사람의 개인 공간의 것이라 반출 · 들여오기에 싣지 않는다(app/export.py).
LEDGER_COLUMNS: tuple[str, ...] = ("ra_state", "ra_report_id", "ra_url", "ra_pages_sent", "ra_pages_total", "ra_template", "ra_by",
                                   "ra_at", "ra_error")
# 적는 쪽이 준 까닭 글의 상한(원장 ra_error 한 칸).
ERROR_MAX = 300
# RA 가 주는 보고서 주소의 꼴(/w/<공간>/reports/<번호>) — 꼴이 맞고 그 번호가 적는 초안 번호일 때만 원장에 싣는다(에이전트 서버 _ra_report_url 과
# 같은 규칙 — 꼴이 다른 글을 주소 칸에 두지 않는다).
_URL_RE = re.compile(r"/w/[^/\s]+/reports/(\d+)")


# ---------------------------------------------------------------- 투영 — 저장된 쪽 → RA 쪽
def ra_pages(pages: Sequence[Mapping[str, Any]]) -> list[dict[str, list[str]]]:
    """저장된 판의 쪽(rr_reports.pages_gz — {blocks{background[], results[], recommendation[], minutes[]}})을 RA 쪽으로 — 쪽마다
    {블록: [글…]}. 항목은 1,900자에서 나누고(`registry.split_rich_text` — 줄 경계 먼저, 한 줄이 넘으면 그 줄만 자른다) 빈 글은 싣지 않는다.
    블록 하나에 한 쪽 ITEMS_PER_BLOCK 개까지 — 넘치면 그 저장 쪽을 RA 쪽 여럿으로 편다. 빈 블록은 그 쪽에서 뺀다(RA 는 내용 없는 블록을
    경고로 버린다). 블록마다 실린 글을 차례로 이으면 원문과 같다 — 버리는 글이 없다."""
    out: list[dict[str, list[str]]] = []
    for page in pages:
        blocks = page.get("blocks") if isinstance(page.get("blocks"), Mapping) else {}
        items = {block: [chunk for text in blocks.get(block) or () for chunk in registry.split_rich_text(str(text)) if chunk.strip()]
                 for block in BLOCKS}
        for n in range(math.ceil(max(len(v) for v in items.values()) / ITEMS_PER_BLOCK)):
            piece = {block: found[n * ITEMS_PER_BLOCK:(n + 1) * ITEMS_PER_BLOCK] for block, found in items.items()}
            out.append({block: found for block, found in piece.items() if found})
    return out


def ra_title(store: Any, target_key: str, report: Mapping[str, Any]) -> str:
    """초안 제목 — `심의 — [리스크심사 <과제코드> <target_key>] [가설 단계] 종합 보고서 v<n> [<완결 표기>]`. 머리 둘은 엔진의 D-18 거름이
    읽는 곳이다(ENGINE_TITLE_HEAD · 러너 질문 머리와 같은 꼴 — runner.panel_question). 상한을 넘으면 꼬리(완결 표기)에서 줄인다."""
    row = store.query_one("SELECT p.code AS code, t.project_id AS project_id FROM rr_targets t LEFT JOIN rr_projects p"
                          " ON p.id = t.project_id WHERE t.target_key = ?", (target_key,))
    code = (row["code"] or row["project_id"]) if row is not None else "-"
    heuristic = HEURISTIC_HEAD if str(report.get("title") or "").startswith(HEURISTIC_HEAD) else ""
    head = f"{ENGINE_TITLE_HEAD}[리스크심사 {code} {target_key}] {heuristic}종합 보고서 v{report['version_no']} ["
    return (head + f"{report['level_label']}]")[:TITLE_MAX]


def tags_of(target_key: str) -> list[str]:
    """초안의 자유 태그 — 판정(verdict)은 태그로 싣지 않는다."""
    return [*TAGS, f"hwax:target:{target_key}"]


# ---------------------------------------------------------------- 원장
def _row(store: Any, report_uid: str) -> dict | None:
    row = store.query_one(f"SELECT report_uid, target_key, version_no, level_label, title, pages_gz, {', '.join(LEDGER_COLUMNS)}"
                          " FROM rr_reports WHERE report_uid = ?", (report_uid,))
    return dict(row) if row is not None else None


def view(row: Mapping[str, Any] | None) -> dict | None:
    """원장의 바깥 모양 — {state, report_id, url, pages_sent, pages_total, template, by, at, error}. 보낸 적이 없으면 None."""
    if row is None or all(row.get(column) is None for column in LEDGER_COLUMNS):
        return None
    return {"state": row["ra_state"], "report_id": row["ra_report_id"], "url": row["ra_url"], "pages_sent": row["ra_pages_sent"],
            "pages_total": row["ra_pages_total"], "template": row["ra_template"], "by": row["ra_by"], "at": row["ra_at"],
            "error": row["ra_error"]}


def view_of(store: Any, report_uid: str) -> dict | None:
    """그 판의 RA 초안 기록(보고서 읽기 답의 `ra` 칸 — 문이 켜진 박스에서만 싣는다)."""
    return view(_row(store, report_uid))


def _set(store: Any, report_uid: str, **columns: Any) -> None:
    names = list(columns)
    store.execute(f"UPDATE rr_reports SET {', '.join(f'{name} = ?' for name in names)} WHERE report_uid = ?",
                  [*(columns[name] for name in names), report_uid])


# ---------------------------------------------------------------- 내주기 — 재료와 「보내는 중」 잡기
def material(store: Any, report_uid: str, *, actor: str, template: tuple[str, int], now: int | None = None) -> dict:
    """그 판을 RA 초안으로 만들 재료를 내주고 「보내는 중」 을 잡는다. 반환 {already, ra(원장)} — already 가 참이면 이미 다 실린 판이라 재료가
    없다(아무것도 잡지 않는다). 거짓이면 {title, tags, template{id, version}, pages[{블록: [글…]}], pages_total, orphan_possible} 가 함께 온다.

    원장의 `ra.report_id` · `ra.pages_sent` 가 이어 보낼 자리다 — 번호가 없으면 1쪽으로 초안을 만들 차례고, 있으면 그 초안의 pages_sent 다음
    쪽부터 붙일 차례다. 초안이 선 판은 만든 사람만 잇는다(초안이 그 사람의 RA 개인 공간에 있다). 「보내는 중」 인 판은 둘째 호출을 받지
    않는다(409) — 그 표시가 CLAIM_STALE_S 보다 낡으면 죽은 시도로 보고 다시 잡는다. 그때 초안 번호가 없으면 앞 시도가 RA 에 초안을 만들고 번호를
    적지 못했을 수 있다(`orphan_possible`)."""
    now = common.now_epoch() if now is None else int(now)
    row = _row(store, report_uid)
    if row is None:
        raise AppError("report_absent", f"보고서 판이 없다 — {report_uid}.", 404)
    if row["ra_state"] == "sent":
        return {"already": True, "ra": view(row)}
    pages = ra_pages(json.loads(gzip.decompress(row["pages_gz"]).decode("utf-8")))
    if not pages:
        raise AppError("ra_report_empty", "이 판에는 보낼 쪽이 없다(폐기로 쪽이 비워졌거나 빈 판이다).", 409)
    if row["ra_report_id"] is not None and row["ra_by"] != actor:
        raise AppError("ra_report_other_author",
                       f"이 판의 RA 초안(#{row['ra_report_id']})은 {row['ra_by']} 이 만들다 멈췄다 — 초안이 그 사람의 RA 개인 공간에 있어 그"
                       " 사람만 이어 보낸다.", 409, detail={"by": row["ra_by"], "ra": view(row)})
    template_text = f"{template[0]}@{template[1]}"
    claimed = store.execute(
        "UPDATE rr_reports SET ra_state = 'sending', ra_by = ?, ra_at = ?, ra_error = NULL, ra_pages_total = ?, ra_template = ?"
        " WHERE report_uid = ? AND (ra_state IS NULL OR ra_state = 'partial' OR (ra_state = 'sending' AND COALESCE(ra_at, 0) <= ?))"
        " AND (ra_report_id IS NULL OR ra_by = ?)",
        (actor, now, len(pages), template_text, report_uid, now - CLAIM_STALE_S, actor))
    current = _row(store, report_uid) or row
    if claimed != 1:
        if current["ra_state"] == "sent":
            return {"already": True, "ra": view(current)}
        raise AppError("ra_report_in_progress",
                       f"이 판은 지금 RA 로 보내는 중이다({current['ra_by']}) — 끝난 뒤 다시 부른다. 그 시도가 죽었으면 {CLAIM_STALE_S // 60}분"
                       " 뒤에 다시 잡을 수 있다.", 409, detail={"by": current["ra_by"], "ra": view(current)})
    return {"already": False, "title": ra_title(store, row["target_key"], row), "tags": tags_of(row["target_key"]),
            "template": {"id": template[0], "version": template[1]}, "pages": pages, "pages_total": len(pages),
            "ra": view(current),
            # 낡은 「보내는 중」 을 다시 잡았는데 초안 번호가 없다 — 앞 시도가 RA 에 초안을 남겼을 수 있다(확인할 길이 없다).
            "orphan_possible": row["ra_state"] == "sending" and row["ra_report_id"] is None}


# ---------------------------------------------------------------- 적기 — RA 에 쓴 결과
def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AppError("E100", f"{name} 는 0 이상의 정수다 — {value!r}.", 422)
    return value


def record(store: Any, report_uid: str, *, actor: str, report_id: Any = None, url: Any = None, pages_sent: Any = None,
           error: Mapping[str, Any] | None = None, unknown: bool = False, now: int | None = None) -> dict:
    """RA 에 쓴 결과를 원장에 적는다 — 재료를 받아 간(「보내는 중」 을 잡은) 그 사람만. 반환 {ra(원장), advanced(이번에 늘어난 실린 쪽 수),
    created(이번에 초안 번호가 처음 적혔나)}.

    적는 것은 사실이다 — 초안 번호(`report_id`) · 주소(`url`) · RA 에 실린 쪽 수(`pages_sent`) · 멈춘 까닭(`error{reason, text}`). 상태는 앱이
    정한다. 까닭 없이 전부 실렸으면 sent, 덜 실렸으면 「보내는 중」 그대로다(초안 번호를 먼저 적어 둔다 — 그 뒤에 끊겨도 초안을 잃지 않는다).
    까닭이 있으면 — 초안이 섰으면 partial(만든 사람이 다음 쪽부터 잇는다), 초안이 없고 확실한 거절이면 보낸 적 없는 상태로 돌린다(곧바로 다시 부를
    수 있다), 초안이 없는데 결과를 모르면(`unknown` — 만드는 호출이 불통 · 시간 초과로 끝났다) 「보내는 중」 으로 남긴다(곧바로 다시 만들면
    초안이 둘이 될 수 있다 — CLAIM_STALE_S 뒤에 다시 잡는다). 실린 쪽 수는 줄어들지 않고 보낼 쪽 수를 넘지 않는다. 이미 적힌 초안 번호와 다른
    번호는 받지 않는다."""
    now = common.now_epoch() if now is None else int(now)
    row = _row(store, report_uid)
    if row is None:
        raise AppError("report_absent", f"보고서 판이 없다 — {report_uid}.", 404)
    had_id, had_sent, total = row["ra_report_id"], int(row["ra_pages_sent"] or 0), int(row["ra_pages_total"] or 0)
    given_id = None if report_id is None else _count(report_id, "report_id")
    if given_id == 0:
        raise AppError("E100", "report_id 는 1 이상이다.", 422)
    sent = had_sent if pages_sent is None else _count(pages_sent, "pages_sent")
    if row["ra_state"] != "sending" or row["ra_by"] != actor:
        # 다 실린 판에 같은 사실을 다시 적는 것(답을 잃고 다시 부른 것)은 그대로 받는다 — 그 밖에는 재료를 받아 간 사람이 아니다.
        if (row["ra_state"] == "sent" and row["ra_by"] == actor and error is None and given_id in (None, had_id)
                and sent == had_sent):
            return {"ra": view(row), "advanced": 0, "created": False}
        raise AppError("ra_report_not_claimed",
                       "이 판의 재료를 받아 간(보내는 중인) 사람만 결과를 적는다 — 먼저 재료를 받는다.", 409,
                       detail={"by": row["ra_by"], "ra": view(row)})
    if had_id is not None and given_id not in (None, had_id):
        raise AppError("ra_report_id_conflict",
                       f"이 판에는 이미 RA 초안 #{had_id} 가 적혀 있다 — 다른 번호(#{given_id})로 바꾸지 않는다.", 409,
                       detail={"ra": view(row)})
    known_id = had_id if had_id is not None else given_id
    if sent < had_sent or sent > total:
        raise AppError("E100", f"pages_sent 는 {had_sent} 이상 {total} 이하다(실린 쪽 수는 줄지 않는다) — {sent}.", 422)
    if sent and known_id is None:
        raise AppError("E100", "초안 번호(report_id) 없이 실린 쪽을 적을 수 없다.", 422)
    columns: dict[str, Any] = {"ra_report_id": known_id, "ra_pages_sent": sent if known_id is not None else row["ra_pages_sent"]}
    hit = _URL_RE.fullmatch(url) if isinstance(url, str) else None
    if hit is not None and known_id is not None and int(hit.group(1)) == known_id:
        columns["ra_url"] = url
    if error is None:
        done = known_id is not None and sent == total
        columns.update(ra_state="sent" if done else "sending", ra_error=None, ra_at=now)
    else:
        reason = " ".join(str(error.get("reason") or "failed").split())[:40]
        text = " ".join(str(error.get("text") or "").split())
        columns["ra_error"] = f"{reason}: {text}"[:ERROR_MAX]
        if known_id is not None:
            columns["ra_state"] = "partial"
        elif not unknown:
            columns["ra_state"] = None
    _set(store, report_uid, **columns)
    return {"ra": view(_row(store, report_uid)), "advanced": (sent - had_sent) if known_id is not None else 0,
            "created": had_id is None and known_id is not None}
