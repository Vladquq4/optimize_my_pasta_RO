"""`bolo match`: find candidate products for every recipe item.

1. Search the catalog with every search term (folded: the search ignores
   anything with diacritics).
2. Look up each product's category.
3. Judge it against each variant's rules (rules.py).
4. For products that are the right kind of thing, ask which chains near the
   start point sell them and at what price, one chain at a time.
5. Save everything to data/candidates.json for `bolo review`.

The file stores chain-level offers only, never store ids, distances or the
start coordinates, so it reveals nothing about where it was run.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from bolo.config import PROJECT_ROOT, AppConfig, GeoPoint, Item, Recipe
from bolo.matching.rules import Verdict, evaluate
from bolo.sources.monitorul import CatalogProduct, MonitorulClient, ProductCategory
from bolo.text import fold

CANDIDATES_PATH = PROJECT_ROOT / "data" / "candidates.json"
BATCH = 100  # product ids per store query; 200 makes the URL too long (HTTP 404)

Log = Callable[[str], None]


@dataclass
class ChainOffer:
    stores: int  # stores of this chain near the start that sell it
    min_price: float
    max_price: float
    promo: bool
    units: list[str] = field(default_factory=list)
    retail_name: str = ""


@dataclass
class VariantVerdict:
    ok: bool
    reasons: list[str]
    hard_fail: bool


@dataclass
class Candidate:
    item_id: str
    product_id: str
    name: str
    category_path: list[str]
    size: str | None
    loose: bool
    variant_id: str | None  # first enabled variant it passes, None if it passes none
    verdicts: dict[str, VariantVerdict]
    offers: dict[str, ChainOffer]  # chain id -> offer near the start point

    @property
    def proposed(self) -> bool:
        return self.variant_id is not None

    @property
    def min_price(self) -> float | None:
        return min((o.min_price for o in self.offers.values()), default=None)


@dataclass
class CandidateSet:
    recipe: str
    generated_at: str
    start_label: str
    radius_km: float
    chains: dict[str, str]  # chain id -> display name
    candidates: list[Candidate]

    def for_item(self, item_id: str) -> list[Candidate]:
        return [c for c in self.candidates if c.item_id == item_id]


# --------------------------------------------------------------------- helpers


def _batches(ids: list[str], size: int = BATCH) -> Iterator[list[str]]:
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


def category_paths(categories: Iterable[ProductCategory]) -> dict[str, list[str]]:
    """Category id -> names from the category itself up to the top ("PORC", ..., "CARNE")."""
    by_id = {c.id: c for c in categories}
    paths: dict[str, list[str]] = {}
    for cid in by_id:
        path, seen, cur = [], set(), by_id.get(cid)
        while cur is not None and cur.id not in seen:
            seen.add(cur.id)
            path.append(cur.name)
            cur = by_id.get(cur.parent_id or "")
        paths[cid] = path
    return paths


def _judge(
    item: Item, name: str, path: list[str], units: Iterable[str | None]
) -> tuple[dict[str, Verdict], str | None]:
    verdicts = {
        v.id: evaluate(name, v, category_path=path, store_units=units)
        for v in item.enabled_variants
    }
    chosen = next((vid for vid, verdict in verdicts.items() if verdict.ok), None)
    return verdicts, chosen


# -------------------------------------------------------------------- pipeline


def build_candidates(
    cfg: AppConfig,
    recipe: Recipe,
    client: MonitorulClient,
    *,
    at: GeoPoint,
    start_label: str,
    log: Log = lambda _m: None,
) -> CandidateSet:
    paths = category_paths(client.categories())

    # 1. Catalog search, one call per distinct folded term.
    terms = {
        fold(t) for item in recipe.items for v in item.enabled_variants for t in v.search_terms
    }
    found: dict[str, list[CatalogProduct]] = {}
    for term in sorted(terms):
        found[term] = client.search_products(term)
        log(f"search '{term}': {len(found[term])} products")

    per_item: dict[str, dict[str, str]] = {}  # item -> product id -> name
    for item in recipe.items:
        products: dict[str, str] = {}
        for v in item.enabled_variants:
            for t in v.search_terms:
                for p in found[fold(t)]:
                    products.setdefault(p.id, p.name)
        per_item[item.id] = products

    # 2. Categories (the name search leaves them blank).
    all_ids = sorted({pid for products in per_item.values() for pid in products})
    category_of: dict[str, str | None] = {}
    for batch in _batches(all_ids):
        for p in client.products_by_id(batch):
            category_of[p.id] = p.category_id
    log(f"categories for {len(category_of)} of {len(all_ids)} products")

    def path_of(pid: str) -> list[str]:
        cid = category_of.get(pid)
        return paths.get(cid, []) if cid else []

    # 3. First pass without store data: which products are worth pricing?
    to_price: set[str] = set()
    for item in recipe.items:
        for pid, name in per_item[item.id].items():
            verdicts, _ = _judge(item, name, path_of(pid), ())
            if any(not v.hard_fail for v in verdicts.values()):
                to_price.add(pid)
    log(f"{len(to_price)} products pass the word and category rules; checking nearby chains")

    # 4. Offers near the start, one chain at a time (a single query stops at 50 stores).
    offers: dict[str, dict[str, ChainOffer]] = {}
    price_ids = sorted(to_price)
    for chain in cfg.enabled_chains:
        if chain.monitorul_network_id is None:
            continue
        for batch in _batches(price_ids):
            result = client.stores_near(
                at,
                batch,
                buffer_m=int(cfg.search.radius_km * 1000),
                network_ids=[chain.monitorul_network_id],
            )
            for row in result.prices:
                offer = offers.setdefault(row.catalog_product_id, {}).get(chain.id)
                if offer is None:
                    offers[row.catalog_product_id][chain.id] = ChainOffer(
                        stores=1,
                        min_price=row.price,
                        max_price=row.price,
                        promo=row.promo,
                        units=[row.unit] if row.unit else [],
                        retail_name=row.name,
                    )
                else:
                    offer.stores += 1
                    offer.min_price = min(offer.min_price, row.price)
                    offer.max_price = max(offer.max_price, row.price)
                    offer.promo = offer.promo or row.promo
                    if row.unit and row.unit not in offer.units:
                        offer.units.append(row.unit)
        sold = sum(1 for o in offers.values() if chain.id in o)
        log(f"{chain.name}: sells {sold} of {len(price_ids)} nearby")

    # 5. Final judgement, now with the units stores report (helps spot loose produce).
    candidates: list[Candidate] = []
    for item in recipe.items:
        for pid, name in per_item[item.id].items():
            item_offers = offers.get(pid, {})
            units = [u for o in item_offers.values() for u in o.units]
            verdicts, chosen = _judge(item, name, path_of(pid), units)
            any_verdict = verdicts[chosen] if chosen else next(iter(verdicts.values()))
            candidates.append(
                Candidate(
                    item_id=item.id,
                    product_id=pid,
                    name=name,
                    category_path=path_of(pid),
                    size=str(any_verdict.size) if any_verdict.size else None,
                    loose=any_verdict.loose,
                    variant_id=chosen,
                    verdicts={
                        vid: VariantVerdict(v.ok, list(v.reasons), v.hard_fail)
                        for vid, v in verdicts.items()
                    },
                    offers=item_offers,
                )
            )

    return CandidateSet(
        recipe=recipe.name,
        generated_at=datetime.now().isoformat(timespec="seconds"),
        start_label=start_label,
        radius_km=cfg.search.radius_km,
        chains={c.id: c.name for c in cfg.enabled_chains},
        candidates=candidates,
    )


def rejudge(cs: CandidateSet, recipe: Recipe) -> CandidateSet:
    """Re-apply the recipe's rules to saved candidates, offline.

    Use after tightening rules. After loosening them or changing search terms,
    run a full `bolo match`: products that failed the first pass were never priced.
    """
    items = {i.id: i for i in recipe.items}
    for c in cs.candidates:
        item = items.get(c.item_id)
        if item is None:
            continue
        units = [u for o in c.offers.values() for u in o.units]
        verdicts, chosen = _judge(item, c.name, c.category_path, units)
        shown = verdicts[chosen] if chosen else next(iter(verdicts.values()))
        c.variant_id = chosen
        c.size = str(shown.size) if shown.size else None
        c.loose = shown.loose
        c.verdicts = {
            vid: VariantVerdict(v.ok, list(v.reasons), v.hard_fail) for vid, v in verdicts.items()
        }
    return cs


# --------------------------------------------------------------------- storage


def save_candidates(cs: CandidateSet, path: Path = CANDIDATES_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(cs), ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def load_candidates(path: Path = CANDIDATES_PATH) -> CandidateSet:
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["candidates"] = [
        Candidate(
            **{
                **c,
                "verdicts": {k: VariantVerdict(**v) for k, v in c["verdicts"].items()},
                "offers": {k: ChainOffer(**o) for k, o in c["offers"].items()},
            }
        )
        for c in raw["candidates"]
    ]
    return CandidateSet(**raw)
