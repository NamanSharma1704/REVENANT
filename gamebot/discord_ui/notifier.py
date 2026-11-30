"""Delivers queued notifications (the outbox) to every configured guild channel.

* Notifications that share a group key (e.g. all games from one Xbox post)
  go out as a single message.
* Each (notification, guild) delivery is recorded, so a crash mid-broadcast
  resumes without re-posting to guilds that already got it.
* Permanent failures (missing permissions, deleted channel) are recorded and
  not retried; transient failures are retried on the next dispatch, up to
  MAX_ATTEMPTS times.
* If no server has a channel for a feed yet (typically right after the first
  start), items wait up to WAIT_FOR_CHANNEL_HOURS for one to be configured.
* Items that are no longer true are dropped instead of posted: an ended Epic
  giveaway, a departure date that has passed, an expired deal.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

import aiohttp
import discord

from gamebot.config import Settings
from gamebot.db import Repository
from gamebot.discord_ui import embeds as E
from gamebot.models import deal_from_dict, epic_from_dict
from gamebot.textutil import normalize_title

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
WAIT_FOR_CHANNEL_HOURS = 24
# Game Pass posts wait this long at most for cover-art lookups to finish, then post anyway.
WAIT_FOR_ARTWORK_MINUTES = 10
NO_MENTIONS = discord.AllowedMentions.none()

# notification kind -> guild_settings feed name
FEED_BY_KIND = {
    "epic_current": "epic",
    "epic_upcoming": "epic",
    "deal": "deals",
    "gp_added": "gp_added",
    "gp_upcoming": "gp_upcoming",
    "gp_leaving": "gp_leaving",
    "gp_leaving_reminder": "gp_leaving",
}

# sync job name -> notification kinds it produces
KINDS_BY_SOURCE = {
    "epic": ("epic_current", "epic_upcoming"),
    "deals": ("deal",),
    "xbox": ("gp_added", "gp_upcoming", "gp_leaving", "gp_leaving_reminder"),
}


class ChannelUnusable(Exception):
    """The configured channel exists but cannot receive messages."""


def _entry_date(payload: dict[str, Any]) -> date | None:
    value = (payload.get("entry") or {}).get("date")
    return date.fromisoformat(value) if value else None


def is_stale(kind: str, payload: dict[str, Any], now: datetime, today: date) -> bool:
    """True when posting this notification now would state something no longer true."""
    if kind == "epic_current":
        return datetime.fromisoformat(payload["end"]) <= now
    if kind == "epic_upcoming":
        return datetime.fromisoformat(payload["start"]) <= now  # the "free now" post covers it
    if kind == "deal":
        expiry = payload.get("expiry")
        return bool(expiry and datetime.fromisoformat(expiry) <= now)
    if kind == "gp_leaving_reminder":
        return date.fromisoformat(payload["leave_date"]) < today
    if kind == "gp_leaving":
        leaves = _entry_date(payload)
        return bool(leaves and leaves < today)
    if kind == "gp_upcoming":
        arrives = _entry_date(payload)
        return bool(arrives and arrives <= today)  # the "now available" post covers it
    return False


def game_titles(kind: str, payloads: list[dict[str, Any]]) -> set[str]:
    """Normalised titles of the games in Game Pass notifications (empty for other kinds)."""
    if kind == "gp_leaving_reminder":
        return {normalize_title(e["title"]) for p in payloads for e in p.get("entries", [])}
    if kind.startswith("gp_"):
        return {normalize_title(p["entry"]["title"]) for p in payloads if p.get("entry")}
    return set()


@dataclass
class Outgoing:
    """One Discord message: optional text (the big source heading) plus up to 10 embeds."""

    embeds: list[discord.Embed]
    content: str | None = None


_HEADINGS = {
    "epic_current": "🎁 Epic Games · Free now",
    "epic_upcoming": "🎁 Epic Games · Free next",
    "gp_added": "🎮 Xbox Game Pass · Now available",
    "gp_upcoming": "🎮 Xbox Game Pass · Coming soon",
    "gp_leaving": "🎮 Xbox Game Pass · Leaving soon",
    "gp_leaving_reminder": "🎮 Xbox Game Pass · Last chance",
}


def heading_for(kind: str, payloads: list[dict[str, Any]]) -> str:
    """The big heading above a post (Discord markdown "##"). It names the source, so it
    is easy to tell Epic, Steam and Xbox posts apart in a busy channel."""
    if kind in ("epic_current", "epic_upcoming") and len(payloads) > 1:
        when = "now" if kind == "epic_current" else "next"
        return f"## 🎁 Epic Games · {len(payloads)} free games {when}"
    if kind == "deal":
        stores = {p.get("shop_name") or "Store" for p in payloads}
        noun = "deal" if len(payloads) == 1 else "deals"
        name = stores.pop() if len(stores) == 1 else "Game"
        return f"## 🏷️ {name} {noun}"
    return f"## {_HEADINGS[kind]}"


def build_messages(
    kind: str,
    payloads: list[dict[str, Any]],
    settings: Settings,
    today: date | None = None,
    artwork: dict[str, str] | None = None,
) -> list[Outgoing]:
    """Turn one notification group into Discord messages.

    The first message starts with a big heading naming the source; the cards
    below it then leave out their small header line, since it would repeat it.
    """
    if kind in ("epic_current", "epic_upcoming"):
        embeds = [E.epic_embed(epic_from_dict(p), show_source=False) for p in payloads]
    elif kind == "deal":
        mixed = len({p.get("shop_name") for p in payloads}) > 1  # then each card names its store
        embeds = [E.deal_embed(deal_from_dict(p), settings.show_usd_reference, show_source=mixed) for p in payloads]
    elif kind == "gp_leaving_reminder":
        embeds = [e for p in payloads for e in E.leaving_reminder_embeds(p, today, artwork, show_source=False)]
    elif kind in ("gp_added", "gp_upcoming", "gp_leaving"):
        embeds = E.gamepass_notification(kind, payloads, artwork, show_source=False)
    else:
        raise ValueError(f"Unknown notification kind {kind!r}")
    chunks = [embeds[i : i + 10] for i in range(0, len(embeds), 10)]
    return [Outgoing(chunk, heading_for(kind, payloads) if index == 0 else None) for index, chunk in enumerate(chunks)]


class Notifier:
    def __init__(self, client: discord.Client, repo: Repository, settings: Settings, webhooks: Any = None) -> None:
        self.client = client
        self.repo = repo
        self.settings = settings
        self.webhooks = webhooks  # DiscordSettingsStore: finds the bot's webhook in a channel
        self._lock = asyncio.Lock()
        self.held_kinds: set[str] = set()  # kinds not to deliver yet (see RestartSeeder)

    async def _send(self, guild_id: int, channel_id: int, messages: list[Outgoing]) -> tuple[int | None, int]:
        """Post messages; returns (last message id, messages sent).

        Uses the channel's webhook when there is one, because webhooks can post
        in read-only channels. Otherwise (or if the webhook was deleted) the bot
        posts as itself, which needs Send Messages and Embed Links.
        """
        done = 0
        last_id: int | None = None
        hook = await self.webhooks.find_webhook(guild_id, channel_id) if self.webhooks else None
        if hook is not None:
            user = getattr(self.client, "user", None)
            identity = {"username": user.display_name, "avatar_url": user.display_avatar.url} if user else {}
            try:
                for out in messages:
                    message = await hook.send(
                        content=out.content, embeds=out.embeds, allowed_mentions=NO_MENTIONS, wait=True, **identity
                    )
                    last_id, done = message.id, done + 1
                return last_id, done
            except discord.NotFound:
                log.info("Webhook in channel %s is gone; posting as the bot instead", channel_id)
                self.webhooks.forget_webhook(channel_id)
        channel = await self._channel(channel_id)
        for out in messages[done:]:  # never repeat what the webhook already posted
            message = await channel.send(content=out.content, embeds=out.embeds, allowed_mentions=NO_MENTIONS)
            last_id, done = message.id, done + 1
        return last_id, done

    async def _channel(self, channel_id: int) -> discord.abc.Messageable:
        channel = self.client.get_channel(channel_id)
        if channel is None:
            channel = await self.client.fetch_channel(channel_id)
        if not isinstance(channel, discord.abc.Messageable):
            raise ChannelUnusable("configured channel is not a text channel")
        return channel

    async def dispatch_pending(self, now: datetime | None = None) -> int:
        """Send everything in the outbox. Returns the number of messages sent."""
        if self._lock.locked():
            return 0  # another dispatch is running; it will pick these up
        async with self._lock:
            pending = [r for r in await self.repo.pending_notifications() if r["kind"] not in self.held_kinds]
            if not pending:
                return 0
            groups: OrderedDict[tuple[str, str], list[dict[str, Any]]] = OrderedDict()
            for row in pending:
                group = row["group_key"] or f"id:{row['id']}"
                groups.setdefault((row["kind"], group), []).append(row)

            now = now or datetime.now(timezone.utc)
            sent = 0
            for (kind, _), rows in groups.items():
                sent += await self._dispatch_group(kind, rows, now)
            return sent

    async def _dispatch_group(self, kind: str, rows: list[dict[str, Any]], now: datetime) -> int:
        today = now.astimezone(self.settings.timezone).date()
        stale = [r["id"] for r in rows if is_stale(kind, r["payload"], now, today)]
        if stale:
            log.info("Dropping %d stale %s notification(s) instead of posting them", len(stale), kind)
            await self.repo.finish_notifications(stale, now, dispatched=True)
            rows = [r for r in rows if r["id"] not in stale]
            if not rows:
                return 0

        ids = [r["id"] for r in rows]
        feed = FEED_BY_KIND[kind]
        targets = await self.repo.guild_targets(feed, reminders_only=(kind == "gp_leaving_reminder"))
        if not targets:
            oldest = min(datetime.fromisoformat(r["created_at"]) for r in rows)
            if now - oldest < timedelta(hours=WAIT_FOR_CHANNEL_HOURS):
                return 0  # no channel set up yet; keep waiting
            await self.repo.finish_notifications(ids, now, dispatched=True)
            return 0

        payloads = [r["payload"] for r in rows]
        artwork: dict[str, str] = {}
        titles = game_titles(kind, payloads)
        if titles:
            status = await self.repo.artwork_status(sorted(titles))
            artwork = {title: url for title, (_, url) in status.items() if url}
            lookups_pending = any(not checked for checked, _ in status.values())
            oldest = min(datetime.fromisoformat(r["created_at"]) for r in rows)
            if lookups_pending and now - oldest < timedelta(minutes=WAIT_FOR_ARTWORK_MINUTES):
                return 0  # cover art is still being looked up; post with pictures shortly

        try:
            messages = build_messages(kind, payloads, self.settings, today, artwork)
        except Exception:
            log.exception("Could not build %s notification(s) %s; dropping", kind, ids)
            await self.repo.finish_notifications(ids, now, dispatched=True)
            return 0

        delivered = await self.repo.delivered_guilds(ids)
        transient_failure = False
        sent = 0

        for guild_id, channel_id in targets:
            if all(guild_id in delivered[i] for i in ids):
                continue
            try:
                last_id, count = await self._send(guild_id, channel_id, messages)
                sent += count
                await self.repo.record_delivery(ids, guild_id, channel_id, now, message_id=last_id)
            except (discord.Forbidden, discord.NotFound, ChannelUnusable) as exc:
                log.warning("Cannot post %s to guild %s channel %s: %s", kind, guild_id, channel_id, exc)
                await self.repo.record_delivery(ids, guild_id, channel_id, now, error=str(exc)[:300])
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("Transient error posting %s to guild %s: %s", kind, guild_id, exc)
                transient_failure = True

        attempts = max(r["attempts"] for r in rows) + 1
        done = not transient_failure or attempts >= MAX_ATTEMPTS
        await self.repo.finish_notifications(ids, now, dispatched=done)
        if sent:
            log.info("Delivered %s (%d item(s)) as %d message(s)", kind, len(ids), sent)
        return sent


class RestartSeeder:
    """Stops a wiped database from re-posting old news (EPHEMERAL_STORAGE=true).

    On hosts whose storage is wiped on every restart (Render's free tier), each
    start looks like a first start: the bot has forgotten what it already
    posted. When active, each source's first successful sync only records what
    exists right now; those notifications are discarded instead of posted, and
    the source's notifications are held until then. Later syncs post normally.
    """

    def __init__(self, repo: Repository, notifier: Notifier, active: bool) -> None:
        self.repo = repo
        self.notifier = notifier
        self.waiting: set[str] = set(KINDS_BY_SOURCE) if active else set()
        notifier.held_kinds |= {kind for source in self.waiting for kind in KINDS_BY_SOURCE[source]}

    @property
    def active(self) -> bool:
        return bool(self.waiting)

    async def after_sync(self, source: str, succeeded: bool, now: datetime | None = None) -> bool:
        """Call after every sync. Returns True if this run was the silent seeding run."""
        if source not in self.waiting:
            return False
        if not succeeded:
            return True  # still unseeded; keep holding until a sync succeeds
        kinds = KINDS_BY_SOURCE[source]
        dropped = await self.repo.discard_pending(kinds, now or datetime.now(timezone.utc))
        self.waiting.discard(source)
        self.notifier.held_kinds -= set(kinds)
        log.info("Fresh database: recorded %d existing %s update(s) without posting them", dropped, source)
        return True
