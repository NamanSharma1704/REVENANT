"""The Discord client: wires settings, database, integrations, services and jobs together."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.config import Settings
from gamebot.db import Database, Repository
from gamebot.discord_ui.embeds import error_embed
from gamebot.discord_ui.notifier import Notifier
from gamebot.http import HttpClient
from gamebot.integrations.cheapshark import CheapSharkClient
from gamebot.integrations.epic import EpicClient
from gamebot.integrations.itad import ITADClient
from gamebot.integrations.xbox import XboxClient
from gamebot.scheduler import Scheduler
from gamebot.services import SyncResult
from gamebot.services.deals_service import DealsService
from gamebot.services.epic_service import EpicService
from gamebot.services.gamepass_service import GamePassService

log = logging.getLogger(__name__)

COGS = (
    "gamebot.discord_ui.cogs.general",
    "gamebot.discord_ui.cogs.epic",
    "gamebot.discord_ui.cogs.deals",
    "gamebot.discord_ui.cogs.gamepass",
    "gamebot.discord_ui.cogs.setup",
)

# Minimum spacing between requests per host (seconds). ITAD allows 1000 per 5 minutes.
HOST_INTERVALS = {
    "api.isthereanydeal.com": 0.4,
    "www.cheapshark.com": 1.0,
    "store-site-backend-static.ak.epicgames.com": 1.0,
    "news.xbox.com": 1.0,
}

DISPATCH_INTERVAL_SECONDS = 120


def build_services(settings: Settings, web: HttpClient, repo: Repository) -> tuple[EpicService, DealsService, GamePassService]:
    epic = EpicService(EpicClient(web, settings.country), repo, settings)
    deals = DealsService(ITADClient(web, settings.itad_api_key), CheapSharkClient(web), repo, settings)
    gamepass = GamePassService(XboxClient(web), repo, settings)
    return epic, deals, gamepass


def build_http(settings: Settings) -> HttpClient:
    return HttpClient(settings.http_user_agent, host_min_interval=HOST_INTERVALS)


class GameBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.none()
        intents.guilds = True  # slash commands need no privileged intents
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
        self.settings = settings
        self.db = Database(settings.database_path)
        self.repo = Repository(self.db)
        self.web = build_http(settings)  # note: discord.Client already uses self.http
        self.epic, self.deals, self.gamepass = build_services(settings, self.web, self.repo)
        self.notifier = Notifier(self, self.repo, settings)
        self.scheduler = Scheduler(
            self.repo, after_job=self._after_job, heartbeat_file=settings.database_path.parent / "heartbeat"
        )
        self.started_at = datetime.now(timezone.utc)
        self.tree.on_error = self._on_app_command_error

    async def setup_hook(self) -> None:
        await self.db.connect()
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
        self.scheduler.start()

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
        if name == "dispatch" or result is None or result.new == 0:
            return
        await self.wait_until_ready()
        await self.notifier.dispatch_pending()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) in %d guild(s)", self.user, getattr(self.user, "id", "?"), len(self.guilds))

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
        await self.scheduler.stop()
        await self.web.close()
        await self.db.close()
        await super().close()
