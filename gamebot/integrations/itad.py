"""IsThereAnyDeal (ITAD) API v2 integration.

Docs: https://docs.isthereanydeal.com/  (requires a free API key).

IMPORTANT, measured against the live API on 30 Nov 2026: with country=IN,
ITAD labels *every* price "INR", including shops that do not sell in rupees.
For those it converts the shop's USD price at a fixed rate (exactly 92.40 INR
per USD for GamesPlanet US, GameBillet, WinGameStore, IndieGala, Nuuvem and
MacGameStore; nearly always for GOG, Humble and Fanatical). A currency code of
"INR" therefore does NOT prove an Indian store price.

A price is marked ``regional_verified`` only when it comes from a shop shown
to sell natively in INR (see NATIVE_INR_SHOPS) and its regular price is a
whole rupee amount (converted prices almost never are). Steam prices were
cross-checked against Steam's own India store API and matched exactly.

Rate limit (documented): 1000 requests per 5 minutes, 429 + Retry-After when
exceeded. The bot makes a handful of requests per sync, far below that.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from gamebot.http import HttpClient, HttpStatusError, SourceError
from gamebot.models import Deal, Money

log = logging.getLogger(__name__)

API_BASE = "https://api.isthereanydeal.com"

# Shops with a genuine Indian storefront priced in INR. Evidence: their INR to
# USD ratios vary per game (17 to 95, regional pricing) instead of sitting on
# one exchange rate, and their regular prices are always whole rupees.
NATIVE_INR_SHOPS = {
    61: "Steam",
    16: "Epic Game Store",
    48: "Microsoft Store",
}


def is_native_inr(shop_id: int | str | None, price: Money, regular: Money) -> bool:
    try:
        shop = int(shop_id)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return (
        shop in NATIVE_INR_SHOPS
        and price.currency == "INR"
        and regular.currency == "INR"
        and regular.amount_minor % 100 == 0  # converted amounts land on random paise
    )


class ITADNotConfigured(SourceError):
    """Raised when an ITAD call is attempted without an API key."""


def _money(obj: dict[str, Any] | None) -> Money | None:
    if not obj or obj.get("currency") is None:
        return None
    if obj.get("amountInt") is not None:
        minor = int(obj["amountInt"])
    elif obj.get("amount") is not None:
        minor = round(float(obj["amount"]) * 100)
    else:
        return None
    return Money(minor, str(obj["currency"]).upper())


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def image_from_assets(assets: dict[str, Any] | None) -> str | None:
    assets = assets or {}
    # Portrait box art first: it fills Discord's small thumbnail slot much better than a wide banner.
    for key in ("boxart", "banner400", "banner600", "banner300", "banner145"):
        if assets.get(key):
            return assets[key]
    return None


def parse_deal(game: dict[str, Any], deal: dict[str, Any]) -> Deal | None:
    """Build a Deal from one ITAD game + deal object. Returns None if prices are missing."""
    price = _money(deal.get("price"))
    regular = _money(deal.get("regular"))
    if price is None or regular is None:
        return None
    shop = deal.get("shop") or {}
    slug = game.get("slug") or ""
    # storeLow (this shop's own record low) rather than historyLow, which spans
    # all shops and can itself be one of ITAD's converted prices.
    return Deal(
        source="itad",
        game_id=str(game.get("id")),
        title=(game.get("title") or "Unknown game").strip(),
        shop_id=str(shop.get("id")),
        shop_name=shop.get("name") or "Unknown store",
        price=price,
        regular=regular,
        cut=int(deal.get("cut") or 0),
        url=deal.get("url") or f"https://isthereanydeal.com/game/{slug}/",
        image_url=image_from_assets(game.get("assets")),
        store_low=_money(deal.get("storeLow")),
        expiry=_dt(deal.get("expiry")),
        game_type=game.get("type"),
        price_changed_at=_dt(deal.get("timestamp")),
        regional_verified=is_native_inr(shop.get("id"), price, regular),
    )


def parse_deals_list(payload: dict[str, Any]) -> list[Deal]:
    if not isinstance(payload, dict) or not isinstance(payload.get("list"), list):
        raise SourceError("Unexpected ITAD deals response shape")
    deals = []
    for item in payload["list"]:
        deal = parse_deal(item, item.get("deal") or {})
        if deal:
            deals.append(deal)
    return deals


def parse_prices(payload: list[dict[str, Any]], games: dict[str, dict[str, Any]]) -> dict[str, list[Deal]]:
    """Map ITAD game id -> list of shop prices (all currencies, as returned)."""
    if not isinstance(payload, list):
        raise SourceError("Unexpected ITAD prices response shape")
    result: dict[str, list[Deal]] = {}
    for entry in payload:
        game_id = str(entry.get("id"))
        game = games.get(game_id, {"id": game_id})
        offers = []
        for raw in entry.get("deals") or []:
            deal = parse_deal(game, raw)
            if deal:
                offers.append(deal)
        result[game_id] = offers
    return result


class ITADClient:
    def __init__(self, http: HttpClient, api_key: str | None) -> None:
        self._http = http
        self._api_key = api_key

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            raise ITADNotConfigured("ITAD_API_KEY is not set")
        # Header auth (documented as ITAD-API-Key) keeps the key out of URLs and logs.
        return {"ITAD-API-Key": self._api_key}

    async def deals(
        self,
        country: str,
        *,
        limit: int = 200,
        offset: int = 0,
        shops: tuple[int, ...] = (),
        sort: str | None = None,
    ) -> list[Deal]:
        headers = self._headers()  # fail fast without a key, before building the request
        params: dict[str, Any] = {"country": country, "limit": limit, "offset": offset}
        if shops:
            params["shops"] = ",".join(str(s) for s in shops)
        if sort:
            params["sort"] = sort
        try:
            payload = await self._http.get_json(f"{API_BASE}/deals/v2", params=params, headers=headers)
        except HttpStatusError as exc:
            # "rank" is accepted today but not in ITAD's documented examples; never let it break syncing.
            if exc.status != 400 or "sort" not in params:
                raise
            log.warning("ITAD rejected sort=%r (%s); retrying with the default order", sort, exc.body[:120])
            params.pop("sort")
            payload = await self._http.get_json(f"{API_BASE}/deals/v2", params=params, headers=headers)
        return parse_deals_list(payload)

    async def search(self, title: str, results: int = 5) -> list[dict[str, Any]]:
        headers = self._headers()
        payload = await self._http.get_json(
            f"{API_BASE}/games/search/v1", params={"title": title, "results": results}, headers=headers
        )
        if not isinstance(payload, list):
            raise SourceError("Unexpected ITAD search response shape")
        return payload

    async def prices(self, games: list[dict[str, Any]], country: str) -> dict[str, list[Deal]]:
        """Current prices in every shop (sale or not) for up to 200 games."""
        headers = self._headers()
        if not games:
            return {}
        by_id = {str(g["id"]): g for g in games if g.get("id")}
        payload = await self._http.post_json(
            f"{API_BASE}/games/prices/v3", params={"country": country}, json=list(by_id)[:200], headers=headers
        )
        return parse_prices(payload, by_id)
