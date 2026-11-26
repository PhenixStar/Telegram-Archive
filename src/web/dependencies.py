"""Shared state, authentication, and dependency injection for the web viewer.

Contains connection managers, session handling, auth dependencies, and
module-level state variables that are initialised during app lifespan.
"""

import hashlib
import json
import logging
import os
import secrets
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from fastapi import Cookie, Depends, HTTPException, Request

from . import oidc

if TYPE_CHECKING:
    from ..config import Config
    from ..db import DatabaseAdapter

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level state (set via set_app_state during lifespan)
# ---------------------------------------------------------------------------

db: "DatabaseAdapter | None" = None
config: "Config | None" = None
manager: "ConnectionManager | None" = None
listener_mgr = None  # ListenerManager instance
push_manager = None  # PushNotificationManager instance
realtime_listener = None  # RealtimeListener instance
_media_root = None  # Path | None


def set_app_state(
    db_: "DatabaseAdapter",
    config_: "Config",
    manager_: "ConnectionManager",
    listener_mgr_,
    *,
    push_manager_=None,
    realtime_listener_=None,
    media_root_=None,
) -> None:
    """Called from main.py lifespan to inject shared state without circular imports."""
    global db, config, manager, listener_mgr, push_manager, realtime_listener, _media_root
    db = db_
    config = config_
    manager = manager_
    listener_mgr = listener_mgr_
    push_manager = push_manager_
    realtime_listener = realtime_listener_
    _media_root = media_root_


def set_push_manager(pm) -> None:
    """Update push manager reference after initialisation."""
    global push_manager
    push_manager = pm


def set_realtime_listener(rl) -> None:
    """Update realtime listener reference after initialisation."""
    global realtime_listener
    realtime_listener = rl


# ---------------------------------------------------------------------------
# WebSocket Connection Manager
# ---------------------------------------------------------------------------

from fastapi import WebSocket


