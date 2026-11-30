# 포털 상호작용 원장의 읽기 창구 — 끝난 심사 잡 · 종합 보고서 판을 증분으로 낸다(공유 비밀 · 서비스만, HWAXPortal docs/interaction-data S7)
"""포털 수집기(HWAXPortal `app/interactions/collector.py` 의 원천 `risk`)가 주기마다 부른다. 이 앱이 밀지 않는다 — 어느 쪽이 내려가 있어도
다음 읽기에 따라잡는다(에이전트 서버 `/delib/conversations` 와 같은 꼴).

문 — 비밀(secrets.env 의 HWAXRISK_INTERACTIONS_SECRET)이 비면 창구가 꺼져 503 이고 아무것도 내지 않는다. 비밀은 머리 `X-Hwax-Interactions-Secret`
로 받는다 — `Authorization` 은 허브 Caddy 관문(forward_auth)의 몫이라 거기에 실을 수 없다(관문은 허브가 아는 토큰만 통과시킨다). 틀리면 401.
사람 신원 머리(게이트웨이 단언 · 위임 · 신원 머리 · 허브 세션 쿠키)를 실은 호출은 403 — 모든 사람의 심사를 내므로 서비스만 부른다. 허브 관문이
싣는 X-Heax-User-Email 은 보지 않는다 — 관문을 지난 모든 요청(서비스 토큰 포함)에 실리고, 이 앱은 그 머리를 어디서도 믿지 않는다(identity.py).

항목 둘.
  · job    — 끝난 잡(completed · failed · cancelled) 하나. 잡 머리 · 요청자 · 메모 · 대상 · 과제 · 그 잡이 낸 것(카드 대조는 셀 수 · 전문가 요약 ·
             항목, 패널 · 쟁점 잡은 패널 표지 · 쟁점 결과 · 항목, 종합 잡은 요약 표지). 시각은 잡 행의 updated_at(끝낸 전이가 쓴다).
  · report — 종합 보고서 판(rr_reports) 하나. 판 머리와 마크다운 본문(synth.render_report_md — 웹 · MCP 가 읽는 것과 같은 글).
패널 발언 · 결정문은 싣지 않고 포털 대화 id(conv_id)만 표지로 단다 — 웹 패널은 포털 대화 저장소에 이미 남고 포털 수집기가 그 대화(S1)를 따로
옮긴다. 포털 대화가 없는 패널(MCP 로 낸 결과 등)만 결정문을 싣는다. 좌석 도구 호출 원문(rr_panel_calls)은 그 포털 대화와 게이트웨이 수집 창고(S3)가
본다 — 여기서는 싣지 않는다.

커서 — (시각, 열쇠) 차례. since 보다 늦거나, 같은 시각이면 열쇠가 after 보다 큰 것. after 가 비면 since 이상이다(경계는 다시 나올 수 있다 —
포털이 UNIQUE(source, source_ref) 로 하나로 만든다). 한 시각에 limit 보다 많이 몰려도 열쇠가 커서를 민다. 끝난 지 SETTLE_S 가 지난 것만 낸다 —
시각을 잡고 커밋하기까지의 틈(같은 초에 더 작은 열쇠가 늦게 커밋되면 커서가 이미 지나간다)을 덮는다.

크기 — 원문 무기한이 원칙이지만 한 칸이 터무니없이 크면 앞부분만 싣고 원래 크기 · 전체 sha256 · truncated 를 단다(게이트웨이 수집 창고와 같은 생각).
한 쪽 전체도 PAGE_MAX_CHARS 를 넘기면 거기서 끊는다(적어도 한 항목). 비밀 · 토큰은 싣지 않는다(잡 params 의 칸을 골라 싣고 자격 칸은 kind 만).
폐기된 과제(status purged)의 대상은 내지 않는다.

폐기 전하기(HWAXPortal docs/interaction-data IX-23 · IX-24) — 폐기 전에 이미 옮긴 줄은 포털 원장에 남는다. 그래서 쪽마다 폐기한 과제 목록(purged —
과제 id · 폐기 시각 · 그 과제의 대상 열쇠)을 따로 싣고 포털이 그 대상의 줄을 지운다. 커서는 항목과 따로인 (폐기 시각, 과제 id) 차례이고 같은 SETTLE_S 를
기다린다. 칸을 더했을 뿐이라 계약 낱말은 그대로다(옛 포털은 모르는 칸을 읽지 않는다 · 옛 이 앱은 purged_* 인자를 모르는 인자로 버린다)."""
from __future__ import annotations

