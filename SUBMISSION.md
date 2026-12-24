# Submitting Research Match to Anthropic's directory

**Status (2026-12-23):** the plugin submitted on 2026-10-25 (the repository root: skill,
commands and a **local** MCP server) was refused by directory policy on 2026-12-09, at
v3.4.5. The directory now accepts a plugin with a local server, code or package-manager
files only from **Verified** organizations. The route from here is the **hosted plugin**
in [`plugin/`](plugin/): no code, a connector to the hosted server, sign-in with Google.

History, so nobody repeats it: the February 2026 submission used the Google Form for MCPB
desktop extensions, a path that was retired; the October 2026 submission used the plugin
portal with the local plugin and passed the security scan but not the policy check.

Sources: [Submit a plugin](https://claude.com/docs/plugins/submit),
[Plugin pre-submission checklist](https://claude.com/docs/plugins/pre-submission-checklist),
[Publish to the directory](https://claude.com/docs/directory/publish),
[Software Directory Policy](https://support.claude.com/en/articles/13145358-anthropic-software-directory-policy).

---

## 1. Why v3.4.5 was refused, and what `plugin/` does about each reason

These are the nine blocking findings shown on the submission's Review tab on 2026-12-09.

| Finding | Cause in the root plugin | In `plugin/` |
|---|---|---|
| Local MCP servers accepted only from Verified organizations | `.mcp.json` starts `uv run … research_match_mcp.py` | `.mcp.json` holds a URL and nothing else |
| Runs a pinned npx or uvx package | the same `uv run` launcher | no launcher |
| Runs an npx or uvx package (from the first submission) | the original `uv run research-match` | no launcher — but see §4, this one may need a fresh submission |
| May change which code a package manager installs (`tool.uv.index`) | the PyTorch CPU index in `pyproject.toml` | no `pyproject.toml` in the folder |
| Install may use a custom registry (`uv.lock`, torch `+cpu`) | the lockfile | no lockfile in the folder |
| Files the validator couldn't inspect | `src/research_match_server.py` is over 256 KiB | no source files in the folder |
| Files outside the allowed list | `Dockerfile`, `.py`, dotfiles, package files | only Markdown, JSON, one PNG and `LICENSE` |
| `allowed-tools` beyond Read/Grep/Glob/LS | commands and skill pre-approve the MCP tools | no `allowed-tools` lines; normal permission prompts apply |
| May use a credential from the user's machine | the server reads `GITHUB_APP_PRIVATE_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`, … | nothing in the folder reads the environment |

`tests/test_packaging.py` keeps `plugin/` that way (file types, size, no `allowed-tools`,
URL-only connector, same version as the server, only tool names the server has).

The local plugin stays in the repository root and is installed from this repository's own
marketplace (§6). It is not submitted to the directory.

## 2. Deploy the authenticated server first

The directory checks the URL in `plugin/.mcp.json`, and an authenticated remote server
must use OAuth. **Do these in order; do not open the service to the public (step 5)
before step 4 succeeds.**

Service: `research-match`, project `research-match-41e91`, region `us-central1`,
URL `https://research-match-77626397872.us-central1.run.app`.

1. **Google OAuth client** (Google Cloud console → *Google Auth Platform*, same project):
   - Audience: External. Scopes: only `openid` and `email`. Publish the app (while it is in
     *Testing*, only listed test users can sign in).
   - Create a client of type **Web application** with this authorized redirect URI, exactly:
     `https://research-match-77626397872.us-central1.run.app/oauth/google/callback`
   - Keep the client ID. Put the client secret straight into Secret Manager — never into a
     file in this repository, a chat or a commit:

     ```bash
     gcloud secrets create research-match-google-client-secret --replication-policy=automatic --data-file=-
     # paste the secret, press Enter, then Ctrl-D
     ```

     Grant the service's runtime service account `roles/secretmanager.secretAccessor` on it.

2. **Build** the image from the release commit (the Dockerfile needs no change):

   ```bash
   gcloud builds submit --tag us-central1-docker.pkg.dev/research-match-41e91/research-match/server:v3.5.2 .
   ```

3. **Deploy** with the three OAuth settings, keeping the existing ones, on a single
   instance (sessions are held in one instance's memory, see ROADMAP Stage 4):

   ```bash
   gcloud run deploy research-match --region us-central1 \
     --image us-central1-docker.pkg.dev/research-match-41e91/research-match/server:v3.5.2 \
     --update-env-vars RESEARCH_MATCH_PUBLIC_URL=https://research-match-77626397872.us-central1.run.app,RESEARCH_MATCH_GOOGLE_CLIENT_ID=<client id> \
     --update-secrets RESEARCH_MATCH_GOOGLE_CLIENT_SECRET=research-match-google-client-secret:latest \
     --max-instances 1 --quiet
   ```

   If any of the three is missing the server exits at start-up (a partial OAuth
   configuration is an error, and so is a hosted start with none), the revision never
   becomes ready and the previous revision keeps serving.

4. **Check it while it is still private** (identity token of an account with
   `roles/run.invoker`):

   ```bash
   curl -s -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
     https://research-match-77626397872.us-central1.run.app/health
   ```

   Expect `"version": "3.5.2"` and `"auth": "oauth"`. Anything else: stop here.

5. **Open the service** — Cloud Run stops asking for a Google identity token, and the
   server's own OAuth becomes the only gate:

   ```bash
   gcloud run services add-iam-policy-binding research-match --region us-central1 \
     --member=allUsers --role=roles/run.invoker
   ```

   Then, without credentials: `/health` answers 200; `POST /mcp` answers **401** with a
   `WWW-Authenticate` header; `/.well-known/oauth-authorization-server` and
   `/.well-known/oauth-protected-resource/mcp` answer 200. To close it again, run the same
   command with `remove-iam-policy-binding`.

6. **Let Firestore delete expired sign-in records** (the server already ignores them; this
   only keeps the collections small). Once per collection:

   ```bash
   for kind in flow login consent code access refresh; do
     gcloud firestore fields ttls update expire_time --collection-group=oauth_$kind --enable-ttl
   done
   ```

7. **Try the real thing**: `claude --plugin-dir ./plugin`, run `/research-match:rm-search`,
   complete the Google sign-in and the consent page, then run every slash command once and
   call every tool at least once (the portal asks you to confirm you have).

## 3. Repository checks before the portal

```bash
RESEARCH_MATCH_DISABLE_OPENALEX=1 uv run pytest -q     # includes the plugin/ packaging checks
claude plugin validate ./plugin --strict
```

## 4. Portal steps

Portal: [claude.ai/directory/manage](https://claude.ai/directory/manage) → Envíos /
Submissions → Research Match.

The directory asks for **two submissions** when a plugin points at a remote server its
author runs ([Publish to the directory](https://claude.com/docs/directory/publish)): the
server as an *MCP connector*, and the plugin as a *Plugin bundle*, both from the same
account, so the two listings can be paired.

**A. The server, as an MCP connector** (*Submit new → MCP connector*, seven steps;
[Submit a connector](https://claude.com/docs/connectors/building/submission),
[review criteria](https://claude.com/docs/connectors/building/review-criteria)):

- *Source*: first add the server in Claude as a custom connector
  (`https://research-match-77626397872.us-central1.run.app/mcp`, OAuth is detected, client
  registration is automatic), then pick it in the list. Same URL for everyone;
  authentication always required; dynamic client registration.
- *Content*: the portal reads the tools live. Checked on 2026-12-23 against 3.5.1: 27
  tools, 10 read-only and 17 write, none flagged. The policy scan runs after submitting,
  and it reads the descriptions: they must describe, not instruct (see the criteria).
- *Listing*: documentation URL, privacy policy URL, support contact, icon.
- *Test & launch* asks you to confirm that you ran **every** tool, through MCP Inspector
  or as a custom connector in Claude. Do it on the deployed version you are submitting.
- Do not type credentials into the portal.

**B. The plugin, as a Plugin bundle.** The existing submission points at the repository
root and cannot pass from an unverified organization (§1). `plugin/` is a different
folder, so it is a submission of its own:

1. **Validate without committing to anything**: *Submit new → Plugin bundle*, paste
   `https://github.com/faustojdb/ResearchMatch/tree/main/plugin` as the repository (the
   portal fills in the path and the branch), then **Validate**. Nothing is submitted until
   you choose to. Checked on 2026-12-23 at `cf4113b`: passed, no blocking finding and no
   hold, four warnings about listing-only fields in `plugin.json`; the name check passed
   with the old submission still in place.
2. **Withdraw** the old root submission (its Settings tab) when the new one is in.
   Withdrawing closes any open appeal.
3. **Listing details** are read from `plugin/.claude-plugin/plugin.json` and
   `plugin/README.md`.
4. **Data handling** — honest answers for the hosted plugin:
   - Reads/stores personal data? **Yes**: a SHA-256 hash of the email of the Google account
     the user signs in with, a pseudonym, and the research descriptions the user chooses to
     submit. Stored on our server, in Google Cloud Firestore (us-central1).
   - Sends data to services other than the declared connector? **The plugin itself: no** —
     it only talks to the Research Match server. The server calls OpenAlex (search terms
     only) and the GitHub API (public repository search/metadata), and Google for sign-in.
   - Retention: as long as the account exists; deletion on request (PRIVACY_POLICY.md).
   - Intended for under-18s? **No.**
5. **Compliance**: contact email, the acknowledgements.
6. **Test account for reviewers**: none to hand out — a reviewer signs in with any Google
   account and gets an empty Research Match account. Say so in the notes field.

## 5. Listing copy

**One-liner** — the `description` in `plugin/.claude-plugin/plugin.json`:

> Find complementary research collaborators while protecting unpublished work: literature-grounded originality scoring (OpenAlex), bilateral matching, consent-based reveals, git-verifiable contracts. Hosted service, sign in with Google.

**Three working example prompts:**

1. *"Search Research Match for anyone working on quantum error correction."* → `cold_search`.
2. *"Register me on Research Match and help me submit my work on federated learning for healthcare."* → `register` → `analyze_work` → `submit_commit`.
3. *"Analyze https://github.com/owner/repo with Research Match and estimate its originality."* → `deep_search` with `include_scoring=true`.

## 6. After submission, and the local plugin

- Raise the version on every release in all the places `tests/test_packaging.py` lists
  (`pyproject.toml`, `uv.lock`, `manifest.json`, both `plugin.json` files,
  `marketplace.json`, `SERVER_VERSION`, the README example) and redeploy the server:
  the listed plugin is only as current as the server behind its URL.
- The hosted plugin works wherever Claude can reach a remote connector: Claude Code,
  Cowork and claude.ai.
- The local plugin keeps working from this repository's own marketplace
  (`.claude-plugin/marketplace.json`), with no review involved:

  ```bash
  claude plugin install research-match --marketplace faustojdb/ResearchMatch
  ```

  Both plugins are named `research-match`. Installing both at once gives two servers with
  the same tool names; install one or the other.