class ConnectionManager:
    """Manages WebSocket connections for real-time updates."""

    _MAX_CONNECTIONS = 100
    _MAX_PER_IP = 5
    # A client only ever watches the chats it has open, so a socket asking for
    # thousands of subscriptions is either broken or hostile; without a cap it
    # grows this dict unboundedly and widens every broadcast fan-out.
    _MAX_SUBSCRIPTIONS_PER_SOCKET = 200

    def __init__(self):
        self.active_connections: dict[WebSocket, set[int]] = {}
        self._allowed_chats: dict[WebSocket, set[int] | None] = {}
        self._ip_counts: dict[str, int] = {}
        self._ws_ip: dict[WebSocket, str] = {}
        # Session token each socket was opened with, so revoking a session can
        # close its live channel instead of leaving it streaming updates.
        self._ws_session: dict[WebSocket, str] = {}

    @staticmethod
    def _get_client_ip(websocket: WebSocket) -> str:
        """Extract real client IP, checking proxy headers first.

        NOTE: Trusts X-Forwarded-For/CF-Connecting-IP unconditionally.
        Only effective when deployed behind a trusted reverse proxy (nginx, Cloudflare).
        """
        headers = dict(websocket.headers) if hasattr(websocket, "headers") else {}
        # Cloudflare
        ip = headers.get("cf-connecting-ip")
        if ip:
            return ip.strip()
        # Standard proxy header (take first IP in chain)
        forwarded = headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
        # Direct connection
        if websocket.client:
            return websocket.client.host
        return "unknown"

    async def connect(
        self, websocket: WebSocket, allowed_chat_ids: set[int] | None = None, session_token: str | None = None
    ) -> bool:
        """Accept a WebSocket connection. Returns False if caps exceeded."""
        if len(self.active_connections) >= self._MAX_CONNECTIONS:
            await websocket.close(code=4008, reason="Too many connections")
            return False
        ip = self._get_client_ip(websocket)
        if self._ip_counts.get(ip, 0) >= self._MAX_PER_IP:
            await websocket.close(code=4009, reason="Too many connections from this IP")
            return False
        await websocket.accept()
        self.active_connections[websocket] = set()
        self._allowed_chats[websocket] = allowed_chat_ids
        self._ip_counts[ip] = self._ip_counts.get(ip, 0) + 1
        self._ws_ip[websocket] = ip
        if session_token:
            self._ws_session[websocket] = session_token
        logger.info(f"WebSocket connected (ip={ip}). Total connections: {len(self.active_connections)}")
        return True

    def disconnect(self, websocket: WebSocket):
        self.active_connections.pop(websocket, None)
        self._allowed_chats.pop(websocket, None)
        self._ws_session.pop(websocket, None)
        ip = self._ws_ip.pop(websocket, None)
        if ip and ip in self._ip_counts:
            self._ip_counts[ip] = max(0, self._ip_counts[ip] - 1)
            if self._ip_counts[ip] == 0:
                del self._ip_counts[ip]
        logger.info(f"WebSocket disconnected. Total connections: {len(self.active_connections)}")

    async def close_sessions(self, session_tokens: set[str]) -> int:
        """Close every live socket opened with one of these (revoked) sessions."""
        doomed = [ws for ws, token in list(self._ws_session.items()) if token in session_tokens]
        for websocket in doomed:
            try:
                await websocket.close(code=4001, reason="Session revoked")
            except Exception:
                pass  # already gone; disconnect below still cleans up
            self.disconnect(websocket)
        return len(doomed)

    def subscribe(self, websocket: WebSocket, chat_id: int):
        """Subscribe a connection to updates for a specific chat."""
        if websocket in self.active_connections:
            allowed = self._allowed_chats.get(websocket)
            if allowed is not None and chat_id not in allowed:
                return
            subscribed = self.active_connections[websocket]
            if chat_id not in subscribed and len(subscribed) >= self._MAX_SUBSCRIPTIONS_PER_SOCKET:
                logger.warning("WebSocket subscription cap reached; ignoring subscribe for chat %s", chat_id)
                return
            subscribed.add(chat_id)

    def unsubscribe(self, websocket: WebSocket, chat_id: int):
        """Unsubscribe a connection from a specific chat."""
        if websocket in self.active_connections:
            self.active_connections[websocket].discard(chat_id)

    async def broadcast_to_chat(self, chat_id: int, message: dict):
        """Broadcast a message to all connections subscribed to a chat."""
        disconnected = []
        for websocket, subscribed_chats in self.active_connections.items():
            allowed = self._allowed_chats.get(websocket)
            if allowed is not None and chat_id not in allowed:
                continue
            if chat_id in subscribed_chats or not subscribed_chats:
                try:
                    await websocket.send_json(message)
                except Exception as e:
                    logger.warning(f"Failed to send to websocket: {e}")
                    disconnected.append(websocket)
        for ws in disconnected:
            self.disconnect(ws)

    async def broadcast_to_all(self, message: dict):
        """Broadcast a message to all connected clients."""
        disconnected = []
        for websocket in self.active_connections:
            try:
                await websocket.send_json(message)
            except Exception as e:
                logger.warning(f"Failed to send to websocket: {e}")
                disconnected.append(websocket)
        for ws in disconnected:
            self.disconnect(ws)


# ---------------------------------------------------------------------------
# Listener Manager
# ---------------------------------------------------------------------------

import asyncio


