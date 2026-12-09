from datetime import datetime
from pathlib import Path

import pytest

from bolo.config import PROJECT_ROOT, AppConfig, GeoPoint, StoreOverride, load_config
from bolo.db import connect
from bolo.geo import offset
from bolo.sources.osm import (
    OsmShop,
    StoreRef,
    import_pbf,
    match_shops,
    parse_overpass,
    read_pbf_shops,
    stale_tiles,
    tile_of,
    tiles_around,
)
from bolo.stores import decide, enrich_stores, stores_near

CENTRE = GeoPoint(lat=45.75372, lon=21.22571)
FIXTURE = Path(__file__).parent / "fixtures" / "osm" / "shops.osm"


@pytest.fixture(scope="module")
def cfg() -> AppConfig:
    return load_config(PROJECT_ROOT / "config.yaml")


def _shop(osm_id: str, brand: str, north: float, east: float, **kw) -> OsmShop:
    lat, lon = offset(CENTRE.lat, CENTRE.lon, north, east)
    return OsmShop(osm_id, kw.get("shop", "supermarket"), kw.get("name", brand), brand, lat,
                   lon, kw.get("hours"))  # fmt: skip


def _ref(sid: str, chain: str, north: float, east: float) -> StoreRef:
    return StoreRef(sid, chain, *offset(CENTRE.lat, CENTRE.lon, north, east))


# -------------------------------------------------------------------- matching


def test_match_nearest_same_chain_one_to_one(cfg: AppConfig) -> None:
    chains = {c.id: c for c in cfg.chains}
    stores = [_ref("a", "profi", 0, 0), _ref("b", "profi", 0, 40), _ref("c", "lidl", 0, 0)]
    shops = [
        _shop("node/1", "Profi", 0, 10),
        _shop("node/2", "Lidl", 0, 300),  # too far for c
        _shop("node/3", "Penny", 0, 0),  # wrong chain
    ]
    m = match_shops(stores, shops, chains, radius_m=150)
    assert m["a"][0].osm_id == "node/1"  # nearest pair wins
    assert "b" not in m  # node/1 is taken
    assert "c" not in m


def test_osm_names_regex(cfg: AppConfig) -> None:
    mega = cfg.chain("mega_image")
    assert mega.osm_matches("Shop&Go")
    assert mega.osm_matches("Mega Image")
    assert not mega.osm_matches("Profi")
    assert cfg.chain("lidl").osm_matches("LIDL")
    assert not cfg.chain("lidl").osm_matches("Lidlington")


def test_tiles() -> None:
    assert tile_of(45.75372, 21.22571) == "457,212"
    near_edge = tiles_around([(45.7001, 21.25)], margin_m=150)
    assert near_edge == {"457,212", "456,212"}


def test_parse_overpass() -> None:
    body = (
        b'{"elements": [{"type": "node", "id": 5, "lat": 45.7, "lon": 21.2,'
        b' "tags": {"shop": "supermarket", "brand": "Lidl", "opening_hours": "24/7"}},'
        b' {"type": "way", "id": 6, "center": {"lat": 45.8, "lon": 21.3},'
        b' "tags": {"shop": "convenience", "name": "Profi Go"}}]}'
    )
    a, b = parse_overpass(body)
    assert (a.osm_id, a.brand, a.opening_hours) == ("node/5", "Lidl", "24/7")
    assert (b.osm_id, b.name, b.lat) == ("way/6", "Profi Go", 45.8)


def test_read_extract_nodes_and_way_centres() -> None:
    shops = {s.osm_id: s for s in read_pbf_shops(FIXTURE)}
    assert set(shops) == {"node/1", "way/100"}  # the bakery is not a supermarket
    way = shops["way/100"]
    assert way.lat == pytest.approx(45.751) and way.lon == pytest.approx(21.221)


