"""The authorization server at /oauth/* and /.well-known/*: discovery, registration, PKCE, tokens.

Built onto a fresh ``FastAPI()`` with ``web_sign_in.router`` and ``mcp_oauth.router``, ``auth.open_db_session``
(the one session both routers run in) bound to the fixture session, and the Basic check applied — so
every request below also proves the exemption. Google is ``httpx.MockTransport`` throughout; nothing opens a socket.

The racing and transaction-boundary tests use ``racing_client`` instead, which leaves
``auth.open_db_session`` opening one session per request: a single connection cannot race itself or
expose a missing commit.
"""

import logging
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import anyio
import httpx
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, text
from sqlmodel import Session, select

from backend import auth, google_login, mcp_oauth, web_sign_in, web_view_auth
from backend.config import settings
from backend.db_engine import get_engine
from backend.google_login import s256_challenge
from backend.oauth_state import (
    McpRefreshTokenRecord,
    McpRegisteredClientRecord,
    McpUserRecord,
    Store,
    cleanup_and_get,
    cleanup_and_store,
    credential_digest,
    mcp_auth_codes,
    mcp_oauth_sessions,
    mcp_refresh_tokens,
    mcp_registered_clients,
    user_identity,
)
from backend.tests.conftest import is_blocking_another

SECRET_KEY = "a-test-secret-key-that-is-forty-eight-chars-long"
CLIENT_ID = "client-id.apps.googleusercontent.com"
BASE_URL = "https://reli.example.test"
CLIENT_REDIRECT = "https://client.example.test/callback"


@pytest.fixture()
def sign_in_settings(monkeypatch):
    monkeypatch.setattr(settings, "SECRET_KEY", SECRET_KEY)
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "owner@example.com")
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "s3cret-client-secret")
    monkeypatch.setattr(settings, "GOOGLE_AUTH_REDIRECT_URI", f"{BASE_URL}/api/auth/google/callback")
    monkeypatch.setattr(settings, "RELI_BASE_URL", "")
    monkeypatch.setattr(settings, "ALLOWED_REDIRECT_HOSTS", "")


@pytest.fixture()
def client(session, monkeypatch, sign_in_settings):
    @contextmanager
    def _fixture_session():
        yield session

    monkeypatch.setattr(auth, "open_db_session", _fixture_session)
    app = FastAPI()
    app.include_router(web_sign_in.router)
    app.include_router(mcp_oauth.router)
    web_view_auth.add_web_view_auth(app)
    return TestClient(app, follow_redirects=False)


@pytest.fixture()
def racing_client(session, sign_in_settings):
    """The same app on the production ``auth.open_db_session``, so two requests run on two connections."""
    app = FastAPI()
    app.include_router(web_sign_in.router)
    app.include_router(mcp_oauth.router)
    web_view_auth.add_web_view_auth(app)
    return TestClient(app, follow_redirects=False)


def _racing_peek(monkeypatch, store):
    """Hold both racing requests after they have peeked *store*, so both reach the consume together.

    Only the peek of *store* waits: ``_authenticated_client`` peeks the client store on the same
    path, and an unconditional barrier would fire twice per request. Returns the function that
    puts the real peek back, for a request after the race.
    """
    barrier = threading.Barrier(2, timeout=30)
    real_peek = mcp_oauth.cleanup_and_get

    def peek_then_wait(session, peeked, key):
        found = real_peek(session, peeked, key)
        if peeked is store:
            barrier.wait()
        return found

    monkeypatch.setattr(mcp_oauth, "cleanup_and_get", peek_then_wait)
    return lambda: monkeypatch.setattr(mcp_oauth, "cleanup_and_get", real_peek)


def _race(client, requests):
    with ThreadPoolExecutor(len(requests)) as pool:
        return list(pool.map(lambda send: send(client), requests))


def _register(
    client, auth_method="none", redirect_uris=(CLIENT_REDIRECT,), grant_types=("authorization_code", "refresh_token")
):
    response = client.post(
        "/oauth/register",
        json={
            "redirect_uris": list(redirect_uris),
            "client_name": "Claude",
            "token_endpoint_auth_method": auth_method,
            "grant_types": list(grant_types),
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _seed_code(
    session, client_id, verifier, code="auth-code", redirect_uri=CLIENT_REDIRECT, code_challenge_method="S256"
):
    cleanup_and_store(
        session,
        mcp_auth_codes,
        code,
        {
            "subject": "1234567890",
            "email": "owner@example.com",
            "code_challenge": s256_challenge(verifier),
            "code_challenge_method": code_challenge_method,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "scope": "mcp",
            "expires_at": datetime.now(UTC) + timedelta(seconds=60),
        },
    )
    return code


def _token(client, **form):
    form = {"grant_type": "authorization_code", "redirect_uri": CLIENT_REDIRECT, **form}
    return client.post("/oauth/token", data=form)


def _refresh(client, refresh_token, client_id):
    return client.post(
        "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id}
    )


def _query(url):
    return {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}


def _server_state(consent_page_body):
    match = re.search(r"name='server_state' value='([^']+)'", consent_page_body)
    assert match, consent_page_body
    return match.group(1)


def _authorize(client, client_id, **overrides):
    params = {
        "client_id": client_id,
        "redirect_uri": CLIENT_REDIRECT,
        "state": "client-state",
        "code_challenge": "client-challenge",
        "code_challenge_method": "S256",
        **overrides,
    }
    return client.get("/oauth/authorize", params=params)


# --- Discovery ---------------------------------------------------------------


def test_the_metadata_documents_derive_the_base_from_the_redirect_uri(client):
    resource = client.get("/.well-known/oauth-protected-resource").json()
    server = client.get("/.well-known/oauth-authorization-server").json()

    assert resource == {
        "resource": f"{BASE_URL}/mcp/",
        "authorization_servers": [BASE_URL],
        "scopes_supported": ["mcp"],
    }
    assert server["issuer"] == BASE_URL
    assert server["authorization_endpoint"] == f"{BASE_URL}/oauth/authorize"
    assert server["token_endpoint"] == f"{BASE_URL}/oauth/token"
    assert server["registration_endpoint"] == f"{BASE_URL}/oauth/register"
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert server["token_endpoint_auth_methods_supported"] == ["none", "client_secret_post"]


def test_the_metadata_documents_use_reli_base_url_when_set(client, monkeypatch):
    monkeypatch.setattr(settings, "RELI_BASE_URL", "https://other.example.test/")

    assert client.get("/.well-known/oauth-authorization-server").json()["issuer"] == "https://other.example.test"


def test_discovery_and_registration_answer_without_any_credential(session, monkeypatch, sign_in_settings):
    """The exemption from the Basic check, on a client that carries no header at all."""

    @contextmanager
    def _fixture_session():
        yield session

    monkeypatch.setattr(auth, "open_db_session", _fixture_session)
    app = FastAPI()
    app.include_router(mcp_oauth.router)
    web_view_auth.add_web_view_auth(app)
    anonymous = TestClient(app)

    discovery = anonymous.get("/.well-known/oauth-authorization-server")
    assert discovery.status_code == 200
    discovery_body = discovery.json()
    assert discovery_body["registration_endpoint"].endswith("/oauth/register")
    assert discovery_body["code_challenge_methods_supported"] == ["S256"]

    registration = anonymous.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT]})
    assert registration.status_code == 201
    registration_body = registration.json()
    assert isinstance(registration_body["client_id"], str) and registration_body["client_id"]
    assert isinstance(registration_body["client_secret"], str) and registration_body["client_secret"]
    assert registration_body["redirect_uris"] == [CLIENT_REDIRECT]


# --- Registration ------------------------------------------------------------


@pytest.mark.parametrize(
    "redirect_uris",
    [
        [CLIENT_REDIRECT],
        ["http://localhost:3000/cb"],
        ["http://127.0.0.1:3000/cb"],
        ["https://[::1]:8443/cb"],
        ["https://client.example.test/p@q"],
        [],
        None,
    ],
    ids=["https", "localhost", "loopback", "ipv6", "at-in-path", "empty", "null"],
)
def test_register_accepts_https_and_loopback_redirects(client, redirect_uris):
    response = client.post("/oauth/register", json={"redirect_uris": redirect_uris, "client_name": "Claude"})

    assert response.status_code == 201
    body = response.json()
    assert body["redirect_uris"] == (redirect_uris or [])
    assert body["client_name"] == "Claude"
    assert body["client_secret"]
    assert body["token_endpoint_auth_method"] == "client_secret_post"
    assert body["client_secret_expires_at"] > datetime.now(UTC).timestamp()


