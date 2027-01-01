"""The JWTs Reli mints, the allowlist that decides who gets one, revocation, and shared sign-in helpers.

Identity is the Google account: a token's ``sub`` is Google's ``sub`` and its ``email`` is the
allowlisted address — checked against ``ALLOWED_EMAILS``, and against ``ALLOWED_SUBJECTS`` when
that setting is configured. The graph has no users table — v4 has one ``#User`` Thing and nothing to
attach a second identity to — so the identity lives in the token, in the authorization code that
carries it between the callback and ``POST /oauth/token``, and in ``mcp_users``, which a live
refresh token names by ``user_id`` (#1825).

The ``/api/auth`` sign-in routes and Google's callback live in :mod:`backend.web_sign_in`, and the
MCP OAuth 2.1 authorization server lives in :mod:`backend.mcp_oauth`. Both learn who signed in
through :func:`google_identity`, and every ``__Host-`` cookie is set and deleted through
:func:`set_host_cookie` and :func:`delete_host_cookie`.

The web session is the ``__Host-reli_session`` cookie: an ``aud="web"`` JWT the middleware in
:mod:`backend.web_view_auth` decodes on every ``/api`` request, read through :func:`web_session` so
the middleware and ``GET /api/auth/me`` cannot disagree about it. Logout deletes the cookie and
records the token's ``jti`` in ``revoked_tokens`` until the token expires through :func:`revoke`,
so a copy kept elsewhere dies with the session (#1699); :func:`is_revoked` is that list's one
reading, for ``/api`` and ``/mcp`` alike, and for an MCP access token it also asks whether the
refresh family the token names is still live (#1808).

:func:`admit` is the one statement of when a JWT admits a request at all: the session cookie, the
``/mcp`` bearer check and the rate limiter's keying all call it, so a new admission condition
reaches all three at once.
"""

from __future__ import annotations

import logging
import reprlib
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response
from starlette.types import Scope

from . import google_login
from .config import settings
from .db_engine import open_session as open_db_session
from .oauth_state import (
    cleanup_and_get,
    cleanup_and_store,
    refresh_family_is_live,
    revoked_tokens,
)

logger = logging.getLogger(__name__)

JWT_ALGORITHM = "HS256"
MCP_AUDIENCE = "mcp"
WEB_AUDIENCE = "web"
WEB_JWT_EXPIRY_SECONDS = 60 * 60 * 24 * 7
# Revoking a refresh-token family ends its access tokens on their next request, through
# ``is_revoked``; the hour bounds a token whose family is still live. The connector refreshes
# transparently, so the user never sees the turnover.
MCP_JWT_EXPIRY_SECONDS = 60 * 60
_EXPIRY_SECONDS_BY_AUDIENCE = {WEB_AUDIENCE: WEB_JWT_EXPIRY_SECONDS, MCP_AUDIENCE: MCP_JWT_EXPIRY_SECONDS}
# The ``__Host-`` prefix has the browser refuse the cookie unless it arrives ``Secure``, with
# ``Path=/`` and no ``Domain`` — the contract :func:`set_host_cookie` meets.
SESSION_COOKIE = "__Host-reli_session"
# Binds an MCP sign-in to the browser that approved it on the consent page (#1701): the callback
# honours an MCP state only alongside this cookie naming it. Same ``__Host-`` contract as above.
MCP_FLOW_COOKIE = "__Host-reli_mcp_flow"
# The web sign-in's counterpart (#1810): set when the view starts a sign-in, so a callback link
# built from someone else's state cannot sign this browser in as them.
WEB_FLOW_COOKIE = "__Host-reli_web_flow"
# The most of a caller-supplied value a log line quotes: enough to recognise it, never the volume a
# caller with no credential chooses (#1716).
MAX_LOGGED_CHARS = 200

#: Every setting the Google sign-in needs; an empty one — or a ``SECRET_KEY`` too short to sign
#: with — closes the sign-in with a 501 naming it.
SIGN_IN_SETTINGS: tuple[str, ...] = (
    "SECRET_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_AUTH_REDIRECT_URI",
    "ALLOWED_EMAILS",
)

INVITE_ONLY = (
    "This Reli is invite-only: sign in with the Google account listed in ALLOWED_EMAILS, "
    "and in ALLOWED_SUBJECTS when it is set, on the deploy."
)
ACCOUNT_NOT_ALLOWED = "Account is not allowed: " + INVITE_ONLY
NOT_SIGNED_IN = "Not signed in: sign in with Google at /."
_SESSION_EXPIRED = "Session expired: sign in with Google at / again."
_SESSION_INVALID = "Invalid session: sign in with Google at / again."
_SESSION_REVOKED = "Session revoked: sign in with Google at / again."
AT_CAPACITY = "Server is at capacity; try again later"
_CROSS_ORIGIN = "Refused: this request did not come from Reli's own page."

# How a log line quotes a caller-supplied value. Cuts the escaped text, not the value: one
# character can escape to ten.
log_repr = reprlib.Repr()
log_repr.maxstring = MAX_LOGGED_CHARS


