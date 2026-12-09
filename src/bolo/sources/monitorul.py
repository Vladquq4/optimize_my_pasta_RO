"""Client and parsers for the Monitorul Prețurilor XML service (Consiliul Concurenței).

The service is undocumented. These parsers were written from real responses saved
by `bolo probe` (tests/fixtures/monitorul/). Behaviour observed in December 2026:

* Product names have no Romanian diacritics ("Zahar", not "Zahăr").
* Store queries return at most 50 stores, ordered by basket price. A store is listed
  even when it sells none of the requested products. Within 2 km of a city address
  Profi alone can fill the cap, so complete coverage needs one query per chain
  (`network_ids`), and a smaller area whenever `StoresResult.hit_cap` is true.
* Every returned store lists every requested product. One the store does not sell
  comes back with price 0 and an empty id; those rows are dropped here.
* Retail dates look like "09.12.2026 06:11", fuel dates like "09/12/2026 10:05",
  both local Romanian time.
* GetGasItemsByUat returns nothing unless fuel product ids are given.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from xml.etree import ElementTree as ET

from bolo.config import GeoPoint, MonitorulConfig
from bolo.sources.http import PoliteClient, parse_xml

STORE_CAP = 50

RawSink = Callable[[str, bytes], None]


# ------------------------------------------------------------------------ models


@dataclass(frozen=True)
class RetailNetwork:
    id: str
    name: str


@dataclass(frozen=True)
class Uat:
    """Unitate administrativ-teritorială (UAT): a city, town or commune."""

    id: str
    name: str
    bbox: tuple[float, float, float, float] | None  # min_lon, min_lat, max_lon, max_lat


@dataclass(frozen=True)
class ProductCategory:
    id: str
    name: str
    parent_id: str | None


@dataclass(frozen=True)
class CatalogProduct:
    id: str
    name: str
    category_id: str | None = None
    category_name: str | None = None


@dataclass(frozen=True)
class Store:
    id: str
    name: str
    network_id: str
    address: str
    lat: float
    lon: float
    uat_id: str | None
    zipcode: str | None
    type_name: str | None  # "Hypermarket", "Supermarket", "Supermarket & Discounter", ...
    workhours: str | None
    distance_km: float | None  # straight line from the query point
    last_update: datetime | None


@dataclass(frozen=True)
class StorePrice:
    store_id: str
    network_id: str
    catalog_product_id: str
    retail_product_id: str
    name: str  # the retailer's own product name, often upper case
    brand: str | None
    price: float
    price_date: datetime | None
    promo: bool
    unit: str | None  # inconsistent between chains: Kg, BUC, BUCATA, PC, ...
    retail_category: str | None


@dataclass(frozen=True)
class StoresResult:
    stores: tuple[Store, ...]
    prices: tuple[StorePrice, ...]

    @property
    def hit_cap(self) -> bool:
        """True when the service may have left stores out (50-store limit)."""
        return len(self.stores) >= STORE_CAP


@dataclass(frozen=True)
class GasProductType:
    id: str
    name: str  # "Benzină standard", "Motorină standard", ...


@dataclass(frozen=True)
class GasStation:
    id: str
    name: str
    network_id: str
    address: str
    lat: float
    lon: float
    uat_id: str | None
    updated: datetime | None


@dataclass(frozen=True)
class GasPrice:
    station_id: str
    network_id: str
    catalog_product_id: str
    product_name: str  # "OMV MaxxMotion 95"
    price: float
    distance_km: float | None


@dataclass(frozen=True)
class GasResult:
    stations: tuple[GasStation, ...]
    prices: tuple[GasPrice, ...]


# --------------------------------------------------------------- field helpers


def _text(el: ET.Element | None, path: str) -> str | None:
    """Stripped text at path, or None when missing or blank."""
    if el is None:
        return None
    value = el.findtext(path)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _req(el: ET.Element, path: str) -> str:
    value = _text(el, path)
    if value is None:
        raise ValueError(f"<{el.tag}> has no {path}")
    return value


def _float(el: ET.Element, path: str) -> float | None:
    value = _text(el, path)
    return float(value.replace(",", ".")) if value is not None else None


_DATE_FORMATS = ("%d.%m.%Y %H:%M", "%d/%m/%Y %H:%M", "%d.%m.%Y", "%d/%m/%Y")


def parse_date(value: str | None) -> datetime | None:
    """Parse the service's local-time dates. Returns None for blank or unknown formats."""
    if not value:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            continue
    return None


_NUM = r"-?\d+(?:\.\d+)?"
_POLYGON = re.compile(rf"({_NUM})\s+({_NUM})")


def _wkt_bbox(wkt: str | None) -> tuple[float, float, float, float] | None:
    if not wkt:
        return None
    pairs = [(float(a), float(b)) for a, b in _POLYGON.findall(wkt)]
    if not pairs:
        return None
    lons, lats = zip(*pairs, strict=True)
    return min(lons), min(lats), max(lons), max(lats)


