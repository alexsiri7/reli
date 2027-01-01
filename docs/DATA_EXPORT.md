# Data Export Runbook

How the owner takes a manual export of Reli's Postgres data outside MCP using `pg_dump`.

Reli has no HTTP or MCP export endpoint, and this is an operator backup/portability procedure —
not a GDPR export feature (#1601; see [vision.md §7](vision.md#7-non-goals) for the household
position).

**Human-only step.** Exporting production data requires the production `DATABASE_URL` and writes
real user data to the operator's machine. An agent cannot run or verify this procedure against
production.

## Keep exports outside the repository

**This repository is public.** Never write an export inside the repository working tree, and never
commit one (see `CLAUDE.md`).

`.gitignore` and `.dockerignore` ignore `*.dump` and `*.sql.gz` as a safety net, but they do not
cover every possible dump filename (such as `.sql` or custom names). Always write exports to a
private directory outside the checkout with owner-only permissions (`umask 077`), and delete old
files when you no longer need them.

## Prerequisites

- `pg_dump` (and `pg_restore` to inspect or restore custom-format archives), at a major version
  matching or newer than the Postgres server.
- `DATABASE_URL` set in the environment — never hard-coded in a file or committed.
- `backend/certs/supabase-root-2021-ca.crt` from this repository (for production TLS verification).

## Exporting production data

Production lives in schema `reli` of a **shared** Supabase project, reached as Postgres role
`reli`. Always pass `--schema=reli` so the dump includes Reli's data only and excludes every
other schema in the shared database.

Production connections require TLS with `verify-full` against the bundled Supabase root CA (#1816;
see [SETUP.md](SETUP.md#environment-variables)). In libpq, query parameters on `DATABASE_URL` take
precedence over `PGSSL*` environment variables, so ensure `DATABASE_URL` does not set a weaker
`sslmode` or override `sslrootcert` (a production `DATABASE_URL` either omits `sslmode` or sets
`sslmode=verify-full`).

Run from the repository root (or replace `backend/certs/supabase-root-2021-ca.crt` with its
absolute path):

```bash
umask 077
mkdir -p "$HOME/reli-exports"
OUT="$HOME/reli-exports/reli-$(date -u +%Y%m%dT%H%M%SZ).dump"

PGSSLMODE=verify-full \
PGSSLROOTCERT=backend/certs/supabase-root-2021-ca.crt \
pg_dump --format=custom --schema=reli --file="$OUT" "$DATABASE_URL"
```

Notes:

- `pg_dump` issues `SET statement_timeout = 0` for its own session, overriding the `reli` role's
  30 s default.
- If `DATABASE_URL` points at a transaction-mode pooler and `pg_dump` fails, use the Supabase
  session-mode pooler or direct connection string for role `reli`, keeping `PGSSLMODE=verify-full`
  and `PGSSLROOTCERT`.

### Graph-only export (excluding OAuth state and search cache)

To export only the graph (`things`, `relationships`, `journal`), its enum types and triggers, and
`alembic_version` — omitting the OAuth tables (account emails, flow state) and the regenerable
search-embedding cache — exclude those tables from the schema dump:

```bash
umask 077
mkdir -p "$HOME/reli-exports"
OUT="$HOME/reli-exports/reli-graph-$(date -u +%Y%m%dT%H%M%SZ).dump"

PGSSLMODE=verify-full \
PGSSLROOTCERT=backend/certs/supabase-root-2021-ca.crt \
pg_dump --format=custom --schema=reli \
  --exclude-table='reli.mcp_*' \
  --exclude-table=reli.web_oauth_sessions \
  --exclude-table=reli.revoked_tokens \
  --exclude-table=reli.search_embeddings \
  --file="$OUT" "$DATABASE_URL"
```

## What the export contains

Treat every export file as sensitive personal data. A full `--schema=reli` dump contains:

- **Graph tables** (`backend/db_models.py`):
  - `things` — every Thing's title, description, notes, tags, URLs, check-in date, priority, and
    active state (including preferences, observations, briefings, habits, heartbeats, and the
    `#User` anchor).
  - `relationships` — all directed edges between Things and their `context`.
  - `journal` — the full append-only mutation history, including `before` and `after` snapshots of
    every edit and deletion.
- **OAuth flow-state and identity tables** (`backend/oauth_state.py`):
  - `mcp_users` and `mcp_auth_codes` — Google account `subject` and `email` for accounts with live
    refresh tokens and for any short-lived authorization codes in flight.
  - `mcp_registered_clients` — OAuth client registrations (client names, redirect URIs; client
    secrets are stored as SHA-256 digests).
  - `mcp_refresh_tokens` and `revoked_tokens` — refresh-token families (stored as SHA-256 digests,
    not redeemable plaintext tokens) and revoked JWT `jti` entries.
  - `mcp_oauth_sessions` and `web_oauth_sessions` — short-lived in-flight sign-in state (including
    PKCE `google_code_verifier` for any sign-in active during the dump).
- **Search cache** (`backend/search.py`):
  - `search_embeddings` — cached embedding vectors and digests derived from Thing text (not graph
    state; rebuilt automatically by search).
- **Migration bookkeeping**:
  - `alembic_version` — current Alembic schema revision.

## Verifying the archive

Inspect the archive's table of contents without printing row data or restoring it:

```bash
pg_restore --list "$OUT"
```

Confirm the archive reads cleanly and lists only objects in schema `reli`. If you ever restore an
export into a local throwaway Postgres instance to inspect it, pass `--no-owner --no-privileges`
to `pg_restore` — never restore over production.

## Local development database

The `localdb` Postgres container (`docker compose --profile localdb up -d postgres`) uses schema
`public` and speaks no TLS (`.env.example` sets `sslmode=disable` in `DATABASE_URL`):

```bash
umask 077
mkdir -p "$HOME/reli-exports"
OUT="$HOME/reli-exports/reli-local-$(date -u +%Y%m%dT%H%M%SZ).dump"

pg_dump --format=custom --schema=public --file="$OUT" "$DATABASE_URL"
```
