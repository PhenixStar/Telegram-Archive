"""Account hand-off of a master session granted by an identity-provider group.

The ticket carries the granting groups and the original sign-in time; the
target keeps the session group-granted only when its own OIDC_ADMIN_GROUPS
lists one of them, with OIDC_GROUP_SESSION_HOURS counted from that sign-in.
"""

import asyncio
import json
import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.web import dependencies as deps
from src.web import oidc, routes_oidc
from src.web import routes_account_switch as switch
from tests.test_oidc_admin_groups import ADMINS, GCFG, _sign_in, _without
from tests.test_oidc_login import META, _auth_patches, _mock_db

SECRET = "s" * 64
MARKER = routes_oidc.OIDC_SESSION_COOKIE_NAME


@pytest.fixture
def env():
    """One app plays both archives: the source issues, a cookie-less client accepts as ``acc2``."""
    import src.web.main as main_mod

    db = _mock_db()
    db.list_backup_profiles = AsyncMock(return_value=[])
    patches = [
        *_auth_patches(db, cfg=GCFG),
        patch.object(oidc, "discover", AsyncMock(return_value=META)),
        patch.object(switch, "HANDOFF_SECRET", SECRET),
        patch.object(switch, "ACCOUNT_KEY", "acc2"),
    ]
    for p in patches:
        p.start()
    deps._sessions.clear()
    deps._login_attempts.clear()
    switch._used_nonces.clear()
    try:
        yield main_mod.app, db
    finally:
        for p in reversed(patches):
            p.stop()
        deps._sessions.clear()
        deps._login_attempts.clear()
        switch._used_nonces.clear()


def _issue(tc, account="acc2") -> str:
    resp = tc.post("/api/auth/handoff", json={"profile_id": "x", "account": account})
    assert resp.status_code == 200, resp.text
    return resp.json()["ticket"]


def _claims_of(ticket: str) -> dict:
    return json.loads(switch._unb64(ticket.split(".")[0]))


def _accept(app, ticket):
    target = TestClient(app, follow_redirects=False)
    return target, target.post("/auth/handoff", json={"ticket": ticket})


def _cookie(resp, name):
    return next((c for c in resp.headers.get_list("set-cookie") if c.startswith(f"{name}=")), None)


def _max_age(cookie: str) -> int:
    return int(cookie.split("Max-Age=")[1].split(";")[0])


def _source(app, signed_in_ago: float = 0.0):
    tc = TestClient(app, follow_redirects=False)
    _sign_in(tc, groups=[ADMINS])
    (session,) = deps._sessions.values()
    session.created_at -= signed_in_ago
    return tc, session


def _target_session(source):
    return next(s for s in deps._sessions.values() if s is not source)


# --- the ticket ------------------------------------------------------------------


def test_group_admin_ticket_carries_groups_and_original_sign_in(env):
    app, _ = env
    tc, session = _source(app, signed_in_ago=600)
    claims = _claims_of(_issue(tc))
    assert claims["oidc_admin_groups"] == [ADMINS]
    assert claims["oidc_signed_in_at"] == int(session.created_at)


def test_other_masters_carry_no_group_fields(env):
    app, _ = env
    tc = TestClient(app, follow_redirects=False)
    _sign_in(tc, "admin@example.com", groups=[ADMINS])  # backed by OIDC_ADMIN_USERS
    claims = _claims_of(_issue(tc))
    assert "oidc_admin_groups" not in claims and "oidc_signed_in_at" not in claims


