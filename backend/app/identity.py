# 인바운드 신원 해석 — 게이트웨이 SSO 단언 헤더(우선)·Authorization Bearer 또는 쿠키 heax_access_token 을 heax GET /api/v1/auth/me 로 되묻고 sha256(token) TTL 60 s 캐시(plan §8.2.8) + 게이트웨이 SSO 단언(rrsso_) HMAC 검증 + 사용자 포털 PAT 자격 Fernet 암복호(plan §8.2.7)
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Request

from app import config
from app.common import http_client
from app.errors import AppError

log = logging.getLogger("hwax_risk.identity")

COOKIE_NAME = "heax_access_token"
# 게이트웨이가 사용자 자격을 싣는 헤더와 그 자격의 접두사(아래 '게이트웨이 SSO 신원 단언' 절).
SSO_HEADER = "x-heax-sso-assertion"
SSO_PREFIX = "rrsso_"
CACHE_TTL_S = 60.0
HEAX_TIMEOUT_S = 2.0

# X-Heax-User-* 헤더는 어느 경로에서도 읽지 않는다 — service 모드 Caddy 라우트는 copy_identity 가 없어 운영에서 도착하지 않고,
# 클라이언트가 위조해 보낸 동명 헤더는 그대로 통과한다(plan §8.2.8). 정본은 heax /auth/me 되묻기뿐이다.


@dataclass(frozen=True)
class Identity:
    """호출자 신원. source 는 토큰 출처(bearer | cookie | sso | none), anonymous 는 토큰이 없거나 heax 가 거부한 경우."""

    email: str | None
    display_name: str | None
    role: str | None
    organization: str | None
    anonymous: bool
    source: str
    # 호출자가 가져온 heax 토큰 원문. 사용자가 시작한 캡처에서 소스 앱(StepForge) REST 를 **그 사람 자격으로**
    # 읽는 데만 쓴다 — 별도 서비스 PAT 없이도 REST 채널이 살아난다(plan §2.13.2 의 대안 경로).
    # to_dict 에서 빼서 응답·로그로 새지 않게 한다. 무인 배치(러너)는 이 값이 없어 서비스 PAT 를 쓴다.
    token: str | None = None
    # 게이트웨이 위임으로 확인된 사람인가 — 단언이 X-Hwax-Delegate-Email 로 발급됐을 때만 참이다(서명 안의 클레임 `d`).
    # 종전 헤더(X-Heax-User-Email)로 발급된 단언은 HEAXHub Caddy 가 그 이메일을 게이트웨이 서비스 토큰의 주인으로 덮은
    # 것일 수 있어 누가 부르는지 가르지 못한다 — MCP 쓰기 도구는 이 값이 참일 때만 쓴다(entry.require_delegate).
    delegated: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d.pop("token", None)      # 신원 응답에 토큰을 절대 싣지 않는다.
        d.pop("delegated", None)  # MCP 쓰기 문(entry.require_delegate)의 표지일 뿐이다 — 웹 신원 응답(GET /me)의 계약은 그대로다.
        return d


ANONYMOUS = Identity(email=None, display_name=None, role=None, organization=None, anonymous=True, source="none",
                     token=None)

# sha256(token) → (만료 monotonic 시각, heax 사용자 dict 또는 None(401)). 연결 실패는 캐시하지 않는다.
_cache: dict[str, tuple[float, dict | None]] = {}
_cache_lock = threading.Lock()
# 테스트가 httpx.MockTransport 를 꽂는 자리. None 이면 실제 네트워크.
_transport: httpx.BaseTransport | None = None


def reset_cache() -> None:
    """캐시 비우기 — main.py lifespan ⑤ 가 기동 시 부른다."""
    with _cache_lock:
        _cache.clear()


def _token_from(request: Request) -> tuple[str | None, str]:
    # 게이트웨이가 실어 보내는 서명 단언이 먼저다. Caddy forward_auth 뒤에 있는 이 앱은
    # Authorization 을 heax 가 아는 서비스 토큰으로 지켜야 문을 통과하므로, 사용자 자격은
    # 이 헤더로 온다. 위치가 아니라 서명을 믿기 때문에 위조 헤더는 아래 검증에서 떨어진다.
    sso = (request.headers.get(SSO_HEADER) or "").strip()
    if sso:
        return sso, "sso"
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer " and auth[7:].strip():
        return auth[7:].strip(), "bearer"
    cookie = (request.cookies.get(COOKIE_NAME) or "").strip()
    if cookie:
        return cookie, "cookie"
    return None, "none"