import gzip
import hmac
import json
import logging
from collections import Counter
from typing import Any, Mapping

from fastapi import APIRouter, Request

from app import config
from app.common import now_epoch, sha256_hex
from app.errors import AppError
from app.risk_store import get_store

log = logging.getLogger("hwax_risk.interactions")

CONTRACT = "risk-interactions/1"         # 포털 collector.RISK_CONTRACT 와 같아야 한다(포털 시험이 이 줄을 읽어 견준다)
PATH = "/internal/interactions"          # 라우터 접두 /api 아래 — 허브로는 <apps>/hwax_risk/api/internal/interactions
SECRET_HEADER = "x-hwax-interactions-secret"
# 사람 신원 머리 — 게이트웨이 SSO 단언 · 게이트웨이 위임 이메일 · 게이트웨이 · 포털의 사람 신원 머리. 쿠키 heax_access_token(허브 세션)도 사람이다.
HUMAN_HEADERS: tuple[str, ...] = ("x-heax-sso-assertion", "x-hwax-delegate-email", "x-hwax-user")
HUMAN_COOKIE = "heax_access_token"
LIMIT_DEFAULT = 20
LIMIT_MAX = 50
SETTLE_S = 120
FINISHED_STATES: tuple[str, ...] = ("completed", "failed", "cancelled")
MEMO_MAX = 100_000                       # 사람이 쓴 메모 — 넘으면 앞부분 · 크기 · sha256
DECISION_MAX = 20_000                    # 포털 대화가 없는 패널의 결정문
ERROR_MAX = 2_000
SUMMARY_MAX = 2_000                      # 전문가 요약(원장은 1500자 안이다)
REPORT_MAX = 1_000_000                   # 보고서 마크다운
FINDINGS_MAX = 500
PANELS_MAX = 200
EXPERTS_MAX = 100
ITEM_MAX_CHARS = 2_000_000               # 항목 하나 — 넘으면 결정문 글부터 뗀다(크기 · sha256 은 남긴다)
PAGE_MAX_CHARS = 8_000_000               # 한 쪽 — 넘으면 거기서 끊는다(적어도 한 항목)
PURGED_MAX = 100                         # 한 쪽에 싣는 폐기 과제 수 — 넘으면 purged_complete 가 거짓이고 다음 부름이 잇는다
PURGED_TARGETS_MAX = 5_000               # 폐기 과제 하나의 대상 열쇠 — 넘으면 앞부분 · target_keys_truncated(포털은 과제 id 로도 지운다)
_PANEL_KIND = {"panels": "coverage", "issues": "issue"}   # 패널 러너 잡의 종류 → 그 잡이 편성하는 패널 종류(rr_panels.kind)

router = APIRouter(prefix="/api")


# ---------------------------------------------------------------- 작은 도구
def _loads(text: Any, default: Any) -> Any:
    try:
        value = json.loads(text) if text else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _clip(text: Any, cap: int) -> dict | None:
    """긴 글 — {text, chars, sha256, truncated}. sha256 · chars 는 자르기 전 전체 글의 값이다. 비면 None."""
    if text is None or text == "":
        return None
    s = str(text)
    return {"text": s[:cap], "chars": len(s), "sha256": sha256_hex(s), "truncated": len(s) > cap}


def _short(text: Any, cap: int) -> str | None:
    return None if text is None else str(text)[:cap]


def _target_project(store: Any, target_key: str) -> tuple[dict | None, dict | None]:
    """대상 · 과제 머리 — 판정은 읽는 때의 값이다(as_of 를 보는 쪽이 단다)."""
    t = store.query_one(
        "SELECT target_key, kind, ref_id, project_id, base_project_id, flow, level, level_label, close_level, verdict_candidate,"
        " verdict_final, verdict_note, verdict_by, verdict_at, owner_sub FROM rr_targets WHERE target_key = ?", (target_key,))
    if t is None:
        return None, None
    p = store.query_one(
        "SELECT id, code, name, stage, sp_task, classification, lifecycle, mcp_visibility, corpus_excluded, excluded_reason, owner_sub"
        " FROM rr_projects WHERE id = ?", (t["project_id"],))
    target = {k: t[k] for k in ("target_key", "kind", "ref_id", "base_project_id", "flow", "level", "level_label", "close_level",
                                 "verdict_candidate", "verdict_final", "verdict_note", "verdict_by", "verdict_at")}
    project = None if p is None else {"project_id": p["id"], "code": p["code"], "name": p["name"], "stage": p["stage"],
                                      "sp_task": p["sp_task"], "classification": p["classification"], "lifecycle": p["lifecycle"],
                                      "mcp_visibility": p["mcp_visibility"], "corpus_excluded": bool(p["corpus_excluded"]),
                                      "excluded_reason": p["excluded_reason"], "owner": p["owner_sub"]}
    return target, project


