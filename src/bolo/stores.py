"""Store details: format (hypermarket, supermarket, proximity) and opening hours.

For every store in the database, decided in this order:

- format: a manual override in config, else the chain's first matching format
  rule (on the service's name and type, and on the matched OpenStreetMap shop),
  else the chain's default format.
- hours: a manual override, else OpenStreetMap's opening_hours, else the price
  service's own text, else the chain's typical hours. Stored in OpenStreetMap
  syntax, with the source, so the optimizer can say how sure it is.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from bolo.config import AppConfig, GeoPoint
from bolo.db import transaction
from bolo.geo import haversine_m
from bolo.hours import HoursParseError, OpeningHours, parse_osm, ro_to_osm
from bolo.sources.http import FetchError, PoliteClient, SourceBlockedError
from bolo.sources.osm import (
    OsmShop,
    StoreRef,
    fetch_tile,
    import_pbf,
    load_shops,
    match_shops,
    save_tile,
    stale_tiles,
    tiles_around,
)

log = logging.getLogger(__name__)


@dataclass
class EnrichStats:
    stores: int = 0
    osm_matched: int = 0
    tiles_fetched: int = 0
    extract_shops: int | None = None  # shops imported from the local extract this run
    tile_errors: list[str] = field(default_factory=list)
    formats: Counter = field(default_factory=Counter)
    hours_sources: Counter = field(default_factory=Counter)


@dataclass(frozen=True)
class Decision:
    format: str
    format_source: str
    opening_hours: str | None
    hours_source: str


def _osm_hours(text: str | None) -> str | None:
    if not text:
        return None
    try:
        parse_osm(text)
    except HoursParseError:
        return None
    return text


def _service_hours(text: str | None) -> str | None:
    """The price service's hours text, as OpenStreetMap syntax, or None if unreadable."""
    if not text or not text.strip():
        return None
    if _osm_hours(text):
        return text
    try:
        converted = ro_to_osm(text)
        parse_osm(converted)
    except HoursParseError:
        return None
    return converted


def decide(
    cfg: AppConfig,
    store_id: str,
    chain_id: str,
    name: str,
    type_name: str | None,
    workhours: str | None,
    osm: OsmShop | None,
) -> Decision:
    chain = cfg.chain(chain_id)
    override = cfg.store_overrides.get(store_id)

    if override and override.format:
        fmt, fmt_src = override.format, "override"
    else:
        fmt, fmt_src = chain.classify(
            name, type_name, osm.name if osm else None, osm.shop if osm else None
        )

    hours, src = None, "unknown"
    if override and override.opening_hours:
        hours, src = override.opening_hours, "override"
    elif osm and (h := _osm_hours(osm.opening_hours)):
        hours, src = h, "osm"
    elif h := _service_hours(workhours):
        hours, src = h, "monitorul"
    elif chain.default_hours:
        hours, src = chain.default_hours, "chain default"
    return Decision(fmt.value, fmt_src, hours, src)


def refresh_osm(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    http: PoliteClient,
    tiles: set[str],
    now: datetime,
    stats: EnrichStats,
) -> None:
    oh = cfg.opening_hours
    if oh.overpass_url is None:
        return
    for tile in stale_tiles(conn, tiles, oh.osm_refresh_days, now):
        try:
            shops = fetch_tile(http, oh.overpass_url, tile)
        except (FetchError, SourceBlockedError, ValueError) as exc:
            stats.tile_errors.append(f"{tile}: {exc}")
            log.warning("OpenStreetMap tile %s failed: %s", tile, exc)
            continue
        save_tile(conn, tile, shops, now)
        stats.tiles_fetched += 1
        log.info("OpenStreetMap tile %s: %d shops", tile, len(shops))


def import_extract_if_newer(conn: sqlite3.Connection, cfg: AppConfig) -> int | None:
    """Load shops from the local extract when it is newer than the cached tiles."""
    path = cfg.opening_hours.extract_path
    if not path.exists():
        return None
    stamp = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    newest = conn.execute("SELECT MAX(fetched_at) FROM osm_tiles").fetchone()[0]
    if newest is not None and newest >= stamp:
        return None
    count = import_pbf(conn, path)
    log.info("imported %d OpenStreetMap shops from %s", count, path.name)
    return count


def enrich_stores(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    *,
    http: PoliteClient | None = None,
    now: datetime | None = None,
) -> EnrichStats:
    """Decide format and hours for every store; fetch missing OSM tiles when http is given."""
    now = now or datetime.now()
    stats = EnrichStats()
    rows = conn.execute(
        "SELECT id, chain_id, name, type_name, lat, lon, workhours FROM stores"
    ).fetchall()
    known = {c.id for c in cfg.chains}
    rows = [r for r in rows if r["chain_id"] in known]
    radius = cfg.opening_hours.osm_match_radius_m
    tiles = tiles_around(((r["lat"], r["lon"]) for r in rows), radius)
    stats.extract_shops = import_extract_if_newer(conn, cfg)
    if http is not None:
        refresh_osm(conn, cfg, http, tiles, now, stats)
    shops = load_shops(conn, tiles)
    matched = match_shops(
        (StoreRef(r["id"], r["chain_id"], r["lat"], r["lon"]) for r in rows),
        shops,
        {c.id: c for c in cfg.chains},
        radius,
    )
    with transaction(conn):
        for r in rows:
            osm = matched.get(r["id"], (None, 0.0))[0]
            d = decide(cfg, r["id"], r["chain_id"], r["name"], r["type_name"], r["workhours"], osm)
            conn.execute(
                """UPDATE stores SET format = ?, format_source = ?, opening_hours = ?,
                   hours_source = ?, osm_id = ? WHERE id = ?""",
                (
                    d.format,
                    d.format_source,
                    d.opening_hours,
                    d.hours_source,
                    osm.osm_id if osm else None,
                    r["id"],
                ),
            )
            stats.stores += 1
            stats.osm_matched += osm is not None
            stats.formats[d.format] += 1
            stats.hours_sources[d.hours_source] += 1
    return stats


# ------------------------------------------------------------------- reading


@dataclass(frozen=True)
class StoreInfo:
    id: str
    chain_id: str
    name: str
    address: str | None
    lat: float
    lon: float
    format: str
    format_source: str | None
    hours: OpeningHours | None
    hours_source: str
    distance_m: float  # straight line from the query point


def stores_near(
    conn: sqlite3.Connection, cfg: AppConfig, at: GeoPoint, radius_km: float
) -> list[StoreInfo]:
    """Stores of enabled chains within radius_km of `at`, nearest first."""
    enabled = {c.id for c in cfg.enabled_chains}
    out = []
    for r in conn.execute(
        """SELECT id, chain_id, name, address, lat, lon, format, format_source,
                  opening_hours, hours_source FROM stores"""
    ):
        if r["chain_id"] not in enabled:
            continue
        dist = haversine_m(at.lat, at.lon, r["lat"], r["lon"])
        if dist > radius_km * 1000:
            continue
        try:
            hours = parse_osm(r["opening_hours"]) if r["opening_hours"] else None
        except HoursParseError:
            hours = None
        out.append(
            StoreInfo(
                r["id"],
                r["chain_id"],
                r["name"],
                r["address"],
                r["lat"],
                r["lon"],
                r["format"] or cfg.chain(r["chain_id"]).default_format.value,
                r["format_source"],
                hours,
                r["hours_source"] or "unknown",
                dist,
            )  # fmt: skip
        )
    return sorted(out, key=lambda s: s.distance_m)
