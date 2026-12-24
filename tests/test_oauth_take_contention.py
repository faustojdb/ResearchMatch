"""
Offline tests for ``FirestoreOAuthStore.take`` when callers contend for one record.

No emulator and no network: the store gets a stand-in client. The retry loop under test
is the real one, ``@firestore.transactional`` from google-cloud-firestore, which is what
turns repeated ABORTED commits into ``ValueError("Failed to commit transaction in 5
attempts.")``. Only the transaction object it drives is replaced, by ``FakeTransaction``
below, which implements the private methods that decorator calls. If a later
google-cloud-firestore drives its transaction differently, these tests fail loudly and
the stand-in has to follow.

The emulator-backed counterpart is ``test_oauth_firestore_store.py``.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Optional, Tuple

import pytest
from google.api_core.exceptions import Aborted, PermissionDenied

import src.oauth_provider as oauth_provider
from src.oauth_provider import FirestoreOAuthStore

ATTEMPTS = 5  # the Firestore client's attempts per transaction (its MAX_ATTEMPTS)
ROUNDS = 3    # transactions take() may run before it gives up
KIND, KEY = "refresh", "k"
RECORD = {"client_id": "c", "scopes": ["a"]}


class FakeSnapshot:
    def __init__(self, doc: Optional[Dict[str, Any]]) -> None:
        self.exists = doc is not None
        self._doc = doc

    def to_dict(self) -> Optional[Dict[str, Any]]:
        return dict(self._doc) if self._doc is not None else None


class FakeRef:
    def __init__(self, client: "FakeClient", path: Tuple[str, str]) -> None:
        self._client, self._path = client, path

    def get(self, transaction: Any = None) -> FakeSnapshot:
        if transaction is not None:
            self._client.transactional_reads += 1
            self._client.on_read(self._client.transactional_reads)
        return FakeSnapshot(self._client.docs.get(self._path))

    def set(self, doc: Dict[str, Any]) -> None:
        self._client.docs[self._path] = dict(doc)

    def delete(self) -> None:
        self._client.docs.pop(self._path, None)


class FakeCollection:
    def __init__(self, client: "FakeClient", name: str) -> None:
        self._client, self._name = client, name

    def document(self, key: str) -> FakeRef:
        return FakeRef(self._client, (self._name, key))


class FakeTransaction:
    """The part of ``firestore.Transaction`` that ``@firestore.transactional`` drives."""

    _max_attempts = ATTEMPTS
    _read_only = False

    def __init__(self, client: "FakeClient") -> None:
        self._client = client
        self._id: Optional[bytes] = None
        self._deletes: list = []

    def _clean_up(self) -> None:
        self._id = None
        self._deletes = []

    def _begin(self, retry_id: Optional[bytes] = None) -> None:
        self._id = b"txn"

    def delete(self, ref: FakeRef) -> None:
        self._deletes.append(ref)

    def _commit(self) -> None:
        self._client.commits += 1
        self._client.on_commit(self._client.commits)  # raises to refuse the commit
        for ref in self._deletes:
            ref.delete()
        self._clean_up()

    def _rollback(self) -> None:
        self._client.rollbacks += 1
        self._clean_up()


class FakeClient:
    """In-memory documents plus a script for what each transactional read and commit does.

    ``on_commit(n)`` and ``on_read(n)`` are called with the 1-based count of commits and
    of reads inside a transaction; raising refuses that step, as the server would.
    """

    def __init__(self, on_commit: Callable[[int], None] = lambda n: None,
                 on_read: Callable[[int], None] = lambda n: None) -> None:
        self.docs: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.on_commit, self.on_read = on_commit, on_read
        self.transactions = self.commits = self.rollbacks = self.transactional_reads = 0

    def collection(self, name: str) -> FakeCollection:
        return FakeCollection(self, name)

    def transaction(self) -> FakeTransaction:
        self.transactions += 1
        return FakeTransaction(self)

    def rival_takes_the_record(self) -> None:
        """Another caller's transaction commits first: the record is gone."""
        self.docs.pop((f"oauth_{KIND}", KEY), None)


