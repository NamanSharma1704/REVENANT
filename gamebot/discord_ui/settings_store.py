"""Keeps each server's /setup choices in Discord itself.

Hosts like Render's free plan wipe the bot's database on every restart. So that
/setup survives that without any extra service, the bot mirrors each server's
settings into webhooks it owns: one per channel that receives updates, named
after the feeds that channel gets, for example

    REVENANT feeds: epic deals added leaving upcoming

On start, and when it joins a server, the bot reads them back. A webhook
belongs to its channel, so deleting the channel also deletes that setting.

The same webhook is also how updates are posted: webhooks can post in
read-only channels (where members, and so the bot, may not send messages),
so /setup works in announcement channels without anyone editing channel
permissions. This needs the Manage Webhooks permission; without it the bot
posts as itself, which needs Send Messages and Embed Links, and on hosts
that wipe storage /setup only lasts until the next restart.
"""

from __future__ import annotations

import logging
from typing import Any

import discord

log = logging.getLogger(__name__)

PREFIX = "REVENANT feeds:"
# feed (as in guild_settings / the /setup choices) -> short word used in the webhook name
FEED_TOKENS = {
    "epic": "epic",
    "deals": "deals",
    "gp_added": "added",
    "gp_leaving": "leaving",
    "gp_upcoming": "upcoming",
}
TOKEN_FEEDS = {token: feed for feed, token in FEED_TOKENS.items()}
NO_REMINDERS = "no-reminders"
REASON = "REVENANT: remembers which updates post in this channel"


def encode(feeds: set[str], reminders: bool) -> str:
    tokens = [FEED_TOKENS[feed] for feed in FEED_TOKENS if feed in feeds]  # stable order
    if not reminders:
        tokens.append(NO_REMINDERS)
    return f"{PREFIX} {' '.join(tokens)}"


def decode(name: str | None) -> tuple[set[str], bool] | None:
    """(feeds, reminders) from a webhook name, or None if it is not one of ours."""
    if not name or not name.startswith(PREFIX):
        return None
    tokens = name[len(PREFIX):].split()
    feeds = {TOKEN_FEEDS[t] for t in tokens if t in TOKEN_FEEDS}
    return feeds, NO_REMINDERS not in tokens


def channels_from_config(config: dict[str, Any] | None) -> dict[int, set[str]]:
    """guild_settings row -> channel id -> feeds posted there."""
    channels: dict[int, set[str]] = {}
    for feed in FEED_TOKENS:
        channel_id = (config or {}).get(f"{feed}_channel_id")
        if channel_id:
            channels.setdefault(int(channel_id), set()).add(feed)
    return channels


class DiscordSettingsStore:
    def __init__(self, client: discord.Client) -> None:
        self.client = client
        self._by_channel: dict[int, discord.Webhook] = {}  # cache for posting

    async def find_webhook(self, guild_id: int, channel_id: int) -> discord.Webhook | None:
        """The bot's webhook in a channel, used to post there even if the channel is read-only."""
        hook = self._by_channel.get(channel_id)
        if hook is not None:
            return hook
        guild = self.client.get_guild(guild_id)
        if guild is None or not self.can_store(guild):
            return None
        try:
            for found in await self._own_webhooks(guild):
                if found.channel_id is not None:
                    self._by_channel[found.channel_id] = found
        except discord.HTTPException as exc:
            log.warning("Could not look up webhooks in %s: %s", guild.name, exc)
            return None
        return self._by_channel.get(channel_id)

    def forget_webhook(self, channel_id: int) -> None:
        self._by_channel.pop(channel_id, None)

    @staticmethod
    def can_store(guild: discord.Guild) -> bool:
        me = guild.me
        return bool(me is not None and me.guild_permissions.manage_webhooks)

    async def _own_webhooks(self, guild: discord.Guild) -> list[discord.Webhook]:
        user = self.client.user
        if user is None:
            return []
        return [
            hook
            for hook in await guild.webhooks()
            if hook.user is not None and hook.user.id == user.id and decode(hook.name) is not None
        ]

    async def load(self, guild: discord.Guild) -> dict[str, Any] | None:
        """{"channels": {feed: channel id}, "reminders": bool}, or None if nothing is stored or readable."""
        if not self.can_store(guild):
            return None
        try:
            hooks = await self._own_webhooks(guild)
        except discord.HTTPException as exc:
            log.warning("Could not read stored settings for %s: %s", guild.name, exc)
            return None
        if not hooks:
            return None
        channels: dict[str, int] = {}
        reminders = True
        for hook in hooks:
            decoded = decode(hook.name)
            if decoded is None or hook.channel_id is None:
                continue
            feeds, hook_reminders = decoded
            reminders = reminders and hook_reminders
            for feed in feeds:
                channels[feed] = hook.channel_id
        return {"channels": channels, "reminders": reminders}

    async def save(self, guild: discord.Guild, config: dict[str, Any] | None) -> bool:
        """Make this server's webhooks match its settings. True if the settings are now stored in Discord."""
        if not self.can_store(guild):
            return False
        reminders = bool((config or {}).get("leaving_reminders", 1))
        wanted = {channel_id: encode(feeds, reminders) for channel_id, feeds in channels_from_config(config).items()}
        try:
            kept: set[int] = set()
            for hook in await self._own_webhooks(guild):
                name = wanted.get(hook.channel_id) if hook.channel_id is not None else None
                if name is None or hook.channel_id in kept:
                    await hook.delete(reason=REASON)  # channel no longer used, or a duplicate
                    continue
                if hook.name != name:
                    await hook.edit(name=name, reason=REASON)
                kept.add(hook.channel_id)
            for channel_id, name in wanted.items():
                if channel_id in kept:
                    continue
                channel = guild.get_channel(channel_id)
                if channel is None or not hasattr(channel, "create_webhook"):
                    log.warning("Channel %s in %s is gone; not storing it", channel_id, guild.name)
                    continue
                await channel.create_webhook(name=name, reason=REASON)
        except discord.HTTPException as exc:
            log.warning("Could not store settings for %s in Discord: %s", guild.name, exc)
            return False
        finally:
            self._by_channel.clear()  # webhooks may have been created, renamed or removed
        return True