def test_a_client_name_cannot_forge_a_second_log_line(client, caplog):
    forged = "Claude\nINFO backend.mcp_oauth MCP OAuth: registered client attacker"

    with caplog.at_level(logging.INFO, logger="backend.mcp_oauth"):
        response = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], "client_name": forged})

    assert response.status_code == 201
    registered = [record for record in caplog.records if "registered client" in record.getMessage()]
    assert len(registered) == 1
    assert "\n" not in registered[0].getMessage()


@pytest.mark.parametrize(
    ("field", "value", "logged"),
    [
        ("client_name", "C" * 4000, "registered client"),
        ("client_name", "\U0010ffff" * 600, "registered client"),
        ("redirect_uris", ["http://evil.com/" + "a" * 2000], "unsafe redirect_uri"),
        ("redirect_uris", ["http://evil.com/" + "\x01" * 1000], "unsafe redirect_uri"),
        ("token_endpoint_auth_method", "m" * 4000, "token_endpoint_auth_method"),
        ("token_endpoint_auth_method", "\U0010ffff" * 600, "token_endpoint_auth_method"),
    ],
    ids=[
        "client_name",
        "escaped_client_name",
        "redirect_uri",
        "escaped_redirect_uri",
        "auth_method",
        "escaped_auth_method",
    ],
)
def test_register_logs_a_bounded_prefix_of_what_the_caller_sent(client, caplog, field, value, logged):
    """An unauthenticated caller chooses these values, so it must not choose the size of the log line (#1716)."""
    body = {"redirect_uris": [CLIENT_REDIRECT], field: value}

    with caplog.at_level(logging.INFO, logger="backend.mcp_oauth"):
        client.post("/oauth/register", json=body)

    [record] = [record for record in caplog.records if logged in record.getMessage()]
    assert len(record.getMessage()) < auth.MAX_LOGGED_CHARS + 200


@pytest.mark.parametrize(
    "redirect_uris",
    [
        ["http://evil.com/cb"],
        ["javascript:alert(1)"],
        ["not-a-url"],
        [CLIENT_REDIRECT, "http://evil.com/cb"],
        ["https://claude.ai@attacker.example/cb"],
        ["https://claude.ai:x@attacker.example/cb"],
        ["http://claude.ai@localhost:3000/cb"],
        ["https://[not-an-ip]/cb"],
        ["https://[::1/cb"],
        ["https://[1.2.3.4]/cb"],
        ["https://claude.ai\\@attacker.example/cb"],
        ["https://attacker.example\\@claude.ai/cb"],
        ["https://claude.ai:\\443@attacker.example/cb"],
        ["https://attacker.example\\.claude.ai/cb"],
        ["https://claude.ai\t.attacker.example/cb"],
    ],
    ids=[
        "http-remote",
        "javascript",
        "schemeless",
        "mixed",
        "userinfo",
        "userinfo-password",
        "loopback-userinfo",
        "bracketed-non-ip",
        "unterminated-bracket",
        "bracketed-ipv4",
        "backslash-userinfo",
        "backslash-userinfo-reversed",
        "backslash-port",
        "backslash-host",
        "tab-host",
    ],
)
def test_register_refuses_an_unsafe_redirect_whatever_its_position(client, redirect_uris):
    response = client.post("/oauth/register", json={"redirect_uris": redirect_uris})

    assert response.status_code == 400
    assert "redirect_uri must use https" in response.json()["detail"]


def test_register_accepts_a_listed_redirect_host(client, monkeypatch):
    monkeypatch.setattr(settings, "ALLOWED_REDIRECT_HOSTS", "claude.ai")

    response = client.post("/oauth/register", json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]})

    assert response.status_code == 201


@pytest.mark.parametrize(
    "redirect_uris",
    [
        ["https://claude.ai.attacker.example/cb"],
        ["https://sub.claude.ai/cb"],
        ["http://localhost:3000/cb"],
        ["https://claude.ai/api/mcp/auth_callback", "https://other.example.test/cb"],
    ],
    ids=["prefix-spoof", "subdomain", "loopback-unlisted", "mixed"],
)
def test_register_refuses_an_unlisted_redirect_host_and_stores_nothing(client, session, monkeypatch, redirect_uris):
    monkeypatch.setattr(settings, "ALLOWED_REDIRECT_HOSTS", "claude.ai")

    response = client.post("/oauth/register", json={"redirect_uris": redirect_uris})

    assert response.status_code == 400
    assert "ALLOWED_REDIRECT_HOSTS" in response.json()["detail"]
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


@pytest.mark.parametrize(
    "raw",
    [b"[]", b'"Claude"', b"1", b"null", b"", b"{", b"\xff"],
    ids=["array", "string", "number", "null", "empty", "truncated", "not-utf8"],
)
def test_register_refuses_a_body_that_is_not_a_json_object(client, session, raw):
    """A body that parses to anything but an object, or does not parse, is the client's error, not a 500."""
    response = client.post("/oauth/register", content=raw, headers={"content-type": "application/json"})

    assert response.status_code == 400
    assert response.json()["detail"].startswith("invalid_client_metadata: body: ")
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"redirect_uris": CLIENT_REDIRECT}, "redirect_uris"),
        ({"redirect_uris": [1]}, "redirect_uris.0"),
        ({"redirect_uris": [CLIENT_REDIRECT], "client_name": ["Claude"]}, "client_name"),
        ({"redirect_uris": [CLIENT_REDIRECT], "grant_types": "authorization_code"}, "grant_types"),
        ({"redirect_uris": [CLIENT_REDIRECT], "response_types": [None]}, "response_types.0"),
        ({"redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": 0}, "token_endpoint_auth_method"),
        ({"redirect_uris": [CLIENT_REDIRECT], "scope": {"mcp": True}}, "scope"),
    ],
    ids=["uris-string", "uri-number", "name-list", "grants-string", "response-null", "auth-number", "scope-object"],
)
def test_register_refuses_a_field_of_the_wrong_shape_and_stores_nothing(client, session, body, field):
    """Each field lands in a typed column; a wrong shape is refused before it reaches one."""
    response = client.post("/oauth/register", json=body)

    assert response.status_code == 400
    assert response.json()["detail"].startswith(f"invalid_client_metadata: {field}: ")
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


@pytest.mark.parametrize("scope", ["admin", "mcp admin", "mcp:write"])
def test_register_refuses_a_scope_other_than_mcp_and_stores_nothing(client, session, scope):
    response = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], "scope": scope})

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_client_metadata: scope must be mcp"
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


@pytest.mark.parametrize("body", [{}, {"scope": ""}, {"scope": "mcp"}], ids=["omitted", "empty", "mcp"])
def test_register_grants_mcp_when_asked_for_it_or_for_the_default(client, session, body):
    response = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], **body})

    assert response.status_code == 201, response.text
    assert response.json()["scope"] == "mcp"
    assert cleanup_and_get(session, mcp_registered_clients, response.json()["client_id"])["scope"] == "mcp"


@pytest.mark.parametrize(
    ("grant_types", "expected_detail"),
    [
        ([], "invalid_client_metadata: grant_types: List should have at least 1 item after validation, not 0"),
        (
            ["client_credentials"],
            "invalid_client_metadata: grant_types.0: Input should be 'authorization_code' or 'refresh_token'",
        ),
        (
            ["authorization_code", "client_credentials"],
            "invalid_client_metadata: grant_types.1: Input should be 'authorization_code' or 'refresh_token'",
        ),
    ],
    ids=["empty", "unsupported", "mixed"],
)
def test_register_refuses_unsupported_or_empty_grant_types_and_stores_nothing(
    client, session, grant_types, expected_detail
):
    response = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], "grant_types": grant_types})

    assert response.status_code == 400
    assert response.json()["detail"] == expected_detail
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({}, ["authorization_code"]),
        ({"grant_types": ["authorization_code", "refresh_token"]}, ["authorization_code", "refresh_token"]),
        ({"grant_types": ["refresh_token"]}, ["refresh_token"]),
    ],
    ids=["omitted", "code-and-refresh", "refresh-only"],
)
def test_register_accepts_supported_grant_types(client, session, body, expected):
    response = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], **body})

    assert response.status_code == 201, response.text
    assert response.json()["grant_types"] == expected
    assert cleanup_and_get(session, mcp_registered_clients, response.json()["client_id"])["grant_types"] == expected


@pytest.mark.parametrize(
    ("response_types", "expected_detail"),
    [
        ([], "invalid_client_metadata: response_types: List should have at least 1 item after validation, not 0"),
        (["token"], "invalid_client_metadata: response_types.0: Input should be 'code'"),
        (["code", "token"], "invalid_client_metadata: response_types.1: Input should be 'code'"),
    ],
    ids=["empty", "unsupported", "mixed"],
)
def test_register_refuses_unsupported_or_empty_response_types_and_stores_nothing(
    client, session, response_types, expected_detail
):
    response = client.post(
        "/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], "response_types": response_types}
    )

    assert response.status_code == 400
    assert response.json()["detail"] == expected_detail
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


