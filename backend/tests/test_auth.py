"""The JWTs Reli mints, Google's callback and the web session: who gets in, who is turned away, what is logged.

The router is built onto a fresh ``FastAPI()`` with ``auth.open_db_session`` bound to the fixture session
and the web view's check applied, so the tests also prove ``/api/auth/`` is exempt from it — without
the exemption every request below would be 401. Google is ``httpx.MockTransport`` throughout.
"""

import logging
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from backend import auth, google_login, web_sign_in, web_view_auth
from backend.config import settings
from backend.oauth_state import (
    RevokedTokenRecord,
    Store,
    cleanup_and_get,
    cleanup_and_store,
    mcp_auth_codes,
    mcp_oauth_sessions,
    revoked_tokens,
    web_oauth_sessions,
)

SECRET_KEY = "a-test-secret-key-that-is-forty-eight-chars-long"
CLIENT_ID = "client-id.apps.googleusercontent.com"
CLIENT_REDIRECT = "https://client.example.test/callback"


@pytest.fixture()
def sign_in_settings(monkeypatch):
    monkeypatch.setattr(settings, "SECRET_KEY", SECRET_KEY)
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "Owner@Example.com")
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "s3cret-client-secret")
    monkeypatch.setattr(settings, "GOOGLE_AUTH_REDIRECT_URI", "https://reli.example.test/api/auth/google/callback")


@pytest.fixture()
def client(session, monkeypatch, sign_in_settings):
    @contextmanager
    def _fixture_session():
        yield session

    monkeypatch.setattr(auth, "open_db_session", _fixture_session)
    app = FastAPI()
    app.include_router(web_sign_in.router)
    web_view_auth.add_web_view_auth(app)
    return TestClient(app, follow_redirects=False)


@pytest.fixture()
def google(monkeypatch):
    """A Google whose token endpoint answers with the given handler; ``seen`` collects the requests."""
    seen: list[httpx.Request] = []

    def install(handler):
        def recording(request):
            seen.append(request)
            return handler(request)

        monkeypatch.setattr(
            google_login, "_http_client", lambda: httpx.Client(transport=httpx.MockTransport(recording))
        )
        return seen

    return install


def _id_token(email="owner@example.com", subject="1234567890"):
    return jwt.encode(
        {
            "iss": "https://accounts.google.com",
            "aud": CLIENT_ID,
            "sub": subject,
            "email": email,
            "email_verified": True,
            "exp": datetime.now(UTC) + timedelta(seconds=300),
        },
        "a-google-key-whose-signature-is-never-checked",
        algorithm="HS256",
    )


def _seed_flow(session, state="server-state", client_state="client-state"):
    cleanup_and_store(
        session,
        mcp_oauth_sessions,
        state,
        {
            "client_state": client_state,
            "redirect_uri": CLIENT_REDIRECT,
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
            "client_id": "client-1",
            "scope": "mcp",
            "google_code_verifier": "verifier",
            "expires_at": datetime.now(UTC) + timedelta(minutes=10),
        },
    )


def _seed_web_flow(session, state="web-state"):
    cleanup_and_store(
        session,
        web_oauth_sessions,
        state,
        {"google_code_verifier": "verifier", "expires_at": datetime.now(UTC) + timedelta(minutes=10)},
    )


def _location_query(response, base=CLIENT_REDIRECT):
    location = response.headers["location"]
    assert location.startswith(base + "?")
    return {key: values[0] for key, values in parse_qs(urlsplit(location).query).items()}


def _flow_cookie(state="server-state"):
    return {"Cookie": f"{auth.MCP_FLOW_COOKIE}={state}"}


def _web_flow_cookie(state="web-state"):
    return {"Cookie": f"{auth.WEB_FLOW_COOKIE}={state}"}


def _session_cookie(response):
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(auth.SESSION_COOKIE + "=")
    return cookie


# --- JWTs ------------------------------------------------------------------


def test_a_token_round_trips_for_its_audience_only(sign_in_settings):
    token = auth.create_jwt("1234567890", "owner@example.com", audience="mcp")

    claims = auth.decode_jwt(token, audience="mcp")
    assert claims["sub"] == "1234567890"
    assert claims["email"] == "owner@example.com"
    assert claims["jti"]

    with pytest.raises(jwt.InvalidTokenError):
        auth.decode_jwt(token, audience="web")


