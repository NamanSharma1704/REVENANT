"""Music data models."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Collection:
    """A playlist or album a track was queued from (its artwork stays visible in the player)."""

    name: str
    source: str  # "Spotify", "Apple Music", "YouTube", ...
    kind: str = "playlist"  # "playlist" | "album"
    url: str | None = None
    artwork: str | None = None
    total: int = 0


@dataclass
class Track:
    title: str
    artist: str | None = None
    duration: float | None = None  # seconds; None for live streams or unknown
    artwork: str | None = None
    url: str | None = None  # page link shown to users
    source: str = "YouTube"  # where the link came from
    # A page yt-dlp can stream directly. None means "find this song on YouTube/SoundCloud".
    playable_url: str | None = None
    collection: Collection | None = None
    position: int | None = None  # 1-based position within the collection
    requester_id: int | None = None
    requester_name: str | None = None
    # Filled in when the audio is found (e.g. "YouTube" when a Spotify track plays via YouTube).
    played_via: str | None = None
    uid: int = field(default=0, compare=False)
    # The Now Playing banner (JPEG), drawn when the song's audio is prepared.
    banner: bytes | None = field(default=None, compare=False, repr=False)

    @property
    def search_query(self) -> str:
        return " ".join(part for part in (self.artist, self.title) if part)

    @property
    def label(self) -> str:
        return f"{self.title} · {self.artist}" if self.artist else self.title


@dataclass
class Resolved:
    """Result of turning what a user typed into tracks."""

    tracks: list[Track]
    collection: Collection | None = None
    note: str | None = None  # e.g. "only the first 100 tracks were added"


@dataclass
class Stream:
    """A playable audio stream for FFmpeg."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)
    is_opus: bool = False  # Opus audio can be passed through without re-encoding (saves CPU)
    via: str = "YouTube"
    page_url: str | None = None
    title: str | None = None
    duration: float | None = None
    artwork: str | None = None
    # YouTube links only start working a few seconds after they are issued (403 before that).
    available_at: float | None = None
    note: str | None = None
    # The proxy the link was fetched through (the WARP tunnel). YouTube links only work from
    # the address that asked for them, so FFmpeg must stream through the same proxy.
    proxy: str | None = None
    # The YouTube app yt-dlp posed as to get the link ("visionos", "default", ...), for /healthz.
    client: str | None = None