class ListenerManager:
    """Manages Telegram listener lifecycle based on viewer presence (LISTENER_MODE=auto).

    In viewer-only containers (no Telethon/listener module), reports config
    status without attempting to start the listener.
    """

    def __init__(self, cfg):
        self._config = cfg
        self._listener = None
        self._listener_task: asyncio.Task | None = None
        self._grace_task: asyncio.Task | None = None
        self._status = "stopped"
        self._lock = asyncio.Lock()
        try:
            from ..listener import TelegramListener  # noqa: F401
            self._listener_available = True
        except (ImportError, ModuleNotFoundError):
            self._listener_available = False

    @property
    def status(self) -> str:
        return self._status

    async def on_viewer_connect(self, viewer_count: int):
        if self._config.listener_mode != "auto":
            return
        if self._grace_task and not self._grace_task.done():
            self._grace_task.cancel()
            self._grace_task = None
            if self._status == "grace_period":
                self._status = "running"
                logger.info("[ListenerManager] Grace period cancelled - viewer reconnected")
            return
        if self._status == "stopped":
            await self._start()

    async def on_viewer_disconnect(self, viewer_count: int):
        if self._config.listener_mode != "auto":
            return
        if viewer_count == 0 and self._status == "running":
            self._status = "grace_period"
            grace = self._config.listener_grace_period
            logger.info(f"[ListenerManager] Last viewer disconnected, grace period: {grace}s")
            self._grace_task = asyncio.create_task(self._grace_then_stop(grace))

    async def _grace_then_stop(self, seconds: int):
        try:
            await asyncio.sleep(seconds)
            logger.info("[ListenerManager] Grace period expired, stopping listener")
            await self._stop()
        except asyncio.CancelledError:
            pass

    async def _start(self):
        if not self._listener_available:
            return
        async with self._lock:
            if self._status != "stopped":
                return
            self._status = "starting"
            try:
                from ..listener import TelegramListener
                self._listener = await TelegramListener.create(self._config)
                await self._listener.connect()
                self._listener_task = asyncio.create_task(self._run_listener())
                self._status = "running"
                logger.info("[ListenerManager] Listener started (auto mode)")
            except Exception:
                logger.exception("[ListenerManager] Failed to start listener")
                self._status = "stopped"

    async def _run_listener(self):
        try:
            await self._listener.run()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("[ListenerManager] Listener error")
        finally:
            self._status = "stopped"

    async def _stop(self):
        async with self._lock:
            if self._status not in ("running", "grace_period"):
                return
            self._status = "stopping"
            if self._listener_task and not self._listener_task.done():
                self._listener_task.cancel()
                try:
                    await asyncio.wait_for(self._listener_task, timeout=10)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
            if self._listener:
                try:
                    await self._listener.stop()
                except Exception:
                    pass
                self._listener = None
            self._status = "stopped"
            logger.info("[ListenerManager] Listener stopped")

    async def shutdown(self):
        if self._grace_task and not self._grace_task.done():
            self._grace_task.cancel()
        await self._stop()


# ---------------------------------------------------------------------------
# Authentication constants and state
# ---------------------------------------------------------------------------

SUPER_ADMIN_USERNAME = os.getenv("SUPER_ADMIN_USERNAME", "").strip()
SUPER_ADMIN_PASSWORD = os.getenv("SUPER_ADMIN_PASSWORD", "").strip()
VIEWER_USERNAME = os.getenv("VIEWER_USERNAME", "").strip()
VIEWER_PASSWORD = os.getenv("VIEWER_PASSWORD", "").strip()
_SA_USERNAME = SUPER_ADMIN_USERNAME or VIEWER_USERNAME
_SA_PASSWORD = SUPER_ADMIN_PASSWORD or VIEWER_PASSWORD
AUTH_ENABLED = bool(_SA_USERNAME and _SA_PASSWORD)
# Configurable so several archive instances (one per Telegram account) can sit
# behind one hostname without each login evicting the other's session cookie.
AUTH_COOKIE_NAME = os.getenv("VIEWER_COOKIE_NAME", "").strip() or "viewer_auth"

# Trusted proxy header authentication (v7.9.0)
# When AUTH_PROXY_HEADER is set, identity is forwarded by a trusted reverse
# proxy (Authelia, Authentik, Keycloak, etc.) via that request header.
AUTH_PROXY_HEADER = os.getenv("AUTH_PROXY_HEADER", "").strip()
AUTH_PROXY_ADMIN_USERS = {u.strip() for u in os.getenv("AUTH_PROXY_ADMIN_USERS", "").split(",") if u.strip()}
AUTH_PROXY_DEFAULT_ACCESS = os.getenv("AUTH_PROXY_DEFAULT_ACCESS", "none").strip().lower()
_PROXY_AUTH_ENABLED = bool(AUTH_PROXY_HEADER)

# OpenID Connect single sign-on: off unless OIDC_ISSUER, OIDC_CLIENT_ID,
# OIDC_CLIENT_SECRET and OIDC_REDIRECT_URI are all set. It mints the same
# session cookie a password login does, so it also needs a password login
# (AUTH_ENABLED); see oidc_active().
OIDC_CONFIG = oidc.OIDCConfig.from_env()