def test_a_token_is_refused_by_a_deploy_with_another_issuer(sign_in_settings, monkeypatch):
    """Two deploys sharing ``SECRET_KEY`` do not accept each other's tokens (#1697)."""
    token = auth.create_jwt("1234567890", "owner@example.com", audience="mcp")
    assert auth.decode_jwt(token, audience="mcp")["iss"] == "https://reli.example.test"

    monkeypatch.setattr(settings, "RELI_BASE_URL", "https://staging.example.test")
    with pytest.raises(jwt.InvalidIssuerError):
        auth.decode_jwt(token, audience="mcp")


def test_the_staging_compose_signs_and_issues_with_its_own_variables():
    """The self-hosted staging and production deploys read one ``.env``, so the key and both inputs of
    ``base_url()`` must come from different host variables there, or each accepts the other's tokens
    (#1697, #1813)."""
    root = Path(__file__).resolve().parents[2]

    def host_variables(compose_file: str, service: str, name: str) -> set[str]:
        environment = yaml.safe_load((root / compose_file).read_text())["services"][service]["environment"]
        [entry] = [entry for entry in environment if entry.startswith(f"{name}=")]
        return set(re.findall(r"\$\{(\w+)", entry))

    for name in ("SECRET_KEY", "RELI_BASE_URL", "GOOGLE_AUTH_REDIRECT_URI"):
        production = host_variables("docker-compose.yml", "reli", name)
        staging = host_variables("docker-compose.staging.yml", "reli-staging", name)
        assert production and staging and production.isdisjoint(staging), name


def test_a_token_without_an_issuer_is_refused(sign_in_settings):
    claims = {"sub": "1234567890", "email": "owner@example.com", "aud": "mcp", "exp": 2**31 - 1}
    token = jwt.encode(claims, settings.SECRET_KEY, algorithm=auth.JWT_ALGORITHM)

    with pytest.raises(jwt.MissingRequiredClaimError):
        auth.decode_jwt(token, audience="mcp")


def test_an_mcp_token_lives_an_hour_and_a_web_token_a_week(sign_in_settings):
    mcp = auth.decode_jwt(auth.create_jwt("1234567890", "owner@example.com", audience="mcp"), audience="mcp")
    web = auth.decode_jwt(auth.create_jwt("1234567890", "owner@example.com", audience="web"), audience="web")

    assert mcp["exp"] - mcp["iat"] == auth.MCP_JWT_EXPIRY_SECONDS == 60 * 60
    assert web["exp"] - web["iat"] == auth.WEB_JWT_EXPIRY_SECONDS == 60 * 60 * 24 * 7


def test_base_url_prefers_the_setting_and_falls_back_to_the_redirect_uris_host(sign_in_settings, monkeypatch):
    assert auth.base_url() == "https://reli.example.test"

    monkeypatch.setattr(settings, "RELI_BASE_URL", "https://other.example.test/")
    assert auth.base_url() == "https://other.example.test"

    monkeypatch.setattr(settings, "RELI_BASE_URL", "")
    monkeypatch.setattr(settings, "GOOGLE_AUTH_REDIRECT_URI", "")
    assert auth.base_url() == ""


def test_missing_sign_in_settings_names_each_empty_one(sign_in_settings, monkeypatch):
    assert auth.missing_sign_in_settings() == []

    monkeypatch.setattr(settings, "SECRET_KEY", "")
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "")
    assert auth.missing_sign_in_settings() == ["SECRET_KEY", "ALLOWED_EMAILS"]


def test_a_short_secret_key_is_reported_missing(sign_in_settings, monkeypatch):
    """#1534: ``SECRET_KEY=x`` would sign brute-forceable tokens, so it counts as unset."""
    monkeypatch.setattr(settings, "SECRET_KEY", "x")
    assert auth.missing_sign_in_settings() == ["SECRET_KEY"]

    monkeypatch.setattr(settings, "SECRET_KEY", "k" * 31)
    assert auth.missing_sign_in_settings() == ["SECRET_KEY"]

    monkeypatch.setattr(settings, "SECRET_KEY", "k" * 32)
    assert auth.missing_sign_in_settings() == []


