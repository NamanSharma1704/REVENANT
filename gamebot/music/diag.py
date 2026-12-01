"""A short history of music problems, newest last, shown in /healthz.

Each entry has the time, a kind ("skipped", "stream cut", "lookup retried",
"youtube refused") and the error text with video ids and links removed, so
the public health page never reveals what anyone played.
"""

from __future__ import annotations

import collections
import time
from typing import Any

from gamebot.music.voice import without_ids

PROBLEMS: collections.deque[dict[str, str]] = collections.deque(maxlen=10)


def note(kind: str, text: str) -> None:
    PROBLEMS.append({
        "at": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "kind": kind,
        "what": (without_ids(str(text)) or "")[:300],
    })


def recent() -> list[dict[str, Any]]:
    return list(PROBLEMS)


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