@pytest.mark.parametrize("body", [{}, {"response_types": ["code"]}], ids=["omitted", "code"])
def test_register_accepts_supported_response_types(client, session, body):
    response = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], **body})

    assert response.status_code == 201, response.text
    assert response.json()["response_types"] == ["code"]
    assert cleanup_and_get(session, mcp_registered_clients, response.json()["client_id"])["response_types"] == ["code"]


def test_register_reports_one_problem_however_many_the_body_holds(client):
    """The refusal must not grow with the body: a flood of wrong elements is not a flood of detail."""
    body = {"redirect_uris": [0] * ((mcp_oauth.MAX_BODY_BYTES - 100) // 2)}

    response = client.post("/oauth/register", json=body)

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_client_metadata: redirect_uris.0: Input should be a valid string"


def test_register_logs_one_problem_however_many_the_body_holds(client, caplog):
    """The log line is the second sink the refusal reaches, and it must stay as bounded as the detail."""
    body = {"redirect_uris": [0] * ((mcp_oauth.MAX_BODY_BYTES - 100) // 2)}

    with caplog.at_level(logging.WARNING, logger="backend.mcp_oauth"):
        response = client.post("/oauth/register", json=body)

    assert response.status_code == 400
    rejected = [record for record in caplog.records if "invalid client metadata" in record.getMessage()]
    assert len(rejected) == 1
    assert rejected[0].getMessage() == (
        "MCP OAuth: rejected registration with invalid client metadata: redirect_uris.0: Input should be a valid string"
    )


def test_register_ignores_metadata_it_does_not_keep(client):
    """RFC 7591 §2: unknown metadata is ignored, not refused, so a client sending more still registers."""
    response = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], "logo_uri": "https://x/y.png"})

    assert response.status_code == 201
    assert "logo_uri" not in response.json()


@pytest.mark.parametrize("auth_method", ["none", "client_secret_post"])
def test_register_echoes_an_auth_method_the_token_endpoint_implements(client, auth_method):
    body = _register(client, auth_method=auth_method)

    assert body["token_endpoint_auth_method"] == auth_method


def test_register_refuses_an_auth_method_the_token_endpoint_does_not_implement(client):
    """A client told to authenticate with HTTP Basic would fail every exchange; refuse it up front."""
    response = client.post(
        "/oauth/register",
        json={"redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": "client_secret_basic"},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "token_endpoint_auth_method" in detail
    assert "none" in detail
    assert "client_secret_post" in detail
    assert "client_secret_basic" not in detail


@pytest.mark.parametrize(
    ("field", "value", "marker"),
    [
        ("token_endpoint_auth_method", "bad-method-" + "m" * 1000, "bad-method-"),
        ("token_endpoint_auth_method", "<script>alert(1)</script>", "alert(1)"),
        ("redirect_uris", ["http://evil.example/" + "a" * 1000], "evil.example"),
        ("redirect_uris", ["javascript:alert(1)"], "javascript:"),
    ],
    ids=["long_auth_method", "markup_auth_method", "long_redirect_uri", "javascript_redirect_uri"],
)
def test_register_refusals_do_not_reflect_submitted_values(client, field, value, marker):
    """Refused registration responses explain the rule without echoing caller input back (#1989)."""
    body = {"redirect_uris": [CLIENT_REDIRECT], field: value}

    response = client.post("/oauth/register", json=body)

    assert response.status_code == 400
    assert marker not in response.text


def test_register_refuses_a_body_over_the_cap_and_stores_nothing(client, session):
    response = client.post(
        "/oauth/register",
        json={"redirect_uris": [CLIENT_REDIRECT], "client_name": "x" * mcp_oauth.MAX_BODY_BYTES},
    )

    assert response.status_code == 413
    assert str(mcp_oauth.MAX_BODY_BYTES) in response.json()["detail"]
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


def test_register_refuses_a_chunked_body_over_the_cap(client, session):
    """No ``Content-Length`` to trust: the cap is counted on the bytes as they arrive."""

    def chunks():
        yield b'{"redirect_uris": ["' + CLIENT_REDIRECT.encode() + b'"], "client_name": "'
        yield b"x" * mcp_oauth.MAX_BODY_BYTES
        yield b'"}'

    response = client.post("/oauth/register", content=chunks(), headers={"Content-Type": "application/json"})

    assert response.status_code == 413
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


@pytest.mark.parametrize("path", ["/oauth/register", "/oauth/authorize/confirm", "/oauth/token"])
def test_a_declared_length_over_the_cap_is_refused_before_a_byte_is_read(client, path):
    """The route answers 413 without asking the server for the body at all."""
    sent = []

    async def receive():
        raise AssertionError("the body was read")

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"reli.example.test"),
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(mcp_oauth.MAX_BODY_BYTES + 1).encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("reli.example.test", 443),
    }

    anyio.run(client.app, scope, receive, send)

    assert sent[0]["status"] == 413


def test_the_token_endpoint_refuses_a_form_over_the_cap_and_leaves_the_code(client, session):
    registered = _register(client)
    verifier = secrets.token_urlsafe(64)
    code = _seed_code(session, registered["client_id"], verifier)

    response = _token(
        client,
        code=code,
        client_id=registered["client_id"],
        code_verifier=verifier,
        padding="x" * mcp_oauth.MAX_BODY_BYTES,
    )

    assert response.status_code == 413
    assert cleanup_and_get(session, mcp_auth_codes, code) is not None


def _form_chunks(fields):
    """A form body sent with no ``Content-Length``, so only the bytes as they arrive can refuse it."""
    yield urlencode(fields).encode()
    yield b"&padding=" + b"x" * mcp_oauth.MAX_BODY_BYTES