def test_is_allowed_checks_subject_when_allowed_subjects_is_set(sign_in_settings, monkeypatch):
    assert auth.is_allowed("1234567890", "owner@example.com")
    assert auth.is_allowed("9999999999", "owner@example.com")
    assert not auth.is_allowed("1234567890", "intruder@example.com")

    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "1234567890,AbC987")
    assert auth.is_allowed("1234567890", "owner@example.com")
    assert auth.is_allowed("AbC987", "owner@example.com")
    assert not auth.is_allowed("abc987", "owner@example.com")
    assert not auth.is_allowed("9999999999", "owner@example.com")
    assert not auth.is_allowed("1234567890", "intruder@example.com")

    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "")
    assert not auth.is_allowed("1234567890", "owner@example.com")


def test_admit_refuses_an_unlisted_subject_with_not_allowed(sign_in_settings, monkeypatch):
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "9999999999")

    with pytest.raises(auth.CredentialRefused) as refused:
        auth.admit(token, auth.WEB_AUDIENCE)

    assert refused.value.reason is auth.Refusal.NOT_ALLOWED


def test_google_identity_refuses_an_unlisted_subject_without_logging_identity(
    sign_in_settings, google, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "9999999999")
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    with caplog.at_level(logging.DEBUG):
        identity = auth.google_identity("Web", {"google_code_verifier": "verifier"}, "google-code")

    assert identity is None
    assert "owner@example.com" not in caplog.text
    assert "1234567890" not in caplog.text


def test_invite_only_names_both_allowlist_settings_and_is_header_safe():
    """INVITE_ONLY is embedded inside a quoted WWW-Authenticate parameter, so it must stay ASCII with no quotes."""
    for message in (auth.INVITE_ONLY, auth.ACCOUNT_NOT_ALLOWED):
        assert message.isascii()
        assert '"' not in message
        assert "ALLOWED_EMAILS" in message
        assert "ALLOWED_SUBJECTS" in message


# --- The callback ------------------------------------------------------------


def test_a_good_sign_in_sends_the_client_a_code_bound_to_the_identity(client, session, google, caplog):
    _seed_flow(session)
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    with caplog.at_level(logging.DEBUG):
        response = client.get(
            "/api/auth/google/callback", params={"code": "google-code", "state": "server-state"}, headers=_flow_cookie()
        )

    assert response.status_code == 302
    query = _location_query(response)
    assert query["state"] == "client-state"
    stored = cleanup_and_get(session, mcp_auth_codes, query["code"])
    assert stored is not None
    assert stored["subject"] == "1234567890"
    assert stored["email"] == "owner@example.com"
    assert stored["client_id"] == "client-1"
    assert query["code"] not in caplog.text
    assert cleanup_and_get(session, mcp_oauth_sessions, "server-state") is None
    flow_cookie = response.headers["set-cookie"]
    assert flow_cookie.startswith(auth.MCP_FLOW_COOKIE + "=")
    assert "Max-Age=0" in flow_cookie


def test_an_unknown_state_is_400_and_the_callback_is_exempt_from_the_web_view_check(client, google):
    seen = google(lambda request: httpx.Response(500))

    response = client.get("/api/auth/google/callback", params={"code": "google-code", "state": "nope"})

    assert response.status_code == 400
    assert "start the sign-in again" in response.json()["detail"]
    assert seen == []


def test_an_account_outside_the_allowlist_is_sent_back_to_the_client_as_access_denied(client, session, google, caplog):
    _seed_flow(session)
    google(
        lambda request: httpx.Response(
            200, json={"access_token": "never-read", "id_token": _id_token(email="intruder@example.com")}
        )
    )

    with caplog.at_level(logging.DEBUG):
        response = client.get(
            "/api/auth/google/callback", params={"code": "google-code", "state": "server-state"}, headers=_flow_cookie()
        )

    assert response.status_code == 302
    query = _location_query(response)
    assert query["error"] == "access_denied"
    assert "ALLOWED_EMAILS" in query["error_description"]
    assert query["state"] == "client-state"
    assert "intruder@example.com" not in caplog.text


