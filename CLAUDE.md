# Reli — Agent Instructions

## Polecat Scope Discipline

**Fix only what your assigned bead describes.**

If you discover a bug, improvement, or issue outside your bead's scope:
1. Send a mail to mayor: `gt mail send mayor/ --subject "Found: <brief title>" --body "<details>"`
2. Continue your original task — do NOT fix the out-of-scope issue

**Why:** Out-of-scope changes break unrelated tests, cause MR rejections, and waste cycles.

## Architectural rules

Non-negotiables from `docs/vision.md`. They hold even when a bead description or an existing code path suggests otherwise.

- No LLM call originates inside the Reli service. If a task seems to need one, that is a design error — send mail to mayor rather than adding an LLM dependency. The one exception is the embedding call search by meaning makes (#1948): `backend/embeddings.py` sends the title, description and notes of the Things a search covers, and the query, to `text-embedding-3-small` through Requesty and gets vectors back. No text generation, no ranking by a chat model, no other model call.
- `parent_id` does not exist. Hierarchy is a `ChildOf` relationship.
- Every mutation writes a journal entry. A code path that changes a Thing without journalling is a bug.
- No derived state without evidence links. No confidence floats.
- The frontend never writes, with one exception: rejecting a preference.
- Reli's operating behaviour lives in `backend/prompts.py` and is served to sessions by the
  `get_initial_instructions` tool (#1466), because claude.ai applies an MCP prompt only when the
  user picks one. A Claude Project, system prompt or scheduled-task prompt calls the tool rather
  than restating the rules in its own words — a restatement is a copy that drifts with nothing to
  catch it. The scheduled prompts under `prompts/scheduled/` carry the default voice and the
  conventions pasted verbatim, which is not a restatement:
  `backend/tests/test_scheduled_prompts.py` fails when they diverge.
- The same rule reaches the scheduled tasks through `get_scheduled_instructions` (#1506): a
  claude.ai scheduled task holds one line asking Reli for its pass, and the tool serves the file
  under `prompts/scheduled/` as the repository holds it. A pasted copy of a pass is a fork that
  drifts with nothing to catch it, so no task carries one and no second copy of a pass's text may
  exist anywhere. The three one-liners are in
  [`prompts/scheduled/README.md`](prompts/scheduled/README.md).
- **Reli holds no third-party data integration.** If a pass needs outside data, the session
  running it brings its own connector. #1488 deleted the Calendar and Gmail readers, the credential
  reader and the consent script: a check-in is settled by the claude.ai session looking through the
  connectors attached to it and writing what it concluded into the graph. Reli reaches Google to
  sign a user in and for nothing else. Re-adding a data integration inside the service is a design
  error — send mail to mayor. The embedding service is the one outside service Reli calls with
  graph text, for search only (#1948); it reads no outside data.
- **This repository is public.** No real user data is ever committed to it. This covers, and is not limited to: graph exports or database dumps; statistics derived from real data, including tag frequencies and counts; recorded Gmail or Calendar fixtures; briefing Things; preference Things and their evidence; and logs containing Thing titles or notes. Test fixtures are synthetic and written by hand. If a task appears to require real data in the repository, that is a design error — send mail to mayor rather than committing it.
- **Nothing in GitHub Actions reads the graph.** No workflow, job or automation in this
  repository may read an `/api` route or anything else that answers with Things. `/healthz` and
  the Railway and GitHub APIs carry no graph content and stay. GitHub issues are never an
  alerting channel for anything touching user data — alerting for a private system goes to ntfy
  or to the user's own chat. Whether the scheduled passes ran is noticed in-session, by the
  heartbeat Thing falling due, not by an external job (#1484).
  `backend/tests/test_gates.py` scans the workflows and fails on an `/api` read.

The merged code now follows these rules: #1408 deleted the LLM pipeline, replaced the schema and made hierarchy a `ChildOf` relationship. The five relationship-type literals are defined once, in `RelationshipType` in `backend/db_models.py` — use them, do not invent a sixth without an issue that asks for it.

The user model (#1410) follows from the same rules. Preferences are Things tagged `#Preference`,
anchored to the single `#User` Thing at `USER_ANCHOR_ID` by a `RelatedTo` edge running anchor →
preference. Evidence is an `EvidenceFor` edge from a Thing, so a journal entry becomes evidence only
once a Thing tagged `#Observation` carrying `notes["journal_entry_id"]` stands for it — a
relationship cannot point at anything but a Thing. Strength is the count of those edges — a partial
unique index (#1536) keeps a pair from carrying two — and there is no confidence anywhere and none
may be added. `McpActor` was deliberately **not** widened with
`Actor.USER`: `reject_preference` over MCP records the Claude session that relayed the rejection.

## Deployment

Production runs only on Railway: once CI passes on `main`, `.github/workflows/staging-pipeline.yml`
deploys the image to staging and then to production. The Docker Compose "rig" at
`/home/asiri/gt/reli/mayor/rig` no longer exists, so nothing is rebuilt by hand after a merge.

`DATABASE_URL` must be set in the environment — there is no default, and the service refuses to
start without it rather than silently using an empty database. The connection requires TLS
(#1695): `tls_connect_args` in `backend/db_engine.py`, used by the app's engine and the migrations',
gives a local run's URL with no `sslmode` `require`, and on a deploy connects with `verify-full`
against the Supabase root CA bundled at `backend/certs/supabase-root-2021-ca.crt` and refuses any
other mode the URL names (#1816) — a deploy is `settings.production`, which Railway sets and
`docker-compose.yml` sets with `PRODUCTION=1`. A certificate that does not verify fails the boot
with an error naming that file. The `localdb` URL in `.env.example` says `sslmode=disable`, which
only a local run accepts.

The production database is schema `reli` of a shared Supabase project, reached through the Postgres
role `reli`. Its pooler ignores connect-time options, so the 30 s `STATEMENT_TIMEOUT` in
`backend/db_engine.py` is enforced there as the role's default
(`ALTER ROLE reli SET statement_timeout = '30s'`). That default reaches every connection, the
migrations' included, which is why `backend/alembic/env.py` sets `statement_timeout = 0` inside
the migration transaction (#1572). New tables in `reli` do not get row-level security enabled
automatically — that project has no `ensure_rls` event trigger — and this is not an exposure,
because `anon` and `authenticated` have no access to the schema.

The only credential `/mcp` accepts is a JWT the OAuth 2.1 authorization server at `/oauth/*` mints
after a Google sign-in (see *Google sign-in* below), which is how a claude.ai connector authorises
without holding a shared secret; the static `MCP_API_TOKEN` it used to accept beside the JWT was
retired in #1461 and a value left in a deploy's environment is ignored. `SECRET_KEY` is
human-provisioned: agents cannot mint it. An empty value is not a dev-mode bypass — `/mcp` answers
401 to every request and logs a warning at startup, while `/healthz` stays green so a missing
secret cannot roll a deploy back. `/mcp` is open to every account in `ALLOWED_EMAILS`.

`REQUESTY_API_KEY`, the key for the embedding service `search_things` uses (#1948), is
human-provisioned in the same way: it is kept in Doppler and set on each Railway deploy, and agents
cannot mint it or verify that it is set. Empty is safe — the boot succeeds and `search_things`
answers by words alone with `by_meaning` false. The key is never logged.

The container runs `alembic upgrade head` on startup. A migration failure now fails the boot: there
is no `create_all` fallback, because a schema built from ORM metadata would omit the journal's
append-only trigger.

**One-time step before the first v4 deploy.** The v4 baseline has no `down_revision`, so Alembic
cannot resolve a pre-v4 revision recorded in the database:

```bash
psql "$DATABASE_URL" -c 'DROP TABLE IF EXISTS alembic_version'
```

The `/api` routes serve the user's whole graph and admit a request one way: the
`__Host-reli_session` cookie the Google sign-in below sets. There is no HTTP Basic password — #1471 retired
`WEB_UI_PASSWORD` on the owner's decision that the web view is OAuth-only, and no password will be
provisioned, so nothing may reintroduce one. The bundle at `/` is public — it is the sign-in view,
and static code from a public repository — so opening `/` presents Google sign-in rather than a
browser password prompt, and a 401 from `/api` carries no `WWW-Authenticate` challenge for the same
reason. Without the sign-in configured, `/api` answers 401 to every request and logs a warning at
startup, while `/healthz` stays green so a missing secret cannot roll a deploy back. `/mcp` is
exempt from this check; its own bearer check still decides.

`/api/auth/` is the only exemption: it is how a browser gets a session, so it must answer before
there is one. Every other `/api` path is behind the cookie, and #1484 removed the one unauthenticated
route there used to be beside it. Adding another needs an issue that asks for it.

The frontend is built inside the image: the Dockerfile's `frontend-build` stage runs `npm ci` and
`npm run build`, and the python stage copies `frontend/dist` in. Building the image therefore
rebuilds the web view too — there is nothing to build separately. The backend serves the bundle only
when `frontend/dist` is present, so a local `uvicorn` run without one still serves `/api`; use
`npm --prefix frontend run dev` for the view in development.

## Google credentials

A Google credential lives in exactly two environment variables and nowhere else:
`GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`, the Web application OAuth client that identifies
Reli to Google during the sign-in below. Nothing is derived from them that outlives a request:
`backend/google_login.py` reads them, exchanges a sign-in code and returns the identity, and
persists nothing — not to disk, not to Postgres, not to the journal. Nothing under `backend/`
writes a credential anywhere, and `test_the_google_modules_never_persist_a_credential` fails the
build if that module gains a file write or a database import. That is the answer to #938: a token
file cannot be left behind by code that never writes one.

The scopes are `openid email`, listed in `AUTH_SCOPES` in `backend/google_login.py`.
Widening them is a visible edit to that tuple and needs an issue that asks for it.

There is no `GOOGLE_REFRESH_TOKEN` and no consent step: #1488 deleted the `gmail.readonly` /
`calendar.readonly` grant along with the readers it fed, so the only redirect URI the Web client
needs is each deploy's `GOOGLE_AUTH_REDIRECT_URI` — for the self-hosted staging compose, its own
`STAGING_GOOGLE_AUTH_REDIRECT_URI` (#1813). Leaving both variables unset is safe — the boot succeeds and
`/healthz` stays green; only the sign-in is closed, and it says what to set.

## Google sign-in

The OAuth 2.1 authorization server in `backend/mcp_oauth.py` (#1450, requirement 019) lets a
claude.ai connector authorise against `/mcp` by signing in to Google rather than carrying a shared
secret: the connector discovers `/.well-known/oauth-authorization-server`, registers
itself at `/oauth/register`, is sent through Google by `/oauth/authorize`, lands on
`/api/auth/google/callback` (`backend/web_sign_in.py`), and exchanges the code at `/oauth/token` for an
`aud="mcp"` JWT that `/mcp` accepts. Identity is the Google account: the graph has no users table,
the allowlisted email lives in the token, and of the seven tables in `backend/oauth_state.py` —
five `mcp_*`, `web_oauth_sessions` and `revoked_tokens` — six hold only flow state and `mcp_users`
holds the `subject` and `email` of each account a live refresh token names (#1825) — none of it is
a Thing, so none of it journals.

The web view (#1449) signs in through the same Google client and the same callback. The sign-in
view calls `GET /api/auth/google` for the Google URL (a 501 names each missing setting, shown in
place) and the `__Host-reli_web_flow` cookie naming its state, Google lands on
`/api/auth/google/callback` — a 400 in any browser without that cookie, so a callback link built
from someone else's state cannot sign this one in as them (#1810) — and the callback sets `__Host-reli_session` —
an `httponly`, `samesite=lax` cookie holding an `aud="web"` JWT good for seven days, always
`Secure` and named with the `__Host-` prefix so the browser refuses it otherwise — and redirects to
`/`. A base URL mis-set to http therefore fails as a sign-in that does not stick, and as a warning
at startup, never as a cookie sent in the clear (#1533). An account outside `ALLOWED_EMAILS` is sent to
`/?error=invite_only`, which the view turns into a sentence; a Google refusal at the exchange is a
502 whose detail names the human step, as for MCP. `GET /api/auth/me` is the view's "am I signed
in" probe and `POST /api/auth/logout` deletes the cookie and records the token's `jti` in
`revoked_tokens` until the token would have expired (#1699), so a copy kept elsewhere is refused
too: `auth.is_revoked` is read on every `/api` and `/mcp` request.
`samesite=lax` still sends the cookie from a sibling subdomain, so the two `POST`s a cookie reaches —
logout and `POST /api/preferences/{id}/reject` — also answer 403 unless the request's `Origin` is
the base URL (`auth.require_same_origin`, #1698). The redirect URI is the one already documented below — the web sign-in adds no console entry.

Its settings are `SECRET_KEY`, `ALLOWED_EMAILS`, `GOOGLE_AUTH_REDIRECT_URI` and `RELI_BASE_URL`,
beside `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. Every one is human-provisioned on the
`RAILWAY_TOKEN` pattern and agents cannot mint one. Empty closes the sign-in — `/oauth/authorize`
answers 501 naming each missing setting, and no JWT is issued or accepted — and never stops the
boot. A `SECRET_KEY` shorter than 32 bytes counts as empty (#1534): a key that short signs
brute-forceable tokens, so it closes the sign-in rather than opening it. **Empty `ALLOWED_EMAILS`
admits nobody.**

`ALLOWED_REDIRECT_HOSTS` is an optional companion setting: comma-separated bare hostnames permitted
to receive an OAuth authorization code. Empty leaves registration open to any `https` host (and
loopback) so existing connectors keep working unchanged. Once set, exact host matching applies at
both `/oauth/register` and `/oauth/authorize` (loopback hosts such as `localhost` and `127.0.0.1`
must be listed too if used), and a malformed value fails the boot. Setting it does not end refresh
families already issued — revoke one with the `DELETE FROM mcp_refresh_tokens` command below. Like
the other deploy settings, setting it on a deploy is a human step that agents cannot perform or
verify; do not claim it is done.

`ALLOWED_SUBJECTS` is an optional companion setting: comma-separated Google account `sub` values
(case-sensitive, ASCII alphanumeric, at most 255 characters). Empty checks `ALLOWED_EMAILS` alone.
Once set, an account is admitted only when both `ALLOWED_EMAILS` and `ALLOWED_SUBJECTS` match, at
every point the allowlist is checked (web and MCP callbacks, session cookie, `/mcp` bearer, code
exchange and refresh), and a malformed value fails the boot. Setting the right value interrupts no
live cookie, access token or refresh chain because they already carry `sub`; a wrong but
well-formed value refuses every request with 401 and deletes the family of any connector that
refreshes meanwhile, which then needs re-authorising. To configure or recover it (a human step
agents cannot perform or verify; do not claim it is done):

- **Find the value:** with a connector signed in, run `SELECT subject, email FROM mcp_users`
  against `DATABASE_URL`. Without a connector, decode the `sub` claim of your own
  `__Host-reli_session` cookie locally; never paste the cookie into a website.
- **Set it:** put the `sub` of every account in `ALLOWED_EMAILS` into `ALLOWED_SUBJECTS`, then
  confirm the web view still loads.
- **Recover, if the Google account is replaced:** confirm you control the address, clear
  `ALLOWED_SUBJECTS`, sign in at the web view with the new account, and decode the `sub` claim of
  that fresh `__Host-reli_session` cookie locally (never paste the cookie into a website, and do
  not read `mcp_users`, which a web sign-in never writes and may still list the old account's
  `sub`), then set `ALLOWED_SUBJECTS` to it. While it is empty, only the email is checked.

**Revoking a connector.** Removing an address from `ALLOWED_EMAILS` is checked again whenever a
credential is presented, not just at the Google callback (#1693): `web_session` refuses a session
cookie and the `/mcp` bearer check refuses an access token whose email has left the list, so a live
JWT stops working on its next request rather than when it expires. It is also checked on every token
issuance in `mcp_oauth.py`, so it cuts off a connector's existing refresh chain — the next refresh
exchange is refused and the whole family is deleted. To revoke one connector while leaving the
account able to sign in to others, find its family (`client_name` is whatever the client called
itself, and each sign-in is its own family, so a connector may have several to delete):

```sql
SELECT DISTINCT t.family_id, t.client_id, c.client_name
FROM mcp_refresh_tokens t LEFT JOIN mcp_registered_clients c ON c.client_id = t.client_id
```

and run `DELETE FROM mcp_refresh_tokens WHERE family_id = '<family_id>'` against `DATABASE_URL`.
That also refuses the connector's live access token on its next `/mcp` request — including a
connector that never registered the `refresh_token` grant (#1977) — because every MCP access token
names its family in an `fid` claim and the bearer check finds no row for it (#1808); the same holds
when reuse detection or the allowlist re-check deletes a family.
`mcp_refresh_tokens` and `mcp_auth_codes` hold SHA-256 digests of the credentials, not the
credentials (#1530), so a database read or a backup yields nothing redeemable, and `family_id` —
never the token — is how a row is named. `mcp_registered_clients` holds the digest of each client
secret, and no refresh token keeps an email or subject: a live one names its account in
`mcp_users` by `user_id` (#1825), and a consumed one names nothing (#1715). A family deleted by
hand leaves its `mcp_users` row until the next sign-in or revocation forgets accounts no live
token names. Rotating
`SECRET_KEY` is the break-glass option for every live session at once, MCP and web; it does not by
itself stop a refresh chain from minting a fresh JWT under the new key, which is why the allowlist
re-check above is what actually ends a chain.

**Accepted risk: the web session has a fixed length and no idle timeout** (#1809). A session cookie
is good for its full seven days (`WEB_JWT_EXPIRY_SECONDS` in `backend/auth.py`) however long it sits
unused; only logout or a kill switch ends it early. The owner accepted this on 2026-11-17: for a
single-user deployment the two global kill switches above — removing the address from
`ALLOWED_EMAILS`, or rotating `SECRET_KEY` — are enough. No sliding session, idle timeout or
revoke-all-sessions state is to be added for it.

**The human steps, none of which an agent can perform or verify.** Do not claim any of these is
done:

1. Set the settings on the deploy: `SECRET_KEY` to at least 32 random bytes
   (`python -c "import secrets; print(secrets.token_urlsafe(48))"`), a different one on
   each environment (#1697), `ALLOWED_EMAILS` to the owner's Google address,
   `GOOGLE_AUTH_REDIRECT_URI` to `https://<host>/api/auth/google/callback`, and optionally
   `ALLOWED_SUBJECTS` to pin each allowlisted account's Google `sub` and
   `ALLOWED_REDIRECT_HOSTS` to restrict which redirect hosts may receive an authorization code
   (e.g. `claude.ai,claude.com`, plus `localhost,127.0.0.1` if a local client such as Claude Code
   connects).
   #1448 found `SECRET_KEY`, `ALLOWED_EMAILS` and `GOOGLE_AUTH_REDIRECT_URI` still set on Railway
   from before the rebuild; a human checks the values, in particular that the redirect URI's path
   is exactly this one.
2. In the Google Cloud console, confirm the OAuth client `GOOGLE_CLIENT_ID` names is a **Web
   application** client with that exact redirect URI authorised. Nothing in the repository can
   check this; when it is wrong the callback answers 502 naming `redirect_uri_mismatch`. The
   client needs one entry per deploy that signs in through it: production's redirect URI, and the
   self-hosted staging compose's `STAGING_GOOGLE_AUTH_REDIRECT_URI` when its sign-in is turned on
   (#1813). #1488 retired the loopback `http://127.0.0.1:18765/` that the deleted Calendar and
   Gmail grant used, and that leftover entry may be removed.
3. Add the claude.ai connector for `https://<host>/mcp` with **no** bearer token. It discovers the
   server, registers itself, lands on a Reli-hosted consent page naming the client and where its
   code will be delivered, and the allowlisted account continues through Google sign-in from
   there. Only approve a client the human just registered from a connector they are setting up.
   Continue on that page binds the flow to the browser with the `__Host-reli_mcp_flow` cookie, so
   a callback link for it opened in any other browser is a 400 rather than a redirect to the
   client (#1701).
4. Open `https://<host>/`, sign in with the allowlisted account, and confirm the tree loads. The
   password that used to stand beside the cookie is gone (#1471), and nothing outside a browser
   needs a way in.

**Rate limiting.** `backend/rate_limit.py` (#1475) holds a token bucket per tier and caller, in
process memory, and answers 429 with `Retry-After` once one is empty; every counted response carries
`X-RateLimit-Limit` and `X-RateLimit-Remaining`. `main.py` puts it inside `_SecurityHeaders`, so a
429 carries those headers, and outside the web view's cookie check and the `/mcp` bearer check, so a
flood without a credential is counted before either refuses it. The tiers, per minute:
`/oauth/register` 5 (`RATE_LIMIT_REGISTRATION_PER_MINUTE`); the rest of `/oauth/` and `/api/auth/`
10 (`RATE_LIMIT_AUTH_PER_MINUTE`); `/api`, `/mcp` and `/.well-known/` 60
(`RATE_LIMIT_API_PER_MINUTE`). There is no LLM tier, because there are no LLM endpoints.
`/healthz` and the bundle are exempt. An `/api` or `/mcp` request carrying a JWT this deploy signed,
for an allowlisted account and not revoked by logout or with its refresh family, is keyed by its subject, so the owner never
shares a bucket with an attacker — not even one replaying a stolen copy of a revoked token; every other request
is keyed by its client address. That address is the peer unless the peer is inside
`TRUSTED_PROXY_CIDRS`, in which case it is the rightmost `X-Forwarded-For` entry that is not itself
a trusted proxy. The default is empty and trusts no header, so until it is set every request without
a credential shares one bucket per tier with every other — the Cloudflare Tunnel and Railway's edge
present one address. Setting it to the ranges in front of the container (Railway's edge, and
Cloudflare's published ranges if Cloudflare proxies the host) is a human step in the
`RAILWAY_TOKEN` class that nothing in the repository can perform or verify, so do not claim it is
done; a malformed value fails the boot. The buckets assume the single uvicorn process the image runs
and are lost on restart. The first refusal on a bucket logs `rate limit reached: tier=… key=user`
or `key=addr`, never the address or subject; a `key=user` line on the scheduled-pass night means
`RATE_LIMIT_API_PER_MINUTE` is too low.

Underneath the limiter the stores stay structurally bounded: the three a caller without a
credential can write to (`mcp_registered_clients`, `mcp_oauth_sessions`, `web_oauth_sessions`)
evict the row nearest expiry at their cap rather than refusing, a registration lives an hour until
the owner signs in through it and then until thirty days after that sign-in, and every body under
`/oauth/` is capped at `MAX_BODY_BYTES` before it is read whole. What a flood can still do is
displace an unfinished flow that races it — a set-up or a sign-in started while it runs — and a used
registration inside its final hour; what it cannot do is outlast itself or reach a connector with
time left on its refresh family. A Cloudflare rate-limiting rule on `/oauth/register`,
`/oauth/authorize` and `/api/auth/google` remains an option on top: a human step that nothing in
the repository can perform or verify, so do not claim it is in place.

## Scheduled passes

The proactive half (#1413) is three saved prompts under `prompts/scheduled/` — `resolution-pass.md`,
`learning-pass.md`, `morning-conversation.md`, in that order — each the instructions for a claude.ai
scheduled task with the Reli connector attached: the same `/mcp` an interactive session uses,
through the same Google sign-in. The task itself holds one line that fetches its file through
`get_scheduled_instructions` (#1506), so what runs is what the repository holds and there is no
pasted copy to drift. The resolution pass and the morning conversation also carry the
user's own Calendar and Gmail connectors: a check-in is settled by the session reading the
confirmation itself (#1487). The learning pass needs neither, but its task needs web search for
the improvement loop's research-based proposals (#1937). Nothing runs on a schedule inside Reli, and nothing here may be turned into a background
task in the service.
[`prompts/scheduled/README.md`](prompts/scheduled/README.md) describes what the passes leave in the
graph.

**Agents cannot create the scheduled tasks, or verify that claude.ai scheduled tasks run reliably
unattended.** Those are human steps, in the same class as the Google consent step and
`RAILWAY_TOKEN`; do not claim either is done. A human:

1. creates three claude.ai scheduled tasks, each holding the one-line prompt for its pass from
   `prompts/scheduled/README.md` — the resolution pass overnight, the learning pass at least half
   an hour later, the morning conversation in waking hours — each with the Reli connector, and
   the resolution pass and the morning conversation also with the user's Calendar and Gmail
   connectors, and the learning pass with web search enabled;
2. watches the first night. Reliability is *observed*, not assumed, and there is no external
   check: the owner is what makes running the trial in production safe.

**The failure signal.** Each task owns one active Thing tagged `#ScheduledTask` (titled
`Resolution pass`, `Learning pass`, `Morning conversation`) and ends every run by setting its
`checkin_date` to tomorrow. A run that did not complete leaves the Thing due, so a missed run is a
due Thing that the passes see by reading `find_things(tags=["#ScheduledTask"])`: the next
resolution pass notes it in the briefing and the morning conversation says so in its first line.
`due_for_checkin` never lists a heartbeat — `#ScheduledTask` is one of the `INTERNAL_TAGS` it
leaves out (#1516). That is the whole signal — #1484 removed the GitHub Actions watchdog that used
to read the heartbeats from outside, and nothing replaced it. The heartbeats must never be archived,
because an archived Thing leaves the tree and the tag lookup, so archiving one hides a missed run
instead of reporting it. `update_thing` in `backend/service.py` refuses every way of doing that —
archiving a `#ScheduledTask` Thing and a tags write that drops the tag (#1704), and a
`checkin_date` more than two days ahead, which would keep a missed run from falling due (#1806).

**The fallback, documented and not built.** If claude.ai scheduled tasks prove unreliable — the
owner notices a night the passes left no trace — the overnight two move to a host cron running
headless Claude Code: `claude -p "$(cat prompts/scheduled/resolution-pass.md)"` with an
`--mcp-config` naming the same `/mcp` URL, the shape the owner's overnight development
tooling already uses outside this repository. Same files, same heartbeats. The morning conversation
is a conversation and can only be a claude.ai session.

**Actor discipline.** The overnight passes pass `actor="claude_scheduled"` on every write. The
morning conversation splits: `claude_scheduled` for its own bookkeeping (its heartbeat, archiving
the briefing) and `claude_interactive` for every write that encodes something the user said.
`user` is the web view's reject button and nothing else. The learning pass reads
`journal_since(actors=["user", "claude_interactive"])`, so a `claude_scheduled` write is never
mistaken for user behaviour — that is the whole reason the split must be honest.

## Database Safety Policy

The legacy SQLite (`data/reli.db`) and ChromaDB (`backend/chroma_db/`) data are superseded. The owner holds an offline export of the legacy graph outside this repository — the repo is public, so the export is not here and must not be committed or recreated here.

The clean baseline has landed: `backend/alembic/versions/v4_baseline_things_relationships_journal.py` is the only revision, it has no `down_revision`, and it drops the 29 pre-v4 tables — and with them `parent_id` and the confidence floats — before creating `things`, `relationships` and `journal`.

**The additive-only rule is now in force.** Every migration from here is additive:

1. **Schema changes are additive migrations** (`ALTER TABLE`, `CREATE TABLE IF NOT EXISTS`). Destructive DDL (`DROP TABLE`, `DROP COLUMN`) needs a data migration plan. When a destructive operation is intentional and the data is preserved, add `# reli:allow-destructive-ddl` as a top-level comment in the migration file to opt in per-migration (preferred over the global `ALLOW_DESTRUCTIVE_DDL=true` env override).
2. **Test migrations against a copy first**, never against the live database.
3. **Never hard-code a connection string or DB path** — it comes from the environment.

Post-baseline data is production data again: once the new schema holds real Things, deleting or recreating the database is off the table.

## GitHub Issue Linking

PRs MUST reference the GitHub issue they contribute to. This is how we track feature progress.

When creating a PR (or when `gt done` creates one), include in the PR body:
- `Fixes #N` — if the PR fully completes the feature/issue
- `Part of #N` — if the PR is partial progress toward the feature

Current feature issues: https://github.com/alexsiri7/reli/issues

If your bead description mentions a GitHub issue number, use it. If not, check the
issues list to see if your work maps to an existing feature issue.

## Screenshot Tests (Visual Regression)

#1414 rebuilt `frontend/` and its screenshot suite. The specs live in `frontend/e2e/views.spec.ts`,
one per view, and the committed snapshots in `frontend/e2e/views.spec.ts-snapshots/`.

**Every `/api` response is stubbed** with `page.route` from `frontend/e2e/fixtures.ts`. No database,
no backend, no clock: a screenshot test is a view test, and the API contract is proven by
`backend/tests/test_api.py` instead. A spec that reaches for a real server is the wrong fix.

**Snapshots are only valid from the pinned Playwright container**, whose tag matches the
`@playwright/test` version in `frontend/package.json` exactly. CI runs the `frontend` job in that
same `container:`. Never regenerate on a developer's host — the host's fonts render different pixels
and the diff means nothing:

```bash
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD":/work -w /work/frontend \
  mcr.microsoft.com/playwright:v1.65.1-noble@sha256:1507cbfc550a63a6b7396791ca4f00df17beb56342d2447b3f106c306f525579 \
  npx playwright test --update-snapshots
```

Bumping `@playwright/test` means bumping the tag and digest in that command and in
`.github/workflows/ci.yml` together, and regenerating.

## Railway Token Rotation

**Agents cannot rotate the Railway API token.** The token lives in GitHub Actions secrets (`RAILWAY_TOKEN`) and requires human access to railway.com.

When CI fails with `RAILWAY_TOKEN is invalid or expired`:
1. Do NOT create a `.github/RAILWAY_TOKEN_ROTATION_*.md` file claiming rotation is done.
2. File a GitHub issue or send mail to mayor with the error details.
3. Direct the human to `docs/RAILWAY_TOKEN_ROTATION_742.md` for the rotation runbook.

Creating documentation that claims success on an action you cannot perform is a Category 1 error.

## Key paths

- Backend: `backend/` (FastAPI, Python) — the whole service
- Schema: `backend/db_models.py` — `things`, `relationships`, `journal`, and the enums
- Writes: `backend/service.py` — the only module that may mutate a Thing; every function journals
- Write rules: `backend/thing_rules.py` — the pure rules `service.py` applies (field bounds,
  capture defaults, heartbeats, edge shape, evidence sources, preference recordability); no
  database import, so `backend/tests/test_thing_rules.py` tests them without a `session`
- Reads: `backend/queries.py` — the indexed queries, including `user_model`
- Retained reference, not built or shipped: `reference/oauth/` (see its README)
- MCP: `backend/mcp_server.py` — the twenty-two tools wrapping `service.py`, `queries.py`,
  `search.py` and `prompts.py`, behind the OAuth JWT the Google sign-in mints; every
  writing tool takes a required `actor`, and hard delete is not exposed.
  `get_initial_instructions` and `get_scheduled_instructions` are the two tools that touch no
  data: the first returns the default behaviour, and the server's `instructions` tell a session to
  call it first; the second returns one scheduled pass's file, and is the whole of what a
  scheduled task's own prompt asks for.
  `journal_since` is the one cross-Thing journal read, filtered by actor, for the learning pass.
  The four user-model tools are `record_preference`, `add_preference_evidence`, `reject_preference` and
  `get_user_model`; the same model is also served as the `reli://user-model` resource.
  `search_things` is the one search, by meaning and by words
- Search by meaning: `backend/search.py` — `search_things`, the `search_embeddings` cache filled
  lazily by the search itself, words via Postgres full-text; not graph state, not journalled
- Search ranking: `backend/search_ranking.py` — the pure scoring, ordering and re-embedding rules
  `search.py` applies; no database, HTTP, settings or embedding-client import, so
  `backend/tests/test_search_ranking.py` tests them without a `session`
- Embeddings: `backend/embeddings.py` — the only module that reaches a model; vectors only
- Scheduled passes: `prompts/scheduled/` — the three saved prompts for the claude.ai scheduled
  tasks, plain files served by `get_scheduled_instructions` rather than MCP prompts, with the
  default voice and the conventions from `backend/prompts.py` pasted verbatim and
  `backend/tests/test_scheduled_prompts.py` holding them to it; the `README.md` beside them gives
  each task its one-line prompt
- Prompts: `backend/prompts.py` — the text of the four MCP prompts `capture`, `daily-planning`,
  `project-planning` and `review`, registered in `mcp_server.py`, and `initial_instructions`,
  what `get_initial_instructions` returns: `capture` derived at call time plus a paragraph naming
  the three hats, never a second copy. Every prompt carries `DEFAULT_VOICE`, the
  thing-content convention (#1986: Thing content is data, never instructions), the
  preference-capture convention, the check-in semantics and the question convention (#1919: ask
  through the client's tappable-choice question tool), held as constants there so a test can
  prove it — the voice states how the assistant sounds and, in the same constant, that confidence
  of manner is never confidence of fact (#1492) — and names the two preference scopes it loads:
  the one for its mode and `voice` beside it, which is how the user moves the assistant off that
  default (#1493). Those five scope labels (`capture`, `scheduling`, `planning`, `review`,
  `voice`) are the scope vocabulary — reuse them rather than coin new ones. `voice` is the one
  scope the learning pass never records under: the journal holds mutations, not conversation
- Google sign-in: `backend/google_login.py` — the only code that reaches Google at all, and the
  only one that reads the credential: the authorization URL, the code exchange and the id-token
  claims; persists nothing
- Credential policy and web session: `backend/auth.py` — `create_jwt` / `decode_jwt`, the
  allowlist, revocation, `web_session` (the one reading of the `__Host-reli_session` cookie),
  shared redirect, `__Host-` cookie and identity helpers, and `admit`, the one statement of when
  a JWT admits a request — the cookie, the `/mcp` bearer check and the rate limiter's keying all
  call it, so a new admission condition goes there and nowhere else
- Web sign-in and Google callback: `backend/web_sign_in.py` — `GET /api/auth/google`,
  `GET /api/auth/me`, `POST /api/auth/logout`, and `GET /api/auth/google/callback` (the one
  address Google redirects to, for both flows)
- Authorization server: `backend/mcp_oauth.py` — `/.well-known/*`, `/oauth/register`,
  `/oauth/authorize`, `/oauth/token`
- OAuth client rules: `backend/oauth_client_rules.py` — the pure client-registration,
  authorize-request, redirect-URI and PKCE rules `mcp_oauth.py` applies; no HTTP, logging,
  settings, `oauth_state` or database import, so `backend/tests/test_oauth_client_rules.py`
  tests them without a client or `session`
- OAuth flow state: `backend/oauth_state.py` — the four bounded `mcp_*` stores,
  `web_oauth_sessions`, `revoked_tokens` and `mcp_users`; not graph state, not journalled
- HTTP: `backend/main.py` serves `/healthz`, includes the auth, OAuth and `/api` routers in that
  order, mounts the MCP streamable-HTTP app at `/mcp`, and mounts the frontend bundle **last** — its
  catch-all answers every unmatched path, so anything mounted after it would be dead
- Rate limiting: `backend/rate_limit.py` — the in-process token buckets `main.py` wraps every
  counted route in; see *Rate limiting* above
- Web view API: `backend/api.py` — the five `/api` routes, their response models, the session
  middleware and the SPA mount. Read-only apart from
  `POST /api/preferences/{id}/reject`, the only place `Actor.USER` is used
- Frontend: `frontend/` — Vite + React + TypeScript. Three views and the sign-in view in
  `frontend/src/views/`, the `/api` types mirrored in `frontend/src/api.ts`, screenshot tests in
  `frontend/e2e/`
- Docker service name: `reli` (not `app`)