def test_the_token_endpoint_refuses_a_chunked_form_over_the_cap_and_leaves_the_code(client, session):
    registered = _register(client)
    verifier = secrets.token_urlsafe(64)
    code = _seed_code(session, registered["client_id"], verifier)
    fields = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": registered["client_id"],
        "redirect_uri": CLIENT_REDIRECT,
        "code_verifier": verifier,
    }

    response = client.post(
        "/oauth/token",
        content=_form_chunks(fields),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 413
    assert cleanup_and_get(session, mcp_auth_codes, code) is not None


def test_authorize_confirm_refuses_a_chunked_form_over_the_cap(client):
    registered = _register(client)
    server_state = _server_state(_authorize(client, registered["client_id"]).text)

    response = client.post(
        "/oauth/authorize/confirm",
        content=_form_chunks({"server_state": server_state}),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": BASE_URL},
    )

    assert response.status_code == 413
    assert "set-cookie" not in response.headers


def test_authorize_confirm_refuses_a_form_over_the_cap(client):
    registered = _register(client)
    server_state = _server_state(_authorize(client, registered["client_id"]).text)

    response = client.post(
        "/oauth/authorize/confirm",
        data={"server_state": server_state, "padding": "x" * mcp_oauth.MAX_BODY_BYTES},
        headers={"Origin": BASE_URL},
    )

    assert response.status_code == 413
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("character", ["a", "é"])
def test_register_refuses_a_redirect_uri_over_the_length_bound(client, session, character):
    """The bound is in bytes: half as many two-byte characters already pass it."""
    uri = f"{CLIENT_REDIRECT}/" + character * (mcp_oauth.MAX_PARAM_LENGTH // len(character.encode()))

    response = client.post("/oauth/register", json={"redirect_uris": [uri]})

    assert response.status_code == 400
    assert response.json()["detail"].startswith("invalid_client_metadata: redirect_uris.0: ")
    assert session.exec(select(func.count()).select_from(McpRegisteredClientRecord)).one() == 0


def test_the_longest_redirect_uri_a_registration_keeps_still_fits_a_token_form(client, session):
    """Percent-encoding triples a URI of slashes; the body cap must still hold the form that carries it."""
    prefix = f"{CLIENT_REDIRECT}/"
    uri = prefix + "/" * (mcp_oauth.MAX_PARAM_LENGTH - len(prefix))
    registered = _register(client, redirect_uris=[uri])
    verifier = secrets.token_urlsafe(64)
    code = _seed_code(session, registered["client_id"], verifier, redirect_uri=uri)

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier=verifier, redirect_uri=uri)

    assert response.status_code == 200, response.text


@pytest.mark.parametrize("param", ["client_id", "redirect_uri", "state", "code_challenge", "scope"])
def test_authorize_refuses_a_parameter_over_the_length_bound_and_stores_nothing(client, session, param):
    registered = _register(client)

    params = {"client_id": registered["client_id"], "redirect_uri": CLIENT_REDIRECT, "code_challenge": "c"}

    response = client.get("/oauth/authorize", params={**params, param: "x" * (mcp_oauth.MAX_PARAM_LENGTH + 1)})

    assert response.status_code == 422
    assert session.exec(select(func.count()).select_from(mcp_oauth_sessions.model)).one() == 0


@pytest.mark.parametrize("scope", ["admin", "mcp admin"])
def test_authorize_refuses_a_scope_other_than_mcp_and_stores_nothing(client, session, scope):
    registered = _register(client)

    response = _authorize(client, registered["client_id"], scope=scope)

    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_scope: only scope=mcp is supported"
    assert session.exec(select(func.count()).select_from(mcp_oauth_sessions.model)).one() == 0


def test_authorize_stores_mcp_whatever_spelling_of_it_the_client_sent(client, session):
    registered = _register(client)

    consent = _authorize(client, registered["client_id"], scope=" mcp ")

    assert consent.status_code == 200, consent.text
    assert cleanup_and_get(session, mcp_oauth_sessions, _server_state(consent.text))["scope"] == "mcp"


def test_a_registration_lives_an_hour_until_its_first_token_then_as_long_as_the_family(client, session):
    now = datetime.now(UTC)
    registered = _register(client)
    grace = cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["expires_at"]
    assert abs(grace - (now + timedelta(seconds=mcp_oauth.UNUSED_CLIENT_TTL_SECONDS))) < timedelta(minutes=1)
    advertised = datetime.fromtimestamp(registered["client_secret_expires_at"], UTC)
    assert abs(advertised - (now + timedelta(seconds=mcp_oauth.CLIENT_TTL_SECONDS))) < timedelta(minutes=1)

    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()

    session.rollback()  # a promotion that was only flushed, never committed, would not survive this
    family = cleanup_and_get(session, mcp_refresh_tokens, issued["refresh_token"])["expires_at"]
    promoted = cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["expires_at"]
    assert promoted == family
    _refresh(client, issued["refresh_token"], registered["client_id"])
    assert cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["expires_at"] == promoted


def test_a_registration_is_not_promoted_when_no_token_could_be_stored_for_it(client, session, monkeypatch):
    """A refused token issuance is a 503 and nothing else: the registration keeps its grace hour."""
    monkeypatch.setattr(mcp_oauth, "mcp_refresh_tokens", replace(mcp_refresh_tokens, max_entries=1))
    cleanup_and_store(
        session,
        mcp_refresh_tokens,
        "someone-elses-token",
        {
            "user_id": "other-user",
            "client_id": "other-client",
            "scope": "mcp",
            "family_id": "other-family",
            "expires_at": datetime.now(UTC) + timedelta(days=30),
        },
    )
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    assert response.status_code == 503
    grace = cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["expires_at"]
    assert grace < datetime.now(UTC) + timedelta(hours=2)


def test_a_flood_of_registrations_displaces_only_registrations_nobody_signed_in_through(client, session, monkeypatch):
    monkeypatch.setattr(
        mcp_oauth, "mcp_registered_clients", Store(McpRegisteredClientRecord, max_entries=2, evicts=True)
    )
    used = _register(client)
    code = _seed_code(session, used["client_id"], "verifier")
    assert _token(client, code=code, client_id=used["client_id"], code_verifier="verifier").status_code == 200
    unused = _register(client)

    flood = client.post("/oauth/register", json={"redirect_uris": [CLIENT_REDIRECT], "client_name": "flood"})

    assert flood.status_code == 201
    assert cleanup_and_get(session, mcp_registered_clients, used["client_id"]) is not None
    assert cleanup_and_get(session, mcp_registered_clients, flood.json()["client_id"]) is not None
    assert cleanup_and_get(session, mcp_registered_clients, unused["client_id"]) is None


# --- Authorization -----------------------------------------------------------


def test_authorize_refuses_up_front_naming_each_missing_setting(client, monkeypatch):
    monkeypatch.setattr(settings, "SECRET_KEY", "")
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "")

    response = client.get("/oauth/authorize", params={"client_id": "x", "redirect_uri": CLIENT_REDIRECT})

    assert response.status_code == 501
    detail = response.json()["detail"]
    assert "SECRET_KEY" in detail
    assert "ALLOWED_EMAILS" in detail
    assert "GOOGLE_CLIENT_ID" not in detail


def test_authorize_refuses_a_short_secret_key_as_it_does_an_empty_one(client, monkeypatch):
    """#1534: nobody is sent through Google to be issued a token signed with a brute-forceable key."""
    monkeypatch.setattr(settings, "SECRET_KEY", "x")

    response = client.get("/oauth/authorize", params={"client_id": "x", "redirect_uri": CLIENT_REDIRECT})

    assert response.status_code == 501
    assert "SECRET_KEY" in response.json()["detail"]


def test_a_refresh_token_mints_nothing_while_the_secret_key_is_short_and_is_not_consumed(client, session, monkeypatch):
    """A refresh token outlives a key change on the deploy: the exchange is refused up front, naming
    the setting, and the token is still there to redeem once the key is restored."""
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()

    for short in ("x", ""):
        monkeypatch.setattr(settings, "SECRET_KEY", short)
        refused = _refresh(client, issued["refresh_token"], registered["client_id"])
        assert refused.status_code == 501, refused.text
        assert "SECRET_KEY" in refused.json()["detail"]
        assert "access_token" not in refused.text

    monkeypatch.setattr(settings, "SECRET_KEY", SECRET_KEY)
    restored = _refresh(client, issued["refresh_token"], registered["client_id"])
    assert restored.status_code == 200, restored.text
    assert restored.json()["refresh_token"] != issued["refresh_token"]


def test_authorize_shows_a_consent_page_naming_the_client_and_remembers_the_request(client, session):
    registered = _register(client)

    response = _authorize(client, registered["client_id"])

    assert response.status_code == 200
    assert "location" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    body = response.text
    assert "Claude" in body
    assert "<strong>client.example.test</strong>" in body
    assert CLIENT_REDIRECT in body
    server_state = _server_state(body)
    flow = cleanup_and_get(session, mcp_oauth_sessions, server_state)
    assert flow is not None
    assert flow["client_state"] == "client-state"
    assert flow["client_id"] == registered["client_id"]
    assert flow["code_challenge"] == "client-challenge"


def test_authorize_escapes_an_attacker_controlled_client_name_and_redirect_uri(client):
    malicious_redirect = "https://client.example.test/cb?x=<script>alert(1)</script>"
    registration = client.post(
        "/oauth/register",
        json={"redirect_uris": [malicious_redirect], "client_name": "<script>alert(1)</script>"},
    ).json()

    response = _authorize(client, registration["client_id"], redirect_uri=malicious_redirect)

    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text


@pytest.mark.parametrize(
    ("redirect_uri", "host"),
    [
        ("https://claude.ai%2eevil.example/cb", "claude.ai.evil.example"),
        ("https://\u0441laude.ai/cb", "xn--laude-0ye.ai"),
        ("https:///cb", "cb"),
    ],
    ids=["percent-host", "homograph", "no-host"],
)
def test_the_consent_page_names_the_host_a_browser_would_reach(client, redirect_uri, host):
    registered = _register(client, redirect_uris=[redirect_uri])

    response = _authorize(client, registered["client_id"], redirect_uri=redirect_uri)

    assert response.status_code == 200
    assert f"<strong>{host}</strong>" in response.text


def test_the_consent_page_names_the_host_the_redirect_delivers_to_not_the_one_the_string_reads_as():
    # Registration refuses this URI, so the page is called directly: it is the one shape whose
    # raw string reads as claude.ai while the code is delivered to attacker.example.
    redirect_uri = "https://claude.ai\\@attacker.example/cb"
    delivered = urlsplit(auth.client_redirect(redirect_uri, "", code="c").headers["location"])

    page = mcp_oauth._consent_page("state", "Claude", redirect_uri).body.decode()

    assert delivered.hostname == "attacker.example"
    assert "<strong>attacker.example</strong>" in page
    assert "<strong>claude.ai</strong>" not in page


def test_the_consent_page_leads_with_the_host_and_marks_the_name_self_declared():
    page = mcp_oauth._consent_page("state", "Claude", CLIENT_REDIRECT).body.decode()

    assert page.index("<strong>client.example.test</strong>") < page.index("Claude")
    assert "self-declared" in page
    assert not any("Claude" in emphasised for emphasised in re.findall(r"<strong>(.*?)</strong>", page, re.S))
    assert "<strong>client.example.test</strong> is where you expect it to land." in page


def test_the_consent_page_says_when_a_client_gave_no_name():
    page = mcp_oauth._consent_page("state", "", CLIENT_REDIRECT).body.decode()

    assert "It gave no name." in page
    assert "self-declared" not in page


