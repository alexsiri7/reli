"""Settings: the database URL comes from the environment, or not at all."""

import pytest
from pydantic import ValidationError

from backend.config import MIN_SECRET_KEY_BYTES, Settings


def test_database_url_raises_when_unset():
    """There is no local-file fallback, so a missing DATABASE_URL fails loudly."""
    settings = Settings(DATABASE_URL="")
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        _ = settings.database_url


def test_database_url_is_returned_verbatim():
    url = "postgresql://reli:secret@db.example.test:5432/reli"
    assert Settings(DATABASE_URL=url).database_url == url


def test_sign_in_settings_default_to_empty_and_do_not_raise():
    """The Google sign-in settings close the sign-in when unset; none of them may stop the boot."""
    settings = Settings(DATABASE_URL="x")

    assert settings.SECRET_KEY == ""
    assert settings.ALLOWED_EMAILS == ""
    assert settings.ALLOWED_SUBJECTS == ""
    assert settings.GOOGLE_AUTH_REDIRECT_URI == ""
    assert settings.RELI_BASE_URL == ""
    assert settings.ALLOWED_REDIRECT_HOSTS == ""
    assert settings.GOOGLE_CLIENT_ID == ""
    assert settings.GOOGLE_CLIENT_SECRET == ""


def test_secret_key_is_configured_only_at_thirty_two_bytes_or_more():
    """#1534: a set-but-short key is treated as unset, so it closes the sign-in instead of signing."""
    assert MIN_SECRET_KEY_BYTES == 32
    assert not Settings(DATABASE_URL="x", SECRET_KEY="").secret_key_configured
    assert not Settings(DATABASE_URL="x", SECRET_KEY="x").secret_key_configured
    assert not Settings(DATABASE_URL="x", SECRET_KEY="k" * 31).secret_key_configured
    assert Settings(DATABASE_URL="x", SECRET_KEY="k" * 32).secret_key_configured
    assert Settings(
        DATABASE_URL="x", SECRET_KEY="a-test-secret-key-that-is-forty-eight-chars-long"
    ).secret_key_configured


def test_secret_key_length_is_counted_in_bytes_not_characters():
    """The HMAC key is the UTF-8 encoding, so that is what RFC 7518's 32-byte floor is measured on."""
    assert not Settings(DATABASE_URL="x", SECRET_KEY="é" * 15).secret_key_configured
    assert Settings(DATABASE_URL="x", SECRET_KEY="é" * 16).secret_key_configured


def test_no_google_data_credential_setting_survives():
    """#1488: the Calendar and Gmail grant is gone, so nothing may read a refresh token."""
    assert not hasattr(Settings(DATABASE_URL="x"), "GOOGLE_REFRESH_TOKEN")


def test_allowed_emails_is_parsed_lower_cased_and_empty_admits_nobody():
    assert Settings(DATABASE_URL="x", ALLOWED_EMAILS="").allowed_emails == frozenset()
    assert Settings(DATABASE_URL="x", ALLOWED_EMAILS=" , ").allowed_emails == frozenset()
    assert Settings(DATABASE_URL="x", ALLOWED_EMAILS=" Owner@Example.com ,second@example.com,").allowed_emails == {
        "owner@example.com",
        "second@example.com",
    }


def test_either_deploy_switch_marks_a_deploy():
    """#1476: Railway sets RAILWAY_ENVIRONMENT_NAME on every deploy; PRODUCTION is the switch elsewhere."""
    assert not Settings(DATABASE_URL="x").production
    assert Settings(DATABASE_URL="x", RAILWAY_ENVIRONMENT_NAME="staging").production
    assert Settings(DATABASE_URL="x", PRODUCTION="1").production


def test_hide_api_docs_hides_the_docs_without_marking_a_deploy():
    """#1720: the self-hosted staging deploy hides its docs, but must not refuse its plaintext Postgres."""
    assert not Settings(DATABASE_URL="x").api_docs_hidden
    assert Settings(DATABASE_URL="x", PRODUCTION="1").api_docs_hidden
    hidden = Settings(DATABASE_URL="x", HIDE_API_DOCS="1")
    assert hidden.api_docs_hidden and not hidden.production


def test_rate_limits_default_to_the_requirement_and_trust_no_proxy():
    settings = Settings(DATABASE_URL="x")

    assert settings.RATE_LIMIT_REGISTRATION_PER_MINUTE == 5
    assert settings.RATE_LIMIT_AUTH_PER_MINUTE == 10
    assert settings.RATE_LIMIT_API_PER_MINUTE == 60
    assert settings.trusted_proxy_networks == ()


def test_a_malformed_trusted_proxy_cidr_fails_the_boot():
    """A typo must not silently mean "trust nothing" or "trust everything"."""
    with pytest.raises(ValidationError, match="TRUSTED_PROXY_CIDRS"):
        Settings(DATABASE_URL="x", TRUSTED_PROXY_CIDRS="10.0.0.0/8, not-a-network")
    assert [str(n) for n in Settings(DATABASE_URL="x", TRUSTED_PROXY_CIDRS=" 10.0.0.0/8 ,").trusted_proxy_networks] == [
        "10.0.0.0/8"
    ]


