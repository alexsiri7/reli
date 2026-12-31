# Access Control

## Purpose

Reli holds one person's whole life and is reachable from the public internet, so there is exactly one way in: signing in with the owner's Google account. The same sign-in admits a browser to the web view and a claude.ai connector to the MCP endpoint, and nothing is ever open by default.

## Requirements

### Requirement: Google sign-in is the only way in

Every route that serves graph data — the web view's data routes and the MCP endpoint — SHALL admit a request only on a credential minted after a Google sign-in by an allowlisted account. There SHALL be no password, no shared bearer token and no other credential. The sign-in SHALL request only the openid, email and profile scopes.

#### Scenario: A shared token is presented
- GIVEN a request to the MCP endpoint carrying a static token
- WHEN it arrives
- THEN it is refused with 401

### Requirement: Only allowlisted accounts are admitted

Only Google accounts on the configured allowlist SHALL be admitted; an empty allowlist SHALL admit nobody. The owner MAY also pin Google `sub` identifiers via `ALLOWED_SUBJECTS`; when set, both address and subject SHALL match at every allowlist check. Refusals SHALL give a clear sentence. The allowlist SHALL be re-checked on every credential presentation and token issuance, ending live sessions and refresh chains when an account leaves it.

#### Scenario: A stranger signs in
- GIVEN an account not on the allowlist
- WHEN it completes Google sign-in on the web view
- THEN the view shows that Reli is invite-only
- AND no session is created

#### Scenario: Address removed
- GIVEN a connector with a live refresh chain for an allowlisted address
- WHEN the address is removed from the allowlist and the connector next refreshes
- THEN the refresh is refused and the chain is ended

#### Scenario: Address removed while a credential is live
- GIVEN an unexpired web session cookie or MCP access token for an allowlisted address
- WHEN the address is removed from the allowlist and the credential is next presented
- THEN the request is refused with 401 and the invite-only sentence

#### Scenario: Different Google account holding an allowlisted address
- GIVEN `ALLOWED_SUBJECTS` is configured on the deploy
- WHEN a different Google account whose address is in `ALLOWED_EMAILS` signs in, presents a live credential, or exchanges a code or refresh token
- THEN the request is refused with the invite-only sentence
- AND no session or token is issued and any live refresh chain for that grant is ended

### Requirement: A claude.ai connector authorises through Google

The MCP endpoint SHALL be protected by an OAuth 2.1 authorization server that a connector can discover, register with dynamically, and complete through a Reli-hosted consent page naming the client followed by Google sign-in, receiving short-lived access tokens and rotating refresh tokens. Stored authorization codes and refresh tokens SHALL be held only as digests. A bare and a trailing-slash endpoint address SHALL both work without a redirect.

#### Scenario: Adding the connector
- GIVEN the owner adds Reli's MCP URL in claude.ai with no token
- WHEN the connector discovers, registers and the owner signs in with the allowlisted account
- THEN the connector can call Reli's tools

#### Scenario: Refresh family revoked while an access token is live
- GIVEN an unexpired MCP access token whose refresh family is revoked — by refresh-token reuse, by authorization-code reuse or by deleting the family's rows
- WHEN the token is next presented
- THEN the request is refused with 401 and the detail says to refresh or re-authorise

#### Scenario: Family revoked for a connector without the refresh grant
- GIVEN an unexpired access token of a connector that did not register the refresh grant
- WHEN its family's rows are deleted and the token is next presented
- THEN the request is refused with 401 and says to re-authorise

#### Scenario: Authorization code redeemed twice
- GIVEN an authorization code that has already been exchanged for tokens
- WHEN the same valid exchange is presented again
- THEN it is refused, every token from that sign-in stops working, and the answer says to re-authorise
- AND a presentation with a wrong verifier, redirect address, client or secret is refused and revokes nothing

### Requirement: Redirect hosts can be restricted by allowlist

The owner MAY restrict which redirect hosts can register and authorise via `ALLOWED_REDIRECT_HOSTS`. When set, a client whose redirect URI host is not listed SHALL be refused at registration and authorization with a 400 naming the setting and no redirect; when unset, registration stays open to any `https` host and loopback.

#### Scenario: Unlisted redirect host
- GIVEN `ALLOWED_REDIRECT_HOSTS` is configured on the deploy
- WHEN a client attempts to register or authorise with a redirect URI whose host is not listed
- THEN the request is refused with 400 naming `ALLOWED_REDIRECT_HOSTS`
- AND no redirect is sent

### Requirement: The web view signs in with a session cookie

Opening the web view SHALL present Google sign-in. A successful sign-in SHALL set a secure, http-only, host-bound session cookie valid for seven days and return to the view; the view SHALL offer a "who am I" probe and sign-out. A refusal SHALL never trigger a browser credential prompt.

#### Scenario: Signed out
- GIVEN a browser with no session
- WHEN it opens the web view
- THEN it sees Google sign-in and no graph data

### Requirement: Failures name the human step

Every refusal SHALL say what a human or the connector must do next: an expired token SHALL say to refresh or re-authorise; a token Reli did not issue SHALL say to authorise against Google; a Google refusal at the code exchange SHALL name the cause and the human step; and missing sign-in settings SHALL be named individually.

#### Scenario: Redirect URI not registered
- GIVEN the Google client does not list Reli's callback address
- WHEN a sign-in returns
- THEN the response names the redirect URI mismatch as the step to fix

### Requirement: Unconfigured means closed, and the deploy stays healthy

When the signing secret is missing or shorter than 32 bytes, or any sign-in setting is missing, the graph routes and the MCP endpoint SHALL refuse every request and a warning SHALL be logged at startup. The health check SHALL stay green regardless, so a missing secret cannot roll a deploy back.

#### Scenario: Secret too short
- GIVEN a signing secret of 16 bytes
- WHEN the service boots
- THEN the MCP endpoint refuses every request
- AND the health check reports healthy
