# Research Match (hosted plugin)

Find complementary research collaborators while protecting unpublished work:
literature-grounded originality scoring, bilateral matching, consent-based reveals and
git-verifiable collaboration contracts.

This folder is the plugin listed in Anthropic's directory. It contains no code: a skill,
six slash commands and a connector to the hosted Research Match server.

## What it connects to

| | |
|---|---|
| Server | `https://research-match-77626397872.us-central1.run.app/mcp` |
| Sign-in | OAuth 2.1; you sign in with Google the first time a tool is used |
| Source | The server's code is in this repository, under `src/` |

## What the server stores

- A SHA-256 hash of the email address of the Google account you sign in with. The address
  itself is shown once on the sign-in page and is not stored.
- Your pseudonym and whatever you submit: research commits, collaboration requests, team
  tickets, ratings and contract records.
- Other researchers see your pseudonym and scores. They see the content of a research
  commit only after you approve a reveal for them.

The server cannot read files on your computer. Anything sent to it is sent by Claude in a
tool call you can inspect and approve. Full details: the Privacy Policy in the repository
root.

## Commands

| Command | Purpose |
|---------|---------|
| `/research-match:rm-search <query>` | Search registered research and public GitHub repositories |
| `/research-match:rm-start [pseudonym]` | Register and submit a first Research Commit |
| `/research-match:rm-analyze <GitHub URL>` | Analyze a public repository, or validate and submit a proforma |
| `/research-match:rm-match` | Find collaborators, send and answer requests |
| `/research-match:rm-profile` | Profile, inbox, rate collaborators |
| `/research-match:rm-team <team ID>` | Tickets, reveals, license, files, audit log, contracts |

## Prefer to keep everything on your own machine?

The repository root is a second, self-hosted plugin: the same server run locally over
stdio with a private SQLite database, no account and no network storage. It can also read
a local project folder to prepare a commit, which the hosted server cannot. It matches you
only against researchers in that same local database. See the README in the repository root.
