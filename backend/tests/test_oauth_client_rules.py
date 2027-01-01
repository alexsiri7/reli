"""The OAuth client, authorize, redirect-URI and PKCE rules on their own, with no client or session (#1965).

``test_mcp_oauth.py`` proves ``backend.mcp_oauth`` wires these rules to FastAPI, logging and
Postgres; these tests pin the rules, their refusal details, log payloads and check order directly.
"""

import ast
import json
import sys

import pytest

from backend.mcp_oauth import _delivered_location as _deliver
from backend.oauth_client_rules import (
    MAX_PARAM_LENGTH,
    OAuthRuleError,
    delivered_host,
    is_supported_scope,
    redirect_host_is_allowed,
    redirect_uri_is_safe,
    s256_challenge,
    validate_authorize_redirect,
    validate_authorize_request,
    validate_registration,
    verify_pkce,
)
from backend.tests.test_architecture import BACKEND

CLIENT_REDIRECT = "https://client.example.test/callback"


def test_the_rules_module_imports_only_stdlib_and_pydantic_and_never_logs_or_raises_http():
    source = (BACKEND / "oauth_client_rules.py").read_text()
    tree = ast.parse(source)
    allowed_top_level = sys.stdlib_module_names | {"pydantic"}
    disallowed_imports: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in allowed_top_level or top == "logging":
                    disallowed_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                disallowed_imports.append("." * node.level + (node.module or ""))
            elif node.module:
                top = node.module.split(".")[0]
                if top not in allowed_top_level or top == "logging":
                    disallowed_imports.append(node.module)

    assert disallowed_imports == []
    assert "HTTPException" not in source


# --- Redirect URIs ---------------------------------------------------------


@pytest.mark.parametrize(
    "uri",
    [
        CLIENT_REDIRECT,
        "http://localhost:3000/cb",
        "http://127.0.0.1:3000/cb",
        "https://[::1]:8443/cb",
        "https://client.example.test/p@q",
    ],
    ids=["https", "localhost", "loopback", "ipv6", "at-in-path"],
)
def test_redirect_uri_is_safe_accepts_https_and_loopback(uri):
    assert redirect_uri_is_safe(uri, deliver=_deliver) is True


