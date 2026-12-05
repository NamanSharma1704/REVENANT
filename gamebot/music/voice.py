"""Voice connection with counters, so silent playback can be diagnosed from /healthz.

discord.py drops audio quietly in two places: a UDP send that fails is only
logged at debug level, and while Discord's end-to-end encryption (DAVE) is not
ready, frames go out unencrypted and listeners' apps discard them. These
counters and a short log of voice events make both visible without host logs.
Nothing here contains keys, tokens or song names.
"""

from __future__ import annotations

import collections
import logging
import math
import os
import re
import time
from pathlib import Path
from typing import Any

import discord

VOICE_LOGGERS = ("discord.voice_state", "discord.voice_client", "discord.player", "discord.gateway")
LOG_SIZE = 30


class SendTiming:
    """Gaps between audio packets for the current song.

    Discord expects one 20 ms packet every 20 ms. When the server stalls (a tiny
    cloud CPU being throttled, for example) packets go out late and listeners
    hear stutters or muffled patches, so long gaps are counted and the latest
    ones kept with the point in the song where they happened.
    """

    BIG_GAP_MS = 60
    HUGE_GAP_MS = 200

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.started = time.perf_counter()
        self.last: float | None = None
        self.frames = 0
        self.big_gaps = 0
        self.huge_gaps = 0
        self.max_gap_ms = 0.0
        self.recent: collections.deque[tuple[float, int]] = collections.deque(maxlen=12)
        self.stalls = 0  # times the player was this late and resumed at normal pace (see TrackedVoiceClient)
        self.stalled_ms = 0.0
        self.first_ms: int | None = None  # from play() to the first packet: FFmpeg starting and reaching YouTube

    def tick(self) -> None:
        now = time.perf_counter()
        if self.first_ms is None:
            self.first_ms = round((now - self.started) * 1000)
        if self.last is not None:
            gap = (now - self.last) * 1000
            self.max_gap_ms = max(self.max_gap_ms, gap)
            if gap > self.BIG_GAP_MS:
                self.big_gaps += 1
                self.recent.append((round(now - self.started, 1), round(gap)))
            if gap > self.HUGE_GAP_MS:
                self.huge_gaps += 1
        self.last = now
        self.frames += 1

    def absorbed(self, late_seconds: float) -> None:
        self.stalls += 1
        self.stalled_ms += late_seconds * 1000

    def summary(self) -> dict[str, Any]:
        return {
            "frames": self.frames,
            "first_packet_ms": self.first_ms,
            "stalls_absorbed": self.stalls,
            "stalled_ms": round(self.stalled_ms),
            f"gaps_over_{self.BIG_GAP_MS}ms": self.big_gaps,
            f"gaps_over_{self.HUGE_GAP_MS}ms": self.huge_gaps,
            "max_gap_ms": round(self.max_gap_ms),
            "recent_gaps_at_second": [list(g) for g in self.recent],
        }


