"""The Discord client: wires settings, database, integrations, services and jobs together."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.config import Settings
from gamebot.db import Database, Repository
from gamebot.discord_ui.embeds import error_embed
from gamebot.discord_ui.notifier import Notifier, RestartSeeder
from gamebot.discord_ui.settings_store import FEED_TOKENS, DiscordSettingsStore
from gamebot.http import HttpClient, SourceError
from gamebot.integrations.artwork import ArtworkClient
from gamebot.integrations.cheapshark import CheapSharkClient
from gamebot.integrations.epic import EpicClient
from gamebot.integrations.itad import ITADClient
from gamebot.integrations.xbox import XboxClient
from gamebot.scheduler import Scheduler
from gamebot.services import SyncResult
from gamebot.services.deals_service import DealsService
from gamebot.services.epic_service import EpicService
from gamebot.services.gamepass_service import GamePassService
from gamebot.web import HealthServer

log = logging.getLogger(__name__)

COGS = (
    "gamebot.discord_ui.cogs.general",
    "gamebot.discord_ui.cogs.epic",
    "gamebot.discord_ui.cogs.deals",
    "gamebot.discord_ui.cogs.gamepass",
    "gamebot.discord_ui.cogs.setup",
    "gamebot.discord_ui.cogs.music",
)

# Minimum spacing between requests per host (seconds). ITAD allows 1000 per 5 minutes.
HOST_INTERVALS = {
    "api.isthereanydeal.com": 0.4,
    "www.cheapshark.com": 1.0,
    "store-site-backend-static.ak.epicgames.com": 1.0,
    "news.xbox.com": 1.0,
    "displaycatalog.mp.microsoft.com": 0.3,
}

DISPATCH_INTERVAL_SECONDS = 120
# Render's free tier sleeps after 15 minutes without inbound traffic; ping well inside that.
KEEP_ALIVE_INTERVAL_SECONDS = 600


def build_services(settings: Settings, web: HttpClient, repo: Repository) -> tuple[EpicService, DealsService, GamePassService]:
    epic = EpicService(EpicClient(web, settings.country), repo, settings)
    itad = ITADClient(web, settings.itad_api_key)
    deals = DealsService(itad, CheapSharkClient(web), repo, settings)
    gamepass = GamePassService(XboxClient(web), repo, settings, artwork=ArtworkClient(web, itad))
    return epic, deals, gamepass


def build_http(settings: Settings) -> HttpClient:
    return HttpClient(settings.http_user_agent, host_min_interval=HOST_INTERVALS)


def _memory_mb() -> int | None:
    """Resident memory of the bot process (Linux only), to watch the 512 MB free-plan limit."""
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        return None
    return None


class GameBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.none()
        intents.guilds = True  # slash commands need no privileged intents
        intents.voice_states = True  # music: who is in which voice channel (not privileged)
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
        self.settings = settings
        self.db = Database(settings.database_path)
        self.repo = Repository(self.db)
        self.web = build_http(settings)  # note: discord.Client already uses self.http
        self.epic, self.deals, self.gamepass = build_services(settings, self.web, self.repo)
        self.settings_store = DiscordSettingsStore(self)
        self.notifier = Notifier(self, self.repo, settings, webhooks=self.settings_store)
        self.seeder: RestartSeeder | None = None
        self.music: Any = None  # MusicManager, set by the music cog
        self.scheduler = Scheduler(
            self.repo, after_job=self._after_job, heartbeat_file=settings.database_path.parent / "heartbeat"
        )
        self.health = HealthServer(self._health_status, settings.port) if settings.port else None
        self.started_at = datetime.now(timezone.utc)
        self.tree.on_error = self._on_app_command_error

    async def setup_hook(self) -> None:
        await self.db.connect()
        # A wiped database on ephemeral storage looks like a first start: record, don't repost.
        fresh_database = not await self.repo.sync_statuses()
        self.seeder = RestartSeeder(self.repo, self.notifier, self.settings.ephemeral_storage and fresh_database)
        if self.seeder.active:
            log.info("Ephemeral storage with a fresh database: first syncs will record existing updates silently")
        if self.health:
            await self.health.start()  # hosts like Render need the port open quickly
        for extension in COGS:
            await self.load_extension(extension)
        await self._sync_commands()

        s = self.settings
        self.scheduler.add("epic", s.epic_interval_minutes * 60, self.epic.sync, initial_delay=5)
        self.scheduler.add("xbox", s.xbox_interval_minutes * 60, self.gamepass.sync, initial_delay=15)
        self.scheduler.add("deals", s.deals_interval_minutes * 60, self.deals.sync, initial_delay=30)
        self.scheduler.add(
            "dispatch", DISPATCH_INTERVAL_SECONDS, self._dispatch_job, initial_delay=60, record_status=False
        )
        if s.keep_alive_url:
            self.scheduler.add(
                "keepalive", KEEP_ALIVE_INTERVAL_SECONDS, self._keep_alive, initial_delay=60, record_status=False
            )
        self.scheduler.start()

    async def _health_status(self) -> tuple[bool, dict[str, Any]]:
        connected = self.is_ready() and not self.is_closed()
        statuses = await self.repo.sync_statuses()
        payload = {
            "status": "ok" if connected else "starting",
            "discord_connected": connected,
            "servers": len(self.guilds),
            "uptime_seconds": int((datetime.now(timezone.utc) - self.started_at).total_seconds()),
            "memory_mb": _memory_mb(),
            # Non-secret switches, so a deployment's free-plan setup can be checked from outside.
            "mode": {
                "ephemeral_storage": self.settings.ephemeral_storage,
                "keep_alive": bool(self.settings.keep_alive_url),
                "feed_channels_from_env": len(self.settings.env_channels),
            },
            "syncs": {
                name: {"last_success": row["last_success_at"], "consecutive_failures": row["consecutive_failures"]}
                for name, row in statuses.items()
            },
            "music": self.music.health() if self.music else None,
        }
        return connected, payload

    async def _keep_alive(self) -> None:
        """Request our own public URL so the host sees inbound traffic and does not sleep."""
        try:
            await self.web.get_text(f"{self.settings.keep_alive_url}/")
        except SourceError as exc:
            log.warning("Keep-alive ping failed: %s", exc)

    async def _restore_settings(self, guilds: list[discord.Guild] | None = None) -> None:
        """Load each server's /setup choices back from Discord (they survive a wiped database)."""
        now = datetime.now(timezone.utc)
        for guild in guilds if guilds is not None else self.guilds:
            stored = await self.settings_store.load(guild)
            if stored is None:
                continue
            for feed in FEED_TOKENS:
                await self.repo.set_guild_channel(guild.id, feed, stored["channels"].get(feed), now)
            await self.repo.set_guild_reminders(guild.id, stored["reminders"], now)
            log.info("Restored settings for %s: %d feed(s)", guild.name, len(stored["channels"]))

    async def _apply_env_channels(self) -> None:
        """Re-apply feed channels from environment variables (they survive a wiped database).

        Each feed may list several channels, one per server; each channel is
        stored against the server it belongs to.
        """
        s = self.settings
        if not s.env_channels:
            return
        now = datetime.now(timezone.utc)
        channels: dict[int, Any] = {}  # channel id -> resolved channel, or None if unusable
        for channel_id in {cid for ids in s.env_channels.values() for cid in ids}:
            channels[channel_id] = await self._resolve_env_channel(channel_id)

        chosen: dict[tuple[int, str], int] = {}  # (guild id, feed) -> channel id
        for feed, ids in s.env_channels.items():
            for channel_id in ids:
                channel = channels[channel_id]
                if channel is None:
                    continue
                key = (channel.guild.id, feed)
                if key in chosen and chosen[key] != channel_id:
                    log.warning(
                        "Server %s lists two channels for %s (%s and %s); using %s",
                        channel.guild.name, feed, chosen[key], channel_id, channel_id,
                    )
                chosen[key] = channel_id

        for (guild_id, feed), channel_id in chosen.items():
            await self.repo.set_guild_channel(guild_id, feed, channel_id, now)
        guild_ids = {guild_id for guild_id, _ in chosen}
        if s.env_leaving_reminders is not None:
            for guild_id in guild_ids:
                await self.repo.set_guild_reminders(guild_id, s.env_leaving_reminders, now)
        usable = sum(1 for c in channels.values() if c is not None)
        log.info(
            "Applied %d of %d channel(s) from environment variables across %d server(s)",
            usable, len(channels), len(guild_ids),
        )

    async def _resolve_env_channel(self, channel_id: int) -> Any:
        """The channel object, or None (logged) if the bot cannot post there."""
        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden):
            # Normal while a server's ID is listed before the bot is invited: applied on join.
            log.warning("Channel %s from the environment is not visible yet (is the bot in that server?)", channel_id)
            return None
        except discord.HTTPException as exc:
            log.warning("Could not look up channel %s: %s", channel_id, exc)
            return None
        guild = getattr(channel, "guild", None)
        if guild is None or not isinstance(channel, discord.abc.Messageable):
            log.error("Channel %s from the environment is not a server text channel", channel_id)
            return None
        perms = channel.permissions_for(guild.me)
        missing = [p.replace("_", " ") for p in ("view_channel", "send_messages", "embed_links") if not getattr(perms, p)]
        if missing:
            log.warning("The bot is missing %s in #%s (%s)", ", ".join(missing), getattr(channel, "name", channel_id), guild.name)
        return channel

    async def _sync_commands(self) -> None:
        if self.settings.dev_guild_id:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d commands to dev guild %s (instant)", len(synced), self.settings.dev_guild_id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %d global commands (may take a while to appear)", len(synced))

    async def _dispatch_job(self) -> SyncResult | None:
        await self.wait_until_ready()
        await self.notifier.dispatch_pending()
        return None

    async def _after_job(self, name: str, result: SyncResult | None) -> None:
        if name in ("dispatch", "keepalive"):
            return
        if self.seeder and await self.seeder.after_sync(name, succeeded=result is not None):
            return  # silent seeding run after a wiped database
        if result is None or result.new == 0:
            return
        await self.wait_until_ready()
        await self.notifier.dispatch_pending()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) in %d guild(s)", self.user, getattr(self.user, "id", "?"), len(self.guilds))
        await self._restore_settings()
        await self._apply_env_channels()  # environment variables, if any, take priority

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("Joined server %s (%s)", guild.name, guild.id)
        await self._restore_settings([guild])  # e.g. re-invited after being removed
        await self._apply_env_channels()  # its channel IDs may already be listed in the environment

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self.repo.delete_guild(guild.id)
        log.info("Removed from guild %s; deleted its configuration", guild.id)

    async def _on_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            message = "You need the **Manage Server** permission to do that."
        elif isinstance(error, app_commands.NoPrivateMessage):
            message = "This command only works inside a server."
        elif isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down a little. Try again in {error.retry_after:.0f}s."
        else:
            log.error("Error in /%s", getattr(interaction.command, "qualified_name", "?"), exc_info=error)
            message = "Something went wrong while handling that command. It has been logged."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=error_embed(message), ephemeral=True)
            else:
                await interaction.response.send_message(embed=error_embed(message), ephemeral=True)
        except discord.HTTPException:
            pass

    async def close(self) -> None:
        if self.health:
            await self.health.stop()
        await self.scheduler.stop()
        await self.web.close()
        await self.db.close()
        await super().close()
