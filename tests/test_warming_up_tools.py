"""
Offline tests for how the tools behave while the embedding model is still loading.

A cold start loads the model in 40-60 s, longer than an MCP client waits for one request
(it then gives up and restarts the server). The engine therefore raises
``EmbeddingsWarmingUp`` instead of blocking, and the tools must turn that into a clear
``warming_up`` answer without persisting anything scored without embeddings.

No network, no model, no database: everything the tools touch is stubbed.

Run standalone with:
    pytest tests/test_warming_up_tools.py -q
"""

from __future__ import annotations

import asyncio
import io
import json
import urllib.request

import pytest

import src.research_match_server as server
from src.research_match_server import (
    DeepSearchInput,
    EmbeddingsWarmingUp,
    OriginalityEvaluator,
    _log_tool_call,
)


class _WarmingEngine:
    """Stands in for an EmbeddingEngine whose model has not finished loading."""

    method = "jaccard-fallback"

    def __init__(self, retry_after: int = 25):
        self.retry_after = retry_after
        self.calls = 0

    def rank_similarity(self, query, candidates):
        self.calls += 1
        raise EmbeddingsWarmingUp(self.retry_after)

    def similarity(self, a, b):
        self.calls += 1
        raise EmbeddingsWarmingUp(self.retry_after)


# =====================================================================
# The decorator every tool goes through
# =====================================================================

class TestLogToolCallDecorator:
    def test_warming_up_becomes_a_structured_answer(self):
        @_log_tool_call
        async def research_match_fake(params=None, ctx=None):
            raise EmbeddingsWarmingUp(25)

        payload = json.loads(asyncio.run(research_match_fake()))
        assert payload["status"] == "warming_up"
        assert payload["retry_after_seconds"] == 25
        assert "Nothing was saved" in payload["message"]

    def test_other_errors_still_propagate(self):
        @_log_tool_call
        async def research_match_fake(params=None, ctx=None):
            raise ValueError("boom")

        with pytest.raises(ValueError):
            asyncio.run(research_match_fake())


# =====================================================================
# Scoring and matching propagate the signal instead of swallowing it
# =====================================================================

class TestScoringPropagatesWarmingUp:
    def test_novelty_context_raises_when_the_model_is_loading(self):
        engine = _WarmingEngine()
        evaluator = OriginalityEvaluator(db=None, embeddings=engine)
        commit = {"domain": "ml", "problem": "sparse online autoencoders", "hypothesis": "h"}
        corpus = [{"problem": "dense offline autoencoders", "hypothesis": "g"}]
        with pytest.raises(EmbeddingsWarmingUp):
            asyncio.run(evaluator._build_novelty_context(commit, corpus))
        assert engine.calls == 1

    def test_no_reference_material_never_needs_the_model(self):
        engine = _WarmingEngine()
        evaluator = OriginalityEvaluator(db=None, embeddings=engine)
        ctx = asyncio.run(evaluator._build_novelty_context({"domain": "ml", "problem": "x y z"}, []))
        assert ctx["has_reference"] is False
        assert engine.calls == 0


# =====================================================================
# deep_search keeps the repository metadata when scoring is not ready
# =====================================================================

class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_github(url, *args, **kwargs):
    """Minimal GitHub REST stand-in keyed on the endpoint suffix."""
    u = url.full_url if hasattr(url, "full_url") else str(url)
    payloads = {
        "/languages": {"Python": 1000},
        "/commits?per_page=5": [],
        "/git/trees/main": {"tree": [{"path": "README.md", "type": "blob", "size": 12}]},
        "/readme": {},
    }
    suffix = u.split("/repos/o/r", 1)[-1]
    if suffix == "":
        body = {"full_name": "o/r", "size": 2048, "default_branch": "main", "description": "a repo",
                "topics": ["ml"], "language": "Python", "stargazers_count": 3}
    elif suffix in payloads:
        body = payloads[suffix]
    else:
        raise OSError("not found")  # dependency files etc.: _gh_api swallows it and returns None
    return _FakeResponse(json.dumps(body).encode())


class _EvaluatorStub:
    def __init__(self, error: Exception):
        self.error = error

    async def evaluate_commit(self, commit_data, user_id):
        raise self.error


class _ScoringEvaluator:
    def __init__(self, grounding: str = "openalex", reference_works: int = 7):
        self.grounding = grounding
        self.reference_works = reference_works

    async def evaluate_commit(self, commit_data, user_id):
        return {"ot_score": 41.0, "ofc_score": 50.0, "novelty_grounding": self.grounding,
                "reference_works": self.reference_works,
                "similarity_method": "sentence-transformers", "scoring_version": "3.0-openalex"}


