"""The Now Playing banner: a landscape player card image.

Drawn once per song (see player.py): the song's artwork blurred and darkened as
the background, the artwork itself as a rounded square on the left, and the
title, artist and playlist (with its own small cover) on the right. The live
progress bar is not part of the image; it is text under it in the Discord card,
because redrawing and re-uploading an image every few seconds would cost CPU
the audio needs.

Fonts are bundled (fonts/, Noto Sans and Noto Sans Devanagari, SIL Open Font
License) so the card looks the same everywhere. Lines mixing Hindi and Latin
are drawn in runs, each in the font that has its letters. Text the fonts can't
draw (Japanese, emoji, or Hindi where Pillow lacks text shaping) is left out of
the image and shown as Discord text instead (see text_supported).
"""

from __future__ import annotations

import asyncio
import functools
import io
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, features

WIDTH, HEIGHT = 1200, 400
ART = 320  # artwork square, px
PAD = 40
RADIUS = 28
ACCENT = (190, 140, 235)  # the music card's purple, lightened to read on dark
WHITE = (255, 255, 255)
SOFT = (215, 215, 225)
MUTED = (160, 160, 175)
MAX_ART_BYTES = 8 * 1024 * 1024
USER_AGENT = "Mozilla/5.0 (compatible; REVENANT music card)"

FONT_DIR = Path(__file__).with_name("fonts")
FONTS = {  # weight -> (Latin/Greek/Cyrillic font, Devanagari font)
    "bold": ("NotoSans-Bold.ttf", "NotoSansDevanagari-Bold.ttf"),
    "semibold": ("NotoSans-SemiBold.ttf", "NotoSansDevanagari-Bold.ttf"),
    "regular": ("NotoSans-Regular.ttf", "NotoSansDevanagari-Regular.ttf"),
}
# Code points Noto Sans draws: Latin (with accents), IPA, combining marks, Greek, Cyrillic,
# general punctuation, currency and letter-like symbols. Devanagari is handled separately.
COVERED = ((0x20, 0x7E), (0xA0, 0x2FF), (0x300, 0x36F), (0x370, 0x3FF), (0x400, 0x52F),
           (0x1E00, 0x1EFF), (0x2000, 0x206F), (0x20A0, 0x20CF), (0x2100, 0x214F))
DEVANAGARI = (0x900, 0x97F)
CARD_FILENAME = "nowplaying.jpg"


@dataclass
class CardText:
    title: str
    artist: str | None
    source: str  # "Apple Music · audio from YouTube", "YouTube", ...
    collection: str | None = None  # "NeoBEATS by Naman Sharma · 21 of 300"


@functools.lru_cache(maxsize=1)
def shaping_available() -> bool:
    """Pillow's complex text layout (raqm), needed to draw Hindi correctly. Present in Linux wheels with libfribidi."""
    try:
        return bool(features.check("raqm"))
    except Exception:
        return False


def _is_devanagari(ch: str) -> bool:
    return DEVANAGARI[0] <= ord(ch) <= DEVANAGARI[1]


def text_supported(text: str | None) -> bool:
    """Whether the bundled fonts can draw this text properly in the banner."""
    for ch in text or "":
        cp = ord(ch)
        if _is_devanagari(ch):
            if not shaping_available():
                return False
        elif not any(lo <= cp <= hi for lo, hi in COVERED):
            return False
    return True


class Typeface:
    """One weight and size in both fonts; draws mixed Hindi/Latin text in runs on a shared baseline."""

    def __init__(self, weight: str, size: int) -> None:
        latin, devanagari = FONTS[weight]
        self.size = size
        self.latin = self._load(latin, size)
        self.devanagari = self._load(devanagari, size)
        self.ascent = self.latin.getmetrics()[0] if hasattr(self.latin, "getmetrics") else size

    @staticmethod
    def _load(name: str, size: int):
        path = FONT_DIR / name
        return ImageFont.truetype(str(path), size) if path.exists() else ImageFont.load_default(size)

    def runs(self, text: str) -> list[tuple[Any, str]]:
        """Split into (font, piece) runs; spaces, digits and punctuation stay with the run they are in."""
        out: list[tuple[Any, str]] = []
        current, piece = None, ""
        for ch in text:
            font = self.devanagari if _is_devanagari(ch) else (self.latin if ch.isalpha() else current or self.latin)
            if font is not current and piece:
                out.append((current, piece))
                piece = ""
            current = font
            piece += ch
        if piece:
            out.append((current, piece))
        return out

    def length(self, text: str) -> float:
        return sum(font.getlength(piece) for font, piece in self.runs(text))

    def draw(self, draw: ImageDraw.ImageDraw, xy: tuple[float, float], text: str, fill) -> None:
        """Draw with the top of the Latin letters at y (like ImageDraw.text's default anchor)."""
        x, y = xy
        baseline = y + self.ascent
        for font, piece in self.runs(text):
            draw.text((x, baseline), piece, font=font, fill=fill, anchor="ls")
            x += font.getlength(piece)


def _fit(face: Typeface, text: str, width: float) -> str:
    """Shorten text with an ellipsis until it fits the width."""
    if face.length(text) <= width:
        return text
    while text and face.length(text + "…") > width:
        text = text[:-1]
    return text.rstrip() + "…"


def _wrap(face: Typeface, text: str, width: float, lines: int) -> list[str]:
    """Up to `lines` lines, breaking between words; the last line is shortened if needed."""
    words, out, current = text.split(), [], ""
    for i, word in enumerate(words):
        trial = f"{current} {word}".strip()
        if face.length(trial) <= width or not current:
            current = trial
            continue
        out.append(current)
        current = word
        if len(out) == lines - 1:
            current = " ".join([current, *words[i + 1:]])
            break
    out.append(current)
    return [_fit(face, line, width) for line in out[:lines]]