def test_an_mcp_callback_with_an_unlisted_subject_is_sent_back_as_access_denied(
    client, session, google, monkeypatch, caplog
):
    _seed_flow(session)
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "9999999999")
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    with caplog.at_level(logging.DEBUG):
        response = client.get(
            "/api/auth/google/callback", params={"code": "google-code", "state": "server-state"}, headers=_flow_cookie()
        )

    assert response.status_code == 302
    query = _location_query(response)
    assert query["error"] == "access_denied"
    assert query["error_description"] == auth.INVITE_ONLY
    assert query["state"] == "client-state"
    assert "owner@example.com" not in caplog.text
    assert "1234567890" not in caplog.text


def test_a_cancelled_sign_in_is_relayed_to_the_client_without_an_exchange(client, session, google):
    _seed_flow(session)
    seen = google(lambda request: httpx.Response(500))

    response = client.get(
        "/api/auth/google/callback", params={"error": "access_denied", "state": "server-state"}, headers=_flow_cookie()
    )

    assert response.status_code == 302
    query = _location_query(response)
    assert query["error"] == "access_denied"
    assert "cancelled" in query["error_description"]
    assert seen == []


@pytest.mark.parametrize("branch", ["mcp", "web"])
def test_a_cancellation_error_cannot_forge_a_second_log_line(client, session, google, caplog, branch):
    if branch == "mcp":
        _seed_flow(session)
    else:
        _seed_web_flow(session)
    google(lambda request: httpx.Response(500))
    forged = "access_denied\nINFO backend.auth Web sign-in complete"

    with caplog.at_level(logging.INFO, logger="backend"):
        response = client.get(
            "/api/auth/google/callback",
            params={"error": forged, "state": "server-state" if branch == "mcp" else "web-state"},
            headers=_flow_cookie() if branch == "mcp" else _web_flow_cookie(),
        )

    assert response.status_code == 302
    cancelled = [record for record in caplog.records if "cancelled" in record.getMessage()]
    assert len(cancelled) == 1
    assert "\n" not in cancelled[0].getMessage()


@pytest.mark.parametrize("branch", ["mcp", "web"])
def test_a_cancellation_logs_a_bounded_prefix_of_the_error(client, session, google, caplog, branch):
    """Anyone can start a sign-in and so reach this line; they must not choose its size (#1826)."""
    if branch == "mcp":
        _seed_flow(session)
    else:
        _seed_web_flow(session)
    google(lambda request: httpx.Response(500))

    with caplog.at_level(logging.INFO, logger="backend"):
        response = client.get(
            "/api/auth/google/callback",
            params={
                "error": "x" * web_sign_in.MAX_CALLBACK_PARAM_LENGTH,
                "state": "server-state" if branch == "mcp" else "web-state",
            },
            headers=_flow_cookie() if branch == "mcp" else _web_flow_cookie(),
        )

    assert response.status_code == 302
    [record] = [record for record in caplog.records if "cancelled" in record.getMessage()]
    assert len(record.getMessage()) < auth.MAX_LOGGED_CHARS + 100


@pytest.mark.parametrize("param", ["code", "state", "error"])
def test_the_callback_refuses_a_parameter_over_the_length_bound_and_keeps_the_flow(client, session, google, param):
    _seed_web_flow(session)
    seen = google(lambda request: httpx.Response(500))
    params = {"code": "google-code", "state": "web-state", param: "x" * (web_sign_in.MAX_CALLBACK_PARAM_LENGTH + 1)}

    response = client.get("/api/auth/google/callback", params=params)

    assert response.status_code == 422
    assert seen == []
    assert cleanup_and_get(session, web_oauth_sessions, "web-state") is not None


def test_a_google_refusal_is_502_naming_the_remedy(client, session, google):
    _seed_flow(session)
    google(lambda request: httpx.Response(400, json={"error": "redirect_uri_mismatch"}))

    response = client.get(
        "/api/auth/google/callback", params={"code": "google-code", "state": "server-state"}, headers=_flow_cookie()
    )

    assert response.status_code == 502
    assert "Google Cloud console" in response.json()["detail"]


