"""
Offline tests for the registered-researchers half of `cold_search` on the hosted server.

No emulator and no network: the Firestore client is replaced by a small in-memory stand-in
that understands the one query the keyword search sends (equality filter, field selection,
limit). The same behaviour is checked against the real emulator in
`tests/test_firestore_datastore.py`.

Run standalone with:
    pytest tests/test_internal_search.py -q
"""

from __future__ import annotations

import pytest

from src import firestore_datastore
from src.firestore_datastore import FirestoreDataStore, _commit_matches_keywords
from src.research_match_server import _cold_search_internal


# ---------------------------------------------------------------------
# In-memory stand-in for the Firestore client
# ---------------------------------------------------------------------


class _Snapshot:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _Document:
    def __init__(self, collection, doc_id):
        self._collection = collection
        self._id = doc_id

    def get(self, field_paths=None):
        self._collection.gets.append(self._id)
        return _Snapshot(self._id, self._collection.docs.get(self._id))


class _Query:
    def __init__(self, collection, filters=(), fields=None, cap=None):
        self._collection = collection
        self._filters = tuple(filters)
        self._fields = fields
        self._cap = cap

    def where(self, filter=None):
        assert filter.op_string == "==", "the stand-in only knows equality filters"
        return _Query(self._collection, self._filters + ((filter.field_path, filter.value),),
                      self._fields, self._cap)

    def select(self, fields):
        return _Query(self._collection, self._filters, list(fields), self._cap)

    def limit(self, cap):
        return _Query(self._collection, self._filters, self._fields, cap)

    def stream(self):
        self._collection.queries.append(self)
        out = []
        for doc_id, data in self._collection.docs.items():
            if any(data.get(field) != value for field, value in self._filters):
                continue
            shown = data if self._fields is None else {k: v for k, v in data.items() if k in self._fields}
            out.append(_Snapshot(doc_id, shown))
        return iter(out if self._cap is None else out[: self._cap])


class _Collection(_Query):
    def __init__(self):
        super().__init__(self)
        self.docs = {}
        self.gets = []
        self.queries = []

    def document(self, doc_id):
        return _Document(self, doc_id)


class _Client:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return self.collections.setdefault(name, _Collection())


@pytest.fixture
def store():
    """A FirestoreDataStore over the stand-in, with three registered researchers."""
    ds = FirestoreDataStore()
    ds._db = _Client()
    users = ds._db.collection("users").docs
    commits = ds._db.collection("research_commits").docs
    users.update({"u-ana": {"pseudonym": "ana"}, "u-bo": {"pseudonym": "bo"}, "u-cy": {"pseudonym": "cy"}})
    commits.update({
        "c-ana-1": {
            "user_id": "u-ana", "is_latest": False, "domain": "Statistics",
            "subdomain": "bayesian inference", "problem": "Old version about retired priors.",
            "hypothesis": "h", "overall_solidity": "adhoc", "created_at": "2026-01-01T00:00:00+00:00",
        },
        "c-ana-2": {
            "user_id": "u-ana", "is_latest": True, "domain": "Machine Learning",
            "subdomain": "graph neural networks", "problem": "Message passing loses long-range structure.",
            "hypothesis": "A zeppelin-shaped attention kernel fixes it.",
            "overall_solidity": "functional", "created_at": "2026-03-01T00:00:00+00:00",
        },
        "c-bo-1": {
            "user_id": "u-bo", "is_latest": True, "domain": "computational biology",
            "subdomain": "protein folding", "problem": "Machine learning models overfit small fold families.",
            "hypothesis": "h", "overall_solidity": "speculative", "created_at": "2026-05-01T00:00:00+00:00",
        },
        "c-cy-1": {
            "user_id": "u-cy", "is_latest": True, "domain": "medieval history",
            "subdomain": None, "problem": "Dating charters without a regnal year.",
            "hypothesis": "h", "overall_solidity": "proven", "created_at": "2026-04-01T00:00:00+00:00",
        },
    })
    return ds


# ---------------------------------------------------------------------
# The matching rule
# ---------------------------------------------------------------------


