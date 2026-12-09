import json
import threading
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from bolo.config import GeoPoint, Recipe, Variant, load_config, load_recipe
from bolo.matching import candidates as cand
from bolo.matching.decisions import (
    Status,
    apply_changes,
    coverage,
    load_decisions,
    save_decisions,
)
from bolo.matching.review import make_handler
from bolo.matching.rules import evaluate, has_word
from bolo.matching.sizes import PackSize, is_loose, parse_size, size_from_units
from bolo.sources.monitorul import (
    CatalogProduct,
    ProductCategory,
    Store,
    StorePrice,
    StoresResult,
)

# ----------------------------------------------------------------------- sizes


@pytest.mark.parametrize(
    ("name", "total", "unit", "count"),
    [
        ("Pulpa De Rosii 400g", 400, "g", 1),
        ("Pulpa 400 G", 400, "g", 1),
        ("Vin Rosu Sec 0,75l", 750, "ml", 1),
        ("Vin Rosu Sec 0.75l", 750, "ml", 1),
        ("Ap Maestro Vin Rosu Bl750ml", 750, "ml", 1),
        ("Casa De Negustori Pasta Tomate310g", 310, "g", 1),
        ("Zahar 1 Kg", 1000, "g", 1),
        ("Ceapa Galbena Pls.3kg", 3000, "g", 1),
        ("Cirio Passata Brick 3x200g", 600, "g", 3),
        ("Alpro Desert 4*125g", 500, "g", 4),
        ("Bio Telina Radacina 500gr", 500, "g", 1),
        ("Pasta De Tomate 24% 800g", 800, "g", 1),  # the percentage is not a size
        ("Vin 75cl", 750, "ml", 1),
    ],
)
def test_parse_size(name: str, total: float, unit: str, count: int) -> None:
    assert parse_size(name) == PackSize(total=total, unit=unit, count=count)


@pytest.mark.parametrize("name", ["Morcovi Vrac", "Coronita Zahar", "Sec 0.187", "Ciocolata 54.5%"])
def test_no_size(name: str) -> None:
    assert parse_size(name) is None


def test_size_label() -> None:
    assert str(parse_size("Cirio Passata Brick 3x200g")) == "3 x 200 g"
    assert str(parse_size("Vin 0,75l")) == "750 ml"
    assert str(parse_size("Zahar 1kg")) == "1 kg"


def test_size_from_store_units() -> None:
    assert size_from_units(["750ml", "BUC"]) == PackSize(750, "ml")
    assert size_from_units(["1kg"]) is None  # 1 kg on its own means a price per kg
    assert size_from_units(["BUC", None]) is None


@pytest.mark.parametrize(
    ("name", "units", "loose"),
    [
        ("Morcovi Vrac", [], True),
        ("Ceapa Galbena Kg", [], True),
        ("Morcovi, +/- 1kg", [], True),
        ("Telina Radacina", ["K", "Kg"], True),  # only per-kg units reported
        ("Morcovi", ["1kg"], True),  # Lidl: bare name, unit 1kg
        ("Morcovi", ["2kg"], False),
        ("Morcovi 2kg", ["K"], False),
        ("Patrunjel, Pret/Legatura", ["A"], False),
        ("Usturoi 250g", ["K"], False),
    ],
)
def test_is_loose(name: str, units: list[str], loose: bool) -> None:
    assert is_loose(name, units) is loose


# ----------------------------------------------------------------------- rules


@pytest.mark.parametrize(
    ("text", "term", "hit"),
    [
        ("Vin Rosu Sec", "sec", True),
        ("Vin Rosu Secret", "sec", False),  # whole words only
        ("Rosii Conservate", "conserv*", True),  # prefix
        ("Carne Tocata Porc Si Vita", "porc si vita", True),
        ("Carne Tocata Porc  și Vită", "porc si vita", True),  # diacritics and spacing
        ("Mere&Zahar", "&", True),  # symbols match anywhere
    ],
)
def test_has_word(text: str, term: str, hit: bool) -> None:
    assert has_word(text, term) is hit


def _variant(**kw) -> Variant:
    base = {"id": "v", "search_terms": ["x"], "pricing": "pack"}
    return Variant.model_validate({**base, **kw})