ROLE_HIERARCHY = {"super_admin": 4, "master": 3, "admin": 2, "viewer": 1, "token": 0}


def _has_role(user_role: str, required_role: str) -> bool:
    """Check if user_role meets or exceeds required_role in the hierarchy."""
    return ROLE_HIERARCHY.get(user_role, 0) >= ROLE_HIERARCHY.get(required_role, 0)


AUTH_SESSION_DAYS = int(os.getenv("AUTH_SESSION_DAYS", "30"))
AUTH_SESSION_SECONDS = AUTH_SESSION_DAYS * 24 * 60 * 60
_MAX_SESSIONS_PER_USER = 10
_SESSION_CLEANUP_INTERVAL = 900  # 15 minutes
# A cached session is checked against viewer_sessions again once this old, so a
# session ended by another viewer process (or the end-all admin action run there)
# stops working here too.
_SESSION_REVALIDATE_SECONDS = 60
# After a failed re-check the next one waits this long, so a database outage costs
# one read per session every few seconds, not one per request.
_SESSION_REVALIDATE_RETRY_SECONDS = 10
_LOGIN_RATE_LIMIT = 15
_LOGIN_RATE_WINDOW = 300

if AUTH_ENABLED:
    logger.info(f"Authentication ENABLED (Super Admin: {_SA_USERNAME}, Session: {AUTH_SESSION_DAYS} days)")
elif _PROXY_AUTH_ENABLED:
    logger.info(f"Trusted proxy authentication is ENABLED (Header: {AUTH_PROXY_HEADER})")
else:
    logger.info("Authentication DISABLED (no SUPER_ADMIN_USERNAME/VIEWER_USERNAME set)")

if OIDC_CONFIG and AUTH_ENABLED:
    logger.info(f"OpenID Connect single sign-on is ENABLED (Issuer: {OIDC_CONFIG.issuer})")
elif OIDC_CONFIG:
    logger.warning("OIDC_* is set but single sign-on is OFF: it needs a password login (VIEWER_USERNAME/PASSWORD)")
elif oidc.partially_configured():
    logger.warning(
        f"OIDC_* is set but incomplete, single sign-on is OFF; missing: {', '.join(oidc.missing_env_vars())}"
    )


def oidc_active() -> bool:
    """Single sign-on is served only when configured and a password login exists."""
    return OIDC_CONFIG is not None and AUTH_ENABLED


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class UserContext:
    username: str
    role: str
    allowed_chat_ids: set[int] | None = None
    no_download: bool = False
    allowed_profile_ids: list[str] | None = None
    # Set when single sign-on granted master through OIDC_ADMIN_GROUPS: the groups that did,
    # and when that single sign-on happened (an account hand-off carries both).
    oidc_admin_groups: frozenset[str] | None = None
    oidc_signed_in_at: float | None = None


@dataclass
class SessionData:
    username: str
    role: str
    allowed_chat_ids: set[int] | None = None
    allowed_profile_ids: list[str] | None = None
    no_download: bool = False
    source_token_id: int | None = None
    created_at: float = field(default_factory=time.time)
    last_accessed: float = field(default_factory=time.time)
    validated_at: float = field(default_factory=time.time)  # last time its database row was seen
    # The OIDC_ADMIN_GROUPS that granted this master session, or None when it
    # was not granted by a group. Kept in memory only (viewer_sessions has no
    # column for it): a row reloaded after a restart has none, so a master
    # session backed by nothing but a group is ended and its holder signs in again.
    oidc_admin_groups: frozenset[str] | None = None
    # When the single sign-on that granted the group happened, for a session an
    # account hand-off opened; None means this session's own created_at. The
    # OIDC_GROUP_SESSION_HOURS limit counts from it, so switching archives never
    # extends a group-granted master session.
    oidc_signed_in_at: float | None = None


_sessions: dict[str, SessionData] = {}
_login_attempts: dict[str, list[float]] = {}


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


def _hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 600_000).hex()


