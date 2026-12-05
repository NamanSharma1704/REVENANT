"""Turn what a user typed (a link from any music service, or song text) into tracks with artwork.

Measured without API keys (Nov 2026):

* Spotify: oEmbed gives title + artwork; the public embed page carries full
  track lists for playlists (50) and albums.
* Apple Music: the iTunes lookup API covers songs and albums (600px artwork);
  playlist pages embed their track list as JSON.
* Deezer: the official public API covers tracks, albums and playlists.
* Tidal: oEmbed gives single-track title + artwork.
* Amazon Music: pages are rendered entirely in the browser and expose no data,
  so its links are refused with a clear message.
* YouTube, YouTube Music, SoundCloud, Bandcamp, JioSaavn, Mixcloud and most
  other media sites: yt-dlp reads them (and streams their audio directly).

Spotify/Apple/Deezer/Tidal tracks carry no playable audio; the player finds
the same song on YouTube when it is about to play (see audio.py).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
from urllib.parse import quote, urlsplit

from gamebot.http import HttpClient, SourceError
from gamebot.music.audio import youtube_lookup
from gamebot.music.models import Collection, Resolved, Track
from gamebot.music.ytdl import is_youtube, ytdl_extract

log = logging.getLogger(__name__)

MAX_TRACKS = 100  # per link

URL_RE = re.compile(r"https?://\S+", re.I)
SPOTIFY_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z]+/)?(track|album|playlist)/([A-Za-z0-9]+)", re.I)
APPLE_RE = re.compile(r"music\.apple\.com/([a-z]{2})/(album|playlist|song)/(?:[^/?#]+/)?([^/?#]+)(?:\?[^#]*?\bi=(\d+))?", re.I)
DEEZER_RE = re.compile(r"deezer\.com/(?:[a-z]{2}/)?(track|album|playlist)/(\d+)", re.I)
TIDAL_RE = re.compile(r"tidal\.com/(?:browse/)?(track|album|playlist)/", re.I)
AMAZON_RE = re.compile(r"music\.amazon\.[a-z.]+/", re.I)
SHORT_LINK_RE = re.compile(r"(spotify\.link|deezer\.page\.link|link\.deezer\.com|apple\.co)/", re.I)


class UnsupportedLink(SourceError):
    """A link the bot recognises but cannot read (shown to the user as-is)."""


def _ms(value: Any) -> float | None:
    try:
        return float(value) / 1000 if value else None
    except (TypeError, ValueError):
        return None


def _largest(sources: list[dict[str, Any]] | None) -> str | None:
    best = None
    for src in sources or []:
        if src.get("url") and (best is None or (src.get("width") or 0) > (best.get("width") or 0)):
            best = src
    return best["url"] if best else None


# ------------------------------------------------------------------ parsers (pure, unit tested)

def parse_spotify_embed(html: str, kind: str) -> tuple[list[Track], Collection | None]:
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not match:
        raise SourceError("Spotify embed page changed (no __NEXT_DATA__)")
    entity = json.loads(match.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    cover = _largest((entity.get("coverArt") or {}).get("sources")) or _largest(
        (entity.get("visualIdentity") or {}).get("image")
    )
    name = entity.get("name") or entity.get("title") or "Spotify"
    if kind == "track":
        artists = ", ".join(a.get("name", "") for a in entity.get("artists") or []) or None
        track = Track(
            title=name, artist=artists, duration=_ms(entity.get("duration")), artwork=cover,
            url=f"https://open.spotify.com/track/{entity.get('id')}", source="Spotify",
        )
        return [track], None
    collection = Collection(name=name, source="Spotify", kind=kind, artwork=cover)
    tracks = []
    for item in entity.get("trackList") or []:
        uri = item.get("uri") or ""
        track_id = uri.rsplit(":", 1)[-1] if uri.startswith("spotify:track:") else None
        tracks.append(Track(
            title=item.get("title") or "Unknown", artist=item.get("subtitle") or None,
            duration=_ms(item.get("duration")), artwork=cover if kind == "album" else None,
            url=f"https://open.spotify.com/track/{track_id}" if track_id else None, source="Spotify",
        ))
    collection.total = len(tracks)
    return tracks, collection


def _itunes_art(url: str | None) -> str | None:
    return re.sub(r"/\d+x\d+bb\.(jpg|png)$", r"/600x600bb.\1", url) if url else None


def parse_itunes_lookup(data: dict[str, Any]) -> tuple[list[Track], Collection | None]:
    results = data.get("results") or []
    collection = None
    tracks = []
    for item in results:
        if item.get("wrapperType") == "collection":
            collection = Collection(
                name=item.get("collectionName") or "Album", source="Apple Music", kind="album",
                url=item.get("collectionViewUrl"), artwork=_itunes_art(item.get("artworkUrl100")),
                total=item.get("trackCount") or 0,
            )
        elif item.get("wrapperType") == "track" and item.get("kind") in (None, "song"):
            tracks.append(Track(
                title=item.get("trackName") or "Unknown", artist=item.get("artistName"),
                duration=_ms(item.get("trackTimeMillis")), artwork=_itunes_art(item.get("artworkUrl100")),
                url=item.get("trackViewUrl"), source="Apple Music",
            ))
    return tracks, collection


def _apple_template(art: dict[str, Any] | None, size: int = 600) -> str | None:
    url = ((art or {}).get("dictionary") or {}).get("url")
    if not url:
        return None
    return url.replace("{w}", str(size)).replace("{h}", str(size)).replace("{c}", "bb").replace("{f}", "jpg")


def parse_apple_playlist(html: str) -> tuple[list[Track], Collection]:
    match = re.search(r'<script type="application/json" id="serialized-server-data">(.*?)</script>', html, re.S)
    if not match:
        raise SourceError("Apple Music page changed (no serialized-server-data)")
    data = json.loads(match.group(1))
    og_title = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]*)"', html)
    name = re.sub(r"\s+on Apple Music$", "", og_title.group(1)) if og_title else "Apple Music playlist"
    name = name.replace("&#x27;", "'").replace("&amp;", "&")
    items: list[dict[str, Any]] = []
    header_art = None

    def walk(node: Any) -> None:
        nonlocal header_art
        if isinstance(node, dict):
            if "artistName" in node and "title" in node and "duration" in node:
                items.append(node)
            elif header_art is None and node.get("title") == name and node.get("artwork"):
                header_art = _apple_template(node["artwork"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    collection = Collection(name=name, source="Apple Music", kind="playlist", artwork=header_art)
    tracks = [
        Track(title=i.get("title") or "Unknown", artist=i.get("artistName"), duration=_ms(i.get("duration")),
              artwork=_apple_template(i.get("artwork")), source="Apple Music")
        for i in items
    ]
    collection.total = len(tracks)
    return tracks, collection


def _deezer_track(item: dict[str, Any], fallback_art: str | None = None) -> Track:
    album = item.get("album") or {}
    return Track(
        title=item.get("title") or "Unknown", artist=(item.get("artist") or {}).get("name"),
        duration=float(item["duration"]) if item.get("duration") else None,
        artwork=album.get("cover_xl") or album.get("cover_big") or fallback_art,
        url=item.get("link"), source="Deezer",
    )


def parse_deezer(kind: str, data: dict[str, Any]) -> tuple[list[Track], Collection | None]:
    if "error" in data:
        raise SourceError(f"Deezer: {data['error'].get('message', 'not found')}")
    if kind == "track":
        return [_deezer_track(data)], None
    art = data.get("cover_xl") or data.get("picture_xl") or data.get("cover_big") or data.get("picture_big")
    collection = Collection(
        name=data.get("title") or "Deezer", source="Deezer", kind=kind, url=data.get("link"), artwork=art,
        total=data.get("nb_tracks") or 0,
    )
    tracks = [_deezer_track(t, fallback_art=art) for t in (data.get("tracks") or {}).get("data") or []]
    return tracks, collection


def _yt_thumb(entry: dict[str, Any]) -> str | None:
    if entry.get("thumbnail"):
        return entry["thumbnail"]
    thumbs = [t for t in entry.get("thumbnails") or [] if t.get("url")]
    return thumbs[-1]["url"] if thumbs else None


def _service_name(info: dict[str, Any]) -> str:
    key = (info.get("extractor_key") or info.get("ie_key") or "").lower()
    for marker, name in (("youtube", "YouTube"), ("soundcloud", "SoundCloud"), ("bandcamp", "Bandcamp"),
                         ("jiosaavn", "JioSaavn"), ("mixcloud", "Mixcloud"), ("vimeo", "Vimeo"), ("twitch", "Twitch")):
        if marker in key:
            return name
    return info.get("extractor") or "Web"


def parse_ytdl(info: dict[str, Any]) -> tuple[list[Track], Collection | None]:
    """yt-dlp info (single item or flat playlist) -> tracks that can be streamed directly."""
    service = _service_name(info)

    def to_track(entry: dict[str, Any]) -> Track | None:
        page = entry.get("webpage_url") or entry.get("url")
        if not page:
            return None
        if entry.get("ie_key") == "Youtube" and not page.startswith("http"):
            page = f"https://www.youtube.com/watch?v={page}"
        return Track(
            title=entry.get("track") or entry.get("title") or "Unknown",
            artist=entry.get("artist") or entry.get("creator") or entry.get("uploader") or entry.get("channel"),
            duration=float(entry["duration"]) if entry.get("duration") else None,
            artwork=_yt_thumb(entry), url=page, source=_service_name(entry) if entry.get("ie_key") else service,
            playable_url=page,
        )

    if info.get("_type") == "playlist" or info.get("entries") is not None:
        entries = [e for e in (info.get("entries") or []) if e]
        tracks = [t for t in (to_track(e) for e in entries) if t]
        if info.get("extractor_key", "").lower().endswith("search"):
            return tracks[:1], None  # a search: just the best hit, no playlist card
        collection = Collection(
            name=info.get("title") or f"{service} playlist", source=service,
            kind="album" if "album" in (info.get("extractor") or "") else "playlist",
            url=info.get("webpage_url"), artwork=_yt_thumb(info) or (tracks[0].artwork if tracks else None),
            total=info.get("playlist_count") or len(tracks),
        )
        return tracks, collection
    track = to_track(info)
    return ([track] if track else []), None


# ------------------------------------------------------------------ resolver

class MusicResolver:
    def __init__(self, http: HttpClient) -> None:
        self._http = http

    async def resolve(self, query: str) -> Resolved:
        query = query.strip()
        url_match = URL_RE.search(query)
        if not url_match:
            return await self._search(query)
        url = url_match.group(0).rstrip(">)")
        if SHORT_LINK_RE.search(url):
            url = await self._http.final_url(url)
        if AMAZON_RE.search(url):
            raise UnsupportedLink(
                "Amazon Music links can't be read: Amazon doesn't publish any song details on its pages. "
                "Type the song name instead, e.g. `/play Kesariya Arijit Singh`."
            )
        if m := SPOTIFY_RE.search(url):
            return await self._spotify(m.group(1).lower(), m.group(2))
        if m := APPLE_RE.search(url):
            return await self._apple(m.group(1).lower(), m.group(2).lower(), m.group(3), m.group(4))
        if m := DEEZER_RE.search(url):
            return await self._deezer(m.group(1).lower(), m.group(2))
        if TIDAL_RE.search(url):
            return await self._tidal(url)
        return await self._ytdl(url)

    async def _search(self, text: str) -> Resolved:
        # YouTube lookups go through youtube_lookup like the player's: a stall gets one more try after the
        # tunnel is checked, and a bot check moves the tunnel to its other exit instead of failing /play.
        info = await youtube_lookup(f"ytsearch1:{text}")
        tracks, _ = parse_ytdl(info)
        if not tracks:
            raise SourceError(f'No results for "{text}"')
        return Resolved(tracks[:1])

    async def _ytdl(self, url: str) -> Resolved:
        if is_youtube(url):
            info = await youtube_lookup(url, limit=MAX_TRACKS)
        else:
            info = await ytdl_extract(url, flat=True, limit=MAX_TRACKS)
        tracks, collection = parse_ytdl(info)
        if not tracks:
            raise SourceError("Nothing playable was found at that link")
        return self._limited(tracks, collection)

    async def _spotify(self, kind: str, spotify_id: str) -> Resolved:
        html = await self._http.get_text(f"https://open.spotify.com/embed/{kind}/{spotify_id}")
        tracks, collection = parse_spotify_embed(html, kind)
        if collection:
            collection.url = f"https://open.spotify.com/{kind}/{spotify_id}"
        return self._limited(tracks, collection)

    async def _apple(self, country: str, kind: str, item_id: str, track_id: str | None) -> Resolved:
        if kind == "playlist":
            html = await self._http.get_text(f"https://music.apple.com/{country}/playlist/x/{item_id}")
            tracks, collection = parse_apple_playlist(html)
            collection.url = f"https://music.apple.com/{country}/playlist/{item_id}"
            return self._limited(tracks, collection)
        lookup_id = track_id or item_id
        params = {"id": lookup_id, "entity": "song", "country": country}
        data = await self._http.get_json("https://itunes.apple.com/lookup", params=params)
        tracks, collection = parse_itunes_lookup(data)
        if track_id or kind == "song":
            wanted = [t for t in tracks if t.url and lookup_id in t.url] or tracks[:1]
            return Resolved(wanted[:1])
        return self._limited(tracks, collection)

    async def _deezer(self, kind: str, deezer_id: str) -> Resolved:
        data = await self._http.get_json(f"https://api.deezer.com/{kind}/{deezer_id}")
        tracks, collection = parse_deezer(kind, data)
        return self._limited(tracks, collection)

    async def _tidal(self, url: str) -> Resolved:
        if "/track/" not in url:
            raise UnsupportedLink("Only single Tidal songs can be read. Paste a Tidal track link, or the song name.")
        data = await self._http.get_json("https://oembed.tidal.com/", params={"url": url})
        title = data.get("title") or "Unknown"
        artist = data.get("author_name")
        return Resolved([Track(title=title, artist=artist, artwork=data.get("thumbnail_url"), url=url, source="Tidal")])

    @staticmethod
    def _limited(tracks: list[Track], collection: Collection | None) -> Resolved:
        note = None
        if len(tracks) > MAX_TRACKS:
            note = f"Only the first {MAX_TRACKS} tracks were added."
            tracks = tracks[:MAX_TRACKS]
        for index, track in enumerate(tracks, start=1):
            track.collection = collection
            track.position = index if collection else None
        return Resolved(tracks, collection, note)


async def spotify_track_artwork(http: HttpClient, url: str) -> str | None:
    """Per-track cover for Spotify playlist tracks (the embed list has none), via oEmbed."""
    try:
        data = await http.get_json(f"https://open.spotify.com/oembed?url={quote(url, safe=':/')}")
    except SourceError:
        return None
    return data.get("thumbnail_url") if isinstance(data, dict) else None


def is_url(text: str) -> bool:
    return bool(URL_RE.search(text))


def host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


__all__ = ["MusicResolver", "UnsupportedLink", "spotify_track_artwork", "asyncio"]