def test_the_code_is_appended_to_a_redirect_uri_that_already_has_a_query(client, session, google, monkeypatch):
    cleanup_and_store(
        session,
        mcp_oauth_sessions,
        "server-state",
        {
            "client_state": "",
            "redirect_uri": CLIENT_REDIRECT + "?app=claude",
            "code_challenge": "challenge",
            "code_challenge_method": "S256",
            "client_id": "client-1",
            "scope": "mcp",
            "google_code_verifier": "verifier",
            "expires_at": datetime.now(UTC) + timedelta(minutes=10),
        },
    )
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    response = client.get(
        "/api/auth/google/callback", params={"code": "google-code", "state": "server-state"}, headers=_flow_cookie()
    )

    location = response.headers["location"]
    assert location.startswith(CLIENT_REDIRECT + "?app=claude&code=")
    assert "state=" not in location


@pytest.mark.parametrize(
    ("state", "params", "headers"),
    [
        ("server-state", {"error": "access_denied"}, {}),
        ("server-state", {"error": "access_denied"}, _flow_cookie("another-state")),
        ("server-state", {"code": "google-code"}, {}),
        ("serveür-ßtate", {"error": "access_denied"}, _flow_cookie()),
    ],
    ids=[
        "cancelled-without-cookie",
        "cancelled-with-another-flows-cookie",
        "outside-allowlist-without-cookie",
        "non-ascii-state",
    ],
)
def test_a_callback_in_a_browser_that_did_not_approve_the_flow_is_refused_in_place(
    client, session, google, state, params, headers
):
    _seed_flow(session, state=state)
    seen = google(
        lambda request: httpx.Response(
            200, json={"access_token": "never-read", "id_token": _id_token(email="intruder@example.com")}
        )
    )

    response = client.get("/api/auth/google/callback", params={**params, "state": state}, headers=headers)

    assert response.status_code == 400
    assert response.json()["detail"] == web_sign_in.NOT_THIS_BROWSER
    assert "location" not in response.headers
    assert seen == []
    assert cleanup_and_get(session, mcp_oauth_sessions, state) is None


# --- The web view's sign-in ---------------------------------------------------


def test_starting_a_web_sign_in_remembers_the_verifier_and_points_at_google(client, session):
    response = client.get("/api/auth/google")

    assert response.status_code == 200
    auth_url = response.json()["auth_url"]
    assert auth_url.startswith(google_login.AUTHORIZATION_URL + "?")
    query = {key: values[0] for key, values in parse_qs(urlsplit(auth_url).query).items()}
    assert query["code_challenge_method"] == "S256"
    stored = cleanup_and_get(session, web_oauth_sessions, query["state"])
    assert stored is not None
    assert google_login.s256_challenge(stored["google_code_verifier"]) == query["code_challenge"]
    flow_cookie = response.headers["set-cookie"]
    assert flow_cookie.startswith(f"{auth.WEB_FLOW_COOKIE}={query['state']};")
    assert "HttpOnly" in flow_cookie
    assert "SameSite=lax" in flow_cookie
    assert "Secure" in flow_cookie
    assert "Path=/" in flow_cookie
    assert "Domain=" not in flow_cookie


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("GOOGLE_AUTH_REDIRECT_URI", "http://localhost:8000/api/auth/google/callback"),
        ("RELI_BASE_URL", "http://reli.example.test"),
    ],
)
def test_the_web_flow_cookie_is_secure_even_when_the_base_url_is_plain_http(client, monkeypatch, setting, value):
    """The browser binding is no weaker on a deploy whose base URL is mis-set to http (#1533)."""
    monkeypatch.setattr(settings, setting, value)

    response = client.get("/api/auth/google")

    assert response.status_code == 200
    assert response.headers["set-cookie"].startswith(f"{auth.WEB_FLOW_COOKIE}=")
    assert "Secure" in response.headers["set-cookie"]


def test_starting_a_web_sign_in_refuses_up_front_naming_each_missing_setting(client, monkeypatch):
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "")

    response = client.get("/api/auth/google")

    assert response.status_code == 501
    assert "GOOGLE_CLIENT_SECRET, ALLOWED_EMAILS" in response.json()["detail"]
    assert "CLAUDE.md" in response.json()["detail"]


