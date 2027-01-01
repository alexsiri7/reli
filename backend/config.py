"""Centralized environment configuration using pydantic-settings.

All environment variables are defined here as typed fields. Missing or misnamed vars fail fast at
startup instead of silently falling back.

Usage:
    from backend.config import settings

    settings.database_url
"""

import ipaddress
import re
from functools import lru_cache
from typing import Annotated

from pydantic import AnyUrl, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# RFC 7518 §3.2: an HMAC-SHA256 key shorter than the hash output is brute-forceable. A SECRET_KEY
# below this is treated exactly like an empty one (#1534).
MIN_SECRET_KEY_BYTES = 32

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_MAX_HOSTNAME_LENGTH = 253
_MAX_SUBJECT_LENGTH = 255


@lru_cache(maxsize=8)
def parse_networks(cidrs: str) -> tuple[IPNetwork, ...]:
    """The comma-separated *cidrs*, parsed, with blanks dropped. A malformed entry raises ValueError."""
    return tuple(ipaddress.ip_network(entry.strip(), strict=False) for entry in cidrs.split(",") if entry.strip())


def _parse_host_entry(entry: str) -> str:
    if any(ch.isspace() or not ch.isprintable() for ch in entry):
        raise ValueError(f"invalid host: {entry!r}")
    if entry.endswith("."):
        raise ValueError(f"invalid host: {entry!r}")
    is_ipv6 = entry.startswith("[") and entry.endswith("]")
    if not is_ipv6 and ":" in entry:
        raise ValueError(f"must be a bare hostname: {entry!r}")
    try:
        url = AnyUrl(f"https://{entry}/")
    except ValidationError as invalid:
        raise ValueError(f"invalid host: {entry!r}") from invalid
    host = url.host
    if not host or str(url) != f"https://{host}/":
        raise ValueError(f"must be a bare hostname: {entry!r}")
    if not is_ipv6 and (
        len(host) > _MAX_HOSTNAME_LENGTH or not all(_HOSTNAME_LABEL_RE.match(label) for label in host.split("."))
    ):
        raise ValueError(f"invalid host: {entry!r}")
    return host


@lru_cache(maxsize=8)
def parse_hosts(hosts: str) -> frozenset[str]:
    """The comma-separated *hosts*, normalized and lower-cased, with blanks dropped.

    Each entry must be a bare hostname (or bracketed IPv6 literal) — no scheme, path, port,
    userinfo, wildcard, whitespace, control characters, or trailing dot. A malformed entry, or a
    non-blank string that names no host, raises ``ValueError``.
    """
    entries = [entry.strip() for entry in hosts.split(",") if entry.strip()]
    if not entries:
        if hosts.strip():
            raise ValueError("must name at least one host when non-blank")
        return frozenset()
    return frozenset(_parse_host_entry(entry) for entry in entries)


