# identity.current — Bearer→bearer · 쿠키→cookie · 위조 X-Heax-User-Email 무시 · 토큰 없음→anonymous · 같은 토큰 10회에 /auth/me 실호출 1회(MockTransport)
from __future__ import annotations

import httpx
import pytest
from starlette.requests import Request

from app import identity

FAKE_TOKEN = "heax_pat_test_fake_alice"
FAKE_USER = {"id": 7, "email": "Alice@Example.com", "display_name": "Alice", "role": "member", "organization": "cae"}


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": "GET", "path": "/api/me", "headers": raw, "query_string": b""}
    return Request(scope)


@pytest.fixture
def heax(monkeypatch):
    """heax /api/v1/auth/me 가짜 — 호출 횟수를 세고, Bearer 가 FAKE_TOKEN 이면 200, 아니면 401."""
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/v1/auth/me"
        calls.append(req.headers.get("authorization", ""))
        if req.headers.get("authorization") == f"Bearer {FAKE_TOKEN}":
            return httpx.Response(200, json=FAKE_USER)
        return httpx.Response(401, json={"detail": "invalid token"})

    monkeypatch.setattr(identity, "_transport", httpx.MockTransport(handler))
    identity.reset_cache()
    yield calls
    identity.reset_cache()


def test_bearer_source(heax):
    ident = identity.current(_request({"Authorization": f"Bearer {FAKE_TOKEN}"}))
    assert ident.email == "alice@example.com" and ident.anonymous is False and ident.source == "bearer"
    assert ident.display_name == "Alice" and ident.role == "member" and ident.organization == "cae"
    assert set(ident.to_dict()) == {"email", "display_name", "role", "organization", "anonymous", "source"}


def test_cookie_source(heax):
    ident = identity.current(_request({"Cookie": f"{identity.COOKIE_NAME}={FAKE_TOKEN}"}))
    assert ident.email == "alice@example.com" and ident.source == "cookie"


def test_bearer_wins_over_cookie(heax):
    ident = identity.current(_request({"Authorization": f"Bearer {FAKE_TOKEN}",
                                       "Cookie": f"{identity.COOKIE_NAME}=heax_pat_test_other"}))
    assert ident.source == "bearer" and ident.email == "alice@example.com"


def test_forged_header_is_ignored(heax):
    forged = {"X-Heax-User-Email": "mallory@example.com", "X-Heax-User-Name": "Mallory"}
    assert identity.current(_request(forged)) == identity.ANONYMOUS
    ident = identity.current(_request({**forged, "Authorization": f"Bearer {FAKE_TOKEN}"}))
    assert ident.email == "alice@example.com"


def test_no_token_is_anonymous(heax):
    ident = identity.current(_request())
    assert ident.anonymous is True and ident.email is None and ident.source == "none"
    assert heax == []


def test_rejected_token_is_anonymous(heax):
    ident = identity.current(_request({"Authorization": "Bearer heax_pat_test_bogus"}))
    assert ident.anonymous is True and ident.source == "none"
    assert len(heax) == 1


def test_same_token_ten_calls_one_upstream_call(heax):
    for _ in range(10):
        ident = identity.current(_request({"Authorization": f"Bearer {FAKE_TOKEN}"}))
        assert ident.email == "alice@example.com"
    assert len(heax) == 1
    identity.reset_cache()
    identity.current(_request({"Authorization": f"Bearer {FAKE_TOKEN}"}))
    assert len(heax) == 2


def test_upstream_down_is_anonymous_and_not_cached(monkeypatch):
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(identity, "_transport", httpx.MockTransport(handler))
    identity.reset_cache()
    for _ in range(2):
        assert identity.current(_request({"Authorization": f"Bearer {FAKE_TOKEN}"})) == identity.ANONYMOUS
    assert len(calls) == 2


def test_me_endpoint_uses_identity(client, heax):
    assert client.get("/api/me").json()["anonymous"] is True
    body = client.get("/api/me", headers={"Authorization": f"Bearer {FAKE_TOKEN}",
                                          "X-Heax-User-Email": "mallory@example.com"}).json()
    assert body["email"] == "alice@example.com" and body["source"] == "bearer"


# ---------------------------------------------------------------- 게이트웨이 SSO 위임(rrsso_)
SSO_SECRET = "test-gateway-secret-0123456789"


