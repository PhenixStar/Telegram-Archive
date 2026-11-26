"""OpenID Connect single sign-on routes and the mapping of an identity onto a viewer user.

``GET /api/oidc/login`` starts the authorization code flow (PKCE, state and
nonce in an HMAC-signed short-lived cookie); ``GET /api/oidc/callback`` checks
the state, trades the code for the ID token, validates it and opens the same
viewer session a password login opens. Every failure goes back to the login
form as ``/?sso_error=<code>``, never with provider text.

Both routes answer 404 unless OIDC is configured and a password login exists
(``deps.oidc_active``). Every other login path (password, share token, account
hand-off, trusted proxy header) is untouched.

Module state is always read through ``deps`` so tests that reload the
dependencies module see the fresh values.
"""

import secrets

from fastapi import APIRouter, Cookie, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import dependencies as deps
from . import oidc
from .dependencies import UserContext, logger

router = APIRouter()


def _cookie_name(suffix: str) -> str:
    """Upstream's cookie names by default; prefixed with VIEWER_COOKIE_NAME when it is set.

    Several archive viewers can share one hostname (multi-account router), each
    with its own session cookie, so their SSO cookies must not collide either.
    """
    if deps.AUTH_COOKIE_NAME == "viewer_auth":
        return suffix
    return f"{deps.AUTH_COOKIE_NAME}_{suffix}"


STATE_COOKIE_NAME = _cookie_name("oidc_state")
# Marks a browser whose session came from single sign-on; read only by /api/logout.
OIDC_SESSION_COOKIE_NAME = _cookie_name("oidc_session")
_STATE_COOKIE_PATH = "/api/oidc"
_SESSION_MARKER_PATH = "/api/logout"
_OIDC_CREATED_BY = "oidc"
_REFUSED = "This identity is not allowed to sign in"


async def resolve_oidc_user(
    cfg: oidc.OIDCConfig, identity: str, admin_groups: frozenset[str] = frozenset()
) -> UserContext:
    """Map a verified OIDC identity onto a viewer user.

    Master only for an identity in OIDC_ADMIN_USERS, one OIDC_USER_MAP points
    at an env login name (SUPER_ADMIN_USERNAME / VIEWER_USERNAME), or one whose
    ID token names a group of OIDC_ADMIN_GROUPS (``admin_groups``, from
    ``oidc.admin_groups_from_claims``); only that last master carries the
    granting groups, so its session is judged by them. The
    fork's super_admin role is never granted by SSO. Everyone else is a restricted viewer,
    auto-created with OIDC_DEFAULT_ACCESS. An unmapped identity may only reach
    an account OIDC itself created: it can never adopt a password account, the
    env login name, a proxy admin, "anonymous", a share-link name or a
    mapped person's account just by spelling it. Admin and super-admin user
    accounts are never reachable through SSO.
    """
    mapped = cfg.user_map.get(identity)
    if mapped is not None:
        for env_name in (deps.SUPER_ADMIN_USERNAME, deps.VIEWER_USERNAME):
            if env_name and mapped.lower() == env_name.lower():
                # Keep the configured spelling so the session is recognised as backed by config.
                return UserContext(username=env_name, role="master", allowed_chat_ids=None)
    if identity in cfg.admin_users:
        return UserContext(username=identity, role="master", allowed_chat_ids=None)
    if admin_groups:
        return UserContext(
            username=identity, role="master", allowed_chat_ids=None, oidc_admin_groups=frozenset(admin_groups)
        )

    name = mapped or identity
    if mapped is None:
        # OIDC_USER_MAP targets belong to the mapped person: an unmapped identity
        # spelling one would otherwise share (or squat) that account. "token:"
        # names belong to share-link sessions, which are evicted and ended by name.
        reserved = {
            deps.VIEWER_USERNAME.lower(),
            deps.SUPER_ADMIN_USERNAME.lower(),
            "anonymous",
            *(u.lower() for u in deps.AUTH_PROXY_ADMIN_USERS),
            *(v.lower() for v in cfg.user_map.values()),
        } - {""}
        if name.lower() in reserved or name.lower().startswith("token:"):
            raise HTTPException(status_code=403, detail=_REFUSED)
    if deps.db:
        # Usernames are compared case-insensitively: "Bob" and "bob" are the
        # same person to the operator, so neither may take over the other.
        # Admin and super-admin accounts share the login namespace with viewer
        # accounts; a viewer row under the same name would shadow the person.
        if await _same_name_rows(deps.db.get_user_by_username, deps.db.list_user_accounts, name):
            raise HTTPException(status_code=403, detail=_REFUSED)
        viewers = await _same_name_rows(deps.db.get_viewer_by_username, deps.db.get_all_viewer_accounts, name)
        if mapped is None:
            # created_by alone is not proof: an admin named "oidc" stamps its
            # password accounts the same way, and a password can be set later.
            if any(row.get("created_by") != _OIDC_CREATED_BY or row.get("password_hash") for row in viewers):
                raise HTTPException(status_code=403, detail=_REFUSED)
        if len(viewers) == 1:
            # Reuse the stored spelling instead of creating a second, differently cased row.
            name = str(viewers[0]["username"])
    return await deps._resolve_proxy_user(
        name, admin_users=(), default_access=cfg.default_access, created_by=_OIDC_CREATED_BY
    )


