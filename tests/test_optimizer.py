import itertools
import math
import random
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from bolo.config import PROJECT_ROOT, GeoPoint, load_config, load_recipe
from bolo.db import connect
from bolo.hours import HolidayCalendar, parse_osm
from bolo.optimizer.engine import (
    Candidate,
    Overhead,
    Problem,
    pareto,
    pick_balanced,
    prune,
    solve,
)
from bolo.optimizer.prices import (
    Line,
    Offer,
    PriceRow,
    cheapest_combination,
    load_rows,
    names_agree,
    pack_kg,
    price_item,
    sold_per_kg,
)

DEPART = datetime(2026, 12, 10, 10, 0)  # a Thursday
OH = {f: Overhead(0, 5, 1) for f in ("hypermarket", "supermarket", "proximity")}


def _row(catalog, price, retail=None, unit=None, pid="p"):
    return PriceRow(pid, "s", price, False, DEPART, retail, catalog, unit)


def _offer(item, cost):
    return Offer(item, "v", cost, (Line(item, 1, cost, False, False),))


# ------------------------------------------------------------------ pricing


def test_names_agree() -> None:
    assert names_agree("ECO HARM.SOS ROSI680", "Sos De Rosii Pasate Eco Harmonica, 680 G")
    assert names_agree("MAZZA ROSII PASATE 680G", "Passata Di Pomodoro 680g")  # same size
    assert names_agree(None, "anything")
    assert not names_agree("NISSIN SUPA INST.NOO", "Ceapa Galbena Kg Pm")
    assert not names_agree("PIZZA MANIA MARGHERITA 440G", "Margaritar Zahar Cristal Alb 1kg")


@pytest.mark.parametrize(
    ("catalog", "retail", "unit", "per_kg"),
    [
        ("Ceapa Galbena Vrac", "CEAPA GALBENA VRAC", "Kg", True),
        ("Telina", "Telina", "1kg", True),  # Lidl: bare "1kg" unit = per kg
        ("Usturoi Eco, Bucata", "ECO USTUROI AMBALAT", "K", False),  # one bulb
        ("Morcovi, Pret/Legatura", "MORCOVI LEGATURA BUC", "A", False),  # one bunch
        ("Morcovi Cas. 600g", "MORCOVI CAS. 600G", "Kg", False),  # Profi says Kg for all
        ("Gr Carne Tocata Amestec", "GR CARNE TOCATA AMESTEC", "KILOGRAM", True),
    ],
)
def test_sold_per_kg(catalog, retail, unit, per_kg) -> None:
    assert sold_per_kg(_row(catalog, 1, retail, unit)) is per_kg


def test_pack_size_prefers_the_retailer_name() -> None:
    assert pack_kg(_row("Bio Morcovi 1kg", 1, "ECO MORCOVI 500G")) == 0.5
    assert pack_kg(_row("Ceapa Galbena 500g", 1, "CEAPA GALBENA PL.500")) == 0.5
    assert pack_kg(_row("Usturoi", 1, None, "250g")) == 0.25


def test_cheapest_combination_reaches_target() -> None:
    packs = [
        (0.5, 13.99, _row("500g", 13.99)),
        (0.9, 17.99, _row("900g", 17.99)),
        (1.0, 33.59, _row("1kg", 33.59)),
    ]
    cost, picks = cheapest_combination(packs, 1.0)
    # 2 x 500 g = 27.98 beats 900+500 (31.98), 1 kg (33.59), 2 x 900 (35.98)
    assert cost == pytest.approx(27.98)
    assert [(n, r.catalog_name) for n, r in picks] == [(2, "500g")]
    assert cheapest_combination([], 1.0) is None


def _item(recipe, item_id):
    return recipe.item(item_id)


