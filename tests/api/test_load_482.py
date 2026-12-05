"""In-process HTTP burst harness for #482; no agents, credentials or live app.

Run with pytest -s to print timing spans. Slow external work is simulated; DB
reads, routing, JSON serialization and (in the checkout test) Git are real.
"""
import asyncio
import threading
import time
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.api import git_operations as gitops
from app.api import swarms
from app.core import remote_task, turn_scheduler
from app.network import transport

# Hang guard for waits that synchronize on events. It should never be reached
# when the code is correct, however slow a shared CI runner is (#794).
SAFETY_S = 30


async def burst(app, method, paths, bodies=None):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def one(index, path):
            started = time.perf_counter()
            response = await client.request(method, path, **({"json": bodies[index]} if bodies else {}))
            assert response.status_code == 200, response.text
            return response.json(), time.perf_counter() - started
        return await asyncio.gather(*(one(i, path) for i, path in enumerate(paths)))


def timings(name, results, spans):
    elapsed = sorted(row[1] for row in results)
    print(f"\n{name}: n={len(results)} p50={elapsed[len(elapsed)//2]:.3f}s max={elapsed[-1]:.3f}s spans={dict(spans)}")


@pytest.mark.asyncio
async def test_start_waiters_do_not_starve_short_reads(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=4))
    entered = asyncio.Event()
    release = threading.Event()
    active = 0
    guard = threading.Lock()
    # Saturate every admission thread before reading, so no read can borrow one.
    admission = remote_task._start_executor._max_workers
    def prepare(body, peer):
        nonlocal active
        with guard:
            active += 1
            if active == admission:
                loop.call_soon_threadsafe(entered.set)
        # Held until the reads below have finished, never released by a clock:
        # a read that needs one of these threads deadlocks and fails the test.
        # The bound only frees the threads if the test itself breaks.
        assert release.wait(SAFETY_S * 2)
        return {"created": True, "worker_session_id": body["worker_session_id"]}
    monkeypatch.setattr(remote_task, "prepare_task_start", prepare)
    monkeypatch.setattr(turn_scheduler, "kick", lambda *a: None)
    monkeypatch.setattr(transport, "request_scan", lambda *a, **kw: None)
    starts = [asyncio.create_task(remote_task.handle_task_start({"worker_session_id": f"blocked-{i}"}, "peer")) for i in range(31)]
    try:
        await asyncio.wait_for(entered.wait(), SAFETY_S)
        app = FastAPI()
        app.include_router(gitops.router)
        app.include_router(swarms.router, prefix="/api/sessions")
        app.dependency_overrides[gitops.require_auth] = lambda: "test"
        monkeypatch.setattr(gitops, "check_project_access", lambda *a: None)
        monkeypatch.setattr(gitops, "get_working_dir_async", AsyncMock(return_value="/blocked-load"))
        monkeypatch.setattr(gitops.git_service, "get_current_branch", lambda *a: "main")
        monkeypatch.setattr(gitops.git_service, "is_git_repo", lambda *a: True)
        monkeypatch.setattr(gitops.github_service, "get_repo_from_remote", lambda *a: None)
        monkeypatch.setattr(swarms, "owned_session", AsyncMock(return_value={"id": "load"}))
        monkeypatch.setattr(swarms, "check_transcript_access", AsyncMock())
        # Exercise both actual read handlers while all admission threads are
        # blocked. The default pool is deliberately small, as on small workers.
        # Starvation is proven by order, not speed: the reads must finish while
        # every admission thread is still blocked and no start has returned.
        # SAFETY_S is a hang guard for a starved read, not a latency budget.
        reads = await asyncio.wait_for(burst(app, "GET", [
            "/api/v1/projects/p/git/pr-state", "/api/sessions/load/swarms",
        ]), SAFETY_S)
        assert not release.is_set()
        assert active == admission
        assert not any(start.done() for start in starts)
        timings("reads-during-31-starts", reads, {"blocked_starts": len(starts)})
    finally:
        release.set()
        await asyncio.gather(*starts)
