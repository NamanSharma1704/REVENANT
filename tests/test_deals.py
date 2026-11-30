"""ITAD + CheapShark parsing and the INR pricing rules in DealsService."""

from datetime import datetime, timedelta, timezone

import pytest

from gamebot.http import HttpStatusError, SourceError, SourceUnavailable
from gamebot.integrations.cheapshark import parse_deals as parse_cs_deals
from gamebot.integrations.itad import ITADClient, ITADNotConfigured, parse_deals_list
from gamebot.models import Deal, Money
from gamebot.services.deals_service import DealsService
from tests.conftest import fixture_json

NOW = datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ parsing

def test_itad_native_steam_inr_is_verified():
    deals = {d.title: d for d in parse_deals_list(fixture_json("itad_deals_in.json"))}
    hades = deals["Hades"]
    assert hades.is_verified_inr and hades.price.format() == "₹274.00" and hades.regular.format() == "₹1,099.00"
    assert hades.is_store_low
    assert hades.image_url.endswith("boxart.jpg")  # portrait art suits the thumbnail slot
    disco = deals["Disco Elysium - The Final Cut"]
    assert not disco.is_verified_inr and disco.price.currency == "USD"


def test_itad_converted_inr_is_not_an_indian_price():
    # Live finding: ITAD labels GOG's India price "INR" but converts it from USD at a fixed rate.
    deals = {d.title: d for d in parse_deals_list(fixture_json("itad_deals_in.json"))}
    witcher = deals["The Witcher 3 GOTY"]
    assert witcher.price.currency == "INR"
    assert not witcher.is_verified_inr
    # Even an allow-listed shop is rejected if its regular price has paise (a conversion signature).
    assert not deals["Odd Steam Price"].is_verified_inr


def test_cheapshark_prices_are_always_usd():
    deals = parse_cs_deals(fixture_json("cheapshark_deals.json"), {"1": "Steam"})
    assert deals and all(d.price.currency == "USD" and not d.is_verified_inr for d in deals)
    assert deals[0].shop_name == "Steam"
    # dealID arrives percent-encoded and must not be double-encoded
    assert "%252F" not in deals[0].url and "%2F" in deals[0].url


class _SortRejectingHttp:
    def __init__(self):
        self.calls = []

    async def get_json(self, url, params=None, headers=None):
        self.calls.append(dict(params))
        if "sort" in params:
            raise HttpStatusError(400, url, "invalid sort")
        return fixture_json("itad_deals_in.json")


async def test_itad_falls_back_to_default_order_if_sort_is_rejected():
    http = _SortRejectingHttp()
    deals = await ITADClient(http, "key").deals("IN", sort="rank")  # type: ignore[arg-type]
    assert deals and len(http.calls) == 2 and "sort" not in http.calls[1]


async def test_itad_requires_api_key():
    client = ITADClient(http=None, api_key=None)  # type: ignore[arg-type]
    assert not client.configured
    with pytest.raises(ITADNotConfigured):
        await client.deals("IN")


# ------------------------------------------------------------------ fakes

def _deal(title, cur="INR", price=100, regular=400, cut=75, source="itad", game_type="game", shop="61", verified=None):
    return Deal(
        source=source, game_id=f"id-{title}", title=title, shop_id=shop, shop_name="Steam",
        price=Money(price, cur), regular=Money(regular, cur), cut=cut, url=f"https://x/{title}", game_type=game_type,
        regional_verified=(cur == "INR" and source == "itad") if verified is None else verified,
    )


class FakeITAD:
    def __init__(self, configured=True, deals=None, games=None, prices=None, fail=False):
        self.configured = configured
        self._deals = deals or []
        self._games = games or []
        self._prices = prices or {}
        self.fail = fail

    async def deals(self, country, **kwargs):
        if self.fail:
            raise SourceUnavailable("itad down")
        assert country == "IN"
        return list(self._deals)

    async def search(self, title, results=5):
        if self.fail:
            raise SourceUnavailable("itad down")
        return self._games

    async def prices(self, games, country):
        assert country == "IN"
        return self._prices


class FakeCheapShark:
    def __init__(self, deals=None, search=None, fail=False):
        self._deals = deals or []
        self._search = search or []
        self.fail = fail
        self.searched = []

    async def deals(self, **kwargs):
        if self.fail:
            raise SourceUnavailable("cheapshark down")
        return list(self._deals)

    async def search(self, title, limit=5):
        self.searched.append(title)
        if self.fail:
            raise SourceUnavailable("cheapshark down")
        return list(self._search)


def _service(repo, settings, itad, cs):
    return DealsService(itad, cs, repo, settings)


# ------------------------------------------------------------------ search / fallback

async def test_search_ignores_converted_inr_and_falls_back(repo, settings):
    games = [{"id": "g1", "title": "Witcher 3", "assets": {}}]
    prices = {"g1": [_deal("Witcher 3", "INR", 92308, 369508, shop="35", verified=False)]}
    cs = FakeCheapShark(search=[_deal("Witcher 3", "USD", 999, 3999, source="cheapshark")])
    svc = _service(repo, settings, FakeITAD(games=games, prices=prices), cs)
    [quote] = await svc.search("witcher")
    assert quote.status == "unavailable" and quote.inr_offers == []
    assert quote.usd_reference.price.currency == "USD"


