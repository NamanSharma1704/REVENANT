"""CheapShark API integration (fallback deals source).

Docs: https://apidocs.cheapshark.com/

Important limitation, verified against the live API: CheapShark only
publishes US storefront prices in US dollars and has no country or currency
parameter. Its prices are therefore always modelled as USD. The deals
service uses CheapShark as a fallback *reference* and will never show these
amounts as INR or convert them.

CheapShark rejects requests without a descriptive User-Agent (HTTP 400), which
the shared HttpClient always sends.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

from gamebot.http import HttpClient, SourceError
from gamebot.models import Deal, Money

log = logging.getLogger(__name__)

API_BASE = "https://www.cheapshark.com/api/1.0"
CURRENCY = "USD"  # CheapShark has no regional pricing; every amount is USD.


def _usd(value: Any) -> Money | None:
    try:
        return Money(round(float(value) * 100), CURRENCY)
    except (TypeError, ValueError):
        return None


def _redirect(deal_id: str) -> str:
    # dealID values arrive already percent-encoded; keep existing escapes intact.
    return "https://www.cheapshark.com/redirect?dealID=" + quote(deal_id, safe="%")


def _image(item: dict[str, Any]) -> str | None:
    app_id = item.get("steamAppID")
    if app_id:
        return f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
    return item.get("thumb")


def parse_deals(payload: list[dict[str, Any]], stores: dict[str, str]) -> list[Deal]:
    if not isinstance(payload, list):
        raise SourceError("Unexpected CheapShark deals response shape")
    deals = []
    for item in payload:
        price, regular = _usd(item.get("salePrice")), _usd(item.get("normalPrice"))
        if price is None or regular is None or not item.get("dealID"):
            continue
        try:
            cut = round(float(item.get("savings") or 0))
        except ValueError:
            cut = 0
        store_id = str(item.get("storeID"))
        deals.append(
            Deal(
                source="cheapshark",
                game_id=str(item.get("gameID")),
                title=(item.get("title") or "Unknown game").strip(),
                shop_id=store_id,
                shop_name=stores.get(store_id, f"Store {store_id}"),
                price=price,
                regular=regular,
                cut=cut,
                url=_redirect(item["dealID"]),
                image_url=_image(item),
            )
        )
    return deals


def parse_game_search(payload: list[dict[str, Any]]) -> list[Deal]:
    """Parse /games?title= results (cheapest current US price per game)."""
    if not isinstance(payload, list):
        raise SourceError("Unexpected CheapShark games response shape")
    results = []
    for item in payload:
        price = _usd(item.get("cheapest"))
        if price is None or not item.get("cheapestDealID"):
            continue
        results.append(
            Deal(
                source="cheapshark",
                game_id=str(item.get("gameID")),
                title=(item.get("external") or "Unknown game").strip(),
                shop_id="cheapest",
                shop_name="Cheapest US store",
                price=price,
                regular=price,  # /games does not return the regular price
                cut=0,
                url=_redirect(item["cheapestDealID"]),
                image_url=_image(item),
            )
        )
    return results


class CheapSharkClient:
    def __init__(self, http: HttpClient) -> None:
        self._http = http
        self._stores: dict[str, str] = {}

    async def stores(self) -> dict[str, str]:
        if not self._stores:
            payload = await self._http.get_json(f"{API_BASE}/stores")
            if not isinstance(payload, list):
                raise SourceError("Unexpected CheapShark stores response shape")
            self._stores = {str(s["storeID"]): s["storeName"] for s in payload if s.get("isActive")}
        return self._stores

    async def deals(self, *, page_size: int = 60, sort_by: str = "Deal Rating", min_savings: int = 0) -> list[Deal]:
        stores = await self.stores()
        params = {"pageSize": page_size, "sortBy": sort_by, "onSale": 1}
        payload = await self._http.get_json(f"{API_BASE}/deals", params=params)
        return [d for d in parse_deals(payload, stores) if d.cut >= min_savings]

    async def search(self, title: str, limit: int = 5) -> list[Deal]:
        payload = await self._http.get_json(f"{API_BASE}/games", params={"title": title, "limit": limit})
        return parse_game_search(payload)
