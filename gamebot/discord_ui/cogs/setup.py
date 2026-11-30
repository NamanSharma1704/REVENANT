"""/setup: per-server channel configuration (requires Manage Server).

Every change is saved in the database and also stored in Discord itself (see
settings_store), so it survives hosts that wipe the database on restart.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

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
HERE_CHOICES = [app_commands.Choice(name="All updates", value="all"), *FEED_CHOICES]
REQUIRED_PERMISSIONS = ("view_channel", "send_messages", "embed_links")


def _missing_permissions(channel: discord.abc.GuildChannel, me: discord.Member) -> list[str]:
    perms = channel.permissions_for(me)
    return [p.replace("_", " ").title() for p in REQUIRED_PERMISSIONS if not getattr(perms, p)]


def _cannot_post_message(channel: discord.abc.GuildChannel, me: discord.Member, missing: list[str]) -> str:
    """Explain what is missing and exactly how to fix it, e.g. for read-only channels."""
    role = me.top_role.name if me.top_role and not me.top_role.is_default() else me.display_name
    return (
        f"I can't post in {channel.mention}: I'm missing **{', '.join(missing)}** there. "
        "This usually means the channel is read-only for everyone.\n\n"
        f"**To fix it:** Edit Channel > Permissions > add the **{role}** role and allow "
        "**View Channel**, **Send Messages** and **Embed Links**. Everyone else stays read-only. "
        "Then run this command again."
    )


INVITE_HINT = (
    "Only my commands were added to this server, not the bot itself, so I can't see or post in channels here. "
    "Add me again with **Add to Server** from my profile (or the invite link), then run this command again."
)


@app_commands.guild_only()
@app_commands.allowed_installs(guilds=True, users=False)  # needs the bot in the server; useless in "My Apps"
@app_commands.default_permissions(manage_guild=True)
class Setup(commands.GroupCog, group_name="setup", group_description="Configure where this server receives updates"):
    def __init__(self, bot: GameBot) -> None:
        self.bot = bot
        super().__init__()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Every /setup command needs the bot itself to be a member of the server."""
        if interaction.guild is not None and interaction.guild.me is not None:
            return True
        await interaction.response.send_message(embed=error_embed(INVITE_HINT), ephemeral=True)
        return False

    # ------------------------------------------------------------------ helpers

    async def _save(self, guild: discord.Guild, feeds: list[str]) -> str:
        """Store the server's settings in Discord; returns a note for the reply (empty if all good)."""
        stored = await self.bot.settings_store.save(guild, await self.bot.repo.get_guild(guild.id))
        note = ""
        if not stored and self.bot.settings.ephemeral_storage:
            note += (
                "\n\nI couldn't save this in Discord, so it will be forgotten when the bot restarts. "
                "Give me the **Manage Webhooks** permission and run the command again."
            )
        if self._env_overrides(guild, feeds):
            note += (
                "\n\nThe bot's host also sets channels for this server with environment variables "
                "(such as `EPIC_CHANNEL_ID`). Those win after a restart, so remove them to manage "
                "everything with `/setup`."
            )
        return note

    def _env_overrides(self, guild: discord.Guild, feeds: list[str]) -> bool:
        for feed in feeds:
            for channel_id in self.bot.settings.env_channels.get(feed, ()):
                channel = self.bot.get_channel(channel_id)
                if channel is not None and getattr(getattr(channel, "guild", None), "id", None) == guild.id:
                    return True
        return False

    async def _set_channel(self, interaction: discord.Interaction, feeds: list[str], channel: discord.TextChannel, label: str) -> None:
        assert interaction.guild is not None
        missing = _missing_permissions(channel, interaction.guild.me)
        if missing:
            await interaction.followup.send(embed=error_embed(_cannot_post_message(channel, interaction.guild.me, missing)), ephemeral=True)
            return
        now = datetime.now(timezone.utc)
        for feed in feeds:
            await self.bot.repo.set_guild_channel(interaction.guild.id, feed, channel.id, now)
        note = await self._save(interaction.guild, feeds)
        await interaction.followup.send(
            embed=info_embed("Saved", f"**{label}** will be posted in {channel.mention}.{note}"), ephemeral=True
        )

    # ------------------------------------------------------------------ commands

    @app_commands.command(name="here", description="Post updates in this channel")
    @app_commands.describe(feed="Which updates to post here (default: all of them)")
    @app_commands.choices(feed=HERE_CHOICES)
    async def here(self, interaction: discord.Interaction, feed: app_commands.Choice[str] | None = None) -> None:
        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message(
                embed=error_embed("Run this in a normal text or announcement channel."), ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if feed is None or feed.value == "all":
            await self._set_channel(interaction, list(FEEDS), interaction.channel, "All updates")
        else:
            await self._set_channel(interaction, [feed.value], interaction.channel, feed.name)

    @app_commands.command(name="channel", description="Choose the channel for one feed")
    @app_commands.describe(feed="Which updates to post", channel="Where to post them")
    @app_commands.choices(feed=FEED_CHOICES)
    async def channel(self, interaction: discord.Interaction, feed: app_commands.Choice[str], channel: discord.TextChannel) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._set_channel(interaction, [feed.value], channel, feed.name)

    @app_commands.command(name="disable", description="Stop posting a feed in this server")
    @app_commands.choices(feed=HERE_CHOICES)
    async def disable(self, interaction: discord.Interaction, feed: app_commands.Choice[str]) -> None:
        assert interaction.guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        feeds = list(FEEDS) if feed.value == "all" else [feed.value]
        now = datetime.now(timezone.utc)
        for key in feeds:
            await self.bot.repo.set_guild_channel(interaction.guild.id, key, None, now)
        note = await self._save(interaction.guild, feeds)
        await interaction.followup.send(
            embed=info_embed("Disabled", f"**{feed.name}** will no longer be posted.{note}"), ephemeral=True
        )

    @app_commands.command(name="reminders", description="Turn Game Pass departure reminders (7 and 2 days before) on or off")
    async def reminders(self, interaction: discord.Interaction, enabled: bool) -> None:
        assert interaction.guild is not None
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.bot.repo.set_guild_reminders(interaction.guild.id, enabled, datetime.now(timezone.utc))
        note = await self._save(interaction.guild, [])
        state = "on" if enabled else "off"
        await interaction.followup.send(
            embed=info_embed("Saved", f"Departure reminders are now **{state}**. They post in the Game Pass leaving channel.{note}"),
            ephemeral=True,
        )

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
        if self.bot.settings.ephemeral_storage:
            kept = (
                "Yes, stored in Discord"
                if self.bot.settings_store.can_store(interaction.guild)
                else "No: give the bot the Manage Webhooks permission, then run `/setup here` again"
            )
            embed.add_field(name="Kept after restarts", value=kept, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: GameBot) -> None:
    await bot.add_cog(Setup(bot))