class TrackedVoiceClient(discord.VoiceClient):
    """discord.VoiceClient that counts what it sends and how evenly it sends it.

    It also stops discord.py from rushing after a stall. Its audio player keeps a fixed clock, one
    packet per 20 ms since the song started; when the server stalls (a CPU squeeze, a garbage
    collection), it sends every missed packet back to back until it is on time again, and listeners'
    apps play that burst sped up: on 5 Dec the music audibly went fast after a 2.7 s stall. Moving
    the clock forward instead turns a stall into a short pause.
    """

    # Late by more than this (2 packets), the player resumes at normal pace instead of catching up. A burst
    # fills the listener's buffer, which Discord drains by speeding the audio up, only about 100 ms per
    # second, so even a few extra packets can be heard as a faster stretch.
    CATCH_UP_LIMIT = 0.04

    def __init__(self, client: discord.Client, channel: discord.abc.Connectable) -> None:
        super().__init__(client, channel)
        self.packets_sent = 0
        self.packets_failed = 0
        self.frames_without_e2ee = 0
        self.last_send_error: str | None = None
        self.timing = SendTiming()

    def play(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        self.timing.reset()
        return super().play(*args, **kwargs)

    def pause(self) -> None:
        super().pause()
        self.timing.last = None  # a pause is not a stall

    def resume(self) -> None:
        self.timing.last = None
        super().resume()

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> None:  # type: ignore[override]
        self.timing.tick()
        self._no_catch_up()
        super().send_audio_packet(data, encode=encode)

    def _no_catch_up(self) -> None:
        """Called by discord.py's AudioPlayer just before it sends packet number `loops`.

        After sending it, the player sleeps until `_start + DELAY * (loops + 2)`: packet k is due at
        `_start + DELAY * (k + 1)`. If this one is later than CATCH_UP_LIMIT, move `_start` on by the
        delay, so the next packet waits its normal 20 ms instead of following at once.
        """
        player = getattr(self, "_player", None)
        start, loops, delay = getattr(player, "_start", None), getattr(player, "loops", 0), getattr(player, "DELAY", None)
        if start is None or not loops or not delay:
            return
        late = time.perf_counter() - (start + delay * (loops + 1))
        if late > self.CATCH_UP_LIMIT:
            player._start = start + late  # type: ignore[union-attr]
            self.timing.absorbed(late)

    def create_connection_state(self):  # type: ignore[override]
        state = super().create_connection_state()
        original = state.send_packet

        def send_packet(packet: bytes) -> None:
            try:
                original(packet)
            except OSError as exc:
                self.packets_failed += 1
                self.last_send_error = f"{type(exc).__name__}: {exc}"[:200]
                raise
            self.packets_sent += 1

        state.send_packet = send_packet  # type: ignore[method-assign]
        return state

    def _get_voice_packet(self, data: bytes):  # type: ignore[override]
        conn = self._connection
        if conn.dave_protocol_version and not conn.can_encrypt:
            self.frames_without_e2ee += 1  # listeners drop these while encryption is required
        return super()._get_voice_packet(data)


def voice_diagnostics(voice: Any, guild: discord.Guild) -> dict[str, Any]:
    if voice is None:
        return {"connected": False}
    conn = getattr(voice, "_connection", None)
    dave = getattr(conn, "dave_session", None)
    audio = getattr(voice, "_player", None)
    me = getattr(guild, "me", None)
    state = getattr(me, "voice", None)
    channel = getattr(voice, "channel", None)
    try:
        perms = channel.permissions_for(me) if channel is not None and me is not None else None
    except Exception:  # partial objects while reconnecting
        perms = None
    latency = getattr(voice, "latency", float("inf"))
    info: dict[str, Any] = {
        "connected": voice.is_connected(),
        "playing": voice.is_playing(),
        "paused": voice.is_paused(),
        "frames_played": getattr(audio, "loops", None),
        "packets_sent": getattr(voice, "packets_sent", None),
        "packets_failed": getattr(voice, "packets_failed", None),
        "last_send_error": getattr(voice, "last_send_error", None),
        "frames_without_e2ee": getattr(voice, "frames_without_e2ee", None),
        "transport_mode": getattr(voice, "mode", None) if isinstance(getattr(voice, "mode", None), str) else None,
        "latency_ms": round(latency * 1000) if math.isfinite(latency) else None,
        "dave_version": getattr(conn, "dave_protocol_version", None),
        "dave_status": str(dave.status).rsplit(".", 1)[-1] if dave is not None else None,
        "dave_ready": bool(getattr(conn, "can_encrypt", False)),
        "dave_pending_transitions": len(getattr(conn, "dave_pending_transitions", {}) or {}),
        "bot_server_muted": getattr(state, "mute", None),
        "bot_suppressed": getattr(state, "suppress", None),
        "can_speak": getattr(perms, "speak", None),
        "can_use_voice_activity": getattr(perms, "use_voice_activation", None),
    }
    timing = getattr(voice, "timing", None)
    if isinstance(timing, SendTiming):
        info["send_timing"] = timing.summary()
    if dave is not None and getattr(dave, "ready", False):
        try:
            stats = dave.get_encryption_stats()
            info["e2ee_encrypted"] = stats.successes
            info["e2ee_failed"] = stats.failures
            info["e2ee_missing_keys"] = stats.missing_keys
        except Exception:  # stats are optional
            pass
    return info


def cpu_stats() -> dict[str, Any] | None:
    """The container's CPU limit and how often it was paused for using it up (Linux cgroups; None elsewhere)."""
    try:
        v2 = Path("/sys/fs/cgroup/cpu.stat")
        if v2.exists():
            stat = dict(line.split()[:2] for line in v2.read_text().splitlines() if len(line.split()) >= 2)
            quota, period = (Path("/sys/fs/cgroup/cpu.max").read_text().split() + ["100000"])[:2]
            limit = None if quota == "max" else round(int(quota) / int(period), 3)
            return {
                "cpu_limit": limit,
                "cores": sorted(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None,
                "periods": int(stat.get("nr_periods", 0)),
                "throttled_periods": int(stat.get("nr_throttled", 0)),
                "throttled_ms": int(stat.get("throttled_usec", 0)) // 1000,
                "used_ms": int(stat.get("usage_usec", 0)) // 1000,
            }
        for base in (Path("/sys/fs/cgroup/cpu"), Path("/sys/fs/cgroup/cpu,cpuacct")):
            if (base / "cpu.stat").exists():
                stat = dict(line.split()[:2] for line in (base / "cpu.stat").read_text().splitlines())
                quota = int((base / "cpu.cfs_quota_us").read_text())
                period = int((base / "cpu.cfs_period_us").read_text())
                return {
                    "cpu_limit": None if quota < 0 else round(quota / period, 3),
                    "periods": int(stat.get("nr_periods", 0)),
                    "throttled_periods": int(stat.get("nr_throttled", 0)),
                    "throttled_ms": int(stat.get("throttled_time", 0)) // 1_000_000,
                    "used_ms": None,
                }
    except (OSError, ValueError):
        return None
    return None


def _keyed(path: Path) -> dict[str, int]:
    """A cgroup file of "name number" lines."""
    out = {}
    for line in path.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def _mb(value: int | str) -> int:
    return int(value) // (1024 * 1024)


def memory_stats(root: Path = Path("/sys/fs/cgroup")) -> dict[str, Any] | None:
    """The whole container's memory against its limit (Linux cgroups; None elsewhere).

    The bot's own memory_mb leaves out the helper, wireproxy and FFmpeg. `anon_mb` is what the
    processes really hold; `file_mb` is file cache the kernel drops before it runs out. `oom_kills`
    counts processes the kernel killed for memory (a helper or FFmpeg can die that way while the
    bot itself keeps running).
    """
    try:
        if (root / "memory.current").exists():  # cgroup v2
            limit = (root / "memory.max").read_text().strip()
            stat = _keyed(root / "memory.stat")
            info: dict[str, Any] = {
                "limit_mb": None if limit == "max" else _mb(limit),
                "used_mb": _mb((root / "memory.current").read_text().strip()),
                "peak_mb": _mb((root / "memory.peak").read_text().strip()) if (root / "memory.peak").exists() else None,
                "anon_mb": _mb(stat.get("anon", 0)),
                "file_mb": _mb(stat.get("file", 0)),
            }
            if (root / "memory.events").exists():
                info["oom_kills"] = _keyed(root / "memory.events").get("oom_kill", 0)
            return info
        v1 = root / "memory"
        if (v1 / "memory.usage_in_bytes").exists():
            limit_bytes = int((v1 / "memory.limit_in_bytes").read_text())
            stat = _keyed(v1 / "memory.stat")
            info = {
                "limit_mb": None if limit_bytes >= 1 << 60 else _mb(limit_bytes),  # "no limit" is a huge number
                "used_mb": _mb((v1 / "memory.usage_in_bytes").read_text().strip()),
                "peak_mb": _mb((v1 / "memory.max_usage_in_bytes").read_text().strip()),
                "anon_mb": _mb(stat.get("total_rss", stat.get("rss", 0))),
                "file_mb": _mb(stat.get("total_cache", stat.get("cache", 0))),
            }
            if (v1 / "memory.oom_control").exists():
                info["oom_kills"] = _keyed(v1 / "memory.oom_control").get("oom_kill", 0)
            return info
    except (OSError, ValueError):
        return None
    return None


def process_cpu_ms(pid: int | None, *, children: bool = False, proc: Path = Path("/proc")) -> int | None:
    """CPU time a process has used so far, in ms (Linux; None elsewhere or when it is gone).

    `children` adds what its finished child processes used (the helper's JavaScript runtime).
    """
    if not pid:
        return None
    try:
        text = (proc / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
        fields = text[text.rindex(")") + 2:].split()  # after the command name, which may hold spaces
        ticks = int(fields[11]) + int(fields[12])  # utime, stime
        if children:
            ticks += int(fields[13]) + int(fields[14])  # cutime, cstime
        return ticks * 1000 // os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def process_memory_mb(pid: int | None, proc: Path = Path("/proc")) -> int | None:
    """Resident memory of one process (Linux; None elsewhere or when it is gone)."""
    if not pid:
        return None
    try:
        for line in (proc / str(pid) / "status").read_text(encoding="ascii", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def without_ids(text: str | None) -> str | None:
    """An error message with video ids and links removed (so /healthz never reveals what was played)."""
    if not text:
        return text
    text = re.sub(r"https?://\S+", "<link>", text)
    return re.sub(r"\[(\w+)\] [\w-]{6,}: ", r"[\1] ", text)[:300]


class VoiceLog(logging.Handler):
    """Keeps the last few voice-related log lines (INFO and above) for /healthz."""

    _installed: VoiceLog | None = None

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.lines: collections.deque[str] = collections.deque(maxlen=LOG_SIZE)

    @classmethod
    def install(cls) -> VoiceLog:
        if cls._installed is None:
            cls._installed = cls()
            for name in VOICE_LOGGERS:
                logging.getLogger(name).addHandler(cls._installed)
        return cls._installed

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "discord.gateway" and "voice" not in record.getMessage().lower():
            return  # the main gateway's lines (session ids) are not voice related
        try:
            text = record.getMessage()
        except Exception:
            return
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            text += f" | {type(exc).__name__}: {exc}"
        stamp = time.strftime("%H:%M:%S", time.gmtime(record.created))
        self.lines.append(f"{stamp} {record.levelname} {record.name.split('.')[-1]}: {text}"[:300])
