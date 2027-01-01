# Reli: System Architecture

What the shipped v4 system is, derived from the code. The *why* is in [vision.md](vision.md); this
document does not restate it.

## 1. Overview

Reli is a deterministic data service: storage, indexed queries and an append-only journal, with no
model inside it but the embedding call search by meaning makes (§4). Every judgement happens in
Claude, reached over MCP. One FastAPI container serves
three surfaces (`backend/main.py`):

```
Claude session (claude.ai, interactive or scheduled)
        │  MCP over streamable HTTP, Authorization: Bearer <OAuth JWT>
        ▼
   /mcp ──────────────┐
                      │        ┌──────────────┐
Browser               │        │              │──── Postgres (things, relationships, journal)
        │  __Host-reli_session cookie or Basic│
        ▼             ├───────▶│   FastAPI    │
   /  and  /api ──────┘        │   (reli)     │
                               │              │
Deploy pipeline ──▶ /healthz ─▶│              │
   (unauthenticated)           └──────────────┘
```

`/mcp` is the only path that writes. `/` and `/api` read, with one exception (§8). `/healthz`
answers `{"status": "ok", "service": "reli"}` to anyone.

## 2. Data model

Three tables, defined in `backend/db_models.py` and created by the single migration
`backend/alembic/versions/v4_baseline_things_relationships_journal.py`.

**`things`** — the universal unit. `id` (UUID), `title`, `description`, `notes` (JSONB, slug →
markdown), `tags` (JSONB list), `urls` (JSONB, name → URL), `checkin_date`, `priority` (float,
higher sorts first), `active`, `created_at`, `updated_at`. There is no type column and no
`parent_id`: what a Thing *is* lives in its tags and its edges.

**`relationships`** — a directed edge: `source_thing_id`, `target_thing_id`, `relationship_type`,
`context`, `created_at`. The type is one of the five `RelationshipType` values, enforced by a
`CHECK` constraint, and each type declares its own reading of source and target:

| Type | Direction |
|---|---|
| `ChildOf` | source is the **parent**, target the child — hierarchy is this edge and nothing else |
| `Blocks` | source is the **blocked** Thing, target is what blocks it |
| `EvidenceFor` | source is the evidence, target is what it supports |
| `RelatedTo` | unpinned, except that `user_model` reads anchor → preference (§5) |
| `References` | unpinned; no query depends on it |

