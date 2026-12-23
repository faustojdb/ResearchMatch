"""
Offline tests for matching across domains.

`find_collaborators` used to compare a researcher only with commits whose ``domain`` was
exactly the same string, so "ML" never met "machine learning" and "deep learning" never met
either. What is covered here:

- ``src/domains.py``: the same field typed differently is recognised as the same field;
- the worker's ``scores`` operation and ``EmbeddingEngine.similarities`` (one request for a
  whole list, positions kept);
- ``MatchingEngine``: a candidate from another domain is admitted only when the domain
  names and the problem statements add up to enough evidence, and says so;
- candidate selection on SQLite and through a DataStore: latest commit per user, the whole
  pool scored in two requests, user profiles read only for the matches returned.

Similarities come from a table, so each case states the numbers it stands on. The numbers
quoted as "measured" were taken from all-MiniLM-L6-v2 on 2026-12-23 (see the comment on
CROSS_DOMAIN_BASE_FLOOR); the model itself is never loaded here.

Run standalone with:
    pytest tests/test_domain_matching.py -q
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

import src.research_match_server as server
from src.domains import canonical_domain, domain_key, same_domain
from src.research_match_server import (
    CROSS_DOMAIN_BASE_FLOOR,
    EmbeddingEngine,
    EmbeddingsWarmingUp,
    MatchingEngine,
    init_database,
)

WORKER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "embedding_worker.py")


# =====================================================================
# Domain names
# =====================================================================

class TestDomainNames:
    @pytest.mark.parametrize("a, b", [
        ("machine learning", "Machine Learning"),
        ("machine learning", "  machine   learning "),
        ("machine learning", "machine_learning"),
        ("machine learning", "machine-learning"),
        ("machine learning", "ML"),
        ("NLP", "Natural Language Processing"),
        ("AI safety", "artificial intelligence safety"),
        ("databases", "Database"),
        ("large language models", "LLMs"),
        ("technologies", "technology"),
        ("statistics", "stats"),
        ("Planeamiento urbano", "planeamiento  urbáno"),
        ("signals & systems", "signals and systems"),
        ("C++", "c++"),
    ])
    def test_the_same_field_typed_differently(self, a, b):
        assert same_domain(a, b)
        assert same_domain(b, a)

    @pytest.mark.parametrize("a, b", [
        ("machine learning", "deep learning"),
        ("computer science", "political science"),
        ("physics", "physical education"),
        ("analysis", "analyses of variance"),
        ("C++", "C#"),
        ("c", "c++"),
    ])
    def test_different_fields_stay_different(self, a, b):
        assert not same_domain(a, b)

    @pytest.mark.parametrize("empty", [None, "", "   ", "---", "_"])
    def test_an_empty_name_matches_nothing(self, empty):
        assert domain_key(empty) == ""
        assert not same_domain(empty, empty)
        assert not same_domain(empty, "machine learning")

    def test_canonical_name_spells_out_abbreviations_and_keeps_plurals(self):
        assert canonical_domain("ML/AI") == "machine learning artificial intelligence"
        assert canonical_domain("Distributed_Systems") == "distributed systems"
        # The key folds plurals; the text handed to the model does not.
        assert domain_key("Distributed Systems") == "distributed system"

    def test_ambiguous_abbreviations_are_left_alone(self):
        for word in ("os", "pl", "db", "ir", "qc"):
            assert canonical_domain(word) == word


# =====================================================================
# One request for a whole list
# =====================================================================

class TestScores:
    def test_worker_scores_keeps_positions(self):
        proc = subprocess.Popen(
            [sys.executable, WORKER, "__test__"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        requests = [
            {"id": 1, "op": "scores", "query": "graph neural networks",
             "candidates": ["graph neural networks", "", "medieval poetry archive", None]},
            {"id": 2, "op": "scores", "query": "", "candidates": ["anything"]},
            {"id": 3, "op": "scores", "query": "anything", "candidates": []},
            {"id": 4, "op": "shutdown"},
        ]
        out, err = proc.communicate("\n".join(json.dumps(r) for r in requests) + "\n", timeout=60)
        replies = [json.loads(line) for line in out.splitlines() if line.strip()]
        assert proc.returncode == 0, err
        first = replies[0]["values"]
        assert first[0] == pytest.approx(1.0) and first[1] == 0.0 and 0.0 <= first[2] < 1.0 and first[3] == 0.0
        assert replies[1]["values"] == [0.0]
        assert replies[2]["values"] == []

    def test_engine_similarities_through_the_worker(self):
        eng = EmbeddingEngine(model_name="__test__", ready_timeout=60, request_timeout=30, idle_seconds=0)
        try:
            values = eng.similarities("sparse online autoencoder",
                                      ["sparse online autoencoder", "", "medieval poetry archive"])
            assert values[0] == pytest.approx(1.0)
            assert values[1] == 0.0
            assert 0.0 <= values[2] < 1.0
            assert eng.method == "test-hash"
            # Agrees with the one-pair call.
            assert values[2] == pytest.approx(
                eng.similarity("sparse online autoencoder", "medieval poetry archive"))
            assert eng.similarities("", ["x"]) == [0.0]
            assert eng.similarities("x", []) == []
            assert eng.similarities("x", ["", ""]) == [0.0, 0.0]
        finally:
            eng.close()

    def test_engine_similarities_fall_back_to_jaccard(self):
        eng = EmbeddingEngine()
        eng._load_failed = True
        values = eng.similarities("deep learning", ["machine learning", "", "deep learning"])
        assert values == [pytest.approx(1 / 3), 0.0, pytest.approx(1.0)]
        assert eng._proc is None, "the fallback must not start a worker"

    def test_engine_similarities_report_warming_up(self, monkeypatch):
        monkeypatch.setenv("RESEARCH_MATCH_EMBEDDING_SLOW_SECONDS", "3")
        eng = EmbeddingEngine(model_name="__slow__", ready_timeout=60, call_wait=0.2, idle_seconds=0)
        try:
            with pytest.raises(EmbeddingsWarmingUp):
                eng.similarities("anomaly detection", ["anomaly detection in streams"])
            assert eng._load_failed is False
        finally:
            eng.close()


# =====================================================================
# Helpers for the matching engine
# =====================================================================

class TableEmbeddings:
    """Similarities read from a table of unordered pairs; 0.0 for any pair not listed."""

    def __init__(self, table=None):
        self.table = {frozenset(pair): value for pair, value in (table or {}).items()}
        self.batch_calls = []
        self.single_calls = []

    def _value(self, a, b):
        if not a or not b:
            return 0.0
        return 1.0 if a == b else self.table.get(frozenset((a, b)), 0.0)

    def similarity(self, a, b):
        self.single_calls.append((a, b))
        return self._value(a, b)

    def similarities(self, query, candidates):
        self.batch_calls.append((query, list(candidates)))
        return [self._value(query, c) for c in candidates]


P_ANOMALY = "Detecting anomalies in multivariate sensor streams without labelled failures."
P_CHANGEPOINT = "Sequential change-point detection for high-dimensional time series."
P_COMPILER = "Proving that an optimizing compiler pass preserves program semantics."
P_COALITIONS = "How electoral systems shape coalition formation in parliaments."
P_ZONING = "How zoning rules limit housing density near transit stations."
P_HOUSING = "Effect of land-use regulation on housing supply and prices."


def _commit(uid, domain, problem=P_ANOMALY, ot=40.0, ofc=80.0, **extra):
    row = {"user_id": uid, "pseudonym": f"p-{uid}", "domain": domain, "subdomain": "",
           "problem": problem, "ot_score": ot, "ofc_score": ofc, "overall_solidity": "functional"}
    row.update(extra)
    return row


ME = _commit("me", "machine learning", ot=80.0, ofc=40.0)


# =====================================================================
# _calculate_match: who is admitted
# =====================================================================

class TestWhoIsAdmitted:
    def _match(self, candidate, table=None, me=ME):
        return MatchingEngine(db=None, embeddings=TableEmbeddings(table))._calculate_match(me, candidate)

    def test_same_domain_is_admitted_whatever_the_problem(self):
        m = self._match(_commit("b", "machine learning", problem=P_COALITIONS))
        assert m is not None
        assert m["domain_match"] == "same" and m["domain_similarity"] == 100.0
        assert m["base_similarity"] == 40.0

    @pytest.mark.parametrize("typed", ["ML", "Machine Learning", "machine_learning", "machine-learning "])
    def test_spelling_variants_count_as_the_same_domain(self, typed):
        m = self._match(_commit("b", typed, problem=P_COALITIONS))
        assert m is not None and m["domain_match"] == "same" and m["base_similarity"] == 40.0
        assert m["candidate_domain"] == typed, "the candidate's own wording is what gets shown"

    def test_a_plural_is_the_same_domain_even_when_the_model_sees_two_texts(self):
        """Sameness comes from the key, not from the model scoring the two spellings."""
        me = _commit("me", "Databases")
        m = self._match(_commit("b", "database", problem=P_COALITIONS), me=me)   # table: 0.0 for any pair
        assert m is not None and m["domain_match"] == "same" and m["base_similarity"] == 40.0

    def test_related_domain_with_a_related_problem_is_admitted(self):
        # Measured: "machine learning" / "statistics" 0.40, these two problems 0.39 -> 27.7.
        m = self._match(_commit("b", "statistics", problem=P_CHANGEPOINT), {
            ("machine learning", "statistics"): 0.40, (P_ANOMALY, P_CHANGEPOINT): 0.39})
        assert m is not None
        assert m["domain_match"] == "related" and m["domain_similarity"] == 40.0
        assert m["base_similarity"] == pytest.approx(27.7)

    def test_a_shared_generic_word_is_not_enough(self):
        # Measured: "computer science" / "political science" 0.54, the problems 0.04 -> 22.8.
        me = _commit("me", "computer science", problem=P_COMPILER)
        assert self._match(_commit("b", "political science", problem=P_COALITIONS), {
            ("computer science", "political science"): 0.54, (P_COMPILER, P_COALITIONS): 0.04}, me=me) is None

    def test_close_problems_carry_a_weakly_related_domain(self):
        # Measured: "urban planning" / "economics" 0.34, the problems 0.52 -> 29.2.
        me = _commit("me", "urban planning", problem=P_ZONING)
        m = self._match(_commit("b", "economics", problem=P_HOUSING), {
            ("urban planning", "economics"): 0.34, (P_ZONING, P_HOUSING): 0.52}, me=me)
        assert m is not None and m["domain_match"] == "related"
        assert m["base_similarity"] == pytest.approx(29.2)

    def test_unrelated_domain_is_refused(self):
        assert self._match(_commit("b", "medieval history", problem=P_COALITIONS), {
            ("machine learning", "medieval history"): 0.23, (P_ANOMALY, P_COALITIONS): 0.05}) is None

    def test_the_floor_is_the_boundary(self):
        def base(domain_sim):
            return self._match(_commit("b", "statistics", problem=""), {
                ("machine learning", "statistics"): domain_sim})
        just_under = (CROSS_DOMAIN_BASE_FLOOR - 0.4) / 40.0
        just_over = (CROSS_DOMAIN_BASE_FLOOR + 0.4) / 40.0
        assert base(just_under) is None
        assert base(just_over) is not None

    def test_a_shared_subdomain_counts_however_it_is_typed(self):
        me = _commit("me", "physics", subdomain="Optimal Transport")
        m = self._match(_commit("b", "mathematics", problem=P_COALITIONS, subdomain="optimal_transport"), me=me)
        assert m is not None and m["domain_match"] == "related"
        assert m["base_similarity"] == 30.0

    def test_without_the_model_only_near_identical_wording_crosses(self):
        """Jaccard fallback: related fields rarely reach the floor; spelling variants still do."""
        eng = EmbeddingEngine()
        eng._load_failed = True
        matcher = MatchingEngine(db=None, embeddings=eng)
        assert matcher._calculate_match(ME, _commit("b", "deep learning", problem=P_CHANGEPOINT)) is None
        assert matcher._calculate_match(ME, _commit("b", "ML", problem=P_CHANGEPOINT)) is not None


# =====================================================================
# find_matches on SQLite
# =====================================================================

def _add(db, uid, domain, problem=P_ANOMALY, ot=40.0, ofc=80.0, version=1, created="2026-01-01 00:00:00"):
    if not db.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone():
        db.execute("INSERT INTO users (id, pseudonym, email_hash) VALUES (?, ?, ?)", (uid, f"p-{uid}", f"h-{uid}"))
    db.execute(
        "INSERT INTO research_commits (id, user_id, version, created_at, domain, problem, content_hash,"
        " ot_score, ofc_score, overall_solidity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'functional')",
        (f"{uid}-v{version}", uid, version, created, domain, problem, f"hash-{uid}-{version}", ot, ofc))
    db.commit()


@pytest.fixture
def db():
    conn = init_database(":memory:")
    try:
        yield conn
    finally:
        conn.close()


def _find(db, table=None, user="me", limit=10):
    embeddings = TableEmbeddings(table)
    matcher = MatchingEngine(db=db, embeddings=embeddings)
    return asyncio.run(matcher.find_matches(user, limit)), embeddings


class TestFindMatchesSqlite:
    def test_crosses_spelling_variants_and_related_domains(self, db):
        _add(db, "me", "ML", ot=80.0, ofc=40.0)
        _add(db, "same", "ML")
        _add(db, "variant", "Machine Learning")
        _add(db, "related", "statistics", problem=P_CHANGEPOINT)
        _add(db, "generic", "learning sciences", problem=P_COALITIONS)
        _add(db, "unrelated", "medieval history", problem=P_COALITIONS)
        matches, _ = _find(db, {
            ("machine learning", "statistics"): 0.40, (P_ANOMALY, P_CHANGEPOINT): 0.39,
            ("machine learning", "learning sciences"): 0.39, (P_ANOMALY, P_COALITIONS): 0.05,
            ("machine learning", "medieval history"): 0.23,
        })
        found = {m["candidate_user_id"]: m["domain_match"] for m in matches}
        assert found == {"same": "same", "variant": "same", "related": "related"}

    def test_before_this_change_only_the_exact_string_matched(self, db):
        """The case that motivated the change, end to end."""
        _add(db, "me", "ML", ot=80.0, ofc=40.0)
        _add(db, "other", "machine learning")
        matches, _ = _find(db)
        assert [m["candidate_user_id"] for m in matches] == ["other"]
        assert matches[0]["candidate_pseudonym"] == "p-other"

    def test_only_the_latest_commit_of_each_user_counts(self, db):
        _add(db, "me", "machine learning", ot=80.0, ofc=40.0)
        _add(db, "moved", "machine learning", version=1)
        _add(db, "moved", "medieval history", problem=P_COALITIONS, version=2)
        _add(db, "arrived", "medieval history", problem=P_COALITIONS, version=1)
        _add(db, "arrived", "machine learning", version=2)
        matches, _ = _find(db)
        assert [m["candidate_user_id"] for m in matches] == ["arrived"]

    def test_my_own_latest_commit_decides_my_domain(self, db):
        _add(db, "me", "medieval history", problem=P_COALITIONS, version=1)
        _add(db, "me", "machine learning", version=2, ot=80.0, ofc=40.0)
        _add(db, "historian", "medieval history", problem=P_COALITIONS)
        _add(db, "learner", "machine learning")
        matches, _ = _find(db)
        assert [m["candidate_user_id"] for m in matches] == ["learner"]

    def test_never_matches_me_with_myself_and_needs_a_commit(self, db):
        _add(db, "me", "machine learning")
        assert _find(db)[0] == []
        db.execute("INSERT INTO users (id, pseudonym, email_hash) VALUES ('new', 'p-new', 'h-new')")
        db.commit()
        assert _find(db, user="new")[0] == []

    def test_the_whole_pool_is_scored_in_two_requests(self, db):
        _add(db, "me", "machine learning", ot=80.0, ofc=40.0)
        for i in range(6):
            _add(db, f"s{i}", "statistics", problem=P_CHANGEPOINT)
            _add(db, f"h{i}", "medieval history", problem=P_COALITIONS)
            _add(db, f"m{i}", "ML")
        _, embeddings = _find(db, {("machine learning", "statistics"): 0.40, (P_ANOMALY, P_CHANGEPOINT): 0.39})
        assert embeddings.single_calls == []
        assert len(embeddings.batch_calls) == 2
        domains_query, domain_names = embeddings.batch_calls[0]
        assert domains_query == "machine learning"
        assert sorted(domain_names) == ["medieval history", "statistics"], "each other domain once; mine never"
        problems_query, problems = embeddings.batch_calls[1]
        assert problems_query == P_ANOMALY and len(problems) == 18

    def test_same_domain_comes_first_when_the_pool_is_cut(self, db, monkeypatch):
        monkeypatch.setattr(server, "MATCH_POOL_LIMIT", 2)
        _add(db, "me", "machine learning", ot=80.0, ofc=40.0)
        _add(db, "old-same", "machine learning", created="2025-01-01 00:00:00")
        for i in range(5):
            _add(db, f"new-other{i}", "statistics", problem=P_CHANGEPOINT, created=f"2026-06-0{i + 1} 00:00:00")
        matches, embeddings = _find(db, {("machine learning", "statistics"): 0.40, (P_ANOMALY, P_CHANGEPOINT): 0.39})
        assert len(embeddings.batch_calls[1][1]) == 2, "the pool was cut to the limit"
        assert "old-same" in [m["candidate_user_id"] for m in matches]

    def test_between_equally_complementary_candidates_the_closer_field_is_first(self, db):
        _add(db, "me", "machine learning", ot=80.0, ofc=40.0)
        _add(db, "related", "statistics", problem=P_CHANGEPOINT)
        _add(db, "same", "machine learning", problem=P_CHANGEPOINT)
        matches, _ = _find(db, {("machine learning", "statistics"): 0.40, (P_ANOMALY, P_CHANGEPOINT): 0.39})
        assert [m["candidate_user_id"] for m in matches] == ["same", "related"]
        assert matches[0]["complementarity_score"] == matches[1]["complementarity_score"]


# =====================================================================
# find_matches through a DataStore (the hosted server's path)
# =====================================================================

class FakeStore:
    """The four DataStore methods the matcher uses, over plain dicts."""

    def __init__(self, commits):
        self.commits = commits                    # latest commit per user
        self.user_reads = []

    async def get_latest_commit_by_user(self, user_id):
        return next((dict(c) for c in self.commits if c["user_id"] == user_id), None)

    async def find_candidate_commits_in_domain(self, exclude_user_id, domain):
        """Exact string, with the user's profile joined: what the Firestore store does."""
        return [dict(c, pseudonym=f"p-{c['user_id']}", reputation_score=100.0) for c in self.commits
                if c["domain"] == domain and c["user_id"] != exclude_user_id]

    async def find_latest_commits(self, exclude_user_id, limit):
        bare = [{k: v for k, v in c.items() if k != "pseudonym"} for c in self.commits
                if c["user_id"] != exclude_user_id]
        return bare[:limit]

    async def get_user_by_id(self, user_id):
        self.user_reads.append(user_id)
        return {"id": user_id, "pseudonym": f"p-{user_id}", "reputation_score": 87.5,
                "total_ratings_received": 4, "avg_honesty": 4.5}


