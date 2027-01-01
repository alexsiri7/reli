"""Flow state for the OAuth 2.1 authorization server in :mod:`backend.mcp_oauth` and the web view's sign-in.

Six stores, each a bounded table of short-lived rows keyed by an opaque string: the clients that
registered themselves, the MCP sign-ins in flight, the authorization codes waiting to be exchanged,
the refresh tokens issued — consumed ones kept, without the account they were issued to, until they
expire or the pool of consumed tokens forgets them, so a replay is recognised — the web view's
sign-ins in flight, and the ``jti`` of every JWT logout revoked, kept until that JWT would have
expired anyway. A seventh table, ``mcp_users``, is not a store: it holds the Google ``subject`` and
``email`` of each account a live refresh token names by ``user_id`` (#1825), so no refresh token
carries either. It is keyed by no credential and has no cap: only an account that passed
``ALLOWED_EMAILS`` gets a row, and the next sign-in or family revocation forgets every account no
live refresh token names. None of it is a Thing and nothing here touches the graph, so nothing
here is journalled — the journal records mutations of Things and relationships, and these rows are
the authorization server's bookkeeping (docs/auth-recovery.md §6.1).

Every access purges expired rows first, so a store never holds anything past its ``expires_at``,
and no store grows past its cap. At the cap the stores part ways: the three a caller without any
credential can write to — registrations, MCP sign-ins in flight, web sign-ins in flight — evict the
row nearest expiry to make room, so a flood can displace other unfinished flows but never lock the
owner out for longer than it lasts; the three only a signed-in account can write to — authorization
codes, refresh tokens and revoked tokens — refuse with :class:`StoreFullError`, because evicting
there would revoke a live session to admit a new one, or bring a revoked one back. A registration
lives an hour until a token is minted for it, then until thirty days after that sign-in. Only
``mcp_refresh_tokens`` keeps rows that are no longer redeemable: a consumed token stays until it
expires or until the pool of consumed tokens is full, the earliest-consumed going first, and it
never counts against the refusing cap on live tokens (#1804).

Authorization codes and refresh tokens are stored as the SHA-256 digest of the value handed to the
client and looked up by the digest of the value presented (#1530), so a reader of the database or a
backup holds nothing redeemable, and the plaintext is never read back. A client secret is held the
same way (#1715), as its digest in ``mcp_registered_clients.client_secret``; :mod:`backend.mcp_oauth`
computes and compares it, because that store is keyed by the public ``client_id`` and so cannot
hash the secret for it.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Column, DateTime, Text, delete, func, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel, select

logger = logging.getLogger(__name__)

MAX_ENTRIES = 10_000
# The share of a refusing store's cap at which each insert warns.
NEARLY_FULL = 0.8


def credential_digest(value: str) -> str:
    """What a store that ``hashes_keys`` stores *value* under; the hashing revision computes the same in SQL."""
    return hashlib.sha256(value.encode()).hexdigest()


def _text(primary_key: bool = False) -> Any:
    return Field(sa_column=Column(Text, primary_key=primary_key, nullable=False))


def _json_list() -> Any:
    return Field(default_factory=list, sa_column=Column(JSONB, nullable=False))


def _expires_at() -> Any:
    return Field(sa_column=Column(DateTime(timezone=True), nullable=False))


class McpRegisteredClientRecord(SQLModel, table=True):
    """A client that registered itself through ``POST /oauth/register`` (RFC 7591)."""

    __tablename__ = "mcp_registered_clients"

    client_id: str = _text(primary_key=True)
    client_secret: str = _text()
    redirect_uris: list[str] = _json_list()
    client_name: str = _text()
    grant_types: list[str] = _json_list()
    response_types: list[str] = _json_list()
    token_endpoint_auth_method: str = _text()
    scope: str = _text()
    expires_at: datetime = _expires_at()


class McpOAuthSessionRecord(SQLModel, table=True):
    """A sign-in in flight: what the client asked for, keyed by the state sent to Google."""

    __tablename__ = "mcp_oauth_sessions"

    server_state: str = _text(primary_key=True)
    client_state: str = _text()
    redirect_uri: str = _text()
    code_challenge: str = _text()
    code_challenge_method: str = _text()
    client_id: str = _text()
    scope: str = _text()
    google_code_verifier: str = _text()
    expires_at: datetime = _expires_at()


class McpAuthCodeRecord(SQLModel, table=True):
    """An authorization code minted after a Google sign-in, waiting for ``POST /oauth/token``.

    Keyed by the code's digest, not the code.
    """

    __tablename__ = "mcp_auth_codes"

    auth_code: str = _text(primary_key=True)
    subject: str = _text()
    email: str = _text()
    code_challenge: str = _text()
    code_challenge_method: str = _text()
    redirect_uri: str = _text()
    client_id: str = _text()
    scope: str = _text()
    expires_at: datetime = _expires_at()


class McpUserRecord(SQLModel, table=True):
    """The identity a live refresh token names by ``user_id`` (#1825): one row per Google account.

    Written at the code exchange, read at every rotation for the ``ALLOWED_EMAILS`` re-check and the
    JWT's claims, and forgotten by the next sign-in or family revocation once no live refresh token
    names it.
    """

    __tablename__ = "mcp_users"

    user_id: str = _text(primary_key=True)
    subject: str = Field(sa_column=Column(Text, nullable=False, unique=True))
    email: str = _text()


class McpRefreshTokenRecord(SQLModel, table=True):
    """A refresh token issued by ``POST /oauth/token``.

    Live until one ``grant_type=refresh_token`` exchange consumes it, then kept until it expires, or
    until the pool of consumed tokens forgets it, earliest-consumed first, so that presenting it
    again is recognised as a replay and revokes its family — every token rotated from the same
    authorization-code exchange, which all share ``family_id``. Keyed by the token's digest, not the
    token. A live row names its account only by ``user_id`` into ``mcp_users`` (#1825), and consuming
    it nulls ``user_id`` (#1715): recognising a replay needs no account, so a consumed row no longer
    says whose it was. A client that did not register the ``refresh_token`` grant also gets a row,
    keyed by a token never handed out and expiring with its access token, so the family can be
    revoked per connector (#1977).
    """

    __tablename__ = "mcp_refresh_tokens"

    refresh_token: str = _text(primary_key=True)
    user_id: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    client_id: str = _text()
    scope: str = _text()
    family_id: str = _text()
    consumed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    expires_at: datetime = _expires_at()


class RevokedTokenRecord(SQLModel, table=True):
    """A JWT logout ended, by its ``jti``, until the ``exp`` after which nothing would accept it anyway."""

    __tablename__ = "revoked_tokens"

    jti: str = _text(primary_key=True)
    expires_at: datetime = _expires_at()


class WebOAuthSessionRecord(SQLModel, table=True):
    """A web-view sign-in in flight: the PKCE verifier, keyed by the state sent to Google."""

    __tablename__ = "web_oauth_sessions"

    state: str = _text(primary_key=True)
    google_code_verifier: str = _text()
    expires_at: datetime = _expires_at()


@dataclass(frozen=True)
class Store:
    """One of the six stores, with the most live rows it may hold and what happens at that cap.

    An evicting store deletes the row nearest its ``expires_at`` to make room; one that does not
    evict raises :class:`StoreFullError`. For the session stores every row gets the same TTL at
    insert, so nearest expiry is oldest. For the registered clients it is what makes eviction safe:
    an unused registration has at most an hour left and a used one up to thirty days, so eviction
    reaches every unused one first — except a used client in its final hour, which a flood may
    displace up to an hour early; its connector re-authorises, the remedy it was about to need.

    A store that hashes keys stores each row under :func:`credential_digest` of its key and is read
    by the digest of the presented value, so the row holds nothing redeemable.

    A store with ``max_consumed`` holds rows that can be consumed: ``max_entries`` counts only its
    live rows (``consumed_at`` null), and it keeps at most ``max_consumed`` consumed rows, forgetting
    the earliest-consumed first.
    """

    model: type[SQLModel]
    max_entries: int
    evicts: bool = False
    hashes_keys: bool = False
    max_consumed: int | None = None

    @property
    def primary_key(self) -> str:
        return str(self.model.__table__.primary_key.columns.keys()[0])  # type: ignore[attr-defined]


# Whether a store evicts follows from who can write to it. Registrations, MCP sign-ins and web
# sign-ins are written by callers holding no credential, so a full store must make room rather
# than refuse — a refusal would let a flood lock the owner out for as long as the rows live. An
# authorization code exists only after the Google sign-in passed ALLOWED_EMAILS, and a refresh
# token only after that allowlist is re-checked at issuance, so nobody unauthenticated can fill
# those two; evicting from them would revoke a live session to admit a new one, and refusing the
# new one is the lesser harm. A revoked token is written only by a logout presenting a session this
# Reli signed, and evicting one would bring it back to life, so that store refuses too. One hundred
# registrations is far more than one owner's connectors will ever hold at once.
#
# A consumed refresh token redeems nothing and is kept only so a replay is recognised, so consumed
# tokens sit in a pool of their own that forgets the earliest-consumed rather than refusing (#1804).
# Forgetting one turns its replay into "invalid or expired" rather than a family revocation, and
# never touches a live token. The pool is MAX_ENTRIES, which a dozen connectors refreshing hourly
# do not reach within the thirty days a row lives.
#
# Whether a store hashes its keys follows from what the key redeems. An authorization code or a
# refresh token is the credential itself, so the row holds its digest. A client_id is public, and
# the two sign-in states are the OAuth ``state`` parameter: they travel in URLs and redeem nothing
# on their own, so those three stay keyed by the value. A ``jti`` redeems nothing without the signed
# token around it, so revoked tokens are keyed by the value too.
mcp_registered_clients = Store(McpRegisteredClientRecord, max_entries=100, evicts=True)
mcp_oauth_sessions = Store(McpOAuthSessionRecord, max_entries=MAX_ENTRIES, evicts=True)
mcp_auth_codes = Store(McpAuthCodeRecord, max_entries=MAX_ENTRIES, hashes_keys=True)
mcp_refresh_tokens = Store(McpRefreshTokenRecord, max_entries=MAX_ENTRIES, hashes_keys=True, max_consumed=MAX_ENTRIES)
web_oauth_sessions = Store(WebOAuthSessionRecord, max_entries=MAX_ENTRIES, evicts=True)
revoked_tokens = Store(RevokedTokenRecord, max_entries=MAX_ENTRIES)


class StoreFullError(Exception):
    """The store is at its cap even after purging expired rows."""


def _purge_expired(session: Session, store: Store) -> None:
    session.execute(delete(store.model).where(store.model.expires_at <= datetime.now(UTC)))  # type: ignore[attr-defined]


def _stored_key(store: Store, key: str) -> str:
    return credential_digest(key) if store.hashes_keys else key


def _live_rows_besides(session: Session, store: Store, key: str) -> int:
    """Count live rows other than *key* that count against ``store.max_entries``.

    For a store with ``max_consumed``, only unconsumed rows count. Excluding *key* means replacing
    an existing row in a full store neither refuses nor evicts.
    """
    table = store.model.__table__  # type: ignore[attr-defined]
    pk = table.c[store.primary_key]
    counted = select(func.count()).select_from(store.model).where(pk != key)
    if store.max_consumed is not None:
        counted = counted.where(table.c.consumed_at.is_(None))
    return session.exec(counted).one()


def _make_room(session: Session, store: Store, key: str) -> None:
    """Apply the store's cap policy before inserting *key*: refuse, evict, or warn.

    At ``max_entries``, an evicting store deletes the row(s) nearest ``expires_at`` (never *key*),
    while a refusing store rolls back — purge and any prior uncommitted consume included — and
    raises :class:`StoreFullError`. Below the cap, a refusing store warns on each insert that
    reaches ``NEARLY_FULL`` of ``max_entries``. Does not commit.
    """
    others = _live_rows_besides(session, store, key)
    table = store.model.__table__  # type: ignore[attr-defined]
    if others < store.max_entries:
        if not store.evicts and others + 1 >= store.max_entries * NEARLY_FULL:
            logger.warning("%s is nearly full: %d of %d entries", table.name, others + 1, store.max_entries)
        return
    if not store.evicts:
        session.rollback()
        raise StoreFullError(f"{table.name} is full ({store.max_entries} entries)")
    pk = table.c[store.primary_key]
    nearest_expiry = select(pk).where(pk != key).order_by(table.c.expires_at).limit(others - store.max_entries + 1)
    evicted = session.execute(
        delete(store.model).where(pk.in_(nearest_expiry)).returning(pk).execution_options(synchronize_session=False)
    ).all()
    logger.warning(
        "%s is full (%d entries): evicted %d row(s) nearest expiry", table.name, store.max_entries, len(evicted)
    )


def _trim_consumed(session: Session, store: Store, key: str) -> None:
    """Forget consumed rows past ``store.max_consumed``, earliest-consumed first, excluding *key*.

    No-op for stores without a consumed pool. Does not commit.
    """
    if store.max_consumed is None:
        return
    table = store.model.__table__  # type: ignore[attr-defined]
    pk = table.c[store.primary_key]
    beyond_pool = (
        select(pk)
        .where(pk != key, table.c.consumed_at.is_not(None))
        .order_by(table.c.consumed_at.desc())
        .offset(store.max_consumed)
    )
    forgotten = session.execute(
        delete(store.model).where(pk.in_(beyond_pool)).returning(pk).execution_options(synchronize_session=False)
    ).all()
    if forgotten:
        logger.warning(
            "%s holds %d consumed rows: forgot %d consumed earliest",
            table.name,
            store.max_consumed,
            len(forgotten),
        )


def _replace_row(session: Session, store: Store, key: str, values: dict[str, Any]) -> None:
    """Delete any existing row under *key* and add the replacement. Does not commit."""
    existing = session.get(store.model, key)
    if existing is not None:
        session.delete(existing)
        session.flush()
    session.add(store.model(**{store.primary_key: key, **values}))


def cleanup_and_store(session: Session, store: Store, key: str, values: dict[str, Any]) -> None:
    """Insert *values* under *key*, replacing any row already there, and commit.

    Runs the purge, cap check, consumed-pool trim, and row write in one transaction. A refusal
    rolls back rather than committing, purge included: the session may be carrying an uncommitted
    consume from :func:`consume_refresh_token` or :func:`consume_auth_code`, and committing it here
    would leave a grant the caller never got to exchange spent — a refresh token's retry reading as
    a replay (#1537), or an authorization code lost instead of retryable within its 60 seconds. For
    ``mcp_refresh_tokens`` a rotation frees the live slot it fills, so only a new family can be
    refused.

    Raises:
        StoreFullError: The store holds ``max_entries`` live rows and does not evict.
    """
    key = _stored_key(store, key)
    _purge_expired(session, store)
    _make_room(session, store, key)
    _trim_consumed(session, store, key)
    _replace_row(session, store, key, values)
    session.commit()


def cleanup_and_get(session: Session, store: Store, key: str) -> dict[str, Any] | None:
    """The live row under *key* as a dict, or ``None``."""
    key = _stored_key(store, key)
    _purge_expired(session, store)
    session.commit()
    record = session.get(store.model, key)
    return None if record is None else record.model_dump()


def _pop_uncommitted(session: Session, store: Store, key: str) -> dict[str, Any] | None:
    key = _stored_key(store, key)
    _purge_expired(session, store)
    table = store.model.__table__  # type: ignore[attr-defined]
    row = (
        session.execute(
            delete(store.model)
            .where(table.c[store.primary_key] == key, table.c["expires_at"] > datetime.now(UTC))
            .returning(*table.c)
        )
        .mappings()
        .one_or_none()
    )
    return None if row is None else dict(row)


def cleanup_and_pop(session: Session, store: Store, key: str) -> dict[str, Any] | None:
    """The live row under *key* as a dict, deleted in the same statement.

    Read and delete are one ``DELETE … RETURNING``, so of any number of concurrent callers exactly
    one gets the row and every other answers ``None``.
    """
    row = _pop_uncommitted(session, store, key)
    session.commit()
    return row


def consume_auth_code(session: Session, code: str) -> dict[str, Any] | None:
    """The live authorization code under *code* as a dict, deleted in the same statement.

    Does not commit: the delete commits together with the new family in :func:`cleanup_and_store`,
    and nothing may commit in between. A concurrent exchange of the same code blocks on this row's
    lock until that commit, then sees the code gone and finds the family live to revoke. A caller
    that refuses the code must commit explicitly so the code stays burned.
    """
    return _pop_uncommitted(session, mcp_auth_codes, code)


def extend_expiry(session: Session, store: Store, key: str, expires_at: datetime) -> None:
    """Move the row under *key* to expire at *expires_at* if that is later than it already does.

    Only ever later: a client the owner authorised twice serves two refresh families with different
    deadlines, and a rotation of the older one must not pull the client back below the newer. A
    missing *key* is a no-op.
    """
    key = _stored_key(store, key)
    table = store.model.__table__  # type: ignore[attr-defined]
    session.execute(
        update(store.model)
        .where(table.c[store.primary_key] == key)
        .values(expires_at=func.greatest(table.c.expires_at, expires_at, type_=DateTime(timezone=True)))
    )
    session.commit()


def consume_refresh_token(session: Session, refresh_token: str) -> dict[str, Any] | None:
    """The live refresh token under *refresh_token* as a dict, marked consumed in the same statement.

    ``None`` when it is gone, expired, or already consumed — a replay, or a concurrent exchange
    that won. The row is kept (within the store's ``max_consumed`` pool), so :func:`cleanup_and_get`
    still finds it with ``consumed_at`` set, but the same statement nulls its ``user_id``: the dict
    returned carries the ``user_id`` the token named, read from the row as it stood before the
    update, and the stored row no longer does.

    Like :func:`consume_auth_code`, this does not commit: the rotation commits together with its
    replacement in :func:`cleanup_and_store`, and nothing may commit in between. A concurrent
    exchange of the same token blocks on this row's lock until that commit, then finds the token
    consumed, and its :func:`revoke_refresh_token_family` sees the replacement too. A commit
    between the two would leave the replacement alive after the revocation.
    """
    refresh_token = _stored_key(mcp_refresh_tokens, refresh_token)
    _purge_expired(session, mcp_refresh_tokens)
    table = McpRefreshTokenRecord.__table__  # type: ignore[attr-defined]
    before = table.alias("before")
    now = datetime.now(UTC)
    row = (
        session.execute(
            update(McpRefreshTokenRecord)
            .where(
                table.c.refresh_token == before.c.refresh_token,
                table.c.refresh_token == refresh_token,
                table.c.consumed_at.is_(None),
                table.c.expires_at > now,
            )
            .values(consumed_at=now, user_id=None)
            .returning(*(column for column in table.c if column.name != "user_id"), before.c.user_id)
        )
        .mappings()
        .one_or_none()
    )
    session.flush()
    return None if row is None else dict(row)


def revoke_refresh_token_family(session: Session, family_id: str) -> int:
    """Delete every refresh token descended from one sign-in, consumed or live; the count deleted.

    Deleting the rows also ends every access token minted under the family, on its next request,
    through :func:`refresh_family_is_live` (#1808), and forgets the family's account once no live
    token names it.

    Repeats the delete until it removes no row: under READ COMMITTED a delete that waited on an
    in-flight rotation's row lock has a snapshot predating the replacement row that rotation
    committed, so a single delete would leave the replacement live.
    """
    table = McpRefreshTokenRecord.__table__  # type: ignore[attr-defined]
    statement = delete(McpRefreshTokenRecord).where(table.c.family_id == family_id).returning(table.c.refresh_token)
    revoked = 0
    while deleted := session.execute(statement).all():
        revoked += len(deleted)
    _forget_orphaned_users(session)
    session.commit()
    return revoked


def refresh_family_is_live(session: Session, family_id: str) -> bool:
    """Whether the family still holds an unexpired refresh token, consumed or live.

    A family revoked by :func:`revoke_refresh_token_family`, or deleted by hand as CLAUDE.md's
    "Revoking a connector" does, answers ``False``, and so does one past its deadline. A read on
    every ``/mcp`` request, so it neither purges nor commits.
    """
    table = McpRefreshTokenRecord.__table__  # type: ignore[attr-defined]
    row = session.execute(
        select(table.c.refresh_token)
        .where(table.c.family_id == family_id, table.c.expires_at > datetime.now(UTC))
        .limit(1)
    ).first()
    return row is not None


#: Serialises the orphan sweep with :func:`remember_user` until the transaction ends. Under READ
#: COMMITTED a sweep blocked on the row a concurrent sign-in just upserted would, once that sign-in
#: commits, still judge the row by its own older snapshot of ``mcp_refresh_tokens`` and delete the
#: account the new token names.
_LOCK_MCP_USERS = text("SELECT pg_advisory_xact_lock(hashtext('reli.mcp_users'))")


def _forget_orphaned_users(session: Session) -> None:
    """Delete every ``mcp_users`` row no live refresh token names. Neither flushes nor commits.

    Never called inside a rotation: between its consume and its replacement no live token names the
    rotating account.
    """
    session.execute(_LOCK_MCP_USERS)
    tokens = McpRefreshTokenRecord.__table__  # type: ignore[attr-defined]
    users = McpUserRecord.__table__  # type: ignore[attr-defined]
    named = select(tokens.c.refresh_token).where(
        tokens.c.user_id == users.c.user_id, tokens.c.expires_at > datetime.now(UTC)
    )
    session.execute(delete(McpUserRecord).where(~named.exists()))


def remember_user(session: Session, subject: str, email: str) -> str:
    """The ``user_id`` of the account *subject*, created if new, its email updated to *email*.

    Does not commit: the row commits with the refresh token that names it, in
    :func:`cleanup_and_store`, so a refused issuance leaves no account behind. Expired refresh
    tokens are purged before the lock is taken: a revocation holding them while it waits for the
    lock would otherwise deadlock with that later purge.
    """
    _purge_expired(session, mcp_refresh_tokens)
    _forget_orphaned_users(session)
    statement = postgresql.insert(McpUserRecord).values(user_id=str(uuid.uuid4()), subject=subject, email=email)
    user_id = session.execute(
        statement.on_conflict_do_update(index_elements=["subject"], set_={"email": statement.excluded.email}).returning(
            statement.table.c.user_id
        )
    ).scalar_one()
    return str(user_id)


def user_identity(session: Session, user_id: str) -> tuple[str, str] | None:
    """The ``(subject, email)`` *user_id* names, or ``None`` when no account has it.

    Runs inside a rotation, between its consume and its replacement, so it neither purges nor
    commits.
    """
    users = McpUserRecord.__table__  # type: ignore[attr-defined]
    row = session.execute(select(users.c.subject, users.c.email).where(users.c.user_id == user_id)).first()
    return None if row is None else (row.subject, row.email)