def test_price_item_rules() -> None:
    recipe = load_recipe("bolognese")
    # loose onion: per-kg price x 0.15 kg; a 3 kg bag costs its full price
    onion = price_item(
        _item(recipe, "onion"),
        {"loose": [_row("Ceapa Galbena Vrac", 2.20, "CEAPA VRAC", "Kg")],
         "bag": [_row("Ceapa Galbena Pls.3kg", 8.49, "CEAPA PLS.3KG", "Kg")]},
    )  # fmt: skip
    assert onion.variant_id == "loose" and onion.cost == pytest.approx(0.33)
    # minced meat: counter price per kg x 1 kg vs packs; the cheaper wins
    meat = price_item(
        _item(recipe, "minced_meat"),
        {"mixed": [_row("Carne Tocata Amestec 500g", 13.99, "CARNE TOCATA 500G", "Kg"),
                   _row("Gr Carne Tocata Amestec", 29.39, None, "KILOGRAM")]},
    )  # fmt: skip
    assert meat.cost == pytest.approx(27.98) and meat.lines[0].quantity == 2
    # parsley is first_available: fresh wins even when dried is cheaper
    parsley = price_item(
        _item(recipe, "parsley"),
        {"fresh": [_row("Patrunjel Legatura", 1.49)], "dried": [_row("Patrunjel 10g", 0.69)]},
    )
    assert parsley.variant_id == "fresh"


def test_load_rows_drops_stale_and_mismatched(tmp_path: Path) -> None:
    conn = connect(tmp_path / "t.db")
    now = "2026-12-10T07:30:00"
    conn.execute("INSERT INTO chains (id, name) VALUES ('lidl', 'Lidl')")
    conn.execute(
        "INSERT INTO stores (id, chain_id, name, lat, lon, first_seen, last_seen) "
        "VALUES ('s', 'lidl', 'L', 45.75, 21.22, ?, ?)",
        (now, now),
    )
    conn.executemany(
        "INSERT INTO products (id, name, first_seen) VALUES (?, ?, ?)",
        [("1", "Ceapa Galbena", now), ("2", "Ceapa Rosie", now), ("3", "Zahar 1kg", now)],
    )
    conn.executemany(
        "INSERT INTO price_snapshots (product_id, store_id, price, promo, price_date, fetched_at,"
        " retail_name) VALUES (?, 's', ?, 0, ?, ?, ?)",
        [
            ("1", 2.0, "2026-12-09T00:00:00", now, "CEAPA GALBENA"),
            ("2", 3.0, "2026-11-20T00:00:00", now, "CEAPA ROSIE"),  # stale
            ("3", 4.0, "2026-12-09T00:00:00", now, "NISSIN SUPA"),  # wrong product
        ],
    )
    rows = load_rows(conn, ["s"], datetime(2026, 12, 10, 8), 7)
    assert [r.product_id for r in rows] == ["1"]


# ------------------------------------------------- a hand-worked example
#
# Start S, stores A, B, C on a line-ish map. 1 km = 1 minute; fuel 1 leu/km.
# Every store: 5 min + 1 min per item. Items x, y.
#   A: x 10, y 10   (5 km away)      B: x 15, y 16  (1 km)     C: x 7 only  (3 km)
#   S-A 5, S-B 1, S-C 3, A-B 5, A-C 6, B-C 2
#
#   {A}:   groceries 20, km 10 -> 30.00 lei, 10 drive + 7 shop = 17 min
#   {B}:   groceries 31, km  2 -> 33.00 lei,  2 drive + 7 shop =  9 min
#   {B,C}: x at C, y at B: 23, S-B-C-S 6 km -> 29.00 lei, 6 + 12 = 18 min
#   {A,C}: x at C, y at A: 17, S-A-C-S 14 km -> 31 lei, 26 min (dominated by A).
#   {A,B}, {A,B,C}: a store gets nothing (the smaller set is better).
# Front: BC (29, 18), A (30, 17), B (33, 9). Cheapest BC, fastest B.
# Balanced: BC 29+18v, A 30+17v, B 33+9v. v=0.1 -> BC (30.8); v=0.5 -> B (37.5).

KM = {("S", "A"): 5, ("S", "B"): 1, ("S", "C"): 3, ("A", "B"): 5, ("A", "C"): 6, ("B", "C"): 2}


def _km(a, b):
    return 0 if a == b else KM.get((a, b), KM.get((b, a)))


def _store(sid, offers, hours=None):
    return Candidate(sid, "x", sid, "supermarket", 0, 0, hours, offers)