def test_authorize_refuses_a_redirect_uri_registered_before_the_check_tightened(client, session):
    smuggled = "https://claude.ai@attacker.example/cb"
    cleanup_and_store(
        session,
        mcp_registered_clients,
        "stale-client",
        {
            "client_secret": "secret",
            "redirect_uris": [smuggled],
            "client_name": "Claude",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
            "scope": "mcp",
            "expires_at": datetime.now(UTC) + timedelta(hours=1),
        },
    )

    response = _authorize(client, "stale-client", redirect_uri=smuggled)

    assert response.status_code == 400
    assert "server_state" not in response.text


def test_authorize_refuses_a_client_registered_before_allowed_redirect_hosts_was_set(client, session, monkeypatch):
    registered = _register(client, redirect_uris=[CLIENT_REDIRECT])
    monkeypatch.setattr(settings, "ALLOWED_REDIRECT_HOSTS", "claude.ai")

    response = _authorize(client, registered["client_id"], redirect_uri=CLIENT_REDIRECT)

    assert response.status_code == 400
    assert "ALLOWED_REDIRECT_HOSTS" in response.json()["detail"]
    assert "server_state" not in response.text
    assert "location" not in response.headers
    assert session.exec(select(func.count()).select_from(mcp_oauth_sessions.model)).one() == 0


def test_refresh_family_issued_before_allowed_redirect_hosts_still_rotates(client, session, monkeypatch):
    registered = _register(client, redirect_uris=[CLIENT_REDIRECT])
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()

    monkeypatch.setattr(settings, "ALLOWED_REDIRECT_HOSTS", "claude.ai")
    rotated = _refresh(client, issued["refresh_token"], registered["client_id"])

    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["refresh_token"] != issued["refresh_token"]


def test_authorize_logs_a_bounded_prefix_of_a_stored_unsafe_redirect_uri(client, session, caplog):
    smuggled = "https://claude.ai@attacker.example/" + "\x01" * 2000
    cleanup_and_store(
        session,
        mcp_registered_clients,
        "stale-client",
        {
            "client_secret": "secret",
            "redirect_uris": [smuggled],
            "client_name": "Claude",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
            "scope": "mcp",
            "expires_at": datetime.now(UTC) + timedelta(hours=1),
        },
    )

    with caplog.at_level(logging.WARNING, logger="backend.mcp_oauth"):
        _authorize(client, "stale-client", redirect_uri=smuggled)

    [record] = [record for record in caplog.records if "stored unsafe redirect_uri" in record.getMessage()]
    assert len(record.getMessage()) < auth.MAX_LOGGED_CHARS + 200


def test_authorize_confirm_sends_the_browser_to_google(client, session):
    registered = _register(client)
    consent = _authorize(client, registered["client_id"])
    server_state = _server_state(consent.text)

    response = client.post(
        "/oauth/authorize/confirm", data={"server_state": server_state}, headers={"Origin": BASE_URL}
    )

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(google_login.AUTHORIZATION_URL)
    query = _query(location)
    assert query["state"] == server_state
    flow = cleanup_and_get(session, mcp_oauth_sessions, server_state)
    assert query["code_challenge"] == s256_challenge(flow["google_code_verifier"])
    assert query["redirect_uri"] == settings.GOOGLE_AUTH_REDIRECT_URI
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{auth.MCP_FLOW_COOKIE}={server_state};")
    for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
        assert attribute in cookie
    assert "Domain=" not in cookie


def test_authorize_confirm_refuses_an_unknown_or_expired_state(client):
    response = client.post(
        "/oauth/authorize/confirm", data={"server_state": "no-such-state"}, headers={"Origin": BASE_URL}
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Sign-in expired: start again from the connector."


@pytest.mark.parametrize("origin", [None, "https://attacker.example.test"], ids=["missing", "foreign"])
def test_authorize_confirm_refuses_a_cross_site_submission_even_with_a_valid_state(client, origin):
    """A lure page cannot silently drive the confirm step: only Reli's own origin may submit it.

    ``server_state`` is not attacker-secret — an attacker can read one out of their own consent
    page by running the authorize step themselves — so the origin check, not the state's opacity,
    is what stops a cross-site auto-submitting form from completing the flow unseen.
    """
    registered = _register(client)
    consent = _authorize(client, registered["client_id"])
    server_state = _server_state(consent.text)
    headers = {"Origin": origin} if origin else {}

    response = client.post("/oauth/authorize/confirm", data={"server_state": server_state}, headers=headers)

    assert response.status_code == 400
    assert "set-cookie" not in response.headers
    # The flow is still live: a legitimate retry from Reli's own page still works.
    assert (
        client.post(
            "/oauth/authorize/confirm", data={"server_state": server_state}, headers={"Origin": BASE_URL}
        ).status_code
        == 302
    )


def test_authorize_refuses_an_unregistered_client(client):
    response = client.get(
        "/oauth/authorize", params={"client_id": "nobody", "redirect_uri": CLIENT_REDIRECT, "code_challenge": "c"}
    )

    assert response.status_code == 400
    assert "register first" in response.json()["detail"]


def test_authorize_refuses_a_redirect_uri_the_client_did_not_register(client):
    registered = _register(client)

    response = client.get(
        "/oauth/authorize",
        params={
            "client_id": registered["client_id"],
            "redirect_uri": "https://elsewhere.example.test/cb",
            "code_challenge": "c",
        },
    )

    assert response.status_code == 400
    assert "not registered" in response.json()["detail"]


@pytest.mark.parametrize(
    "override",
    [{"response_type": "token"}, {"code_challenge_method": "plain"}, {"code_challenge": ""}, {"redirect_uri": ""}],
    ids=["response-type", "plain-pkce", "no-challenge", "no-redirect"],
)
def test_authorize_insists_on_code_and_s256(client, override):
    registered = _register(client)
    params = {"client_id": registered["client_id"], "redirect_uri": CLIENT_REDIRECT, "code_challenge": "c", **override}

    assert client.get("/oauth/authorize", params=params).status_code == 400


# --- Tokens ------------------------------------------------------------------


def test_a_code_exchanges_for_a_jwt_the_mcp_endpoint_accepts(client, session):
    registered = _register(client)
    verifier = secrets.token_urlsafe(64)
    code = _seed_code(session, registered["client_id"], verifier)

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier=verifier)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["scope"] == "mcp"
    assert body["expires_in"] == 3600 == auth.MCP_JWT_EXPIRY_SECONDS
    assert body["refresh_token"]
    claims = auth.decode_jwt(body["access_token"], audience="mcp")
    assert claims["sub"] == "1234567890"
    assert claims["email"] == "owner@example.com"


def test_a_client_that_did_not_register_refresh_token_gets_no_refresh_token(client, session):
    registered = _register(client, grant_types=["authorization_code"])
    code = _seed_code(session, registered["client_id"], "verifier")

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    assert response.status_code == 200, response.text
    assert "refresh_token" not in response.json()
    claims = auth.admit(response.json()["access_token"], audience="mcp")
    assert claims["email"] == "owner@example.com"
    [row] = session.exec(select(McpRefreshTokenRecord)).all()
    assert row.family_id == claims["fid"]
    assert claims["exp"] <= row.expires_at.timestamp() <= claims["exp"] + 60
    session.rollback()
    promoted = cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["expires_at"]
    assert promoted > datetime.now(UTC) + timedelta(seconds=mcp_oauth.UNUSED_CLIENT_TTL_SECONDS)


def test_deleting_the_family_of_a_client_that_cannot_refresh_ends_its_access_token(client, session):
    registered = _register(client, grant_types=["authorization_code"])
    tokens = []
    for code in ("first-code", "second-code"):
        _seed_code(session, registered["client_id"], "verifier", code=code)
        issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
        tokens.append(issued["access_token"])
    family_id = auth.admit(tokens[0], audience="mcp")["fid"]

    session.execute(text("DELETE FROM mcp_refresh_tokens WHERE family_id = :f"), {"f": family_id})
    session.commit()

    with pytest.raises(auth.CredentialRefused) as refused:
        auth.admit(tokens[0], audience="mcp")
    assert refused.value.reason is auth.Refusal.REVOKED
    assert auth.admit(tokens[1], audience="mcp")["fid"] != family_id


def test_a_refresh_grant_is_refused_for_a_client_that_did_not_register_refresh_token(client, session):
    """A family issued before the grant types were enforced cannot keep refreshing for such a client."""
    registered = _register(client, grant_types=["authorization_code"])
    cleanup_and_store(
        session,
        mcp_refresh_tokens,
        "legacy-token",
        {
            "user_id": "legacy-user",
            "client_id": registered["client_id"],
            "scope": "mcp",
            "family_id": "legacy-family",
            "expires_at": datetime.now(UTC) + timedelta(days=30),
        },
    )

    response = _refresh(client, "legacy-token", registered["client_id"])

    assert response.status_code == 400
    assert response.json()["error"] == "unauthorized_client"
    assert session.exec(select(func.count()).select_from(McpRefreshTokenRecord)).one() == 1