def _findings(store: Any, panel_ids: list[str], review_ids: list[str]) -> tuple[list[dict], int]:
    """그 잡이 낸 항목 — 패널 길은 panel_id, 카드 대조는 출처 칸(source_kind card_review · source_id = 전문가의 review_id). 앞
    FINDINGS_MAX 개와 전체 수."""
    if not panel_ids and not review_ids:
        return [], 0
    where = " OR ".join(w for w in (f"panel_id IN ({','.join('?' * len(panel_ids))})" if panel_ids else "",
                                    f"(source_kind = 'card_review' AND source_id IN ({','.join('?' * len(review_ids))}))"
                                    if review_ids else "") if w)
    rows = store.query(
        "SELECT finding_id, panel_id, source_kind, source_id, agent_key, unit_id, origin, direction, domain, mechanism, mechanism_detail,"
        " change_kind, subject_key, severity, judgement, evidence_grade, precedent, requirement_ref, status, cluster_key FROM rr_findings"
        f" WHERE {where} ORDER BY finding_id", (*panel_ids, *review_ids))
    return [dict(r) for r in rows[:FINDINGS_MAX]], len(rows)


# ---------------------------------------------------------------- 잡 항목
def _job_panels(store: Any, job: Mapping[str, Any]) -> list[dict]:
    """그 잡이 편성한 패널 — 패널 행에 잡 id 칸이 없어 창으로 고른다(같은 대상 · 그 잡의 종류 · 잡이 선 뒤 ~ 끝난 시각에 만든 패널). 두 길(GLM ·
    Claude)의 같은 종류 잡이 한 대상에서 겹치면 섞일 수 있다 — 항목에 panels_by 'window' 로 밝힌다."""
    kind = _PANEL_KIND.get(str(job["mode"] or "panels"))
    if kind is None:
        return []
    rows = store.query(
        "SELECT id, panel_no, kind, issue_id, tier, status, engine, tool_mode, conv_id, rounds, model_json, decision_text,"
        " llm_calls, started_at, ended_at, error FROM rr_panels WHERE target_key = ? AND kind = ? AND created_at >= ? AND created_at <= ?"
        " ORDER BY panel_no", (job["target_key"], kind, job["created_at"], job["at"]))
    out = []
    for r in rows[:PANELS_MAX]:
        model = _loads(r["model_json"], {})
        out.append({"panel_id": r["id"], "panel_no": r["panel_no"], "kind": r["kind"], "issue_id": r["issue_id"], "tier": r["tier"],
                    "status": r["status"], "engine": r["engine"], "tool_mode": r["tool_mode"], "conv_id": r["conv_id"],
                    "rounds": r["rounds"], "model": model.get("model"), "llm_calls": r["llm_calls"], "started_at": r["started_at"],
                    "ended_at": r["ended_at"], "error": _short(r["error"], ERROR_MAX),
                    # 포털 대화가 있으면 결정문은 그 대화(S1)에 있다 — 표지(conv_id)만. 없을 때만 글을 싣는다.
                    "decision": None if r["conv_id"] else _clip(r["decision_text"], DECISION_MAX)})
    return out


def _job_issues(store: Any, panel_ids: list[str]) -> list[dict]:
    if not panel_ids:
        return []
    marks = ",".join("?" * len(panel_ids))
    out = []
    for r in store.query("SELECT issue_id, anchor_cluster_key, unit_id, types_json, p_class, priority, rank, state, state_reason, outcome,"
                         f" outcome_json, panel_id, attempts FROM rr_issues WHERE panel_id IN ({marks}) ORDER BY rank, issue_id",
                         tuple(panel_ids)):
        res = _loads(r["outcome_json"], {})
        out.append({"issue_id": r["issue_id"], "anchor_cluster_key": r["anchor_cluster_key"], "unit_id": r["unit_id"],
                    "types": _loads(r["types_json"], []), "p_class": r["p_class"], "priority": r["priority"], "rank": r["rank"],
                    "state": r["state"], "state_reason": r["state_reason"], "outcome": r["outcome"], "panel_id": r["panel_id"],
                    "attempts": r["attempts"], **{k: res.get(k) for k in ("severity_after", "judgement_after", "grade_after", "contest_note")}})
    return out