def _problem(stores, vot=0.5, depart=DEPART, max_stops=4):
    names = ["S", *(s.id for s in stores)]
    km = [[_km(a, b) * 1000 for b in names] for a in names]
    sec = [[v / 1000 * 60 for v in row] for row in km]  # 1 km per minute
    return Problem(
        items=("x", "y"),
        stores=stores,
        durations_s=sec,
        distances_m=km,
        depart=depart,
        overheads=OH,
        fuel_lei_per_km=1.0,
        value_of_time=vot,
        max_stops=max_stops,
    )


def _abc(c_hours=None, b_hours=None):
    return [
        _store("A", {"x": _offer("x", 10), "y": _offer("y", 10)}),
        _store("B", {"x": _offer("x", 15), "y": _offer("y", 16)}, b_hours),
        _store("C", {"x": _offer("x", 7)}, c_hours),
    ]


def test_hand_worked_three_answers() -> None:
    r = solve(_problem(_abc()))
    assert r.cheapest.store_ids in {("B", "C"), ("C", "B")}
    assert (r.cheapest.money, r.cheapest.minutes) == pytest.approx((29, 18))
    assert r.fastest.store_ids == ("B",)
    assert (r.fastest.money, r.fastest.minutes) == pytest.approx((33, 9))
    assert r.balanced.store_ids == ("B",)  # v = 0.5
    assert [(p.money, p.minutes) for p in r.front] == [(29, 18), (30, 17), (33, 9)]
    assert pick_balanced(r.front, 0.1).money == pytest.approx(29)
    assert r.missing == []


def test_hand_worked_details() -> None:
    r = solve(_problem(_abc()))
    bc = r.cheapest
    assert bc.groceries == pytest.approx(23) and bc.fuel == pytest.approx(6)
    assert bc.km == pytest.approx(6) and bc.drive_min == pytest.approx(6)
    assert bc.shop_min == pytest.approx(12)
    first = bc.stops[0]
    assert first.arrive == DEPART + timedelta(minutes=_km("S", first.store.id))
    assert bc.back == DEPART + timedelta(minutes=18)
    bought = {o.item_id: s.store.id for s in bc.stops for o in s.offers}
    assert bought == {"x": "C", "y": "B"}


def test_closed_store_is_skipped() -> None:
    # B opens at noon: nothing with B works at 10:00, so A is all three answers.
    r = solve(_problem(_abc(b_hours=parse_osm("Mo-Su 12:00-20:00"))))
    assert r.cheapest.store_ids == r.fastest.store_ids == r.balanced.store_ids == ("A",)


def test_opening_time_decides_the_order() -> None:
    # C opens at 10:05. C first arrives 10:03 (closed); B first: B 10:01-10:07, C 10:09.
    r = solve(_problem(_abc(c_hours=parse_osm("Mo-Su 10:05-20:00"))))
    assert r.cheapest.store_ids == ("B", "C")
    assert r.cheapest.stops[1].arrive == datetime(2026, 12, 10, 10, 9)


def test_closing_during_the_visit_counts() -> None:
    # C closes 10:08: arriving 10:03 and shopping 6 min ends 10:09, too late;
    # via B it's later still. No plan uses C.
    r = solve(_problem(_abc(c_hours=parse_osm("Mo-Su 08:00-10:08"))))
    assert all("C" not in p.store_ids for p in r.front)


def test_max_stops_and_missing_items() -> None:
    r = solve(_problem(_abc(), max_stops=1))
    assert r.cheapest.store_ids == ("A",)
    only_c = solve(_problem([_store("C", {"x": _offer("x", 7)})]))
    assert only_c.missing == ["y"] and only_c.cheapest.store_ids == ("C",)
    assert solve(_problem([])).cheapest is None


def test_holiday_closes_everything() -> None:
    p = _problem(_abc(b_hours=parse_osm("Mo-Su 07:00-22:00")))
    for s in p.stores:
        object.__setattr__(s, "hours", parse_osm("Mo-Su 07:00-22:00"))
    p.depart = datetime(2026, 12, 25, 10)
    p.calendar = HolidayCalendar({"12-25": "off"})
    assert solve(p).cheapest is None


# ------------------------------------------------------------------ pruning


