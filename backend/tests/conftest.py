"""Shared pytest fixtures for backend tests.

The schema is Postgres-specific — JSONB, a GIN index, native enums and a PL/pgSQL trigger — so the
tests run against a real Postgres brought up by testcontainers, migrated with ``alembic upgrade
head`` rather than ``SQLModel.metadata.create_all``. That is what makes the migration itself, and
not just the ORM models, the thing under test.

Set ``RELI_TEST_DATABASE_URL`` to run against an existing database instead of starting a container.
"""

import math
import os
import re
import zlib
from collections.abc import Generator, Iterator, Sequence
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text
from sqlmodel import Session

# The Calendar and Gmail tools #1488 deleted. Hard-coded because there is nothing left to derive
# them from: the guard that no prompt and no MCP surface names one has to outlive them (#1487).
# One definition, so the absence-guard suites cannot check different sets.
RETIRED_GOOGLE_TOOL_NAMES = ("find_events", "find_correspondence", "check_occurred")

# Keep test failures out of the production Sentry project.
os.environ.setdefault("SENTRY_DSN", "")


@pytest.fixture(autouse=True)
def _rate_limits_out_of_the_way(monkeypatch):
    """Every test shares one ``client`` keyed by one address, and the suite alone outruns the default
    limits; ``test_rate_limit.py`` sets its own."""
    from backend import rate_limit
    from backend.config import settings

    rate_limit._BUCKETS.clear()
    for name in ("RATE_LIMIT_REGISTRATION_PER_MINUTE", "RATE_LIMIT_AUTH_PER_MINUTE", "RATE_LIMIT_API_PER_MINUTE"):
        monkeypatch.setattr(settings, name, 10_000)


def is_blocking_another(session, locktype=None) -> bool:
    """Whether another connection is waiting on a lock this session's transaction holds."""
    return session.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted"
            " AND (CAST(:locktype AS text) IS NULL OR locktype = :locktype)"
            " AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        ),
        {"locktype": locktype},
    ).scalar_one()


class FakeEmbedder:
    """Stands in for ``backend.embeddings.embed`` in every test, so no test reaches the network.

    A word votes for a bucket of a small vector, through a hand-written table of synonyms first, so
    "creatures that learn" and "characters that adapt" land near each other as they would for a
    real model. ``calls`` records each batch sent; ``available = False`` is the service being down.
    """

    CONCEPTS = {
        **dict.fromkeys(("pet", "creature", "creatures", "character", "characters"), "creature"),
        **dict.fromkeys(("learn", "learns", "adapt", "adapts"), "adapt"),
        **dict.fromkeys(("game", "player", "play"), "play"),
    }
    DIMENSIONS = 64

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.available = True

    def __call__(self, texts: Sequence[str]) -> list[list[float]]:
        from backend.embeddings import EmbeddingUnavailable

        if not self.available:
            raise EmbeddingUnavailable("the fake is down")
        self.calls.append(list(texts))
        return [self._vector(t) for t in texts]

    def _vector(self, text: str) -> list[float]:
        vector = [0.0] * self.DIMENSIONS
        for word in re.findall(r"\w+", text.casefold()):
            vector[zlib.crc32(self.CONCEPTS.get(word, word).encode()) % self.DIMENSIONS] += 1
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        return [x / norm for x in vector]


@pytest.fixture(autouse=True)
def fake_embedder(monkeypatch) -> FakeEmbedder:
    from backend import embeddings, search

    fake = FakeEmbedder()
    monkeypatch.setattr(embeddings, "embed", fake)
    monkeypatch.setattr(search, "_refused", set())
    return fake


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """A Postgres to test against: the one named in the environment, or a throwaway container."""
    configured = os.environ.get("RELI_TEST_DATABASE_URL")
    if configured:
        yield configured
        return

    from testcontainers.community.postgres import PostgresContainer

    # The container speaks no TLS, and a URL without an sslmode is made to require it (#1695).
    with PostgresContainer("postgres:16-alpine", driver="psycopg2") as container:
        yield container.get_connection_url() + "?sslmode=disable"