def test_evaluate_word_and_category_failures_are_hard() -> None:
    v = _variant(include_any=["sec"], exclude=["dulce"], categories=["VIN"])
    ok = evaluate("Vin Rosu Sec 0.75l", v, category_path=["VIN", "BAUTURI ALCOOLICE"])
    assert ok.ok and not ok.hard_fail
    bad = evaluate("Vin Rosu Dulce 0.75l", v, category_path=["VIN"])
    assert not bad.ok and bad.hard_fail and "excluded word: dulce" in bad.reasons
    wrong_cat = evaluate("Vin Rosu Sec", v, category_path=["BRANZETURI"])
    assert wrong_cat.hard_fail


def test_evaluate_size_failure_is_soft() -> None:
    v = _variant(size={"min": 0.75, "max": 1, "unit": "l"})
    r = evaluate("Vin Rosu Sec 2l", v)
    assert not r.ok and not r.hard_fail
    assert "outside" in r.reasons[0]


def test_evaluate_ml_read_as_g_for_food() -> None:
    v = _variant(size={"min": 390, "max": 700, "unit": "g"})
    r = evaluate("Klc Rosii Decojite 425ml", v)
    assert r.ok and any("read as" in n for n in r.reasons)


def test_evaluate_size_from_store_units() -> None:
    v = _variant(size={"min": 80, "max": 100, "unit": "g"})
    r = evaluate("Ciocolata Neagra -", v, store_units=["100g"])
    assert r.ok and r.size == PackSize(100, "g")


def test_evaluate_loose_vs_pack() -> None:
    loose = _variant(pricing="loose", typical_weight_kg=0.1)
    pack = _variant(size={"min": 0.5, "max": 2, "unit": "kg"})
    assert evaluate("Morcovi Vrac", loose).ok
    assert not evaluate("Morcovi Vrac", pack).ok
    assert evaluate("Morcovi 1kg", pack).ok
    assert not evaluate("Morcovi 1kg", loose).ok


def test_recipe_rules_on_real_names() -> None:
    recipe = load_recipe("bolognese")
    garlic_loose = recipe.item("garlic").variants[0]
    assert not evaluate("Llr Chifla Impletita Cu Usturoi 60g", garlic_loose).ok
    wine = recipe.item("red_wine").variants[0]
    assert evaluate("Castel Vinum Vin Rosu Sec 0.75l", wine, category_path=["VIN"]).ok
    assert not evaluate("Vin Rosu Demidulce 0.75l", wine, category_path=["VIN"]).ok
    assert not evaluate("Ap Maestro Vin Rosu Secret 0.75l", wine, category_path=["VIN"]).ok
    sauce = recipe.item("tomato_sauce").variants[0]
    assert not evaluate("Calvo Ton In Sos De Rosii 160g", sauce, category_path=["CONSERVE"]).ok


# ------------------------------------------------------------------ candidates

RECIPE = Recipe.model_validate(
    {
        "name": "test",
        "label": "Test",
        "items": [
            {
                "id": "sugar",
                "label": "sugar",
                "variants": [
                    {
                        "id": "white",
                        "search_terms": ["zahăr"],  # folded before searching
                        "pricing": "pack",
                        "categories": ["ZAHAR"],
                        "size": {"min": 0.5, "max": 1, "unit": "kg"},
                        "exclude": ["brun"],
                    }
                ],
            }
        ],
    }
)


class FakeClient:
    def __init__(self) -> None:
        self.searched: list[str] = []
        self.priced: list[tuple[str, ...]] = []

    def categories(self):
        return [
            ProductCategory("8", "ALIMENTE DE BAZA", "1"),
            ProductCategory("164", "ZAHAR", "8"),
            ProductCategory("7", "DULCIURI", "1"),
        ]

    def search_products(self, term):
        self.searched.append(term)
        return [
            CatalogProduct("1", "Bod Zahar Cristal 1kg"),
            CatalogProduct("2", "Agrana Zahar Brun 500g"),
            CatalogProduct("3", "Activia Fara Zahar 150g"),
            CatalogProduct("4", "Zahar Vrac"),
        ]

    def products_by_id(self, ids):
        cats = {"1": "164", "2": "164", "3": "7", "4": "164"}
        return [CatalogProduct(i, "x", category_id=cats[i]) for i in ids]

    def stores_near(self, at, ids, *, buffer_m=None, network_ids=()):
        self.priced.append(tuple(ids))
        net = network_ids[0]
        store = Store("s1", "S", net, "addr", 45.7, 21.2, None, None, None, None, 1.0, None)
        prices = []
        if net == "PROFI" and "1" in ids:
            for sid, price in (("s1", 2.39), ("s2", 2.59)):
                prices.append(
                    StorePrice(
                        sid,
                        net,
                        "1",
                        "r1",
                        "BOD ZAHAR 1KG",
                        None,
                        price,
                        datetime(2026, 12, 9),
                        False,
                        "Kg",
                        "ZAHAR",
                    )
                )
        return StoresResult(stores=(store,), prices=tuple(prices))


