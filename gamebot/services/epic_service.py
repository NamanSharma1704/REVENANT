"""Epic free games: sync and queries."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from gamebot.config import Settings
from gamebot.db import Repository
from gamebot.integrations.epic import EpicClient
from gamebot.models import EpicFreeGame
from gamebot.services import SyncResult

log = logging.getLogger(__name__)


class EpicService:
    source = "epic"

    def __init__(self, client: EpicClient, repo: Repository, settings: Settings) -> None:
        self.client = client
        self.repo = repo
        self.settings = settings

    def _visible(self, game: EpicFreeGame) -> bool:
        return self.settings.epic_include_free_to_play or not game.is_free_to_play

    async def sync(self, now: datetime | None = None) -> SyncResult:
        now = now or datetime.now(timezone.utc)
        games = await self.client.fetch_free_games(now)
        result = SyncResult(found=len(games))
        async with self.repo.db.transaction():
            for game in games:
                await self.repo.upsert_epic(game, now)
                if not self._visible(game):
                    continue
                # One "coming soon" post and one "free now" post per giveaway, never more.
                kind = "epic_current" if game.status == "current" else "epic_upcoming"
                # Games going free on the same day share one post (one heading).
                if await self.repo.enqueue(kind, game.promo_key, game, now, group_key=f"{kind}|{game.start.date()}"):
                    result.new += 1
        hidden = sum(1 for g in games if not self._visible(g))
        if hidden:
            result.note = f"{hidden} free-to-play title(s) skipped"
        return result

    async def current(self, now: datetime | None = None) -> list[EpicFreeGame]:
        now = now or datetime.now(timezone.utc)
        return [g for g in await self.repo.epic_active(now) if g.status == "current" and self._visible(g)]

    async def upcoming(self, now: datetime | None = None) -> list[EpicFreeGame]:
        now = now or datetime.now(timezone.utc)
        return [g for g in await self.repo.epic_active(now) if g.status == "upcoming" and self._visible(g)]
