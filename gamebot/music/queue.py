"""The song queue for one server. Pure logic with no Discord calls, so it is easy to test."""

from __future__ import annotations

import itertools
import random

from gamebot.music.models import Track

LOOP_MODES = ("off", "track", "queue")
LOOP_LABELS = {"off": "Off", "track": "Song", "queue": "Queue"}
MAX_QUEUE = 500


class MusicQueue:
    def __init__(self, limit: int = MAX_QUEUE) -> None:
        self.upcoming: list[Track] = []
        self.current: Track | None = None
        self.loop = "off"
        self.limit = limit
        self._ids = itertools.count(1)

    def add(self, tracks: list[Track], *, front: bool = False) -> tuple[int, int]:
        """Queue tracks. Returns (how many fit, 1-based position of the first one)."""
        room = max(0, self.limit - len(self.upcoming))
        tracks = tracks[:room]
        for track in tracks:
            track.uid = next(self._ids)
        if front:
            self.upcoming[0:0] = tracks
            return len(tracks), 1
        position = len(self.upcoming) + 1
        self.upcoming.extend(tracks)
        return len(tracks), position

    def advance(self, *, skipped: bool = False) -> Track | None:
        """Move to the next song, honouring the loop mode. Skipping always leaves the current song."""
        finished = self.current
        if finished is not None and self.loop == "track" and not skipped:
            return finished
        if finished is not None and self.loop == "queue":
            self.upcoming.append(finished)
        self.current = self.upcoming.pop(0) if self.upcoming else None
        return self.current

    def peek(self) -> Track | None:
        """The song that will play after the current one."""
        if self.loop == "track" and self.current is not None:
            return self.current
        if self.upcoming:
            return self.upcoming[0]
        if self.loop == "queue":
            return self.current
        return None

    def peek_ahead(self, count: int) -> list[Track]:
        """The next `count` songs after the current one, nearest first (fewer near the end of the queue)."""
        if self.loop == "track" and self.current is not None:
            return [self.current]
        ahead = list(self.upcoming[:count])
        if len(ahead) < count and self.loop == "queue" and self.current is not None:
            ahead.append(self.current)  # the queue starts over with this one
        return ahead[:count]

    def cycle_loop(self) -> str:
        self.loop = LOOP_MODES[(LOOP_MODES.index(self.loop) + 1) % len(LOOP_MODES)]
        return self.loop

    def shuffle(self) -> int:
        random.shuffle(self.upcoming)
        return len(self.upcoming)

    def remove(self, position: int) -> Track | None:
        """Remove the song at a 1-based queue position."""
        if 1 <= position <= len(self.upcoming):
            return self.upcoming.pop(position - 1)
        return None

    def clear(self) -> None:
        self.upcoming.clear()
        self.current = None
        self.loop = "off"

    def seconds_left(self) -> float:
        """Known total length of the upcoming songs."""
        return sum(t.duration or 0 for t in self.upcoming)
