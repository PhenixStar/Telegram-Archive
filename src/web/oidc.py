"""OpenID Connect single sign-on for the viewer (authorization code flow with PKCE).

Pure protocol helpers: configuration, discovery, the signed login-state cookie,
the code exchange and the ID-token claim checks. The routes and the mapping of
an identity onto a viewer account live in ``routes_oidc.py``.

The ID token is read straight from the token endpoint over TLS, so its
signature is not verified (OpenID Connect Core 3.1.3.7 step 6 allows this);
every claim that binds it to this login (issuer, audience, expiry, nonce) is.
Tokens, codes and the client secret never reach a log line.
"""

import asyncio
import base64
import hashlib
import hmac
import http.client
import json
import math
import os
import secrets
import time
import urllib.error
import urllib.request
import weakref
from dataclasses import dataclass, field
from urllib.parse import quote_plus, urlencode, urlsplit

STATE_TTL_SECONDS = 600
_DISCOVERY_TTL_SECONDS = 3600
# After a failed discovery, logins fail fast for this long instead of each one
# holding a worker thread while the provider is down.
_DISCOVERY_RETRY_SECONDS = 30
_HTTP_TIMEOUT_SECONDS = 10.0
_CLOCK_SKEW_SECONDS = 60
_MAX_IDENTITY_LENGTH = 254
_DEFAULT_SCOPES = "openid email profile"
_DEFAULT_PROVIDER_NAME = "single sign-on"
_DEFAULT_GROUPS_CLAIM = "groups"
_DEFAULT_GROUP_SESSION_HOURS = 12.0
REQUIRED_ENV_VARS = ("OIDC_ISSUER", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_REDIRECT_URI")
# Set to their defaults by docker-compose on every deploy, so their presence
# alone does not mean the operator tried to configure OIDC.
_ALWAYS_SET_ENV_VARS = frozenset(
    {"OIDC_SCOPES", "OIDC_USERNAME_CLAIM", "OIDC_DEFAULT_ACCESS", "OIDC_GROUPS_CLAIM", "OIDC_GROUP_SESSION_HOURS"}
)
# Opaque provider ids: case is significant, so they are compared as sent.
CASE_SENSITIVE_CLAIMS = frozenset({"sub", "oid"})
_STATE_KEY_LABEL = b"oidc-state-v1"


class OIDCError(Exception):
    """A login that cannot be completed; the message is safe to show the operator."""


def _fold(value: str, lower: bool) -> str:
    return value.lower() if lower else value


def _csv(value: str, lower: bool = True) -> set[str]:
    return {_fold(item.strip(), lower) for item in value.split(",") if item.strip()}


def _pairs(value: str, lower: bool = True) -> dict[str, str]:
    """``identity=account`` pairs; identities folded like the claim, account names kept as written."""
    mapping: dict[str, str] = {}
    for item in value.split(","):
        identity, sep, username = item.partition("=")
        if sep and identity.strip() and username.strip():
            mapping[_fold(identity.strip(), lower)] = username.strip()
    return mapping


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _env_hours(name: str, default: float) -> float:
    """A positive, finite number of hours; anything else falls back to ``default``."""
    raw = os.getenv(name, "").strip()
    try:
        hours = float(raw) if raw else default
    except ValueError:
        return default
    return hours if math.isfinite(hours) and hours > 0 else default


@dataclass(frozen=True)
class OIDCConfig:
    issuer: str
    client_id: str
    client_secret: str
    redirect_uri: str
    scopes: str = _DEFAULT_SCOPES
    username_claim: str = "email"
    admin_users: frozenset[str] = field(default_factory=frozenset)
    user_map: dict[str, str] = field(default_factory=dict)
    default_access: str = "none"
    # Label of the login-page button ("Sign in with <provider_name>").
    provider_name: str = _DEFAULT_PROVIDER_NAME
    # Accept an email claim whose email_verified is absent (Cloudflare Access
    # never sends it). An explicit false is refused either way.
    allow_unverified_email: bool = False
    # Provider groups whose members get master (compared exactly, case-sensitive),
    # the claim that lists them, and how long a master session granted by a
    # group may last: the provider cannot be asked again, so this caps how long
    # an admin removed from the group keeps master.
    admin_groups: frozenset[str] = field(default_factory=frozenset)
    groups_claim: str = _DEFAULT_GROUPS_CLAIM
    group_session_hours: float = _DEFAULT_GROUP_SESSION_HOURS

    @classmethod
    def from_env(cls) -> OIDCConfig | None:
        """The configuration, or None unless issuer, client id/secret and redirect URI are all set."""
        issuer = os.getenv("OIDC_ISSUER", "").strip().rstrip("/")
        client_id = os.getenv("OIDC_CLIENT_ID", "").strip()
        client_secret = os.getenv("OIDC_CLIENT_SECRET", "").strip()
        redirect_uri = os.getenv("OIDC_REDIRECT_URI", "").strip()
        if not (issuer and client_id and client_secret and redirect_uri):
            return None
        username_claim = os.getenv("OIDC_USERNAME_CLAIM", "email").strip() or "email"
        fold = username_claim not in CASE_SENSITIVE_CLAIMS
        return cls(
            issuer=issuer,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scopes=os.getenv("OIDC_SCOPES", _DEFAULT_SCOPES).strip() or _DEFAULT_SCOPES,
            username_claim=username_claim,
            admin_users=frozenset(_csv(os.getenv("OIDC_ADMIN_USERS", ""), fold)),
            user_map=_pairs(os.getenv("OIDC_USER_MAP", ""), fold),
            default_access=os.getenv("OIDC_DEFAULT_ACCESS", "none").strip().lower(),
            provider_name=os.getenv("OIDC_PROVIDER_NAME", "").strip()[:64] or _DEFAULT_PROVIDER_NAME,
            allow_unverified_email=_env_flag("OIDC_ALLOW_UNVERIFIED_EMAIL"),
            admin_groups=frozenset(_csv(os.getenv("OIDC_ADMIN_GROUPS", ""), lower=False)),
            groups_claim=os.getenv("OIDC_GROUPS_CLAIM", "").strip() or _DEFAULT_GROUPS_CLAIM,
            group_session_hours=_env_hours("OIDC_GROUP_SESSION_HOURS", _DEFAULT_GROUP_SESSION_HOURS),
        )

    @property
    def state_key(self) -> str:
        """Key for the login-state cookie, derived so the raw client secret never signs anything we hand out."""
        return hmac.new(self.client_secret.encode(), _STATE_KEY_LABEL, hashlib.sha256).hexdigest()

    @property
    def group_session_seconds(self) -> int:
        """Lifetime of a master session granted by an admin group, in seconds."""
        return max(1, int(self.group_session_hours * 3600))


def missing_env_vars() -> list[str]:
    """Required OIDC_* variables that are unset, for the startup warning."""
    return [name for name in REQUIRED_ENV_VARS if not os.getenv(name, "").strip()]


def partially_configured() -> bool:
    """Some OIDC_* variable is set by the operator, ignoring the ones compose always sets."""
    return any(
        k.startswith("OIDC_") and k not in _ALWAYS_SET_ENV_VARS and v.strip() for k, v in os.environ.items()
    )


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def new_login_state() -> dict[str, str]:
    """Fresh state, nonce and PKCE verifier/challenge for one login attempt."""
    verifier = secrets.token_urlsafe(48)
    return {
        "state": secrets.token_urlsafe(24),
        "nonce": secrets.token_urlsafe(24),
        "verifier": verifier,
        "challenge": _b64e(hashlib.sha256(verifier.encode()).digest()),
    }


def sign_state(secret: str, state: str, nonce: str, verifier: str, now: float | None = None) -> str:
    """Cookie value carrying the login state, HMAC-signed so no server-side store is needed."""
    body = _b64e(
        json.dumps({"s": state, "n": nonce, "v": verifier, "e": int((now or time.time()) + STATE_TTL_SECONDS)}).encode()
    )
    mac = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return f"{body}.{_b64e(mac)}"


def verify_state(secret: str, cookie: str | None, now: float | None = None) -> dict[str, str] | None:
    """The state/nonce/verifier of a genuine, unexpired cookie, else None."""
    if not cookie or cookie.count(".") != 1:
        return None
    body, _, mac = cookie.partition(".")
    expected = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    try:
        if not hmac.compare_digest(_b64d(mac), expected):
            return None
        data = json.loads(_b64d(body))
        if int(data["e"]) < (now or time.time()):
            return None
        return {"state": str(data["s"]), "nonce": str(data["n"]), "verifier": str(data["v"])}
    except ValueError, KeyError, TypeError:
        return None


_discovery_cache: dict[str, tuple[float, dict]] = {}
_discovery_failed_at: dict[str, float] = {}
# One lock per event loop: concurrent cold logins share a single fetch.
_discovery_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Provider endpoints answer directly; a redirect could downgrade to http or point inside the network."""

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _require_https(url: object) -> str:
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise OIDCError("Single sign-on endpoints must use https")
    return url


def _http_json(request: urllib.request.Request) -> dict:
    """One blocking HTTPS round trip returning a JSON object (stdlib only, like upstream)."""
    _require_https(request.full_url)
    try:
        with _opener.open(request, timeout=_HTTP_TIMEOUT_SECONDS) as resp:  # noqa: S310 - scheme checked above
            body = json.loads(resp.read(1_000_000))
    except urllib.error.HTTPError as e:
        # The status is the operator's only clue (401 = wrong client
        # credentials or auth method); the body may echo request data, so it
        # is not repeated.
        raise OIDCError(f"Single sign-on provider request failed (HTTP {e.code})") from e
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        raise OIDCError("Single sign-on provider request failed") from e
    if not isinstance(body, dict):
        raise OIDCError("Single sign-on provider request failed")
    return body


def _cached_discovery(cfg: OIDCConfig) -> dict | None:
    cached = _discovery_cache.get(cfg.issuer)
    if cached and time.time() - cached[0] < _DISCOVERY_TTL_SECONDS:
        return cached[1]
    if time.time() - _discovery_failed_at.get(cfg.issuer, 0.0) < _DISCOVERY_RETRY_SECONDS:
        raise OIDCError("Single sign-on provider is unavailable, try again shortly")
    return None


async def discover(cfg: OIDCConfig) -> dict:
    """The provider's discovery document, cached for an hour; a failure is remembered for 30 seconds."""
    if (meta := _cached_discovery(cfg)) is not None:
        return meta
    lock = _discovery_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    async with lock:
        if (meta := _cached_discovery(cfg)) is not None:
            return meta
        try:
            meta = await _fetch_discovery(cfg)
        except OIDCError:
            _discovery_failed_at[cfg.issuer] = time.time()
            raise
    _discovery_failed_at.pop(cfg.issuer, None)
    _discovery_cache[cfg.issuer] = (time.time(), meta)
    return meta


async def _fetch_discovery(cfg: OIDCConfig) -> dict:
    meta = await asyncio.to_thread(_http_json, urllib.request.Request(f"{cfg.issuer}/.well-known/openid-configuration"))
    if not meta.get("authorization_endpoint") or not meta.get("token_endpoint"):
        raise OIDCError("Single sign-on provider returned an incomplete configuration")
    _require_https(meta["authorization_endpoint"])
    _require_https(meta["token_endpoint"])
    if str(meta.get("issuer", "")).rstrip("/") != cfg.issuer.rstrip("/"):
        raise OIDCError("Single sign-on provider issuer does not match OIDC_ISSUER")
    return meta


def authorize_url(meta: dict, cfg: OIDCConfig, login: dict[str, str]) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": cfg.client_id,
            "redirect_uri": cfg.redirect_uri,
            "scope": cfg.scopes,
            "state": login["state"],
            "nonce": login["nonce"],
            "code_challenge": login["challenge"],
            "code_challenge_method": "S256",
        }
    )
    sep = "&" if "?" in meta["authorization_endpoint"] else "?"
    return f"{meta['authorization_endpoint']}{sep}{query}"


