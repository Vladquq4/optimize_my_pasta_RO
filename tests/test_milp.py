"""The MILP model and the fast search give the same answers."""

import math
import random
from datetime import datetime

import pytest

from bolo.hours import parse_osm
from bolo.optimizer.engine import Candidate, Overhead, Problem, solve
from bolo.optimizer.milp import Model
from bolo.optimizer.prices import Line, Offer

DEPART = datetime(2026, 12, 10, 10, 0)
OH = {"supermarket": Overhead(1, 5, 1), "hypermarket": Overhead(3, 10, 1)}


def _offer(item, cost):
    return Offer(item, "v", cost, (Line(item, 1, cost, False, False),))


def _problem(seed: int, hours: bool) -> Problem:
    rng = random.Random(seed)
    n, items = rng.randint(3, 7), ("a", "b", "c", "d", "e")
    xy = [(0.0, 0.0)] + [(rng.uniform(-4, 4), rng.uniform(-4, 4)) for _ in range(n)]
    stores = []
    for i in range(n):
        offers = {it: _offer(it, round(rng.uniform(1, 20), 2)) for it in items
                  if rng.random() < 0.7}  # fmt: skip
        h = None
        if hours and rng.random() < 0.5:
            h = parse_osm(f"Mo-Su {rng.choice(['08', '10', '11'])}:{rng.choice(['00', '10'])}"
                          f"-{rng.choice(['10:20', '10:40', '22:00'])}")  # fmt: skip
        fmt = rng.choice(list(OH))
        stores.append(Candidate(f"s{i}", "x", f"s{i}", fmt, 0, 0, h, offers))
    km = [[math.dist(a, b) * 1000 for b in xy] for a in xy]
    return Problem(items=items, stores=stores, durations_s=[[v * 0.09 for v in r] for r in km],
                   distances_m=km, depart=DEPART, overheads=OH, fuel_lei_per_km=0.63,
                   value_of_time=0.5, max_stops=3)  # fmt: skip


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("hours", [False, True])
def test_milp_equals_search(seed: int, hours: bool) -> None:
    p = _problem(seed, hours)
    got = solve(p)
    model = Model(p)
    if got.cheapest is None:
        assert model.cheapest() is None
        return
    cheap, fast, bal = model.cheapest(), model.fastest(), model.balanced(0.5)
    assert cheap.money == pytest.approx(got.cheapest.money, abs=1e-4)
    assert fast.minutes == pytest.approx(got.fastest.minutes, abs=1e-4)
    assert bal.money + 0.5 * bal.minutes == pytest.approx(got.balanced.score(0.5), abs=1e-4)
    front = model.front()
    assert [(round(f.money, 3), round(f.minutes, 3)) for f in front] == [
        (round(f.money, 3), round(f.minutes, 3)) for f in got.front
    ]


def test_model_reads_back_a_plan() -> None:
    p = _problem(3, False)
    plan = Model(p).cheapest()
    assert set(plan.buy) == set(p.items) - set(Model(p).missing)
    assert set(plan.buy.values()) == set(plan.stores)
    assert Model(p).size.binaries > 0


def test_gui_result_json() -> None:
    from bolo.config import load_recipe
    from bolo.optimizer.planner import PlanReport
    from bolo.web.server import result_json

    p = _problem(1, False)
    report = PlanReport(problem=p)
    out = result_json(solve(p), report, load_recipe("bolognese"))
    front = out["front"]
    assert front and out["cheapest"] is not None and out["balanced"] is not None
    assert front[out["cheapest"]]["money"] == min(f["money"] for f in front)
    assert front[out["fastest"]]["minutes"] == min(f["minutes"] for f in front)
    assert all(s["offers"] for f in front for s in f["stops"])
