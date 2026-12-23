"""
Emulator-backed tests for FirestoreOAuthStore, the storage behind the hosted server's
sign-in records. The property that matters is ``take``: an authorization code or refresh
token must be handed out at most once, also when two requests race for it.

Requires the Firestore emulator (see conftest.py); skipped when it is not reachable.

Run with:
    firebase emulators:exec --only firestore --project research-match-dev \
        "uv run pytest tests/test_oauth_firestore_store.py -q"
"""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest

from src.oauth_provider import FirestoreOAuthStore


@pytest.fixture
def store():
    return FirestoreOAuthStore()


@pytest.fixture
def key():
    return uuid.uuid4().hex


def later(seconds: float = 60) -> float:
    return time.time() + seconds


async def test_put_then_get_returns_the_record(store, key):
    await store.put("access", key, {"client_id": "c", "scopes": ["a", "b"], "resource": None}, later())
    assert await store.get("access", key) == {"client_id": "c", "scopes": ["a", "b"], "resource": None}
    assert await store.get("access", key) is not None, "get must not consume the record"


async def test_missing_record_is_none(store, key):
    assert await store.get("access", key) is None
    assert await store.take("access", key) is None


async def test_kinds_do_not_share_keys(store, key):
    await store.put("access", key, {"v": 1}, later())
    assert await store.get("refresh", key) is None


async def test_expired_record_is_not_returned(store, key):
    await store.put("code", key, {"v": 1}, time.time() - 1)
    assert await store.get("code", key) is None
    assert await store.take("code", key) is None


async def test_record_without_expiry_stays(store, key):
    await store.put("client", key, {"client_id": key}, None)
    assert await store.get("client", key) == {"client_id": key}


async def test_take_returns_the_record_once(store, key):
    await store.put("code", key, {"v": 1}, later())
    assert await store.take("code", key) == {"v": 1}
    assert await store.take("code", key) is None
    assert await store.get("code", key) is None


async def test_concurrent_takes_hand_out_the_record_once(store, key):
    await store.put("refresh", key, {"v": 1}, later())
    results = await asyncio.gather(*(store.take("refresh", key) for _ in range(8)))
    assert [r for r in results if r is not None] == [{"v": 1}]


async def test_delete_removes_the_record_and_is_idempotent(store, key):
    await store.put("access", key, {"v": 1}, later())
    await store.delete("access", key)
    await store.delete("access", key)
    assert await store.get("access", key) is None
