# Roadmap

Research Match is a two-sided network. Code alone cannot make it useful — it needs
real, honest research descriptions from real researchers. This document explains why
registering is a genuine contribution (not just "signing up"), and what happens next
as real usage grows. Stages are triggered by real signals, not calendar dates.

## Why registering your project matters — concretely, not as a slogan

When you run `register` + `submit_commit`, you are not just creating an account. You
are writing a row into `research_commits` with your domain, subdomain, problem,
hypothesis, theoretical framework, and declared demonstrations (see `SubmitCommitInput`
in `src/research_match_server.py`). That row does two specific things for *other*
people the moment it exists:

1. **It becomes matching inventory.** `find_collaborators` looks up candidates by
   querying `research_commits` in your domain (`_get_corpus_async` /
   `get_corpus_commits`). Right now, for almost every domain, that query returns
   nothing — there is no one to match with yet. Every real commit submitted is one
   more person the *next* researcher in that field can actually be matched against.
2. **It becomes novelty reference material.** Originality scoring grounds novelty
   against real published literature via OpenAlex (see `src/openalex_client.py`), but
   it *also* compares against other registered commits in the same domain
   (`_build_novelty_context`). A thin corpus means everyone's "how novel is this
   compared to the community" signal is weak. A real corpus makes that signal mean
   something.

**Important honesty note:** value today is asymmetric. The OpenAlex-grounded novelty
score for *your own* submission is real and useful from the moment you submit it,
independent of anyone else — that part doesn't need a network effect. What *does* need
real registrations is `find_collaborators` and the peer-comparison half of scoring.
Don't submit a placeholder to "help the corpus" — a fake or padded commit pollutes the
exact signal this depends on. The honesty-rated reputation system exists precisely to
make truthful, modest self-assessment the winning strategy over inflation.

## Roadmap stages (trigger-based, not dated)

### Stage 0 — Today (v3.4.0): local-first, single-player value
**Status: shipped.** `deep_search` and `submit_commit` work with zero other
registered users — novelty is grounded in real literature via OpenAlex, and the
result is honest even with an empty local corpus (a neutral, clearly-labelled score
instead of a fabricated number). This is deliberate: the product must give you a
reason to try it before it can ask you to seed it.

### Stage 1 — First real cohort
**Trigger:** a handful of genuine (non-test) commits registered across a few domains.
**Unlocks:** `find_collaborators` starts returning real candidates instead of empty
results; intra-corpus novelty grounding activates alongside OpenAlex.
**Engineering debt paid in 3.4.0 — peer matches:** the matching-gain formula
(`_calculate_gain`, `src/research_match_server.py`) computes gain from the *positive
difference* between two profiles' scores (`max(0, their_score - my_score)`), so two
researchers with **equally strong, similar profiles** produce near-zero gain on both
sides. Until 3.3.0 the semaphore (`_calculate_semaphore`) read that as low mutual benefit
and fell through to RED. Since 3.4.0 the semaphore also receives the strength both
researchers *share* on each axis (the lower of the two scores) and, only when no
complementarity rule fires, applies two peer rules: both ≥ `PEER_GREEN_FLOOR` (70) on OT
and OFC → GREEN "par fuerte"; both ≥ `PEER_YELLOW_FLOOR` (60) on both axes, or a shared
axis ≥ 70 with the other ≥ `PEER_WEAK_AXIS_FLOOR` (45) → YELLOW "par sólido". Similar
*and* weak pairs stay RED, and commits with no scores (defaulted to 50) never trigger the
peer rules. Ranking is still by complementarity; every match now reports the rule that
fired (`match_rule`). Covered by `tests/test_engines.py::TestMatchingSemaphore`. What is
still open: tuning the floors against the first real cohort — they were set by reasoning
about the solidity multipliers (a `speculative` commit caps near 60), not by data.
**Engineering debt paid after 3.5.0 — matching across domains:** candidates used to be
the commits whose `domain` was *the same string*, so "ML" never met "machine learning",
and neither met "deep learning" — in a corpus this thin, most people had no one to be
compared with. Now (`src/domains.py`, `MatchingEngine._candidate_pool`):
- The same field typed differently is the same field: case, separators, accents, plain
  plurals and a short list of unambiguous abbreviations (`DOMAIN_ALIASES`).