@pytest.mark.parametrize(
    "extra",
    [
        {"oidc_admin_groups": [ADMINS]},  # time missing
        {"oidc_signed_in_at": 1_700_000_000},  # groups missing
        {"oidc_admin_groups": [], "oidc_signed_in_at": 1_700_000_000},
        {"oidc_admin_groups": ADMINS, "oidc_signed_in_at": 1_700_000_000},
        {"oidc_admin_groups": [ADMINS, 7], "oidc_signed_in_at": 1_700_000_000},
        {"oidc_admin_groups": [ADMINS], "oidc_signed_in_at": True},
        {"oidc_admin_groups": [ADMINS], "oidc_signed_in_at": 1.7e9},
        {"oidc_admin_groups": [ADMINS], "oidc_signed_in_at": "1700000000"},
        {"oidc_admin_groups": [ADMINS], "oidc_signed_in_at": 0},
    ],
)
def test_malformed_group_grant_is_refused(extra):
    switch._used_nonces.clear()
    base = {"username": "ann", "role": "master", "allowed_profile_ids": None, "account": "acc2"}
    assert switch.verify_ticket(SECRET, switch.mint_ticket(SECRET, {**base, **extra}), "acc2") is None


def test_group_grant_on_a_non_master_role_is_refused():
    switch._used_nonces.clear()
    claims = {"username": "ann", "role": "admin", "allowed_profile_ids": None, "account": "acc2"}
    grant = {"oidc_admin_groups": [ADMINS], "oidc_signed_in_at": int(time.time())}
    assert switch.verify_ticket(SECRET, switch.mint_ticket(SECRET, {**claims, **grant}), "acc2") is None


def test_tampered_group_fields_are_refused(env):
    app, _ = env
    tc, _ = _source(app, signed_in_ago=GCFG.group_session_seconds - 60)
    body, sig = _issue(tc).split(".")
    claims = {**_claims_of(f"{body}.{sig}"), "oidc_signed_in_at": int(time.time()), "oidc_admin_groups": ["Ops"]}
    forged = switch._b64(json.dumps(claims).encode())
    _, resp = _accept(app, f"{forged}.{sig}")
    assert resp.status_code == 401


# --- accepting on the target -------------------------------------------------------


def test_group_admin_stays_signed_in_on_the_target(env):
    app, _ = env
    tc, source = _source(app, signed_in_ago=600)
    target, resp = _accept(app, _issue(tc))
    assert resp.status_code == 200 and resp.json()["role"] == "master"
    session = _target_session(source)
    assert session.oidc_admin_groups == frozenset({ADMINS})
    assert session.oidc_signed_in_at == int(source.created_at)
    # Cookie and SSO marker end with the group limit counted from the original sign-in.
    remaining = GCFG.group_session_seconds - 600
    auth, marker = _cookie(resp, deps.AUTH_COOKIE_NAME), _cookie(resp, MARKER)
    assert remaining - 5 <= _max_age(auth) <= remaining + 1
    assert marker and 'Max-Age=0' not in marker and _max_age(marker) == _max_age(auth)
    assert target.get("/api/auth/check").json()["role"] == "master"


def test_switching_never_extends_the_group_limit(env):
    app, db = env
    tc, source = _source(app, signed_in_ago=600)
    target, _ = _accept(app, _issue(tc))
    session = _target_session(source)
    token = next(t for t, s in deps._sessions.items() if s is session)
    session.oidc_signed_in_at = time.time() - GCFG.group_session_seconds - 1  # created_at is still fresh
    assert target.get("/api/auth/check").json()["authenticated"] is False
    assert token not in deps._sessions
    db.delete_session.assert_any_await(token)


def test_a_second_hop_carries_the_original_sign_in(env):
    app, _ = env
    tc, source = _source(app, signed_in_ago=600)
    target, _ = _accept(app, _issue(tc))
    # Back from acc2 to the first archive: the ticket still names the first sign-in.
    claims = _claims_of(_issue(target, account="main"))
    assert claims["oidc_signed_in_at"] == int(source.created_at)
    assert claims["oidc_admin_groups"] == [ADMINS]


def test_a_grant_past_the_limit_opens_a_session_like_before(env):
    app, _ = env
    tc, source = _source(app, signed_in_ago=GCFG.group_session_seconds - 30)
    ticket = _issue(tc)
    with patch.object(deps, "OIDC_CONFIG", _without(GCFG, group_session_hours=(GCFG.group_session_seconds - 60) / 3600)):
        target, resp = _accept(app, ticket)
        assert resp.status_code == 200
        session = _target_session(source)
        assert session.oidc_admin_groups is None
        assert "Max-Age=0" in _cookie(resp, MARKER)
        # Unbacked master on an SSO archive: ended at its first request, as before.
        assert target.get("/api/auth/check").json()["authenticated"] is False


