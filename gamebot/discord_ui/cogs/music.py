"""/play and the other music commands.

Replies are private like every other command. The Now Playing card with its
buttons is posted in the channel where /play was used, so everyone listening
can see what is on and control it.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from gamebot.discord_ui.embeds import error_embed
from gamebot.discord_ui.pagination import send_pages
from gamebot.http import SourceError
from gamebot.music.player import GuildPlayer, MusicManager
from gamebot.music.queue import LOOP_LABELS
from gamebot.music.sources import UnsupportedLink
from gamebot.music.card import CARD_FILENAME
from gamebot.music.diag import note
from gamebot.music.views import ControlButton, added_embed, queue_pages
from gamebot.textutil import truncate

if TYPE_CHECKING:
    from gamebot.discord_ui.bot import GameBot

NOTHING_PLAYING = "Nothing is playing right now. Start something with `/play`."
LOOP_CHOICES = {"off": "off", "song": "track", "queue": "queue"}


def _can_post(channel: object, me: discord.Member) -> bool:
    if not isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.Thread, discord.StageChannel)):
        return False
    perms = channel.permissions_for(me)
    send = perms.send_messages_in_threads if isinstance(channel, discord.Thread) else perms.send_messages
    return bool(perms.view_channel and send and perms.embed_links)


def card_channel(command_channel: object, voice_channel: discord.VoiceChannel, me: discord.Member) -> discord.abc.Messageable | None:
    """Where the Now Playing card goes: the channel /play was used in, else the voice channel's own chat."""
    if _can_post(command_channel, me):
        return command_channel  # type: ignore[return-value]
    if _can_post(voice_channel, me):
        return voice_channel
    return None


