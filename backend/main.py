"""Reli FastAPI application entry point.

Reli is a data service, not an application: the graph is reached over MCP and the judgement happens
in Claude. This app serves the health check the deploy pipeline polls, the OAuth 2.1 authorization
server of :mod:`backend.mcp_oauth` and the Google callback of :mod:`backend.web_sign_in` that an MCP client
authorises through, mounts the MCP tools of :mod:`backend.mcp_server` at ``/mcp``, and serves the
read-only web view of :mod:`backend.api` — its ``/api`` routes and, when the image was built with
one, the frontend bundle behind them.
"""

import logging
import pathlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.routing import APIRoute
from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import api, frontend_serving, mcp_oauth, rate_limit, web_sign_in, web_view_auth
from .config import settings
from .mcp_server import reli_mcp
from .mcp_transport import create_mcp_asgi_app
from .sentry import init_sentry

logger = logging.getLogger(__name__)
_log_level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
# Importing backend.mcp_server has already configured the root logger — the MCP SDK's own
# basicConfig, at INFO — so a basicConfig here would be a no-op and the levels are set directly.
# LOG_LEVEL below INFO reaches only Reli's own loggers: on the root logger it would turn on every
# library's debug output, and httpx's carries the bodies of the Google sign-in exchange (#1714).
logging.getLogger().setLevel(max(_log_level, logging.INFO))
logging.getLogger("backend").setLevel(_log_level)


def _scrub_access_log(record: logging.LogRecord) -> bool:
    """Drops the client address and query string from uvicorn's access-log line (#1713, #1987).

    Google delivers the sign-in's ``code`` and ``state`` on the callback's URL, and uvicorn logs
    both the client address and the full request target of every request to a log whose retention
    Reli does not control. Its HTTP protocols all log
    ``(client, method, target, http_version, status)`` to ``uvicorn.access``; the image disables
    WebSocket upgrades with ``--ws none`` so uvicorn's WebSocket protocols never log to
    ``uvicorn.error``.
    """
    if isinstance(record.args, tuple) and len(record.args) == 5:
        _client, method, target, http_version, status = record.args
        clean_target = target.partition("?")[0] if isinstance(target, str) else target
        record.args = ("-", method, clean_target, http_version, status)
    return True


# uvicorn configures its loggers before it imports the app, so the filter outlives that setup.
logging.getLogger("uvicorn.access").addFilter(_scrub_access_log)

init_sentry()

_ALEMBIC_INI = pathlib.Path(__file__).resolve().parent.parent / "alembic.ini"
_DIST = pathlib.Path(__file__).resolve().parent.parent / "frontend" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Bring the schema to head before serving.

    A migration failure propagates and the boot fails. There is deliberately no ``create_all``
    fallback: the journal's append-only trigger lives in the migration and not in the ORM metadata,
    so a schema built from metadata would be a silently mutable journal.

    The MCP session manager is started here rather than by the mounted sub-app, because a mounted
    Starlette app's own lifespan never runs.
    """
    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    alembic_command.upgrade(AlembicConfig(str(_ALEMBIC_INI)), "head")
    logger.info("Alembic migrations applied successfully.")
    async with reli_mcp.session_manager.run():
        yield


app = FastAPI(
    title="Reli API",
    description=(
        "Reli stores Things, the relationships between them, and an append-only journal of every "
        "mutation. Reads and writes arrive over MCP at /mcp. The /api routes are the read-only view "
        "the web frontend consumes, with one exception: rejecting a preference."
    ),
    version="0.1.0",
    # FastAPI mounts /docs and /redoc only beside a schema, so this one argument takes all three
    # offline in a deploy (#1476) or wherever HIDE_API_DOCS is set (#1720), and the frontend
    # fallback 404s them; a local run keeps them.
    openapi_url=None if settings.api_docs_hidden else "/openapi.json",
    lifespan=lifespan,
)


@app.get("/healthz", tags=["health"], summary="Health check", description="Returns service health status.")
def health() -> dict[str, str]:
    """Returns service health status."""
    return {"status": "ok", "service": "reli"}


class _BareMcpPath:
    """Serves ``/mcp`` as ``/mcp/`` instead of redirecting to it.

    The mount below only matches under ``/mcp/``; a bare ``/mcp`` is otherwise a 307 — Starlette's own
    slash redirect, or the explicit one this replaced — and the claude.ai connector follows a 307
    without re-sending its ``Authorization`` header, so the follow-up is a 401 and the connector
    reports the authorisation as failed right after completing it. Rewriting the path before routing
    keeps one mount, one bearer check and no redirect for any method the streamable-HTTP transport
    uses; ``/mcp/`` stays the canonical resource the protected-resource metadata advertises.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/mcp":
            scope = {**scope, "path": "/mcp/", "raw_path": (scope.get("raw_path") or b"/mcp") + b"/"}
        await self._app(scope, receive, send)


