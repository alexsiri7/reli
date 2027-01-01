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
commit one (see [`CLAUDE.md`](../CLAUDE.md)).

`.gitignore` and `.dockerignore` ignore `*.dump` and `*.sql.gz` as a safety net, but they do not
cover every possible dump filename (such as `.sql` or custom names). Always write exports to a
private directory outside the checkout with owner-only permissions (`umask 077`), and delete old
files when you no longer need them.

## Prerequisites

- `pg_dump` (and `pg_restore` to verify or restore custom-format archives), at a major version
  matching or newer than the Postgres server.
- `DATABASE_URL` set in the environment — never hard-coded in a file or committed.
- [`backend/certs/supabase-root-2021-ca.crt`](../backend/certs/supabase-root-2021-ca.crt) from this
  repository (owned by [`backend/db_engine.py`](../backend/db_engine.py) for production TLS
  verification).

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

## What the export contains

Treat every export file as sensitive personal data. A `--schema=reli` dump captures the entire
`reli` schema:

- the full graph — Things, relationships, and the append-only journal history
  ([`backend/db_models.py`](../backend/db_models.py));
- the OAuth flow-state and identity tables, including Google account emails and subjects
  ([`backend/oauth_state.py`](../backend/oauth_state.py));
- the search-embedding cache derived from Thing text ([`backend/search.py`](../backend/search.py));
- the Alembic migration revision (`alembic_version`).

## Verifying the archive

Check that the archive is readable end to end and that its table of contents lists only objects in
schema `reli`:

```bash
pg_restore --file=/dev/null "$OUT" && pg_restore --list "$OUT"
```

- `pg_restore --file=/dev/null "$OUT"` reads and decompresses the archive without connecting to a
  database, printing row data, or writing a copy to disk. It exits non-zero on a truncated file
  (which `pg_restore --list` alone does not catch), though a zero exit does not rule out every
  kind of file damage.
- `pg_restore --list "$OUT"` prints the archive's table of contents (object metadata only, no row
  data) so you can confirm every entry belongs to schema `reli`.

If you ever restore an export into a local throwaway Postgres instance to inspect it, pass
`--no-owner --no-privileges` to `pg_restore` — never restore over production.
