"""The rationed yt-dlp helper process: protocol, routing of background work, and pacing."""

import asyncio
import subprocess
import sys
import time

import pytest

from gamebot.music import extract_worker, worker, ytdl
from gamebot.music.ytdl import BACKGROUND, BotCheckError


async def test_helper_process_answers_and_reports_errors():
    helper = worker.ExtractWorker(lambda: False)
    try:
        assert await helper.ping(timeout=120)
        with pytest.raises(worker.WorkerError):
            await helper.extract("not a url at all", {"quiet": True, "skip_download": True})
        assert helper.health()["running"] and helper.health()["requests"] == 2
    finally:
        await helper.stop()
    assert not helper.health()["running"]


def test_replies_only_carry_what_the_bot_reads():
    info = {
        "title": "Song", "url": "https://a/b", "formats": [{"url": "x"}] * 50, "subtitles": {"en": []},
        "thumbnails": [{"url": f"https://i/{n}.jpg"} for n in range(10)],
        "requested_formats": [{"url": "https://a/v", "acodec": "none", "ext": "mp4", "vcodec": "avc1", "tbr": 900}],
        "entries": [{"title": "One", "formats": [1, 2, 3], "url": "https://y/1"}],
    }
    out = extract_worker.slim(info)
    assert "formats" not in out and "subtitles" not in out and out["title"] == "Song"
    assert [t["url"] for t in out["thumbnails"]] == ["https://i/7.jpg", "https://i/8.jpg", "https://i/9.jpg"]
    assert out["requested_formats"] == [{"url": "https://a/v", "acodec": "none", "ext": "mp4"}]
    assert out["entries"] == [{"title": "One", "url": "https://y/1"}]


class FakeHelper:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    async def extract(self, url, opts):
        self.calls.append(url)
        if self.error:
            raise worker.WorkerError(self.error)
        return {"title": "from helper"}


async def test_only_background_work_goes_to_the_helper(monkeypatch):
    helper = FakeHelper()
    monkeypatch.setattr(ytdl, "get_worker", lambda: helper)
    monkeypatch.setattr(ytdl, "_extract", lambda url, opts: {"title": "in the bot"})

    async def next_song():
        BACKGROUND.set(True)
        return await ytdl.ytdl_extract("https://soundcloud.com/a/b")

    assert (await asyncio.create_task(next_song()))["title"] == "from helper"
    assert (await ytdl.ytdl_extract("https://soundcloud.com/a/c"))["title"] == "in the bot"  # a song someone asked for
    assert helper.calls == ["https://soundcloud.com/a/b"]


async def test_helper_errors_keep_their_meaning(monkeypatch):
    monkeypatch.setattr(ytdl, "get_worker", lambda: FakeHelper("ERROR: [youtube] x: Sign in to confirm you're not a bot"))

    async def next_song():
        BACKGROUND.set(True)
        await ytdl.ytdl_extract("https://soundcloud.com/a/b")

    with pytest.raises(BotCheckError):
        await asyncio.create_task(next_song())


async def test_preparing_the_next_song_is_background_work(monkeypatch):
    from types import SimpleNamespace

    from gamebot.music import player as player_mod
    from gamebot.music.models import Stream, Track
    from gamebot.music.player import MusicManager

    seen = []

    async def fake_find(track):
        seen.append(BACKGROUND.get())
        return Stream(url="u")

    monkeypatch.setattr(player_mod, "find_stream", fake_find)
    guild = SimpleNamespace(id=1, voice_client=None, me=SimpleNamespace(id=99), get_member=lambda uid: None)
    player = MusicManager(bot=SimpleNamespace(), http=SimpleNamespace()).get_or_create(guild)
    await asyncio.create_task(player._background_fetch(Track(title="next", artwork="a")))
    await player._fetch(Track(title="now", artwork="a"))
    assert seen == [True, False]  # the next song is rationed; the song about to play is not


