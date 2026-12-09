"""The SQLite database: stores, products, price snapshots, fuel prices, runs.

Plain SQL through the standard library. The schema is created on first use
and upgraded in place through `SCHEMA_VERSION`. The file lives at
data/bolo.db by default and is git-ignored: it holds the stores around the
collection point, so it reveals where it was collected.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from bolo.config import PROJECT_ROOT, AppConfig

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS chains (
    id                   TEXT PRIMARY KEY,          -- config id: lidl, profi, ...
    name                 TEXT NOT NULL,
    monitorul_network_id TEXT UNIQUE,
    national_pricing     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS stores (
    id          TEXT PRIMARY KEY,                   -- Monitorul store id
    chain_id    TEXT NOT NULL REFERENCES chains(id),
    name        TEXT NOT NULL,
    address     TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    uat_id      TEXT,
    type_name   TEXT,                               -- as reported: Hypermarket, Supermarket, ...
    format      TEXT,                               -- ours: hypermarket, supermarket, proximity
    workhours   TEXT,                               -- as reported (free text, often empty)
    format_source  TEXT,                            -- which rule decided the format
    opening_hours  TEXT,                            -- OpenStreetMap syntax, the hours we use
    hours_source   TEXT,                            -- override, osm, monitorul, chain default
    osm_id         TEXT,                            -- matched OpenStreetMap shop, e.g. node/123
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS stores_chain ON stores(chain_id);
CREATE INDEX IF NOT EXISTS stores_latlon ON stores(lat, lon);

CREATE TABLE IF NOT EXISTS products (
    id          TEXT PRIMARY KEY,                   -- Monitorul catalog product id
    name        TEXT NOT NULL,
    first_seen  TEXT NOT NULL
);

-- Approved matches, synced from data/matches.csv on every collection.
CREATE TABLE IF NOT EXISTS matches (
    recipe      TEXT NOT NULL,
    item_id     TEXT NOT NULL,
    variant_id  TEXT NOT NULL,
    product_id  TEXT NOT NULL,
    PRIMARY KEY (recipe, item_id, product_id)
);

CREATE TABLE IF NOT EXISTS price_snapshots (
    product_id        TEXT NOT NULL,
    store_id          TEXT NOT NULL REFERENCES stores(id),
    price             REAL NOT NULL,
    promo             INTEGER NOT NULL,
    price_date        TEXT NOT NULL,                -- when the retailer set this price
    fetched_at        TEXT NOT NULL,                -- when we first saw it
    retail_product_id TEXT,
    retail_name       TEXT,
    unit              TEXT,
    source            TEXT NOT NULL DEFAULT 'monitorul',
    UNIQUE (product_id, store_id, price_date, source)
);
CREATE INDEX IF NOT EXISTS snapshots_store ON price_snapshots(store_id, product_id);
CREATE INDEX IF NOT EXISTS snapshots_fetched ON price_snapshots(fetched_at);

CREATE TABLE IF NOT EXISTS gas_stations (
    id          TEXT PRIMARY KEY,
    network_id  TEXT NOT NULL,
    name        TEXT NOT NULL,
    address     TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    uat_id      TEXT
);

CREATE TABLE IF NOT EXISTS fuel_prices (
    station_id      TEXT NOT NULL REFERENCES gas_stations(id),
    fuel_product_id TEXT NOT NULL,                  -- 11 = Benzină standard, ...
    product_name    TEXT,
    price           REAL NOT NULL,
    updated_at      TEXT NOT NULL,                  -- station's own update time
    fetched_at      TEXT NOT NULL,
    UNIQUE (station_id, fuel_product_id, updated_at)
);

CREATE TABLE IF NOT EXISTS collect_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    area_label    TEXT,                             -- e.g. "Home"; never coordinates
    radius_km     REAL,
    status        TEXT NOT NULL,                    -- running, ok, partial, failed
    requests      INTEGER DEFAULT 0,
    stores        INTEGER DEFAULT 0,
    prices_seen   INTEGER DEFAULT 0,
    prices_new    INTEGER DEFAULT 0,
    stale         INTEGER DEFAULT 0,
    fuel_prices   INTEGER DEFAULT 0,
    message       TEXT
);

-- OpenStreetMap shops, fetched per 0.1-degree tile from Overpass and refreshed monthly.
CREATE TABLE IF NOT EXISTS osm_tiles (
    tile        TEXT PRIMARY KEY,                   -- "lat10,lon10", e.g. "457,212"
    fetched_at  TEXT NOT NULL,
    shops       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS osm_shops (
    osm_id        TEXT PRIMARY KEY,                 -- node/123, way/456
    tile          TEXT NOT NULL,
    shop          TEXT,
    name          TEXT,
    brand         TEXT,
    lat           REAL NOT NULL,
    lon           REAL NOT NULL,
    opening_hours TEXT
);
CREATE INDEX IF NOT EXISTS osm_shops_tile ON osm_shops(tile);

-- Driving durations and distances. Points are snapped to a grid (routing.cache_round_m),
-- so a start point moved a few metres reuses the cache.
CREATE TABLE IF NOT EXISTS route_cache (
    provider    TEXT NOT NULL,
    from_key    TEXT NOT NULL,
    to_key      TEXT NOT NULL,
    duration_s  REAL,                               -- NULL: no route found
    distance_m  REAL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (provider, from_key, to_key)
);

-- Latest known price per product and store, with a staleness flag.
CREATE VIEW IF NOT EXISTS latest_prices AS
SELECT s.*,
       julianday(s.fetched_at) - julianday(s.price_date) AS age_days
FROM price_snapshots s
JOIN (
    SELECT product_id, store_id, source, MAX(price_date) AS price_date
    FROM price_snapshots GROUP BY product_id, store_id, source
) last USING (product_id, store_id, source, price_date);
"""


def db_path(cfg: AppConfig) -> Path:
    url = cfg.database.url
    if not url.startswith("sqlite:///"):
        raise ValueError(f"only sqlite:/// database URLs are supported, got {url!r}")
    path = Path(url.removeprefix("sqlite:///"))
    return path if path.is_absolute() else PROJECT_ROOT / path


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema v{version} is newer than this code (v{SCHEMA_VERSION})"
        )
    if 0 < version < 2:
        _upgrade_to_v2(conn)
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _upgrade_to_v2(conn: sqlite3.Connection) -> None:
    """v2 (Phase 4): store formats with their source, opening hours, OSM match."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(stores)")}
    for column in ("format_source", "opening_hours", "hours_source", "osm_id"):
        if column not in have:
            conn.execute(f"ALTER TABLE stores ADD COLUMN {column} TEXT")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
