from datetime import datetime, timezone

from gamebot.models import Deal, Money, deal_from_dict, to_jsonable


def test_inr_uses_indian_digit_grouping():
    assert Money(12490000, "INR").format() == "₹1,24,900.00"
    assert Money(53900, "INR").format() == "₹539.00"
    assert Money(99, "INR").format() == "₹0.99"


def test_usd_is_never_rendered_with_a_rupee_sign():
    text = Money(999, "USD").format()
    assert text == "US$9.99"
    assert "₹" not in text


def test_unknown_currency_shows_code():
    assert Money(1490, "BRL").format() == "14.90 BRL"


def _deal(price_cur="INR", regular_cur="INR", verified=True):
    return Deal(
        source="itad", game_id="g", title="T", shop_id="61", shop_name="Steam",
        price=Money(100, price_cur), regular=Money(400, regular_cur), cut=75, url="https://x",
        store_low=Money(100, price_cur), expiry=datetime(2026, 12, 1, tzinfo=timezone.utc),
        regional_verified=verified,
    )


def test_verified_inr_requires_inr_and_a_verified_shop():
    assert _deal().is_verified_inr
    assert not _deal(price_cur="USD", regular_cur="USD").is_verified_inr
    assert not _deal(price_cur="INR", regular_cur="USD").is_verified_inr
    assert not _deal(verified=False).is_verified_inr  # an INR label alone is not enough


def test_store_low_only_compares_same_currency():
    assert _deal().is_store_low
    mixed = Deal(**{**_deal().__dict__, "store_low": Money(50, "USD")})
    assert not mixed.is_store_low


def test_deal_round_trips_through_json():
    deal = _deal()
    assert deal_from_dict(to_jsonable(deal)) == deal
