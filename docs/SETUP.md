# Reli: Setup & Deployment

## Prerequisites

- **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/)
- **Docker and Docker Compose** — for the local Postgres, the test suite (which starts a throwaway
  Postgres via testcontainers) and production
- **Node 22** — only for frontend development; the Docker image builds the bundle itself

There is no LLM key to provision. The one optional model key is `REQUESTY_API_KEY`, for the
embedding service search by meaning uses (#1948); without it search answers by words alone. Reli has one user and no accounts: the only sign-in is the
Google account in `ALLOWED_EMAILS`, which a claude.ai connector authorises with (see
[Connecting Claude](#connecting-claude)).

## Local development

```bash
git clone https://github.com/alexsiri7/reli.git
cd reli
uv sync --frozen
cp .env.example .env
docker compose --profile localdb up -d postgres
```

`.env.example` already points `DATABASE_URL` at the `localdb` Postgres:

```
DATABASE_URL=postgresql://reli:reli@localhost:5432/reli?sslmode=disable
```

Then run the backend, and the web view if you want it:

```bash
uvicorn backend.main:app --reload --port 8000
npm --prefix frontend install && npm --prefix frontend run dev   # Vite on :5173, proxying /api to :8000
```

Startup runs `alembic upgrade head`; a migration failure fails the boot. `curl localhost:8000/healthz`
answers `{"status":"ok","service":"reli"}`.

`/mcp` and `/api` both answer 401 to every request until the Google sign-in (`SECRET_KEY` and the
settings beside it) is set — `/` itself is the sign-in view and always serves. There is no
dev-mode bypass and no password: reading the graph locally needs a Google client configured, like
the deploy. The session cookie is `Secure` and `__Host-`-prefixed unconditionally, which Chromium
and Firefox accept from `http://localhost` and other browsers may not.

## Connecting Claude

`/mcp` is an MCP streamable-HTTP endpoint. Every request needs an `Authorization: Bearer` of the
JWT its authorization server mints after a Google sign-in, and the connector obtains one itself:
add a claude.ai connector for `https://<your-host>/mcp` with no bearer token. The connector
discovers the authorization server at `/.well-known/oauth-authorization-server`, registers itself,
opens Google sign-in, and the account listed in `ALLOWED_EMAILS` completes it. Needs `SECRET_KEY`,
`ALLOWED_EMAILS`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` and `GOOGLE_AUTH_REDIRECT_URI` set,
and the redirect URI authorised on the OAuth client in the Google Cloud console — the human steps
are in CLAUDE.md, *Google sign-in*.

The tools, prompts and resources it serves are listed in [mcp-design.md](mcp-design.md).

## Calendar and Gmail

Reli has no Calendar or Gmail integration and holds no Google data credential: #1488 deleted the
readers, the transport and the consent script. A session that needs to look at the user's calendar
or mail — to settle a check-in, say — does it through its own connectors, attached alongside Reli's
in the same claude.ai session or scheduled task. `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are
still needed, by the sign-in above and by nothing else.

## Docker production deployment

```bash
docker compose up -d
```

The image builds the frontend bundle in a node stage and serves it from the same container; the
health check is at `http://localhost:8000/healthz`, the MCP endpoint at `/mcp` and the web view at
`/`. Data lives in Postgres, not on the container filesystem.

After merging code changes, rebuild:

```bash
git pull
docker compose build && docker compose up -d
```

**One-time step before the first v4 deploy** against a database that still holds a pre-v4 Alembic
revision. The v4 baseline has no `down_revision`, so Alembic cannot resolve the recorded one:

```bash
psql "$DATABASE_URL" -c 'DROP TABLE IF EXISTS alembic_version'
```

Staging runs on the same host from `docker-compose.staging.yml` (port 8001, its own Postgres):

```bash
docker compose -f docker-compose.staging.yml up -d
```

## Environment variables

These are the fields of `Settings` in `backend/config.py`, and nothing else is read by the app.

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | — | **Required.** Postgres connection string. No default: the boot fails without it rather than serving an empty database. The connection requires TLS (#1695): off a deploy no `sslmode` means `require`; a deploy — `PRODUCTION` or `RAILWAY_ENVIRONMENT_NAME` set — connects with `verify-full` against the bundled Supabase root CA and refuses any other mode (#1816). The `localdb` URL sets `sslmode=disable`, which only a local run accepts. |
| `SECRET_KEY` | empty | HS256 key for the JWTs the authorization server mints for `/mcp` — the only credential `/mcp` accepts — and the web view's `__Host-reli_session` cookie. Human-provisioned; at least 32 random bytes. Empty — or shorter than 32 bytes (#1534) — means no JWT is issued or accepted, so `/mcp` is closed (401 to everything, and a warning at startup), never a boot failure. Use a different key on each environment: a token names the deploy that minted it in `iss` and another deploy refuses it (#1697), but a key two deploys share is still one secret leaked twice. |
| `ALLOWED_EMAILS` | empty | Comma-separated Google account emails allowed to sign in. Empty admits nobody. |
| `ALLOWED_SUBJECTS` | empty | Optional comma-separated Google account `sub` values allowed to sign in. When set, an account must match both `ALLOWED_EMAILS` and `ALLOWED_SUBJECTS`; empty checks `ALLOWED_EMAILS` alone. Case-sensitive, ASCII alphanumeric, at most 255 characters; human-provisioned, and a malformed value fails the boot. See `CLAUDE.md` (*Google sign-in*) for how to read the `sub` and recover. |
| `ALLOWED_REDIRECT_HOSTS` | empty | Optional comma-separated hostnames permitted to register and receive OAuth authorization codes at `/oauth/register` and `/oauth/authorize`. Empty allows any `https` host (and loopback). Exact host match; once set, loopback hosts (`localhost`, `127.0.0.1`) must be listed too if used (e.g. for Claude Code). For a `claude.ai`-only deploy, set `claude.ai,claude.com`. Existing refresh families keep rotating. Human-provisioned; a malformed value fails the boot. |
| `GOOGLE_AUTH_REDIRECT_URI` | empty | `https://<your-host>/api/auth/google/callback`, registered verbatim on the OAuth client. Empty closes the sign-in; there is no localhost guess. |
| `RELI_BASE_URL` | empty | Issuer and base of the OAuth metadata documents. Derived from `GOOGLE_AUTH_REDIRECT_URI` when empty. |
| `GOOGLE_CLIENT_ID` | empty | The Web application OAuth client that identifies Reli to Google for the sign-in, and the only Google credential Reli holds. Empty closes the sign-in; the boot succeeds. |
| `GOOGLE_CLIENT_SECRET` | empty | As above. |
| `PRODUCTION` | empty | Marks a deploy outside Railway, which sets `RAILWAY_ENVIRONMENT_NAME` itself; `docker-compose.yml` sets it to `1`. A deploy hides `/openapi.json` and connects to the database with `sslmode=verify-full` against the bundled Supabase root CA, refusing a `DATABASE_URL` that names any other `sslmode`. |
| `HIDE_API_DOCS` | empty | Hides `/openapi.json`, `/docs` and `/redoc` without marking a deploy, so the TLS check stays off; `docker-compose.staging.yml` sets it, since its `postgres-staging` speaks no TLS (#1720). |
| `LOG_LEVEL` | `INFO` | Level of Reli's own loggers; library loggers never go below `INFO` (#1714). |
| `RATE_LIMIT_REGISTRATION_PER_MINUTE` | `5` | Requests a minute one caller may make to `/oauth/register` before a 429 (#1475). |
| `RATE_LIMIT_AUTH_PER_MINUTE` | `10` | The same for the rest of `/oauth/` and `/api/auth/`. |
| `RATE_LIMIT_API_PER_MINUTE` | `60` | The same for `/api`, `/mcp` and `/.well-known/`; a signed-in caller is counted by account, not address. |
| `TRUSTED_PROXY_CIDRS` | empty | Comma-separated proxy ranges whose `X-Forwarded-For` the rate limiter believes. Empty trusts no header, so every caller without a credential shares the proxy's address. Human-provisioned; a malformed entry fails the boot. |
| `SENTRY_DSN` | empty | Empty disables Sentry. |
| `SENTRY_ENVIRONMENT` | `production` | Environment tag on Sentry events. |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.2` | Sentry tracing sample rate. |

Read by the host or the image, not by the app:

- `PORT` — the Dockerfile's `CMD` and healthcheck, and Railway; default 8000.
- `RELI_IMAGE_TAG` — which `ghcr.io/alexsiri7/reli` tag both compose files run; default `latest`.
- `STAGING_DATABASE_URL`, `STAGING_POSTGRES_PASSWORD` — `docker-compose.staging.yml`, kept distinct
  from production's so staging never points at production data.
- `STAGING_SECRET_KEY`, `STAGING_RELI_BASE_URL`, `STAGING_GOOGLE_AUTH_REDIRECT_URI` —
  `docker-compose.staging.yml`'s `SECRET_KEY`, `RELI_BASE_URL` and `GOOGLE_AUTH_REDIRECT_URI`, kept
  distinct from production's so the two deploys never accept each other's tokens (#1697). Empty
  closes staging's sign-in.
- `CLOUDFLARE_TUNNEL_TOKEN` — the Cloudflare Tunnel on the host, pointed at `http://reli:8000`.
- `RELI_TEST_DATABASE_URL` — `backend/tests/conftest.py`: run the suite against an existing
  database instead of a testcontainers one. A URL naming no `sslmode` requires TLS, so one for a
  server without it, such as the `localdb` Postgres, must end in `?sslmode=disable`.

## Data safety

Postgres holds production data. Every migration from the v4 baseline is additive (`ALTER TABLE`,
`CREATE TABLE IF NOT EXISTS`); destructive DDL needs a data migration plan and the
`# reli:allow-destructive-ddl` opt-in comment in the migration file, which
`backend/alembic/safety.py` checks at startup and `backend/tests/test_ddl_safety.py` covers. Test a
migration against a copy first, never against the live database. Connection strings come from the
environment — never hard-code one. To take a manual export of Reli's data outside MCP, see
[DATA_EXPORT.md](DATA_EXPORT.md).

## CI/CD

`.github/workflows/ci.yml` runs four jobs on every push and pull request, each a stage of
`scripts/gates.sh`:

1. **Lint & Typecheck** — `ruff check`, `ruff format --check`, `mypy`
2. **Test** — pytest with coverage ≥ 70%, against a testcontainers Postgres
3. **Frontend** — `npm run lint`, `typecheck`, `build` and the Playwright screenshot tests, inside
   the pinned Playwright container the snapshots were generated in
4. **Build Docker image** — builds the image without pushing (read-only permissions)

On a push to `main` only, **Publish Docker image** runs after **Build Docker image** to push the
image to GHCR as `:<sha>` and `:latest` and sign the pushed digest with `cosign`.

Two more jobs, **Python dependency audit** and **Frontend dependency audit**, run `pip-audit` and
`npm audit` against the committed lockfiles, on every push and pull request and weekly on `main`. A
failing audit fails the run, so that commit is not deployed.

The frontend job audits twice. `npm audit --omit=dev` covers what ships and fails on any advisory.
`scripts/npm_audit.py` covers the whole tree, devDependencies included, and fails on any advisory
except one named by its GHSA id in that script's `EXCEPTIONS`, with the reason it cannot be fixed
yet and when the entry goes. An entry also fails the job once its advisory is no longer reported or
its package has a non-breaking fix, so it cannot outlive its reason. There is no entry today: the
last one, the picomatch ReDoS GHSA-fc5q-39xc-vjpf (#1880), went when vite 8.3.8 stopped pulling it
in.

A green run on `main` triggers `staging-pipeline.yml`: deploy to Railway staging, wait for
`/healthz`, then deploy the same image to production. The secrets it needs are listed in
[DEPLOYMENT_SECRETS.md](../DEPLOYMENT_SECRETS.md); rolling back is [ROLLBACK.md](ROLLBACK.md).
