"""The web view's Google sign-in routes and the shared Google OAuth callback.

``GET /api/auth/google/callback`` is the one address Google sends a browser back to, for the MCP
flow of :mod:`backend.mcp_oauth` and for the web view's sign-in that starts at
``GET /api/auth/google``. It resolves ``state`` against the two session stores in
:mod:`backend.oauth_state`: a web state ends in the ``__Host-reli_session`` cookie and a redirect
to ``/``, an MCP state — but only in the browser that approved it on the consent page — in
:func:`backend.mcp_oauth.finish_sign_in`, and a state neither knows is a 400. Both branches learn
who signed in through :func:`backend.auth.google_identity`, and every ``__Host-`` cookie is set
and deleted through :func:`backend.auth.set_host_cookie` and :func:`backend.auth.delete_host_cookie`.

``GET /api/auth/me`` reads the session cookie through :func:`backend.auth.web_session` so it cannot
disagree with the middleware in :mod:`backend.web_view_auth`. ``POST /api/auth/logout`` deletes the
cookie and records the token's ``jti`` through :func:`backend.auth.revoke`.
"""

from __future__ import annotations

import contextlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlencode

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from starlette.responses import Response

from . import auth, google_login, mcp_oauth
from .config import settings
from .oauth_state import (
    StoreFullError,
    cleanup_and_pop,
    cleanup_and_store,
    mcp_oauth_sessions,
    web_oauth_sessions,
)

logger = logging.getLogger(__name__)

# A web sign-in that takes longer than this answers "start again", which is the remedy.
WEB_SIGN_IN_TTL_SECONDS = 60 * 10
# The longest ``code``, ``state`` or ``error`` the callback accepts: Google's code and the state
# this service mints are far shorter, and anything longer is a caller's choice, not Google's.
MAX_CALLBACK_PARAM_LENGTH = 2048

NOT_THIS_BROWSER = "Sign-in was not approved from this browser: start again from the connector."
_NOT_STARTED_HERE = "Sign-in was not started from this browser: sign in with Google at / again."


def _sign_in_view(error: str) -> RedirectResponse:
    """Send the browser to the web view's sign-in with a code it turns into a sentence."""
    return RedirectResponse(url=f"/?{urlencode({'error': error})}", status_code=302)


router = APIRouter(prefix="/api/auth", tags=["auth"])


class SignInStart(BaseModel):
    auth_url: str


class SessionOut(BaseModel):
    email: str


@router.get("/google", include_in_schema=False)
def google_sign_in(response: Response) -> SignInStart:
    """Where to send the browser to sign in to the web view; the sign-in view navigates there.

    Answered as JSON rather than a redirect so the view can show the 501 — naming every empty
    setting — instead of landing on it.
    """
    missing = auth.missing_sign_in_settings()
    if missing:
        logger.error("Web sign-in refused, not configured: %s", ", ".join(missing))
        raise HTTPException(status_code=501, detail=auth.not_configured_detail(missing))

    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    with auth.open_db_session() as session:
        cleanup_and_store(
            session,
            web_oauth_sessions,
            state,
            {
                "google_code_verifier": code_verifier,
                "expires_at": datetime.now(UTC) + timedelta(seconds=WEB_SIGN_IN_TTL_SECONDS),
            },
        )

    auth.set_host_cookie(response, auth.WEB_FLOW_COOKIE, state, WEB_SIGN_IN_TTL_SECONDS)
    return SignInStart(auth_url=google_login.authorization_url(state, code_verifier))


@router.get("/me", include_in_schema=False)
def current_session(request: Request) -> SessionOut:
    """Who the cookie says is signed in: the view's "am I signed in" probe, 401 with the remedy if not."""
    try:
        claims = auth.web_session(request)
    except auth.SessionRefused as refused:
        raise HTTPException(status_code=401, detail=str(refused)) from refused
    if claims is None:
        raise HTTPException(status_code=401, detail=auth.NOT_SIGNED_IN)
    return SessionOut(email=str(claims.get("email", "")))


