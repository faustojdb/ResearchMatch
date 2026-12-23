"""
Offline tests for what `submit_commit` and `my_profile` say about the literature a commit's
novelty was compared with, and for what is stored with the commit.

The case that matters: the literature service is down when a commit is submitted. The
commit is still scored and saved (with a neutral novelty), so the answer has to say so.

No network and no model: the literature client and the embedding engine are stand-ins; the
database is a real SQLite file created by `init_database`.

Run standalone with:
    pytest tests/test_commit_novelty_report.py -q
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

import src.research_match_server as server
from src.research_match_server import (
    OriginalityEvaluator,
    ReputationEngine,
    SubmitCommitInput,
    _novelty_report,
    init_database,
)

ME = "hash-of-me"


class _Literature:
    """Stands in for OpenAlexClient: returns `works` published works, or none (as when
    the service answers 503, which the real client turns into an empty list)."""

    def __init__(self, works: int):
        self.works = works
        self.queries = []

    def search_works(self, query, limit=15):
        self.queries.append(query)
        return [{"title": f"Published work {i}", "abstract": "sparse autoencoders for features"}
                for i in range(self.works)]


class _Embeddings:
    method = "sentence-transformers"

    def rank_similarity(self, query, candidates):
        return {"max": 0.4, "avg": 0.3, "n": len(candidates)}


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_oauth_provider", None)
    monkeypatch.setattr(server, "_session_user_map", {})
    connection = init_database(str(tmp_path / "rm.db"))
    connection.execute("INSERT INTO users (id, pseudonym, email_hash) VALUES ('me', 'p-me', ?)", (ME,))
    connection.execute("INSERT INTO users (id, pseudonym, email_hash) VALUES ('other', 'p-other', 'h-other')")
    connection.commit()
    yield connection
    connection.close()


def _ctx(db, works: int):
    evaluator = OriginalityEvaluator(db=db, embeddings=_Embeddings(), literature=_Literature(works))
    return SimpleNamespace(request_context=SimpleNamespace(
        request=None, session=SimpleNamespace(id="s1"),
        lifespan_context={"db": db, "datastore": None, "user_email_hash": ME,
                          "evaluator": evaluator, "reputation": ReputationEngine(db=db)},
    ))


def _submit(db, works: int, **fields) -> dict:
    fields = {"domain": "machine learning", "problem": "sparse online autoencoders",
              "hypothesis": "sparsity makes features separable", **fields}
    params = SubmitCommitInput(**fields)
    return json.loads(asyncio.run(server.research_match_submit_commit(params, _ctx(db, works))))


def _profile(db) -> dict:
    return json.loads(asyncio.run(server.research_match_my_profile(_ctx(db, 0))))


def _stored(db, commit_id: str) -> dict:
    row = db.execute(
        "SELECT novelty_grounding, reference_works, similarity_method, scoring_version, ot_score "
        "FROM research_commits WHERE id = ?", (commit_id,)).fetchone()
    return dict(row)


def _other_commit(db, domain="machine learning"):
    db.execute(
        "INSERT INTO research_commits (id, user_id, version, domain, problem, content_hash) "
        "VALUES ('c-other', 'other', 1, ?, 'dense offline autoencoders', 'h')", (domain,))
    db.commit()


# =====================================================================
# submit_commit
# =====================================================================

class TestSubmitCommitSaysWhatNoveltyWasComparedWith:
    def test_with_published_works_it_is_literature_grounded(self, db):
        result = _submit(db, works=7)
        novelty = result["novelty"]
        assert result["status"] == "evaluated"
        assert novelty["grounding"] == "openalex"
        assert novelty["literature_grounded"] is True
        assert novelty["reference_works"] == 7
        assert novelty["similarity_method"] == "sentence-transformers"
        assert "7 published works" in novelty["explanation"]
        assert "NOT" not in result["message"]

    def test_when_the_literature_service_returns_nothing_it_says_so_first(self, db):
        result = _submit(db, works=0)
        novelty = result["novelty"]
        assert result["status"] == "evaluated", "the commit is still scored and saved"
        assert novelty["grounding"] == "none"
        assert novelty["literature_grounded"] is False
        assert novelty["reference_works"] == 0
        assert "neutral placeholder" in novelty["explanation"]
        assert "Submit the commit again later" in novelty["explanation"]
        assert result["message"].startswith(
            "Your Research Commit has been evaluated and saved, but its novelty was NOT compared "
            "with published literature.")
        assert "Solidity levels affect score confidence" in result["message"]

    def test_with_only_other_registered_commits_it_names_them(self, db):
        _other_commit(db)
        result = _submit(db, works=0)
        novelty = result["novelty"]
        assert novelty["grounding"] == "corpus"
        assert novelty["literature_grounded"] is False
        assert novelty["reference_works"] == 1
        assert "1 other registered commits only" in novelty["explanation"]
        assert "NOT compared with published literature" in result["message"]

    def test_with_both_it_is_grounded_and_counts_every_reference(self, db):
        _other_commit(db)
        novelty = _submit(db, works=4)["novelty"]
        assert novelty["grounding"] == "openalex+corpus"
        assert novelty["literature_grounded"] is True
        assert novelty["reference_works"] == 5

    def test_the_ungrounded_score_differs_from_the_grounded_one(self, db):
        """Why this matters: the same commit gets another OT without literature."""
        grounded = _submit(db, works=7)["scores"]["theoretical_originality"]
        ungrounded = _submit(db, works=0)["scores"]["theoretical_originality"]
        assert grounded != ungrounded


class TestTheGroundingIsStoredWithTheCommit:
    def test_sqlite_row_keeps_it(self, db):
        result = _submit(db, works=7)
        stored = _stored(db, result["commit_id"])
        assert stored["novelty_grounding"] == "openalex"
        assert stored["reference_works"] == 7
        assert stored["similarity_method"] == "sentence-transformers"
        assert stored["scoring_version"] == server.SCORING_VERSION
        assert stored["ot_score"] == result["scores"]["theoretical_originality"]

    def test_an_ungrounded_commit_is_stored_as_none_not_as_null(self, db):
        result = _submit(db, works=0)
        stored = _stored(db, result["commit_id"])
        assert stored["novelty_grounding"] == "none"
        assert stored["reference_works"] == 0
        assert stored["similarity_method"] is None, "nothing was compared, so no method was used"
        assert result["novelty"]["similarity_method"] is None

    def test_hosted_record_keeps_it(self, db):
        """The Firestore path writes the same four fields."""
        class Store:
            record = None

            async def find_user_by_email_hash(self, email_hash):
                return {"id": "me", "pseudonym": "p-me", "email_hash": email_hash}

            async def get_next_commit_version(self, user_id):
                return 1

            async def get_latest_commit_by_user(self, user_id):
                return None

            async def submit_commit_and_mark_latest(self, commit, previous_commit_id=None):
                Store.record = commit

        class Evaluator:
            async def evaluate_commit(self, commit_data, user_id):
                return {"ot_score": 50.0, "ofc_score": 40.0, "ot_raw": 50.0, "ofc_raw": 40.0,
                        "ot_breakdown": {}, "ofc_breakdown": {},
                        "solidity_impact": {"explanation": "", "ot_multiplier": 1, "ofc_multiplier": 1},
                        "scoring_version": "3.0-openalex", "similarity_method": "jaccard-fallback",
                        "novelty_grounding": "none", "reference_works": 0}

        ctx = SimpleNamespace(request_context=SimpleNamespace(
            request=None, session=SimpleNamespace(id="s1"),
            lifespan_context={"db": None, "datastore": Store(), "user_email_hash": ME,
                              "evaluator": Evaluator()}))
        params = SubmitCommitInput(domain="machine learning", problem="sparse online autoencoders")
        result = json.loads(asyncio.run(server.research_match_submit_commit(params, ctx)))
        assert result["novelty"]["grounding"] == "none"
        assert {k: Store.record[k] for k in ("novelty_grounding", "reference_works",
                                             "similarity_method", "scoring_version")} == {
            "novelty_grounding": "none", "reference_works": 0,
            "similarity_method": None, "scoring_version": "3.0-openalex"}

    def test_a_database_from_before_gains_the_columns_and_keeps_its_rows(self, tmp_path):
        path = str(tmp_path / "old.db")
        connection = init_database(path)
        for column in ("novelty_grounding", "reference_works", "similarity_method", "scoring_version"):
            connection.execute(f"ALTER TABLE research_commits DROP COLUMN {column}")
        connection.execute("INSERT INTO users (id, pseudonym, email_hash) VALUES ('me', 'p-me', ?)", (ME,))
        connection.execute(
            "INSERT INTO research_commits (id, user_id, version, domain, problem, content_hash, ot_score) "
            "VALUES ('old', 'me', 1, 'machine learning', 'an old commit', 'h', 61.5)")
        connection.commit()
        connection.close()

        reopened = init_database(path)
        try:
            row = dict(reopened.execute("SELECT * FROM research_commits WHERE id = 'old'").fetchone())
            assert row["ot_score"] == 61.5
            assert row["novelty_grounding"] is None
            init_database(path).close()  # running the migration again is harmless
        finally:
            reopened.close()


# =====================================================================
# my_profile
# =====================================================================

class TestProfileShowsItForTheLatestCommit:
    def test_grounded(self, db):
        _submit(db, works=7)
        novelty = _profile(db)["latest_commit"]["novelty"]
        assert novelty["grounding"] == "openalex"
        assert novelty["literature_grounded"] is True
        assert novelty["reference_works"] == 7

    def test_not_grounded(self, db):
        _submit(db, works=0)
        novelty = _profile(db)["latest_commit"]["novelty"]
        assert novelty["grounding"] == "none"
        assert novelty["literature_grounded"] is False
        assert "neutral placeholder" in novelty["explanation"]

    def test_a_commit_from_before_is_unknown_not_guessed(self, db):
        db.execute(
            "INSERT INTO research_commits (id, user_id, version, domain, problem, content_hash, "
            "ot_score, ofc_score) VALUES ('old', 'me', 1, 'machine learning', 'an old commit', 'h', 61.5, 40.0)")
        db.commit()
        novelty = _profile(db)["latest_commit"]["novelty"]
        assert novelty["grounding"] == "unknown"
        assert novelty["literature_grounded"] is None
        assert "before Research Match recorded" in novelty["explanation"]


# =====================================================================
# The report itself
# =====================================================================

class TestNoveltyReport:
    @pytest.mark.parametrize("grounding, grounded", [
        ("openalex", True), ("openalex+corpus", True), ("corpus", False), ("none", False),
    ])
    def test_literature_grounded_only_with_published_works(self, grounding, grounded):
        report = _novelty_report({"novelty_grounding": grounding, "reference_works": 3})
        assert report["grounding"] == grounding
        assert report["literature_grounded"] is grounded

    def test_an_unexpected_value_is_never_reported_as_grounded(self):
        report = _novelty_report({"novelty_grounding": "something-new", "reference_works": 3})
        assert report["grounding"] == "none"
        assert report["literature_grounded"] is False

    def test_missing_is_unknown(self):
        assert _novelty_report({})["grounding"] == "unknown"
        assert _novelty_report({"novelty_grounding": None})["literature_grounded"] is None