def _fetch_me(token: str) -> dict | None:
    """heax /api/v1/auth/me — 200 이면 사용자 dict, 401/403 이면 None, 그 밖(5xx·불통)은 예외."""
    url = f"{config.settings.heax_api.rstrip('/')}/api/v1/auth/me"
    with http_client(transport=_transport, timeout=HEAX_TIMEOUT_S) as client:
        r = client.get(url, headers={"Authorization": f"Bearer {token}"})
    if r.status_code in (401, 403):
        return None
    r.raise_for_status()
    body = r.json()
    return body if isinstance(body, dict) else None


def _lookup(token: str) -> dict | None:
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
    try:
        user = _fetch_me(token)
    except (httpx.HTTPError, ValueError) as exc:
        # 값(토큰)은 로그하지 않는다. 불통은 캐시하지 않고 이번 요청만 익명으로 본다.
        log.warning("heax /auth/me 되묻기 실패(%s): %s", type(exc).__name__, exc)
        return None
    with _cache_lock:
        _evict_locked()
        _cache[key] = (time.monotonic() + CACHE_TTL_S, user)
    return user


# 401 도 캐시하므로(user=None) 서로 다른 무효 Bearer 를 계속 보내면 항목이 무한히 쌓인다 — 상한을 둔다.
CACHE_MAX = 5000


def _evict_locked() -> None:
    """만료 항목을 걷어내고, 그래도 상한을 넘으면 가장 이른 만료부터 버린다(락은 호출자가 잡는다)."""
    if len(_cache) < CACHE_MAX:
        return
    now = time.monotonic()
    for key in [k for k, hit in _cache.items() if hit[0] <= now]:
        _cache.pop(key, None)
    if len(_cache) < CACHE_MAX:
        return
    for key, _hit in sorted(_cache.items(), key=lambda kv: kv[1][0])[:len(_cache) - CACHE_MAX + 1]:
        _cache.pop(key, None)


# ---------------------------------------------------------------- 게이트웨이 SSO 신원 단언(rrsso_)
# MCP 게이트웨이는 호출자의 heax 토큰을 갖고 있지 않다 — 서비스 계정 하나로 붙기 때문에 위임이 없으면
# 이 앱 눈에는 모든 MCP 호출이 '게이트웨이'고, 사용자 소유 과제가 0건으로 보인다(2026-09-07 실측).
# 그래서 POST /api/auth/sso 가 공유 시크릿을 받고 **무상태 HMAC 단언**을 내준다. 저장소를 새로 만들지
# 않고, 신뢰의 근거는 헤더 위치가 아니라 서명이다 — 위 §의 'X-Heax-User-* 를 안 읽는다' 원칙과 어긋나지 않는다.
_SSO_MAX_TTL_S = 3600


