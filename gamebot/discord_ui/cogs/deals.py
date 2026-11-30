"""/deals latest, /deals search and /deals top."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.discord_ui.embeds import deal_embed, error_embed, quote_embed
from gamebot.discord_ui.pagination import send_pages
from gamebot.http import SourceError
from gamebot.models import Deal

if TYPE_CHECKING:
    from gamebot.discord_ui.bot import GameBot

PER_PAGE = 5
NO_INR_NOTE = (
    "No verified Indian (INR) prices are available right now, so these are US store prices "
    "in USD for reference only. They are not converted and are not Indian prices."
)


class Deals(commands.GroupCog, group_name="deals", group_description="PC game deals with Indian (INR) pricing"):
    def __init__(self, bot: GameBot) -> None:
        self.bot = bot
        super().__init__()

    def _pages(self, deals: list[Deal]) -> list[list[discord.Embed]]:
        show_usd = self.bot.settings.show_usd_reference
        embeds = [deal_embed(d, show_usd, compact=True) for d in deals]
        return [embeds[i : i + PER_PAGE] for i in range(0, len(embeds), PER_PAGE)]

    async def _send_deals(self, interaction: discord.Interaction, deals: list[Deal]) -> None:
        note = NO_INR_NOTE if deals and not any(d.is_verified_inr for d in deals) else None
        empty = "No current deals are cached. The deals sync runs every 1 to 2 hours; see `/status` for its last run."
        await send_pages(interaction, self._pages(deals), empty_message=empty, content=note)

    @app_commands.command(name="latest", description="Current PC game deals, Indian prices first")
    async def latest(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._send_deals(interaction, await self.bot.deals.latest(limit=50))

    @app_commands.command(name="top", description="The biggest discounts right now")
    @app_commands.describe(limit="How many deals to show (1 to 25)")
    async def top(self, interaction: discord.Interaction, limit: app_commands.Range[int, 1, 25] = 10) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._send_deals(interaction, await self.bot.deals.top(limit))

    @app_commands.command(name="search", description="Find the best Indian price for a game")
    @app_commands.describe(game="Game title to search for")
    @app_commands.checks.cooldown(1, 5.0, key=lambda i: i.user.id)
    async def search(self, interaction: discord.Interaction, game: app_commands.Range[str, 2, 100]) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            quotes = await self.bot.deals.search(game)
        except SourceError:
            await interaction.followup.send(
                embed=error_embed("Deal sources are unreachable right now. Please try again later."), ephemeral=True
            )
            return
        show_usd = self.bot.settings.show_usd_reference
        pages = [[quote_embed(q, show_usd)] for q in quotes]
        await send_pages(interaction, pages, empty_message=f"No games found matching **{discord.utils.escape_markdown(game)}**.")


async def setup(bot: GameBot) -> None:
    await bot.add_cog(Deals(bot))