@pytest.fixture
def sso(monkeypatch):
    """이 앱의 게이트웨이 시크릿을 고정한다(secrets.env·env 를 건드리지 않는다)."""
    from app import config

    monkeypatch.setattr(config, "heax_gateway_secret", lambda *a, **k: SSO_SECRET)
    return SSO_SECRET


def test_sso_assertion_is_accepted_without_heax(sso, monkeypatch):
    """단언은 heax 되묻기 없이 통과한다 — 게이트웨이가 사용자 토큰을 못 가진 상황이 이 기능의 이유다."""
    def boom(req):
        raise AssertionError("SSO 경로가 heax 를 불렀다")

    monkeypatch.setattr(identity, "_transport", httpx.MockTransport(boom))
    token = identity.mint_sso_assertion("Bob@Example.com", ttl_s=900, secret=SSO_SECRET)
    ident = identity.current(_request({"Authorization": f"Bearer {token}"}))
    assert ident.email == "bob@example.com" and ident.anonymous is False and ident.source == "sso"
    # 단언은 소스 앱 REST 에 쓸모가 없다 — 실어 보내지 않는다.
    assert ident.token is None and ident.role is None


def test_sso_assertion_rejected_when_tampered_or_expired(sso):
    good = identity.mint_sso_assertion("bob@example.com", ttl_s=900, secret=SSO_SECRET)
    body, _, sig = good[len(identity.SSO_PREFIX):].partition(".")
    forged = identity.mint_sso_assertion("mallory@example.com", ttl_s=900, secret="other-secret")
    swapped = f"{identity.SSO_PREFIX}{forged[len(identity.SSO_PREFIX):].partition('.')[0]}.{sig}"
    expired = identity.mint_sso_assertion("bob@example.com", ttl_s=900, secret=SSO_SECRET,
                                          now=__import__("time").time() - 4000)
    for bad in (forged, swapped, expired, f"{identity.SSO_PREFIX}{body}", "rrsso_", f"{identity.SSO_PREFIX}x.y"):
        assert identity.current(_request({"Authorization": f"Bearer {bad}"})) == identity.ANONYMOUS


def test_sso_endpoint_mints_only_with_secret(client, sso):
    r = client.post("/api/auth/sso", headers={"X-Heax-Gateway-Secret": "wrong",
                                              "X-Heax-User-Email": "bob@example.com"})
    assert r.status_code == 401
    r = client.post("/api/auth/sso", headers={"X-Heax-Gateway-Secret": SSO_SECRET,
                                              "X-Heax-User-Email": "not-an-email"})
    assert r.status_code == 401
    r = client.post("/api/auth/sso", headers={"X-Heax-Gateway-Secret": SSO_SECRET,
                                              "X-Heax-User-Email": "Bob@Example.com"})
    assert r.status_code == 200
    token = r.json()["access_token"]
    assert token.startswith(identity.SSO_PREFIX)
    assert client.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json()["email"] == "bob@example.com"


def test_sso_endpoint_reads_the_delegate_header_that_caddy_does_not_strip(client, sso):
    """HEAXHub Caddy 의 forward_auth 는 클라이언트가 보낸 X-Heax-User-Email 을 지우고 authz 가 준 이메일(게이트웨이
    서비스 토큰의 주인)로 다시 싣는다(proxy_manager `_forward_auth_handler(copy_identity=True)`). 그 값으로 단언을 만들면
    게이트웨이를 거친 모든 사람이 한 사람이 된다 — 진짜 호출자는 Caddy 가 건드리지 않는 X-Hwax-Delegate-Email 로 받는다.
    """
    headers = {"X-Heax-Gateway-Secret": SSO_SECRET, "X-Heax-User-Email": "service-owner@example.com",
               "X-Hwax-Delegate-Email": "Dave@Example.com"}
    r = client.post("/api/auth/sso", headers=headers)
    assert r.status_code == 200
    token = r.json()["access_token"]
    assert client.get("/api/me", headers={identity.SSO_HEADER: token}).json()["email"] == "dave@example.com"
    # 위임 헤더로 발급한 단언만 '위임으로 확인된' 신원이다 — MCP 쓰기 도구는 이것만 받는다(SEC-1). 종전 헤더로 발급한 단언은
    # 읽기용으로 그대로 나가되 그 표지가 없다(그 이메일은 Caddy 가 덮은 서비스 토큰 주인일 수 있다).
    assert identity.current(_request({identity.SSO_HEADER: token})).delegated is True
    old = client.post("/api/auth/sso", headers={k: v for k, v in headers.items() if k != "X-Hwax-Delegate-Email"})
    folded = identity.current(_request({identity.SSO_HEADER: old.json()["access_token"]}))
    assert folded.email == "service-owner@example.com" and folded.delegated is False
    # 위임 헤더가 왔는데 이메일 꼴이 아니면 거절한다 — 종전 헤더(서비스 토큰 주인)로 조용히 내려가지 않는다.
    r = client.post("/api/auth/sso", headers={**headers, "X-Hwax-Delegate-Email": "not-an-email"})
    assert r.status_code == 401
    # 시크릿이 틀리면 위임 헤더도 아무것도 아니다.
    r = client.post("/api/auth/sso", headers={**headers, "X-Heax-Gateway-Secret": "wrong"})
    assert r.status_code == 401