def test_import_marks_tiles_fresh(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.db")
    assert import_pbf(conn, FIXTURE, now=datetime(2026, 12, 9)) == 2
    assert stale_tiles(conn, {"457,212"}, 30, datetime(2026, 12, 10)) == []
    assert stale_tiles(conn, {"457,212"}, 30, datetime(2027, 2, 1)) == ["457,212"]


# -------------------------------------------------------------------- decisions


@pytest.mark.parametrize(
    ("chain", "name", "type_name", "osm", "expected"),
    [
        ("profi", "PROFI TIMISOARA GODEANU", "Supermarket", None, "supermarket"),  # not "Go"
        ("profi", "PROFI TIMISOARA (MARTIRILOR)", "Supermarket", ("Profi City", "supermarket"),
         "proximity"),
        ("profi", "PROFI MARASTI", "Supermarket", ("Profi", "convenience"), "proximity"),
        ("profi", "PROFI GARA", "Supermarket", ("Profi", "supermarket"), "supermarket"),
        ("profi", "Timisoara Dambovita 65", "Supermarket & Discounter", None, "proximity"),
        ("mega_image", "SG LUNEI 20", "Supermarket & Discounter", None, "proximity"),
        ("mega_image", "MI REPUBLICII TM", "Supermarket & Discounter", None, "supermarket"),
        ("carrefour", "Super Timisoara Bucovinei", None, None, "supermarket"),
        ("carrefour", "Express Timisoara Protopop", None, None, "proximity"),
        ("carrefour", "Carrefour Iulius Town", None, None, "hypermarket"),
        ("kaufland", "Kaufland Cetate", "Hypermarket", None, "hypermarket"),
    ],
)  # fmt: skip
def test_formats(cfg, chain, name, type_name, osm, expected) -> None:
    shop = None if osm is None else OsmShop("node/1", osm[1], osm[0], "Profi", 0, 0, None)
    assert decide(cfg, "1", chain, name, type_name, None, shop).format == expected


def test_hours_priority(cfg: AppConfig) -> None:
    osm = OsmShop("node/1", "supermarket", "Lidl", "Lidl", 0, 0, "Mo-Su 06:00-23:00")
    service = "L-S: 7:30 - 21:00; D: 8:00 - 20:00"
    d = decide(cfg, "1", "lidl", "Lidl", None, service, osm)
    assert (d.opening_hours, d.hours_source) == ("Mo-Su 06:00-23:00", "osm")
    d = decide(cfg, "1", "lidl", "Lidl", None, service, None)
    assert (d.opening_hours, d.hours_source) == ("Mo-Sa 07:30-21:00; Su 08:00-20:00", "monitorul")
    d = decide(cfg, "1", "lidl", "Lidl", None, None, None)
    assert d.hours_source == "chain default"
    broken = OsmShop("node/1", "supermarket", "Lidl", "Lidl", 0, 0, "by appointment")
    assert decide(cfg, "1", "lidl", "Lidl", None, None, broken).hours_source == "chain default"
    assert decide(cfg, "1", "supeco", "Supeco", None, None, None).hours_source == "unknown"


def test_override_wins(cfg: AppConfig) -> None:
    over = cfg.model_copy(
        update={"store_overrides": {"7": StoreOverride(format="proximity",
                                                       opening_hours="Mo-Su 09:00-17:00")}}
    )  # fmt: skip
    d = decide(over, "7", "kaufland", "Kaufland", "Hypermarket", None, None)
    assert (d.format, d.format_source, d.hours_source) == ("proximity", "override", "override")


# ------------------------------------------------------------------- end to end


def test_enrich_and_read_back(tmp_path: Path, cfg: AppConfig) -> None:
    conn = connect(tmp_path / "t.db")
    now = "2026-12-09T07:30:00"
    conn.execute("INSERT INTO chains (id, name) VALUES ('profi', 'Profi'), ('kaufland', 'K')")
    lat1, lon1 = 45.75405, 21.22605  # ~5 m from the fixture's Profi City
    conn.execute(
        """INSERT INTO stores (id, chain_id, name, lat, lon, type_name, first_seen, last_seen)
           VALUES ('s1','profi','PROFI CENTRU',?,?,'Supermarket',?,?),
                  ('s2','kaufland','Kaufland X',45.7511,21.2211,'Hypermarket',?,?)""",
        (lat1, lon1, now, now, now, now),
    )
    import_pbf(conn, FIXTURE, now=datetime(2026, 12, 9))
    st = enrich_stores(conn, cfg)
    assert (st.stores, st.osm_matched) == (2, 2)
    by_id = {s.id: s for s in stores_near(conn, cfg, CENTRE, 5)}
    assert by_id["s1"].format == "proximity"  # from the OSM name "Profi City"
    assert by_id["s1"].hours_source == "osm"
    assert by_id["s1"].hours.describe_day(datetime(2026, 12, 13).date()) == "08:00-22:00"
    assert by_id["s2"].format == "hypermarket"
    assert list(by_id) == sorted(by_id, key=lambda k: by_id[k].distance_m)


def test_schema_upgrade_from_v1(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        """CREATE TABLE stores (id TEXT PRIMARY KEY, chain_id TEXT NOT NULL, name TEXT NOT NULL,
             address TEXT, lat REAL NOT NULL, lon REAL NOT NULL, uat_id TEXT, type_name TEXT,
             format TEXT, workhours TEXT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL);
           PRAGMA user_version = 1;"""
    )
    old.close()
    conn = connect(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(stores)")}
    assert {"format_source", "opening_hours", "hours_source", "osm_id"} <= cols
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