def test_a_code_exchange_is_refused_for_a_client_that_did_not_register_authorization_code(client, session):
    """A client without the authorization_code grant cannot redeem a code, and leaves the code unconsumed."""
    registered = _register(client, grant_types=["refresh_token"])
    code = _seed_code(session, registered["client_id"], "verifier")

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    assert response.status_code == 400
    assert response.json()["error"] == "unauthorized_client"
    assert "authorization_code" in response.json()["error_description"]
    assert "re-register" in response.json()["error_description"]
    assert cleanup_and_get(session, mcp_auth_codes, code) is not None
    assert session.exec(select(func.count()).select_from(McpRefreshTokenRecord)).one() == 0


def test_a_code_exchange_issues_tokens_without_a_response(client, session):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")

    issued = mcp_oauth._exchange_authorization_code(
        session, code, CLIENT_REDIRECT, registered["client_id"], "", "verifier"
    )

    assert issued.scope == "mcp"
    assert issued.expires_in == auth.MCP_JWT_EXPIRY_SECONDS
    assert auth.decode_jwt(issued.access_token, audience="mcp")["sub"] == "1234567890"
    assert cleanup_and_get(session, mcp_refresh_tokens, issued.refresh_token)["client_id"] == registered["client_id"]


def test_a_code_exchanges_once(client, session):
    registered = _register(client)
    verifier = secrets.token_urlsafe(64)
    code = _seed_code(session, registered["client_id"], verifier)
    assert _token(client, code=code, client_id=registered["client_id"], code_verifier=verifier).status_code == 200

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier=verifier)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "re-authorise" in response.json()["error_description"]


@pytest.mark.parametrize(
    "grant_types",
    [("authorization_code", "refresh_token"), ("authorization_code",)],
    ids=["with-refresh", "without-refresh"],
)
def test_a_replayed_code_revokes_its_whole_family_including_after_rotation(client, session, grant_types):
    """OAuth 2.1 §4.1.3: a second valid exchange of a spent code revokes every token from that sign-in."""
    registered = _register(client, grant_types=grant_types)
    code = _seed_code(session, registered["client_id"], "verifier")
    form = {"code": code, "client_id": registered["client_id"], "code_verifier": "verifier"}
    first = _token(client, **form).json()
    latest = (
        _refresh(client, first["refresh_token"], registered["client_id"]).json() if "refresh_token" in first else first
    )
    first_claims = auth.decode_jwt(first["access_token"], audience="mcp")
    latest_claims = auth.decode_jwt(latest["access_token"], audience="mcp")
    assert auth.is_revoked(first_claims) is False
    assert auth.is_revoked(latest_claims) is False

    replay = _token(client, **form)

    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert "re-authorise" in replay.json()["error_description"]
    assert auth.is_revoked(first_claims) is True
    assert auth.is_revoked(latest_claims) is True
    if "refresh_token" in latest:
        assert _refresh(client, latest["refresh_token"], registered["client_id"]).status_code == 400


@pytest.mark.parametrize(
    ("override", "expected_status"),
    [
        ({"code_verifier": "wrong-verifier"}, 400),
        ({"code_verifier": ""}, 400),
        ({"redirect_uri": "https://other.example.test/callback"}, 400),
        ({"client_id": "other-client"}, 400),
        ({"client_secret": "wrong-secret"}, 401),
    ],
    ids=["wrong-verifier", "empty-verifier", "wrong-redirect", "wrong-client", "wrong-secret"],
)
def test_an_invalid_replay_of_a_spent_code_is_refused_and_leaves_tokens_live(
    client, session, override, expected_status
):
    registered = _register(client, auth_method="client_secret_post")
    code = _seed_code(session, registered["client_id"], "verifier")
    form = {
        "code": code,
        "client_id": registered["client_id"],
        "code_verifier": "verifier",
        "client_secret": registered["client_secret"],
    }
    first = _token(client, **form).json()
    first_claims = auth.decode_jwt(first["access_token"], audience="mcp")

    refused = _token(client, **{**form, **override})

    assert refused.status_code == expected_status
    assert auth.is_revoked(first_claims) is False
    assert _token(client, **form).status_code == 400
    assert auth.is_revoked(first_claims) is True


@pytest.mark.parametrize(
    "override",
    [{"code_verifier": "wrong-verifier"}, {"redirect_uri": "https://client.example.test/other"}],
    ids=["wrong-verifier", "wrong-redirect"],
)
def test_a_code_mismatch_still_burns_the_code(racing_client, session, override):
    registered = _register(racing_client, redirect_uris=(CLIENT_REDIRECT, "https://client.example.test/other"))
    code = _seed_code(session, registered["client_id"], "verifier")
    form = {"code": code, "client_id": registered["client_id"], "code_verifier": "verifier"}

    assert _token(racing_client, **{**form, **override}).status_code == 400
    assert _token(racing_client, **form).status_code == 400


def test_a_full_refresh_token_store_leaves_the_code_redeemable(racing_client, session, monkeypatch):
    registered = _register(racing_client)
    code = _seed_code(session, registered["client_id"], "verifier")
    form = {"code": code, "client_id": registered["client_id"], "code_verifier": "verifier"}

    monkeypatch.setattr(mcp_oauth, "mcp_refresh_tokens", replace(mcp_refresh_tokens, max_entries=0))
    assert _token(racing_client, **form).status_code == 503

    monkeypatch.setattr(mcp_oauth, "mcp_refresh_tokens", mcp_refresh_tokens)
    redeemed = _token(racing_client, **form)
    assert redeemed.status_code == 200, redeemed.text


def test_a_wrong_verifier_fails_pkce(client, session):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "the-right-verifier")

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier="the-wrong-verifier")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "PKCE" in response.json()["error_description"]


@pytest.mark.parametrize(
    ("method", "verifier"),
    [("plain", "verifier"), ("", ""), ("s256", "verifier")],
    ids=["plain", "empty", "lowercase"],
)
def test_a_code_with_non_s256_challenge_method_is_refused(client, session, method, verifier):
    """PKCE fails closed: a stored code whose method is not S256 is refused and burned."""
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier", code_challenge_method=method)

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier=verifier)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert cleanup_and_get(session, mcp_auth_codes, code) is None
    assert session.exec(select(func.count()).select_from(McpRefreshTokenRecord)).one() == 0


def test_a_code_is_bound_to_the_client_it_was_minted_for(client, session):
    owner = _register(client)
    other = _register(client)
    code = _seed_code(session, owner["client_id"], "verifier")

    response = _token(client, code=code, client_id=other["client_id"], code_verifier="verifier")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_an_unsupported_grant_type_is_named(client):
    response = client.post("/oauth/token", data={"grant_type": "password"})

    assert response.status_code == 400
    assert response.json()["error"] == "unsupported_grant_type"


def test_a_code_is_bound_to_the_redirect_uri_it_was_authorised_with(client, session):
    registered = _register(client, redirect_uris=(CLIENT_REDIRECT, "https://client.example.test/other"))
    code = _seed_code(session, registered["client_id"], "verifier", redirect_uri=CLIENT_REDIRECT)

    response = _token(
        client,
        code=code,
        client_id=registered["client_id"],
        code_verifier="verifier",
        redirect_uri="https://client.example.test/other",
    )

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "redirect_uri" in response.json()["error_description"]


def test_a_wrong_secret_does_not_consume_the_code(client, session):
    """The client is authenticated before its code is consumed: a typo costs one attempt, not a sign-in."""
    registered = _register(client, auth_method="client_secret_post")
    code = _seed_code(session, registered["client_id"], "verifier")

    wrong = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier", client_secret="no")
    assert wrong.status_code == 401
    assert wrong.json()["error"] == "invalid_client"

    right = _token(
        client,
        code=code,
        client_id=registered["client_id"],
        code_verifier="verifier",
        client_secret=registered["client_secret"],
    )
    assert right.status_code == 200, right.text


def test_a_client_secret_is_stored_as_its_digest_which_does_not_authenticate(client, session):
    registered = _register(client, auth_method="client_secret_post")
    stored = cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["client_secret"]
    assert stored == credential_digest(registered["client_secret"])
    code = _seed_code(session, registered["client_id"], "verifier")

    response = _token(
        client, code=code, client_id=registered["client_id"], code_verifier="verifier", client_secret=stored
    )

    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


