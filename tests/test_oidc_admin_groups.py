"""Master from an identity-provider group (OIDC_ADMIN_GROUPS) and how such a session ends.

A group cannot be rechecked without the provider, so a group-granted master
session remembers the groups that granted it and is ended when none of them is
configured any more or when OIDC_GROUP_SESSION_HOURS has passed.
"""

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.web import dependencies as deps
from src.web import oidc
from tests.test_oidc_login import CFG, META, _auth_patches, _begin, _finish, _mock_db

ADMINS = "authentik Admins"
GCFG = oidc.OIDCConfig(**{**CFG.__dict__, "admin_groups": frozenset({ADMINS})})


def _without(cfg: oidc.OIDCConfig, **over) -> oidc.OIDCConfig:
    return oidc.OIDCConfig(**{**cfg.__dict__, **over})


@pytest.fixture
def gclient():
    import src.web.main as main_mod

    db = _mock_db()
    patches = [*_auth_patches(db, cfg=GCFG), patch.object(oidc, "discover", AsyncMock(return_value=META))]
    for p in patches:
        p.start()
    deps._sessions.clear()
    deps._login_attempts.clear()
    try:
        yield TestClient(main_mod.app, follow_redirects=False), db
    finally:
        for p in reversed(patches):
            p.stop()
        deps._sessions.clear()
        deps._login_attempts.clear()


def _sign_in(tc, email="ann@example.com", **claim_over):
    state, nonce = _begin(tc)
    return _finish(tc, state, nonce, email, **claim_over)


# --- configuration and claim matching ---------------------------------------------


