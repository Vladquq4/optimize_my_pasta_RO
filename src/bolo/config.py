"""Typed configuration: config.yaml, recipe YAML files and .env secrets.

Location-agnostic by design: `start` is only the default start point. Any point
inside Romania can be passed at run time and is validated with `GeoPoint`.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Generous bounding box around Romania (incl. the Danube Delta).
RO_LAT = (43.5, 48.4)
RO_LON = (20.2, 29.8)

Positive = Annotated[float, Field(gt=0)]
NonNegative = Annotated[float, Field(ge=0)]


class _Strict(BaseModel):
    """Base model that rejects unknown keys, so typos in YAML fail loudly."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------- geo


class GeoPoint(_Strict):
    lat: float
    lon: float

    @model_validator(mode="after")
    def _inside_romania(self) -> Self:
        if not (RO_LAT[0] <= self.lat <= RO_LAT[1] and RO_LON[0] <= self.lon <= RO_LON[1]):
            raise ValueError(f"({self.lat}, {self.lon}) is outside Romania")
        return self

    @classmethod
    def parse(cls, text: str) -> GeoPoint:
        """Parse 'lat,lon', as typed on the command line."""
        try:
            lat, lon = (float(part) for part in text.split(","))
        except ValueError as exc:
            raise ValueError(f"expected 'lat,lon', got {text!r}") from exc
        return cls(lat=lat, lon=lon)


class StartPoint(GeoPoint):
    label: str = "Start"


# ------------------------------------------------------------------------ config


class StoreFormat(StrEnum):
    HYPERMARKET = "hypermarket"
    SUPERMARKET = "supermarket"
    PROXIMITY = "proximity"


class StoreOverhead(_Strict):
    park_min: NonNegative
    base_min: NonNegative
    per_item_min: NonNegative


class FormatRule(_Strict):
    contains: str
    format: StoreFormat


class Chain(_Strict):
    id: str
    name: str
    enabled: bool = True
    monitorul_network_id: str | None = None
    national_pricing: bool = False
    default_format: StoreFormat = StoreFormat.SUPERMARKET
    format_rules: tuple[FormatRule, ...] = ()
    loyalty_card: str | None = None
    use_loyalty_prices: bool = False

    def format_for(self, store_name: str) -> StoreFormat:
        name = store_name.casefold()
        for rule in self.format_rules:
            if rule.contains.casefold() in name:
                return rule.format
        return self.default_format


class SearchConfig(_Strict):
    radius_km: Positive = 5.0
    max_stops: Annotated[int, Field(ge=1, le=6)] = 4
    stale_after_days: Annotated[int, Field(ge=1)] = 7


class CarConfig(_Strict):
    consumption_l_per_100km: Positive = 7.0
    fuel_type: str = "benzina_standard"
    fallback_fuel_price_lei_per_l: Positive


class MonitorulConfig(_Strict):
    retail_url: str
    gas_url: str
    max_requests_per_second: Annotated[float, Field(gt=0, le=1)] = 1.0
    timeout_s: Positive = 30
    max_retries: Annotated[int, Field(ge=0)] = 4
    max_buffer_m: Annotated[int, Field(gt=0, le=5000)] = 5000


class SourcesConfig(_Strict):
    monitorul: MonitorulConfig


class RoutingConfig(_Strict):
    provider: Literal["ors", "osrm"] = "ors"
    osrm_url: str = "http://localhost:5000"
    cache_round_m: Positive = 50


class CollectorConfig(_Strict):
    times: tuple[str, ...] = ("07:30", "18:30")

    @field_validator("times")
    @classmethod
    def _hh_mm(cls, times: tuple[str, ...]) -> tuple[str, ...]:
        for t in times:
            hh, _, mm = t.partition(":")
            if not (hh.isdigit() and mm.isdigit() and int(hh) < 24 and int(mm) < 60):
                raise ValueError(f"bad time {t!r}, expected HH:MM")
        return times


class DatabaseConfig(_Strict):
    url: str = "sqlite:///data/bolo.db"


class SeedStore(GeoPoint):
    chain: str
    name: str
    address: str
    drive_km: NonNegative
    drive_min: NonNegative


class AppConfig(_Strict):
    start: StartPoint
    search: SearchConfig = SearchConfig()
    car: CarConfig
    value_of_time_lei_per_min: NonNegative = 0.5
    store_formats: dict[StoreFormat, StoreOverhead]
    chains: tuple[Chain, ...]
    sources: SourcesConfig
    routing: RoutingConfig = RoutingConfig()
    collector: CollectorConfig = CollectorConfig()
    database: DatabaseConfig = DatabaseConfig()
    seed_stores: tuple[SeedStore, ...] = ()

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        missing = set(StoreFormat) - set(self.store_formats)
        if missing:
            raise ValueError(f"store_formats is missing {sorted(missing)}")
        ids = [c.id for c in self.chains]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate chain ids")
        unknown = {s.chain for s in self.seed_stores} - set(ids)
        if unknown:
            raise ValueError(f"seed_stores reference unknown chains {sorted(unknown)}")
        return self

    @property
    def enabled_chains(self) -> tuple[Chain, ...]:
        return tuple(c for c in self.chains if c.enabled)

    def chain(self, chain_id: str) -> Chain:
        for c in self.chains:
            if c.id == chain_id:
                return c
        raise KeyError(chain_id)


