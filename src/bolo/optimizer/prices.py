"""What each recipe item costs at each store, from the collected prices.

Per item and store: the cheapest approved, non-stale product, priced by its
variant's rule:

- pack: the full package price.
- loose: price per kg x the variant's typical weight (one real onion), unless
  the product is sold per piece or per bunch, then its price.
- weight_target: the cheapest combination of packs reaching target_kg, or a
  counter product's price per kg x target_kg.

`choose: cheapest` takes the cheapest variant; `first_available` the first
variant the store has. Rows whose retailer name has nothing in common with the
catalog product are dropped: retailers sometimes report a price under the wrong
product (Nissin noodles as "yellow onion").
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache

from bolo.config import Item, Pricing, Recipe, Variant
from bolo.matching.sizes import is_loose, parse_size, size_from_units
from bolo.text import fold

_PIECE = re.compile(r"\b(?:buc|bucata|bucati|bucat|legatura|pret/buc|pret/legatura)\b")
_TOKEN = re.compile(r"[a-z]{3,}")


@dataclass(frozen=True)
class Line:
    """One thing put in the basket."""

    product: str
    quantity: float  # packs, or kg for weighed products
    unit_price: float
    per_kg: bool
    promo: bool

    @property
    def cost(self) -> float:
        return self.quantity * self.unit_price


@dataclass(frozen=True)
class Offer:
    """How an item is bought at one store, and what it costs."""

    item_id: str
    variant_id: str
    cost: float
    lines: tuple[Line, ...]

    @property
    def promo(self) -> bool:
        return any(line.promo for line in self.lines)

    def describe(self) -> str:
        parts = []
        for ln in self.lines:
            if ln.per_kg:
                parts.append(f"{ln.quantity:g} kg {ln.product} @ {ln.unit_price:.2f}/kg")
            else:
                qty = f"{ln.quantity:g} x " if ln.quantity != 1 else ""
                parts.append(f"{qty}{ln.product} @ {ln.unit_price:.2f}")
        return " + ".join(parts) + (" (promo)" if self.promo else "")


@dataclass(frozen=True)
class PriceRow:
    product_id: str
    store_id: str
    price: float
    promo: bool
    price_date: datetime
    retail_name: str | None
    catalog_name: str
    unit: str | None


@dataclass
class PriceStats:
    rows: int = 0
    stale: int = 0
    mismatched: list[str] = field(default_factory=list)


# --------------------------------------------------------------- product checks


def names_agree(retail: str | None, catalog: str) -> bool:
    """The retailer's name plausibly is the catalog product.

    True when a word of 3+ letters of one is a prefix of a word of the other
    ("ROSI680" / "Rosii"), or both names give the same package size.
    """
    if not retail:
        return True
    return _names_agree(retail, catalog)


@lru_cache(maxsize=8192)
def _tokens(name: str) -> frozenset[str]:
    return frozenset(_TOKEN.findall(fold(name)))


@lru_cache(maxsize=8192)
def _names_agree(retail: str, catalog: str) -> bool:
    a, b = _tokens(retail), _tokens(catalog)
    if not a or not b:
        return True
    if any(x.startswith(y) or y.startswith(x) for x in a for y in b):
        return True
    size_a, size_b = parse_size(retail), parse_size(catalog)
    return size_a is not None and size_a == size_b


def sold_per_kg(row: PriceRow) -> bool:
    return _sold_per_kg(row.retail_name, row.catalog_name, row.unit)


@lru_cache(maxsize=8192)
def _sold_per_kg(retail: str | None, catalog: str, unit: str | None) -> bool:
    names = [n for n in (retail, catalog) if n]
    if any(_PIECE.search(fold(n)) for n in names):
        return False
    return any(is_loose(n, [unit]) for n in names)


def pack_kg(row: PriceRow) -> float | None:
    """Package weight in kg: retailer's name first (what is really sold), then catalog, unit."""
    for size in (
        parse_size(row.retail_name) if row.retail_name else None,
        parse_size(row.catalog_name),
        size_from_units([row.unit]),
    ):
        if size is not None:
            return size.to("kg")
    return None


# ------------------------------------------------------------------ pricing


def cheapest_combination(
    packs: list[tuple[float, float, PriceRow]], target_kg: float
) -> tuple[float, list[tuple[int, PriceRow]]] | None:
    """Cheapest multiset of packs (kg, price, row) weighing at least target_kg."""
    if not packs:
        return None
    unit_g = 10  # 10 g resolution
    target = math.ceil(target_kg * 1000 / unit_g - 1e-9)
    # dp[w] = (cost, choice list) to reach at least w units
    best: list[tuple[float, tuple[int, ...]] | None] = [None] * (target + 1)
    best[0] = (0.0, ())
    for w in range(1, target + 1):
        for i, (kg, price, _) in enumerate(packs):
            size = max(1, round(kg * 1000 / unit_g))
            prev = best[max(0, w - size)]
            if prev is None:
                continue
            cand = prev[0] + price
            if best[w] is None or cand < best[w][0] - 1e-9:
                best[w] = (cand, (*prev[1], i))
    if best[target] is None:
        return None
    cost, choice = best[target]
    counts: dict[int, int] = {}
    for i in choice:
        counts[i] = counts.get(i, 0) + 1
    return cost, [(n, packs[i][2]) for i, n in sorted(counts.items())]