@pytest.fixture
def built() -> tuple[cand.CandidateSet, FakeClient]:
    client = FakeClient()
    cs = cand.build_candidates(
        load_config(), RECIPE, client, at=GeoPoint(lat=45.75, lon=21.22), start_label="Test"
    )
    return cs, client


def test_pipeline_searches_folded_terms(built) -> None:
    _, client = built
    assert client.searched == ["zahar"]


def test_pipeline_judges_and_prices(built) -> None:
    cs, client = built
    by_id = {c.product_id: c for c in cs.candidates}
    assert by_id["1"].proposed and by_id["1"].size == "1 kg"
    assert not by_id["2"].proposed  # excluded word
    assert not by_id["3"].proposed  # wrong category
    assert not by_id["4"].proposed  # loose, variant is packaged
    offer = by_id["1"].offers["profi"]
    assert (offer.stores, offer.min_price, offer.max_price) == (2, 2.39, 2.59)
    # only products that passed the word and category rules are priced
    assert all(set(batch) <= {"1", "4"} for batch in client.priced)


def test_candidates_round_trip(built, tmp_path: Path) -> None:
    cs, _ = built
    path = cand.save_candidates(cs, tmp_path / "c.json")
    text = path.read_text(encoding="utf-8")
    assert "45.7" not in text and "21.2" not in text  # no coordinates stored
    again = cand.load_candidates(path)
    assert again.candidates[0].offers.keys() == cs.candidates[0].offers.keys()
    assert (
        again.for_item("sugar")[0].verdicts["white"].ok
        == cs.for_item("sugar")[0].verdicts["white"].ok
    )


def test_rejudge_applies_new_rules(built) -> None:
    cs, _ = built
    stricter = RECIPE.model_copy(deep=True)
    data = stricter.model_dump()
    data["items"][0]["variants"][0]["exclude"] = ["brun", "bod"]
    cand.rejudge(cs, Recipe.model_validate(data))
    assert not next(c for c in cs.candidates if c.product_id == "1").proposed


# ------------------------------------------------------------------- decisions


def test_decisions_round_trip_and_clear(tmp_path: Path) -> None:
    path = tmp_path / "matches.csv"
    d = apply_changes(
        {},
        "test",
        [
            {
                "item_id": "sugar",
                "product_id": "1",
                "variant_id": "white",
                "product_name": "Bod Zahar",
                "status": "approved",
            },
            {"item_id": "sugar", "product_id": "2", "product_name": "Brun", "status": "rejected"},
        ],
    )
    save_decisions(d, path)
    loaded = load_decisions(path)
    assert loaded[("test", "sugar", "1")].status is Status.APPROVED
    assert loaded[("test", "sugar", "2")].status is Status.REJECTED
    cleared = apply_changes(
        loaded, "test", [{"item_id": "sugar", "product_id": "2", "status": None}]
    )
    assert ("test", "sugar", "2") not in cleared


def test_coverage_states(built) -> None:
    cs, _ = built
    before = coverage(RECIPE, cs, {})
    assert before["sugar"]["profi"].state == "pending"
    assert before["sugar"]["lidl"].state == "none"
    approved = apply_changes(
        {}, "test", [{"item_id": "sugar", "product_id": "1", "status": "approved"}]
    )
    assert coverage(RECIPE, cs, approved)["sugar"]["profi"].state == "ok"


# ---------------------------------------------------------------------- review


def test_review_server_end_to_end(built, tmp_path: Path) -> None:
    cs, _ = built
    matches = tmp_path / "matches.csv"
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(RECIPE, cs, matches))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "Product review" in page
        data = json.loads(urllib.request.urlopen(base + "/api/data").read())
        assert data["coverage"]["sugar"]["profi"] == "pending"
        body = json.dumps(
            {
                "changes": [
                    {
                        "item_id": "sugar",
                        "product_id": "1",
                        "variant_id": "white",
                        "product_name": "Bod Zahar Cristal 1kg",
                        "status": "approved",
                    }
                ]
            }
        ).encode()
        req = urllib.request.Request(
            base + "/api/save",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        saved = json.loads(urllib.request.urlopen(req).read())
        assert saved["coverage"]["sugar"]["profi"] == "ok"
        assert load_decisions(matches)[("test", "sugar", "1")].status is Status.APPROVED
    finally:
        server.shutdown()
        server.server_close()
