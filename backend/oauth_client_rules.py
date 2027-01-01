"""Pure OAuth 2.1 client-registration, authorize-request, redirect-URI and PKCE rules (#1965).

Nothing here touches HTTP responses, logging, settings, ``oauth_state`` or a database session:
:mod:`backend.mcp_oauth` calls these functions, translates :class:`OAuthRuleError` into a 400
response (or an ``invalid_grant`` token error) and keeps logging, storage, state generation and
the consent page.

Callers pass *deliver* — the exact URL string the real redirect helper would place in ``Location``
— so the redirect rules inspect what the browser will actually parse without re-implementing
percent-quoting or importing HTTP response types here.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from typing import Annotated, Literal, get_args

from pydantic import AfterValidator, AnyUrl, BaseModel, Field, ValidationError

# The longest redirect URI a registration keeps, in UTF-8 bytes, and the bound authorize puts on
# every value it stores. Percent-encoding turns a byte into at most three, so a token form carrying
# the longest URI still fits in MAX_BODY_BYTES — a bound in characters would not, since one
# character can be four bytes.
MAX_PARAM_LENGTH = 2048

# The only client authentication methods /oauth/token implements: a secret arrives in the form
# body or not at all. Registration refuses any other, so a client is never told to authenticate a
# way that would fail.
TOKEN_ENDPOINT_AUTH_METHODS = ("none", "client_secret_post")
# The only grant and response types /oauth/authorize and /oauth/token implement. Registration
# refuses any other, so a client is never promised a flow this server does not support.
_GrantType = Literal["authorization_code", "refresh_token"]
_ResponseType = Literal["code"]
GRANT_TYPES: tuple[str, ...] = get_args(_GrantType)
RESPONSE_TYPES: tuple[str, ...] = get_args(_ResponseType)
# The one PKCE method this server supports (OAuth 2.1 / RFC 7636).
CODE_CHALLENGE_METHOD = "S256"
# The one scope there is: every token grants the whole graph, so any other name would promise a
# narrower grant than the token carries.
MCP_SCOPE = "mcp"

_REDIRECT_HOST_NOT_ALLOWED = (
    "redirect_uri host is not in ALLOWED_REDIRECT_HOSTS: "
    "a human adds it to that setting on this deploy if the connector is trusted"
)
_UNSAFE_REDIRECT_DETAIL = (
    "redirect_uri must use https with no user info (or http://localhost / http://127.0.0.1 for development)"
)


class OAuthRuleError(ValueError):
    """A registration, authorize, or PKCE rule refused the request.

    ``detail`` is the client-facing explanation. When ``log_reason`` is set, the HTTP layer logs
    it at warning level, appending a bounded ``repr`` of ``logged_value`` when carried so
    caller-supplied input is never logged raw or unbounded.
    """

    def __init__(
        self,
        detail: str,
        *,
        log_reason: str | None = None,
        logged_value: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.log_reason = log_reason
        self.logged_value = logged_value


def _within_param_bytes(value: str) -> str:
    if len(value.encode()) > MAX_PARAM_LENGTH:
        raise ValueError(f"must be at most {MAX_PARAM_LENGTH} bytes as UTF-8")
    return value


_RedirectUri = Annotated[str, AfterValidator(_within_param_bytes)]


def is_supported_scope(scope: str) -> bool:
    """Whether *scope* asks for ``mcp`` and nothing else; an empty one is the default, RFC 6749 §3.3."""
    return set(scope.split()) <= {MCP_SCOPE}


class ClientMetadata(BaseModel):
    """The RFC 7591 metadata a registration keeps. Anything else in the body is ignored, as §2 allows."""

    redirect_uris: list[_RedirectUri] | None = None
    client_name: str = ""
    grant_types: list[_GrantType] = Field(default=["authorization_code"], min_length=1)
    response_types: list[_ResponseType] = Field(default=["code"], min_length=1)
    token_endpoint_auth_method: str = "client_secret_post"
    scope: str = MCP_SCOPE


def _describe(invalid: ValidationError) -> str:
    """The first problem only, as a field path and pydantic's own message.

    Nothing from the body reaches the log or the response, and the size of neither follows the body:
    a list of thousands of wrong elements is one error, not one line each.
    """
    first = invalid.errors()[0]
    return f"{'.'.join(str(part) for part in first['loc']) or 'body'}: {first['msg']}"


def _as_delivered(uri: str, deliver: Callable[[str], str]) -> AnyUrl:
    """``uri`` as the browser reads it once the redirect helper sends it there.

    ``RedirectResponse`` percent-quotes the URL on the way out, which changes what some characters
    mean: a backslash, which the URL standard reads as ``/``, arrives as ``%5C`` and leaves whatever
    precedes the next ``@`` as user info. So the registered string is sent through that same
    redirect and its ``Location`` parsed by ``AnyUrl``, which parses as a browser does (WHATWG);
    the query the redirect appends cannot move the authority. Raises ``ValidationError`` when that
    form is not a URL.
    """
    return AnyUrl(deliver(uri))


def delivered_host(uri: str, *, deliver: Callable[[str], str]) -> str:
    """The host a browser would reach when redirected to *uri*."""
    return _as_delivered(uri, deliver).host or ""


def redirect_uri_is_safe(uri: str, *, deliver: Callable[[str], str]) -> bool:
    """Whether ``uri`` may receive an authorization code.

    It must be ``https``, or ``http`` to localhost, and carry no userinfo, as the browser reads it,
    so the host checked is the host the code is delivered to (#1702).
    """
    try:
        parsed = _as_delivered(uri, deliver)
    except ValidationError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return parsed.scheme == "https" or (parsed.scheme == "http" and parsed.host in ("localhost", "127.0.0.1"))


def redirect_host_is_allowed(
    uri: str,
    allowed_hosts: AbstractSet[str],
    *,
    deliver: Callable[[str], str],
) -> bool:
    """Whether ``uri``'s delivered host is permitted by *allowed_hosts*.

    Empty means unrestricted. Called only on URIs that already passed :func:`redirect_uri_is_safe`.
    """
    return not allowed_hosts or _as_delivered(uri, deliver).host in allowed_hosts


def validate_registration(
    raw: bytes,
    *,
    allowed_hosts: AbstractSet[str],
    deliver: Callable[[str], str],
) -> ClientMetadata:
    """Parse and validate an RFC 7591 registration body.

    Check order: metadata model validation, ``token_endpoint_auth_method``, ``scope``, then for
    each ``redirect_uri`` in turn: safety, then host allowlist.
    """
    try:
        metadata = ClientMetadata.model_validate_json(raw)
    except ValidationError as invalid:
        problems = _describe(invalid)
        raise OAuthRuleError(
            f"invalid_client_metadata: {problems}",
            log_reason=f"rejected registration with invalid client metadata: {problems}",
        ) from invalid

    if metadata.token_endpoint_auth_method not in TOKEN_ENDPOINT_AUTH_METHODS:
        raise OAuthRuleError(
            f"token_endpoint_auth_method must be one of {', '.join(TOKEN_ENDPOINT_AUTH_METHODS)}",
            log_reason="rejected token_endpoint_auth_method during registration",
            logged_value=metadata.token_endpoint_auth_method,
        )

    if not is_supported_scope(metadata.scope):
        raise OAuthRuleError(
            f"invalid_client_metadata: scope must be {MCP_SCOPE}",
            log_reason="rejected scope during registration",
            logged_value=metadata.scope,
        )

    for uri in metadata.redirect_uris or []:
        if not redirect_uri_is_safe(uri, deliver=deliver):
            raise OAuthRuleError(
                _UNSAFE_REDIRECT_DETAIL,
                log_reason="rejected unsafe redirect_uri during registration",
                logged_value=uri,
            )
        if not redirect_host_is_allowed(uri, allowed_hosts, deliver=deliver):
            raise OAuthRuleError(
                _REDIRECT_HOST_NOT_ALLOWED,
                log_reason="rejected unlisted redirect_uri during registration",
                logged_value=uri,
            )

    return metadata


def validate_authorize_request(
    *,
    response_type: str,
    code_challenge_method: str,
    scope: str,
    redirect_uri: str,
    code_challenge: str,
) -> None:
    """Check the protocol parameters of ``GET /oauth/authorize`` before touching the database."""
    if response_type not in RESPONSE_TYPES:
        raise OAuthRuleError(f"Only response_type={', '.join(RESPONSE_TYPES)} is supported")
    if code_challenge_method != CODE_CHALLENGE_METHOD:
        raise OAuthRuleError(f"Only code_challenge_method={CODE_CHALLENGE_METHOD} is supported")
    if not is_supported_scope(scope):
        raise OAuthRuleError(f"invalid_scope: only scope={MCP_SCOPE} is supported")
    if not redirect_uri:
        raise OAuthRuleError("redirect_uri is required")
    if not code_challenge:
        raise OAuthRuleError("code_challenge is required (PKCE required)")


def validate_authorize_redirect(
    *,
    client_id: str,
    redirect_uri: str,
    registered_uris: Sequence[str] | None,
    allowed_hosts: AbstractSet[str],
    deliver: Callable[[str], str],
) -> None:
    """Check *redirect_uri* against the client's stored registration, safety rules and host allowlist."""
    if registered_uris is None:
        raise OAuthRuleError("Unknown client_id — register first via POST /oauth/register")
    if redirect_uri not in registered_uris:
        raise OAuthRuleError("redirect_uri not registered for this client")
    # A registration stored before the check tightened can still hold an unsafe URI.
    if not redirect_uri_is_safe(redirect_uri, deliver=deliver):
        raise OAuthRuleError(
            "redirect_uri is not one this server accepts: re-register the client",
            log_reason=f"refused stored unsafe redirect_uri for client {client_id}",
            logged_value=redirect_uri,
        )
    if not redirect_host_is_allowed(redirect_uri, allowed_hosts, deliver=deliver):
        raise OAuthRuleError(
            _REDIRECT_HOST_NOT_ALLOWED,
            log_reason=f"refused unlisted redirect_uri for client {client_id}",
            logged_value=redirect_uri,
        )


def s256_challenge(verifier: str) -> str:
    """The PKCE ``S256`` challenge for *verifier* (RFC 7636 §4.2)."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def verify_pkce(*, code_challenge: str, code_challenge_method: str, code_verifier: str) -> None:
    """Verify *code_verifier* against a stored PKCE challenge, failing closed on non-S256 methods."""
    if code_challenge_method != CODE_CHALLENGE_METHOD:
        raise OAuthRuleError("Unsupported code_challenge_method: re-authorise the connector")
    if not code_verifier:
        raise OAuthRuleError("code_verifier is required")
    if s256_challenge(code_verifier) != code_challenge:
        raise OAuthRuleError("PKCE verification failed: re-authorise the connector")