- A candidate from another field is admitted when the two domain names and the two
  problem statements add up to enough evidence (`CROSS_DOMAIN_BASE_FLOOR`). The domain
  name alone cannot decide: "computer science" and "political science" look close to the
  embedding model because of the shared word.
- Every match says which case it is (`domain_match`: `same` or `related`).

What is still open here:
- The floor comes from a small sample written by hand (30 + 24 pairs of domain names, 16
  commits), measured on all-MiniLM-L6-v2. Tune it against real commits.
- The model is English-only: "aprendizaje automático" does not meet "machine learning".
- Without the model (Jaccard fallback) only spelling variants and near-identical wording
  cross.
- The matcher compares against the latest commit of at most `MATCH_POOL_LIMIT` (300) other
  users, same-domain ones first. Past that size, related domains are searched in an
  arbitrary subset: it will need an index of domains instead of a scan.
- Novelty scoring (`_get_corpus_async`) still reads only commits with exactly the same
  domain string.

### Stage 2 — Search needs real ranking
**Trigger:** `cold_search` on common queries returns enough results that plain keyword
matching (`LIKE` over Firestore/SQLite) produces noisy or irrelevant results, or users
explicitly ask for better search.
**Unlocks:** recreate an Algolia application (the original one, `1TAPVC99Z1`, was
deleted for inactivity — see `SECURITY.md`) and re-index, using a **search-only** key
for the read path. Recreating it before there's a real corpus to index is pure
overhead with nothing to show for it, so this is deliberately gated on demand, not on
"getting around to it."

### Stage 3 — First real collaboration
**Trigger:** two real users form a team organically through `send_request` /
`respond_request` — not a staged test account.
**Unlocks/validates:** the full `reveal_request` → `team_license` → `export_contract`
→ `confirm_contract` → `connect_github` (bilateral repo escrow) chain has only ever
been exercised against a manually-created test/ghost user. The first real pair is the
actual end-to-end test. Treat any friction found here as high-priority — it's the core
promise of the "protect IP while collaborating" pitch.

### Stage 4 — Remote backend hardening
**Trigger (reached, December 2026):** Anthropic's directory stopped accepting plugins that
run a local server from organizations that are not Verified, so the listed plugin has to
be the hosted one (`plugin/`), and matching across researchers needs a shared server anyway.
**Done in 3.5.0:** OAuth 2.1 on the remote endpoint with sign-in delegated to Google;
identity taken from the access token of each request; the hosted server refuses to start
unauthenticated and refuses to read paths or clone repositories for a caller (see
`SECURITY.md`).
One embedding engine, and so at most one worker process and one copy of the model, is
shared by all sessions of a process; it used to be one per connected client.
**Still open before it carries real load:**
- The shared engine gives up on the worker for good after a failure (`_load_failed`), now
  for every session until the instance restarts: scores fall back to Jaccard and say so in
  `similarity_method`. Let it retry after a cool-down.
- Each session still opens its own Firestore client; share it the same way. Memory use
  under concurrent users has not been measured on Cloud Run.
- Sessions live in one instance's memory. With more than one instance a request can land
  where its session is unknown; run a single instance until the server is stateless.
- Rate-limit client registration; expire unused client records.
- Account deletion as a tool, instead of by email request.
- An independent review of `src/oauth_provider.py`.

### Stage 5 — Engineering debt, paid down as it starts hurting
No magic trigger number — these become worth doing when they cause visible pain
(latency, contributor friction), not before:
- Finish `SQLiteDataStore` implementing the `DataStore` ABC and delete the ~86
  duplicated dual-backend branches in `src/research_match_server.py`.
- Move Firestore/Algolia calls off the event loop (`asyncio.to_thread` or
  `firestore.AsyncClient`) so concurrent users on Cloud Run stop serializing behind
  each other's I/O.
- Split `research_match_server.py` into modules (engines / models / tools by domain).

## How to contribute right now

1. **Highest leverage, by far: register and submit one real Research Commit.** This
   is the one action that literally seeds the network — nothing else in this list
   works without it.
2. **Form a real collaboration if you find one worth pursuing.** You'd be the first
   real test of Stage 3's full chain — genuinely valuable even (especially) if
   something breaks.
3. **File an issue or PR** against any item above. The matching-gain fix in Stage 1 is
   a well-scoped, self-contained starting point if you want to contribute code.
