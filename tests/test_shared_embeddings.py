"""
Offline tests for the process-wide embedding engine.

The MCP SDK enters the server lifespan once per session, and over streamable-http every
connected client is a session. The engine must therefore belong to the process, not to the
lifespan: otherwise each client gets its own worker process and its own copy of the model,
and a session that ends takes the loaded model away from the others.

Uses the worker's built-in ``__test__`` backend: no model, no torch, no network. The
lifespans run against a throwaway SQLite file.

Run standalone with:
    pytest tests/test_shared_embeddings.py -q
"""

from __future__ import annotations

import asyncio
import sys
import threading

import pytest

import src.research_match_server as server
from src.research_match_server import EmbeddingEngine


def _test_engine() -> EmbeddingEngine:
    return EmbeddingEngine(model_name="__test__", ready_timeout=60, request_timeout=30, idle_seconds=0)


@pytest.fixture
def shared(monkeypatch, tmp_path):
    """A lifespan environment: local SQLite file, no warm-up, a test engine as the shared one."""
    monkeypatch.delenv("RESEARCH_MATCH_BACKEND", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv("RESEARCH_MATCH_EMBEDDINGS_WARMUP", "0")
    monkeypatch.setenv("RESEARCH_MATCH_DISABLE_OPENALEX", "1")
    monkeypatch.setattr(server, "DB_PATH", str(tmp_path / "rm.db"))
    engine = _test_engine()
    monkeypatch.setattr(server, "_shared_embeddings", engine)
    yield engine
    engine.close()


class TestOneEnginePerProcess:
    def test_two_sessions_share_one_engine_and_one_worker(self, shared):
        async def scenario():
            async with server.app_lifespan(None) as first, server.app_lifespan(None) as second:
                assert first["embeddings"] is second["embeddings"] is shared
                assert first["evaluator"].embeddings is second["matcher"].embeddings is shared
                # Each session still has its own database connection and engines.
                assert first["db"] is not second["db"]
                assert first["evaluator"] is not second["evaluator"]

                one = await asyncio.to_thread(first["embeddings"].similarity, "graph networks", "graph networks")
                pid = shared._proc.pid
                two = await asyncio.to_thread(second["embeddings"].similarity, "graph networks", "graph networks")
                assert one == two == pytest.approx(1.0)
                assert shared._proc.pid == pid, "the second session must not start a second worker"
        asyncio.run(scenario())

    def test_a_session_ending_leaves_the_engine_running_for_the_others(self, shared):
        async def scenario():
            async with server.app_lifespan(None) as survivor:
                async with server.app_lifespan(None) as leaver:
                    await asyncio.to_thread(leaver["embeddings"].similarity, "a b", "a b")
                    pid = shared._proc.pid
                # The other session is gone; the worker it started is not.
                assert shared.is_loaded
                assert shared._proc.pid == pid
                assert await asyncio.to_thread(survivor["embeddings"].similarity, "a b", "a b") == pytest.approx(1.0)
                assert shared.method == "test-hash"
                assert shared._proc.pid == pid
        asyncio.run(scenario())

    def test_a_later_session_reuses_the_loaded_worker(self, shared):
        async def scenario():
            async with server.app_lifespan(None) as earlier:
                await asyncio.to_thread(earlier["embeddings"].similarity, "a b", "a b")
                pid = shared._proc.pid
            assert shared.is_loaded, "no session is open, the model stays loaded"
            async with server.app_lifespan(None) as later:
                await asyncio.to_thread(later["embeddings"].similarity, "a b", "a b")
                assert shared._proc.pid == pid
        asyncio.run(scenario())

    def test_concurrent_sessions_get_correct_answers_from_the_one_worker(self, shared):
        """Calls arrive on worker threads (asyncio.to_thread), several sessions at once."""
        pairs = [(f"topic number {i} alpha beta", f"topic number {i} alpha beta") for i in range(12)]

        async def scenario():
            async with server.app_lifespan(None) as a, server.app_lifespan(None) as b:
                engines = [a["embeddings"], b["embeddings"]]
                same = [asyncio.to_thread(engines[i % 2].similarity, x, y) for i, (x, y) in enumerate(pairs)]
                ranked = [asyncio.to_thread(engines[i % 2].rank_similarity, x, [y, "unrelated words here"])
                          for i, (x, y) in enumerate(pairs)]
                results = await asyncio.gather(*same, *ranked)
                assert results[:len(pairs)] == [pytest.approx(1.0)] * len(pairs)
                assert all(r["n"] == 2 and r["max"] == pytest.approx(1.0) for r in results[len(pairs):])
                assert shared.method == "test-hash", "no call may have knocked the engine into the fallback"
        asyncio.run(scenario())


class TestSharedEngineLifecycle:
    def test_the_engine_is_created_once(self, monkeypatch):
        monkeypatch.setattr(server, "_shared_embeddings", None)
        try:
            found = []
            threads = [threading.Thread(target=lambda: found.append(server._get_shared_embeddings()))
                       for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert len(found) == 8 and all(e is found[0] for e in found)
            assert not found[0].is_loaded, "creating the engine must not start the worker"
        finally:
            server._close_shared_embeddings()

    def test_closing_stops_the_worker_and_the_next_use_starts_afresh(self, monkeypatch):
        engine = _test_engine()
        monkeypatch.setattr(server, "_shared_embeddings", engine)
        engine.similarity("a b", "a b")
        assert engine.is_loaded
        server._close_shared_embeddings()
        assert not engine.is_loaded
        assert server._shared_embeddings is None
        server._close_shared_embeddings()   # idempotent: atexit may run it after main() did
        try:
            assert server._get_shared_embeddings() is not engine
        finally:
            server._close_shared_embeddings()


class _RecordingEngine:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


class TestMainClosesTheEngine:
    @pytest.fixture
    def stdio(self, monkeypatch):
        monkeypatch.setenv("RESEARCH_MATCH_BACKEND", "firestore")   # keeps main() away from SQLite files
        monkeypatch.delenv("PORT", raising=False)
        monkeypatch.setattr(sys, "argv", ["research-match"])
        engine = _RecordingEngine()
        monkeypatch.setattr(server, "_shared_embeddings", engine)
        return engine

    def test_when_the_transport_returns(self, stdio, monkeypatch):
        seen = []
        monkeypatch.setattr(server.mcp, "run", lambda **kwargs: seen.append(stdio.closed))
        server.main()
        assert seen == [0], "the engine must still be open while the server runs"
        assert stdio.closed == 1
        assert server._shared_embeddings is None

    def test_when_the_transport_raises(self, stdio, monkeypatch):
        def boom(**kwargs):
            raise RuntimeError("transport died")
        monkeypatch.setattr(server.mcp, "run", boom)
        with pytest.raises(RuntimeError):
            server.main()
        assert stdio.closed == 1