def _job_cells(store: Any, job_id: str) -> dict | None:
    rows = store.query("SELECT state, n_fail, n_warning, n_ok, n_na, n_undetermined, llm_calls, tokens_in, tokens_out FROM rr_review_cells"
                       " WHERE run_id = ?", (job_id,))
    if not rows:
        return None
    total = lambda col: sum(int(r[col] or 0) for r in rows)  # noqa: E731
    return {"total": len(rows), "by_state": dict(sorted(Counter(str(r["state"]) for r in rows).items())),
            **{c: total(c) for c in ("n_fail", "n_warning", "n_ok", "n_na", "n_undetermined", "llm_calls", "tokens_in", "tokens_out")}}


def _job_experts(store: Any, job_id: str) -> tuple[list[dict], list[str]]:
    rows = store.query("SELECT agent_key, domain, review_id, state, findings_n, coverage_status, card_basis, model, summary_md,"
                       " finalized_at FROM rr_expert_reports WHERE run_id = ? ORDER BY review_order, agent_key", (job_id,))
    experts = [{"agent_key": r["agent_key"], "domain": r["domain"], "state": r["state"], "findings_n": r["findings_n"],
                "coverage_status": r["coverage_status"], "card_basis": r["card_basis"], "model": r["model"],
                "finalized_at": r["finalized_at"], "summary": _short(r["summary_md"], SUMMARY_MAX)} for r in rows[:EXPERTS_MAX]]
    return experts, [str(r["review_id"]) for r in rows]


def _job_summaries(store: Any, job_id: str) -> list[dict]:
    """종합 잡의 요약 — 서술 글은 싣지 않는다(그 글은 보고서 판에 들고 report 항목이 본문을 낸다)."""
    return [dict(r) for r in store.query(
        "SELECT summary_id, scope_kind, scope_key, state, state_reason, model, attempts, finished_at FROM rr_summaries WHERE run_id = ?"
        " ORDER BY scope_kind, scope_key", (job_id,))]


def job_item(store: Any, row: Mapping[str, Any]) -> dict:
    params = _loads(row["params_json"], {})
    chain = _loads(row["chain_json"], {})
    mode = str(row["mode"] or "panels")
    target, project = _target_project(store, row["target_key"])
    panels = _job_panels(store, row)
    panel_ids = [p["panel_id"] for p in panels]
    experts, review_ids = _job_experts(store, row["id"]) if mode == "reviews" else ([], [])
    findings, findings_total = _findings(store, panel_ids, review_ids)
    consent = params.get("consent_external") if isinstance(params.get("consent_external"), Mapping) else {}
    item = {
        "kind": "job", "key": f"job:{row['id']}", "at": int(row["at"]),
        "job_id": row["id"], "mode": mode, "tier": row["tier"], "state": row["state"], "state_by": row["state_by"],
        "error": _short(row["error"], ERROR_MAX), "created_at": row["created_at"], "finished_at": int(row["at"]),
        "requester": params.get("requester") or row["owner_sub"], "owner": row["owner_sub"],
        # 자격은 종류(kind)와 그 PAT 의 이메일만 — 토큰 원문은 원장에도 없다.
        "credential": (params.get("credential") or {}).get("kind") if isinstance(params.get("credential"), Mapping)
        else params.get("credential"), "credential_email": row["credential_email"],
        "llm": "claude" if params.get("llm") == "claude" else "glm", "consent_source": params.get("consent_source"),
        "consent_external_by": consent.get("by"), "modifiers": list(params.get("modifiers") or []),
        "memo": _clip(params.get("user_memo"), MEMO_MAX), "exclude_evidence_n": len(params.get("exclude_evidence") or []),
        "scope": params.get("scope"), "panels_done": row["panels_done"], "panels_total": row["panels_total"],
        "chain": {k: chain.get(k) for k in ("root_job_id", "prev_job_id", "stage", "round")} if chain else None,
        "target": target, "project": project,
        "panels": panels, "panels_by": "window" if panels else None,
        "issues": _job_issues(store, panel_ids) if mode == "issues" else [],
        "cells": _job_cells(store, row["id"]) if mode == "reviews" else None,
        "experts": experts,
        "summaries": _job_summaries(store, row["id"]) if mode == "synth" else [],
        "findings": findings, "findings_total": findings_total,
        "trimmed": [],
    }
    if len(json.dumps(item, ensure_ascii=False)) > ITEM_MAX_CHARS:
        for p in item["panels"]:
            if p["decision"]:
                p["decision"]["text"] = None
                p["decision"]["truncated"] = True
        item["trimmed"].append("decisions")
    if len(json.dumps(item, ensure_ascii=False)) > ITEM_MAX_CHARS:
        item["findings"] = item["findings"][:50]
        if item["memo"]:
            item["memo"]["text"] = item["memo"]["text"][:10_000]
            item["memo"]["truncated"] = True
        item["trimmed"].append("findings")
    return item


