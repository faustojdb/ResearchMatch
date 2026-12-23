---
name: research-match
description: Research Match connects isolated researchers via literature-grounded originality scoring and bilateral matching. Use when users mention research matching, originality scoring, find collaborators, research collaboration, OT/OFC scores, bilateral matching, research privacy, or academic networking.
user-invocable: false
---

# Research Match — Literature-Grounded Research Collaboration

Research Match is a hosted service with 27 tools that connects isolated researchers through literature-grounded originality scoring, bilateral matching, GitHub App integration, and privacy-first collaboration.

## How this plugin connects

The tools live on the Research Match server, reached through the `research-match` connector. The first time a tool is used, the user signs in with Google; that Google account is their Research Match account, and the server keeps only a SHA-256 hash of its email address. If a tool answers "Not signed in", ask the user to reconnect the connector.

What follows from the server being remote:
- What the user submits (research commits, tickets, ratings) is stored on the server. Before submitting something from the user's files or the conversation, show them what will be sent.
- The server cannot see the user's files. Read local material yourself, in this session, if the user wants it used.
- `prepare_commit` accepts only `mode="validate"` and `mode="submit"` with `narrative_json`; it refuses `project_path` and `mode="extract"`.
- `register` takes no `email`: the account is the signed-in Google account.

## Core Concepts

### Originality Scoring (OT/OFC)
Every research commit is evaluated on two axes:
- **OT (Theoretical Originality)**: How novel are the hypotheses, interdisciplinary connections, and ad-hoc reasoning compared to real published literature and other registered work.
- **OFC (Formal-Computational Originality)**: How strong is the formal/computational demonstration — code, data, validation, technical sophistication (structured self-assessment).

Scores are 0-100%, with solidity multipliers applied based on evidence quality (theory, demos, ad-hoc).

### Bilateral Matching (Semaphore System)
When finding collaborators, each pair gets a semaphore:
- **GREEN**: High mutual gain — both researchers benefit significantly from collaboration — or a strong peer pair (both ≥ 70% on OT and OFC, similar profiles)
- **YELLOW**: Moderate or asymmetric gain — some complementary strengths exist — or a solid peer pair
- **RED**: Low gain and no shared strength — limited collaboration potential

The system uses a 7-rule calibration: four complementarity rules first (what each side gains from the other's strengths), then two peer rules for strong, similar profiles, then RED. Each match reports the rule that fired (`match_rule`).

### Privacy Model (Levels 1-4)
1. **Level 1**: Registration — only your pseudonym is visible to others (the server stores a SHA-256 hash of your email, never the address)
2. **Level 2**: Matching — originality scores visible to matches
3. **Level 3**: Reveals — bilateral consent to view commit content
4. **Level 4**: File sharing — only after mutual Level 3 consent

## Tool Groups & Flow

### Getting Started (signed in, no profile needed)
- `cold_search` — Search the global database for research projects

### Onboarding
- `register` — Create a researcher profile for the signed-in account (optional `pseudonym`, no `email`)
- `analyze_work` — Get the Research Commit template and the solidity guide
- `submit_commit` — Submit a research contribution for scoring
- `prepare_commit` — Structured proforma: validate and submit a narrative you prepared

### Discovery & Matching
- `find_collaborators` — Get ranked matches with semaphore indicators
- `send_request` — Send a collaboration request
- `inbox` — View pending requests
- `respond_request` — Accept or decline a collaboration request

### Profile & Reputation
- `my_profile` — View your profile and stats
- `rate_user` — Rate a collaborator (honesty, quality, effort)

### Team Collaboration (after matching)
- `needs_create` / `needs_list` / `needs_resolve` — Structured ticket system
- `reveal_request` / `reveal_respond` / `reveal_status` — Bilateral content reveals
- `team_license` — Automatic license computation
- `share_file` / `shared_files` — Metadata-only file registry (Level 4)
- `audit_log` — Immutable audit trail viewer
- `export_contract` / `confirm_contract` — Git-verifiable collaboration contracts

### GitHub Integration
- `connect_github` — Connect your GitHub account via GitHub App for bilateral repo access
- `disconnect_github` — Disconnect GitHub and revoke all repo access

### Analysis (stateless, no profile needed)
- `deep_search` — Analyze any public GitHub repository through the GitHub API (nothing is stored)

### Bug Reporting (no profile needed)
- `report_bug` — Report a bug or issue with Research Match

## Slash Commands
Users can also use these slash commands for guided workflows (plugin commands are
namespaced, so they are typed as `/research-match:<command>`):
- `/research-match:rm-search [query]` — Search for research projects
- `/research-match:rm-start [pseudonym]` — Register and submit first commit
- `/research-match:rm-match` — Find collaborators and manage requests
- `/research-match:rm-profile` — View profile and rate collaborators
- `/research-match:rm-team [team ID]` — Full team management hub
- `/research-match:rm-analyze [GitHub URL]` — Deep analysis and proforma

## When to Use Research Match
Activate this skill when users:
- Want to find research collaborators in any field
- Ask about originality or novelty scoring of research
- Need to evaluate if their work is original
- Want privacy-preserving research collaboration
- Mention OT, OFC, bilateral matching, or research semaphores
- Want to analyze a GitHub repository for research value
- Need to create collaboration contracts or licenses