def _uses_basic_auth(meta: dict) -> bool:
    """client_secret_basic unless the provider lists methods that leave out basic but include post.

    OpenID Connect Discovery makes client_secret_basic the default when
    token_endpoint_auth_methods_supported is absent.
    """
    methods = meta.get("token_endpoint_auth_methods_supported")
    if not isinstance(methods, list) or not methods:
        return True
    return "client_secret_basic" in methods or "client_secret_post" not in methods


async def exchange_code(meta: dict, cfg: OIDCConfig, code: str, verifier: str) -> str:
    """Trade the authorization code for the ID token."""
    fields = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": cfg.redirect_uri,
        "code_verifier": verifier,
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
    if _uses_basic_auth(meta):
        # RFC 6749 2.3.1: id and secret are form-urlencoded before being joined.
        pair = f"{quote_plus(cfg.client_id)}:{quote_plus(cfg.client_secret)}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        fields["client_id"] = cfg.client_id
        fields["client_secret"] = cfg.client_secret
    request = urllib.request.Request(meta["token_endpoint"], data=urlencode(fields).encode(), headers=headers)
    id_token = (await asyncio.to_thread(_http_json, request)).get("id_token")
    if not isinstance(id_token, str):
        raise OIDCError("Single sign-on provider returned no ID token")
    return id_token