@pytest.mark.skipif(not worker.supported(), reason="pausing a process group needs POSIX signals")
async def test_pacing_limits_the_helper_while_audio_plays():
    """A busy child process gets only short slices of CPU while 'audio' is playing."""
    helper = worker.ExtractWorker(lambda: True)
    burn = "import time\nend = time.time() + 1.5\nwhile time.time() < end: pass\n"
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", burn, start_new_session=True)
    helper._proc = proc
    helper._pending[1] = asyncio.get_running_loop().create_future()  # pretend a request is in flight
    started = time.monotonic()
    import threading

    helper._pacer = threading.Thread(target=helper._pace, daemon=True)
    helper._pacer.start()
    await asyncio.sleep(1.0)
    helper._stop.set()
    helper._pacer.join(2)
    usage = subprocess.run(["ps", "-o", "time=", "-p", str(proc.pid)], capture_output=True, text=True).stdout.strip()
    proc.kill()
    await proc.wait()
    assert helper.paced_seconds > 0.5 and time.monotonic() - started < 3
    minutes, seconds = usage.split(":")[-2:] if ":" in usage else ("0", "0")
    assert int(minutes) * 60 + float(seconds) < 0.5  # far less than the second it wanted


async def test_an_idle_helper_can_be_parked_and_comes_back_on_the_next_request():
    """Plan 2.4: parking frees the process's memory; the helper still works afterwards."""
    helper = worker.ExtractWorker(lambda: False)
    try:
        assert await helper.ping(timeout=120)
        first = helper.pid
        assert first is not None and helper.idle
        assert await helper.park() is True
        assert helper.pid is None and not helper.health()["running"] and helper.health()["parked_when_idle"] == 1
        assert await helper.park() is False  # nothing left to stop
        assert await helper.ping(timeout=120)  # the next request starts a new process
        assert helper.pid not in (None, first) and helper.health()["restarts"] == 0  # parked, not crashed
    finally:
        await helper.stop()


async def test_a_busy_helper_is_never_parked():
    helper = worker.ExtractWorker(lambda: False)
    try:
        assert await helper.ping(timeout=120)
        helper._pending[99] = asyncio.get_running_loop().create_future()  # a lookup in flight
        assert not helper.idle and await helper.park() is False and helper.pid is not None
        helper._pending.clear()
    finally:
        await helper.stop()


def test_helper_runs_at_the_lowest_cpu_priority(monkeypatch):
    """So within its slices the bot's audio thread always gets the CPU first."""
    import os

    calls = []
    monkeypatch.setattr(worker.os, "setpriority", lambda which, pid, value: calls.append((pid, value)), raising=False)
    monkeypatch.setattr(worker.os, "PRIO_PROCESS", getattr(os, "PRIO_PROCESS", 0), raising=False)
    assert worker.lower_priority(4321) is True and calls == [(4321, 19)]

    def refused(which, pid, value):
        raise PermissionError("not allowed")

    monkeypatch.setattr(worker.os, "setpriority", refused)
    assert worker.lower_priority(4321) is False
    monkeypatch.delattr(worker.os, "setpriority")
    assert worker.lower_priority(4321) is False  # Windows


def test_helper_is_kept_on_one_cpu_core(monkeypatch):
    """A 4 ms slice must not become 4 ms on each of several cores (gaps every 100 ms on 5 Dec)."""
    pinned = []
    monkeypatch.setattr(worker.os, "sched_getaffinity", lambda pid: {0, 1, 2, 3}, raising=False)
    monkeypatch.setattr(worker.os, "sched_setaffinity", lambda pid, cpus: pinned.append((pid, set(cpus))), raising=False)
    assert worker.pin_to_one_cpu(4321) is True and pinned == [(4321, {3})]
    monkeypatch.delattr(worker.os, "sched_setaffinity")
    assert worker.pin_to_one_cpu(4321) is False  # Windows and macOS


async def test_a_new_helper_process_is_limited_before_it_loads_anything(monkeypatch):
    applied = []

    class FakeStdout:
        async def readline(self):
            return b""

    class FakeProc:
        pid, returncode, stdout, stdin = 4321, None, FakeStdout(), None

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(worker, "lower_priority", lambda pid: applied.append(("nice", pid)))
    monkeypatch.setattr(worker, "pin_to_one_cpu", lambda pid: applied.append(("one core", pid)))
    monkeypatch.setattr(worker, "supported", lambda: False)  # no pacing thread in this test
    helper = worker.ExtractWorker(lambda: False)
    await helper.start()
    assert applied == [("nice", 4321), ("one core", 4321)]
    assert worker.RUN_SECONDS <= 0.006
