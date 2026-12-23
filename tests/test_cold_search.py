"""
Offline tests for the GitHub half of `cold_search`.

No network: `urllib.request.urlopen` is replaced, so the tests see the request the server
would send and feed it a canned answer.

Run standalone with:
    pytest tests/test_cold_search.py -q
"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
import urllib.request

import pytest

from src.research_match_server import _cold_search_github


class _Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


@pytest.fixture
def github(monkeypatch):
    """Capture outgoing requests; answer with `github.items`."""
    class Fake:
        items = []
        requests = []

    def urlopen(request, timeout=None):
        Fake.requests.append((request, timeout))
        return _Answer(json.dumps({"items": Fake.items}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return Fake


def _query(github):
    request, _ = github.requests[-1]
    parts = urllib.parse.urlsplit(request.full_url)
    return parts, urllib.parse.parse_qs(parts.query)


class TestGithubSearchRequest:
    def test_asks_for_best_match_not_most_recently_updated(self, github):
        _cold_search_github("quantum error correction", 5)
        parts, params = _query(github)
        assert (parts.scheme, parts.netloc, parts.path) == ("https", "api.github.com", "/search/repositories")
        assert "sort" not in params, "no sort = GitHub's best-match order"
        assert "order" not in params
        assert params == {"q": ["quantum error correction"], "per_page": ["5"]}

    def test_the_query_cannot_add_parameters(self, github):
        _cold_search_github("rust & c++ #1 &sort=updated", 3)
        _, params = _query(github)
        assert params == {"q": ["rust & c++ #1 &sort=updated"], "per_page": ["3"]}

    def test_sends_no_credentials_and_has_a_timeout(self, github):
        _cold_search_github("graph theory", 5)
        request, timeout = github.requests[-1]
        assert request.get_header("Authorization") is None
        assert timeout == 10


class TestGithubSearchResults:
    def test_keeps_the_order_github_returned_and_only_public_basics(self, github):
        github.items = [
            {"full_name": "a/first", "description": "x" * 500, "html_url": "https://github.com/a/first",
             "language": "Python", "stargazers_count": 3, "updated_at": "2020-01-01T00:00:00Z",
             "owner": {"login": "a", "email": "someone@example.com"}},
            {"full_name": "b/second", "description": None, "html_url": "https://github.com/b/second",
             "language": None, "stargazers_count": 9000, "updated_at": "2026-12-01T00:00:00Z"},
        ]
        results = _cold_search_github("anything", 5)
        assert [r["name"] for r in results] == ["a/first", "b/second"], "not re-sorted by stars or date"
        assert set(results[0]) == {"source", "name", "description", "url", "language", "stars", "updated"}
        assert len(results[0]["description"]) == 200
        assert results[1]["description"] == ""

    def test_never_returns_more_than_asked(self, github):
        github.items = [{"full_name": f"o/r{i}"} for i in range(10)]
        assert len(_cold_search_github("anything", 3)) == 3

    def test_a_failed_request_is_an_empty_list_not_an_error(self, monkeypatch):
        def urlopen(request, timeout=None):
            raise urllib.error.URLError("rate limited")
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        assert _cold_search_github("anything", 5) == []