class TestFindMatchesDataStore:
    TABLE = {("machine learning", "statistics"): 0.40, (P_ANOMALY, P_CHANGEPOINT): 0.39,
             ("machine learning", "medieval history"): 0.23, (P_ANOMALY, P_COALITIONS): 0.05}

    def _run(self, commits, limit=10):
        store = FakeStore(commits)
        matcher = MatchingEngine(db=None, embeddings=TableEmbeddings(self.TABLE), datastore=store)
        return asyncio.run(matcher.find_matches("me", limit)), store

    def test_crosses_domains_and_reads_profiles_only_for_what_it_returns(self):
        commits = [_commit("me", "ML", ot=80.0, ofc=40.0),
                   _commit("exact", "ML"),
                   _commit("variant", "Machine Learning"),
                   _commit("related", "statistics", problem=P_CHANGEPOINT)]
        commits += [_commit(f"far{i}", "medieval history", problem=P_COALITIONS) for i in range(20)]
        matches, store = self._run(commits)
        found = {m["candidate_user_id"]: m for m in matches}
        assert {uid: m["domain_match"] for uid, m in found.items()} == {
            "exact": "same", "variant": "same", "related": "related"}
        # "exact" came from the domain query already joined; the other two were read once each.
        assert sorted(store.user_reads) == ["related", "variant"]
        assert found["related"]["candidate_pseudonym"] == "p-related"
        assert found["related"]["candidate_reputation"] == 87.5
        assert found["related"]["candidate_total_ratings"] == 4
        assert found["exact"]["candidate_reputation"] == 100.0

    def test_a_user_in_both_queries_is_one_candidate(self):
        matches, _ = self._run([_commit("me", "ML", ot=80.0, ofc=40.0), _commit("exact", "ML")])
        assert [m["candidate_user_id"] for m in matches] == ["exact"]

    def test_profiles_are_not_read_beyond_the_limit(self):
        commits = [_commit("me", "ML", ot=80.0, ofc=40.0)]
        commits += [_commit(f"v{i}", "Machine Learning") for i in range(8)]
        matches, store = self._run(commits, limit=3)
        assert len(matches) == 3 and len(store.user_reads) == 3
