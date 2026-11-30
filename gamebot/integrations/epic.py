"""Epic Games Store free games integration.

Source: the official freeGamesPromotions endpoint queried for India.

How "free" is decided (verified against live responses):

* The endpoint returns every title in Epic's promotions block, which also
  includes ordinary sales (for example 20% or 70% off) and free-to-play games.
  The "freegames" category tag is present on all of them, so it is not used.
* discountSetting.discountPercentage is the share of the price the buyer
  still pays: 0 means free, 20 means 80% off.
* A game is a giveaway when a promotional offer has discountPercentage == 0.
  Current offers come from promotionalOffers, future ones from
  upcomingPromotionalOffers.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from gamebot.http import HttpClient, SourceError
from gamebot.models import EpicFreeGame, Money

log = logging.getLogger(__name__)

API_URL = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
STORE_BASE = "https://store.epicgames.com/en-US"
FREE_GAMES_PAGE = f"{STORE_BASE}/free-games"

_IMAGE_PREFERENCE = (
    "OfferImageWide",
    "DieselStoreFrontWide",
    "VaultOpened",
    "VaultClosed",
    "featuredMedia",
    "Thumbnail",
    "OfferImageTall",
    "DieselStoreFrontTall",
)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _store_url(element: dict[str, Any]) -> str:
    """Build the product URL. productSlug is often null, so fall back to the mappings."""
    section = "bundles" if element.get("offerType") == "BUNDLE" else "p"
    candidates: list[str] = []
    for mapping in element.get("offerMappings") or []:
        if mapping.get("pageSlug"):
            candidates.append(mapping["pageSlug"])
    for mapping in (element.get("catalogNs") or {}).get("mappings") or []:
        if mapping.get("pageType") == "productHome" and mapping.get("pageSlug"):
            candidates.append(mapping["pageSlug"])
    product_slug = element.get("productSlug")
    if product_slug and product_slug != "[]":
        candidates.append(product_slug.split("/")[0])
    if candidates:
        return f"{STORE_BASE}/{section}/{candidates[0]}"
    return FREE_GAMES_PAGE


def _image_url(element: dict[str, Any]) -> str | None:
    images: dict[str, str] = {}
    for image in element.get("keyImages") or []:
        if image.get("type") and image.get("url"):
            images.setdefault(image["type"], image["url"])
    for kind in _IMAGE_PREFERENCE:
        if kind in images:
            return images[kind]
    return None


def _original_price(element: dict[str, Any]) -> Money | None:
    total = (element.get("price") or {}).get("totalPrice") or {}
    currency = total.get("currencyCode")
    original = total.get("originalPrice")
    if not currency or original is None:
        return None
    decimals = (total.get("currencyInfo") or {}).get("decimals", 2)
    return Money(int(original), currency, int(decimals))


def _free_offers(block: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    offers = []
    for group in block or []:
        for offer in group.get("promotionalOffers") or []:
            setting = offer.get("discountSetting") or {}
            if setting.get("discountType") == "PERCENTAGE" and setting.get("discountPercentage") == 0:
                offers.append(offer)
    return offers


def parse_free_games(payload: dict[str, Any], now: datetime | None = None) -> list[EpicFreeGame]:
    """Extract current and upcoming giveaways from a freeGamesPromotions payload."""
    now = now or datetime.now(timezone.utc)
    try:
        elements = payload["data"]["Catalog"]["searchStore"]["elements"]
    except (KeyError, TypeError) as exc:
        raise SourceError("Unexpected Epic response shape (missing data.Catalog.searchStore.elements)") from exc

    games: list[EpicFreeGame] = []
    seen: set[str] = set()
    for element in elements or []:
        promotions = element.get("promotions") or {}
        title = (element.get("title") or "").strip()
        if not title:
            continue

        offers = _free_offers(promotions.get("promotionalOffers"))
        offers += _free_offers(promotions.get("upcomingPromotionalOffers"))

        for offer in offers:
            start, end = _parse_dt(offer.get("startDate")), _parse_dt(offer.get("endDate"))
            if not start or not end or end <= now:
                continue
            # Status comes from the dates, so a stale CDN response cannot mislabel it.
            status = "current" if start <= now else "upcoming"
            if status == "current":
                # The live price must actually be zero for a current giveaway.
                discount_price = ((element.get("price") or {}).get("totalPrice") or {}).get("discountPrice")
                if discount_price not in (0, None):
                    continue

            price = _original_price(element)
            is_mystery = "mystery game" in title.lower()
            is_f2p = bool(price is not None and price.is_zero and not is_mystery)
            description = (element.get("description") or "").strip() or None
            if description and description.lower() == title.lower():
                description = None

            game = EpicFreeGame(
                offer_id=element.get("id") or title,
                namespace=element.get("namespace") or "",
                title=title,
                description=description,
                status=status,
                start=start,
                end=end,
                store_url=_store_url(element),
                image_url=_image_url(element),
                original_price=None if (price is None or price.is_zero) else price,
                offer_type=element.get("offerType") or "OTHERS",
                seller=(element.get("seller") or {}).get("name"),
                is_free_to_play=is_f2p,
            )
            if game.promo_key not in seen:
                seen.add(game.promo_key)
                games.append(game)

    games.sort(key=lambda g: (g.status != "current", g.start, g.title.lower()))
    return games


class EpicClient:
    def __init__(self, http: HttpClient, country: str = "IN") -> None:
        self._http = http
        self._country = country

    async def fetch_raw(self) -> dict[str, Any]:
        params = {"locale": "en-US", "country": self._country, "allowCountries": self._country}
        payload = await self._http.get_json(API_URL, params=params)
        if not isinstance(payload, dict):
            raise SourceError("Epic returned a non-object payload")
        if payload.get("errors"):
            log.warning("Epic returned errors alongside data: %s", str(payload["errors"])[:300])
        return payload

    async def fetch_free_games(self, now: datetime | None = None) -> list[EpicFreeGame]:
        return parse_free_games(await self.fetch_raw(), now)
