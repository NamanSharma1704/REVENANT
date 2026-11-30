"""PC game deals for Indian users: ITAD first, CheapShark as fallback.

Pricing rules (enforced here and in the embeds):

* A price is shown as an Indian price only when ``Deal.is_verified_inr``:
  INR from a shop verified to sell in INR. The bot never converts anything.
* ITAD is queried with country=IN. It labels every price INR but converts
  for shops without Indian pricing (GOG, Humble, ...); those conversions are
  treated as "no Indian price" (see gamebot.integrations.itad).
* CheapShark is checked whenever ITAD has no verified INR price (or is down,
  or not configured). CheapShark only offers US-store USD prices, so it can
  never satisfy the INR check; its price is kept only as a clearly labelled
  USD reference and the INR price is reported as unavailable.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from gamebot.config import Settings
from gamebot.db import Repository
from gamebot.http import SourceError
from gamebot.integrations.cheapshark import CheapSharkClient
from gamebot.integrations.itad import ITADClient, image_from_assets
from gamebot.models import Deal, PriceQuote
from gamebot.services import SyncResult
from gamebot.textutil import normalize_title

log = logging.getLogger(__name__)

ITAD_NAME = "IsThereAnyDeal"
CHEAPSHARK_NAME = "CheapShark"


class DealsService:
    source = "deals"

    def __init__(self, itad: ITADClient, cheapshark: CheapSharkClient, repo: Repository, settings: Settings) -> None:
        self.itad = itad
        self.cheapshark = cheapshark
        self.repo = repo
        self.settings = settings

    # ------------------------------------------------------------------ background sync

    async def _fetch(self) -> tuple[list[Deal], str | None]:
        """Fetch deals from ITAD, falling back to CheapShark. Returns (deals, note)."""
        itad_error: str | None = None
        if self.itad.configured:
            try:
                deals = await self.itad.deals(
                    self.settings.country, limit=200, shops=self.settings.deals_shops, sort=self.settings.deals_sort
                )
                return deals, None
            except SourceError as exc:
                itad_error = str(exc)
                log.warning("ITAD deals failed, falling back to CheapShark: %s", exc)
        else:
            itad_error = "ITAD_API_KEY not set"

        deals = await self.cheapshark.deals(page_size=60, min_savings=self.settings.deals_min_discount)
        return deals, f"CheapShark fallback (USD, no INR) because {itad_error}"

    def _is_wanted_type(self, deal: Deal) -> bool:
        if self.settings.deals_include_dlc:
            return True
        # ITAD types: game, dlc, package, or none (mostly soundtracks). CheapShark has no types.
        return deal.game_type == "game" or deal.source == "cheapshark"

    def _should_announce(self, deal: Deal, previous: dict | None, now: datetime) -> bool:
        s = self.settings
        if deal.cut < max(1, s.deals_min_discount):
            return False
        if not deal.is_verified_inr and not s.deals_post_without_inr:
            return False
        if not self._is_wanted_type(deal):
            return False
        if deal.shop_id == "16" and deal.price.is_zero:
            return False  # Epic giveaways already have their own feed

        if previous is None or previous.get("announced_price_minor") is None:
            return True
        if deal.price.amount_minor < previous["announced_price_minor"]:
            return True  # cheaper than what we last announced
        announced_at = datetime.fromisoformat(previous["announced_at"])
        return now - announced_at > timedelta(days=s.deals_reannounce_days)

    async def sync(self, now: datetime | None = None) -> SyncResult:
        now = now or datetime.now(timezone.utc)
        deals, note = await self._fetch()
        result = SyncResult(found=len(deals), note=note)
        inr_count = sum(1 for d in deals if d.is_verified_inr)
        async with self.repo.db.transaction():
            candidates = []
            for deal in deals:
                previous = await self.repo.upsert_deal(deal, now)
                if self._should_announce(deal, previous, now):
                    candidates.append(deal)
            # Keep the source's order (by default ITAD's popularity rank), capped per run.
            for deal in candidates[: self.settings.deals_max_posts_per_run]:
                key = f"{deal.source}:{deal.game_id}:{deal.shop_id}:{deal.price.amount_minor}{deal.price.currency}:{now.date()}"
                # One group per check: the deals go out together under a single heading.
                if await self.repo.enqueue("deal", key, deal, now, group_key=f"deals|{now.isoformat(timespec='seconds')}"):
                    await self.repo.mark_deal_announced(deal, now)
                    result.new += 1
        extra = f"{inr_count} with verified INR pricing"
        result.note = f"{extra}; {note}" if note else extra
        return result

    # ------------------------------------------------------------------ queries for commands

    async def latest(self, now: datetime | None = None, limit: int = 50) -> list[Deal]:
        now = now or datetime.now(timezone.utc)
        window = timedelta(minutes=self.settings.deals_interval_minutes * 2 + 30)
        deals = [d for d in await self.repo.recent_deals(now - window, limit=200) if self._is_wanted_type(d)]
        deals.sort(key=lambda d: not d.is_verified_inr)  # stable: verified Indian prices first
        return deals[:limit]

    async def top(self, limit: int, now: datetime | None = None) -> list[Deal]:
        deals = await self.latest(now, limit=200)
        inr = [d for d in deals if d.is_verified_inr]
        pool = inr or deals  # without INR data, fall back to clearly labelled non-INR deals
        pool.sort(key=lambda d: (-d.cut, d.price.amount_minor))
        return pool[:limit]

    async def search(self, query: str, limit: int = 5) -> list[PriceQuote]:
        """Look up a game's current price for India.

        Raises SourceError only when every source failed.
        """
        quotes: list[PriceQuote] = []
        itad_ok = False
        if self.itad.configured:
            try:
                games = await self.itad.search(query, results=limit)
                prices = await self.itad.prices(games, self.settings.country) if games else {}
                itad_ok = True
                for game in games[:limit]:
                    offers = prices.get(str(game.get("id")), [])
                    inr = sorted((d for d in offers if d.is_verified_inr), key=lambda d: d.price.amount_minor)
                    quotes.append(
                        PriceQuote(
                            title=game.get("title") or query,
                            game_id=str(game.get("id")),
                            image_url=image_from_assets(game.get("assets")),
                            status="inr" if inr else "unavailable",
                            inr_offers=inr[:5],
                            sources_checked=[ITAD_NAME],
                        )
                    )
            except SourceError as exc:
                log.warning("ITAD search failed for %r: %s", query, exc)

        if not quotes:
            # ITAD missing, down or found nothing: CheapShark search by title.
            try:
                found = await self.cheapshark.search(query, limit)
            except SourceError as exc:
                if not itad_ok:
                    raise SourceError(f"All deal sources failed: {exc}") from exc
                found = []
            checked = ([ITAD_NAME] if self.itad.configured else []) + [CHEAPSHARK_NAME]
            for ref in found:
                quotes.append(self._fallback_quote(ref.title, None, ref.image_url, ref, checked))
            return quotes

        # ITAD answered but without INR for some games: check CheapShark for each.
        for quote in [q for q in quotes if q.status != "inr"][:3]:
            quote.sources_checked.append(CHEAPSHARK_NAME)
            try:
                found = await self.cheapshark.search(quote.title, 3)
            except SourceError as exc:
                log.info("CheapShark lookup failed for %r: %s", quote.title, exc)
                continue
            wanted = normalize_title(quote.title)
            match = next((d for d in found if normalize_title(d.title) == wanted), None)
            if match is None:
                continue
            if match.is_verified_inr:  # same verification as ITAD; CheapShark's API is USD-only today
                quote.inr_offers, quote.status = [match], "inr"
            else:
                quote.usd_reference = match
        return quotes

    @staticmethod
    def _fallback_quote(title: str, game_id: str | None, image: str | None, ref: Deal, checked: list[str]) -> PriceQuote:
        if ref.is_verified_inr:
            return PriceQuote(title, game_id, image, "inr", inr_offers=[ref], sources_checked=list(checked))
        return PriceQuote(title, game_id, image, "unavailable", usd_reference=ref, sources_checked=list(checked))
