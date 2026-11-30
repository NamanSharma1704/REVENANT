"""Xbox Game Pass: article ingestion, upcoming-to-added promotion and departure reminders."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from gamebot.config import Settings
from gamebot.db import Repository
from gamebot.integrations.artwork import ArtworkClient
from gamebot.integrations.xbox import XboxClient
from gamebot.models import GamePassArticle, GamePassEntry
from gamebot.services import SyncResult
from gamebot.textutil import normalize_title

log = logging.getLogger(__name__)

KIND_BY_CATEGORY = {"added": "gp_added", "upcoming": "gp_upcoming", "leaving": "gp_leaving"}
SIMILAR_WINDOW_DAYS = 45
# Catalog posts this recent are re-scanned every sync, so later edits to a post are picked up.
RESCAN_DAYS = 14


def _article_ref(article: GamePassArticle | dict[str, Any] | None) -> dict[str, Any] | None:
    if article is None:
        return None
    if isinstance(article, GamePassArticle):
        return {"title": article.title, "url": article.url, "published": article.published.isoformat()}
    return {"title": article.get("title"), "url": article.get("url"), "published": article.get("published_at")}


def entry_from_row(row: dict[str, Any]) -> GamePassEntry:
    return GamePassEntry(
        category=row["category"],
        title=row["title"],
        date=date.fromisoformat(row["event_date"]) if row.get("event_date") else None,
        date_text=row.get("date_text"),
        platforms=tuple(json.loads(row["platforms"])),
        tiers=tuple(json.loads(row["tiers"])),
        notes=tuple(json.loads(row["notes"])),
    )


class GamePassService:
    source = "xbox"

    def __init__(self, client: XboxClient, repo: Repository, settings: Settings, artwork: ArtworkClient | None = None) -> None:
        self.client = client
        self.repo = repo
        self.settings = settings
        self.artwork = artwork

    def today(self, now: datetime) -> date:
        return now.astimezone(self.settings.timezone).date()

    # ------------------------------------------------------------------ sync

    async def sync(self, now: datetime | None = None) -> SyncResult:
        now = now or datetime.now(timezone.utc)
        articles = await self.client.fetch_articles()
        result = SyncResult(found=len(articles))
        async with self.repo.db.transaction():
            # Oldest first, so de-duplication follows the order Xbox published things.
            for article in sorted(articles, key=lambda a: a.published):
                is_new = await self.repo.upsert_article(article, now)
                if is_new or (article.is_catalog_update and now - article.published <= timedelta(days=RESCAN_DAYS)):
                    result.new += await self._ingest(article, now)
            result.new += await self._promote_due_upcoming(now)
            result.new += await self._queue_leaving_reminders(now)
        catalog = sum(1 for a in articles if a.is_catalog_update)
        result.note = f"{catalog} catalog update post(s) in feed"
        # Outside the transaction: network lookups must not hold the database write lock.
        found = await self.fill_artwork()
        if found:
            result.note += f"; artwork found for {found} game(s)"
        return result

    async def fill_artwork(self, limit: int = 60) -> int:
        """Look up cover art for games that don't have it yet. Never fails the sync."""
        if self.artwork is None:
            return 0
        found = 0
        for row in await self.repo.titles_missing_artwork(limit):
            try:
                url, complete = await self.artwork.find(row["title"])
            except Exception:  # artwork is cosmetic; a bug here must not break Game Pass syncing
                log.exception("Artwork lookup crashed for %r", row["title"])
                continue
            if complete or url:
                await self.repo.set_artwork(row["norm_title"], url)
                found += bool(url)
        return found

    async def _ingest(self, article: GamePassArticle, now: datetime) -> int:
        today = self.today(now)
        fresh = now - article.published <= timedelta(hours=self.settings.gamepass_notify_max_age_hours)
        queued = 0
        ref = _article_ref(article)
        for entry in article.entries:
            norm = normalize_title(entry.title)
            existing = await self.repo.find_similar_entry(entry.category, norm, entry.date, SIMILAR_WINDOW_DAYS)
            if existing:
                # Already known (listed again, or the post was re-scanned). Follow date changes
                # for games not yet released so promotion happens on the right day.
                new_date = entry.date.isoformat() if entry.date else None
                if entry.category == "upcoming" and not existing["promoted"] and new_date and new_date != existing["event_date"]:
                    log.info("Game Pass date for %s moved %s -> %s", entry.title, existing["event_date"], new_date)
                    await self.repo.update_entry_date(existing["id"], entry.date, entry.date_text)
                continue

            days_left = (entry.date - today).days if entry.date else None
            notify = fresh
            reminder_7 = reminder_2 = False
            if entry.category == "leaving":
                if days_left is not None and days_left < 0:
                    notify = False
                # The announcement itself covers any reminder that is already due.
                reminder_7 = days_left is None or days_left < 0 or (notify and days_left <= 7)
                reminder_2 = days_left is None or days_left < 0 or (notify and days_left <= 2)
            elif entry.category == "upcoming" and entry.date is not None and entry.date <= today:
                notify = False  # already available; promotion handles it

            entry_id = await self.repo.insert_entry(
                entry, norm, article.guid, now, reminder_7_sent=reminder_7, reminder_2_sent=reminder_2
            )
            if notify:
                kind = KIND_BY_CATEGORY[entry.category]
                payload = {"entry": entry, "article": ref}
                if await self.repo.enqueue(kind, f"entry:{entry_id}", payload, now, group_key=f"{article.guid}|{kind}"):
                    queued += 1
        return queued

    async def _promote_due_upcoming(self, now: datetime) -> int:
        """Announced games whose official date has arrived become 'added'."""
        today = self.today(now)
        queued = 0
        for row in await self.repo.due_upcoming(today):
            await self.repo.mark_promoted(row["id"])
            entry = entry_from_row(row)
            added = GamePassEntry(
                category="added",
                title=entry.title,
                date=entry.date,
                date_text=entry.date_text,
                platforms=entry.platforms,
                tiers=entry.tiers,
                notes=entry.notes,
            )
            if await self.repo.find_similar_entry("added", row["norm_title"], entry.date, SIMILAR_WINDOW_DAYS):
                continue
            new_id = await self.repo.insert_entry(added, row["norm_title"], row["article_guid"], now, promoted_from=row["id"])
            # Only announce if we knew about it before (or right around) its date, not on a cold backfill.
            first_seen = datetime.fromisoformat(row["first_seen"]).astimezone(self.settings.timezone).date()
            if entry.date and entry.date >= first_seen - timedelta(days=1):
                article = await self.repo.article(row["article_guid"]) if row["article_guid"] else None
                payload = {"entry": added, "article": _article_ref(article), "promoted": True}
                if await self.repo.enqueue("gp_added", f"entry:{new_id}", payload, now, group_key=f"promoted|{entry.date}"):
                    queued += 1
        return queued

    async def _queue_leaving_reminders(self, now: datetime) -> int:
        today = self.today(now)
        by_date: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in await self.repo.leaving_needing_reminder(today, horizon_days=7):
            by_date[row["event_date"]].append(row)

        queued = 0
        for leave_iso, rows in by_date.items():
            days_left = (date.fromisoformat(leave_iso) - today).days
            two_day = days_left <= 2
            due = [r for r in rows if not (r["reminder_2_sent"] if two_day else r["reminder_7_sent"])]
            if not due:
                continue
            article = await self.repo.article(due[0]["article_guid"]) if due[0]["article_guid"] else None
            payload = {
                "leave_date": leave_iso,
                "days_left": days_left,
                "entries": [entry_from_row(r) for r in due],
                "article": _article_ref(article),
            }
            bucket = "2d" if two_day else "7d"
            if await self.repo.enqueue("gp_leaving_reminder", f"{leave_iso}:{bucket}", payload, now):
                queued += 1
            await self.repo.mark_reminded([r["id"] for r in due], two_day=two_day)
        return queued

    # ------------------------------------------------------------------ queries for commands

    async def recent_articles(self, limit: int = 15) -> list[dict[str, Any]]:
        return await self.repo.recent_articles(limit)

    async def added(self, now: datetime | None = None, days: int = 30) -> list[dict[str, Any]]:
        today = self.today(now or datetime.now(timezone.utc))
        return await self.repo.list_entries("added", date_from=today - timedelta(days=days), date_to=today, newest_first=True)

    async def leaving(self, now: datetime | None = None) -> list[dict[str, Any]]:
        today = self.today(now or datetime.now(timezone.utc))
        return await self.repo.list_entries("leaving", date_from=today)

    async def upcoming(self, now: datetime | None = None) -> list[dict[str, Any]]:
        today = self.today(now or datetime.now(timezone.utc))
        return await self.repo.list_entries(
            "upcoming", date_from=today + timedelta(days=1), include_undated=True, exclude_promoted=True
        )
