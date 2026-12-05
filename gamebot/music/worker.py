"""Runs background yt-dlp work in a helper process and rations its CPU while music plays.

Measured on Render's free plan (0.15 of a CPU core, 30 Nov 2026): steady
playback needs about 2% of a core, but preparing the next song took about
2 seconds of CPU. Done inside the bot, that used the whole allowance, the host
froze the bot many times a second, and every song stuttered from about 15 to
32 seconds in.

So background work (preparing the next song) goes to extract_worker.py in its
own process group, and while audio is playing a pacing thread lets that group
run in short slices (RUN_SECONDS of every PERIOD_SECONDS) by pausing it with
SIGSTOP and resuming it with SIGCONT. Bot plus helper then stay under the
limit, so the host never has to freeze the audio. The helper runs at full
speed when nothing is playing.

A slice only limits CPU if the helper can't run on several cores at once:
on 5 Dec, while the helper worked during a song, the audio had a gap every
100 ms, one per slice, likely yt-dlp's JavaScript runtime running several
threads in each. So the helper is pinned to one CPU core (pin_to_one_cpu),
which its children inherit. Pausing needs POSIX signals, so on Windows
(local development) background work simply stays in the bot.

The helper also runs at the lowest CPU priority, so within its slices the
bot's audio thread always goes first. When memory is tight and no music has
played anywhere for a while, its process is parked (stopped) to give its
memory back, and started again by the next /play (see park).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import logging
import os
import signal
import sys
import threading
import time
from typing import Any, Callable

log = logging.getLogger(__name__)

# 6 ms of every 100 ms for the helper. Pinned to one core, a slice can't use more CPU than its length,
# and with the whole bot on two cores (container.keep_to_cores) the 15 ms (0.15 CPU) quota can't be
# claimed in pieces by idle cores: 6 ms plus about 2 ms for the audio and FFmpeg, with slack for a late
# stop, stays under it. (4 ms for a while on 5 Dec only made preparing the next song slower.)
RUN_SECONDS = 0.006
PERIOD_SECONDS = 0.1
REQUEST_TIMEOUT_SECONDS = 240
# The helper's CPU priority (nice, 0 normal to 19 lowest), inherited by yt-dlp's JavaScript runtime. Within
# its slices it then always yields to the bot's audio thread, which needs the CPU for a moment every 20 ms.
NICENESS = 19


def lower_priority(pid: int) -> bool:
    """Give a process the lowest CPU priority (POSIX; lowering is allowed without root). False where it can't."""
    if not hasattr(os, "setpriority"):
        return False
    try:
        os.setpriority(os.PRIO_PROCESS, pid, NICENESS)
    except OSError:
        return False
    return True


def pin_to_one_cpu(pid: int) -> bool:
    """Keep a process, and what it starts later, on a single CPU core (Linux). False where it can't."""
    if not hasattr(os, "sched_setaffinity"):
        return False
    try:
        cpus = sorted(os.sched_getaffinity(0))
        os.sched_setaffinity(pid, {cpus[-1]})
    except (OSError, IndexError):
        return False
    return True


class WorkerError(Exception):
    """yt-dlp failed in the helper; the message is yt-dlp's error text."""


def supported() -> bool:
    return hasattr(signal, "SIGSTOP") and hasattr(os, "killpg")