# ------------------------------------------------------------------------ recipe


class Pricing(StrEnum):
    PACK = "pack"
    LOOSE = "loose"
    WEIGHT_TARGET = "weight_target"


class SizeUnit(StrEnum):
    G = "g"
    KG = "kg"
    ML = "ml"
    L = "l"
    BUC = "buc"


class SizeRange(_Strict):
    min: Positive
    max: Positive
    unit: SizeUnit

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.min > self.max:
            raise ValueError(f"size min {self.min} > max {self.max}")
        return self


class Variant(_Strict):
    id: str
    enabled: bool = True
    search_terms: Annotated[tuple[str, ...], Field(min_length=1)]
    pricing: Pricing
    typical_weight_kg: Positive | None = None
    target_kg: Positive | None = None
    include_any: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    # Allowed catalog categories, at any level of the category tree ("LEGUME", "VIN").
    categories: tuple[str, ...] = ()
    size: SizeRange | None = None

    @field_validator("search_terms", "include_any", "exclude", "categories", mode="before")
    @classmethod
    def _flatten(cls, value: object) -> object:
        """Flatten nested lists, so YAML anchors can share word lists."""
        if isinstance(value, list | tuple):
            flat: list[object] = []
            for v in value:
                flat.extend(cls._flatten(v) if isinstance(v, list | tuple) else [v])
            return list(dict.fromkeys(flat))
        return value

    @model_validator(mode="after")
    def _pricing_fields(self) -> Self:
        if self.pricing is Pricing.LOOSE and self.typical_weight_kg is None:
            raise ValueError(f"variant {self.id!r}: loose pricing needs typical_weight_kg")
        if self.pricing is Pricing.WEIGHT_TARGET and self.target_kg is None:
            raise ValueError(f"variant {self.id!r}: weight_target pricing needs target_kg")
        return self


class Item(_Strict):
    id: str
    label: str
    choose: Literal["cheapest", "first_available"] = "cheapest"
    manual_review: bool = False
    variants: Annotated[tuple[Variant, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _has_enabled_variant(self) -> Self:
        if not any(v.enabled for v in self.variants):
            raise ValueError(f"item {self.id!r} has no enabled variant")
        ids = [v.id for v in self.variants]
        if len(ids) != len(set(ids)):
            raise ValueError(f"item {self.id!r} has duplicate variant ids")
        return self

    @property
    def enabled_variants(self) -> tuple[Variant, ...]:
        return tuple(v for v in self.variants if v.enabled)


class Recipe(_Strict):
    name: str
    label: str
    items: Annotated[tuple[Item, ...], Field(min_length=1)]

    @model_validator(mode="before")
    @classmethod
    def _drop_private_keys(cls, data: object) -> object:
        """Top-level keys starting with _ hold YAML anchors (shared lists), not settings."""
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not str(k).startswith("_")}
        return data

    @model_validator(mode="after")
    def _unique_items(self) -> Self:
        ids = [i.id for i in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate item ids")
        return self

    def item(self, item_id: str) -> Item:
        for i in self.items:
            if i.id == item_id:
                return i
        raise KeyError(item_id)


# ----------------------------------------------------------------------- secrets


class Settings(BaseSettings):
    """Secrets and machine-specific values from the environment or .env."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", env_prefix="BOLO_", extra="ignore"
    )

    ors_api_key: str | None = None
    config_path: Path = PROJECT_ROOT / "config.yaml"
    local_config_path: Path = PROJECT_ROOT / "config.local.yaml"
    recipes_dir: Path = PROJECT_ROOT / "recipes"


# ----------------------------------------------------------------------- loaders


def _read_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return data


def _deep_merge(base: dict, override: dict) -> dict:
    """Merge override into base. Nested mappings merge; anything else (lists too) replaces."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(path: Path | None = None, local_path: Path | None = None) -> AppConfig:
    """Load config.yaml, then layer config.local.yaml on top when it exists.

    config.local.yaml is git-ignored: it holds private values such as your home
    location. With an explicit `path`, the local file is applied only if
    `local_path` is also given, so tests stay independent of the machine.
    """
    settings = Settings()
    data = _read_yaml(path or settings.config_path)
    local = local_path if path is not None else (local_path or settings.local_config_path)
    if local is not None and local.exists():
        data = _deep_merge(data, _read_yaml(local))
    return AppConfig.model_validate(data)


def load_recipe(name_or_path: str | Path = "bolognese") -> Recipe:
    path = Path(name_or_path)
    if path.suffix not in {".yaml", ".yml"}:
        path = Settings().recipes_dir / f"{name_or_path}.yaml"
    return Recipe.model_validate(_read_yaml(path))