def price_variant(variant: Variant, item_id: str, rows: list[PriceRow]) -> Offer | None:
    """The cheapest way to buy one variant at one store, from that store's rows."""
    offers: list[Offer] = []
    if variant.pricing is Pricing.WEIGHT_TARGET:
        target = variant.target_kg or 1.0
        packs = []
        for r in rows:
            if sold_per_kg(r):
                offers.append(
                    Offer(item_id, variant.id, r.price * target,
                          (Line(r.catalog_name, target, r.price, True, r.promo),))
                )  # fmt: skip
            elif (kg := pack_kg(r)) is not None and kg > 0:
                packs.append((kg, r.price, r))
        combo = cheapest_combination(packs, target)
        if combo is not None:
            cost, picks = combo
            lines = tuple(Line(r.catalog_name, n, r.price, False, r.promo) for n, r in picks)
            offers.append(Offer(item_id, variant.id, cost, lines))
    else:
        for r in rows:
            if variant.pricing is Pricing.LOOSE and sold_per_kg(r):
                kg = variant.typical_weight_kg or 1.0
                line = Line(r.catalog_name, kg, r.price, True, r.promo)
            else:
                line = Line(r.catalog_name, 1, r.price, False, r.promo)
            offers.append(Offer(item_id, variant.id, line.cost, (line,)))
    return min(offers, key=lambda o: o.cost, default=None)


def price_item(item: Item, rows_by_variant: dict[str, list[PriceRow]]) -> Offer | None:
    best = None
    for variant in item.enabled_variants:
        offer = price_variant(variant, item.id, rows_by_variant.get(variant.id, []))
        if offer is None:
            continue
        if item.choose == "first_available":
            return offer
        if best is None or offer.cost < best.cost:
            best = offer
    return best


# ------------------------------------------------------------------ loading


def load_rows(
    conn: sqlite3.Connection,
    store_ids: Iterable[str],
    now: datetime,
    stale_after_days: int,
    stats: PriceStats | None = None,
) -> list[PriceRow]:
    """Latest price per product and store for the given stores; stale and mismatched dropped."""
    stats = stats if stats is not None else PriceStats()
    ids = list(store_ids)
    cutoff = now - timedelta(days=stale_after_days)
    out = []
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
            f"""SELECT lp.product_id, lp.store_id, lp.price, lp.promo, lp.price_date,
                       lp.retail_name, p.name AS catalog_name, lp.unit
                FROM latest_prices lp JOIN products p ON p.id = lp.product_id
                WHERE lp.store_id IN ({marks})""",
            chunk,
        ):
            stats.rows += 1
            date = datetime.fromisoformat(r["price_date"])
            if date < cutoff:
                stats.stale += 1
                continue
            if not names_agree(r["retail_name"], r["catalog_name"]):
                stats.mismatched.append(f"{r['retail_name']} != {r['catalog_name']}")
                continue
            out.append(
                PriceRow(r["product_id"], r["store_id"], r["price"], bool(r["promo"]), date,
                         r["retail_name"], r["catalog_name"], r["unit"])
            )  # fmt: skip
    return out


def load_matches(conn: sqlite3.Connection, recipe: Recipe) -> dict[str, tuple[str, str]]:
    """product_id -> (item_id, variant_id) for the recipe's approved products."""
    out = {}
    for r in conn.execute(
        "SELECT item_id, variant_id, product_id FROM matches WHERE recipe = ?", (recipe.name,)
    ):
        out[r["product_id"]] = (r["item_id"], r["variant_id"])
    return out


def store_offers(
    recipe: Recipe,
    matches: dict[str, tuple[str, str]],
    rows: Iterable[PriceRow],
    skip: Iterable[str] = (),
) -> dict[str, dict[str, Offer]]:
    """store_id -> item_id -> Offer, for every item the store can supply."""
    skip = set(skip)
    grouped: dict[str, dict[str, dict[str, list[PriceRow]]]] = {}
    for r in rows:
        if r.product_id not in matches:
            continue
        item_id, variant_id = matches[r.product_id]
        grouped.setdefault(r.store_id, {}).setdefault(item_id, {}).setdefault(
            variant_id, []
        ).append(r)
    out: dict[str, dict[str, Offer]] = {}
    for store_id, items in grouped.items():
        offers = {}
        for item in recipe.items:
            if item.id in skip or item.id not in items:
                continue
            offer = price_item(item, items[item.id])
            if offer is not None:
                offers[item.id] = offer
        out[store_id] = offers
    return out
