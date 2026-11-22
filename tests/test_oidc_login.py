"""OpenID Connect single sign-on: state cookie, ID-token checks, the login routes,
the identity-to-viewer mapping and the master-demotion rule.

The provider is faked throughout: discovery and the code exchange are patched,
and the HTTP layer is replaced at ``oidc._opener``. Nothing contacts a network.
"""

import asyncio
import base64
import hashlib
import http.client
import io
import json
import time
import urllib.error
import urllib.request
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.web import dependencies as deps
from src.web import oidc, routes_auth, routes_oidc

CFG = oidc.OIDCConfig(
    issuer="https://idp.example/oidc/abc",
    client_id="client-1",
    client_secret="s3cret",
    redirect_uri="https://viewer.example/api/oidc/callback",
    admin_users=frozenset({"admin@example.com"}),
    user_map={"boss@example.com": "hyper", "jo@example.com": "jordan"},
    provider_name="Authentik",
)
PREF = oidc.OIDCConfig(
    CFG.issuer, "c", "s", "https://x/cb", username_claim="preferred_username", user_map={"jo@example.com": "jordan"}
)
META = {
    "issuer": CFG.issuer,
    "authorization_endpoint": "https://idp.example/authorize",
    "token_endpoint": "https://idp.example/token",
}
LOGOUT_META = {**META, "end_session_endpoint": "https://idp.example/logout"}