@lru_cache(maxsize=8)
def parse_subjects(subjects: str) -> frozenset[str]:
    """The comma-separated *subjects*, stripped and case-sensitive, with blanks dropped.

    Each entry must be ASCII alphanumeric and at most 255 characters. A malformed entry, or a
    non-blank string that names no subject, raises ``ValueError``.
    """
    entries = [entry.strip() for entry in subjects.split(",") if entry.strip()]
    if not entries:
        if subjects.strip():
            raise ValueError("must name at least one subject when non-blank")
        return frozenset()
    for entry in entries:
        if not (entry.isascii() and entry.isalnum()) or len(entry) > _MAX_SUBJECT_LENGTH:
            raise ValueError(f"each subject must be ASCII alphanumeric and at most {_MAX_SUBJECT_LENGTH} characters")
    return frozenset(entries)


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Keep configured values (e.g. ALLOWED_SUBJECTS or secrets) out of boot ValidationError logs.
        hide_input_in_errors=True,
    )

    # --- Database ---
    DATABASE_URL: str = ""

    # --- Google sign-in (web view and MCP) ---
    # The settings behind the OAuth 2.1 authorization server at /oauth/* and the Google login it
    # delegates to. The sign-in is the only way in to /api and /mcp — #1471 retired the HTTP Basic
    # password that used to sit beside it. Human-provisioned, every one defaulting to empty: an
    # empty value closes the sign-in (501 from /oauth/authorize naming what is missing, no JWT ever
    # accepted) and never stops the boot, so /healthz stays green and a missing secret does not roll
    # the deploy back. ALLOWED_SUBJECTS and ALLOWED_REDIRECT_HOSTS are the exceptions: both are
    # optional, empty leaves them inactive rather than closing the sign-in, and a malformed value
    # fails the boot. The bundle at / is always public; it is the sign-in view.
    #
    # SECRET_KEY signs every JWT Reli mints (HS256) — the only credential /mcp accepts is one of
    # them, so a value that is empty or shorter than MIN_SECRET_KEY_BYTES closes /mcp with a 401
    # rather than opening it; `secret_key_configured` is the one check. Provision with
    # `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
    SECRET_KEY: str = ""
    # Comma-separated Google account emails allowed to sign in. Empty admits nobody.
    ALLOWED_EMAILS: str = ""
    # Optional comma-separated Google account `sub` values allowed to sign in. When set, both
    # ALLOWED_EMAILS and ALLOWED_SUBJECTS must match; empty checks ALLOWED_EMAILS alone.
    # Human-provisioned; a malformed value fails the boot.
    ALLOWED_SUBJECTS: str = ""
    # Where Google sends the browser back: `<base>/api/auth/google/callback`, registered verbatim on
    # the OAuth client. No localhost default — an empty value is "not configured", never a guess
    # sent to Google.
    GOOGLE_AUTH_REDIRECT_URI: str = ""
    # The issuer and the base of the OAuth metadata documents. When empty it is derived from
    # GOOGLE_AUTH_REDIRECT_URI's scheme and host.
    RELI_BASE_URL: str = ""
    # Optional comma-separated hostnames permitted to receive an OAuth authorization code at
    # /oauth/register and /oauth/authorize. Empty allows any https host (and loopback). Once set,
    # exact host match applies and loopback hosts (localhost, 127.0.0.1) must be listed too if used.
    # Human-provisioned; a malformed value fails the boot.
    ALLOWED_REDIRECT_HOSTS: str = ""
    # The Web application OAuth client that identifies Reli to Google during a sign-in. #1488
    # deleted the Calendar and Gmail readers, so this is the only Google credential Reli holds.
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""

    # --- Search by meaning (#1948) ---
    # The key for the embedding service search_things uses (text-embedding-3-small through Requesty,
    # backend/embeddings.py). Human-provisioned, kept in Doppler; never logged. Empty is safe: the
    # boot succeeds and search answers by words alone, saying that meaning was not used.
    REQUESTY_API_KEY: str = ""

    # --- Production ---
    # Railway sets RAILWAY_ENVIRONMENT_NAME on every deploy, staging included; PRODUCTION is the
    # same switch for a host outside it. Either one set marks a deploy, which takes the API docs
    # offline (#1476). HIDE_API_DOCS takes the docs offline without making this a deploy: the
    # self-hosted staging compose sets it because its own Postgres speaks no TLS, which a deploy
    # would refuse (#1720).
    RAILWAY_ENVIRONMENT_NAME: str = ""
    PRODUCTION: str = ""
    HIDE_API_DOCS: str = ""

    # --- Logging ---
    LOG_LEVEL: str = "INFO"

    # --- Rate limiting (#1475) ---
    # In-process token buckets, one per tier and caller (backend/rate_limit.py); each limit is
    # requests per minute. TRUSTED_PROXY_CIDRS names the proxies whose X-Forwarded-For is believed.
    # Empty trusts no header, so every request is keyed by its peer address. Human-provisioned like
    # SECRET_KEY: only someone who can see the deploy's ingress knows the ranges.
    RATE_LIMIT_REGISTRATION_PER_MINUTE: Annotated[int, Field(ge=1)] = 5
    RATE_LIMIT_AUTH_PER_MINUTE: Annotated[int, Field(ge=1)] = 10
    RATE_LIMIT_API_PER_MINUTE: Annotated[int, Field(ge=1)] = 60
    TRUSTED_PROXY_CIDRS: str = ""

    # --- Sentry ---
    SENTRY_DSN: str = ""
    SENTRY_ENVIRONMENT: str = "production"
    SENTRY_TRACES_SAMPLE_RATE: float = 0.2

    @field_validator("ALLOWED_SUBJECTS")
    @classmethod
    def _subjects_parse(cls, value: str) -> str:
        # A typo must fail the boot rather than silently lock the owner out or ignore the setting.
        parse_subjects(value)
        return value

    @field_validator("ALLOWED_REDIRECT_HOSTS")
    @classmethod
    def _redirect_hosts_parse(cls, value: str) -> str:
        # A typo must fail the boot rather than silently restrict to the wrong host or to nothing.
        parse_hosts(value)
        return value

    @field_validator("TRUSTED_PROXY_CIDRS")
    @classmethod
    def _cidrs_parse(cls, value: str) -> str:
        # A typo must fail the boot rather than silently trust nothing, or everything.
        parse_networks(value)
        return value

    @property
    def allowed_subjects(self) -> frozenset[str]:
        """The ALLOWED_SUBJECTS set, stripped and case-sensitive. Empty means only ALLOWED_EMAILS is checked."""
        return parse_subjects(self.ALLOWED_SUBJECTS)

    @property
    def allowed_redirect_hosts(self) -> frozenset[str]:
        """The ALLOWED_REDIRECT_HOSTS set, normalized and lower-cased. Empty means any https host."""
        return parse_hosts(self.ALLOWED_REDIRECT_HOSTS)

    @property
    def trusted_proxy_networks(self) -> tuple[IPNetwork, ...]:
        """The TRUSTED_PROXY_CIDRS networks. Empty means no X-Forwarded-For is trusted."""
        return parse_networks(self.TRUSTED_PROXY_CIDRS)

    @property
    def allowed_emails(self) -> frozenset[str]:
        """The ALLOWED_EMAILS list, lower-cased, with blanks dropped. Empty means nobody may sign in."""
        return frozenset(email.strip().lower() for email in self.ALLOWED_EMAILS.split(",") if email.strip())

    @property
    def production(self) -> bool:
        """Whether this is a deploy rather than a local run: RAILWAY_ENVIRONMENT_NAME or PRODUCTION set."""
        return bool(self.RAILWAY_ENVIRONMENT_NAME or self.PRODUCTION)

    @property
    def api_docs_hidden(self) -> bool:
        """Whether /openapi.json, /docs and /redoc are offline: on any deploy, or with HIDE_API_DOCS set."""
        return self.production or bool(self.HIDE_API_DOCS)

    @property
    def secret_key_configured(self) -> bool:
        """Whether SECRET_KEY can sign a JWT: set, and at least MIN_SECRET_KEY_BYTES long."""
        return len(self.SECRET_KEY.encode("utf-8")) >= MIN_SECRET_KEY_BYTES

    @property
    def database_url(self) -> str:
        """The Postgres connection string, which must come from the environment.

        There is no fallback: an unset ``DATABASE_URL`` raises rather than silently pointing the
        service at a local file, so a misconfigured deploy fails loudly instead of serving an
        empty database.
        """
        if not self.DATABASE_URL:
            raise RuntimeError(
                "DATABASE_URL is not set. Reli requires a Postgres connection string; there is no local-file fallback."
            )
        return self.DATABASE_URL


settings = Settings()
