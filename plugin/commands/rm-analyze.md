---
name: rm-analyze
description: Analyze a public GitHub repository (metadata, stack, optional originality estimate) or turn a project into a structured Research Commit with the proforma workflow.
argument-hint: "[GitHub URL | validate | submit]"
disable-model-invocation: true
---

# Research Match — Deep Analysis & Proforma

## Option A: Deep repository analysis

If `$ARGUMENTS` looks like a GitHub URL (`https://github.com/owner/repo`):

1. Call `research_match_deep_search` with:
   - `repo_url`: the URL (GitHub only; other hosts are rejected)
   - `include_scoring`: true if the user wants an originality estimate
   - Leave `include_mcp_analysis` and `include_comparison` alone — they are reserved
     flags with no effect in the current release. Do not promise MCP-gap or comparison output.
2. Present what the tool actually returns: repository metadata (stars, forks, license,
   topics), language/LOC breakdown, recent commits, top-level file tree, README preview,
   dependency files and, if requested, the OT/OFC estimate with its OpenAlex reference works.
3. Nothing is stored — the analysis is stateless and uses the GitHub API (no clone).

## Option B: Prepare a Research Commit (proforma)

If `$ARGUMENTS` is `validate` or `submit`, or the user wants to turn a project into a
Research Commit:

1. **Gather the facts yourself.** The hosted server cannot read a folder and does not
   clone repositories, so `research_match_prepare_commit` refuses `project_path` and
   `mode="extract"`. Instead:
   - public GitHub repository → Option A above;
   - local project → read its files in this session if you can, or ask the user.
2. **Write the narrative** with the user: domain, subdomain, problem, hypothesis,
   theoretical_framework, demonstrations_summary, adhoc_summary, adhoc_connections,
   cherry_picking and a `solidity_assessment` with reasoning for each level. Show it to
   the user before sending anything: it leaves their machine.
3. **validate** — call `research_match_prepare_commit` with `mode="validate"` and
   `narrative_json` (the narrative as a JSON string). Show blocking errors and warnings.
4. **submit** — call it with `mode="submit"` and the same `narrative_json`. There is no
   `user_id` parameter: the account is the Google account signed in on the connector, and
   the user must have registered (`/research-match:rm-start`) first. Show the resulting scores.

## Tips
- Validate before you submit.
- Solidity values must be one of: proven, functional, speculative, adhoc, cherry_picked.
- Machine extraction from a local folder exists only in the self-hosted, local version of
  Research Match (see the project's README).
