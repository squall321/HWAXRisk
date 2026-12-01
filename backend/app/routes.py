# REST 라우터 /api(plan §8.2.3 계약표 전부) — 신원은 Depends(identity.current), 쓰기는 익명 401·owner_sub 소유권, 본문 로직은 전부 모듈 함수 호출
from __future__ import annotations

import base64
import dataclasses
import gzip
import hmac
import json
import logging
import math
import re
import secrets
import sqlite3
import time
from typing import Any, Callable, Literal, Mapping, Sequence

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, model_validator

from app import brief as brief_module
from app import character, config, diff as diff_module
from app import export as export_module
from app import identity, ir_builder, labels, learning, metrics, narrative, planner, ra_client, requirements, runner, sameas, taxonomy
from app import expert_report, review_cells, review_runner, sp_subject
from app import board_transform as board_transform_module
from app import locate as locate_module
from app import provenance as provenance_module
from app import roster as roster_module
from app import state as state_module
from app import units as units_module
from app import registry as registry_module
from app import issues as issues_module
from app import closure as closure_module
from app import synth as synth_module
from app import report_ra
from app.adapters import base as adapters_base
from app.adapters import ecad as ecad_adapter
from app.adapters import registry as adapters_registry
from app.adapters.dyna import CONTEXT_KIND as CONTEXT_CALL_KIND
from app import field_source
from app.common import canonical_json, http_client, new_uuid, now_epoch, parse_ref, sha256_hex
from app.errors import AppError
from app.risk_store import get_store

router = APIRouter(prefix="/api")
log = logging.getLogger("hwax_risk.routes")

PORTAL_TIMEOUT_S = 3.0
PAT_MIN_REMAINING_S = 86400
# 갈아 끼운 앞선 PAT 를 포털에서 폐기하는 호출의 한도 — 최선 노력이고 응답을 보낸 뒤에 돈다.
PAT_REVOKE_TIMEOUT_S = 2.0
# 테스트가 httpx.MockTransport 를 꽂는 자리. None 이면 실제 네트워크.
_portal_transport: httpx.BaseTransport | None = None


class PortalPatBody(BaseModel):
    pat: str | None
    # 등록이 어디서 왔나 — web(화면의 자동 등록) · manual(사람이 누른 버튼, 기본). 성공하면 _user_prefs 에 적는다(R1).
    source: str | None = None


class PortalPatAutoBody(BaseModel):
    enabled: bool


# ---------------------------------------------------------------- 포털 PAT 자동 등록(리스크 앱 사람 자격 R1 · U-1 · U-2)
# 게이트웨이가 위임 단언을 받을 때 '이 사람의 PAT 를 바꿔 받아 달라' 는 명세다 — 게이트웨이는 이것을 그대로 포털 교환
# (POST /auth/pat/exchange) 본문으로 쓰고 결과를 POST /api/auth/portal-pat 로 보낸다. 좁히기만 한다(읽기 전용).
# 청중 step-forge 는 위임 캡처의 REST 다리(게이트웨이 /api/step-forge)가 요구한다 — 게이트웨이가 호출자 PAT 의 청중과 겹치는 것만
# 교환에 싣으므로, 그 청중이 없는 옛 PAT 의 사람은 mcp-gateway 만 받고 다리는 capture_rest_note 가 까닭을 말한다(C-10).
PORTAL_PAT_WANTED: dict[str, Any] = {"name": "hwax-risk", "audiences": ["mcp-gateway", "step-forge"], "scopes": ["read"],
                                     "ttl_days": 90}
PAT_SOURCES: tuple[str, ...] = ("web", "manual")       # PUT /api/me/portal-pat 가 받는 출처
GATEWAY_PAT_SOURCE = "gateway-exchange"               # POST /api/auth/portal-pat 로 등록된 것
# 앱이 받아 온 PAT 의 출처 — 갈아 끼울 때 이것만 포털에서 폐기한다(manual 은 사람이 붙여 넣은 것이라 다른 데서도 쓸 수 있다, R2-2).
APP_OBTAINED_SOURCES: frozenset[str] = frozenset({GATEWAY_PAT_SOURCE, "web"})
# POST /api/auth/portal-pat 가 저장 전에 5xx 로 끝날 거절을 내는 상태(424 Failed Dependency — 등록 검사가 포털에 못 닿았다).
GATEWAY_PRESTORE_STATUS = 424
# 게이트웨이가 보내는 실패 code 의 꼴(게이트웨이 _PORTAL_PAT_CODE 와 같다) — 꼴이 아니면 unknown 으로 적는다.
AUTO_ERROR_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,40}")
# 자동 등록 실패를 적는 글 — 게이트웨이가 함께 보낸 message 는 받지 않는다(포털 거절 글이 무엇을 되울리든 안내문에 박히지 않게).
# code 마다 앱이 고른 글이고, 글마다 사람이 할 일을 말한다. 이 글이 pat_unavailable 안내·rr_jobs.error·risk_next_step 에 박힌다.
AUTO_ERROR_TEMPLATES: dict[str, str] = {
    "invalid_source": "Claude 에 넣은 PAT 를 포털이 받지 않았다(서명·청중·만료·폐기) — 포털 토큰 화면에서 새로 발급해 Claude 에 넣는다",
    "account_disabled": "포털 계정이 정지돼 있다 — 포털 관리자에게 문의한다",
    "permission_denied": "포털 API 토큰 권한(feat:api-token)이 없다 — 포털 '내 권한' 에서 요청한다",
    "source_not_exchangeable": ("Claude 에 넣은 PAT 로는 바꿔 받을 수 없다(챗·절차용·교환으로 받은 PAT 이거나 방금 폐기됐다) — 포털 토큰"
                                " 화면에서 직접 발급한 PAT 를 Claude 에 넣는다"),
    "widen_audience": ("Claude 에 넣은 PAT 의 청중이 모자라다 — 포털 토큰 화면에서 모든 청중(mcp-gateway·step-forge 포함)으로 새로"
                       " 발급해 Claude 에 넣는다"),
    "widen_scopes": "Claude 에 넣은 PAT 에 read 범위가 없다 — 포털 토큰 화면에서 read 를 포함해 새로 발급해 Claude 에 넣는다",
    "bad_ttl": "포털이 요청한 수명을 받지 않았다 — 포털 관리자에게 PAT 최대 수명 설정을 확인해 달라고 한다",
    "bad_scope": "포털이 요청한 범위를 받지 않았다 — 포털 관리자에게 문의한다",
    "source_expiring": "Claude 에 넣은 PAT 가 곧 끝난다 — 포털 토큰 화면에서 새로 발급해 Claude 에 넣는다",
    "too_many_children": ("Claude 에 넣은 PAT 로 바꿔 받은 PAT 가 너무 많다 — 포털 토큰 화면에서 쓰지 않는 hwax-risk PAT 를"
                          " 폐기한다"),
    "timeout": "포털이 제때 답하지 않았다 — 잠시 뒤 Claude 에서 다시 부르면 다시 시도한다",
    "unreachable": "게이트웨이가 포털에 닿지 못했다 — 잠시 뒤 다시 시도한다(계속되면 운영자에게 알린다)",
    "bad_response": "포털 교환 응답에 토큰이 없었다 — 잠시 뒤 다시 시도한다(계속되면 운영자에게 알린다)",
    # 게이트웨이의 portal_pat_spec 이 없거나 틀렸다 — 사람이 아니라 운영자가 고친다. 일시 오류로 센다(짧게 쉰다) — 운영자가 게이트웨이를
    # 고친 뒤에도 쉼이 앱 DB 에 남아 그 사람의 Claude 길 자동 등록이 손잡이(6시간)만큼 꺼져 있지 않게(R3-1).
    "gateway_misconfigured": ("게이트웨이 설정에 이 앱의 PAT 명세가 없다 — 운영자가 게이트웨이 provision 을 다시 돌린다(포털"
                              " docs/risk-credentials)"),
}
AUTO_ERROR_HTTP_5XX = "포털이 HTTP {status} 로 답했다(일시 장애) — 잠시 뒤 다시 시도한다(계속되면 운영자에게 알린다)"
AUTO_ERROR_HTTP = "포털이 HTTP {status} 로 거절했다 — 웹 리스크 앱 설정 화면의 '포털에서 발급해 등록' 으로 직접 등록한다"
AUTO_ERROR_GENERIC = ("포털 PAT 를 자동으로 받지 못했다 — 웹 리스크 앱 설정 화면의 '포털에서 발급해 등록' 으로 직접 등록한다(계속되면"
                      " 운영자에게 알린다)")


# 일시 오류 — 포털·게이트웨이가 잠깐 안 닿았거나 앞단이 5xx 로 답했다(portal_unreachable 은 등록 때 앱이 포털에 못 닿은 것). 이
# 실패는 AUTO_RETRY_TRANSIENT_S 만 쉬고 다시 바란다 — HWAXRISK_PAT_AUTO_RETRY_S(기본 6시간)를 그대로 걸면 몇 초짜리 장애 하나로
# 그 사람의 Claude 길 자동 등록이 반나절 멈춘다. gateway_misconfigured(게이트웨이 명세 없음)도 여기다 — 사람이 고칠 일이 아니라 운영자가
# 게이트웨이를 고치면 끝나는데, 쉼은 사람마다 앱 DB 에 남아 고친 뒤에도 손잡이만큼 꺼져 있었다(R3-1). 그 밖(포털 거절·등록 검사
# 실패)은 사람이 고쳐야 하므로 손잡이만큼 쉰다.
TRANSIENT_AUTO_ERRORS: frozenset[str] = frozenset({"timeout", "unreachable", "bad_response", "portal_unreachable",
                                                   "gateway_misconfigured"})
AUTO_RETRY_TRANSIENT_S = 600


def auto_error_code(raw_code: Any) -> str:
    """게이트웨이가 보낸 실패 code — 꼴(AUTO_ERROR_CODE)이 아니면 unknown."""
    code = str(raw_code if raw_code is not None else "").strip()
    return code if AUTO_ERROR_CODE.fullmatch(code) else "unknown"


def auto_error_kind(code: str) -> str:
    """실패의 갈래 — transient(TRANSIENT_AUTO_ERRORS · http_5xx) · final."""
    return "transient" if code in TRANSIENT_AUTO_ERRORS or re.fullmatch(r"http_5\d\d", code) else "final"


def auto_error_text(raw_code: Any) -> str:
    """게이트웨이가 보낸 실패 code → 적을 글 `<code>: <앱이 고른 글>`. code 가 꼴(AUTO_ERROR_CODE)이 아니면 unknown 이다."""
    code = auto_error_code(raw_code)
    http = re.fullmatch(r"http_([1-5]\d\d)", code)
    if http:
        status = int(http.group(1))
        return f"{code}: " + (AUTO_ERROR_HTTP_5XX if status >= 500 else AUTO_ERROR_HTTP).format(status=status)
    return f"{code}: {AUTO_ERROR_TEMPLATES.get(code, AUTO_ERROR_GENERIC)}"


def missing_audiences(pat: str | None) -> list[str]:
    """바라는 청중(PORTAL_PAT_WANTED.audiences) 가운데 이 PAT 의 aud 에 없는 것(순서는 바라는 순서)."""
    aud = identity.unverified_claims(pat).get("aud")
    have = aud if isinstance(aud, list) else [aud]
    return [a for a in PORTAL_PAT_WANTED["audiences"] if a not in have]


def pat_due_reason(row: dict | None, *, now: int | None = None, cfg: Any | None = None) -> str | None:
    """지금 포털 PAT 를 받아 등록해야 하는 까닭 — 앞의 것이 먼저다: absent · revoked · undecryptable · expiring(남은 수명 < 갱신
    문턱) · audience(aud 에 바라는 청중이 모자라다 — step-forge 가 없으면 위임 캡처의 REST 다리가 닫힌다). 아니면 None."""
    if row is None:
        return "absent"
    if row.get("revoked_at"):
        return "revoked"
    pat = identity.credential_pat(row)
    if pat is None:
        return "undecryptable"
    left = int(row.get("pat_exp") or 0) - (now_epoch() if now is None else int(now))
    if left < config.pat_renew_before_s(cfg):
        return "expiring"
    return "audience" if missing_audiences(pat) else None


# 웹 등록 거절을 적는 글의 머리(PUT /api/me/portal-pat — `web-<code>: …`). 이 머리가 아닌 기록은 게이트웨이 길의 것이다 — 교환 실패
# `<code>: …`(auto_error_text) · 게이트웨이가 보낸 PAT 의 등록 거절 `register-<code>: …`.
WEB_AUTO_ERROR_PREFIX = "web-"


def auto_paused_until(prefs: Any, *, path: str, now: int | None = None) -> int | None:
    """그 길(`path` — web · gateway)의 자동 등록 쉼이 끝나는 시각 — 쉬는 중이 아니면 None. 일시 오류는 짧게(AUTO_RETRY_TRANSIENT_S —
    손잡이가 그보다 짧으면 손잡이), 사람이 고쳐야 하는 실패는 손잡이(HWAXRISK_PAT_AUTO_RETRY_S)만큼 쉰다.

    마지막 실패가 그 길의 것일 때만 쉰다(글의 머리 — WEB_AUTO_ERROR_PREFIX). 웹 길(GET /api/me 의 due — 앱을 열 때 · 설정의 버튼)은
    브라우저의 포털 세션으로 받고, 게이트웨이 길(portal_pat_wanted)은 Claude 에 넣은 PAT 를 바꿔 받는다 — 한 길의 실패(Claude PAT 의
    청중 · 브라우저가 다른 계정)가 다른 길을 쉬게 하지 않는다(반대 검토 10-31 — 종전에는 한 기록이 두 길을 함께 쉬게 했다). 기록은
    하나라 다른 길의 실패가 덮으면 이 길의 쉼은 끝나고 이 길은 한 번 더 해 본다(실패하면 제 글을 다시 적는다)."""
    if not prefs["auto_error_at"]:
        return None
    if str(prefs["auto_error"] or "").startswith(WEB_AUTO_ERROR_PREFIX) != (path == "web"):
        return None
    retry = config.pat_auto_retry_s()
    held = min(AUTO_RETRY_TRANSIENT_S, retry) if prefs["auto_error_kind"] == "transient" else retry
    until = int(prefs["auto_error_at"]) + held
    return until if (now_epoch() if now is None else int(now)) < until else None


def portal_pat_auto(store: Any, email: str, row: dict | None) -> dict:
    """GET /api/me 의 `portal_pat.auto` — {enabled, due, due_reason, last_source, last_at, last_error, last_error_kind,
    last_error_at, paused_until, how_to_stop}. last_error_kind 는 transient(짧게 쉬고 다시 바란다) · final(사람이 고쳐야 한다) · None.
    how_to_stop 은 켜져 있을 때만 있다 — 지우거나 폐기한 PAT 도 다시 만들어지므로 멈추는 길(웹 설정 화면의 '자동 등록' 스위치 —
    runner.AUTO_STOP_HINT)을 말한다(D3 · R2-8 · R3-4).

    화면은 `enabled && due` 면 지금 버튼이 하는 일(포털 /auth/pat 발급 → PUT /api/me/portal-pat, source 'web')을 조용히 한 번 한다.
    `due` 는 받을 까닭(due_reason)이 있고 웹 길의 쉼(마지막 실패가 웹 등록 거절일 때 — auto_paused_until) 밖일 때만 참이다 — 쉬는 동안은
    `paused_until` 이 그 끝이다(종전에는 쉼을 보지 않아 화면이 브라우저에 쉼을 따로 들었다, 화면 세션 FE-29 · 청할 것). 게이트웨이 길의
    실패는 웹 길을 쉬게 하지 않는다(반대 검토 10-31). 설정의 버튼은 쉼과 상관없이 된다.
    """
    prefs = store.get_user_prefs(email)
    reason = pat_due_reason(row)
    paused = auto_paused_until(prefs, path="web")
    return {"enabled": bool(prefs["portal_pat_auto"]), "due": reason is not None and paused is None, "due_reason": reason,
            "last_source": prefs["auto_source"], "last_at": prefs["auto_at"],
            "last_error": prefs["auto_error"], "last_error_kind": prefs["auto_error_kind"],
            "last_error_at": prefs["auto_error_at"], "paused_until": paused,
            "how_to_stop": runner.AUTO_STOP_HINT if prefs["portal_pat_auto"] else None}


def portal_pat_wanted(store: Any, email: str, *, now: int | None = None) -> dict | None:
    """위임 단언 발급에 실을 `portal_pat_wanted` — 자동이 켜져 있고, 지금 받아야 하고(due), 게이트웨이 길의 쉼 밖일 때만(마지막 실패가
    그 길의 것이면 쉼(HWAXRISK_PAT_AUTO_RETRY_S)보다 오래됐을 때 — 웹 등록 거절은 이 길을 쉬게 하지 않는다). 아니면 None.

    꼴은 `{name, audiences, scopes, ttl_days, min_remaining_s, reason, require_audiences?}` 이다. `reason` 은 due_reason 이고 늘 있다.
    `require_audiences` 는 reason 이 audience 일 때만 있고 등록된 PAT 에 모자란 청중이다 — 게이트웨이는 호출자 PAT 에 그 청중이
    없으면 포털을 부르지 않고 건너뛴다(바꿔 받아도 다시 모자라 되풀이만 한다).
    `min_remaining_s` 는 새 PAT 이 적어도 살아야 할 초다 — 포털은 못 미치면 내지 않고 400 source_expiring 으로 거절한다. 보통은
    PAT_MIN_REMAINING_S(등록 하한)이고, 갱신(expiring)이면 지금 PAT 보다 하루 더(`max(하한, 남은 수명 + 하한)`)다 — 원 PAT 가 곧
    끝나면 더 오래 살지 못하는 자식을 받아 갈아 끼우는 일을 포털이 막는다.

    갱신(expiring)은 마지막 자동 등록도 쉼보다 오래됐을 때만 바란다 — 원 PAT 의 남은 수명이 문턱보다 짧으면 교환 PAT 도 그만큼이라
    (만료 ≤ 원) 등록해도 곧바로 다시 expiring 이 된다. 그때 단언을 받을 때마다 교환을 걸지 않게 한다.
    """
    now = now_epoch() if now is None else int(now)
    prefs = store.get_user_prefs(email)
    if not prefs["portal_pat_auto"]:
        return None
    row = store.get_credential(email)
    reason = pat_due_reason(row, now=now)
    if reason is None:
        return None
    # 일시 오류는 짧게 쉰다(손잡이가 그보다 짧으면 손잡이) — 사람이 고쳐야 하는 실패만 손잡이만큼 쉰다(auto_paused_until — 게이트웨이
    # 길의 실패만 이 길을 쉬게 한다, 웹 등록 거절은 아니다).
    if auto_paused_until(prefs, path="gateway", now=now) is not None:
        return None
    retry = config.pat_auto_retry_s()
    if reason == "expiring" and prefs["auto_at"] and now - int(prefs["auto_at"]) < retry:
        return None
    wanted = json.loads(json.dumps(PORTAL_PAT_WANTED))       # 사본 — 호출자가 고쳐도 상수가 바뀌지 않게
    minimum = PAT_MIN_REMAINING_S
    if reason == "expiring":
        minimum = max(PAT_MIN_REMAINING_S, int(row.get("pat_exp") or 0) - now + PAT_MIN_REMAINING_S)
    wanted.update(min_remaining_s=int(minimum), reason=reason)
    if reason == "audience":
        wanted["require_audiences"] = missing_audiences(identity.credential_pat(row))
    return wanted


def _pat_summary(row: dict | None) -> dict | None:
    """_user_credentials 행 → {registered, email, groups[], exp, scopes[], revoked_at}. PAT 값·암호문은 싣지 않는다.

    `revoked_at` 이 찍혀 있으면 SettingsPage 가 '이 PAT 는 폐기됨 — 재등록하세요' 를 띄운다(plan §8.2.7).
    """
    if row is None:
        return None
    try:
        groups = json.loads(row.get("pat_groups_json") or "[]")
    except ValueError:
        groups = []
    try:
        scopes = json.loads(row.get("pat_scopes_json") or "[]")
    except ValueError:
        scopes = []
    return {"registered": True, "email": row.get("pat_email"), "groups": groups, "exp": row.get("pat_exp"),
            "scopes": scopes if isinstance(scopes, list) else [], "jti": row.get("pat_jti"),
            "revoked_at": row.get("revoked_at"),
            # 키가 바뀌었거나 사라져 복호가 안 되면 '등록됨' 인데 러너는 매번 자격 (a) 로 강등된다 — 그 사실을 드러낸다.
            "decryptable": identity.credential_pat(row) is not None}


def _caller_groups(ident: identity.Identity) -> list[str]:
    """반출 자격 대조에 쓰는 이 호출자의 그룹 — heax role + 등록된 포털 PAT 의 groups 클레임.

    `Identity` 에는 groups 열이 없다(heax /auth/me 가 role 만 준다) — 그래서 사용자가 스스로 등록한
    PAT 의 groups 를 함께 본다. 둘 다 없으면 빈 목록이고 `risk_export_allowed_groups` 가 설정된 박스에서는
    닫힘(403)이 기본이다.
    """
    groups = [ident.role] if ident.role else []
    if ident.email:
        row = get_store().get_credential(ident.email)
        if row is not None:
            groups += [str(g) for g in _loads(row.get("pat_groups_json"), []) if g]
    return groups


def _require_user(ident: identity.Identity) -> str:
    if ident.anonymous or not ident.email:
        raise AppError("unauthorized", "인증된 사용자만 호출할 수 있습니다.", 401)
    return ident.email


def _audit(store: Any, owner_sub: str, *, scope: str, subject_id: str, action: str,
           project_id: str | None = None, before: Any = None, after: Any = None,
           reason: str | None = None, channel: str = "rest", actor_verified: bool = True, actor: str | None = None,
           via: str | None = None) -> str:
    """rr_audit 1행(append-only, 사람 행위 한정 — plan §0.6) — 그 행의 id. 열람(GET)은 남기지 않는다 — 관리자 우회로만 열린 열람만
    (관리자, 과제, 날) 한 줄이다(`_note_admin_read` — 관리자 우회로 지난 쓰기 문도 같은 꼴로 `_note_admin_write`). MCP 길의 행위자는
    `actor_verified=False`(§6.11 — 게이트웨이가 넘긴 신원이다).
    행위자는 `owner_sub` 와 같은 사람이다 — `actor` 를 주면 owner_sub 는 그 행위가 바꾼 원장의 주인이다(맨 클러스터 열쇠 자리처럼 대상
    감사가 원장 주인으로 고르는 행 — rekey 의 감사 행과 같은 꼴, MB-14). `via`(`_admin_via` — "admin")는 그 쓰기가 관리자 우회로만 들었다는
    표시이고 after 의 `via` 칸에 싣는다(DDL 그대로 — 조회는 그 칸을 entry.via 로 올린다, `_audit_entry`)."""
    if via is not None:
        after = {**(after or {}), AUDIT_VIA_KEY: via}
    audit_id = new_uuid()
    store.execute(
        "INSERT INTO rr_audit(id, owner_sub, actor, actor_verified, channel, scope, subject_id, project_id,"
        " action, before_json, after_json, reason, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (audit_id, owner_sub, actor or owner_sub, int(bool(actor_verified)), channel, scope, subject_id, project_id, action,
         canonical_json(before) if before is not None else None,
         canonical_json(after) if after is not None else None, reason, now_epoch()),
    )
    return audit_id


def _decode_jwt_payload(pat: str) -> dict:
    """서명 검증 없이 payload 만 디코드한다(서명 검증은 포털 몫 — 아래 /agent/conversations 호출이 대신한다)."""
    parts = pat.split(".")
    if len(parts) != 3:
        raise AppError("pat_invalid", "포털 PAT 형식이 아닙니다(JWT 3분절).", 422)
    try:
        segment = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AppError("pat_invalid", "포털 PAT payload 를 읽을 수 없습니다.", 422) from exc
    if not isinstance(payload, dict):
        raise AppError("pat_invalid", "포털 PAT payload 가 객체가 아닙니다.", 422)
    return payload


def _register_portal_pat(store: Any, owner_sub: str, pat: str, *, source: str, read_only: bool = False,
                         background: BackgroundTasks | None = None) -> dict:
    """포털 PAT 등록 — PUT /api/me/portal-pat 와 POST /api/auth/portal-pat 가 같은 검사를 지난다.

    순서 — email(= owner_sub) → aud/scope → exp(≥ PAT_MIN_REMAINING_S) → (read_only 면 scopes ['read'] 를 설정과 무관하게) →
    포털 실호출 → scopes·jti·Fernet(identity.credential_record). 성공하면 _user_prefs 에 출처·시각을 적는다. PAT 원문은 돌려주지
    않고 로그에도 싣지 않는다.

    새것을 받아들인 **뒤에** 갈아 끼운 앞선 PAT 를 포털에서 폐기한다(`_superseded_pat` — 앱이 받아 온 것이고(앞선 등록의 출처가
    gateway-exchange·web), 풀리고, jti 가 다르고, pat_name 이 hwax-risk 인 것만). 포털 교환은 같은 이름의 형제를 더는 폐기하지 않는다
    — 앱이 새것을 거절하면 쓰던 자격까지 잃었다(SEC-1).
    `background` 가 있으면 응답을 보낸 뒤에, 없으면 그 자리에서 부른다. 실패해도 등록은 그대로다.
    """
    claims = _decode_jwt_payload(pat)
    email = str(claims.get("email") or "").strip().lower()
    if email != owner_sub:
        raise AppError("pat_email_mismatch", "PAT 의 email 이 현재 사용자와 다릅니다.", 422)
    aud = claims.get("aud")
    aud_list = aud if isinstance(aud, list) else [aud]
    if "mcp-gateway" not in aud_list or claims.get("scope") != "api":
        raise AppError("pat_audience", "PAT 의 aud 에 mcp-gateway 가 없거나 scope 가 api 가 아닙니다.", 422)
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp - time.time() < PAT_MIN_REMAINING_S:
        raise AppError("pat_expiring", "PAT 만료까지 24 시간 미만입니다.", 422)
    if read_only:
        raw = claims.get("scopes")
        scopes = [str(x).strip().lower() for x in raw if str(x).strip()] if isinstance(raw, list) else []
        if scopes != identity.READ_ONLY_SCOPES:
            raise AppError("pat_scope_too_broad",
                           "게이트웨이 교환으로는 scopes 가 ['read'] 인 PAT 만 받습니다(현재 %s)." % (scopes or "없음"), 422)
    _verify_with_portal(pat)

    groups = claims.get("groups") if isinstance(claims.get("groups"), list) else []
    # 저장은 Fernet 암호문이다(plan §8.2.7) — scopes 검사·jti 추출·암호화를 identity 가 한 곳에서 한다.
    rec = identity.credential_record(claims, pat)
    # 앞선 등록의 출처는 이 등록이 덮어쓰기 **전에** 읽는다 — 폐기해도 되는 것(앱이 받아 온 것)인지가 거기 있다(R2-2).
    prev_source = store.get_user_prefs(owner_sub)["auto_source"]
    superseded = _superseded_pat(store.get_credential(owner_sub), rec["pat_jti"], parent=claims.get("par"),
                                 source=prev_source)
    store.upsert_credential(
        owner_sub, rec["portal_pat_enc"].decode("ascii"), claims.get("sub"), email,
        json.dumps(groups, ensure_ascii=False), int(exp),
        pat_scopes_json=rec["pat_scopes_json"], pat_jti=rec["pat_jti"])
    store.note_portal_pat_registered(owner_sub, source)
    if superseded is not None:
        if background is not None:
            background.add_task(_revoke_superseded_pat, *superseded)
        else:
            _revoke_superseded_pat(*superseded)
    return {"registered": True, "email": email, "groups": groups, "exp": int(exp),
            "scopes": rec["scopes"], "jti": rec["pat_jti"]}


def _superseded_pat(row: dict | None, new_jti: str, *, parent: Any = None,
                    source: str | None = None) -> tuple[str, str] | None:
    """등록이 갈아 끼우는 앞선 PAT — (PAT, jti) 또는 None. 앱이 받아 온 것이고(`source` — 앞선 등록의 출처가 APP_OBTAINED_SOURCES),
    풀리고(폐기 표기·복호 실패가 아님), jti 가 새것과 다르고, `pat_name` 클레임이 hwax-risk 인 것만이다. 다른 이름의 PAT 는 그 사람이
    다른 데서도 쓸 수 있어 폐기하지 않는다.

    사람이 손으로 붙여 넣은 PAT(출처 manual)는 이름이 hwax-risk 여도 폐기하지 않는다 — 그것이 그 사람의 Claude PAT 이기도 하면 포털
    폐기가 자식에게 이어져 Claude 길과 그 자식들이 함께 죽는다(R2-2). 출처를 모르면(None — 이 규칙 전에 등록된 행) 폐기하지 않는다.

    새것이 옛것의 **자식**이면(포털 교환 PAT 의 `par` = 원의 jti) 폐기하지 않는다 — 포털의 폐기는 자식에게 이어져 방금 받은 새것까지
    죽는다. 사람이 Claude 에 쓰는 PAT(이름 hwax-risk)를 손으로 등록해 두었고 그 PAT 로 온 호출이 교환한 경우다."""
    if source not in APP_OBTAINED_SOURCES:
        return None
    old = identity.credential_pat(row)
    if old is None or row is None:
        return None
    jti = str(row.get("pat_jti") or "")
    if not jti or jti == new_jti or (isinstance(parent, str) and parent == jti):
        return None
    if identity.unverified_claims(old).get("pat_name") != PORTAL_PAT_WANTED["name"]:
        return None
    return old, jti


def _revoke_superseded_pat(pat: str, jti: str) -> None:
    """앞선(갈아 끼웠거나 지운) PAT 를 그 토큰 자신으로 폐기한다 — `POST {portal}/auth/pat/revoke-self`(Bearer 그 PAT). 최선 노력이라
    던지지 않고, 로그에는 jti 와 결과만 싣는다(토큰·응답 본문은 싣지 않는다)."""
    base = config.settings.portal_base.rstrip("/")
    try:
        with http_client(transport=_portal_transport, timeout=PAT_REVOKE_TIMEOUT_S) as client:
            r = client.post(f"{base}/auth/pat/revoke-self", headers={"Authorization": f"Bearer {pat}"})
    except Exception as exc:  # noqa: BLE001 — 폐기 실패가 등록을 되돌리지 않는다
        log.warning("갈아 끼웠거나 지운 포털 PAT 를 폐기하지 못했다 — jti %s (%s)", jti, type(exc).__name__)
        return
    if r.status_code == 200:
        log.info("갈아 끼웠거나 지운 포털 PAT 를 폐기했다 — jti %s", jti)
    else:
        log.warning("갈아 끼웠거나 지운 포털 PAT 를 폐기하지 못했다 — jti %s (HTTP %s)", jti, r.status_code)


def _verify_with_portal(pat: str) -> None:
    """등록 전에 포털이 이 PAT 를 받는지 확인한다(§8.2.3).

    **포털에 닿지 못한 것과 포털이 거부한 것을 같은 코드로 접지 않는다.** 둘을 `pat_invalid` 로 뭉치면
    화면이 "값을 다시 복사하거나 새로 발급하세요" 로 번역하는데, 실제 원인이 `HWAXRISK_PORTAL_BASE`
    오지정이면 사용자는 멀쩡한 토큰을 몇 번이고 다시 발급하게 된다(2026-09-30 실측 — 기본값
    `127.0.0.1:5283` 은 포털 vite 개발 포트라 이 박스에서 죽어 있고 실제 오리진은 nginx `:8088` 이다).
    """
    base = config.settings.portal_base.rstrip("/")
    url = f"{base}/agent/conversations?limit=1"
    try:
        with http_client(transport=_portal_transport, timeout=PORTAL_TIMEOUT_S) as client:
            r = client.get(url, headers={"Authorization": f"Bearer {pat}"})
    except httpx.HTTPError as exc:
        raise AppError(
            "portal_unreachable",
            f"포털에 닿지 못했습니다 — {base} ({type(exc).__name__}). PAT 문제가 아니라 설정 문제입니다"
            f" — HWAXRISK_PORTAL_BASE 가 실제 포털 오리진(nginx)을 가리키는지 확인하세요.", 502) from exc
    if r.status_code != 200:
        raise AppError("pat_invalid", f"포털이 PAT 를 거부했습니다(HTTP {r.status_code}).", 422)


@router.post("/auth/sso")
def post_auth_sso(request: Request) -> dict:
    """게이트웨이 전용 신원 위임 — 공유 시크릿을 받고 그 이메일의 단기 HMAC 단언을 내준다(§8.2.8).

    시크릿 미설정이면 404 다 — 열려 있지 않다는 사실 자체를 굳이 알리지 않는다(KooRemapper 와 같은 규약).
    """
    secret = _gateway_guard(request)
    # 진짜 호출자는 X-Hwax-Delegate-Email 이 먼저다. HEAXHub Caddy 의 forward_auth 가 이 경로의 X-Heax-User-Email 을
    # 지우고 authz 가 준 이메일(게이트웨이 서비스 토큰의 주인)로 다시 싣기 때문에, 그 헤더만 읽으면 게이트웨이를 거친
    # 모든 사람이 한 사람으로 접힌다. 위임 헤더를 믿는 근거는 위의 시크릿 대조다 — 시크릿을 쥔 쪽은 원래 아무 이메일의
    # 단언이나 받을 수 있다. 위임 헤더가 왔는데 틀렸으면 종전 헤더로 내려가지 않는다(접힌 이메일로 조용히 발급하지 않는다).
    delegate = request.headers.get("x-hwax-delegate-email")
    header = "X-Hwax-Delegate-Email" if delegate is not None else "X-Heax-User-Email"
    email = (delegate if delegate is not None else request.headers.get("x-heax-user-email") or "").strip().lower()
    if "@" not in email:
        raise AppError("bad_email", f"{header} 이 이메일 형식이 아닙니다.", 401)
    # 게이트웨이가 위임 헤더를 싣는 판인지 적는다 — 러너는 좌석(게이트웨이를 거쳐 오는 잡 자격)이 그 사람으로 보일지를 이것으로
    # 판단해 질문에 diff_id 를 싣는다(runner.diff_ref_withheld · SEC-3). 옛 판이면 좌석은 누구 자격이든 Caddy 가 덮은 계정이다.
    # 기록은 러너의 판정 자료일 뿐이라 그 쓰기가 실패해도(잠김 등) 게이트웨이가 받을 단언 발급을 실패시키지 않는다(RV-3).
    try:
        runner.note_gateway_mint(get_store(), delegated=delegate is not None)
    except Exception:  # noqa: BLE001
        log.warning("게이트웨이 발급 기록을 남기지 못했다 — 단언은 그대로 낸다", exc_info=True)
    # 종전 헤더로 발급한 단언에는 위임 확인 표지(d)를 넣지 않는다 — 읽기 도구는 지금 규칙대로 그 이메일로 돌지만, MCP 쓰기
    # 도구는 그 단언을 받지 않는다(그 이메일은 Caddy 가 덮은 서비스 토큰 주인, 곧 heax 첫 관리자일 수 있다).
    token = identity.mint_sso_assertion(email, ttl_s=config.settings.sso_ttl_s, secret=secret,
                                        delegated=delegate is not None)
    # 단언은 저장하지 않으므로 회수도 없다 — 게이트웨이 캐시가 이 수명보다 길면 만료 단언으로 부르게 되니
    # expires_in 을 함께 준다(게이트웨이는 실패 시 1회 재발급하므로 어긋나도 자가 복구된다).
    out: dict[str, Any] = {"access_token": token, "token_type": "bearer",
                           "expires_in": identity.sso_ttl(config.settings.sso_ttl_s)}
    # 위임으로 확인된 사람의 포털 PAT 가 없거나·못 풀거나·폐기됐거나·갱신 문턱 밑이면 게이트웨이에 교환을 바란다(R1 · U-1).
    # 종전 헤더(Caddy 가 덮은 이메일)로는 바라지 않는다 — 그 이메일은 허브 관리자일 수 있다. 판정 실패가 발급을 막지 않는다.
    if delegate is not None:
        try:
            wanted = portal_pat_wanted(get_store(), email)
        except Exception:  # noqa: BLE001
            log.warning("포털 PAT 자동 등록 판정을 못 했다 — 단언은 그대로 낸다", exc_info=True)
            wanted = None
        if wanted:
            out["portal_pat_wanted"] = wanted
    return out


def _gateway_guard(request: Request) -> str:
    """게이트웨이 전용 문 — 시크릿 미설정이면 404(열려 있다는 사실도 알리지 않는다), 맞지 않으면 401. 맞으면 시크릿."""
    secret = config.heax_gateway_secret()
    if not secret:
        raise AppError("not_found", "SSO 위임이 설정돼 있지 않습니다.", 404)
    got = request.headers.get("x-heax-gateway-secret", "")
    if not hmac.compare_digest(got.encode("utf-8"), secret.encode("utf-8")):
        raise AppError("unauthorized", "게이트웨이 시크릿이 맞지 않습니다.", 401)
    return secret


@router.post("/auth/portal-pat")
async def post_auth_portal_pat(request: Request, background: BackgroundTasks) -> dict:
    """게이트웨이 전용 — 포털 교환으로 받은 위임된 사람의 PAT 를 등록하거나(`{pat}`), 교환 실패를 적는다(`{error, message}`).

    문은 `/auth/sso` 와 같다(시크릿 미설정 404 · 불일치 401). 사람은 **X-Hwax-Delegate-Email 로만** 정한다 — Caddy 를 거친
    X-Heax-User-Email 은 허브 관리자로 덮여 올 수 있어 읽지 않는다(없으면 403 delegation_required). 본문은 문을 지난 뒤에 읽는다.
    `{pat}` 은 PUT /api/me/portal-pat 와 같은 검사를 지나고(이메일 = 위임 이메일) scopes 는 설정과 무관하게 ['read'] 만 받는다 —
    출처는 gateway-exchange 다. 검사에 걸리면 그 까닭을 마지막 자동 실패로도 적는다(쉼이 걸려 단언마다 다시 바라지 않게).
    `{error}` 는 아무것도 등록하지 않는다. 그 사람이 자동을 껐으면 409 portal_pat_auto_off 이고 아무것도 쓰지 않는다. `{pat}` 인데
    지금 받을 까닭이 없으면(pat_due_reason 이 None — 단언의 portal_pat_wanted 와 같은 판정) 409 not_wanted 이고 실패로도 적지 않는다.
    저장 전의 거절은 전부 4xx 다 — 게이트웨이는 4xx 면 새 PAT 를 폐기하고 5xx 면 살려 둔다. 등록 검사가 포털에 못 닿은 것은
    424 portal_unreachable 이다(R2-1).
    """
    _gateway_guard(request)
    raw = request.headers.get("x-hwax-delegate-email")
    if raw is None:
        raise AppError("delegation_required",
                       "X-Hwax-Delegate-Email 이 없습니다 — 이 문은 게이트웨이가 위임으로 확인한 사람의 PAT 만 받습니다"
                       "(X-Heax-User-Email 은 HEAXHub Caddy 가 허브 관리자로 덮어 보낼 수 있어 읽지 않습니다).", 403)
    email = raw.strip().lower()
    if "@" not in email:
        raise AppError("bad_email", "X-Hwax-Delegate-Email 이 이메일 형식이 아닙니다.", 401)
    try:
        body = json.loads((await request.body()) or b"null")
    except ValueError as exc:
        raise AppError("E100", "본문이 JSON 이 아닙니다 — {pat} 또는 {error, message} 를 보냅니다.", 422) from exc
    return await run_in_threadpool(_gateway_portal_pat, email, body, background)


def _gateway_portal_pat(email: str, body: Any, background: BackgroundTasks | None = None) -> dict:
    """`post_auth_portal_pat` 의 본체(스레드에서 돈다 — 포털 실호출이 이벤트 루프를 붙들지 않게)."""
    if not isinstance(body, dict) or (body.get("pat") is None) == (body.get("error") is None):
        raise AppError("E100", "본문은 {pat} 또는 {error, message} 둘 중 하나입니다.", 422)
    store = get_store()
    if not store.get_user_prefs(email)["portal_pat_auto"]:
        raise AppError("portal_pat_auto_off", "이 사람은 포털 PAT 자동 등록을 껐습니다 — 등록하지도 적지도 않습니다.", 409)
    if body.get("error") is not None:
        # code 만 받는다 — message 는 읽지 않고 앱이 고른 글을 적는다(포털 거절 글·PAT 조각이 안내문에 박히지 않게).
        code = auto_error_code(body["error"])
        store.note_portal_pat_error(email, auto_error_text(code), kind=auto_error_kind(code))
        log.info("포털 PAT 자동 등록 실패를 적었다 — %s (%s)", email, code)
        return {"registered": False, "recorded": True, "email": email}
    pat = body.get("pat")
    if not isinstance(pat, str) or not pat.strip():
        raise AppError("pat_invalid", "pat 이 비었거나 문자열이 아닙니다.", 422)
    # 지금 받을 까닭이 없으면 받지 않는다(R2-7) — 판정은 단언의 portal_pat_wanted 와 같은 pat_due_reason 이다. 게이트웨이는 등록이
    # 실제로는 됐는데 결과를 모른 뒤(시간 초과·5xx) 묵은 바람으로 다시 교환해 보낼 수 있다. 409 면 게이트웨이가 새 PAT 를 폐기한다.
    # 자동 등록 실패로 적지 않는다 — 실패가 아니고, 적으면 쉼이 걸린다.
    if pat_due_reason(store.get_credential(email)) is None:
        raise AppError("not_wanted", "이 사람의 포털 PAT 는 지금 바꿀 까닭이 없다(이미 등록돼 있고 갱신 문턱 위) — 등록하지 않는다.", 409)
    try:
        out = _register_portal_pat(store, email, pat.strip(), source=GATEWAY_PAT_SOURCE, read_only=True,
                                   background=background)
    except AppError as exc:
        store.note_portal_pat_error(email, f"register-{exc.code}: {exc.message}", kind=auto_error_kind(exc.code))
        log.info("게이트웨이가 보낸 포털 PAT 를 등록하지 않았다 — %s (%s)", email, exc.code)
        if exc.http_status >= 500:
            # 등록이 던지는 거절은 전부 저장 전이다 — 이 문은 그것을 4xx 로 낸다. 게이트웨이는 5xx 를 '앱이 받았는지 모름' 으로 읽어
            # 새 PAT 를 폐기하지 않고 다시 보내는데, 그렇게 남은 PAT 가 포털의 자식 상한(다섯)을 채워 Claude 길을 막는다(R2-1). 5xx 는
            # 등록 검사가 포털에 못 닿은 portal_unreachable 하나이고 424 로 낸다(code 는 그대로 — 일시 오류로 센다). 웹 PUT 은 502 그대로다.
            raise AppError(exc.code, exc.message, GATEWAY_PRESTORE_STATUS) from exc
        raise
    log.info("포털 PAT 를 게이트웨이 교환으로 등록했다 — %s (exp %s, jti %s)", email, out["exp"], out["jti"])
    return {"registered": True, "email": email, "exp": out["exp"], "jti": out["jti"]}


@router.get("/me")
def get_me(request: Request, ident: identity.Identity = Depends(identity.current)) -> dict:
    """{email, display_name, role, organization, anonymous, portal_pat|null,
    box{hostname, secrets_valid, cred_key_present, cred_key_source, reasons[], portal_base}}.

    `box.secrets_valid` 는 필수가 갖춰졌다는 뜻이다(호스트 일치 · 자격 암호화 키 있음 · 그 키가 cred.key 폴백이 아님). 까닭은
    `box.reasons` 가 코드별로 싣는다 — 기동 뒤에 cred.key 가 생기는 일이 있어(첫 PAT 등록) 요청 때 다시 판정한다.
    익명에게는 `box{hostname, secrets_valid, cred_key_present, portal_base, reasons[{code}]}` 다 — 앞의 넷은 이 작업 전부터 공개였고
    화면이 읽는다(R2-9). 까닭의 글(message·fix)·키 이름(keys)·키 출처(cred_key_source)는 싣지 않는다(SEC-6).
    """
    # 한 요청에 secrets.env 를 한 번만 읽는다 — 박스 판정·키 출처·PAT 복호(요약·자동 등록 판정)가 각자 읽어 다섯 번이었다(BEH-8).
    with config.secrets_read_once():
        return _me_payload(request, ident)


def _me_payload(request: Request, ident: identity.Identity) -> dict:
    state = request.app.state
    payload = ident.to_dict()
    # 사전 편집 · 큐레이션 같은 관리자 쓰기를 화면이 미리 가르는 칸(risk_admin_roles — 서버의 거절은 그대로, OI-2).
    payload["risk_admin"] = (not ident.anonymous) and _is_admin(ident)
    portal_pat = None
    # 박스 불일치(이관 직후)면 _user_credentials 전부 무효(plan §5.2.5 (5)).
    if not ident.anonymous and state.box_match:
        store = get_store()
        row = store.get_credential(ident.email)
        # 등록이 없어도 객체다(registered false) — 자동 등록 칸(auto)이 '없음(absent)' 을 말해야 화면이 받아 등록한다(R1 · U-2).
        portal_pat = _pat_summary(row) or {"registered": False, "email": None, "groups": [], "exp": None}
        portal_pat["auto"] = portal_pat_auto(store, ident.email, row)
    payload["portal_pat"] = portal_pat
    box = config.box_assessment(box_match=bool(state.box_match))
    # 누구에게나 주는 칸 — 이 작업 전부터 공개였고 설정 화면(SettingsPage)이 익명에게도 읽는다(types.ts 는 hostname 을 요구한다, R2-9).
    public = {"hostname": state.hostname, "secrets_valid": box["secrets_valid"],
              # 부작용 없는 갈래로만 본다 — 여기서 키를 만들면 기존 암호문이 영구히 복호 불가가 된다.
              "cred_key_present": config.load_cred_key(create=False) is not None,
              # 앱이 포털을 부르는 주소를 화면이 볼 수 있게 낸다(비밀이 아니다). 이 값이 틀리면
              # PAT 등록·패널 실행이 전부 실패하는데 화면에 안 보이면 사람이 토큰을 의심한다
              # (2026-09-30 실측 — 기본값이 포털 vite 개발 포트라 죽어 있었고 아무도 못 봤다).
              "portal_base": config.settings.portal_base}
    if ident.anonymous:
        # 까닭은 code 만 — 글(고칠 명령)·키 이름·키 출처는 로그인한 사람에게만 준다(SEC-6).
        payload["box"] = {**public, "reasons": [{"code": r["code"]} for r in box["reasons"]]}
        return payload
    payload["box"] = {**public, "cred_key_source": box["cred_key_source"], "reasons": box["reasons"]}
    return payload


@router.put("/me/portal-pat")
def put_portal_pat(body: PortalPatBody, background: BackgroundTasks,
                   ident: identity.Identity = Depends(identity.current)) -> dict:
    """사용자 포털 PAT 등록(러너 자격 (b)). null 은 삭제. 검증 순서 — email → aud/scope → exp → 포털 실호출.

    `source` 는 web(화면의 자동 등록) · manual(기본 — 사람이 누른 버튼)이고 성공하면 자동 등록 기록(portal_pat.auto)에 남는다.
    삭제는 지운 PAT 가 앱이 받아 온 hwax-risk PAT 면(갈아 끼울 때와 같은 규칙 — `_superseded_pat`) 응답을 보낸 뒤 포털에서도 폐기한다
    (R3-5). 지우기만 하면 자동 등록이 켜진 사람은 지우고 다시 받을 때마다 살아 있는 교환 자식이 하나씩 남아, 다섯이면 포털이
    too_many_children 으로 거절해 Claude 길이 막혔다.
    """
    owner_sub = _require_user(ident)
    store = get_store()
    if body.pat is None:
        # 지우기 전에 읽는다 — 행과 그 출처가 폐기해도 되는 것(앱이 받아 온 것)인지를 말한다. 폐기는 지운 뒤, 최선 노력이다.
        stale = _superseded_pat(store.get_credential(owner_sub), "", source=store.get_user_prefs(owner_sub)["auto_source"])
        store.delete_credential(owner_sub)
        if stale is not None:
            background.add_task(_revoke_superseded_pat, *stale)
        return {"registered": False, "email": None, "groups": [], "exp": None}
    source = body.source or "manual"
    if source not in PAT_SOURCES:
        raise AppError("E100", f"source 는 {list(PAT_SOURCES)} 중 하나입니다 — {source!r}.", 422)
    if source != "web":
        return _register_portal_pat(store, owner_sub, body.pat, source=source, background=background)
    try:
        return _register_portal_pat(store, owner_sub, body.pat, source=source, background=background)
    except AppError as exc:
        # 웹 등록(브라우저가 받아 온 PAT — 앱을 열 때의 자동 등록 · 설정의 버튼)의 거절은 자동 등록 실패로 적는다 — 게이트웨이 실패와
        # 같은 기록이고 머리 `web-` 가 길을 말한다. 쉬는 것은 웹 길뿐이고 GET /api/me 의 due 가 그 쉼을 본다(화면 세션 FE-29 · 청할 것 —
        # 종전에는 화면이 브라우저에 쉼을 따로 들었다). 게이트웨이 길은 쉬지 않는다 — 그 길은 브라우저의 포털 세션을 쓰지 않는다(반대 검토
        # 10-31). 붙여 넣은 PAT(manual)의 거절은 자동 등록이 아니라 적지 않는다. 등록이 던지는 거절은 전부 저장 전이다.
        store.note_portal_pat_error(owner_sub, f"{WEB_AUTO_ERROR_PREFIX}{exc.code}: {exc.message}", kind=auto_error_kind(exc.code))
        raise


@router.put("/me/portal-pat-auto")
def put_portal_pat_auto(body: PortalPatAutoBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """포털 PAT 자동 등록 스위치 — 끄면 화면도 게이트웨이도 그 사람의 PAT 를 저절로 받지 않는다. 꺼져 있던 것을 켜면 마지막 자동
    실패와 그 쉼을 지워 곧바로 다시 바란다(R3-1). 답은 portal_pat.auto 와 같은 꼴."""
    owner_sub = _require_user(ident)
    store = get_store()
    store.set_portal_pat_auto(owner_sub, body.enabled)
    return portal_pat_auto(store, owner_sub, store.get_credential(owner_sub))


@router.get("/meta/taxonomy")
def get_taxonomy() -> dict:
    """리스크 택소노미와 메커니즘 → 영역 배정표(review_status 포함 — 사람이 훑고 승인한다, 재설계 M3 S3-2)."""
    return {**taxonomy.load_taxonomy(), "mech_owners": taxonomy.load_json(taxonomy.MECH_OWNERS_ASSET)}


@router.get("/taxonomy/labels")
def get_taxonomy_labels() -> dict:
    """축별 표기 규칙(RK-07) — 등급 · 증거 유형 · 주의 등급 · 판정의 값 → 표시 글과 판정의 SP 키, 단독 대문자 검사 규칙. 어휘라 신원 없이 연다
    (`GET /meta/taxonomy` 와 같다)."""
    return labels.labels_payload()


@router.get("/meta/adapters")
def get_adapters(ident: identity.Identity = Depends(identity.current)) -> dict:
    """`{apps:[{app_key, kind, tools_ok, choices[]}]}`(plan §8.2.3·§8.2.4 ProjectPage 소스 카드).

    게이트웨이 `/tools-map` 실측이다(60 s 캐시). 못 읽으면 고정 목록 + `status='planned'` 로 떨어지며,
    그 사실은 `gateway_error` 로 드러난다 — '도구가 없다' 와 '못 물어봤다' 를 섞지 않는다.
    `choices[]` 는 소스 앱 도구를 실제로 불러야 채워지고 그건 포털 PAT 가 필요해 아직 빈 배열이다(P1 잔여).
    """
    return {"apps": adapters_registry.discover_adapters(token=ident.token)}


@router.get("/meta/vocab")
def get_vocab() -> dict:
    """어휘 자산 목록 + 자유 태그를 올릴 수 있는 축(§7.7 x_tag_promote 화면의 선택지).

    축 목록을 화면이 따로 갖지 않게 서버가 준다 — 통제 어휘가 두 곳에 적히면 한쪽만 늙는다.
    """
    return {"asset_version": taxonomy.ASSET_VERSION, "assets": taxonomy.vocab_index(),
            "promotable_axes": character.promotable_axes()}


@router.get("/meta/runtime")
def get_runtime(request: Request, ident: identity.Identity = Depends(identity.current)) -> dict:
    """이 박스가 기동 때 읽은 검토 손잡이와 출처(env · knobs.env · default), 러너 잠금, 스키마·앱 판(관리자 — M2.md 4.5).

    박스마다 켜는 스위치(HWAXRISK_REVIEW_ENABLED)가 정말 들었는지를 화면·REST 로 보는 자리다. 비밀은 싣지 않는다.
    """
    _require_user(ident)
    if not _is_admin(ident):
        raise AppError("admin_only", "관리자만 볼 수 있습니다(HWAXRISK_ADMIN_ROLES).", 403)
    store = get_store()
    lock = getattr(request.app.state, "runner_lock", None)
    return {
        # 검토 손잡이 + PAT 자동 등록 손잡이(HWAXRISK_PAT_RENEW_BEFORE_S · HWAXRISK_PAT_AUTO_RETRY_S) — 같은 knobs.env 에서 읽는다.
        "knobs": {**config.review_knobs(), **config.pat_knobs(), **config.issue_knobs(),   # + 쟁점 손잡이(M3 S3-6)
                  **config.panel_knobs(),    # + 패널 손잡이(외부 사례 DB 지정 도구 — HWAXPortal docs/siren-delib RK-12)
                  **config.ledger_knobs(),   # + 근거 묶음 상한(HWAXPortal docs/request-1117 RK-02)
                  **config.ra_report_knobs()},  # + 종합 보고서 → RA 초안의 문(기본 꺼짐 — docs/ra-report-draft.md)
        "knobs_file": str(config.settings.data_dir / config.KNOBS_FILENAME),
        # 박스 자격 글(GET /api/me 의 box.reasons)이 '데이터 디렉터리' 라고만 하는 그 경로(SEC-6 — 화면 글은 경로를 싣지 않는다).
        "data_dir": str(config.settings.data_dir),
        "runner_lock": {"held": lock.held() if lock is not None else None,
                        "holder": lock.holder() if lock is not None else None},
        "schema_version": store.known_version if store.known_version is not None else store.schema_version(),
        "app_version": config.APP_VERSION,
    }


METRICS_LIMIT_MAX = 2000


@router.get("/meta/metrics")
def get_metrics(limit: int = 500, ident: identity.Identity = Depends(identity.current)) -> dict:
    """rr_metrics 행 전부(코퍼스 1벌). 계산은 §7.6 야간 잡·`POST /meta/metrics/recompute` 의 몫이다.

    소유자 축으로 좁히지 않는다 — rr_metrics 의 PK 는 `(period, dimension, key, metric)` 뿐이고
    `key` 는 좌석 키·domain·mechanism·project_id·pattern_id·'global' 이라 owner_sub 가 실릴 자리가 없다
    (§5.2.2·metrics.recompute 는 '코퍼스 전체 1회' 계산이다). 옛 `key = <owner_sub>` 필터는 어떤 행과도
    맞지 않아 `visibility='private'` 로 적힌 재계산 결과를 전부 가렸다.
    """
    _require_user(ident)                      # 다른 조회 경로와 같이 익명은 401 이다(heax 불통 익명 강등 방어).
    rows = get_store().query(
        "SELECT period, dimension, key, metric, value, n, computed_at, visibility FROM rr_metrics"
        " ORDER BY period DESC, dimension, key, metric LIMIT ?",
        (max(1, min(int(limit), METRICS_LIMIT_MAX)),),
    )
    return {"metrics": [dict(r) for r in rows]}


class MetricsRecomputeBody(BaseModel):
    period: str = "all"
    visibility: str = "private"


@router.post("/meta/metrics/recompute")
def post_metrics_recompute(body: MetricsRecomputeBody = MetricsRecomputeBody(),
                           ident: identity.Identity = Depends(identity.current)) -> dict:
    """§7.6 지표 재계산 1회(야간 잡 ④ 와 같은 함수). 계산 단위는 코퍼스 전체이므로 소유자별 사본은 없다."""
    _require_user(ident)
    return metrics.recompute(get_store(), period=body.period, visibility=body.visibility)


# ================================================================ 공통 헬퍼
def _loads(raw: Any, default: Any) -> Any:
    try:
        value = json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _not_implemented(what: str, reason: str) -> AppError:
    """모듈이 아직 없는 기능 — 501. 라우트가 대신 로직을 지어내지 않는다."""
    return AppError("not_implemented", f"{what} — {reason}", 501)


def _owned_row(sql: str, params: tuple, owner_sub: str, what: str) -> dict:
    """소유자 행 1건(없거나 남의 것이면 404 — 존재 여부를 흘리지 않는다)."""
    row = get_store().query_one(sql, params)
    if row is None or row["owner_sub"] != owner_sub:
        raise AppError("E404", f"{what} 를 찾을 수 없습니다.", 404)
    return dict(row)


def _project_row(project_id: str, owner_sub: str) -> dict:
    return _owned_row(
        "SELECT id, owner_sub, code, name, stage, predecessor_project_id, adh_team, adh_group,"
        " character_status, created_at, updated_at FROM rr_projects WHERE id = ?",
        (project_id,), owner_sub, f"과제({project_id})",
    )


def _snapshot_row(snapshot_id: str, owner_sub: str | None) -> dict:
    row = get_store().query_one(
        "SELECT id, owner_sub, project_id, ir_version, ir_hash, kinds_json, node_count, edge_count,"
        " missing_json, warnings_n, degraded, created_at FROM rr_snapshots WHERE id = ?",
        (snapshot_id,),
    )
    if row is None or (owner_sub is not None and row["owner_sub"] != owner_sub):
        raise AppError("E404", f"스냅샷을 찾을 수 없습니다 — {snapshot_id}.", 404)
    return dict(row)


def _target_row(target_key: str, owner_sub: str | None) -> dict:
    row = get_store().query_one(
        "SELECT target_key, owner_sub, kind, ref_id, project_id, base_project_id, ir_hash, level,"
        " close_level, verdict_candidate, verdict_final, verdict_note, external_sync_json,"
        " superseded_by, report_ids_json, roster_frozen_at, flow, created_at FROM rr_targets WHERE target_key = ?",
        (target_key,),
    )
    if row is None or (owner_sub is not None and row["owner_sub"] != owner_sub):
        raise AppError("E404", f"타깃을 찾을 수 없습니다 — {target_key}.", 404)
    return dict(row)


def _panel_row(panel_id: str, owner_sub: str | None) -> dict:
    row = get_store().query_one(
        "SELECT id, target_key, owner_sub, panel_no, tier, seats_json, chair_template, modifiers_json,"
        " rounds, engine, tool_mode, conv_id, report_id, status, quality_json, model_json, budget_json,"
        " retry, created_at FROM rr_panels WHERE id = ?",
        (panel_id,),
    )
    if row is None or (owner_sub is not None and row["owner_sub"] != owner_sub):
        raise AppError("E404", f"패널을 찾을 수 없습니다 — {panel_id}.", 404)
    return dict(row)


# ================================================================ MCP 읽기 범위(plan §5.1 원칙 9 · §8.2.5)
# 읽기 4종의 범위는 자칭 `actor` 가 아니라 /mcp 에 실제로 도달한 자격이 정한다. 게이트웨이는 사람별 위임(per_user_sso)
# 으로 그 사람의 서명 단언(X-Heax-Sso-Assertion)을 실어 보내고, 사람이 개인 heax_pat 로 앱 MCP 를 직접 등록해 부르면
# Bearer 가 그 사람이다. 단언도 Authorization 도 없거나 해석에 실패하면 service 다(닫힘).
# 주의 — 사람별 위임 없이 오는 게이트웨이 호출(서비스 세션)은 service 가 아니다. 게이트웨이는 그때 Authorization: Bearer
# <게이트웨이 heax 토큰> 을 싣고, 그 토큰은 provision 이 '가장 먼저 만든 heax 관리자' 에게 발급한 PAT 라 heax 되묻기가 그
# 관리자로 푼다. 위임 헤더(X-Hwax-Delegate-Email)를 보내지 않는 옛 게이트웨이의 단언도 Caddy 가 덮은 그 관리자 이메일이다.
# 읽기는 이 규칙 그대로 두고, 쓰기 도구는 게이트웨이 위임으로 확인된 신원만 받는다(entry.require_delegate).
SERVICE_CALLER: dict[str, Any] = {"kind": "service", "email": None}


def mcp_identity(request: Any) -> identity.Identity:
    """이번 /mcp 요청의 신원 — 입구 도구가 REST 와 같은 라우트 함수에 그대로 넘긴다(같은 소유권 검사를 지난다).

    요청 밖(직접 함수 호출)·토큰 없음·서명 불일치·401 은 익명이다. 역할은 뗀다 — MCP 길에는 관리자 우회(`_is_admin`)가 없다.
    게이트웨이 서비스 세션의 Bearer 가 heax 첫 관리자(role=admin)로 풀려 남의 타깃에 잡을 세우던 길이다(SEC-2).
    """
    ident = identity.ANONYMOUS if request is None else identity.current(request)
    return dataclasses.replace(ident, role=None) if ident.role else ident


def mcp_caller(request: Any) -> dict:
    """이번 /mcp 요청의 caller — 신원이 해석되면 `user`, 토큰 없음·401·불통은 `service`."""
    ident = mcp_identity(request)
    if ident.anonymous or not ident.email:
        return dict(SERVICE_CALLER)
    return {"kind": "user", "email": ident.email}


def visible_projects(caller: dict) -> list[str]:
    """caller 가 MCP 로 볼 수 있는 과제 id — user 는 자기 소유 ∪ 멤버 ∪ `mcp_visibility='org'`, service 는 org 만.

    멤버는 project_role 과 같은 판정이다 — 편집자 · 보기 행만 센다(owner 는 과제 행의 주인 열만 정한다 — 주인 아닌 사람의 owner 멤버 행은
    고침 전의 들여오기가 남긴 것이라 역할이 아니다, RD-10 · MB-1)."""
    email = caller.get("email") if caller.get("kind") == "user" else None
    if email:
        rows = get_store().query(
            "SELECT id FROM rr_projects WHERE owner_sub = ? OR mcp_visibility = 'org'"
            " OR id IN (SELECT project_id FROM rr_project_members WHERE email = ? AND role IN ('viewer', 'editor'))"
            " ORDER BY id", (email, email))
    else:
        rows = get_store().query("SELECT id FROM rr_projects WHERE mcp_visibility = 'org' ORDER BY id")
    return [r["id"] for r in rows]


def _not_visible(what: str) -> AppError:
    """범위 밖 id 는 존재를 숨긴다 + `rr_metrics(dimension='global', metric='mcp_not_visible')` 1 증가."""
    get_store().execute(
        "INSERT INTO rr_metrics(period, dimension, key, metric, value, n, computed_at)"
        " VALUES ('all','global','global','mcp_not_visible',1,1,?)"
        " ON CONFLICT(period, dimension, key, metric) DO UPDATE SET value = value + 1, n = n + 1,"
        " computed_at = excluded.computed_at", (now_epoch(),))
    return AppError("not_visible", f"볼 수 없는 id 입니다 — {what}.", 404)


def mcp_scope_owner(kind: str, key: str, caller: dict) -> str:
    """읽기 4종의 문지기 — 통과하면 그 행의 owner_sub, 범위 밖·부재는 `not_visible`(존재를 숨긴다).

    diff 는 base·target 두 과제가 모두 범위 안이어야 열린다(한쪽만 공개된 비교는 닫힌 쪽을 흘린다). 행은 그 과제 주인의 행이어야 한다
    (diff 는 두 과제 가운데 하나의 주인 — 웹 `_diff_reader` 와 같다) — 하위 표의 owner_sub 는 과제 주인의 복제라 주인이 다른 행은 고침
    전의 들여오기가 남의 과제에 매단 것이고, 그 행은 들여온 사람 자신에게만 연다(웹의 구성원 읽기와 같은 규칙, MB-1).
    """
    store = get_store()
    if kind == "snapshot":
        row = store.query_one("SELECT owner_sub, project_id FROM rr_snapshots WHERE id = ?", (key,))
        projects = [row["project_id"]] if row is not None else []
    elif kind == "diff":
        row = store.query_one(
            "SELECT owner_sub, base_project_id, target_project_id FROM rr_diffs WHERE id = ?", (key,))
        projects = [row["base_project_id"], row["target_project_id"]] if row is not None else []
    elif kind == "project":
        row = store.query_one("SELECT owner_sub, id AS project_id FROM rr_projects WHERE id = ?", (key,))
        projects = [row["project_id"]] if row is not None else []
    elif kind == "panel":
        # 패널은 과제를 직접 안 들고 타깃을 거친다 — 타깃의 과제로 범위를 본다.
        row = store.query_one(
            "SELECT p.owner_sub AS owner_sub, t.project_id AS project_id FROM rr_panels p"
            " JOIN rr_targets t ON t.target_key = p.target_key WHERE p.id = ?", (key,))
        projects = [row["project_id"]] if row is not None else []
    else:
        row = store.query_one("SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (key,))
        projects = [row["project_id"]] if row is not None else []
    if row is None or not all(p in set(visible_projects(caller)) for p in projects):
        raise _not_visible(key)
    owners = {r["owner_sub"] for r in store.query(
        f"SELECT owner_sub FROM rr_projects WHERE id IN ({','.join('?' for _ in projects)})", tuple(projects))}
    if row["owner_sub"] != caller.get("email") and row["owner_sub"] not in owners:
        raise _not_visible(key)
    return row["owner_sub"]


# ================================================================ 과제(plan §8.2.3)
class ProjectBody(BaseModel):
    code: str = Field(max_length=40)
    name: str = Field(max_length=200)
    # 등급은 반출 경계를 정하므로 등록 시 사람이 고른다 — 빠지면 422 다(plan §5.2.5 (3)·§0.6 '데이터 등급·반출').
    classification: str | None = None
    stage: str | None = None
    predecessor_project_id: str | None = None
    # 제품 3열(정본 §8.2.3 POST 계약) — §7.6 라벨 경로 4·§5.6.1 E10 의 조회 키다. 없으면 pydantic 이
    # extra 를 조용히 버려, 정본 계약대로 보낸 클라이언트가 **오류 없이** 제품 연결 없는 과제를 얻는다.
    product_code: str | None = None
    product_refs_json: list | None = None
    predecessor_product_code: str | None = None
    adh_scope: dict | None = None


@router.post("/projects")
def create_project(body: ProjectBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """rr_projects 1행. `UNIQUE(owner_sub, code)` 충돌은 409, 등급 미지정·어휘 밖은 422."""
    owner_sub = _require_user(ident)
    if body.classification is None:
        raise AppError("classification_required",
                       f"등급(classification)을 골라야 합니다 — {list(CLASSIFICATIONS)}.", 422)
    if body.classification not in CLASSIFICATIONS:
        raise AppError("E100", f"classification 은 {list(CLASSIFICATIONS)} 중 하나여야 합니다.", 422)
    scope = body.adh_scope or {}
    now = now_epoch()
    project_id = new_uuid()
    store = get_store()
    if body.predecessor_project_id and project_role(body.predecessor_project_id, owner_sub) is None and not (
            _is_admin(ident) and store.query_one("SELECT 1 FROM rr_projects WHERE id = ?",
                                                 (body.predecessor_project_id,)) is not None):
        # 앞 과제는 부른 사람이 구성원인 과제여야 한다 — 남의 과제는 없는 과제와 같은 404 이고 아무것도 만들지 않는다(그 과제를 계보로
        # 읽어 들이지 않는다 — 유사 과제의 계보 경로가 그 code 를 실었다, review1 남 숨김 훑기 둘째). 관리자는 있는 과제면 된다.
        raise AppError("E404", f"앞 과제({body.predecessor_project_id}) 를 찾을 수 없습니다.", 404)
    # 구성원이 아닌 앞 과제를 관리자 우회로 가리켰다 — 그 과제의 열람 줄(사용자 결정 11-01).
    _note_admin_read(_admin_reader(ident), body.predecessor_project_id)
    # 정본 §8.2.4 — "첫 행이 product_code 대표값으로 들어가고 계보 과제가 있으면 그 과제의
    # product_code 가 predecessor_product_code 로 채워진다". 대표값은 `kind='product_code'` 인 행에서
    # 고른다(`ra_model` 값은 RA 엔티티 코드라 VOC 조회 키가 아니다 — brief.product_keys 와 같은 규칙).
    refs = [r for r in (body.product_refs_json or []) if isinstance(r, dict)]
    product_code = body.product_code or next(
        (str(r.get("value")) for r in refs
         if str(r.get("kind") or "") == "product_code" and r.get("value")), None)
    predecessor_product_code = body.predecessor_product_code
    if predecessor_product_code is None and body.predecessor_project_id:
        prior = store.query_one("SELECT product_code FROM rr_projects WHERE id = ? AND owner_sub = ?",
                                (body.predecessor_project_id, owner_sub))
        predecessor_product_code = (prior["product_code"] if prior else None) or None
    try:
        # 과제 행과 owner 멤버 행은 한 트랜잭션이다(risk_store rr_project_members 불변식 — owner 행 정확히 1건).
        with store.tx():
            store.execute(
                "INSERT INTO rr_projects(id, owner_sub, code, name, stage, classification,"
                " predecessor_project_id, product_code, product_refs_json, predecessor_product_code,"
                " adh_team, adh_group, character_status, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'seed',?,?)",
                (project_id, owner_sub, body.code, body.name, body.stage, body.classification,
                 body.predecessor_project_id, product_code,
                 canonical_json(refs) if refs else None, predecessor_product_code,
                 scope.get("team"), scope.get("group"), now, now),
            )
            store.execute(
                "INSERT INTO rr_project_members(project_id, owner_sub, email, role, added_by, added_at,"
                " updated_at) VALUES (?,?,?,'owner',?,?,?)",
                (project_id, owner_sub, owner_sub, owner_sub, now, now),
            )
    except sqlite3.IntegrityError as exc:
        raise AppError("E409", f"이미 있는 과제 코드입니다 — {body.code}.", 409) from exc
    return _project_row(project_id, owner_sub)


def _project_sources(project_id: str) -> list[dict]:
    """그 과제의 소스 — 과제 주인의 행만이다(하위 표의 owner_sub 는 rr_projects.owner_sub 의 복제다, plan §5.2.1). 주인이 다른 행은
    남이 그 과제 id 를 적어 들여온 행이라(들여오기가 부모를 보기 전에 선 것) 싣지 않는다."""
    rows = get_store().query(
        "SELECT s.id AS id, s.kind AS kind, s.app_key AS app_key, s.ref_json AS ref_json, s.ref_key AS ref_key,"
        " s.bridge_declared AS bridge_declared, s.probe_json AS probe_json, s.probe_at AS probe_at,"
        " s.adapter_version AS adapter_version FROM rr_sources s JOIN rr_projects p ON p.id = s.project_id"
        " WHERE s.project_id = ? AND s.owner_sub = p.owner_sub ORDER BY s.kind, s.id", (project_id,),
    )
    out = []
    for row in rows:
        probe = _loads(row["probe_json"], {})
        out.append({"id": row["id"], "kind": row["kind"], "app_key": row["app_key"],
                    "ref": _loads(row["ref_json"], {}), "bridge_declared": bool(row["bridge_declared"]),
                    "probe": probe, "probe_at": row["probe_at"],
                    "status": probe.get("status") or ("linked" if probe.get("reachable") else "unlinked")})
    return out


@router.get("/projects")
def list_projects(ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제 카드 그리드의 원천 — 소스 상태·최근 스냅샷·열린 타깃·커버리지·level, 그리고 등급 · 수명 주기 · 코퍼스 제외 · 내 역할.

    부른 사람이 소유하거나 구성원(편집자 · 보기)인 과제다 — 조직 공개(org)만으로는 들지 않는다(MCP 의 visible_projects 와 다르다)."""
    email = _require_user(ident)
    # 멤버 행은 편집자 · 보기만 센다 — owner 는 과제 행의 주인 열만 정한다(project_role 과 같은 판정).
    rows = get_store().query(
        "SELECT id FROM rr_projects WHERE owner_sub = ? OR id IN (SELECT project_id FROM rr_project_members"
        " WHERE email = ? AND role IN ('viewer', 'editor'))", (email, email))
    return projects_payload(project_ids=[r["id"] for r in rows], viewer=email)


def projects_payload(*, project_ids: list[str], viewer: str | None = None) -> dict:
    """`GET /projects` 본체 — MCP `risk_list_projects` 와 같은 함수.

    범위는 부르는 쪽이 정한 과제 집합이다 — 웹은 소유 ∪ 구성원(`list_projects`), MCP 는 **볼 수 있는 과제 집합**(`visible_projects`)
    이다. `viewer` 는 카드의 `my_role`(owner · editor · viewer, 구성원이 아니면 null — 조직 공개로만 보이는 과제)을 셀 사람이다 —
    owner 는 과제 행의 주인 열만, 멤버 행은 편집자 · 보기만 센다(project_role 과 같은 판정).
    id 를 알아낼 길이 이것뿐이라(나머지 도구가 전부 id 를 인자로 받는다) 목록이 곧 진입점이다."""
    store = get_store()
    if not project_ids:
        return {"projects": []}
    marks = ",".join("?" for _ in project_ids)
    rows = store.query(
        f"SELECT id, code, name, stage, owner_sub, classification, lifecycle, corpus_excluded, created_at FROM rr_projects"
        f" WHERE id IN ({marks}) ORDER BY created_at DESC, id", tuple(project_ids))
    roles = ({r["project_id"]: r["role"] for r in store.query(
        "SELECT project_id, role FROM rr_project_members WHERE email = ? AND role IN ('viewer', 'editor')",
        (viewer,))} if viewer else {})
    projects = []
    for row in rows:
        _own = row["owner_sub"]
        # 스냅샷 · 소스도 대상처럼 과제 주인의 행만 센다(get_project 와 같은 거름).
        last = store.query_one(
            "SELECT MAX(created_at) AS ts FROM rr_snapshots WHERE project_id = ? AND owner_sub = ?", (row["id"], _own))
        targets = [dict(t) for t in store.query(
            "SELECT target_key, level, created_at FROM rr_targets WHERE project_id = ? AND owner_sub = ?"
            " ORDER BY created_at DESC", (row["id"], _own))]
        coverage_pct = None
        if targets:
            summary = planner.coverage_summary(store, targets[0]["target_key"])
            if summary["roster_size"]:
                coverage_pct = round(100.0 * summary["terminal_n"] / summary["roster_size"], 1)
        _snap = store.query_one(
            "SELECT id FROM rr_snapshots WHERE project_id = ? AND owner_sub = ? ORDER BY created_at DESC, id LIMIT 1",
            (row["id"], _own))
        projects.append({
            "id": row["id"], "code": row["code"], "name": row["name"], "stage": row["stage"],
            "targets": [t["target_key"] for t in targets],
            "last_snapshot_id": _snap["id"] if _snap else None,
            "sources": [{"kind": s["kind"], "app_key": s["app_key"], "status": s["status"]}
                        for s in _project_sources(row["id"])],
            "last_snapshot_at": last["ts"] if last else None,
            "open_targets": sum(1 for t in targets if t["level"] != "C2(closed)"),
            "coverage_pct": coverage_pct,
            "level": targets[0]["level"] if targets else None,
            "classification": row["classification"],
            "lifecycle": row["lifecycle"],
            "corpus_excluded": bool(row["corpus_excluded"]),
            "my_role": "owner" if viewer is not None and _own == viewer else roles.get(row["id"]),
        })
    return {"projects": projects}


# 과제 상세의 과제 행에 더 싣는 메타 열(plan §8.2.3 · §8.2.4 ProjectPage 머리 — PATCH 가 바꾸는 열과 상태).
PROJECT_META_COLS: tuple[str, ...] = (
    "classification", "lifecycle", "closed_at", "corpus_excluded", "excluded_reason", "mcp_visibility",
    "product_code", "product_refs_json", "predecessor_product_code", "status",
)


@router.get("/projects/{project_id}")
def get_project(project_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """ProjectPage 한 화면 — 과제(메타 열까지)·멤버·소스·스냅샷 헤더·타깃 헤더·잡·성격 태그.

    구성원(보기 이상)이 연다 — 남은 없는 과제와 같은 404 다(require_role, 남 숨김). 과제 행의 `corpus_excluded` 는 bool, 제품 연결
    (`product_refs_json`)은 푼 배열이다. 대상 · 잡 · 스냅샷 · 소스 · 성격 태그는 부른 사람이 아니라 과제의 주인(신원 앵커 — 하위 표의
    owner_sub 는 그 복제다)의 행으로 고른다 — 구성원이 열어도 그 과제의 것이 보이고, 남이 그 과제 id 를 적어 들여온 행(주인이 다르다)은
    싣지 않는다. 스냅샷 머리는 이름(그 스냅샷을 만든 동결 잡의 label — 같은 주인의 잡만, 동결 잡 없이 언 것은 null) · 앱 판 · 어댑터 판 ·
    강등 표지 전부(`degraded_json` — `degraded` 는 그 첫 값인 호환 열)를 함께 싣는다."""
    email = _require_user(ident)
    if not _is_admin(ident):                     # 관리자는 전 과제를 읽는다(OI-5 — 포털 plan §0.6 · §5.2.1)
        require_role(project_id, email, "viewer")
    elif get_store().query_one("SELECT id FROM rr_projects WHERE id = ?", (project_id,)) is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    _note_admin_read(_admin_reader(ident), project_id)        # 구성원이 아닌 관리자의 열람 줄(사용자 결정 11-01)
    store = get_store()
    project = dict(store.query_one(
        "SELECT id, owner_sub, code, name, stage, predecessor_project_id, adh_team, adh_group, character_status,"
        f" created_at, updated_at, {', '.join(PROJECT_META_COLS)} FROM rr_projects WHERE id = ?", (project_id,)))
    project["corpus_excluded"] = bool(project["corpus_excluded"])
    project["product_refs_json"] = _loads(project["product_refs_json"], [])
    owner_sub = project["owner_sub"]
    snapshots = []
    for row in store.query(
        "SELECT s.id AS id, s.ir_version AS ir_version, s.ir_hash AS ir_hash, s.kinds_json AS kinds_json,"
        " s.node_count AS node_count, s.edge_count AS edge_count, s.warnings_n AS warnings_n, s.degraded AS degraded,"
        " s.degraded_json AS degraded_json, s.app_versions_json AS app_versions_json,"
        " s.adapter_versions_json AS adapter_versions_json, s.created_at AS created_at, j.label AS label"
        " FROM rr_snapshots s LEFT JOIN rr_snapshot_jobs j ON j.id = s.job_id AND j.owner_sub = s.owner_sub"
        " WHERE s.project_id = ? AND s.owner_sub = ? ORDER BY s.created_at DESC, s.id", (project_id, owner_sub)):
        head = dict(row)
        head["degraded_json"] = _loads(head["degraded_json"], [])
        head["app_versions"] = _loads(head.pop("app_versions_json"), {})
        head["adapter_versions"] = _loads(head.pop("adapter_versions_json"), {})
        snapshots.append(head)
    targets = [dict(r) for r in store.query(
        "SELECT target_key, kind, ref_id, level, close_level, verdict_candidate, verdict_final, created_at,"
        " external_sync_json FROM rr_targets WHERE project_id = ? AND owner_sub = ? ORDER BY created_at DESC",
        (project_id, owner_sub))]
    for target in targets:
        # RA·AIDataHub 반영 요약 — 보내는 쪽이 아직 없다는 것까지 보인다(R3 · U-4).
        target["external_sync"] = ra_client.sync_summary(ra_client.parse_external_sync(target.pop("external_sync_json")))
    jobs = [dict(r) for r in store.query(
        "SELECT j.id AS id, j.target_key AS target_key, j.tier AS tier, j.state AS state,"
        " j.pause_reason AS pause_reason, j.panels_done AS panels_done, j.panels_total AS panels_total,"
        " j.error AS error, j.progress_json AS progress_json, COALESCE(j.mode, 'panels') AS mode"
        " FROM rr_jobs j JOIN rr_targets t"
        " ON t.target_key = j.target_key WHERE t.project_id = ? AND j.owner_sub = ?"
        " ORDER BY j.created_at DESC LIMIT 50", (project_id, owner_sub))]
    tags = [dict(r) for r in store.query(
        "SELECT tag, COUNT(*) AS n FROM rr_character WHERE project_id = ? AND owner_sub = ? AND tag IS NOT NULL"
        " GROUP BY tag ORDER BY n DESC, tag LIMIT 10", (project_id, owner_sub))]
    return {
        "project": project,
        "members": [{"email": m["email"], "role": m["role"]} for m in _members_of(project_id)],
        "sources": _project_sources(project_id),
        "snapshots": snapshots,
        "targets": targets,
        # 거르지 않고 방식(mode)을 싣는다 — 검토 잡(reviews)도 이 과제의 잡이다(재설계 M2 S6).
        "jobs": [{"id": j["id"], "target_key": j["target_key"], "tier": j["tier"], "state": j["state"],
                  "kind": "panel_batch" if j["mode"] == "panels" else "review_batch", "mode": j["mode"],
                  "error": j["error"],
                  "progress": {"done": j["panels_done"], "total": j["panels_total"],
                               # 미뤄 둔 멈춤 칸은 러너 안쪽 칸이다 — 싣지 않는다(까닭은 잡 error, HWAXRisk context-notes CC-32)
                               **{k: v for k, v in _loads(j["progress_json"], {}).items() if k != runner.DEFERRED_KEY}}}
                 for j in jobs],
        "character_top_tags": tags,
        # 부른 사람의 역할(owner · editor · viewer — 과제 목록 카드의 my_role 과 같은 판정, 구성원이 아닌 관리자는 null) — 화면이 쓰기
        # 단추를 이 값으로 가른다(보기는 잠그고 까닭을 보인다, OI-2). 서버의 거절은 그대로다(화면은 미리 알릴 뿐이다).
        "my_role": project_role(project_id, email),
    }


ROLE_RANK: dict[str, int] = {"viewer": 1, "editor": 2, "owner": 3}
PROJECT_PATCH_COLS: tuple[str, ...] = (
    "lifecycle", "closed_at", "corpus_excluded", "excluded_reason", "classification",
    "mcp_visibility", "product_code", "product_refs_json", "predecessor_product_code",
)
LIFECYCLES = ("active", "shipped", "cancelled", "archived")
CLASSIFICATIONS = ("internal", "confidential")
MCP_VISIBILITIES = ("private", "org")
EXCLUDED_REASONS = ("fixture", "misregistered", "duplicate", "user")


def project_role(project_id: str, email: str) -> str | None:
    """그 과제에서 이 사람의 role — 소유자는 언제나 owner, 아니면 rr_project_members 의 편집자 · 보기 행(없으면 None).

    owner 는 과제 행의 주인 열(신원 앵커)만 정한다 — owner 멤버 행은 그 주인의 것뿐이라(risk_store 불변식 · 소유는 이양만이 바꾼다) 다른
    사람의 owner 행은 역할로 읽지 않는다. 그런 행은 남이 들여오기로 적은 것이었다(그 사람이 이양까지 했다 — 반대 검토 10-31 High)."""
    store = get_store()
    row = store.query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (project_id,))
    if row is None:
        return None
    if row["owner_sub"] == email:
        return "owner"
    member = store.query_one(
        "SELECT role FROM rr_project_members WHERE project_id = ? AND email = ?", (project_id, email))
    return member["role"] if member is not None and member["role"] in MEMBER_ROLES else None


def require_role(project_id: str, email: str, need: str) -> str:
    """`need` 이상의 권한을 요구한다 — 멤버가 아니면 404(존재를 숨긴다), 등급 미달은 403 role_insufficient."""
    role = project_role(project_id, email)
    if role is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    if ROLE_RANK.get(role, 0) < ROLE_RANK.get(need, 9):
        raise AppError("role_insufficient", f"이 작업에는 {need} 이상 권한이 필요합니다(현재 {role}).", 403)
    return role


def _member_or_missing(project_id: str, email: str, need: str, missing: AppError) -> str:
    """`need` 이상의 구성원 — 구성원이 아닌 남이면 그 경로의 '없다' 답(`missing`)과 같은 404 다. 그 행이 있다는 것과 과제 id 를 흘리지
    않는다(반대 검토 LOW 17 · review1 L2 · 남 숨김 훑기). 등급 미달은 그대로 403 이다(구성원은 그 행이 있는 것을 안다)."""
    try:
        return require_role(project_id, email, need)
    except AppError as exc:
        if exc.http_status != 404:
            raise
        raise missing from None


# ---------------------------------------------------------------- 구성원 읽기(사용자 결정 10-31 — 계획서대로 구성원도 읽는다, context-notes MB-1)
# 부른 사람이 구성원(편집자 · 보기)인 과제 — project_role 의 멤버 갈래와 같은 판정이다(owner 는 과제 행의 주인 열만 정한다, RD-10).
# 자리표 하나(email).
_MEMBER_PROJECTS_SQL = "SELECT project_id FROM rr_project_members WHERE email = ? AND role IN ('viewer', 'editor')"
# 부른 사람이 웹으로 읽는 과제 — 소유 ∪ 구성원(과제 목록과 같은 범위, 조직 공개만으로는 들지 않는다). 자리표 둘(email, email).
_READABLE_PROJECTS_SQL = f"SELECT id FROM rr_projects WHERE owner_sub = ? OR id IN ({_MEMBER_PROJECTS_SQL})"


def readable_project_ids(email: str) -> set[str]:
    """부른 사람이 웹으로 읽는 과제 id — 소유 ∪ 구성원(편집자 · 보기)."""
    return {r["id"] for r in get_store().query(_READABLE_PROJECTS_SQL, (email, email))}


def _member_row_sql(table: str, *, admin: AdminRead | None = None) -> str:
    """과제 열이 있는 표에서 구성원 길로 읽는 행 — 부른 사람이 구성원인 과제의, 그 과제 주인의 행. 자리표 하나(email).

    하위 표의 owner_sub 는 과제 주인의 복제다(plan §5.2.1) — 주인이 다른 행은 고침 전의 들여오기가 남의 과제에 매단 것이라(RD-10) 이
    길로는 싣지 않는다. 부른 사람 자신의 행(오늘의 주인 길)은 부르는 쪽이 `owner_sub = ?` 로 따로 잇는다. `admin` 이면 전 과제(그 과제
    주인의 행)다 — 관리자는 전 과제의 구성원처럼 읽는다(OI-5). 자리표 하나는 그대로 받는다(부르는 쪽의 인자 꼴이 같게). 이 조각으로 찾은 행의
    과제는 부르는 쪽이 열람 줄로 남긴다(`_note_admin_read`)."""
    owner_rows = f"{table}.owner_sub = (SELECT p.owner_sub FROM rr_projects p WHERE p.id = {table}.project_id)"
    if admin:
        return f"(? IS NOT NULL AND {owner_rows})"
    return f"({table}.project_id IN ({_MEMBER_PROJECTS_SQL}) AND {owner_rows})"


def _reader(row_owner: Any, project_id: Any, email: str, *, admin: AdminRead | None = None) -> str:
    """과제에 딸린 행 하나를 읽을 owner_sub — 부른 사람이 그 과제의 구성원(보기 이상 — project_role)이고 그 행이 과제 주인의 행이면 행의
    주인, 아니면 부른 사람이다.

    부른 사람을 돌려주면 본체의 주인 검사(`_project_row` · `_snapshot_row` · `_target_row` · …)가 오늘과 같은 404 를 낸다 — 남과 없는
    행은 글자까지 같은 답이고(남 숨김) 주인의 길은 그대로다. 구성원이면 본체가 그 과제 주인의 행으로 고르므로 주인과 같은 답이다(RD-1 이
    과제 상세에 한 것과 같다). 행 주인이 과제 주인과 다르면 구성원 길로 열지 않는다(`_member_row_sql` 과 같은 까닭).

    `admin`(부른 사람이 risk_admin_roles — `_admin_reader`)이면 구성원 검사를 건너뛴다 — 관리자는 전 과제의 편집자다(포털 plan §0.6 — owner ⊃
    editor ⊃ viewer(읽기), §5.2.1 '멤버 행 없이 editor 로 통과'). 쓰기 문(`_writer`)의 관리자 우회와 같다(OI-5). 행 주인 대조는 그대로라
    남이 매단 행은 관리자에게도 열리지 않는다. MCP 길에는 관리자가 없다(mcp_identity 가 역할을 뗀다 — SEC-2). 구성원이 아닌 관리자에게 열어
    주면 그 과제의 열람 줄을 남긴다(`_note_admin_read` — 사용자 결정 11-01)."""
    if not row_owner or row_owner == email or not project_id:
        return email
    if not admin and project_role(str(project_id), email) is None:
        return email
    anchor = get_store().query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (project_id,))
    if anchor is None or anchor["owner_sub"] != row_owner:
        return email
    _note_admin_read(admin, project_id)
    return str(row_owner)


def _project_reader(project_id: str, email: str, *, admin: AdminRead | None = None) -> str:
    row = get_store().query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (project_id,))
    return _reader(row["owner_sub"], project_id, email, admin=admin) if row is not None else email


def _snapshot_reader(snapshot_id: str, email: str, *, admin: AdminRead | None = None) -> str:
    row = get_store().query_one("SELECT owner_sub, project_id FROM rr_snapshots WHERE id = ?", (snapshot_id,))
    return _reader(row["owner_sub"], row["project_id"], email, admin=admin) if row is not None else email


def _target_reader(target_key: str, email: str, *, admin: AdminRead | None = None) -> str:
    """대상은 그 과제(rr_targets.project_id)로 본다 — 비교 대상의 base 과제는 보지 않는다(MCP mcp_scope_owner · 반출과 같은 규칙, D50)."""
    row = get_store().query_one("SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    return _reader(row["owner_sub"], row["project_id"], email, admin=admin) if row is not None else email


def _panel_reader(panel_id: str, email: str, *, admin: AdminRead | None = None) -> str:
    """패널은 과제를 직접 안 들고 대상을 거친다 — 그 대상의 과제로 본다."""
    row = get_store().query_one(
        "SELECT p.owner_sub AS owner_sub, t.project_id AS project_id FROM rr_panels p"
        " LEFT JOIN rr_targets t ON t.target_key = p.target_key WHERE p.id = ?", (panel_id,))
    return _reader(row["owner_sub"], row["project_id"], email, admin=admin) if row is not None else email


def _writer(row_owner: Any, project_id: Any, ident: identity.Identity) -> str:
    """과제에 딸린 행 하나에 쓸 owner_sub(사용자 결정 10-31 '계획서대로 편집자도 쓴다', MB-14) — 부른 사람이 그 과제의 편집자 이상(관리자는
    편집자 — plan §0.6, 기존 편집자 길 `_editable_target` 과 같다)이고 그 행이 과제 주인의 행이면 행의 주인이다. 쓰는 행은 과제 주인의 것이고
    (하위 표의 owner_sub 는 과제 주인의 복제다) 부른 사람은 decided_by · 감사 행위자로 남는다.

    구성원이 아닌 남 · 없는 행 · 주인이 다른 행(들여오기가 남긴 것)이면 부른 사람을 돌려줘 본체의 주인 검사가 오늘과 같은 404 를 낸다(남과
    없는 것이 같은 답). 보기는 403 role_insufficient 다(plan §5.2.1 — 구성원의 등급 미달은 404 가 아니라 403). 행 주인이 부른 사람이면 문을
    보지 않는다(주인의 길 그대로). 관리자가 편집자에 못 미쳐 우회로 지나면 그 과제의 관리자 쓰기 줄을 남긴다(`_note_admin_write`)."""
    email = _require_user(ident)
    if not row_owner or row_owner == email or not project_id:
        return email
    anchor = get_store().query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (project_id,))
    if anchor is None or anchor["owner_sub"] != row_owner:
        return email
    if not _is_admin(ident):
        if project_role(str(project_id), email) is None:
            return email
        require_role(str(project_id), email, "editor")
    _note_admin_write(ident, project_id)
    return str(row_owner)


def _project_writer(project_id: str, ident: identity.Identity) -> str:
    row = get_store().query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (project_id,))
    return _writer(row["owner_sub"] if row is not None else None, project_id, ident)


def _snapshot_writer(snapshot_id: str, ident: identity.Identity) -> str:
    row = get_store().query_one("SELECT owner_sub, project_id FROM rr_snapshots WHERE id = ?", (snapshot_id,))
    return _writer(row["owner_sub"] if row is not None else None, row["project_id"] if row is not None else None, ident)


def _target_writer(target_key: str, ident: identity.Identity) -> str:
    row = get_store().query_one("SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    return _writer(row["owner_sub"] if row is not None else None, row["project_id"] if row is not None else None, ident)


def _panel_writer(panel_id: str, ident: identity.Identity) -> str:
    row = get_store().query_one(
        "SELECT p.owner_sub AS owner_sub, t.project_id AS project_id FROM rr_panels p"
        " LEFT JOIN rr_targets t ON t.target_key = p.target_key WHERE p.id = ?", (panel_id,))
    return _writer(row["owner_sub"] if row is not None else None, row["project_id"] if row is not None else None, ident)


def _snapshot_project(snapshot_id: str) -> str | None:
    """스냅샷의 과제 — 없는 스냅샷이면 None."""
    row = get_store().query_one("SELECT project_id FROM rr_snapshots WHERE id = ?", (snapshot_id,))
    return row["project_id"] if row is not None else None


def _diff_reader(diff_id: str, email: str, *, admin: AdminRead | None = None) -> str:
    """비교는 두 과제(base · target)를 다 읽는 사람이 연다(MCP mcp_scope_owner 와 같은 규칙 — 한쪽만 읽는 사람에게 다른 쪽 내용을 싣지
    않는다). 행 주인은 두 과제 가운데 하나의 주인이어야 한다 — 비교는 이양이 옮기지 않아(TRANSFER_PROJECT_TABLES 밖) 한쪽 과제를 넘긴
    뒤에도 만든 사람의 행으로 남고, 두 과제 어느 쪽의 주인도 아닌 행은 고침 전의 들여오기가 남의 과제를 적어 넣은 것이다(RD-10). 관리자에게
    열어 주면 두 과제 가운데 구성원이 아닌 과제마다 열람 줄을 남긴다(`_note_admin_read`)."""
    store = get_store()
    row = store.query_one("SELECT owner_sub, base_project_id, target_project_id FROM rr_diffs WHERE id = ?", (diff_id,))
    if row is None or row["owner_sub"] == email:
        return email
    projects = (row["base_project_id"], row["target_project_id"])
    if not all(p and (admin or project_role(str(p), email) is not None) for p in projects):   # 관리자는 두 과제를 다 읽는다(OI-5)
        return email
    owners = {r["owner_sub"] for r in store.query("SELECT owner_sub FROM rr_projects WHERE id IN (?, ?)", projects)}
    if row["owner_sub"] not in owners:
        return email
    _note_admin_reads(admin, projects)
    return str(row["owner_sub"])


class ProjectPatchBody(BaseModel):
    lifecycle: str | None = None
    closed_at: int | None = None
    corpus_excluded: bool | None = None
    excluded_reason: str | None = None
    classification: str | None = None
    mcp_visibility: str | None = None
    product_code: str | None = None
    product_refs_json: list | None = None
    predecessor_product_code: str | None = None


@router.patch("/projects/{project_id}")
def patch_project(project_id: str, body: ProjectPatchBody,
                  ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제 메타 갱신(editor, `mcp_visibility` 는 owner 만) — plan §8.2.3.

    `corpus_excluded` 토글은 같은 트랜잭션에서 delta 선례·패턴을 재합산하고,
    `mcp_visibility` 변경은 `external_sync.ra` 의 `withheld → pending` 을 풀고 감사 1행을 남긴다(§5.5.3).
    """
    owner_sub = _require_user(ident)
    role = require_role(project_id, owner_sub, "editor")
    store = get_store()
    before = store.query_one(
        "SELECT id, owner_sub, status, lifecycle, corpus_excluded, excluded_reason, classification,"
        " mcp_visibility, product_code, product_refs_json, predecessor_product_code, closed_at"
        " FROM rr_projects WHERE id = ?", (project_id,))
    if before is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    if before["status"] == "purged":
        raise AppError("project_purged", "회수된 과제는 고칠 수 없습니다.", 409)

    patch = body.model_dump(exclude_unset=True)
    if body.mcp_visibility is not None and role != "owner":
        raise AppError("role_insufficient", "mcp_visibility 는 과제 소유자만 바꿀 수 있습니다.", 403)
    if body.lifecycle is not None and body.lifecycle not in LIFECYCLES:
        raise AppError("E100", f"lifecycle 은 {list(LIFECYCLES)} 중 하나여야 합니다.", 422)
    if body.classification is not None and body.classification not in CLASSIFICATIONS:
        raise AppError("E100", f"classification 은 {list(CLASSIFICATIONS)} 중 하나여야 합니다.", 422)
    if body.mcp_visibility is not None and body.mcp_visibility not in MCP_VISIBILITIES:
        raise AppError("E100", f"mcp_visibility 는 {list(MCP_VISIBILITIES)} 중 하나여야 합니다.", 422)
    if (body.classification == "internal" and before["classification"] == "confidential"
            and role != "owner"):
        raise AppError("classification_downgrade", "confidential → internal 은 과제 소유자만 할 수 있습니다.", 422)
    excluded_now = bool(patch["corpus_excluded"]) if "corpus_excluded" in patch else bool(before["corpus_excluded"])
    reason_now = patch.get("excluded_reason", before["excluded_reason"])
    if excluded_now and not (reason_now or "").strip():
        raise AppError("excluded_reason_required", "corpus_excluded=1 에는 excluded_reason 이 필요합니다.", 422)
    if reason_now and reason_now not in EXCLUDED_REASONS:
        raise AppError("E100", f"excluded_reason 은 {list(EXCLUDED_REASONS)} 중 하나여야 합니다.", 422)

    values: dict[str, Any] = {}
    for col in PROJECT_PATCH_COLS:
        if col not in patch:
            continue
        value = patch[col]
        if col == "corpus_excluded":
            value = 1 if value else 0
        elif col == "product_refs_json":
            value = canonical_json(value) if value is not None else None
        values[col] = value
    if not values:
        raise AppError("E100", "바꿀 필드가 없습니다.", 422)
    # lifecycle 이 active 를 떠나면 closed_at 을 기본으로 찍는다(호출자가 명시하면 그 값이 이긴다).
    if values.get("lifecycle") not in (None, "active") and "closed_at" not in values:
        values["closed_at"] = now_epoch()

    corpus_changed = "corpus_excluded" in values and values["corpus_excluded"] != int(before["corpus_excluded"] or 0)
    visibility_changed = "mcp_visibility" in values and values["mcp_visibility"] != before["mcp_visibility"]
    now = now_epoch()
    recomputed = {"delta_priors_rows": 0, "patterns_rows": 0}
    resynced = {"targets": 0, "ra_ops_released": 0}

    with store.tx():
        assignments = ", ".join(f"{col} = ?" for col in values)
        params = [*values.values()]
        if visibility_changed:
            assignments += ", mcp_visibility_by = ?, mcp_visibility_at = ?"
            params += [owner_sub, now]
        store.execute(f"UPDATE rr_projects SET {assignments}, updated_at = ? WHERE id = ?",
                      (*params, now, project_id))
        if corpus_changed:
            # 코퍼스 필터가 바뀌면 delta 선례·패턴의 분모가 바뀐다(§0.6 코퍼스 필터).
            recomputed["delta_priors_rows"] = int(learning.recompute_label_priors(store, now=now) or 0)
            mined = learning.mine_patterns(store, owner_sub=owner_sub, now=now) or {}
            recomputed["patterns_rows"] = len(mined.get("created") or ()) + len(mined.get("updated") or ())
        if visibility_changed:
            resynced = _release_withheld(store, project_id, now)
            resynced["adh_retag_ops"] = _queue_visibility_retag(store, project_id, values["mcp_visibility"])
            # RA 에 나간 것 — 조직 공개를 떠나면 거두고, 다시 열면 거둔 것을 다시 표기한다(사용자 결정 10-31 (가), RK-01 거두기).
            resynced["ra_retract_ops"] = ra_client.queue_retracts(
                store, project_id, "org" if values["mcp_visibility"] == "org" else "private", by=owner_sub)
            _audit(store, owner_sub, scope="project", subject_id=project_id, project_id=project_id,
                   action="project.mcp_visibility", before={"mcp_visibility": before["mcp_visibility"]},
                   after={"mcp_visibility": values["mcp_visibility"]})
        else:
            _audit(store, owner_sub, scope="project", subject_id=project_id, project_id=project_id,
                   action="project.update", before={k: before[k] for k in values},
                   after=dict(values))

    row = store.query_one(
        "SELECT id, owner_sub, code, name, stage, lifecycle, closed_at, corpus_excluded, excluded_reason,"
        " classification, mcp_visibility, product_code, product_refs_json, predecessor_product_code,"
        " status, created_at, updated_at FROM rr_projects WHERE id = ?", (project_id,))
    out = {"project": dict(row), "recomputed": recomputed}
    if visibility_changed:
        out["resynced"] = resynced
    return out


def _release_withheld(store: Any, project_id: str, now: int) -> dict:
    """`mcp_visibility='org'` 로 열린 과제의 타깃에서 `external_sync.ra` 의 withheld 를 pending 으로 되돌린다."""
    released_targets = 0
    released_ops = 0
    for row in store.query(
        "SELECT target_key, external_sync_json FROM rr_targets WHERE project_id = ?", (project_id,)):
        sync = ra_client.load_external_sync(store, row["target_key"])
        channel = sync.get("ra") or {}
        if channel.get("state") != "withheld":
            continue
        channel["state"] = "pending"
        channel["next_at"] = now
        sync["ra"] = channel
        ra_client.save_external_sync(store, row["target_key"], sync)
        released_targets += 1
        released_ops += len(channel.get("pending_ops") or [])
    return {"targets": released_targets, "ra_ops_released": released_ops}


def _queue_visibility_retag(store: Any, project_id: str, visibility: str) -> int:
    """가시성이 바뀐 과제의 AIDataHub 레코드에 태그 재부착 op 를 올린다(본문 무변경 UPSERT, plan §8.2.5 ②)."""
    ops = 0
    for row in store.query(
        "SELECT target_key FROM rr_targets WHERE project_id = ? ORDER BY target_key", (project_id,)
    ):
        records = store.query(
            "SELECT adh_record_id FROM rr_seat_opinions WHERE target_key = ? AND adh_record_id IS NOT NULL",
            (row["target_key"],))
        payload = [{"op": "retag", "reason": "visibility_retag", "record_id": str(r["adh_record_id"]),
                    "visibility": visibility} for r in records]
        if not payload:
            continue
        ra_client.queue_sync_ops(store, row["target_key"], "adh", payload)
        ops += len(payload)
    return ops


# ---------------------------------------------------------------- 멤버십·이양·이력·폐기(plan §5.2.1·§5.2.6·§8.2.3)
# 이양이 owner_sub 를 함께 옮기는 하위 11표(전부 project_id 를 직접 갖는다). 신원 앵커는 rr_projects.owner_sub
# 하나이고 하위 표의 owner_sub 는 그 복제라 불일치는 불변식 위반이다(plan §5.2.1).
TRANSFER_PROJECT_TABLES: tuple[str, ...] = (
    "rr_project_members", "rr_sources", "rr_requirements", "rr_snapshots", "rr_snapshot_jobs",
    "rr_dim_defs", "rr_iface_ledger", "rr_targets", "rr_findings", "rr_character", "rr_labels",
    # v7(F2 단면 자리 찾기) — 변환 등록부. 빠뜨리면 이양 뒤 새 주인의 반출 · 위치 찾기에서 사라진다.
    "rr_board_transforms",
)
# 과제를 직접 가리키지 않고 스냅샷·타깃을 거쳐 달린 표. 같은 트랜잭션에서 함께 옮긴다.
TRANSFER_DERIVED: tuple[tuple[str, str], ...] = (
    ("rr_ir_nodes", "snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"),
    ("rr_ir_edges", "snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"),
    ("rr_states", "snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"),
    ("rr_snapshot_calls", "snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"),
    ("rr_gate_acks", "snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"),
    ("rr_coverage", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_roster", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_panels", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_panel_calls", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # 빠뜨리면 새 소유자의 반출(owner_sub 스코프)에서 해석 원장이 사라져 voc:·paper: 인용이 dangling 된다.
    ("rr_brief_calls", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_seat_opinions", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_jobs", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_registry", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_registry_status_log", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_claim_refs", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_delta_contrib", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # v4(재설계 M2) — 검토 단위와 셀 원장. 빠뜨리면 이양 뒤 새 소유자의 반출에서 사라진다. 카드 묶음(rr_card_packs)은
    # 소유자가 없는 박스 지역 사본이라 옮길 것이 없다.
    ("rr_unit_builds", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_units", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_expert_reports", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_review_cells", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_card_verdicts", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_review_calls", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # v5(재설계 M3) — 쟁점·영역 요약·종합 보고서 판·완결 확인과 근거 꾸러미 실호출. 빠뜨리면 이양 뒤 새 소유자의 반출에서 사라진다.
    ("rr_issues", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_summaries", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_reports", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_close_acks", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_unit_live", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # v8(판정표 원장 — HWAXPortal docs/request-1117) — 틀 · 층 · 판 · 행 · 덮은 칸 · 근거 묶음 · 숫자 원장 · 금지값 · 내보내기 기록. 빠뜨리면 이양 뒤
    # 새 주인의 읽기(대상 주인의 행) · 반출에서 판정표가 사라진다(반대 검토 M2).
    ("rr_ledger_templates", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_layers", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_versions", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_rows", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_cells", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_evidence_bundles", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_numbers", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_forbidden", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_exports", "target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
)


def _gave_away(store: Any, project_id: str) -> set[str]:
    """그 과제를 넘겨 준 적이 있는 사람들 — 이양 감사(project.transfer)의 앞 주인."""
    found = (_loads(r["before_json"], {}).get("owner_sub") for r in store.query(
        "SELECT before_json FROM rr_audit WHERE action = 'project.transfer' AND project_id = ?", (project_id,)))
    return {str(owner) for owner in found if owner}


def _follow_full_transfer(store: Any, project_id: str, to_email: str) -> dict[str, int]:
    """두 과제를 다 받은 사람에게 비교 · 대응 원장을 옮긴다(사용자 결정 10-31 '둘 다 받은 사람에게 옮긴다', MB-15) — 고친 행 수(표마다).

    이 과제를 한쪽으로 하는 비교(그 변경 항목과 함께)와 대응 원장 행(intra · pair) 가운데, 모든 쪽 과제가 이제 받는 사람의 것이고(과제 안
    비교 · intra 행은 이 과제 하나뿐이다) 행 주인이 그 과제들을 다 넘겨 준 사람(이양 감사의 앞 주인)인 것만 옮긴다. 한쪽만 넘어간 것은 만든
    사람의 행 그대로다(두 과제를 다 읽는 사람이 연다 — `_diff_reader`). 넘겨 준 적이 없는 사람의 행(남이 적어 넣은 것 — RD-10)은 따라가지
    않는다. 비교 · 대응 원장은 유일 열쇠에 주인이 없어(같은 쌍은 한 행) 옮기지 않으면 받은 사람이 같은 쌍을 다시 만들 수도(유일 열쇠 500)
    대응을 다시 정할 수도(sameas_row_foreign 409) 없다. ckey 원장 · global 대응은 과제에 묶이지 않아 옮기지 않는다(MB-8). 이번 이양의 감사
    행을 쓴 뒤에 부른다 — 이번에 넘겨 준 사람도 앞 주인에 든다."""
    owners: dict[str, Any] = {}
    gave: dict[str, set[str]] = {}

    def follows(row_owner: str, sides: set[str]) -> bool:
        for side in sides:
            if side not in owners:
                found = store.query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (side,))
                owners[side], gave[side] = (found["owner_sub"] if found is not None else None), _gave_away(store, side)
            if owners[side] != to_email or row_owner not in gave[side]:
                return False
        return True

    moved = {"rr_diffs": 0, "rr_diff_events": 0, "rr_sameas": 0}
    for row in store.query("SELECT id, owner_sub, base_project_id, target_project_id FROM rr_diffs"
                           " WHERE (base_project_id = ? OR target_project_id = ?) AND owner_sub <> ?",
                           (project_id, project_id, to_email)):
        if follows(row["owner_sub"], {row["base_project_id"], row["target_project_id"]}):
            moved["rr_diffs"] += int(store.execute("UPDATE rr_diffs SET owner_sub = ? WHERE id = ?", (to_email, row["id"])) or 0)
            moved["rr_diff_events"] += int(store.execute(
                "UPDATE rr_diff_events SET owner_sub = ? WHERE diff_id = ?", (to_email, row["id"])) or 0)
    for row in store.query("SELECT id, owner_sub, pair_key FROM rr_sameas WHERE scope IN ('intra', 'pair') AND owner_sub <> ?"
                           " AND instr(pair_key, ?) > 0", (to_email, project_id)):
        sides = set(str(row["pair_key"]).split("|"))
        if project_id in sides and follows(row["owner_sub"], sides):
            moved["rr_sameas"] += int(store.execute("UPDATE rr_sameas SET owner_sub = ? WHERE id = ?", (to_email, row["id"])) or 0)
    return moved
MEMBER_ROLES = ("viewer", "editor")
RUNNING_JOB_STATES = ("queued", "running", "paused", "cancelling")


def _is_admin(ident: identity.Identity) -> bool:
    """`risk_admin_roles` 에 든 heax role 은 전 과제에서 editor 이고 이양·폐기는 owner 와 동등하다(plan §0.6)."""
    return bool(ident.role) and ident.role in tuple(config.settings.risk_admin_roles)


# ---------------------------------------------------------------- 관리자 접근 감사(사용자 결정 11-01 '쓰기 표시 + 읽기 하루 한 줄' — 포털 plan
# §5.2.1 '그 접근도 rr_audit 에 남는다', HWAXRisk context-notes AA-1 ~)
ADMIN_VIA = "admin"                  # 쓰기 감사 행의 표시 값 — 그 쓰기는 관리자 우회로만 들었다
AUDIT_VIA_KEY = "via"                # 그 값이 앉는 after 의 칸 — rr_audit 에 표시 열이 없고 DDL 은 나간 판이라 그대로 둔다
# 관리자 열람 줄의 하루 — 한국 표준시(UTC+9 · 일광 절약 없음)의 달력 날이다. 컨테이너의 TZ 에 매이지 않게 고정 오프셋으로 센다(AA-4).
AUDIT_DAY_OFFSET_S = 9 * 3600
DAY_S = 86400
# 오늘(한국 날) 그 관리자의 그 과제 접근 줄(열람 admin.read · 쓰기 문 admin.write) — 자리표 다섯(과제, 날의 처음, 다음 날의 처음, 행위,
# 관리자). 아래 INSERT 의 NOT EXISTS 와 같은 조각이다.
_ADMIN_ACCESS_TODAY_SQL = "SELECT 1 FROM rr_audit WHERE project_id = ? AND at >= ? AND at < ? AND action = ? AND actor = ?"


def _admin_via(ident: identity.Identity, project_id: Any, need: str = "editor") -> str | None:
    """쓰기 감사 행의 관리자 표시 — 부른 사람이 관리자(risk_admin_roles)이고 그 과제에서의 역할(`project_role` — 구성원이 아니면 없음)이
    `need` 에 못 미치면 "admin", 아니면 None.

    쓰기 문(`_writer` · `_require_owner` · `_target_editor` · `_closure_owner` · `_project_editor` …)이 관리자를 들인 것이 역할이 아니라
    관리자이기 때문일 때만 싣는다 — 구성원으로도 할 수 있는 쓰기(편집자의 편집자 쓰기 · 주인의 주인 쓰기)에는 싣지 않는다. `need` 는 그 쓰기의
    문이 요구한 역할이다(편집자 쓰기 editor · 주인 쓰기 owner). 쓰기가 역할을 바꾸기 전(문을 지난 곳)에 부른다 — 이양 · 멤버 고치기가 제
    역할을 바꾼 뒤에 재면 우회가 가려진다. 쓰기 문은 같은 판정으로 관리자 쓰기 줄을 남긴다(`_note_admin_write`)."""
    if not project_id or not _is_admin(ident):
        return None
    role = project_role(str(project_id), str(ident.email or ""))
    return ADMIN_VIA if ROLE_RANK.get(role or "", 0) < ROLE_RANK[need] else None


@dataclasses.dataclass(frozen=True)
class AdminRead:
    """웹 읽기 문의 관리자 우회(OI-5)를 지난 열람을 적을 사람 — 열람 줄의 행위자와 입구."""
    email: str
    channel: str


def _admin_reader(ident: identity.Identity) -> AdminRead | None:
    """부른 사람이 관리자면 읽기 문에 넘길 표지(읽기 문의 `admin` 인자 — 참이면 우회), 아니면 None. 입구는 신원 출처(쿠키 web ·
    Bearer rest)다. MCP 신원은 역할이 없어 늘 None 이다(SEC-2)."""
    if not _is_admin(ident) or not ident.email:
        return None
    return AdminRead(email=ident.email, channel=AUDIT_CHANNELS.get(ident.source, "rest"))


def audit_day_start(at: int) -> int:
    """`at`(epoch 초)이 든 한국 날의 00:00 KST 를 epoch 초로."""
    return at - (at + AUDIT_DAY_OFFSET_S) % DAY_S


def _note_admin_read(admin: AdminRead | None, project_id: Any) -> None:
    """관리자 우회로만 열린 과제 읽기를 남긴다 — (관리자, 과제, 한국 날)마다 많아야 rr_audit 한 행(`admin.read`, `_admin_access`).

    구성원(주인 포함 — 보기 행 하나로도 읽는다)의 읽기는 우회가 아니라 쓰지 않는다. 읽기 문은 열어 준 곳에서만 부른다 — 남이 매단 행처럼
    열지 않은 읽기는 남지 않는다."""
    if admin is None or not project_id or project_role(str(project_id), admin.email) is not None:
        return
    _admin_access(admin, project_id, "admin.read")


def _note_admin_write(ident: identity.Identity, project_id: Any, need: str = "editor") -> None:
    """쓰기 문이 관리자를 우회로만 들였으면(`_admin_via` — 그 문이 요구한 역할 `need` 에 못 미치는 관리자) (관리자, 과제, 한국 날)마다 많아야
    rr_audit 한 행(`admin.write`, `_admin_access` — 사용자 결정 11-01, 계획서 §5.2.1 '그 접근도 rr_audit 에 남는다'). 문 안에서 부른다 — 그
    쓰기가 제 감사 행을 남기든 아니든, 문을 지난 뒤 거절되든(422 · 409) 문을 지난 것이 접근이고 어느 쓰기 길도 건너뛰지 못한다(AA-8)."""
    if _admin_via(ident, project_id, need) is not None:
        _admin_access(_admin_reader(ident), project_id, "admin.write")


def _admin_access(admin: AdminRead | None, project_id: Any, action: str) -> None:
    """관리자 접근 줄 한 행(열람 admin.read · 쓰기 문 admin.write) — (관리자, 과제, 한국 날, 행위)마다 많아야 rr_audit 한 행(scope project ·
    after {day} — 사람이 쓴 글은 없다, 사용자 결정 11-01). 누가 우회를 썼는지는 부르는 쪽(`_note_admin_read` · `_note_admin_write`)이 가른다.

    없는 과제는 쓰지 않는다. 오늘 줄이 이미 있으면 읽기만 하고 돌아간다(진행판의 5초 폴링이 쓰기 잠금을 잡지 않는다). 쓰기는 한 문장
    (INSERT … SELECT … WHERE NOT EXISTS)이라 함께 든 두 요청이 둘 다 '없음' 을 보아도 한 행이다. 행 주인은 행위자인 관리자다(다른 감사 행과
    같다 — 그 과제 주인의 반출에는 실리지 않는다)."""
    if admin is None or not project_id:
        return
    project_id = str(project_id)
    store = get_store()
    if store.query_one("SELECT id FROM rr_projects WHERE id = ?", (project_id,)) is None:
        return
    at = now_epoch()
    start = audit_day_start(at)
    today = (project_id, start, start + DAY_S, action, admin.email)
    if store.query_one(_ADMIN_ACCESS_TODAY_SQL, today) is not None:
        return
    store.execute(
        "INSERT INTO rr_audit(id, owner_sub, actor, actor_verified, channel, scope, subject_id, project_id, action,"
        " before_json, after_json, reason, at) SELECT ?, ?, ?, ?, ?, 'project', ?, ?, ?, NULL, ?, NULL, ?"
        " WHERE NOT EXISTS (SELECT 1 FROM rr_audit WHERE project_id = ? AND at >= ? AND at < ? AND action = ? AND actor = ?)",
        (new_uuid(), admin.email, admin.email, int(admin.channel != "mcp"), admin.channel, project_id, project_id, action,
         canonical_json({"day": time.strftime("%Y-%m-%d", time.gmtime(start + AUDIT_DAY_OFFSET_S))}), at, *today))


def _note_admin_reads(admin: AdminRead | None, project_ids: Any) -> None:
    """과제 여럿 — 과제마다 `_note_admin_read`(정렬한 차례 — 같은 답이면 같은 행 차례)."""
    for project_id in sorted({str(p) for p in project_ids if p}):
        _note_admin_read(admin, project_id)


def _require_owner(project_id: str, ident: identity.Identity) -> str:
    """owner 전용 경로 — admin role 은 owner 와 동등하게 통과한다(주인이 아니면 관리자 쓰기 줄 — `_note_admin_write`)."""
    email = _require_user(ident)
    if _is_admin(ident):
        if get_store().query_one("SELECT id FROM rr_projects WHERE id = ?", (project_id,)) is None:
            raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
        _note_admin_write(ident, project_id, "owner")
        return email
    require_role(project_id, email, "owner")
    return email


def _members_of(project_id: str) -> list[dict]:
    rows = get_store().query(
        "SELECT project_id, email, role, added_by, added_at, updated_at FROM rr_project_members"
        " WHERE project_id = ? ORDER BY role, email", (project_id,))
    return [dict(r) for r in rows]


class MemberItem(BaseModel):
    email: str = Field(max_length=200)
    role: str


class MembersBody(BaseModel):
    members: list[MemberItem] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)


@router.get("/projects/{project_id}/members")
def get_members(project_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """멤버 표(viewer 이상). 멤버가 아니면 404 로 존재를 숨긴다. 구성원이 아닌 관리자는 읽고 열람 줄을 남긴다(사용자 결정 11-01)."""
    email = _require_user(ident)
    if not _is_admin(ident):
        require_role(project_id, email, "viewer")
    _note_admin_read(_admin_reader(ident), project_id)
    return {"project_id": project_id, "members": _members_of(project_id)}


@router.put("/projects/{project_id}/members")
def put_members(project_id: str, body: MembersBody,
                ident: identity.Identity = Depends(identity.current)) -> dict:
    """멤버 배열 UPSERT·삭제(owner 전용). owner 행은 여기서 바뀌지 않는다 — 이양(`/transfer`)만이 바꾼다."""
    owner_sub = _require_owner(project_id, ident)
    via = _admin_via(ident, project_id, "owner")       # 멤버를 고치기 전의 역할로 — 관리자 우회 표시(사용자 결정 11-01)
    store = get_store()
    project = store.query_one("SELECT owner_sub, status FROM rr_projects WHERE id = ?", (project_id,))
    if project is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    if project["status"] == "purged":
        raise AppError("project_purged", "회수된 과제는 고칠 수 없습니다.", 409)
    for item in body.members:
        if item.role not in MEMBER_ROLES:
            raise AppError("E100", f"role 은 {list(MEMBER_ROLES)} 중 하나여야 합니다 — {item.role!r}.", 422)
        if item.email == project["owner_sub"]:
            raise AppError("owner_row_immutable", "소유자 행은 이양으로만 바뀝니다.", 422)
    if project["owner_sub"] in set(body.remove):
        raise AppError("owner_row_immutable", "소유자 행은 지울 수 없습니다.", 422)

    before = _members_of(project_id)
    now = now_epoch()
    with store.tx():
        for item in body.members:
            store.execute(
                "INSERT INTO rr_project_members(project_id, owner_sub, email, role, added_by, added_at,"
                " updated_at) VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(project_id, email) DO UPDATE SET role = excluded.role, updated_at = excluded.updated_at",
                (project_id, project["owner_sub"], item.email, item.role, owner_sub, now, now),
            )
        for email in body.remove:
            store.execute("DELETE FROM rr_project_members WHERE project_id = ? AND email = ?",
                          (project_id, email))
        after = _members_of(project_id)
        _audit(store, owner_sub, scope="project", subject_id=project_id, project_id=project_id,
               action="member.put", before={"members": before}, after={"members": after}, via=via)
    return {"project_id": project_id, "members": after}


class TransferBody(BaseModel):
    to_email: str = Field(max_length=200)
    reason: str = Field(max_length=300)


@router.post("/projects/{project_id}/transfer")
def transfer_project(project_id: str, body: TransferBody,
                     ident: identity.Identity = Depends(identity.current)) -> dict:
    """소유권 이양 — 과제 행·멤버 두 행·하위 표 owner_sub 를 한 트랜잭션에서 옮긴다(plan §5.2.1). 이 과제에 걸린 비교 · 대응 원장 행은
    모든 쪽 과제가 받는 사람에게 모일 때 함께 옮긴다(`_follow_full_transfer` — 사용자 결정 10-31, MB-15)."""
    actor = _require_owner(project_id, ident)
    via = _admin_via(ident, project_id, "owner")       # 넘기기 전의 역할로(제게 넘기는 관리자도 우회다)
    store = get_store()
    project = store.query_one("SELECT owner_sub, status FROM rr_projects WHERE id = ?", (project_id,))
    if project is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    if project["status"] == "purged":
        raise AppError("project_purged", "회수된 과제는 이양할 수 없습니다.", 409)
    to_email = (body.to_email or "").strip().lower()
    if "@" not in to_email or to_email.startswith("@") or to_email.endswith("@"):
        raise AppError("unknown_user", f"heax 사용자 이메일이 아닙니다 — {body.to_email!r}.", 422)
    old_owner = project["owner_sub"]
    if to_email == old_owner:
        raise AppError("same_owner", "이미 이 사람이 소유자입니다.", 422)
    if not (body.reason or "").strip():
        raise AppError("E100", "이양에는 사유가 필요합니다.", 422)
    running = store.query_one(
        "SELECT COUNT(*) AS n FROM rr_jobs WHERE state IN ('queued','running','paused','cancelling')"
        " AND target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)", (project_id,))
    if int(running["n"] or 0) > 0:
        raise AppError("job_running", "진행 중 배치 잡이 있습니다 — 먼저 pause 하세요.", 409)

    now = now_epoch()
    rows_updated: dict[str, int] = {}
    with store.tx():
        store.execute("UPDATE rr_projects SET owner_sub = ?, updated_at = ? WHERE id = ?",
                      (to_email, now, project_id))
        # 새 소유자 행을 owner 로 올리고 이전 소유자는 editor 로 남긴다(멤버 행은 지우지 않는다).
        store.execute(
            "INSERT INTO rr_project_members(project_id, owner_sub, email, role, added_by, added_at, updated_at)"
            " VALUES (?,?,?,'owner',?,?,?)"
            " ON CONFLICT(project_id, email) DO UPDATE SET role = 'owner', updated_at = excluded.updated_at",
            (project_id, to_email, to_email, actor, now, now))
        store.execute(
            "UPDATE rr_project_members SET role = 'editor', updated_at = ? WHERE project_id = ? AND email = ?",
            (now, project_id, old_owner))
        for table in TRANSFER_PROJECT_TABLES:
            rows_updated[table] = int(store.execute(
                f"UPDATE {table} SET owner_sub = ? WHERE project_id = ?", (to_email, project_id)) or 0)
        for table, where in TRANSFER_DERIVED:
            rows_updated[table] = int(store.execute(
                f"UPDATE {table} SET owner_sub = ? WHERE {where}", (to_email, project_id)) or 0)
        # RA 에 나간 risk_finding 의 owner 를 새 소유자로 다시 표기한다(사용자 결정 10-31 (가) — 비공개면 거둔 꼴 그대로).
        ra_ops = ra_client.queue_retracts(store, project_id, "owner", by=actor)
        _audit(store, actor, scope="project", subject_id=project_id, project_id=project_id,
               action="project.transfer", before={"owner_sub": old_owner}, after={"owner_sub": to_email},
               reason=body.reason, via=via)
        # 두 과제를 다 받은 사람에게 비교 · 대응 원장이 따라간다(MB-15) — 위 감사 행이 이번에 넘겨 준 사람을 앞 주인으로 세운 뒤다.
        rows_updated.update(_follow_full_transfer(store, project_id, to_email))
    return {"from": old_owner, "to": to_email, "rows_updated": {"tables": rows_updated}, "ra_retract_ops": ra_ops}


@router.get("/projects/{project_id}/audit")
def get_project_audit(project_id: str, action: str | None = None, since: int = 0,
                      until: int | None = None, limit: int = 100, offset: int = 0,
                      ident: identity.Identity = Depends(identity.current)) -> dict:
    """사람 행위 감사 로그 조회(viewer 이상). 자동 전이는 애초에 rr_audit 에 들어가지 않는다(plan §0.6). 관리자 열람 줄(admin.read)도 이
    과제의 행이라 여기 선다 — 구성원이 아닌 관리자가 이 이력을 열면 제 열람 줄이 먼저 선다(사용자 결정 11-01). 줄마다 `via` 는 쓰기의 관리자
    표시다(`_audit_entry`)."""
    email = _require_user(ident)
    if not _is_admin(ident):
        require_role(project_id, email, "viewer")
    _note_admin_read(_admin_reader(ident), project_id)
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    sql = ("SELECT id, actor, actor_verified, channel, scope, subject_id, project_id, action, before_json,"
           " after_json, reason, at FROM rr_audit WHERE project_id = ? AND at >= ?")
    params: list[Any] = [project_id, int(since)]
    if action:
        sql += " AND action = ?"
        params.append(action)
    if until is not None:
        sql += " AND at <= ?"
        params.append(int(until))
    total = get_store().query_one(sql.replace(
        "SELECT id, actor, actor_verified, channel, scope, subject_id, project_id, action, before_json,"
        " after_json, reason, at FROM", "SELECT COUNT(*) AS n FROM", 1), tuple(params))
    rows = get_store().query(sql + " ORDER BY at DESC, id DESC LIMIT ? OFFSET ?", (*params, limit, offset))
    return {"project_id": project_id, "total": int(total["n"] or 0), "limit": limit, "offset": offset,
            "entries": [_audit_entry(row) for row in rows]}


TARGET_AUDIT_LIMIT_MAX = 200


@router.get("/targets/{target_key}/audit")
def get_target_audit(target_key: str, action: str | None = None, since: int = 0, until: int | None = None,
                     limit: int = 100, offset: int = 0, ident: identity.Identity = Depends(identity.current)) -> dict:
    """그 대상의 사람 행위 감사(plan §8.2.3, viewer 이상) — 칸 · 거름은 과제 감사와 같고 limit 은 1~200 으로 죈다.

    어느 행이 그 대상의 것인지는 `registry.target_audit_clause` 하나가 정한다(통합 보고서의 '사람 개입 요약' 과 같은 조각). 구성원이
    아닌 남에게는 없는 대상과 같은 404 다 — 그 대상이 있다는 것을 흘리지 않는다(남 숨김, viewer 가 바닥이라 등급 미달은 없다). 관리자 열람
    줄(admin.read)은 과제 단위 자리라 여기에도 '사람 개입 요약' 에도 들지 않는다 — 구성원이 아닌 관리자가 열면 그 과제의 열람 줄을 남긴다."""
    email = _require_user(ident)
    store = get_store()
    row = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    missing = AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    if row is None:
        raise missing
    if not _is_admin(ident):
        _member_or_missing(row["project_id"], email, "viewer", missing)
    _note_admin_read(_admin_reader(ident), row["project_id"])
    limit = max(1, min(int(limit), TARGET_AUDIT_LIMIT_MAX))
    offset = max(0, int(offset))
    clause, params = registry_module.target_audit_clause(store, target_key)
    where = f" FROM rr_audit WHERE {clause} AND at >= ?"
    params = [*params, int(since)]
    if action:
        where += " AND action = ?"
        params.append(action)
    if until is not None:
        where += " AND at <= ?"
        params.append(int(until))
    total = store.query_one("SELECT COUNT(*) AS n" + where, tuple(params))
    rows = store.query("SELECT id, actor, actor_verified, channel, scope, subject_id, project_id, action, before_json,"
                       " after_json, reason, at" + where + " ORDER BY at DESC, id DESC LIMIT ? OFFSET ?",
                       (*params, limit, offset))
    return {"target_key": target_key, "total": int(total["n"] or 0), "limit": limit, "offset": offset,
            "entries": [_audit_entry(row) for row in rows]}


def _audit_entry(row: Any) -> dict:
    """감사 조회(과제 · 대상)의 한 줄 — 앞 · 뒤를 풀어 싣고, 쓰기의 관리자 표시(after 의 via 칸 — `_audit`)는 `via` 로 올린다(없으면
    null). 앞 · 뒤에는 그 조작의 값만 남는다."""
    item = dict(row)
    item["before"] = _loads(item.pop("before_json"), {})
    after = _loads(item.pop("after_json"), {})
    item["via"] = after.pop(AUDIT_VIA_KEY, None) if isinstance(after, dict) else None
    item["after"] = after
    item["actor_verified"] = bool(item["actor_verified"])
    return item


class PurgeBody(BaseModel):
    code: str = Field(max_length=40)
    reason: str = Field(max_length=300)


# 폐기된 보고서 판의 쪽 — 빈 쪽 목록(JSON `[]`)의 gzip. 시각을 0 으로 박아 같은 바이트다(rr_reports.pages_gz 가 NOT NULL 이다).
_EMPTY_PAGES_GZ = gzip.compress(b"[]", mtime=0)
# 폐기가 비우는 원문 열(plan §5.2.6). NOT NULL 열은 DDL 이 41표로 동결돼 있어 NULL 대신 빈 문자열로 비운다.
PURGE_BLANK_SQL: tuple[tuple[str, str], ...] = (
    ("rr_snapshots", "UPDATE rr_snapshots SET ir_json = '' WHERE project_id = ?"),
    ("rr_snapshot_calls", "UPDATE rr_snapshot_calls SET response_gz = NULL"
                          " WHERE snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"),
    ("rr_states", "UPDATE rr_states SET state_json = '', summary_text = NULL"
                  " WHERE snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"),
    # 패널의 엔진 결과 원문(result_gz — 결정문 · 좌석 발언 · 근거가 든다, 다시 저장용)도 비운다(재설계 M3 review1 — 폐기 전에 적힌
    # 원문이 남았다). 해시(result_hash)는 남는다.
    ("rr_panels", "UPDATE rr_panels SET decision_text = NULL, risk_spec_json = NULL, brief_gz = NULL, result_gz = NULL"
                  " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_panel_calls", "UPDATE rr_panel_calls SET result_gz = NULL"
                       " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_seat_opinions", "UPDATE rr_seat_opinions SET opinion_json = '', excerpt_for_rag = NULL"
                         " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # 항목 위치(v7 location_json)는 CAD 몸체 경로(부품 이름이 든다)와 좌표다 — 주장 본문과 함께 비운다.
    ("rr_findings", "UPDATE rr_findings SET finding_json = '', location_json = NULL WHERE project_id = ?"),
    # 등록부 행의 병합 본문 — 대표 주장 · 근거 문장 · 인용(카드 인용 포함) · 쟁점 패널 덮어쓰기 앞 값이 든다(review1 M7). NOT NULL 이라
    # 빈 객체로 비운다 — 판정 열(심각도 · 판정 · 지지 수)과 행은 남는다.
    ("rr_registry", "UPDATE rr_registry SET merged_json = '{}', location_json = NULL"
                    " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # 인용 역색인의 인용 글 — finding_json 의 cites 와 같은 글이다(패널 finding 의 인용, 카드 대조 finding 의 card: 인용 — 카드 원문
    # 그대로, M2.md 5절 #18). 행·참조·원래 길이(quote_chars)는 남는다.
    ("rr_claim_refs", "UPDATE rr_claim_refs SET quote = NULL"
                      " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_character", "UPDATE rr_character SET statement = '' WHERE project_id = ?"),
    # 브리프가 부른 외부 VOC·문헌 **원문**이다(§5.6.2). 비우지 않으면 폐기·코퍼스 제외 뒤에도 DB 와
    # 반출 JSONL 에 남는다 — rr_panel_calls.result_gz 와 같은 성질의 열이다.
    ("rr_brief_calls", "UPDATE rr_brief_calls SET result_gz = NULL"
                       " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # v4(재설계 M2) — 단위의 원천 글(부품·재질 이름이 든 제목·목록 글·줄·요약·동결 발췌)과 검토 원장의 원문 열.
    # 셀·머리의 선점(lease_owner)도 같은 트랜잭션에서 비운다 — 폐기 뒤에 늦게 끝난 호출의 쓰기가 0행이 된다(m-10).
    # 카드 묶음(rr_card_packs)은 과제 자료가 아니라 사내 카드의 사본이라 지우지 않는다.
    ("rr_units", "UPDATE rr_units SET title = '', digest = '', scope_key = NULL, context_json = NULL,"
                 " flags_json = NULL, lines_gz = NULL, summary_gz = NULL, evidence_gz = NULL, evidence_json = NULL"
                 " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_unit_builds", "UPDATE rr_unit_builds SET error = NULL"
                       " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_expert_reports", "UPDATE rr_expert_reports SET report_gz = NULL, summary_md = NULL, sweep_json = NULL,"
                          " lease_owner = NULL"
                          " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_review_cells", "UPDATE rr_review_cells SET extras_json = NULL, route_json = NULL, mechs_json = NULL,"
                        " handoffs_json = NULL, error = NULL, decide_note = NULL, lease_owner = NULL"
                        " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_card_verdicts", "UPDATE rr_card_verdicts SET cq = NULL, why = NULL, need = NULL, path = NULL,"
                         " mech_free = NULL, check_text = NULL, conds_json = NULL, checks_json = NULL"
                         " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_review_calls", "UPDATE rr_review_calls SET result_gz = NULL, quality_json = NULL"
                        " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # 큐레이션 큐의 원문 칸 — 의심 문구가 걸린 finding 글(raw, 카드 대조 finding 이면 카드 인용 포함)·택소노미 밖 메커니즘 원문
    # (mechanism_free). 그 대상의 항목(payload.target_key)만, 있는 칸만 null 로 바꾼다(R3B-3). 항목·결정 기록은 남는다.
    ("rr_curation_queue", "UPDATE rr_curation_queue SET payload_json = json_replace(payload_json, '$.raw', NULL,"
                          " '$.mechanism_free', NULL)"
                          " WHERE json_extract(payload_json, '$.target_key') IN"
                          " (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # v5(재설계 M3) — 쟁점의 근거·결과·좌석·재제기(전문가 판정 글과 카드 인용이 든다), 요약의 LLM 서술과 대조 결과, 보고서 판의
    # 쪽(NOT NULL 이라 빈 쪽 목록의 gzip — 판 머리·수·해시는 남는다), 완결 확인의 사유, 대상의 완결 캐시, 근거 꾸러미 실호출의
    # 근거 줄·호출 계획(도구 인자에 재질명이 든다)·못 받은 사유다. 쟁점·확인의 행과 상태는 남는다.
    ("rr_issues", "UPDATE rr_issues SET basis_json = '', outcome_json = NULL, seats_json = NULL, reraised_json = NULL"
                  " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_summaries", "UPDATE rr_summaries SET output_json = NULL, checks_json = NULL"
                     " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_reports", f"UPDATE rr_reports SET pages_gz = X'{_EMPTY_PAGES_GZ.hex()}', pages_n = 0"
                   " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_close_acks", "UPDATE rr_close_acks SET ack_reason = '[purged]'"
                      " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_targets", "UPDATE rr_targets SET closure_json = NULL WHERE project_id = ?"),
    ("rr_unit_live", "UPDATE rr_unit_live SET lines_gz = NULL, plan_json = '[]', gaps_json = NULL"
                     " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # v7(F2 단면 자리 찾기) — 변환 등록부의 CAD 몸체 경로(부품 이름이 든다) · 검증 근거(경로 · 좌표) · 강제 사유. 변환 값과 행은 남는다.
    ("rr_board_transforms", "UPDATE rr_board_transforms SET board_body_path = '', verify_json = NULL, reason = NULL"
                            " WHERE project_id = ?"),
    # v8(판정표 원장 — HWAXPortal docs/request-1117) — 칸 이름 · 셀 값 · 층 이름 · 원천 파일 · 근거 묶음 본문 · 숫자 정의 · 금지 사유는 과제 고유
    # 낱말이 든다. 판 · 층 · 행의 머리(판 번호 · 차례 · 수 · 지문)와 코드는 남는다. 근거 묶음 본문은 NOT NULL 이라 빈 목록의 gzip 이다.
    ("rr_ledger_templates", "UPDATE rr_ledger_templates SET body_json = '{}'"
                            " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_layers", "UPDATE rr_ledger_layers SET name = '', source_file = NULL, rows_json = '{}', meta_json = NULL"
                         " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_versions", "UPDATE rr_ledger_versions SET layers_json = '[]', notice = '[purged]'"
                           " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_rows", "UPDATE rr_ledger_rows SET cells_json = '{}'"
                       " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_cells", "UPDATE rr_ledger_cells SET layer_name = '', source_file = NULL, col = '', value_json = NULL,"
                        " prev_json = NULL WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_evidence_bundles", f"UPDATE rr_evidence_bundles SET evidence_gz = X'{_EMPTY_PAGES_GZ.hex()}', template_json = '{{}}',"
                            " per_field_json = '{}'"
                            " WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    # 숫자 원장 · 금지값은 열쇠(이름 · 리비전 · 값)부터 과제 글이다 — 행을 지운다(반대 검토 L2 · 2차 5). 열쇠를 행 번호 글('[purged:<행>]')로 갈던
    # 때는 그 글을 이름으로 적은 행이 기본 키를 겹치게 해 회수가 통째로 멈췄다. 회수된 대상은 읽기 · 쓰기가 409 라 수를 남길 곳도 없다.
    ("rr_ledger_numbers", "DELETE FROM rr_ledger_numbers WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
    ("rr_ledger_forbidden", "DELETE FROM rr_ledger_forbidden WHERE target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)"),
)


def _purge_exports(project_id: str) -> int:
    """`$DATA_DIR/exports/` 에서 그 과제가 실린 사본을 지운다(plan §5.2.6 6층)."""
    out_dir = config.settings.data_dir / export_module.EXPORTS_DIRNAME
    removed = 0
    if not out_dir.is_dir():
        return 0
    for path in out_dir.glob("*.jsonl"):
        try:
            if project_id in path.read_text(encoding="utf-8", errors="ignore"):
                path.unlink()
                removed += 1
        except OSError:                          # 파일 정리 실패는 비치명적이다 — remaining 에 남지 않는다.
            continue
    return removed


@router.post("/projects/{project_id}/purge")
def purge_project(project_id: str, body: PurgeBody,
                  ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제 폐기(owner 또는 admin) — 행 삭제가 아니라 원문 열을 비우는 tombstone 이다(plan §5.2.6).

    해시·카운트·`rr_audit`·`rr_registry_status_log` 는 남는다. 다른 과제가 인용한 `reg:`·`narr:` 는
    dangling 이 아니라 '폐기된 과제 — 원문 없음' 으로 해석된다.
    """
    actor = _require_owner(project_id, ident)
    via = _admin_via(ident, project_id, "owner")
    store = get_store()
    project = store.query_one("SELECT code, status FROM rr_projects WHERE id = ?", (project_id,))
    if project is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    if project["status"] == "purged":
        raise AppError("already_purged", "이미 폐기된 과제입니다.", 409)
    if (body.code or "").strip() != project["code"]:
        raise AppError("code_mismatch", "과제 코드가 일치하지 않습니다.", 422)

    now = now_epoch()
    layers: dict[str, dict] = {}
    with store.tx():
        blanked: dict[str, int] = {}
        for table, sql in PURGE_BLANK_SQL:
            blanked[table] = int(store.execute(sql, (project_id,)) or 0)
        # 보류 열은 사람의 취소(runner.cancel_job)처럼 비운다(P-10 · X4-25) — 취소된 잡에 llm_outage·재개 시각이 남으면 자동 재개나
        # 진행판이 '보류 중' 으로 읽는다. 패널 · 쟁점 잡도 코드 보류(external_worker · credential · external_config)로 멈출 수 있어
        # 같다(반대 검토 10-31 — cancel_job 의 패널 갈래도 비운다).
        cancelled_n = store.execute(
            "UPDATE rr_jobs SET state = 'cancelled', state_by = ?, state_at = ?,"
            " hold_code = NULL, hold_until = NULL, hold_n = 0"
            " WHERE state IN ('queued','running','paused','cancelling')"
            " AND target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)",
            (actor, now, project_id))
        skipped_n = store.execute(
            "UPDATE rr_coverage SET status = 'skipped', reason = 'project_purged', status_source = 'code',"
            " updated_at = ? WHERE status IN ('pending','assigned','running','deferred','carried')"
            " AND target_key IN (SELECT target_key FROM rr_targets WHERE project_id = ?)",
            (now, project_id))
        layers["db"] = {"blanked": blanked, "jobs_cancelled": int(cancelled_n or 0),
                        "coverage_skipped": int(skipped_n or 0)}

        # 2층 학습 — 기여를 지우고 delta 선례·패턴을 재합산한다(코퍼스 분모에서 빠진다).
        contrib_n = store.execute(
            "DELETE FROM rr_delta_contrib WHERE target_key IN"
            " (SELECT target_key FROM rr_targets WHERE project_id = ?)", (project_id,))
        store.execute(
            "UPDATE rr_projects SET status = 'purged', purged_at = ?, corpus_excluded = 1,"
            " excluded_reason = 'user', updated_at = ? WHERE id = ?", (now, now, project_id))
        priors = int(learning.recompute_label_priors(store, now=now) or 0)
        mined = learning.mine_patterns(store, owner_sub=actor, now=now) or {}
        metrics_n = store.execute(
            "UPDATE rr_metrics SET value = NULL WHERE dimension = 'project' AND key = ?", (project_id,))
        layers["learning"] = {
            "delta_contrib_deleted": int(contrib_n or 0),
            "delta_priors_rows": priors,
            "patterns_rows": len(mined.get("created") or ()) + len(mined.get("updated") or ()),
            "metrics_invalidated": int(metrics_n or 0),
        }
        layers["files"] = {"exports_removed": _purge_exports(project_id)}

        # RA 층 — 나간 객체마다 거두기 op 를 쌓는다(사용자 결정 10-31 (가), RK-01 거두기). 보내는 쪽이 폐기된 과제의 보낼 op 는 버리고 거두기만
        # 다음 동기 주기에 보내고, 이 보고서의 RA 층(거둔 수 · 대기 · 못 거둔 수와 까닭 낱말)은 그 결과로 다시 적힌다.
        ra_client.queue_retracts(store, project_id, "purged", by=actor)
        remaining = [
            {"layer": "adh", "reason": "delete_api_absent",
             "detail": "AIDataHub 레코드는 같은 _external_id 로 빈 UPSERT 만 가능하고 임베딩 잔여 벡터는 재색인 전까지 남는다."},
            ra_client.purge_ra_layer(store, project_id),
            {"layer": "portal_conversations", "reason": "not_owned",
             "detail": "다른 사용자 소유 대화는 지울 수 없다."},
            {"layer": "drive", "reason": "retention_window",
             "detail": "Drive app-data tar 5세대는 보존 주기가 지나야 사라진다."},
        ]
        # 종합 보고서를 RA 초안으로 보낸 것(문이 켜진 박스에서 사람이 보냈을 때만 있다 — docs/ra-report-draft.md)은 만든 사람의 RA 개인 공간에
        # 있어 앱이 지우지 못한다. 있을 때만 남는 것으로 적는다(없으면 이 줄이 없다 — 종전 보고서 그대로).
        ra_drafts = store.query(
            "SELECT ra_report_id, ra_by FROM rr_reports WHERE ra_report_id IS NOT NULL AND target_key IN"
            " (SELECT target_key FROM rr_targets WHERE project_id = ?) ORDER BY ra_report_id", (project_id,))
        if ra_drafts:
            remaining.append({"layer": "ra_report_drafts", "reason": "personal_space", "count": len(ra_drafts),
                              "drafts": [{"report_id": r["ra_report_id"], "by": r["ra_by"]} for r in ra_drafts],
                              "detail": "종합 보고서의 RA 초안은 만든 사람의 RA 개인 공간에 있어 앱이 지우지 못한다 — 만든 사람이 RA 에서"
                                        " 지운다."})
        # 포털 상호작용 원장(HWAXPortal docs/interaction-data IX-24 · IX-30 ③ — 사용자 결정 12-01) — 창구가 켜진 박스(비밀이 있을 때)만 적는다. 이미 옮긴
        # 줄은 포털이 다음 수집 때 이 과제의 폐기 목록(창구의 purged — 폐기한 지 SETTLE_S 뒤)을 받아 지운다. 비밀이 없으면 이 줄이 없다(보고서 바이트 그대로).
        if config.interactions_secret():
            remaining.append({"layer": "portal_interactions", "reason": "next_collection",
                              "detail": "포털 상호작용 원장에 이미 옮긴 줄은 포털이 다음 수집 때 지운다(이 앱이 창구의 폐기 목록으로 전한다)."})
        report = {"project_id": project_id, "purged_at": now, "by": actor, "reason": body.reason,
                  "layers": layers, "remaining": remaining}
        store.execute("UPDATE rr_projects SET purge_report_json = ? WHERE id = ?",
                      (canonical_json(report), project_id))
        _audit(store, actor, scope="project", subject_id=project_id, project_id=project_id,
               action="project.purge", before={"status": project["status"]}, after={"status": "purged"},
               reason=body.reason, via=via)
    return {"job_id": project_id, "status": "purged", "purge_report": report}


class SourceBody(BaseModel):
    kind: str
    app_key: str | None = None
    ref: dict = Field(default_factory=dict)
    bridge_declared: bool = False


SOURCE_KINDS = ("mcad", "dyna", "dyna_result", "ecad")


@router.post("/projects/{project_id}/sources")
def add_source(project_id: str, body: SourceBody,
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """소스 카드 연결. probe 는 adapters/registry 가 아는 상태만 적는다(앱은 소스 앱에 쓰기를 하지 않는다). 그 과제의 편집자 이상이
    붙인다(MB-14) — 소스 행은 과제 주인의 것이고 같은 원천의 다른 과제(`duplicate_of`)는 부른 사람이 읽는 과제만이다."""
    actor = _require_user(ident)
    owner_sub = _project_writer(project_id, ident)
    _project_row(project_id, owner_sub)
    if body.kind not in SOURCE_KINDS:
        raise AppError("E100", f"kind 는 {list(SOURCE_KINDS)} 중 하나여야 합니다 — {body.kind!r}.", 422)
    if body.kind == "ecad":
        raise ecad_board_route_error(project_id)
    # 게이트웨이 실측으로 카드 상태를 정한다 — 고정 목록으로 적으면 캡처가 도는데도 '연결 안 됨' 이라고 적힌다.
    kind_root = body.kind.split("_")[0]
    adapter = next((a for a in adapters_registry.discover_adapters(token=ident.token)
                    if a["kind"] == kind_root), None)
    reachable = bool(adapter and adapter["tools_ok"])
    if adapter is None:
        detail = "adapter_unknown"
    elif reachable:
        detail = f"tools_ok app_key={adapter['app_key']}"
    else:
        missing = ",".join(adapter["tools_missing"]) or "-"
        detail = f"adapter={adapter['status']} missing={missing}"
        if adapter["gateway_error"]:
            detail += f" gateway_error={adapter['gateway_error']}"
    probe = {
        "reachable": reachable,
        "detail": detail,
        # mcad·dyna 는 REST 가 정본이고 게이트웨이 MCP 는 폴백이다(§2.5.1) — 실제 등급은 캡처가 정한다.
        "capture_mode": "rest_primary" if reachable else None,
        "status": "linked" if reachable else "unreachable",
    }
    ref_key = f"{body.kind}:{body.app_key or '-'}:{canonical_json(body.ref)}"
    now = now_epoch()
    get_store().execute(
        "INSERT INTO rr_sources(id, project_id, owner_sub, kind, app_key, ref_json, ref_key, bridge_declared,"
        " probe_json, probe_at, adapter_version, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(project_id, ref_key) DO UPDATE SET app_key=excluded.app_key,"
        " bridge_declared=excluded.bridge_declared, probe_json=excluded.probe_json, probe_at=excluded.probe_at",
        (new_uuid(), project_id, owner_sub, body.kind, body.app_key, canonical_json(body.ref), ref_key,
         1 if body.bridge_declared else 0, canonical_json(probe), now, adapter["status"] if adapter else None, now),
    )
    out = {"ok": True, "probe": probe}
    if body.kind == "mcad":
        # StepForge 에는 사용자 격리가 없다 — owner 칸도 per_user_sso 도 없어 게이트웨이를 지나는 호출자 전원이 같은 /data 를
        # 본다(2026-08-31 실측). 그래서 남의 프로젝트도 붙일 수 있고, 이 앱이 세울 경계는 이 경고와 classification 필수뿐이다(plan §2.13.3).
        out["warnings"] = ["stepforge_no_isolation"]
    duplicates = _source_duplicates(ref_key, project_id, actor)
    if duplicates:
        out["duplicate_of"] = duplicates
    return out


def _source_duplicates(ref_key: str, project_id: str, email: str) -> list[dict]:
    """같은 원천(`ref_key`)이 붙은 다른 과제 — 등록은 막지 않고 알린다(plan §8.2.3 `duplicate_of` — 같은 CAD 를 두 관점으로 심사하는
    것이 정당할 수 있다). 부른 사람이 구성원(소유 · 멤버)인 과제만 싣는다 — 남의 과제는 목록에도 수로도 드러내지 않는다(context-notes
    D45 '구성원은 하나'). `created_at` 은 그 과제에 그 원천이 붙은 시각이다. 폐기(purge)된 과제는 싣지 않는다 — 소스 · 멤버 행은 남지만
    원문을 비운 묘비라 같은 원천으로 심사한 과제가 아니다(BL-11)."""
    rows = get_store().query(
        "SELECT s.project_id, p.code, p.owner_sub, s.created_at FROM rr_sources s JOIN rr_projects p ON p.id = s.project_id"
        " WHERE s.ref_key = ? AND s.project_id <> ? AND p.status = 'active'"
        " AND (p.owner_sub = ? OR p.id IN (SELECT project_id FROM rr_project_members WHERE email = ?))"
        " ORDER BY s.created_at, s.project_id", (ref_key, project_id, email, email))
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- ECAD 보드(ODB 허브 job_id, 포털 docs/design-risk-review/ecad-1031 ER-01)
# 과제에 붙는 ECAD 보드는 소스 카드(kind='ecad') 한 장이고 ref 는 {odb_job_id} 다. 고르는 것은 사람이다 — 찾기는 find_job 후보를
# 보여 줄 뿐이고, 붙이기는 그 job_id 가 find_job 에 실제로 있는지 확인한 뒤에만 적는다(모델 이름만으로 정하지 않는다).
# 일반 소스 연결(POST /projects/{id}/sources)로는 붙이지 않는다 — 확인 없이 붙거나 카드가 둘이 되면 어느 보드를 읽을지 uuid 순서가 정한다.
ECAD_QUERY_MAX = 200


class EcadBoardBody(BaseModel):
    odb_job_id: str = Field(min_length=1, max_length=64)


def ecad_board_route_error(project_id: str) -> AppError:
    """ECAD 보드를 일반 소스 연결로 붙이려 할 때의 거절 — 고칠 곳은 찾기 · 붙이기 길이다."""
    return AppError("ecad_board_route",
                    "ECAD 보드는 일반 소스 연결로 붙이지 않습니다 — find_job 후보에서 사람이 고른 job_id 를 붙입니다.", 422,
                    detail={"fix": "GET /api/ecad/boards?q=<과제 · 모델 · 파일 이름 또는 job_id> 로 후보를 보이고, 고른 job_id 로"
                                   f" PUT /api/projects/{project_id}/ecad-board {{odb_job_id}} 를 부른다(MCP 는"
                                   " risk_find_ecad_boards → risk_set_ecad_board)."})


def _person_pat(email: str) -> str | None:
    """그 사람의 등록된 포털 PAT — 없거나 폐기됐거나 풀리지 않거나 곧 끝나면(캡처와 같은 여유 CREDENTIAL_MARGIN_S) None 이다. 박스 읽기
    PAT(HWAXRISK_PORTAL_PAT)로 내려가지 않는다 — ECAD 보드 찾기 · 붙이기 확인과 SP 과제 풀이 · 기구 CAD 과제 정보가 이 자격 하나다."""
    credential = get_store().get_credential(email) or {}
    if int(credential.get("pat_exp") or 0) <= now_epoch() + runner.CREDENTIAL_MARGIN_S:
        return None
    return identity.credential_pat(credential)


def _ecad_mcp_channel(owner_sub: str) -> tuple[Any, dict]:
    """ECAD 보드 찾기 · 붙이기 확인의 게이트웨이 MCP 채널과 도구 지도 — 그 사람의 등록된 포털 PAT 하나다(사용자 결정 10-31). 없거나
    폐기됐거나 풀리지 않거나 곧 끝나면(캡처와 같은 여유 CREDENTIAL_MARGIN_S) 게이트웨이에 아무것도 보내기 전에 409 ecad_pat_absent 다 —
    박스 읽기 PAT(HWAXRISK_PORTAL_PAT)로 내려가지 않는다. 캡처도 같은 자격이라 찾아진 보드는 캡처도 읽는다."""
    portal_pat = _person_pat(owner_sub)
    if portal_pat is None:
        raise ecad_adapter.pat_absent_error()
    channels = adapters_registry.clients_from_settings(
        config.settings, config.load_secrets(config.settings.data_dir), portal_pat=portal_pat)
    if channels.get("rest") is not None:
        channels["rest"].close()          # 찾기는 REST 를 쓰지 않는다 — 만든 소켓은 닫는다
    return channels.get("mcp"), dict(channels.get("tool_map") or {})


def ecad_board_candidates(query: str, *, owner_sub: str) -> dict:
    """find_job 후보(최대 10, truncated) — REST `GET /ecad/boards` 와 MCP `risk_find_ecad_boards` 의 본체."""
    query = str(query or "").strip()
    if not query or len(query) > ECAD_QUERY_MAX:
        raise AppError("E100", f"찾을 말(q)은 1~{ECAD_QUERY_MAX}자입니다 — 과제 · 모델 · 파일 이름이나 job_id 를 줍니다.", 422)
    channel, tool_map = _ecad_mcp_channel(owner_sub)
    try:
        return ecad_adapter.search_boards(channel, tool_map, query)
    finally:
        if channel is not None:
            channel.close()


def _ecad_rows(store: Any, project_id: str) -> list[dict]:
    return [dict(r) for r in store.query(
        "SELECT id, app_key, ref_json FROM rr_sources WHERE project_id = ? AND kind = 'ecad' ORDER BY id", (project_id,))]


def _ecad_job_of(row: dict | None) -> str | None:
    return (_loads(row["ref_json"], {}) or {}).get("odb_job_id") if row else None


@router.get("/ecad/boards")
def get_ecad_boards(q: str = Query(...), ident: identity.Identity = Depends(identity.current)) -> dict:
    """ECAD 보드 후보 — ODB 허브 find_job(과제 · 모델 · 파일 이름이나 job_id) 결과를 사람에게 보일 꼴로(최대 10, truncated).

    같은 모델의 다른 판이 함께 나올 수 있다 — 고르는 것은 사람이고 이 경로는 고르지 않는다."""
    return ecad_board_candidates(q, owner_sub=_require_user(ident))


@router.put("/projects/{project_id}/ecad-board")
def put_ecad_board(project_id: str, body: EcadBoardBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제의 ECAD 보드를 붙이거나 바꾼다 — 그 job_id 가 find_job 후보에 실제로 있을 때만 적는다(카드는 과제마다 한 장).

    같은 보드를 다시 보내면 카드의 보드 정보만 새로 적고 changed=false 다. 바뀌면 감사 한 줄(project.ecad_board)이 남는다.
    이미 동결된 스냅샷은 그대로이고 다음 캡처부터 새 보드를 읽는다."""
    owner_sub = _require_user(ident)
    _project_row(project_id, owner_sub)
    job_id = body.odb_job_id.strip()
    if not ecad_adapter.JOB_ID_RE.match(job_id):
        raise AppError("E100", f"odb_job_id 는 ODB 허브 job_id(16자리 16진)입니다 — {job_id[:40]!r}.", 422)
    found = ecad_board_candidates(job_id, owner_sub=owner_sub)
    board = next((c for c in found["candidates"] if str(c.get("job_id") or "").lower() == job_id.lower()), None)
    if board is None:
        raise AppError("ecad_board_not_found",
                       f"ODB 허브 find_job 이 job_id {job_id} 를 찾지 못했습니다 — GET /api/ecad/boards 후보에서 고릅니다.", 422,
                       detail={"candidates": found["candidates"], "hub_message": found.get("hub_message")})
    job_id = str(board["job_id"])
    app_key = str(found["app_key"])
    ref = {"odb_job_id": job_id}
    ref_key = f"ecad:{app_key}:{canonical_json(ref)}"
    probe = {"reachable": True, "detail": f"find_job_ok app_key={app_key}", "capture_mode": "mcp", "status": "linked",
             "board": board}
    now = now_epoch()
    store = get_store()
    with store.tx():
        rows = _ecad_rows(store, project_id)
        previous = _ecad_job_of(rows[0] if rows else None)
        for extra in rows[1:]:
            # 카드가 둘이면(옛 일반 연결로 붙은 것) 앞의 하나만 남긴다 — 캡처는 kind 마다 앞의 카드만 읽는다.
            store.execute("DELETE FROM rr_sources WHERE id = ?", (extra["id"],))
        if rows:
            store.execute(
                "UPDATE rr_sources SET app_key = ?, ref_json = ?, ref_key = ?, probe_json = ?, probe_at = ?,"
                " adapter_version = ? WHERE id = ?",
                (app_key, canonical_json(ref), ref_key, canonical_json(probe), now, ecad_adapter.ADAPTER_VERSION,
                 rows[0]["id"]))
        else:
            store.execute(
                "INSERT INTO rr_sources(id, project_id, owner_sub, kind, app_key, ref_json, ref_key, bridge_declared,"
                " probe_json, probe_at, adapter_version, created_at) VALUES (?,?,?,'ecad',?,?,?,0,?,?,?,?)",
                (new_uuid(), project_id, owner_sub, app_key, canonical_json(ref), ref_key, canonical_json(probe), now,
                 ecad_adapter.ADAPTER_VERSION, now))
        if previous != job_id:
            channel = AUDIT_CHANNELS.get(ident.source, "rest")
            _audit(store, owner_sub, scope="project", subject_id=project_id, project_id=project_id,
                   action="project.ecad_board", before={"odb_job_id": previous},
                   after={"odb_job_id": job_id, "name": board.get("name")},
                   channel=channel, actor_verified=channel != "mcp")
    source = next(s for s in _project_sources(project_id) if s["kind"] == "ecad")
    return {"ok": True, "project_id": project_id, "ecad_board": board, "source": source,
            "previous_odb_job_id": previous, "changed": previous != job_id}


@router.delete("/projects/{project_id}/ecad-board")
def delete_ecad_board(project_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제의 ECAD 보드를 뗀다 — 카드를 지울 뿐 이미 동결된 스냅샷은 그대로다(다음 캡처의 ecad 는 결측). 없으면 removed=0."""
    owner_sub = _require_user(ident)
    _project_row(project_id, owner_sub)
    store = get_store()
    with store.tx():
        rows = _ecad_rows(store, project_id)
        previous = _ecad_job_of(rows[0] if rows else None)
        for row in rows:
            store.execute("DELETE FROM rr_sources WHERE id = ?", (row["id"],))
        if rows:
            channel = AUDIT_CHANNELS.get(ident.source, "rest")
            _audit(store, owner_sub, scope="project", subject_id=project_id, project_id=project_id,
                   action="project.ecad_board", before={"odb_job_id": previous}, after={"odb_job_id": None},
                   channel=channel, actor_verified=channel != "mcp")
    return {"ok": True, "project_id": project_id, "removed": len(rows), "previous_odb_job_id": previous}


# ---------------------------------------------------------------- 과제 주제 — SP 과제 key · 차수(포털 docs/project-insight-graph contracts §9, M2b)
# 과제에 그 SP 허브 과제(key)와 차수를 단다 — 포털 과제 보기가 (과제, 차수) 칸에 이 과제를 싣는다(MCP risk_find_projects_by_subject). key 는
# 리스크 앱이 그 사람의 PAT 로 스스로 부른 풀이의 결과 행에서만 적고(app/sp_subject.py), 차수는 stage 에 코드로 적는다. 일반 PATCH 칸에는 넣지
# 않는다 — 넣으면 사람 글이 key 로 들어간다. 좌석(브리프 · 스냅샷 · 비교 · 패널 질문)에는 싣지 않는다(D-18 — 이 앱 안의 칸이다).
class SpSubjectBody(BaseModel):
    # null 이면 뗀다 — 빠뜨려서 떼지 않게 기본값 없이 받는다(ECAD 보드의 odb_job_id 와 같은 꼴).
    sp_task: str | None = Field(max_length=sp_subject.SP_TASK_MAX)
    round: str | None = Field(default=None, max_length=sp_subject.ROUND_MAX)


def _sp_mcp_channel(email: str) -> Any:
    """SP 과제 풀이 · 기구 CAD 과제 정보의 게이트웨이 MCP 채널 — 그 사람의 등록된 포털 PAT 하나다(`_person_pat` — ECAD 보드와 같은 자격). 없으면
    None 이고 게이트웨이에 아무것도 보내지 않는다. 도구 지도는 받지 않는다(호출 전용 별칭으로 부른다)."""
    portal_pat = _person_pat(email)
    if portal_pat is None:
        return None
    return ra_client.McpHttpClient(config.settings.gateway_mcp, headers={"Authorization": f"Bearer {portal_pat}"},
                                   timeout=adapters_base.source_timeout(config.settings))


def _sp_hint(email: str, project_id: str) -> tuple[dict | None, str | None]:
    """후보 힌트 — 과제에 붙은 기구 CAD 원천(첫 mcad 카드)의 StepForge get_project_meta.plm_task 를 부른 사람의 PAT 로 읽는다. 확인이 아니라 보일
    후보다 — 사람이 고르면 PUT 이 풀이로 다시 확인한다(PLAN §4.3). 못 읽으면 (None, 까닭) — 읽기를 막지 않는다."""
    source = next((s for s in _project_sources(project_id) if s["kind"] == "mcad"), None)
    if source is None:
        return None, "기구 CAD(StepForge) 원천이 붙지 않아 후보가 없다"
    stepforge_id = str((source["ref"] or {}).get("stepforge_project_id") or "").strip()
    if not stepforge_id:
        return None, "기구 CAD 원천에 stepforge_project_id 가 없어 후보가 없다"
    channel = _sp_mcp_channel(email)
    if channel is None:
        return None, ("부른 사람의 포털 PAT 가 없거나 곧 끝나 기구 CAD 과제 정보를 읽지 않았다 — 웹 설정 화면에서 포털 PAT 를 등록하면 후보가"
                      " 보인다")
    tool = sp_subject.gateway_alias(source["app_key"] or adapters_registry.default_app_key("mcad") or sp_subject.RESOLVER_APP,
                                    sp_subject.PROJECT_META_TOOL)
    try:
        reply = channel.call(tool, {"project_id": stepforge_id}, deadline=time.monotonic() + sp_subject.RESOLVE_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — 후보는 덤이다(읽기를 막지 않는다)
        return None, f"기구 CAD 과제 정보({tool})를 읽지 못했다({type(exc).__name__})"
    finally:
        channel.close()
    meta = reply.get("result") if reply.get("ok") else None
    if not isinstance(meta, dict):
        return None, f"기구 CAD 과제 정보({tool})를 읽지 못했다({reply.get('error') or '답이 객체가 아니다'})"
    plm = meta.get("plm_task") if isinstance(meta.get("plm_task"), dict) else {}
    why = meta.get("plm_task_why") if isinstance(meta.get("plm_task_why"), dict) else {}
    return {"sp_task": plm.get("key"), "label": plm.get("label"), "active": plm.get("active"), "why": why.get("cause"),
            "stepforge_project_id": stepforge_id, "tool": tool}, None


@router.get("/projects/{project_id}/sp-subject")
def get_sp_subject(project_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제 주제 — 지금 SP 과제 key · stage · 차수(stage 의 정규화 — 꼴이 아니면 null, 차수 모름)와 후보 힌트(`hint` — 붙은 기구 CAD 원천의
    get_project_meta.plm_task 를 부른 사람의 PAT 로 읽은 것, 확인이 아니라 보일 후보 — 없으면 null 과 까닭 `hint_note`, 읽기를 막지 않는다).
    구성원(보기 이상)이 읽는다 — 남은 없는 과제와 같은 404(과제 상세와 같은 문 — 구성원이 아닌 관리자는 열람 줄)."""
    email = _require_user(ident)
    if not _is_admin(ident):
        require_role(project_id, email, "viewer")
    elif get_store().query_one("SELECT id FROM rr_projects WHERE id = ?", (project_id,)) is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    _note_admin_read(_admin_reader(ident), project_id)
    row = get_store().query_one("SELECT sp_task, stage FROM rr_projects WHERE id = ?", (project_id,))
    hint, note = _sp_hint(email, project_id)
    return {"project_id": project_id, "sp_task": row["sp_task"], "stage": row["stage"],
            "round": sp_subject.norm_round(row["stage"]), "hint": hint, "hint_note": note}


@router.put("/projects/{project_id}/sp-subject")
def put_sp_subject(project_id: str, body: SpSubjectBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제에 SP 과제 key · 차수를 달거나 뗀다 — 과제 주인 · 편집자(관리자는 편집자)만. `sp_task` 는 부른 사람의 포털 PAT 로 풀이
    (heaxstep_forge_find_plm_task)를 스스로 불러 결과 행에 key 가 글자 그대로 같은 살아 있는 행이 꼭 하나일 때만 적는다(아니면 422
    sp_task_not_confirmed · PAT 가 없으면 409 sp_pat_absent), null 이면 풀이 없이 뗀다. `round` 는 정규화해 열한 코드면 stage 에 코드로 적고(아니면
    422 round_invalid), 비우면 stage 그대로다. 바뀌었을 때만 감사 한 줄(project.sp_subject — 앞 · 뒤와 풀이 지문 {tool, at, sha256})."""
    actor = _require_user(ident)
    owner_sub = _project_writer(project_id, ident)       # 주인 · 편집자 — 보기는 403, 남 · 없는 과제는 404
    _project_row(project_id, owner_sub)
    store = get_store()
    if store.query_one("SELECT status FROM rr_projects WHERE id = ?", (project_id,))["status"] == "purged":
        raise AppError("project_purged", "회수된 과제는 고칠 수 없습니다.", 409)
    key = None if body.sp_task is None else body.sp_task.strip()
    if key == "":
        raise AppError("E100", "sp_task 가 비었습니다 — 떼려면 null 을 줍니다.", 422)
    code = sp_subject.parse_round(body.round)
    resolved_by = None
    if key is not None:
        channel = _sp_mcp_channel(actor)
        if channel is None:
            raise sp_subject.pat_absent_error()
        try:
            resolved_by = sp_subject.confirm(channel, key)
        finally:
            channel.close()
    with store.tx():
        before = store.query_one("SELECT sp_task, stage FROM rr_projects WHERE id = ?", (project_id,))
        stage = code if code is not None else before["stage"]
        changed = (key, stage) != (before["sp_task"], before["stage"])
        if changed:
            store.execute("UPDATE rr_projects SET sp_task = ?, stage = ?, updated_at = ? WHERE id = ?",
                          (key, stage, now_epoch(), project_id))
            channel_name = AUDIT_CHANNELS.get(ident.source, "rest")
            _audit(store, actor, scope="project", subject_id=project_id, project_id=project_id, action="project.sp_subject",
                   before={"sp_task": before["sp_task"], "stage": before["stage"]},
                   after={"sp_task": key, "stage": stage, "resolved_by": resolved_by},
                   channel=channel_name, actor_verified=channel_name != "mcp", via=_admin_via(ident, project_id))
    return {"ok": True, "project_id": project_id, "sp_task": key, "stage": stage, "round": sp_subject.norm_round(stage),
            "changed": changed, "previous": {"sp_task": before["sp_task"], "stage": before["stage"]},
            "resolved_by": resolved_by}


# 주제로 과제 찾기(MCP risk_find_projects_by_subject) — 한 번에 주는 과제 수(기본 · 상한)와 과제마다 싣는 등록부 앞 행 수.
SUBJECT_LIMIT_DEFAULT, SUBJECT_LIMIT_MAX = 20, 50
SUBJECT_REGISTRY_TOP = 5
# 설계 자료 종류 → (rr_sources.kind, ref 의 열쇠) — 포털 contracts §9 · PLAN §4.4(기구 CAD project_id · 회로 보드 job_id · 해석 리포트 id).
SUBJECT_ARTIFACTS: dict[str, tuple[str, str]] = {"mcad": ("mcad", "stepforge_project_id"), "ecad": ("ecad", "odb_job_id"),
                                                 "cae": ("dyna_result", "report_ids")}
# 등록부 앞 행에 옮기는 칸 — 상태 낱말 · stale_json 은 원장 그대로(번역하지 않는다). 대표 주장(claim)은 merged 에서 꺼낸다.
SUBJECT_REGISTRY_COLS: tuple[str, ...] = (
    "cluster_key", "status", "severity", "judgement", "attention", "priority", "support", "contested", "direction", "mechanism",
    "change_kind", "subject_key", "issue_state", "stale_json")


def _artifact_projects(store: Any, kind: str, value: str) -> set[str]:
    """그 설계 자료 열쇠가 원천(rr_sources — 과제 주인의 행만, `_project_sources` 와 같은 거름)에 든 과제 — 열쇠는 대소문자를 가리지 않는다
    (16진 id · ULID 둘 다 대소문자가 뜻이 없다). 해석 리포트는 dyna_result 원천의 report_ids 목록 가운데 하나다."""
    source_kind, ref_key = SUBJECT_ARTIFACTS[kind]
    want = value.strip().lower()
    hits: set[str] = set()
    for row in get_store().query(
            "SELECT s.project_id AS project_id, s.ref_json AS ref_json FROM rr_sources s JOIN rr_projects p ON p.id = s.project_id"
            " WHERE s.kind = ? AND s.owner_sub = p.owner_sub", (source_kind,)):
        found = _loads(row["ref_json"], {}).get(ref_key)
        if any(v not in (None, "") and str(v).strip().lower() == want for v in (found if isinstance(found, list) else [found])):
            hits.add(row["project_id"])
    return hits


def _subject_registry_order(row: Mapping[str, Any]) -> tuple:
    """등록부를 읽는 차례 — 주의 등급 → 우선순위 → 지지 영역 수 → 지지 전문가 수 → 키(카드 대조 대상의 `registry_payload` 차례 — 패널 대상도
    두 흐름이 채우는 주의 등급 · 지지 수로 같은 차례에 선다)."""
    return (registry_module.ATTENTION_ORDER.get(str(row.get("attention") or ""), 9), -float(row.get("priority") or 0),
            -int(row.get("support_domains") or 0), -int(row.get("support_experts") or 0), str(row.get("cluster_key")))


def _subject_project(store: Any, caller: dict, row: Mapping[str, Any], roles: Mapping[str, str]) -> dict:
    """찾은 과제 하나 — 머리 · 지금 대상(대체되지 않은 과제 주인의 대상) · 등록부 앞 행. 등록부는 대상마다 MCP `risk_get_registry` 와 같은 문
    (`mcp_scope_owner` → `registry_payload`)을 지난 행만이다."""
    owner = row["owner_sub"]
    targets = [dict(t) for t in store.query(
        "SELECT target_key, kind, level, verdict_candidate, verdict_final, created_at FROM rr_targets"
        " WHERE project_id = ? AND owner_sub = ? AND superseded_by IS NULL ORDER BY created_at DESC, target_key", (row["id"], owner))]
    registry: list[dict] = []
    for target in targets:
        key = target["target_key"]
        registry += [{"target_key": key, **dict(r)}
                     for r in registry_payload(key, owner_sub=mcp_scope_owner("target", key, caller))["rows"]]
    registry.sort(key=_subject_registry_order)
    email = caller.get("email") if caller.get("kind") == "user" else None
    return {"project_id": row["id"], "code": row["code"], "name": row["name"], "stage": row["stage"],
            "round": sp_subject.norm_round(row["stage"]), "sp_task": row["sp_task"],
            "my_role": "owner" if email and owner == email else roles.get(row["id"]),
            "mcp_visibility": row["mcp_visibility"], "classification": row["classification"], "targets": targets,
            "registry_top": [{"target_key": r["target_key"], **{c: r.get(c) for c in SUBJECT_REGISTRY_COLS},
                              "claim": (r.get("merged") or {}).get("claim")} for r in registry[:SUBJECT_REGISTRY_TOP]],
            "registry_total": len(registry)}


def subject_projects_payload(caller: dict, *, sp_task: str | None = None, round: str | None = None,  # noqa: A002 — 계약의 인자 이름
                             artifact_kind: str | None = None, artifact_id: str | None = None,
                             limit: int = SUBJECT_LIMIT_DEFAULT, offset: int = 0) -> dict:
    """MCP `risk_find_projects_by_subject` 본체 — 부른 사람이 MCP 로 볼 수 있는 과제(`visible_projects` — 소유 ∪ 구성원 ∪ 조직 공개, service 는
    조직 공개만) 가운데 주제가 맞는 것(폐기된 과제는 빼고 · 새것부터). `sp_task` 는 글자 그대로, `round` 는 코드 · unknown(차수 모름만 —
    stage 의 정규화가 None), 설계 자료는 `artifact_kind` + `artifact_id`(원천 열쇠). SP 과제도 설계 자료도 주지 않으면 SP 과제가 달린 과제만이다
    (설계 자료로 찾을 때는 SP 과제가 없는 과제도 든다 — PLAN §4.7 '설계 자료 열쇠로 내 시야의 과제 찾기'). 한 번에 `limit`(1 ~ 50)이고 남으면
    truncated · next_offset 이다."""
    key = sp_task.strip() if isinstance(sp_task, str) and sp_task.strip() else None
    want = sp_subject.parse_round_filter(round)
    kind = str(artifact_kind or "").strip().lower() or None
    value = str(artifact_id or "").strip() or None
    if (kind is None) != (value is None):
        raise AppError("E100", "artifact_kind 와 artifact_id 는 함께 줍니다.", 422)
    if kind is not None and kind not in SUBJECT_ARTIFACTS:
        raise AppError("E100", f"artifact_kind 는 {list(SUBJECT_ARTIFACTS)} 가운데 하나입니다 — {kind[:40]!r}.", 422)
    take = max(1, min(SUBJECT_LIMIT_MAX, int(limit)))
    skip = max(0, int(offset or 0))
    store = get_store()
    visible = visible_projects(caller)
    rows: list[Any] = []
    if visible:
        where, params = [f"id IN ({','.join('?' for _ in visible)})", "status <> 'purged'"], list(visible)
        if key is not None:
            where.append("sp_task = ?")
            params.append(key)
        elif kind is None:
            where.append("sp_task IS NOT NULL")
        rows = store.query(
            "SELECT id, owner_sub, code, name, stage, sp_task, mcp_visibility, classification FROM rr_projects"
            f" WHERE {' AND '.join(where)} ORDER BY created_at DESC, id", tuple(params))
    if kind is not None:
        hits = _artifact_projects(store, kind, value)
        rows = [r for r in rows if r["id"] in hits]
    if want is not None:
        rows = [r for r in rows if (sp_subject.norm_round(r["stage"]) is None if want == sp_subject.ROUND_UNKNOWN
                                    else sp_subject.norm_round(r["stage"]) == want)]
    page = rows[skip:skip + take]
    email = caller.get("email") if caller.get("kind") == "user" else None
    roles = ({r["project_id"]: r["role"] for r in store.query(
        "SELECT project_id, role FROM rr_project_members WHERE email = ? AND role IN ('viewer', 'editor')", (email,))}
        if email else {})
    out = {"caller": caller.get("kind") or "service", "projects": [_subject_project(store, caller, r, roles) for r in page],
           "total": len(rows), "truncated": skip + len(page) < len(rows)}
    if out["truncated"]:
        out["next_offset"] = skip + len(page)
    return out


# ---------------------------------------------------------------- F2 단면 자리 찾기 — 보드 ↔ CAD 변환 등록부 · 위치 찾기 · 항목 위치
# (docs/f2-locate-for-section.md). 산 호출(ODB 허브 · StepForge)은 부른 사람의 등록된 포털 PAT 하나로만 한다 — 박스 읽기 PAT 로 내려가지 않는다(ECAD
# 보드 · SP 과제 풀이와 같은 자격 `_person_pat`, 없으면 409 locate_pat_absent 이고 게이트웨이에 아무것도 보내지 않는다). 등록 · 항목 위치 쓰기는 과제
# 주인 · 편집자(관리자는 편집자 — `_project_writer`), 읽기는 구성원(`_project_viewer` — 과제 상세와 같은 문). 자리를 정하지 못한 것은 오류가 아니라
# status unknown 과 까닭이다(locate 모듈).
TRANSFORM_SOURCES: tuple[str, ...] = ("manual", "proposed")
TRANSFORM_REASON_MAX = 500
LOCATE_REFDES_MAX, LOCATE_NET_MAX, LOCATE_KEY_MAX, LOCATE_CAD_ID_MAX = 64, 200, 300, 128


def locate_pat_absent_error() -> AppError:
    """부른 사람의 포털 PAT 가 없거나 곧 끝나 ODB 허브 · StepForge 를 부르지 않는다 — 409 `locate_pat_absent`(박스 읽기 PAT 로 내려가지 않는다)."""
    return AppError("locate_pat_absent",
                    "그 사람의 포털 PAT 가 없거나 곧 끝나 ODB 허브 · StepForge 를 부르지 않습니다 — 보드 좌표 · CAD 몸체는 그 사람의 PAT 로만 읽습니다"
                    "(박스 읽기 PAT 로 내려가지 않습니다). 웹 설정 화면에서 포털 PAT 를 등록하거나 Claude 에서 hwax_risk 도구를 다시 불러 자동 등록한"
                    " 뒤 다시 합니다.", 409, detail={"fix": "portal_pat"})


def _locate_channel(email: str) -> Any:
    """위치 찾기 · 변환 검증의 게이트웨이 MCP 채널 — 그 사람의 등록된 포털 PAT 하나다. 없으면 게이트웨이에 아무것도 보내기 전에 409."""
    portal_pat = _person_pat(email)
    if portal_pat is None:
        raise locate_pat_absent_error()
    return ra_client.McpHttpClient(config.settings.gateway_mcp, headers={"Authorization": f"Bearer {portal_pat}"},
                                   timeout=adapters_base.source_timeout(config.settings))


class _LazyChannel:
    """처음 부를 때만 채널을 연다 — 항목 위치 · MCAD 주제 · 보드 좌표는 게이트웨이를 부르지 않는다(PAT 가 없어도 답한다)."""

    def __init__(self, email: str) -> None:
        self.email = email
        self.channel: Any = None

    def __call__(self) -> Any:
        if self.channel is None:
            self.channel = _locate_channel(self.email)
        return self.channel

    def close(self) -> None:
        if self.channel is not None:
            self.channel.close()


def _project_viewer(project_id: str, ident: identity.Identity, need: str = "viewer") -> str:
    """구성원(`need` 이상 — 기본 보기)이 읽는다 — 남 · 없는 과제는 같은 404, 등급 미달은 403, 구성원이 아닌 관리자는 열람 줄(과제 주제 읽기와
    같은 문)."""
    email = _require_user(ident)
    if not _is_admin(ident):
        require_role(project_id, email, need)
    elif get_store().query_one("SELECT id FROM rr_projects WHERE id = ?", (project_id,)) is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    _note_admin_read(_admin_reader(ident), project_id)
    return email


def _project_reads(ident: identity.Identity) -> Callable[[str], bool]:
    """그 사람이 웹 읽기 문(구성원 — 보기 이상, 관리자는 구성원이 아니어도 — `_project_viewer`)으로 읽는 과제인가. 관리자가 구성원이 아닌 과제를
    이것으로 읽으면 그 과제의 열람 줄을 남긴다(`_note_admin_read`)."""
    email = _require_user(ident)
    admin = _admin_reader(ident)

    def reads(project_id: str) -> bool:
        if project_role(project_id, email) is not None:
            return True
        if admin is None or get_store().query_one("SELECT id FROM rr_projects WHERE id = ?", (project_id,)) is None:
            return False
        _note_admin_read(admin, project_id)
        return True

    return reads


def _item_readable(store: Any, item: Mapping[str, Any], project_id: str, reads: Callable[[str], bool]) -> None:
    """항목 대상이 읽는 다른 과제(비교의 앞 판 과제)도 부른 사람이 읽어야 한다 — 아니면 없는 항목과 같은 404 다(반대 검토 F2-9 a — 비교는 두
    과제를 다 읽는 사람이 연다: MCP mcp_scope_owner · 웹 _diff_reader. 앞 판 스냅샷의 몸체 자리를 못 읽는 과제에서 꺼내지 않는다)."""
    if not all(reads(p) for p in locate_module.item_projects(store, item["target_key"]) if p != project_id):
        raise locate_module.item_missing(finding_id=item.get("finding_id"), target_key=item.get("target_key"),
                                         cluster_key=item.get("cluster_key"))


def _locate_project(project_id: str) -> dict:
    row = get_store().query_one("SELECT id, owner_sub, status FROM rr_projects WHERE id = ?", (project_id,))
    if row is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    return dict(row)


def _board_defaults(project_id: str, odb_job_id: str | None, stepforge_project_id: str | None) -> dict:
    """보드 · CAD 과제 — 준 값이 먼저, 없으면 과제의 원천 카드(주인의 행 — ecad 의 odb_job_id · mcad 의 stepforge_project_id). 부를 백엔드 키는
    카드의 app_key(없으면 기본)다. 준 job_id 는 16자리 16진이어야 한다(아니면 422)."""
    job = str(odb_job_id or "").strip() or None
    if job is not None and not ecad_adapter.JOB_ID_RE.match(job):
        raise AppError("E100", f"odb_job_id 는 ODB 허브 job_id(16자리 16진)입니다 — {job[:40]!r}.", 422)
    cad = str(stepforge_project_id or "").strip() or None
    if cad is not None and len(cad) > LOCATE_CAD_ID_MAX:
        raise AppError("E100", f"stepforge_project_id 는 {LOCATE_CAD_ID_MAX}자 이하입니다.", 422)
    sources = _project_sources(project_id)
    ecad = next((s for s in sources if s["kind"] == "ecad"), None)
    mcad = next((s for s in sources if s["kind"] == "mcad"), None)
    return {"odb_job_id": job or (str((ecad or {}).get("ref", {}).get("odb_job_id") or "").strip() or None),
            "stepforge_project_id": cad or (str((mcad or {}).get("ref", {}).get("stepforge_project_id") or "").strip() or None),
            "odb_app": (ecad or {}).get("app_key") or locate_module.ODB_APP_KEY,
            "cad_app": (mcad or {}).get("app_key") or locate_module.CAD_APP_KEY}


def _finite(name: str, value: Any) -> float:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise AppError("E100", f"{name} 는 유한한 수(mm)입니다 — {value!r}.", 422)
    return float(value)


def _unit_mm(unit: Any) -> None:
    if str(unit or "mm").strip().lower() != board_transform_module.UNIT:
        raise AppError("unit_unsupported", f"길이 단위는 mm 만 받습니다 — {str(unit)[:20]!r}.", 422, detail={"unit": board_transform_module.UNIT})


def locate_input(*, finding_id: str | None = None, target_key: str | None = None, cluster_key: str | None = None,
                 refdes: str | None = None, net: str | None = None, x: Any = None, y: Any = None, side: str | None = None) -> dict:
    """입력 넷 가운데 꼭 하나 — 항목(finding_id 또는 target_key + cluster_key) · refdes · 넷 · 보드 좌표(x · y, side 는 선택). 아니면 422."""
    def text(value: Any, limit: int, name: str) -> str | None:
        value = str(value).strip() if value is not None else ""
        if len(value) > limit:
            raise AppError("E100", f"{name} 는 {limit}자 이하입니다.", 422)
        return value or None

    finding_id, target_key, cluster_key = (text(finding_id, LOCATE_KEY_MAX, "finding_id"), text(target_key, LOCATE_KEY_MAX, "target_key"),
                                           text(cluster_key, LOCATE_KEY_MAX, "cluster_key"))
    refdes, net = text(refdes, LOCATE_REFDES_MAX, "refdes"), text(net, LOCATE_NET_MAX, "net")
    side = text(side, 10, "side")
    given = [k for k, on in (("finding_id", finding_id), ("cluster", target_key or cluster_key), ("refdes", refdes), ("net", net),
                             ("x · y", x is not None or y is not None)) if on]
    if len(given) != 1:
        raise AppError("E100", "찾을 것을 꼭 하나 줍니다 — 항목(finding_id 또는 target_key + cluster_key) · refdes · net · 보드 좌표(x · y) 가운데"
                       f" 하나입니다(받은 것 {given or '없음'}).", 422)
    if side is not None and (given != ["x · y"] or side.lower() not in board_transform_module.SIDES):
        raise AppError("E100", f"side 는 보드 좌표와 함께만 top · bottom 가운데 하나입니다 — {side!r}.", 422)
    if finding_id:
        return {"kind": "item", "finding_id": finding_id}
    if target_key or cluster_key:
        if not (target_key and cluster_key):
            raise AppError("E100", "등록부 묶음은 target_key 와 cluster_key 를 함께 줍니다.", 422)
        return {"kind": "item", "target_key": target_key, "cluster_key": cluster_key}
    if refdes:
        return {"kind": "refdes", "refdes": refdes}
    if net:
        return {"kind": "net", "net": net}
    return {"kind": "xy", "x": _finite("x", x), "y": _finite("y", y), "side": side.lower() if side else None,
            "unit": board_transform_module.UNIT}


def locate_payload(project_id: str, email: str, *, reads: Callable[[str], bool], odb_job_id: str | None = None,
                   stepforge_project_id: str | None = None, **inputs: Any) -> dict:
    """`GET /projects/{id}/locate` 본체 — MCP `risk_locate_for_section` 과 같은 함수(과제 문은 부르는 쪽이 지났다). 산 호출은 `email` 의 PAT
    로만. `reads` 는 부른 사람이 그 입구의 읽기 문으로 읽는 과제인가 — 항목이 비교 대상이면 앞 판 과제도 읽어야 한다(웹은 구성원 · 관리자,
    MCP 는 MCP 시야)."""
    store = get_store()
    project = _locate_project(project_id)
    input_ = locate_input(**inputs)
    board = _board_defaults(project_id, odb_job_id, stepforge_project_id)
    lazy = _LazyChannel(email)
    try:
        if input_["kind"] == "item":
            item = locate_module.item_row(store, project, finding_id=input_.get("finding_id"), target_key=input_.get("target_key"),
                                          cluster_key=input_.get("cluster_key"))
            _item_readable(store, item, project_id, reads)
            out = locate_module.locate_item(store, project, item, input_=input_, odb_job_id=board["odb_job_id"],
                                            stepforge_project_id=board["stepforge_project_id"], channel_factory=lazy)
        else:
            out = locate_module.locate_on_board(store, project, input_=input_, odb_job_id=board["odb_job_id"],
                                                stepforge_project_id=board["stepforge_project_id"], channel_factory=lazy,
                                                odb_app=board["odb_app"])
    finally:
        lazy.close()
    # 원천의 출처 표지(RK-06 — HWAXPortal docs/request-1117) — 자리를 낸 MCAD 사본이 어디까지 처리된 것인지 함께 본다(웹 · MCP 같은 답).
    return {**out, "provenance": provenance_module.project_provenance(store, project_id)}


@router.get("/projects/{project_id}/locate")
def get_locate(project_id: str, finding_id: str | None = None, target_key: str | None = None, cluster_key: str | None = None,
               refdes: str | None = None, net: str | None = None, x: float | None = None, y: float | None = None,
               side: str | None = None, odb_job_id: str | None = None, stepforge_project_id: str | None = None,
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """단면 자리 찾기 — 리스크 항목 · refdes · 넷 · 보드 좌표(mm) 가운데 하나를 MCAD 점(mm) · 그 자리의 CAD 몸체 · 단면 둘({axis, offset, unit: mm}
    — F1 section_pair_view 에는 평면마다 f1.calls 의 인자 그대로) · 창 · 변환 근거로 답한다. 못 정하면 status unknown 과 까닭이다. 보드 · CAD 과제는 비우면 과제의 원천에서.
    구성원(보기 이상)이 부르고 ODB 허브는 부른 사람의 PAT 로만 부른다."""
    email = _project_viewer(project_id, ident)
    return locate_payload(project_id, email, reads=_project_reads(ident), finding_id=finding_id, target_key=target_key,
                          cluster_key=cluster_key, refdes=refdes, net=net, x=x, y=y, side=side, odb_job_id=odb_job_id,
                          stepforge_project_id=stepforge_project_id)


@router.get("/projects/{project_id}/board-transforms")
def get_board_transforms(project_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제의 보드 ↔ CAD 변환 등록 전부(식 · 값 · 상태 · 오차 · 검증과 근거) — 구성원이 읽는다. 산 호출이 없다."""
    _project_viewer(project_id, ident)
    project = _locate_project(project_id)
    rows = locate_module.transform_rows(get_store(), project_id, project["owner_sub"])
    return {"project_id": project_id, "max_error_mm": board_transform_module.MAX_ERROR_MM, "unit": board_transform_module.UNIT,
            "transforms": [locate_module.transform_view(r, full=True) for r in rows]}


def board_transform_proposal(project_id: str, email: str, *, odb_job_id: str | None = None, stepforge_project_id: str | None = None,
                             board_body: str | None = None) -> dict:
    """`GET …/board-transforms/proposal` 본체 — MCP `risk_propose_board_transform` 과 같은 함수. 쓰지 않는다. 몸체 경로가 없으면 ODB 외곽 크기에
    맞는 몸체 후보(최근 스냅샷)를, 있으면 뒤집기 넷마다 가장 잘 맞는 변환과 그 검증을 준다(부른 사람의 PAT 로 ODB 허브 · StepForge 를 읽는다)."""
    store = get_store()
    project = _locate_project(project_id)
    board = _board_defaults(project_id, odb_job_id, stepforge_project_id)
    for key, code in (("odb_job_id", "board_missing"), ("stepforge_project_id", "cad_project_missing")):
        if not board[key]:
            raise AppError(code, locate_module.UNKNOWN[code] + ".", 422, detail={"fix": locate_module.FIXES[code]})
    path = str(board_body or "").strip() or None
    if path is not None and len(path) > locate_module.PATH_MAX:
        raise AppError("E100", f"board_body 는 {locate_module.PATH_MAX}자 이하입니다.", 422)
    current = locate_module.transform_row(store, project_id, project["owner_sub"], board["odb_job_id"], board["stepforge_project_id"])
    head = {"project_id": project_id, "odb_job_id": board["odb_job_id"], "stepforge_project_id": board["stepforge_project_id"],
            "max_error_mm": board_transform_module.MAX_ERROR_MM, "unit": board_transform_module.UNIT,
            "current": locate_module.transform_view(current) if current is not None else None}
    channel = _locate_channel(email)
    try:
        if path is None:
            calls: list[dict] = []
            odb = locate_module.read_odb_board(channel, board["odb_app"], board["odb_job_id"], calls)
            found, note = locate_module.body_candidates(store, project, board["stepforge_project_id"], odb["size"], odb["thickness_mm"])
            return {**head, "board_body_candidates": found, "board_body_note": note, "candidates": [],
                    "odb": {k: odb[k] for k in ("size", "thickness_mm", "outline_bbox", "notes")}, "calls": calls,
                    "next": "고른 몸체 경로를 board_body 로 주어 다시 부르면 변환 후보와 검증을 준다."}
        evidence = locate_module.board_evidence(channel, odb_app=board["odb_app"], cad_app=board["cad_app"], job_id=board["odb_job_id"],
                                                stepforge_project_id=board["stepforge_project_id"], body_path=path)
    finally:
        channel.close()
    odb_in, cad_in = locate_module.verify_inputs(evidence)
    return {**head, "board_body_path": evidence["cad"]["path"], "candidates": board_transform_module.propose(odb_in, cad_in),
            "evidence": {"odb": evidence["odb"], "cad": evidence["cad"]}, "calls": evidence["calls"],
            "next": "고른 후보의 값을 PUT /api/projects/{id}/board-transforms(MCP risk_set_board_transform, source=proposed)로 적는다 — 적을 때"
                    " 다시 검증한다."}


@router.get("/projects/{project_id}/board-transforms/proposal")
def get_board_transform_proposal(project_id: str, odb_job_id: str | None = None, stepforge_project_id: str | None = None,
                                 board_body: str | None = None, ident: identity.Identity = Depends(identity.current)) -> dict:
    """변환 제안(쓰지 않는다) — 편집자 이상이 부르고(보기 403 · 남 404, 관리자는 열람 줄) ODB 허브 · StepForge 는 부른 사람의 PAT 로만 읽는다.
    제안은 적기(편집자 이상)의 앞 단계이고 산 호출 둘(StepForge 구멍 찾기는 수십 초)과 원점 찾기를 돌린다 — 보기는 적지 못하므로 부르지 않는다
    (반대 검토 F2-9)."""
    email = _project_viewer(project_id, ident, need="editor")
    return board_transform_proposal(project_id, email, odb_job_id=odb_job_id, stepforge_project_id=stepforge_project_id,
                                    board_body=board_body)


class BoardTransformBody(BaseModel):
    # 모르는 칸은 거절한다 — `units: inch` 같은 철자 다른 칸을 버리면 unit 기본값(mm)으로 말없이 읽힌다(F2 · 단위).
    model_config = {"extra": "forbid"}
    odb_job_id: str | None = Field(default=None, max_length=64)
    stepforge_project_id: str | None = Field(default=None, max_length=LOCATE_CAD_ID_MAX)
    board_body: str = Field(min_length=1, max_length=locate_module.PATH_MAX)          # CAD 보드 몸체 경로(StepForge 트리 경로)
    mirror_x: bool
    mirror_y: bool
    offset_x: float
    offset_y: float
    top_face: str
    unit: str = "mm"
    source: str = "manual"
    force: bool = False
    reason: str | None = Field(default=None, max_length=TRANSFORM_REASON_MAX)


def _transform_audit(row: Mapping[str, Any] | None) -> dict | None:
    """감사 행의 앞 · 뒤 — 변환 값 · 몸체 · 상태 · 오차(근거 전부는 등록 행에 있다)."""
    if row is None:
        return None
    return {"odb_job_id": row["odb_job_id"], "stepforge_project_id": row["stepforge_project_id"], "board_body_path": row["board_body_path"],
            "mirror_x": bool(row["mirror_x"]), "mirror_y": bool(row["mirror_y"]), "offset_x": row["offset_x"], "offset_y": row["offset_y"],
            "top_face": row["top_face"], "source": row["source"], "status": row["status"], "error_mm": row["error_mm"]}


@router.put("/projects/{project_id}/board-transforms")
def put_board_transform(project_id: str, body: BoardTransformBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """보드 ↔ CAD 변환을 적는다(같은 쌍이면 바꾼다) — 과제 주인 · 편집자(관리자는 편집자)만. 먼저 이 박스에서 부른 사람의 PAT 로 ODB 허브 · StepForge 를
    읽어 검증한다(손대칭 · 평면 · 외곽 크기 · 외곽 자리 · 구멍 짝 · 뒤집기 모호함 · 단위, 상한 MAX_ERROR_MM). 지나지 못하면 422 transform_unverified
    (detail 에 검증 전부)이고 force + 사유(reason)로만 적는다(status forced). CAD 보드 몸체를 못 읽으면 강제로도 적지 않는다(z 면을 모른다).
    바뀌면 감사 project.board_transform 한 줄(앞 · 뒤 · 강제 사유)."""
    actor = _require_user(ident)
    owner_sub = _project_writer(project_id, ident)       # 주인 · 편집자 — 보기는 403, 남 · 없는 과제는 404
    _project_row(project_id, owner_sub)
    store = get_store()
    if store.query_one("SELECT status FROM rr_projects WHERE id = ?", (project_id,))["status"] == "purged":
        raise AppError("project_purged", "회수된 과제는 고칠 수 없습니다.", 409)
    if body.top_face not in board_transform_module.FACES:
        raise AppError("E100", f"top_face 는 {list(board_transform_module.FACES)} 가운데 하나입니다 — {body.top_face[:20]!r}.", 422)
    if body.source not in TRANSFORM_SOURCES:
        raise AppError("E100", f"source 는 {list(TRANSFORM_SOURCES)} 가운데 하나입니다 — {body.source[:20]!r}.", 422)
    _unit_mm(body.unit)
    offset_x, offset_y = _finite("offset_x", body.offset_x), _finite("offset_y", body.offset_y)
    reason = (body.reason or "").strip() or None
    if body.force and reason is None:
        raise AppError("reason_required", "강제로 적을 때는 사유(reason)가 필요합니다 — 감사 행에 남습니다.", 422)
    path = body.board_body.strip()
    if not path:
        raise AppError("E100", "board_body 가 비었습니다.", 422)
    board = _board_defaults(project_id, body.odb_job_id, body.stepforge_project_id)
    for key, code in (("odb_job_id", "board_missing"), ("stepforge_project_id", "cad_project_missing")):
        if not board[key]:
            raise AppError(code, locate_module.UNKNOWN[code] + ".", 422, detail={"fix": locate_module.FIXES[code]})
    channel = _locate_channel(actor)
    try:
        evidence = locate_module.board_evidence(channel, odb_app=board["odb_app"], cad_app=board["cad_app"], job_id=board["odb_job_id"],
                                                stepforge_project_id=board["stepforge_project_id"], body_path=path)
    finally:
        channel.close()
    cad = evidence["cad"]
    if cad["bbox"] is None:
        raise AppError("transform_cad_board_unread",
                       "CAD 보드 몸체를 읽지 못해 적지 않았습니다(강제로도 적지 않습니다 — 부품 면의 z 를 모릅니다) — " + "; ".join(cad["notes"]),
                       422, detail={"evidence": {"cad": cad}, "calls": evidence["calls"]})
    transform = board_transform_module.Transform(body.mirror_x, body.mirror_y, offset_x, offset_y, body.top_face)
    odb_in, cad_in = locate_module.verify_inputs(evidence)
    check = board_transform_module.verify(transform, odb_in, cad_in)
    if not check["ok"] and not body.force:
        raise AppError("transform_unverified",
                       "검증을 지나지 못해 적지 않았습니다 — " + " / ".join(check["reason_text"]) +
                       f" (오차 {check['error_mm']} mm · 상한 {check['max_error_mm']} mm). 값을 고치거나, 확인한 뒤 force 와 사유로 적습니다.", 422,
                       detail={"verification": check, "evidence": {"odb": evidence["odb"], "cad": cad}, "calls": evidence["calls"],
                               "fix": "GET /api/projects/{id}/board-transforms/proposal(MCP risk_propose_board_transform)의 후보를 본다."})
    status = "verified" if check["ok"] else "forced"
    now = now_epoch()
    stored = {"verification": check, "evidence": {"odb": evidence["odb"], "cad": cad}, "calls": evidence["calls"],
              "verified_at": now, "verified_by": actor}
    key = (project_id, board["odb_job_id"], board["stepforge_project_id"])
    values = (cad["path"], int(body.mirror_x), int(body.mirror_y), round(offset_x, board_transform_module.DIGITS),
              round(offset_y, board_transform_module.DIGITS), body.top_face, cad["bbox"][2], cad["bbox"][5], body.source, status,
              check["error_mm"], canonical_json(stored), reason if status == "forced" else None)
    with store.tx():
        before = locate_module.transform_row(store, project_id, owner_sub, board["odb_job_id"], board["stepforge_project_id"])
        store.execute(
            "INSERT INTO rr_board_transforms(project_id, odb_job_id, stepforge_project_id, owner_sub, board_body_path, mirror_x, mirror_y,"
            " offset_x, offset_y, top_face, board_z_min, board_z_max, source, status, error_mm, verify_json, reason, created_by, created_at,"
            " updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(project_id, odb_job_id, stepforge_project_id) DO UPDATE SET board_body_path = excluded.board_body_path,"
            " mirror_x = excluded.mirror_x, mirror_y = excluded.mirror_y, offset_x = excluded.offset_x, offset_y = excluded.offset_y,"
            " top_face = excluded.top_face, board_z_min = excluded.board_z_min, board_z_max = excluded.board_z_max, source = excluded.source,"
            " status = excluded.status, error_mm = excluded.error_mm, verify_json = excluded.verify_json, reason = excluded.reason,"
            " updated_by = excluded.updated_by, updated_at = excluded.updated_at WHERE rr_board_transforms.owner_sub = excluded.owner_sub",
            (*key, owner_sub, *values, actor, now, actor, now))
        row = locate_module.transform_row(store, project_id, owner_sub, board["odb_job_id"], board["stepforge_project_id"])
        if row is None:
            raise AppError("E409", "그 열쇠의 변환 행이 다른 주인의 것이라 적지 않았습니다(들여오기가 남긴 행).", 409)
        changed = _transform_audit(before) != _transform_audit(row)
        if changed:
            channel_name = AUDIT_CHANNELS.get(ident.source, "rest")
            _audit(store, actor, scope="project", subject_id=project_id, project_id=project_id, action="project.board_transform",
                   before=_transform_audit(before), after={**(_transform_audit(row) or {}), "reasons": check["reasons"]},
                   reason=reason if status == "forced" else None, channel=channel_name, actor_verified=channel_name != "mcp",
                   via=_admin_via(ident, project_id))
    return {"ok": True, "project_id": project_id, "registration": locate_module.transform_view(row, full=True), "changed": changed,
            "previous": locate_module.transform_view(before) if before is not None else None}


@router.delete("/projects/{project_id}/board-transforms")
def delete_board_transform(project_id: str, odb_job_id: str | None = None, stepforge_project_id: str | None = None,
                           ident: identity.Identity = Depends(identity.current)) -> dict:
    """변환 등록을 뗀다 — 과제 주인 · 편집자. 보드 · CAD 과제는 비우면 과제의 원천에서. 없으면 removed=0, 있으면 감사 한 줄."""
    actor = _require_user(ident)
    owner_sub = _project_writer(project_id, ident)
    _project_row(project_id, owner_sub)
    board = _board_defaults(project_id, odb_job_id, stepforge_project_id)
    for key, code in (("odb_job_id", "board_missing"), ("stepforge_project_id", "cad_project_missing")):
        if not board[key]:
            raise AppError(code, locate_module.UNKNOWN[code] + ".", 422, detail={"fix": locate_module.FIXES[code]})
    store = get_store()
    with store.tx():
        before = locate_module.transform_row(store, project_id, owner_sub, board["odb_job_id"], board["stepforge_project_id"])
        if before is not None:
            store.execute("DELETE FROM rr_board_transforms WHERE project_id = ? AND odb_job_id = ? AND stepforge_project_id = ?"
                          " AND owner_sub = ?", (project_id, board["odb_job_id"], board["stepforge_project_id"], owner_sub))
            channel_name = AUDIT_CHANNELS.get(ident.source, "rest")
            _audit(store, actor, scope="project", subject_id=project_id, project_id=project_id, action="project.board_transform",
                   before=_transform_audit(before), after=None, channel=channel_name, actor_verified=channel_name != "mcp",
                   via=_admin_via(ident, project_id))
    return {"ok": True, "project_id": project_id, "removed": int(before is not None),
            "previous": locate_module.transform_view(before) if before is not None else None}


class ItemPoint(BaseModel):
    model_config = {"extra": "forbid"}         # 위와 같다 — 철자 다른 단위 칸이 mm 로 읽히지 않게
    x: float
    y: float
    z: float
    unit: str = "mm"


class ItemLocationBody(BaseModel):
    model_config = {"extra": "forbid"}
    finding_id: str | None = Field(default=None, max_length=LOCATE_KEY_MAX)
    target_key: str | None = Field(default=None, max_length=LOCATE_KEY_MAX)
    cluster_key: str | None = Field(default=None, max_length=LOCATE_KEY_MAX)
    # 둘 다 null 이면 위치를 뗀다 — 빠뜨려서 떼지 않게 기본값 없이 받는다.
    part: str | None = Field(max_length=locate_module.PATH_MAX)
    point: ItemPoint | None


@router.put("/projects/{project_id}/item-location")
def put_item_location(project_id: str, body: ItemLocationBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """리스크 항목(finding · 등록부 묶음)의 위치 — CAD 몸체 경로 · MCAD 점(mm) 가운데 하나 이상, 둘 다 null 이면 뗀다. 과제 주인 · 편집자만.
    위치 찾기가 이 칸을 먼저 쓴다(주제 노드를 거치지 않고 바로 평면). 바뀌면 감사 finding.location · registry.location 한 줄."""
    actor = _require_user(ident)
    owner_sub = _project_writer(project_id, ident)
    project = _project_row(project_id, owner_sub)
    store = get_store()
    if store.query_one("SELECT status FROM rr_projects WHERE id = ?", (project_id,))["status"] == "purged":
        raise AppError("project_purged", "회수된 과제는 고칠 수 없습니다.", 409)
    picked = locate_input(finding_id=body.finding_id, target_key=body.target_key, cluster_key=body.cluster_key)
    part = (body.part or "").strip() or None
    point = None
    if body.point is not None:
        _unit_mm(body.point.unit)
        point = {"x": _finite("point.x", body.point.x), "y": _finite("point.y", body.point.y), "z": _finite("point.z", body.point.z),
                 "unit": board_transform_module.UNIT}
    item = locate_module.item_row(store, {"id": project_id, "owner_sub": project["owner_sub"]}, finding_id=picked.get("finding_id"),
                                  target_key=picked.get("target_key"), cluster_key=picked.get("cluster_key"))
    _item_readable(store, item, project_id, _project_reads(ident))
    if part is not None and locate_module.find_item_part(store, item["target_key"], part) is None:
        # 그 항목의 스냅샷에 없는 몸체 경로는 적지 않는다 — 위치 찾기가 그것을 몸체 · F1 part 로 되실었다(반대 검토 F2-9).
        raise AppError("item_part_unknown", f"그 몸체 경로가 항목의 스냅샷에 없습니다 — {part[:200]!r}. 스냅샷의 MCAD 부품 경로(local_key)를"
                       " 적습니다.", 422, detail={"snapshots": locate_module.item_snapshots(store, item["target_key"]),
                                                  "fix": "MCP risk_get_snapshot(또는 GET /api/snapshots/{id})의 부품 경로를 본다."})
    now = now_epoch()
    location = None if part is None and point is None else {"part": part, "point": point, "set_by": actor, "set_at": now}
    before = item["location"]
    # 꼴이 틀린 채 저장된 위치(들여온 행 — locate.clean_location)는 무엇을 적든 바뀐 것이다 — 떼거나 다시 적어 고친다.
    invalid_before = item.get("location_problem")
    changed = invalid_before is not None or ({k: (before or {}).get(k) for k in ("part", "point")} if before else None) != (
        {"part": part, "point": point} if location else None)
    finding = item["kind"] == "finding"
    action = "finding.location" if finding else "registry.location"
    with store.tx():
        if changed:
            if finding:
                store.execute("UPDATE rr_findings SET location_json = ?, updated_at = ? WHERE finding_id = ?",
                              (canonical_json(location) if location else None, now, item["finding_id"]))
            else:
                store.execute("UPDATE rr_registry SET location_json = ?, updated_at = ? WHERE target_key = ? AND cluster_key = ?",
                              (canonical_json(location) if location else None, now, item["target_key"], item["cluster_key"]))
            scope = "finding" if finding else "registry"
            subject = item["finding_id"] if finding else f"{item['target_key']}#{item['cluster_key']}"
            channel_name = AUDIT_CHANNELS.get(ident.source, "rest")
            _audit(store, actor, scope=scope, subject_id=subject, project_id=project_id, action=action,
                   before=({k: (before or {}).get(k) for k in ("part", "point")} if before
                           else ({"invalid": invalid_before} if invalid_before is not None else None)),
                   after={"part": part, "point": point} if location else None, channel=channel_name,
                   actor_verified=channel_name != "mcp", via=_admin_via(ident, project_id))
    return {"ok": True, "project_id": project_id, "item": {k: item[k] for k in ("kind", "target_key") if k in item}
            | ({"finding_id": item["finding_id"]} if item["kind"] == "finding" else {"cluster_key": item["cluster_key"]}),
            "location": location if changed else before, "changed": changed, "previous": before}


class SnapshotBody(BaseModel):
    label: str | None = None
    kinds: list[str] = Field(default_factory=list)
    report_ids: list[int] | None = None
    detect_result_file_id: str | None = None
    # 상한 초과 모델을 그래도 동결하겠다는 명시 요청(그때 예산은 600 s 다, plan §2.11.3).
    allow_large: bool = False


# 스냅샷 캡처의 시간 예산(초) — 잡 행(budget_s)에 적는 기대치이지 상한이 아니다. 캡처는 이 값에서 끊기지 않는다
# (risk_snapshot_budget_s 180 도 같다). 집행하면 지금 완주하는 큰 캡처가 잘린다 — 실제로 걸리는 것은 소스 호출
# 1건의 침묵 한도(HWAXRISK_SOURCE_CALL_TIMEOUT_S)와 프록시의 요청 한도(nginx /apps/ 600 s)다. 그래서 초과 안내
# 문구에 '예산 600 s' 를 적지 않는다 — 600초에 끊긴다고 읽혔다.
LARGE_BUDGET_S = 600


def _ecad_only_unread(captured: Mapping[str, Any]) -> dict | None:
    """이번 캡처가 읽은 카드가 ECAD 하나뿐이고 그 보드를 못 읽었으면 `{code, message}`(어댑터 경고), 아니면 None."""
    if list(captured.get("read_kinds") or ()) != ["ecad"]:
        return None
    result = next((r for r in captured.get("results") or () if (r.get("source") or {}).get("kind") == "ecad"), None)
    if result is None or not (result.get("missing") or {}).get("ecad_absent"):
        return None
    warning = next(iter(result.get("warnings") or ()), None) or {}
    return {"code": warning.get("code"), "message": warning.get("message")}


def _check_model_size(captured: dict, allow_large: bool) -> None:
    """리프·계면 수가 `risk_max_leaf`·`risk_max_interfaces` 를 넘으면 409 `model_too_large`(plan §2.11.3).

    리프는 MCAD 리프(`stats.leaf_instances` — mcad 소스만 싣는다)와 ECAD 부품 노드(kind component)의 합이다 — 층 · board 노드는 세지
    않는다(사용자 결정 10-31). 넘으면 글과 detail(`leaf_mcad` · `leaf_ecad`)이 몇이 어디서 왔는지 나눠 말한다."""
    mcad_leaves = 0
    ecad_leaves = 0
    interfaces = 0
    for result in captured.get("results") or ():
        source = result.get("source") or {}
        stats = source.get("stats") or {}
        mcad_leaves += int(stats.get("leaf_instances") or 0)
        interfaces += int(stats.get("interfaces") or 0)
        if source.get("kind") == "ecad":
            ecad_leaves += sum(1 for node in result.get("nodes") or () if node.get("kind") == "component")
    leaves = mcad_leaves + ecad_leaves
    max_leaf = int(config.settings.risk_max_leaf)
    max_iface = int(config.settings.risk_max_interfaces)
    if leaves <= max_leaf and interfaces <= max_iface:
        return
    if allow_large:
        return
    raise AppError(
        "model_too_large",
        f"모델이 상한을 넘습니다 — 리프 {leaves}/{max_leaf}(MCAD 리프 {mcad_leaves} · ECAD 부품 {ecad_leaves}) · 계면"
        f" {interfaces}/{max_iface}. 그래도 동결하려면 allow_large=true 로 다시 보내세요.",
        409,
        detail={"leaf": leaves, "leaf_mcad": mcad_leaves, "leaf_ecad": ecad_leaves, "interfaces": interfaces,
                "max_leaf": max_leaf, "max_interfaces": max_iface, "budget_s": LARGE_BUDGET_S},
    )


# ---------------------------------------------------------------- 스냅샷 잡 상태기계(plan §2.11.3 · §0.9 P1-22)
SNAPSHOT_JOB_STATES = ("queued", "running", "done", "partial", "failed")


def _snapshot_job_start(store: Any, *, job_id: str, project_id: str, owner_sub: str, label: str | None,
                        kinds: list[str], params: dict, budget_s: int) -> None:
    """잡 행 1건(queued→running). 실패해도 이 행이 남아 무엇이 왜 실패했는지가 보인다."""
    now = now_epoch()
    store.execute(
        "INSERT INTO rr_snapshot_jobs(id, project_id, owner_sub, label, kinds_json, params_json, state,"
        " budget_s, started_at, created_at) VALUES (?,?,?,?,?,?, 'running', ?,?,?)",
        (job_id, project_id, owner_sub, label, canonical_json(kinds), canonical_json(params),
         budget_s, now, now),
    )


def _snapshot_job_finish(store: Any, job_id: str, *, state: str, snapshot_id: str | None = None,
                         error: dict | None = None, calls: int = 0, calls_failed: int = 0,
                         started: int | None = None) -> None:
    now = now_epoch()
    store.execute(
        "UPDATE rr_snapshot_jobs SET state = ?, snapshot_id = ?, error_json = ?, calls_n = ?,"
        " calls_failed_n = ?, elapsed_ms = ?, finished_at = ? WHERE id = ?",
        (state, snapshot_id, canonical_json(error) if error else None, calls, calls_failed,
         max(0, (now - int(started or now)) * 1000), now, job_id),
    )


def close_stale_snapshot_jobs(store: Any) -> int:
    """기동 시 `state='running'` 이던 행을 failed(error_json.stage='restart')로 마감한다(plan §2.11.3)."""
    rows = store.query("SELECT id FROM rr_snapshot_jobs WHERE state = 'running'", ())
    for row in rows:
        _snapshot_job_finish(store, str(row["id"]), state="failed",
                             error={"stage": "restart", "message": "앱이 재기동해 잡을 마감했다."})
    return len(rows)


def reuse_prior_calls(store: Any, project_id: str, calls: list[dict]) -> int:
    """직전 잡의 `ok=1`·같은 `args_hash` 호출을 재사용 표기한다 — 소스를 다시 부르지 않았다는 사실을 남긴다.

    실제 재호출 회피는 캡처 계층의 몫이고, 여기서는 그 사실을 `reused_from_call_id` 로 기록한다(§2.11.3).
    """
    reused = 0
    for call in calls:
        # 전사 집계는 args 가 늘 {} 라 두 번째 스냅샷부터 전부 걸린다 — 게다가 시변 집계라 재사용이 틀렸다
        # (`fetched_at` 이 있는 이유다). 소스 호출만 센다(§2.11.3).
        if str(call.get("source_kind") or "") == CONTEXT_CALL_KIND:
            continue
        args_hash = sha256_hex(canonical_json(call.get("args") or {}))
        row = store.query_one(
            "SELECT call_id FROM rr_snapshot_calls WHERE args_hash = ? AND ok = 1 AND tool = ?"
            " AND snapshot_id IN (SELECT id FROM rr_snapshots WHERE project_id = ?)"
            " ORDER BY started_at DESC LIMIT 1",
            (args_hash, str(call.get("tool") or ""), project_id))
        if row is not None:
            call["reused_from_call_id"] = str(row["call_id"])
            reused += 1
    return reused


def refresh_source_probes(store: Any, project_id: str, calls: list[dict],
                          results: Sequence[Mapping[str, Any]] = ()) -> int:
    """캡처가 실제로 본 것으로 소스 카드의 probe 를 갱신한다 — 측정값에 **나이**가 생기지 않게.

    probe 는 `POST /projects/{id}/sources` 가 연결하는 순간 한 번만 적혔다. 그래서 그때 게이트웨이를
    못 읽었으면 카드는 그 뒤로 영구히 `unreachable` 이라 적혀 있었다 — 방금 캡처가 그 소스를 200 으로
    읽었는데도 그렇다. 어댑터 발견 배선(checklist 1장, 2026-09-02)이 **연결 시점**의 같은 거짓말을
    고쳤고, 이것은 시간이 지나면 되살아나던 쪽이다. 캡처 성공은 그 자체로 도달 측정이므로 되쓴다.

    `system_status`(선택 호출)와 전사 집계(`CONTEXT_CALL_KIND`)는 세지 않는다 — 캡처의 `failed_calls`
    판정과 같은 제외다. 호출이 하나도 없던 kind 는 건드리지 않는다(미측정은 실패가 아니다). capture_mode 는 그 kind 가 REST 로
    읽었으면 rest_primary, 아니면 mcp 다.

    ECAD 카드는 호출의 전송이 아니라 어댑터 결과(`results` 의 ecad)로 잰다 — find_job 이 200 으로 답해도 그 job_id 가 없으면 못
    읽은 것이고, 호출 없이 끝난 실패(자격 · 도구 지도 · 도구 없음)도 카드에 남아야 '연결됨' 으로 남지 않는다.
    """
    seen: dict[str, dict] = {}
    for call in calls:
        kind = str(call.get("source_kind") or "")
        if not kind or kind == CONTEXT_CALL_KIND or str(call.get("tool") or "").endswith("system_status"):
            continue
        slot = seen.setdefault(kind, {"ok": 0, "failed": [], "app_key": call.get("app_key"), "rest": False})
        if call.get("ok", True):
            slot["ok"] += 1
            slot["rest"] = slot["rest"] or call.get("channel") == "rest"
        else:
            slot["failed"].append(f"{call.get('tool')}={call.get('error') or 'error'}")
    ecad_result = next((r for r in results if (r.get("source") or {}).get("kind") == "ecad"), None)
    updated = 0
    now = now_epoch()
    for row in store.query(
            "SELECT id, kind, probe_json FROM rr_sources WHERE project_id = ?", (project_id,)):
        previous = _loads(row["probe_json"], {})
        if row["kind"] == "ecad" and ecad_result is not None:
            probe = _ecad_card_probe(previous, ecad_result, seen.get("ecad"))
            if probe is None:
                continue
        else:
            slot = seen.get(str(row["kind"]))
            if slot is None:
                continue
            reachable = not slot["failed"]
            detail = (f"capture_ok calls={slot['ok']} app_key={slot['app_key']}" if reachable
                      else "capture_failed " + " ".join(slot["failed"][:3]))
            probe = {**previous, "reachable": reachable, "detail": detail,
                     "capture_mode": ("rest_primary" if slot["rest"] else "mcp") if reachable else None,
                     "status": "linked" if reachable else "unreachable"}
        store.execute("UPDATE rr_sources SET probe_json = ?, probe_at = ? WHERE id = ?",
                      (canonical_json(probe), now, row["id"]))
        updated += 1
    return updated


def _ecad_card_probe(previous: Mapping[str, Any], result: Mapping[str, Any], slot: Mapping[str, Any] | None) -> dict | None:
    """ECAD 카드의 probe — 보드를 실었으면 linked(선택 호출이 실패했으면 capture_partial 과 실패 호출), 못 읽었으면 unreachable 과
    그 까닭(어댑터 경고의 code · 글)이다. 보드를 읽지 않은 캡처(kinds 에 ecad 가 없다)는 측정이 아니라 None 이다."""
    warning = next(iter(result.get("warnings") or ()), None) or {}
    if (result.get("missing") or {}).get("ecad_absent"):
        if warning.get("code") in (None, "ecad_absent"):
            return None
        return {**previous, "reachable": False, "detail": f"capture_failed {warning.get('code')} — {warning.get('message')}",
                "capture_mode": None, "status": "unreachable"}
    calls_ok = int((slot or {}).get("ok") or 0)
    failed = list((slot or {}).get("failed") or ())
    app_key = (slot or {}).get("app_key") or (result.get("source") or {}).get("app_key")
    partial = bool(failed) or "capture_partial" in (result.get("degraded") or ())
    detail = (f"capture_ok calls={calls_ok} app_key={app_key}" if not partial
              else " ".join([f"capture_partial calls={calls_ok} app_key={app_key}", *failed[:3]]))
    return {**previous, "reachable": True, "detail": detail, "capture_mode": "mcp", "status": "linked"}


@router.post("/projects/{project_id}/snapshots")
def create_snapshot(project_id: str, body: SnapshotBody,
                    ident: identity.Identity = Depends(identity.current)) -> dict:
    """스냅샷 동결 — 등록된 소스 카드를 어댑터가 읽고 ir_builder 가 IR 을 동결한다(plan §2.11.3).

    rr_jobs 는 타깃 패널 전용 표라 여기서는 백그라운드 워커를 띄우지 않고 동기로 캡처하되,
    `rr_snapshot_jobs` 상태기계(queued→running→done|partial|failed)는 그대로 남긴다 — 실패해도 행이 남아
    무엇이 왜 실패했는지가 보이고, 그 잡의 호출 행은 `snapshot_id IS NULL` 로 원문을 지킨다(§2.11.3).
    반환은 `{snapshot_id, ir_hash, reused, partial, blocked, gates_summary, degraded, job_id, job_state}` 다.
    `gates_summary` 의 값은 true·false·null 이다 — null 은 그 게이트를 검문할 입력이 없었다는 뜻이고 위반이 아니다.
    """
    actor = _require_user(ident)
    # 그 과제의 편집자 이상이 동결한다(plan §9.2 (14) · MB-14) — 스냅샷 · 동결 잡 · 호출 원문은 과제 주인의 행이고, 캡처 자격은 시작한 사람의
    # 것이다(아래 credential · 위임 다리 · ECAD 는 그 사람의 PAT 로만).
    owner_sub = _project_writer(project_id, ident)
    _project_row(project_id, owner_sub)
    store = get_store()
    job_id = new_uuid()
    started = now_epoch()
    budget_s = LARGE_BUDGET_S if body.allow_large else int(config.settings.risk_snapshot_budget_s)
    _snapshot_job_start(store, job_id=job_id, project_id=project_id, owner_sub=owner_sub,
                        label=body.label, kinds=list(body.kinds),
                        params={"report_ids": body.report_ids,
                                "detect_result_file_id": body.detect_result_file_id,
                                "allow_large": bool(body.allow_large)}, budget_s=budget_s)
    # 만료 PAT 는 쓰지 않는다 — 값이 있기만 하면 쓰면 서비스 PAT 폴백이 죽어 게이트웨이 401 로 강등된다
    # (runner.resolve_credential·roster.credential 과 같은 규칙).
    credential = store.get_credential(actor) or {}
    portal_pat = identity.credential_pat(credential)
    if int(credential.get("pat_exp") or 0) <= now_epoch() + runner.CREDENTIAL_MARGIN_S:
        portal_pat = None
    # 사람이 시작한 캡처다 — REST 는 ① 웹 호출자의 heax 토큰 ② 게이트웨이 위임 호출이면 그 사람의 포털 PAT 로 게이트웨이 REST
    # 다리 ③ 서비스 PAT 순이다(R2). 위임 신원은 heax 토큰이 없어 종전에는 서비스 PAT 가 없는 박스에서 늘 MCP 폴백이었다.
    gateway_pat = (adapters_registry.gateway_rest_pat(credential, margin_s=runner.CREDENTIAL_MARGIN_S)[0]
                   if ident.source == "sso" and ident.delegated else None)
    sources = _project_sources(project_id)
    kinds = list(body.kinds) or None
    # ECAD 보드는 그 사람의 PAT 로만 읽는다(사용자 결정 10-31) — 이번 캡처가 ECAD 말고 읽을 카드가 없으면 박스 읽기 PAT 로 게이트웨이를
    # 부를 까닭이 없다(채널도 도구 지도도 만들지 않는다). mcad · dyna 를 함께 읽으면 그 둘의 MCP 폴백은 종전대로 박스 PAT 다.
    box_fallback = any(s["kind"] != "ecad" and (kinds is None or s["kind"] in kinds) for s in sources)
    channels = adapters_registry.clients_from_settings(
        config.settings, config.load_secrets(config.settings.data_dir), portal_pat=portal_pat,
        heax_token=ident.token, gateway_pat=gateway_pat, box_pat_fallback=box_fallback)
    # 게이트웨이 MCP 채널의 자격 — user(본인 포털 PAT) · service(박스 읽기 PAT) · None. ECAD 어댑터는 user 일 때만 부른다.
    mcp_credential = "user" if portal_pat else ("service" if channels.get("portal_pat") else None)
    principal = adapters_base.Principal(owner_sub=owner_sub, portal_pat=channels["portal_pat"],
                                        service_pat=channels["service_pat"], mcp_credential=mcp_credential)
    try:
        captured = adapters_registry.capture_all(
            sources=sources, principal=principal, mcp_client=channels["mcp"],
            rest_client=channels["rest"], kinds=kinds, report_ids=body.report_ids,
            detect_result_file_id=body.detect_result_file_id,
            tool_names=channels.get("tool_names") or (), tool_map=channels.get("tool_map") or {})
    except AppError as exc:
        # 캡처가 통째로 실패해도 잡 행은 남는다 — 그 잡의 호출 원문은 snapshot_id NULL 로 보존된다.
        failure = {"stage": "capture", "message": exc.message, "code": exc.code}
        if getattr(channels["rest"], "bridge_failure", None):
            failure["rest_bridge"] = channels["rest"].bridge_failure
        _snapshot_job_finish(store, job_id, state="failed", started=started, error=failure)
        raise
    finally:
        # 채널은 자기 httpx.Client 를 소유한다 — 닫지 않으면 스냅샷 요청마다 소켓이 샌다(roster.fetch_for_target 과 같은 처리).
        for channel in (channels["mcp"], channels["rest"]):
            if channel is not None:
                channel.close()
    calls = list(captured["calls"])
    # 버전 조회(system_status)는 선택 호출이라 실패해도 부분 캡처가 아니다 — 그 사실은 degraded 로 남는다(§2.2).
    # 전사 집계(source_kind='context')도 소스 캡처가 아니라 봉투 문맥이라 실패가 잡을 partial 로 만들지 않는다(§2.2).
    failed_calls = [c for c in calls
                    if not c.get("ok", True) and not str(c.get("tool") or "").endswith("system_status")
                    and str(c.get("source_kind") or "") != CONTEXT_CALL_KIND]
    unread = _ecad_only_unread(captured)
    if unread is not None:
        # 읽은 카드가 ECAD 하나뿐인데 보드를 못 읽었다 — 남은 kind 가 없으니 노드 0 개짜리 스냅샷을 동결하지 않는다(§2.11.3 표
        # '필수 호출 실패 · 남은 kind 없음 → failed'). 호출 원문은 스냅샷 없이 남겨 까닭(find_job 의 답)을 볼 수 있게 한다.
        message = f"붙은 ECAD 보드를 읽지 못해 스냅샷을 만들지 않았습니다 — {unread['message']}"
        refresh_source_probes(store, project_id, calls, captured["results"])
        ir_builder.record_calls(store, None, owner_sub, calls, job_id=job_id, start_seq=1)
        _snapshot_job_finish(store, job_id, state="failed", started=started, calls=len(calls),
                             calls_failed=len(failed_calls),
                             error={"stage": "capture", "kind": "ecad", "code": "source_unreachable",
                                    "reason": unread["code"], "message": message})
        raise AppError("source_unreachable", message, 409, detail={"kind": "ecad", "reason": unread["code"]})
    try:
        _check_model_size(captured, body.allow_large)
    except AppError as exc:
        _snapshot_job_finish(store, job_id, state="failed", started=started, calls=len(calls),
                             calls_failed=len(failed_calls),
                             error={"stage": "model_size", "message": exc.message, "code": exc.code})
        # 실패 잡의 호출 원문은 스냅샷 없이 남긴다(30일 보존, §2.11.4).
        ir_builder.record_calls(store, None, owner_sub, calls, job_id=job_id, start_seq=1)
        raise
    reused = reuse_prior_calls(store, project_id, calls)
    # 카드가 '연결 안 됨' 이라 적힌 채 캡처는 돌고 있는 상태를 없앤다 — 측정은 방금 한 이 캡처다.
    refresh_source_probes(store, project_id, calls, captured["results"])
    prior = store.query_one(
        "SELECT id FROM rr_snapshots WHERE project_id = ? ORDER BY created_at DESC, id LIMIT 1", (project_id,))
    out = ir_builder.freeze_snapshot(
        store, project_id=project_id, owner_sub=owner_sub, label=body.label or f"snap-{now_epoch()}",
        adapter_results=captured["results"], calls=calls, job_id=job_id,
        context=captured.get("context"),
        snapshot_id=captured["snapshot_id"], derived_from=prior["id"] if prior else None)
    state = "partial" if (out.get("partial") or failed_calls) else "done"
    # 게이트웨이 REST 다리가 실패하고 REST 호출도 끝내 실패했으면(서비스 PAT 로도 못 읽었다) 다리의 HTTP 상태를 잡 행에 남긴다 —
    # 길잡이가 G6 고칠 곳·capture_rest_note 에 싣는다(BEH-2). 서비스 PAT 로 읽어 냈으면 캡처 응답에만 남는다.
    bridge_failure = getattr(channels["rest"], "bridge_failure", None)
    partial_error = None
    if failed_calls:
        partial_error = {"stage": "capture_partial", "failed_calls": [c.get("tool") for c in failed_calls]}
        if bridge_failure and any(c.get("channel") == "rest" for c in failed_calls):
            partial_error["rest_bridge"] = bridge_failure
    _snapshot_job_finish(store, job_id, state=state, snapshot_id=out["snapshot_id"], started=started,
                         calls=len(calls), calls_failed=len(failed_calls), error=partial_error)
    # 재사용이면 남의 스냅샷이다 — 이번 잡의 부분 여부를 거기에 덮어쓰면 완주했던 스냅샷이 부분으로 바뀐다.
    # 잡→스냅샷 연결은 rr_snapshot_jobs 에 이미 있고(여러 잡이 한 스냅샷을 재사용한다), 스냅샷의 job_id 는
    # 자기를 만든 잡을 가리켜야 한다.
    if not out.get("reused"):
        store.execute("UPDATE rr_snapshots SET job_id = ?, capture_partial = ? WHERE id = ?",
                      (job_id, 1 if state == "partial" else 0, out["snapshot_id"]))
    # 이 캡처가 어느 자격으로 읽었나 — MCP 는 user(본인 포털 PAT) · service(서비스 PAT — 짧은 캡처 호출이라 내려간다, U-3) · None,
    # REST 는 caller_token · user_pat_gateway · service_pat · None(R2)이고, 다리가 실패해 서비스 PAT 로 넘어갔으면 두 시도를 잇는다
    # (user_pat_gateway→service_pat). 다리가 실패했으면 rest_bridge{http_status, error} 가 함께 있다(BEH-2).
    # rest_ok 는 REST 호출이 하나 이상 있었고 전부 읽혔다는 뜻이다(어느 자격으로든) — 서비스 PAT 가 없는 박스에서는 rest 가 다리가
    # 읽었든 못 읽었든 user_pat_gateway 라 이것으로 가른다(R2-10). REST 를 부르지 않은 캡처(REST 자격 없음·REST 를 안 쓰는 소스)도 false 다.
    rest_used = getattr(channels["rest"], "used", None)
    rest_calls = [c for c in calls if c.get("channel") == "rest"]
    credentials = {"mcp": mcp_credential,
                   "rest": "→".join(rest_used) if rest_used else channels.get("rest_credential"),
                   "rest_ok": bool(rest_calls) and all(c.get("ok") for c in rest_calls)}
    if bridge_failure:
        credentials["rest_bridge"] = bridge_failure
    return {**out, "job_id": job_id, "job_state": state, "calls_reused": reused, "credentials": credentials}


class DimBody(BaseModel):
    name: str
    kind: str = "other"
    unit: str | None = None
    extractor: str


# dims extractor 문법의 정본은 ir_builder 다 — 여기서는 그 정규식으로 형식만 검사한다(plan §2.8).
_DIM_EXTRACTOR_RES = (
    ir_builder._RE_CONST, ir_builder._RE_NODE_CK, ir_builder._RE_NODE_ASM, ir_builder._RE_EDGE_CK,
    ir_builder._RE_EDGE_NAME, ir_builder._RE_RESULT_CK, ir_builder._RE_OVERALL,
    ir_builder._RE_DERIVED, ir_builder._RE_AGG,
)
DIM_KINDS = ("overall", "thickness", "gap", "offset", "count", "param", "result", "other")


@router.post("/projects/{project_id}/dims")
def add_dim(project_id: str, body: DimBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """명명 치수 정의 1건. name 이 rr_dim_vocab 에 없으면 candidate 로 함께 등록한다. 그 과제의 편집자 이상이 쓴다(MB-14) — 정의 행은 과제
    주인의 것이고 만든 사람은 created_by 다."""
    actor = _require_user(ident)
    owner_sub = _project_writer(project_id, ident)
    _project_row(project_id, owner_sub)
    extractor = body.extractor.strip()
    if not any(rx.match(extractor) for rx in _DIM_EXTRACTOR_RES):
        raise AppError("E100", f"extractor 문법(plan §2.8)에 맞지 않습니다 — {extractor!r}.", 422)
    if body.kind not in DIM_KINDS:
        raise AppError("E100", f"kind 는 {list(DIM_KINDS)} 중 하나여야 합니다 — {body.kind!r}.", 422)
    now = now_epoch()
    store = get_store()
    with store.tx():
        store.execute(
            "INSERT OR IGNORE INTO rr_dim_vocab(name, kind, unit, description, vocab_version, created_by, created_at)"
            " VALUES (?,?,?,NULL,'candidate',?,?)", (body.name, body.kind, body.unit, actor, now))
        store.execute(
            "INSERT INTO rr_dim_defs(project_id, name, owner_sub, extractor, created_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?) ON CONFLICT(project_id, name) DO UPDATE SET extractor=excluded.extractor,"
            " updated_at=excluded.updated_at", (project_id, body.name, owner_sub, extractor, actor, now, now))
    row = store.query_one(
        "SELECT project_id, name, owner_sub, extractor, created_at, updated_at FROM rr_dim_defs"
        " WHERE project_id = ? AND name = ?", (project_id, body.name))
    vocab = store.query_one("SELECT name, kind, unit, vocab_version FROM rr_dim_vocab WHERE name = ?", (body.name,))
    return {**dict(row), "vocab": dict(vocab) if vocab else None}


# ================================================================ 요구 규격(plan §2.8b · §8.2.3 4행)
class RequirementItem(BaseModel):
    kind: str
    name: str
    op: str | None = None
    value_json: Any = None
    unit: str | None = None
    source_ref: str | None = None


class RequirementDecision(BaseModel):
    status: str
    waive_reason: str | None = Field(default=None, max_length=300)


class InheritBody(BaseModel):
    from_project_id: str


@router.get("/projects/{project_id}/requirements")
def get_requirements(project_id: str, kind: str | None = None, status: str | None = None,
                     ident: identity.Identity = Depends(identity.current)) -> dict:
    """과제의 요구 목록(kind·status 필터). 판정·여유 계산은 state 가 하고 여기서는 원장만 읽는다. 구성원(보기 이상)이 읽는다(MB-1)."""
    email = _require_user(ident)
    _project_row(project_id, _project_reader(project_id, email, admin=_admin_reader(ident)))
    return requirements.list_requirements(get_store(), project_id, kind=kind, status=status)


@router.post("/projects/{project_id}/requirements")
def post_requirements(project_id: str, body: list[RequirementItem],
                      ident: identity.Identity = Depends(identity.current)) -> dict:
    """요구 배열 UPSERT — `UNIQUE(project_id, kind, name)` 기준. 전건 선검사라 한 건이라도 틀리면 아무 행도 쓰지 않는다. 쓰면 같은
    트랜잭션에서 그 과제 스냅샷의 상태를 다시 센다(`recompute` 의 스냅샷 — 요구는 ir_hash 를 바꾸지 않는다, plan §2.8b (1)). 그 과제의
    편집자 이상이 쓴다(plan §8.2.3 — MB-14)."""
    project = _project_row(project_id, _project_writer(project_id, ident))
    store = get_store()
    with store.tx():
        # owner_sub 는 호출자가 아니라 과제 소유 앵커다(plan §5.2.1 — 하위 표의 owner_sub 는 rr_projects 값의 복제다).
        out = requirements.upsert_requirements(store, project_id, project["owner_sub"], [item.model_dump() for item in body])
        if out["upserted"]:
            state_module.recompute_project_states(store, project_id)
    return out


@router.put("/requirements/{requirement_id}")
def put_requirement(requirement_id: str, body: RequirementDecision,
                    ident: identity.Identity = Depends(identity.current)) -> dict:
    """요구 1건의 status 결정(candidate|confirmed|waived). waived 는 사유 필수이고 rr_audit 1행이 남는다. 같은 트랜잭션에서 그 과제
    스냅샷의 상태를 다시 센다(waived 는 대조하지 않고, 여유 표의 행이 status 를 싣는다). 그 과제의 편집자 이상이 정한다(plan §8.2.3 —
    MB-14) — 정한 사람(decided_by · 감사 행위자)은 부른 사람이다."""
    actor = _require_user(ident)
    store = get_store()
    before = store.query_one(
        "SELECT id, project_id, status, waive_reason FROM rr_requirements WHERE id = ?", (requirement_id,))
    missing = AppError("E404", f"요구를 찾을 수 없습니다 — {requirement_id}.", 404)
    if before is None:
        raise missing
    try:
        _project_row(before["project_id"], _project_writer(before["project_id"], ident))
    except AppError as exc:
        if exc.http_status != 404:
            raise
        raise missing from None                     # 남의 요구는 없는 요구와 같다 — 과제 id 를 흘리지 않는다(남 숨김 훑기)
    via = _admin_via(ident, before["project_id"])
    with store.tx():
        updated = requirements.decide_requirement(
            store, requirement_id, status=body.status, waive_reason=body.waive_reason, actor_sub=actor)
        _audit(store, actor, scope="project", subject_id=requirement_id, project_id=before["project_id"],
               action="requirement.decide",
               before={"status": before["status"], "waive_reason": before["waive_reason"]},
               after={"status": updated["status"], "waive_reason": updated["waive_reason"]},
               reason=body.waive_reason, via=via)
        state_module.recompute_project_states(store, before["project_id"])
    return updated


@router.post("/projects/{project_id}/requirements/inherit")
def post_requirements_inherit(project_id: str, body: InheritBody,
                              ident: identity.Identity = Depends(identity.current)) -> dict:
    """계보 과제의 요구를 복사한다(status='candidate'·inherited_from, 멱등). 원본에도 조회 규약을 먼저 적용한다. 복사한 것이 있으면
    같은 트랜잭션에서 받는 과제 스냅샷의 상태를 다시 센다. 받는 과제의 편집자 이상이 하고(plan §8.2.3 — MB-14) 원본은 부른 사람이 읽는
    과제(소유 · 구성원)여야 한다(구성원 읽기 — MB-1)."""
    caller = _require_user(ident)
    store = get_store()
    project = _project_row(project_id, _project_writer(project_id, ident))
    source = store.query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (body.from_project_id,))
    # 존재 여부는 모듈이 404 source_project_not_found 로 가른다 — 여기서는 있는 과제의 조회 규약만 본다. 구성원이 아닌 남의 과제는
    # 없는 과제와 같은 답이다(그 과제가 있다는 것을 흘리지 않는다 — 남 숨김 훑기). 구성원이면 그 요구를 읽으므로 승계도 받는다(종전에는
    # 구성원에게 403 not_a_member 였다 — 원본을 읽지 못하던 때의 규칙).
    if source is not None and source["owner_sub"] != caller and project_role(body.from_project_id, caller) is None:
        raise requirements.source_missing(body.from_project_id)
    with store.tx():
        out = requirements.inherit_requirements(store, project_id, project["owner_sub"], body.from_project_id)
        if out["copied"]:
            state_module.recompute_project_states(store, project_id)
    return out


class LedgerItem(BaseModel):
    pair_key: str
    kind_override: str | None = None
    status: str
    note: str | None = None


@router.put("/projects/{project_id}/iface-ledger")
def put_iface_ledger(project_id: str, body: list[LedgerItem],
                     ident: identity.Identity = Depends(identity.current)) -> dict:
    """계면 확정 원장(§2.10). 스냅샷은 바뀌지 않고 다음 동결이 이 원장을 흡수한다.

    확정(confirmed · manual)을 rejected 로 뒤집는 행은 같은 트랜잭션에서 키 전파(`rekey.run`, plan §5.9.5)를 돈다 — 계면 원장은
    저장 키(ckey · 계면 별칭)를 바꾸지 않아 별칭 · 등록부는 그대로이고 rr_audit(rekey) 1행이 그 번복을 남긴다.
    """
    from app import rekey  # noqa: PLC0415 — 이 경로에서만 쓴다.

    # 그 과제의 편집자 이상이 쓴다(MB-14) — 원장 행 · 키 전파는 과제 주인의 것이고 정한 사람(decided_by · 감사 행위자)은 부른 사람이다.
    actor = _require_user(ident)
    owner_sub = _project_writer(project_id, ident)
    _project_row(project_id, owner_sub)
    via = _admin_via(ident, project_id)               # 키 전파 감사 행의 관리자 우회 표시(사용자 결정 11-01)
    now = now_epoch()
    store = get_store()
    with store.tx():
        for item in body:
            if item.status not in ("confirmed", "rejected", "manual"):
                raise AppError("E100", f"status 는 confirmed|rejected|manual 여야 합니다 — {item.status!r}.", 422)
            prev = store.query_one("SELECT status FROM rr_iface_ledger WHERE project_id = ? AND pair_key = ?",
                                   (project_id, item.pair_key))
            store.execute(
                "INSERT INTO rr_iface_ledger(project_id, pair_key, owner_sub, kind_override, status, note,"
                " decided_by, decided_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(project_id, pair_key) DO UPDATE SET"
                " kind_override=excluded.kind_override, status=excluded.status, note=excluded.note,"
                " decided_by=excluded.decided_by, decided_at=excluded.decided_at",
                (project_id, item.pair_key, owner_sub, item.kind_override, item.status, item.note, actor, now))
            if prev is not None and prev["status"] in ("confirmed", "manual") and item.status == "rejected":
                rekey.run(store, op="iface_ledger_reject", owner_sub=owner_sub, actor=actor, at=now, via=via,
                          subject_id=f"ledger:{project_id}:{item.pair_key}", project_id=project_id,
                          ledger={"project_id": project_id, "pair_key": item.pair_key, "before": prev["status"]})
    rows = store.query(
        "SELECT project_id, pair_key, kind_override, status, note, decided_by, decided_at"
        " FROM rr_iface_ledger WHERE project_id = ? ORDER BY pair_key", (project_id,))
    return {"ledger": [dict(r) for r in rows]}


# ================================================================ 스냅샷 조회
SNAPSHOT_PARTS = ("ir", "state", "nodes", "edges", "calls", "rule_hits")


def snapshot_part(snapshot_id: str, part: str, *, owner_sub: str | None = None,
                  limit: int | None = None, offset: int = 0) -> dict:
    """`GET /api/snapshots/{id}?part=` 본체 — MCP `risk_get_snapshot` 과 같은 함수.

    nodes·edges 는 `limit` 을 주면 그만큼만 주고 `next_offset` 으로 나머지를 가리킨다 — 종전에는 상한(MCP 500) 뒤를 받을
    길이 없었다(절단 전수 조사 M1).
    """
    if part not in SNAPSHOT_PARTS:
        raise AppError("E100", f"part 는 {list(SNAPSHOT_PARTS)} 중 하나여야 합니다 — {part!r}.", 422)
    header = _snapshot_row(snapshot_id, owner_sub)
    store = get_store()
    if part == "ir":
        return ir_builder.load_ir(store, snapshot_id)
    if part == "state":
        saved = state_module.load_state(store, snapshot_id)
        if saved is None:
            raise AppError("E404", f"rr_state 가 없습니다 — {snapshot_id}.", 404)
        return _with_live_acks(store, snapshot_id, saved)
    if part == "calls":
        return {"snapshot_id": snapshot_id,
                "calls": ir_builder.load_calls(store, snapshot_id, include_response=False)}
    if part == "rule_hits":
        # 코드가 기계적으로 잡아낸 상태 위반 — 리스크 후보의 1차 목록이다. 별 라우트로만 있어
        # MCP 에서 안 보였다(도구를 늘리지 않고 part 한 칸으로 연다).
        row = store.query_one(
            "SELECT rule_hits_json, rule_version FROM rr_states WHERE snapshot_id = ?", (snapshot_id,))
        if row is None:
            raise AppError("E404", f"rr_state 가 없습니다 — {snapshot_id}.", 404)
        return {"snapshot_id": snapshot_id, "rule_version": row["rule_version"],
                "rule_hits": _loads(row["rule_hits_json"], [])}
    if part == "nodes":
        sql = ("SELECT nid, kind, source_kind, name, name_norm, ckey, dn, geom_fp, asm_key, material_norm,"
               " size_sorted_json, volume FROM rr_ir_nodes WHERE snapshot_id = ? ORDER BY nid")
        key = "nodes"
    else:
        sql = ("SELECT eid, kind, kind_family, a, b, ck_a, ck_b, subject_key, status, attrs_json"
               " FROM rr_ir_edges WHERE snapshot_id = ? ORDER BY eid")
        key = "edges"
    start = max(0, int(offset or 0))
    if limit is not None:
        rows = store.query(sql + " LIMIT ? OFFSET ?", (snapshot_id, int(limit) + 1, start))
        truncated = len(rows) > int(limit)
        rows = rows[: int(limit)]
    else:
        rows = store.query(sql + " LIMIT -1 OFFSET ?", (snapshot_id, start))
        truncated = False
    items = []
    for row in rows:
        item = dict(row)
        if "size_sorted_json" in item:
            item["size_sorted"] = _loads(item.pop("size_sorted_json"), [])
        if "attrs_json" in item:
            item["attrs"] = _loads(item.pop("attrs_json"), {})
        items.append(item)
    out = {"snapshot_id": snapshot_id, "ir_hash": header["ir_hash"], key: items, "truncated": truncated}
    if truncated:
        out["next_offset"] = start + len(items)
    return out


def _with_live_acks(store: Any, snapshot_id: str, state: dict) -> dict:
    """동결 때의 상태 원문(state_json — 게이트의 ack 칸은 동결 때의 null 이다)에 지금 살아 있는 게이트 ack 와 판정 지문을 얹는다.

    ack 의 정본은 rr_gate_acks 다 — 취소된 것(revoked_at)과 단 때의 판정 지문이 지금 지문과 다른 것(판정이 다시 세어져 바뀐 뒤의 낡은
    ack — 그 표의 gates_hash 열)은 싣지 않는다. `gates_hash` 는 ack 칸을 뺀 판정만의 지문(state.gates_hash)이라 ack 로는 바뀌지 않고
    ack 라우트가 gates_json 으로 세는 값과 같다 — 화면은 이 값을 ack 본문의 gates_hash 로 그대로 싣는다. ack 행은 그 스냅샷 주인의 것만
    읽는다(ack 라우트는 주인만 쓴다 — 주인이 다른 행은 남이 들여오기로 적은 것이다). 게이트에서 만든 글(gates.summary 신호 · summary_text 의
    [게이트] 줄)도 얹은 ack 에 맞춘다(state.restate_gate_acks)."""
    gates = state.get("gates") or {}
    current = state_module.gates_hash(gates)
    acks = {row["gate"]: row for row in store.query(
        "SELECT gate, ack_by, ack_at, ack_reason, gates_hash FROM rr_gate_acks"
        " WHERE snapshot_id = ? AND diff_id IS NULL AND revoked_at IS NULL"
        " AND owner_sub = (SELECT owner_sub FROM rr_snapshots WHERE id = ?)", (snapshot_id, snapshot_id))}
    for key, record in gates.items():
        if not isinstance(record, dict):
            continue
        ack = acks.get(key)
        live = ack is not None and ack["gates_hash"] == current
        for col in ("ack_by", "ack_at", "ack_reason"):
            record[col] = ack[col] if live else None
    return state_module.restate_gate_acks({**state, "gates_hash": current})


@router.get("/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: str, part: str = "ir",
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """스냅샷 조회 — 그 과제의 구성원(보기 이상)이 읽는다(MB-1)."""
    return snapshot_part(snapshot_id, part, owner_sub=_snapshot_reader(snapshot_id, _require_user(ident), admin=_admin_reader(ident)))


@router.get("/snapshots/{snapshot_id}/rule_hits")
def get_rule_hits(snapshot_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """규칙 적중 표(§3.2.6). rr_states 가 없으면 404. 구성원(보기 이상)이 읽는다(MB-1)."""
    _snapshot_row(snapshot_id, _snapshot_reader(snapshot_id, _require_user(ident), admin=_admin_reader(ident)))
    row = get_store().query_one(
        "SELECT rule_hits_json, rule_version FROM rr_states WHERE snapshot_id = ?", (snapshot_id,))
    if row is None:
        raise AppError("E404", f"rr_state 가 없습니다 — {snapshot_id}.", 404)
    return {"snapshot_id": snapshot_id, "rule_version": row["rule_version"],
            "rule_hits": _loads(row["rule_hits_json"], [])}


# ---------------------------------------------------------------- 게이트 ack(plan §8.2.3 · §3.2.2)
GATE_KEYS: tuple[str, ...] = ("G1", "G2", "G3", "G4", "G5", "G6", "G7")
GATE_ACK_REASON_MAX = 300


class GateAckBody(BaseModel):
    reason: str = Field(default="", max_length=GATE_ACK_REASON_MAX)
    gates_hash: str | None = None


def _gate_state(snapshot_id: str, gate: str, owner_sub: str) -> tuple[dict, dict]:
    """(gates_json 전체, 그 게이트 레코드). 어휘 밖·pass=true·G6 은 422, 상태 부재는 404."""
    if gate not in GATE_KEYS:
        raise AppError("E100", f"게이트는 {list(GATE_KEYS)} 중 하나여야 합니다 — {gate!r}.", 422)
    _snapshot_row(snapshot_id, owner_sub)
    row = get_store().query_one("SELECT gates_json FROM rr_states WHERE snapshot_id = ?", (snapshot_id,))
    if row is None:
        raise AppError("E404", f"rr_state 가 없습니다 — {snapshot_id}.", 404)
    gates = _loads(row["gates_json"], {})
    record = gates.get(gate)
    if not isinstance(record, dict):
        raise AppError("E404", f"이 스냅샷에 {gate} 레코드가 없습니다.", 404)
    # G6 은 blocking 이라 ack 로 넘길 수 없다 — pass=false 든 unknown_blocking 이든 같다(§2.12).
    if record.get("blocking") or gate == "G6":
        raise AppError("gate_blocking", f"{gate} 는 차단 게이트라 ack 로 넘길 수 없습니다 — 소스를 고쳐 재캡처하세요.", 422)
    if record.get("pass") is True:
        raise AppError("gate_passing", f"{gate} 는 pass 라 ack 할 것이 없습니다.", 422)
    return gates, record


def _save_gate_ack_state(store: Any, snapshot_id: str, gates: dict, gate: str, ack: dict | None) -> dict:
    """gates_json 의 그 게이트 한 칸에 ack 3필드를 반영해 되쓴다(판정 pass 는 바뀌지 않는다, §3.2.2)."""
    record = dict(gates[gate])
    record["ack_by"] = (ack or {}).get("by")
    record["ack_at"] = (ack or {}).get("at")
    record["ack_reason"] = (ack or {}).get("reason")
    gates[gate] = record
    store.execute("UPDATE rr_states SET gates_json = ? WHERE snapshot_id = ?",
                  (canonical_json(gates), snapshot_id))
    return record


@router.post("/snapshots/{snapshot_id}/gates/{gate}/ack")
def post_gate_ack(snapshot_id: str, gate: str, body: GateAckBody,
                  ident: identity.Identity = Depends(identity.current)) -> dict:
    """fail 게이트에 사유를 적고 진행한다. ack 가 붙어도 `pass` 는 false 로 남는다(plan §3.2.2). 그 과제의 편집자 이상이 단다(plan §8.2.3
    — MB-14) — ack 행은 스냅샷 주인의 것이고 단 사람(ack_by · 감사 행위자)은 부른 사람이다."""
    actor = _require_user(ident)
    reason = (body.reason or "").strip()
    if not reason:
        raise AppError("reason_required", "ack 에는 사유가 필요합니다(≤300자).", 422)
    owner_sub = _snapshot_writer(snapshot_id, ident)
    gates, record = _gate_state(snapshot_id, gate, owner_sub)
    via = _admin_via(ident, _snapshot_project(snapshot_id))
    current_hash = state_module.gates_hash(gates)
    if body.gates_hash and body.gates_hash != current_hash:
        raise AppError("gates_hash_stale", "그 사이 게이트가 재계산됐습니다 — 다시 읽고 ack 하세요.", 409,
                       detail={"gates_hash": current_hash})
    store = get_store()
    now = now_epoch()
    with store.tx():
        store.execute(
            "INSERT INTO rr_gate_acks(snapshot_id, gate, owner_sub, diff_id, ack_by, ack_at, ack_reason,"
            " gates_hash) VALUES (?,?,?,NULL,?,?,?,?)"
            " ON CONFLICT(snapshot_id, gate) DO UPDATE SET ack_by=excluded.ack_by, ack_at=excluded.ack_at,"
            " ack_reason=excluded.ack_reason, gates_hash=excluded.gates_hash,"
            " revoked_by=NULL, revoked_at=NULL",
            (snapshot_id, gate, owner_sub, actor, now, reason, current_hash),
        )
        record = _save_gate_ack_state(store, snapshot_id, gates, gate,
                                      {"by": actor, "at": now, "reason": reason})
        # 입구 · 행위자 검증은 신원 출처에서 — MCP risk_ack_gate 는 (mcp, 0) 이다(사용자 결정 10-31 — 종전에는 둘 다 기본값 rest · 1).
        channel = AUDIT_CHANNELS.get(ident.source, "rest")
        _audit(store, actor, scope="snapshot", subject_id=snapshot_id, action="gate.ack",
               after={"gate": gate, "gates_hash": current_hash}, reason=reason, channel=channel,
               actor_verified=channel != "mcp", via=via)
    return {"gate": gate, "ack_by": actor, "ack_at": now, "ack_reason": reason,
            "gates_hash": current_hash, "pass": record.get("pass")}


@router.delete("/snapshots/{snapshot_id}/gates/{gate}/ack")
def delete_gate_ack(snapshot_id: str, gate: str,
                    ident: identity.Identity = Depends(identity.current)) -> dict:
    """ack 취소 — 행을 지우지 않고 `revoked_by`·`revoked_at` 을 찍는다(plan §5.2.1 삭제 없음). 다는 것과 같은 문(편집자 이상 — MB-14)이고
    취소한 사람(revoked_by · 감사 행위자)은 부른 사람이다."""
    actor = _require_user(ident)
    gates, _ = _gate_state(snapshot_id, gate, _snapshot_writer(snapshot_id, ident))
    via = _admin_via(ident, _snapshot_project(snapshot_id))
    store = get_store()
    row = store.query_one(
        "SELECT ack_by, ack_at, revoked_at FROM rr_gate_acks WHERE snapshot_id = ? AND gate = ?",
        (snapshot_id, gate))
    if row is None or row["revoked_at"] is not None:
        raise AppError("E404", f"취소할 ack 가 없습니다 — {snapshot_id}/{gate}.", 404)
    now = now_epoch()
    with store.tx():
        store.execute(
            "UPDATE rr_gate_acks SET revoked_by = ?, revoked_at = ? WHERE snapshot_id = ? AND gate = ?",
            (actor, now, snapshot_id, gate))
        record = _save_gate_ack_state(store, snapshot_id, gates, gate, None)
        _audit(store, actor, scope="snapshot", subject_id=snapshot_id, action="gate.ack",
               before={"gate": gate, "ack_by": row["ack_by"]}, after={"gate": gate, "revoked": True}, via=via)
    return {"gate": gate, "ack_by": None, "ack_at": None, "ack_reason": None,
            "gates_hash": state_module.gates_hash(gates), "pass": record.get("pass"),
            "revoked_by": actor, "revoked_at": now}


# ================================================================ same-as·원장
@router.get("/sameas")
def get_sameas(base: str = Query(...), target: str = Query(...),
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """SameAsResolver 표(§2.6.4) — 자동 매칭·pending·conflict 를 사람이 볼 행으로 준다.

    두 스냅샷을 다 읽는 사람(각 스냅샷 과제의 구성원 — MB-1)이 연다. 쌍 원장은 대상 스냅샷 주인의 것으로 읽는다(주인의 길은 그대로 — 두
    스냅샷 다 부른 사람의 것이다)."""
    email = _require_user(ident)
    _snapshot_row(base, _snapshot_reader(base, email, admin=_admin_reader(ident)))
    owner_sub = _snapshot_reader(target, email, admin=_admin_reader(ident))
    _snapshot_row(target, owner_sub)
    store = get_store()
    base_ir = ir_builder.load_ir(store, base)
    target_ir = ir_builder.load_ir(store, target)
    pair_key = "|".join(sorted([str(base_ir.get("project_id") or ""), str(target_ir.get("project_id") or "")]))
    links = sameas.resolve(
        list(base_ir.get("nodes") or []), list(target_ir.get("nodes") or []),
        list(base_ir.get("edges") or []), list(target_ir.get("edges") or []),
        "pair", sameas.load_ledger(store, "pair", pair_key, owner_sub),
    )
    rows = sameas.review_rows(links, list(base_ir.get("nodes") or []), list(target_ir.get("nodes") or []))
    # G2 는 스냅샷 상태(GET /snapshots/{id}?part=state)와 같은 레코드다 — 지금 살아 있는 ack 를 얹는다(두 화면이 같은 게이트를 달리 말하지 않게).
    target_state = state_module.load_state(store, target)
    target_state = _with_live_acks(store, target, target_state) if target_state is not None else {}
    return {
        # 이 표가 원장을 읽은 열쇠 — 확정 · 거부(POST /sameas/decide, scope pair)는 이 값을 그대로 싣는다(화면이 짓지 않는다).
        "pair_key": pair_key,
        "pairs": rows,
        "pending_n": sum(1 for r in rows if r["status"] == "pending"),
        "G2": (target_state.get("gates") or {}).get("G2"),
    }


def _project_editor(project_id: str, ident: identity.Identity) -> str:
    """그 과제의 편집자 이상(관리자는 편집자 — plan §0.6)이면 과제 주인(행에 적는 owner_sub), 남 · 없는 과제는 404, 보기는 403
    role_insufficient. 부른 사람 자신의 행으로 내려가지 않는 문이다 — 남이 그 과제의 열쇠로 쓴 줄을 제 행으로 받지 않는다."""
    email = _require_user(ident)
    row = get_store().query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (project_id,))
    if row is None:
        raise AppError("E404", f"과제({project_id}) 를 찾을 수 없습니다.", 404)
    if row["owner_sub"] != email and not _is_admin(ident):
        require_role(project_id, email, "editor")
    _note_admin_write(ident, project_id)
    return str(row["owner_sub"])


def _decision_owner(item: Any, ident: identity.Identity) -> tuple[str, str | None]:
    """대응 결정 한 줄을 적을 원장의 주인(MB-13). confirm · reject 의 intra · pair 는 pair_key 의 과제(intra 는 그 과제 하나, pair 는 정렬한
    두 과제 둘 다)의 주인 · 편집자만 한다 — pair 결정은 두 과제의 노드를 잇고 두 과제 사이 비교의 대응이 되므로(plan §2.6.1 · §2.6.2) 한쪽만의
    편집자는 남이다. 행은 그 과제 주인의 원장에 선다(그 주인의 대응표 · 비교 · 동결이 읽는다). 두 과제의 주인이 다르면 한 원장에 적을 수 없어
    422 다. global 과 키 원장 결정(merge_key · rename_key · confirm_key · unmerge_key · revoke_iface_alias)은 과제가 아니라 부른 사람의 원장이다
    (RD-11 그대로) — 어휘 밖도 부른 사람으로 넘겨 record_decision 이 거절한다.

    (주인, 관리자 표시) 다 — 그 과제(pair 는 둘 가운데 하나라도)의 편집자가 아닌 관리자가 우회로 든 결정이면 "admin"(`_admin_via` — 그 결정의
    키 전파 감사 행에 싣는다, 사용자 결정 11-01). 부른 사람의 원장 결정은 우회가 없어 늘 None 이다."""
    email = _require_user(ident)
    if not isinstance(item, dict) or item.get("decision") not in ("confirm", "reject") or item.get("scope") not in ("intra", "pair"):
        return email, None
    pair_key = str(item.get("pair_key") or "")
    if not pair_key:
        return email, None                             # record_decision 이 400 'pair_key 가 필요합니다' 로 거절한다
    projects = pair_key.split("|") if item["scope"] == "pair" else [pair_key]
    if (item["scope"] == "pair" and (len(projects) != 2 or not all(projects))) or (item["scope"] == "intra" and "|" in pair_key):
        raise AppError("E100", "pair_key 는 intra 면 과제 id 하나, pair 면 정렬한 두 과제 id 를 '|' 로 이은 것이다.", 400)
    owners = {_project_editor(project_id, ident) for project_id in dict.fromkeys(projects)}
    if len(owners) != 1:
        raise AppError("pair_owners_differ", "두 과제의 주인이 달라 대응 결정을 한 원장에 적을 수 없다.", 422)
    return owners.pop(), ADMIN_VIA if any(_admin_via(ident, project_id) for project_id in dict.fromkeys(projects)) else None


@router.post("/sameas/decide")
def post_sameas_decide(body: list[dict], ident: identity.Identity = Depends(identity.current)) -> dict:
    """same-as 확정과 ckey 원장 조작을 한 배열로 받는다(§2.6.2 7단계·§2.7.3).

    대응 결정(confirm · reject)은 pair_key 의 과제의 주인 · 편집자만 하고 그 과제 주인의 원장 행으로 적는다(사용자 결정 10-31 '주인 · 편집자만,
    주인으로 지킨다' — `_decision_owner`). 결정한 사람은 decided_by · 키 전파 감사의 행위자이고 키 전파는 행의 주인으로 돈다. 그 자리에 이미
    다른 사람의 행이 있으면 덮지 않고 409 다(sameas.record_decision)."""
    email = _require_user(ident)
    store = get_store()
    # 키 전파의 감사 행(rekey)의 입구 · 행위자 검증 — MCP risk_decide_sameas 는 mcp · 0 이다(사용자 결정 10-31).
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    # 문 판정(항목마다 그 과제의 주인 · 편집자)은 트랜잭션 앞에서 다 한다 — 거절되면 아무 결정도 쓰지 않는 것은 종전과 같고, 관리자 우회로 지난
    # 문의 관리자 쓰기 줄은 뒤 항목의 거절이 되돌리지 않는다(다른 쓰기 문과 같이 문을 지난 것이 접근이다, AA-8).
    owners = [_decision_owner(item, ident) for item in body]
    # 배열은 한 트랜잭션이다 — 3번째 항목이 404 인데 앞 두 결정만 커밋되는 반쪽 적용을 막는다(내부 tx 는 합류한다).
    with store.tx():
        results = [sameas.record_decision(store, item, owner_sub=owner_sub, decided_by=email, channel=channel,
                                          actor_verified=channel != "mcp", via=via)
                   for item, (owner_sub, via) in zip(body, owners)]
    return {"updated": len(results), "results": results, "G2": None}


@router.get("/part-keys/{ckey}")
def get_part_key(ckey: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """정규 키 원장 한 행(plan §2.7.3 키 대장) — {ckey, status, merged_into, display_name, aliases[], decided_by, decided_at, mine}."""
    return part_key_payload(ckey, _require_user(ident), admin=_admin_reader(ident))


def part_key_payload(ckey: str, email: str, *, admin: AdminRead | None = None) -> dict:
    """`GET /part-keys/{ckey}` 본체 — 키의 지금 상태(병합됐는가 · 붙은 이름 · 누가 언제 정했나)와 별칭.

    원장 행은 주인(owner_sub — 그 키를 처음 적립한 과제 주인)의 것이다. 주인은 다 보고, 그 키가 든 과제(행의 첫 과제 · 별칭의 과제)의
    구성원(보기 이상)은 자기가 구성원인 과제의 별칭만 본다 — 주인의 다른 과제 이름 · 부품 이름을 흘리지 않는다. 같은 ckey 를 남의
    스냅샷 노드가 달고 있어도(ckey 는 이름 · 크기 · 재질의 해시라 사람 사이에 겹친다) 그 노드의 과제로는 열지 않는다 — 남의 원장 행이다.
    별칭 열은 목록이거나 자동 승계 제안을 품은 객체(`{items, merged_candidates}` — sameas.inherit_ckeys)라 둘 다 목록으로 편다.
    남과 없는 키는 같은 404 다(남 숨김). `mine` 은 그 행이 부른 사람의 원장 행인가다 — 키 결정(sameas.record_decision)은 주인의
    행만 고치고 유효 키 해석(resolve_ckey)도 주인의 행만 따르므로, false 면 이 행의 병합 · 이름은 부른 사람의 키 상태가 아니고 그 사람의
    결정은 404 다(구성원 · 이양받은 새 주인 — 원장 행은 처음 적립한 사람에게 남는다). 화면은 그때 결정을 잠근다. 관리자는 전 과제의 별칭을
    보고 구성원이 아닌 과제마다 열람 줄을 남긴다(`_note_admin_read`)."""
    row = get_store().query_one(
        "SELECT ckey, owner_sub, status, merged_into, display_name, aliases_json, first_project_id, decided_by, decided_at"
        " FROM rr_part_keys WHERE ckey = ?", (ckey,))
    missing = AppError("E404", f"정규 키를 찾을 수 없습니다 — {ckey}.", 404)
    if row is None:
        raise missing
    try:
        raw = json.loads(row["aliases_json"]) if row["aliases_json"] else []
    except (TypeError, ValueError):
        raw = []
    items = raw.get("items") if isinstance(raw, dict) else raw
    aliases = [a for a in (items if isinstance(items, list) else []) if isinstance(a, dict)]
    if row["owner_sub"] != email:
        projects = {str(p) for p in (row["first_project_id"], *(a.get("project_id") for a in aliases)) if p}
        mine = {p for p in projects if admin or project_role(p, email) is not None}     # 관리자는 전 과제(OI-5)
        if not mine:
            raise missing
        aliases = [a for a in aliases if a.get("project_id") in mine]
        _note_admin_reads(admin, mine)
    return {"ckey": row["ckey"], "status": row["status"], "merged_into": row["merged_into"],
            "display_name": row["display_name"], "aliases": aliases, "decided_by": row["decided_by"],
            "decided_at": row["decided_at"], "mine": row["owner_sub"] == email}


# ================================================================ diff
class DiffBody(BaseModel):
    base_snapshot_id: str
    target_snapshot_id: str


def _diff_pair_owner(base_snapshot_id: str, target_snapshot_id: str, ident: identity.Identity) -> str:
    """비교를 만들 owner_sub(MB-14) — 두 스냅샷 과제의 편집자 이상이면 그 과제 주인이다. 두 스냅샷의 주인이 다르면(두 사람의 과제를 다 편집한다)
    한 비교 행으로 만들 수 없어 422 pair_owners_differ 다. 한쪽이라도 쓸 수 없는(남 · 없는) 스냅샷이면 부른 사람으로 내려가 diff 모듈이 오늘과
    같은 없는 스냅샷 404 를 낸다."""
    email = _require_user(ident)
    store = get_store()
    owners = []
    for snapshot_id in (base_snapshot_id, target_snapshot_id):
        owner = _snapshot_writer(snapshot_id, ident)
        row = store.query_one("SELECT owner_sub FROM rr_snapshots WHERE id = ?", (snapshot_id,))
        if row is None or row["owner_sub"] != owner:
            return email
        owners.append(owner)
    if owners[0] != owners[1]:
        raise AppError("pair_owners_differ", "두 스냅샷의 주인이 달라 한 비교로 만들 수 없다.", 422)
    return owners[0]


@router.post("/diffs")
def create_diff(body: DiffBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """3층 diff 생성. G6 차단은 409, 같은 쌍이 이미 있으면 저장된 것을 그대로 돌려준다. 두 스냅샷 과제의 편집자 이상이 만들고(MB-14) 비교
    행은 그 과제 주인의 것이다."""
    owner_sub = _diff_pair_owner(body.base_snapshot_id, body.target_snapshot_id, ident)
    result = diff_module.create_diff(get_store(), body.base_snapshot_id, body.target_snapshot_id,
                                     owner_sub=owner_sub)
    return {"diff_id": result["diff_id"], "counts": result.get("stats") or {},
            "comparability": result.get("comparability") or {}}


DIFF_PARTS = ("diff", "summary", "events", "lines")


def diff_part(diff_id: str, part: str, *, owner_sub: str | None = None, limit: int | None = None,
              offset: int = 0, change_kind: str | None = None, q: str | None = None) -> dict:
    """`GET /api/diffs/{id}?part=` 본체 — MCP `risk_get_diff` 와 같은 함수.

    `lines` 는 브리프 E2 와 같은 줄을 같은 순서로 준다(`brief.diff_lines` — 거름 `change_kind`·`q`). `events` 는 `limit` 을
    주면 그만큼만 주되 `total`·`next_offset` 으로 나머지를 가리킨다 — 종전에는 상한 뒤를 받을 길이 없었다.
    """
    if part not in DIFF_PARTS:
        raise AppError("E100", f"part 는 {list(DIFF_PARTS)} 중 하나여야 합니다 — {part!r}.", 422)
    # owner_sub 를 행에서 되읽어 되먹이지 않는다 — 그 우회는 소유권 검사를 통째로 무력화한다.
    if part == "lines":
        return brief_module.diff_lines(get_store(), diff_id, owner_sub=owner_sub or "", change_kind=change_kind,
                                       q=q, offset=offset, limit=limit)
    payload = diff_module.get_diff(get_store(), diff_id, owner_sub=owner_sub or "", part=part)
    if part == "events" and (limit is not None or offset):
        events = payload.get("events") or []
        start = max(0, int(offset or 0))
        page = events[start:] if limit is None else events[start:start + max(0, int(limit))]
        payload = {**payload, "events": page, "truncated": start + len(page) < len(events),
                   "total": len(events), "offset": start}
        if payload["truncated"]:
            payload["next_offset"] = start + len(page)
    return payload


# 목록 경로 3종(정본 §8.2.4 RiskHomePage '상단 탭 과제/비교(diff 목록)/타깃/보고서').
# 이 셋이 없어서 첫 화면 탭 3개가 '목록 경로가 아직 없습니다' 였다 — 앱이 "여기 무엇이 있는지" 를
# 보여 줄 방법이 없었다. 항목 경로(`/diffs/{id}` 등)만 있고 컬렉션 경로가 없던 자리다.
# 무거운 본문(diff_json·summary_text)은 싣지 않는다 — 목록은 고르기 위한 것이고 전문은 항목 경로가 준다.
LIST_LIMIT_DEFAULT, LIST_LIMIT_MAX = 50, 200


def _list_window(limit: int, offset: int) -> tuple[int, int]:
    """목록 창 — 상한을 넘기면 자르고, 음수는 0 으로 접는다(요청이 DB 를 통째로 끌지 않게)."""
    return max(1, min(int(limit), LIST_LIMIT_MAX)), max(0, int(offset))


@router.get("/diffs")
def list_diffs(project_id: str | None = None, limit: int = LIST_LIMIT_DEFAULT, offset: int = 0,
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """비교 목록 — 최신순. `project_id` 는 base·target 어느 쪽이든 그 과제가 걸린 diff 를 고른다.

    제 비교 ∪ 두 과제를 다 읽는 비교(구성원 — MB-1, 행 주인은 두 과제 가운데 하나의 주인 — `_diff_reader` 와 같은 규칙)다."""
    email = _require_user(ident)
    take, skip = _list_window(limit, offset)
    store = get_store()
    where = [f"(owner_sub = ? OR (base_project_id IN ({_READABLE_PROJECTS_SQL})"
             f" AND target_project_id IN ({_READABLE_PROJECTS_SQL}) AND owner_sub IN (SELECT p.owner_sub FROM rr_projects p"
             " WHERE p.id IN (rr_diffs.base_project_id, rr_diffs.target_project_id))))"]
    params: list[Any] = [email, email, email, email, email]
    if project_id:
        where.append("(base_project_id = ? OR target_project_id = ?)")
        params += [project_id, project_id]
    clause = " AND ".join(where)
    total = store.query_one(f"SELECT COUNT(*) AS n FROM rr_diffs WHERE {clause}", tuple(params))["n"]
    rows = store.query(
        "SELECT id, base_snapshot_id, target_snapshot_id, base_project_id, target_project_id, pair_kind,"
        " diff_version, summary_status, stats_json, comparability_json, gates_json, diff_hash, created_at"
        f" FROM rr_diffs WHERE {clause} ORDER BY created_at DESC, id LIMIT ? OFFSET ?",
        (*params, take, skip))
    diffs = []
    for row in rows:
        item = dict(row)
        item["stats"] = _loads(item.pop("stats_json"), {})
        # 비교 가능성·게이트는 '이 diff 를 믿어도 되나' 의 판정이라 목록에서 바로 보여야 한다(§3.3.6·§2.12).
        item["comparability"] = _loads(item.pop("comparability_json"), {})
        gates = _loads(item.pop("gates_json"), {}) or {}
        item["blocked"] = state_module.is_blocked(gates)
        item["gates_failed"] = sorted(k for k, v in gates.items() if v.get("pass") is False)
        diffs.append(item)
    return {"diffs": diffs, "total": int(total or 0), "limit": take, "offset": skip}


@router.get("/targets")
def list_targets(project_id: str | None = None, include_superseded: bool = False,
                 limit: int = LIST_LIMIT_DEFAULT, offset: int = 0,
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """타깃 목록 — 최신순. 기본은 살아 있는 타깃만이다(§4.8 로 닫힌 것은 `include_superseded` 로 본다). 제 타깃 ∪ 구성원 과제의 타깃
    (그 과제 주인의 행 — MB-1)이다."""
    email = _require_user(ident)
    take, skip = _list_window(limit, offset)
    store = get_store()
    where = [f"(owner_sub = ? OR {_member_row_sql('rr_targets')})"]
    params: list[Any] = [email, email]
    if project_id:
        where.append("project_id = ?")
        params.append(project_id)
    if not include_superseded:
        where.append("superseded_by IS NULL")
    clause = " AND ".join(where)
    total = store.query_one(f"SELECT COUNT(*) AS n FROM rr_targets WHERE {clause}", tuple(params))["n"]
    rows = store.query(
        "SELECT target_key, kind, ref_id, project_id, base_project_id, ir_hash, level, close_level,"
        " verdict_candidate, verdict_final, superseded_by, report_ids_json, roster_frozen_at, flow,"
        " created_at, updated_at, external_sync_json"
        f" FROM rr_targets WHERE {clause} ORDER BY created_at DESC, target_key LIMIT ? OFFSET ?",
        (*params, take, skip))
    targets = []
    for row in rows:
        item = dict(row)
        item["report_ids"] = _loads(item.pop("report_ids_json"), [])
        item["external_sync"] = ra_client.sync_summary(ra_client.parse_external_sync(item.pop("external_sync_json")))
        # 진행판 요약 — 목록에서 '얼마나 됐나' 가 보이지 않으면 사람이 타깃마다 들어가 봐야 한다.
        summary = planner.coverage_summary(store, item["target_key"])
        item["roster_size"] = summary["roster_size"]
        item["coverage_pct"] = (round(100.0 * summary["terminal_n"] / summary["roster_size"], 1)
                                if summary["roster_size"] else None)
        targets.append(item)
    return {"targets": targets, "total": int(total or 0), "limit": take, "offset": skip}


@router.get("/reports")
def list_reports(project_id: str | None = None, limit: int = LIST_LIMIT_DEFAULT, offset: int = 0,
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """보고서 목록 — 앱은 보고서를 소유하지 않는다(§5.3 외부 투영). RA `rpt:` 포인터를 타깃에서 모은다.

    그래서 이 목록은 '어느 타깃이 어떤 보고서를 냈나' 이고, 전문은 RA 가 갖는다 — 앱이 사본을 두지 않는다.
    보고서를 낸 적 없는 타깃은 빠진다(빈 줄로 목록을 채우지 않는다). 타깃은 타깃 목록과 같은 범위다(제 것 ∪ 구성원 과제 — MB-1).
    """
    email = _require_user(ident)
    take, skip = _list_window(limit, offset)
    store = get_store()
    where = [f"(owner_sub = ? OR {_member_row_sql('rr_targets')})", "report_ids_json IS NOT NULL", "report_ids_json <> '[]'"]
    params: list[Any] = [email, email]
    if project_id:
        where.append("project_id = ?")
        params.append(project_id)
    clause = " AND ".join(where)
    rows = store.query(
        "SELECT target_key, kind, project_id, level, verdict_final, report_ids_json, external_sync_json,"
        " updated_at FROM rr_targets"
        f" WHERE {clause} ORDER BY updated_at DESC, target_key", tuple(params))
    reports: list[dict] = []
    for row in rows:
        sync = _loads(row["external_sync_json"], {}) or {}
        for report_id in _loads(row["report_ids_json"], []) or []:
            reports.append({
                "report_id": str(report_id),
                "ref": f"rpt:{report_id}",
                "target_key": row["target_key"], "kind": row["kind"], "project_id": row["project_id"],
                "level": row["level"], "verdict_final": row["verdict_final"],
                # RA 반영 상태 — '앱에는 있는데 RA 에 아직 안 올라간' 보고서를 구분한다(§5.5.3).
                "ra_state": (sync.get("ra") or {}).get("state"),
                "updated_at": row["updated_at"],
            })
    return {"reports": reports[skip:skip + take], "total": len(reports), "limit": take, "offset": skip}


@router.get("/diffs/{diff_id}")
def get_diff(diff_id: str, part: str = "diff", change_kind: str | None = None, q: str | None = None,
             offset: int = 0, limit: int | None = None,
             ident: identity.Identity = Depends(identity.current)) -> dict:
    """비교 조회 — 두 과제를 다 읽는 사람(구성원 — MB-1)이 연다(`_diff_reader`)."""
    return diff_part(diff_id, part, owner_sub=_diff_reader(diff_id, _require_user(ident), admin=_admin_reader(ident)), change_kind=change_kind, q=q,
                     offset=offset, limit=limit)


@router.get("/precedents")
def get_precedents(diff_id: str = Query(...), ident: identity.Identity = Depends(identity.current)) -> dict:
    """선례 패널(§5.7) — rr_delta_priors 수치와 같은 subject 의 등록부 행. 그 비교를 읽는 구성원(MB-1)에게는 다른 과제의 행을 주인과 그
    사람 둘 다 읽는 과제의 것만 싣는다(MCP risk_get_precedents 와 같은 규칙, D46). 주인의 답은 그대로다."""
    email = _require_user(ident)
    admin = _admin_reader(ident)
    owner_sub = _diff_reader(diff_id, email, admin=admin)
    store = get_store()
    # 관리자는 전 과제를 읽는다(OI-5) — 다른 과제의 행을 그 사람이 읽는 과제로 좁히지 않고 주인의 답이다. 그렇게 실린 다른 과제는 우회로 본
    # 것이라 과제마다 열람 줄을 남긴다(구성원인 과제는 남지 않는다 — 사용자 결정 11-01).
    out = brief_module.precedents(store, diff_id, owner_sub=owner_sub,
                                  caller_projects=None if owner_sub == email or admin else readable_project_ids(email))
    if admin and owner_sub != email:
        _note_admin_reads(admin, _target_projects(store, [c["target_key"] for c in out["clusters"]]))
    return out


def _target_projects(store: Any, target_keys: Sequence[str]) -> set[str]:
    """대상 열쇠들의 과제."""
    keys = sorted({str(k) for k in target_keys if k})
    if not keys:
        return set()
    marks = ",".join("?" * len(keys))
    return {str(r["project_id"]) for r in store.query(f"SELECT project_id FROM rr_targets WHERE target_key IN ({marks})", keys)
            if r["project_id"]}


# ================================================================ 타깃·로스터
def _ecad_absent(snapshot: dict) -> bool:
    """ECAD 부재 판정은 IR 이 계산한 missing.ecad_absent 다.

    kinds_json 으로 볼 수 없다 — capture_all 이 요청 kinds 와 무관하게 ecad 스텁 소스를 언제나 실어
    kinds_json 에는 'ecad' 가 늘 들어 있다(그때 missing.ecad_absent 는 True 다).
    """
    return bool(_loads(snapshot.get("missing_json"), {}).get("ecad_absent", True))


def _ecad_absent_for_target(store: Any, target: dict) -> bool:
    """ECAD 가 없는 것으로 볼 타깃인가 — 참이면 ECAD 의존 영역(HWAXRISK_ECAD_DOMAINS) 전부가, 거짓이면(보드가 실린 스냅샷 타깃) 이
    단계가 아직 싣지 않는 넷 · 배치에 기대는 영역만 deferred · 입력 결손이다(`_ecad_gaps` — 1단계는 pwr · rf, 사용자 결정 10-31).
    스냅샷 타깃은 그 스냅샷의 missing.ecad_absent(못 찾으면 부재)다.

    diff 타깃은 ECAD 1단계 동안 늘 참이다(포털 docs/design-risk-review/ecad-1031 ER-05). 1단계 쌍 비교는 ECAD 노드를 refdes · 층
    이름으로 맞춰 추가 · 삭제만 보고 칸 변화(층 두께 · 재료 · 품번 · 패키지 · 핀 수 · 높이)를 싣지 않는다 — 그 비교를 받은 ECAD
    좌석이 '회로 변경 없음' 으로 읽지 않게 한다. 대상의 결측 블록이 까닭을 싣는다(units._target_missing). 비교가 ECAD 칸을 보게
    되면 이 분기를 걷는다.
    """
    if target["kind"] == "diff":
        return True
    row = store.query_one("SELECT missing_json FROM rr_snapshots WHERE id = ?", (target["ref_id"],))
    return True if row is None else _ecad_absent(dict(row))


def _ecad_gaps(ecad_absent: bool) -> dict[str, str]:
    """로스터를 고정할 때의 ECAD 입력 결손 — ECAD 의존 영역 → 사유(planner.ecad_input_gaps). ECAD 가 없으면 여섯 다 ecad_absent, 보드가
    실린 1단계 대상이면 넷 · 배치 의존 영역만 ecad_nets_deferred 다(단계 스위치 adapters/ecad.STAGE)."""
    return planner.ecad_input_gaps(config.settings.risk_ecad_domains, ecad_absent=ecad_absent)


class TargetBody(BaseModel):
    kind: str
    ref_id: str
    consent: bool = False
    # 로스터 원천 — `list_agents`+`recommend_agents` 결과를 호출자가 실어 준다(planner.freeze_roster 계약).
    agents: list[dict] | None = None
    # 심사 방식(D-24) — panels(영역을 섞은 패널 3라운드, 기본) | cells(전문가별 카드 대조, 재설계 M2). cells 는 검토 단위가 서야
    # 그 방식으로 열리고, 안 서면 panels 로 열며 까닭을 flow_fallback 에 싣는다(PLAN 4절 '흐름 결정').
    flow: Literal["panels", "cells"] = "panels"


def _supersede_previous_target(store: Any, *, project_id: str, new_target_key: str,
                              new_snapshot_id: str, owner_sub: str, now: int) -> dict:
    """새 타깃 T′ 가 생기면 옛 타깃 T 를 닫고 무엇을 승계할지 정한다(plan §4.8 1·3·4·5).

    **`changed_ckeys` 를 모를 때 빈 집합으로 진행하지 않는다.** 빈 집합은 '아무것도 안 바뀌었다' 와 같아서
    등록부는 stale 0건, 좌석은 전원 carried 가 된다 — 재검증 없이 통과시키는 쪽이므로 '없는 리스크' 다.
    두 스냅샷 사이 diff 가 없으면 1단계(닫기)만 하고 3·4·5 는 건너뛰며 그 사실을 응답에 남긴다.
    정본은 "있으면 재사용, 없으면 생성" 이라 하지만 타깃 생성이 diff 를 부수효과로 만들면 게이트 차단·
    비교 불가로 409 가 날 수 있어 **재사용만** 한다(생성은 사람이 `POST /diffs` 로 한다).

    ckey 비교는 전부 `resolve_ckey`(§5.9.1 merged_into 끝까지)를 거친 유효 ckey 다 — 안 거치면 자동 승계로
    병합된 키가 한쪽에서만 맞아 stale·carried 판정이 '어느 스냅샷 키로 계산했는지' 에 따라 갈린다.
    """
    prev = store.query_one(
        "SELECT target_key, kind, ref_id FROM rr_targets WHERE project_id = ? AND target_key <> ?"
        " AND superseded_by IS NULL AND owner_sub = ? ORDER BY created_at DESC, target_key LIMIT 1",
        (project_id, new_target_key, owner_sub))
    if prev is None:
        return {"previous_target_key": None}
    prev_key = str(prev["target_key"])
    store.execute("UPDATE rr_targets SET superseded_by = ?, updated_at = ? WHERE target_key = ?",
                  (new_target_key, now, prev_key))
    out: dict = {"previous_target_key": prev_key, "changed_ckeys": None}

    prev_snapshot = str(prev["ref_id"]) if prev["kind"] == "snap" else _diff_target_snapshot(store, prev["ref_id"])
    diff_row = store.query_one(
        "SELECT id FROM rr_diffs WHERE base_snapshot_id = ? AND target_snapshot_id = ? AND owner_sub = ?"
        " ORDER BY created_at DESC LIMIT 1", (prev_snapshot, new_snapshot_id, owner_sub)) if prev_snapshot else None
    if diff_row is None:
        out["skipped"] = "diff_absent"
        return out

    def resolve(ckey: str) -> str:
        return sameas.resolve_ckey(store, ckey, owner_sub)

    diff_obj = diff_module.get_diff(store, str(diff_row["id"]), owner_sub=owner_sub, part="diff")
    changed = diff_module.changed_ckeys(diff_obj, resolve)
    out["changed_ckeys"] = len(changed)
    out["registry"] = registry_module.invalidate(store, prev_key, new_target_key, changed,
                                                resolve_ckey=resolve)
    # 좌석 carried — 인용 ckey 는 좌석 의견 본문(`cited_ckeys`)에 이미 있다(§6.8.2 네 조건의 입력). 카드 대조 검토의 의견 행
    # (panel_id = review_id, 회차 500 대역)은 읽지 않는다 — 패널 대상에 얹은 검토가 다음 리비전의 좌석 승계를 바꾸면 두 방식의
    # 비교 도중 패널 쪽 원장이 바뀐다(M2.md 5절 #20 · D-24, R3B-9).
    cited: dict[str, list[str]] = {}
    for row in store.query(
            "SELECT agent_key, opinion_json FROM rr_seat_opinions WHERE target_key = ?"
            " AND panel_id NOT IN (SELECT review_id FROM rr_expert_reports WHERE target_key = ?)", (prev_key, prev_key)):
        keys = _loads(row["opinion_json"], {}).get("cited_ckeys") or []
        # 의견에 적힌 키는 그때의 키다 — 그 뒤 병합(merged_into)됐으면 changed 와 같은 유효 ckey 로 풀어야 맞는다(§4.8 2).
        cited.setdefault(str(row["agent_key"]), []).extend(resolve(str(k)) for k in keys)
    out["carried"] = planner.apply_carry_over(store, new_target_key, prev_key, cited_ckeys=cited,
                                              changed_ckeys=changed)
    # §4.8 5 — 성격 행은 과제 단위라 옮기지 않고, 인용 ckey 가 변경에 들면 재확인 표기만 남긴다.
    out["character_needs_review"] = _flag_character_needs_review(store, project_id, set(changed), now, resolve=resolve)
    return out


def _diff_target_snapshot(store: Any, diff_id: Any) -> str | None:
    row = store.query_one("SELECT target_snapshot_id FROM rr_diffs WHERE id = ?", (diff_id,))
    return str(row["target_snapshot_id"]) if row else None


def _flag_character_needs_review(store: Any, project_id: str, changed: set[str], now: int, *, resolve) -> int:
    """성격 서술의 인용 ckey 가 바뀐 주체에 들면 `needs_review=1`(plan §4.8 5).

    status 는 건드리지 않는다 — confirmed 를 코드가 내리지 않는다(사람만 바꾼다). 인용 ckey 는 `resolve` 로 유효 ckey 로
    풀어 `changed`(이미 유효 ckey)와 대조한다(§4.8 2) — 필수 인자다, 빠뜨리면 병합된 옛 키를 인용한 행이 조용히 빠진다.
    """
    flagged = 0
    for row in store.query(
            "SELECT id, cites_json FROM rr_character WHERE project_id = ? AND needs_review = 0", (project_id,)):
        keys = {resolve(str((c or {}).get("ckey"))) for c in _loads(row["cites_json"], []) if isinstance(c, dict)}
        if keys & changed:
            store.execute("UPDATE rr_character SET needs_review = 1, updated_at = ? WHERE id = ?",
                          (now, row["id"]))
            flagged += 1
    return flagged


@router.post("/targets")
def create_target(body: TargetBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """심사 타깃 1건. principal_json 은 신원 스냅샷일 뿐 러너가 이것으로 PAT 를 발급하지 않는다(§6.7 3단계).

    그 과제의 편집자 이상이 연다(plan §0.6 '타깃' — MB-14). 대상 · 명단 · 단위 행은 과제 주인의 것이고(명단 조회 자격도 대상 주인의 것 —
    `_roster_report`), 연 사람은 principal_json · 단위 빌드의 built_by 다. 비교 대상은 그 비교를 읽고(두 과제) 대상 과제의 편집자 이상이며
    비교 행이 대상 과제 주인의 것이어야 연다."""
    actor = _require_user(ident)
    if body.kind not in ("snap", "diff"):
        raise AppError("E100", f"kind 는 snap|diff 여야 합니다 — {body.kind!r}.", 422)
    if body.consent is not True:
        raise AppError("E100", "consent:true 가 필요합니다.", 422)
    if body.flow == "cells":
        require_review_enabled()
    store = get_store()
    blocked_snapshots: list[str] = []
    if body.kind == "snap":
        owner_sub = _snapshot_writer(body.ref_id, ident)
        snapshot = _snapshot_row(body.ref_id, owner_sub)
        project_id, base_project_id, ir_hash = snapshot["project_id"], None, snapshot["ir_hash"]
        ecad_absent = _ecad_absent(snapshot)
        blocked_snapshots = [body.ref_id]
    else:
        row = store.query_one(
            "SELECT id, owner_sub, base_snapshot_id, target_snapshot_id, base_project_id, target_project_id"
            " FROM rr_diffs WHERE id = ?", (body.ref_id,))
        owner_sub = actor
        if row is not None and row["owner_sub"] != actor and _diff_reader(body.ref_id, actor,
                                                                           admin=_admin_reader(ident)) == row["owner_sub"]:
            owner_sub = _writer(row["owner_sub"], row["target_project_id"], ident)
        if row is None or row["owner_sub"] != owner_sub:
            raise AppError("E404", f"diff 를 찾을 수 없습니다 — {body.ref_id}.", 404)
        snapshot = _snapshot_row(row["target_snapshot_id"], owner_sub)
        project_id, base_project_id, ir_hash = row["target_project_id"], row["base_project_id"], snapshot["ir_hash"]
        # 1단계 쌍 비교는 ECAD 칸을 견주지 않는다 — ECAD 의존 영역은 deferred 다(_ecad_absent_for_target).
        ecad_absent = True
        blocked_snapshots = [row["base_snapshot_id"], row["target_snapshot_id"]]

    # G6(unit_scale) 차단 스냅샷 위에는 타깃을 열지 않는다(plan §3.2.2 G6 effect — diff 409 와 같은 형식).
    gates: dict = {}
    reasons: list[str] = []
    for role, sid in zip(("base", "target") if body.kind == "diff" else ("target",), blocked_snapshots):
        state = store.query_one(
            "SELECT blocked, gates_json FROM rr_states WHERE snapshot_id = ?", (sid,))
        if state is None:
            continue
        gate_map = _loads(state["gates_json"], {}) or {}
        reason = state_module.blocked_reason(gate_map)
        if reason is None and not state["blocked"]:
            continue
        gates[role] = gate_map.get("G6")
        reasons.append(reason or "unit_mismatch")
    if gates:
        reason = "unit_mismatch" if "unit_mismatch" in reasons else reasons[0]
        raise AppError("gate_blocked", f"게이트 G6 로 차단된 스냅샷입니다(reason={reason}).", 409,
                       detail={"gates": gates, "reason": reason})

    target_key = f"{body.kind}:{body.ref_id}"
    if store.query_one("SELECT target_key FROM rr_targets WHERE target_key = ?", (target_key,)) is not None:
        raise AppError("E409", f"이미 열린 타깃입니다 — {target_key}.", 409)
    # cells 로 열면 검토 단위를 로스터 조회 앞에서 센다(읽기·계산만, ms 단위라 로스터 기한을 먹지 않는다). 단위가 서지 않으면
    # (현황 대상·IR 없음·검토 대상 0·계산 실패) 옛 흐름(panels)으로 열고 까닭을 싣는다 — 대상을 못 여는 일은 없다(W2-05).
    flow, flow_fallback, built = body.flow, None, None
    if flow == "cells":
        built = units_module.compute(store, body.kind, body.ref_id, owner_sub=owner_sub)
        if built["status"] not in units_module.OPEN_STATUSES:
            flow, flow_fallback = "panels", {"from": "cells", "reason": built["error"] or built["status"]}
    now = now_epoch()
    roster = {"roster_size": 0, "deferred": 0, "frozen_at": None}
    # 로스터 원천 — 본문 agents 가 있으면 그것이 우선이고, 없으면 게이트웨이를 조회한다(자격이 없으면 unavailable).
    # 게이트웨이 호출은 트랜잭션 밖에서 끝낸다(DB 락을 네트워크 대기 동안 잡지 않는다).
    agents: list[dict] = [dict(a) for a in (body.agents or [])]
    fetched: dict | None = None
    if not agents:
        fetched = roster_module.fetch_for_target(store, kind=body.kind, ref_id=body.ref_id,
                                                 owner_sub=owner_sub)
        agents = fetched["agents"]
    # 타깃 행과 로스터 고정은 한 트랜잭션이다 — 고정이 실패하면 roster_size 0 인 타깃만 남아 재생성이 409 로 막힌다.
    with store.tx():
        store.execute(
            "INSERT INTO rr_targets(target_key, owner_sub, kind, ref_id, project_id, base_project_id, ir_hash,"
            " principal_json, consent_at, level, close_level, external_sync_json, flow, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,'C0',?,?,?,?,?)",
            (target_key, owner_sub, body.kind, body.ref_id, project_id, base_project_id, ir_hash,
             canonical_json(ident.to_dict()), now, close_level_for(flow),
             canonical_json(ra_client.empty_sync()), flow, now, now),
        )
        if agents:
            roster = planner.freeze_roster(store, target_key, owner_sub, agents, ecad_gaps=_ecad_gaps(ecad_absent))
        # §4.8 — 옛 타깃을 닫고 승계를 정한다. 로스터 고정 **뒤**여야 carried 가 T′ 좌석 행에 앉는다.
        superseded = _supersede_previous_target(
            store, project_id=project_id, new_target_key=target_key,
            new_snapshot_id=str(snapshot["id"]), owner_sub=owner_sub, now=now)
    units_out = None
    if flow == "cells":
        # 타깃·로스터 트랜잭션이 닫힌 뒤 제 트랜잭션에서 단위를 얹는다. 던지면 아직 아무것도 안 돌았으니 옛 흐름으로 되돌리고
        # 실패한 빌드 행을 남긴다(W2-24) — 대상은 그대로 열려 있다.
        try:
            units_out = _units_opened(units_module.persist(store, target_key, owner_sub, built, built_by=actor,
                                                           reason="target_open"))
        except Exception as exc:  # noqa: BLE001
            log.exception("대상 %s 의 단위를 얹지 못해 panels 로 연다", target_key)
            flow, flow_fallback = "panels", {"from": "cells", "reason": "persist_error"}
            store.execute("UPDATE rr_targets SET flow = 'panels', close_level = ?, updated_at = ? WHERE target_key = ?",
                          (close_level_for("panels"), now_epoch(), target_key))
            failed = {**built, "status": "failed", "error": "persist_error", "error_detail": f"{type(exc).__name__}: {exc}",
                      "units": [], "unit_ids": [], "evidence": {}, "suspects": []}
            try:
                units_module.persist(store, target_key, owner_sub, failed, built_by=actor, reason="target_open")
            except Exception:  # noqa: BLE001 — 실패 기록마저 못 쓰면 로그에만 남는다(대상은 panels 로 열렸다).
                log.exception("대상 %s 의 실패한 단위 빌드 행도 쓰지 못했다", target_key)
    elif built is not None and built["status"] == "failed":
        # cells 로 열려다 단위가 안 서 panels 로 연 대상 — 실패한 빌드를 원장에 남겨 어느 까닭(불변식·현황·IR 없음·계산 실패)인지
        # 보이게 한다(RC-6, 바꾸기 길과 같다). 실패 빌드는 활성 빌드가 되지 않는다. 기록마저 못 쓰면 로그에만 남는다.
        try:
            units_module.persist(store, target_key, owner_sub, built, built_by=actor, reason="target_open")
        except Exception:  # noqa: BLE001
            log.exception("대상 %s 의 실패한 단위 빌드 행을 쓰지 못했다", target_key)
    plan = planner.tier_plan(store, target_key) if roster["roster_size"] else None
    out = {
        "target_key": target_key,
        "superseded": superseded,
        "roster_size": roster["roster_size"],
        "deferred": roster["deferred"],
        "tier_plan": plan["tiers"] if plan else None,
        "cost_estimate": plan["cost_estimate"] if plan else None,
        **_roster_report(fetched),
        "flow": flow,
    }
    if flow_fallback is not None:
        out["flow_fallback"] = flow_fallback
    if units_out is not None:
        out["units"] = units_out
    return out


def close_level_for(flow: str) -> str:
    """대상의 마감 레벨 — 카드 대조(cells) 대상은 전원(C3 — D-34, 15명·114명은 중간 점검 지점), 패널 대상은 박스 손잡이
    `HWAXRISK_DEFAULT_CLOSE_LEVEL`(기본 C2) 그대로다(재설계 M3 S3-5). 마감 레벨을 사람이 고르는 길은 없다 — 방식을 바꾸면 따라 바뀐다."""
    return "C3" if flow == "cells" else config.settings.risk_default_close_level


def require_review_enabled(cfg: Any = None) -> None:
    """새 흐름(flow='cells')의 문 — 이 박스에서 꺼져 있으면 409 review_disabled 와 켜는 자리(knobs.env)를 말한다.
    방식 바꾸기·대상 열기와 검토 잡 만들기(`review_runner.create_review_job` — 받은 설정 `cfg` 로 본다)가 같이 쓴다."""
    if not config.review_enabled(cfg):
        raise AppError("review_disabled", "카드 대조 검토(flow='cells')가 이 박스에서 꺼져 있습니다 — 데이터 디렉터리의"
                       f" knobs.env 에 HWAXRISK_REVIEW_ENABLED=1 을 적고 앱을 다시 띄웁니다({config.REVIEW_KNOB_HOME}).", 409,
                       detail={"knob": "HWAXRISK_REVIEW_ENABLED", "where": config.REVIEW_KNOB_HOME})


def _units_opened(persisted: dict) -> dict:
    """대상을 cells 로 열 때 응답에 싣는 단위 빌드 요약 — {rev, status, blocked_by, n, reviewable_n, lines_total, by_kind,
    excluded_by_reason}."""
    stats = persisted.get("stats") or {}
    return {"rev": persisted["rev"], "status": persisted["status"], "blocked_by": persisted["blocked_by"],
            "n": persisted["units_n"], "reviewable_n": persisted["reviewable_n"],
            "lines_total": stats.get("lines_total"),
            "by_kind": {k: v for k, v in (stats.get("units") or {}).items() if k in units_module.UNIT_KINDS},
            "excluded_by_reason": stats.get("excluded_by_reason") or {}}


def _roster_report(fetched: dict | None) -> dict:
    """타깃 응답에 싣는 로스터 조회 결과(`fetched` 가 None 이면 본문 agents 를 썼다).

    `roster_source` — body.agents(호출자 제공) · gateway(list_agents+recommend_agents) · unavailable(자격·게이트웨이 부재).
    `relevance_source` 가 'unavailable' 이면 추천을 못 받아 좌석 순위를 키 순서로 매긴 것이고, `domains_failed` 의
    도메인은 좌석이 통째로 없다. 순위 1번이 Tier A 대표석이고 고정된 순위는 다시 매기지 않는다 — 종전 응답은
    `roster_source` 뿐이라, 조회가 반쯤 실패한 채 열린 타깃이 온전한 것과 똑같이 보였다.
    `roster_notice` 는 조회가 기한(HWAXRISK_ROSTER_DEADLINE_S)을 넘겼을 때만 있다. `roster_credential` 은 게이트웨이에 물은
    자격이다 — user(타깃 owner 의 포털 PAT) · service(서비스 PAT — 사람 자격이 없어 내려갔다) · None(묻지 못했다, U-3).
    """
    if fetched is None:
        return {"roster_source": roster_module.SOURCE_BODY, "relevance_source": roster_module.SOURCE_BODY,
                "domains_failed": []}
    out = {"roster_source": fetched["source"], "relevance_source": fetched["relevance_source"],
           "domains_failed": list(fetched["domains_failed"]), "roster_credential": fetched.get("credential")}
    if fetched.get("notice"):
        out["roster_notice"] = fetched["notice"]
    return out


class RosterBody(BaseModel):
    agents: list[dict] = Field(default_factory=list)


@router.post("/targets/{target_key}/refresh_roster")
def refresh_roster(target_key: str, body: RosterBody = RosterBody(),
                   ident: identity.Identity = Depends(identity.current)) -> dict:
    """`list_agents` 에 새로 생긴 키만 pending 으로 덧붙인다(기존 종결 행 불변).

    본문 없는 호출도 받는다(plan §0.5.1·§8.2.3 — 인자 없이 `{added_pending}`). 본문 agents 가 있으면 그것이 우선이고,
    없으면 게이트웨이 `list_agents`·`recommend_agents` 를 조회한다(자격이 없으면 갱신 0건 + roster_source='unavailable').
    조회가 어떻게 끝났는지는 타깃 생성과 같은 칸으로 싣는다(`_roster_report`). 그 과제의 편집자 이상이 한다(MB-14) — 명단 행과 조회 자격은
    대상 주인의 것이다.
    """
    owner_sub = _target_writer(target_key, ident)
    target = _target_row(target_key, owner_sub)
    store = get_store()
    agents: list[dict] = [dict(a) for a in ((body or RosterBody()).agents or [])]
    fetched: dict | None = None
    if not agents:
        fetched = roster_module.fetch_for_target(store, kind=target["kind"], ref_id=target["ref_id"],
                                                 owner_sub=owner_sub)
        agents = fetched["agents"]
    if agents and target["roster_frozen_at"] is None:
        # 고정된 적이 없는 타깃(생성 때 게이트웨이가 불통이었다)은 덧붙이기가 아니라 최초 고정이다 —
        # ECAD 부재 반영과 roster_frozen_at 갱신이 여기서 같이 일어나야 로스터 0 짜리 타깃이 남지 않는다.
        frozen = planner.freeze_roster(store, target_key, owner_sub, agents,
                                       ecad_gaps=_ecad_gaps(_ecad_absent_for_target(store, target)))
        return {"added_pending": frozen["roster_size"], **_roster_report(fetched)}
    return {**planner.refresh_roster(store, target_key, agents), **_roster_report(fetched)}


# ================================================================ 검토 단위(재설계 M2 U5)
class UnitsBody(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


def _owner_anchored(row_owner: Any, project_id: Any) -> bool:
    """그 행이 과제 주인의 행인가 — 하위 표의 owner_sub 는 과제 주인의 복제라, 다르면 남이 과제에 매단 행이다(고침 전의 들여오기, RD-10)."""
    anchor = get_store().query_one("SELECT owner_sub FROM rr_projects WHERE id = ?", (project_id,)) if project_id else None
    return anchor is not None and anchor["owner_sub"] == row_owner


def _target_editor(target_key: str, row: Any, ident: identity.Identity) -> str:
    """대상 쓰기의 권한 — 그 대상 행(owner_sub · project_id)이 과제 주인의 행이고 부른 사람이 그 과제의 editor 이상(관리자 우회 — plan §0.6)
    이다. 부른 사람 이메일을 돌려준다.

    남이 과제에 매단 대상은 없는 대상과 같은 404 다 — 과제 주인 · 편집자 · 관리자에게도(그 행은 주인의 원장이 아니다, 새 쓰기 문 `_writer` 와
    같은 규칙 — MB-20). 종전에는 과제의 구성원 검사만 해 그런 대상에 잡 · 좌석 · 셀 · 쟁점 · 보고서 · 단위 · 방식 · 사람 finding 을 그 남의
    이름으로 썼다. 구성원이 아니면 없는 대상과 같은 404 다(그 대상이 있다는 것과 과제 id 를 흘리지 않는다 — 반대 검토 LOW 17). 등급 미달은
    그대로 403 role_insufficient 다(구성원은 대상이 있는 것을 안다)."""
    email = _require_user(ident)
    missing = AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    if not _owner_anchored(row["owner_sub"], row["project_id"]):
        raise missing
    if not _is_admin(ident):
        _member_or_missing(row["project_id"], email, "editor", missing)
    _note_admin_write(ident, row["project_id"])
    return email


def _editable_target(target_key: str, ident: identity.Identity) -> tuple[str, dict]:
    """쓰기 문 — 잡을 세울 수 있는 사람(그 과제의 editor 이상, 관리자 우회 — 과제 주인의 대상만, `_target_editor`)과 같다. (호출자 이메일,
    타깃 행)."""
    _require_user(ident)
    row = get_store().query_one(
        "SELECT target_key, owner_sub, project_id, kind, ref_id, flow FROM rr_targets WHERE target_key = ?", (target_key,))
    if row is None:
        raise AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    return _target_editor(target_key, row, ident), dict(row)


@router.post("/targets/{target_key}/units")
def post_units(target_key: str, body: UnitsBody = UnitsBody(),
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """검토 단위를 (다시) 세운다(editor) — 활성 빌드와 입력이 같으면 쓰지 않는다(`changed: false`). 검토 잡이 선 대상의 다른
    입력 재빌드는 409 units_in_use 다. 패널 대상도 부를 수 있다(단위 수·줄 분포를 재는 길 — M0-c). {rev, status, changed,
    blocked_by, stats, invariants}."""
    email, _row = _editable_target(target_key, ident)
    return units_module.build_units(get_store(), target_key, built_by=email, reason=body.reason)


def units_payload(target_key: str, *, owner_sub: str | None = None, offset: int = 0, limit: int | None = None,
                  budget_chars: int | None = None) -> dict:
    """`GET /targets/{key}/units` 본체 — MCP `risk_get_units(part='manifest')` 와 같은 함수(그쪽은 글자 예산으로 나눈다)."""
    _target_row(target_key, owner_sub)
    if limit is not None:
        limit = max(1, int(limit))
    return units_module.manifest(get_store(), target_key, offset=offset, limit=limit, budget_chars=budget_chars)


def unit_payload(target_key: str, unit_id: str, part: str = "summary", *, owner_sub: str | None = None,
                 offset: int = 0, budget_chars: int | None = None) -> dict:
    """`GET /targets/{key}/units/{unit_id}?part=` 본체 — MCP `risk_get_units(unit_id=…, part=…)` 와 같은 함수."""
    _target_row(target_key, owner_sub)
    return units_module.get_unit(get_store(), target_key, unit_id, part, offset=offset, budget_chars=budget_chars)


@router.get("/targets/{target_key}/units")
def get_units(target_key: str, offset: int = 0, limit: int | None = None,
              ident: identity.Identity = Depends(identity.current)) -> dict:
    """활성 빌드의 검토 단위 목록(seq 순) — 단위가 없는 대상은 `{status:'none'}` 이다. 대상 읽기는 그 과제의 구성원이 한다(MB-1)."""
    return units_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), offset=offset, limit=limit)


@router.get("/targets/{target_key}/units/{unit_id}")
def get_target_unit(target_key: str, unit_id: str, part: str = "summary",
                    ident: identity.Identity = Depends(identity.current)) -> dict:
    """단위 하나 — part ∈ summary(요약 글) · lines(소유 줄 + 문맥 줄) · evidence(동결 근거)."""
    return unit_payload(target_key, unit_id, part, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)))


# ================================================================ 심사 방식 바꾸기(D-24 · M2.md 5절 #3)
class FlowBody(BaseModel):
    to: Literal["panels", "cells"]
    reason: str | None = Field(default=None, max_length=300)


# 감사 행의 입구 — 신원 출처(identity._token_from)에서 정한다. 웹 화면은 쿠키, Claude 는 게이트웨이 위임 단언, 그 밖은 REST 다.
AUDIT_CHANNELS = {"cookie": "web", "sso": "mcp", "bearer": "rest"}


def _live_jobs(store: Any, target_key: str) -> list[dict]:
    rows = store.query(
        "SELECT id, tier, state, COALESCE(mode, 'panels') AS mode FROM rr_jobs WHERE target_key = ?"
        f" AND state IN ({','.join('?' * len(RUNNING_JOB_STATES))}) ORDER BY created_at, id",
        (target_key, *RUNNING_JOB_STATES))
    return [dict(r) for r in rows]


def _panels_in_flight(store: Any, target_key: str) -> list[dict]:
    """브리프를 받아 간 채 끝나지 않은 패널 — Claude Code 보충 회차(L2)가 도는 중이다. 그 회차는 rr_jobs 를 만들지 않는다
    (risk_get_brief(token) 이 planned 패널에 브리프를 얼리고, 몇 시간 뒤 risk_submit_panel_result 로 결과를 낸다)."""
    rows = store.query(
        "SELECT id, panel_no, status FROM rr_panels WHERE target_key = ? AND status IN ('planned', 'running')"
        " AND brief_gz IS NOT NULL ORDER BY panel_no", (target_key,))
    return [dict(r) for r in rows]


def _flow_lock(store: Any, target_key: str, to: str) -> AppError | None:
    """방식을 `to` 로 바꾸지 못하게 막는 것 — panels→cells 는 살아 있는 잡(어느 mode 든)과 브리프를 받아 간 채 끝나지 않은 패널
    (L2 보충 회차), cells→panels 는 검토 잡이 한 번이라도 선 것(rr_jobs.mode='reviews', 상태 무관)이다. 없으면 None."""
    if to == "cells":
        live = _live_jobs(store, target_key)
        if live:
            return AppError("flow_locked", f"살아 있는 잡이 {len(live)}건 있다 — 잡이 끝나거나 취소된 뒤 바꾼다.", 409,
                            detail={"reason": "job_live", "jobs": live})
        flying = _panels_in_flight(store, target_key)
        if flying:
            # 토큰만 받고 브리프를 열지 않은 패널은 막지 않는다 — 바꾼 뒤 그 토큰은 cells_flow_web_only 로 열리지 않는다.
            return AppError("flow_locked", f"Claude Code 보충 회차가 브리프를 받아 간 패널이 {len(flying)}건 있다 — 그 회차가"
                            " 결과를 낸(risk_submit_panel_result) 뒤 바꾼다. 같은 대상의 두 방식이 같은 좌석·LLM 을 동시에 쓰지"
                            " 않게 한다.", 409, detail={"reason": "panel_in_flight", "panels": flying})
        return None
    ran = int(store.query_one("SELECT COUNT(*) AS n FROM rr_jobs WHERE target_key = ? AND mode = 'reviews'",
                              (target_key,))["n"] or 0)
    if ran:
        return AppError("flow_locked", f"이 대상에는 카드 대조 검토 잡이 {ran}건 섰다 — 검토가 한 번이라도 선 대상은 패널 방식으로"
                        " 되돌리지 않는다(셀 원장이 이 방식에 묶여 있다). 패널로 보려면 새 대상을 연다.", 409,
                        detail={"reason": "review_ran", "review_jobs": ran})
    return None


@router.post("/targets/{target_key}/flow")
def post_target_flow(target_key: str, body: FlowBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """심사 방식 바꾸기(editor — 잡을 세울 수 있는 사람과 같다). {target_key, flow, changed, units?}.

    - panels → cells: 스위치가 켜져 있고(아니면 409 review_disabled) 살아 있는 잡도(409 flow_locked·job_live) 브리프를 받아 간 채
      끝나지 않은 L2 보충 회차 패널도(409 flow_locked·panel_in_flight) 없을 때, 검토 단위가 ok·oversize 일 때만(없으면 그 자리에서
      세운다, 안 서면 409 units_unbuildable — 까닭은 빌드 error). 이미 돈 패널·의견·등록부는 건드리지 않는다
      — 패널을 돌린 대상에 카드 대조를 얹는 길이다(D-24 '비교', 파일럿 길).
    - cells → panels: 검토 잡이 한 번도 없을 때만(409 flow_locked·review_ran).
    마감 레벨은 방식을 따라간다(`close_level_for` — cells 는 C3, panels 는 박스 손잡이). 바꾸면 rr_audit(scope='target',
    action='target.flow') 한 행을 남긴다(방식·마감 레벨 앞뒤). 같은 방식이면 아무것도 쓰지 않는다(changed:false).
    """
    email, target = _editable_target(target_key, ident)
    via = _admin_via(ident, target["project_id"])
    store = get_store()
    if target["flow"] == body.to:
        return {"target_key": target_key, "flow": body.to, "changed": False}
    if body.to == "cells":
        require_review_enabled()
        lock = _flow_lock(store, target_key, body.to)
        if lock is not None:
            raise lock
        build = units_module.active_build(store, target_key)
        if build is None or build["status"] not in units_module.OPEN_STATUSES:
            units_module.build_units(store, target_key, built_by=email, reason=body.reason or "flow")
            build = units_module.active_build(store, target_key)
        if build is None or build["status"] not in units_module.OPEN_STATUSES:
            state = units_module.summary_of(store, target_key)
            raise AppError("units_unbuildable", "검토 단위가 서지 않아 카드 대조로 바꿀 수 없다"
                           f"(빌드 {state.get('status')}" + (f" — {state['error']}" if state.get("error") else "") + ").",
                           409, detail={"units": state})
    with store.tx():
        # 확인과 쓰기 사이에 잡이 서지 않게 트랜잭션 안에서 다시 본다(잡 만들기도 같은 트랜잭션 안에서 방식을 본다).
        lock = _flow_lock(store, target_key, body.to)
        if lock is not None:
            raise lock
        before = store.query_one("SELECT close_level FROM rr_targets WHERE target_key = ?", (target_key,))["close_level"]
        store.execute("UPDATE rr_targets SET flow = ?, close_level = ?, updated_at = ? WHERE target_key = ?",
                      (body.to, close_level_for(body.to), now_epoch(), target_key))
        channel = AUDIT_CHANNELS.get(ident.source, "rest")
        _audit(store, email, scope="target", subject_id=target_key, project_id=target["project_id"],
               action="target.flow", before={"flow": target["flow"], "close_level": before},
               after={"flow": body.to, "close_level": close_level_for(body.to)}, reason=body.reason,
               channel=channel, actor_verified=channel != "mcp", via=via)
    out = {"target_key": target_key, "flow": body.to, "changed": True}
    if body.to == "cells":
        out["units"] = units_module.summary_of(store, target_key)
    return out


# ================================================================ 잡
class JobBody(BaseModel):
    """잡 본문 — `mode` 가 panels(기본 — Tier 패널 잡, tier 필수)·reviews(카드 대조 검토 잡, 재설계 M2 S12)를 가른다.

    reviews 의 본문은 {mode, scope?, user_memo?, consent?, llm?, consent_external?} 다. 패널 칸(tier·modifiers·concurrency·exclude_evidence)을 주면
    422 다 — 범위는 scope.tiers 로 주고, 동시 수는 박스 손잡이(HWAXRISK_REVIEW_CONCURRENCY)다. 패널 잡에 scope 를 주어도 422 다(조용히
    버리지 않는다). `llm`(Claude 길 X-2)은 판단 LLM — glm(없음과 같다) · claude 이고 검토 잡 · 패널 잡 둘 다 받는다(패널 잡은 포털
    docs/claude-delib-parity C4 — 좌석 자유 조회는 글 왕복으로 돈다). claude 는 `consent_external` 이 JSON true 여야 한다
    (review_runner.check_llm_choice — 아니면 422 consent_external_required) — 이 잡의 지식카드 · 설계 변경 원문과, 사슬이 이어 도는 쟁점
    패널 · 종합 요약의 입력(이 대상 전체의 등록부 행 · 쟁점 · 요약)이 Claude(외부)로 나간다(review_runner.EGRESS_WARNING — 패널 잡은 그
    패널의 브리프 · 좌석 조회 결과). 그래서 그 칸은 bool 로 받지 않는다(글자 'true' · 1 을 참으로 바꾸지 않게).
    """

    tier: str | None = None
    # 잡이 함께 돌릴 패널 수 — 1 ~ runner.MAX_JOB_CONCURRENCY(2). 밖이면 422 다(화면 · 계약 '≤2', HWAXRisk context-notes CC-23). 검사는 아래
    # 모드 검사가 한다 — 칸의 ge · le 로 걸면 검토 잡에 준 값(3)이 '패널 잡의 칸' 이라는 까닭보다 pydantic 의 일반 글로 먼저 졌다(CC-33).
    # 스키마에는 범위를 싣는다.
    concurrency: int = Field(default=1, json_schema_extra={"minimum": 1, "maximum": runner.MAX_JOB_CONCURRENCY})
    modifiers: list[str] | None = None
    user_memo: str | None = None
    consent: bool = False
    mode: Literal["panels", "reviews"] = "panels"
    scope: dict[str, Any] | None = None            # {tiers?, domains?, agents?, unit_ids?} — review_runner.resolve_scope
    llm: Literal["glm", "claude"] | None = None    # 판단 LLM(Claude 길 X-2) — 없으면 glm
    consent_external: Any = None                   # claude 의 반출 동의 — JSON true 만(사람이 동의한 뒤에만)
    # 패널 잡의 브리프에서 뺄 항목 키(B31 · plan §8.2.3 — 빼기만 · 더하기 없음, 헌법 P1). 허용값은 brief.EXCLUDABLE_ITEMS 이고
    # 검사는 runner.create_job(brief.check_exclude) 가 한다. 종전에는 칸이 없어 본문의 이 값이 조용히 버려졌다.
    exclude_evidence: list[str] | None = None

    @model_validator(mode="after")
    def _fields_of_the_mode(self) -> "JobBody":
        if self.mode == "panels":
            if self.tier is None:
                raise ValueError("tier 가 필요하다 — 패널 잡(mode='panels')은 Tier(A·B·C)를 받는다")
            if self.scope is not None:
                raise ValueError("scope 는 카드 대조 검토 잡(mode='reviews')의 칸이다 — 패널 잡은 tier 로 범위를 정한다")
            if not 1 <= self.concurrency <= runner.MAX_JOB_CONCURRENCY:
                raise ValueError(f"concurrency 는 1 ~ {runner.MAX_JOB_CONCURRENCY} 다 — 패널 잡이 함께 돌릴 패널 수(박스 상한"
                                 " HWAXRISK_CONCURRENCY 로 더 죈다)")
            return self
        panel_only = sorted(k for k in ("tier", "modifiers", "concurrency", "exclude_evidence")
                            if k in self.model_fields_set and (k not in ("modifiers", "exclude_evidence") or getattr(self, k)))
        if panel_only:
            raise ValueError(f"{', '.join(panel_only)} 는 패널 잡의 칸이다 — 검토 잡(mode='reviews')의 범위는"
                             " scope{tiers, domains, agents, unit_ids} 로, 동시 수는 HWAXRISK_REVIEW_CONCURRENCY 로 정한다")
        return self


# 잡 동의가 들어온 입구 — 신원 출처(identity._token_from)에서 정한다(RV-7 · 3차 검토 발견 4).
CONSENT_SOURCES = {"cookie": "web", "sso": "mcp", "bearer": "api"}


@router.post("/targets/{target_key}/jobs")
def create_job(target_key: str, body: JobBody,
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """배치 잡 1건(Tier C 는 consent 필수, 러너 자격이 없으면 422 pat_unavailable).

    소유자만이 아니라 그 과제의 editor 도 잡을 만든다 — 잡 행의 `owner_sub` 는 신원 앵커(타깃 소유자)를
    승계하고 실제로 쓰인 자격의 email 은 `credential_email` 에 남는다(plan §0.1.6·§5.2.1).

    `mode='reviews'` 는 카드 대조 검토 잡이다 — `review_runner.create_review_job` 이 범위·자격(사용자 PAT 만)·호출 수 추정·동의를
    보고(거절 코드는 그 함수의 것), 만든 잡은 rr_audit(scope='job', action='job.create') 한 행을 남긴다. 반환 {job_id, mode,
    cells_total, cells_in_scope, experts_in_scope, units, calls_estimate{low, expected, high, basis}, credential{kind, email, exp},
    credential_note?}.
    """
    email = _require_user(ident)
    row = get_store().query_one(
        "SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    if row is None:
        raise AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    _target_editor(target_key, row, ident)
    via = _admin_via(ident, row["project_id"])          # 이 잡이 남기는 감사 행 전부의 관리자 우회 표시(사용자 결정 11-01)
    # 게이트웨이 위임 단언(sso)은 게이트웨이만 받아 오므로 Claude 길이다(MCP 입구 risk_start_job · rest_call). 웹 화면은 쿠키다.
    # Bearer 는 개인 heax PAT 로 REST 를 직접 부른 것이라 웹 화면 동의가 아니다(3차 검토 발견 4). 그 밖의 출처는 그 값 그대로 남긴다.
    consent_source = CONSENT_SOURCES.get(ident.source, ident.source)
    # 감사 행(job.create · brief.exclude)의 입구와 행위자 검증 — MCP 길은 actor_verified 0 이다(사용자 결정 10-31 — 종전에는 입구만 적었다).
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    if body.mode == "reviews":
        store = get_store()
        out = review_runner.create_review_job(store, target_key, owner_sub=row["owner_sub"], requester_sub=email,
                                              scope=body.scope, user_memo=body.user_memo, consent=body.consent,
                                              consent_source=consent_source, channel=channel,
                                              actor_verified=channel != "mcp", llm=body.llm,
                                              consent_external=body.consent_external, via=via)
        params = _loads(store.query_one("SELECT params_json FROM rr_jobs WHERE id = ?", (out["job_id"],))["params_json"], {})
        _audit(store, email, scope="job", subject_id=out["job_id"], project_id=row["project_id"], action="job.create",
               after={"mode": out["mode"], "target_key": target_key, "scope": params.get("scope") or {},
                      "cells_in_scope": out["cells_in_scope"], "experts_in_scope": out["experts_in_scope"],
                      "calls_estimate": out["calls_estimate"], "consent": bool(body.consent),
                      "consent_source": params.get("consent_source"),
                      # 반출 동의(Claude 길 X-2) — 누가 · 언제 · 어느 입구로(claude 잡에만 — GLM 잡의 감사 행은 그대로)
                      **runner.llm_params(runner.job_llm(params), params.get("consent_external"))},
               channel=channel, actor_verified=channel != "mcp", via=via)
        return out
    store = get_store()
    out = runner.create_job(store, target_key, body.tier, owner_sub=row["owner_sub"],
                            modifiers=body.modifiers, user_memo=body.user_memo,
                            concurrency=body.concurrency, consent=body.consent, requester_sub=email,
                            consent_source=consent_source, llm=body.llm, consent_external=body.consent_external,
                            exclude_evidence=body.exclude_evidence)
    if out.get("exclude_evidence"):
        # 사람이 브리프에서 뺀 항목(B31 · plan §8.2.3) — 잡마다 한 행이다. 통합 보고서 minutes 의 '사람 개입 요약' 이 이 행을 센다.
        _audit(store, email, scope="job", subject_id=out["job_id"], project_id=row["project_id"], action="brief.exclude",
               after={"target_key": target_key, "tier": body.tier, "exclude_evidence": out["exclude_evidence"]},
               channel=channel, actor_verified=channel != "mcp", via=via)
    if out.get("llm"):
        # 반출 동의(Claude 길 X-2) — Claude 로 고른 패널 잡만 감사 한 행(누가 · 언제 · 어느 입구로 — 검토 잡과 같은 칸). GLM 패널 잡은 종전대로
        # 감사 행을 남기지 않는다.
        _audit(store, email, scope="job", subject_id=out["job_id"], project_id=row["project_id"], action="job.create",
               after={"mode": "panels", "target_key": target_key, "tier": body.tier, "consent": bool(body.consent),
                      "consent_source": consent_source if body.consent else None,
                      **runner.llm_params(out["llm"], out["consent_external"])},
               channel=channel, actor_verified=channel != "mcp", via=via)
    return out


JOB_ACTIONS = {"pause": runner.pause_job, "resume": runner.resume_job, "cancel": runner.cancel_job}


def _job_control_view(store: Any, job_id: str) -> dict:
    """잡 제어 감사 행의 앞 · 뒤 — 잡 상태와 보류 코드(코드 어휘)뿐이다. 잡의 오류 글(error)은 싣지 않는다(사용자 결정 10-31)."""
    row = store.query_one("SELECT state, hold_code FROM rr_jobs WHERE id = ?", (job_id,))
    return {"state": row["state"], "hold_code": row["hold_code"]}


def _audit_job_control(store: Any, ident: identity.Identity, actor: str, job_id: str, action: str, before: dict) -> bool:
    """사람의 잡 제어 한 번이 잡 행을 바꿨으면 rr_audit(scope job · action job.<조작>) 한 행(사용자 결정 10-31 — plan §8.2.3).

    러너가 전이를 쓴 그 트랜잭션 안에서 부른다 — 정지 · 재개는 라우트의 트랜잭션, 취소는 runner.cancel_job 의 on_change 다(반대 검토
    10-31). 앞 값(`before`)도 그 안에서 읽은 것이고 뒤 값도 여기서 읽어, 전이와 감사 행이 함께 커밋되고 러너의 다른 전이가 섞이지 않는다.
    끝난 잡의 취소처럼 러너가 쓰지 않은 조작은 부르지 않는다. 잡 상태나 보류 코드가 그대로면 행이 없다 — 도는 호출을 기다리는 검토 잡을
    다시 취소해도(cancelling 그대로) 그렇다. 자리는 그 잡이고(대상 감사가 rr_jobs.target_key 로 고른다) 과제 id 는 그 잡의 대상의 것이다.
    MCP 길의 행위자는 actor_verified 0 이다(다른 MCP 감사 행과 같다). 행을 썼으면 참이다 — MCP 입구의 changed 가 이 판정이다(`job_control`).
    구성원이 아닌(보기인) 관리자가 우회로 한 조작이면 관리자 표시를 싣는다(`_admin_via` — 사용자 결정 11-01)."""
    after = _job_control_view(store, job_id)
    if after == before:
        return False
    target = store.query_one("SELECT t.project_id FROM rr_jobs j JOIN rr_targets t ON t.target_key = j.target_key"
                             " WHERE j.id = ?", (job_id,))
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    project_id = target["project_id"] if target is not None else None
    _audit(store, actor, scope="job", subject_id=job_id, project_id=project_id, action=f"job.{action}", before=before,
           after=after, channel=channel, actor_verified=channel != "mcp", via=_admin_via(ident, project_id))
    return True


def job_control(job_id: str, action: str, *, consent: bool = False, ident: identity.Identity) -> tuple[dict, bool]:
    """잡 제어 한 번 — (러너의 답, 잡 행이 바뀌었는가). REST `POST /jobs/{id}/{action}` 의 본체이고 MCP 입구(entry.job_action)도 이것을 부른다.

    바뀜은 감사 행과 같은 판정이다 — 그 행이 섰으면 참이고 그때만 참이다(`_audit_job_control`, 전이와 같은 트랜잭션 안의 앞 · 뒤 상태와
    보류 코드). REST 는 답만 돌려주고(응답 계약 그대로) MCP 는 바뀜을 changed 로 싣는다. 종전 입구는 라우트 밖에서 읽은 상태만 견주어, 코드
    보류로 멈춘 검토 잡의 사람 정지(보류만 user 로 — 행이 선다)에 false, 확인과 취소 사이에 러너가 끝낸 잡(행이 없다)에 true 라 했다(사람
    조작 감사가 남긴 줄, 사용자 결정 10-31). 그 대상 과제의 편집자 이상이 한다(plan §0.6 '잡' — MB-14) — 잡 행은 대상 주인의 것이고 조작한
    사람(state_by · 감사 행위자)은 부른 사람이다."""
    actor = _require_user(ident)
    if action not in JOB_ACTIONS:
        raise AppError("E404", f"모르는 잡 조작입니다 — {action}.", 404)
    job = get_store().query_one(
        "SELECT j.owner_sub AS owner_sub, t.project_id AS project_id FROM rr_jobs j"
        " LEFT JOIN rr_targets t ON t.target_key = j.target_key WHERE j.id = ?", (job_id,))
    owner_sub = _writer(job["owner_sub"] if job is not None else None, job["project_id"] if job is not None else None, ident)
    _owned_row("SELECT id, owner_sub FROM rr_jobs WHERE id = ?", (job_id,), owner_sub, f"잡({job_id})")
    store = get_store()
    if action == "cancel":
        # 검토 잡의 취소는 제 트랜잭션에서 닫고 그 밖에서 전문가 보고서를 다시 짓는다(runner.cancel_job · M3C-81) — 바깥 트랜잭션으로
        # 감싸면 다시 짓는 동안 저장소를 쥔다. 그래서 감사 행은 러너가 전이를 쓰는 그 트랜잭션 안에서 쓴다(on_change — 반대 검토 10-31).
        # 다시 짓기가 실패하거나 그 사이 앱이 멈춰도 취소와 함께 남고, 앞 · 뒤 값에 러너의 집기 · 마감이 섞이지 않는다. 러너가 쓰지 않은
        # 취소(끝난 잡)에는 훅이 불리지 않아 바뀜도 없다.
        wrote: list[bool] = []
        out = JOB_ACTIONS[action](store, job_id, by=actor, on_change=lambda before: wrote.append(_audit_job_control(
            store, ident, actor, job_id, action, before)))
        return out, any(wrote)
    with store.tx():
        before = _job_control_view(store, job_id)
        if action == "resume":
            review_runner.resume_gate(store, job_id, consent=consent,
                                      consent_source=CONSENT_SOURCES.get(ident.source, ident.source))
        out = JOB_ACTIONS[action](store, job_id, by=actor)
        return out, _audit_job_control(store, ident, actor, job_id, action, before)


@router.post("/jobs/{job_id}/{action}")
def job_action(job_id: str, action: str, consent: bool = False, ident: identity.Identity = Depends(identity.current)) -> dict:
    """일시정지·재개·취소. 취소·일시정지는 도는 패널의 스트림을 닫는다(패널 경계까지 기다리지 않는다 — 벽시계가
    12시간이다). 주체는 rr_jobs.state_by 에 남고(plan §0.6), 잡 행을 바꾼 조작은 rr_audit(job.pause|resume|cancel) 한 행도 남긴다
    (사용자 결정 10-31 — `_audit_job_control`). 코드가 일으킨 전이(일일 상한 · 줄어드는 수확 · 코드 보류 · 자동 재개 · 재기동 복구 ·
    집기 · 취소의 마감)는 사람 행위가 아니라 감사하지 않는다 — 코드의 정지 · 보류는 state_by 에 'code:…' 를 적는다(러너 몫,
    이 라우트를 지나지 않는다). 포털 화면의 '멈춤'(엔진 쪽 멈춤 A24)이 잡을 멈추는 것은 사람의 요청이라 러너가 그 사람의 job.pause 를
    쓴다(runner._audit_engine_stop — 반대 검토 10-31). 재개의 `consent`(쿼리 — 사람이 동의한 뒤에만
    true)는 검토 잡이 다시 연 셀의 몫을 넘어 멈췄을 때(consent_extra) 그 몫의 동의다 — 없으면 422 consent_required, 잡의 추정 합이
    상한을 넘으면 동의와 상관없이 409 max_calls 다(반대 검토 4차 MEDIUM 2 · D-49 — review_runner.resume_gate). 본체는 `job_control` 이고
    응답은 그 답의 러너 몫뿐이다(바뀜은 MCP 입구가 싣는다)."""
    return job_control(job_id, action, consent=consent, ident=ident)[0]


class CoverageBody(BaseModel):
    status: str
    reason: str | None = None


@router.put("/targets/{target_key}/coverage/{agent_key}")
def put_coverage(target_key: str, agent_key: str, body: CoverageBody,
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """좌석 상태를 사람이 옮긴다 — skipped(사유 필수)와 carried→pending 되돌리기 두 갈래다(plan §6.8.1).

    행에는 `status_source='human'`·`decided_by`·`decided_at` 이 남고 `rr_audit` 에 1행이 붙는다.
    """
    email = _require_user(ident)
    store = get_store()
    row = store.query_one(
        "SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    if row is None:
        raise AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    _target_editor(target_key, row, ident)
    via = _admin_via(ident, row["project_id"])
    before = store.query_one(
        "SELECT status FROM rr_coverage WHERE target_key = ? AND agent_key = ?", (target_key, agent_key))
    if before is None:
        raise AppError("E404", f"원장 행이 없습니다: {target_key}:{agent_key}", 404)
    if body.status not in ("skipped", "pending"):
        raise AppError("E100", "status 는 'skipped' 또는 'pending'(carried 되돌리기) 여야 합니다.", 422)

    with store.tx():
        if body.status == "skipped":
            out = planner.skip_seat(store, target_key, agent_key, body.reason or "", decided_by=email)
            action = "coverage.skip"
        else:
            out = planner.revert_carried(store, target_key, agent_key, decided_by=email)
            action = "coverage.uncarry"
        _audit(store, email, scope="coverage", subject_id=f"{target_key}#{agent_key}",
               project_id=row["project_id"], action=action, before={"status": before["status"]},
               after={"status": out["status"]}, reason=body.reason, via=via)
    return out


# ---------------------------------------------------------------- 사람의 처분(재설계 M3 C3-2 · C3-4)
REASON_MIN, REASON_MAX = 4, 300


def _human_reason(text: str | None) -> str:
    """처분·보류 해제의 사유 — 앞뒤 공백을 떼고 4~300자. 아니면 422 reason_required(조용히 자르지 않는다)."""
    reason = (text or "").strip()
    if not REASON_MIN <= len(reason) <= REASON_MAX:
        raise AppError("reason_required", f"사유를 {REASON_MIN}~{REASON_MAX}자로 적는다 — 지금 {len(reason)}자.", 422,
                       detail={"min": REASON_MIN, "max": REASON_MAX, "chars": len(reason)})
    return reason


class UndeferBody(BaseModel):
    reason: str


UNDEFER_LIST_MAX = 50


@router.post("/targets/{target_key}/undefer")
def post_undefer(target_key: str, body: UndeferBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """보류(deferred) 좌석을 사람이 푼다(재설계 M3 C3-2) — 패널 대상(검토를 얹은 대상 포함)의 길이다. 카드 대조 대상은 검토 잡을 만들
    때 범위 안 보류가 저절로 풀린다. editor 이상, 사유 4~300자(422 reason_required), 그 대상에 도는 잡(어느 방식이든)이 있으면 409
    job_live(편성 도중에 좌석이 바뀌지 않게). 바꿀 것이 없으면 200 changed:false. 감사 한 행(coverage.undefer).
    반환 {target_key, undeferred, agents[≤50], agents_total, changed, level, note, depth{영역: {need, have, roster, deferred}}} —
    저장된 레벨은 내려가지 않는다(분모가 커져도 이미 오른 레벨은 그대로이고 depth 가 지금의 깊이를 보인다, W2-16 (c))."""
    email = _require_user(ident)
    store = get_store()
    row = store.query_one("SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    if row is None:
        raise AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    _target_editor(target_key, row, ident)
    reason = _human_reason(body.reason)
    live = _live_jobs(store, target_key)
    if live:
        raise AppError("job_live", f"이 대상에 도는 잡이 있다({live[0]['id']}, {live[0]['mode']} · {live[0]['state']}) — 그 잡이 끝나거나"
                       " 취소된 뒤 보류를 푼다.", 409, detail={"jobs": [{"id": j["id"], "mode": j["mode"], "state": j["state"]}
                                                              for j in live]})
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    out = planner.undefer(store, target_key, decided_by=email, reason=reason, channel=channel,
                          actor_verified=channel != "mcp", via=_admin_via(ident, row["project_id"]))
    if out["undeferred"]:
        closure_module.refresh(store, target_key)   # 카드 대조 대상이면 완결 캐시를 새로 쓴다(패널 대상은 아무것도 쓰지 않는다)
    level = registry_module.close_level(store, target_key, persist=False)
    return {"target_key": target_key, "undeferred": out["undeferred"], "agents": out["agents"][:UNDEFER_LIST_MAX],
            "agents_total": len(out["agents"]), "changed": bool(out["undeferred"]), "level": level["level"],
            "note": "저장된 레벨은 내려가지 않는다 — 푼 좌석이 영역 깊이의 분모에 든다(depth).",
            "depth": (level.get("detail") or {}).get("depth")}


class CellsRetryBody(BaseModel):
    """`cells`([[unit_id, agent_key], …])와 `filter`({job_id?, agent_key?, unit_id?, domain?, error_code?, state?}) 가운데 하나."""

    cells: list[Any] | None = None
    filter: dict[str, Any] | None = None
    reason: str | None = None
    force: bool = False
    start: bool = True
    consent: bool = False


class CellsSkipBody(BaseModel):
    cells: list[Any] | None = None
    filter: dict[str, Any] | None = None
    reason: str


def _dispose(target_key: str, ident: identity.Identity, *, action: str, cells: list[Any] | None,
             filter: dict[str, Any] | None, reason: str | None, force: bool = False, start: bool = True,
             consent: bool = False) -> dict:
    email = _require_user(ident)
    store = get_store()
    row = store.query_one("SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    if row is None:
        raise AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    _target_editor(target_key, row, ident)
    note = _human_reason(reason) if (reason is not None or force or action == "skip") else None
    rows = review_cells.select_cells(store, target_key, cells=cells, filter=filter)
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    selector = {"cells_n": len(cells)} if cells is not None else {"filter": dict(filter or {})}
    return review_runner.dispose_cells(store, target_key, action=action, rows=rows, decided_by=email,
                                       owner_sub=row["owner_sub"], note=note, force=force, start=start, consent=consent,
                                       consent_source=CONSENT_SOURCES.get(ident.source, ident.source), channel=channel,
                                       actor_verified=channel != "mcp", selector=selector,
                                       via=_admin_via(ident, row["project_id"]))


@router.post("/targets/{target_key}/cells/retry")
def post_cells_retry(target_key: str, body: CellsRetryBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """실패 셀을 다시 연다(재설계 M3 C3-4) — 기본은 `failed` 만, `force` 면 `reviewed`·`no_input` 도(사유 필수 · 판정 행을 지운다 — 끝난
    M2 파일럿 셀을 새 판으로 다시 본다). 대상이 아닌 셀은 `not_failed` 로 세고 손대지 않는다. 살아 있는 검토 잡이 덮으면 그 잡이 집고
    (`adopted`), 없고 `start` 면 검토 잡을 만든다(`created` — 동의 문턱 그대로, 동의가 필요한데 없으면 아무것도 바꾸기 전에 422
    consent_required). editor 이상, 사유는 4~300자(주면 · force 면 필수), cells·filter 가 둘 다거나 둘 다 없거나 모르는 칸이면 422
    cells_selector_invalid. 바꿀 것이 없으면 200 changed:false. 감사 한 행(cells.retry). 응답은 `review_runner.dispose_cells` 의 것이다."""
    return _dispose(target_key, ident, action="retry", cells=body.cells, filter=body.filter, reason=body.reason,
                    force=body.force, start=body.start, consent=body.consent)


@router.post("/targets/{target_key}/cells/skip")
def post_cells_skip(target_key: str, body: CellsSkipBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """실패 셀을 사유와 함께 넘긴다(재설계 M3 C3-4) — `failed → skipped` 만(PLAN 4절 C-18). 그 전문가는 다시 마감되고 보고서 '보지
    못한 것' 에 '넘김 — 사유' 로 남는다. 살아 있는 잡이 있으면 그 잡이 마감하고, 없으면 마감 잡(돌 셀 0)을 세운다. editor 이상, 사유
    4~300자 필수(422 reason_required). 감사 한 행(cells.skip). 다시 연 셀 몫으로 멈춘 잡에서 동의를 기다리는 셀도 넘긴다(pending →
    failed(consent_declined · 차감 없음) → skipped, 여유 안으로 돌아오면 그 잡이 이어 돈다 — 반대 검토 4차 MEDIUM 2 · D-49)."""
    return _dispose(target_key, ident, action="skip", cells=body.cells, filter=body.filter, reason=body.reason)


# ================================================================ 커버리지·등록부·패널
@router.get("/targets/{target_key}/coverage")
def get_coverage(target_key: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """진행판 — 도메인별 상태·미착석 수·완결 레벨(레벨 계산은 registry.close_level).

    `my_role` 은 부른 사람의 그 대상 과제 역할이다(과제 상세와 같은 판정 — 구성원이 아닌 관리자는 null). 대상 화면이 쓰기 단추를 이 값으로
    가른다(OI-2) — MCP risk_get_coverage(같은 본체 coverage_payload)에는 싣지 않는다(MCP 신원은 역할을 쓰지 않는다)."""
    email = _require_user(ident)
    payload = coverage_payload(target_key, owner_sub=_target_reader(target_key, email, admin=_admin_reader(ident)))
    row = get_store().query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    return {**payload, "my_role": project_role(str(row["project_id"]), email) if row is not None else None}


def coverage_payload(target_key: str, *, owner_sub: str | None = None) -> dict:
    """`GET /targets/{key}/coverage` 본체 — MCP `risk_get_coverage` 와 같은 함수.

    좌석 행까지 함께 준다(웹은 카운트만 5초 폴링하고 드릴다운을 따로 부르지만, MCP 는 왕복이
    비싸고 '더 돌려야 하나' 판단에 미착석 좌석이 바로 필요하다). `flow` 는 심사 방식, `units` 는 검토 단위 빌드 한 줄이다
    (`{rev, status, reviewable_n}` · 실패만 있으면 `error` · 없으면 `{status:'none'}`). `review` 는 카드 대조 검토의 진행판이다
    (`review_payload` — 셀 원장이 없는 패널 방식 대상은 None 이라 패널 대상의 응답은 이 칸 하나만 더해진다, D-24)."""
    target = _target_row(target_key, owner_sub)
    store = get_store()
    summary = planner.coverage_summary(store, target_key)
    # 카드 대조 대상은 완결 캐시를 읽는다(M3 S3-8 · P-17-13 — 5초 폴링이 원장을 다시 세지 않게). 캐시 전이면 쓰지 않고 센다(읽기는
    # DB 를 바꾸지 않는다).
    level = ((closure_module.cached(store, target_key) or closure_module.close_level_cells(store, target_key, persist=False))
             if target["flow"] == "cells" else registry_module.close_level(store, target_key, persist=False))
    # `job` 은 패널 잡이다(칸의 뜻 불변) — 카드 대조 검토 잡은 진행판의 제 칸(review)이 맡는다(재설계 M2 S6·S12). 보류 코드 ·
    # 자동 재개 시각(hold_code · hold_until — 검토 잡 줄과 같은 두 칸)을 싣는다 — 외부 응답자 패널이 워커가 없어 멈춘 잡은
    # pause_reason 이 비고 hold_code 가 external_worker 다(화면 세션 청할 것). 같은 초에 선 잡은 넣은 차례(rowid)로 가른다.
    job = store.query_one(
        "SELECT id, tier, state, pause_reason, hold_code, hold_until, panels_done, panels_total, error, progress_json,"
        f" params_json FROM rr_jobs WHERE target_key = ? AND {runner.PANEL_JOBS_SQL} ORDER BY created_at DESC, rowid DESC"
        " LIMIT 1", (target_key,))
    if job is not None:
        job = dict(job)
        # 도는 패널의 마지막 신호(러너가 1분 간격으로 적는다) — 벽시계가 몇 시간이라, 이것이 없으면 진행판에서
        # 도는 패널과 멈춘 패널이 똑같이 'running' 이다. {panel_id, started_at, last_frame_at, last_event_at, last_step}.
        progress = _loads(job.pop("progress_json"), {})
        panels = progress.pop(runner.PROGRESS_PANELS_KEY, None) if isinstance(progress, dict) else None
        if isinstance(progress, dict):
            progress.pop(runner.DEFERRED_KEY, None)    # 미뤄 둔 멈춤 칸은 신호가 아니다 — 까닭은 잡 error 가 말한다(CC-32)
        job["signal"] = _live_signal(store, job["state"], progress)
        # 도는 패널마다 한 줄(`signal` 은 호환으로 그대로 — 마지막에 적힌 신호). 패널을 함께 돌리는 잡(잡의 concurrency 2 — 사용자 결정
        # 10-31)은 러너가 패널마다 칸을 적는다(runner._progress_writer per_panel · HWAXRisk context-notes CC-9) — 그 칸의 도는 패널이 차례
        # (panel_no)대로 서고, 맨 위 신호의 패널이 닫혔으면 `signal` 은 가장 늦게 시작한 도는 패널이다. 동시 1 잡은 칸이 없어 종전대로
        # 많아야 한 줄이고 `signal` 과 같다.
        if isinstance(panels, dict):
            live = {s["panel_id"]: s for s in (_live_signal(store, job["state"], v) for v in panels.values()) if s}
            if job["signal"] is not None:
                live.setdefault(job["signal"]["panel_id"], job["signal"])
            job["signals"] = sorted(live.values(), key=lambda s: (s.get("panel_no") or 0, str(s["panel_id"])))
            if job["signal"] is None and job["signals"]:
                job["signal"] = max(job["signals"], key=lambda s: (s.get("started_at") or 0, s.get("panel_no") or 0))
        else:
            job["signals"] = [job["signal"]] if job["signal"] else []
        # 판단 LLM(Claude 길 X-2 · 포털 docs/claude-delib-parity C4) — Claude 패널 잡이면 llm · consent_external(· llm_mismatch) 칸을
        # 더한다(보류 external_worker 의 까닭이 보이게). GLM 잡의 칸은 종전 그대로다.
        job.update(job_llm_view(_loads(job.pop("params_json"), {})))
    return {
        "target_key": target_key,
        "job": job,
        "roster_size": summary["roster_size"],
        "by_domain": summary["by_domain"],
        "by_status": summary["by_status"],
        "strong": summary["strong"],
        "unseated_n": summary["unseated_n"],
        "level": level["level"],
        "close_level": level["close_level"],
        "flow": target["flow"],
        "units": units_module.summary_of(store, target_key),
        "review": review_payload(store, target_key, target["flow"]),
        # RA·AIDataHub 반영 요약 — {ra|adh: {state, pending_ops, dead_ops, reason, message}}. RA 는 실제 상태(RK-01), AIDataHub 는 sender_unwired(M4).
        "external_sync": ra_client.sync_summary(ra_client.parse_external_sync(target["external_sync_json"])),
        # 완결 표기와 잔여(M3 S3-8) · 사슬 단계와 마지막 보고서 판(S3-5) — 카드 대조 대상만 싣는다(패널 대상의 응답은 review 칸
        # 하나만 더해진 그대로다, D-24).
        **({"level_label": level.get("level_label") or level["level"], "qualifiers": list(level.get("qualifiers") or ()),
            "stage": chain_stage(store, target_key), "report": report_head(store, target_key)}
           if target["flow"] == "cells" else {}),
    }


def job_llm_view(params: dict) -> dict:
    """잡 한 줄에 싣는 판단 LLM 칸(Claude 길 X-2) — claude 잡이면 {llm, consent_external{by, at, source}, llm_mismatch?}, GLM 잡은
    {}(종전 응답 그대로 — 칸이 없으면 glm 이다)."""
    out = runner.llm_params(runner.job_llm(params), params.get("consent_external"))
    if out and params.get("llm_mismatch"):
        out["llm_mismatch"] = int(params["llm_mismatch"])
    return out


def chain_stage(store: Any, target_key: str) -> dict | None:
    """사슬 단계(S3-5) — 살아 있는 쟁점·종합 잡(없으면 마지막 것)의 {mode, job_id, state, hold_code, pause_reason, error, advice?}
    (claude 잡이면 `job_llm_view` 의 칸도). 없으면 None."""
    row = store.query_one(
        "SELECT id, mode, state, hold_code, pause_reason, error, progress_json, params_json FROM rr_jobs WHERE target_key = ?"
        " AND mode IN ('issues', 'synth') ORDER BY state IN ('queued', 'running', 'paused', 'cancelling') DESC,"
        " created_at DESC, rowid DESC LIMIT 1", (target_key,))
    if row is None:
        return None
    out = {"mode": row["mode"], "job_id": row["id"], "state": row["state"], "hold_code": row["hold_code"],
           "pause_reason": row["pause_reason"], "error": row["error"], **job_llm_view(_loads(row["params_json"], {}))}
    advice = (_loads(row["progress_json"], {}) or {}).get("advice")
    return {**out, "advice": advice} if advice else out


def report_head(store: Any, target_key: str) -> dict | None:
    """마지막 보고서 판의 머리 {version_no, trigger, narrative_state, created_at} — 없으면 None."""
    row = store.query_one("SELECT version_no, trigger, narrative_state, created_at FROM rr_reports WHERE target_key = ?"
                          " ORDER BY version_no DESC LIMIT 1", (target_key,))
    return dict(row) if row is not None else None


# ---------------------------------------------------------------- 완결 판정(재설계 M3 S3-8 — closure)
class CloseAckBody(BaseModel):
    reason: str = Field(default="", max_length=closure_module.ACK_REASON_MAX)
    basis_hash: str = ""


def closure_payload(target_key: str, *, owner_sub: str | None = None, fresh: bool = False) -> dict:
    """`GET /targets/{key}/closure` 본체 — cells 대상은 완결 판정 캐시(`fresh` 면 그 자리에서 다시 센다, 없으면 처음 센다)와 확인
    목록(유효·낡음·취소), 패널 대상은 지금 판정(`registry.close_level`, 쓰지 않는다)에 flow 를 단다."""
    target = _target_row(target_key, owner_sub)
    store = get_store()
    if target["flow"] != "cells":
        return {**registry_module.close_level(store, target_key, persist=False), "flow": "panels"}
    data = (closure_module.close_level_cells(store, target_key, persist=True) if fresh
            else closure_module.cached(store, target_key) or closure_module.refresh(store, target_key))
    current = {q["item"]: q["basis_hash"] for q in data.get("qualifiers") or ()}
    acks = []
    for row in store.query("SELECT item, ack_at, ack_by, ack_reason, basis_n, basis_hash, revoked_by, revoked_at"
                           " FROM rr_close_acks WHERE target_key = ? ORDER BY ack_at, item", (target_key,)):
        state = ("revoked" if row["revoked_at"] is not None
                 else "valid" if current.get(row["item"]) == row["basis_hash"] else "stale")
        acks.append({**dict(row), "state": state})
    return {**data, "acks": acks}


@router.get("/targets/{target_key}/closure")
def get_closure(target_key: str, fresh: int = 0, ident: identity.Identity = Depends(identity.current)) -> dict:
    """완결 판정 — 레벨·잔여·표기·수(M3 S3-8). 진행판·MCP 는 캐시를 읽고 `fresh=1` 만 그 자리에서 다시 센다(파생 캐시를 다시 쓸 뿐
    사람 결정이 아니라 구성원의 읽기에도 연다 — 캐시가 없을 때의 첫 읽기도 같은 캐시를 쓴다, MB-1)."""
    return closure_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), fresh=bool(fresh))


def _closure_owner(target_key: str, ident: identity.Identity) -> tuple[str, dict]:
    """확인(ack)은 과제 소유자와 관리자만이다(편집자 403, 웹·REST 만 — MCP 쓰기 도구 없음)."""
    email = _require_user(ident)
    row = get_store().query_one("SELECT project_id, flow FROM rr_targets WHERE target_key = ?", (target_key,))
    missing = AppError("E404", f"타깃을 찾을 수 없습니다 — {target_key}.", 404)
    if row is None:
        raise missing
    if not _is_admin(ident):
        _member_or_missing(row["project_id"], email, "owner", missing)      # 남에게 과제 id 를 흘리지 않는다(review1 L2)
    _note_admin_write(ident, row["project_id"], "owner")
    if row["flow"] != "cells":
        raise AppError("ack_not_allowed", "완결 잔여 확인은 카드 대조 대상(flow='cells')에만 있다.", 422)
    return email, dict(row)


@router.post("/targets/{target_key}/closure/acks/{item}")
def post_closure_ack(target_key: str, item: str, body: CloseAckBody,
                     ident: identity.Identity = Depends(identity.current)) -> dict:
    """막음 잔여 한 종류를 확인한다 — 사유 필수(300자 안) · 확인 시점의 basis_hash(다르면 409 residual_changed) · rr_audit 한 행 ·
    캐시를 새로 쓴다."""
    email, row = _closure_owner(target_key, ident)
    store = get_store()
    with store.tx():
        out = closure_module.ack_residual(store, target_key, item, reason=body.reason, by=email,
                                          basis_hash=body.basis_hash)
        _audit(store, email, scope="target", subject_id=target_key, action="close.ack", project_id=row["project_id"],
               after={"item": item, "basis_hash": out["basis_hash"], "basis_n": out["basis_n"]},
               reason=body.reason.strip(), via=_admin_via(ident, row["project_id"], "owner"))
        level = closure_module.refresh(store, target_key)
    # 확인이 표기를 바꿨다 — 보고서 판(trigger ack)도 그 표기로 선다(review1 M4). 조립이 터져도 확인은 무르지 않는다.
    report = synth_module.safe_assemble(store, target_key, trigger="ack")
    return {**out, "level": level["level"], "level_label": level["level_label"],
            "report_version": report["version_no"] if report else None}


@router.delete("/targets/{target_key}/closure/acks/{item}")
def delete_closure_ack(target_key: str, item: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """확인 취소 — 행을 지우지 않고 표기한다 · rr_audit 한 행 · 캐시를 새로 쓴다."""
    email, row = _closure_owner(target_key, ident)
    store = get_store()
    with store.tx():
        out = closure_module.revoke_ack(store, target_key, item, by=email)
        _audit(store, email, scope="target", subject_id=target_key, action="close.ack.revoke",
               project_id=row["project_id"], before={"item": item}, after={"item": item, "revoked": True},
               via=_admin_via(ident, row["project_id"], "owner"))
        level = closure_module.refresh(store, target_key)
    report = synth_module.safe_assemble(store, target_key, trigger="ack")
    return {**out, "level": level["level"], "level_label": level["level_label"],
            "report_version": report["version_no"] if report else None}


# ---------------------------------------------------------------- 쟁점 · 종합 보고서(재설계 M3 S3-10 — REST 한 벌, MCP 가 같은 함수를 쓴다)
ISSUE_LIST_LIMIT = 100
ISSUE_LIST_MAX = 500
ISSUE_ACTIONS: tuple[str, ...] = ("queue", "skip")
ISSUE_REASON_MAX = 300


def _issue_row_out(issue: dict) -> dict:
    """쟁점 한 행의 바깥 모양(3.11) — 근거 원문(basis 의 인용)은 싣지 않고 분포만 싣는다."""
    basis = issue.get("basis") or {}
    dist = basis.get("distribution") or {}
    return {"issue_id": issue["issue_id"], "rank": issue["rank"], "types": list(issue.get("types") or ()),
            "p_class": issue["p_class"], "priority": issue["priority"], "anchor_cluster_key": issue["anchor_cluster_key"],
            "unit_id": issue["unit_id"], "state": issue["state"], "state_reason": issue["state_reason"],
            # 결과 칸은 원장 값 그대로다(결과가 없으면 null) — `_loads` 는 기본값의 형만 받아 기본값을 None 으로 주면 늘 None 이었다
            # (화면 세션 FE-18 · 청할 것 1).
            "outcome": issue["outcome"], "outcome_json": _loads(issue.get("outcome_json"), {}) or None,
            "distribution": {"raisers": len(basis.get("raisers") or ()),
                             "raisers_by_domain": dist.get("raisers_by_domain") or {},
                             "by_judgement_claimed": dist.get("by_judgement_claimed") or {},
                             "by_severity": dist.get("by_severity") or {},
                             "opposers": len(basis.get("opposers") or ())},
            "panel_id": issue["panel_id"],
            "seats": [{"key": s.get("key"), "domain": s.get("domain"), "issue_role": s.get("issue_role")}
                      for s in _loads(issue.get("seats_json"), []) or ()],
            "selected_round": issue["selected_round"], "attempts": issue["attempts"], "charged": issue["charged"],
            # 패널이 판정한 뒤 근거가 바뀐 쟁점(review1 H3) — 등록부 · 보고서와 같은 표기를 행에도 싣는다(조합 검토 L3).
            "reargue": _reargue_out(issue)}


def _reargue_out(issue: dict) -> dict | None:
    reraised = _loads(issue.get("reraised_json"), {}) or {}
    return {"label": registry_module.reargue_label(reraised), **reraised} if reraised else None


def ledger_rev(rows: list[dict]) -> str:
    """쪽을 잇는 동안 원장이 바뀌었는지 — 거른 목록 전부(쪽으로 나누기 전)의 지문(review1 L3). 쪽마다 같은 값이면 쪽을 이은 것이 한
    시점의 목록이고, 앞 쪽과 다르면 그사이 러너·사람이 원장을 바꾼 것이라 offset 0 부터 다시 받는다."""
    return sha256_hex(canonical_json(rows))[:16]


def issues_payload(target_key: str, *, owner_sub: str | None = None, state: str | None = None, p_class: str | None = None,
                   type: str | None = None, limit: int = ISSUE_LIST_LIMIT, offset: int = 0) -> dict:  # noqa: A002 — REST 쿼리 이름
    """`GET /targets/{key}/issues` 본체 — MCP `risk_get_issues` 와 같은 함수. 쟁점 id 순(쪽을 잇는 안정 열쇠 — 러너가 다시 고르며 바꾸는
    순위로 나누면 쪽 사이에 행이 빠지거나 겹친다, review1 L3 — 순위는 행의 rank), 상한 뒤는 `next_offset`, 쪽마다 `ledger_rev`."""
    _target_row(target_key, owner_sub)
    store = get_store()
    rows = issues_module.issue_rows(store, target_key, [s.strip() for s in str(state).split(",") if s.strip()] if state
                                    else None)
    if p_class:
        rows = [r for r in rows if r["p_class"] == p_class]
    if type:
        rows = [r for r in rows if type in (r.get("types") or ())]
    rows.sort(key=lambda r: str(r["issue_id"]))
    take = max(1, min(int(limit or ISSUE_LIST_LIMIT), ISSUE_LIST_MAX))
    start = max(0, int(offset or 0))
    page = rows[start:start + take]
    used = issues_module.cap_used(store, target_key)
    out = {"target_key": target_key, "total": len(rows), "limit": take, "offset": start, "ledger_rev": ledger_rev(rows),
           "cap": {"base": int(config.settings.risk_issue_panel_cap), "hard": int(config.settings.risk_issue_panel_hard_cap),
                   "run": used["P1"] + used["other"]},
           "rows": [_issue_row_out(r) for r in page]}
    if start + len(page) < len(rows):
        out["next_offset"] = start + len(page)
    return out


@router.get("/targets/{target_key}/issues")
def get_issues(target_key: str, state: str | None = None, p_class: str | None = None, type: str | None = None,  # noqa: A002
               limit: int = ISSUE_LIST_LIMIT, offset: int = 0,
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """쟁점 목록 — 유형·등급·상태·결과·분포·좌석(근거 원문은 싣지 않는다)."""
    return issues_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), state=state,
                          p_class=p_class, type=type, limit=limit, offset=offset)


class IssueActionBody(BaseModel):
    action: str
    reason: str = Field(default="", max_length=ISSUE_REASON_MAX)


@router.put("/issues/{issue_id}")
def put_issue(issue_id: str, body: IssueActionBody, ident: identity.Identity = Depends(identity.current)) -> dict:
    """사람의 쟁점 결정(editor, 사유 필수) — queue: 상한 밖·끝난 쟁점을 다시 대기로(상한을 넘기는 사람의 결정 — 살아 있는 GLM 쟁점
    잡이 없으면 GLM 잡을 세운다 — 살아 있는 claude 쟁점 잡에는 붙지 않는다, XR-12) · skip: 건너뛴다(skipped — 완결 잔여에 든다). rr_audit
    한 행."""
    store = get_store()
    row = store.query_one("SELECT target_key, state FROM rr_issues WHERE issue_id = ?", (issue_id,))
    missing = AppError("E404", f"쟁점을 찾을 수 없습니다 — {issue_id}.", 404)
    if row is None:
        raise missing
    try:
        email, target = _editable_target(str(row["target_key"]), ident)
    except AppError as exc:
        # 남의 과제의 쟁점은 없는 쟁점과 같은 답이다 — 쟁점 id 만 준 사람에게 과제 id 를 알리지 않는다(셀 꾸러미 risk_job_action 과 같은 규칙).
        if exc.http_status == 404:
            raise missing from None
        raise
    if body.action not in ISSUE_ACTIONS:
        raise AppError("E100", f"action 은 {list(ISSUE_ACTIONS)} 가운데 하나다 — {body.action!r}.", 422)
    reason = body.reason.strip()
    if not reason:
        raise AppError("reason_required", "쟁점을 올리거나 건너뛰려면 사유가 필요합니다(300자 안).", 422)
    if row["state"] in issues_module.IN_FLIGHT_STATES:
        raise AppError("issue_in_flight", f"편성·도는 쟁점은 바꾸지 않는다 — {row['state']}.", 409)
    state = "queued" if body.action == "queue" else "skipped"
    job = None
    with store.tx():
        # 다시 줄 세우기는 charged 를 0 으로 돌린다 — 앞 시도의 실패를 새 회차의 몫으로 세지 않는다(조합 검토 M2).
        store.execute("UPDATE rr_issues SET state = ?, state_reason = ?, status_source = 'human', decided_by = ?,"
                      " decided_at = ?, reason = ?, charged = CASE WHEN ? = 'queued' THEN 0 ELSE charged END, updated_at = ?"
                      " WHERE issue_id = ?",
                      (state, "human", email, now_epoch(), reason, state, now_epoch(), issue_id))
        issues_module._sync_registry(store, target["target_key"])
        _audit(store, email, scope="target", subject_id=target["target_key"], action=f"issue.{body.action}",
               project_id=target["project_id"], before={"issue_id": issue_id, "state": row["state"]},
               after={"issue_id": issue_id, "state": state}, reason=reason, via=_admin_via(ident, target["project_id"]))
        # 쟁점 상태가 완결의 수 · 잔여(쟁점 진행 · 미토의)를 바꿨다 — 완결 캐시를 같은 트랜잭션에서 새로 쓴다. 종전에는 캐시가 그대로라
        # 진행판 level_label · qualifiers 가 낡고 그 캐시의 basis_hash 로 보낸 확인이 409 residual_changed 였다(화면 세션 청할 것 2).
        # 사람이 세우는 쟁점 잡은 사슬 표지가 없어(chain_json NULL) 완결이 읽는 값을 바꾸지 않는다 — 잡보다 먼저 써도 된다.
        closure_module.refresh(store, target["target_key"])
    if body.action == "queue":
        # 사람이 올린 쟁점은 GLM 이다(XR-10 · XR-12) — 살아 있는 claude 쟁점 잡에 붙지 않는다(그 잡은 제 사슬 걸음의 몫만 돌고, 사람이
        # 정한 쟁점은 그 몫이 아니다). 살아 있는 GLM 쟁점 잡이 있으면 그 잡, 없으면 GLM 쟁점 잡을 세운다.
        live = store.query_one(f"SELECT id FROM rr_jobs WHERE target_key = ? AND mode = 'issues' AND state IN"
                               f" ({','.join('?' * len(runner.LIVE_JOB_STATES))}) AND {issues_module.NOT_CLAUDE_SQL} LIMIT 1",
                               (target["target_key"], *runner.LIVE_JOB_STATES))
        job = live["id"] if live is not None else issues_module.create_issues_job(
            store, target["target_key"], owner_sub=target["owner_sub"], requester_sub=email)["job_id"]
    return {"issue_id": issue_id, "state": state, "job_id": job}


REPORT_PAGE_CHARS = expert_report.PAGE_CHARS


def report_source(target_key: str, *, owner_sub: str | None = None, version: int | None = None) -> tuple[dict, dict]:
    """종합 보고서 판(없으면 404 report_absent) — (머리 칸, 저장된 판)."""
    _target_row(target_key, owner_sub)
    report = synth_module.report_source(get_store(), target_key, version=version)
    if report is None:
        raise AppError("report_absent", "이 대상에는 종합 보고서 판이 아직 없다 — POST /targets/{key}/report 로 만든다.", 404)
    meta = {"target_key": target_key, "version": report["version_no"], "report_uid": report["report_uid"],
            "title": report["title"], "level_label": report["level_label"], "narrative_state": report["narrative_state"],
            "trigger": report["trigger"], "counts": report["counts"], "created_at": report["created_at"]}
    if config.ra_report_draft_enabled():
        # RA 초안의 문이 켜진 박스에서만 — 그 판을 RA 초안으로 보낸 기록(보낸 적 없으면 null). 꺼진 박스의 답은 종전 그대로다.
        meta["ra"] = report_ra.view_of(get_store(), report["report_uid"])
    return meta, report


def report_render(report: dict, *, part: str, page_chars: int = REPORT_PAGE_CHARS) -> list[dict]:
    return synth_module.render_pages(report, page_chars, part=part)


def report_envelope(meta: dict, pages: list[dict], page_no: int, *, part: str) -> dict:
    """쪽 하나 — 머리 칸 + {format:'md', part, pages_total, page_no, next_page?, page}."""
    if not 1 <= int(page_no) <= len(pages):
        raise AppError("E100", f"page 는 1 ~ {len(pages)} 가운데 하나다 — {page_no!r}.", 422, detail={"pages_total": len(pages)})
    out = {**meta, "format": "md", "part": part, "pages_total": len(pages), "page_no": int(page_no),
           "page": pages[int(page_no) - 1]}
    if int(page_no) < len(pages):
        out["next_page"] = int(page_no) + 1
    return out


def report_payload(target_key: str, *, owner_sub: str | None = None, version: int | None = None, page: int = 1,
                   part: str = "summary", format: str = "md") -> dict:  # noqa: A002 — REST 쿼리 이름
    """`GET /targets/{key}/report` 본체 — md 는 쪽 하나(`next_page` 로 이어 받는다), json 은 판 전체(쪽 모양 그대로). `version` 이
    지금 판과 다르면 409 report_version_moved(쪽을 받는 사이 새 판이 섞이지 않게)."""
    if format not in REPORT_FORMATS:
        raise AppError("E100", f"format 은 {list(REPORT_FORMATS)} 가운데 하나다 — {format!r}.", 422)
    meta, report = report_source(target_key, owner_sub=owner_sub)
    check_report_version(meta, version)
    if format == "json":
        return {**meta, "format": "json", "pages": report["pages"]}
    return report_envelope(meta, report_render(report, part=part), page, part=part)


@router.get("/targets/{target_key}/report")
def get_report(target_key: str, version: int | None = None, page: int = 1, part: str = "summary", format: str = "md",  # noqa: A002
               ident: identity.Identity = Depends(identity.current)) -> dict:
    """종합 보고서(앱 사본이 정본) — 쪽마다 25,000자 안, 쪽을 이으면 part 전체다."""
    return report_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), version=version, page=page,
                          part=part, format=format)


class ReportBody(BaseModel):
    refresh_summaries: bool = False


@router.post("/targets/{target_key}/report")
def post_report(target_key: str, body: ReportBody = ReportBody(),
                ident: identity.Identity = Depends(identity.current)) -> dict:
    """보고서를 다시 낸다(editor) — refresh_summaries 가 거짓이면 지금 원장으로 코드 조립 판(trigger manual)을 그 자리에서, 참이면
    종합 잡(영역 요약 → 과제 종합 → 판)을 세운다."""
    email, target = _editable_target(target_key, ident)
    if target["flow"] != "cells":
        raise AppError("flow_mismatch", "종합 보고서 판은 카드 대조 대상(flow='cells')에만 있다 — 패널 대상은 통합 보고서다.", 422)
    store = get_store()
    if body.refresh_summaries:
        return {"target_key": target_key, **synth_module.create_synth_job(store, target_key, owner_sub=target["owner_sub"],
                                                                           requester_sub=email)}
    return {"target_key": target_key, **synth_module.assemble_report(store, target_key, trigger="manual")}


# ---------------------------------------------------------------- 종합 보고서 → Report Archive 초안(사용자 결정 2026-11-21 · 11-22 — 기본 꺼짐)
# 문만 짓고 기본은 끈다(HWAXRISK_RA_REPORT_DRAFT — docs/ra-report-draft.md). **이 앱은 RA 에 쓰지 않는다** — 쓰는 것은 포털이다(사용자 결정
# 11-22 — 포털이 그 사람 명의로, 챗 '/보고서' 와 같은 길. 앱에 쓰기 토큰을 두지 않는다). 앱은 두 창구만 둔다 — 재료 내주기(쪽 · 제목 · 태그 ·
# 템플릿과 「보내는 중」 잡기)와 결과 적기(원장 rr_reports.ra_*). 둘 다 켠 박스에서만 · 그 대상의 편집자 이상 · 쓰기 문이 스위치보다 먼저다.
# 포털은 두 창구를 그 사람 신원으로 부른다 — 게이트웨이의 사람별 위임(MCP — entry.require_delegate)이 그 길이다. REST 로는 두지 않는다
# (허브 Caddy 를 지나는 포털 PAT 는 이 앱이 사람으로 풀지 못한다 — 허브 /auth/me 가 포털 PAT 를 받지 않는다). 한 판에 초안 하나다.
# 비공개 과제 · 폐기된 과제의 보고서는 내주지 않는다(지금 관례 — 재설계 권고값).
def _ra_draft_gate(target_key: str, ident: identity.Identity) -> tuple[str, dict]:
    """두 창구의 문 — 쓰기 문이 먼저다(남에게는 없는 대상과 같은 404, 보기에게는 403 — 문이 꺼져 있어도 그 대상이 있는지를 흘리지 않는다).
    그다음이 박스 스위치다. (부른 사람 이메일, 대상 행)."""
    email, target = _editable_target(target_key, ident)
    if not config.ra_report_draft_enabled():
        raise AppError("ra_report_off",
                       "종합 보고서를 RA 초안으로 보내는 문이 이 박스에서 꺼져 있다(기본값) — 켜려면 knobs.env 에"
                       " HWAXRISK_RA_REPORT_DRAFT=1 을 적고 앱을 다시 띄운다.", 409)
    return email, target


def report_ra_material(target_key: str, *, version: int | None, ident: identity.Identity) -> dict:
    """내주기(MCP risk_report_ra_material 의 본체) — 그 대상의 지금 종합 보고서 판을 RA 초안으로 만들 재료를 내주고 「보내는 중」 을 잡는다.
    {target_key, report_uid, version, already, ra} — already 가 참이면 이미 다 실린 판이다(재료 없음 · 아무것도 잡지 않는다). 거짓이면
    {title, tags, template{id, version}, pages[{블록: [글…]}], pages_total} 가 함께 오고, 앞 시도가 RA 에 초안을 남겼을 수 있으면 orphan_possible 이
    참이다. 이 호출은 RA 에 아무것도 보내지 않는다."""
    email, target = _ra_draft_gate(target_key, ident)
    store = get_store()
    report = synth_module.report_source(store, target_key)
    if report is None:
        raise AppError("report_absent", "이 대상에는 종합 보고서 판이 아직 없다 — POST /targets/{key}/report 로 만든다.", 404)
    check_report_version({"version": report["version_no"]}, version)
    out = {"target_key": target_key, "report_uid": report["report_uid"], "version": report["version_no"]}
    existing = report_ra.view_of(store, report["report_uid"])
    if existing is not None and existing["state"] == "sent":
        return {**out, "already": True, "ra": existing}
    if registry_module.target_purged(store, target_key):
        raise AppError("project_purged", f"폐기된 과제의 보고서는 RA 로 보내지 않는다 — {target_key}.", 409)
    project = store.query_one("SELECT mcp_visibility FROM rr_projects WHERE id = ?", (target["project_id"],))
    if project is None or project["mcp_visibility"] != "org":
        raise AppError("ra_report_withheld",
                       "비공개 과제의 보고서는 RA 에 올리지 않는다(지금 관례) — 과제를 조직 공개로 바꾼 뒤 다시 부른다. 보고서는 앱에서 읽는다.",
                       409)
    got = report_ra.material(store, report["report_uid"], actor=email, template=config.ra_report_template())
    if not got.pop("orphan_possible", False):
        return {**out, **got}
    # 앞 시도가 답을 잃어 RA 에 초안을 남겼을 수 있다 — 그 사람의 RA 내 공간에 같은 제목의 초안이 둘이면 하나를 지운다.
    return {**out, **got, "orphan_possible": True}


class RaRecordBody(BaseModel):
    """적기의 본문 — 포털이 RA 에 쓴 결과(사실만 — 상태 낱말은 앱이 정한다)."""
    report_uid: str = Field(min_length=1, max_length=64)
    report_id: int | None = None                 # RA 초안 번호
    url: str | None = Field(default=None, max_length=300)     # RA 가 준 주소(/w/<공간>/reports/<번호>)
    pages_sent: int | None = None                # RA 에 실린 쪽 수
    error_reason: str | None = Field(default=None, max_length=40)    # 멈춘 까닭 낱말
    error_text: str | None = Field(default=None, max_length=report_ra.ERROR_MAX)
    outcome_unknown: bool = False                # 초안을 만드는 호출의 결과를 모른다(불통 · 시간 초과)


def report_ra_record(target_key: str, body: RaRecordBody, *, ident: identity.Identity) -> dict:
    """적기(MCP risk_report_ra_record 의 본체) — 포털이 RA 에 쓴 결과를 원장에 적는다. 재료를 받아 간 그 사람만 적는다(아니면 409
    ra_report_not_claimed). {target_key, report_uid, version, created, ra}. 감사 행(report.ra_draft)은 RA 에 실린 쪽이 늘었을 때만 한 줄이다."""
    email, target = _ra_draft_gate(target_key, ident)
    store = get_store()
    row = store.query_one("SELECT version_no FROM rr_reports WHERE report_uid = ? AND target_key = ?", (body.report_uid, target_key))
    if row is None:
        raise AppError("report_absent", f"이 대상에 그 보고서 판이 없다 — {body.report_uid}.", 404)
    error = None
    if body.error_reason or body.error_text:
        error = {"reason": body.error_reason or "failed", "text": body.error_text or ""}
    got = report_ra.record(store, body.report_uid, actor=email, report_id=body.report_id, url=body.url, pages_sent=body.pages_sent,
                           error=error, unknown=bool(body.outcome_unknown))
    ra = got["ra"] or {}
    if got["advanced"]:
        channel_name = AUDIT_CHANNELS.get(ident.source, "rest")
        _audit(store, target["owner_sub"], scope="target", subject_id=target_key, project_id=target["project_id"],
               action="report.ra_draft",
               after={"report_uid": body.report_uid, "version": row["version_no"], "ra_report_id": ra.get("report_id"),
                      "state": ra.get("state"), "pages_sent": ra.get("pages_sent"), "pages_total": ra.get("pages_total"),
                      "template": ra.get("template")},
               channel=channel_name, actor_verified=channel_name != "mcp", actor=email, via=_admin_via(ident, target["project_id"]))
    return {"target_key": target_key, "report_uid": body.report_uid, "version": row["version_no"], "created": got["created"],
            "ra": got["ra"]}


# ---------------------------------------------------------------- 어휘 쪽(재설계 M3 S3-10 — MCP risk_taxonomy 의 와이어 한도)
TAXONOMY_PARTS: tuple[str, ...] = ("index", "mechanism", "mech_owners", "maps", "labels")


def taxonomy_payload(part: str = "index", *, offset: int = 0, limit: int | None = None) -> dict:
    """통제 어휘를 쪽으로 — index(메커니즘 밖의 축 전부 · 어휘 색인 · 배정표 머리) · mechanism(메커니즘 행) · mech_owners(메커니즘 →
    영역 배정표와 승인 상태 review_status) · maps(동의어·실패 사상) · labels(축별 표기 규칙 — RK-07). 행이 긴 쪽은 limit·offset 으로 나눈다(자르지 않는다)."""
    if part not in TAXONOMY_PARTS:
        raise AppError("E100", f"part 는 {list(TAXONOMY_PARTS)} 가운데 하나다 — {part!r}.", 422)
    doc = taxonomy.load_taxonomy()
    meta = taxonomy.mech_owners_meta()
    head = {"asset_version": taxonomy.ASSET_VERSION, "taxonomy_version": doc.get("taxonomy_version"), "part": part,
            "parts": list(TAXONOMY_PARTS), "mech_owners": meta}
    if part == "index":
        axes = {k: v for k, v in (doc.get("axes") or {}).items() if k != "mechanism"}
        return {**head, "axes": axes, "mechanism_count": len((doc.get("axes") or {}).get("mechanism") or ()),
                "enum_defaults": doc.get("enum_defaults"), "priority_weights": doc.get("priority_weights"),
                "vocab": taxonomy.vocab_index(), "promotable_axes": character.promotable_axes()}
    if part == "maps":
        return {**head, "synonyms": doc.get("synonyms"), "failure_map": doc.get("failure_map"), "voc_map": doc.get("voc_map")}
    if part == "labels":
        # 축별 표기 규칙(RK-07 — HWAXPortal docs/request-1117) — 등급 · 증거 유형 · 주의 등급 · 판정의 표시 글과 SP 판정 키.
        return {**head, "labels": labels.labels_payload()}
    rows = (list((doc.get("axes") or {}).get("mechanism") or ()) if part == "mechanism"
            else list(taxonomy.load_json(taxonomy.MECH_OWNERS_ASSET).get("rows") or ()))
    start = max(0, int(offset or 0))
    page = rows[start:] if limit is None else rows[start:start + max(1, int(limit))]
    out = {**head, "total": len(rows), "offset": start, "rows": page}
    if start + len(page) < len(rows):
        out["next_offset"] = start + len(page)
    return out


def _live_signal(store, state: str, signal: Any) -> dict | None:
    """잡 행에 적힌 마지막 신호 — 그 패널이 지금 도는 동안에만 싣는다. 아니면 None 이다.

    `progress_json` 은 패널이 닫혀도 지워지지 않고, 잡은 패널 사이에도 running 이다. 닫힌 패널의 신호를 그대로 실으면
    다음 패널 자리를 기다리는 멀쩡한 잡이 '몇 시간째 신호 없음' 으로 읽힌다. `frame_idle_s`·`event_idle_s` 는 그 시각에서
    지금까지의 초다(서버 시계) — 시각만 주면 읽는 쪽의 시계에 기대야 '몇 분 전' 을 말할 수 있다. 러너가 1분
    간격으로 적으므로(runner.PROGRESS_WRITE_INTERVAL_S) 건강한 패널에서도 `frame_idle_s` 는 80초 안팎까지 간다 —
    '신호 없음' 은 그 간격의 몇 배를 넘겼을 때 말한다.
    """
    if state != "running" or not isinstance(signal, dict) or not signal.get("panel_id"):
        return None
    if store.query_one("SELECT id FROM rr_panels WHERE id = ? AND status = 'running'", (signal["panel_id"],)) is None:
        return None
    now = now_epoch()
    return {**signal, **{f"{key}_idle_s": None if signal.get(f"last_{key}_at") is None
                         else max(0, now - int(signal[f"last_{key}_at"])) for key in ("frame", "event")}}


# ================================================================ 카드 대조 검토 — 진행판·셀·전문가·보고서(재설계 M2 S12)
# 웹과 Claude 가 같은 함수로 검토를 지켜보고 보고서를 읽는다(D-23 — 입구 둘, 원장 하나). 전부 DB 읽기다(LLM·네트워크 없음).
REVIEW_JOB_PROGRESS_KEYS: tuple[str, ...] = ("packs", "experts", "cells", "calls", "breaker", "server")
CELL_LIST_LIMIT_DEFAULT, CELL_LIST_LIMIT_MAX = 500, 2000
# 셀 목록 행에서 빼는 열 — 선점(내부 값)과 JSON 열(훑기·카드 밖 줄·메커니즘·넘김·표본 — 셀 하나 경로가 준다).
CELL_LIST_HIDDEN: tuple[str, ...] = ("lease_owner", "route_json", "extras_json", "mechs_json", "handoffs_json", "sample_json")
# MCP risk_get_cells 의 행 — 격자를 읽는 칸만(행이 짧아야 와이어 25,000자 안에 많이 싣는다). 이름은 S1 열 그대로다.
CELL_BRIEF_COLUMNS: tuple[str, ...] = (
    "unit_id", "unit_seq", "agent_key", "domain", "state", "basis", "route", "route_forced", "run_id", "tries", "charged",
    "error_code",
    "cards_expected", "cards_judged", "n_fail", "n_warning", "n_undetermined", "n_ok", "n_na", "n_offcard", "truncated",
    "offcard_state", "quote_ok", "quote_n", "refs_ok", "refs_n", "updated_at")
# 전문가 머리 목록에서 빼는 열 — 보고서 본문·계획·훑기·요약 글(보고서 경로가 준다)·선점.
EXPERT_LIST_HIDDEN: tuple[str, ...] = ("report_gz", "plan_json", "sweep_json", "summary_md", "stats_json", "lease_owner")
REPORT_FORMATS: tuple[str, ...] = ("md", "json")
_PACK_COUNTS = ("cards_total", "checkable_n", "background_n", "unrenderable_n")


def _table_columns(store: Any, table: str) -> list[str]:
    """표의 열 이름(DDL 순서)."""
    return [r["name"] for r in store.query(f"PRAGMA table_info({table})")]


def _parsed_json_columns(row: dict) -> dict:
    """`*_json` 열의 글을 값으로 편다(이름은 열 그대로). 읽지 못하는 글은 그대로 둔다."""
    out = dict(row)
    for key, value in row.items():
        if key.endswith("_json") and isinstance(value, str) and value:
            try:
                out[key] = json.loads(value)
            except ValueError:
                pass
    return out


def _pack_counts(store: Any, heads: list[dict]) -> dict[str, dict]:
    """전문가 → 얼린 카드 묶음의 카드 수 {cards_total(본문 있는 카드), checkable_n, background_n, unrenderable_n}. 묶음 전이면 없다."""
    out: dict[str, dict] = {}
    for head in heads:
        if not head.get("pack_hash"):
            continue
        row = store.query_one("SELECT cards_total, checkable_n, unrenderable_n FROM rr_card_packs WHERE agent_key = ?"
                              " AND pack_key = ?", (head["agent_key"], head["pack_hash"]))
        if row is not None:
            out[head["agent_key"]] = {"cards_total": int(row["cards_total"]), "checkable_n": int(row["checkable_n"]),
                                      "background_n": int(row["cards_total"]) - int(row["checkable_n"]),
                                      "unrenderable_n": int(row["unrenderable_n"])}
    return out


def review_order_payload(store: Any, target_key: str) -> list[dict]:
    """검토 순서(`planner.review_order` — 영역 · 영역 안 순위 · tier · 입력 결손) + 머리 상태와 얼린 묶음의 카드 수(묶음 전이면 None).
    파일럿의 영역 대표를 사람이 고르는 표다(M2.md 5절 #11 · #24 — 코드가 고르지 않는다)."""
    heads = [dict(r) for r in store.query("SELECT agent_key, state, pack_hash FROM rr_expert_reports WHERE target_key = ?",
                                          (target_key,))]
    state_of = {h["agent_key"]: h["state"] for h in heads}
    packs = _pack_counts(store, heads)
    return [{**row, "state": state_of.get(row["agent_key"]),
             "cards_total": (packs.get(row["agent_key"]) or {}).get("cards_total"),
             "checkable_n": (packs.get(row["agent_key"]) or {}).get("checkable_n")}
            for row in planner.review_order(store, target_key)]


# MCP 진행판·길잡이에 싣는 검토 순서 — 영역마다 영역 안 순위 1~이 값(R3B-1). 로스터 전원(359명이면 와이어 약 9만 자)을 실으면
# risk_get_coverage·risk_next_step 이 MCP 결과 상한(25,000자)을 넘어 본문을 잃는다. 전부는 risk_get_coverage(order_offset=…) 쪽이다.
REVIEW_ORDER_TOP = 3


def review_order_brief(order: list[dict], *, top: int = REVIEW_ORDER_TOP) -> dict:
    """MCP 의 검토 순서(R3B-1) — {order[영역 안 순위 1~top 인 행, 검토 순서 그대로 · 입력 결손 전문가도 싣는다], order_page{total,
    shown, top_per_domain, input_gap_n, by_domain{영역: {total, input_gap_n}}, next_order_offset?}}. 행 모양은 REST 진행판의
    `review.order` 행 그대로다. 싣지 않은 행이 있으면 `next_order_offset`(0)이 전부를 쪽으로 받는 자리다. REST 진행판은 전부를 싣는다."""
    by_domain: dict[str, dict[str, int]] = {}
    for row in order:
        tally = by_domain.setdefault(str(row["domain"]), {"total": 0, "input_gap_n": 0})
        tally["total"] += 1
        tally["input_gap_n"] += 1 if row.get("input_gaps") else 0
    rows = [row for row in order if isinstance(row.get("rank_in_domain"), int) and row["rank_in_domain"] <= top]
    page = {"total": len(order), "shown": len(rows), "top_per_domain": top,
            "input_gap_n": sum(1 for row in order if row.get("input_gaps")), "by_domain": dict(sorted(by_domain.items()))}
    if len(rows) < len(order):
        page["next_order_offset"] = 0
    return {"order": rows, "order_page": page}


def review_order_page(order: list[dict], offset: int, limit: int) -> dict:
    """검토 순서 전부의 한 쪽(R3B-1) — {order[offset 부터 limit 행], order_page{total, offset, shown, next_order_offset?}}."""
    skip = max(0, int(offset))
    rows = order[skip:skip + max(1, int(limit))]
    page = {"total": len(order), "offset": skip, "shown": len(rows)}
    if skip + len(rows) < len(order):
        page["next_order_offset"] = skip + len(rows)
    return {"order": rows, "order_page": page}


def _review_job_payload(job: dict) -> dict:
    """검토 잡 한 줄 — 행의 보류 열과 진행판(`rr_jobs.progress_json`, 루프가 60초마다 다시 센 값)을 그대로 옮긴다(여기서 원장을
    다시 세지 않는다). `signal.workers` 는 도는 호출마다의 마지막 신호이고 `*_idle_s` 는 그 시각에서 지금까지의 초다(서버 시계).
    끝난 잡은 signal 이 None 이다."""
    progress = _loads(job.get("progress_json"), {})
    params = _loads(job.get("params_json"), {})
    signal = None
    if job["state"] in RUNNING_JOB_STATES:
        now = now_epoch()
        workers = [w for w in progress.get("workers") or [] if isinstance(w, dict)]
        signal = {"workers": [{**w, **{f"{key}_idle_s": None if w.get(f"last_{key}_at") is None
                                       else max(0, now - int(w[f"last_{key}_at"])) for key in ("frame", "event")}}
                              for w in workers]}
    return {"id": job["id"], "mode": review_runner.MODE, "state": job["state"], "hold_code": job["hold_code"],
            "hold_until": job["hold_until"], "hold_n": int(job["hold_n"] or 0), "error": job["error"],
            "credential_email": job["credential_email"], "scope": params.get("scope") or {},
            # 사슬 표지(params.chain — M3 코드가 세운 잡) — 끝나면 쟁점 → 종합이 저절로 선다. false 는 M2 시절 잡이라 사람이 사슬을 시작한다
            # (chain.chain_marked · 길잡이와 같은 판정 — 화면 세션 청할 것 4).
            "chain": params.get("chain") is True,
            **job_llm_view(params),
            "phase": progress.get("phase"), "progress": {
                **{k: progress.get(k) for k in REVIEW_JOB_PROGRESS_KEYS},
                # 다시 연 셀의 몫 — 잡 params 에서 읽는다(멈춘 잡은 루프가 진행판을 다시 세지 않는다, 반대 검토 4차 MEDIUM 2 · D-49)
                "reopened_extra": review_runner.reopen_budget(params, max_calls=int(config.settings.risk_review_max_calls))},
            "waiting": progress.get("waiting"), "signal": signal}


MCP_JOB_NAMES = 5          # MCP 답의 잡 범위 목록 칸마다 앞 몇 이름
MCP_JOB_WORKERS = 3        # MCP 답의 워커 신호 앞 몇


def _mcp_heads(value: dict) -> dict:
    """목록 칸마다 앞 MCP_JOB_NAMES 개와 수(`<칸>_n`) — MCP 답이 런과 함께 자라지 않게(잡 범위 · 완결 잔여). REST 는 전부를 싣는다."""
    out: dict[str, Any] = {}
    for key, item in value.items():
        if isinstance(item, list):
            out[key], out[f"{key}_n"] = item[:MCP_JOB_NAMES], len(item)
        else:
            out[key] = item
    return out


def mcp_job_brief(job: Any) -> Any:
    """MCP 답의 검토 잡 칸(진행판 review.job · 길잡이 facts.review_job) — 범위(scope)의 목록 칸과 도는 워커 신호를 수와 앞 몇으로
    줄인다(359명 전원 범위 · 워커 8 이면 와이어 25,000자를 넘었다 — 반대 검토 MEDIUM 12, 사용자 결정). REST 진행판은 전부를 싣는다."""
    if not isinstance(job, dict):
        return job
    out = dict(job)
    out["scope"] = _mcp_heads(job.get("scope") or {})
    signal = job.get("signal")
    if isinstance(signal, dict) and isinstance(signal.get("workers"), list):
        workers = signal["workers"]
        out["signal"] = {**signal, "workers_n": len(workers),
                         "workers": [{k: w.get(k) for k in ("agent_key", "purpose", "unit_id", "call_kind", "frame_idle_s",
                                                           "event_idle_s") if k in w}
                                     for w in workers[:MCP_JOB_WORKERS] if isinstance(w, dict)]}
    return out


def mcp_qualifiers(qualifiers: list[dict]) -> list[dict]:
    """MCP 답의 완결 잔여(진행판 qualifiers) — 미토의 쟁점 문장 · 몰린 칸 · 쟁점 id 같은 목록 칸을 앞 몇과 수로 줄인다(review1 M9 — 미토의
    쟁점 300건이면 문장만으로 진행판이 와이어 25,000자를 넘었다). 수 · 표기 · 확인 상태는 그대로다. 전부는 REST
    GET /api/targets/{key}/closure 다."""
    return [_mcp_heads(q) for q in qualifiers]


def _quality_summary(quality: Any) -> dict | None:
    """진행판의 품질 블록(루프가 60초마다 `progress_json.quality` 에 넣는다 — M2.md 5절 #16) 요약 — 문면과 기준 밖 항목. 수치 전체는
    문면 줄마다 같은 수다(review_quality.render_text). 카드 폭포는 `review.cards` 칸이다."""
    if not isinstance(quality, dict):
        return None
    result = quality.get("json") if isinstance(quality.get("json"), dict) else {}
    return {"job_id": quality.get("job_id"), "computed_at": quality.get("computed_at"), "title": quality.get("title"),
            "text": quality.get("text"), "policy_version": result.get("policy_version"),
            "ledger_hash": result.get("ledger_hash"), "out_of_bounds": result.get("out_of_bounds") or [],
            "unchecked": result.get("unchecked") or []}


def review_payload(store: Any, target_key: str, flow: str | None) -> dict | None:
    """진행판의 `review` 칸 — 셀 원장이 없는 패널 방식 대상은 None(패널 대상 응답은 이 칸만 더해진다 — D-24). 카드 대조 대상은 검토
    잡 전에도 낸다(검토 순서를 보고 범위를 고른다 — #24).

    {units, cells{total, by_state, by_basis, in_scope, out_of_scope_pending, failed_open, form_only}, experts{total, by_state},
    cards(카드 폭포 | None), quality(요약 | None), order[…], dispositions{retried, skipped}, filter{mode, approved, would_filter,
    filtered, audited, audit{…}, shadow{…}, widened, off}, noinput{experts, cells, by_outcome}, job(가장 최근 검토 잡 | None)}.
    셀·전문가 셈은 활성 단위로 센 원장 값,
    카드 폭포·품질은 그 잡의 진행판(`progress_json.quality`)에서 읽는다(5초 폴링이 원장을 다시 세지 않는다)."""
    has_cells = store.query_one("SELECT 1 FROM rr_review_cells WHERE target_key = ? LIMIT 1", (target_key,)) is not None
    if flow != "cells" and not has_cells:
        return None
    summary = review_cells.review_summary(store, target_key)
    # 같은 초에 선 두 검토 잡은 넣은 차례(rowid)로 가른다 — id(uuid)로 가르면 앞 잡을 보였다(화면 세션 청할 것 3, chain_stage 와 같다).
    job = store.query_one(
        "SELECT id, state, hold_code, hold_until, hold_n, error, credential_email, params_json, progress_json FROM rr_jobs"
        " WHERE target_key = ? AND mode = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", (target_key, review_runner.MODE))
    job = dict(job) if job is not None else None
    quality = _loads(job["progress_json"], {}).get("quality") if job is not None else None
    cards = (quality.get("json") or {}).get("cards") if isinstance(quality, dict) else None
    # 칸 집계 옆에 '형식만 채운 칸' 을 같이 싣는다 — 검토 수만 따로 인용할 수 있는 칸을 두지 않는다(WP5b 3.11.3 규칙 3, R3B-10).
    # 값은 품질 블록과 같은 계산(60초마다 센 진행판의 품질 json)이고, 품질을 아직 세지 않았으면 None(미측정)이다.
    grid = (quality.get("json") or {}).get("grid") if isinstance(quality, dict) else None
    cells = {**summary["cells"], "form_only": (grid or {}).get("form_only")}
    # 사람의 처분(재설계 M3 C3-4) — 다시 연 셀(route_forced human_retry, 그 뒤 입력이 바뀌지 않은 것)과 넘긴 셀의 수.
    active = review_cells.active_unit_ids(store, target_key)
    tally = store.query_one(
        "SELECT SUM(route_forced = ?) AS retried, SUM(state = 'skipped') AS skipped FROM rr_review_cells"
        f" WHERE target_key = ? AND unit_id IN ({','.join('?' * len(active)) or 'NULL'})",
        (review_cells.HUMAN_RETRY, target_key, *active))
    closure = review_cells.closure_cells(store, target_key)
    flt = closure["filtered"]
    knobs = (_loads(job["params_json"], {}).get("knobs") or {}) if job is not None else {}
    return {"units": summary["units"], "cells": cells, "experts": summary["experts"], "cards": cards,
            "quality": _quality_summary(quality), "order": review_order_payload(store, target_key),
            "dispositions": {"retried": int(tally["retried"] or 0), "skipped": int(tally["skipped"] or 0)},
            # 거르기(재설계 M3 C3-8) — 완결 몫(review_cells.closure_cells)과 같은 수다. mode 는 가장 최근 검토 잡이 얼린 손잡이.
            "filter": {"mode": knobs.get("filter") or "off", "approved": knobs.get("routing_approved"),
                       "would_filter": flt["would_filter"], "filtered": flt["n"], "audited": flt["audit"]["sampled"],
                       "audit": {k: flt["audit"][k] for k in ("risk_miss", "relevance_miss", "undetermined", "kept", "upper95",
                                                              "upper95_conservative", "n_audit", "floor_met", "pending")},
                       "shadow": dict(flt["shadow"]), "widened": list(flt["widened"]), "off": flt["off"],
                       # 거른 셀이 아낀 호출의 어림(재설계 M3 C3-10 — 카드 셀 하나의 기대 호출 수 × 거른 셀)
                       "saved_calls_est": math.ceil(flt["n"] * review_runner.card_cell_calls(
                           review_runner.box_k(store)[0], str(knobs.get("dual") or "all")))},
            "noinput": dict(closure["no_input"]),
            "job": _review_job_payload(job) if job is not None else None}


def cells_payload(target_key: str, *, owner_sub: str | None = None, agent_key: str | None = None,
                  unit_id: str | None = None, domain: str | None = None, state: str | None = None,
                  limit: int = CELL_LIST_LIMIT_DEFAULT, offset: int = 0, columns: tuple[str, ...] | None = None,
                  job_id: str | None = None, route: str | None = None) -> dict:
    """`GET /targets/{key}/cells` 본체 — MCP `risk_get_cells` 와 같은 함수(그쪽은 `columns=CELL_BRIEF_COLUMNS` 로 행을 줄이고 와이어에
    맞춰 limit 을 줄인다). 격자(활성 빌드의 검토 대상 단위)의 셀을 검토 순서(전문가) → 단위 순번으로 준다. `job_id` 는 그 검토 잡의
    범위에 든 셀(셀의 run_id)만이다 — 359명 격자에서 지켜볼 셀은 범위 안 셀이다(R3B-12). `route` 는 거르기 분류의 길
    (review · filtered · audit · noinput — 재설계 M3 C3-8)로 거른다.
    {target_key, total, limit, offset, next_offset?, rows[]} — 행 열은 S1 의 이름 그대로(JSON 열·선점은 셀 하나 경로가 준다)에
    거른 셀의 까닭 한 줄 `filter_reason`(두 신호가 다 무관이었던 셀만, 아니면 null)을 더한다."""
    _target_row(target_key, owner_sub)
    if state is not None and state not in review_cells.CELL_STATES:
        raise AppError("E100", f"state 는 {list(review_cells.CELL_STATES)} 가운데 하나다 — {state!r}.", 422)
    store = get_store()
    take, skip = max(1, min(int(limit), CELL_LIST_LIMIT_MAX)), max(0, int(offset))
    cols = list(columns) if columns else [c for c in _table_columns(store, "rr_review_cells") if c not in CELL_LIST_HIDDEN]
    active = review_cells.active_unit_ids(store, target_key)
    out: dict[str, Any] = {"target_key": target_key, "total": 0, "limit": take, "offset": skip, "rows": []}
    if not active:
        return out
    where = ["c.target_key = ?", f"c.unit_id IN ({','.join('?' * len(active))})"]
    params: list[Any] = [target_key, *active]
    for column, value in (("agent_key", agent_key), ("unit_id", unit_id), ("domain", domain), ("state", state),
                          ("run_id", job_id), ("route", route)):
        if value is not None:
            where.append(f"c.{column} = ?")
            params.append(value)
    clause = " AND ".join(where)
    out["total"] = int(store.query_one(f"SELECT COUNT(*) AS n FROM rr_review_cells c WHERE {clause}", tuple(params))["n"] or 0)
    rows = store.query(
        f"SELECT {', '.join('c.' + c for c in cols)}, c.route_json AS _route_json FROM rr_review_cells c LEFT JOIN"
        f" rr_expert_reports h ON h.target_key = c.target_key AND h.agent_key = c.agent_key WHERE {clause}"
        " ORDER BY COALESCE(h.review_order, 1 << 30), c.agent_key, c.unit_seq, c.unit_id LIMIT ? OFFSET ?",
        (*params, take, skip))
    out["rows"] = [{**{k: v for k, v in dict(r).items() if k != "_route_json"},
                    "filter_reason": review_cells.filter_reason(r["_route_json"])} for r in rows]
    if skip + len(out["rows"]) < out["total"]:
        out["next_offset"] = skip + len(out["rows"])
    return out


def cell_payload(target_key: str, unit_id: str, agent_key: str, *, owner_sub: str | None = None) -> dict:
    """`GET /targets/{key}/cells/{unit_id}/{agent_key}` — 셀 하나와 그 셀의 판정 행 전부(변형별)·호출 목록(result 본문 제외).
    카드 인용은 보고서 표시·반출과 같은 모양이다(판정당 200자, 줄였으면 `<칸>_chars` 에 원래 길이 — 사용자 결정 1). `*_json` 열은
    값으로 편다(이름은 열 그대로)."""
    _target_row(target_key, owner_sub)
    store = get_store()
    where = "target_key = ? AND unit_id = ? AND agent_key = ?"
    key = (target_key, unit_id, agent_key)
    cell = store.query_one(f"SELECT * FROM rr_review_cells WHERE {where}", key)
    if cell is None:
        raise AppError("E404", f"셀을 찾을 수 없습니다 — {target_key} · {unit_id} · {agent_key}.", 404)
    view = export_module._export_view("rr_review_cells", dict(cell))
    view.pop("lease_owner", None)
    verdicts = [_parsed_json_columns(export_module._export_view("rr_card_verdicts", dict(r))) for r in store.query(
        f"SELECT * FROM rr_card_verdicts WHERE {where} ORDER BY record_id, variant", key)]
    call_cols = [c for c in _table_columns(store, "rr_review_calls") if c != "result_gz"]
    calls = [_parsed_json_columns(dict(r)) for r in store.query(
        f"SELECT {', '.join(call_cols)} FROM rr_review_calls WHERE {where} ORDER BY started_at, call_id", key)]
    return {"target_key": target_key, "unit_id": unit_id, "agent_key": agent_key,
            "cell": {**_parsed_json_columns(view), "filter_reason": review_cells.filter_reason(cell["route_json"])},
            "verdicts": verdicts, "calls": calls}


def experts_payload(target_key: str, *, owner_sub: str | None = None, domain: str | None = None,
                    state: str | None = None) -> dict:
    """`GET /targets/{key}/experts` — 전문가 머리 목록(검토 순서). 행은 S1 의 열(보고서 본문·계획·훑기·요약 글·선점은 뺀다) + 얼린
    묶음의 카드 수 `cards`(묶음 전이면 None) + 그 전문가 셀의 상태별 수 `cells{total, by_state}`(활성 단위)."""
    _target_row(target_key, owner_sub)
    if state is not None and state not in review_cells.EXPERT_STATES:
        raise AppError("E100", f"state 는 {list(review_cells.EXPERT_STATES)} 가운데 하나다 — {state!r}.", 422)
    store = get_store()
    cols = [c for c in _table_columns(store, "rr_expert_reports") if c not in EXPERT_LIST_HIDDEN]
    where, params = ["target_key = ?"], [target_key]
    for column, value in (("domain", domain), ("state", state)):
        if value is not None:
            where.append(f"{column} = ?")
            params.append(value)
    heads = [dict(r) for r in store.query(
        f"SELECT {', '.join(cols)} FROM rr_expert_reports WHERE {' AND '.join(where)}"
        " ORDER BY COALESCE(review_order, 1 << 30), agent_key", tuple(params))]
    packs = _pack_counts(store, heads)
    active = set(review_cells.active_unit_ids(store, target_key))
    tally: dict[str, dict[str, int]] = {}
    for r in store.query("SELECT agent_key, unit_id, state FROM rr_review_cells WHERE target_key = ?", (target_key,)):
        if r["unit_id"] in active:
            by_state = tally.setdefault(r["agent_key"], {s: 0 for s in review_cells.CELL_STATES})
            by_state[r["state"]] = by_state.get(r["state"], 0) + 1
    experts = [{**h, "cards": packs.get(h["agent_key"]),
                "cells": {"total": sum((tally.get(h["agent_key"]) or {}).values()),
                          "by_state": tally.get(h["agent_key"]) or {s: 0 for s in review_cells.CELL_STATES}}}
               for h in heads]
    return {"target_key": target_key, "total": len(experts), "experts": experts}


def expert_report_source(target_key: str, agent_key: str, *, owner_sub: str | None = None) -> tuple[dict, dict]:
    """(머리 칸, 보고서 JSON) — 마감 때 얼린 보고서(rr_expert_reports.report_gz)를 머리와 한 번에 읽는다. 머리가 없거나 아직 마감하지
    않았거나 폐기가 원문을 비웠으면 E404 다."""
    _target_row(target_key, owner_sub)
    row = get_store().query_one(
        "SELECT state, revision, report_hash, finalized_at, coverage_status, opinion_id, review_id, error, report_gz"
        " FROM rr_expert_reports WHERE target_key = ? AND agent_key = ?", (target_key, agent_key))
    if row is None or row["report_gz"] is None:
        raise AppError("E404", f"전문가 보고서가 없습니다 — {target_key}:{agent_key}(마감 전이거나 원문이 비었다).", 404)
    # 막힌 전문가의 앞 보고서는 덮지 않는다(R3B-2) — 머리 상태가 blocked 면 그 까닭을 보고서 곁(state_why)에 싣는다.
    meta = {"target_key": target_key, "agent_key": agent_key, "state": row["state"], "version": int(row["revision"] or 0),
            "report_hash": row["report_hash"], "finalized_at": row["finalized_at"],
            "coverage_status": row["coverage_status"], "opinion_id": row["opinion_id"], "review_id": row["review_id"],
            "state_why": row["error"] if row["state"] == "blocked" else None}
    return meta, json.loads(gzip.decompress(row["report_gz"]).decode("utf-8"))


def check_report_version(meta: dict, version: int | None) -> None:
    """`version` 을 주면 지금 판(revision)과 같아야 한다 — 쪽을 받는 사이에 다시 마감돼 판이 바뀌면 409 report_version_moved(처음 쪽부터
    다시 받는다). REST 와 MCP(risk_get_expert_report)가 같은 규칙이다(R3B-13)."""
    if version is not None and int(version) != meta["version"]:
        raise AppError("report_version_moved", f"보고서 판이 {version} 에서 {meta['version']} 로 바뀌었다 — 처음 쪽부터 다시 받는다.",
                       409, detail={"version": meta["version"], "asked": int(version)})


def expert_report_render(report: dict, *, part: str, unit_id: str | None, page_chars: int) -> list[dict]:
    """보고서 쪽 목록(`expert_report.render_pages` — 자르지 않는다, 쪽을 다 이으면 그 part 의 마크다운이다). 보고서에 없는 단위는 E404."""
    if unit_id is not None and unit_id not in {u["unit_id"] for u in (report.get("scope") or {}).get("units") or ()}:
        raise AppError("E404", f"이 보고서에 단위 {unit_id} 가 없습니다.", 404)
    return expert_report.render_pages(report, page_chars, part=part, unit_id=unit_id)


def expert_report_envelope(meta: dict, pages: list[dict], page_no: int, *, part: str, unit_id: str | None) -> dict:
    """쪽 하나의 응답 — 머리 칸 + {format:'md', part, unit_id, pages_total, page_no, next_page?, page}."""
    if not 1 <= int(page_no) <= len(pages):
        raise AppError("E100", f"page 는 1 ~ {len(pages)} 가운데 하나다 — {page_no!r}.", 422, detail={"pages_total": len(pages)})
    out = {**meta, "format": "md", "part": part, "unit_id": unit_id, "pages_total": len(pages), "page_no": int(page_no),
           "page": pages[int(page_no) - 1]}
    if int(page_no) < len(pages):
        out["next_page"] = int(page_no) + 1
    return out


def expert_report_payload(target_key: str, agent_key: str, *, owner_sub: str | None = None, format: str = "md",
                          part: str | None = None, unit_id: str | None = None, version: int | None = None,
                          page: int | None = None, page_chars: int = expert_report.PAGE_CHARS) -> dict:
    """`GET /targets/{key}/experts/{agent_key}/report` 본체(MCP `risk_get_expert_report` 는 같은 함수들을 쪽 크기만 와이어에 맞춰 부른다).

    format=md(기본) — 쪽 하나(part 기본 summary, page 기본 1, `next_page` 로 이어 받는다). format=json — 보고서 JSON 전체(`report`)이고
    part·unit_id·page 는 받지 않는다. `version` 을 주면 지금 판(revision)과 같아야 한다 — 쪽을 받는 사이에 다시 마감돼 판이 바뀌면
    409 report_version_moved(처음 쪽부터 다시 받는다)."""
    if format not in REPORT_FORMATS:
        raise AppError("E100", f"format 은 {list(REPORT_FORMATS)} 가운데 하나다 — {format!r}.", 422)
    meta, report = expert_report_source(target_key, agent_key, owner_sub=owner_sub)
    check_report_version(meta, version)
    if format == "json":
        given = [name for name, value in (("part", part), ("unit_id", unit_id), ("page", page)) if value is not None]
        if given:
            raise AppError("E100", f"format=json 은 보고서 JSON 전체다 — {', '.join(given)} 는 format=md 의 칸이다.", 422)
        return {**meta, "format": "json", "report": report}
    part = part or "summary"
    pages = expert_report_render(report, part=part, unit_id=unit_id, page_chars=page_chars)
    return expert_report_envelope(meta, pages, 1 if page is None else page, part=part, unit_id=unit_id)


@router.get("/targets/{target_key}/cells")
def get_cells(target_key: str, agent_key: str | None = None, unit_id: str | None = None, domain: str | None = None,
              state: str | None = None, limit: int = CELL_LIST_LIMIT_DEFAULT, offset: int = 0, job_id: str | None = None,
              route: str | None = None, ident: identity.Identity = Depends(identity.current)) -> dict:
    """카드 대조 셀 목록(limit 기본 500 · 최대 2000, next_offset 으로 이어 받는다, job_id 는 그 검토 잡 범위의 셀만, route 는 거르기
    분류의 길 — review · filtered · audit · noinput)."""
    return cells_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), agent_key=agent_key,
                         unit_id=unit_id, domain=domain, state=state, limit=limit, offset=offset, job_id=job_id, route=route)


@router.get("/targets/{target_key}/cells/{unit_id}/{agent_key}")
def get_cell(target_key: str, unit_id: str, agent_key: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """셀 하나 — 셀 행·판정 행 전부·호출 목록(result 본문 제외)."""
    return cell_payload(target_key, unit_id, agent_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)))


@router.get("/targets/{target_key}/experts")
def get_experts(target_key: str, domain: str | None = None, state: str | None = None,
                ident: identity.Identity = Depends(identity.current)) -> dict:
    """카드 대조 전문가 머리 목록(검토 순서)."""
    return experts_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), domain=domain, state=state)


@router.get("/targets/{target_key}/experts/{agent_key}/report")
def get_expert_report(target_key: str, agent_key: str, format: str = "md", part: str | None = None,
                      unit_id: str | None = None, version: int | None = None, page: int | None = None,
                      ident: identity.Identity = Depends(identity.current)) -> dict:
    """전문가 보고서 — format=md 는 쪽(part·unit_id·page), format=json 은 보고서 JSON 전체."""
    return expert_report_payload(target_key, agent_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)),
                                 format=format, part=part, unit_id=unit_id, version=version, page=page)


def seats_payload(target_key: str, domain: str | None = None, *, owner_sub: str | None = None) -> dict:
    """`GET /targets/{key}/seats` 본체 — MCP `risk_get_coverage(with_seats=True)` 가 같이 쓴다."""
    _target_row(target_key, owner_sub)
    sql = ("SELECT agent_key, domain, tier, origin, status, reason, panel_id, opinion_id, model,"
           " status_source, decided_by, decided_at, started_at, finished_at"
           " FROM rr_coverage WHERE target_key = ?")
    params: list[Any] = [target_key]
    if domain:
        sql += " AND domain = ?"
        params.append(domain)
    rows = [dict(r) for r in get_store().query(sql + " ORDER BY domain, agent_key", params)]
    return {"target_key": target_key, "domain": domain, "seats": rows}


def panels_payload(target_key: str, *, owner_sub: str | None = None, kind: str | None = None) -> dict:
    """`GET /targets/{key}/panels` 본체 — MCP `risk_list_panels` 와 같은 함수. 패널마다 `kind`(coverage · issue)와 `issue_id`
    (M3 S3-10), `kind` 로 거른다."""
    _target_row(target_key, owner_sub)
    rows = get_store().query(
        "SELECT id, panel_no, tier, seats_json, modifiers_json, rounds, engine, tool_mode, conv_id, report_id,"
        " status, risk_spec_parsed, quality_json, model_json, llm_calls, retry, error, started_at, ended_at, kind, issue_id"
        " FROM rr_panels WHERE target_key = ?" + (" AND kind = ?" if kind else "") + " ORDER BY panel_no",
        (target_key, kind) if kind else (target_key,))
    panels = []
    for row in rows:
        item = dict(row)
        item["seats"] = _loads(item.pop("seats_json"), [])
        item["modifiers"] = _loads(item.pop("modifiers_json"), [])
        item["quality"] = _loads(item.pop("quality_json"), {})
        item["model"] = _loads(item.pop("model_json"), {})
        panels.append(item)
    return {"target_key": target_key, "panels": panels}


def panel_kind(panel_id: str) -> str | None:
    """패널의 종류(coverage · issue) — 없으면 None."""
    row = get_store().query_one("SELECT kind FROM rr_panels WHERE id = ?", (panel_id,))
    return str(row["kind"]) if row is not None else None


def panel_transcript_payload(panel_id: str, *, owner_sub: str | None = None) -> dict:
    """`GET /panels/{id}/transcript` 본체 — MCP `risk_get_panel_transcript` 와 같은 함수."""
    panel = _owned_row(
        "SELECT id, owner_sub, decision_text, risk_spec_json FROM rr_panels WHERE id = ?",
        (panel_id,), owner_sub, f"패널 {panel_id}")
    turns: list[dict] = []
    for row in get_store().query(
            "SELECT agent_key, opinion_json FROM rr_seat_opinions WHERE panel_id = ? ORDER BY agent_key",
            (panel_id,)):
        for turn in _loads(row["opinion_json"], {}).get("turns") or ():
            if not isinstance(turn, dict):
                continue
            # say 는 원문이다 — 화면용 발췌(say_excerpt, 2,000자)는 줄였으면 원문 길이를 밝히고, 보충 회차가 중복 제기를
            # 막으려 읽는 글은 원문이어야 한다(T4). 옛 행은 발췌가 곧 그때 받은 글이다.
            turns.append({"seat": row["agent_key"], "round": int(turn.get("round") or 0),
                          "say_excerpt": str(turn.get("say_excerpt") or ""),
                          "say": str(turn.get("say") or turn.get("say_excerpt") or ""),
                          "position": turn.get("position") or None,
                          "stance": turn.get("stance") or None})
    turns.sort(key=lambda t: (t["round"], t["seat"]))
    spec = _loads(panel["risk_spec_json"], {})
    return {"panel_id": panel_id, "decision_text": panel["decision_text"] or "",
            "turns": turns, "risk_spec": spec or None}


REGISTRY_SOURCES: tuple[str, ...] = ("panels",)


def registry_payload(target_key: str, *, owner_sub: str | None = None, status: str | None = None,
                     severity: str | None = None, domain: str | None = None,
                     limit: int | None = None, offset: int = 0, attention: str | None = None,
                     unit_id: str | None = None, source: str | None = None) -> dict:
    """`GET /api/targets/{key}/registry` 본체 — MCP `risk_get_registry` 와 같은 함수. 상한 뒤는 `next_offset` 으로 받는다.

    재설계 M3 S3-4 — `attention`(쉼표로 여럿 — A,B)·`unit_id`(그 단위가 제기에 든 행) 거름. cells 대상은 주의 등급 → 우선순위 →
    지지 영역 수 → 지지 전문가 수 → 키 순이다(패널 대상은 지금 순서 그대로). `source='panels'` 는 저장 없이 패널 finding 만으로
    다시 센 비교 보기다(패널을 돌린 뒤 cells 로 바꾼 대상의 '바꾸기 전 등록부' — M3 #57)."""
    _target_row(target_key, owner_sub)
    store = get_store()
    if source and source not in REGISTRY_SOURCES:
        raise AppError("E100", f"source 는 {list(REGISTRY_SOURCES)} 가운데 하나다 — {source!r}.", 422)
    if source == "panels":
        rows = registry_module.merge(store, target_key, persist=False, include_card=False)["rows"]
        rows.sort(key=lambda r: (-float(r["priority"] or 0), str(r["cluster_key"])))
    else:
        rows = registry_module.registry_rows(store, target_key)
        if registry_module.target_flow(store, target_key) == "cells":
            rows.sort(key=lambda r: (registry_module.ATTENTION_ORDER.get(str(r.get("attention") or ""), 9),
                                     -float(r["priority"] or 0), -int(r.get("support_domains") or 0),
                                     -int(r.get("support_experts") or 0), str(r["cluster_key"])))
    if attention:
        wanted = {a.strip().upper() for a in str(attention).split(",") if a.strip()}
        rows = [r for r in rows if str(r.get("attention") or "") in wanted]
    if unit_id:
        rows = [r for r in rows if unit_id in ((r.get("merged") or {}).get("unit_ids") or ())]
    if status:
        rows = [r for r in rows if r["status"] == status]
    if severity:
        rows = [r for r in rows if r["severity"] == severity]
    if domain:
        # 병합 행에는 domain 이 없다 — 제기 원자들의 영역(domains)과 대표의 소유 영역(owner_domain)이 있다. domain 을 읽던
        # 동안 이 필터(와 MCP risk_get_registry 의 domain)는 늘 0행이었다(WP4 2.2 ⑤).
        rows = [r for r in rows if domain in (r.get("merged") or {}).get("domains", ())
                or str((r.get("merged") or {}).get("owner_domain") or "") == domain]
    if limit is not None:
        # 쪽으로 나눌 때(MCP)는 안정 열쇠 순이다 — 주의 등급·우선순위는 병합마다 바뀌어 쪽 사이에 행이 빠지거나 겹친다(review1 L3).
        # 한 번에 다 주는 REST(웹)는 위의 읽는 순서 그대로다. family_key 는 행 모양(REST · 패널 바이트)에 없는 열이라 따로 읽는다.
        family = {r["cluster_key"]: r["family_key"] or "" for r in store.query(
            "SELECT cluster_key, family_key FROM rr_registry WHERE target_key = ?", (target_key,))}
        rows.sort(key=lambda r: (family.get(r["cluster_key"], ""), str(r["cluster_key"])))
    start = max(0, int(offset or 0))
    total = len(rows)
    rev = ledger_rev([{k: v for k, v in r.items() if k != "merged"} for r in rows])     # merged 는 merged_json 과 같은 내용이다
    rows = rows[start:]
    truncated = limit is not None and len(rows) > int(limit)
    if limit is not None:
        rows = rows[: int(limit)]
    target = store.query_one("SELECT verdict_final FROM rr_targets WHERE target_key = ?", (target_key,))
    extra = {"next_offset": start + len(rows)} if truncated else {}
    # 카드 인용은 판정당 200자(사용자 결정 1 — 반출과 같은 모양 규칙, 원래 길이는 <칸>_chars). REST · MCP 가 같은 답이다.
    rows = [export_module._clip_card_text(export_module._export_view("rr_registry", dict(r))) for r in rows]
    return {"target_key": target_key, "rows": rows, "truncated": truncated, "total": total, **extra, "ledger_rev": rev,
            "verdict_candidate": registry_module.verdict_candidate(store, target_key),
            # 후보는 코드가 내고 확정은 사람이 낸다(§8.2.4) — 화면 헤더가 둘을 한 응답에서 읽는다.
            "verdict_final": target["verdict_final"] if target is not None else None}


@router.get("/targets/{target_key}/registry")
def get_registry(target_key: str, status: str | None = None, severity: str | None = None,
                 domain: str | None = None, attention: str | None = None, unit_id: str | None = None,
                 source: str | None = None, offset: int = 0,
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """대상 등록부 — 그 과제의 구성원(보기 이상)이 읽는다(MB-1)."""
    return registry_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), status=status,
                            severity=severity, domain=domain, attention=attention, unit_id=unit_id, source=source, offset=offset)


@router.get("/targets/{target_key}/seats")
def get_seats(target_key: str, domain: str | None = None,
              ident: identity.Identity = Depends(identity.current)) -> dict:
    """도메인 한 칸의 좌석 목록 — `CoverageHeatmap` 셀 클릭의 드릴다운이다(§8.2.4).

    `GET coverage` 는 도메인×상태 카운트만 준다(5 s 폴링이라 가볍게 둔다). 여기서만 행을 편다.
    """
    return seats_payload(target_key, domain, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)))


@router.get("/targets/{target_key}/panels")
def get_panels(target_key: str, kind: str | None = None, ident: identity.Identity = Depends(identity.current)) -> dict:
    """패널 목록(conv_id · report_id · quality_json · model_json · kind · issue_id)."""
    return panels_payload(target_key, owner_sub=_target_reader(target_key, _require_user(ident), admin=_admin_reader(ident)), kind=kind)


@router.get("/panels/{panel_id}/transcript")
def get_panel_transcript(panel_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """`PanelTranscript` '발언' 탭 — 앱 DB 의 좌석 발언·결정문·risk_spec(§8.2.4).

    포털 conv_store 를 읽지 않는다. 발언은 `rr_seat_opinions.opinion_json.turns` 를 좌석마다 펴서
    라운드 순으로 합친 것이고, 결정문·risk_spec 은 `rr_panels` 원문 그대로다. 그 대상 과제의 구성원이 읽는다(MB-1).
    """
    return panel_transcript_payload(panel_id, owner_sub=_panel_reader(panel_id, _require_user(ident), admin=_admin_reader(ident)))


class VerdictBody(BaseModel):
    verdict: str
    note: str | None = None


@router.put("/targets/{target_key}/verdict")
def put_verdict(target_key: str, body: VerdictBody,
                ident: identity.Identity = Depends(identity.current)) -> dict:
    """사람 확정(자동 승인 없음 — 코드가 내는 것은 후보뿐이다).

    확정마다 같은 트랜잭션에서 rr_audit(scope target · 대상 열쇠 · action verdict.final) 한 행을 남긴다(사용자 결정 10-31 — plan §8.2.3).
    같은 값으로 다시 확정해도 사람의 확정이라 한 행이다(확정한 사람 · 시각을 다시 찍는다). 앞 · 뒤는 판정 값뿐이고 note 는 싣지 않는다 —
    사람이 쓴 글은 rr_targets.verdict_note 에 있다. 그 과제의 편집자 이상이 확정한다(MB-14) — 확정한 사람(verdict_by · 감사 행위자)은
    부른 사람이다."""
    actor = _require_user(ident)
    owner_sub = _target_writer(target_key, ident)
    via = _admin_via(ident, _target_row(target_key, owner_sub)["project_id"])
    if body.verdict not in ("go", "conditional", "no-go", "undetermined"):
        raise AppError("E100", f"verdict 어휘 밖입니다 — {body.verdict!r}.", 422)
    store = get_store()
    now = now_epoch()
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    with store.tx():
        before = store.query_one("SELECT verdict_final, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
        store.execute(
            "UPDATE rr_targets SET verdict_final = ?, verdict_note = ?, verdict_by = ?, verdict_at = ?,"
            " updated_at = ? WHERE target_key = ?",
            (body.verdict, body.note, actor, now, now, target_key))
        _audit(store, actor, scope="target", subject_id=target_key, project_id=before["project_id"],
               action="verdict.final", before={"verdict_final": before["verdict_final"]},
               after={"verdict_final": body.verdict}, channel=channel, actor_verified=channel != "mcp", via=via)
    return _target_row(target_key, owner_sub)


class RegistryStatusBody(BaseModel):
    status: str
    evidence_ref: str | None = None
    note: str | None = None
    target_key: str | None = None


# 등록부 상태 → 라벨 outcome(§7.6 경로 5). mitigated 는 사람 표기만이라 라벨이 없다(label_needed=false).
REGISTRY_LABEL_OUTCOME = {"verified": "confirmed", "dismissed": "refuted"}


def _cluster_finding_ids(store: Any, cluster_key: str, owner_sub: str,
                         target_key: str | None) -> list[str]:
    """그 등록부 클러스터에 실린 finding id — 사람 확정 라벨의 대상."""
    sql = f"SELECT finding_id FROM rr_findings WHERE cluster_key = ? AND owner_sub = ? AND {registry_module.FINDING_SCOPE_SQL}"
    params: list[Any] = [cluster_key, owner_sub]
    if target_key:
        sql += " AND target_key = ?"
        params.append(target_key)
    return [str(r["finding_id"]) for r in store.query(sql + " ORDER BY finding_id", params)]


@router.put("/registry/{cluster_key:path}/status")
def put_registry_status(cluster_key: str, body: RegistryStatusBody,
                        ident: identity.Identity = Depends(identity.current)) -> dict:
    """verified·dismissed 는 라벨 대상(§7.6), mitigated 는 사람 표기만(§4.7.1).

    `label_needed` 면 같은 트랜잭션에서 `metrics.record_label(source='expert_review')` 를 클러스터의
    finding 마다 잇는다 — 그 함수가 `rr_labels`·`rr_registry_status_log`·`rr_delta_priors`·패턴 카운트·
    AIDataHub 재부착 op 를 한 번에 처리한다. 근거 없는 확정은 record_label 이 422 로 막고 그때는
    등록부 갱신도 함께 되돌아간다(사람 확정만 남고 라벨이 없는 상태를 만들지 않는다).

    바꾼 (대상, 클러스터) 행마다 같은 트랜잭션에서 rr_audit(scope registry · '<대상>#<클러스터>' · action registry.status) 한 행을
    남긴다(사용자 결정 10-31 — plan §8.2.3). 앞 · 뒤는 status 와 그 행의 상태 기록 seq 뿐이고 note · evidence_ref 는 싣지 않는다 — 사람이
    쓴 글은 상태 기록(rr_registry_status_log)에 있다. 자리는 그 대상의 것이라(대상을 고른 공개 토글 · 병합과 같은 꼴) 같은 클러스터 열쇠의
    다른 대상 감사에는 실리지 않는다(BL-8).
    """
    actor = _require_user(ident)
    # 대상을 주면 그 과제의 편집자 이상이 그 대상 행을 바꾼다(plan §0.6 'status' — MB-14). 대상 없이 부르면 부른 사람의 모든 대상의 행이라
    # (주인의 다른 과제까지 걸친다) 종전처럼 부른 사람 자신의 행이다.
    owner_sub = _target_writer(body.target_key, ident) if body.target_key else actor
    store = get_store()
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    with store.tx():
        out = registry_module.set_status(store, cluster_key, body.status, owner_sub=owner_sub,
                                         target_key=body.target_key, evidence_ref=body.evidence_ref,
                                         note=body.note, actor=actor)
        for change in out.pop("changes"):
            target = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (change["target_key"],))
            _audit(store, actor, scope="registry", subject_id=f"{change['target_key']}#{cluster_key}",
                   project_id=target["project_id"] if target is not None else None, action="registry.status",
                   before={"status": change["from_status"]},
                   after={"status": out["status"], "status_log_seq": change["status_log_seq"]},
                   channel=channel, actor_verified=channel != "mcp",
                   via=_admin_via(ident, target["project_id"]) if body.target_key and target is not None else None)
        if out.get("label_needed"):
            outcome = REGISTRY_LABEL_OUTCOME[out["status"]]
            out["labels"] = [
                metrics.record_label(
                    store, finding_id=finding_id, source="expert_review", outcome=outcome,
                    evidence_ref=body.evidence_ref or "", owner_sub=owner_sub,
                    labeled_by=actor, evidence_note=body.note)
                for finding_id in _cluster_finding_ids(store, cluster_key, owner_sub, body.target_key)]
    return out


class RegistryMergeBody(BaseModel):
    into: str                      # 살아남을 대표 cluster_key
    reason: str = "cluster_merge"
    target_key: str | None = None


@router.put("/registry/{cluster_key:path}/merge")
def put_registry_merge(cluster_key: str, body: RegistryMergeBody,
                       ident: identity.Identity = Depends(identity.current)) -> dict:
    """두 클러스터를 사람 확정으로 잇는다 — 별칭 1행 + 그 타깃 재병합(plan §4.3.2·§0.9 P3-22).

    finding 행의 `cluster_key` 는 바이트 불변이고 병합은 조회 시 별칭 해석으로 이뤄진다. family_key 가
    다르면 422 — 메커니즘이 다른 두 클러스터를 한 행으로 접지 않는다. 대상을 주면 그 과제의 편집자 이상이 그 주인의 별칭으로 잇는다
    (plan §8.2.3 '(editor)' — MB-14, 별칭은 주인의 원장이라 그 주인의 다른 대상에도 걸린다). 대상 없이 부르면 부른 사람 자신의 클러스터다.
    """
    actor = _require_user(ident)
    owner_sub = _target_writer(body.target_key, ident) if body.target_key else actor
    store = get_store()
    left = store.query_one(
        "SELECT target_key, family_key FROM rr_registry WHERE cluster_key = ? AND owner_sub = ? LIMIT 1",
        (cluster_key, owner_sub))
    right = store.query_one(
        "SELECT target_key, family_key FROM rr_registry WHERE cluster_key = ? AND owner_sub = ? LIMIT 1",
        (body.into, owner_sub))
    if left is None or right is None:
        raise AppError("E404", "두 등록부 클러스터가 모두 있어야 합니다.", 404)
    if left["family_key"] and right["family_key"] and left["family_key"] != right["family_key"]:
        raise AppError("family_key_differs", "family_key 가 다른 클러스터는 병합할 수 없습니다.", 422)
    # 다시 병합할 대상은 부른 사람의 것이어야 한다 — 남의 대상은 없는 대상과 같은 404 이고 아무것도 쓰지 않는다(조합 검토 H1).
    target = _target_row(body.target_key or left["target_key"], owner_sub)
    via = _admin_via(ident, target["project_id"]) if body.target_key else None     # 대상을 고른 길만 편집자 문을 지난다

    with store.tx():
        alias = registry_module.add_cluster_alias(
            store, cluster_key, body.into, owner_sub=owner_sub, reason=body.reason,
            evidence={"from": cluster_key, "to": body.into, "by": actor}, decided_by=actor)
        _audit(store, actor, scope="registry", subject_id=f"{left['target_key']}#{cluster_key}",
               action="registry.merge", before={"cluster_key": cluster_key},
               after={"cluster_key": body.into}, via=via)
    merged = registry_module.merge(store, target["target_key"], owner_sub=target["owner_sub"])
    return {"alias": alias, "merged": {k: merged[k] for k in ("clusters", "inserted", "updated", "unchanged")}}


@router.delete("/registry/{cluster_key:path}/merge")
def delete_registry_merge(cluster_key: str, target_key: str | None = None,
                          ident: identity.Identity = Depends(identity.current)) -> dict:
    """별칭 철회 — 행은 남고 revoked_at 만 찍히며 재병합에서 다시 갈린다. 대상을 주면 그 과제의 편집자 이상이 그 주인의 별칭을 걷는다
    (병합과 같은 문 — MB-14)."""
    actor = _require_user(ident)
    owner_sub = _target_writer(target_key, ident) if target_key else actor
    store = get_store()
    row = store.query_one(
        "SELECT target_key FROM rr_registry WHERE cluster_key = ? AND owner_sub = ? LIMIT 1",
        (cluster_key, owner_sub))
    # 다시 병합할 대상은 부른 사람의 것이어야 한다 — 남의 대상은 없는 대상과 같은 404 이고 철회도 하지 않는다(조합 검토 H1).
    target = _target_row(target_key or row["target_key"], owner_sub) if (target_key or row is not None) else None
    with store.tx():
        out = registry_module.revoke_cluster_alias(store, cluster_key, owner_sub=owner_sub, revoked_by=actor)
        # 자리는 맨 클러스터 열쇠라 대상 감사가 '그 대상 소유자의 행위' 로 고른다(registry.target_audit_clause · BL-8) — 행은 별칭 주인의
        # 원장 행위로 적고 행위자는 걷은 사람이다(편집자가 걷어도 주인 · 구성원의 대상 감사에 보인다).
        _audit(store, owner_sub, actor=actor, scope="registry", subject_id=cluster_key,
               action="registry.merge.revoke", before={"cluster_key": cluster_key}, after=out,
               via=_admin_via(ident, target["project_id"]) if target_key and target is not None else None)
    if row is not None and target is not None:
        registry_module.merge(store, target["target_key"], owner_sub=target["owner_sub"])
    return out


class RegistryVisibilityBody(BaseModel):
    visibility: str
    target_key: str | None = None


@router.put("/registry/{cluster_key:path}/visibility")
def put_registry_visibility(cluster_key: str, body: RegistryVisibilityBody,
                            ident: identity.Identity = Depends(identity.current)) -> dict:
    """등록부 행의 조직 공개 토글(소유자 전용) — rr_audit 1행을 남긴다(plan §0.9 P6-8).

    대상을 골라 바꾼 토글은 그 대상의 행만 바꾸므로 감사 자리도 '<대상>#<클러스터>' 다(병합과 같은 꼴) — 맨 클러스터 열쇠로 적으면 같은
    열쇠를 가진 내 다른 대상의 감사에도 실린다(BL-8). 대상을 고르지 않은 토글은 그 열쇠의 내 행 전부를 바꾸어 맨 열쇠 그대로다."""
    owner_sub = _require_user(ident)
    store = get_store()
    with store.tx():
        out = registry_module.set_visibility(store, cluster_key, body.visibility,
                                             owner_sub=owner_sub, target_key=body.target_key)
        _audit(store, owner_sub, scope="registry",
               subject_id=f"{body.target_key}#{cluster_key}" if body.target_key else cluster_key,
               action="registry.visibility", before={"visibility": out["before"]},
               after={"visibility": out["visibility"]})
    return out


@router.get("/panels/{panel_id}/brief")
def get_panel_brief(panel_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """그 패널이 실제로 받은 브리프 — 재조립이 아니라 동결본을 돌려준다(plan §5.6.1·§0.9 P3-19). 동결본 읽기라 그 대상 과제의 구성원이
    읽는다(MB-1) — 편성 · 토큰을 내는 `GET /targets/{key}/brief` 는 주인만 그대로다."""
    _panel_row(panel_id, _panel_reader(panel_id, _require_user(ident), admin=_admin_reader(ident)))
    return runner.load_brief(get_store(), panel_id)


@router.post("/targets/{target_key}/resync")
def post_resync(target_key: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """external_sync 두 채널을 pending 으로 되돌린다(§5.5.3). 소유자 전용."""
    owner_sub = _require_user(ident)
    row = get_store().query_one("SELECT owner_sub, project_id FROM rr_targets WHERE target_key = ?", (target_key,))
    if row is None or (row["owner_sub"] != owner_sub and project_role(row["project_id"], owner_sub) is None):
        # 구성원이 아닌 남에게는 없는 타깃과 같은 답이다(그 타깃이 있다는 것을 흘리지 않는다 — 남 숨김 훑기).
        raise AppError("E404", f"타깃을 찾을 수 없습니다 — {target_key}.", 404)
    if row["owner_sub"] != owner_sub:
        raise AppError("E403", "타깃 소유자만 재동기할 수 있습니다.", 403)
    return ra_client.resync(get_store(), target_key)


# ================================================================ 브리프(REST·MCP 공용)
def _planned_panel(row: Any) -> dict:
    """rr_panels 의 planned 행을 planner.plan_next_panel 반환과 같은 모양으로 편다."""
    budget = _loads(row["budget_json"], {})
    return {
        "id": row["id"], "target_key": row["target_key"], "owner_sub": row["owner_sub"],
        "panel_no": row["panel_no"], "tier": row["tier"],
        "seats": _loads(row["seats_json"], []), "seats_json": row["seats_json"],
        "modifiers": _loads(row["modifiers_json"], []),
        "rounds": int(row["rounds"] or planner.ROUNDS),
        "tools": list(budget.get("tools_planned") or []), "budget": budget, "status": row["status"],
    }


BRIEF_TOKEN_BYTES = 24


def brief_token_hash(token: str) -> str:
    """brief_token 저장형 — sha256[:32]. 원문은 어디에도 저장하지 않는다(plan §8.2.5)."""
    return sha256_hex(token.strip())[:32]


def issue_brief_token(store: Any, panel_id: str) -> str:
    """패널 1건에 붙는 brief_token 을 발급한다 — rr_panels 에는 해시와 만료(now + risk_brief_token_ttl_s)만 남는다."""
    token = secrets.token_urlsafe(BRIEF_TOKEN_BYTES)
    store.execute(
        "UPDATE rr_panels SET brief_token_hash = ?, brief_token_exp = ? WHERE id = ?",
        (brief_token_hash(token), now_epoch() + int(config.settings.risk_brief_token_ttl_s), panel_id))
    return token


def resolve_brief_token(target_key: str, brief_token: str | None) -> dict:
    """brief_token 을 그 타깃의 패널 행과 대조한다 — 없음·불일치·만료는 `brief_token_invalid`(401 등가, §8.2.5)."""
    token = (brief_token or "").strip()
    row = None
    if token:
        row = get_store().query_one(
            "SELECT id, target_key, owner_sub, status, brief_token_exp FROM rr_panels"
            " WHERE target_key = ? AND brief_token_hash = ?", (target_key, brief_token_hash(token)))
    if row is None or int(row["brief_token_exp"] or 0) < now_epoch():
        raise AppError("brief_token_invalid", "브리프 토큰이 없거나 만료됐습니다 — 앱 화면에서 다시 받으세요.", 401)
    return dict(row)


# MCP 길(Claude Code)의 응답에서 빼는 것 — 최상위 근거 사본·키·참조는 토큰 패널의 delib_opts.evidence 와 같은 글이고 JS 는 쓰지
# 않는다(와이어의 절반이었다). meta.shielded 는 패널의 brief_shielded 와 같은 목록이다. 이 길은 Claude Code 의 MCP 결과 상한
# (MAX_MCP_OUTPUT_TOKENS 기본 25,000토큰)에 묶이고 받은 근거를 에이전트가 다시 적는다(검토 GA-1·X-2·P-1).
_MCP_BRIEF_DROP = ("evidence", "keys", "refs")
# 브리프가 좌석에 다 싣지 못한 것 — 웹 러너가 패널 품질에 옮기는 칸과 같은 이름이다(runner.run_panel). knowledge_query_cut 은
# 넣지 않는다 — JS 길은 지식카드 검색어를 엔진에 보내지 않아(BRIEF_SCHEMA 에 없다) 그 절단이 이 패널의 좌석에 닿지 않는다.
_BRIEF_LOSS_KEYS = ("evidence_dropped", "user_memo_cut", "brief_shielded", "brief_clipped")


def _keep_brief_loss(store: Any, panel_id: str, item: dict[str, Any]) -> None:
    """MCP 길 패널의 품질에 그 브리프가 잘린 것을 남긴다 — 웹 러너가 패널 품질에 남기는 것과 같은 칸·깃발이다.

    hwax-risk-review.js 는 응답 칸 가운데 일부(evidence_dropped·user_memo_cut)만 옮겨 적어 결과와 함께 낸다. 옛 한도에 잘린 줄
    (brief_clipped)은 그 길로는 원장에 닿지 않았다. 결과 제출(complete_panel)은 이 품질을 이어받는다 — 웹 화면에 그대로 보인다.
    토큰으로 다시 받으면 그때의 조립으로 고쳐 쓴다(동결도 그때의 것이다).
    """
    row = store.query_one("SELECT quality_json FROM rr_panels WHERE id = ?", (panel_id,))
    quality = _loads(row["quality_json"] if row is not None else None, {})
    flags = [f for f in (quality.get("flags") or []) if f not in _BRIEF_LOSS_KEYS]
    for key in _BRIEF_LOSS_KEYS:
        quality.pop(key, None)
        if item.get(key):
            quality[key] = item[key]
            flags.append(key)
    quality["flags"] = flags
    store.execute("UPDATE rr_panels SET quality_json = ? WHERE id = ?", (canonical_json(quality), panel_id))


def _mcp_brief_notice(item: dict[str, Any]) -> str | None:
    """옛 한도에 잘린 것을 사람이 읽는 한 줄로 — 무엇이 몇 줄 중 몇 줄만 실렸는가. 잘린 것이 없으면 None."""
    parts: list[str] = []
    for key, info in (item.get("brief_clipped") or {}).items():
        if info.get("omitted"):
            parts.append(f"{key} {int(info['lines']):,}줄 중 {int(info['kept']):,}줄")
        for block, n in (info.get("inner_omitted") or {}).items():
            parts.append(f"{block} 선례 {int(n):,}줄 생략")
    if item.get("evidence_dropped"):
        parts.append("칸을 넘겨 빠진 항목 " + "·".join(str(k) for k in item["evidence_dropped"]))
    cut = item.get("user_memo_cut")
    if cut:
        parts.append(f"사용자 메모 {int(cut['chars']):,}자 중 {int(cut['kept']):,}자")
    if not parts:
        return None
    profile = brief_module.PROFILE_MCP
    return (f"이 브리프는 Claude Code 가 MCP 결과로 받아 옮겨 적을 수 있는 옛 한도(합 {profile.budget:,}자 · "
            f"{profile.max_items}항목 · 항목 {profile.item_result_max:,}자)로 조립했다 — 잘린 것: {' · '.join(parts)}. "
            "잘린 근거는 좌석에 가지 않는다(항목 끝의 '생략' 표식 · 이 패널 품질의 brief_clipped). "
            "근거를 다 싣는 길은 웹 러너다(앱 화면의 심사 시작 또는 risk_start_job).")


def _target_flow(store: Any, target_key: str) -> str | None:
    row = store.query_one("SELECT flow FROM rr_targets WHERE target_key = ?", (target_key,))
    return str(row["flow"]) if row is not None else None


def _cells_flow_web_only() -> AppError:
    return AppError("cells_flow_web_only", "이 대상은 카드 대조(flow='cells') 방식이라 패널 브리프를 내지 않는다 — 검토는 앱"
                    " 러너가 돈다. 패널로 보려면 패널 방식 대상에서 연다.", 422, detail={"flow": "cells"})


def brief_by_token(target_key: str, brief_token: str | None, tier: str = "B", *,
                   writer: identity.Identity | None = None) -> dict:
    """MCP `risk_get_brief` 본체 — caller 판정 대신 brief_token 대조로 연다(plan §8.2.5).

    `writer` 를 주면(MCP 도구는 게이트웨이 위임으로 확인된 신원을 준다) 그 사람이 토큰의 패널에 결과를 낼 수 있을 때만 연다 — 결과 제출과
    같은 문(`_writer` — 그 대상 과제의 주인 · 편집자, MB-14)이라 낼 수 없는 신원에게 동결 · 품질 쓰기를 하지 않는다(RV-1). 남은 E404,
    보기는 403 role_insufficient 다.

    토큰은 UI·REST `GET /targets/{key}/brief` 가 그 패널 1건·`risk_brief_token_ttl_s` 동안만 위임한 열쇠다.
    이 조립이 L2 오케스트레이터가 좌석에 싣는 것이라 **그 토큰의 패널**에 여기서 동결한다(WP1 P-09 · R-21) — 화면이 토큰을
    낸 시각의 조립을 동결하면 몇 분~몇 시간 뒤 좌석이 받는 조립(E5·E7·E10 은 시변이다)과 어긋난다. 동결본이 있어야 저장 때
    `narr:`·`reg:` 인용을 그 패널이 받은 브리프로 대조하고 원문을 재현한다. REST 미리보기는 동결하지 않는다.

    응답은 Claude Code 의 MCP 결과 상한 안에 든다(검토 GA-1·X-2·P-1) — 토큰의 패널 1건과 근거 한 벌만 싣는다(다른 planned
    패널은 동결되지 않아 돌려도 인용 대조가 안 된다). 근거 항목마다 `result_chars`(앞뒤 공백을 뗀 result 의 글자 수)를 실어
    에이전트가 옮겨 적은 근거를 JS 가 대조하게 한다 — 동결본에는 그 칸이 없다. 옛 한도에 잘린 것은 응답 칸(brief_clipped 등)과
    한 줄 `brief_notice`, 패널 품질에 남는다. 토큰의 패널이 이미 planned 가 아니면(다른 실행이 집었다) 409 `brief_panel_not_planned`.
    """
    store = get_store()
    panel = resolve_brief_token(target_key, brief_token)
    if writer is not None:
        target = store.query_one("SELECT project_id FROM rr_targets WHERE target_key = ?", (panel["target_key"],))
        if _writer(panel["owner_sub"], target["project_id"] if target is not None else None, writer) != panel["owner_sub"]:
            raise AppError("E404", f"이 브리프 토큰의 패널을 {writer.email} 으로 찾을 수 없습니다 — 결과 제출은 그 대상 과제의 주인 ·"
                           " 편집자만 하므로, 토큰을 받은 그 사람의 Claude(게이트웨이 위임)로 부릅니다.", 404)

    def not_planned(status: str) -> AppError:
        return AppError("brief_panel_not_planned",
                        f"이 브리프 토큰의 패널은 이미 '{status}' 다 — 다른 실행이 집었다. 앱 화면에서 새 토큰을 받는다.", 409,
                        detail={"panel_id": panel["id"], "status": status})

    if panel["status"] != "planned":
        raise not_planned(str(panel["status"]))
    payload = brief_payload(target_key, tier, owner_sub=panel["owner_sub"], panel_id=panel["id"])
    item = next((p for p in payload["panels"] if p["panel_id"] == panel["id"]), None)
    if item is None:                                     # 확인과 조립 사이에 다른 실행이 집었다
        row = store.query_one("SELECT status FROM rr_panels WHERE id = ?", (panel["id"],))
        raise not_planned(str(row["status"]) if row is not None else "absent")
    evidence = item["delib_opts"]["evidence"]
    with store.tx():
        # 방식 바꾸기(post_target_flow)와 겹치지 않게 동결은 트랜잭션 안에서 방식을 다시 본다 — 조립하는 사이(근거 채널은 수십 초)
        # 대상이 cells 로 바뀌었으면 얼리지 않는다. 바꾸기는 그 트랜잭션 안에서 얼린 패널을 보고 막는다(RC-1).
        if _target_flow(store, target_key) == "cells":
            raise _cells_flow_web_only()
        item["brief_frozen"] = runner.freeze_brief(store, panel, evidence)
        _keep_brief_loss(store, panel["id"], item)
    item["delib_opts"]["evidence"] = [{**e, "result_chars": len(str(e.get("result") or "").strip())} for e in evidence]
    out = {k: v for k, v in payload.items() if k not in _MCP_BRIEF_DROP}
    out["panels"] = [item]
    out["meta"] = {k: v for k, v in payload["meta"].items() if k != "shielded"}
    notice = _mcp_brief_notice(item)
    if notice:
        out["brief_notice"] = notice
    return out


def brief_payload(target_key: str, tier: str = "B", *, owner_sub: str | None = None,
                  actor: str | None = None, exclude: tuple[str, ...] = (),
                  issue_token: bool = False, panel_id: str | None = None) -> dict:
    """`GET /api/targets/{key}/brief?tier=` 본체 — MCP `risk_get_brief` 와 같은 함수.

    Tier A 대표 패널은 웹 러너 전용이라 여기서 막는다(§6.11). 패널이 없으면 결정론 편성으로 `planned` 1건을 만든다.
    `panel_id` 를 주면 그 planned 패널 하나로만 조립하고 새로 편성하지 않는다(MCP 토큰 길 — 좌석 기억 E7 도 그 패널 좌석이다).
    """
    if tier not in planner.TIERS:
        raise AppError("E100", f"tier 는 {list(planner.TIERS)} 중 하나여야 합니다 — {tier!r}.", 422)
    if tier == "A":
        raise AppError("tier_a_web_only", "Tier A 대표 패널은 웹 러너 전용입니다.", 422)
    target = _target_row(target_key, owner_sub)
    if target["flow"] == "cells":
        # 패널 브리프는 패널 방식의 것이다 — Claude Code 보충 회차(hwax-risk-review.js)는 panels 대상에서만 돈다(D-24). 토큰을
        # 내지 않으므로 cells 대상의 risk_get_brief 도 여기서 막힌다(편성·동결을 쓰기 전에).
        raise _cells_flow_web_only()
    store = get_store()

    rows = store.query(
        "SELECT id, target_key, owner_sub, panel_no, tier, seats_json, modifiers_json, rounds, budget_json,"
        " status FROM rr_panels WHERE target_key = ? AND status = 'planned' ORDER BY panel_no", (target_key,))
    panels = [_planned_panel(r) for r in rows]
    # 다시 저장을 기다리는 패널이 있으면 새로 편성하지 않는다 — 그 패널이 pending 으로 돌려놓은 좌석을 이 편성이 가져가면
    # 브리프 탭을 열기만 해도 저장해 둔 결과가 영영 다시 앉지 못한다(RR-ADV-1). 막힘과 푸는 길은 응답의 repersist_pending 이다.
    waiting = runner.awaiting_repersist(store, target_key) if panel_id is None and not panels else []
    if panel_id is not None:
        panels = [p for p in panels if p["id"] == panel_id]
    elif not panels and not waiting:
        # 편성은 결정론이라 멱등이다(§8.2.5 risk_get_brief 주석).
        fresh = planner.plan_next_panel(store, target_key, tier)
        if fresh is not None:
            panels = [fresh]

    seats = panels[0]["seats"] if panels else None
    panel_id = panels[0]["id"] if panels else None
    # REST·MCP 미리보기도 같은 브리프를 만든다 — E10 을 러너에만 두면 이 경로의 그 블록이 영영 빈다.
    # 24 h 캐시가 있어 미리보기가 게이트웨이를 매번 왕복하지는 않는다(§5.6.2).
    # 자격은 (b) 타깃 owner → (a) 서비스 순이다 — 서비스 시야로만 부르면 빈 응답이 'VOC 0건' 으로 굳는다.
    field = field_source.for_target(store, target_key)
    try:
        # 크기는 MCP 보충 경로의 JS 파이프라인 상한(`PROFILE_MCP`)이다 — 웹 러너와 같은 방패 모드로 조립한다(이름에 판단어가
        # 든 부품 하나로 그 타깃의 MCP 브리프가 E500 으로 죽지 않게, 무엇을 쌌는지는 meta.shielded). E7 은 첫 패널 좌석
        # 기준 한 벌을 전 패널에 싣는다(P-09 — 오케스트레이터가 패널별 근거를 코드로 집게 된 뒤에 가른다).
        brief = brief_module.build_brief(store, target_key, seats=seats, panel_id=panel_id,
                                        exclude=exclude, owner_sub=target["owner_sub"], field=field,
                                        shield_lint=True, profile=brief_module.PROFILE_MCP)
    finally:
        # 채널은 자기 httpx.Client 를 소유한다 — 미리보기 요청마다 소켓이 새지 않게 닫는다.
        if field is not None:
            field.close()
    # E0c(좌석 계약)는 build_delib_opts 가 다시 끼우므로 엔진 몫 evidence 에서는 뺀다.
    engine_evidence = [item for item, key in zip(brief["evidence"], brief["keys"]) if key != "E0c"]

    out_panels = []
    for panel in panels:
        loss: dict = {}
        item = {
            "panel_id": panel["id"],
            "panel_no": panel["panel_no"],
            "seats_json": panel["seats_json"],
            "delib_opts": runner.build_delib_opts(store, config.settings, panel, evidence=engine_evidence,
                                                  loss=loss, profile=brief_module.PROFILE_MCP),
        }
        # 브리프가 상한에 잘랐거나 «» 로 싼 줄 — 웹 러너가 패널 품질에 남기는 것과 같은 값이다(E0c 는 이 패널의 계약표로 간다).
        clipped = {k: v for k, v in (brief["meta"].get("clipped") or {}).items() if k != "E0c"}
        if clipped:
            loss["brief_clipped"] = clipped
        if brief["meta"].get("shielded"):
            loss["brief_shielded"] = list(brief["meta"]["shielded"])
        # 칸을 넘겨 빠진 항목·다 못 실은 메모는 그 패널 옆에 적는다 — 호출자가 받은 근거를 전부라고 읽지 않게.
        item.update(loss)
        if issue_token:
            # L2 오케스트레이터가 게이트웨이 MCP 로 같은 브리프를 다시 받을 유일한 열쇠다(§8.2.5).
            item["brief_token"] = issue_brief_token(store, panel["id"])
        out_panels.append(item)
    payload = {
        "target_key": target_key,
        "tier": tier,
        "panels": out_panels,
        "evidence": brief["evidence"],
        "keys": brief["keys"],
        "refs": brief["refs"],
        "budget": {"bytes": brief["meta"]["budget_used"], "dropped": brief["meta"]["dropped"]},
        "meta": brief["meta"],
    }
    # §6.11 — actor 가 타깃 owner 로 해석되지 않으면 이유를 남긴다(게이트웨이 신고값은 미검증).
    if actor is not None and actor != target["owner_sub"]:
        payload["reason"] = "caller_unresolved"
    if waiting:
        payload["repersist_pending"] = [{"panel_id": p["id"], "panel_no": p["panel_no"], "error": p["error"]}
                                        for p in waiting]
        payload["repersist_notice"] = runner.repersist_pending_note(waiting)
    return payload


@router.get("/targets/{target_key}/brief")
def get_brief(target_key: str, tier: str = "B",
              ident: identity.Identity = Depends(identity.current)) -> dict:
    """패널 브리프 + 패널마다 1건의 `brief_token`(MCP `risk_get_brief` 의 열쇠, §8.2.5).

    읽기가 아니다 — 패널을 편성하고 토큰을 새로 낸다(결과를 낼 사람의 열쇠다). 그래서 구성원 읽기(MB-1)가 아니라 쓰기 문이다 — 그 대상
    과제의 편집자 이상(결과를 낼 수 있는 사람 — MB-14)이고 보기는 403 이다."""
    return brief_payload(target_key, tier, owner_sub=_target_writer(target_key, ident), issue_token=True)


# ================================================================ 패널 결과 회수(REST·MCP 공용)
EVENT_KINDS = ("status", "evidence", "personas", "turn", "warning", "error")
EVENTS_MAX = 400
EVENT_FIELD_MAX = 200


def _check_events(events: list[dict] | None) -> tuple[list[dict] | None, bool]:
    """events[] 형식 검사(plan §8.2.3) — kind 어휘·문자열 길이 위반은 422, 400건 초과는 앞 400건만 받는다."""
    if events is None:
        return None, False
    checked: list[dict] = []
    for item in events:
        if not isinstance(item, dict) or str(item.get("kind") or "") not in EVENT_KINDS:
            raise AppError("E100", f"events[] 항목 형식 위반 — kind 는 {list(EVENT_KINDS)} 중 하나여야 합니다.", 422)
        for key, value in item.items():
            if isinstance(value, str) and len(value) > EVENT_FIELD_MAX:
                raise AppError("E100", f"events[].{key} 가 {EVENT_FIELD_MAX}자를 넘습니다.", 422)
        checked.append(item)
    return checked[:EVENTS_MAX], len(checked) > EVENTS_MAX


def _omitted_lines(items: list[dict] | None) -> list[str]:
    """MCP 오케스트레이터가 신고한 '좌석에 못 간 근거' `[{source, text}]` 를 `engine_withheld` 줄로 옮긴다.

    줄 모양은 웹 러너가 엔진 카드를 옮겨 적는 것(`runner.withheld_by_engine`)과 같다 — `<source> — <text>`.
    자르지도 거절하지도 않는다 — 웹 러너 길도 엔진 사유를 통째로 옮긴다. 이 신고는 결과 제출에 얹혀 오므로, 사유
    문장이 길다고 422 를 내면 패널 결과가 통째로 원장에 못 들어간다. 종전에는 200자에서 말없이 끊어 사유 뒤쪽(무엇을
    몇 건 · 어느 설정)이 사라졌다.
    """
    lines: list[str] = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "").strip()
        note = str(item.get("text") or "").strip()
        line = f"{source} — {note}" if source and note else source or note
        if line and line not in lines:
            lines.append(line)
    return lines


def _seat_contract_rev() -> str:
    """seat-contract.v1.json 의 sha256[:12](D6 model_json.seat_contract_rev)."""
    return sha256_hex(taxonomy.asset_path("seat-contract").read_bytes())[:12]


# MCP 길(미검증 actor) 패널의 회수 격리를 사람이 푸는 큐 항목의 표지(B28 · plan §3.4.1 · §6.11). 큐 kind 는 DDL 어휘 안에서 고른다 —
# 격리된 원자의 큐는 suspect_text 이고(plan §5.2.3 '브리프에 실을 수 없는(격리된) 원자'), payload.reason 이 의심 문구 항목과 가른다.
ACTOR_UNVERIFIED = "actor_unverified"


def _queue_actor_recall(store: Any, panel: dict, *, actor: str | None, findings_n: int, characters_n: int) -> None:
    """그 패널의 격리를 풀 큐 항목 하나(소유자는 패널의 소유자) — 같은 패널의 열린 항목이 있으면 그 항목의 수만 고친다(같은 결과를 다시
    내도 항목은 하나다)."""
    payload = canonical_json({"reason": ACTOR_UNVERIFIED, "target_key": panel["target_key"], "panel_id": panel["id"],
                              "actor": actor, "findings_n": int(findings_n), "characters_n": int(characters_n)})
    opened = store.query_one(
        "SELECT id FROM rr_curation_queue WHERE kind = 'suspect_text' AND status = 'open'"
        " AND json_extract(payload_json, '$.reason') = ? AND json_extract(payload_json, '$.panel_id') = ?",
        (ACTOR_UNVERIFIED, panel["id"]))
    if opened is not None:
        store.execute("UPDATE rr_curation_queue SET payload_json = ? WHERE id = ?", (payload, opened["id"]))
        return
    store.execute("INSERT INTO rr_curation_queue(id, owner_sub, kind, payload_json, status, created_at)"
                  " VALUES (?, ?, 'suspect_text', ?, 'open', ?)", (new_uuid(), panel["owner_sub"], payload, now_epoch()))


def complete_panel(panel_id: str, *, engine: str, decision_text: str, turns: list[dict],
                   report_id: Any = None, conv_id: str | None = None,
                   events: list[dict] | None = None, model: str | None = None,
                   actor: str | None = None, actor_verified: bool = False,
                   owner_sub: str | None = None, evidence_omitted: list[dict] | None = None) -> dict:
    """`POST /api/panels/{id}/complete` 본체 — MCP `risk_submit_panel_result` 와 같은 함수.

    파서는 앱 단일 구현(`narrative.parse_risk_spec`)이고 병합은 `registry.merge` 다. `owner_sub` 는 패널 행을
    승계한다 — `actor`(게이트웨이 신고 이메일)로 소유자를 바꾸지 않는다(§6.11).

    `evidence_omitted` 는 MCP 길의 것이다 — 심의가 좌석에 주지 못한 근거를 오케스트레이터가 `[{source, text}]` 로
    신고한다. `events` 에 섞어 받지 않는다. events[] 가 오면 좌석 귀속을 다시 세므로, 좌석 도구 경로가 없는
    그 길의 `used_tool` 이 '모름(null)' 에서 '안 썼다(false)' 로 바뀐다.
    """
    if engine not in ("mcp", "web"):
        raise AppError("E100", f"engine 은 mcp|web 여야 합니다 — {engine!r}.", 422)
    panel = _panel_row(panel_id, owner_sub)
    # planned 는 MCP L1·L2 의 진입 상태다(§6.11 — '패널이 planned 로 미리 편성돼 있어야 하며 없으면 409').
    if panel["status"] not in ("planned", "running", "done", "error"):
        raise AppError("E409", f"패널이 planned·running(또는 재제출 대상 done·error)이 아닙니다 — {panel['status']}.", 409)
    resubmit = panel["status"] in ("done", "error")

    # 서술 저장이 없으면 패널을 done 으로 옮기지 않는다 — 좌석이 running 에 고착돼 그 타깃 편성이 막힌다.
    persist = getattr(narrative, "persist_panel_result", None)
    if not callable(persist):
        raise _not_implemented("패널 결과 회수", "narrative.persist_panel_result 가 아직 없다(§6.7.2 8단계)")

    checked, truncated = _check_events(events)
    seats = _loads(panel["seats_json"], [])
    attribution = runner.attribute_events(checked, [s.get("key") for s in seats])
    spec = narrative.parse_risk_spec(decision_text)
    parsed = spec is not None
    store = get_store()
    now = now_epoch()
    # 쟁점 패널(M3 S3-7)은 cells 대상에서 도는 패널이다 — 좌석 원장을 쓰지 않고 결과로 쟁점을 정한다(러너와 같은 갈래).
    issue_panel = (store.query_one("SELECT kind FROM rr_panels WHERE id = ?", (panel_id,)) or {"kind": None})["kind"] == "issue"

    # engine·tool_mode — MCP 경로는 좌석 도구 호출 경로가 없어 evidence_only 등급이다(§6.11).
    # 재제출은 기존 engine·tool_mode 를 유지한다(§6.11 재제출 행).
    engine_stored = str(panel["engine"] or engine) if resubmit else engine
    if resubmit:
        tool_mode = panel["tool_mode"] or ("evidence_only" if engine_stored == "mcp" else "tools")
    else:
        tool_mode = "evidence_only" if engine == "mcp" else (panel["tool_mode"] or "tools")
    model_json = _loads(panel["model_json"], {})
    if engine == "mcp":
        model_json = {
            "runtime": "claude-code", "provider": None, "model": model or "unknown",
            "captured": "caller_reported", "engine_rev": None,
            # chair_rev 는 엔진(deliberation.py) 상수의 해시라 앱에 원문이 없다 — MCP 경로에서는 비운다.
            "chair_rev": None, "seat_contract_rev": _seat_contract_rev(),
        }
    elif model:
        model_json = {**model_json, "model": model, "captured": "caller_reported"}

    quality = _loads(panel["quality_json"], {})
    quality.update({"actor": actor, "actor_verified": bool(actor_verified)})
    # 근거 등급 규칙의 판(BQ-6 · 사용자 결정 D-19) — 처음 저장하는 패널은 지금 판이고, 이미 저장된(done) 패널을 다시 내면 그 패널이
    # 처음 저장된 판이다. 판 표식이 없는 done 패널은 업그레이드 전에 저장된 것이라 그때 규칙으로 다시 낸다 — 엄격해진 규칙이 소급되면
    # 사람이 확정한 판정 옆의 등급이 움직인다. error 패널은 저장된 원자가 없어 처음 저장이다.
    grade_rules = (str(quality.get("grade_rules") or narrative.GRADE_RULES_LEGACY) if panel["status"] == "done"
                   else narrative.GRADE_RULES)
    quality["grade_rules"] = grade_rules
    # events[] 가 없으면 귀속 값은 건드리지 않는다 — 재제출이 기존 attribution_rate·extra_seats 를 지우면 안 된다(§8.2.3).
    if checked is not None:
        quality["attribution_rate"] = attribution["attribution_rate"]
        quality["extra_seats"] = list(attribution["extra_seats"])
    flags = list(quality.get("flags") or [])
    if attribution["extra_seats"] and "rescreen_seats" not in flags:
        flags.append("rescreen_seats")
    if not parsed and "spec_parse_failed" not in flags:
        flags.append("spec_parse_failed")           # §6.5.5 — 파싱 실패는 플래그로 남는다(§6.9 C2 차단 조건).
    if parsed and "spec_parse_failed" in flags:
        flags.remove("spec_parse_failed")           # 보정 재제출로 해결됐다.
    # 엔진이 좌석에 주지 않았다고 알린 근거 — 러너 경로와 같은 표기로 남긴다. events[] 없는 재제출은 지우지 않는다.
    withheld = runner.withheld_by_engine(checked)
    withheld += [line for line in _omitted_lines(evidence_omitted) if line not in withheld]
    if withheld:
        quality["engine_withheld"] = withheld
        if "engine_withheld" not in flags:
            flags.append("engine_withheld")
    # events 상한(EVENTS_MAX)을 넘겨 뒤를 버렸다 — 응답에만 알리면 원장에는 흔적이 없고 뒤 좌석의 도구 사용이 0 으로 세진다.
    if truncated:
        quality["events_truncated"] = {"received": len(events or ()), "kept": len(checked or ())}
        if "events_truncated" not in flags:
            flags.append("events_truncated")
    quality["flags"] = flags

    # 상태 전이·서술 저장·좌석 회계·등록부 병합은 한 트랜잭션이다 — 중간 실패의 반쪽 저장을 막는다.
    with store.tx():
        # 패널 결과는 패널 방식 대상에만 앉는다 — 방식 바꾸기와 같은 트랜잭션 순서로 본다(RC-1). 토큰을 받은 뒤 대상이 cells 로
        # 바뀌었으면 늦게 온 결과(MCP L2 회차)가 그 대상의 좌석·의견·등록부를 조용히 바꾸지 않는다(D-24 — 비교 중 등록부 고정).
        if _target_flow(store, panel["target_key"]) == "cells" and not issue_panel:
            raise AppError("flow_mismatch", "이 패널의 대상은 그 사이 카드 대조(flow='cells') 방식으로 바뀌었다 — 패널 결과를 앉히지"
                           " 않는다. 결과를 살리려면 검토 잡이 서기 전에 방식을 panels 로 되돌린(POST /api/targets/"
                           f"{panel['target_key']}/flow) 뒤 다시 낸다.", 422,
                           detail={"flow": "cells", "panel_id": panel_id})
        # planned 패널은 좌석이 assigned 다 — 종결 전에 running 으로 이어 원장 상태를 맞춘다(§6.8.2 전이표). 이 전이도
        # 같은 트랜잭션이다 — 밖에서 커밋하면 저장이 터졌을 때 패널·좌석이 running 에 굳어 그 타깃이 멈춘다.
        if panel["status"] == "planned" and not issue_panel:
            planner.start_panel_seats(store, panel_id)
        if panel["status"] == "error" and not issue_panel:
            # error 로 닫힌 패널의 좌석은 pending·panel_id NULL 이라 원장 갱신(apply_seat_results)이 건너뛴다 — 먼저
            # 그 패널로 되찾는다. 한 석이라도 다른 데 가 있으면 다시 앉히지 않는다(WP1 R-5).
            reclaimed = planner.reclaim_panel_seats(store, panel_id)
            if reclaimed["moved"]:
                raise AppError("seats_moved", "좌석이 이미 다른 데 가 있다 — 이 패널의 결과로 다시 앉히지 않는다.", 409,
                               detail={"moved": reclaimed["moved"]})
        store.execute(
            "UPDATE rr_panels SET status = 'done', engine = ?, tool_mode = ?, decision_text = ?, risk_spec_json = ?,"
            " risk_spec_parsed = ?, conv_id = COALESCE(?, conv_id), report_id = COALESCE(?, report_id),"
            " model_json = ?, quality_json = ?, ended_at = ? WHERE id = ?",
            (engine_stored, tool_mode, decision_text, canonical_json(spec) if parsed else None, 1 if parsed else 0,
             conv_id, report_id, canonical_json(model_json), canonical_json(quality), now, panel_id),
        )

        persisted = persist(store, panel_id, decision_text=decision_text, spec=spec, turns=turns,
                            attribution=attribution, actor=actor, grade_rules=grade_rules)
        seat_results = []
        turns_by_seat: dict[str, int] = {}
        for turn in turns:
            key = str(turn.get("persona") or "")
            if key:
                turns_by_seat[key] = turns_by_seat.get(key, 0) + 1
        for seat in persisted.get("seats") or []:
            key = seat.get("agent_key")
            attr = attribution["seats"].get(key) or {}
            seat_results.append({
                "agent_key": key, "opinion_id": seat.get("opinion_id"),
                "turns_n": max(int(seat.get("turns_n") or 0), turns_by_seat.get(key, 0)),
                "used_tool": attr.get("used_tool"), "cited_refs_n": int(seat.get("cited_refs_n") or 0),
                "abstained": bool(seat.get("abstained")),
            })
        if issue_panel:
            issues_module.resolve_issue(store, panel_id)      # 지금 패널이 아니면(옛 패널 재제출) 쟁점을 건드리지 않는다
            applied = {"seats": []}
        else:
            applied = planner.apply_seat_results(store, panel_id, seat_results, decision_ok=bool(decision_text),
                                                 model=model_json.get("model"))
        # 원장이 실제로 바뀐 좌석이 있을 때만 참이다 — 이미 종결된 패널을 다시 내면 거짓이다(종전에는 늘 참이었다).
        coverage_updated = any(item.get("updated") for item in applied["seats"])

        # 미검증 actor(MCP 경로)가 낸 원자는 회수에서 격리한다 — 이 타깃 등록부·보고서에는 그대로 남고
        # 다른 과제 브리프의 E5·E6·E7 후보에서만 빠진다(plan §3.4.1 회수 격리·§6.11).
        if not actor_verified and config.settings.risk_recall_require_verified_actor:
            findings_n = store.execute("UPDATE rr_findings SET recall_eligible = 0 WHERE panel_id = ?", (panel_id,))
            characters_n = store.execute("UPDATE rr_character SET recall_eligible = 0 WHERE id LIKE ?", (f"{panel_id}#%",))
            # 되돌리는 길(B28) — 사람이 큐에서 approve_recall 로 푼다. 격리한 원자가 있을 때만, 열린 항목이 없을 때만 세운다.
            if findings_n or characters_n:
                _queue_actor_recall(store, panel, actor=actor, findings_n=findings_n, characters_n=characters_n)

        merged = registry_module.merge(store, panel["target_key"])
        level = registry_module.close_level(store, panel["target_key"])

    out = {
        "panel_id": panel_id,
        "parsed": parsed,
        "findings_n": int(merged.get("findings") or 0),
        "clusters": int(merged.get("clusters") or 0),
        "coverage_updated": coverage_updated,
        "attribution_rate": quality.get("attribution_rate"),
        "level": level.get("level"),
        "engine": engine_stored,
        "tool_mode": tool_mode,
    }
    if truncated:
        out["events_truncated"] = True
    return out


class PanelCompleteBody(BaseModel):
    engine: str
    conv_id: str | None = None
    decision_text: str
    turns: list[dict] = Field(default_factory=list)
    report_id: int | None = None
    events: list[dict] | None = None
    model: str | None = None


@router.post("/panels/{panel_id}/complete")
def post_panel_complete(panel_id: str, body: PanelCompleteBody,
                        ident: identity.Identity = Depends(identity.current)) -> dict:
    """패널 결과 제출 · 재제출 — 그 대상 과제의 편집자 이상이 낸다(plan §0.6 '잡' — MB-14). owner_sub 는 패널 행(대상 주인)을 승계하고 낸
    사람은 actor 다(§6.11)."""
    actor = _require_user(ident)
    return complete_panel(panel_id, engine=body.engine, decision_text=body.decision_text, turns=body.turns,
                          report_id=body.report_id, conv_id=body.conv_id, events=body.events,
                          model=body.model, actor=actor, actor_verified=True, owner_sub=_panel_writer(panel_id, ident))


@router.post("/panels/{panel_id}/repersist")
def post_panel_repersist(panel_id: str, discard: bool = False,
                         ident: identity.Identity = Depends(identity.current)) -> dict:
    """persist_error 로 닫힌 패널을 저장된 엔진 결과로 다시 앉힌다(과제 editor 이상, WP1 R-2).

    200 {panel_id, status:'done', level, coverage, findings_n, …} · 404 result_absent · 409 not_error · target_busy ·
    seats_moved({moved:[…]}) · 422 persist_failed. 본체는 runner.repersist_panel 이고 rr_audit 에 한 행이 남는다.

    `?discard=1` 은 다시 저장을 포기한다(RR-ADV-1) — 다시 저장을 기다리는 패널이 남은 타깃은 편성되지 않으므로, 같은 결과로
    다시 저장이 되풀이해 실패하면 이것이 그 타깃을 푸는 길이다. 200 {panel_id, status:'error', error:'persist_abandoned: …',
    abandoned:true} · 409 not_awaiting_repersist. 엔진 결과는 패널에 남는다. 본체는 runner.abandon_repersist.
    """
    email = _require_user(ident)
    store = get_store()
    row = store.query_one(
        "SELECT p.id, p.error, p.owner_sub AS owner_sub, t.project_id FROM rr_panels p"
        " JOIN rr_targets t ON t.target_key = p.target_key WHERE p.id = ?", (panel_id,))
    missing = AppError("E404", f"패널을 찾을 수 없습니다 — {panel_id}.", 404)
    # 과제 주인의 패널만 — 남이 과제에 매단 행은 없는 패널과 같다(결과 제출의 `_panel_writer` · `_target_editor` 와 같은 규칙, MB-20).
    if row is None or not _owner_anchored(row["owner_sub"], row["project_id"]):
        raise missing
    if not _is_admin(ident):
        _member_or_missing(row["project_id"], email, "editor", missing)
    _note_admin_write(ident, row["project_id"])
    via = _admin_via(ident, row["project_id"])
    # MCP risk_repersist_panel 은 (mcp, 0) 이다(사용자 결정 10-31 — 종전에는 둘 다 기본값 rest · 1).
    channel = AUDIT_CHANNELS.get(ident.source, "rest")
    if discard:
        out = runner.abandon_repersist(store, panel_id)
        _audit(store, email, scope="panel", subject_id=panel_id, project_id=row["project_id"],
               action="panel.repersist_discard", before={"error": row["error"]}, after={"error": out["error"]},
               channel=channel, actor_verified=channel != "mcp", via=via)
        return out
    out = runner.repersist_panel(store, config.settings, panel_id)
    _audit(store, email, scope="panel", subject_id=panel_id, project_id=row["project_id"], action="panel.repersist",
           after={"status": out["status"], "level": out.get("level"), "findings_n": out.get("findings_n")},
           channel=channel, actor_verified=channel != "mcp", via=via)
    return out


# ================================================================ 성격·유사·참조
@router.get("/projects/{project_id}/character")
def get_character(project_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """성격 프로파일 3층(seed · panel · confirmed)을 섞지 않고 그대로 준다(§4.6.4). 구성원(보기 이상)이 읽는다(MB-1)."""
    email = _require_user(ident)
    project = _project_row(project_id, _project_reader(project_id, email, admin=_admin_reader(ident)))
    rows = get_store().query(
        "SELECT id, facet, tag, tags_json, statement, polarity, cites_json, by_json, support_panels,"
        " support_targets, confidence, needs_review, status, first_target_key, updated_at"
        " FROM rr_character WHERE project_id = ? ORDER BY facet, status, id", (project_id,))
    layers: dict[str, list[dict]] = {"seed": [], "panel": [], "confirmed": [], "superseded": []}
    for row in rows:
        item = dict(row)
        item["tags"] = _loads(item.pop("tags_json"), [])
        item["cites"] = _loads(item.pop("cites_json"), [])
        item["by"] = _loads(item.pop("by_json"), [])
        layers.setdefault(item["status"], []).append(item)
    return {"project_id": project_id, "character_status": project["character_status"], "layers": layers}


@router.get("/projects/{project_id}/similar")
def get_similar(project_id: str, k: int = 5, ident: identity.Identity = Depends(identity.current)) -> dict:
    """출처별 top-k(계보·벡터·서술·subject). 경로를 섞지 않는다(§5.7).

    구성원(보기 이상)이 읽는다(MB-1) — 그때 다른 과제는 주인과 부른 사람 둘 다 읽는 것만 싣는다(MCP risk_similar_projects 와 같은 규칙,
    D46 — 구성원이 주인만 보는 과제를 알게 되지 않는다). 주인의 답은 그대로다."""
    email = _require_user(ident)
    admin = _admin_reader(ident)
    owner_sub = _project_reader(project_id, email, admin=admin)
    _project_row(project_id, owner_sub)
    # 관리자는 전 과제를 읽는다(OI-5) — 주인의 답이다. 그렇게 실린 다른 과제는 우회로 본 것이라 과제마다 열람 줄을 남긴다(구성원인 과제는
    # 남지 않는다 — 사용자 결정 11-01).
    out = brief_module.similar_projects(get_store(), project_id, k, owner_sub=owner_sub,
                                        caller_projects=None if owner_sub == email or admin else readable_project_ids(email))
    if admin and owner_sub != email:
        _note_admin_reads(admin, {e.get("project_id") for part in ("lineage", "vector", "text", "merged")
                                  for e in out.get(part) or ()}
                          | {p for e in out.get("subject") or () for p in e.get("project_ids") or ()})
    return out


def _first_member_row(sql: str, params: tuple, email: str, *, admin: AdminRead | None = None) -> dict | None:
    """원장 참조 행 가운데 부른 사람이 열 수 있는 첫 행 — 그 과제의 구성원(project_role — 소유자 · rr_project_members, 보기 권한도)이다
    (D50 — 종전에는 행의 owner_sub 로만 걸러 구성원이 못 열었다). 과제는 SQL 의 `_ref_project` 칸(행 · 대상 · 스냅샷 · 스냅샷 잡의
    과제)으로 받아 응답에서 뗀다. 과제를 모르는 행은 그 행의 주인(`_ref_owner`)만 연다. 구성원이 아닌 관리자에게 연 행은 그 과제의 열람
    줄을 남긴다(`_note_admin_read`)."""
    for row in get_store().query(sql, params):
        item = dict(row)
        owner, project = item.pop("_ref_owner"), item.pop("_ref_project")
        # 관리자는 전 과제의 구성원처럼 연다(OI-5) — 과제를 모르는 행은 그대로 그 행의 주인만이다.
        if (admin or project_role(str(project), email) is not None) if project else owner == email:
            _note_admin_read(admin, project)
            return item
    return None


def _ref_from_store(info: dict, owner_sub: str, *, admin: AdminRead | None = None) -> dict | None:
    """스냅샷 스코프 없이 전역으로 주소가 잡히는 참조(reg·narr·tool·rpt·inc·card·req·voc·paper)를 원장에서 찾는다. reg · narr · tool 은
    그 과제의 구성원이 연다(`_first_member_row`) — 남에게는 없는 참조와 같다. req · voc · paper 는 과제 스코프가 참조에 없어 부른 사람의
    것을 먼저 보고(오늘 그대로), 없으면 구성원인 과제(그 과제 주인의 행)의 것을 본다(MB-1). 관리자는 전 과제에서 찾고 구성원이 아닌 과제의
    행을 열면 그 과제의 열람 줄을 남긴다(`_note_admin_read`)."""
    store = get_store()
    kind = info["kind"]
    if kind == "req":
        # 과제 스코프는 참조 문자열에 없다 — 호출자 소유 요구에서 찾는다. 범위·정렬은 인용 해석과 같다
        # (waived 제외·kind 순서, §2.8b) — 갈리면 인용은 해석되는데 REST 가 404 가 된다.
        cols = "id, project_id, name, kind, op, value_json, unit, status, source_ref"
        row = store.query_one(
            f"SELECT {cols} FROM rr_requirements"
            " WHERE name = ? AND owner_sub = ? AND status IN ('candidate','confirmed')"
            " ORDER BY kind LIMIT 1", (info["name"], owner_sub))
        if row is None:
            row = store.query_one(
                f"SELECT {cols} FROM rr_requirements WHERE name = ? AND status IN ('candidate','confirmed')"
                f" AND {_member_row_sql('rr_requirements', admin=admin)} ORDER BY kind, project_id LIMIT 1",
                (info["name"], owner_sub))
            if row is not None:
                _note_admin_read(admin, row["project_id"])
        return dict(row) if row is not None else None
    if kind in ("voc", "paper"):
        key = info["issue_key"] if kind == "voc" else info["paper_id"]
        found = narrative.find_field_item(store, kind, key, product_code=info.get("product_code"), owner_sub=owner_sub)
        if found is None:
            # 브리프 호출 원장은 대상마다 그 대상 주인의 행이다 — 구성원인 과제의 대상마다 찾는다(새 대상부터).
            for row in store.query("SELECT target_key, owner_sub, project_id FROM rr_targets"
                                   f" WHERE {_member_row_sql('rr_targets', admin=admin)} ORDER BY created_at DESC, target_key",
                                   (owner_sub,)):
                found = narrative.find_field_item(store, kind, key, product_code=info.get("product_code"),
                                                  target_key=row["target_key"], owner_sub=row["owner_sub"])
                if found is not None:
                    _note_admin_read(admin, row["project_id"])
                    break
        return found
    if kind == "reg":
        return _first_member_row(
            "SELECT target_key, cluster_key, merged_json, severity, judgement, status, support, contested,"
            " owner_sub AS _ref_owner, (SELECT project_id FROM rr_targets t WHERE t.target_key = rr_registry.target_key)"
            " AS _ref_project FROM rr_registry WHERE target_key = ? AND cluster_key = ?",
            (info["target_key"], info["cluster_key"]), owner_sub, admin=admin)
    if kind == "narr" and "finding_id" in info:
        return _first_member_row(
            "SELECT finding_id, claim_uid, opinion_id, cluster_key, severity, judgement, status, finding_json,"
            " owner_sub AS _ref_owner, project_id AS _ref_project FROM rr_findings WHERE finding_id = ?",
            (info["finding_id"],), owner_sub, admin=admin)
    if kind == "narr":
        return _first_member_row(
            "SELECT id, project_id, facet, tag, statement, status, owner_sub AS _ref_owner, project_id AS _ref_project"
            " FROM rr_character WHERE id = ?", (info["character_id"],), owner_sub, admin=admin)
    if kind == "tool" and "conv_id" in info:
        # 레거시 참조 — 포털 대화가 지워져도 rr_panel_calls(conv_id, activity_idx)로 해석한다(§6.7.2 7단계).
        row = _first_member_row(
            "SELECT call_id, panel_id, target_key, seq, agent_key, tool, result_gz, result_bytes, sha256,"
            " conv_id, activity_idx, owner_sub AS _ref_owner, (SELECT project_id FROM rr_targets t"
            " WHERE t.target_key = rr_panel_calls.target_key) AS _ref_project FROM rr_panel_calls"
            " WHERE conv_id = ? AND activity_idx = ? ORDER BY call_id", (info["conv_id"], int(info["idx"])), owner_sub,
            admin=admin)
        return _panel_call_payload(row) if row is not None else None
    if kind == "tool" and str(info.get("call_id") or "").startswith("panel:"):
        row = _first_member_row(
            "SELECT call_id, panel_id, target_key, seq, agent_key, tool, result_gz, result_bytes, sha256,"
            " conv_id, activity_idx, owner_sub AS _ref_owner, (SELECT project_id FROM rr_targets t"
            " WHERE t.target_key = rr_panel_calls.target_key) AS _ref_project FROM rr_panel_calls WHERE call_id = ?",
            (str(info["call_id"])[len("panel:"):],), owner_sub, admin=admin)
        return _panel_call_payload(row) if row is not None else None
    if kind == "tool" and "call_id" in info:
        # 스냅샷이 없는 호출(실패 · 부분 잡의 원문)은 그 스냅샷 잡의 과제를 따른다.
        row = _first_member_row(
            "SELECT call_id, snapshot_id, seq, source_kind, app_key, channel, tool, args_json, ok, http_status,"
            " response_sha256, response_gz, response_bytes, started_at, duration_ms, error, owner_sub AS _ref_owner,"
            " COALESCE((SELECT project_id FROM rr_snapshots s WHERE s.id = rr_snapshot_calls.snapshot_id),"
            " (SELECT project_id FROM rr_snapshot_jobs j WHERE j.id = rr_snapshot_calls.job_id)) AS _ref_project"
            " FROM rr_snapshot_calls WHERE call_id = ?", (info["call_id"],), owner_sub, admin=admin)
        return _tool_call_payload(row) if row is not None else None
    return None


# `GET /api/refs/tool:<call_id>` 가 돌려주는 원문 발췌 상한(자). 넘으면 앞부분만 싣고 잘림을 표기한다.
REF_RESPONSE_MAX = 200_000


def _panel_call_payload(row: Any) -> dict:
    """rr_panel_calls 한 행 — 좌석 도구 호출 원문(§6.7.2 7단계). 원문이 없으면 quote_unverifiable 이다."""
    item = {key: row[key] for key in row.keys() if key != "result_gz"}
    blob = row["result_gz"]
    item["result_available"] = blob is not None
    if blob is None:
        item["quote_unverifiable"] = True
        return item
    text = gzip.decompress(blob).decode("utf-8")
    item["result_text"] = text[:REF_RESPONSE_MAX]
    item["result_truncated"] = len(text) > REF_RESPONSE_MAX
    return item


def _tool_call_payload(row: Any) -> dict:
    """rr_snapshot_calls 한 행을 참조 payload 로 편다 — 보관한 gzip 원문을 풀어 함께 싣는다(plan §2.11.2).

    원문이 없으면(보존기간이 지나 `response_gz=NULL`) 해시·메타만 남고 `response_available=false` 다.
    """
    item = {key: row[key] for key in row.keys() if key != "response_gz"}
    blob = row["response_gz"]
    item["response_available"] = blob is not None
    item["response_truncated"] = False
    if blob is None:
        return item
    text = gzip.decompress(blob).decode("utf-8")
    if len(text) > REF_RESPONSE_MAX:
        item["response_text"] = text[:REF_RESPONSE_MAX]
        item["response_truncated"] = True
        return item
    item["response_text"] = text
    try:
        item["response"] = json.loads(text)
    except json.JSONDecodeError:
        pass
    return item


def claims_for_ref(ref: str, *, owner_sub: str | None = None, limit: int = 100,
                   projects: list[str] | None = None, offset: int = 0) -> dict:
    """참조 1건에 앵커된 주장 목록 — MCP `risk_claims_for_ref` 와 같은 함수(rr_claim_refs 역색인, §4.4.4).

    `projects` 를 주면 그 과제에 속한 타깃의 주장만 돌려준다 — MCP 읽기의 범위 판정이 쓰는 갈래로,
    빈 목록은 '보이는 과제 0건' 이라 결과도 0건이다(§8.2.5 ②).
    """
    info = parse_ref(ref)
    if info is None:
        raise AppError("E100", f"참조 문법(plan §0.2.1)에 맞지 않습니다 — {ref!r}.", 422)
    sql = (
        "SELECT r.claim_uid AS claim_uid, r.ref_type AS ref_type, r.ref AS ref, r.quote AS quote,"
        " r.target_key AS target_key, r.dangling AS dangling, f.finding_id AS finding_id,"
        " f.direction AS direction, f.mechanism AS mechanism, f.mechanism_detail AS mechanism_detail,"
        " f.severity AS severity, f.judgement AS judgement, f.cluster_key AS cluster_key, f.status AS status"
        " FROM rr_claim_refs r LEFT JOIN rr_findings f ON f.claim_uid = r.claim_uid WHERE r.ref = ?"
    )
    params: list[Any] = [info["ref"]]
    if owner_sub is not None:
        sql += " AND r.owner_sub = ?"
        params.append(owner_sub)
    if projects is not None:
        holes = ", ".join("?" for _ in projects) or "NULL"
        sql += f" AND r.target_key IN (SELECT target_key FROM rr_targets WHERE project_id IN ({holes}))"
        params.extend(projects)
    start = max(0, int(offset or 0))
    rows = get_store().query(sql + " ORDER BY r.claim_uid LIMIT ? OFFSET ?", (*params, int(limit) + 1, start))
    truncated = len(rows) > int(limit)
    # card: 인용은 판정당 200자(사용자 결정 1 — 인용 역색인 반출과 같은 규칙, 원래 길이는 quote_chars)
    out = {"ref": info["ref"], "ref_type": info["kind"],
           "claims": [export_module._export_view("rr_claim_refs", dict(r)) for r in rows[: int(limit)]], "truncated": truncated}
    if truncated:
        out["next_offset"] = start + int(limit)        # 상한 뒤를 이어 받는다(절단 전수 조사 M1)
    return out


@router.get("/refs/{ref:path}")
def get_ref(ref: str, snapshot_id: str | None = None, diff_id: str | None = None,
            ident: identity.Identity = Depends(identity.current)) -> dict:
    """참조 1건 해석(§0.2.1 문법). 스냅샷·diff 스코프가 필요한 스킴은 쿼리로 스코프를 받는다 — 스코프는 그 스냅샷 · 비교를 읽는 구성원도
    연다(MB-1, 스냅샷 · 비교 조회와 같은 문)."""
    owner_sub = _require_user(ident)
    admin = _admin_reader(ident)                     # 관리자는 전 과제를 구성원처럼 읽는다(OI-5)
    info = parse_ref(ref)
    if info is None:
        raise AppError("E100", f"참조 문법(plan §0.2.1)에 맞지 않습니다 — {ref!r}.", 422)
    store = get_store()
    payload: Any = _ref_from_store(info, owner_sub, admin=admin)
    if payload is None and (snapshot_id or diff_id):
        ctx = narrative.SpecContext(owner_sub=owner_sub, store=store)
        if snapshot_id:
            _snapshot_row(snapshot_id, _snapshot_reader(snapshot_id, owner_sub, admin=admin))
            ctx.snapshot_ids = (snapshot_id,)
            ctx.irs = {snapshot_id: narrative.scope_ir(ir_builder.load_ir(store, snapshot_id))}
            ctx.states = {snapshot_id: state_module.load_state(store, snapshot_id) or {}}
        if diff_id:
            ctx.diff_id = diff_id
            ctx.diff = diff_module.get_diff(store, diff_id, owner_sub=_diff_reader(diff_id, owner_sub, admin=admin),
                                            part="diff")
        text = narrative.canonical_text_for(info["ref"], ctx)
        payload = {"text": text} if text is not None else None
    if payload is None:
        raise AppError("E404", f"해석되지 않는 참조입니다(dangling) — {info['ref']}.", 404)
    return {"ref_type": info["kind"], "resolved": True, "payload": payload}


# ---------------------------------------------------------------- 사전 편집과 재계산(plan §2.7.1·§0.9 P2-12)
# 사전은 성장 사전이라 편집이 곧 키 변경이다 — 추가는 마이너, 변경·삭제·stop_token 추가는 메이저다.
VOCAB_ROW_NAME = "_vocab"          # 사전 전역 행(치수 이름이 아니라 사전 자체의 자리)
VOCAB_OPS = ("add", "remove")


def _vocab_row(store: Any) -> dict:
    row = store.query_one(
        "SELECT name, synonyms_json, stop_tokens_json, vocab_version FROM rr_dim_vocab WHERE name = ?",
        (VOCAB_ROW_NAME,))
    if row is None:
        return {"synonyms": {}, "stop_tokens": [], "vocab_version": "1.0"}
    return {"synonyms": _loads(row["synonyms_json"], {}),
            "stop_tokens": _loads(row["stop_tokens_json"], []),
            "vocab_version": row["vocab_version"] or "1.0"}


def bump_vocab_version(current: str, level: str) -> str:
    """마이너 `1.<m>` · 메이저 `<M>.0`(plan §0.6 키 계보)."""
    try:
        major, minor = (int(x) for x in str(current or "1.0").split(".", 1))
    except ValueError:
        major, minor = 1, 0
    return f"{major + 1}.0" if level == "major" else f"{major}.{minor + 1}"


def vocab_recompute_pending(store: Any) -> bool:
    """메이저 승급 뒤 `recompute_part_keys.py` 가 아직 안 돈 상태(plan §2.7.1)."""
    row = store.query_one(
        "SELECT description, vocab_version FROM rr_dim_vocab WHERE name = ?", (VOCAB_ROW_NAME,))
    if row is None:
        return False
    return _loads(row["description"], {}).get("recomputed_at") is None and \
        str(row["vocab_version"] or "1.0").endswith(".0") and str(row["vocab_version"]) != "1.0"


def _save_vocab(store: Any, *, synonyms: dict, stop_tokens: list, version: str,
                owner_sub: str, recomputed_at: int | None) -> None:
    now = now_epoch()
    store.execute(
        "INSERT INTO rr_dim_vocab(name, kind, unit, description, synonyms_json, stop_tokens_json,"
        " vocab_version, created_by, created_at) VALUES (?, 'other', NULL, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(name) DO UPDATE SET description = excluded.description,"
        " synonyms_json = excluded.synonyms_json, stop_tokens_json = excluded.stop_tokens_json,"
        " vocab_version = excluded.vocab_version",
        (VOCAB_ROW_NAME, canonical_json({"recomputed_at": recomputed_at}),
         canonical_json(synonyms), canonical_json(sorted(stop_tokens)), version, owner_sub, now),
    )


class VocabSynonymBody(BaseModel):
    head: str
    from_: list[str] = Field(default_factory=list, alias="from")
    op: str = "add"

    model_config = {"populate_by_name": True}


class VocabStopTokenBody(BaseModel):
    tokens: list[str] = Field(default_factory=list)
    op: str = "add"


def _require_vocab_admin(ident: identity.Identity) -> str:
    email = _require_user(ident)
    if not _is_admin(ident):
        raise AppError("role_insufficient", "사전 편집은 risk_admin_roles 만 할 수 있습니다.", 403)
    return email


def _apply_vocab_edit(store: Any, *, level: str, mutate, owner_sub: str) -> dict:
    """사전 편집 1건 — 같은 트랜잭션에서 값과 vocab_version 을 함께 올린다.

    메이저는 재계산(`recompute_part_keys.py`)이 필수라, 재계산 전에 두 번째 메이저가 오면 409 다.
    """
    current = _vocab_row(store)
    if level == "major" and vocab_recompute_pending(store):
        raise AppError("vocab_recompute_required",
                       "직전 메이저 승급의 재계산(recompute_part_keys.py)이 아직 안 돌았습니다.", 409)
    synonyms = dict(current["synonyms"])
    stop_tokens = list(current["stop_tokens"])
    mutate(synonyms, stop_tokens)
    version = bump_vocab_version(current["vocab_version"], level)
    with store.tx():
        _save_vocab(store, synonyms=synonyms, stop_tokens=stop_tokens, version=version,
                    owner_sub=owner_sub, recomputed_at=None if level == "major" else 1)
        _audit(store, owner_sub, scope="project", subject_id=VOCAB_ROW_NAME,
               action="vocab.edit", before={"vocab_version": current["vocab_version"]},
               after={"vocab_version": version, "bump": level})
    return {"vocab_version": version, "bump": level, "synonyms": synonyms,
            "stop_tokens": sorted(stop_tokens),
            "recompute_required": level == "major"}


@router.post("/vocab/synonyms")
def post_vocab_synonyms(body: VocabSynonymBody,
                        ident: identity.Identity = Depends(identity.current)) -> dict:
    """동의어 추가는 마이너, 삭제는 메이저다(plan §2.7.1 '사전 편집과 재계산')."""
    owner_sub = _require_vocab_admin(ident)
    if body.op not in VOCAB_OPS:
        raise AppError("E100", f"op 는 {list(VOCAB_OPS)} 중 하나여야 합니다.", 422)
    head = (body.head or "").strip().lower()
    aliases = [str(x).strip().lower() for x in body.from_ if str(x).strip()]
    if not head or not aliases:
        raise AppError("E100", "head 와 from[] 이 필요합니다.", 422)

    def mutate(synonyms: dict, _stop_tokens: list) -> None:
        for alias in aliases:
            if body.op == "add":
                synonyms[alias] = head
            else:
                synonyms.pop(alias, None)

    return _apply_vocab_edit(get_store(), level="minor" if body.op == "add" else "major",
                             mutate=mutate, owner_sub=owner_sub)


@router.post("/vocab/stop-tokens")
def post_vocab_stop_tokens(body: VocabStopTokenBody,
                           ident: identity.Identity = Depends(identity.current)) -> dict:
    """stop_token 추가·삭제는 둘 다 키를 바꾼다 — 메이저 승급이다(plan §2.7.1)."""
    owner_sub = _require_vocab_admin(ident)
    if body.op not in VOCAB_OPS:
        raise AppError("E100", f"op 는 {list(VOCAB_OPS)} 중 하나여야 합니다.", 422)
    tokens = [str(x).strip().lower() for x in body.tokens if str(x).strip()]
    if not tokens:
        raise AppError("E100", "tokens[] 가 필요합니다.", 422)

    def mutate(_synonyms: dict, stop_tokens: list) -> None:
        for token in tokens:
            if body.op == "add" and token not in stop_tokens:
                stop_tokens.append(token)
            elif body.op == "remove" and token in stop_tokens:
                stop_tokens.remove(token)

    return _apply_vocab_edit(get_store(), level="major", mutate=mutate, owner_sub=owner_sub)


# ================================================================ 이동(export·import)
@router.get("/export")
def get_export(since: int = 0, include_excluded: int = 0,
               ident: identity.Identity = Depends(identity.current)) -> StreamingResponse:
    """JSONL 내보내기(소유자 행만) — 첫 줄 헤더 `{schema_version, app_version, origin}`, 이어서 §5.2.2 A→H 표 순서로 `{table, row}`.

    반출 자격은 `risk_export_allowed_groups` 로 막고(403 `export_not_allowed`), 실린 과제의 최고 등급을
    `X-Risk-Classification-Max` 헤더로 알린다. `status='purged'`·`corpus_excluded=1` 과제는 기본 제외이고
    `?include_excluded=1` 로만 싣는다(plan §0.6 '데이터 등급·반출'·§5.2.6 (ii)).
    """
    owner_sub = _require_user(ident)
    allowed = [g for g in (config.settings.risk_export_allowed_groups or []) if g]
    if allowed and not (set(allowed) & set(_caller_groups(ident))):
        raise AppError("export_not_allowed", "이 계정 그룹은 반출 자격이 없습니다.", 403)
    with_excluded = bool(int(include_excluded or 0))
    store = get_store()
    path = export_module.write_export_file(store, owner_sub, int(since), include_excluded=with_excluded)

    def _stream():
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                yield line

    return StreamingResponse(_stream(), media_type="application/x-ndjson", headers={
        "Content-Disposition": f'attachment; filename="{path.name}"',
        # 서버 절대 경로는 흘리지 않는다 — 파일명만 남긴다.
        "X-Export-File": path.name,
        "X-Risk-Classification-Max": export_module.classification_max(store, owner_sub, with_excluded)})


@router.post("/import")
async def post_import(request: Request, ident: identity.Identity = Depends(identity.current)) -> dict:
    """JSONL 들여오기 — `{inserted, merged, skipped, conflicts[]}`. 병합 규칙은 export.py(사람 확정이 자동을 이긴다)."""
    owner_sub = _require_user(ident)
    raw = await request.body()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AppError("E100", "본문이 UTF-8 JSONL 이 아닙니다.", 422) from exc
    return export_module.import_jsonl(get_store(), owner_sub, text)


# ================================================================ P6 — 라벨·큐레이션 결정·승격 상태(plan §7.5·§7.6·§7.7)
class LabelBody(BaseModel):
    outcome: str
    evidence_ref: str
    source: str = "expert_review"
    severity_observed: str | None = None
    occurred_at: int | None = None
    evidence_note: str | None = None
    pattern_id: str | None = None


# ---------------------------------------------------------------- 사람 finding 1급 레코드(plan §4.3.1·§0.9 P3-17)
class HumanFindingBody(BaseModel):
    direction: str = "risk"
    domain: str | None = None
    mechanism: str = "unclassified"
    mechanism_detail: str | None = None
    change_kind: str | None = None
    subject_key: str | None = None
    subject_names: list[str] = Field(default_factory=list)
    severity: str | None = None
    judgement: str | None = None
    trigger_condition: str | None = None
    claim: str = Field(max_length=2000)
    warrant: str | None = None
    cites: list[dict] = Field(default_factory=list)
    requirement_ref: str | None = None


HUMAN_DIRECTIONS = ("risk", "improvement", "neutral")
HUMAN_SEVERITIES = ("경미", "중대", "치명")
HUMAN_JUDGEMENTS = ("OK", "WARNING", "FAIL", "undetermined")
_SEV3_OF = {"경미": 1, "중대": 2, "치명": 3}
# 사람 finding 의 mechanism 기본값 — 택소노미 밖이지만 받는 유일한 값이다(A18).
HUMAN_UNCLASSIFIED = "unclassified"


def human_domains() -> tuple[str, ...]:
    """사람 finding 의 domain 이 받는 값 — 택소노미 domain 축의 코드(차례 그대로)."""
    return tuple(str(item["code"]) for item in taxonomy.load_taxonomy()["axes"]["domain"])


def human_mechanism(mechanism: str, detail: str | None) -> tuple[str, str | None]:
    """사람 finding 의 (mechanism, mechanism_detail) — 택소노미 어휘와 맞추고 정본 꼴로 낸다(A18).

    mechanism 은 대분류(risk_taxonomy 의 mechanism 칸 — thermal · mechanical …) · 'unclassified' · 코드('<대분류>.<세부>' — 웹 폼이
    보내는 꼴)를 받는다. 코드는 패널 원자와 같은 꼴(대분류 + 세부)로 나눠 적는다 — 그대로 두면 같은 메커니즘이 패널 원자 · 대분류 꼴과
    다른 등록부 묶음 열쇠(cluster_key)로 갈린다. 그 밖은 422 taxonomy_invalid 와 허용값이다(오타가 묶음 열쇠를 쪼개지 않게). 세부는
    코드 꼴일 때만 그 코드의 세부와 맞는지 본다 — 대분류 꼴의 세부는 종전대로 받는다."""
    doc = taxonomy.load_taxonomy()
    majors = taxonomy.mechanism_majors(doc)
    if mechanism == HUMAN_UNCLASSIFIED or mechanism in majors:
        return mechanism, detail
    codes = {str(item["code"]): item for item in doc["axes"]["mechanism"]}
    row = codes.get(mechanism)
    if row is None:
        raise AppError("taxonomy_invalid", f"mechanism 이 택소노미 어휘가 아닙니다 — {mechanism!r}. 대분류 · 'unclassified' · 코드"
                       "('<대분류>.<세부>', risk_taxonomy 의 mechanism 행 code) 가운데 하나를 줍니다.", 422,
                       detail={"field": "mechanism", "value": mechanism, "allowed": [HUMAN_UNCLASSIFIED, *majors],
                               "codes": list(codes)})
    major, code_detail = str(row["mechanism"]), str(row["detail"])
    if detail not in (None, "", code_detail):
        raise AppError("taxonomy_invalid", f"mechanism 코드 {mechanism!r} 의 세부는 {code_detail!r} 인데 mechanism_detail 이"
                       f" {detail!r} 입니다 — 둘 중 하나만 주거나 같게 줍니다.", 422,
                       detail={"field": "mechanism_detail", "value": detail, "allowed": [code_detail]})
    return major, code_detail


def _next_human_claim_uid(store: Any, target_key: str) -> str:
    """`<target_key>#H<n>` — 그 타깃의 사람 finding 순번(plan §0.2.2)."""
    rows = store.query(
        "SELECT claim_uid FROM rr_findings WHERE target_key = ? AND origin = 'human'"
        # 카드 대조 거름 그대로(M3 S3-4) — 카드 대조 finding 이 걸릴 수 없는 자리다(사람 finding 순번·의심 문구 회수)
        " AND COALESCE(source_kind, '') <> 'card_review'", (target_key,))
    used = []
    for row in rows:
        tail = str(row["claim_uid"]).rsplit("#H", 1)
        if len(tail) == 2 and tail[1].isdigit():
            used.append(int(tail[1]))
    return f"{target_key}#H{(max(used) + 1) if used else 1}"


def _finding_writer(store: Any, finding_id: str, ident: identity.Identity) -> str:
    """finding 한 건에 쓸 owner_sub — 그 과제의 편집자 이상이면 과제 주인(`_writer`), 남 · 없는 finding 은 부른 사람(본체가 404)이다.
    카드 대조 finding 은 이 길들(사람 finding 고치기 · 지우기 · 라벨)이 쓰지 않는다 — 라벨은 그 원자를 없는 것과 같이 본다(metrics._finding_row ·
    M2 5절 #20). 여기서도 걸러 부른 사람으로 내려가 오늘과 같은 답이다."""
    row = store.query_one("SELECT owner_sub, project_id FROM rr_findings WHERE finding_id = ?"
                          " AND COALESCE(source_kind, '') <> 'card_review'", (finding_id,))
    return _writer(row["owner_sub"] if row is not None else None, row["project_id"] if row is not None else None, ident)


def _finding_via(ident: identity.Identity, row: Mapping[str, Any]) -> str | None:
    """사람 finding 고치기 · 지우기의 관리자 표시 — 문이 둘이다(그 과제의 편집자 이상 `_finding_writer` · 작성자 또는 과제 주인). 관리자가
    어느 하나라도 관리자이기 때문에 지났으면 "admin" 이다 — 편집자 구성원이어도 작성자 · 주인이 아니면 우회다(사용자 결정 11-01)."""
    if _admin_via(ident, row["project_id"]) is not None:
        return ADMIN_VIA
    return ADMIN_VIA if _is_admin(ident) and ident.email not in (row["author_sub"], row["owner_sub"]) else None


def _human_finding_row(store: Any, finding_id: str, owner_sub: str) -> dict:
    row = store.query_one(
        "SELECT finding_id, claim_uid, target_key, project_id, owner_sub, origin, author_sub, direction,"
        " cluster_key, finding_json, status FROM rr_findings WHERE finding_id = ?", (finding_id,))
    if row is None or row["owner_sub"] != owner_sub:
        raise AppError("E404", f"finding 을 찾을 수 없습니다 — {finding_id}.", 404)
    if row["origin"] != "human":
        raise AppError("llm_finding_immutable", "패널이 낸 원자는 REST 로 고치지 않습니다(재제출만).", 422)
    return dict(row)


@router.post("/targets/{target_key}/findings")
def create_human_finding(target_key: str, body: HumanFindingBody,
                         ident: identity.Identity = Depends(identity.current)) -> dict:
    """사람이 직접 제기하는 finding 1건 — 패널 산출과 같은 표에 `origin='human'` 으로 앉는다(plan §4.3.1).

    인용이 0건이면 422 다. 등급·판정은 사람이 고르고 `panel_id` 는 NULL 이며 병합에서 전문가 지지로 세지
    않는다(`human_n` 으로 따로 센다, §4.7.1).
    """
    email = _require_user(ident)
    store = get_store()
    row = store.query_one(
        "SELECT owner_sub, project_id, kind, ref_id FROM rr_targets WHERE target_key = ?", (target_key,))
    if row is None:
        raise AppError("E404", f"타깃({target_key}) 을 찾을 수 없습니다.", 404)
    _target_editor(target_key, row, ident)
    via = _admin_via(ident, row["project_id"])
    if body.direction not in HUMAN_DIRECTIONS:
        raise AppError("E100", f"direction 은 {list(HUMAN_DIRECTIONS)} 중 하나여야 합니다.", 422)
    if body.severity is not None and body.severity not in HUMAN_SEVERITIES:
        raise AppError("E100", f"severity 는 {list(HUMAN_SEVERITIES)} 중 하나여야 합니다.", 422)
    if body.judgement is not None and body.judgement not in HUMAN_JUDGEMENTS:
        raise AppError("E100", f"judgement 는 {list(HUMAN_JUDGEMENTS)} 중 하나여야 합니다.", 422)
    # 택소노미 어휘(A18) — 오타가 등록부 묶음 열쇠(cluster_key)를 쪼개지 않게 밖의 값은 허용값과 함께 422 다.
    mechanism, mechanism_detail = human_mechanism(body.mechanism, body.mechanism_detail)
    if body.domain is not None and body.domain not in human_domains():
        raise AppError("taxonomy_invalid", f"domain 이 택소노미 어휘가 아닙니다 — {body.domain!r}.", 422,
                       detail={"field": "domain", "value": body.domain, "allowed": list(human_domains())})
    cites = [c for c in body.cites if isinstance(c, dict) and str(c.get("ref") or "").strip()]
    if not cites:
        raise AppError("cites_required", "사람 finding 도 인용이 최소 1건 필요합니다(§4.3.1).", 422)
    if not (body.claim or "").strip():
        raise AppError("E100", "claim 이 비었습니다.", 422)

    now = now_epoch()
    claim_uid = _next_human_claim_uid(store, target_key)
    finding_id = claim_uid
    severity = body.severity or "경미"
    subject_key = (body.subject_key or "").strip()
    cluster_key = narrative.cluster_key_of(mechanism, mechanism_detail or "", subject_key, body.change_kind or "")
    finding_json = {
        "id": claim_uid, "origin": "human", "author_sub": email,
        "direction": body.direction, "domain": body.domain, "mechanism": mechanism,
        "mechanism_detail": mechanism_detail, "change_kind": body.change_kind,
        "subject": {"ckeys": [], "names": list(body.subject_names)},
        "subject_key": subject_key, "severity": severity, "judgement": body.judgement or "undetermined",
        "trigger_condition": body.trigger_condition, "claim": body.claim, "warrant": body.warrant or "",
        "cites": cites, "requirement_ref": body.requirement_ref, "status": "open",
    }
    with store.tx():
        store.execute(
            "INSERT INTO rr_findings(finding_id, claim_uid, origin, author_sub, target_key, panel_id,"
            " opinion_id, project_id, owner_sub, visibility, direction, domain, mechanism, mechanism_detail,"
            " change_kind, subject_key, ckeys_json, trigger_condition, severity, sev3, judgement,"
            " evidence_grade, precedent, requirement_ref, dangling, cluster_key, finding_json,"
            " recall_eligible, status, status_source, created_at, updated_at)"
            " VALUES (?,?, 'human', ?, ?, NULL, NULL, ?, ?, 'private', ?,?,?,?,?,?, '[]', ?,?,?,?, '경험칙',"
            " 'none', ?, 0, ?, ?, 1, 'open', 'code', ?, ?)",
            (finding_id, claim_uid, email, target_key, row["project_id"], row["owner_sub"],
             body.direction, body.domain, mechanism, mechanism_detail, body.change_kind,
             subject_key, body.trigger_condition, severity, _SEV3_OF.get(severity, 1),
             body.judgement or "undetermined", body.requirement_ref, cluster_key,
             canonical_json(finding_json), now, now),
        )
        for cite in cites:
            ref = str(cite.get("ref"))
            info = parse_ref(ref)
            store.execute(
                "INSERT OR REPLACE INTO rr_claim_refs(claim_uid, ref_type, ref, quote, owner_sub, target_key,"
                " dangling) VALUES (?,?,?,?,?,?,?)",
                (claim_uid, (info or {}).get("kind") or "unknown", ref, str(cite.get("quote") or ""),
                 row["owner_sub"], target_key, 0 if info else 1),
            )
        # MCP risk_add_finding 은 (mcp, 0) 이다 — 작성자는 위임 신원이지만 앱이 확인한 신원이 아니다(사용자 결정 10-31).
        channel = AUDIT_CHANNELS.get(ident.source, "rest")
        _audit(store, email, scope="finding", subject_id=finding_id, project_id=row["project_id"],
               action="finding.create", after={"origin": "human", "claim_uid": claim_uid}, channel=channel,
               actor_verified=channel != "mcp", via=via)
    registry_module.merge(get_store(), target_key)
    return {"finding_id": finding_id, "claim_uid": claim_uid, "cluster_key": cluster_key, "origin": "human"}


@router.put("/findings/{finding_id}")
def update_human_finding(finding_id: str, body: HumanFindingBody,
                         ident: identity.Identity = Depends(identity.current)) -> dict:
    """작성자 본인 또는 과제 주인만 고친다(plan §8.2.3 — MB-14) — 작성자는 지금도 그 과제의 편집자 이상이어야 한다(보기는 쓰지 않는다). 패널이
    낸 llm 행은 422 다."""
    email = _require_user(ident)
    store = get_store()
    row = _human_finding_row(store, finding_id, _finding_writer(store, finding_id, ident))
    if row["author_sub"] != email and row["owner_sub"] != email:
        if not _is_admin(ident):
            raise AppError("role_insufficient", "작성자 또는 과제 주인만 고칠 수 있습니다.", 403)
        _note_admin_write(ident, row["project_id"], "owner")    # 작성자 · 주인이 아닌 관리자 — 관리자라서 지난다
    via = _finding_via(ident, row)
    cites = [c for c in body.cites if isinstance(c, dict) and str(c.get("ref") or "").strip()]
    if not cites:
        raise AppError("cites_required", "사람 finding 도 인용이 최소 1건 필요합니다(§4.3.1).", 422)
    finding_json = _loads(row["finding_json"], {})
    finding_json.update({"claim": body.claim, "warrant": body.warrant or "", "cites": cites,
                         "severity": body.severity or finding_json.get("severity") or "경미",
                         "judgement": body.judgement or finding_json.get("judgement") or "undetermined"})
    now = now_epoch()
    with store.tx():
        store.execute(
            "UPDATE rr_findings SET severity = ?, sev3 = ?, judgement = ?, finding_json = ?, updated_at = ?"
            " WHERE finding_id = ?",
            (finding_json["severity"], _SEV3_OF.get(finding_json["severity"], 1), finding_json["judgement"],
             canonical_json(finding_json), now, finding_id))
        _audit(store, email, scope="finding", subject_id=finding_id, project_id=row["project_id"],
               action="finding.update", before={"claim": _loads(row["finding_json"], {}).get("claim")},
               after={"claim": body.claim}, via=via)
    registry_module.merge(store, row["target_key"])
    return {"finding_id": finding_id, "updated": True}


@router.delete("/findings/{finding_id}")
def delete_human_finding(finding_id: str, ident: identity.Identity = Depends(identity.current)) -> dict:
    """작성자 본인 또는 과제 주인의 삭제(plan §8.2.3 — MB-14) — 인용 역색인도 함께 지운다. 패널이 낸 행은 422 다."""
    email = _require_user(ident)
    store = get_store()
    row = _human_finding_row(store, finding_id, _finding_writer(store, finding_id, ident))
    if row["author_sub"] != email and row["owner_sub"] != email:
        if not _is_admin(ident):
            raise AppError("role_insufficient", "작성자 또는 과제 주인만 지울 수 있습니다.", 403)
        _note_admin_write(ident, row["project_id"], "owner")    # 작성자 · 주인이 아닌 관리자 — 관리자라서 지난다
    via = _finding_via(ident, row)
    with store.tx():
        store.execute("DELETE FROM rr_claim_refs WHERE claim_uid = ?", (row["claim_uid"],))
        store.execute("DELETE FROM rr_findings WHERE finding_id = ?", (finding_id,))
        _audit(store, email, scope="finding", subject_id=finding_id, project_id=row["project_id"],
               action="finding.delete", before={"claim_uid": row["claim_uid"]}, via=via)
    registry_module.merge(store, row["target_key"])
    return {"finding_id": finding_id, "deleted": True}


@router.post("/findings/{finding_id}/labels")
def post_finding_label(finding_id: str, body: LabelBody,
                       ident: identity.Identity = Depends(identity.current)) -> dict:
    """§7.6 라벨 경로 5(사람) — finding·등록부 화면이 직접 붙이는 `confirmed|refuted|inconclusive`.

    자동 4경로(incident·test_run·sim·voc)는 야간 잡의 입구라 REST 로는 받지 않는다 — 사람 손으로
    `matched_by='auto'` 라벨을 세우면 3항 매칭 없이 자동 확정 통계가 부풀기 때문이다.
    어휘 422·남의 finding 404 와 훅(상태 전이·선례·패턴 카운트)은 `metrics.record_label` 이 낸다. 그 과제의 편집자 이상이 붙인다(등록부
    status 와 같은 문 — MB-14) — 라벨은 finding 주인의 원장에 서고 붙인 사람은 labeled_by 다.
    """
    actor = _require_user(ident)
    if body.source not in metrics.MANUAL_SOURCES:
        raise AppError("E100", f"사람 라벨의 source 는 {sorted(metrics.MANUAL_SOURCES)} 뿐입니다 — {body.source!r}.", 422)
    store = get_store()
    return metrics.record_label(
        store, finding_id=finding_id, source=body.source, outcome=body.outcome,
        evidence_ref=body.evidence_ref, owner_sub=_finding_writer(store, finding_id, ident),
        severity_observed=body.severity_observed, occurred_at=body.occurred_at, evidence_note=body.evidence_note,
        labeled_by=actor, pattern_id=body.pattern_id)


# 큐 kind 별 결정 어휘(§7.7 표). 여기 없는 kind 는 적용 함수가 아직 없어 501 이다(라우트가 로직을 지어내지 않는다).
CURATION_DECISIONS: dict[str, tuple[str, ...]] = {
    "label_match": ("confirmed", "refuted", "inconclusive", "reject"),
    "pattern_candidate": ("known", "rule", "predictor", "suspended", "deprecated", "reject"),
    # 의심 문구는 사람이 원문을 보고 승인(원문 복원 + 회수 복귀)하거나 회수만 되돌리거나(approve_recall) 기각(격리 유지)한다(§3.4.1).
    # MCP 길(미검증 actor) 패널의 격리 항목(payload.reason='actor_unverified', B28)은 되살릴 원문이 없어 approve_recall · reject 뿐이다.
    "suspect_text": ("approve", "approve_recall", "reject"),
    # 근접 중복 클러스터 — merge 는 별칭 1행 + 재병합, reject 는 그대로 두 행이다
    # (payload {"suppress": true} 로 기각하면 다음 스캔이 그 쌍을 다시 올리지 않는다, §7.7 표).
    "cluster_merge": ("merge", "reject"),
    # 미분류 코드 — map 은 기존 detail 로, new 는 사람이 준 새 detail 로 옮긴다(둘 다 별칭 경로).
    "unclassified_code": ("map", "new", "reject"),
    # 자유 태그 승격 — promote 는 payload.axis 로 `char:<axis>:<value>` 를 만들고, reject 는 그 태그를 다시 올리지 않는다.
    "x_tag_promote": ("promote", "reject"),
}
# 미검증 신원 격리 항목(payload.reason='actor_unverified', B28)이 받는 결정 — suspect_text 어휘의 부분집합이다(되살릴 원문이 없다).
ACTOR_RECALL_DECISIONS: tuple[str, ...] = ("approve_recall", "reject")
# 감사 로그의 scope 는 rr_audit CHECK 어휘 안에서 고른다(§5.2.2 — 'curation' 은 그 어휘에 없다).
CURATION_AUDIT_SCOPE: dict[str, str] = {"label_match": "finding", "pattern_candidate": "registry",
                                        "suspect_text": "finding", "cluster_merge": "registry",
                                        "unclassified_code": "finding",
                                        # 승격은 한 과제가 아니라 소유자 코퍼스의 진술을 건드린다 — 가장 가까운 어휘가 'project' 다.
                                        "x_tag_promote": "project"}
CURATION_LIMIT_MAX = 200


# recall_eligible 한 칸에 격리의 까닭이 둘이다 — 의심 문구(plan §3.4.1, claim 마다 항목)와 미검증 신원(B28, 패널마다 항목). 한 항목의 승인은
# 제 격리만 풀고, 다른 격리가 남은 finding 은 되돌리지 않는다(BL-9). 아래 둘은 그 격리가 아직 걸려 있는지를 큐에서 다시 읽는다 — `settled`
# 는 지금 승인하는 항목의 id 라 승인된 것으로 본다. 항목마다 가장 최근 것이 그 자리의 결정이다(기각 뒤 재제출로 다시 선 항목이 이긴다).
def _actor_hold(store: Any, panel_id: str | None, owner_sub: str, settled: str) -> bool:
    """그 패널의 원자에 미검증 신원 격리가 남아 있나 — 그 패널의 가장 최근 미검증 신원 항목이 열려 있거나 기각(격리 유지)됐으면 남아
    있다. 항목이 없는 패널(웹 길 · 격리를 끈 박스)은 걸려 있지 않다."""
    if not panel_id:
        return False
    row = store.query_one(
        "SELECT id, status FROM rr_curation_queue WHERE kind = 'suspect_text' AND owner_sub = ?"
        " AND json_extract(payload_json, '$.reason') = ? AND json_extract(payload_json, '$.panel_id') = ?"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1", (owner_sub, ACTOR_UNVERIFIED, panel_id))
    return row is not None and row["id"] != settled and row["status"] != "done"


def _suspect_hold(store: Any, finding: Mapping[str, Any], owner_sub: str, settled: str) -> bool:
    """그 finding 에 의심 문구 격리가 남아 있나 — 지금 본문의 글을 가리키는 그 claim 의 가장 최근 의심 문구 항목이 열려 있거나 기각됐으면,
    또는 본문이 지금 인젝션 어휘에 걸리는데 그 글(sha1)을 승인한 항목이 없으면 남아 있다. 같은 sha1 의 항목이 이미 열려 있어 제 항목이
    서지 않은 원자도 그래서 격리로 남는다(승인할 항목이 없다 — 미검증 신원 승인이 인젝션 글을 회수로 되돌리지 않게)."""
    atom = _loads(finding["finding_json"], {}) or {}
    current = narrative.suspect_field_shas(atom)
    items = [("done" if row["id"] == settled else str(row["status"]), str(_loads(row["payload_json"], {}).get("sha1") or ""))
             for row in store.query(
                 "SELECT id, status, payload_json FROM rr_curation_queue WHERE kind = 'suspect_text' AND owner_sub = ?"
                 " AND json_extract(payload_json, '$.claim_uid') = ? ORDER BY created_at DESC, rowid DESC",
                 (owner_sub, finding["claim_uid"]))]
    items = [(status, sha1) for status, sha1 in items if sha1 in current]          # 재제출로 바뀐 옛 글의 항목은 뺀다
    if items and items[0][0] != "done":
        return True
    hit = narrative.suspect_hit(atom)
    return hit is not None and (("done", hit["sha1"]) not in items)


def _bump_minor(version: str) -> str:
    """`1.0` → `1.1` — 택소노미 마이너 승급(이전 값은 결정 기록에 남는다, plan §7.7)."""
    try:
        major, minor = (int(x) for x in str(version or "1.0").split(".", 1))
    except ValueError:
        return "1.1"
    return f"{major}.{minor + 1}"


class CurationDecisionBody(BaseModel):
    decision: str
    reason: str | None = None
    payload: dict | None = None


@router.get("/curation")
def get_curation(kind: str | None = None, status: str | None = "open", limit: int = 200,
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """큐레이션 큐 조회(내 소유 행만) — `?kind=&status=open&limit≤200`."""
    owner_sub = _require_user(ident)
    sql = ("SELECT id, kind, payload_json, status, decision_json, decided_by, decided_at, created_at"
           " FROM rr_curation_queue WHERE owner_sub = ?")
    params: list[Any] = [owner_sub]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    if status:
        sql += " AND status = ?"
        params.append(status)
    params.append(max(1, min(int(limit), CURATION_LIMIT_MAX)))
    rows = []
    for row in get_store().query(sql + " ORDER BY created_at, id LIMIT ?", params):
        item = dict(row)
        item["payload"] = _loads(item.pop("payload_json"), {})
        item["decision"] = _loads(item.pop("decision_json"), {})
        rows.append(item)
    return {"rows": rows}


@router.put("/curation/{queue_id}")
def put_curation(queue_id: str, body: CurationDecisionBody,
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """큐레이션 결정(§8.2.3) — `{status, decision_json, applied}` + `rr_audit(action='curation.decide')`.

    `pattern_candidate` 승인은 `learning.promote` 가 게이트를 다시 보고 미달이면 422 를 낸다 —
    같은 트랜잭션이라 그때 큐 상태도 열린 채로 남는다(승인 기록만 남고 승격이 없는 상태를 만들지 않는다).
    `label_match` 는 적용 함수가 따로 없다 — `metrics.is_counted_label` 이 이 큐의 status 로 계수 여부를
    정하므로 결정 자체가 적용이다(`done` 이면 그 라벨이 precision·선례 분모에 든다).
    """
    owner_sub = _require_user(ident)
    store = get_store()
    row = _owned_row("SELECT id, owner_sub, kind, payload_json, status FROM rr_curation_queue WHERE id = ?",
                     (queue_id,), owner_sub, "큐레이션 항목")
    kind = str(row["kind"])
    allowed = CURATION_DECISIONS.get(kind)
    if allowed is None:
        raise _not_implemented(f"큐레이션 kind '{kind}' 의 결정",
                               "적용 함수가 아직 없습니다(unclassified_code·x_tag_promote·suspect_text·cluster_merge 는 P1·P5 몫).")
    if body.decision not in allowed:
        raise AppError("decision_not_allowed_for_kind",
                       f"'{kind}' 큐의 결정 어휘가 아닙니다 — {body.decision!r}. 허용 {list(allowed)}.", 422)
    if row["status"] != "open":
        raise AppError("E409", f"이미 결정된 항목입니다 — status={row['status']}.", 409)

    payload = _loads(row["payload_json"], {})
    actor_item = kind == "suspect_text" and payload.get("reason") == ACTOR_UNVERIFIED
    if actor_item and body.decision not in ACTOR_RECALL_DECISIONS:
        raise AppError("decision_not_allowed_for_kind",
                       f"미검증 신원(MCP 길) 격리 항목에는 되살릴 원문이 없습니다 — 결정은 {list(ACTOR_RECALL_DECISIONS)} 입니다.", 422)
    decision_json = {"decision": body.decision, "reason": body.reason, "payload": body.payload or {}}
    status = "rejected" if body.decision == "reject" else "done"
    applied: dict = {}
    with store.tx():
        if kind == "suspect_text" and body.decision in ("approve", "approve_recall"):
            # approve 는 원문 복원 + 회수 복귀, approve_recall 은 회수 복귀만이다(plan §3.4.1). 의심 문구 항목은 그 claim 의 finding 을,
            # 미검증 신원 항목(B28)은 그 패널의 원자(finding · 성격 진술)를 되돌린다. 카드 대조 finding 은 회수 자격을 올리지 않는다
            # (M2.md 5절 #9 — 형식 승인 전 산출이 다른 과제의 선례·통계로 새지 않게, R3B-8). 그것을 여는 일은 M3 의 형식 승인 뒤 일괄 절차다.
            # 이 항목이 푸는 격리 말고 다른 격리(의심 문구 · 미검증 신원)가 남은 finding 은 되돌리지 않고 applied.held 에 까닭과 함께 싣는다
            # (BL-9) — 그 격리의 항목을 승인할 때 돌아간다. 성격 진술에는 의심 문구 격리가 없다.
            panel_key = str(payload.get("panel_id") or "") if actor_item else ""
            column, key = ("panel_id", panel_key) if actor_item else ("claim_uid", str(payload.get("claim_uid") or ""))
            found = store.query(
                f"SELECT finding_id, claim_uid, panel_id, finding_json FROM rr_findings WHERE {column} = ? AND owner_sub = ?"
                # 카드 대조 거름 그대로(M3 S3-4) — 카드 대조 finding 이 걸릴 수 없는 자리다(사람 finding 순번·의심 문구 회수)
                " AND COALESCE(source_kind, '') <> 'card_review' ORDER BY finding_id", (key, owner_sub)) if key else []
            restored, held = 0, []
            for finding in found:
                hold = ("suspect_text" if _suspect_hold(store, finding, owner_sub, queue_id)
                        else ACTOR_UNVERIFIED if _actor_hold(store, finding["panel_id"], owner_sub, queue_id) else None)
                if hold is not None:
                    held.append({"claim_uid": finding["claim_uid"], "reason": hold})
                    continue
                restored += int(store.execute("UPDATE rr_findings SET recall_eligible = 1, updated_at = ? WHERE finding_id = ?",
                                              (now_epoch(), finding["finding_id"])) or 0)
            applied = {"findings_recalled": restored}
            if actor_item:
                applied["characters_recalled"] = int(store.execute(
                    "UPDATE rr_character SET recall_eligible = 1, updated_at = ? WHERE id LIKE ? AND owner_sub = ?",
                    (now_epoch(), f"{panel_key}#%", owner_sub)) or 0) if panel_key else 0
            if held:
                applied["held"] = held
            if body.decision == "approve":
                applied = {"restored_text": payload.get("raw"), "sha1": payload.get("sha1"), **applied}
        if kind == "unclassified_code" and body.decision in ("map", "new"):
            # 미분류 코드를 택소노미 값으로 옮긴다 — finding 의 cluster_key 는 불변이고 별칭만 더한다(§4.3.2).
            detail = str((body.payload or {}).get("mechanism_detail") or "").strip()
            if not detail:
                raise AppError("E100", "payload.mechanism_detail 이 필요합니다.", 422)
            finding_id = str(payload.get("finding_id") or "")
            row = store.query_one(
                "SELECT mechanism, mechanism_detail FROM rr_findings WHERE finding_id = ? AND owner_sub = ?",
                (finding_id, owner_sub))
            if row is None:
                raise AppError("E404", f"finding 을 찾을 수 없습니다 — {finding_id}.", 404)
            before_version = taxonomy.version_of(taxonomy.load_json("taxonomy")) or "1.0"
            plan = learning.plan_remap(store, mechanism=str(row["mechanism"] or ""),
                                       from_detail=str(row["mechanism_detail"] or ""),
                                       to_detail=detail)
            out_remap = learning.apply_remap(store, plan, owner_sub=owner_sub)
            applied = {"mechanism_detail": detail, "decision": body.decision,
                       "taxonomy_version_before": before_version,
                       # 자산 파일은 앱이 고치지 않는다 — 승급 값은 결정 기록에 남고 자산 갱신은 사람 몫이다.
                       "taxonomy_version_after": _bump_minor(before_version), **out_remap}
        if kind == "cluster_merge" and body.decision == "merge":
            # 두 클러스터를 한 행으로 접는다 — family_key 가 다르면 422 이고 support 는 distinct 패널 수로 다시 센다.
            key_a, key_b = str(payload.get("a") or ""), str(payload.get("b") or "")
            rows = {key: store.query_one(
                "SELECT target_key, family_key FROM rr_registry WHERE cluster_key = ? AND owner_sub = ? LIMIT 1",
                (key, owner_sub)) for key in (key_a, key_b)}
            if not all(rows.values()):
                raise AppError("E404", "두 등록부 클러스터가 모두 있어야 합니다.", 404)
            if rows[key_a]["family_key"] and rows[key_b]["family_key"] \
                    and rows[key_a]["family_key"] != rows[key_b]["family_key"]:
                raise AppError("family_key_differs", "family_key 가 다른 클러스터는 병합할 수 없습니다.", 422)
            alias = registry_module.add_cluster_alias(store, key_a, key_b, owner_sub=owner_sub,
                                                      reason="cluster_merge",
                                                      evidence={"from": key_a, "to": key_b,
                                                                "score": payload.get("score")})
            merged = registry_module.merge(store, rows[key_a]["target_key"], owner_sub=owner_sub)
            applied = {"alias": alias, "clusters": merged["clusters"]}
        if kind == "x_tag_promote" and body.decision == "promote":
            # 어휘를 넓히는 결정이다 — 어느 축으로 올릴지는 코드가 고를 수 없어 사람이 payload.axis 로 준다.
            axis = str((body.payload or {}).get("axis") or "").strip()
            if not axis:
                raise AppError("E100", "payload.axis 가 필요합니다(예: 'char:structure').", 422)
            applied = character.promote_x_tag(store, tag=str(payload.get("tag") or ""),
                                              axis=axis, owner_sub=owner_sub)
        if kind == "pattern_candidate" and body.decision != "reject":
            pattern_id = str(payload.get("pattern_id") or "")
            if not pattern_id:
                raise AppError("E100", "pattern_candidate payload 에 pattern_id 가 없습니다.", 422)
            extra = body.payload or {}
            applied = learning.promote(store, pattern_id, to_status=body.decision, decided_by=owner_sub,
                                       reason=body.reason, rule=extra.get("rule"), cv=extra.get("cv"))
        store.execute(
            "UPDATE rr_curation_queue SET status = ?, decision_json = ?, decided_by = ?, decided_at = ?"
            " WHERE id = ?", (status, canonical_json(decision_json), owner_sub, now_epoch(), queue_id))
        # 회수 복귀는 recall.approve 한 행이다(plan §6.11 · P3 (21)) — 그 밖의 결정은 curation.decide. 미검증 신원 항목의 자리는 그 패널이다.
        _audit(store, owner_sub, scope="panel" if actor_item else CURATION_AUDIT_SCOPE[kind],
               subject_id=str(payload.get("panel_id") if actor_item else (
                   payload.get("finding_id") or payload.get("cluster_key_norm") or payload.get("a") or payload.get("tag")
                   or queue_id)),
               action="recall.approve" if body.decision == "approve_recall" else "curation.decide",
               before={"kind": kind, "status": "open"}, after={"status": status, "decision": body.decision},
               reason=body.reason)
    return {"status": status, "decision_json": decision_json, "applied": applied}


# 'select *' 금지 — rr_patterns 에서 화면이 쓰는 열만 적는다(feature_ranges_json 은 상세 조회의 몫).
PATTERN_COLUMNS = (
    "id, owner_sub, visibility, cluster_key_norm, mechanism, mechanism_detail, change_kind, subject_class, "
    "status, n_findings, n_targets, n_projects, n_experts, n_confirmed, n_refuted, precision, merged_into, "
    "card_record_id, design_trait_tag, curated_by, promoted_at, suspended_reason, created_at, updated_at"
)


@router.get("/patterns")
def get_patterns(status: str | None = None,
                 ident: identity.Identity = Depends(identity.current)) -> dict:
    """§7.5 승격 상태 조회 — 내 패턴 + org 공개 패턴과, 그중 지금 도는 규칙(`active_pattern_rules`)."""
    owner_sub = _require_user(ident)
    store = get_store()
    sql = f"SELECT {PATTERN_COLUMNS} FROM rr_patterns WHERE (owner_sub = ? OR visibility = 'org')"
    params: list[Any] = [owner_sub]
    if status:
        sql += " AND status = ?"
        params.append(status)
    patterns = [dict(r) for r in store.query(sql + " ORDER BY id", params)]
    ids = {p["id"] for p in patterns}
    rules = [r for r in learning.active_pattern_rules(store) if r.get("pattern_id") in ids]
    return {"patterns": patterns, "rules": rules}