def test_prune() -> None:
    a = _store("A", {"x": _offer("x", 10), "y": _offer("y", 10)})
    twin = _store("A2", {"x": _offer("x", 10), "y": _offer("y", 10)})  # same, farther
    dear = _store("D", {"x": _offer("x", 11)})  # farther and dearer than A
    unique = _store("U", {"x": _offer("x", 9)})  # farther, but cheapest for x
    near = _store("N", {"x": _offer("x", 20), "y": _offer("y", 20)})
    late = _store("L", {"x": _offer("x", 10), "y": _offer("y", 10)},
                  parse_osm("Mo-Su 07:00-23:59"))  # fmt: skip
    stores = [a, twin, dear, unique, near, late]
    a_hours = parse_osm("Mo-Su 07:00-22:00")
    object.__setattr__(a, "hours", a_hours)
    object.__setattr__(twin, "hours", a_hours)
    object.__setattr__(dear, "hours", a_hours)
    keep = prune(stores, [300, 400, 500, 600, 60, 450], OH, DEPART.replace(hour=20),
                 HolidayCalendar())  # fmt: skip
    assert [stores[i].id for i in keep] == ["A", "U", "N", "L"]  # L is open later than A


def test_prune_identical_keeps_one() -> None:
    s1 = _store("1", {"x": _offer("x", 5)})
    s2 = _store("2", {"x": _offer("x", 5)})
    assert prune([s1, s2], [60, 60], OH, DEPART, HolidayCalendar()) == [0]


# --------------------------------------- the fast search equals brute force


def _brute(p: Problem):
    """Every set, every order: the reference answer."""
    n = len(p.stores)
    points = []
    dur = [[v / 60 for v in row] for row in p.durations_s]
    km = [[v / 1000 for v in row] for row in p.distances_m]
    for k in range(1, p.max_stops + 1):
        for combo in itertools.combinations(range(n), k):
            best = {}
            for item in p.items:
                options = [(p.stores[i].offers[item].cost, i) for i in combo
                           if item in p.stores[i].offers]  # fmt: skip
                if not options:
                    break
                best[item] = min(options)
            else:
                counts = {i: sum(1 for c, j in best.values() if j == i) for i in combo}
                if 0 in counts.values():
                    continue
                groceries = sum(c for c, _ in best.values())
                shop = {i: OH["supermarket"].minutes(counts[i]) for i in combo}
                for order in itertools.permutations(combo):
                    legs = [0, *(i + 1 for i in order), 0]
                    d = sum(dur[a][b] for a, b in itertools.pairwise(legs))
                    m = sum(km[a][b] for a, b in itertools.pairwise(legs))
                    points.append((groceries + m * p.fuel_lei_per_km, d + sum(shop.values())))
    return points


def _front(points):
    out, best_t = [], math.inf
    for m, t in sorted(points):
        if t < best_t - 1e-9:
            out.append((m, t))
            best_t = t
    return out


@pytest.mark.parametrize("seed", range(12))
def test_matches_brute_force(seed: int) -> None:
    rng = random.Random(seed)
    n, items = rng.randint(3, 8), ("a", "b", "c", "d", "e")
    xy = [(0.0, 0.0)] + [(rng.uniform(-4, 4), rng.uniform(-4, 4)) for _ in range(n)]
    stores = []
    for i in range(n):
        offers = {it: _offer(it, round(rng.uniform(1, 20), 2)) for it in items
                  if rng.random() < 0.7}  # fmt: skip
        stores.append(_store(f"s{i}", offers))
    km = [[math.dist(a, b) * 1000 for b in xy] for a in xy]
    p = Problem(items=items, stores=stores, durations_s=[[v * 0.09 for v in r] for r in km],
                distances_m=km, depart=DEPART, overheads=OH, fuel_lei_per_km=0.63,
                value_of_time=0.5, max_stops=3)  # fmt: skip
    ref = _front(_brute(p))
    got = solve(p)
    if not ref:
        assert got.cheapest is None
        return
    assert [(round(x.money, 6), round(x.minutes, 6)) for x in got.front] == [
        (round(m, 6), round(t, 6)) for m, t in ref
    ]
    assert got.cheapest.money == pytest.approx(ref[0][0])
    assert got.fastest.minutes == pytest.approx(ref[-1][1])
    assert got.balanced.score(0.5) == pytest.approx(min(m + 0.5 * t for m, t in ref))