@router.post("/logout", include_in_schema=False, status_code=204, dependencies=[Depends(auth.require_same_origin)])
def logout(request: Request) -> Response:
    """Delete the cookie and revoke the token it carries, so a copy of it kept elsewhere stops working too.

    A cookie this Reli cannot verify is deleted without a revocation: nothing would accept it anyway.
    """
    token = request.cookies.get(auth.SESSION_COOKIE, "")
    claims = None
    if token and settings.secret_key_configured:
        with contextlib.suppress(jwt.InvalidTokenError):
            claims = auth.decode_jwt(token, auth.WEB_AUDIENCE)
    if claims is not None:
        try:
            auth.revoke(claims)
        except StoreFullError as full:
            logger.warning("Logout refused: %s", full)
            raise HTTPException(status_code=503, detail=auth.AT_CAPACITY) from full
    response = Response(status_code=204)
    auth.delete_host_cookie(response, auth.SESSION_COOKIE)
    return response


def _finish_web_sign_in(flow: dict[str, Any], code: str, error: str) -> RedirectResponse:
    """The web branch of the callback: a cookie and ``/``, or ``/?error=`` with why not.

    A Google refusal at the exchange is the one outcome answered in place, as a 502 whose detail
    names the human step: the view turns only known codes from its URL into text, never a sentence
    the URL supplies.
    """
    if error:
        logger.info("Web sign-in cancelled at Google (%s)", auth.log_repr.repr(error))
        return _sign_in_view("cancelled")

    identity = auth.google_identity("Web", flow, code)
    if identity is None:
        return _sign_in_view("invite_only")

    logger.info("Web sign-in complete")
    response = RedirectResponse(url="/", status_code=302)
    auth.set_host_cookie(
        response,
        auth.SESSION_COOKIE,
        auth.create_jwt(identity.subject, identity.email, auth.WEB_AUDIENCE),
        auth.WEB_JWT_EXPIRY_SECONDS,
    )
    return response


@router.get("/google/callback", include_in_schema=False)
def google_callback(
    request: Request,
    code: Annotated[str, Query(max_length=MAX_CALLBACK_PARAM_LENGTH)] = "",
    state: Annotated[str, Query(max_length=MAX_CALLBACK_PARAM_LENGTH)] = "",
    error: Annotated[str, Query(max_length=MAX_CALLBACK_PARAM_LENGTH)] = "",
) -> RedirectResponse:
    """Where Google sends the browser after the sign-in, for better or worse.

    A web sign-in ends here with the session cookie and a redirect to ``/``, or at ``/?error=``.

    The MCP flow ends here with a short-lived authorization code delivered to the client's
    redirect URI (RFC 6749 §4.1.2); a cancelled sign-in or an account outside the allowlist is
    delivered there too, as an ``access_denied`` error (§4.1.2.1), because the client's redirect
    URI is where the person actually is.

    Each branch is honoured only in the browser that started it, which holds that flow's cookie
    naming its state: ``WEB_FLOW_COOKIE``, set when the web view started the sign-in, or
    ``MCP_FLOW_COOKIE``, set by the click on Continue on the consent page. Anywhere else it is a 400
    in place, never a redirect: an attacker can obtain a state of their own, and a callback link
    built from it would otherwise sign whoever opened it in as the attacker (#1810) or send them to
    the attacker's redirect URI (#1701).
    """
    # Not compare_digest: it raises on the non-ASCII state an attacker can put in the URL.
    with auth.open_db_session() as session:
        web_flow = cleanup_and_pop(session, web_oauth_sessions, state)
        if web_flow is not None:
            if request.cookies.get(auth.WEB_FLOW_COOKIE) != state:
                logger.warning("Web sign-in refused: the callback reached a browser that did not start it")
                raise HTTPException(status_code=400, detail=_NOT_STARTED_HERE)
            response = _finish_web_sign_in(web_flow, code, error)
            auth.delete_host_cookie(response, auth.WEB_FLOW_COOKIE)
            return response

        flow = cleanup_and_pop(session, mcp_oauth_sessions, state)
        if flow is None:
            raise HTTPException(status_code=400, detail="Invalid or expired sign-in state: start the sign-in again.")
        # Not compare_digest: it raises on the non-ASCII state an attacker can put in the URL.
        if request.cookies.get(auth.MCP_FLOW_COOKIE) != state:
            logger.warning(
                "MCP sign-in refused: the callback reached a browser that did not approve client %r", flow["client_id"]
            )
            raise HTTPException(status_code=400, detail=NOT_THIS_BROWSER)
        response = mcp_oauth.finish_sign_in(session, flow, code, error)
    auth.delete_host_cookie(response, auth.MCP_FLOW_COOKIE)
    return response