class TestMatchingRule:
    COMMIT = {
        "domain": "Machine Learning",
        "subdomain": "graph neural networks",
        "problem": "Message passing loses long-range structure.",
        "hypothesis": "A zeppelin-shaped attention kernel fixes it.",
    }

    def test_a_multi_word_domain_is_found_by_its_words(self):
        assert _commit_matches_keywords(self.COMMIT, ["machine", "learning"])

    def test_case_does_not_matter(self):
        assert _commit_matches_keywords(self.COMMIT, ["MACHINE", "Graph"])

    def test_words_may_come_from_different_fields(self):
        assert _commit_matches_keywords(self.COMMIT, ["learning", "neural", "long-range"])

    def test_part_of_a_word_is_enough(self):
        assert _commit_matches_keywords(self.COMMIT, ["netw"])

    def test_every_keyword_has_to_occur(self):
        assert not _commit_matches_keywords(self.COMMIT, ["machine", "chemistry"])

    def test_the_hypothesis_is_not_searched(self):
        assert not _commit_matches_keywords(self.COMMIT, ["zeppelin"])

    def test_no_keywords_match_nothing(self):
        assert not _commit_matches_keywords(self.COMMIT, [])
        assert not _commit_matches_keywords(self.COMMIT, ["", "  "])

    def test_missing_fields_do_not_break_the_match(self):
        assert _commit_matches_keywords({"domain": "ml", "subdomain": None}, ["ml"])
        assert not _commit_matches_keywords({}, ["ml"])


# ---------------------------------------------------------------------
# The Firestore search
# ---------------------------------------------------------------------


class TestFirestoreKeywordSearch:
    async def test_finds_commits_by_the_words_of_a_multi_word_domain(self, store):
        """The defect: only a keyword equal to the whole domain string used to match."""
        results = await store.search_commits_by_keywords(["machine", "learning"], limit=10)
        assert [r["pseudonym"] for r in results] == ["bo", "ana"], "newest first"

    async def test_matches_the_problem_statement_and_the_subdomain(self, store):
        assert [r["pseudonym"] for r in await store.search_commits_by_keywords(["charters"])] == ["cy"]
        assert [r["pseudonym"] for r in await store.search_commits_by_keywords(["folding"])] == ["bo"]

    async def test_all_keywords_are_required(self, store):
        results = await store.search_commits_by_keywords(["machine", "learning", "protein"])
        assert [r["pseudonym"] for r in results] == ["bo"]
        assert await store.search_commits_by_keywords(["machine", "charters"]) == []

    async def test_a_superseded_version_is_not_returned(self, store):
        assert await store.search_commits_by_keywords(["bayesian"]) == []
        assert await store.search_commits_by_keywords(["statistics"]) == []

    async def test_a_word_that_only_the_hypothesis_has_finds_nothing(self, store):
        assert await store.search_commits_by_keywords(["zeppelin"]) == []

    async def test_the_hypothesis_is_not_even_read(self, store):
        results = await store.search_commits_by_keywords(["machine"])
        assert results and all("hypothesis" not in r for r in results)

    async def test_respects_the_limit_and_keeps_the_newest(self, store):
        results = await store.search_commits_by_keywords(["machine"], limit=1)
        assert [r["pseudonym"] for r in results] == ["bo"]

    async def test_looks_up_pseudonyms_only_for_what_it_returns(self, store):
        await store.search_commits_by_keywords(["charters"])
        assert store._db.collection("users").gets == ["u-cy"]

    async def test_reads_one_bounded_query(self, store, monkeypatch):
        monkeypatch.setattr(firestore_datastore, "_SEARCH_SCAN_LIMIT", 2)
        await store.search_commits_by_keywords(["machine"])
        queries = store._db.collection("research_commits").queries
        assert len(queries) == 1
        assert queries[0]._cap == 2
        assert queries[0]._filters == (("is_latest", True),)

    async def test_no_keywords_return_nothing(self, store):
        assert await store.search_commits_by_keywords([]) == []


# ---------------------------------------------------------------------
# What cold_search hands out
# ---------------------------------------------------------------------


class TestColdSearchInternal:
    async def test_a_plain_query_reaches_registered_researchers(self, store):
        results = await _cold_search_internal(None, "Machine Learning", 10, datastore=store)
        assert [r["pseudonym"] for r in results] == ["bo", "ana"]

    async def test_only_public_basics_are_returned(self, store):
        results = await _cold_search_internal(None, "graph neural", 10, datastore=store)
        assert results == [{
            "source": "internal",
            "pseudonym": "ana",
            "domain": "Machine Learning",
            "subdomain": "graph neural networks",
            "problem": "Message passing loses long-range structure.",
            "solidity": "functional",
            "date": "2026-03-01T00:00:00+00:00",
        }]
