import asyncio

from gamebot.scheduler import Scheduler
from gamebot.services import SyncResult


async def test_overlapping_trigger_is_skipped(repo):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return SyncResult(found=1)

    sched = Scheduler(repo)
    sched.add("epic", 1800, slow)
    first = asyncio.create_task(sched.run("epic"))
    await started.wait()
    assert await sched.run("epic") is None  # already running
    release.set()
    assert (await first).found == 1
    assert calls == 1


async def test_failure_is_recorded_and_does_not_raise(repo):
    async def broken():
        raise RuntimeError("upstream exploded")

    sched = Scheduler(repo)
    sched.add("xbox", 1200, broken)
    assert await sched.run("xbox") is None
    status = (await repo.sync_statuses())["xbox"]
    assert status["consecutive_failures"] == 1
    assert "upstream exploded" in status["last_error"]


async def test_job_held_by_another_process_is_skipped(repo):
    from datetime import datetime, timezone

    await repo.acquire_lock("deals", "other-process", 3600, datetime.now(timezone.utc))
    ran = False

    async def job():
        nonlocal ran
        ran = True

    sched = Scheduler(repo)
    sched.add("deals", 5400, job)
    await sched.run("deals")
    assert not ran


async def test_after_hook_receives_result(repo):
    seen = []

    async def hook(name, result):
        seen.append((name, result.new))

    async def job():
        return SyncResult(found=2, new=1)

    sched = Scheduler(repo, after_job=hook)
    sched.add("epic", 1800, job)
    await sched.run("epic")
    assert seen == [("epic", 1)]