@pytest.fixture(scope="session")
def migrated_db(postgres_url: str) -> Iterator[str]:
    """Point the app at the test database and bring it to head."""
    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    from backend import config as config_module
    from backend import db_engine

    # Mutate the settings singleton rather than rebinding it: backend.db_engine and
    # backend/alembic/env.py hold a reference to this object, taken at import time.
    os.environ["DATABASE_URL"] = postgres_url
    config_module.settings.DATABASE_URL = postgres_url
    db_engine.reset_engine()

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    alembic_command.upgrade(AlembicConfig(os.path.join(repo_root, "alembic.ini")), "head")

    yield postgres_url

    db_engine.reset_engine()


@pytest.fixture()
def fresh_database(postgres_url: str) -> Iterator[str]:
    """An empty database on the test server, with the app's settings pointed at it for the test.

    ``migrated_db`` starts from nothing and reaches head in one go, on an empty graph. A test of
    what a migration does to a database that is already at some revision, or already holds rows,
    needs one it can walk through revision by revision; this hands that out and restores the
    settings singleton afterwards.
    """
    from backend import config as config_module
    from backend import db_engine

    name = "reli_fresh"
    server = create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        conn.execute(text(f"CREATE DATABASE {name}"))

    url = make_url(postgres_url).set(database=name).render_as_string(hide_password=False)
    previous_env = os.environ.get("DATABASE_URL")
    previous_setting = config_module.settings.DATABASE_URL
    os.environ["DATABASE_URL"] = url
    config_module.settings.DATABASE_URL = url
    db_engine.reset_engine()

    yield url

    config_module.settings.DATABASE_URL = previous_setting
    if previous_env is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = previous_env
    db_engine.reset_engine()
    with server.connect() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
    server.dispose()


@pytest.fixture()
def session(migrated_db: str) -> Generator[Session, None, None]:
    """A session against the migrated database, left empty of Things for the next test.

    Teardown deletes Things and relationships without journalling, which no application code path
    may do — it is fixture teardown, which is why ``test_architecture.py`` excludes this directory.
    The ``journal`` rows stay: the append-only trigger refuses to delete them, and every journal
    assertion is written as a delta so accumulated entries are harmless.
    """
    from backend.db_engine import get_engine

    with Session(get_engine()) as db_session:
        yield db_session

    with Session(get_engine()) as cleanup:
        cleanup.execute(text("DELETE FROM relationships"))
        cleanup.execute(text("DELETE FROM things"))
        # The OAuth stores purge only expired rows, and mcp_registered_clients caps at 100 live
        # ones: left in place, the store would start evicting earlier tests' registrations mid-suite.
        for table in (
            "mcp_refresh_tokens",
            "mcp_users",
            "mcp_auth_codes",
            "mcp_oauth_sessions",
            "mcp_registered_clients",
            "web_oauth_sessions",
            "revoked_tokens",
        ):
            cleanup.execute(text(f"DELETE FROM {table}"))
        cleanup.commit()


@pytest.fixture(scope="session")
def client(migrated_db: str) -> Iterator[TestClient]:
    """The app with its real lifespan, entered once for the whole session.

    Session scope is not negotiable: the lifespan starts the MCP session manager, which the SDK
    allows to run only once per ``MCPServer`` instance, and ``backend.main`` builds exactly one at
    import. A second ``TestClient(app)`` raises in lifespan and takes every later test with it.
    """
    from backend.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def tools(session, monkeypatch):
    """Bind every MCP tool to the fixture session for the duration of one test.

    ``@reli_mcp.tool()`` returns the function unchanged, so the tools are called directly; with
    ``_session`` bound here, a tool's write and the assertion about it share one transaction.
    """
    from backend import mcp_server

    @contextmanager
    def _fixture_session():
        yield session

    monkeypatch.setattr(mcp_server, "_session", _fixture_session)
    return session
