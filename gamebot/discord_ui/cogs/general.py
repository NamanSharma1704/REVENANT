"""/help and /status."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.discord_ui.embeds import INFO_COLOR

if TYPE_CHECKING:
    from gamebot.discord_ui.bot import GameBot

HELP_SECTIONS = (
    (
        "General",
        "`/help` Show this list\n"
        "`/status` Bot health and last successful sync per source",
    ),
    (
        "Epic Games",
        "`/epic free` Games free right now\n"
        "`/epic upcoming` Games that will be free next",
    ),
    (
        "PC game deals (India, INR)",
        "`/deals latest` Current deals with verified INR prices\n"
        "`/deals search <game>` Look up a game's best Indian price\n"
        "`/deals top <limit>` Biggest discounts right now",
    ),
    (
        "Xbox Game Pass",
        "`/gamepass recent` Latest Game Pass announcements\n"
        "`/gamepass added` Recently added games\n"
        "`/gamepass leaving` Games about to leave\n"
        "`/gamepass upcoming` Games announced for the future",
    ),
    (
        "Music",
        "`/play <link or song>` YouTube, Spotify, Apple Music, SoundCloud, Deezer and more\n"
        "`/pause` `/resume` `/skip` `/stop` Control playback (or use the player card's buttons)\n"
        "`/queue` `/nowplaying` See what is playing and what is next\n"
        "`/loop` `/shuffle` `/remove` Change the queue",
    ),
    (
        "Server setup (Manage Server)",
        "`/setup here` Post all updates in this channel\n"
        "`/setup channel` Pick the channel for a single feed\n"
        "`/setup disable` Stop posting a feed\n"
        "`/setup reminders` Toggle 7-day and 2-day departure reminders\n"
        "`/setup view` Show this server's configuration",
    ),
)

SOURCES = (
    ("epic", "Epic Games Store"),
    ("deals", "Deals (ITAD / CheapShark)"),
    ("xbox", "Xbox Game Pass (Xbox Wire RSS)"),
)


def _rel(value: str | None) -> str:
    if not value:
        return "never"
    return f"<t:{int(datetime.fromisoformat(value).timestamp())}:R>"


class General(commands.Cog):
    def __init__(self, bot: GameBot) -> None:
        self.bot = bot

    @app_commands.command(name="help", description="Show what this bot can do")
    async def help(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="Game Tracker",
            description=(
                "Tracks Epic Games freebies, PC game deals priced for India and Xbox Game Pass "
                "announcements. Prices are shown in INR only when a store reports them in INR; "
                "nothing is converted."
            ),
            color=INFO_COLOR,
        )
        for name, value in HELP_SECTIONS:
            embed.add_field(name=name, value=value, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="status", description="Bot health and last successful synchronisation times")
    async def status(self, interaction: discord.Interaction) -> None:
        bot = self.bot
        statuses = await bot.repo.sync_statuses()
        outbox = await bot.repo.notification_counts()
        uptime = datetime.now(timezone.utc) - bot.started_at
        hours, rem = divmod(int(uptime.total_seconds()), 3600)

        embed = discord.Embed(title="Bot status", color=INFO_COLOR)
        latency = "n/a" if math.isnan(bot.latency) else f"{bot.latency * 1000:.0f} ms"
        embed.description = (
            f"Latency **{latency}** · uptime **{hours}h {rem // 60}m** · "
            f"**{len(bot.guilds)}** server(s)"
        )
        for key, label in SOURCES:
            row = statuses.get(key)
            job = bot.scheduler.jobs.get(key)
            if row is None:
                state = "Waiting for first sync"
            elif row["consecutive_failures"]:
                state = f"Failing ({row['consecutive_failures']} in a row)"
            else:
                state = "OK"
            lines = [f"**{state}**", f"Last success: {_rel(row and row['last_success_at'])}"]
            if row and row["last_result"]:
                lines.append(f"Result: {row['last_result'][:200]}")
            if row and row["consecutive_failures"] and row["last_error"]:
                lines.append(f"Last error: `{row['last_error'][:150]}`")
            if job and job.next_run:
                lines.append(f"Next run: <t:{int(job.next_run.timestamp())}:R>")
            embed.add_field(name=label, value="\n".join(lines), inline=False)

        itad = "configured" if bot.settings.itad_enabled else "not set: deals use the CheapShark fallback (USD, no INR)"
        embed.add_field(name="ITAD API key", value=itad, inline=True)
        embed.add_field(name="Notifications", value=f"{outbox['pending']} pending · {outbox['total']} total", inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: GameBot) -> None:
    await bot.add_cog(General(bot))