def _jwt(claims: dict) -> str:
    def enc(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{enc(b'{}')}.{enc(json.dumps(claims).encode())}.sig"


def _claims(**over):
    base = {
        "iss": CFG.issuer,
        "aud": CFG.client_id,
        "exp": time.time() + 300,
        "nonce": "n1",
        "email": "Admin@Example.com",
        "email_verified": True,
    }
    base.update(over)
    return base


def _mock_db():
    db = AsyncMock()
    db.get_viewer_by_username = AsyncMock(return_value=None)
    db.get_user_by_username = AsyncMock(return_value=None)
    db.create_viewer_account = AsyncMock()
    db.create_audit_log = AsyncMock()
    db.save_session = AsyncMock()
    db.get_session = AsyncMock(return_value=None)
    db.delete_session = AsyncMock()
    db.get_all_viewer_accounts = AsyncMock(return_value=[])
    db.list_user_accounts = AsyncMock(return_value=[])
    return db


def _auth_patches(db, cfg=CFG, master="hyper", proxy_admins=frozenset()):
    """Patch the module globals a password + OIDC viewer reads (deps and the names routes_auth imported)."""
    return [
        patch.object(deps, "VIEWER_USERNAME", master),
        patch.object(deps, "VIEWER_PASSWORD", "pw"),
        patch.object(deps, "SUPER_ADMIN_USERNAME", ""),
        patch.object(deps, "_SA_USERNAME", master),
        patch.object(deps, "_SA_PASSWORD", "pw"),
        patch.object(deps, "AUTH_ENABLED", True),
        patch.object(deps, "_PROXY_AUTH_ENABLED", False),
        patch.object(deps, "AUTH_PROXY_ADMIN_USERS", set(proxy_admins)),
        patch.object(deps, "OIDC_CONFIG", cfg),
        patch.object(deps, "db", db),
        patch.object(deps, "manager", None),
        patch.object(routes_auth, "AUTH_ENABLED", True),
        patch.object(routes_auth, "_SA_USERNAME", master),
        patch.object(routes_auth, "_SA_PASSWORD", "pw"),
    ]


@pytest.fixture
def client():
    import src.web.main as main_mod

    db = _mock_db()
    patches = [*_auth_patches(db), patch.object(oidc, "discover", AsyncMock(return_value=META))]
    for p in patches:
        p.start()
    deps._sessions.clear()
    deps._login_attempts.clear()
    try:
        yield TestClient(main_mod.app, follow_redirects=False), deps, db
    finally:
        for p in reversed(patches):
            p.stop()
        deps._sessions.clear()
        deps._login_attempts.clear()


def _resolve(cfg, identity, row=None, user_row=None, master="hyper", proxy_admins=frozenset()):
    db = _mock_db()
    db.get_viewer_by_username = AsyncMock(return_value=row)
    db.get_user_by_username = AsyncMock(return_value=user_row)
    patches = _auth_patches(db, cfg, master=master, proxy_admins=proxy_admins)
    for p in patches:
        p.start()
    try:
        return asyncio.run(routes_oidc.resolve_oidc_user(cfg, identity)), db
    finally:
        for p in reversed(patches):
            p.stop()


def _begin(tc):
    resp = tc.get("/api/oidc/login")
    assert resp.status_code == 302
    query = parse_qs(urlparse(resp.headers["location"]).query)
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == [CFG.redirect_uri]
    return query["state"][0], query["nonce"][0]


def _finish(tc, state, nonce, email, headers=None, **claim_over):
    token = _jwt(_claims(nonce=nonce, email=email, **claim_over))
    with patch.object(oidc, "exchange_code", AsyncMock(return_value=token)):
        return tc.get("/api/oidc/callback", params={"code": "c", "state": state}, headers=headers or {})


# --- protocol helpers ----------------------------------------------------------


def test_state_round_trip_and_tamper():
    cookie = oidc.sign_state("k", "st", "no", "ve")
    assert oidc.verify_state("k", cookie) == {"state": "st", "nonce": "no", "verifier": "ve"}
    assert oidc.verify_state("other", cookie) is None
    assert oidc.verify_state("k", cookie[:-2] + "xx") is None
    assert oidc.verify_state("k", None) is None
    assert oidc.verify_state("k", cookie, now=time.time() + oidc.STATE_TTL_SECONDS + 5) is None


def test_pkce_challenge_matches_verifier():
    login = oidc.new_login_state()
    digest = hashlib.sha256(login["verifier"].encode()).digest()
    assert login["challenge"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@pytest.mark.parametrize(
    "over",
    [
        {"iss": "https://evil.example"},
        {"aud": "someone-else"},
        {"aud": ["client-1", "other"]},
        {"exp": time.time() - 3600},
        {"nonce": "wrong"},
    ],
)
def test_id_token_rejections(over):
    with pytest.raises(oidc.OIDCError):
        oidc.validate_id_token(_jwt(_claims(**over)), CFG.issuer, CFG, "n1")


def test_id_token_missing_nonce_rejected():
    claims = _claims()
    del claims["nonce"]
    with pytest.raises(oidc.OIDCError):
        oidc.validate_id_token(_jwt(claims), CFG.issuer, CFG, "n1")


def test_multi_audience_with_matching_azp_is_accepted():
    claims = oidc.validate_id_token(_jwt(_claims(aud=["client-1", "x"], azp="client-1")), CFG.issuer, CFG, "n1")
    assert claims["azp"] == "client-1"


@pytest.mark.parametrize("exp", ["nan", "inf", None, "soon", 10**400])
def test_non_finite_expiry_rejected(exp):
    with pytest.raises(oidc.OIDCError):
        oidc.validate_id_token(_jwt(_claims(exp=exp)), CFG.issuer, CFG, "n1")


def test_identity_lowercased_and_unverified_email_rejected():
    claims = oidc.validate_id_token(_jwt(_claims()), CFG.issuer, CFG, "n1")
    assert oidc.identity_from_claims(claims, CFG) == "admin@example.com"
    with pytest.raises(oidc.OIDCError):
        oidc.identity_from_claims({"email": "a@b.c", "email_verified": False}, CFG)
    with pytest.raises(oidc.OIDCError):
        oidc.identity_from_claims({}, CFG)


@pytest.mark.parametrize("value", [False, "false", "False", "0"])
def test_unverified_email_in_any_spelling_rejected(value):
    with pytest.raises(oidc.OIDCError):
        oidc.identity_from_claims({"email": "a@b.c", "email_verified": value}, CFG)
    assert oidc.identity_from_claims({"email": "a@b.c", "email_verified": "true"}, CFG) == "a@b.c"


def test_missing_email_verified_is_refused_unless_opted_in():
    with pytest.raises(oidc.OIDCError):
        oidc.identity_from_claims({"email": "a@b.c"}, CFG)
    for odd in (None, 1, "yes", {}):
        with pytest.raises(oidc.OIDCError):
            oidc.identity_from_claims({"email": "a@b.c", "email_verified": odd}, CFG)
    lax = oidc.OIDCConfig(**{**CFG.__dict__, "allow_unverified_email": True})
    assert oidc.identity_from_claims({"email": "a@b.c"}, lax) == "a@b.c"
    # The opt-in covers a missing flag only, never an explicit false.
    with pytest.raises(oidc.OIDCError):
        oidc.identity_from_claims({"email": "a@b.c", "email_verified": False}, lax)


def test_email_verified_is_not_required_for_other_claims():
    cfg = oidc.OIDCConfig(CFG.issuer, "c", "s", "https://x/cb", username_claim="preferred_username")
    assert oidc.identity_from_claims({"preferred_username": "Bob"}, cfg) == "bob"


def test_allow_unverified_email_from_env(monkeypatch):
    for k in oidc.REQUIRED_ENV_VARS:
        monkeypatch.setenv(k, "x")
    monkeypatch.delenv("OIDC_ALLOW_UNVERIFIED_EMAIL", raising=False)
    assert oidc.OIDCConfig.from_env().allow_unverified_email is False
    monkeypatch.setenv("OIDC_ALLOW_UNVERIFIED_EMAIL", "true")
    assert oidc.OIDCConfig.from_env().allow_unverified_email is True


def test_callback_refuses_an_email_without_email_verified(client):
    tc, d, _ = client
    state, nonce = _begin(tc)
    token = _jwt({k: v for k, v in _claims(nonce=nonce, email="new@example.com").items() if k != "email_verified"})
    with patch.object(oidc, "exchange_code", AsyncMock(return_value=token)):
        resp = tc.get("/api/oidc/callback", params={"code": "c", "state": state})
    assert resp.headers["location"] == "/?sso_error=invalid_token" and not d._sessions


@pytest.mark.parametrize("claim", ["sub", "oid"])
def test_opaque_id_claims_keep_their_case(claim, monkeypatch):
    cfg = oidc.OIDCConfig(CFG.issuer, "c", "s", "https://x/cb", username_claim=claim)
    assert oidc.identity_from_claims({claim: "AbC-123"}, cfg) == "AbC-123"
    for k in oidc.REQUIRED_ENV_VARS:
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("OIDC_USERNAME_CLAIM", claim)
    monkeypatch.setenv("OIDC_ADMIN_USERS", "AbC-123")
    monkeypatch.setenv("OIDC_USER_MAP", "XyZ=jordan")
    env_cfg = oidc.OIDCConfig.from_env()
    assert env_cfg.admin_users == {"AbC-123"} and env_cfg.user_map == {"XyZ": "jordan"}


def test_state_cookie_is_signed_with_a_derived_key_not_the_client_secret():
    assert CFG.state_key != CFG.client_secret
    other = oidc.OIDCConfig(**{**CFG.__dict__, "client_secret": "different"})
    assert other.state_key != CFG.state_key
    cookie = oidc.sign_state(CFG.state_key, "st", "no", "ve")
    assert oidc.verify_state(CFG.state_key, cookie) is not None
    assert oidc.verify_state(CFG.client_secret, cookie) is None


def test_route_state_cookie_uses_the_derived_key(client):
    tc, _, _ = client
    resp = tc.get("/api/oidc/login")
    cookie = resp.cookies[routes_oidc.STATE_COOKIE_NAME]
    assert oidc.verify_state(CFG.state_key, cookie) is not None
    assert oidc.verify_state(CFG.client_secret, cookie) is None


def test_compose_defaults_alone_are_not_a_partial_config(monkeypatch):
    for k in list(__import__("os").environ):
        if k.startswith("OIDC_"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("OIDC_SCOPES", "openid email profile")
    monkeypatch.setenv("OIDC_USERNAME_CLAIM", "email")
    monkeypatch.setenv("OIDC_DEFAULT_ACCESS", "none")
    monkeypatch.setenv("OIDC_ISSUER", "")
    assert oidc.partially_configured() is False
    monkeypatch.setenv("OIDC_ISSUER", "https://idp.example")
    assert oidc.partially_configured() is True


def test_unmapped_identity_cannot_take_over_a_differently_cased_password_account():
    rows = [{"username": "New@Example.com", "is_active": 1, "created_by": "hyper", "password_hash": "h",
             "allowed_chat_ids": None}]
    with pytest.raises(HTTPException) as exc:
        _resolve_with_listings(CFG, "new@example.com", viewers=rows)
    assert exc.value.status_code == 403


def test_differently_cased_oidc_account_is_reused_with_its_spelling():
    rows = [{"username": "New@Example.com", "is_active": 1, "created_by": "oidc", "password_hash": "",
             "allowed_chat_ids": "[]"}]
    user, db = _resolve_with_listings(CFG, "new@example.com", viewers=rows)
    assert user.username == "New@Example.com" and user.role == "viewer"
    db.create_viewer_account.assert_not_awaited()


def test_differently_cased_admin_user_account_is_never_reachable():
    with pytest.raises(HTTPException) as exc:
        _resolve_with_listings(PREF, "boss", users=[{"username": "BOSS", "role": "admin", "is_active": 1}])
    assert exc.value.status_code == 403


def _resolve_with_listings(cfg, identity, viewers=(), users=()):
    """Resolve with case-variant rows visible only through the account listings (no exact match)."""
    db = _mock_db()
    db.get_all_viewer_accounts = AsyncMock(return_value=list(viewers))
    db.list_user_accounts = AsyncMock(return_value=list(users))

    async def exact_viewer(name):
        return next((dict(r) for r in viewers if r["username"] == name), None)

    db.get_viewer_by_username = AsyncMock(side_effect=exact_viewer)
    patches = _auth_patches(db, cfg)
    for p in patches:
        p.start()
    try:
        return asyncio.run(routes_oidc.resolve_oidc_user(cfg, identity)), db
    finally:
        for p in reversed(patches):
            p.stop()


def test_oversized_or_control_identity_rejected():
    for bad in ("a" * 300 + "@x.c", "a\nb@x.c"):
        with pytest.raises(oidc.OIDCError):
            oidc.identity_from_claims({"email": bad}, CFG)


def test_config_from_env_needs_all_four(monkeypatch):
    for k in oidc.REQUIRED_ENV_VARS:
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("OIDC_USER_MAP", "A@B.c=bob, bad ,=x")
    monkeypatch.setenv("OIDC_ADMIN_USERS", "Root@B.c")
    monkeypatch.setenv("OIDC_PROVIDER_NAME", "Authentik")
    cfg = oidc.OIDCConfig.from_env()
    assert cfg.user_map == {"a@b.c": "bob"}
    assert cfg.admin_users == {"root@b.c"}
    assert cfg.provider_name == "Authentik"
    monkeypatch.delenv("OIDC_CLIENT_SECRET")
    assert oidc.OIDCConfig.from_env() is None
    assert oidc.missing_env_vars() == ["OIDC_CLIENT_SECRET"]


def test_provider_name_defaults_to_single_sign_on(monkeypatch):
    for k in oidc.REQUIRED_ENV_VARS:
        monkeypatch.setenv(k, "x")
    monkeypatch.delenv("OIDC_PROVIDER_NAME", raising=False)
    assert oidc.OIDCConfig.from_env().provider_name == "single sign-on"


def test_redirects_from_provider_are_refused():
    assert oidc._NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://internal/") is None
    with pytest.raises(oidc.OIDCError):
        oidc._require_https("http://idp.example/token")


@pytest.fixture
def clean_discovery():
    oidc._discovery_cache.clear()
    oidc._discovery_failed_at.clear()
    yield
    oidc._discovery_cache.clear()
    oidc._discovery_failed_at.clear()


def test_discovery_rejects_issuer_mismatch_and_plain_http(clean_discovery):
    def run(meta):
        oidc._discovery_cache.clear()
        oidc._discovery_failed_at.clear()
        with patch.object(oidc, "_http_json", return_value=meta):
            return asyncio.run(oidc.discover(CFG))

    good = {"issuer": CFG.issuer, "authorization_endpoint": "https://i/a", "token_endpoint": "https://i/t"}
    assert run(good)["token_endpoint"] == "https://i/t"
    for bad in (
        {**good, "issuer": "https://evil.example"},
        {**good, "authorization_endpoint": "http://i/a"},
        {**good, "token_endpoint": "http://i/t"},
    ):
        with pytest.raises(oidc.OIDCError):
            run(bad)


def test_discovery_rejects_an_incomplete_document():
    with (
        patch.object(oidc, "_http_json", lambda r: {"issuer": CFG.issuer, "token_endpoint": "https://i/t"}),
        pytest.raises(oidc.OIDCError, match="incomplete"),
    ):
        asyncio.run(oidc._fetch_discovery(CFG))


def test_discovery_is_cached_single_flight_and_fails_fast(clean_discovery):
    good = {"issuer": CFG.issuer, "authorization_endpoint": "https://i/a", "token_endpoint": "https://i/t"}
    fetch = MagicMock(return_value=good)
    with patch.object(oidc, "_http_json", fetch):
        asyncio.run(oidc.discover(CFG))
        asyncio.run(oidc.discover(CFG))
        assert fetch.call_count == 1
        oidc._discovery_cache[CFG.issuer] = (time.time() - oidc._DISCOVERY_TTL_SECONDS - 1, good)
        asyncio.run(oidc.discover(CFG))
        assert fetch.call_count == 2

    oidc._discovery_cache.clear()

    def slow_fail(request):
        time.sleep(0.2)
        raise oidc.OIDCError("down")

    failing = MagicMock(side_effect=slow_fail)

    async def many():
        return await asyncio.gather(*(oidc.discover(CFG) for _ in range(8)), return_exceptions=True)

    with patch.object(oidc, "_http_json", failing):
        results = asyncio.run(many())
        assert all(isinstance(r, oidc.OIDCError) for r in results)
        assert failing.call_count == 1
        with pytest.raises(oidc.OIDCError):
            asyncio.run(oidc.discover(CFG))
        assert failing.call_count == 1


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _token_request(meta, cfg=CFG):
    """The token request exchange_code sends for ``meta``: (Authorization header, parsed form, content type)."""
    seen = {}

    def fake_open(request, timeout):
        seen.update(
            auth=request.get_header("Authorization"),
            form=parse_qs(request.data.decode()),
            ctype=request.get_header("Content-type"),
            method=request.get_method(),
        )
        return _Resp(json.dumps({"id_token": "a.b.c"}).encode())

    with patch.object(oidc._opener, "open", fake_open):
        token = asyncio.run(oidc.exchange_code({"token_endpoint": "https://idp.example/token", **meta}, cfg, "c", "v"))
    assert token == "a.b.c"
    assert seen["method"] == "POST" and seen["ctype"] == "application/x-www-form-urlencoded"
    return seen["auth"], seen["form"]


def test_exchange_code_posts_the_secret_when_only_post_is_offered():
    auth, form = _token_request({"token_endpoint_auth_methods_supported": ["client_secret_post"]})
    assert auth is None
    assert form == {
        "grant_type": ["authorization_code"],
        "code": ["c"],
        "redirect_uri": [CFG.redirect_uri],
        "client_id": [CFG.client_id],
        "client_secret": [CFG.client_secret],
        "code_verifier": ["v"],
    }


@pytest.mark.parametrize(
    "methods",
    [None, [], ["client_secret_basic"], ["client_secret_post", "client_secret_basic"], ["private_key_jwt"]],
)
def test_exchange_code_uses_http_basic_by_default(methods):
    meta = {} if methods is None else {"token_endpoint_auth_methods_supported": methods}
    cfg = oidc.OIDCConfig(CFG.issuer, "client 1:x", "s3cret/+&", CFG.redirect_uri)
    auth, form = _token_request(meta, cfg)
    # RFC 6749 2.3.1: each part form-urlencoded, then joined with ":".
    assert auth == "Basic " + base64.b64encode(b"client+1%3Ax:s3cret%2F%2B%26").decode()
    assert "client_secret" not in form and "client_id" not in form


@pytest.mark.parametrize("body", [{}, {"id_token": None}, {"id_token": {"x": 1}}, {"id_token": 5}])
def test_exchange_code_needs_a_string_id_token(body):
    with (
        patch.object(oidc._opener, "open", lambda r, timeout: _Resp(json.dumps(body).encode())),
        pytest.raises(oidc.OIDCError),
    ):
        asyncio.run(oidc.exchange_code({"token_endpoint": "https://idp.example/token"}, CFG, "c", "v"))


def test_exchange_code_refuses_plain_http():
    with pytest.raises(oidc.OIDCError):
        asyncio.run(oidc.exchange_code({"token_endpoint": "http://idp.example/token"}, CFG, "c", "v"))


def test_garbled_provider_response_is_an_oidc_error():
    def boom(request, timeout):
        raise http.client.IncompleteRead(b"")

    with patch.object(oidc._opener, "open", boom), pytest.raises(oidc.OIDCError):
        oidc._http_json(urllib.request.Request("https://idp.example/token"))


def test_token_endpoint_error_names_the_status_but_not_the_body():
    def refuse(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"leak"}'))

    with patch.object(oidc._opener, "open", refuse), pytest.raises(oidc.OIDCError, match="HTTP 401") as exc:
        oidc._http_json(urllib.request.Request("https://idp.example/token"))
    assert "leak" not in str(exc.value)


def test_end_session_url_returns_to_the_viewer_root():
    assert oidc.end_session_url({}, CFG) is None
    assert oidc.end_session_url({"end_session_endpoint": "http://idp.example/logout"}, CFG) is None
    parsed = urlparse(oidc.end_session_url({"end_session_endpoint": "https://idp.example/logout?x=1"}, CFG))
    assert (parsed.netloc, parsed.path) == ("idp.example", "/logout")
    assert parse_qs(parsed.query) == {
        "x": ["1"],
        "client_id": [CFG.client_id],
        "post_logout_redirect_uri": ["https://viewer.example/"],
    }
    sub = oidc.OIDCConfig(CFG.issuer, "c", "s", "https://viewer.example/archive/api/oidc/callback")
    url = oidc.end_session_url({"end_session_endpoint": "https://idp.example/logout"}, sub)
    assert parse_qs(urlparse(url).query)["post_logout_redirect_uri"] == ["https://viewer.example/archive/"]


# --- routes --------------------------------------------------------------------


def test_auth_check_advertises_sso_and_provider_name(client):
    tc, _, _ = client
    data = tc.get("/api/auth/check").json()
    assert data["oidc_enabled"] is True and data["oidc_provider_name"] == "Authentik"


def test_disabled_without_config(client):
    tc, d, _ = client
    with patch.object(d, "OIDC_CONFIG", None):
        assert tc.get("/api/oidc/login").status_code == 404
        assert tc.get("/api/oidc/callback", params={"code": "c", "state": "x"}).status_code == 404
        data = tc.get("/api/auth/check").json()
        assert data["oidc_enabled"] is False and "oidc_provider_name" not in data
    assert not d._sessions


def test_sso_is_off_without_password_auth(client):
    tc, d, _ = client
    with patch.object(d, "AUTH_ENABLED", False):
        assert tc.get("/api/oidc/login").status_code == 404
        assert tc.get("/api/oidc/callback", params={"code": "c", "state": "x"}).status_code == 404
    assert not d._sessions


def test_admin_gets_master_session(client):
    tc, d, db = client
    state, nonce = _begin(tc)
    resp = _finish(tc, state, nonce, "admin@example.com")
    assert resp.status_code == 302 and resp.headers["location"] == "/"
    (session,) = d._sessions.values()
    assert (session.username, session.role) == ("admin@example.com", "master")
    assert session.allowed_chat_ids is None
    data = tc.get("/api/auth/check").json()
    assert data["authenticated"] is True and data["role"] == "master" and data["is_admin"] is True
    assert data["is_super_admin"] is False
    assert db.create_audit_log.await_args.kwargs["action"] == "login_success"


def test_mapped_identity_becomes_master_under_the_env_spelling(client):
    tc, d, _ = client
    state, nonce = _begin(tc)
    _finish(tc, state, nonce, "boss@example.com")
    (session,) = d._sessions.values()
    assert (session.username, session.role) == ("hyper", "master")


def test_mapped_master_session_uses_the_configured_spelling():
    cfg = oidc.OIDCConfig(CFG.issuer, "c", "s", "https://x/cb", user_map={"boss@x.c": "Hyper"})
    user, _ = _resolve(cfg, "boss@x.c")
    assert (user.username, user.role) == ("hyper", "master")


def test_unknown_identity_is_auto_created_with_no_access(client):
    tc, d, db = client
    state, nonce = _begin(tc)
    assert _finish(tc, state, nonce, "new@example.com").status_code == 302
    (session,) = d._sessions.values()
    assert session.role == "viewer" and session.allowed_chat_ids == set()
    kwargs = db.create_viewer_account.await_args.kwargs
    assert kwargs["created_by"] == "oidc" and kwargs["allowed_chat_ids"] == "[]" and kwargs["password_hash"] == ""


def test_default_access_all_grants_every_chat(client):
    tc, d, db = client
    cfg = oidc.OIDCConfig(**{**CFG.__dict__, "default_access": "all"})
    with patch.object(d, "OIDC_CONFIG", cfg):
        state, nonce = _begin(tc)
        _finish(tc, state, nonce, "new@example.com")
    (session,) = d._sessions.values()
    assert session.role == "viewer" and session.allowed_chat_ids is None
    assert db.create_viewer_account.await_args.kwargs["allowed_chat_ids"] is None


def test_existing_oidc_viewer_keeps_its_scope(client):
    tc, d, db = client
    db.get_viewer_by_username = AsyncMock(
        return_value={"username": "new@example.com", "is_active": 1, "created_by": "oidc", "password_hash": "",
                      "allowed_chat_ids": "[-1001]", "no_download": 1}
    )
    state, nonce = _begin(tc)
    assert _finish(tc, state, nonce, "new@example.com").status_code == 302
    (session,) = d._sessions.values()
    assert session.allowed_chat_ids == {-1001} and session.no_download is True
    db.create_viewer_account.assert_not_awaited()


def test_unmapped_identity_cannot_adopt_a_password_account(client):
    tc, d, db = client
    db.get_viewer_by_username = AsyncMock(
        return_value={"username": "new@example.com", "is_active": 1, "created_by": "hyper", "allowed_chat_ids": None}
    )
    state, nonce = _begin(tc)
    resp = _finish(tc, state, nonce, "new@example.com")
    assert resp.headers["location"] == "/?sso_error=refused" and not d._sessions


def test_mapped_identity_may_use_an_existing_password_account(client):
    tc, d, db = client
    db.get_viewer_by_username = AsyncMock(
        return_value={"username": "jordan", "is_active": 1, "created_by": "hyper", "allowed_chat_ids": "[5]"}
    )
    state, nonce = _begin(tc)
    assert _finish(tc, state, nonce, "jo@example.com").status_code == 302
    (session,) = d._sessions.values()
    assert (session.username, session.role, session.allowed_chat_ids) == ("jordan", "viewer", {5})


def test_map_target_without_row_is_created_for_the_mapped_person():
    user, db = _resolve(PREF, "jo@example.com")
    assert (user.username, user.role) == ("jordan", "viewer")
    assert db.create_viewer_account.await_args.kwargs["username"] == "jordan"
    assert db.create_viewer_account.await_args.kwargs["created_by"] == "oidc"


@pytest.mark.parametrize("row", [None, {"username": "jordan", "created_by": "oidc", "is_active": 1}])
def test_unmapped_identity_spelling_a_map_target_is_refused(row):
    with pytest.raises(HTTPException) as exc:
        _resolve(PREF, "jordan", row=row)
    assert exc.value.status_code == 403


@pytest.mark.parametrize("identity,master", [("hyper", "hyper"), ("admin", "Admin")])
def test_unmapped_identity_spelling_the_env_login_is_refused(identity, master):
    with pytest.raises(HTTPException) as exc:
        _resolve(PREF, identity, master=master)
    assert exc.value.status_code == 403


@pytest.mark.parametrize("identity,admins", [("anonymous", set()), ("ops", {"Ops"})])
def test_reserved_names_refused(identity, admins):
    with pytest.raises(HTTPException) as exc:
        _resolve(PREF, identity, proxy_admins=admins)
    assert exc.value.status_code == 403


@pytest.mark.parametrize("identity", ["token:family", "Token:Family"])
def test_unmapped_identity_in_the_share_token_namespace_is_refused(identity):
    with pytest.raises(HTTPException) as exc:
        _resolve(PREF, identity.lower())
    assert exc.value.status_code == 403


@pytest.mark.parametrize("identity", ["boss", "jo@example.com"])
def test_admin_user_accounts_are_never_reachable_by_sso(identity):
    """A fork admin/super_admin account shares the login namespace; SSO must not shadow it."""
    with pytest.raises(HTTPException) as exc:
        _resolve(PREF, identity, user_row={"username": identity, "role": "admin", "is_active": 1})
    assert exc.value.status_code == 403


def test_password_account_stamped_oidc_is_not_adoptable():
    row = {"username": "carol", "created_by": "oidc", "password_hash": "h", "is_active": 1, "allowed_chat_ids": None}
    with pytest.raises(HTTPException) as exc:
        _resolve(PREF, "carol", row=row, master="oidc")
    assert exc.value.status_code == 403
    user, _ = _resolve(PREF, "carol", row={**row, "password_hash": ""}, master="oidc")
    assert user.username == "carol"


def test_disabled_account_redirects_with_code(client):
    tc, d, db = client
    db.get_viewer_by_username = AsyncMock(
        return_value={"username": "jordan", "is_active": 0, "created_by": "hyper", "allowed_chat_ids": None}
    )
    state, nonce = _begin(tc)
    resp = _finish(tc, state, nonce, "jo@example.com")
    assert resp.headers["location"] == "/?sso_error=disabled" and not d._sessions


@pytest.mark.parametrize("tamper", ["state", "cookie", "nonce"])
def test_callback_rejects_forged_login(client, tamper):
    tc, d, _ = client
    state, nonce = _begin(tc)
    if tamper == "state":
        state = "forged"
    elif tamper == "cookie":
        tc.cookies.clear()
    else:
        nonce = "forged"
    resp = _finish(tc, state, nonce, "admin@example.com")
    assert resp.status_code == 302
    assert resp.headers["location"] in ("/?sso_error=expired", "/?sso_error=invalid_token")
    assert not d._sessions


def test_failed_callback_is_audited(client):
    tc, _, db = client
    resp = tc.get("/api/oidc/callback", params={"code": "c", "state": "forged"})
    assert resp.status_code == 302 and resp.headers["location"] == "/?sso_error=expired"
    assert db.create_audit_log.await_args.kwargs["action"] == "login_failed"


def test_non_ascii_state_is_refused_and_audited(client):
    tc, d, db = client
    _begin(tc)
    resp = tc.get("/api/oidc/callback", params={"code": "c", "state": "é"})
    assert resp.status_code == 302 and resp.headers["location"] == "/?sso_error=expired"
    assert d._login_attempts and db.create_audit_log.await_args.kwargs["action"] == "login_failed"


def test_non_ascii_nonce_is_refused(client):
    tc, d, _ = client
    state, _ = _begin(tc)
    resp = _finish(tc, state, "é", "admin@example.com")
    assert resp.headers["location"] == "/?sso_error=invalid_token" and not d._sessions


def test_provider_error_is_refused_and_never_echoed(client):
    tc, _, db = client
    resp = tc.get("/api/oidc/callback", params={"error": "<script>"})
    assert resp.headers["location"] == "/?sso_error=cancelled"
    assert db.create_audit_log.await_args.kwargs["action"] == "login_failed"


def test_viewer_only_header_blocks_master_but_not_viewers(client):
    tc, d, _ = client
    state, nonce = _begin(tc)
    resp = _finish(tc, state, nonce, "admin@example.com", headers={"X-Viewer-Only": "true"})
    assert resp.headers["location"] == "/?sso_error=refused" and not d._sessions

    state, nonce = _begin(tc)
    resp = _finish(tc, state, nonce, "new@example.com", headers={"X-Viewer-Only": "true"})
    assert resp.headers["location"] == "/"
    assert [s.role for s in d._sessions.values()] == ["viewer"]


def test_refused_callbacks_hit_the_rate_limit(client):
    tc, d, _ = client
    with patch.object(d, "_LOGIN_RATE_LIMIT", 2):
        for _ in range(2):
            assert tc.get("/api/oidc/callback", params={"state": "x"}).headers["location"] == "/?sso_error=expired"
        assert tc.get("/api/oidc/callback", params={"state": "x"}).headers["location"] == "/?sso_error=rate_limited"
        assert tc.get("/api/oidc/login").headers["location"] == "/?sso_error=rate_limited"


def test_login_counts_only_failed_discovery(client):
    tc, d, _ = client
    with patch.object(d, "_LOGIN_RATE_LIMIT", 3):
        for _ in range(5):
            assert tc.get("/api/oidc/login").status_code == 302
        assert not any(d._login_attempts.values())
        with patch.object(oidc, "discover", AsyncMock(side_effect=oidc.OIDCError("down"))):
            codes = [tc.get("/api/oidc/login").headers["location"] for _ in range(4)]
    assert codes[:3] == ["/?sso_error=provider_unavailable"] * 3
    assert codes[3] == "/?sso_error=rate_limited"


def test_state_cookie_attributes_and_deletion(client):
    tc, _, _ = client
    resp = tc.get("/api/oidc/login")
    cookie = resp.headers["set-cookie"].lower()
    for part in ("httponly", "path=/api/oidc", "samesite=lax", "max-age=600"):
        assert part in cookie
    q = parse_qs(urlparse(resp.headers["location"]).query)
    done = _finish(tc, q["state"][0], q["nonce"][0], "admin@example.com")
    cookies = [c for c in done.headers.get_list("set-cookie") if c.startswith(routes_oidc.STATE_COOKIE_NAME)]
    assert cookies and "max-age=0" in cookies[0].lower()


def test_callback_forwards_the_pkce_verifier(client):
    tc, _, _ = client
    q = parse_qs(urlparse(tc.get("/api/oidc/login").headers["location"]).query)
    exchange = AsyncMock(return_value=_jwt(_claims(nonce=q["nonce"][0], email="admin@example.com")))
    with patch.object(oidc, "exchange_code", exchange):
        assert tc.get("/api/oidc/callback", params={"code": "c", "state": q["state"][0]}).status_code == 302
    meta, cfg, code, verifier = exchange.await_args.args
    assert code == "c" and cfg is CFG and meta["token_endpoint"] == "https://idp.example/token"
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert digest == q["code_challenge"][0]


def test_no_database_refuses_a_viewer_identity(client):
    tc, d, _ = client
    state, nonce = _begin(tc)
    with patch.object(d, "db", None):
        resp = _finish(tc, state, nonce, "new@example.com")
    assert resp.headers["location"] == "/?sso_error=refused"
    assert not d._sessions


def test_broken_audit_log_never_breaks_sso(client):
    tc, d, db = client
    db.create_audit_log = AsyncMock(side_effect=Exception("audit table gone"))
    state, nonce = _begin(tc)
    resp = _finish(tc, state, nonce, "admin@example.com")
    assert resp.status_code == 302 and resp.headers["location"] == "/"
    assert d.AUTH_COOKIE_NAME in resp.cookies
    resp = tc.get("/api/oidc/callback", params={"code": "c", "state": "forged"})
    assert resp.headers["location"] == "/?sso_error=expired"


def test_database_error_resolving_the_account_redirects(client):
    tc, d, db = client
    db.get_viewer_by_username = AsyncMock(side_effect=OSError("database restarting"))
    state, nonce = _begin(tc)
    resp = _finish(tc, state, nonce, "new@example.com")
    assert resp.status_code == 302 and resp.headers["location"] == "/?sso_error=unavailable"
    assert not d._sessions
    assert db.create_audit_log.await_args.kwargs["action"] == "login_failed"


def test_identity_and_tokens_never_reach_the_log(client, caplog):
    tc, _, db = client
    caplog.set_level("DEBUG")
    db.get_viewer_by_username = AsyncMock(
        return_value={"username": "secret@example.com", "is_active": 1, "created_by": "x", "allowed_chat_ids": None}
    )
    state, nonce = _begin(tc)
    _finish(tc, state, nonce, "secret@example.com")
    state, nonce = _begin(tc)
    db.get_viewer_by_username = AsyncMock(return_value=None)
    _finish(tc, state, nonce, "fresh@example.com")
    assert "secret@example.com" not in caplog.text and "fresh@example.com" not in caplog.text
    assert nonce not in caplog.text and CFG.client_secret not in caplog.text


# --- existing login paths keep working ------------------------------------------


def test_password_login_still_gives_super_admin_and_clears_a_stale_sso_marker(client):
    tc, d, _ = client
    tc.cookies.set(routes_oidc.OIDC_SESSION_COOKIE_NAME, "1", domain="testserver.local", path="/api/logout")
    with patch.object(oidc, "discover", AsyncMock(return_value=LOGOUT_META)):
        resp = tc.post("/api/login", json={"username": "hyper", "password": "pw"})
        assert resp.status_code == 200 and resp.json()["role"] == "super_admin"
        assert f'{routes_oidc.OIDC_SESSION_COOKIE_NAME}=""' in resp.headers.get("set-cookie", "")
        assert tc.post("/api/logout").json() == {"success": True}
    assert not d._sessions


def test_share_token_login_clears_a_stale_sso_marker(client):
    tc, _, db = client
    db.verify_viewer_token = AsyncMock(
        return_value={"id": 7, "label": "family", "allowed_chat_ids": "[1]", "no_download": 0}
    )
    resp = tc.post("/auth/token", json={"token": "plain"})
    assert resp.status_code == 200 and resp.json()["username"] == "token:family"
    assert f'{routes_oidc.OIDC_SESSION_COOKIE_NAME}=""' in resp.headers.get("set-cookie", "")


def test_sso_logout_also_ends_the_provider_session(client):
    tc, d, db = client
    with patch.object(oidc, "discover", AsyncMock(return_value=LOGOUT_META)):
        state, nonce = _begin(tc)
        _finish(tc, state, nonce, "new@example.com")
        (token,) = d._sessions
        resp = tc.post("/api/logout")
    assert resp.json()["logout_url"].startswith("https://idp.example/logout?client_id=client-1")
    assert not d._sessions
    db.delete_session.assert_any_await(token)
    assert db.create_audit_log.await_args.kwargs["action"] == "logout"


def test_logout_without_end_session_endpoint_stays_local(client):
    tc, d, _ = client
    state, nonce = _begin(tc)
    _finish(tc, state, nonce, "new@example.com")
    assert tc.post("/api/logout").json() == {"success": True}
    assert not d._sessions


def test_cookie_names_follow_a_custom_viewer_cookie_name():
    with patch.object(deps, "AUTH_COOKIE_NAME", "viewer_auth_acc2"):
        assert routes_oidc._cookie_name("oidc_state") == "viewer_auth_acc2_oidc_state"
    with patch.object(deps, "AUTH_COOKIE_NAME", "viewer_auth"):
        assert routes_oidc._cookie_name("oidc_state") == "oidc_state"


# --- removed admins lose master -------------------------------------------------


def test_removed_oidc_admin_loses_the_master_session(client):
    tc, d, db = client
    state, nonce = _begin(tc)
    _finish(tc, state, nonce, "admin@example.com")
    (token,) = d._sessions
    assert tc.get("/api/auth/check").json()["role"] == "master"

    demoted = oidc.OIDCConfig(**{**CFG.__dict__, "admin_users": frozenset()})
    with patch.object(d, "OIDC_CONFIG", demoted):
        assert tc.get("/api/auth/check").json()["authenticated"] is False
        assert tc.get("/api/admin/viewers").status_code == 401
    assert token not in d._sessions
    db.delete_session.assert_any_await(token)


def test_restored_master_row_of_a_removed_admin_is_not_master():
    """After a restart the session comes back from its row; the current config decides."""
    now = time.time()
    row = {"username": "gone@example.com", "role": "master", "created_at": now, "last_accessed": now}
    db = _mock_db()
    db.get_session = AsyncMock(return_value=row)
    patches = _auth_patches(db, proxy_admins={"proxy-admin"})
    for p in patches:
        p.start()
    try:
        deps._sessions.clear()
        assert asyncio.run(deps._resolve_session("tok-1")) is None
        assert "tok-1" not in deps._sessions
        for name in ("admin@example.com", "hyper", "proxy-admin"):
            db.get_session = AsyncMock(return_value={**row, "username": name})
            assert asyncio.run(deps._resolve_session(f"tok-{name}")).role == "master"
        # Other roles are never touched by the rule.
        db.get_session = AsyncMock(return_value={**row, "role": "admin"})
        assert asyncio.run(deps._resolve_session("tok-admin")).role == "admin"
    finally:
        for p in reversed(patches):
            p.stop()
        deps._sessions.clear()


def test_master_sessions_are_untouched_while_oidc_is_off():
    """Viewers without OIDC keep today's session handling exactly (e.g. hand-off master sessions)."""
    now = time.time()
    db = _mock_db()
    db.get_session = AsyncMock(
        return_value={"username": "someone", "role": "master", "created_at": now, "last_accessed": now}
    )
    patches = _auth_patches(db, cfg=None)
    for p in patches:
        p.start()
    try:
        deps._sessions.clear()
        assert asyncio.run(deps._resolve_session("tok")).role == "master"
    finally:
        for p in reversed(patches):
            p.stop()
        deps._sessions.clear()