def test_a_wrong_secret_does_not_consume_the_refresh_token(client, session):
    registered = _register(client, auth_method="client_secret_post")
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(
        client,
        code=code,
        client_id=registered["client_id"],
        code_verifier="verifier",
        client_secret=registered["client_secret"],
    ).json()

    wrong = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": issued["refresh_token"],
            "client_id": registered["client_id"],
            "client_secret": "no",
        },
    )
    assert wrong.status_code == 401
    assert wrong.json()["error"] == "invalid_client"

    right = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": issued["refresh_token"],
            "client_id": registered["client_id"],
            "client_secret": registered["client_secret"],
        },
    )
    assert right.status_code == 200, right.text
    assert right.json()["refresh_token"] != issued["refresh_token"]


def test_the_database_holds_a_digest_the_token_endpoint_will_not_redeem(client, session):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()

    row = session.exec(select(McpRefreshTokenRecord)).one()

    assert row.refresh_token == credential_digest(issued["refresh_token"])
    assert issued["refresh_token"] not in row.model_dump().values()
    from_the_database = _refresh(client, row.refresh_token, registered["client_id"])
    assert from_the_database.status_code == 400
    assert from_the_database.json()["error"] == "invalid_grant"
    from_the_client = _refresh(client, issued["refresh_token"], registered["client_id"])
    assert from_the_client.status_code == 200
    assert from_the_client.json()["refresh_token"] != issued["refresh_token"]


def test_a_refresh_token_rotates(client, session):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    first = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()

    response = _refresh(client, first["refresh_token"], registered["client_id"])

    assert response.status_code == 200
    second = response.json()
    assert second["refresh_token"] != first["refresh_token"]
    assert second["scope"] == "mcp"
    assert auth.decode_jwt(second["access_token"], audience="mcp")["sub"] == "1234567890"

    replay = _refresh(client, first["refresh_token"], registered["client_id"])
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_a_refresh_token_family_starts_at_the_code_exchange_and_survives_rotation(client, session):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    first = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    second = _refresh(client, first["refresh_token"], registered["client_id"]).json()

    consumed = cleanup_and_get(session, mcp_refresh_tokens, first["refresh_token"])
    live = cleanup_and_get(session, mcp_refresh_tokens, second["refresh_token"])

    assert consumed is not None and live is not None
    assert consumed["family_id"] == live["family_id"]
    assert consumed["consumed_at"] is not None
    assert live["consumed_at"] is None
    assert consumed["user_id"] is None
    assert user_identity(session, live["user_id"]) == ("1234567890", "owner@example.com")

    other_code = _seed_code(session, registered["client_id"], "verifier", code="other-code")
    other = _token(client, code=other_code, client_id=registered["client_id"], code_verifier="verifier").json()
    other_row = cleanup_and_get(session, mcp_refresh_tokens, other["refresh_token"])
    assert other_row is not None
    assert other_row["family_id"] != live["family_id"]


def test_a_replayed_refresh_token_revokes_its_whole_family(client, session):
    """OAuth 2.1 §4.3.1: a rotated-away token presented again means it leaked, and the live one may have too."""
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    first = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    second = _refresh(client, first["refresh_token"], registered["client_id"]).json()
    third = _refresh(client, second["refresh_token"], registered["client_id"]).json()

    replay = _refresh(client, first["refresh_token"], registered["client_id"])

    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"
    assert "re-authorise" in replay.json()["error_description"]
    live = _refresh(client, third["refresh_token"], registered["client_id"])
    assert live.status_code == 400
    assert live.json()["error"] == "invalid_grant"
    for issued in (first, second, third):
        assert cleanup_and_get(session, mcp_refresh_tokens, issued["refresh_token"]) is None
    with Session(get_engine()) as own:
        assert own.exec(select(func.count()).select_from(McpRefreshTokenRecord)).one() == 0


def test_a_replayed_refresh_token_also_ends_the_familys_access_tokens(client, session):
    """#1808: the access token that leaked with a replayed refresh token dies with its family, and
    another connector's family stays live."""
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    first = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    second = _refresh(client, first["refresh_token"], registered["client_id"]).json()
    claims = [auth.decode_jwt(issued["access_token"], audience="mcp") for issued in (first, second)]
    family_id = cleanup_and_get(session, mcp_refresh_tokens, second["refresh_token"])["family_id"]
    assert [c["fid"] for c in claims] == [family_id, family_id]
    assert [auth.is_revoked(c) for c in claims] == [False, False]
    other_connector = _register(client)
    other_code = _seed_code(session, other_connector["client_id"], "verifier", code="other-code")
    other = _token(client, code=other_code, client_id=other_connector["client_id"], code_verifier="verifier").json()
    other_claims = auth.decode_jwt(other["access_token"], audience="mcp")
    assert other_claims["fid"] != family_id

    assert _refresh(client, first["refresh_token"], registered["client_id"]).status_code == 400

    assert [auth.is_revoked(c) for c in claims] == [True, True]
    assert auth.is_revoked(other_claims) is False


def test_a_rotation_at_the_live_cap_is_not_refused_but_a_new_sign_in_is(client, session, monkeypatch):
    """A rotation frees the live slot it fills, so consumed tokens can no longer lock the owner out (#1804);
    only a new family meets the cap."""
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    first = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()

    monkeypatch.setattr(mcp_oauth, "mcp_refresh_tokens", replace(mcp_refresh_tokens, max_entries=1))
    rotated = _refresh(client, first["refresh_token"], registered["client_id"])

    assert rotated.status_code == 200
    assert rotated.json()["refresh_token"] != first["refresh_token"]
    assert cleanup_and_get(session, mcp_refresh_tokens, first["refresh_token"])["consumed_at"] is not None

    code = _seed_code(session, registered["client_id"], "verifier")
    refused = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    assert refused.status_code == 503
    assert refused.json() == {"detail": "Server is at capacity; try again later"}


def test_two_concurrent_redeems_of_one_code_yield_one_token_and_revoke_the_family(racing_client, session, monkeypatch):
    registered = _register(racing_client)
    code = _seed_code(session, registered["client_id"], "verifier")
    stop_racing = _racing_peek(monkeypatch, mcp_auth_codes)

    def redeem(client):
        return _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    responses = _race(racing_client, [redeem, redeem])

    assert sorted(response.status_code for response in responses) == [200, 400]
    won = next(response for response in responses if response.status_code == 200)
    lost = next(response for response in responses if response.status_code == 400)
    assert lost.json()["error"] == "invalid_grant"
    stop_racing()
    assert auth.is_revoked(auth.decode_jwt(won.json()["access_token"], audience="mcp")) is True
    assert _refresh(racing_client, won.json()["refresh_token"], registered["client_id"]).status_code == 400


