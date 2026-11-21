# 종합 보고서 판을 그 사람의 자격으로 Report Archive 초안으로 보내는 문 — 쪽 투영 · 제목 · 원장(rr_reports.ra_*) · 이어 보내기
"""사용자 결정 2026-11-21 — 문만 짓고 기본은 끈다(`HWAXRISK_RA_REPORT_DRAFT`, docs/ra-report-draft.md).

앱 사본(rr_reports)이 정본이고 RA 초안은 그 투영이다. 저절로 보내지 않는다 — 사람이 부른 호출일 때만, 그 사람의 등록된 포털 PAT 로만
보낸다(자격은 부르는 쪽 routes 가 고른다 — 이 모듈과 ra_client 는 자격 저장소를 읽지 않는다). 한 판에 초안 하나다 — 만든 초안 번호를
원장에 적고 다시 부르면 그것을 돌려준다. 초안까지만 만든다 — 태그 달기 · 게시는 부르지 않는다.

꼴은 재설계 설계서(HWAXPortal docs/risk-review-redesign/reference/spec-wp4-issues-synthesis.md 3.8.4 · 3.8.5)를 따른다 — RA `deliberation`
템플릿의 블록 넷(background · results · recommendation · minutes)에 글 목록을 싣고, 항목은 1,900자에서 나누며(RA 는 항목 하나가 2,000자를
넘으면 보고서 전체를 거절한다), 블록 하나에 한 쪽 180개까지 실어 넘치면 다음 쪽으로 넘긴다. 1쪽은 미리보기(dry_run)로 경고를 본 뒤 만들고
2쪽부터 차례로 붙인다. 설계서와 다른 것은 둘이다 — 자동 전송(동기 틱 · 백오프)이 없고, 자격이 박스 쓰기 PAT 가 아니라 부른 사람의 것이다.
"""
from __future__ import annotations

import gzip
import json
import math
from typing import Any, Mapping, Sequence

from app import common, registry
from app.errors import AppError
from app.ra_client import RaReportClient, report_id_of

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
# 보내는 중(sending) 표시가 이보다 오래되면 죽은 시도로 보고 다시 잡게 한다(초) — 호출 하나의 기한(ra_client.SEND_DEADLINE_S 120초)보다 넉넉히 길다.
CLAIM_STALE_S = 900
# 원장 칸(rr_reports — 스키마 v9). 이 박스의 RA · 보낸 사람의 개인 공간의 것이라 반출 · 들여오기에 싣지 않는다(app/export.py).
LEDGER_COLUMNS: tuple[str, ...] = ("ra_state", "ra_report_id", "ra_url", "ra_pages_sent", "ra_pages_total", "ra_template", "ra_by",
                                   "ra_at", "ra_error")
# 실패 사유 낱말의 글 — ra_client 의 가름(_result)과 같은 낱말이고, 고칠 곳은 사람 자격의 것이다.
FAIL_TEXT: dict[str, str] = {
    "unauthorized": "게이트웨이 · RA 가 그 사람의 포털 PAT 를 받지 않는다(만료 · 폐기) — 웹 설정 화면에서 다시 등록한다",
    "read_only": "그 사람의 포털 PAT 가 읽기 전용이다(scopes 에 read 만)",
    "forbidden": "그 사람의 계정으로 RA 에 쓸 수 없다(포털 권한표 · 포털 '외부 연결' 의 RA 등록을 본다)",
    "tool_missing": "게이트웨이에 RA 보고서 도구가 없다(RA 백엔드가 붙어 있지 않다)",
    "rejected": "RA 가 받지 않았다",
    "not_found": "RA 가 그 보고서를 찾지 못했다(초안이 지워졌을 수 있다)",
    "transient": "게이트웨이 · RA 가 답하지 못했다(불통 · 시간 초과)",
    "no_report_id": "RA 의 답에서 보고서 번호를 읽지 못했다",
}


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


def _failed(code: str, text: str, row: Mapping[str, Any] | None, *, extra: str = "") -> AppError:
    """보내다 멈춘 까닭 — 읽기 전용 거절은 409 ra_pat_read_only(자격을 고칠 일), 그 밖은 502 ra_send_failed. detail 에 사유 낱말과 원장."""
    reason = FAIL_TEXT.get(code, code)
    detail = {"reason": code, "ra": view(row)}
    if code == "read_only":
        return AppError("ra_pat_read_only", f"{reason} — 게이트웨이가 RA 초안 쓰기를 거절했다. {text}{extra}", 409, detail=detail)
    return AppError("ra_send_failed", f"RA 초안을 보내지 못했다 — {reason}. {text}{extra}", 502, detail=detail)