def test_config_reads_groups_exactly_with_defaults(monkeypatch):
    for name, value in {
        "OIDC_ISSUER": "https://idp.example",
        "OIDC_CLIENT_ID": "c",
        "OIDC_CLIENT_SECRET": "s",
        "OIDC_REDIRECT_URI": "https://x/cb",
        "OIDC_ADMIN_GROUPS": f" {ADMINS} , Ops,,",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OIDC_GROUPS_CLAIM", raising=False)
    monkeypatch.delenv("OIDC_GROUP_SESSION_HOURS", raising=False)
    cfg = oidc.OIDCConfig.from_env()
    assert cfg.admin_groups == frozenset({ADMINS, "Ops"})
    assert cfg.groups_claim == "groups"
    assert cfg.group_session_hours == 12.0 and cfg.group_session_seconds == 12 * 3600

    monkeypatch.setenv("OIDC_GROUPS_CLAIM", "roles")
    monkeypatch.setenv("OIDC_GROUP_SESSION_HOURS", "0.5")
    cfg = oidc.OIDCConfig.from_env()
    assert (cfg.groups_claim, cfg.group_session_seconds) == ("roles", 1800)


@pytest.mark.parametrize("hours", ["0", "-3", "abc", "nan", "inf", ""])
def test_unusable_group_session_hours_fall_back_to_twelve(hours, monkeypatch):
    monkeypatch.setenv("OIDC_GROUP_SESSION_HOURS", hours)
    assert oidc._env_hours("OIDC_GROUP_SESSION_HOURS", 12.0) == 12.0


def test_groups_are_off_by_default(monkeypatch):
    for name, value in {
        "OIDC_ISSUER": "https://idp.example",
        "OIDC_CLIENT_ID": "c",
        "OIDC_CLIENT_SECRET": "s",
        "OIDC_REDIRECT_URI": "https://x/cb",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("OIDC_ADMIN_GROUPS", raising=False)
    cfg = oidc.OIDCConfig.from_env()
    assert cfg.admin_groups == frozenset()
    assert oidc.admin_groups_from_claims({"groups": [ADMINS]}, cfg) == frozenset()


def test_compose_group_defaults_alone_are_not_a_partial_config(monkeypatch):
    import os

    for key in [k for k in os.environ if k.startswith("OIDC_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("OIDC_GROUPS_CLAIM", "groups")
    monkeypatch.setenv("OIDC_GROUP_SESSION_HOURS", "12")
    assert oidc.partially_configured() is False


@pytest.mark.parametrize(
    ("claim", "expected"),
    [
        ([ADMINS, "Other"], {ADMINS}),
        ([f"  {ADMINS} "], {ADMINS}),
        (ADMINS, {ADMINS}),
        (["authentik admins", "AUTHENTIK ADMINS"], set()),
        ([1, None, {"name": ADMINS}], set()),
        ({"x": ADMINS}, set()),
        (None, set()),
    ],
)
def test_groups_claim_matches_exactly(claim, expected):
    assert oidc.admin_groups_from_claims({"groups": claim}, GCFG) == frozenset(expected)


def test_custom_groups_claim_name():
    cfg = _without(GCFG, groups_claim="roles")
    assert oidc.admin_groups_from_claims({"groups": [ADMINS]}, cfg) == frozenset()
    assert oidc.admin_groups_from_claims({"roles": [ADMINS]}, cfg) == frozenset({ADMINS})


# --- signing in --------------------------------------------------------------------


def test_group_member_gets_a_marked_master_session_capped_at_the_group_limit(gclient):
    tc, db = gclient
    resp = _sign_in(tc, groups=[ADMINS, "Everyone"])
    assert resp.status_code == 302 and resp.headers["location"] == "/"
    (session,) = deps._sessions.values()
    assert (session.username, session.role) == ("ann@example.com", "master")
    assert session.oidc_admin_groups == frozenset({ADMINS})
    cookies = resp.headers.get_list("set-cookie")
    auth = next(c for c in cookies if c.startswith(f"{deps.AUTH_COOKIE_NAME}="))
    assert f"Max-Age={12 * 3600}" in auth
    assert tc.get("/api/auth/check").json()["role"] == "master"
    db.create_viewer_account.assert_not_awaited()


def test_group_name_in_another_case_is_only_a_viewer(gclient):
    tc, db = gclient
    _sign_in(tc, groups=["Authentik Admins"])
    (session,) = deps._sessions.values()
    assert session.role == "viewer" and session.oidc_admin_groups is None
    db.create_viewer_account.assert_awaited_once()


def test_admin_users_keep_working_alongside_groups(gclient):
    tc, _ = gclient
    resp = _sign_in(tc, "admin@example.com", groups=[ADMINS])
    (session,) = deps._sessions.values()
    # Backed by OIDC_ADMIN_USERS, so not bound to the group or its time limit.
    assert session.role == "master" and session.oidc_admin_groups is None
    auth = next(c for c in resp.headers.get_list("set-cookie") if c.startswith(f"{deps.AUTH_COOKIE_NAME}="))
    assert f"Max-Age={deps.AUTH_SESSION_SECONDS}" in auth


# --- ending group-granted sessions -------------------------------------------------


def test_session_ends_when_its_group_is_no_longer_configured(gclient):
    tc, db = gclient
    _sign_in(tc, groups=[ADMINS])
    (token,) = deps._sessions
    with patch.object(deps, "OIDC_CONFIG", _without(GCFG, admin_groups=frozenset({"Ops"}))):
        assert tc.get("/api/auth/check").json()["authenticated"] is False
    assert token not in deps._sessions
    db.delete_session.assert_any_await(token)


def test_session_survives_while_any_granting_group_stays(gclient):
    tc, _ = gclient
    two = _without(GCFG, admin_groups=frozenset({ADMINS, "Ops"}))
    with patch.object(deps, "OIDC_CONFIG", two):
        _sign_in(tc, groups=[ADMINS, "Ops"])
    with patch.object(deps, "OIDC_CONFIG", _without(GCFG, admin_groups=frozenset({"Ops"}))):
        assert tc.get("/api/auth/check").json()["role"] == "master"


def test_session_ends_after_the_group_session_hours(gclient):
    tc, db = gclient
    _sign_in(tc, groups=[ADMINS])
    ((token, session),) = deps._sessions.items()
    session.created_at = time.time() - GCFG.group_session_seconds + 60
    assert tc.get("/api/auth/check").json()["role"] == "master"
    session.created_at = time.time() - GCFG.group_session_seconds - 1
    assert tc.get("/api/auth/check").json()["authenticated"] is False
    assert token not in deps._sessions
    db.delete_session.assert_any_await(token)


def test_name_alone_never_backs_a_group_session(gclient):
    """A group master whose identity spells a configured name is still judged by its groups."""
    tc, _ = gclient
    _sign_in(tc, groups=[ADMINS])
    (session,) = deps._sessions.values()
    session.username = "admin@example.com"  # in OIDC_ADMIN_USERS
    with patch.object(deps, "OIDC_CONFIG", _without(GCFG, admin_groups=frozenset())):
        assert tc.get("/api/auth/check").json()["authenticated"] is False


def test_restored_row_of_a_group_master_is_ended():
    """The marker lives in memory only; after a restart the row alone does not back master."""
    now = time.time()
    db = _mock_db()
    db.get_session = AsyncMock(
        return_value={"username": "ann@example.com", "role": "master", "created_at": now, "last_accessed": now}
    )
    patches = _auth_patches(db, cfg=GCFG)
    for p in patches:
        p.start()
    try:
        deps._sessions.clear()
        assert asyncio.run(deps._resolve_session("tok")) is None
        db.delete_session.assert_awaited_with("tok")
    finally:
        for p in reversed(patches):
            p.stop()
        deps._sessions.clear()


def test_sweep_ends_expired_group_sessions_without_a_request():
    db = _mock_db()
    db.load_all_sessions = AsyncMock(return_value=[])
    manager = AsyncMock()
    patches = [*_auth_patches(db, cfg=GCFG), patch.object(deps, "manager", manager)]
    for p in patches:
        p.start()
    try:
        deps._sessions.clear()
        old = time.time() - GCFG.group_session_seconds - 1
        deps._sessions["expired"] = deps.SessionData(
            "ann@example.com", "master", created_at=old, oidc_admin_groups=frozenset({ADMINS})
        )
        deps._sessions["fresh"] = deps.SessionData("bo@example.com", "master", oidc_admin_groups=frozenset({ADMINS}))
        deps._sessions["viewer"] = deps.SessionData("cy@example.com", "viewer", created_at=old)
        asyncio.run(deps._revalidate_all_cached_sessions())
        assert set(deps._sessions) == {"fresh", "viewer"}
        manager.close_sessions.assert_any_await({"expired"})
        db.delete_session.assert_any_await("expired")
    finally:
        for p in reversed(patches):
            p.stop()
        deps._sessions.clear()
