"""Cover art for game titles, used as small thumbnails in /gamepass lists.

Sources, in order (measured on 54 Game Pass titles from Nov 2026 posts):

1. Microsoft Store catalog: 45/54, including console-only and back-compat
   games (Banjo-Kazooie, Perfect Dark) that no PC store sells. Note: this
   title search endpoint is not a documented public API; if it fails or
   changes, lookups fall through to ITAD.
2. IsThereAnyDeal: fills some gaps (e.g. Dragon Ball Xenoverse 2).

Only exact (normalised) title matches are accepted, so a wrong game's
picture is never shown; no match simply means no thumbnail.
"""

from __future__ import annotations

import logging

from gamebot.http import HttpClient, SourceError
from gamebot.integrations.itad import ITADClient, image_from_assets
from gamebot.textutil import normalize_title

log = logging.getLogger(__name__)

MS_SEARCH_URL = "https://displaycatalog.mp.microsoft.com/v7.0/productFamilies/autosuggest"
THUMB_SIZE = "?w=256&h=256"  # Microsoft's image server resizes on request (about 30 KB)


class ArtworkClient:
    def __init__(self, http: HttpClient, itad: ITADClient | None = None) -> None:
        self._http = http
        self._itad = itad

    async def _microsoft(self, title: str) -> str | None:
        data = await self._http.get_json(
            MS_SEARCH_URL,
            params={"market": "IN", "languages": "en-US", "query": title, "productFamilyNames": "Games"},
        )
        if not isinstance(data, dict):
            raise SourceError("Unexpected Microsoft catalog response")
        want = normalize_title(title)
        for family in data.get("Results") or []:
            for product in family.get("Products") or []:
                icon = product.get("Icon")
                if icon and normalize_title(product.get("Title") or "") == want:
                    url = "https:" + icon if icon.startswith("//") else icon
                    return url + THUMB_SIZE if "?" not in url else url
        return None

    async def _itad_art(self, title: str) -> str | None:
        if self._itad is None or not self._itad.configured:
            return None
        want = normalize_title(title)
        for game in await self._itad.search(title, results=5):
            if normalize_title(game.get("title") or "") == want:
                return image_from_assets(game.get("assets"))
        return None

    async def find(self, title: str) -> tuple[str | None, bool]:
        """(image url or None, complete). complete=False means a source failed; try again later."""
        complete = True
        for source in (self._microsoft, self._itad_art):
            try:
                url = await source(title)
            except SourceError as exc:
                log.info("Artwork lookup for %r failed in %s: %s", title, source.__name__, exc)
                complete = False
                continue
            if url:
                return url, True
        return None, complete