def base_url() -> str:
    """The issuer and the base of every absolute URL the authorization server hands out.

    ``RELI_BASE_URL`` when set, else the scheme and host of ``GOOGLE_AUTH_REDIRECT_URI``, else
    ``""`` — which callers treat as "relative".
    """
    if settings.RELI_BASE_URL:
        return settings.RELI_BASE_URL.rstrip("/")
    parts = urlsplit(settings.GOOGLE_AUTH_REDIRECT_URI)
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    return ""


def is_same_origin(request: Request) -> bool:
    """Whether the request came from a page Reli served.

    A browser sends ``Origin`` on every POST, same-origin included, and never lets script override
    it, so it tells Reli's own page apart from any other — a sibling subdomain included, which the
    session cookie's ``SameSite=Lax`` treats as the same site and lets through (#1698).
    """
    expected = base_url()
    return bool(expected) and request.headers.get("origin") == expected


def require_same_origin(request: Request) -> None:
    """Refuse a cookie-authenticated write a page other than Reli's own sent."""
    if not is_same_origin(request):
        raise HTTPException(status_code=403, detail=_CROSS_ORIGIN)


def _sign_in_setting_present(name: str) -> bool:
    if name == "SECRET_KEY":
        return settings.secret_key_configured
    return bool(getattr(settings, name))


def missing_sign_in_settings() -> list[str]:
    """The names in ``SIGN_IN_SETTINGS`` that are empty, read per call so a value set later is seen.

    ``SECRET_KEY`` is also missing when it is shorter than ``MIN_SECRET_KEY_BYTES``: a key that
    short signs brute-forceable tokens, so it closes the sign-in as an empty one does (#1534).
    """
    return [name for name in SIGN_IN_SETTINGS if not _sign_in_setting_present(name)]


def not_configured_detail(missing: list[str]) -> str:
    """The one sentence every 501 uses. The names are not secrets: this repository is public."""
    return (
        f"Google sign-in is not configured on this deploy: a human sets {', '.join(missing)} "
        "(CLAUDE.md, Google sign-in)."
    )


def is_allowed(subject: str, email: str) -> bool:
    """Whether the Google account (*subject*, *email*) is on the deploy's allowlist.

    An email address can change hands while Google's ``sub`` is never reused, so when
    ``ALLOWED_SUBJECTS`` is set both must match; when it is empty, ``ALLOWED_EMAILS`` decides alone.
    """
    subjects = settings.allowed_subjects
    return email.lower() in settings.allowed_emails and (not subjects or subject in subjects)


def create_jwt(subject: str, email: str, audience: str, family_id: str | None = None) -> str:
    """A token for *subject*, only for *audience*, good for ``MCP_JWT_EXPIRY_SECONDS`` or
    ``WEB_JWT_EXPIRY_SECONDS`` as *audience* says, issued by this deploy's ``base_url()`` and named
    by the ``jti`` that :func:`is_revoked` looks up.

    An MCP access token carries its family as ``fid``, which :func:`is_revoked` checks is still
    live.
    """
    issued_at = int(datetime.now(UTC).timestamp())
    claims = {
        "iss": base_url(),
        "sub": subject,
        "email": email,
        "aud": audience,
        "iat": issued_at,
        "exp": issued_at + _EXPIRY_SECONDS_BY_AUDIENCE[audience],
        "jti": str(uuid.uuid4()),
    }
    if family_id is not None:
        claims["fid"] = family_id
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=JWT_ALGORITHM)


def decode_jwt(token: str, audience: str) -> dict[str, Any]:
    """The claims of a token this Reli minted for *audience*.

    ``iss`` is checked against ``base_url()`` so that another deploy sharing ``SECRET_KEY`` — staging
    beside production — cannot mint a token this one accepts (#1697).

    Raises:
        jwt.ExpiredSignatureError: The token is past its ``exp``.
        jwt.InvalidTokenError: Anything else — wrong signature, audience or issuer, missing claims.
    """
    claims: dict[str, Any] = jwt.decode(
        token,
        settings.SECRET_KEY,
        algorithms=[JWT_ALGORITHM],
        audience=audience,
        issuer=base_url(),
        options={"require": ["exp", "aud", "iss", "sub", "jti"]},
    )
    return claims


def is_revoked(claims: dict[str, Any]) -> bool:
    """Whether logout ended the token *claims* were decoded from, or, for an MCP access token that
    names a family, that family is gone: revoked on reuse, on an allowlist failure, by the manual
    ``DELETE`` in CLAUDE.md, or past its deadline (#1808). Every MCP access token now names a
    family; one without ``fid`` predates #1977, is admitted, and expires within its hour.
    """
    with open_db_session() as session:
        if cleanup_and_get(session, revoked_tokens, str(claims["jti"])) is not None:
            return True
        if claims.get("aud") != MCP_AUDIENCE:
            return False
        family_id = claims.get("fid")
        return family_id is not None and not refresh_family_is_live(session, str(family_id))


