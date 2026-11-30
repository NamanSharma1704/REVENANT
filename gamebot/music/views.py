"""The music player's look: the Now Playing card, its buttons, and the queue list."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord

from gamebot.music.models import Resolved, Track
from gamebot.music.queue import LOOP_LABELS, MusicQueue
from gamebot.textutil import truncate

if TYPE_CHECKING:
    from gamebot.music.player import MusicManager

log = logging.getLogger(__name__)

MUSIC_COLOR = discord.Color.from_rgb(155, 89, 182)  # purple, apart from the gold/blue/green game feeds
BAR_WIDTH = 18
QUEUE_PAGE_SIZE = 10


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "?:??"
    seconds = int(max(0, seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def progress_bar(elapsed: float, total: float | None, width: int = BAR_WIDTH) -> str:
    """`1:23` ━━━━━●────────── `3:45`, or a LIVE marker when the length is unknown."""
    if not total:
        return f"`{fmt_duration(elapsed)}` 🔴 LIVE"
    filled = round(min(1.0, max(0.0, elapsed / total)) * width)
    return f"`{fmt_duration(elapsed)}` {'━' * filled}●{'─' * (width - filled)} `{fmt_duration(total)}`"


def source_text(track: Track) -> str:
    """'Spotify · audio from YouTube' when the audio came from somewhere else."""
    if track.played_via and track.played_via != track.source:
        return f"{track.source} · audio from {track.played_via}"
    return track.source


def collection_line(track: Track) -> str | None:
    col = track.collection
    if not col:
        return None
    line = f"{col.kind.title()}: {col.name}"
    if track.position:
        line += f" · song {track.position} of {col.total or '?'}"
    return line


def now_playing_embed(
    track: Track,
    *,
    elapsed: float,
    paused: bool,
    loop: str,
    up_next: Track | None,
    queue_count: int,
    queue_seconds: float,
    loading: bool = False,
) -> discord.Embed:
    state = "⏳ STARTING" if loading else "⏸ PAUSED" if paused else "▶ NOW PLAYING"
    embed = discord.Embed(title=truncate(track.title, 256), url=track.url, color=MUSIC_COLOR)
    embed.set_author(name=f"{state}  ·  {source_text(track)}")
    lines = [f"by **{truncate(track.artist, 200)}**"] if track.artist else []
    lines += ["", progress_bar(0 if loading else elapsed, track.duration)]
    extras = []
    if loop != "off":
        extras.append(f"🔁 Looping {'this song' if loop == 'track' else 'the queue'}")
    if extras:
        lines += ["", " · ".join(extras)]
    embed.description = "\n".join(lines)

    if track.artwork:
        embed.set_image(url=track.artwork)  # the song's cover, large
    col = track.collection
    if col and col.artwork and col.artwork != track.artwork:
        embed.set_thumbnail(url=col.artwork)  # the playlist's cover stays visible in the corner

    embed.add_field(name="Up next", value=truncate(up_next.label, 100) if up_next else "Nothing queued", inline=True)
    queue_value = f"{queue_count} song{'s' if queue_count != 1 else ''}"
    if queue_seconds:
        queue_value += f" · {fmt_duration(queue_seconds)}"
    embed.add_field(name="Queue", value=queue_value if queue_count else "Empty", inline=True)
    if track.requester_id:
        embed.add_field(name="Requested by", value=f"<@{track.requester_id}>", inline=True)

    footer = collection_line(track)
    if footer:
        embed.set_footer(text=truncate(footer, 200), icon_url=col.artwork if col and col.artwork else None)
    return embed


def finished_embed(message: str) -> discord.Embed:
    return discord.Embed(description=f"⏹ {message}", color=MUSIC_COLOR)


def added_embed(resolved: Resolved, added: int, position: int, *, starts_now: bool) -> discord.Embed:
    """Private confirmation for /play: the playlist cover big, or the song with its cover."""
    col = resolved.collection
    if col:
        embed = discord.Embed(title=truncate(col.name, 256), url=col.url, color=MUSIC_COLOR)
        embed.set_author(name=f"➕ {col.kind.upper()} ADDED  ·  {col.source}")
        seconds = sum(t.duration or 0 for t in resolved.tracks[:added])
        text = f"**{added}** song{'s' if added != 1 else ''}"
        if seconds:
            text += f" · {fmt_duration(seconds)}"
        text += " · playing now" if starts_now else f" · from queue position {position}"
        embed.description = text
        if col.artwork:
            embed.set_image(url=col.artwork)
        note = resolved.note
        if added < len(resolved.tracks):
            note = f"The queue is full, so only {added} of {len(resolved.tracks)} songs were added."
        if note:
            embed.set_footer(text=note)
        return embed

    track = resolved.tracks[0]
    embed = discord.Embed(title=truncate(track.title, 256), url=track.url, color=MUSIC_COLOR)
    embed.set_author(name=f"{'▶ PLAYING NOW' if starts_now else f'➕ ADDED TO QUEUE · #{position}'}  ·  {track.source}")
    parts = [f"by **{truncate(track.artist, 200)}**"] if track.artist else []
    if track.duration:
        parts.append(f"`{fmt_duration(track.duration)}`")
    embed.description = "  ".join(parts) or None
    if track.artwork:
        embed.set_thumbnail(url=track.artwork)
    return embed


def queue_pages(queue: MusicQueue, elapsed: float) -> list[list[discord.Embed]]:
    """Paged queue list: the current song on top, then up to 10 upcoming songs per page."""
    current = queue.current
    if current is None and not queue.upcoming:
        return []
    head = ""
    if current:
        remaining = (current.duration - elapsed) if current.duration else None
        head = f"**Now playing:** [{truncate(current.title, 80)}]({current.url or 'https://discord.com'})"
        if current.artist:
            head += f" · {truncate(current.artist, 40)}"
        if remaining is not None:
            head += f" `{fmt_duration(remaining)} left`"
        head += "\n\n"
    rows = [
        f"`{i:>2}.` {truncate(t.title, 60)}{' · ' + truncate(t.artist, 30) if t.artist else ''} `{fmt_duration(t.duration)}`"
        for i, t in enumerate(queue.upcoming, start=1)
    ]
    chunks = [rows[i : i + QUEUE_PAGE_SIZE] for i in range(0, len(rows), QUEUE_PAGE_SIZE)] or [[]]
    total = f"{len(rows)} song{'s' if len(rows) != 1 else ''} · {fmt_duration(queue.seconds_left())}"
    pages = []
    for number, chunk in enumerate(chunks, start=1):
        embed = discord.Embed(title="🎵 Music queue", color=MUSIC_COLOR)
        embed.description = head + ("\n".join(chunk) if chunk else "Nothing else is queued.")
        art = current.collection.artwork if current and current.collection else None
        if art or (current and current.artwork):
            embed.set_thumbnail(url=art or current.artwork)
        embed.set_footer(text=f"{total} · loop: {LOOP_LABELS[queue.loop]} · page {number} of {len(chunks)}")
        pages.append([embed])
    return pages


# ---------------------------------------------------------------- buttons

CONTROLS = (
    # key, emoji, label, row
    ("pause", "⏸", "Pause", 0),
    ("skip", "⏭", "Skip", 0),
    ("stop", "⏹", "Stop", 0),
    ("loop", "🔁", "Loop", 1),
    ("shuffle", "🔀", "Shuffle", 1),
    ("queue", "📜", "Queue", 1),
)


class MusicControls(discord.ui.View):
    """Buttons under the Now Playing card.

    The custom ids are fixed, so a copy registered at startup (bot.add_view) still
    answers clicks on cards posted before a restart. Only people listening in the
    bot's voice channel can use them.
    """

    def __init__(self, manager: MusicManager, *, paused: bool = False, loop: str = "off") -> None:
        super().__init__(timeout=None)
        self.manager = manager
        for key, emoji, label, row in CONTROLS:
            style = discord.ButtonStyle.secondary
            if key == "pause" and paused:
                emoji, label, style = "▶", "Resume", discord.ButtonStyle.success
            elif key == "stop":
                style = discord.ButtonStyle.danger
            elif key == "loop" and loop != "off":
                label, style = f"Loop: {LOOP_LABELS[loop]}", discord.ButtonStyle.success
            button = discord.ui.Button(custom_id=f"music:{key}", emoji=emoji, label=label, style=style, row=row)
            button.callback = self._make_callback(key)
            self.add_item(button)

    def _make_callback(self, key: str):
        async def callback(interaction: discord.Interaction) -> None:
            await self.manager.handle_button(interaction, key)

        return callback
