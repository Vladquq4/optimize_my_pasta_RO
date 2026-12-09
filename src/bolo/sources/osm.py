"""OpenStreetMap shops from the Overpass API: opening hours and shop types.

The price service often leaves a store's hours empty, and its store type doesn't
separate a Profi Super from a Profi City. OpenStreetMap usually has both. Shops
are fetched per 0.1-degree tile (about 11 x 8 km), cached in the database for
`osm_refresh_days`, then matched to the service's stores: same chain (brand or
name) and within `osm_match_radius_m`, nearest pairs first, one to one.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from bolo.config import Chain
from bolo.db import transaction
from bolo.geo import haversine_m, offset
from bolo.sources.http import PoliteClient

log = logging.getLogger(__name__)

SHOP_TYPES = ("supermarket", "convenience", "department_store", "general", "wholesale")
QUERY = """[out:json][timeout:90];
nwr["shop"~"^({shops})$"]({s},{w},{n},{e});
out center tags;"""


@dataclass(frozen=True)
class OsmShop:
    osm_id: str
    shop: str | None
    name: str | None
    brand: str | None
    lat: float
    lon: float
    opening_hours: str | None


def tile_of(lat: float, lon: float) -> str:
    return f"{math.floor(lat * 10)},{math.floor(lon * 10)}"


def tile_bbox(tile: str) -> tuple[float, float, float, float]:
    la, lo = (int(p) for p in tile.split(","))
    return la / 10, lo / 10, (la + 1) / 10, (lo + 1) / 10


def tiles_around(points: Iterable[tuple[float, float]], margin_m: float) -> set[str]:
    """Tiles covering every point plus a margin, so shops just across a tile edge are found."""
    tiles = set()
    for lat, lon in points:
        for n in (-margin_m, margin_m):
            for e in (-margin_m, margin_m):
                tiles.add(tile_of(*offset(lat, lon, n, e)))
    return tiles


def parse_overpass(body: bytes) -> list[OsmShop]:
    shops = []
    for el in json.loads(body).get("elements", []):
        tags = el.get("tags", {})
        if "lat" in el:
            lat, lon = el["lat"], el["lon"]
        elif "center" in el:
            lat, lon = el["center"]["lat"], el["center"]["lon"]
        else:
            continue
        shops.append(
            OsmShop(
                osm_id=f"{el['type']}/{el['id']}",
                shop=tags.get("shop"),
                name=tags.get("name"),
                brand=tags.get("brand") or tags.get("operator"),
                lat=lat,
                lon=lon,
                opening_hours=tags.get("opening_hours"),
            )
        )
    return shops


def fetch_tile(http: PoliteClient, url: str, tile: str) -> list[OsmShop]:
    s, w, n, e = tile_bbox(tile)
    query = QUERY.format(shops="|".join(SHOP_TYPES), s=s, w=w, n=n, e=e)
    return parse_overpass(http.get_bytes(url, params={"data": query}))


def stale_tiles(
    conn: sqlite3.Connection, tiles: set[str], refresh_days: int, now: datetime
) -> list[str]:
    cutoff = (now - timedelta(days=refresh_days)).isoformat(timespec="seconds")
    fresh = {
        r[0] for r in conn.execute("SELECT tile FROM osm_tiles WHERE fetched_at >= ?", (cutoff,))
    }
    return sorted(tiles - fresh)


def save_tile(conn: sqlite3.Connection, tile: str, shops: list[OsmShop], now: datetime) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM osm_shops WHERE tile = ?", (tile,))
        conn.executemany(
            """INSERT OR REPLACE INTO osm_shops
               (osm_id, tile, shop, name, brand, lat, lon, opening_hours)
               VALUES (?,?,?,?,?,?,?,?)""",
            [
                (s.osm_id, tile, s.shop, s.name, s.brand, s.lat, s.lon, s.opening_hours)
                for s in shops
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO osm_tiles (tile, fetched_at, shops) VALUES (?,?,?)",
            (tile, now.isoformat(timespec="seconds"), len(shops)),
        )


def load_shops(conn: sqlite3.Connection, tiles: Iterable[str]) -> list[OsmShop]:
    tiles = list(tiles)
    if not tiles:
        return []
    marks = ",".join("?" * len(tiles))
    rows = conn.execute(
        f"""SELECT osm_id, shop, name, brand, lat, lon, opening_hours
            FROM osm_shops WHERE tile IN ({marks})""",
        tiles,
    ).fetchall()
    return [OsmShop(*tuple(r)) for r in rows]


# ---------------------------------------------------- local OpenStreetMap extract


def read_pbf_shops(path: Path) -> list[OsmShop]:
    """Every shop of SHOP_TYPES in an .osm.pbf extract (nodes, and ways at their centre).

    Two passes, so no location index for the whole country is needed: first the
    shop nodes and the node ids of shop outlines, then those nodes' coordinates.
    """
    import osmium  # optional heavy dependency, only needed here

    wanted = set(SHOP_TYPES)
    shops: list[OsmShop] = []
    way_nodes: dict[int, tuple[list[int], dict[str, str]]] = {}
    for obj in osmium.FileProcessor(str(path)).with_filter(osmium.filter.KeyFilter("shop")):
        tags = dict(obj.tags)
        if tags.get("shop") not in wanted:
            continue
        if obj.is_node():
            shops.append(_shop(f"node/{obj.id}", tags, obj.location.lat, obj.location.lon))
        elif obj.is_way():
            way_nodes[obj.id] = ([n.ref for n in obj.nodes], tags)
    needed = {ref for refs, _ in way_nodes.values() for ref in refs}
    coords: dict[int, tuple[float, float]] = {}
    if needed:
        nodes = osmium.FileProcessor(str(path), osmium.osm.NODE).with_filter(
            osmium.filter.IdFilter(needed)
        )
        for n in nodes:
            coords[n.id] = (n.location.lat, n.location.lon)
    for way_id, (refs, tags) in way_nodes.items():
        pts = [coords[r] for r in dict.fromkeys(refs) if r in coords]
        if pts:
            lat = sum(p[0] for p in pts) / len(pts)
            lon = sum(p[1] for p in pts) / len(pts)
            shops.append(_shop(f"way/{way_id}", tags, lat, lon))
    return shops


def _shop(osm_id: str, tags: dict[str, str], lat: float, lon: float) -> OsmShop:
    return OsmShop(
        osm_id=osm_id,
        shop=tags.get("shop"),
        name=tags.get("name"),
        brand=tags.get("brand") or tags.get("operator"),
        lat=lat,
        lon=lon,
        opening_hours=tags.get("opening_hours"),
    )


def import_pbf(conn: sqlite3.Connection, path: Path, now: datetime | None = None) -> int:
    """Replace the cached shops with those of a local extract; marks all its tiles fresh.

    The tiles' date is the extract's file date, so they go stale (and Overpass,
    if configured, takes over) once the extract is older than osm_refresh_days.
    """
    shops = read_pbf_shops(path)
    stamp = now or datetime.fromtimestamp(path.stat().st_mtime)
    by_tile: dict[str, list[OsmShop]] = {}
    for s in shops:
        by_tile.setdefault(tile_of(s.lat, s.lon), []).append(s)
    if shops:
        lats = [s.lat for s in shops]
        lons = [s.lon for s in shops]
        for la in range(math.floor(min(lats) * 10), math.floor(max(lats) * 10) + 1):
            for lo in range(math.floor(min(lons) * 10), math.floor(max(lons) * 10) + 1):
                by_tile.setdefault(f"{la},{lo}", [])
    for tile, tile_shops in by_tile.items():
        save_tile(conn, tile, tile_shops, stamp)
    return len(shops)


@dataclass(frozen=True)
class StoreRef:
    id: str
    chain_id: str
    lat: float
    lon: float


def match_shops(
    stores: Iterable[StoreRef],
    shops: Iterable[OsmShop],
    chains: dict[str, Chain],
    radius_m: float,
) -> dict[str, tuple[OsmShop, float]]:
    """Pair stores with OSM shops of the same chain: nearest pairs first, each used once."""
    shops = list(shops)
    pairs = []
    for st in stores:
        chain = chains.get(st.chain_id)
        if chain is None:
            continue
        for sh in shops:
            if not (chain.osm_matches(sh.brand) or chain.osm_matches(sh.name)):
                continue
            d = haversine_m(st.lat, st.lon, sh.lat, sh.lon)
            if d <= radius_m:
                pairs.append((d, st.id, sh))
    pairs.sort(key=lambda p: p[0])
    out: dict[str, tuple[OsmShop, float]] = {}
    used: set[str] = set()
    for d, store_id, sh in pairs:
        if store_id in out or sh.osm_id in used:
            continue
        out[store_id] = (sh, d)
        used.add(sh.osm_id)
    return out
