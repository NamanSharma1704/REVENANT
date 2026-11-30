"""Plain data models shared by integrations, services and the Discord layer.

Prices are stored as integer minor units together with an explicit ISO 4217
currency code. Formatting always uses that code, so a USD amount can never be
rendered with a rupee sign.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

INR = "INR"

_SYMBOLS = {"INR": "₹", "USD": "US$", "EUR": "€", "GBP": "£"}


def _indian_grouping(integer_part: int) -> str:
    """Format an integer with Indian digit grouping: 1234567 -> 12,34,567."""
    digits = str(integer_part)
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


@dataclass(frozen=True)
class Money:
    amount_minor: int
    currency: str
    decimals: int = 2

    @property
    def amount(self) -> Decimal:
        return Decimal(self.amount_minor) / (Decimal(10) ** self.decimals)

    @property
    def is_inr(self) -> bool:
        return self.currency == INR

    @property
    def is_zero(self) -> bool:
        return self.amount_minor == 0

    def format(self) -> str:
        whole, frac = divmod(abs(self.amount_minor), 10**self.decimals)
        sign = "-" if self.amount_minor < 0 else ""
        frac_str = f".{frac:0{self.decimals}d}" if self.decimals else ""
        if self.currency == INR:
            body = _indian_grouping(whole)
        else:
            body = f"{whole:,}"
        symbol = _SYMBOLS.get(self.currency)
        if symbol:
            return f"{sign}{symbol}{body}{frac_str}"
        return f"{sign}{body}{frac_str} {self.currency}"

    def __str__(self) -> str:
        return self.format()


# --------------------------------------------------------------------------- Epic

EpicStatus = Literal["current", "upcoming"]


@dataclass(frozen=True)
class EpicFreeGame:
    offer_id: str
    namespace: str
    title: str
    description: str | None
    status: EpicStatus
    start: datetime
    end: datetime
    store_url: str
    image_url: str | None
    original_price: Money | None
    offer_type: str
    seller: str | None
    is_free_to_play: bool = False

    @property
    def promo_key(self) -> str:
        """Stable identity of one giveaway (same game can be free again later)."""
        return f"{self.offer_id}:{self.start.isoformat()}"


# --------------------------------------------------------------------------- Deals

DealSource = Literal["itad", "cheapshark"]


@dataclass(frozen=True)
class Deal:
    source: DealSource
    game_id: str
    title: str
    shop_id: str
    shop_name: str
    price: Money
    regular: Money
    cut: int
    url: str
    image_url: str | None = None
    store_low: Money | None = None  # lowest price ever recorded at this shop
    expiry: datetime | None = None
    game_type: str | None = None
    price_changed_at: datetime | None = None
    # Set by the integration only when this shop is known to sell in the
    # region's own currency (not a price the source converted for display).
    regional_verified: bool = False

    @property
    def is_verified_inr(self) -> bool:
        """True only for a genuine Indian store price: INR, from a shop verified to price in INR."""
        return self.regional_verified and self.price.is_inr and self.regular.is_inr

    @property
    def is_store_low(self) -> bool:
        low = self.store_low
        return bool(low and low.currency == self.price.currency and self.price.amount_minor <= low.amount_minor)


PriceStatus = Literal["inr", "unavailable"]


@dataclass
class PriceQuote:
    """Result of looking up one game's price for Indian users."""

    title: str
    game_id: str | None
    image_url: str | None
    status: PriceStatus
    inr_offers: list[Deal] = field(default_factory=list)  # verified INR, cheapest first
    usd_reference: Deal | None = None  # CheapShark (US store), never shown as INR
    sources_checked: list[str] = field(default_factory=list)

    @property
    def best(self) -> Deal | None:
        return self.inr_offers[0] if self.inr_offers else None


# --------------------------------------------------------------------------- Game Pass

GamePassCategory = Literal["added", "upcoming", "leaving"]


@dataclass(frozen=True)
class GamePassEntry:
    category: GamePassCategory
    title: str
    date: date | None
    date_text: str | None
    platforms: tuple[str, ...] = ()
    tiers: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class GamePassArticle:
    guid: str
    url: str
    title: str
    published: datetime
    categories: tuple[str, ...]
    summary: str | None
    image_url: str | None
    entries: tuple[GamePassEntry, ...] = ()
    is_catalog_update: bool = False  # True for "Coming to Xbox Game Pass" style posts


# --------------------------------------------------------------------------- (de)serialization
# Models are stored as JSON in SQLite (notification payloads, cached rows).

def to_jsonable(obj: object) -> object:
    from dataclasses import fields, is_dataclass

    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_jsonable(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    return obj


def _money(d: dict | None) -> Money | None:
    return Money(int(d["amount_minor"]), d["currency"], int(d.get("decimals", 2))) if d else None


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def epic_from_dict(d: dict) -> EpicFreeGame:
    return EpicFreeGame(
        offer_id=d["offer_id"],
        namespace=d.get("namespace") or "",
        title=d["title"],
        description=d.get("description"),
        status=d["status"],
        start=datetime.fromisoformat(d["start"]),
        end=datetime.fromisoformat(d["end"]),
        store_url=d["store_url"],
        image_url=d.get("image_url"),
        original_price=_money(d.get("original_price")),
        offer_type=d.get("offer_type") or "OTHERS",
        seller=d.get("seller"),
        is_free_to_play=bool(d.get("is_free_to_play")),
    )


def deal_from_dict(d: dict) -> Deal:
    return Deal(
        source=d["source"],
        game_id=d["game_id"],
        title=d["title"],
        shop_id=d["shop_id"],
        shop_name=d["shop_name"],
        price=_money(d["price"]),  # type: ignore[arg-type]
        regular=_money(d["regular"]),  # type: ignore[arg-type]
        cut=int(d["cut"]),
        url=d["url"],
        image_url=d.get("image_url"),
        store_low=_money(d.get("store_low")),
        expiry=_dt(d.get("expiry")),
        game_type=d.get("game_type"),
        price_changed_at=_dt(d.get("price_changed_at")),
        regional_verified=bool(d.get("regional_verified")),
    )


def entry_from_dict(d: dict) -> GamePassEntry:
    return GamePassEntry(
        category=d["category"],
        title=d["title"],
        date=_date(d.get("date")),
        date_text=d.get("date_text"),
        platforms=tuple(d.get("platforms") or ()),
        tiers=tuple(d.get("tiers") or ()),
        notes=tuple(d.get("notes") or ()),
    )
