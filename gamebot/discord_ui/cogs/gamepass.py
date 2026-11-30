"""/gamepass recent, added, leaving and upcoming."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.discord_ui.embeds import article_embed, entry_rows_to_pages
from gamebot.discord_ui.pagination import send_pages

if TYPE_CHECKING:
    from gamebot.discord_ui.bot import GameBot


class GamePass(commands.GroupCog, group_name="gamepass", group_description="Xbox Game Pass catalogue announcements"):
    def __init__(self, bot: GameBot) -> None:
        self.bot = bot
        super().__init__()

    async def _not_synced(self) -> bool:
        status = (await self.bot.repo.sync_statuses()).get("xbox")
        return not status or not status.get("last_success_at")

    async def _empty(self, normal: str) -> str:
        if await self._not_synced():
            return "Game Pass data has not been synced yet. Try again in a minute (see `/status`)."
        return normal

    @app_commands.command(name="recent", description="Latest official Game Pass announcements")
    async def recent(self, interaction: discord.Interaction) -> None:
        rows = await self.bot.gamepass.recent_articles(limit=15)
        embeds = [article_embed(r) for r in rows]
        pages = [embeds[i : i + 3] for i in range(0, len(embeds), 3)]
        await send_pages(interaction, pages, empty_message=await self._empty("No Game Pass announcements found yet."))

    @app_commands.command(name="added", description="Games added to Game Pass in the last 30 days")
    async def added(self, interaction: discord.Interaction) -> None:
        rows = await self.bot.gamepass.added(days=30)
        pages = entry_rows_to_pages("added", rows)
        await send_pages(
            interaction, pages, content=f"**Recently added to Xbox Game Pass** (last 30 days, {len(rows)} games)",
            empty_message=await self._empty("No Game Pass additions in the last 30 days."),
        )

    @app_commands.command(name="leaving", description="Games announced to leave Game Pass")
    async def leaving(self, interaction: discord.Interaction) -> None:
        rows = await self.bot.gamepass.leaving()
        pages = entry_rows_to_pages("leaving", rows)
        await send_pages(
            interaction, pages, content=f"**Leaving Xbox Game Pass** ({len(rows)} games, soonest first)",
            empty_message=await self._empty("No announced departures right now."),
        )

    @app_commands.command(name="upcoming", description="Games officially announced for Game Pass")
    async def upcoming(self, interaction: discord.Interaction) -> None:
        rows = await self.bot.gamepass.upcoming()
        pages = entry_rows_to_pages("upcoming", rows)
        await send_pages(
            interaction, pages, content=f"**Coming to Xbox Game Pass** ({len(rows)} games announced)",
            empty_message=await self._empty("No announced upcoming additions right now."),
        )


async def setup(bot: GameBot) -> None:
    await bot.add_cog(GamePass(bot))
