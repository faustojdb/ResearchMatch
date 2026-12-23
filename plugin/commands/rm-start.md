---
name: rm-start
description: Get started with Research Match — register a pseudonymous profile and submit your first Research Commit for literature-grounded originality scoring. Use for onboarding new researchers.
argument-hint: "[optional pseudonym]"
disable-model-invocation: true
---

# Research Match — Onboarding

Walk the user through registration and their first Research Commit. Use the exact
field names below — every tool rejects unknown fields.

## Before you start: the connector must be signed in

Research Match is a hosted service. The first time a tool is used, Claude asks the user to
connect the `research-match` connector and sign in with Google. That Google account *is*
the Research Match account. If a tool answers "Not signed in", ask the user to reconnect
the connector; do not try to work around it.

Tell the user once, plainly: what they submit is stored on the Research Match server (only
a SHA-256 hash of their email is kept, never the address), and other researchers see only
their pseudonym and scores until they approve a reveal.

## Step 1: Register

`research_match_register` takes one optional field:
- `pseudonym` (optional) — use `$ARGUMENTS` if provided; otherwise ask, or let the server
  generate one.

Do **not** send `email`: the account is the Google account the user signed in with, and
the server refuses any other address. Do not send a name, research area, keywords or any
other field. Registration is idempotent: calling it again returns the existing profile.

## Step 2: Get the Research Commit template

Call `research_match_analyze_work` (no parameters). It returns the template and the
solidity guide. Explain the solidity levels briefly: `proven`, `functional`,
`speculative`, `adhoc`, `cherry_picked`. Coach the user to declare them honestly —
collaborators rate honesty later and it carries the highest weight in reputation.

## Step 3: Fill the commit together

Required fields: `domain` (e.g. "machine learning") and `problem` (at least 10 characters).

Optional fields that improve the score: `subdomain`, `hypothesis`, `theoretical_framework`,
`demonstrations_summary`, `demo_types` (math, code, data, proof_assistant, simulation),
`code_languages`, `adhoc_summary`, `adhoc_connections`, `cherry_picking`,
`solidity_levels` (per component) or `overall_solidity`, `git_repo_url`, `git_commit_hash`.

Where the facts come from:
- **Work in a local folder**: the server cannot see the user's files. If you can read the
  project in this session, read it yourself and propose the fields; otherwise ask the user
  to describe the work. Before submitting, show the user exactly what will be sent — it
  leaves their machine.
- **A public GitHub repository**: call `research_match_deep_search` with `repo_url` to
  collect its facts (languages, structure, README), then fill the fields from them.

Never call `research_match_prepare_commit` with `project_path` or `mode="extract"`: the
hosted server refuses both.

## Step 4: Submit and explain the result

Call `research_match_submit_commit`. Present:
- **OT** (Theoretical Originality) — novelty grounded in real published literature via
  OpenAlex, plus comparison with other registered work.
- **OFC** (Formal-Computational Originality) — strength of the declared demonstrations.
  This axis is self-declared, not verified.
- Solidity and the scoring metadata (`novelty_grounding`, `reference_works`). If the
  result is a neutral "unscored" value, explain that no reference literature was found
  (niche topic) rather than inventing a number.
- If the answer is `warming_up`, nothing was saved: wait the number of seconds it gives
  and call the same tool again.

## Step 5: Next steps

Tell them: "You're registered. Use `/research-match:rm-match` to find collaborators, or
`/research-match:rm-profile` to review your profile." `research_match_my_profile` needs
no parameters.