def _verify_password(password: str, salt: str, password_hash: str) -> bool:
    return secrets.compare_digest(_hash_password(password, salt), password_hash)


def client_ip(request: Request) -> str:
    """Client address for rate limiting and audit.

    Proxy headers are trusted only when the direct peer is a private or local
    address (the router, host nginx or cloudflared); a public peer is taken as is.
    """
    direct_ip = request.client.host if request.client else "unknown"
    trusted = direct_ip.startswith(("172.", "10.", "192.168.", "127.")) or direct_ip in ("::1", "localhost")
    if not trusted:
        return direct_ip
    return (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or request.headers.get("x-real-ip", "")
        or direct_ip
    )


def _check_rate_limit(ip: str) -> bool:
    """Returns True if the request is within rate limits."""
    now = time.time()
    attempts = _login_attempts.get(ip, [])
    attempts = [t for t in attempts if now - t < _LOGIN_RATE_WINDOW]
    _login_attempts[ip] = attempts
    return len(attempts) < _LOGIN_RATE_LIMIT


def _record_login_attempt(ip: str) -> None:
    _login_attempts.setdefault(ip, []).append(time.time())


async def _create_session(
    username: str,
    role: str,
    allowed_chat_ids: set[int] | None = None,
    no_download: bool = False,
    source_token_id: int | None = None,
    allowed_profile_ids: list[str] | None = None,
    oidc_admin_groups: frozenset[str] | None = None,
    oidc_signed_in_at: float | None = None,
) -> str:
    """Create a new session, evicting oldest if user exceeds max sessions."""
    user_sessions = [(k, v) for k, v in _sessions.items() if v.username == username]
    if len(user_sessions) >= _MAX_SESSIONS_PER_USER:
        user_sessions.sort(key=lambda x: x[1].created_at)
        for token, _ in user_sessions[: len(user_sessions) - _MAX_SESSIONS_PER_USER + 1]:
            _sessions.pop(token, None)
            if db:
                try:
                    await db.delete_session(token)
                except Exception:
                    pass

    now = time.time()
    token = secrets.token_urlsafe(32)
    _sessions[token] = SessionData(
        username=username,
        role=role,
        allowed_chat_ids=allowed_chat_ids,
        allowed_profile_ids=allowed_profile_ids,
        no_download=no_download,
        source_token_id=source_token_id,
        created_at=now,
        last_accessed=now,
        oidc_admin_groups=oidc_admin_groups,
        oidc_signed_in_at=oidc_signed_in_at,
    )

    if db:
        try:
            chat_ids_json = json.dumps(list(allowed_chat_ids)) if allowed_chat_ids is not None else None
            await db.save_session(
                token=token,
                username=username,
                role=role,
                allowed_chat_ids=chat_ids_json,
                created_at=now,
                last_accessed=now,
                no_download=1 if no_download else 0,
                source_token_id=source_token_id,
                allowed_profile_ids=json.dumps(allowed_profile_ids) if allowed_profile_ids is not None else None,
            )
        except Exception as e:
            logger.warning(f"Failed to persist session to database: {e}")

    return token


async def _invalidate_user_sessions(username: str) -> None:
    """Remove all sessions for a given username."""
    to_remove = [k for k, v in _sessions.items() if v.username == username]
    for k in to_remove:
        _sessions.pop(k, None)
    if manager is not None and to_remove:
        await manager.close_sessions(set(to_remove))
    if db:
        try:
            await db.delete_user_sessions(username)
        except Exception as e:
            logger.warning(f"Failed to delete DB sessions for {username}: {e}")


async def _invalidate_token_sessions(token_id: int) -> None:
    """Remove all sessions created from a specific share token."""
    to_remove = [k for k, v in _sessions.items() if v.source_token_id == token_id]
    for k in to_remove:
        _sessions.pop(k, None)
    if manager is not None and to_remove:
        await manager.close_sessions(set(to_remove))
    if db:
        try:
            await db.delete_sessions_by_source_token_id(token_id)
        except Exception as e:
            logger.warning(f"Failed to delete token sessions for token_id={token_id}: {e}")