async def test_search_prefers_verified_inr(repo, settings):
    games = [{"id": "g1", "title": "Hades", "assets": {}}]
    prices = {"g1": [_deal("Hades", "USD", 999, 2499, shop="35"), _deal("Hades", "INR", 27400, 109900), _deal("Hades", "INR", 30000, 109900, shop="16")]}
    svc = _service(repo, settings, FakeITAD(games=games, prices=prices), FakeCheapShark())
    [quote] = await svc.search("hades")
    assert quote.status == "inr"
    assert quote.best.price.amount_minor == 27400
    assert all(d.is_verified_inr for d in quote.inr_offers)
    assert quote.usd_reference is None


async def test_no_inr_from_itad_falls_back_to_cheapshark_but_never_shows_usd_as_inr(repo, settings):
    games = [{"id": "g1", "title": "Disco Elysium", "assets": {}}]
    prices = {"g1": [_deal("Disco Elysium", "USD", 999, 3999)]}
    cs = FakeCheapShark(search=[_deal("Disco Elysium", "USD", 899, 899, source="cheapshark")])
    svc = _service(repo, settings, FakeITAD(games=games, prices=prices), cs)
    [quote] = await svc.search("disco")
    assert cs.searched == ["Disco Elysium"]
    assert quote.status == "unavailable"
    assert quote.inr_offers == []
    assert quote.usd_reference.price.currency == "USD"
    assert quote.sources_checked == ["IsThereAnyDeal", "CheapShark"]


async def test_itad_down_uses_cheapshark_search(repo, settings):
    cs = FakeCheapShark(search=[_deal("Hades", "USD", 1249, 1249, source="cheapshark")])
    svc = _service(repo, settings, FakeITAD(fail=True), cs)
    [quote] = await svc.search("hades")
    assert quote.status == "unavailable" and quote.usd_reference is not None


async def test_all_sources_down_raises(repo, settings):
    svc = _service(repo, settings, FakeITAD(fail=True), FakeCheapShark(fail=True))
    with pytest.raises(SourceError):
        await svc.search("hades")


# ------------------------------------------------------------------ sync / announcement rules

async def test_sync_announces_only_verified_inr_deals_above_threshold(repo, settings):
    deals = [
        _deal("Good INR", "INR", cut=75),
        _deal("Small cut", "INR", cut=20),
        _deal("USD deal", "USD", cut=90),
        _deal("Converted INR", "INR", cut=90, shop="35", verified=False),
        _deal("A DLC", "INR", cut=90, game_type="dlc"),
        _deal("A package", "INR", cut=90, game_type="package"),
        _deal("A soundtrack", "INR", cut=90, game_type=None),
        _deal("Epic giveaway", "INR", price=0, cut=100, shop="16"),
    ]
    svc = _service(repo, settings, FakeITAD(deals=deals), FakeCheapShark())
    result = await svc.sync(NOW)
    queued = [n["payload"]["title"] for n in await repo.pending_notifications()]
    assert queued == ["Good INR"]
    assert result.found == 8 and result.new == 1


async def test_same_price_is_not_reannounced_but_a_cheaper_one_is(repo, settings):
    itad = FakeITAD(deals=[_deal("Hades", price=500)])
    svc = _service(repo, settings, itad, FakeCheapShark())
    assert (await svc.sync(NOW)).new == 1
    assert (await svc.sync(NOW + timedelta(hours=2))).new == 0
    itad._deals = [_deal("Hades", price=400)]
    assert (await svc.sync(NOW + timedelta(hours=4))).new == 1
    history = await repo.price_history("itad", "id-Hades", "61")
    assert [h["price_minor"] for h in history] == [400, 500]


async def test_reannounce_after_cooldown(repo, make_settings):
    svc = _service(repo, make_settings(deals_reannounce_days=7), FakeITAD(deals=[_deal("Hades")]), FakeCheapShark())
    await svc.sync(NOW)
    assert (await svc.sync(NOW + timedelta(days=8))).new == 1


async def test_no_itad_key_uses_cheapshark_and_posts_nothing_by_default(repo, settings):
    cs = FakeCheapShark(deals=[_deal("Cheap", "USD", cut=90, source="cheapshark")])
    svc = _service(repo, settings, FakeITAD(configured=False), cs)
    result = await svc.sync(NOW)
    assert result.new == 0
    assert "CheapShark fallback" in result.note
    latest = await svc.latest(NOW)
    assert [d.title for d in latest] == ["Cheap"]  # still browsable via /deals, labelled as USD


async def test_top_prefers_inr_and_sorts_by_discount(repo, settings):
    deals = [_deal("A", cut=50), _deal("B", cut=90), _deal("C", "USD", cut=95), _deal("D", "INR", cut=99, shop="35", verified=False)]
    svc = _service(repo, settings, FakeITAD(deals=deals), FakeCheapShark())
    await svc.sync(NOW)
    assert [d.title for d in await svc.top(5, NOW)] == ["B", "A"]