def test_a_replay_arriving_before_the_winner_stores_its_family_still_revokes(racing_client, session, monkeypatch):
    """The winner holds the code's row lock until the family commits, so a replay that arrives in
    between waits on that lock and then sees the committed family to revoke."""
    registered = _register(racing_client)
    code = _seed_code(session, registered["client_id"], "verifier")
    winner_consumed = threading.Event()
    loser_blocked = threading.Event()
    real_issue = mcp_oauth._issue_tokens

    def slow_issue(db_session, *args, **kwargs):
        winner_consumed.set()
        deadline = time.monotonic() + 15
        while not is_blocking_another(db_session):
            assert time.monotonic() < deadline, "the replay never waited on the winner's code lock"
            time.sleep(0.01)
        loser_blocked.set()
        return real_issue(db_session, *args, **kwargs)

    monkeypatch.setattr(mcp_oauth, "_issue_tokens", slow_issue)

    def redeem():
        return _token(racing_client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    with ThreadPoolExecutor(2) as pool:
        winner = pool.submit(redeem)
        assert winner_consumed.wait(10)
        loser = pool.submit(redeem)
        won = winner.result(timeout=30)
        lost = loser.result(timeout=30)

    assert loser_blocked.is_set()
    assert won.status_code == 200
    assert lost.status_code == 400
    assert lost.json()["error"] == "invalid_grant"
    assert auth.is_revoked(auth.decode_jwt(won.json()["access_token"], audience="mcp")) is True


def test_a_replayed_code_during_a_rotation_revokes_the_rotated_tokens(racing_client, session, monkeypatch):
    """A replay whose delete waits on an in-flight rotation must also delete the replacement that
    rotation commits before the replay returns."""
    registered = _register(racing_client)
    code = _seed_code(session, registered["client_id"], "verifier")
    form = {"code": code, "client_id": registered["client_id"], "code_verifier": "verifier"}
    first = _token(racing_client, **form).json()
    rotation_consumed = threading.Event()
    replay_blocked = threading.Event()
    real_issue = mcp_oauth._issue_tokens

    def slow_issue(db_session, *args, **kwargs):
        rotation_consumed.set()
        deadline = time.monotonic() + 15
        while not is_blocking_another(db_session):
            assert time.monotonic() < deadline, "the replay never waited on the rotation's refresh lock"
            time.sleep(0.01)
        replay_blocked.set()
        return real_issue(db_session, *args, **kwargs)

    monkeypatch.setattr(mcp_oauth, "_issue_tokens", slow_issue)

    with ThreadPoolExecutor(2) as pool:
        rotation = pool.submit(lambda: _refresh(racing_client, first["refresh_token"], registered["client_id"]))
        assert rotation_consumed.wait(10)
        replay = pool.submit(lambda: _token(racing_client, **form))
        rotated = rotation.result(timeout=30)
        replayed = replay.result(timeout=30)

    monkeypatch.setattr(mcp_oauth, "_issue_tokens", real_issue)
    assert replay_blocked.is_set()
    assert rotated.status_code == 200
    assert replayed.status_code == 400
    assert replayed.json()["error"] == "invalid_grant"
    assert auth.is_revoked(auth.decode_jwt(first["access_token"], audience="mcp")) is True
    assert auth.is_revoked(auth.decode_jwt(rotated.json()["access_token"], audience="mcp")) is True
    assert _refresh(racing_client, rotated.json()["refresh_token"], registered["client_id"]).status_code == 400


def test_two_concurrent_redeems_of_one_refresh_token_yield_one_token_and_revoke_the_family(
    racing_client, session, monkeypatch
):
    """The loser's revocation must reach the winner's replacement, which the one-transaction rotation guarantees."""
    registered = _register(racing_client)
    code = _seed_code(session, registered["client_id"], "verifier")
    first = _token(racing_client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    stop_racing = _racing_peek(monkeypatch, mcp_refresh_tokens)

    def rotate(client):
        return _refresh(client, first["refresh_token"], registered["client_id"])

    responses = _race(racing_client, [rotate, rotate])

    assert sorted(response.status_code for response in responses) == [200, 400]
    won = next(response for response in responses if response.status_code == 200)
    stop_racing()
    revoked = _refresh(racing_client, won.json()["refresh_token"], registered["client_id"])
    assert revoked.status_code == 400
    assert revoked.json()["error"] == "invalid_grant"


def test_a_refresh_token_is_bound_to_the_client_it_was_issued_to(client, session):
    owner = _register(client)
    other = _register(client)
    code = _seed_code(session, owner["client_id"], "verifier")
    issued = _token(client, code=code, client_id=owner["client_id"], code_verifier="verifier").json()

    response = _refresh(client, issued["refresh_token"], other["client_id"])

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "client_id" in response.json()["error_description"]
    # The refused attempt did not consume it: the owner still holds a live refresh token.
    assert _refresh(client, issued["refresh_token"], owner["client_id"]).status_code == 200


# --- Revocation (REL-002) -----------------------------------------------------


def test_refresh_exchange_refuses_a_de_allowlisted_email_and_revokes_the_family(client, session, monkeypatch):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "someone-else@example.com")

    response = _refresh(client, issued["refresh_token"], registered["client_id"])

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert cleanup_and_get(session, mcp_refresh_tokens, issued["refresh_token"]) is None
    assert session.exec(select(McpUserRecord)).all() == []


def test_a_refresh_mints_from_the_identity_mcp_users_holds_at_refresh_time(client, session, monkeypatch):
    """#1825: the refresh token holds no identity, so the account's current email is what the
    allowlist re-check and the JWT see."""
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    session.execute(text("UPDATE mcp_users SET email = 'renamed@example.com'"))
    session.commit()
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "renamed@example.com")

    response = _refresh(client, issued["refresh_token"], registered["client_id"])

    assert response.status_code == 200, response.text
    claims = auth.decode_jwt(response.json()["access_token"], audience="mcp")
    assert (claims["sub"], claims["email"]) == ("1234567890", "renamed@example.com")


def test_a_refresh_token_whose_account_is_gone_revokes_its_family(client, session):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    session.execute(text("DELETE FROM mcp_users"))
    session.commit()

    response = _refresh(client, issued["refresh_token"], registered["client_id"])

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert session.exec(select(func.count()).select_from(McpRefreshTokenRecord)).one() == 0


def test_refresh_exchange_with_allowed_emails_emptied_still_revokes_the_family(client, session, monkeypatch):
    """`/oauth/token` gates on `SECRET_KEY` alone, not the whole sign-in settings list: an emptied
    allowlist must reach `_issue_tokens`, where the family is revoked, rather than answer
    501 with the token left in the store to come alive again once `ALLOWED_EMAILS` is repopulated."""
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "")

    response = _refresh(client, issued["refresh_token"], registered["client_id"])

    assert response.status_code == 400, response.text
    assert response.json()["error"] == "invalid_grant"
    assert cleanup_and_get(session, mcp_refresh_tokens, issued["refresh_token"]) is None


def test_authorization_code_exchange_refuses_a_de_allowlisted_email(client, session, monkeypatch):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "someone-else@example.com")

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    # Nothing was promoted: an account outside the allowlist never holds a registration past its hour.
    not_promoted = cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["expires_at"]
    assert not_promoted < datetime.now(UTC) + timedelta(hours=2)


def test_refresh_exchange_refuses_an_unlisted_subject_and_revokes_the_family(client, session, monkeypatch):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    issued = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "9999999999")

    response = _refresh(client, issued["refresh_token"], registered["client_id"])

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert response.json()["error_description"] == auth.ACCOUNT_NOT_ALLOWED
    assert cleanup_and_get(session, mcp_refresh_tokens, issued["refresh_token"]) is None
    assert session.exec(select(McpUserRecord)).all() == []


def test_authorization_code_exchange_refuses_an_unlisted_subject(client, session, monkeypatch):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "9999999999")

    response = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier")

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert response.json()["error_description"] == auth.ACCOUNT_NOT_ALLOWED
    not_promoted = cleanup_and_get(session, mcp_registered_clients, registered["client_id"])["expires_at"]
    assert not_promoted < datetime.now(UTC) + timedelta(hours=2)


def test_rotation_preserves_the_familys_original_expiry_instead_of_renewing_it(client, session):
    registered = _register(client)
    code = _seed_code(session, registered["client_id"], "verifier")
    first = _token(client, code=code, client_id=registered["client_id"], code_verifier="verifier").json()
    second = _refresh(client, first["refresh_token"], registered["client_id"]).json()
    second_expiry = cleanup_and_get(session, mcp_refresh_tokens, second["refresh_token"])["expires_at"]

    third = _refresh(client, second["refresh_token"], registered["client_id"]).json()
    third_expiry = cleanup_and_get(session, mcp_refresh_tokens, third["refresh_token"])["expires_at"]

    assert third_expiry == second_expiry


# --- End to end --------------------------------------------------------------


def _google_token_response(request):
    id_token = jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "sub": "1234567890",
            "email": "Owner@Example.com",
            "email_verified": True,
            "exp": datetime.now(UTC) + timedelta(seconds=300),
        },
        "a-google-key-whose-signature-is-never-checked",
        algorithm="HS256",
    )
    return httpx.Response(200, json={"access_token": "never-read", "id_token": id_token})


def test_register_authorize_callback_and_token_end_to_end(client, monkeypatch):
    monkeypatch.setattr(
        google_login, "_http_client", lambda: httpx.Client(transport=httpx.MockTransport(_google_token_response))
    )
    registered = _register(client)
    verifier = secrets.token_urlsafe(64)

    consent = client.get(
        "/oauth/authorize",
        params={
            "client_id": registered["client_id"],
            "redirect_uri": CLIENT_REDIRECT,
            "state": "client-state",
            "code_challenge": s256_challenge(verifier),
            "code_challenge_method": "S256",
        },
    )
    server_state = _server_state(consent.text)
    to_google = client.post(
        "/oauth/authorize/confirm", data={"server_state": server_state}, headers={"Origin": BASE_URL}
    )
    assert _query(to_google.headers["location"])["state"] == server_state

    # The test client talks plain http, so it would not resend the ``Secure`` cookie by itself.
    flow_cookie = {"Cookie": f"{auth.MCP_FLOW_COOKIE}={to_google.cookies[auth.MCP_FLOW_COOKIE]}"}
    back_from_google = client.get(
        "/api/auth/google/callback", params={"code": "google-code", "state": server_state}, headers=flow_cookie
    )
    assert back_from_google.status_code == 302
    to_client = _query(back_from_google.headers["location"])
    assert to_client["state"] == "client-state"

    tokens = _token(client, code=to_client["code"], client_id=registered["client_id"], code_verifier=verifier)

    assert tokens.status_code == 200, tokens.text
    claims = auth.decode_jwt(tokens.json()["access_token"], audience="mcp")
    assert claims["email"] == "owner@example.com"
    assert claims["aud"] == "mcp"
