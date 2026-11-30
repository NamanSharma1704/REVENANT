"""Background job runner.

Each job runs in its own asyncio task, so a slow or failing source never
delays the others or blocks Discord interactions. Overlap protection:

* an in-process ``asyncio.Lock`` per job, and
* a lease row in SQLite (``job_locks``) so that even two bot processes
  pointed at the same database never run the same job concurrently.

Every run is timed and recorded in ``sync_status`` for /status.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gamebot.db import Repository
from gamebot.services import SyncResult

log = logging.getLogger(__name__)

JobFunc = Callable[[], Awaitable[SyncResult | None]]
AfterHook = Callable[[str, SyncResult | None], Awaitable[None]]

# A lease outlives any healthy run (retries included) but expires soon enough
# that a crashed process does not block the job for long after a restart.
LEASE_SECONDS = 900


@dataclass
class Job:
    name: str
    interval: float  # seconds
    func: JobFunc
    initial_delay: float = 0.0
    record_status: bool = True
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_run: datetime | None = None


class Scheduler:
    def __init__(self, repo: Repository, after_job: AfterHook | None = None, heartbeat_file: Path | None = None) -> None:
        self.repo = repo
        self.after_job = after_job
        self.heartbeat_file = heartbeat_file
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self.jobs: dict[str, Job] = {}
        self._tasks: list[asyncio.Task] = []
        self.started_at = datetime.now(timezone.utc)

    def add(self, name: str, interval_seconds: float, func: JobFunc, *, initial_delay: float = 0.0, record_status: bool = True) -> None:
        self.jobs[name] = Job(name, interval_seconds, func, initial_delay, record_status)

    def start(self) -> None:
        if self._tasks:
            return
        for job in self.jobs.values():
            self._tasks.append(asyncio.create_task(self._loop(job), name=f"job:{job.name}"))
        if self.heartbeat_file:
            self._tasks.append(asyncio.create_task(self._heartbeat(), name="heartbeat"))

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _loop(self, job: Job) -> None:
        job.next_run = datetime.now(timezone.utc) + timedelta(seconds=job.initial_delay)
        await asyncio.sleep(job.initial_delay)
        while True:
            await self.run(job.name)
            # Small jitter so jobs do not hit upstream APIs in lock step.
            delay = job.interval + random.uniform(0, min(60.0, job.interval * 0.05))
            job.next_run = datetime.now(timezone.utc) + timedelta(seconds=delay)
            await asyncio.sleep(delay)

    async def run(self, name: str) -> SyncResult | None:
        """Run a job once, unless it is already running here or in another process."""
        job = self.jobs[name]
        if job.lock.locked():
            log.info("Job %s is already running; skipping this trigger", name)
            return None
        async with job.lock:
            started = datetime.now(timezone.utc)
            if not await self.repo.acquire_lock(name, self.owner, LEASE_SECONDS, started):
                log.warning("Job %s is held by another process; skipping", name)
                return None
            t0 = time.monotonic()
            result: SyncResult | None = None
            try:
                result = await job.func()
                duration = int((time.monotonic() - t0) * 1000)
                if job.record_status:
                    summary = result.summary() if result else None
                    await self.repo.record_sync(name, ok=True, started=started, duration_ms=duration, result=summary)
                    log.info("Sync %s ok in %d ms: %s", name, duration, summary)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one source failing must never take down the others
                duration = int((time.monotonic() - t0) * 1000)
                log.exception("Sync %s failed after %d ms", name, duration)
                if job.record_status:
                    await self.repo.record_sync(
                        name, ok=False, started=started, duration_ms=duration, error=f"{type(exc).__name__}: {exc}"
                    )
            finally:
                await self.repo.release_lock(name, self.owner)

        if self.after_job is not None:
            try:
                await self.after_job(name, result)
            except Exception:
                log.exception("After-job hook failed for %s", name)
        return result

    async def _heartbeat(self) -> None:
        assert self.heartbeat_file is not None
        self.heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                self.heartbeat_file.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
            except OSError as exc:
                log.warning("Could not write heartbeat file: %s", exc)
            await asyncio.sleep(60)
