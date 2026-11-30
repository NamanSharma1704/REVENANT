"""/setup: per-server channel configuration (requires Manage Server)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.config import ALL_FEEDS_ENV_VAR, CHANNEL_ENV_VARS
from gamebot.discord_ui.embeds import INFO_COLOR, error_embed, info_embed

if TYPE_CHECKING:
    from gamebot.discord_ui.bot import GameBot

FEEDS = {
    "epic": "Epic Games freebies",
    "deals": "PC game deals",
    "gp_added": "Game Pass: games added",
    "gp_leaving": "Game Pass: games leaving",
    "gp_upcoming": "Game Pass: upcoming games",
}
FEED_CHOICES = [app_commands.Choice(name=label, value=key) for key, label in FEEDS.items()]
REQUIRED_PERMISSIONS = ("view_channel", "send_messages", "embed_links")


@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
class Setup(commands.GroupCog, group_name="setup", group_description="Configure where this server receives updates"):
    def __init__(self, bot: GameBot) -> None:
        self.bot = bot
        super().__init__()

    @app_commands.command(name="channel", description="Choose the channel for a feed")
    @app_commands.describe(feed="Which updates to post", channel="Where to post them")
    @app_commands.choices(feed=FEED_CHOICES)
    async def channel(self, interaction: discord.Interaction, feed: app_commands.Choice[str], channel: discord.TextChannel) -> None:
        assert interaction.guild is not None
        perms = channel.permissions_for(interaction.guild.me)
        missing = [p.replace("_", " ") for p in REQUIRED_PERMISSIONS if not getattr(perms, p)]
        if missing:
            await interaction.response.send_message(
                embed=error_embed(f"I can't post in {channel.mention}. Missing permission(s): **{', '.join(missing)}**."),
                ephemeral=True,
            )
            return
        await self.bot.repo.set_guild_channel(interaction.guild.id, feed.value, channel.id, datetime.now(timezone.utc))
        message = f"**{feed.name}** will be posted in {channel.mention}."
        if self.bot.settings.ephemeral_storage:
            message += (
                "\n\nThis host's storage is temporary, so this is forgotten on the next restart. "
                f"To keep it, add `{channel.id}` to `{ALL_FEEDS_ENV_VAR}` (every feed) or "
                f"`{CHANNEL_ENV_VARS[feed.value]}` (this feed only) in the host's environment settings, "
                "separated by a comma from any IDs already there."
            )
        await interaction.response.send_message(embed=info_embed("Saved", message), ephemeral=True)

    @app_commands.command(name="disable", description="Stop posting a feed in this server")
    @app_commands.choices(feed=FEED_CHOICES)
    async def disable(self, interaction: discord.Interaction, feed: app_commands.Choice[str]) -> None:
        assert interaction.guild is not None
        await self.bot.repo.set_guild_channel(interaction.guild.id, feed.value, None, datetime.now(timezone.utc))
        await interaction.response.send_message(
            embed=info_embed("Disabled", f"**{feed.name}** will no longer be posted."), ephemeral=True
        )

    @app_commands.command(name="reminders", description="Turn Game Pass departure reminders (7 and 2 days before) on or off")
    async def reminders(self, interaction: discord.Interaction, enabled: bool) -> None:
        assert interaction.guild is not None
        await self.bot.repo.set_guild_reminders(interaction.guild.id, enabled, datetime.now(timezone.utc))
        state = "on" if enabled else "off"
        message = f"Departure reminders are now **{state}**. They post in the Game Pass leaving channel."
        if self.bot.settings.ephemeral_storage:
            message += (
                "\n\nTo keep this after restarts, set "
                f"`LEAVING_REMINDERS={str(enabled).lower()}` in the host's environment settings."
            )
        await interaction.response.send_message(embed=info_embed("Saved", message), ephemeral=True)

    @app_commands.command(name="view", description="Show this server's configuration")
    async def view(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = await self.bot.repo.get_guild(interaction.guild.id) or {}
        embed = discord.Embed(title="Server configuration", color=INFO_COLOR)
        for key, label in FEEDS.items():
            channel_id = config.get(f"{key}_channel_id")
            embed.add_field(name=label, value=f"<#{channel_id}>" if channel_id else "Not set", inline=False)
        reminders = config.get("leaving_reminders", 1)
        embed.add_field(name="Departure reminders", value="On" if reminders else "Off", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: GameBot) -> None:
    await bot.add_cog(Setup(bot))
