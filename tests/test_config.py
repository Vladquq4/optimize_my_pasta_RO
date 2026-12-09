from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from bolo.cli import main
from bolo.config import (
    PROJECT_ROOT,
    AppConfig,
    GeoPoint,
    Pricing,
    Recipe,
    StoreFormat,
    load_config,
    load_recipe,
)


@pytest.fixture(scope="module")
def cfg() -> AppConfig:
    return load_config(PROJECT_ROOT / "config.yaml")


@pytest.fixture(scope="module")
def recipe() -> Recipe:
    return load_recipe("bolognese")


def _raw_config() -> dict:
    return yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"))


# --------------------------------------------------------------------- config.yaml


def test_config_loads(cfg: AppConfig) -> None:
    assert cfg.start.label == "Timișoara centre"  # public default, not anyone's home
    assert cfg.search.max_stops == 4
    assert cfg.car.consumption_l_per_100km == 7.0
    assert cfg.value_of_time_lei_per_min == 0.5
    assert set(cfg.store_formats) == set(StoreFormat)


def test_v1_chains_enabled(cfg: AppConfig) -> None:
    enabled = {c.id for c in cfg.enabled_chains}
    assert enabled == {"lidl", "profi", "kaufland", "auchan", "penny", "mega_image", "carrefour"}
    assert not cfg.chain("selgros").enabled
    assert cfg.chain("lidl").national_pricing


def test_loyalty_prices_off_by_default(cfg: AppConfig) -> None:
    assert not any(c.use_loyalty_prices for c in cfg.chains)


@pytest.mark.parametrize(
    ("chain", "store", "expected"),
    [
        ("profi", "Profi City Timisoara", StoreFormat.PROXIMITY),
        ("profi", "PROFI GO", StoreFormat.PROXIMITY),
        ("profi", "Profi Super", StoreFormat.SUPERMARKET),
        ("profi", "PROFI TIMISOARA GODEANU", StoreFormat.SUPERMARKET),  # "Go" is a whole word
        ("mega_image", "SG TIMIS 12", StoreFormat.PROXIMITY),
        ("carrefour", "Carrefour Market Bucovinei", StoreFormat.SUPERMARKET),
        ("carrefour", "Carrefour Iulius Town", StoreFormat.HYPERMARKET),
        ("kaufland", "Kaufland Cetate", StoreFormat.HYPERMARKET),
    ],
)
def test_store_format_rules(cfg: AppConfig, chain: str, store: str, expected: StoreFormat) -> None:
    assert cfg.chain(chain).format_for(store) is expected


def test_public_config_has_no_seed_stores(cfg: AppConfig) -> None:
    assert cfg.seed_stores == ()  # private; they live in config.local.yaml


def test_local_config_overrides(tmp_path: Path) -> None:
    local = tmp_path / "config.local.yaml"
    local.write_text(
        "start: {label: Home, lat: 44.43, lon: 26.10}\n"
        "search: {radius_km: 2}\n"
        "seed_stores:\n"
        "  - {chain: lidl, name: L, address: A, lat: 44.431, lon: 26.101,"
        " drive_km: 0.4, drive_min: 1.2}\n",
        encoding="utf-8",
    )
    cfg = load_config(PROJECT_ROOT / "config.yaml", local_path=local)
    assert (cfg.start.label, cfg.start.lat) == ("Home", 44.43)
    assert cfg.search.radius_km == 2
    assert cfg.search.max_stops == 4  # untouched keys in a merged section survive
    assert len(cfg.seed_stores) == 1
    assert cfg.chain("lidl").monitorul_network_id  # other sections untouched


def test_missing_local_config_is_fine(tmp_path: Path) -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml", local_path=tmp_path / "nope.yaml")
    assert cfg.start.label == "Timișoara centre"


def test_unknown_key_rejected() -> None:
    raw = _raw_config()
    raw["search"]["radius_kms"] = 3  # typo
    with pytest.raises(ValidationError):
        AppConfig.model_validate(raw)


def test_seed_store_with_unknown_chain_rejected() -> None:
    raw = _raw_config()
    raw["seed_stores"] = [
        {
            "chain": "metro",
            "name": "M",
            "address": "A",
            "lat": 45.7,
            "lon": 21.2,
            "drive_km": 1,
            "drive_min": 2,
        }
    ]
    with pytest.raises(ValidationError, match="unknown chains"):
        AppConfig.model_validate(raw)


# ------------------------------------------------------- start point: any address


@pytest.mark.parametrize(
    "point",
    ["44.4268,26.1025", "46.7712,23.6236", "45.1694,29.6528", "45.75372, 21.22571"],
)  # Bucharest, Cluj, Sulina (Delta), Timișoara
def test_any_point_in_romania_accepted(point: str) -> None:
    GeoPoint.parse(point)


@pytest.mark.parametrize("point", ["48.8566,2.3522", "47.0105,28.8638x", "abc"])
def test_points_outside_romania_or_malformed_rejected(point: str) -> None:
    with pytest.raises(ValueError):
        GeoPoint.parse(point)


# ----------------------------------------------------------------- recipe YAML


def test_recipe_has_14_items(recipe: Recipe) -> None:
    assert len(recipe.items) == 14


def test_loose_variants_have_plan_weights(recipe: Recipe) -> None:
    weights = {
        item.id: v.typical_weight_kg
        for item in recipe.items
        for v in item.variants
        if v.pricing is Pricing.LOOSE
    }
    assert weights == {"celery": 0.5, "carrot": 0.1, "onion": 0.15, "garlic": 0.05}


def test_item_rules(recipe: Recipe) -> None:
    meat = recipe.item("minced_meat").variants[0]
    assert meat.pricing is Pricing.WEIGHT_TARGET and meat.target_kg == 1.0

    wine = recipe.item("red_wine").variants[0]
    assert (wine.size.min, wine.size.max, wine.size.unit) == (0.75, 1, "l")
    assert "demidulce" in wine.exclude

    sauce = recipe.item("tomato_sauce").variants[0]
    assert (sauce.size.min, sauce.size.max) == (390, 700)

    paste = recipe.item("tomato_paste")
    assert [v.id for v in paste.enabled_variants] == ["paste"]  # bulion off

    assert recipe.item("parsley").choose == "first_available"
    assert recipe.item("thyme").manual_review


def test_loose_variant_without_weight_rejected() -> None:
    bad = {
        "name": "x",
        "label": "x",
        "items": [
            {
                "id": "a",
                "label": "a",
                "variants": [{"id": "v", "search_terms": ["a"], "pricing": "loose"}],
            }
        ],
    }
    with pytest.raises(ValidationError, match="typical_weight_kg"):
        Recipe.model_validate(bad)


def test_load_recipe_by_path(tmp_path: Path) -> None:
    src = PROJECT_ROOT / "recipes" / "bolognese.yaml"
    dst = tmp_path / "copy.yaml"
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    assert load_recipe(dst).name == "bolognese"


# ------------------------------------------------------------------------- CLI


def test_cli_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["config"]) == 0
    out = capsys.readouterr().out
    assert "14 items" in out
    assert "Lidl" in out