def revoke(claims: dict[str, Any]) -> None:
    """Put the token *claims* were decoded from on the revocation list until its own ``exp``.

    Raises:
        StoreFullError: ``revoked_tokens`` holds ``MAX_ENTRIES`` live rows.
    """
    with open_db_session() as session:
        cleanup_and_store(
            session, revoked_tokens, str(claims["jti"]), {"expires_at": datetime.fromtimestamp(claims["exp"], UTC)}
        )


class Refusal(StrEnum):
    """Why :func:`admit` refused a credential; each caller turns it into its own remedy."""

    CLOSED = "closed"
    EXPIRED = "expired"
    INVALID = "invalid"
    NOT_ALLOWED = "not_allowed"
    REVOKED = "revoked"


class CredentialRefused(Exception):
    def __init__(self, reason: Refusal) -> None:
        super().__init__(reason)
        self.reason = reason


def admit(token: str, audience: str) -> dict[str, Any]:
    """The claims of *token* when it admits a request for *audience* — the one statement of that rule.

    A credential admits a request when ``SECRET_KEY`` is configured, the JWT decodes for *audience*
    and this deploy's issuer, its account is still allowed by ``ALLOWED_EMAILS`` (and
    ``ALLOWED_SUBJECTS`` when set) (#1693) and logout has not revoked its ``jti`` (#1699). The
    session cookie, the ``/mcp`` bearer check and the rate limiter's keying all ask this function,
    so a new condition reaches all three at once.

    Raises:
        CredentialRefused: With the :class:`Refusal` naming the first condition that failed.
    """
    if not settings.secret_key_configured:
        raise CredentialRefused(Refusal.CLOSED)
    try:
        claims = decode_jwt(token, audience)
    except jwt.ExpiredSignatureError as expired:
        raise CredentialRefused(Refusal.EXPIRED) from expired
    except jwt.InvalidTokenError as invalid:
        raise CredentialRefused(Refusal.INVALID) from invalid
    if not is_allowed(str(claims["sub"]), str(claims.get("email", ""))):
        raise CredentialRefused(Refusal.NOT_ALLOWED)
    if is_revoked(claims):
        raise CredentialRefused(Refusal.REVOKED)
    return claims


def bearer_token(scope: Scope) -> str:
    """The credential of the request's ``Authorization: Bearer`` header, or ``""`` when it has none."""
    header = dict(scope.get("headers", [])).get(b"authorization", b"").decode("latin-1")
    return header[len("Bearer ") :] if header.startswith("Bearer ") else ""


class SessionRefused(Exception):
    """A ``__Host-reli_session`` cookie was presented and did not admit the request. The message is the remedy."""


_SESSION_REFUSALS = {
    Refusal.CLOSED: not_configured_detail(["SECRET_KEY"]),
    Refusal.EXPIRED: _SESSION_EXPIRED,
    Refusal.INVALID: _SESSION_INVALID,
    Refusal.NOT_ALLOWED: INVITE_ONLY,
    Refusal.REVOKED: _SESSION_REVOKED,
}


def web_session(request: Request) -> dict[str, Any] | None:
    """The claims of the request's ``__Host-reli_session`` cookie, or ``None`` when it carries none.

    Raises:
        SessionRefused: The cookie is there and :func:`admit` refused it, with the sentence a
            person should see.
    """
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None
    try:
        return admit(token, WEB_AUDIENCE)
    except CredentialRefused as refused:
        raise SessionRefused(_SESSION_REFUSALS[refused.reason]) from refused


def client_redirect(redirect_uri: str, client_state: str, **params: str) -> RedirectResponse:
    """Send the browser back to the client with *params* and, when the client sent one, its state."""
    query = dict(params)
    if client_state:
        query["state"] = client_state
    separator = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(url=f"{redirect_uri}{separator}{urlencode(query)}", status_code=302)


def set_host_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    """Set the ``__Host-`` cookie *name* on *response* with the attributes its prefix requires."""
    response.set_cookie(name, value, max_age=max_age, path="/", httponly=True, samesite="lax", secure=True)


def delete_host_cookie(response: Response, name: str) -> None:
    """Delete the ``__Host-`` cookie *name*; the browser matches a deletion on the attributes it was set with."""
    response.delete_cookie(name, path="/", httponly=True, samesite="lax", secure=True)


def google_identity(flow_name: str, flow: dict[str, Any], code: str) -> google_login.Identity | None:
    """Who signed in at Google for *flow*, or ``None`` when that account is not allowed by
    ``ALLOWED_EMAILS`` (and ``ALLOWED_SUBJECTS`` when set).

    Raises:
        HTTPException: 502 when Google refuses the exchange, its detail naming the human step.
    """
    try:
        identity = google_login.exchange_code(code, flow["google_code_verifier"])
    except google_login.GoogleSignInFailed as failed:
        logger.error("%s sign-in failed at the Google exchange: %s", flow_name, failed)
        raise HTTPException(status_code=502, detail=str(failed)) from failed

    if not is_allowed(identity.subject, identity.email):
        logger.warning("Google sign-in refused: account not in ALLOWED_EMAILS or ALLOWED_SUBJECTS")
        return None
    return identity