def send(store: Any, report_uid: str, *, actor: str, client: RaReportClient, template: tuple[str, int],
         now: int | None = None) -> dict:
    """그 판을 RA 초안으로 보낸다(쪽 단위 · 이어 보내기). 반환 {ra(원장), created(이 호출이 초안을 만들었나), advanced(이 호출이 RA 에 실은
    쪽 수), warnings(RA 가 버렸다고 알린 것), orphan_possible(앞 시도가 RA 에 초안을 남겼을 수 있다)}.

    이미 다 보낸 판은 아무것도 부르지 않고 원장을 돌려준다. 초안이 선 판(partial)은 만든 사람만 잇는다 — 초안이 그 사람의 RA 개인 공간에
    있다. 보내는 중(sending)인 판은 둘째 호출을 받지 않는다(409) — 그 표시가 CLAIM_STALE_S 보다 낡으면 죽은 시도로 보고 다시 잡는다.
    확실한 거절(권한 · 템플릿 · 형식)은 원장을 보낸 적 없는 상태로 돌린다. 결과를 모르는 실패(불통 · 시간 초과 · 번호를 읽지 못함)는 초안을
    만드는 호출이었으면 sending 으로 남긴다 — 곧바로 다시 만들면 초안이 둘이 될 수 있다."""
    now = common.now_epoch() if now is None else int(now)
    row = _row(store, report_uid)
    if row is None:
        raise AppError("report_absent", f"보고서 판이 없다 — {report_uid}.", 404)
    if row["ra_state"] == "sent":
        return {"ra": view(row), "created": False, "advanced": 0, "warnings": [], "orphan_possible": False}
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
    if claimed != 1:
        current = _row(store, report_uid) or row
        if current["ra_state"] == "sent":
            return {"ra": view(current), "created": False, "advanced": 0, "warnings": [], "orphan_possible": False}
        raise AppError("ra_report_in_progress",
                       f"이 판은 지금 RA 로 보내는 중이다({current['ra_by']}) — 끝난 뒤 다시 부른다. 그 시도가 죽었으면 {CLAIM_STALE_S // 60}분"
                       " 뒤에 다시 잡을 수 있다.", 409, detail={"by": current["ra_by"], "ra": view(current)})
    # 낡은 sending 을 다시 잡았는데 초안 번호가 없다 — 앞 시도가 RA 에 초안을 만들고 번호를 적지 못했을 수 있다(확인할 길이 없다).
    orphan_possible = row["ra_state"] == "sending" and row["ra_report_id"] is None
    report_id, sent, created, warnings = row["ra_report_id"], int(row["ra_pages_sent"] or 0), False, []

    if report_id is None:
        draft = {"template_id": template[0], "template_version": template[1], "title": ra_title(store, row["target_key"], row),
                 "blocks": pages[0], "tags": tags_of(row["target_key"])}
        preview = client.create_draft(**draft, dry_run=True)
        if not preview["ok"]:                      # 미리보기는 만들지 않는다 — 어떤 실패든 보낸 적 없는 상태로 돌린다
            _set(store, report_uid, ra_state=None, ra_error=preview["text"])
            raise _failed(preview["code"], preview["text"], _row(store, report_uid))
        dropped = [str(w) for w in preview["result"].get("warnings") or ()]
        if dropped:
            _set(store, report_uid, ra_state=None, ra_error=f"template_mismatch: {dropped[0]}"[:300])
            raise AppError("ra_template_mismatch",
                           f"RA 템플릿 {template_text} 이 이 보고서의 블록을 받지 않는다 — 만들지 않았다(RA 는 형식이 맞지 않는 블록을 경고만"
                           " 내고 버린다). 박스의 템플릿 설정(HWAXRISK_RA_REPORT_TEMPLATE · _VERSION)을 본다.", 409,
                           detail={"warnings": dropped, "template": template_text})
        made = client.create_draft(**draft)
        found = report_id_of(made["result"]) if made["ok"] else None
        if found is None:
            code = made["code"] if not made["ok"] else "no_report_id"
            text = made["text"] if not made["ok"] else f"no_report_id: {common.canonical_json(made['result'])[:200]}"
            if made["ok"] or made["retry"]:        # 결과를 모른다 — sending 으로 남긴다(곧바로 다시 만들지 않게)
                _set(store, report_uid, ra_error=text)
                raise _failed(code, text, _row(store, report_uid),
                              extra=f" 초안이 생겼는지 알 수 없다 — RA 의 내 공간을 확인하고, {CLAIM_STALE_S // 60}분 뒤에 다시 부를 수 있다.")
            _set(store, report_uid, ra_state=None, ra_error=text)
            raise _failed(code, text, _row(store, report_uid))
        report_id, sent, created = found, 1, True
        warnings += [str(w) for w in made["result"].get("warnings") or ()]
        url = made["result"].get("url")
        _set(store, report_uid, ra_report_id=report_id, ra_url=url if isinstance(url, str) else None, ra_pages_sent=1,
             ra_state="partial" if len(pages) > 1 else "sent")
    start = sent
    for page_no in range(sent + 1, len(pages) + 1):
        added = client.add_page(report_id, page_no, pages[page_no - 1])
        if not added["ok"]:
            _set(store, report_uid, ra_state="partial", ra_error=added["text"])
            failure = _failed(added["code"], added["text"], _row(store, report_uid),
                              extra=f" 초안 #{report_id} 에 {sent}/{len(pages)}쪽까지 실렸다 — 다시 부르면 그 다음 쪽부터 잇는다.")
            failure.detail["advanced"] = sent - start + int(created)
            failure.detail["orphan_possible"] = orphan_possible
            raise failure
        sent = page_no
        warnings += [str(w) for w in added["result"].get("warnings") or ()]
        _set(store, report_uid, ra_pages_sent=sent)
    _set(store, report_uid, ra_state="sent", ra_error=None)
    return {"ra": view(_row(store, report_uid)), "created": created, "advanced": sent - start + int(created), "warnings": warnings,
            "orphan_possible": orphan_possible}