def validate_id_token(
    id_token: str, issuer: str, cfg: OIDCConfig, nonce: str, now: float | None = None
) -> dict[str, object]:
    """The ID token's claims once issuer, audience, expiry and nonce check out."""
    parts = id_token.split(".")
    if len(parts) != 3:
        raise OIDCError("Malformed ID token")
    try:
        claims = json.loads(_b64d(parts[1]))
    except ValueError as e:
        raise OIDCError("Malformed ID token") from e
    if not isinstance(claims, dict):
        raise OIDCError("Malformed ID token")

    if str(claims.get("iss", "")).rstrip("/") != issuer.rstrip("/"):
        raise OIDCError("ID token issuer mismatch")
    aud = claims.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    if cfg.client_id not in audiences or (len(audiences) > 1 and claims.get("azp") != cfg.client_id):
        raise OIDCError("ID token audience mismatch")
    try:
        exp = float(claims["exp"])
    except (KeyError, TypeError, ValueError, OverflowError) as e:
        raise OIDCError("ID token has no valid expiry") from e
    if not math.isfinite(exp):
        raise OIDCError("ID token has no valid expiry")
    if exp < (now or time.time()) - _CLOCK_SKEW_SECONDS:
        raise OIDCError("ID token expired")
    if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(claims["nonce"].encode(), nonce.encode()):
        raise OIDCError("ID token nonce mismatch")
    return claims