class TestDeepSearchWhileWarming:
    def _run(self, monkeypatch, evaluator, include_scoring=True):
        monkeypatch.setattr(urllib.request, "urlopen", _fake_github)
        monkeypatch.setattr(server, "_get_evaluator", lambda ctx: evaluator)
        params = DeepSearchInput(repo_url="https://github.com/o/r", include_scoring=include_scoring)
        return json.loads(asyncio.run(server.research_match_deep_search(params, ctx=None)))

    def test_metadata_is_kept_and_scoring_reports_warming_up(self, monkeypatch):
        result = self._run(monkeypatch, _EvaluatorStub(EmbeddingsWarmingUp(20)))
        assert result["status"] == "ok"
        assert result["layers_executed"]["scoring"] is False
        assert result["analysis"]["repo"]["name"] == "o/r"
        assert result["analysis"]["languages"] == {"Python": 1000}
        assert result["originality"]["status"] == "warming_up"
        assert result["originality"]["retry_after_seconds"] == 20
        assert "metadata is included" in result["originality"]["message"]

    def test_other_scoring_errors_are_still_reported_as_unavailable(self, monkeypatch):
        result = self._run(monkeypatch, _EvaluatorStub(RuntimeError("scoring is down")))
        assert result["layers_executed"]["scoring"] is False
        assert "scoring unavailable" in result["originality"]["error"]
        assert result["analysis"]["repo"]["name"] == "o/r"


# =====================================================================
# The note of deep_search describes the answer it comes with
# =====================================================================

class TestDeepSearchNote:
    HINT = "Set include_scoring=true"
    _run = TestDeepSearchWhileWarming._run

    def test_without_scoring_it_says_how_to_ask_for_it(self, monkeypatch):
        class Forbidden:
            async def evaluate_commit(self, commit_data, user_id):
                raise AssertionError("scoring was not requested")

        result = self._run(monkeypatch, Forbidden(), include_scoring=False)
        assert self.HINT in result["note"]
        assert "originality" not in result

    def test_with_scoring_done_it_points_at_the_estimate_instead(self, monkeypatch):
        result = self._run(monkeypatch, _ScoringEvaluator())
        assert result["layers_executed"]["scoring"] is True
        assert result["originality"]["ot_score"] == 41.0
        assert self.HINT not in result["note"]
        assert "'originality'" in result["note"]

    def test_while_warming_up_it_says_to_call_again(self, monkeypatch):
        result = self._run(monkeypatch, _EvaluatorStub(EmbeddingsWarmingUp(20)))
        assert self.HINT not in result["note"]
        assert "not ready yet" in result["note"]
        assert "call again" in result["note"]

    def test_when_scoring_failed_it_says_so(self, monkeypatch):
        result = self._run(monkeypatch, _EvaluatorStub(RuntimeError("scoring is down")))
        assert self.HINT not in result["note"]
        assert "could not be computed" in result["note"]


# =====================================================================
# Note and disclaimer only claim literature grounding when there was some
# =====================================================================

class TestDeepSearchGroundingText:
    _run = TestDeepSearchWhileWarming._run

    @pytest.mark.parametrize("grounding", ["openalex", "openalex+corpus"])
    def test_with_published_works_both_texts_say_grounded(self, monkeypatch, grounding):
        result = self._run(monkeypatch, _ScoringEvaluator(grounding))
        assert "literature-grounded" in result["note"]
        assert "OT novelty is grounded in real literature" in result["originality"]["disclaimer"]

    def test_without_any_reference_neither_text_claims_grounding(self, monkeypatch):
        result = self._run(monkeypatch, _ScoringEvaluator("none", reference_works=0))
        originality = result["originality"]
        assert originality["novelty_grounding"] == "none"
        assert originality["reference_works"] == 0
        assert "literature-grounded" not in result["note"]
        assert "NOT grounded in literature" in result["note"]
        assert "Call again later" in result["note"]
        assert "is grounded in real literature" not in originality["disclaimer"]
        assert "neutral placeholder" in originality["disclaimer"]

    def test_with_registered_work_only_it_says_what_it_was_compared_with(self, monkeypatch):
        result = self._run(monkeypatch, _ScoringEvaluator("corpus", reference_works=2))
        assert "literature-grounded" not in result["note"]
        assert "registered work only" in result["note"]
        assert "is grounded in real literature" not in result["originality"]["disclaimer"]
        assert "registered work only" in result["originality"]["disclaimer"]

    def test_a_missing_grounding_field_is_treated_as_none(self):
        assert "neutral placeholder" in server._deep_search_disclaimer(None)
        assert "NOT grounded" in server._deep_search_note(True, {"ot_score": 1.0})

    def test_every_disclaimer_keeps_the_metadata_and_ofc_caveats(self):
        for grounding in ("openalex", "openalex+corpus", "corpus", "none", None):
            text = server._deep_search_disclaimer(grounding)
            assert text.startswith("Estimate from public repo metadata")
            assert "OFC is inferred from declared languages only" in text
