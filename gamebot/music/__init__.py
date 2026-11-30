"""Voice music player: link resolution, audio streams, per-server queues and the player card.

Audio comes from sources yt-dlp can stream (YouTube, YouTube Music,
SoundCloud, Bandcamp, JioSaavn, ...). Spotify, Apple Music, Deezer and Tidal
are DRM-protected and cannot be streamed by anyone, so for those the bot reads
the track/album/playlist details and artwork, then plays the matching song
from YouTube (falling back to SoundCloud). The original service's artwork is
what the player shows.
"""