def test_a_good_web_sign_in_sets_the_session_cookie_and_lands_on_the_view(client, session, google, caplog):
    _seed_web_flow(session)
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    with caplog.at_level(logging.DEBUG):
        response = client.get(
            "/api/auth/google/callback",
            params={"code": "google-code", "state": "web-state"},
            headers=_web_flow_cookie(),
        )

    assert response.status_code == 302
    assert response.headers["location"] == "/"
    cookie = _session_cookie(response)
    assert cookie.startswith("__Host-")
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Secure" in cookie
    assert "Path=/" in cookie
    assert "Domain=" not in cookie
    assert f"Max-Age={auth.WEB_JWT_EXPIRY_SECONDS}" in cookie
    token = cookie.split(";")[0].split("=", 1)[1]
    claims = auth.decode_jwt(token, audience=auth.WEB_AUDIENCE)
    assert claims["email"] == "owner@example.com"
    assert token not in caplog.text
    assert cleanup_and_get(session, web_oauth_sessions, "web-state") is None
    flow_cookie = response.headers.get_list("set-cookie")[1]
    assert flow_cookie.startswith(auth.WEB_FLOW_COOKIE + "=")
    assert "Max-Age=0" in flow_cookie


def test_the_cookie_is_secure_even_when_the_base_url_is_plain_http(client, session, google, monkeypatch):
    """A base URL mis-set to http cannot mint a cookie a browser would send in the clear (#1533)."""
    monkeypatch.setattr(settings, "GOOGLE_AUTH_REDIRECT_URI", "http://localhost:8000/api/auth/google/callback")
    _seed_web_flow(session)
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    response = client.get(
        "/api/auth/google/callback", params={"code": "google-code", "state": "web-state"}, headers=_web_flow_cookie()
    )

    assert "Secure" in _session_cookie(response)


def test_the_cookie_is_secure_when_reli_base_url_is_mis_set_to_http(client, session, google, monkeypatch):
    """``RELI_BASE_URL`` wins over the https redirect URI in ``base_url()``; the cookie is Secure either way."""
    monkeypatch.setattr(settings, "RELI_BASE_URL", "http://reli.example.test")
    _seed_web_flow(session)
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    response = client.get(
        "/api/auth/google/callback", params={"code": "google-code", "state": "web-state"}, headers=_web_flow_cookie()
    )

    assert response.status_code == 302
    assert "Secure" in _session_cookie(response)


def test_a_web_account_outside_the_allowlist_is_sent_to_the_view_as_invite_only(client, session, google, caplog):
    _seed_web_flow(session)
    google(
        lambda request: httpx.Response(
            200, json={"access_token": "never-read", "id_token": _id_token(email="intruder@example.com")}
        )
    )

    with caplog.at_level(logging.DEBUG):
        response = client.get(
            "/api/auth/google/callback",
            params={"code": "google-code", "state": "web-state"},
            headers=_web_flow_cookie(),
        )

    assert response.status_code == 302
    assert response.headers["location"] == "/?error=invite_only"
    assert [cookie.split("=", 1)[0] for cookie in response.headers.get_list("set-cookie")] == [auth.WEB_FLOW_COOKIE]
    assert "intruder@example.com" not in caplog.text


def test_a_web_callback_with_an_unlisted_subject_is_sent_to_invite_only_without_logging_identity(
    client, session, google, monkeypatch, caplog
):
    _seed_web_flow(session)
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "9999999999")
    google(lambda request: httpx.Response(200, json={"access_token": "never-read", "id_token": _id_token()}))

    with caplog.at_level(logging.DEBUG):
        response = client.get(
            "/api/auth/google/callback",
            params={"code": "google-code", "state": "web-state"},
            headers=_web_flow_cookie(),
        )

    assert response.status_code == 302
    assert response.headers["location"] == "/?error=invite_only"
    assert [cookie.split("=", 1)[0] for cookie in response.headers.get_list("set-cookie")] == [auth.WEB_FLOW_COOKIE]
    assert "owner@example.com" not in caplog.text
    assert "1234567890" not in caplog.text