def test_pareto_helper() -> None:
    assert pareto([]) == []


def test_speed_sixty_stores() -> None:
    rng = random.Random(1)
    items = tuple(f"i{k}" for k in range(14))
    n = 60
    xy = [(0.0, 0.0)] + [(rng.uniform(-5, 5), rng.uniform(-5, 5)) for _ in range(n)]
    stores = [
        _store(
            f"s{i}", {it: _offer(it, rng.uniform(1, 30)) for it in items if rng.random() < 0.85}
        )  # fmt: skip
        for i in range(n)
    ]
    km = [[math.dist(a, b) * 1300 for b in xy] for a in xy]
    p = Problem(items=items, stores=stores, durations_s=[[v * 0.13 for v in r] for r in km],
                distances_m=km, depart=DEPART, overheads=OH, fuel_lei_per_km=0.63,
                value_of_time=0.5, max_stops=4)  # fmt: skip
    t = time.perf_counter()
    r = solve(p)
    elapsed = time.perf_counter() - t
    assert r.cheapest and r.fastest and r.balanced
    assert elapsed < 2.0, f"solve took {elapsed:.2f}s"  # ~0.5 s here; slack for slow machines


# ---------------------------------------------------------------- end to end


def test_make_plans_end_to_end(tmp_path: Path) -> None:
    from bolo.optimizer.planner import make_plans
    from bolo.routing import make_router

    cfg = load_config(PROJECT_ROOT / "config.yaml")
    recipe = load_recipe("bolognese")
    conn = connect(tmp_path / "t.db")
    now = "2026-12-10T07:30:00"
    centre = GeoPoint(lat=45.75372, lon=21.22571)
    conn.execute("INSERT INTO chains (id, name) VALUES ('lidl','Lidl'), ('profi','Profi')")
    stores = [("L1", "lidl", 45.7550, 21.2270), ("P1", "profi", 45.7540, 21.2260)]
    for sid, chain, lat, lon in stores:
        conn.execute(
            "INSERT INTO stores (id, chain_id, name, lat, lon, format, opening_hours, "
            "hours_source, first_seen, last_seen) VALUES (?,?,?,?,?,'supermarket',"
            "'Mo-Su 07:00-22:00','osm',?,?)",
            (sid, chain, sid, lat, lon, now, now),
        )
    # Every item at both stores; Lidl cheaper except sugar; matched to the recipe.
    for k, item in enumerate(recipe.items):
        variant = item.enabled_variants[0]
        pid = f"p{k}"
        conn.execute("INSERT INTO products VALUES (?, ?, ?)", (pid, f"{item.id} 500g", now))
        conn.execute(
            "INSERT INTO matches VALUES ('bolognese', ?, ?, ?)", (item.id, variant.id, pid)
        )
        for sid, price in (("L1", 5.0), ("P1", 4.0 if item.id == "sugar" else 6.0)):
            conn.execute(
                "INSERT INTO price_snapshots (product_id, store_id, price, promo, price_date,"
                " fetched_at, retail_name, unit) VALUES (?,?,?,0,?,?,?,'BUC')",
                (pid, sid, price, "2026-12-10T00:00:00", now, f"{item.id} 500g"),
            )
    router = make_router(cfg, conn, "estimate")
    result, report = make_plans(
        conn, cfg, recipe, router, at=centre, depart=DEPART, skip=["red_wine"],
        now=datetime(2026, 12, 10, 8),
    )  # fmt: skip
    assert report.stores_with_prices == 2 and report.skipped_items == ["red_wine"]
    assert report.fuel_source == "fallback from config"
    assert result.fastest.store_ids == ("P1",)  # nearer
    assert set(result.cheapest.store_ids) == {"L1", "P1"}  # sugar at Profi, rest at Lidl
    bought = {o.item_id for s in result.cheapest.stops for o in s.offers}
    assert "red_wine" not in bought and len(bought) == len(recipe.items) - 1
