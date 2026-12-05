"""The music player's look: the Now Playing card, its buttons, and the queue list."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord

from gamebot.music.card import CARD_FILENAME, CardText, text_supported
from gamebot.music.models import Resolved, Track
from gamebot.music.queue import LOOP_LABELS, MusicQueue
from gamebot.textutil import truncate

if TYPE_CHECKING:
    from gamebot.music.player import MusicManager

log = logging.getLogger(__name__)

MUSIC_COLOR = discord.Color.from_rgb(155, 89, 182)  # purple, apart from the gold/blue/green game feeds
BAR_WIDTH = 18
# What the card says before a song's audio starts: looking it up on YouTube, then waiting for the link.
LOADING_FINDING = "🔍 Finding the audio…"
LOADING_STARTING = "⏳ Starting…"
# While the WARP tunnel (re)starts, every YouTube lookup waits for it; say so rather than look stuck.
LOADING_TUNNEL = "🔍 Finding the audio… (waiting for the YouTube connection to start)"
# YouTube didn't answer twice in a row: the song is tried once more after a short pause.
LOADING_RETRY = "🔍 Finding the audio… (YouTube is slow, trying again)"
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
    """The playlist or album line on the banner: "NeoBEATS by Naman Sharma · 21 of 300"."""
    col = track.collection
    if not col:
        return None
    line = col.name if col.kind == "playlist" else f"{col.kind.title()} · {col.name}"
    if track.position:
        line += f" · {track.position} of {col.total or '?'}"
    return line


def banner_text(track: Track) -> CardText:
    return CardText(title=track.title, artist=track.artist, source=source_text(track), collection=collection_line(track))


def _plain(text: str | None, limit: int) -> str:
    return discord.utils.escape_markdown(truncate(text, limit)) if text else ""


def player_card(
    track: Track,
    *,
    elapsed: float,
    paused: bool,
    loop: str,
    up_next: Track | None,
    queue_count: int,
    queue_seconds: float,
    loading: bool = False,
    loading_text: str | None = None,
    banner: bool = False,
    controls: bool = True,
) -> discord.ui.LayoutView:
    """The landscape player card: banner image, live progress, details and player buttons in one box.

    `banner` means the message carries the song's banner as an attachment named CARD_FILENAME.
    The banner holds the title and artist; when it is missing, or the fonts can't draw the
    title (see card.text_supported), they are written as text instead.
    """
    view = discord.ui.LayoutView(timeout=None)
    box = discord.ui.Container(accent_colour=MUSIC_COLOR)
    title_in_banner = banner and text_supported(track.title) and text_supported(track.artist)
    if banner:
        alt = truncate(f"{track.title} by {track.artist}" if track.artist else track.title, 200)
        box.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{CARD_FILENAME}", description=alt)))
    if not title_in_banner:
        title = _plain(track.title, 200)
        lines = [f"### [{title}]({track.url})" if track.url else f"### {title}"]
        lines.append(f"by **{_plain(track.artist, 120)}** · {source_text(track)}" if track.artist else source_text(track))
        if not banner and collection_line(track):
            lines.append(f"-# {_plain(collection_line(track), 150)}")
        box.add_item(discord.ui.TextDisplay("\n".join(lines)))

    if loading:
        status = loading_text or LOADING_STARTING
    else:
        status = ("⏸ Paused  " if paused else "") + progress_bar(elapsed, track.duration)
    details = [f"Up next **{_plain(up_next.label, 70)}**" if up_next else "Nothing up next"]
    if queue_count:
        details.append(f"{queue_count} song{'s' if queue_count != 1 else ''}"
                       + (f" · {fmt_duration(queue_seconds)}" if queue_seconds else ""))
    if loop != "off":
        details.append(f"🔁 Looping {'this song' if loop == 'track' else 'the queue'}")
    if track.requester_id:
        details.append(f"<@{track.requester_id}>")
    if title_in_banner and track.url:
        details.append(f"[Open in {track.source}]({track.url})")
    box.add_item(discord.ui.TextDisplay(f"{status}\n-# " + "  ·  ".join(details)))

    if controls:
        box.add_item(discord.ui.ActionRow(*(ControlButton(key, paused=paused, loop=loop) for key in PLAYER_ROW)))
        box.add_item(discord.ui.ActionRow(ControlButton("queue")))
    view.add_item(box)
    return view


def finished_card(message: str) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(discord.ui.TextDisplay(f"⏹ {message}"), accent_colour=MUSIC_COLOR))
    return view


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

PLAYER_ROW = ("shuffle", "pause", "skip", "loop", "stop")  # like a music app's transport row
BUTTONS = {  # key: (emoji, label, style)
    "shuffle": ("🔀", None, discord.ButtonStyle.secondary),
    "pause": ("⏸", None, discord.ButtonStyle.primary),
    "skip": ("⏭", None, discord.ButtonStyle.secondary),
    "loop": ("🔁", None, discord.ButtonStyle.secondary),
    "stop": ("⏹", None, discord.ButtonStyle.danger),
    "queue": ("📜", "Queue", discord.ButtonStyle.secondary),
}


class ControlButton(discord.ui.DynamicItem[discord.ui.Button], template=r"music:(?P<key>shuffle|pause|skip|loop|stop|queue)"):
    """A player button. Registered with bot.add_dynamic_items, so cards posted before a
    restart keep working. Only people listening in the bot's voice channel can use them
    (checked in MusicManager.handle_button).
    """

    def __init__(self, key: str, *, paused: bool = False, loop: str = "off") -> None:
        emoji, label, style = BUTTONS[key]
        if key == "pause" and paused:
            emoji, style = "▶", discord.ButtonStyle.success
        elif key == "loop" and loop != "off":
            label, style = LOOP_LABELS[loop], discord.ButtonStyle.success
        super().__init__(discord.ui.Button(custom_id=f"music:{key}", emoji=emoji, label=label, style=style))
        self.key = key

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /) -> ControlButton:
        return cls(match["key"])

    async def callback(self, interaction: discord.Interaction) -> None:
        manager: MusicManager | None = getattr(interaction.client, "music", None)
        if manager is None:
            await interaction.response.send_message("Music isn't available right now.", ephemeral=True)
            return
        await manager.handle_button(interaction, self.key)