class ExtractWorker:
    def __init__(self, audio_playing: Callable[[], bool]) -> None:
        self.audio_playing = audio_playing
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._start_lock = asyncio.Lock()
        self._stop = threading.Event()
        self._pacer: threading.Thread | None = None
        self._paused = False
        self.requests = 0
        self.paced_seconds = 0.0
        self.restarts = 0
        self.parks = 0  # times it was stopped for being idle (see park)

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        async with self._start_lock:
            if self._proc is not None and self._proc.returncode is None:
                return
            if self._proc is not None:
                self.restarts += 1
            self._proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "gamebot.music.extract_worker",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=16 * 1024 * 1024,  # one reply line can hold a 100-song playlist
                start_new_session=True,  # its own process group, so pausing also covers yt-dlp's JS runtime
            )
            lower_priority(self._proc.pid)  # before it gets far into loading yt-dlp
            pin_to_one_cpu(self._proc.pid)
            self._reader = asyncio.create_task(self._read_replies(self._proc), name="extract-worker-reader")
            if self._pacer is None and supported():
                self._pacer = threading.Thread(target=self._pace, name="extract-worker-pacer", daemon=True)
                self._pacer.start()

    async def stop(self) -> None:
        self._stop.set()
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            if supported():
                self._signal(proc.pid, signal.SIGCONT)  # a paused process can't exit
            proc.terminate()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
            if proc.returncode is None:
                proc.kill()
        if self._reader:
            self._reader.cancel()
        self._fail_pending("the helper process stopped")

    async def park(self) -> bool:
        """Stop the process while it has nothing to do, to free its memory (a Python with yt-dlp loaded).

        Unlike stop(), the helper stays usable: the next request starts a new process, and the pacer
        thread keeps running for it. False when there was nothing to stop or work is in flight.
        """
        async with self._start_lock:  # no request can start a new process halfway through this
            proc = self._proc
            if self._pending or proc is None or proc.returncode is not None:
                return False
            self._proc = None
            if supported():
                self._signal(proc.pid, signal.SIGCONT)  # a paused process can't exit
            proc.terminate()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
            if proc.returncode is None:
                proc.kill()
            reader, self._reader = self._reader, None
            if reader is not None:
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader  # its cleanup runs now, not later against a new process's requests
            self.parks += 1
            return True

    @property
    def idle(self) -> bool:
        """Running with nothing to do: worth parking."""
        return self.pid is not None and not self._pending

    async def ping(self, timeout: float = 60) -> bool:
        reply = await self._request({"ping": True}, timeout)
        return bool(reply.get("ok"))

    async def render_card(self, artwork_url: str | None, collection_url: str | None, text: dict[str, Any]) -> bytes:
        """Draw a Now Playing banner in the helper (rationed like any background work)."""
        reply = await self._request(
            {"card": {"artwork": artwork_url, "collection": collection_url, "text": text}}, REQUEST_TIMEOUT_SECONDS
        )
        if not reply.get("ok"):
            raise WorkerError(reply.get("error") or "the helper process failed")
        return base64.b64decode(reply["jpeg"])

    async def extract(self, url: str, opts: dict[str, Any]) -> dict[str, Any]:
        reply = await self._request({"url": url, "opts": opts}, REQUEST_TIMEOUT_SECONDS)
        if not reply.get("ok"):
            raise WorkerError(reply.get("error") or "the helper process failed")
        return reply.get("info") or {}

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None and self._proc.returncode is None else None

    def health(self) -> dict[str, Any]:
        running = self._proc is not None and self._proc.returncode is None
        return {
            "running": running,
            "busy": bool(self._pending),
            "requests": self.requests,
            "paced_seconds": round(self.paced_seconds, 1),
            "restarts": self.restarts,
            "parked_when_idle": self.parks,
        }

    # ------------------------------------------------------------ requests

    async def _request(self, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        await self.start()
        assert self._proc is not None and self._proc.stdin is not None
        request_id = next(self._ids)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self.requests += 1
        try:
            self._proc.stdin.write((json.dumps({"id": request_id, **payload}) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            raise WorkerError("the helper process took too long") from None
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise WorkerError("the helper process stopped") from exc
        finally:
            self._pending.pop(request_id, None)

    async def _read_replies(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    reply = json.loads(line)
                except json.JSONDecodeError:
                    continue
                future = self._pending.get(reply.get("id"))
                if future is not None and not future.done():
                    future.set_result(reply)
        finally:
            self._fail_pending("the helper process stopped")

    def _fail_pending(self, message: str) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(WorkerError(message))

    # ------------------------------------------------------------ pacing

    @staticmethod
    def _signal(pid: int, sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(os.getpgid(pid), sig)

    def _pace(self) -> None:
        """Pause and resume the helper's process group so it only runs in short slices while audio plays."""
        while not self._stop.is_set():
            proc = self._proc
            pid = proc.pid if proc is not None and proc.returncode is None else None
            try:
                ration = bool(pid and self._pending and self.audio_playing())
            except Exception:  # a voice client mid-teardown
                ration = False
            if not ration:
                if self._paused and pid:
                    self._signal(pid, signal.SIGCONT)
                self._paused = False
                time.sleep(0.05)
                continue
            self._signal(pid, signal.SIGCONT)
            time.sleep(RUN_SECONDS)
            self._signal(pid, signal.SIGSTOP)
            self._paused = True
            time.sleep(PERIOD_SECONDS - RUN_SECONDS)
            self.paced_seconds += PERIOD_SECONDS
        proc = self._proc
        if self._paused and proc is not None:
            self._signal(proc.pid, signal.SIGCONT)


_WORKER: ExtractWorker | None = None


def set_worker(worker: ExtractWorker | None) -> None:
    global _WORKER
    _WORKER = worker


def get_worker() -> ExtractWorker | None:
    return _WORKER
