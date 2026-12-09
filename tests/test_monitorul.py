"""Parsers against real responses saved by `bolo probe` (9 December 2026, central Timișoara),
and the client's request building against a mocked server."""

from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from bolo.config import PROJECT_ROOT, GeoPoint, load_config
from bolo.sources import monitorul as m
from bolo.sources.http import PoliteClient

FIX = PROJECT_ROOT / "tests" / "fixtures" / "monitorul"
CENTRE = GeoPoint(lat=45.75372, lon=21.22571)  # Piața Victoriei, where the fixtures were probed


def fx(name: str) -> bytes:
    return (FIX / f"{name}.xml").read_bytes()


# ------------------------------------------------------------- reference data


def test_networks_cover_every_configured_chain() -> None:
    networks = {n.id: n.name for n in m.parse_networks(fx("retail_networks"))}
    assert len(networks) == 10
    for chain in load_config().chains:
        assert chain.monitorul_network_id in networks, chain.id


def test_uat_timisoara() -> None:
    (uat,) = m.parse_uats(fx("uat_by_name"))
    assert uat.id == "155243"
    assert "Timi" in uat.name
    min_lon, min_lat, max_lon, max_lat = uat.bbox
    assert min_lon < CENTRE.lon < max_lon and min_lat < CENTRE.lat < max_lat


def test_categories_form_a_tree() -> None:
    cats = m.parse_categories(fx("product_categories"))
    ids = {c.id for c in cats}
    assert len(cats) > 50
    assert any(c.name == "ZAHAR" for c in cats)
    assert all(c.parent_id is None or c.parent_id in ids or c.parent_id == "1" for c in cats)


def test_catalog_search_and_by_id() -> None:
    found = m.parse_catalog_products(fx("catalog_by_name"))
    assert len(found) > 100
    assert all("  " not in p.name and p.name == p.name.strip() for p in found)
    assert all(p.category_id is None for p in found)  # the name search leaves categories blank

    by_id = m.parse_catalog_products(fx("catalog_by_id"))
    assert by_id and all(p.category_id for p in by_id)  # the id lookup fills them in


# ---------------------------------------------------------------- store prices


def test_single_chain_query_is_complete_and_clean() -> None:
    result = m.parse_stores(fx("stores_near_carrefour"))
    store_ids = {s.id for s in result.stores}
    assert result.stores and result.prices and not result.hit_cap
    assert {s.network_id for s in result.stores} == {"5940475006709"}
    assert all(p.store_id in store_ids for p in result.prices)
    assert all(p.price > 0 and p.retail_product_id for p in result.prices)  # unsold rows dropped
    assert all(isinstance(p.price_date, datetime) for p in result.prices)
    assert all(s.distance_km is not None and s.distance_km <= 3.0 for s in result.stores)


def test_unsold_products_are_dropped() -> None:
    raw = fx("stores_near_profi").decode("utf-8")
    listed = raw.count("<Product>")
    priced = len(m.parse_stores(fx("stores_near_profi")).prices)
    assert priced > 0
    assert raw.count("<Price>0</Price>") > 0
    assert priced == listed - raw.count("<Price>0</Price>")


def test_store_selling_none_of_the_products_is_still_listed() -> None:
    # None of the 40 probe products is sold at Penny, yet its stores come back.
    result = m.parse_stores(fx("stores_near_penny"))
    assert result.stores and not result.prices


def test_all_chains_in_one_call_hits_the_cap() -> None:
    result = m.parse_stores(fx("stores_near_all"))
    assert len(result.stores) == m.STORE_CAP
    assert result.hit_cap


def test_store_fields() -> None:
    (auchan,) = m.parse_stores(fx("stores_near_auchan")).stores
    assert auchan.type_name == "Hypermarket"
    assert "Demetriade" in auchan.address
    assert auchan.uat_id == "155243"
    assert 45.7 < auchan.lat < 45.9 and 21.1 < auchan.lon < 21.3
    assert isinstance(auchan.last_update, datetime)


def test_dense_chain_hits_the_cap_even_alone() -> None:
    # Within 3 km of central Timișoara, Profi alone has more than 50 stores.
    assert m.parse_stores(fx("stores_near_profi")).hit_cap


def test_promo_flag_parsed() -> None:
    prices = m.parse_stores(fx("stores_near_profi")).prices
    flags = {p.promo for p in prices}
    assert flags <= {True, False}
    assert any(not p.promo for p in prices)


# ------------------------------------------------------------------------ fuel


def test_fuel_types() -> None:
    types = {g.id: g.name for g in m.parse_gas_products(fx("gas_products"))}
    assert types["11"] == "Benzină standard"


def test_fuel_prices_near_home() -> None:
    gas = m.parse_gas_items(fx("gas_near"))
    station_ids = {s.id for s in gas.stations}
    assert gas.stations and gas.prices
    assert all(p.station_id in station_ids for p in gas.prices)
    assert all(p.catalog_product_id == "11" for p in gas.prices)
    assert all(6 < p.price < 12 for p in gas.prices)
    assert all(isinstance(s.updated, datetime) for s in gas.stations)


# ---------------------------------------------------------------------- dates


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("09.12.2026 06:11", datetime(2026, 12, 9, 6, 11)),
        ("09/12/2026 10:05", datetime(2026, 12, 9, 10, 5)),
        ("09.12.2026", datetime(2026, 12, 9)),
        ("", None),
        (None, None),
        ("garbage", None),
    ],
)
def test_parse_date(text: str | None, expected: datetime | None) -> None:
    assert m.parse_date(text) == expected


# ------------------------------------------------------------- client requests


@pytest.fixture
def client() -> m.MonitorulClient:
    cfg = load_config().sources.monitorul
    http = PoliteClient(max_requests_per_second=1000, sleep=lambda _s: None)
    return m.MonitorulClient(cfg, http)


@respx.mock
def test_stores_near_builds_request(client: m.MonitorulClient) -> None:
    route = respx.get(url__regex=r".*/Retail/GetStoresForProductsByLatLon.*").mock(
        return_value=httpx.Response(200, content=fx("stores_near_penny"))
    )
    result = client.stores_near(CENTRE, ["1", "2", "1"], buffer_m=9000, network_ids=["PENNY"])
    params = route.calls.last.request.url.params
    assert params["csvprodids"] == "1,2"  # de-duplicated
    assert params["buffer"] == "5000"  # clamped to the service maximum
    assert params["csvnetworkids"] == "PENNY"
    assert params["lat"] == "45.75372"
    assert result.stores


@respx.mock
def test_stores_near_without_network_filter(client: m.MonitorulClient) -> None:
    route = respx.get(url__regex=r".*/GetStoresForProductsByLatLon.*").mock(
        return_value=httpx.Response(200, content=fx("stores_near_all"))
    )
    client.stores_near(CENTRE, ["1"])
    assert "csvnetworkids" not in route.calls.last.request.url.params


@respx.mock
def test_raw_sink_receives_bodies(tmp_path: Path) -> None:
    respx.get(url__regex=r".*/GetRetailNetworks").mock(
        return_value=httpx.Response(200, content=fx("retail_networks"))
    )
    seen: list[tuple[str, int]] = []
    cfg = load_config().sources.monitorul
    with PoliteClient(sleep=lambda _s: None) as http:
        c = m.MonitorulClient(cfg, http, raw_sink=lambda ep, body: seen.append((ep, len(body))))
        assert len(c.networks()) == 10
    assert seen == [("GetRetailNetworks", len(fx("retail_networks")))]
