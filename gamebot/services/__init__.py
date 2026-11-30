"""Services: fetch from an integration, diff against the database, queue notifications.

Services never talk to Discord. They write notifications into the outbox
table and the Discord layer delivers them, which keeps both sides testable.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SyncResult:
    found: int = 0
    new: int = 0
    note: str | None = None

    def summary(self) -> str:
        text = f"{self.found} found, {self.new} new notification(s)"
        return f"{text}; {self.note}" if self.note else text
