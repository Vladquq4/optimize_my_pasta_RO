"""`bolo probe`: call the main Monitorul Prețurilor endpoints around a point, save
every raw response as a test fixture, and print what the service sees there.

Works for any start point in Romania: --from lat,lon and --uat <city>.
"""

from __future__ import annotations

import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bolo.config import PROJECT_ROOT, AppConfig, GeoPoint
from bolo.sources.http import PoliteClient
from bolo.sources.monitorul import MonitorulClient, Store, StoresResult
from bolo.text import fold

FIXTURES_DIR = PROJECT_ROOT / "tests" / "fixtures" / "monitorul"
MAX_PROBE_PRODUCTS = 40


@dataclass
class ProbeReport:
    networks: dict[str, str] = field(default_factory=dict)  # id -> name
    missing_chains: list[str] = field(default_factory=list)  # config chains not in the service
    uat: str | None = None
    product_ids: list[str] = field(default_factory=list)
    stores: list[tuple[str, Store]] = field(default_factory=list)  # (chain id, store)
    capped_chains: list[str] = field(default_factory=list)
    fuel_prices: list[float] = field(default_factory=list)
    fuel_name: str | None = None
    saved: list[Path] = field(default_factory=list)


class _FixtureSink:
    """Saves each raw body as <name>.xml, where `name` is set before each call."""

    def __init__(self, out_dir: Path) -> None:
        self.out_dir = out_dir
        self.name: str | None = None
        self.saved: list[Path] = []

    def __call__(self, endpoint: str, body: bytes) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"{self.name or endpoint}.xml"
        path.write_bytes(body)
        self.saved.append(path)
        self.name = None


def _probe_products(names: list[tuple[str, str]], term: str) -> list[str]:
    """Product ids whose name contains the search term as a whole word."""
    pattern = re.compile(rf"\b{re.escape(fold(term))}\b")
    return [pid for pid, name in names if pattern.search(fold(name))][:MAX_PROBE_PRODUCTS]


def run_probe(
    cfg: AppConfig,
    http: PoliteClient,
    *,
    at: GeoPoint,
    uat_name: str,
    product_term: str = "zahar",
    buffer_m: int = 3000,
    out_dir: Path = FIXTURES_DIR,
    log: Callable[[str], None] = lambda _msg: None,
) -> ProbeReport:
    sink = _FixtureSink(out_dir)
    client = MonitorulClient(cfg.sources.monitorul, http, raw_sink=sink)
    report = ProbeReport()

    def step(name: str, message: str) -> None:
        sink.name = name
        log(message)

    step("retail_networks", "chains...")
    report.networks = {n.id: n.name for n in client.networks()}
    report.missing_chains = [
        c.id
        for c in cfg.enabled_chains
        if c.monitorul_network_id is None or c.monitorul_network_id not in report.networks
    ]

    step("uat_by_name", f"administrative unit '{uat_name}'...")
    uats = client.uats(uat_name)
    report.uat = uats[0].name if uats else None

    step("product_categories", "category tree...")
    client.categories()

    step("catalog_by_name", f"catalog search '{product_term}'...")
    found = client.search_products(product_term)
    report.product_ids = _probe_products([(p.id, p.name) for p in found], product_term)
    if not report.product_ids:
        raise RuntimeError(f"no catalog products named like {product_term!r}")

    step("catalog_by_id", f"{len(report.product_ids)} products by id...")
    client.products_by_id(report.product_ids)

    step("stores_near_all", f"stores within {buffer_m} m, all chains in one call...")
    client.stores_near(at, report.product_ids, buffer_m=buffer_m)

    # One call per chain: a single call stops at 50 stores (see monitorul.py).
    seen: set[str] = set()
    for chain in cfg.enabled_chains:
        if chain.monitorul_network_id is None:
            continue
        step(f"stores_near_{chain.id}", f"stores within {buffer_m} m, {chain.name}...")
        result: StoresResult = client.stores_near(
            at, report.product_ids, buffer_m=buffer_m, network_ids=[chain.monitorul_network_id]
        )
        if result.hit_cap:
            report.capped_chains.append(chain.id)
        for store in result.stores:
            if store.id not in seen:
                seen.add(store.id)
                report.stores.append((chain.id, store))
    report.stores.sort(key=lambda cs: cs[1].distance_km or 0.0)

    step("gas_networks", "fuel networks...")
    client.gas_networks()
    step("gas_products", "fuel types...")
    fuel_types = client.gas_products()
    wanted = fold(cfg.car.fuel_type.replace("_", " "))
    fuel = next((f for f in fuel_types if fold(f.name) == wanted), None)
    if fuel is not None:
        report.fuel_name = fuel.name
        step("gas_near", f"{fuel.name} prices within {buffer_m} m...")
        gas = client.gas_near(at, [fuel.id], buffer_m=buffer_m)
        report.fuel_prices = sorted(p.price for p in gas.prices if p.catalog_product_id == fuel.id)
        if uats:
            step("gas_in_uat", f"{fuel.name} prices in {uats[0].name}...")
            client.gas_in_uat(uats[0].id, [fuel.id])

    report.saved = sink.saved
    return report


def format_report(cfg: AppConfig, report: ProbeReport, at: GeoPoint, buffer_m: int) -> str:
    lines = [f"Chains in the service ({len(report.networks)}):"]
    by_network = {c.monitorul_network_id: c for c in cfg.chains}
    for nid, name in report.networks.items():
        chain = by_network.get(nid)
        tag = f"-> {chain.id}" + ("" if chain.enabled else " (disabled)") if chain else "(unused)"
        lines.append(f"  {nid:15} {name:20} {tag}")
    if report.missing_chains:
        lines.append(f"  WARNING: enabled chains not found: {', '.join(report.missing_chains)}")
    lines.append(f"UAT: {report.uat or 'not found'}")
    lines.append(
        f"\nStores within {buffer_m} m of ({at.lat}, {at.lon}), "
        f"queried with {len(report.product_ids)} probe products: {len(report.stores)}"
    )
    for chain_id, s in report.stores:
        lines.append(
            f"  {s.distance_km or 0:5.2f} km  {chain_id:10} {(s.type_name or '?'):24} "
            f"{s.name[:38]:38} {s.address[:40]}"
        )
    if report.capped_chains:
        lines.append(
            f"  WARNING: hit the 50-store cap for {', '.join(report.capped_chains)}; "
            "use a smaller --buffer"
        )
    if report.fuel_prices:
        lines.append(
            f"\n{report.fuel_name}: {len(report.fuel_prices)} prices nearby, "
            f"min {report.fuel_prices[0]:.2f}, median {statistics.median(report.fuel_prices):.2f} "
            "lei/L"
        )
    if report.saved:
        lines.append(f"\nSaved {len(report.saved)} raw responses to {report.saved[0].parent}")
    return "\n".join(lines)