@pytest.mark.parametrize(
    "uri",
    [
        "http://evil.com/cb",
        "javascript:alert(1)",
        "not-a-url",
        "https://claude.ai@attacker.example/cb",
        "https://claude.ai:x@attacker.example/cb",
        "http://claude.ai@localhost:3000/cb",
        "https://[not-an-ip]/cb",
        "https://[::1/cb",
        "https://[1.2.3.4]/cb",
        "https://claude.ai\\@attacker.example/cb",
        "https://attacker.example\\@claude.ai/cb",
        "https://claude.ai:\\443@attacker.example/cb",
        "https://attacker.example\\.claude.ai/cb",
        "https://claude.ai\t.attacker.example/cb",
    ],
    ids=[
        "http-remote",
        "javascript",
        "schemeless",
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
def test_redirect_uri_is_safe_refuses_unsafe_userinfo_and_backslash_tricks(uri):
    assert redirect_uri_is_safe(uri, deliver=_deliver) is False


def test_redirect_host_is_allowed_respects_empty_and_non_empty_allowlists():
    assert redirect_host_is_allowed(CLIENT_REDIRECT, frozenset(), deliver=_deliver) is True
    assert redirect_host_is_allowed("https://claude.ai/api/mcp/auth_callback", {"claude.ai"}, deliver=_deliver) is True

    for uri in (
        "https://claude.ai.attacker.example/cb",
        "https://sub.claude.ai/cb",
        "http://localhost:3000/cb",
    ):
        assert redirect_host_is_allowed(uri, {"claude.ai"}, deliver=_deliver) is False


@pytest.mark.parametrize(
    ("uri", "expected_host"),
    [
        ("https://claude.ai%2eevil.example/cb", "claude.ai.evil.example"),
        ("https://\u0441laude.ai/cb", "xn--laude-0ye.ai"),
        ("https://claude.ai\\@attacker.example/cb", "attacker.example"),
    ],
    ids=["percent-host", "homograph", "backslash-userinfo"],
)
def test_delivered_host_reports_the_host_a_browser_would_reach(uri, expected_host):
    assert delivered_host(uri, deliver=_deliver) == expected_host


# --- Registration ----------------------------------------------------------


def _encode(payload: object) -> bytes:
    return json.dumps(payload).encode()


def test_validate_registration_accepts_valid_metadata_and_ignores_unknown_fields():
    metadata = validate_registration(
        _encode(
            {
                "redirect_uris": [CLIENT_REDIRECT],
                "client_name": "Claude",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": " mcp ",
                "logo_uri": "https://client.example.test/logo.png",
            }
        ),
        allowed_hosts=frozenset(),
        deliver=_deliver,
    )

    assert metadata.redirect_uris == [CLIENT_REDIRECT]
    assert metadata.client_name == "Claude"
    assert metadata.grant_types == ["authorization_code", "refresh_token"]
    assert metadata.response_types == ["code"]
    assert metadata.token_endpoint_auth_method == "none"
    assert not hasattr(metadata, "logo_uri")


@pytest.mark.parametrize("raw", [b"[]", b'"Claude"', b"1", b"null", b"", b"{", b"\xff"])
def test_validate_registration_refuses_non_object_or_invalid_json(raw):
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(raw, allowed_hosts=frozenset(), deliver=_deliver)

    assert raised.value.detail.startswith("invalid_client_metadata: body: ")
    assert raised.value.log_reason is not None
    assert raised.value.log_reason.startswith("rejected registration with invalid client metadata: body: ")
    assert raised.value.logged_value is None


@pytest.mark.parametrize(
    ("payload", "expected_detail"),
    [
        (
            {"redirect_uris": [CLIENT_REDIRECT], "grant_types": []},
            "invalid_client_metadata: grant_types: List should have at least 1 item after validation, not 0",
        ),
        (
            {"redirect_uris": [CLIENT_REDIRECT], "grant_types": ["client_credentials"]},
            "invalid_client_metadata: grant_types.0: Input should be 'authorization_code' or 'refresh_token'",
        ),
        (
            {"redirect_uris": [CLIENT_REDIRECT], "response_types": []},
            "invalid_client_metadata: response_types: List should have at least 1 item after validation, not 0",
        ),
        (
            {"redirect_uris": [CLIENT_REDIRECT], "response_types": ["token"]},
            "invalid_client_metadata: response_types.0: Input should be 'code'",
        ),
    ],
    ids=["empty-grants", "unsupported-grant", "empty-responses", "unsupported-response"],
)
def test_validate_registration_refuses_unsupported_grant_and_response_types(payload, expected_detail):
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(_encode(payload), allowed_hosts=frozenset(), deliver=_deliver)

    assert raised.value.detail == expected_detail
    problem = expected_detail.removeprefix("invalid_client_metadata: ")
    assert raised.value.log_reason == f"rejected registration with invalid client metadata: {problem}"
    assert raised.value.logged_value is None


@pytest.mark.parametrize("character", ["a", "é"])
def test_validate_registration_enforces_redirect_uri_utf8_byte_limit(character):
    uri = f"{CLIENT_REDIRECT}/" + character * (MAX_PARAM_LENGTH // len(character.encode()))

    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(_encode({"redirect_uris": [uri]}), allowed_hosts=frozenset(), deliver=_deliver)

    assert raised.value.detail.startswith("invalid_client_metadata: redirect_uris.0: ")


def test_validate_registration_refuses_unsupported_auth_method_without_echoing_it():
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(
            _encode({"redirect_uris": [CLIENT_REDIRECT], "token_endpoint_auth_method": "client_secret_basic"}),
            allowed_hosts=frozenset(),
            deliver=_deliver,
        )

    assert raised.value.detail == "token_endpoint_auth_method must be one of none, client_secret_post"
    assert "client_secret_basic" not in raised.value.detail
    assert raised.value.log_reason == "rejected token_endpoint_auth_method during registration"
    assert raised.value.logged_value == "client_secret_basic"


@pytest.mark.parametrize("scope", ["admin", "mcp admin", "mcp:write"])
def test_validate_registration_refuses_unsupported_scope(scope):
    assert is_supported_scope(scope) is False

    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(
            _encode({"redirect_uris": [CLIENT_REDIRECT], "scope": scope}),
            allowed_hosts=frozenset(),
            deliver=_deliver,
        )

    assert raised.value.detail == "invalid_client_metadata: scope must be mcp"
    assert raised.value.log_reason == "rejected scope during registration"
    assert raised.value.logged_value == scope


def test_validate_registration_refuses_unsafe_or_unlisted_redirect_uris():
    unsafe = "https://claude.ai\\@attacker.example/cb"
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(
            _encode({"redirect_uris": [CLIENT_REDIRECT, unsafe]}),
            allowed_hosts=frozenset(),
            deliver=_deliver,
        )

    assert "redirect_uri must use https" in raised.value.detail
    assert unsafe not in raised.value.detail
    assert raised.value.log_reason == "rejected unsafe redirect_uri during registration"
    assert raised.value.logged_value == unsafe

    with pytest.raises(OAuthRuleError) as unlisted:
        validate_registration(
            _encode({"redirect_uris": ["https://claude.ai/cb", CLIENT_REDIRECT]}),
            allowed_hosts={"claude.ai"},
            deliver=_deliver,
        )

    assert "ALLOWED_REDIRECT_HOSTS" in unlisted.value.detail
    assert unlisted.value.log_reason == "rejected unlisted redirect_uri during registration"
    assert unlisted.value.logged_value == CLIENT_REDIRECT


def test_validate_registration_preserves_check_order():
    # Schema validation precedes auth method, scope, and redirects.
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(
            _encode(
                {
                    "grant_types": [],
                    "token_endpoint_auth_method": "bad",
                    "scope": "admin",
                    "redirect_uris": ["http://evil.example/cb"],
                }
            ),
            allowed_hosts={"claude.ai"},
            deliver=_deliver,
        )
    assert raised.value.detail.startswith("invalid_client_metadata: grant_types:")

    # Auth method precedes scope and redirects.
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(
            _encode(
                {
                    "token_endpoint_auth_method": "bad",
                    "scope": "admin",
                    "redirect_uris": ["http://evil.example/cb"],
                }
            ),
            allowed_hosts={"claude.ai"},
            deliver=_deliver,
        )
    assert raised.value.detail.startswith("token_endpoint_auth_method must be one of")

    # Scope precedes redirects.
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(
            _encode({"scope": "admin", "redirect_uris": ["http://evil.example/cb"]}),
            allowed_hosts={"claude.ai"},
            deliver=_deliver,
        )
    assert raised.value.detail == "invalid_client_metadata: scope must be mcp"

    # For each redirect URI in turn, safety precedes the host allowlist.
    with pytest.raises(OAuthRuleError) as raised:
        validate_registration(
            _encode({"redirect_uris": ["http://evil.example/cb"]}),
            allowed_hosts={"claude.ai"},
            deliver=_deliver,
        )
    assert "redirect_uri must use https" in raised.value.detail


# --- Authorize request -----------------------------------------------------


@pytest.mark.parametrize("scope", ["mcp", "", " mcp "])
def test_validate_authorize_request_accepts_valid_parameters(scope):
    validate_authorize_request(
        response_type="code",
        code_challenge_method="S256",
        scope=scope,
        redirect_uri=CLIENT_REDIRECT,
        code_challenge="challenge",
    )


@pytest.mark.parametrize(
    ("overrides", "expected_detail"),
    [
        ({"response_type": "token"}, "Only response_type=code is supported"),
        ({"code_challenge_method": "plain"}, "Only code_challenge_method=S256 is supported"),
        ({"code_challenge_method": ""}, "Only code_challenge_method=S256 is supported"),
        ({"code_challenge_method": "s256"}, "Only code_challenge_method=S256 is supported"),
        ({"scope": "admin"}, "invalid_scope: only scope=mcp is supported"),
        ({"scope": "mcp admin"}, "invalid_scope: only scope=mcp is supported"),
        ({"redirect_uri": ""}, "redirect_uri is required"),
        ({"code_challenge": ""}, "code_challenge is required (PKCE required)"),
    ],
    ids=[
        "response-type",
        "plain-pkce",
        "empty-method",
        "lowercase-method",
        "other-scope",
        "extra-scope",
        "missing-redirect",
        "missing-challenge",
    ],
)
def test_validate_authorize_request_refuses_invalid_parameters_without_logging(overrides, expected_detail):
    params = {
        "response_type": "code",
        "code_challenge_method": "S256",
        "scope": "mcp",
        "redirect_uri": CLIENT_REDIRECT,
        "code_challenge": "challenge",
        **overrides,
    }

    with pytest.raises(OAuthRuleError) as raised:
        validate_authorize_request(**params)

    assert raised.value.detail == expected_detail
    assert raised.value.log_reason is None
    assert raised.value.logged_value is None


def test_validate_authorize_request_preserves_check_order():
    # response_type -> code_challenge_method -> scope -> redirect_uri -> code_challenge
    with pytest.raises(OAuthRuleError, match="response_type=code"):
        validate_authorize_request(
            response_type="token", code_challenge_method="plain", scope="admin", redirect_uri="", code_challenge=""
        )
    with pytest.raises(OAuthRuleError, match="code_challenge_method=S256"):
        validate_authorize_request(
            response_type="code", code_challenge_method="plain", scope="admin", redirect_uri="", code_challenge=""
        )
    with pytest.raises(OAuthRuleError, match="invalid_scope"):
        validate_authorize_request(
            response_type="code", code_challenge_method="S256", scope="admin", redirect_uri="", code_challenge=""
        )
    with pytest.raises(OAuthRuleError, match="redirect_uri is required"):
        validate_authorize_request(
            response_type="code", code_challenge_method="S256", scope="mcp", redirect_uri="", code_challenge=""
        )
    with pytest.raises(OAuthRuleError, match="code_challenge is required"):
        validate_authorize_request(
            response_type="code",
            code_challenge_method="S256",
            scope="mcp",
            redirect_uri=CLIENT_REDIRECT,
            code_challenge="",
        )


# --- Authorize redirect against registration -------------------------------


def test_validate_authorize_redirect_accepts_a_registered_safe_allowed_uri():
    validate_authorize_redirect(
        client_id="client-1",
        redirect_uri=CLIENT_REDIRECT,
        registered_uris=[CLIENT_REDIRECT],
        allowed_hosts={"client.example.test"},
        deliver=_deliver,
    )


def test_validate_authorize_redirect_refuses_unknown_client_and_unregistered_uri():
    with pytest.raises(OAuthRuleError) as unknown:
        validate_authorize_redirect(
            client_id="nobody",
            redirect_uri=CLIENT_REDIRECT,
            registered_uris=None,
            allowed_hosts=frozenset(),
            deliver=_deliver,
        )
    assert unknown.value.detail == "Unknown client_id — register first via POST /oauth/register"
    assert unknown.value.log_reason is None

    with pytest.raises(OAuthRuleError) as unregistered:
        validate_authorize_redirect(
            client_id="client-1",
            redirect_uri="https://elsewhere.example.test/cb",
            registered_uris=[CLIENT_REDIRECT],
            allowed_hosts=frozenset(),
            deliver=_deliver,
        )
    assert unregistered.value.detail == "redirect_uri not registered for this client"
    assert unregistered.value.log_reason is None


def test_validate_authorize_redirect_refuses_a_stored_unsafe_uri_and_marks_it_for_logging():
    """A registration stored before the redirect check tightened is still refused at authorize."""
    smuggled = "https://claude.ai@attacker.example/cb"

    with pytest.raises(OAuthRuleError) as raised:
        validate_authorize_redirect(
            client_id="stale-client",
            redirect_uri=smuggled,
            registered_uris=[smuggled],
            allowed_hosts={"claude.ai"},
            deliver=_deliver,
        )

    assert raised.value.detail == "redirect_uri is not one this server accepts: re-register the client"
    assert raised.value.log_reason == "refused stored unsafe redirect_uri for client stale-client"
    assert raised.value.logged_value == smuggled


def test_validate_authorize_redirect_refuses_a_stored_unlisted_host_and_marks_it_for_logging():
    with pytest.raises(OAuthRuleError) as raised:
        validate_authorize_redirect(
            client_id="client-1",
            redirect_uri=CLIENT_REDIRECT,
            registered_uris=[CLIENT_REDIRECT],
            allowed_hosts={"claude.ai"},
            deliver=_deliver,
        )

    assert "ALLOWED_REDIRECT_HOSTS" in raised.value.detail
    assert raised.value.log_reason == "refused unlisted redirect_uri for client client-1"
    assert raised.value.logged_value == CLIENT_REDIRECT


# --- PKCE verification -----------------------------------------------------


def test_verify_pkce_accepts_matching_s256_verifier():
    verifier = "a-valid-pkce-verifier-string"
    verify_pkce(
        code_challenge=s256_challenge(verifier),
        code_challenge_method="S256",
        code_verifier=verifier,
    )


def test_verify_pkce_refuses_wrong_verifier():
    with pytest.raises(OAuthRuleError) as raised:
        verify_pkce(
            code_challenge=s256_challenge("the-right-verifier"),
            code_challenge_method="S256",
            code_verifier="the-wrong-verifier",
        )

    assert raised.value.detail == "PKCE verification failed: re-authorise the connector"


def test_verify_pkce_refuses_non_ascii_stored_challenge():
    validate_authorize_request(
        response_type="code",
        code_challenge_method="S256",
        scope="mcp",
        redirect_uri=CLIENT_REDIRECT,
        code_challenge="é",
    )

    with pytest.raises(OAuthRuleError) as raised:
        verify_pkce(
            code_challenge="é",
            code_challenge_method="S256",
            code_verifier="the-verifier",
        )

    assert raised.value.detail == "PKCE verification failed: re-authorise the connector"


def test_verify_pkce_refuses_missing_verifier():
    with pytest.raises(OAuthRuleError) as raised:
        verify_pkce(
            code_challenge=s256_challenge("the-right-verifier"),
            code_challenge_method="S256",
            code_verifier="",
        )

    assert raised.value.detail == "code_verifier is required"


@pytest.mark.parametrize("method", ["plain", "", "s256"])
def test_verify_pkce_refuses_non_s256_method_before_checking_verifier(method):
    with pytest.raises(OAuthRuleError) as raised:
        verify_pkce(
            code_challenge=s256_challenge("verifier"),
            code_challenge_method=method,
            code_verifier="",
        )

    assert raised.value.detail == "Unsupported code_challenge_method: re-authorise the connector"