def _get_secure_cookies(request: Request) -> bool:
    secure_env = os.getenv("SECURE_COOKIES", "").strip().lower()
    if secure_env == "true":
        return True
    if secure_env == "false":
        return False
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    return forwarded_proto == "https" or str(request.url.scheme) == "https"


def session_from_row(row: dict) -> SessionData | None:
    """Rebuild a persisted session; None (deny) when its scoping is unreadable.

    Both chat and account (profile) restrictions are restored, so a viewer
    restart can never widen what a session may see.
    """
    def _json(field: str):
        raw = row.get(field)
        if not raw:
            return None
        return json.loads(raw)

    try:
        chat_ids = _json("allowed_chat_ids")
        profile_ids = _json("allowed_profile_ids")
    except (json.JSONDecodeError, TypeError):
        logger.warning("Session with corrupted scoping (role=%s); denying access", row.get("role"))
        return None
    return SessionData(
        username=row["username"],
        role=row["role"],
        allowed_chat_ids=set(chat_ids) if chat_ids is not None else None,
        allowed_profile_ids=list(profile_ids) if profile_ids is not None else None,
        no_download=bool(row.get("no_download", 0)),
        source_token_id=row.get("source_token_id"),
        created_at=row["created_at"],
        last_accessed=row["last_accessed"],
    )


async def _drop_cached_sessions(tokens) -> None:
    """Forget cached sessions whose database rows are gone, and close their sockets."""
    tokens = set(tokens)
    for token in tokens:
        _sessions.pop(token, None)
    if manager is not None and tokens:
        await manager.close_sessions(tokens)


async def _revalidate_cached_session(auth_cookie: str, session: SessionData) -> SessionData | None:
    """Return the cached session, or None once its database row is gone.

    The cache is per process; another viewer on the same database deletes rows
    this process still holds, so an entry older than _SESSION_REVALIDATE_SECONDS
    is re-read. A missing row always means ended, including a login whose row
    write failed: writing it back later would revive a session that an end-all
    elsewhere already ended. A database error keeps the session and retries
    after _SESSION_REVALIDATE_RETRY_SECONDS.
    """
    now = time.time()
    if not db or now - session.validated_at < _SESSION_REVALIDATE_SECONDS:
        return session
    try:
        row = await db.get_session(auth_cookie)
    except Exception as e:
        logger.warning(f"Session revalidation failed ({type(e).__name__}); keeping the cached session")
        session.validated_at = now - _SESSION_REVALIDATE_SECONDS + _SESSION_REVALIDATE_RETRY_SECONDS
        return session
    if row is None:
        await _drop_cached_sessions((auth_cookie,))
        return None
    session.validated_at = now
    return session


async def _revalidate_all_cached_sessions() -> None:
    """Sweep twin of _revalidate_cached_session for sessions that make no requests.

    A browser holding only a WebSocket never passes through _resolve_session, so
    the periodic sweep checks every stale entry against one read of the table
    and closes the sockets of those whose rows are gone.
    """
    # A browser holding only a WebSocket must lose a group-granted master
    # session at its time limit too, not only at its next request.
    for token, session in list(_sessions.items()):
        if session.oidc_admin_groups is not None:
            await _end_unconfigured_master(token, session)
    if not db:
        return
    cutoff = time.time() - _SESSION_REVALIDATE_SECONDS
    stale = {token: s for token, s in _sessions.items() if s.validated_at < cutoff}
    if not stale:
        return
    try:
        live = {row["token"] for row in await db.load_all_sessions()}
    except Exception as e:
        logger.warning(f"Session revalidation sweep failed ({type(e).__name__})")
        return
    now = time.time()
    gone = []
    for token, session in stale.items():
        if _sessions.get(token) is not session:
            continue  # replaced or removed while the table was read
        if token in live:
            session.validated_at = now
        else:
            gone.append(token)
    await _drop_cached_sessions(gone)
    if gone:
        logger.info(f"Dropped {len(gone)} cached sessions whose database rows are gone")


def group_signed_in_at(session: SessionData) -> float:
    """When the single sign-on behind a group-granted master session happened."""
    return session.oidc_signed_in_at if session.oidc_signed_in_at is not None else session.created_at