def test_a_cancelled_web_sign_in_is_sent_to_the_view_without_an_exchange(client, session, google):
    _seed_web_flow(session)
    seen = google(lambda request: httpx.Response(500))

    response = client.get(
        "/api/auth/google/callback", params={"error": "access_denied", "state": "web-state"}, headers=_web_flow_cookie()
    )

    assert response.status_code == 302
    assert response.headers["location"] == "/?error=cancelled"
    assert seen == []


def test_a_google_refusal_of_a_web_sign_in_is_502_naming_the_remedy(client, session, google):
    _seed_web_flow(session)
    google(lambda request: httpx.Response(400, json={"error": "invalid_grant"}))

    response = client.get(
        "/api/auth/google/callback", params={"code": "google-code", "state": "web-state"}, headers=_web_flow_cookie()
    )

    assert response.status_code == 502
    assert "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET" in response.json()["detail"]


@pytest.mark.parametrize(
    ("state", "params", "headers"),
    [
        ("web-state", {"code": "google-code"}, {}),
        ("web-state", {"code": "google-code"}, _web_flow_cookie("another-state")),
        ("web-state", {"code": "google-code"}, _flow_cookie("web-state")),
        ("web-ßtate", {"error": "access_denied"}, _web_flow_cookie()),
    ],
    ids=["without-cookie", "with-another-flows-cookie", "with-the-mcp-cookie", "non-ascii-state"],
)
def test_a_web_callback_in_a_browser_that_did_not_start_the_sign_in_is_refused_in_place(
    client, session, google, state, params, headers
):
    """A callback link built from the attacker's own state must not sign this browser in as them (#1810)."""
    _seed_web_flow(session, state=state)
    seen = google(
        lambda request: httpx.Response(
            200, json={"access_token": "never-read", "id_token": _id_token(email="other@example.com")}
        )
    )

    response = client.get("/api/auth/google/callback", params={**params, "state": state}, headers=headers)

    assert response.status_code == 400
    assert response.json()["detail"] == web_sign_in._NOT_STARTED_HERE
    assert "location" not in response.headers
    assert "set-cookie" not in response.headers
    assert seen == []
    assert cleanup_and_get(session, web_oauth_sessions, state) is None


def test_me_answers_the_cookie_and_401_with_the_remedy_without_one(client):
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)

    assert client.get("/api/auth/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={token}"}).json() == {
        "email": "owner@example.com"
    }

    response = client.get("/api/auth/me")
    assert response.status_code == 401
    assert response.json()["detail"] == "Not signed in: sign in with Google at /."


def test_me_refuses_an_mcp_token_as_a_web_session(client):
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.MCP_AUDIENCE)

    response = client.get("/api/auth/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={token}"})

    assert response.status_code == 401
    assert "sign in with Google" in response.json()["detail"]


def test_a_live_session_is_refused_once_its_account_leaves_the_allowlist(client, monkeypatch):
    """#1693: removing an address ends its web session on the next request, not seven days later."""
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)
    cookie = {"Cookie": f"{auth.SESSION_COOKIE}={token}"}
    monkeypatch.setattr(settings, "ALLOWED_EMAILS", "someone-else@example.com")

    for path in ("/api/auth/me", "/api/things"):
        response = client.get(path, headers=cookie)
        assert response.status_code == 401
        assert response.json()["detail"] == auth.INVITE_ONLY


def test_a_live_session_is_refused_for_an_unlisted_subject_and_admitted_when_pinned(client, monkeypatch):
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)
    cookie = {"Cookie": f"{auth.SESSION_COOKIE}={token}"}
    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "9999999999")

    for path in ("/api/auth/me", "/api/things"):
        response = client.get(path, headers=cookie)
        assert response.status_code == 401
        assert response.json()["detail"] == auth.INVITE_ONLY

    monkeypatch.setattr(settings, "ALLOWED_SUBJECTS", "1234567890")
    admitted = client.get("/api/auth/me", headers=cookie)
    assert admitted.status_code == 200
    assert admitted.json() == {"email": "owner@example.com"}