def _root(body: bytes | ET.Element) -> ET.Element:
    return body if isinstance(body, ET.Element) else parse_xml(body)


# ------------------------------------------------------------------- parsers


def parse_networks(body: bytes | ET.Element) -> list[RetailNetwork]:
    return [
        RetailNetwork(id=_req(n, "Id"), name=_req(n, "Name"))
        for n in _root(body).iter("RetailNetwork")
    ]


def parse_uats(body: bytes | ET.Element) -> list[Uat]:
    return [
        Uat(id=_req(u, "Id"), name=_req(u, "Name"), bbox=_wkt_bbox(_text(u, "Wkt")))
        for u in _root(body).iter("UAT")
    ]


def parse_categories(body: bytes | ET.Element) -> list[ProductCategory]:
    return [
        ProductCategory(id=_req(c, "Id"), name=_req(c, "Name"), parent_id=_text(c, "ParentId"))
        for c in _root(body).iter("CatalogProductCategory")
    ]


def parse_catalog_products(body: bytes | ET.Element) -> list[CatalogProduct]:
    return [
        CatalogProduct(
            id=_req(p, "Id"),
            name=" ".join(_req(p, "Name").split()),
            category_id=_text(p, "Prodcateg/Id"),
            category_name=_text(p, "Prodcateg/Name"),
        )
        for p in _root(body).iter("CatalogProduct")
    ]


def _parse_store(s: ET.Element) -> Store:
    store_id = _req(s, "Id")
    lat, lon = _float(s, "Addr/Location/Lat"), _float(s, "Addr/Location/Lon")
    if lat is None or lon is None:
        raise ValueError(f"store {store_id} has no location")
    return Store(
        id=store_id,
        name=" ".join(_req(s, "Name").split()),
        network_id=_req(s, "Retailnetwork/Id"),
        address=" ".join((_text(s, "Addr/Addrstring") or "").split()),
        lat=lat,
        lon=lon,
        uat_id=_text(s, "Addr/Uatid"),
        zipcode=_text(s, "Addr/Zipcode"),
        type_name=_text(s, "Type/Name"),
        workhours=_text(s, "Workhours"),
        distance_km=_float(s, "Distance"),
        last_update=parse_date(_text(s, "Lastupdate")),
    )


def _parse_store_price(p: ET.Element, store: Store) -> StorePrice | None:
    """None for a product the store does not sell (price 0, empty id)."""
    price = _float(p, "Price")
    retail_id = _text(p, "Id")
    if not price or price <= 0 or retail_id is None:
        return None
    return StorePrice(
        store_id=_text(p, "Storeid") or store.id,
        network_id=_text(p, "Networkid") or store.network_id,
        catalog_product_id=_req(p, "Catprod/Id"),
        retail_product_id=retail_id,
        name=" ".join((_text(p, "Name") or _text(p, "Catprod/Name") or "").split()),
        brand=_text(p, "Brand"),
        price=price,
        price_date=parse_date(_text(p, "Pricedate")),
        promo=bool(_text(p, "Promo")),
        unit=_text(p, "Unit"),
        retail_category=_text(p, "Retailcategname"),
    )


def parse_stores(body: bytes | ET.Element) -> StoresResult:
    stores: list[Store] = []
    prices: list[StorePrice] = []
    for s in _root(body).iter("RetailStore"):
        store = _parse_store(s)
        stores.append(store)
        for p in s.iterfind("Products/Product"):
            row = _parse_store_price(p, store)
            if row is not None:
                prices.append(row)
    return StoresResult(stores=tuple(stores), prices=tuple(prices))


def parse_gas_products(body: bytes | ET.Element) -> list[GasProductType]:
    return [
        GasProductType(id=_req(p, "Id"), name=_req(p, "Name"))
        for p in _root(body).iter("GasCatalogProduct")
    ]


def parse_gas_networks(body: bytes | ET.Element) -> list[RetailNetwork]:
    return [
        RetailNetwork(id=_req(n, "Id"), name=_req(n, "Name"))
        for n in _root(body).iter("GasNetwork")
    ]


def parse_gas_items(body: bytes | ET.Element) -> GasResult:
    root = _root(body)
    stations = []
    for s in root.iterfind("Stations/GasStation"):
        lat, lon = _float(s, "Addr/Location/Lat"), _float(s, "Addr/Location/Lon")
        if lat is None or lon is None:
            continue
        stations.append(
            GasStation(
                id=_req(s, "Id"),
                name=_req(s, "Name"),
                network_id=_req(s, "Network/Id"),
                address=" ".join((_text(s, "Addr/Addrstring") or "").split()),
                lat=lat,
                lon=lon,
                uat_id=_text(s, "Addr/Uatid"),
                updated=parse_date(_text(s, "Updatedate")),
            )
        )
    prices = []
    for p in root.iterfind("Products/GasProduct"):
        price = _float(p, "Price")
        if not price or price <= 0:
            continue
        prices.append(
            GasPrice(
                station_id=_req(p, "Stationid"),
                network_id=_req(p, "Network/Id"),
                catalog_product_id=_req(p, "Catprod/Id"),
                product_name=_text(p, "Name") or "",
                price=price,
                distance_km=_float(p, "Distance"),
            )
        )
    return GasResult(stations=tuple(stations), prices=tuple(prices))