def test_a_future_sign_in_time_counts_as_now(env):
    app, _ = env
    tc, source = _source(app)
    source.created_at = time.time() + 3600  # issuing viewer's clock ahead
    _, resp = _accept(app, _issue(tc))
    assert _max_age(_cookie(resp, deps.AUTH_COOKIE_NAME)) <= GCFG.group_session_seconds
    assert _target_session(source).oidc_signed_in_at <= time.time()


def test_target_without_the_group_behaves_as_before(env):
    app, _ = env
    tc, source = _source(app)
    ticket = _issue(tc)
    with patch.object(deps, "OIDC_CONFIG", _without(GCFG, admin_groups=frozenset({"Ops"}))):
        target, resp = _accept(app, ticket)
        assert resp.status_code == 200
        session = _target_session(source)
        assert session.oidc_admin_groups is None and session.oidc_signed_in_at is None
        assert _max_age(_cookie(resp, deps.AUTH_COOKIE_NAME)) == deps.AUTH_SESSION_SECONDS
        assert "Max-Age=0" in _cookie(resp, MARKER)
        assert target.get("/api/auth/check").json()["authenticated"] is False


def test_target_without_oidc_behaves_as_before(env):
    app, _ = env
    tc, source = _source(app)
    ticket = _issue(tc)
    with patch.object(deps, "OIDC_CONFIG", None):
        target, resp = _accept(app, ticket)
        assert resp.status_code == 200
        assert _target_session(source).oidc_admin_groups is None
        assert "Max-Age=0" in _cookie(resp, MARKER)
        # No single sign-on there, so no master demotion either: today's behaviour.
        assert target.get("/api/auth/check").json()["role"] == "master"


def test_session_ends_when_the_target_drops_the_group(env):
    app, _ = env
    tc, _ = _source(app)
    target, _ = _accept(app, _issue(tc))
    assert target.get("/api/auth/check").json()["role"] == "master"
    with patch.object(deps, "OIDC_CONFIG", _without(GCFG, admin_groups=frozenset({"Ops"}))):
        assert target.get("/api/auth/check").json()["authenticated"] is False


def test_target_keeps_only_the_groups_it_lists(env):
    app, _ = env
    both = _without(GCFG, admin_groups=frozenset({ADMINS, "Ops"}))
    with patch.object(deps, "OIDC_CONFIG", both):
        tc = TestClient(app, follow_redirects=False)
        _sign_in(tc, groups=[ADMINS, "Ops"])
        (source,) = deps._sessions.values()
        ticket = _issue(tc)
    _accept(app, ticket)  # target lists only ADMINS
    assert _target_session(source).oidc_admin_groups == frozenset({ADMINS})


def test_sweep_ends_a_handed_off_session_at_the_original_limit(env):
    app, db = env
    tc, source = _source(app)
    _accept(app, _issue(tc))
    session = _target_session(source)
    token = next(t for t, s in deps._sessions.items() if s is session)
    session.oidc_signed_in_at = time.time() - GCFG.group_session_seconds - 1
    db.load_all_sessions = AsyncMock(return_value=[])
    asyncio.run(deps._revalidate_all_cached_sessions())
    assert token not in deps._sessions


def test_old_ticket_without_group_fields_clears_the_marker(env):
    app, _ = env
    ticket = switch.mint_ticket(
        SECRET, {"username": "hyper", "role": "super_admin", "allowed_profile_ids": None, "account": "acc2"}
    )
    target, resp = _accept(app, ticket)
    assert resp.status_code == 200
    assert _max_age(_cookie(resp, deps.AUTH_COOKIE_NAME)) == deps.AUTH_SESSION_SECONDS
    assert "Max-Age=0" in _cookie(resp, MARKER)
    (session,) = deps._sessions.values()
    assert session.oidc_admin_groups is None