# ---------------------------------------------------------------- 보고서 항목
def report_item(store: Any, row: Mapping[str, Any]) -> dict:
    from app import synth  # noqa: PLC0415 — synth 는 등록부 · 완결 · 요약을 거쳐 무겁다.

    target, project = _target_project(store, row["target_key"])
    try:
        pages = json.loads(gzip.decompress(row["pages_gz"]).decode("utf-8"))
        text = synth.render_report_md({"pages": pages, "title": row["title"]}, part="full")
        unreadable = False
    except (OSError, EOFError, ValueError, KeyError, TypeError, AppError):
        text, unreadable = None, True
    return {
        "kind": "report", "key": f"report:{row['report_uid']}", "at": int(row["at"]),
        "report_uid": row["report_uid"], "version_no": row["version_no"], "trigger": row["trigger"], "flow": row["flow"],
        "level": row["level"], "level_label": row["level_label"], "narrative_state": row["narrative_state"], "title": row["title"],
        "counts": _loads(row["counts_json"], {}), "pages_n": row["pages_n"], "owner": row["owner_sub"],
        "target": target, "project": project, "text": _clip(text, REPORT_MAX), "unreadable": unreadable,
    }


# ---------------------------------------------------------------- 쪽
_PURGE_JOIN = ("LEFT JOIN rr_targets t ON t.target_key = {a}.target_key LEFT JOIN rr_projects p ON p.id = t.project_id")
_CURSOR = "({at} > :since OR ({at} = :since AND {key} > :after))"


def _rows(store: Any, kind: str, *, since: float, after: str, until: int, n: int) -> list:
    if kind == "job":
        at, key = "j.updated_at", "('job:' || j.id)"
        sql = ("SELECT j.id, j.target_key, j.owner_sub, j.tier, j.state, j.state_by, j.params_json, j.credential_email, j.panels_done,"
               f" j.panels_total, j.error, j.created_at, j.mode, j.chain_json, {at} AS at, {key} AS k FROM rr_jobs j "
               + _PURGE_JOIN.format(a="j") + f" WHERE j.state IN ({','.join(repr(s) for s in FINISHED_STATES)})")
    else:
        at, key = "r.created_at", "('report:' || r.report_uid)"
        sql = ("SELECT r.report_uid, r.target_key, r.owner_sub, r.version_no, r.trigger, r.flow, r.level, r.level_label,"
               f" r.narrative_state, r.title, r.counts_json, r.pages_gz, r.pages_n, {at} AS at, {key} AS k FROM rr_reports r "
               + _PURGE_JOIN.format(a="r") + " WHERE 1 = 1")
    sql += (" AND COALESCE(p.status, '') <> 'purged' AND " + f"{at} <= :until AND " + _CURSOR.format(at=at, key=key)
            + f" ORDER BY {at}, {key} LIMIT :n")
    return store.query(sql, {"since": since, "after": after, "until": until, "n": n})


