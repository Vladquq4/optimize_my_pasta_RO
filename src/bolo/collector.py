"""`bolo collect`: snapshot today's prices for every approved product.

For each chain, query the price service around the collection point with all
approved product ids (100 per request). When a reply hits the 50-store cap,
split the circle into four smaller ones and query again, so no store is lost
even in dense cities. New prices are inserted; a price already seen
(same product, store and price date) is not duplicated. The local fuel
price is collected in the same run.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from bolo.config import AppConfig, Chain, GeoPoint
from bolo.db import transaction
from bolo.geo import haversine_m, quadrants
from bolo.matching.decisions import Decision, Status
from bolo.sources.http import FetchError, SourceBlockedError
from bolo.sources.monitorul import MonitorulClient, Store, StorePrice
from bolo.text import fold

log = logging.getLogger(__name__)

BATCH = 100  # product ids per request; 200 makes the URL too long
MAX_SPLIT_DEPTH = 3  # 5 km -> 3.5 -> 2.5 -> 1.8 km circles
MIN_SPLIT_RADIUS_M = 500


@dataclass
class RunStats:
    requests: int = 0
    stores: int = 0
    prices_seen: int = 0
    prices_new: int = 0
    stale: int = 0
    fuel_prices: int = 0
    capped: list[str] = field(default_factory=list)  # chains still capped at max depth
    errors: list[str] = field(default_factory=list)
    chains_ok: int = 0

    @property
    def status(self) -> str:
        if self.chains_ok == 0:
            return "failed"
        return "partial" if self.errors or self.capped else "ok"


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _point(lat: float, lon: float) -> GeoPoint:
    # Sub-circle centres may fall just outside Romania's bounding box near the
    # border; they are only query points, so skip validation.
    return GeoPoint.model_construct(lat=lat, lon=lon)


# ------------------------------------------------------------------- fetching


def fetch_chain(
    client: MonitorulClient,
    chain: Chain,
    lat: float,
    lon: float,
    radius_m: float,
    product_ids: list[str],
    stats: RunStats,
    depth: int = 0,
) -> tuple[dict[str, Store], dict[tuple[str, str, str], StorePrice]]:
    """All stores and prices of one chain within radius_m of (lat, lon)."""
    stores: dict[str, Store] = {}
    prices: dict[tuple[str, str, str], StorePrice] = {}

    def merge(s: dict[str, Store], p: dict[tuple[str, str, str], StorePrice]) -> None:
        stores.update(s)
        prices.update(p)

    for i in range(0, len(product_ids), BATCH):
        batch = product_ids[i : i + BATCH]
        result = client.stores_near(
            _point(lat, lon),
            batch,
            buffer_m=round(radius_m),
            network_ids=[chain.monitorul_network_id],
        )
        stats.requests += 1
        if result.hit_cap and depth < MAX_SPLIT_DEPTH and radius_m / 1.414 >= MIN_SPLIT_RADIUS_M:
            log.info("%s: 50-store cap at %.0f m, splitting", chain.name, radius_m)
            for q_lat, q_lon, q_r in quadrants(lat, lon, radius_m):
                merge(*fetch_chain(client, chain, q_lat, q_lon, q_r, batch, stats, depth + 1))
            continue
        if result.hit_cap and chain.id not in stats.capped:
            stats.capped.append(chain.id)
        merge(
            {s.id: s for s in result.stores},
            {
                (p.catalog_product_id, p.store_id, _iso(p.price_date) if p.price_date else ""): p
                for p in result.prices
            },
        )
    return stores, prices


# -------------------------------------------------------------------- storing


def sync_reference(
    conn: sqlite3.Connection, cfg: AppConfig, approved: list[Decision], now: str
) -> None:
    with transaction(conn):
        for c in cfg.chains:
            conn.execute(
                """INSERT INTO chains (id, name, monitorul_network_id, national_pricing)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET name = excluded.name,
                     monitorul_network_id = excluded.monitorul_network_id,
                     national_pricing = excluded.national_pricing""",
                (c.id, c.name, c.monitorul_network_id, int(c.national_pricing)),
            )
        conn.execute("DELETE FROM matches")
        conn.executemany(
            "INSERT OR IGNORE INTO matches (recipe, item_id, variant_id, product_id)"
            " VALUES (?,?,?,?)",
            [(d.recipe, d.item_id, d.variant_id, d.product_id) for d in approved],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO products (id, name, first_seen) VALUES (?, ?, ?)",
            [(d.product_id, d.product_name, now) for d in approved],
        )


def store_chain_results(
    conn: sqlite3.Connection,
    chain: Chain,
    stores: dict[str, Store],
    prices: dict[tuple[str, str, str], StorePrice],
    *,
    center: GeoPoint,
    radius_m: float,
    now: datetime,
    stale_after_days: int,
    stats: RunStats,
) -> None:
    now_s = _iso(now)
    keep = {
        sid: s
        for sid, s in stores.items()
        if haversine_m(center.lat, center.lon, s.lat, s.lon) <= radius_m + 50
    }
    with transaction(conn):
        for s in keep.values():
            conn.execute(
                """INSERT INTO stores (id, chain_id, name, address, lat, lon, uat_id, type_name,
                                       format, workhours, first_seen, last_seen)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name = excluded.name, address = excluded.address,
                     lat = excluded.lat, lon = excluded.lon, type_name = excluded.type_name,
                     format = excluded.format,
                     workhours = COALESCE(excluded.workhours, stores.workhours),
                     last_seen = excluded.last_seen""",
                (
                    s.id,
                    chain.id,
                    s.name,
                    s.address,
                    s.lat,
                    s.lon,
                    s.uat_id,
                    s.type_name,
                    chain.format_for(s.name, s.type_name).value,
                    s.workhours,
                    now_s,
                    now_s,
                ),
            )
        stale_before = now - timedelta(days=stale_after_days)
        for p in prices.values():
            if p.store_id not in keep:
                continue
            price_date = p.price_date or now
            stats.prices_seen += 1
            stats.stale += price_date < stale_before
            cur = conn.execute(
                """INSERT OR IGNORE INTO price_snapshots
                   (product_id, store_id, price, promo, price_date, fetched_at,
                    retail_product_id, retail_name, unit, source)
                   VALUES (?,?,?,?,?,?,?,?,?, 'monitorul')""",
                (
                    p.catalog_product_id,
                    p.store_id,
                    p.price,
                    int(p.promo),
                    _iso(price_date),
                    now_s,
                    p.retail_product_id,
                    p.name,
                    p.unit,
                ),
            )
            stats.prices_new += cur.rowcount
    stats.stores += len(keep)


def collect_fuel(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    client: MonitorulClient,
    at: GeoPoint,
    radius_m: float,
    now: datetime,
    stats: RunStats,
) -> None:
    wanted = fold(cfg.car.fuel_type.replace("_", " "))
    fuel = next((f for f in client.gas_products() if fold(f.name) == wanted), None)
    stats.requests += 1
    if fuel is None:
        stats.errors.append(f"fuel type {cfg.car.fuel_type!r} not in the service's catalog")
        return
    gas = client.gas_near(at, [fuel.id], buffer_m=round(min(radius_m, 5000)))
    stats.requests += 1
    now_s = _iso(now)
    updated = {s.id: s.updated for s in gas.stations}
    with transaction(conn):
        for s in gas.stations:
            conn.execute(
                """INSERT INTO gas_stations (id, network_id, name, address, lat, lon, uat_id)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name = excluded.name, address = excluded.address,
                     lat = excluded.lat, lon = excluded.lon""",
                (s.id, s.network_id, s.name, s.address, s.lat, s.lon, s.uat_id),
            )
        for p in gas.prices:
            if p.catalog_product_id != fuel.id or p.station_id not in updated:
                continue
            stamp = updated[p.station_id] or now
            cur = conn.execute(
                """INSERT OR IGNORE INTO fuel_prices
                   (station_id, fuel_product_id, product_name, price, updated_at, fetched_at)
                   VALUES (?,?,?,?,?,?)""",
                (p.station_id, p.catalog_product_id, p.product_name, p.price, _iso(stamp), now_s),
            )
            stats.fuel_prices += cur.rowcount


# ------------------------------------------------------------------------ run


def collect(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    client: MonitorulClient,
    approved: list[Decision],
    *,
    at: GeoPoint,
    label: str,
    radius_km: float | None = None,
    now: Callable[[], datetime] = datetime.now,
) -> RunStats:
    """One collection run. Records itself in collect_runs and never raises on chain errors."""
    radius_m = (radius_km or cfg.search.radius_km) * 1000
    started = now()
    stats = RunStats()
    product_ids = sorted({d.product_id for d in approved if d.status is Status.APPROVED})
    run_id = conn.execute(
        "INSERT INTO collect_runs (started_at, area_label, radius_km, status) VALUES (?,?,?,?)",
        (_iso(started), label, radius_m / 1000, "running"),
    ).lastrowid
    conn.commit()
    sync_reference(conn, cfg, approved, _iso(started))

    blocked: SourceBlockedError | None = None
    for chain in cfg.enabled_chains:
        if chain.monitorul_network_id is None:
            continue
        try:
            stores, prices = fetch_chain(
                client, chain, at.lat, at.lon, radius_m, product_ids, stats
            )
            store_chain_results(
                conn,
                chain,
                stores,
                prices,
                center=at,
                radius_m=radius_m,
                now=started,
                stale_after_days=cfg.search.stale_after_days,
                stats=stats,
            )
            stats.chains_ok += 1
            log.info("%s: %d stores, %d prices", chain.name, len(stores), len(prices))
        except SourceBlockedError as exc:
            blocked = exc  # nothing else will work either
            stats.errors.append(str(exc))
            break
        except (FetchError, ValueError) as exc:
            stats.errors.append(f"{chain.name}: {exc}")
            log.error("%s failed: %s", chain.name, exc)

    if blocked is None:
        try:
            collect_fuel(conn, cfg, client, at, radius_m, started, stats)
        except (FetchError, ValueError) as exc:
            stats.errors.append(f"fuel: {exc}")
            log.error("fuel failed: %s", exc)

    if stats.chains_ok:
        try:
            from bolo.stores import enrich_stores

            enriched = enrich_stores(conn, cfg)
            log.info(
                "store details: %d stores, %d matched to OpenStreetMap, hours from %s",
                enriched.stores,
                enriched.osm_matched,
                dict(enriched.hours_sources),
            )
        except Exception as exc:  # store details must never fail a collection
            log.warning("store details not updated: %s", exc)

    message = "; ".join(stats.errors + [f"still capped: {c}" for c in stats.capped]) or None
    conn.execute(
        """UPDATE collect_runs SET finished_at=?, status=?, requests=?, stores=?, prices_seen=?,
           prices_new=?, stale=?, fuel_prices=?, message=? WHERE id=?""",
        (
            _iso(now()),
            stats.status,
            stats.requests,
            stats.stores,
            stats.prices_seen,
            stats.prices_new,
            stats.stale,
            stats.fuel_prices,
            message,
            run_id,
        ),
    )
    conn.commit()
    if blocked is not None:
        raise blocked
    return stats


def collect_with_retries(
    run: Callable[[], RunStats],
    *,
    attempts: int = 3,
    wait_s: float = 600,
    sleep: Callable[[float], None] = time.sleep,
) -> RunStats:
    """Run a collection; when it fails completely, wait and try again."""
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            stats = run()
            if stats.status != "failed":
                return stats
            log.error("collection attempt %d/%d failed: %s", attempt, attempts, stats.errors)
        except (SourceBlockedError, FetchError) as exc:
            last_exc = exc
            log.error("collection attempt %d/%d failed: %s", attempt, attempts, exc)
        if attempt < attempts:
            log.info("retrying in %.0f s", wait_s)
            sleep(wait_s)
    if last_exc is not None:
        raise last_exc
    return stats


# --------------------------------------------------------------------- status


def status_report(conn: sqlite3.Connection, days: int = 14) -> tuple[str, bool]:
    """Recent runs, and whether two consecutive days have successful collections."""
    runs = conn.execute(
        """SELECT started_at, status, area_label, stores, prices_seen, prices_new, stale,
                  fuel_prices, requests, message
           FROM collect_runs WHERE started_at >= date('now', ?) ORDER BY started_at""",
        (f"-{days} days",),
    ).fetchall()
    lines = [
        f"{'started':19}  {'status':8} {'area':10} {'stores':>6} {'prices':>7} {'new':>6} "
        f"{'stale':>6} {'fuel':>5}  note"
    ]
    good_days: set[str] = set()
    for r in runs:
        lines.append(
            f"{r['started_at'][:19]:19}  {r['status']:8} {(r['area_label'] or '')[:10]:10} "
            f"{r['stores'] or 0:>6} {r['prices_seen'] or 0:>7} {r['prices_new'] or 0:>6} "
            f"{r['stale'] or 0:>6} {r['fuel_prices'] or 0:>5}  {(r['message'] or '')[:60]}"
        )
        if r["status"] in ("ok", "partial"):
            good_days.add(r["started_at"][:10])
    ordered = sorted(good_days)
    consecutive = any(
        (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days == 1
        for a, b in zip(ordered, ordered[1:], strict=False)
    )
    totals = conn.execute(
        """SELECT (SELECT COUNT(*) FROM stores), (SELECT COUNT(*) FROM price_snapshots),
                  (SELECT COUNT(DISTINCT substr(fetched_at,1,10)) FROM price_snapshots),
                  (SELECT COUNT(*) FROM latest_prices WHERE age_days > 7)"""
    ).fetchone()
    fuel = conn.execute(
        """SELECT MIN(price), AVG(price), COUNT(*) FROM fuel_prices
           WHERE fetched_at = (SELECT MAX(fetched_at) FROM fuel_prices)"""
    ).fetchone()
    if not runs:
        lines = ["No collection runs yet. Run: uv run bolo collect"]
    lines.append("")
    lines.append(
        f"Database: {totals[0]} stores, {totals[1]} price snapshots over {totals[2]} day(s); "
        f"{totals[3]} latest prices older than 7 days (stale)."
    )
    if fuel and fuel[2]:
        lines.append(
            f"Latest fuel: {fuel[2]} stations, cheapest {fuel[0]:.2f}, average {fuel[1]:.2f} lei/L."
        )
    lines.append(
        "Done: successful collections on two consecutive days."
        if consecutive
        else "Not done yet: needs successful collections on two consecutive days."
    )
    return "\n".join(lines), consecutive