def aborted() -> Aborted:
    return Aborted("Transaction lock timeout.")


@pytest.fixture(autouse=True)
def no_pauses(monkeypatch):
    monkeypatch.setattr(oauth_provider, "TAKE_RETRY_DELAYS", (0,) * (ROUNDS - 1))


async def stored(client: FakeClient, expires_at: Optional[float] = None) -> FirestoreOAuthStore:
    store = FirestoreOAuthStore(client=client)
    await store.put(KIND, KEY, RECORD, time.time() + 60 if expires_at is None else expires_at)
    return store


async def test_uncontended_take_returns_the_record_once():
    client = FakeClient()
    store = await stored(client)
    assert await store.take(KIND, KEY) == RECORD
    assert await store.take(KIND, KEY) is None
    assert (client.transactions, client.commits) == (2, 2)


async def test_losing_the_race_is_none_not_an_error():
    """Every commit is aborted and meanwhile another caller takes the record."""
    client = FakeClient()

    def on_commit(n: int) -> None:
        if n == ATTEMPTS:
            client.rival_takes_the_record()
        raise aborted()

    client.on_commit = on_commit
    store = await stored(client)
    assert await store.take(KIND, KEY) is None
    assert client.commits == ATTEMPTS, "the client's own attempts were all used"
    assert client.transactions == 1, "a record that is gone is not tried for again"


async def test_contention_that_clears_hands_the_record_out_once():
    """A whole transaction is aborted while the record is still there; the next commits."""
    client = FakeClient()

    def on_commit(n: int) -> None:
        if n <= ATTEMPTS:
            raise aborted()

    client.on_commit = on_commit
    store = await stored(client)
    assert await store.take(KIND, KEY) == RECORD
    assert client.transactions == 2
    assert await store.get(KIND, KEY) is None, "the record was consumed"
    assert await store.take(KIND, KEY) is None


async def test_still_contended_after_the_bound_raises_and_keeps_the_record():
    client = FakeClient()

    def on_commit(n: int) -> None:
        raise aborted()

    client.on_commit = on_commit
    store = await stored(client)
    with pytest.raises(ValueError, match="Failed to commit transaction") as raised:
        await store.take(KIND, KEY)
    assert isinstance(raised.value.__cause__, Aborted)
    assert client.transactions == ROUNDS
    assert client.commits == ROUNDS * ATTEMPTS
    assert await store.get(KIND, KEY) == RECORD, "never handed out, so still there"


async def test_abort_while_reading_then_gone_is_none():
    """ABORTED outside the commit is not retried by the client; it is contention all the same."""
    client = FakeClient()

    def on_read(n: int) -> None:
        client.rival_takes_the_record()
        raise aborted()

    client.on_read = on_read
    store = await stored(client)
    assert await store.take(KIND, KEY) is None
    assert (client.transactions, client.commits) == (1, 0)


async def test_abort_while_reading_then_still_there_is_retried():
    client = FakeClient()

    def on_read(n: int) -> None:
        if n == 1:
            raise aborted()

    client.on_read = on_read
    store = await stored(client)
    assert await store.take(KIND, KEY) == RECORD
    assert client.transactions == 2
    assert await store.get(KIND, KEY) is None


async def test_contended_record_that_has_expired_is_none():
    client = FakeClient()

    def on_commit(n: int) -> None:
        raise aborted()

    client.on_commit = on_commit
    store = await stored(client, expires_at=time.time() - 1)
    assert await store.take(KIND, KEY) is None
    assert client.transactions == 1


@pytest.mark.parametrize("failure", [
    PermissionDenied("Missing or insufficient permissions."),
    ValueError("not a contention failure"),
])
async def test_other_failures_are_raised_without_another_round(failure):
    client = FakeClient()

    def on_commit(n: int) -> None:
        raise failure

    client.on_commit = on_commit
    store = await stored(client)
    with pytest.raises(type(failure)) as raised:
        await store.take(KIND, KEY)
    assert raised.value is failure
    assert client.transactions == 1
    assert await store.get(KIND, KEY) == RECORD