def _cover(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    return ImageOps.fit(image.convert("RGB"), size, method=Image.Resampling.LANCZOS)


def _open(data: bytes | None) -> Image.Image | None:
    if not data:
        return None
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
        return image
    except Exception:  # unreadable artwork: drawn without it
        return None


def render_card(artwork: bytes | None, text: CardText, collection_artwork: bytes | None = None) -> bytes:
    """The banner as JPEG bytes (about 50 to 120 KB).

    `collection_artwork` is the playlist's own cover, shown small beside the playlist line.
    The title and artist are drawn only when text_supported() says the fonts can draw them.
    """
    art = _open(artwork)
    playlist_art = _open(collection_artwork)

    # Background: the artwork blurred and darkened, fading darker towards the text side.
    if art is not None:
        small = _cover(art, (WIDTH // 8, HEIGHT // 8)).filter(ImageFilter.GaussianBlur(3))
        canvas = small.resize((WIDTH, HEIGHT), Image.Resampling.BICUBIC)
    else:
        canvas = Image.new("RGB", (WIDTH, HEIGHT), (40, 30, 55))
    shade = Image.linear_gradient("L").rotate(90, expand=True).resize((WIDTH, HEIGHT))
    dark = Image.new("RGB", (WIDTH, HEIGHT), (12, 10, 18))
    canvas = Image.composite(dark, canvas, shade.point(lambda v: 150 + v * 80 // 255))

    # Artwork: rounded square with a soft shadow.
    x0, y0 = PAD, (HEIGHT - ART) // 2
    mask = Image.new("L", (ART, ART), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, ART - 1, ART - 1), RADIUS, fill=255)
    shadow = Image.new("L", (WIDTH, HEIGHT), 0)
    ImageDraw.Draw(shadow).rounded_rectangle((x0 + 6, y0 + 12, x0 + ART + 6, y0 + ART + 12), RADIUS, fill=150)
    canvas = Image.composite(Image.new("RGB", (WIDTH, HEIGHT), (0, 0, 0)), canvas, shadow.filter(ImageFilter.GaussianBlur(14)))
    if art is not None:
        canvas.paste(_cover(art, (ART, ART)), (x0, y0), mask)
    else:
        placeholder = Image.new("RGB", (ART, ART), (70, 55, 95))
        note = Typeface("bold", 140)
        ImageDraw.Draw(placeholder).text((ART // 2, ART // 2), "♫", font=note.latin, fill=MUTED, anchor="mm")
        canvas.paste(placeholder, (x0, y0), mask)

    # Text column.
    draw = ImageDraw.Draw(canvas)
    left = x0 + ART + 56
    width = WIDTH - left - PAD
    label_face = Typeface("semibold", 29)
    label = "NOW PLAYING"
    label_face.draw(draw, (left, y0 + 4), label, ACCENT)
    source_x = left + label_face.length(label) + 18
    if text_supported(text.source):
        label_face.draw(draw, (source_x, y0 + 4), _fit(label_face, f"·  {text.source}", left + width - source_x), MUTED)

    y = y0 + 52
    if text_supported(text.title) and text_supported(text.artist):
        title_face = Typeface("bold", 76)
        title_lines = _wrap(title_face, text.title, width, 2)
        if len(title_lines) == 2 or title_face.length(title_lines[0]) > width:
            title_face = Typeface("bold", 58)
            title_lines = _wrap(title_face, text.title, width, 2)
        for line in title_lines:
            title_face.draw(draw, (left, y), line, WHITE)
            y += int(title_face.size * 1.18)
        if text.artist:
            artist_face = Typeface("regular", 38)
            artist_face.draw(draw, (left, y + 4), _fit(artist_face, text.artist, width), SOFT)

    if text.collection and text_supported(text.collection):
        small = Typeface("regular", 29)
        line_x, cover = left, 52
        if playlist_art is not None:
            cover_mask = Image.new("L", (cover, cover), 0)
            ImageDraw.Draw(cover_mask).rounded_rectangle((0, 0, cover - 1, cover - 1), 10, fill=255)
            canvas.paste(_cover(playlist_art, (cover, cover)), (left, y0 + ART - cover), cover_mask)
            line_x = left + cover + 16
        top = y0 + ART - cover // 2 - small.ascent // 2 - 4
        small.draw(draw, (line_x, top), _fit(small, text.collection, left + width - line_x), MUTED)

    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=88, optimize=True, progressive=True)
    return out.getvalue()


def _download(url: str | None) -> bytes | None:
    if not url:
        return None
    try:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.read(MAX_ART_BYTES)
    except Exception:  # artwork is decoration: the card is drawn without it
        return None


def fetch_and_render(artwork_url: str | None, collection_url: str | None, text: dict[str, Any]) -> bytes:
    """Download the artwork and draw the banner (blocking; run in a thread or the helper process)."""
    collection = _download(collection_url) if collection_url and collection_url != artwork_url else None
    return render_card(_download(artwork_url), CardText(**text), collection)


async def make_banner(artwork_url: str | None, collection_url: str | None, text: CardText) -> bytes:
    """The banner for a song. Background work (the next song) runs in the rationed helper process."""
    from gamebot.music.worker import get_worker
    from gamebot.music.ytdl import BACKGROUND

    helper = get_worker() if BACKGROUND.get() else None
    if helper is not None:
        return await helper.render_card(artwork_url, collection_url, asdict(text))
    return await asyncio.to_thread(fetch_and_render, artwork_url, collection_url, asdict(text))