def test_sso_endpoint_is_404_without_secret(client, monkeypatch):
    """시크릿 미설정 박스에서는 존재 자체를 알리지 않는다."""
    from app import config

    monkeypatch.setattr(config, "heax_gateway_secret", lambda *a, **k: "")
    r = client.post("/api/auth/sso", headers={"X-Heax-Gateway-Secret": "x", "X-Heax-User-Email": "b@e.com"})
    assert r.status_code == 404


def test_sso_header_beats_service_bearer(sso, heax):
    """게이트웨이 실제 배선 — Authorization 은 Caddy 통과용 서비스 토큰, 사용자 자격은 헤더로 온다."""
    token = identity.mint_sso_assertion("carol@example.com", ttl_s=900, secret=SSO_SECRET)
    ident = identity.current(_request({"Authorization": f"Bearer {FAKE_TOKEN}",
                                       identity.SSO_HEADER: token}))
    assert ident.email == "carol@example.com" and ident.source == "sso"
    assert heax == []          # 서명만 봤다 — heax 되묻기가 없었다.


def test_forged_sso_header_does_not_fall_back_to_heax(sso, heax):
    """위조 헤더는 anonymous 다 — Bearer 로 조용히 강등해 남의 시야를 주지 않는다."""
    ident = identity.current(_request({"Authorization": f"Bearer {FAKE_TOKEN}",
                                       identity.SSO_HEADER: "rrsso_forged.sig"}))
    assert ident == identity.ANONYMOUS and heax == []


# ---------------------------------------------------------------- 단언 수명(HWAXPortal docs/request-1125 RK-11)
def _claims(token: str) -> dict:
    import json

    body = token[len(identity.SSO_PREFIX):].partition(".")[0]
    return json.loads(identity._unb64u(body))


def test_sso_assertion_outlives_the_gateway_call_timeout_by_default(client, sso):
    """게이트웨이 도구 호출 한도(GATEWAY_CALL_TIMEOUT 2400초)보다 단언이 먼저 끝나면 긴 호출 도중에 신원이 끊긴다 — 기본 900 이던 때
    게이트웨이가 'user PAT on hwax_risk: 수명 900초가 호출 한도 2400초보다 길지 않다' 를 남겼다."""
    import time

    from app import config

    assert config.DEFAULT_SSO_TTL_S == 2700 and config.load_settings({}).sso_ttl_s == 2700
    r = client.post("/api/auth/sso", headers={"X-Heax-Gateway-Secret": SSO_SECRET, "X-Hwax-Delegate-Email": "bob@example.com"})
    assert r.status_code == 200
    got = r.json()
    assert got["expires_in"] == config.settings.sso_ttl_s and got["expires_in"] > 2400
    left = _claims(got["access_token"])["x"] - time.time()
    assert abs(left - got["expires_in"]) < 5, "답의 expires_in 과 단언 안의 만료가 같다"


def test_expires_in_reports_the_clamped_life(client, sso, monkeypatch):
    """설정이 상한(3600)을 넘으면 단언은 3600 인데 예전 답은 설정값을 expires_in 으로 냈다 — 게이트웨이가 만료를 늦게 본다."""
    import dataclasses
    import time

    from app import config

    monkeypatch.setattr(config, "settings", dataclasses.replace(config.settings, sso_ttl_s=99999))
    r = client.post("/api/auth/sso", headers={"X-Heax-Gateway-Secret": SSO_SECRET, "X-Hwax-Delegate-Email": "bob@example.com"})
    got = r.json()
    assert got["expires_in"] == 3600 == identity.sso_ttl(99999)
    assert abs(_claims(got["access_token"])["x"] - time.time() - 3600) < 5
    assert identity.sso_ttl(10) == 60