@pytest.mark.parametrize("reason", list(auth.Refusal))
def test_every_refusal_admit_can_raise_is_a_401_with_a_remedy(client, monkeypatch, reason):
    """A Refusal added to admit without a sentence here would be a KeyError, a 500, on every cookie."""

    def refuse(token, audience):
        raise auth.CredentialRefused(reason)

    monkeypatch.setattr(auth, "admit", refuse)

    response = client.get("/api/auth/me", headers={"Cookie": f"{auth.SESSION_COOKIE}=any"})

    assert response.status_code == 401
    assert response.json()["detail"]


def test_logout_deletes_the_cookie(client):
    response = client.post("/api/auth/logout", headers={"Origin": "https://reli.example.test"})

    assert response.status_code == 204
    cookie = _session_cookie(response)
    assert f'{auth.SESSION_COOKIE}=""' in cookie
    assert "Max-Age=0" in cookie
    assert "Secure" in cookie
    assert "Path=/" in cookie


def test_logout_revokes_the_session_so_a_copy_of_the_cookie_is_refused(client, session):
    """#1699: a token kept outside the browser dies with the session, and only until it would have expired."""
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)
    cookie = {"Cookie": f"{auth.SESSION_COOKIE}={token}"}
    assert client.get("/api/auth/me", headers=cookie).status_code == 200

    response = client.post("/api/auth/logout", headers={**cookie, "Origin": "https://reli.example.test"})

    assert response.status_code == 204
    for path in ("/api/auth/me", "/api/things"):
        refused = client.get(path, headers=cookie)
        assert refused.status_code == 401
        assert refused.json()["detail"] == "Session revoked: sign in with Google at / again."
    claims = auth.decode_jwt(token, auth.WEB_AUDIENCE)
    revoked = cleanup_and_get(session, revoked_tokens, claims["jti"])
    assert revoked["expires_at"] == datetime.fromtimestamp(claims["exp"], UTC)

    another = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)
    assert client.get("/api/auth/me", headers={"Cookie": f"{auth.SESSION_COOKIE}={another}"}).status_code == 200


def test_logout_with_a_cookie_this_reli_cannot_verify_deletes_it_and_revokes_nothing(client, session):
    response = client.post(
        "/api/auth/logout",
        headers={"Cookie": f"{auth.SESSION_COOKIE}=not-a-jwt", "Origin": "https://reli.example.test"},
    )

    assert response.status_code == 204
    assert f'{auth.SESSION_COOKIE}=""' in _session_cookie(response)
    assert session.exec(select(RevokedTokenRecord)).all() == []


def test_logout_that_cannot_record_the_revocation_is_503_and_keeps_the_cookie(client, monkeypatch):
    """Deleting the cookie anyway would tell the owner they had signed out while a copy still worked."""
    monkeypatch.setattr(auth, "revoked_tokens", Store(RevokedTokenRecord, max_entries=0))
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)

    response = client.post(
        "/api/auth/logout",
        headers={"Cookie": f"{auth.SESSION_COOKIE}={token}", "Origin": "https://reli.example.test"},
    )

    assert response.status_code == 503
    assert "set-cookie" not in response.headers


def test_a_session_is_refused_when_the_revocation_list_cannot_be_read(client, monkeypatch):
    """Admitting the request when the read fails would let a revoked copy work for as long as it fails (#1699)."""
    token = auth.create_jwt("1234567890", "owner@example.com", audience=auth.WEB_AUDIENCE)

    @contextmanager
    def _unreachable():
        raise OperationalError("SELECT", {}, Exception("connection refused"))
        yield

    monkeypatch.setattr(auth, "open_db_session", _unreachable)
    unreachable = TestClient(client.app, raise_server_exceptions=False)

    for path in ("/api/auth/me", "/api/things"):
        response = unreachable.get(path, headers={"Cookie": f"{auth.SESSION_COOKIE}={token}"})
        assert response.status_code == 500


@pytest.mark.parametrize("origin", [None, "https://sibling.example.test", "null"])
def test_logout_from_any_page_but_reli_s_own_is_refused(client, origin):
    """A sibling subdomain is the same site, so ``SameSite=Lax`` alone would let it sign the owner out (#1698)."""
    headers = {} if origin is None else {"Origin": origin}

    response = client.post("/api/auth/logout", headers=headers)

    assert response.status_code == 403
    assert "set-cookie" not in response.headers