**`journal`** — one row per mutation of the other two tables: `occurred_at`, `actor`, `operation`,
`entity_type`, `entity_id`, `before`, `after`. `actor` is `user`, `claude_interactive` or
`claude_scheduled` (`Actor`); `operation` is `create`, `update`, `delete`, `relate` or `unrelate`
(`Operation`). The `journal_no_mutate` and `journal_no_truncate` triggers in the migration reject
`UPDATE`, `DELETE` and `TRUNCATE`, which is why `lifespan` in `backend/main.py` runs
`alembic upgrade head` at startup with no `create_all` fallback — a schema built from ORM metadata
would be a silently mutable journal.
Nothing redacts or erases a journal row either: erasure means deleting the deployment
([vision.md §7](vision.md#7-non-goals)).

Indexes: btree on `things.title`, `checkin_date`, `active` and `updated_at`; GIN on `things.tags`;
btree on both relationship endpoints and the type; btree on `journal.occurred_at` and `entity_id`.

## 3. Write path

`backend/service.py` is the only module that constructs or mutates a `ThingRecord` or
`RelationshipRecord`; `backend/tests/test_architecture.py` fails the build if anything else does.
Every public function writes its row and its journal entry in one transaction:

- `create_thing`, `update_thing` — one `create` / `update` entry with before and after snapshots.
- `delete_thing` — the foreign keys are `ON DELETE RESTRICT`, so each edge is unrelated first: a
  Thing with N edges produces N `unrelate` entries and then the `delete`. Not exposed over MCP.
- `relate`, `unrelate` — journalled against the relationship, not the Things it joins.
- `get_or_create_user_anchor`, `record_preference`, `add_preference_evidence`,
  `reject_preference` — the user model (§5), built from the same primitives.

## 4. Queries

`backend/queries.py` answers questions with an index, never a search and never a model:

- `due_for_checkin` — active Things whose `checkin_date` has arrived, most important first, less
  Reli's own records (the `INTERNAL_TAGS` in `backend/db_models.py`, #1516).
- `stale` — active Things untouched since a given moment, longest untouched first, less ideas
  (`#Idea`), which are kept rather than followed up (#1946).
- `blocked` — Things whose `Blocks` target is still active.
- `needs_input` — active Things tagged `#NeedsInput`, most important first, capped with a total so
  a decision cannot silently fall off the list.
- `related` — the neighbourhood of a Thing within N hops, following edges in both directions.
- `children` — the targets of a Thing's `ChildOf` edges.
- `tree_level` — one level of the `ChildOf` tree with a live child count per row, for the web view.
- `relationships_for`, `things_by_id` — the edges on a Thing and a batch of Things by id.
- `find_things` — Things matching every filter given: tags, active, check-in window, priority
  range. A filter, not a search; text goes to search by meaning, below.
- `search_scope` — the Things a search by meaning covers: active by default, the same tag filter,
  and without one, less Reli's own records.
- `history` — the newest N journal entries for one entity, with the total so a capped answer cannot
  pass for a whole one.
- `user_model`, `evidence_for` — the preferences and the evidence behind each (§5).

Search by meaning (#1948) is the one search, in `backend/search.py`. It scores each Thing in
`search_scope` by the cosine of its embedding and the query's, and by the share of the query's
english lexemes (Postgres full-text) its title, description and notes hold. A Thing is embedded by
the first search that covers it and again only when that text changes; the vectors are kept in
`search_embeddings`, search bookkeeping that is not graph state and is not journalled. Saving never
reaches the embedding service. `backend/embeddings.py` is the only module that reaches a model —
`text-embedding-3-small` through Requesty, vectors only — and when it is unavailable, or
`REQUESTY_API_KEY` is unset, the search answers by words and says so with `by_meaning` false. A
text the service refuses is set aside in process memory until it changes or the process restarts;
its Thing is matched by words and counted in `words_only`, while the rest keep their meaning.

## 5. The user model

A single Thing tagged `#User` at the fixed id `USER_ANCHOR_ID` anchors every preference. A
preference is its own Thing tagged `#Preference`, carrying `notes["scope"]`, reached by a
`RelatedTo` edge running anchor → preference. Its evidence is the set of `EvidenceFor` edges
pointing at it from other Things; strength is the count of those edges, and there is no confidence
value anywhere. `uq_relationships_evidence_for`, a partial unique index on `relationships`, keeps
that count honest: one `EvidenceFor` edge per (evidence, preference), enforced by Postgres rather
than by a check before the insert, with the other four types unconstrained (#1536). Because an
edge can only point at a Thing, a journal entry becomes evidence once a
Thing tagged `#Observation` carrying `notes["journal_entry_id"]` stands for it. Rejecting a
preference adds the `#Rejected` tag and journals it; the preference stays readable and is not
re-derived. `queries.user_model` drops any preference with no evidence or a blank scope, so an
evidence-less preference cannot pass for a recorded one.

The tags and the anchor id are constants in `backend/db_models.py`, read by both the write path
and the read path so the two cannot drift. Rationale: [vision.md §5](vision.md#5-the-user-model).

## 6. MCP surface

`backend/mcp_server.py` is the only way into the graph: twenty-two tools, four prompts and two
resources, each a thin wrapper over `service`, `queries` or `prompts`. Every writing tool
takes a required `actor` (`claude_interactive` or `claude_scheduled`); there is no hard delete;
the endpoint sits behind a JWT from the OAuth 2.1 authorization server in
`backend/mcp_oauth.py`. The catalogue is in [mcp-design.md](mcp-design.md).

## 7. No third-party data integration

Reli reaches Google to sign a user in and for nothing else. `backend/google_login.py` is the only
module that reads the Google credential (`GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`) and the only
one that reaches Google at all; nothing it handles is persisted anywhere. The one other outside
service Reli calls is the embedding service search by meaning uses (§4), which receives the text of
the Things a search covers and returns vectors; it reads no outside data.

#1488 deleted the Calendar and Gmail readers that used to live here. A session connected to `/mcp`
already carries its own connectors, so a check-in is settled by that session looking at the user's
own calendar and mail and writing what it concluded into the graph — Reli holds no parallel
integration and no data-access credential.

## 8. The web view

`frontend/` is a Vite + React + TypeScript bundle with three views in `frontend/src/views/` —
`Tree`, `ThingDetail` and `UserModel` — consuming the `/api` routes in `backend/api.py`
([API.md](API.md)). It reads; the single write is `POST /api/preferences/{id}/reject`, attributed
to `Actor.USER` because the user performed it, which is the only place that actor is used. The
bundle is built in the Dockerfile's `frontend-build` stage and served by `api.mount_frontend`,
which `backend/main.py` calls **last** because its fallback answers every unmatched path. Without a
`frontend/dist` the API still serves and the view is simply absent.

## 9. Access control

- `/mcp` — `_BearerTokenMiddleware` in `backend/mcp_server.py` requires an `Authorization: Bearer`
  of an `aud="mcp"` JWT that the OAuth 2.1 authorization server in `backend/mcp_oauth.py` minted
  after a Google sign-in (`SECRET_KEY`, `ALLOWED_EMAILS`, and optionally `ALLOWED_SUBJECTS` to pin
  each account's Google `sub`). When `ALLOWED_REDIRECT_HOSTS` is set,
  `/oauth/register` and `/oauth/authorize` accept only redirect URIs whose delivered host is listed
  (empty leaves registration open to any `https` host). Its discovery, registration and token
  endpoints (`/.well-known/*`, `/oauth/*`) and Google's callback (`/api/auth/google/callback`) are
  public by design: a client reaches them before it holds any credential.
- The OAuth flow-state stores in `backend/oauth_state.py` are bounded, and the cap's behaviour
  follows from who can write to the store: the three a caller without a credential can fill
  (`mcp_registered_clients`, `mcp_oauth_sessions`, `web_oauth_sessions`) evict the row nearest
  expiry to make room, the three only a signed-in account can write to (`mcp_auth_codes`,
  `mcp_refresh_tokens`, `revoked_tokens`) refuse with a 503, though `mcp_refresh_tokens` counts
  only live tokens against its cap: consumed ones are forgotten from a pool of their own,
  earliest-consumed first, so they never block issuance (#1804). `mcp_users`, the account a live
  refresh token names by `user_id` (#1825), is not a capped store: only an allowlisted account gets
  a row, and the next sign-in or revocation forgets an account no live refresh token names. A
  registration lives an hour until the owner signs in through it, then until thirty days after that
  sign-in. Above them, `backend/rate_limit.py`
  limits each caller per tier; [CLAUDE.md](../CLAUDE.md) (*Rate limiting*) describes the tiers and keys.
- `/api` — `_WebViewAuthMiddleware` in `backend/api.py` requires the `__Host-reli_session` cookie:
  an `aud="web"` JWT the Google sign-in in `backend/web_sign_in.py` sets after the allowlist check
  (validated by `backend/auth.py`), and
  the only credential, since #1471 retired the HTTP Basic password that used to sit beside it. One path
  is public: `/api/auth/` — the sign-in, its callback, `me` and `logout` — because it is how a
  browser gets a session. #1484 removed the unauthenticated `GET /api/heartbeats` that used to stand
  beside it, and the GitHub Actions watchdog it was there for.
- `/` — the bundle is public: it is the sign-in view, and static code from a public repository.
- `/healthz` — exempt from both.

An empty secret — or a `SECRET_KEY` shorter than 32 bytes (#1534) — never opens its surface: `/mcp`
without `SECRET_KEY`, and `/api` without the Google sign-in, answer 401 to every request and log a
warning at startup, while `/healthz` stays green so a missing secret cannot roll a deploy back.
There is no dev-mode bypass. The MCP app's DNS-rebinding protection is off because the service is
reached through a Cloudflare tunnel; that is safe only because `/mcp` admits nothing but a bearer,
which a rebound page cannot know, and never a cookie the browser would attach for it (#1823); the
two decisions are coupled.

## 10. Scheduled Claude

Nothing runs on a schedule inside Reli. The resolution pass, the learning pass and the morning
conversation are Claude scheduled tasks on the same MCP connection as an interactive session,
distinguished only by the `claude_scheduled` actor in the journal. Their prompts are the three
files under [`prompts/scheduled/`](../prompts/scheduled/README.md) (#1413), which each task fetches
through `get_scheduled_instructions` rather than carrying a copy (#1506). Each task keeps one
`#ScheduledTask` Thing whose `checkin_date` it pushes to tomorrow at the end of every run, so a
missed run is a due Thing the passes see through `find_things` on that tag; the resolution pass
hands the morning conversation a `#Briefing` Thing; the learning pass reads the journal through
`journal_since`, filtered to the actors a person was present for. Nothing outside a session
watches the passes: #1484 removed the GitHub Actions watchdog, because a public-repo runner may
not read the graph. Design:
[vision.md §4.3](vision.md#43-scheduled-claude--the-proactive-half).

## 11. Infrastructure

| Piece | Where | What |
|---|---|---|
| Image | `Dockerfile` | `node:22-slim` stage builds `frontend/dist`; `python:3.12-slim` stage runs `uv sync --frozen --no-dev`, drops to the non-root `reli` user, serves with uvicorn on `$PORT` (default 8000); healthcheck polls `/healthz` |
| Production compose | `docker-compose.yml` | service `reli` on `127.0.0.1:8000`; a `localdb` profile adds a `postgres:16-alpine` for development, never started in production |
| Staging compose | `docker-compose.staging.yml` | `reli-staging` on port 8001 with its own Postgres, configured by `STAGING_DATABASE_URL`, `STAGING_POSTGRES_PASSWORD`, and its own `STAGING_SECRET_KEY`, `STAGING_RELI_BASE_URL` and `STAGING_GOOGLE_AUTH_REDIRECT_URI` |
| CI | `.github/workflows/ci.yml` | Lint & Typecheck, Test, Frontend (inside the pinned Playwright container), Build Docker image (builds without pushing), Publish Docker image (on a push to `main` only: pushes to GHCR and signs the digest with `cosign`), and the Python and frontend dependency audits, which also run weekly |
| Deploy | `.github/workflows/staging-pipeline.yml` | on a green `main` CI run: Railway staging → health wait → Railway production |
| Public access | Cloudflare Tunnel | host infrastructure, pointed at `http://reli:8000`; not read by the app |
| Errors | `backend/sentry.py` | optional; an empty `SENTRY_DSN` disables it |

Runbooks: [ROLLBACK.md](ROLLBACK.md), [DATA_EXPORT.md](DATA_EXPORT.md),
[RAILWAY_TOKEN_ROTATION_742.md](RAILWAY_TOKEN_ROTATION_742.md),
[DEPLOYMENT_SECRETS.md](../DEPLOYMENT_SECRETS.md).