# --------------------------------------------------------------------- client


def _csv(ids: Iterable[str]) -> str:
    return ",".join(dict.fromkeys(str(i) for i in ids))  # de-duplicated, order kept


class MonitorulClient:
    """Typed access to the service. Pass `raw_sink` to also receive every raw body."""

    def __init__(
        self, cfg: MonitorulConfig, http: PoliteClient, raw_sink: RawSink | None = None
    ) -> None:
        self._cfg = cfg
        self._http = http
        self._sink = raw_sink

    def _get(self, base: str, endpoint: str, params: dict | None = None) -> ET.Element:
        body = self._http.get_bytes(f"{base}/{endpoint}", params)
        if self._sink is not None:
            self._sink(endpoint, body)
        return parse_xml(body)

    def _retail(self, endpoint: str, params: dict | None = None) -> ET.Element:
        return self._get(self._cfg.retail_url, endpoint, params)

    def _gas(self, endpoint: str, params: dict | None = None) -> ET.Element:
        return self._get(self._cfg.gas_url, endpoint, params)

    def _buffer(self, buffer_m: int | None) -> int:
        return min(buffer_m or self._cfg.max_buffer_m, self._cfg.max_buffer_m)

    # Retail reference data

    def networks(self) -> list[RetailNetwork]:
        return parse_networks(self._retail("GetRetailNetworks"))

    def uats(self, name: str) -> list[Uat]:
        return parse_uats(self._retail("GetUATByName", {"uatname": name}))

    def categories(self) -> list[ProductCategory]:
        return parse_categories(self._retail("GetProductCategoriesNetwork"))

    def search_products(self, term: str) -> list[CatalogProduct]:
        return parse_catalog_products(
            self._retail("GetCatalogProductsByNameNetwork", {"prodname": term})
        )

    def products_in_categories(self, category_ids: Iterable[str]) -> list[CatalogProduct]:
        return parse_catalog_products(
            self._retail("GetCatalogProductsByNameNetwork", {"CSVcategids": _csv(category_ids)})
        )

    def products_by_id(self, product_ids: Iterable[str]) -> list[CatalogProduct]:
        return parse_catalog_products(
            self._retail("GetCatalogProductsById", {"csvcatprodids": _csv(product_ids)})
        )

    # Prices

    def stores_near(
        self,
        at: GeoPoint,
        product_ids: Iterable[str],
        *,
        buffer_m: int | None = None,
        network_ids: Iterable[str] = (),
    ) -> StoresResult:
        params: dict = {
            "lat": at.lat,
            "lon": at.lon,
            "buffer": self._buffer(buffer_m),
            "csvprodids": _csv(product_ids),
            "OrderBy": "price",
        }
        if networks := _csv(network_ids):
            params["csvnetworkids"] = networks
        return parse_stores(self._retail("GetStoresForProductsByLatLon", params))

    def stores_in_uat(
        self, uat_id: str, product_ids: Iterable[str], *, network_ids: Iterable[str] = ()
    ) -> StoresResult:
        params: dict = {"uatId": uat_id, "csvprodids": _csv(product_ids), "OrderBy": "price"}
        if networks := _csv(network_ids):
            params["csvnetworkids"] = networks
        return parse_stores(self._retail("GetStoresForProductsByUat", params))

    # Fuel

    def gas_networks(self) -> list[RetailNetwork]:
        return parse_gas_networks(self._gas("GetGasNetworks"))

    def gas_products(self) -> list[GasProductType]:
        return parse_gas_products(self._gas("GetGasProductsFromCatalog"))

    def gas_near(
        self, at: GeoPoint, fuel_product_ids: Iterable[str], *, buffer_m: int | None = None
    ) -> GasResult:
        return parse_gas_items(
            self._gas(
                "GetGasItemsByLatLon",
                {
                    "lat": at.lat,
                    "lon": at.lon,
                    "buffer": self._buffer(buffer_m),
                    "CSVGasCatalogProductIds": _csv(fuel_product_ids),
                    "OrderBy": "dist",
                },
            )
        )

    def gas_in_uat(self, uat_id: str, fuel_product_ids: Iterable[str]) -> GasResult:
        return parse_gas_items(
            self._gas(
                "GetGasItemsByUat",
                {
                    "UatId": uat_id,
                    "CSVGasCatalogProductIds": _csv(fuel_product_ids),
                    "OrderBy": "dist",
                },
            )
        )
