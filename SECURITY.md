# Security Policy

## Reporting a vulnerability

Email **faustojdb@gmail.com** with details. Please do not open a public issue for
security-sensitive reports until a fix is available.

## Threat model & current posture

### Local plugin

In the local plugin all data lives in a private SQLite database on your machine and
nothing is transmitted except optional, anonymous OpenAlex literature queries (which
contain only your search terms, never your stored research). Identity is the email you
type; there is one user per database, so there is nothing to authenticate against.

### Hosted server (Firestore on Cloud Run)

From 3.5.0 the hosted server authenticates every request. It is an OAuth 2.1
authorization server for MCP clients (`src/oauth_provider.py`, built on the MCP SDK's
auth routes) and delegates the login to Google.

What it enforces:

- **No token, no access.** `/mcp` answers 401 without a valid access token. A deployment
  with `PORT` set refuses to start unless OAuth is configured (all three settings) or
  `RESEARCH_MATCH_ALLOW_UNAUTHENTICATED=1` is set on purpose for a private instance.
- **Identity comes from the token of the current request, and only from it**: the SHA-256
  hash of the Google-verified email. Not from a session, not from an environment variable,
  not from an email typed into a tool. An MCP session id is not an identity: a request
  carrying someone else's session id still acts as its own token's owner. `register`
  refuses an email that is not the signed-in account. Google accounts whose email is not
  verified cannot sign in.
- **Every client is approved by the user.** Clients register themselves, and Google does
  not show its own consent screen twice, so the server shows its own page naming the
  client and where the browser will be sent back to, and issues no authorization code
  before the user presses Allow.
- **The sign-in is bound to one browser** by a `__Host-` cookie (Secure, HttpOnly,
  SameSite=Lax) whose hash is stored with the flow: a link started in one browser cannot
  be completed in another, and a login completed elsewhere cannot be injected.
- **PKCE (S256) is required**, authorization codes and refresh tokens are single-use and
  consumed atomically, refresh rotates both tokens, access tokens live one hour.
- **Secrets are stored hashed.** Codes and tokens are 256-bit random values stored by
  their SHA-256; the plain email is never stored.
- **Redirect URIs** must be `https://`, or `http://` on the loopback interface.
- **The server does not read its own disk on a caller's word**: on the hosted server
  `prepare_commit` refuses `project_path` and `mode="extract"` (no path reads, no clones).
- DNS-rebinding protection with a Host allow-list on the HTTP transport.

Known limits, stated plainly:

- **Not independently audited.** The authorization server is new code. Treat the hosted
  server as beta: unpublished work you could not afford to see disclosed belongs in the
  local plugin.
- **The operator can read everything.** Data is encrypted in transit and at rest by Google
  Cloud, not end-to-end; whoever administers the Cloud project can read the database.
- **Open client registration has no rate limit** beyond Cloud Run's instance cap; client
  records do not expire.
- **`/revoke` needs a `client_secret` form field** even from public clients (an empty one
  is accepted) — a quirk of the MCP SDK's handler.
- **An account is an email address.** Whoever controls the Google account controls the
  Research Match account; there is no second factor of our own.

## Secrets — rotation checklist

Real credentials must live **outside** the repository and be loaded from environment
variables or a secrets manager. They are gitignored (`.env`, `*.pem`,
`*credentials*.json`) and have never been committed, but if a machine holding them is
shared or the repo is ever made public, rotate all of them:

- [ ] **Firebase service-account key** (`firebase-credentials.json`) — revoke the key
      in Google Cloud IAM → Service Accounts → Keys, generate a new one.
- [ ] **GitHub App private key** (`*.private-key.pem`) — regenerate in the GitHub App
      settings; the old key stops minting installation tokens.
- [ ] **Google OAuth client secret** (`RESEARCH_MATCH_GOOGLE_CLIENT_SECRET`, kept in
      Secret Manager) — add a new secret to the OAuth client in the Google Cloud console,
      store it as a new secret version, redeploy, then delete the old one. Users stay
      signed in: Research Match's own tokens do not depend on it.
- [x] ~~Algolia admin API key~~ — the Algolia application (`1TAPVC99Z1`) was deleted by
      Algolia for inactivity (verified 2026-07-17: the app's endpoint no longer resolves
      in DNS, and the dashboard shows only the default "My First Application"). There is
      nothing to rotate. `cold_search` runs on its keyword-matching fallback without it.
      If full-text search is wanted later, create a fresh Algolia app and re-index —
      prefer a **search-only** key for the read path, never the admin key.

Never paste real keys into commits, plans, logs, or issue trackers.

## Pre-commit protection

A hook at `.githooks/pre-commit` blocks staging of `.env`, `*.pem`,
`*credentials*.json`, `*.db`, and `*-debug.log`. Enable it once per clone:

```bash
git config core.hooksPath .githooks
```
