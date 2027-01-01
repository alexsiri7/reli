# Service Boundaries

## Purpose

Reli is the memory and obligations layer for a Claude-run PA, measured by one test: MCP plus claude.ai plus scheduled tasks together make a complete PA. These boundaries keep Reli from growing what the session already has — a model, a data integration, a second way in — and keep one person's private data out of a public repository.

## Requirements

### Requirement: No model inside Reli

No LLM call SHALL originate inside the service, except the embedding call search by meaning makes (#1948), which sends the text of Things and of a query to an embedding service and gets vectors back — no text generation, no ranking by a chat model, no other model call. The service's full test and quality gates SHALL pass with no model credential in the environment. Every judgement SHALL happen in the Claude session using Reli.

#### Scenario: Gates without a model key
- GIVEN an environment with no LLM API key
- WHEN the repository's gates run
- THEN they pass

### Requirement: No third-party data integration

Reli SHALL expose no Calendar, Gmail or other third-party data tools and SHALL hold no data-access credential or refresh token. The only Google credential SHALL be the sign-in client identity, used to sign a user in and for nothing else, with nothing derived from it persisted beyond a request. A pass that needs outside data SHALL bring its own connector.

#### Scenario: Listing Reli's tools
- GIVEN a connected MCP session
- WHEN it lists Reli's tools
- THEN none reads Calendar or Gmail

### Requirement: MCP is the only write path

Every change to the graph SHALL arrive through the MCP tools, apart from the web view's preference rejection. There SHALL be no public write API and nothing scheduled SHALL run inside the service.

#### Scenario: Looking for a background job
- GIVEN a running Reli service
- WHEN no client is connected
- THEN nothing in the service changes the graph

### Requirement: No real user data in the public repository

No real user data SHALL be committed to the repository: no graph exports or dumps, no statistics derived from real data, no recorded Gmail or Calendar fixtures, no briefings, preferences or evidence, and no logs with Thing titles or notes. Test fixtures SHALL be synthetic.

#### Scenario: A test needs example Things
- GIVEN a new test
- WHEN it needs Things to work on
- THEN it uses hand-written synthetic data

### Requirement: Automation never reads the graph

No CI workflow or other repository automation SHALL read any route that answers with Things, and GitHub issues SHALL never be an alerting channel for anything touching user data. A check SHALL fail the build if a workflow reads a data route.

#### Scenario: A workflow calling the data API
- GIVEN a workflow change that requests a data route
- WHEN CI runs
- THEN the gate fails

### Requirement: Workflow tokens carry only the grants they declare

Every workflow job SHALL run with `GITHUB_TOKEN` permissions declared either at the top of its workflow or on the job itself, never on the repository's default grants. A check SHALL fail the build if a job declares none.

#### Scenario: A job without a permissions block
- GIVEN a workflow with no top-level permissions and a job that declares none
- WHEN CI runs
- THEN the gate fails naming that job

### Requirement: Deploy notifications travel over https

A workflow step that posts a notification to ntfy SHALL address it with `https://`, because the topic in the URL is the channel's only secret. A check SHALL fail the build if a step reaches ntfy without that scheme.

#### Scenario: A plaintext notification
- GIVEN a workflow step that posts to ntfy with no `https://` scheme
- WHEN CI runs
- THEN the gate fails naming that step

### Requirement: A failing Railway token files an issue

A daily check SHALL verify the Railway deploy token and, when it is missing or the Railway API rejects it, file a GitHub issue pointing at the rotation runbook unless one is already open. The issue SHALL carry no user data.

#### Scenario: An expired Railway token
- GIVEN a Railway token the Railway API rejects
- WHEN the daily token check runs
- THEN it fails and an open issue names the expired token and the rotation runbook

### Requirement: Dependencies install locked and are audited

CI SHALL install backend dependencies from the committed lockfile and refuse a lockfile that disagrees with the manifest. Every push, every pull request and a scheduled scan SHALL audit the backend and frontend dependencies the committed lockfiles pin for known vulnerabilities. The deploy that follows a push to main SHALL wait on a passing audit of the commit it ships; a manually dispatched deploy does not.

#### Scenario: A lockfile change pulls in a vulnerable package
- GIVEN a change to a committed lockfile that pins a package with a known vulnerability
- WHEN the dependency scan runs
- THEN the audit fails

#### Scenario: A deploy of a commit pinning a vulnerable package
- GIVEN a push to main whose lockfiles pin a package with a known vulnerability
- WHEN CI runs
- THEN the audit fails and the staging pipeline does not deploy it

### Requirement: Workflow actions are pinned to commits

Every action and reusable workflow a workflow uses SHALL be named by its full commit hash rather than a tag or branch, because either can be moved to unreviewed code without the workflow changing. A check SHALL fail the build if one is not.

#### Scenario: An action used by its tag
- GIVEN a workflow step that uses an action by a version tag
- WHEN CI runs
- THEN the gate fails naming that action

### Requirement: Unsafe changes wait for the owner

When a pull request closes an issue labelled as vetted only by automated screening, without the owner's approval label, a check SHALL fail if it makes a change on the denylist, so that the owner reviews it. The check and its denylist SHALL come from the base branch, so a pull request cannot loosen them.

#### Scenario: A screened issue's fix edits a workflow
- GIVEN an issue vetted only by automated screening
- WHEN a pull request closing it changes a workflow file
- THEN the check fails naming that file, so the owner reviews it

#### Scenario: The owner approved the issue
- GIVEN an issue that also carries the owner's approval label
- WHEN a pull request closing it changes a workflow file
- THEN the check passes

### Requirement: The denylist names the unsafe changes

The denylist SHALL match listed patterns, not intent: CI, deploy, config and agent-instruction paths; paths containing a secret or auth word, except Markdown, fixtures and snapshots; in the manifest sections it compares, new dependencies or sources and added or changed scripts, overrides or build settings; added lines with a listed process, environment or socket call; and added migration SQL, outside single quotes, with a listed statement or a listed schema's table after a keyword like TABLE.

#### Scenario: A migration reaches a shared schema
- GIVEN an issue vetted only by automated screening
- WHEN a pull request closing it adds a `.sql` migration containing `ALTER TABLE public.example ADD COLUMN note text`
- THEN the check fails naming the "public" schema

#### Scenario: A package script is edited
- GIVEN an issue vetted only by automated screening
- WHEN a pull request closing it changes a script in the web view's package manifest
- THEN the check fails naming that manifest

### Requirement: Images are pulled by digest and kept patched

Every base image the Dockerfile builds from or copies out of, every container and service image a workflow job runs, and every third-party service image a compose file names, SHALL be named by a content digest rather than a tag alone, because a tag can be repointed without the file changing. Dependabot SHALL keep moving the Dockerfile's and compose files' digests, and nothing in its configuration SHALL stop a patch update to them. A check SHALL fail the build if either does not hold.

#### Scenario: An image pulled by its tag
- GIVEN a Dockerfile or workflow image, or a third-party compose service image, named by a tag with no digest
- WHEN CI runs
- THEN the gate fails naming that image

#### Scenario: Dependabot told to skip patches to the base images
- GIVEN a Dependabot configuration that ignores patch updates to the Dockerfile's or compose files' images, or pauses their updates
- WHEN CI runs
- THEN the gate fails

### Requirement: Deployment is safe by default

The service SHALL run on Postgres from a required connection string with no fallback, and SHALL refuse to start without it. It SHALL apply its migrations on boot and fail the boot on a migration failure. Schema changes after the baseline SHALL be additive unless a destructive change explicitly opts in with its data preserved.

#### Scenario: Missing database URL
- GIVEN no database connection string is set
- WHEN the service starts
- THEN it refuses to start with a message naming the missing setting

### Requirement: Production runs the signed image staging proved

CI SHALL sign each image it publishes from main. The deploy pipeline SHALL refuse an image without that signature, deploy it to staging first, and release to production only after staging answers its health check. Production SHALL receive the exact content digest staging ran, so a tag moved in between changes nothing.

#### Scenario: Staging does not become healthy
- GIVEN a signed image deployed to staging
- WHEN staging never answers its health check
- THEN the pipeline fails and production is not deployed

#### Scenario: An unsigned image
- GIVEN an image that does not carry CI's signature
- WHEN the pipeline tries to deploy it
- THEN it is refused before anything is sent to the host

### Requirement: The container runs without privileges

The image SHALL run the service as a non-root user. Every compose service that runs the image SHALL drop all Linux capabilities, block privilege gain and use a read-only root filesystem. A check SHALL fail the build if any of these does not hold.

#### Scenario: A compose service left unhardened
- GIVEN a compose service that runs Reli's image with a writable root filesystem
- WHEN CI runs
- THEN the gate fails naming that service

### Requirement: A deploy verifies its database server

On a deploy, the service and its migrations SHALL connect to the database only over TLS, verifying the server's identity against the CA certificate bundled with the service, and SHALL refuse to start when the connection string names a weaker mode or the certificate does not verify. Outside a deploy, a connection string that names no TLS mode SHALL require TLS, and one that names a mode SHALL keep it.

#### Scenario: A weaker mode on a deploy
- GIVEN a deploy whose connection string asks for TLS without verification
- WHEN the service starts
- THEN it refuses to start with a message naming the mode

### Requirement: No database statement runs without end

The service SHALL ask the database to cancel any statement that runs longer than 30 seconds, so that one request cannot hold a connection indefinitely. Where a connection pooler ignores that request, the same limit SHALL be set as the database role's default. Migrations SHALL be exempt.

#### Scenario: A runaway read
- GIVEN a request whose database statement has run for 30 seconds
- WHEN the limit is reached
- THEN the database cancels the statement and the request fails

#### Scenario: A long migration
- GIVEN a migration that needs more than 30 seconds
- WHEN the service boots
- THEN the migration is not cancelled by the limit

### Requirement: Logs leave out private data

The access log SHALL leave out client addresses and query strings, which carry sign-in codes. A database error SHALL be cut to its first line and reported without its bound parameters, because the rest quotes the Thing being written.

#### Scenario: Google's callback
- GIVEN a sign-in returning from Google with a code in its URL
- WHEN the request is logged
- THEN the line holds the path and neither the query string nor the client address

#### Scenario: A failed write
- GIVEN a database error raised while writing a Thing
- WHEN it is logged
- THEN the lines in which the database quotes the Thing are left out

### Requirement: Error reports leave out private data

Error reports SHALL be sent to a monitoring service only when one is configured. They SHALL carry no request body, no local variables and no MCP request data, tool arguments included, and for a sign-in or OAuth route no query string or cookies either.

#### Scenario: A failure at the token exchange
- GIVEN error reporting is configured
- WHEN the OAuth token route fails
- THEN the failure is reported
- AND the report holds no client secret, code or token from the request

### Requirement: A deploy hides its API documentation

On a deploy, or wherever the setting that hides them is on, the API schema and the interactive documentation pages SHALL answer 404. A local run SHALL keep them.

#### Scenario: Asking a deploy for its schema
- GIVEN a running deploy
- WHEN a caller requests the API schema or a documentation page
- THEN it gets 404

### Requirement: Every response carries security headers

Every response SHALL carry security headers, including a content security policy restricted to the service's own origin.

#### Scenario: Any response
- GIVEN a running Reli service
- WHEN it answers any request
- THEN the response carries security headers, including a content security policy restricted to its own origin

### Requirement: The image ships only the service

The deployed image SHALL contain only the running service and its web view, not retired reference code.

#### Scenario: Inspecting the deployed image
- GIVEN the image built for deployment
- WHEN its contents are listed
- THEN it holds the running service and its web view and no retired reference code

### Requirement: Web data responses are not cached

Every response under the web view's data routes, refusals included, SHALL be marked `Cache-Control: no-store`, so that neither the graph nor the signed-in identity outlives the session in a browser or proxy cache.

#### Scenario: Reading a Thing in the web view
- GIVEN a signed-in browser
- WHEN it requests a Thing's detail
- THEN the response carries `Cache-Control: no-store`