def purged(store: Any, since: float = 0.0, after: str = "", *, until: int) -> dict:
    """폐기한 과제 — {purged: [{project_id, purged_at, target_keys, target_keys_truncated}], next_purged_since, next_purged_after,
    purged_complete}. (폐기 시각, 과제 id) 오름차순 · 폐기한 지 SETTLE_S 가 지난 것만(폐기 트랜잭션은 시각을 잡고 커밋하기까지 틈이 있다)."""
    rows = store.query(
        "SELECT id, purged_at FROM rr_projects WHERE status = 'purged' AND purged_at IS NOT NULL AND purged_at <= :until"
        " AND (purged_at > :since OR (purged_at = :since AND id > :after)) ORDER BY purged_at, id LIMIT :n",
        {"since": since, "after": after, "until": until, "n": PURGED_MAX + 1})
    out = []
    for r in rows[:PURGED_MAX]:
        keys = [t["target_key"] for t in store.query("SELECT target_key FROM rr_targets WHERE project_id = ? ORDER BY target_key LIMIT ?",
                                                      (r["id"], PURGED_TARGETS_MAX + 1))]
        out.append({"project_id": r["id"], "purged_at": int(r["purged_at"]), "target_keys": keys[:PURGED_TARGETS_MAX],
                    "target_keys_truncated": len(keys) > PURGED_TARGETS_MAX})
    last = out[-1] if out else None
    return {"purged": out, "next_purged_since": last["purged_at"] if last else since,
            "next_purged_after": last["project_id"] if last else after, "purged_complete": len(rows) <= PURGED_MAX}


def feed(store: Any, since: float = 0.0, after: str = "", limit: int = LIMIT_DEFAULT, *, now: int | None = None,
         purged_since: float = 0.0, purged_after: str = "") -> dict:
    """한 쪽 — {contract, items, next_since, next_after, complete} 와 폐기 목록(purged · next_purged_since · next_purged_after ·
    purged_complete — purged() 참조). items 는 (at, key) 오름차순이고 next_* 는 마지막 항목의 자리(없으면 받은 자리).
    complete 는 이 쪽 뒤에 더 낼 것이 없다(끝난 지 SETTLE_S 가 안 된 것은 다음 부름에 나온다)."""
    lim = max(1, min(int(limit), LIMIT_MAX))
    until = int(now_epoch() if now is None else now) - SETTLE_S
    rows = sorted([("job", r) for r in _rows(store, "job", since=since, after=after, until=until, n=lim + 1)]
                  + [("report", r) for r in _rows(store, "report", since=since, after=after, until=until, n=lim + 1)],
                  key=lambda kr: (int(kr[1]["at"]), str(kr[1]["k"])))
    items: list[dict] = []
    size = 0
    for kind, row in rows[:lim]:
        it = job_item(store, row) if kind == "job" else report_item(store, row)
        n = len(json.dumps(it, ensure_ascii=False))
        if items and size + n > PAGE_MAX_CHARS:
            break
        items.append(it)
        size += n
    last = items[-1] if items else None
    return {"contract": CONTRACT, "items": items,
            "next_since": last["at"] if last else since, "next_after": last["key"] if last else after,
            "complete": len(items) == len(rows), **purged(store, purged_since, purged_after, until=until)}


# ---------------------------------------------------------------- 창구
def _guard(request: Request) -> None:
    """문 — 비밀이 비면 503(꺼짐), 틀리면 401, 사람 신원 머리 · 허브 세션 쿠키가 실렸으면 403. 비밀 대조가 먼저다(에이전트 서버 창구와 같은 차례)."""
    secret = config.interactions_secret()
    if not secret:
        raise AppError("interactions_off", "상호작용 원장 읽기 창구가 꺼져 있다 — secrets.env 에 HWAXRISK_INTERACTIONS_SECRET 이 없다.", 503)
    got = request.headers.get(SECRET_HEADER, "")
    if not hmac.compare_digest(got.encode("utf-8"), secret.encode("utf-8")):
        raise AppError("interactions_secret_mismatch", f"상호작용 원장 읽기 비밀({SECRET_HEADER})이 맞지 않는다.", 401)
    human = [h for h in HUMAN_HEADERS if (request.headers.get(h) or "").strip()]
    if human or (request.cookies.get(HUMAN_COOKIE) or "").strip():
        raise AppError("service_only", "이 창구는 포털 수집기(서비스)만 부른다 — 사람 신원 머리 · 허브 세션 쿠키를 실은 호출은 받지 않는다"
                                       f"({', '.join(human) or HUMAN_COOKIE}).", 403)


@router.get(PATH)
def get_interactions(request: Request, since: float = 0.0, after: str = "", limit: int = LIMIT_DEFAULT,
                     purged_since: float = 0.0, purged_after: str = "") -> dict:
    _guard(request)
    if not (since >= 0.0) or limit < 1 or len(after) > 200 or not (purged_since >= 0.0) or len(purged_after) > 200:
        raise AppError("E100", "since · purged_since 는 0 이상의 epoch 초, limit 은 1 이상, after · purged_after 는 200자 안이다.", 422)
    return feed(get_store(), since, after, limit, purged_since=purged_since, purged_after=purged_after)