def _group_master_backed(session: SessionData) -> bool:
    """Whether a master session granted by an admin group may go on.

    Only while a group that granted it is still in OIDC_ADMIN_GROUPS, and for
    at most OIDC_GROUP_SESSION_HOURS from the single sign-on that granted it
    (also across account hand-offs): the provider is not asked again, so the
    limit is how long an admin removed from the group keeps master.
    """
    cfg = OIDC_CONFIG
    if cfg is None or not session.oidc_admin_groups or not (session.oidc_admin_groups & cfg.admin_groups):
        return False
    return time.time() - group_signed_in_at(session) <= cfg.group_session_seconds


def _is_configured_master(username: str) -> bool:
    """Whether the current config still backs a stored ``master`` session for ``username``.

    Backed: the env login names (legacy master rows), trusted-proxy admins (an
    account hand-off stores their master session) and OIDC admins.
    """
    if username in {VIEWER_USERNAME, SUPER_ADMIN_USERNAME} or username in AUTH_PROXY_ADMIN_USERS:
        return True
    return OIDC_CONFIG is not None and username in OIDC_CONFIG.admin_users


async def _end_unconfigured_master(auth_cookie: str, session: SessionData | None) -> SessionData | None:
    """The session, or None after ending it when it is a master session the config no longer backs.

    A master session is stored with its role, so taking an identity out of
    OIDC_ADMIN_USERS would otherwise leave its browsers master until the
    session expires. Applied only while OIDC is configured, so viewers that do
    not use single sign-on keep today's session handling exactly. Other roles
    are untouched: viewer and admin rights are re-read from their accounts.
    A session granted by an admin group is judged by its groups and its time
    limit alone (``_group_master_backed``), never by its name.
    """
    if OIDC_CONFIG is None or session is None or session.role != "master":
        return session
    if session.oidc_admin_groups is not None:
        if _group_master_backed(session):
            return session
    elif _is_configured_master(session.username):
        return session
    _sessions.pop(auth_cookie, None)
    if db:
        try:
            await db.delete_session(auth_cookie)
        except Exception as e:
            logger.warning(f"Failed to delete an unbacked master session ({type(e).__name__})")
    if manager is not None:
        await manager.close_sessions({auth_cookie})
    if session.oidc_admin_groups is not None:
        logger.info("Ended a master session granted by an admin group (group removed or time limit reached)")
    else:
        logger.info("Ended a master session whose identity is no longer configured as an admin")
    return None


async def _resolve_session(auth_cookie: str) -> SessionData | None:
    """Look up session from in-memory cache, falling back to DB if needed."""
    session = _sessions.get(auth_cookie)
    if session:
        return await _end_unconfigured_master(auth_cookie, await _revalidate_cached_session(auth_cookie, session))

    if not db:
        return None

    try:
        row = await db.get_session(auth_cookie)
    except Exception:
        return None

    if not row or time.time() - row["created_at"] > AUTH_SESSION_SECONDS:
        return None

    session = session_from_row(row)
    if session is None:
        return None
    _sessions[auth_cookie] = session
    return await _end_unconfigured_master(auth_cookie, session)


# ---------------------------------------------------------------------------
# FastAPI dependencies
# ---------------------------------------------------------------------------