def sso_ttl(ttl_s: int) -> int:
    """단언의 실제 수명(초) — 설정값을 [60, 3600] 으로 묶는다. 발급(`mint_sso_assertion`)과 답의 `expires_in` 이 같은 값을 쓴다
    (설정이 3600 을 넘으면 예전에는 단언은 3600 인데 expires_in 은 설정값이라 게이트웨이가 만료를 늦게 보았다)."""
    return max(60, min(int(ttl_s), _SSO_MAX_TTL_S))


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64u(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def mint_sso_assertion(email: str, *, ttl_s: int, secret: str, now: float | None = None,
                       delegated: bool = False) -> str:
    """`rrsso_<payload>.<서명>` — 이메일과 만료(그리고 위임 확인 표지 `d`)를 담아 HMAC-SHA256 으로 봉인한다(저장하지 않는다).

    `delegated` 는 게이트웨이가 진짜 호출자를 X-Hwax-Delegate-Email 로 실어 보냈을 때만 참이다(`routes.post_auth_sso`).
    """
    ttl = sso_ttl(ttl_s)
    exp = int((time.time() if now is None else now) + ttl)
    claims: dict[str, Any] = {"e": email, "x": exp}
    if delegated:
        claims["d"] = 1
    body = _b64u(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{SSO_PREFIX}{body}.{_b64u(sig)}"


def _verify_sso_assertion(token: str) -> tuple[str, bool] | None:
    """단언이 이 앱의 시크릿으로 서명됐고 아직 안 만료됐으면 (이메일, 위임 확인 여부), 아니면 None(사유는 남기지 않는다)."""
    secret = config.heax_gateway_secret()
    if not secret or not token.startswith(SSO_PREFIX):
        return None
    body, _, sig_b64 = token[len(SSO_PREFIX):].partition(".")
    if not body or not sig_b64:
        return None
    want = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    try:
        got = _unb64u(sig_b64)
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(want, got):
        return None
    try:
        claims = json.loads(_unb64u(body))
    except (ValueError, TypeError):
        return None
    email = str(claims.get("e") or "").strip().lower()
    if not isinstance(claims.get("x"), int) or claims["x"] <= time.time() or "@" not in email:
        return None
    return email, claims.get("d") == 1


def current(request: Request) -> Identity:
    """FastAPI Depends 용 — SSO 단언 > Bearer > 쿠키 순. 단언은 서명만 보고, 나머지는 heax 에 되묻는다.

    토큰 없음·서명 불일치·401·불통은 전부 anonymous 다.
    """
    token, source = _token_from(request)
    if token is None:
        return ANONYMOUS
    if source == "sso" or token.startswith(SSO_PREFIX):
        verified = _verify_sso_assertion(token)
        if not verified:
            return ANONYMOUS
        email, delegated = verified
        # 역할·부서는 단언에 없다 — 관리자 권한이 필요한 경로는 SSO 호출자에게 닫힌다(의도).
        # token 도 싣지 않는다. 소스 앱(StepForge 등) REST 는 heax 토큰을 원하므로 이 값은 거기서 쓸모가 없다.
        return Identity(email=email, display_name=None, role=None, organization=None,
                        anonymous=False, source="sso", token=None, delegated=delegated)
    user = _lookup(token)
    if not user or not user.get("email"):
        return ANONYMOUS
    return Identity(
        email=str(user["email"]).strip().lower(),
        display_name=user.get("display_name"),
        role=user.get("role"),
        organization=user.get("organization"),
        anonymous=False,
        source=source,
        token=token,
    )


# ---------------------------------------------------------------- 사용자 포털 PAT 자격 암호화(plan §8.2.7)
# _user_credentials.portal_pat_enc 는 Fernet(AES128-CBC+HMAC) 암호문이고 키는 $DATA_DIR/cred.key 뿐이다.
# 원문은 호출 직전 메모리에서만 복호하며 로그·응답·GET /me 어디에도 싣지 않는다(plan §5.1 원칙 10).
READ_ONLY_SCOPES = ["read"]


def _key_tag(key: bytes) -> str:
    """경고를 가르는 꼬리표 — 키 출처(config.cred_key_source)와 지문(키 바이트 sha256 의 앞 8자). 키 값은 싣지 않는다.

    경고는 꼬리표마다 한 번이다(config.warn_once) — 돌던 박스에서 키를 갈아 새로 깨지면 다시 WARNING 으로 남는다. 종전 열쇠는 까닭
    이름뿐이라 프로세스에 한 번이었고, 키를 바꾼 뒤의 새 고장은 DEBUG 로만 남았다(R2-5). 실패 갈래에서만 부른다(출처 판정이 파일을
    읽는다)."""
    return f"출처 {config.cred_key_source()}, 지문 {hashlib.sha256(key).hexdigest()[:8]}"


def _cipher(*, create: bool) -> tuple[Fernet | None, bytes | None]:
    """cred.key 로 만든 (Fernet, 그 키). 키가 없으면 (None, None), 형식이 깨졌으면 (None, 키)다(키 값은 로그하지 않는다)."""
    key = config.load_cred_key(create=create)
    if not key:
        return None, None
    try:
        return Fernet(key), key
    except (ValueError, TypeError):
        tag = _key_tag(key)
        config.warn_once(log, f"cred-key-format:{tag}", "자격 암호화 키가 Fernet 키 형식이 아닙니다(%s) — GET /api/me 의"
                         " box.reasons cred_key_invalid 를 본다", tag)
        return None, key


def encrypt_pat(pat: str) -> bytes:
    """PAT 원문 → portal_pat_enc BLOB. 키를 읽지도 만들지도 못하면 422 `cred_key_absent`(평문 폴백 없음)."""
    cipher, _ = _cipher(create=True)
    if cipher is None:
        raise AppError("cred_key_absent", "자격 암호화 키(cred.key)가 없어 PAT 를 저장할 수 없습니다.", 422)
    return cipher.encrypt(pat.encode("utf-8"))


def decrypt_pat(blob: bytes | str | None) -> str | None:
    """portal_pat_enc → PAT 원문. 키 없음·키 교체·손상은 None 이고 호출자는 자격 (a) 로 강등한다(plan §8.2.7)."""
    if not blob:
        return None
    cipher, key = _cipher(create=False)
    if cipher is None or key is None:
        return None
    raw = blob.encode("utf-8") if isinstance(blob, str) else bytes(blob)
    try:
        return cipher.decrypt(raw).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError):
        tag = _key_tag(key)
        config.warn_once(log, f"pat-undecryptable:{tag}", "저장된 PAT 를 지금 키(%s)로 복호할 수 없습니다(키 교체 또는 손상).", tag)
        return None


def unverified_claims(pat: str | None) -> dict:
    """PAT(JWT) 의 payload — 서명은 보지 않는다(등록 때 포털이 확인했고 쓰는 쪽이 다시 확인한다). 읽지 못하면 빈 dict.

    게이트웨이 REST 다리를 열 수 있는 PAT 인지(aud 에 사이트가 있는지) 보는 데만 쓴다. 값은 로그하지 않는다.
    """
    parts = str(pat or "").split(".")
    if len(parts) != 3:
        return {}
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def pat_scopes(claims: Mapping[str, Any]) -> list[str]:
    """PAT 클레임의 scopes 를 정규화한다. `risk_pat_require_read_only` 면 `['read']` 만 통과(422 `pat_scope_too_broad`).

    런타임 강제는 게이트웨이가 한다(HWAXMcpGateway `ffb5292`, HWAXPortal docs/followups-1017 결정 5 — 10-18). `scopes:['read']` PAT 는
    게이트웨이에서 허용 목록(`read_tools.json` — 이 앱이 부르는 조회 26종) · 앱이 단 `readOnlyHint` · 게이트웨이 자체 조회만 부르고,
    `rest_call` · REST 다리(`/api/<site>/`)는 GET · HEAD 만이다. 새 조회 도구를 부르게 되면 그 목록에 `백엔드키:원래 이름` 을 더한다.
    판정 밖 — 읽기 PAT 로 포털 `/agent/chat` · 카드 대조를 부르면 포털이 챗 PAT 를 새로 찍어 심의(RA 초안 저장)가 돈다(패널의 길,
    사용자 결정으로 그대로 둔다 — 같은 결정 FU-D17).
    """
    raw = claims.get("scopes")
    scopes = [str(s).strip().lower() for s in raw if str(s).strip()] if isinstance(raw, list) else []
    if config.settings.risk_pat_require_read_only and scopes != READ_ONLY_SCOPES:
        raise AppError(
            "pat_scope_too_broad",
            "이 앱에는 scopes 가 ['read'] 인 PAT 만 등록할 수 있습니다(현재 %s)." % (scopes or "없음"),
            422,
        )
    return scopes


def credential_record(claims: Mapping[str, Any], pat: str) -> dict:
    """PUT /me/portal-pat 가 `_user_credentials` 에 넣을 값을 만든다 — scopes 검사 → jti 추출 → Fernet 암호화 순.

    반환 `{portal_pat_enc: bytes, pat_scopes_json: str, pat_jti: str, scopes: list[str]}` —
    `scopes`·`pat_jti` 는 응답에 실어도 되지만 PAT 원문은 어디에도 싣지 않는다.
    422 `pat_scope_too_broad` · 422 `pat_invalid`(jti 없음 — 폐기 대조 불가) · 422 `cred_key_absent`.
    """
    scopes = pat_scopes(claims)
    jti = str(claims.get("jti") or "").strip()
    if not jti:
        raise AppError("pat_invalid", "PAT 에 jti 클레임이 없어 폐기 대조를 할 수 없습니다.", 422)
    return {
        "portal_pat_enc": encrypt_pat(pat),
        "pat_scopes_json": json.dumps(scopes, ensure_ascii=False),
        "pat_jti": jti,
        "scopes": scopes,
    }


def credential_pat(row: Mapping[str, Any] | None) -> str | None:
    """`_user_credentials` 행에서 쓸 수 있는 PAT 원문을 꺼낸다 — 행 없음·`revoked_at` 표기·복호 실패는 None.

    러너·어댑터·로스터가 자격 (b) 를 잡는 유일한 경로다. None 이면 자격 (a)(앱 PAT)로 강등한다.
    암호문은 `RiskStore.get_credential()` 이 경계에서 `portal_pat` 로 이름을 바꿔 주므로 두 키를 다 받는다.
    """
    if not row or row.get("revoked_at"):
        return None
    return decrypt_pat(row.get("portal_pat_enc") or row.get("portal_pat"))