def _email_verified(claims: dict[str, object], cfg: OIDCConfig) -> bool:
    """True only for an explicit ``email_verified: true``; absent counts only with OIDC_ALLOW_UNVERIFIED_EMAIL."""
    if "email_verified" not in claims:
        return cfg.allow_unverified_email
    value = claims["email_verified"]
    # Some providers send the boolean as a string.
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def identity_from_claims(claims: dict[str, object], cfg: OIDCConfig) -> str:
    """The username claim, or OIDCError when the provider did not send a usable one.

    Lowercased, except for opaque ids (``sub``, ``oid``) whose case is significant.
    An email identity needs ``email_verified: true``; a missing flag is accepted
    only with OIDC_ALLOW_UNVERIFIED_EMAIL (Cloudflare Access never sends it).
    """
    if cfg.username_claim == "email" and not _email_verified(claims, cfg):
        raise OIDCError("The provider has not verified this email address")
    value = claims.get(cfg.username_claim)
    if not isinstance(value, str) or not value.strip():
        raise OIDCError(f"ID token has no '{cfg.username_claim}' claim")
    identity = _fold(value.strip(), cfg.username_claim not in CASE_SENSITIVE_CLAIMS)
    if len(identity) > _MAX_IDENTITY_LENGTH or not identity.isprintable():
        raise OIDCError(f"ID token '{cfg.username_claim}' claim is not a usable username")
    return identity


def admin_groups_from_claims(claims: dict[str, object], cfg: OIDCConfig) -> frozenset[str]:
    """The OIDC_ADMIN_GROUPS this ID token's groups claim names (empty when none).

    The claim is a list of group names (Authentik, Keycloak) or a single name.
    Names are trimmed and compared exactly; anything that is not a string is ignored.
    """
    if not cfg.admin_groups:
        return frozenset()
    value = claims.get(cfg.groups_claim)
    names = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return frozenset(name.strip() for name in names if isinstance(name, str)) & cfg.admin_groups


def end_session_url(meta: dict, cfg: OIDCConfig) -> str | None:
    """The provider's logout URL that returns to the viewer, or None when it advertises none.

    RP-Initiated Logout 1.0: the viewer keeps no ID token, so client_id
    identifies it instead of id_token_hint. The way back is the viewer's root,
    taken from OIDC_REDIRECT_URI.
    """
    endpoint = meta.get("end_session_endpoint")
    if not isinstance(endpoint, str) or not endpoint.lower().startswith("https://"):
        return None
    parts = urlsplit(cfg.redirect_uri)
    base = parts.path.removesuffix("/api/oidc/callback").rstrip("/")
    back = f"{parts.scheme}://{parts.netloc}{base}/"
    query = urlencode({"client_id": cfg.client_id, "post_logout_redirect_uri": back})
    sep = "&" if "?" in endpoint else "?"
    return f"{endpoint}{sep}{query}"