async def _resolve_proxy_user(
    proxy_username: str,
    admin_users: Collection[str] | None = None,
    default_access: str | None = None,
    created_by: str = "proxy-auth",
) -> UserContext:
    """Resolve a trusted proxy-authenticated user to a UserContext.

    Admin users (in AUTH_PROXY_ADMIN_USERS) get master role with full access.
    Other users are auto-created as viewer accounts with access determined by
    AUTH_PROXY_DEFAULT_ACCESS (none = no chats until admin grants, all = full access).
    OIDC logins pass their own admin list, default access and created_by.
    """
    if admin_users is None:
        admin_users = AUTH_PROXY_ADMIN_USERS
    if default_access is None:
        default_access = AUTH_PROXY_DEFAULT_ACCESS
    if proxy_username in admin_users:
        return UserContext(username=proxy_username, role="master", allowed_chat_ids=None)

    # Look up or auto-create viewer account
    if db:
        viewer = await db.get_viewer_by_username(proxy_username)
        if viewer:
            if not viewer["is_active"]:
                raise HTTPException(status_code=403, detail="Account disabled")
            allowed = None
            if viewer["allowed_chat_ids"]:
                try:
                    allowed = set(json.loads(viewer["allowed_chat_ids"]))
                except (json.JSONDecodeError, TypeError):
                    allowed = set()
            return UserContext(
                username=proxy_username,
                role="viewer",
                allowed_chat_ids=allowed,
                no_download=bool(viewer.get("no_download", 0)),
            )

        # Auto-create with configured default access
        allowed_json = None  # None = all chats
        if default_access != "all":
            allowed_json = "[]"  # Empty = no chats until admin grants access
        await db.create_viewer_account(
            username=proxy_username,
            password_hash="",
            salt="proxy-auth",
            allowed_chat_ids=allowed_json,
            created_by=created_by,
            is_active=1,
        )
        if created_by == "proxy-auth":
            logger.info(f"Auto-created proxy-authenticated viewer account: {proxy_username}")
        else:
            # An OIDC identity is an email address by default: keep it out of logs.
            logger.info(f"Auto-created {created_by} viewer account")

        allowed_set: set[int] | None = None if default_access == "all" else set()
        return UserContext(username=proxy_username, role="viewer", allowed_chat_ids=allowed_set)

    # No DB — proxy admin users are the only ones that work without DB
    raise HTTPException(status_code=503, detail="Database required for proxy authentication")


async def require_auth(
    request: Request, auth_cookie: str | None = Cookie(default=None, alias=AUTH_COOKIE_NAME)
) -> UserContext:
    """Dependency that enforces session-based auth. Returns UserContext."""
    if not AUTH_ENABLED and not _PROXY_AUTH_ENABLED:
        return UserContext(username="anonymous", role="master", allowed_chat_ids=None)

    # Trusted proxy header authentication (v7.9.0)
    if _PROXY_AUTH_ENABLED:
        proxy_user = request.headers.get(AUTH_PROXY_HEADER, "").strip()
        if proxy_user:
            return await _resolve_proxy_user(proxy_user)

    if not AUTH_ENABLED:
        raise HTTPException(status_code=401, detail="Unauthorized")

    if not auth_cookie:
        raise HTTPException(status_code=401, detail="Unauthorized")

    session = await _resolve_session(auth_cookie)
    if not session:
        raise HTTPException(status_code=401, detail="Unauthorized")

    if time.time() - session.created_at > AUTH_SESSION_SECONDS:
        _sessions.pop(auth_cookie, None)
        raise HTTPException(status_code=401, detail="Session expired")

    session.last_accessed = time.time()
    return UserContext(
        username=session.username,
        role=session.role,
        allowed_chat_ids=session.allowed_chat_ids,
        allowed_profile_ids=session.allowed_profile_ids,
        no_download=session.no_download,
        oidc_admin_groups=session.oidc_admin_groups,
        oidc_signed_in_at=group_signed_in_at(session) if session.oidc_admin_groups is not None else None,
    )


def require_master(request: Request, user: UserContext = Depends(require_auth)) -> UserContext:
    """Dependency that requires master-level role (admin, master, or super_admin)."""
    if not _has_role(user.role, "admin"):
        raise HTTPException(status_code=403, detail="Admin access required")
    if request.headers.get("x-viewer-only", "").lower() == "true":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def require_super_admin(user: UserContext = Depends(require_auth)) -> UserContext:
    """Dependency that requires super_admin role exclusively."""
    if not _has_role(user.role, "super_admin"):
        raise HTTPException(status_code=403, detail="Super admin access required")
    return user


def get_user_chat_ids(user: UserContext) -> set[int] | None:
    """Get the effective chat IDs a user can access.

    Returns None if the user can see all chats (no restriction).
    """
    master_filter = config.display_chat_ids or None

    if user.role == "master":
        return master_filter

    if user.allowed_chat_ids is None:
        return master_filter
    if master_filter is None:
        return user.allowed_chat_ids
    return user.allowed_chat_ids & master_filter