def test_allowed_redirect_hosts_defaults_to_empty_and_normalizes_entries():
    assert Settings(DATABASE_URL="x", ALLOWED_REDIRECT_HOSTS="").allowed_redirect_hosts == frozenset()
    assert Settings(DATABASE_URL="x", ALLOWED_REDIRECT_HOSTS="   ").allowed_redirect_hosts == frozenset()
    assert Settings(
        DATABASE_URL="x",
        ALLOWED_REDIRECT_HOSTS=" Claude.AI , localhost, 127.0.0.1, [::1], bücher.example,",
    ).allowed_redirect_hosts == {
        "claude.ai",
        "localhost",
        "127.0.0.1",
        "[::1]",
        "xn--bcher-kva.example",
    }


@pytest.mark.parametrize(
    "value",
    [
        "https://claude.ai",
        "claude.ai/cb",
        "claude.ai:8443",
        "claude.ai:443",
        "u@claude.ai",
        "*.claude.ai",
        ",",
        "claude.ai;claude.com",
        '"claude.ai,claude.com"',
        "'claude.ai'",
        ".claude.ai",
        "claude..ai",
        "claude.ai.",
        "127.0.0.1.",
        "ALLOWED_REDIRECT_HOSTS=claude.ai",
        "claude.ai\nclaude.com",
        "claude.ai\tclaude.com",
        "claude.ai claude.com",
        "(claude.ai)",
        "claude.ai=",
        "claude.ai&x",
        "-claude.ai",
        "::1",
        "[::1]:443",
        "[not-an-ip]",
    ],
    ids=[
        "scheme",
        "path",
        "port",
        "default-port",
        "userinfo",
        "wildcard",
        "comma-only",
        "semicolon",
        "double-quotes",
        "single-quotes",
        "leading-dot",
        "empty-label",
        "trailing-dot",
        "ipv4-trailing-dot",
        "key-equals-value",
        "embedded-newline",
        "embedded-tab",
        "embedded-space",
        "parentheses",
        "trailing-equals",
        "ampersand",
        "leading-hyphen",
        "unbracketed-ipv6",
        "ipv6-port",
        "invalid-bracketed-ipv6",
    ],
)
def test_a_malformed_allowed_redirect_hosts_fails_the_boot(value):
    """A typo must fail the boot rather than silently mean unrestricted or the wrong host."""
    with pytest.raises(ValidationError, match="ALLOWED_REDIRECT_HOSTS"):
        Settings(DATABASE_URL="x", ALLOWED_REDIRECT_HOSTS=value)


def test_allowed_subjects_defaults_to_empty_strips_and_keeps_case():
    assert Settings(DATABASE_URL="x", ALLOWED_SUBJECTS="").allowed_subjects == frozenset()
    assert Settings(DATABASE_URL="x", ALLOWED_SUBJECTS="   ").allowed_subjects == frozenset()
    assert Settings(DATABASE_URL="x", ALLOWED_SUBJECTS=" 1234567890 , AbC987 ,").allowed_subjects == {
        "1234567890",
        "AbC987",
    }
    max_length = "1" * 255
    assert Settings(DATABASE_URL="x", ALLOWED_SUBJECTS=max_length).allowed_subjects == {max_length}


@pytest.mark.parametrize(
    "value",
    [
        "owner@example.com",
        '"1234567890"',
        "'1234567890'",
        "123;456",
        "123 456",
        "ALLOWED_SUBJECTS=123",
        ",",
        " , ",
        "1" * 256,
        "é123",
    ],
    ids=[
        "email",
        "double-quotes",
        "single-quotes",
        "semicolon",
        "embedded-space",
        "key-equals-value",
        "comma-only",
        "spaced-comma",
        "too-long",
        "non-ascii",
    ],
)
def test_a_malformed_allowed_subjects_fails_the_boot(value):
    """A typo must fail the boot rather than silently ignore the restriction or lock out the owner."""
    with pytest.raises(ValidationError, match="ALLOWED_SUBJECTS"):
        Settings(DATABASE_URL="x", ALLOWED_SUBJECTS=value)


@pytest.mark.parametrize(
    ("value", "forbidden"),
    [
        ("owner@example.com", ("owner@example.com",)),
        ('111111,"222222"', ("111111", "222222")),
    ],
    ids=["mis-pasted-email", "valid-beside-malformed"],
)
def test_a_malformed_allowed_subjects_boot_error_does_not_repeat_the_value(value, forbidden):
    with pytest.raises(ValidationError, match="ALLOWED_SUBJECTS") as exc_info:
        Settings(DATABASE_URL="x", ALLOWED_SUBJECTS=value)
    message = str(exc_info.value)
    for fragment in forbidden:
        assert fragment not in message
