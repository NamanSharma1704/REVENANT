"""Short histories of music problems and of the latest songs, newest last, shown in /healthz.

A problem has the time, a kind ("skipped", "stream cut", "stalled", "lookup
retried", "youtube refused", "voice lost", "player crashed", "play failed",
"join failed") and the error text. A song entry says how it ended ("finished",
"skipped", "cut short", ...) with how long it waited for audio, how long it
played and how evenly the audio went out. Video ids, links and quoted search
text are removed and song names never stored, so the public health page never
reveals what anyone played.
"""

from __future__ import annotations

import collections
import re
import time
from typing import Any

from gamebot.music.voice import without_ids

PROBLEMS: collections.deque[dict[str, str]] = collections.deque(maxlen=20)
SONGS: collections.deque[dict[str, Any]] = collections.deque(maxlen=15)

_QUOTED = re.compile(r'"[^"\n]*"')  # yt-dlp quotes the search text: query "artist title" page 1


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())


def scrub(text: str | None) -> str:
    """Error text without video ids, links or quoted search text."""
    return _QUOTED.sub('"…"', without_ids(str(text or "")) or "")[:300]


def note(kind: str, text: str) -> None:
    PROBLEMS.append({"at": _now(), "kind": kind, "what": scrub(text)})


def recent() -> list[dict[str, Any]]:
    return list(PROBLEMS)


def song(outcome: str, **details: Any) -> None:
    """One song (or one attempt at it): how it ended, never what it was. Details that are None are left out."""
    entry: dict[str, Any] = {"at": _now(), "outcome": outcome}
    entry.update({key: value for key, value in details.items() if value is not None})
    SONGS.append(entry)


def recent_songs() -> list[dict[str, Any]]:
    return list(SONGS)


class TailBuffer:
    """The end of FFmpeg's error output; discord.py writes it here from its stderr reader thread."""

    def __init__(self, size: int = 2000) -> None:
        self.data = bytearray()
        self.size = size

    def write(self, data: bytes) -> int:
        self.data += data
        del self.data[: -self.size]
        return len(data)

    def last_line(self) -> str:
        lines = [line.strip() for line in self.data.decode("utf-8", "ignore").splitlines() if line.strip()]
        return lines[-1][:200] if lines else ""
