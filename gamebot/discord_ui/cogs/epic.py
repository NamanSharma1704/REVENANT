"""/epic free and /epic upcoming."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.discord_ui.embeds import epic_embed
from gamebot.discord_ui.pagination import send_pages

if TYPE_CHECKING:
    from gamebot.discord_ui.bot import GameBot


GAMES_PER_PAGE = 4  # Epic often gives 2 or 3 games at once; show them together


def _pages(games: list) -> list[list[discord.Embed]]:
    """All free games at once (big banners), paged only if there are more than four."""
    embeds = [epic_embed(g) for g in games]
    return [embeds[i : i + GAMES_PER_PAGE] for i in range(0, len(embeds), GAMES_PER_PAGE)]


class Epic(commands.GroupCog, group_name="epic", group_description="Free games on the Epic Games Store"):
    def __init__(self, bot: GameBot) -> None:
        self.bot = bot
        super().__init__()

    async def _empty_message(self, what: str) -> str:
        status = (await self.bot.repo.sync_statuses()).get("epic")
        if not status or not status.get("last_success_at"):
            return "Epic data has not been synced yet. Try again in a minute (see `/status`)."
        return f"There are no {what} on the Epic Games Store for India right now."

    @app_commands.command(name="free", description="Games that are free on Epic right now")
    async def free(self, interaction: discord.Interaction) -> None:
        games = await self.bot.epic.current()
        pages = _pages(games)
        await send_pages(interaction, pages, empty_message=await self._empty_message("free games"))

    @app_commands.command(name="upcoming", description="Games that will be free on Epic next")
    async def upcoming(self, interaction: discord.Interaction) -> None:
        games = await self.bot.epic.upcoming()
        pages = _pages(games)
        await send_pages(interaction, pages, empty_message=await self._empty_message("announced upcoming free games"))


async def setup(bot: GameBot) -> None:
    await bot.add_cog(Epic(bot))