async def _same_name_rows(get_exact, list_all, name: str) -> list[dict]:
    """Account rows whose username equals ``name`` ignoring case (exact match first)."""
    rows: dict[str, dict] = {}
    exact = await get_exact(name)
    if exact:
        rows[str(exact["username"]) if "username" in exact else name] = exact
    folded = name.lower()
    for row in await list_all() or []:
        username = str(row.get("username", ""))
        if username.lower() == folded:
            rows.setdefault(username, row)
    return list(rows.values())


def _sso_error_redirect(code: str) -> RedirectResponse:
    """Send a failed SSO navigation back to the login form with a fixed error code, never provider text."""
    response = RedirectResponse(f"/?sso_error={code}", status_code=302)
    response.delete_cookie(STATE_COOKIE_NAME, path=_STATE_COOKIE_PATH)
    return response


async def _audit(username: str, role: str, action: str, client_ip: str, user_agent: str) -> None:
    """Audit an SSO login; a broken audit table never breaks sign-in."""
    if not deps.db:
        return
    try:
        await deps.db.create_audit_log(
            username=username,
            role=role,
            action=action,
            endpoint="/api/oidc/callback",
            ip_address=client_ip,
            user_agent=user_agent,
        )
    except Exception:
        logger.warning("Failed to write audit log for an OIDC login")


@router.get("/api/oidc/login")
async def oidc_login(request: Request):
    """Start single sign-on: redirect to the provider with a signed state cookie."""
    cfg = deps.OIDC_CONFIG
    if not deps.oidc_active() or cfg is None:
        raise HTTPException(status_code=404, detail="Single sign-on is not configured")
    client_ip = deps.client_ip(request)
    if not deps._check_rate_limit(client_ip):
        return _sso_error_redirect("rate_limited")

    try:
        meta = await oidc.discover(cfg)
    except oidc.OIDCError as e:
        # Counted only on failure, so a shared address is never locked out by healthy SSO starts.
        deps._record_login_attempt(client_ip)
        logger.warning(f"OIDC discovery failed: {e}")
        return _sso_error_redirect("provider_unavailable")

    login_state = oidc.new_login_state()
    response = RedirectResponse(oidc.authorize_url(meta, cfg, login_state), status_code=302)
    response.set_cookie(
        key=STATE_COOKIE_NAME,
        value=oidc.sign_state(cfg.state_key, login_state["state"], login_state["nonce"], login_state["verifier"]),
        httponly=True,
        secure=deps._get_secure_cookies(request),
        samesite="lax",
        max_age=oidc.STATE_TTL_SECONDS,
        path=_STATE_COOKIE_PATH,
    )
    return response