#: Sent on every response (#1527, #1476). The bundle is self-hosted Vite output and the consent page
#: in :mod:`backend.mcp_oauth` inlines nothing, so ``'self'`` covers everything the service serves; an
#: image in a note's markdown pointing off-origin is what the policy is there to stop. The view shows
#: no Google avatar, so no image host is carved out for one. The docs pages FastAPI generates load
#: Swagger UI from a CDN and stop rendering under it; a deploy does not serve them at all. The view
#: uses none of the features the Permissions-Policy names, so it grants every one to nobody.
#: ``form-action`` also governs the redirects a submission follows (#1710): the consent form's POST
#: answers with a 302 to Google, so Google's sign-in host is carved out. The chain stops there,
#: because ``prompt=select_account`` always halts on Google's account chooser; the callback's later
#: redirect to the client is a fresh navigation from Google's page, outside this policy.
#: Nothing cross-origin embeds a Reli resource, so ``Cross-Origin-Resource-Policy`` keeps every one to
#: Reli's own pages, and ``Cross-Origin-Opener-Policy`` keeps any other site's window from holding a
#: handle on one of them (#1819).
#: ``Referrer-Policy`` sends nothing off-origin, so a linked site never learns the deploy's hostname
#: (#1827). It is not ``no-referrer``: under that policy a browser sends ``Origin: null`` on a
#: same-origin POST, and ``auth.is_same_origin`` would refuse the consent form, logout and reject
#: from Reli's own page.
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self' https://accounts.google.com"
    ),
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": (
        "accelerometer=(), camera=(), display-capture=(), geolocation=(), gyroscope=(), "
        "magnetometer=(), microphone=(), payment=(), usb=()"
    ),
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}

#: The pages a connector's sign-in window passes through, consent page to the redirect back to the
#: client. The connector may have opened that window itself and be waiting on it, and a
#: ``Cross-Origin-Opener-Policy`` on any one of them would cut the connector's handle for good.
_SIGN_IN_WINDOW_ENDPOINTS = (mcp_oauth.oauth_authorize, mcp_oauth.oauth_authorize_confirm, web_sign_in.google_callback)
_SIGN_IN_WINDOW_PATHS = frozenset(
    route.path
    for route in (*mcp_oauth.router.routes, *web_sign_in.router.routes)
    if isinstance(route, APIRoute) and route.endpoint in _SIGN_IN_WINDOW_ENDPOINTS
)
_SIGN_IN_WINDOW_HEADERS = {
    name: value for name, value in _SECURITY_HEADERS.items() if name != "Cross-Origin-Opener-Policy"
}


def _is_api(path: str) -> bool:
    return path == api.router.prefix or path.startswith(f"{api.router.prefix}/")


def _headers_for(path: str) -> dict[str, str]:
    """The headers a response at *path* gets: an ``/api`` one adds ``no-store`` (#1709), because that
    prefix serves the graph and the signed-in identity, and neither may outlive the session in a
    browser or proxy cache. The bundle stays cacheable; ``/oauth/`` sets its own."""
    base = _SIGN_IN_WINDOW_HEADERS if path in _SIGN_IN_WINDOW_PATHS else _SECURITY_HEADERS
    return {**base, "Cache-Control": "no-store"} if _is_api(path) else base


class _SecurityHeaders:
    """Adds what :func:`_headers_for` gives a response's path to every response, whichever layer
    produced it.

    Raw ASGI rather than ``BaseHTTPMiddleware``, which buffers the response in its own task and
    breaks the streamable-HTTP transport under ``/mcp``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = _headers_for(scope["path"])

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(headers)
            await send(message)

        await self._app(scope, receive, send_with_headers)


# Before api.router, which ends in the /api/{unmatched:path} catch-all that would otherwise take the
# Google callback.
app.include_router(web_sign_in.router)
app.include_router(mcp_oauth.router)
app.include_router(api.router)
app.mount("/mcp", create_mcp_asgi_app())
app.add_middleware(_BareMcpPath)

# Last, and in this order: the frontend fallback answers every unmatched path, so anything mounted
# after it would never be reached.
frontend_serving.mount_frontend(app, _DIST)
web_view_auth.add_web_view_auth(app)
# Outside the web view's and /mcp's credential checks, so a flood without a credential is counted
# before either refuses it; inside the headers layer, so a 429 carries them too.
app.add_middleware(rate_limit.RateLimit)

# Outermost of the layers registered here, so added last: the web view's 401 is sent by its
# middleware without reaching anything inside it, and a headers layer registered earlier would never
# see that response.
app.add_middleware(_SecurityHeaders)


async def _unhandled_exception(request: Request, exc: Exception) -> Response:
    """The 500 for an exception nothing caught, carrying the headers itself.

    Starlette's ``ServerErrorMiddleware`` wraps every ``add_middleware`` layer and sends this
    response through the ``send`` it was given, past ``_SecurityHeaders``; without a handler its
    own fallback goes out bare. It re-raises afterwards, so the error still reaches the log and
    Sentry.
    """
    return PlainTextResponse("Internal Server Error", status_code=500, headers=_headers_for(request.url.path))


app.add_exception_handler(Exception, _unhandled_exception)