class Music(commands.Cog):
    def __init__(self, bot: GameBot) -> None:
        self.bot = bot
        self.manager = MusicManager(bot, bot.web, idle_minutes=bot.settings.music_idle_minutes)

    async def cog_load(self) -> None:
        self.bot.music = self.manager
        self.bot.add_dynamic_items(ControlButton)  # player buttons, also on cards from before a restart
        self.manager.start_warp(self.bot.settings.database_path.parent / "warp")
        self.manager.start_worker()
        self.manager.start_self_test()
        self.manager.start_gc_settle()

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(ControlButton)
        await self.manager.close_all("The bot restarted. Start the music again with `/play`.")

    async def _controller(self, interaction: discord.Interaction) -> GuildPlayer | None:
        """The server's player, if something is playing and the user is listening to it."""
        player = self.manager.get(interaction.guild_id)
        if player is None or player.queue.current is None:
            await interaction.response.send_message(NOTHING_PLAYING, ephemeral=True)
            return None
        if not player.listening(interaction.user):
            channel = player.voice_channel
            where = channel.mention if channel else "the voice channel"
            await interaction.response.send_message(f"Join {where} to control the music.", ephemeral=True)
            return None
        return player

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        player = self.manager.get(member.guild.id)
        if player is None:
            return
        if self.bot.user and member.id == self.bot.user.id:
            if after.channel is None:  # disconnected by someone, or the channel was deleted
                await self.manager.stop(member.guild.id, "Disconnected from the voice channel.")
            else:
                player.check_alone()
            return
        channel = player.voice_channel
        if channel and channel.id in {getattr(before.channel, "id", None), getattr(after.channel, "id", None)}:
            player.check_alone()

    # ------------------------------------------------------------ /play

    @app_commands.command(name="play", description="Play a link (YouTube, Spotify, Apple Music, SoundCloud, Deezer...) or a song name")
    @app_commands.describe(query="A song, album or playlist link, or a song name like: Kesariya Arijit Singh")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def play(self, interaction: discord.Interaction, query: app_commands.Range[str, 1, 400]) -> None:
        guild = interaction.guild
        member = interaction.user
        state = getattr(member, "voice", None)
        if guild is None or not isinstance(member, discord.Member) or not state or not state.channel:
            await interaction.response.send_message("Join a voice channel first, then use `/play` again.", ephemeral=True)
            return
        channel = state.channel
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message("Stage channels aren't supported. Join a normal voice channel.", ephemeral=True)
            return
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.connect and perms.speak):
            await interaction.response.send_message(
                f"I need the **Connect** and **Speak** permissions in {channel.mention}. "
                "Ask a server admin to allow them for my role, then try again.",
                ephemeral=True,
            )
            return
        player = self.manager.get(guild.id)
        busy_elsewhere = player and player.voice_channel and player.voice_channel.id != channel.id and player.queue.current
        if busy_elsewhere:
            await interaction.response.send_message(
                f"I'm already playing in {player.voice_channel.mention}. Join it to add songs.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            resolved = await self.manager.resolve(query)
        except UnsupportedLink as exc:
            await interaction.followup.send(embed=error_embed(str(exc)), ephemeral=True)
            return
        except SourceError as exc:
            note("play failed", str(exc))
            await interaction.followup.send(embed=error_embed(f"Couldn't read that: {truncate(str(exc), 300)}"), ephemeral=True)
            return
        if not resolved.tracks:
            await interaction.followup.send(embed=error_embed("Nothing playable was found for that."), ephemeral=True)
            return
        for track in resolved.tracks:
            track.requester_id, track.requester_name = member.id, member.display_name

        player = self.manager.get_or_create(guild)
        try:
            await player.connect(channel)
        except Exception as exc:  # timeouts, missing voice libraries, Discord errors
            note("join failed", f"{type(exc).__name__}: {exc}")
            if player.queue.current is None and not player.queue.upcoming:
                await self.manager.stop(guild.id, None)
            await interaction.followup.send(embed=error_embed(f"Couldn't join {channel.mention}: {exc}"), ephemeral=True)
            return
        if player.channel is None:
            player.channel = card_channel(interaction.channel, channel, guild.me)

        idle = player.queue.current is None and not player.loading
        added, position = player.queue.add(resolved.tracks)
        if not added:
            await interaction.followup.send(embed=error_embed("The queue is full (500 songs)."), ephemeral=True)
            return
        player.ensure_running()

        where = f"Playing in {channel.mention}."
        if player.channel is None:
            where += " I can't post the player card here, so use `/nowplaying` to see it."
        elif getattr(player.channel, "id", None) != interaction.channel_id:
            where += f" The player card is in {player.channel.mention}."
        embed = added_embed(resolved, added, position, starts_now=idle and position == 1)
        await interaction.followup.send(content=where, embed=embed, ephemeral=True)

    # ------------------------------------------------------------ playback controls

    @app_commands.command(name="pause", description="Pause the music")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def pause(self, interaction: discord.Interaction) -> None:
        player = await self._controller(interaction)
        if player:
            player.pause()
            await interaction.response.send_message("⏸ Paused. Use `/resume` or the card's button to continue.", ephemeral=True)
            await player.refresh_panel()

    @app_commands.command(name="resume", description="Continue the paused music")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def resume(self, interaction: discord.Interaction) -> None:
        player = await self._controller(interaction)
        if player:
            player.resume()
            await interaction.response.send_message("▶ Playing again.", ephemeral=True)
            await player.refresh_panel()

    @app_commands.command(name="skip", description="Skip to the next song")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def skip(self, interaction: discord.Interaction) -> None:
        player = await self._controller(interaction)
        if player:
            title = player.queue.current.title if player.queue.current else "the song"
            player.skip()
            await interaction.response.send_message(f"⏭ Skipped **{discord.utils.escape_markdown(title)}**.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop the music, clear the queue and leave the voice channel")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def stop(self, interaction: discord.Interaction) -> None:
        player = await self._controller(interaction)
        if player:
            await interaction.response.send_message("⏹ Stopped and left the voice channel.", ephemeral=True)
            await self.manager.stop(player.guild.id, f"Stopped by {interaction.user.display_name}.")

    @app_commands.command(name="loop", description="Repeat the current song or the whole queue")
    @app_commands.describe(mode="Leave empty to switch to the next mode")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def loop(self, interaction: discord.Interaction, mode: Literal["off", "song", "queue"] | None = None) -> None:
        player = await self._controller(interaction)
        if player:
            if mode is None:
                player.queue.cycle_loop()
            else:
                player.queue.loop = LOOP_CHOICES[mode]
            label = LOOP_LABELS[player.queue.loop]
            await interaction.response.send_message(f"🔁 Loop: **{label}**", ephemeral=True)
            await player.refresh_panel()

    @app_commands.command(name="shuffle", description="Shuffle the songs waiting in the queue")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def shuffle(self, interaction: discord.Interaction) -> None:
        player = await self._controller(interaction)
        if player:
            count = player.queue.shuffle()
            await interaction.response.send_message(f"🔀 Shuffled {count} song{'s' if count != 1 else ''}.", ephemeral=True)
            await player.refresh_panel()

    @app_commands.command(name="remove", description="Remove a song from the queue by its number in /queue")
    @app_commands.describe(position="The song's number in /queue")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def remove(self, interaction: discord.Interaction, position: app_commands.Range[int, 1, 500]) -> None:
        player = await self._controller(interaction)
        if player:
            removed = player.queue.remove(position)
            if removed is None:
                await interaction.response.send_message(f"There is no song number {position} in the queue.", ephemeral=True)
                return
            await interaction.response.send_message(f"Removed **{discord.utils.escape_markdown(removed.label)}**.", ephemeral=True)
            await player.refresh_panel()

    # ------------------------------------------------------------ looking

    @app_commands.command(name="queue", description="Show the songs waiting to play")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def queue(self, interaction: discord.Interaction) -> None:
        player = self.manager.get(interaction.guild_id)
        pages = queue_pages(player.queue, player.elapsed) if player else []
        await send_pages(interaction, pages, empty_message=NOTHING_PLAYING)

    @app_commands.command(name="nowplaying", description="Show the song that is playing")
    @app_commands.guild_only()
    @app_commands.allowed_installs(guilds=True, users=False)
    async def nowplaying(self, interaction: discord.Interaction) -> None:
        player = self.manager.get(interaction.guild_id)
        if player is None or player.queue.current is None:
            await interaction.response.send_message(NOTHING_PLAYING, ephemeral=True)
            return
        banner = player.queue.current.banner
        files = [discord.File(io.BytesIO(banner), filename=CARD_FILENAME)] if banner else []
        view = player.render(banner=bool(files), controls=False)  # the buttons live on the channel's card
        await interaction.response.send_message(view=view, files=files, ephemeral=True)


async def setup(bot: GameBot) -> None:
    await bot.add_cog(Music(bot))