@router.get("/api/oidc/callback")
async def oidc_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    state_cookie: str | None = Cookie(default=None, alias=STATE_COOKIE_NAME),
):
    """Finish single sign-on: check state, trade the code, then start a normal viewer session."""
    cfg = deps.OIDC_CONFIG
    if not deps.oidc_active() or cfg is None:
        raise HTTPException(status_code=404, detail="Single sign-on is not configured")
    client_ip = deps.client_ip(request)
    user_agent = request.headers.get("user-agent", "")[:500]
    if not deps._check_rate_limit(client_ip):
        return _sso_error_redirect("rate_limited")

    async def _refuse(code: str, who: str = "(oidc)") -> RedirectResponse:
        deps._record_login_attempt(client_ip)
        await _audit(who, "unknown", "login_failed", client_ip, user_agent)
        return _sso_error_redirect(code)

    if error:
        return await _refuse("cancelled")

    pending = oidc.verify_state(cfg.state_key, state_cookie)
    # Compared as bytes so non-ASCII input is refused, audited and counted instead of raising.
    if not pending or not code or not state or not secrets.compare_digest(state.encode(), pending["state"].encode()):
        return await _refuse("expired")

    try:
        meta = await oidc.discover(cfg)
        id_token = await oidc.exchange_code(meta, cfg, code, pending["verifier"])
        claims = oidc.validate_id_token(id_token, cfg.issuer, cfg, pending["nonce"])
        identity = oidc.identity_from_claims(claims, cfg)
        admin_groups = oidc.admin_groups_from_claims(claims, cfg)
    except oidc.OIDCError as e:
        logger.warning(f"OIDC login failed from {client_ip}: {e}")
        return await _refuse("invalid_token")

    try:
        user = await resolve_oidc_user(cfg, identity, admin_groups)
    except HTTPException as e:
        # The identity is an email address by default, so it stays out of the log.
        logger.warning("OIDC login refused for a configured identity")
        return await _refuse("disabled" if e.detail == "Account disabled" else "refused", identity)
    except Exception as e:
        # A database outage or a race between two first logins: back to the
        # login form like every other SSO failure, never a raw 500.
        logger.warning(f"OIDC login failed while resolving the account ({type(e).__name__})")
        return await _refuse("unavailable", identity)
    # Same rule as the password login: a viewer-only route never mints a master session.
    if deps._has_role(user.role, "admin") and request.headers.get("x-viewer-only", "").lower() == "true":
        return await _refuse("refused", identity)

    token = await deps._create_session(
        user.username,
        user.role,
        user.allowed_chat_ids,
        no_download=user.no_download,
        allowed_profile_ids=user.allowed_profile_ids,
        oidc_admin_groups=user.oidc_admin_groups,
    )
    # A group-granted master session ends at OIDC_GROUP_SESSION_HOURS, so its cookie does too.
    max_age = deps.AUTH_SESSION_SECONDS
    if user.oidc_admin_groups is not None:
        max_age = min(max_age, cfg.group_session_seconds)
    secure = deps._get_secure_cookies(request)
    response = RedirectResponse("/", status_code=302)
    response.set_cookie(
        key=deps.AUTH_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=max_age,
    )
    set_session_marker(response, secure, max_age)
    response.delete_cookie(STATE_COOKIE_NAME, path=_STATE_COOKIE_PATH)
    await _audit(user.username, user.role, "login_success", client_ip, user_agent)
    return response


def set_session_marker(response, secure: bool, max_age: int) -> None:
    """Mark this browser's session as single sign-on, so logout ends the provider's session too.

    The marker carries nothing secret and lives as long as the session cookie.
    """
    response.set_cookie(
        key=OIDC_SESSION_COOKIE_NAME,
        value="1",
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=max_age,
        path=_SESSION_MARKER_PATH,
    )


def clear_session_marker(response) -> None:
    """Drop the SSO marker an earlier SSO login left, so a non-SSO session's logout stays local."""
    response.delete_cookie(OIDC_SESSION_COOKIE_NAME, path=_SESSION_MARKER_PATH)


async def provider_logout_url() -> str | None:
    """Where to send the browser to end the provider's session, or None."""
    cfg = deps.OIDC_CONFIG
    if not deps.oidc_active() or cfg is None:
        return None
    try:
        meta = await oidc.discover(cfg)
    except oidc.OIDCError as e:
        logger.warning(f"OIDC discovery failed at logout: {e}")
        return None
    return oidc.end_session_url(meta, cfg)
