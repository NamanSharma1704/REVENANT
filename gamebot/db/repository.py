"""All SQL lives here. Services call these methods; nothing else touches SQL.

Every write method opens ``db.transaction()``. Because transactions are
re-entrant per task, a service can wrap several calls in one outer
transaction to make a whole sync step atomic.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

from gamebot.db.database import Database
from gamebot.models import (
    Deal,
    EpicFreeGame,
    GamePassArticle,
    GamePassEntry,
    deal_from_dict,
    epic_from_dict,
    to_jsonable,
)

GUILD_CHANNEL_COLUMNS = {
    "epic": "epic_channel_id",
    "deals": "deals_channel_id",
    "gp_added": "gp_added_channel_id",
    "gp_leaving": "gp_leaving_channel_id",
    "gp_upcoming": "gp_upcoming_channel_id",
}


def ts(value: datetime) -> str:
    """Canonical timestamp string (UTC, second precision) so string comparison works."""
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _json(value: Any) -> str:
    return json.dumps(to_jsonable(value), ensure_ascii=False, separators=(",", ":"))


class Repository:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ guild settings

    async def get_guild(self, guild_id: int) -> dict[str, Any] | None:
        row = await self.db.fetchone("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        return dict(row) if row else None

    async def _ensure_guild(self, guild_id: int, now: datetime) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO guild_settings (guild_id, created_at, updated_at) VALUES (?, ?, ?)",
            (guild_id, ts(now), ts(now)),
        )

    async def set_guild_channel(self, guild_id: int, feed: str, channel_id: int | None, now: datetime) -> None:
        column = GUILD_CHANNEL_COLUMNS[feed]  # whitelist: never interpolate user input
        async with self.db.transaction():
            await self._ensure_guild(guild_id, now)
            await self.db.execute(
                f"UPDATE guild_settings SET {column} = ?, updated_at = ? WHERE guild_id = ?",
                (channel_id, ts(now), guild_id),
            )

    async def set_guild_reminders(self, guild_id: int, enabled: bool, now: datetime) -> None:
        async with self.db.transaction():
            await self._ensure_guild(guild_id, now)
            await self.db.execute(
                "UPDATE guild_settings SET leaving_reminders = ?, updated_at = ? WHERE guild_id = ?",
                (int(enabled), ts(now), guild_id),
            )

    async def delete_guild(self, guild_id: int) -> None:
        await self.db.execute("DELETE FROM guild_settings WHERE guild_id = ?", (guild_id,))

    async def guild_targets(self, feed: str, reminders_only: bool = False) -> list[tuple[int, int]]:
        column = GUILD_CHANNEL_COLUMNS[feed]
        sql = f"SELECT guild_id, {column} AS channel_id FROM guild_settings WHERE {column} IS NOT NULL"
        if reminders_only:
            sql += " AND leaving_reminders = 1"
        return [(r["guild_id"], r["channel_id"]) for r in await self.db.fetchall(sql)]

    # ------------------------------------------------------------------ sync status / locks

    async def record_sync(
        self,
        source: str,
        *,
        ok: bool,
        started: datetime,
        duration_ms: int,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        if ok:
            await self.db.execute(
                """INSERT INTO sync_status (source, last_attempt_at, last_success_at, last_error,
                                            last_duration_ms, last_result, consecutive_failures)
                   VALUES (?, ?, ?, NULL, ?, ?, 0)
                   ON CONFLICT (source) DO UPDATE SET
                     last_attempt_at = excluded.last_attempt_at,
                     last_success_at = excluded.last_success_at,
                     last_error = NULL,
                     last_duration_ms = excluded.last_duration_ms,
                     last_result = excluded.last_result,
                     consecutive_failures = 0""",
                (source, ts(started), ts(started), duration_ms, result),
            )
        else:
            await self.db.execute(
                """INSERT INTO sync_status (source, last_attempt_at, last_error, last_duration_ms,
                                            consecutive_failures)
                   VALUES (?, ?, ?, ?, 1)
                   ON CONFLICT (source) DO UPDATE SET
                     last_attempt_at = excluded.last_attempt_at,
                     last_error = excluded.last_error,
                     last_duration_ms = excluded.last_duration_ms,
                     consecutive_failures = sync_status.consecutive_failures + 1""",
                (source, ts(started), (error or "unknown error")[:500], duration_ms),
            )

    async def sync_statuses(self) -> dict[str, dict[str, Any]]:
        rows = await self.db.fetchall("SELECT * FROM sync_status")
        return {r["source"]: dict(r) for r in rows}

    async def acquire_lock(self, name: str, owner: str, ttl_seconds: int, now: datetime) -> bool:
        async with self.db.transaction():
            await self.db.execute(
                """INSERT INTO job_locks (name, owner, expires_at) VALUES (?, ?, ?)
                   ON CONFLICT (name) DO UPDATE SET owner = excluded.owner, expires_at = excluded.expires_at
                   WHERE job_locks.expires_at < ? OR job_locks.owner = ?""",
                (name, owner, ts(now + timedelta(seconds=ttl_seconds)), ts(now), owner),
            )
            row = await self.db.fetchone("SELECT owner FROM job_locks WHERE name = ?", (name,))
        return bool(row and row["owner"] == owner)

    async def release_lock(self, name: str, owner: str) -> None:
        await self.db.execute("DELETE FROM job_locks WHERE name = ? AND owner = ?", (name, owner))

    # ------------------------------------------------------------------ notifications (outbox)

    async def enqueue(self, kind: str, dedup_key: str, payload: Any, now: datetime, group_key: str | None = None) -> bool:
        """Queue a notification. Returns False if (kind, dedup_key) was already queued."""
        new_id = await self.db.insert(
            """INSERT OR IGNORE INTO notifications (kind, dedup_key, group_key, payload, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (kind, dedup_key, group_key, _json(payload), ts(now)),
        )
        return new_id is not None

    async def pending_notifications(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT * FROM notifications WHERE dispatched_at IS NULL ORDER BY id LIMIT ?", (limit,)
        )
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    async def delivered_guilds(self, notification_ids: list[int]) -> dict[int, set[int]]:
        """notification id -> guild ids that already got it (sent or permanently failed)."""
        if not notification_ids:
            return {}
        marks = ",".join("?" for _ in notification_ids)
        rows = await self.db.fetchall(
            f"SELECT notification_id, guild_id FROM notification_deliveries WHERE notification_id IN ({marks})",
            notification_ids,
        )
        result: dict[int, set[int]] = {i: set() for i in notification_ids}
        for r in rows:
            result[r["notification_id"]].add(r["guild_id"])
        return result

    async def record_delivery(
        self,
        notification_ids: list[int],
        guild_id: int,
        channel_id: int,
        now: datetime,
        *,
        message_id: int | None = None,
        error: str | None = None,
    ) -> None:
        async with self.db.transaction() as conn:
            await conn.executemany(
                """INSERT OR REPLACE INTO notification_deliveries
                   (notification_id, guild_id, channel_id, message_id, status, error, sent_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (nid, guild_id, channel_id, message_id, "failed" if error else "sent", error, ts(now))
                    for nid in notification_ids
                ],
            )

    async def finish_notifications(self, notification_ids: list[int], now: datetime, *, dispatched: bool) -> None:
        if not notification_ids:
            return
        marks = ",".join("?" for _ in notification_ids)
        if dispatched:
            await self.db.execute(
                f"UPDATE notifications SET dispatched_at = ?, attempts = attempts + 1 WHERE id IN ({marks})",
                [ts(now), *notification_ids],
            )
        else:
            await self.db.execute(
                f"UPDATE notifications SET attempts = attempts + 1 WHERE id IN ({marks})", notification_ids
            )

    async def discard_pending(self, kinds: tuple[str, ...] | list[str], now: datetime) -> int:
        """Mark pending notifications of these kinds as handled without sending them."""
        if not kinds:
            return 0
        marks = ",".join("?" for _ in kinds)
        return await self.db.execute(
            f"UPDATE notifications SET dispatched_at = ? WHERE dispatched_at IS NULL AND kind IN ({marks})",
            [ts(now), *kinds],
        )

    async def notification_counts(self) -> dict[str, int]:
        row = await self.db.fetchone(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN dispatched_at IS NULL THEN 1 ELSE 0 END) AS pending
               FROM notifications"""
        )
        return {"total": row["total"] or 0, "pending": row["pending"] or 0} if row else {"total": 0, "pending": 0}

    # ------------------------------------------------------------------ Epic

    async def upsert_epic(self, game: EpicFreeGame, now: datetime) -> bool:
        """Store a giveaway. Returns True if it was not known before."""
        async with self.db.transaction():
            existing = await self.db.fetchone("SELECT 1 FROM epic_giveaways WHERE promo_key = ?", (game.promo_key,))
            await self.db.execute(
                """INSERT INTO epic_giveaways (promo_key, offer_id, title, start_at, end_at, is_free_to_play,
                                               data, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (promo_key) DO UPDATE SET
                     title = excluded.title, end_at = excluded.end_at, data = excluded.data,
                     is_free_to_play = excluded.is_free_to_play, last_seen = excluded.last_seen""",
                (
                    game.promo_key, game.offer_id, game.title, ts(game.start), ts(game.end),
                    int(game.is_free_to_play), _json(game), ts(now), ts(now),
                ),
            )
        return existing is None

    async def epic_active(self, now: datetime) -> list[EpicFreeGame]:
        """Giveaways that have not ended yet, with status recomputed for ``now``."""
        rows = await self.db.fetchall(
            "SELECT data FROM epic_giveaways WHERE end_at > ? ORDER BY start_at, title", (ts(now),)
        )
        games = []
        for r in rows:
            game = epic_from_dict(json.loads(r["data"]))
            games.append(replace(game, status="current" if game.start <= now else "upcoming"))
        return games

    # ------------------------------------------------------------------ Deals

    async def upsert_deal(self, deal: Deal, now: datetime) -> dict[str, Any] | None:
        """Store the latest price and log price changes. Returns the previous row, if any."""
        key = (deal.source, deal.game_id, deal.shop_id)
        async with self.db.transaction():
            prev = await self.db.fetchone(
                "SELECT * FROM deals WHERE source = ? AND game_id = ? AND shop_id = ?", key
            )
            changed = (
                prev is None
                or prev["price_minor"] != deal.price.amount_minor
                or prev["currency"] != deal.price.currency
                or prev["regular_minor"] != deal.regular.amount_minor
            )
            await self.db.execute(
                """INSERT INTO deals (source, game_id, shop_id, title, price_minor, regular_minor, currency, cut,
                                      data, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (source, game_id, shop_id) DO UPDATE SET
                     title = excluded.title, price_minor = excluded.price_minor,
                     regular_minor = excluded.regular_minor, currency = excluded.currency, cut = excluded.cut,
                     data = excluded.data, last_seen = excluded.last_seen""",
                (
                    *key, deal.title, deal.price.amount_minor, deal.regular.amount_minor, deal.price.currency,
                    deal.cut, _json(deal), ts(now), ts(now),
                ),
            )
            if changed:
                await self.db.execute(
                    """INSERT INTO price_history (source, game_id, shop_id, price_minor, regular_minor, currency,
                                                  cut, observed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (*key, deal.price.amount_minor, deal.regular.amount_minor, deal.price.currency, deal.cut, ts(now)),
                )
        return dict(prev) if prev else None

    async def mark_deal_announced(self, deal: Deal, now: datetime) -> None:
        await self.db.execute(
            """UPDATE deals SET announced_price_minor = ?, announced_at = ?
               WHERE source = ? AND game_id = ? AND shop_id = ?""",
            (deal.price.amount_minor, ts(now), deal.source, deal.game_id, deal.shop_id),
        )

    async def recent_deals(self, since: datetime, limit: int = 200) -> list[Deal]:
        rows = await self.db.fetchall(
            """SELECT data FROM deals WHERE last_seen >= ? AND cut > 0
               ORDER BY (currency = 'INR') DESC, first_seen DESC, cut DESC LIMIT ?""",
            (ts(since), limit),
        )
        return [deal_from_dict(json.loads(r["data"])) for r in rows]

    async def price_history(self, source: str, game_id: str, shop_id: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """SELECT * FROM price_history WHERE source = ? AND game_id = ? AND shop_id = ?
               ORDER BY observed_at DESC LIMIT ?""",
            (source, game_id, shop_id, limit),
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ Game Pass

    async def upsert_article(self, article: GamePassArticle, now: datetime) -> bool:
        """Store an article. Returns True if it is new."""
        new_id = await self.db.insert(
            """INSERT OR IGNORE INTO gamepass_articles (guid, url, title, published_at, categories, summary,
                                                        image_url, is_catalog_update, first_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                article.guid, article.url, article.title, ts(article.published), _json(article.categories),
                article.summary, article.image_url, int(article.is_catalog_update), ts(now),
            ),
        )
        return new_id is not None

    async def find_similar_entry(
        self, category: str, norm_title: str, event_date: date | None, window_days: int = 45
    ) -> dict[str, Any] | None:
        """An existing entry for the same game and category close to the same date."""
        if event_date is None:
            row = await self.db.fetchone(
                "SELECT * FROM gamepass_entries WHERE category = ? AND norm_title = ? ORDER BY id DESC LIMIT 1",
                (category, norm_title),
            )
            return dict(row) if row else None
        row = await self.db.fetchone(
            """SELECT * FROM gamepass_entries
               WHERE category = ? AND norm_title = ?
                 AND (event_date IS NULL OR event_date BETWEEN ? AND ?)
               ORDER BY id DESC LIMIT 1""",
            (
                category, norm_title,
                (event_date - timedelta(days=window_days)).isoformat(),
                (event_date + timedelta(days=window_days)).isoformat(),
            ),
        )
        return dict(row) if row else None

    async def insert_entry(
        self,
        entry: GamePassEntry,
        norm_title: str,
        article_guid: str | None,
        now: datetime,
        *,
        promoted_from: int | None = None,
        promoted: bool = False,
        reminder_7_sent: bool = False,
        reminder_2_sent: bool = False,
    ) -> int:
        new_id = await self.db.insert(
            """INSERT INTO gamepass_entries (category, title, norm_title, event_date, date_text, platforms, tiers,
                                             notes, article_guid, promoted_from, promoted, reminder_7_sent,
                                             reminder_2_sent, first_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.category, entry.title, norm_title, entry.date.isoformat() if entry.date else None,
                entry.date_text, _json(entry.platforms), _json(entry.tiers), _json(entry.notes), article_guid,
                promoted_from, int(promoted), int(reminder_7_sent), int(reminder_2_sent), ts(now),
            ),
        )
        assert new_id is not None
        return new_id

    async def update_entry_date(self, entry_id: int, event_date: date | None, date_text: str | None) -> None:
        await self.db.execute(
            "UPDATE gamepass_entries SET event_date = ?, date_text = ? WHERE id = ?",
            (event_date.isoformat() if event_date else None, date_text, entry_id),
        )

    async def due_upcoming(self, today: date) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """SELECT * FROM gamepass_entries
               WHERE category = 'upcoming' AND promoted = 0 AND event_date IS NOT NULL AND event_date <= ?
               ORDER BY event_date, id""",
            (today.isoformat(),),
        )
        return [dict(r) for r in rows]

    async def mark_promoted(self, entry_id: int) -> None:
        await self.db.execute("UPDATE gamepass_entries SET promoted = 1 WHERE id = ?", (entry_id,))

    async def leaving_needing_reminder(self, today: date, horizon_days: int = 7) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """SELECT * FROM gamepass_entries
               WHERE category = 'leaving' AND event_date BETWEEN ? AND ?
                 AND (reminder_7_sent = 0 OR reminder_2_sent = 0)
               ORDER BY event_date, title""",
            (today.isoformat(), (today + timedelta(days=horizon_days)).isoformat()),
        )
        return [dict(r) for r in rows]

    async def mark_reminded(self, entry_ids: list[int], *, two_day: bool) -> None:
        if not entry_ids:
            return
        marks = ",".join("?" for _ in entry_ids)
        sets = "reminder_7_sent = 1, reminder_2_sent = 1" if two_day else "reminder_7_sent = 1"
        await self.db.execute(f"UPDATE gamepass_entries SET {sets} WHERE id IN ({marks})", entry_ids)

    async def list_entries(
        self,
        category: str,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        include_undated: bool = False,
        newest_first: bool = False,
        exclude_promoted: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where = ["e.category = ?"]
        params: list[Any] = [category]
        date_clause = []
        if date_from:
            date_clause.append("e.event_date >= ?")
            params.append(date_from.isoformat())
        if date_to:
            date_clause.append("e.event_date <= ?")
            params.append(date_to.isoformat())
        if date_clause:
            clause = " AND ".join(date_clause)
            where.append(f"(({clause}) OR e.event_date IS NULL)" if include_undated else f"({clause})")
        elif not include_undated:
            where.append("e.event_date IS NOT NULL")
        if exclude_promoted:
            where.append("e.promoted = 0")
        order = "DESC" if newest_first else "ASC"
        rows = await self.db.fetchall(
            f"""SELECT e.*, a.url AS article_url, a.title AS article_title, a.published_at AS article_published,
                       COALESCE(e.image_url, (SELECT x.image_url FROM gamepass_entries x
                                              WHERE x.norm_title = e.norm_title AND x.image_url IS NOT NULL
                                              LIMIT 1)) AS artwork_url
                FROM gamepass_entries e LEFT JOIN gamepass_articles a ON a.guid = e.article_guid
                WHERE {" AND ".join(where)}
                ORDER BY e.event_date IS NULL, e.event_date {order}, e.title
                LIMIT ?""",
            [*params, limit],
        )
        return [dict(r) for r in rows]

    async def titles_missing_artwork(self, limit: int = 60) -> list[dict[str, Any]]:
        """Games (by normalised title) that have never had a completed artwork lookup."""
        rows = await self.db.fetchall(
            """SELECT norm_title, MIN(title) AS title FROM gamepass_entries
               GROUP BY norm_title HAVING MAX(image_checked) = 0
               ORDER BY MAX(id) DESC LIMIT ?""",
            (limit,),
        )
        return [dict(r) for r in rows]

    async def artwork_status(self, norm_titles: list[str]) -> dict[str, tuple[bool, str | None]]:
        """normalised title -> (lookup done, image url). Titles with no entries are left out."""
        if not norm_titles:
            return {}
        marks = ",".join("?" for _ in norm_titles)
        rows = await self.db.fetchall(
            f"""SELECT norm_title, MAX(image_checked) AS checked, MAX(image_url) AS url
                FROM gamepass_entries WHERE norm_title IN ({marks}) GROUP BY norm_title""",
            norm_titles,
        )
        return {r["norm_title"]: (bool(r["checked"]), r["url"]) for r in rows}

    async def set_artwork(self, norm_title: str, image_url: str | None) -> None:
        """Store a game's art on all its entries and mark the lookup done (even if nothing was found)."""
        await self.db.execute(
            "UPDATE gamepass_entries SET image_url = ?, image_checked = 1 WHERE norm_title = ?",
            (image_url, norm_title),
        )

    async def recent_articles(self, limit: int = 15) -> list[dict[str, Any]]:
        rows = await self.db.fetchall(
            """SELECT a.*,
                      SUM(CASE WHEN e.category = 'added' AND e.promoted_from IS NULL THEN 1 ELSE 0 END) AS n_added,
                      SUM(CASE WHEN e.category = 'upcoming' THEN 1 ELSE 0 END) AS n_upcoming,
                      SUM(CASE WHEN e.category = 'leaving' THEN 1 ELSE 0 END) AS n_leaving
               FROM gamepass_articles a LEFT JOIN gamepass_entries e ON e.article_guid = a.guid
               GROUP BY a.guid ORDER BY a.published_at DESC LIMIT ?""",
            (limit,),
        )
        return [dict(r) for r in rows]

    async def article(self, guid: str) -> dict[str, Any] | None:
        row = await self.db.fetchone("SELECT * FROM gamepass_articles WHERE guid = ?", (guid,))
        return dict(row) if row else None
