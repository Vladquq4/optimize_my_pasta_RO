"""The optimizer: every plan of 1 to max_stops stores, and the three answers.

Pure computation on plain data: candidate stores with their offers, a
drive-time matrix (index 0 = start), a departure time. No database, no network.

A plan visits its stores in some order and returns to the start. Each item is
bought where it is cheapest among the plan's stores. A plan counts only if it
buys every item that any candidate store sells, every store in it gets at least
one item (otherwise the smaller plan is better), and every store is open from
arrival until the shopping there is done.

money = groceries + fuel for the whole round trip
time  = driving + per store (parking + base time + per item time)

Cheapest = least money, Fastest = least time, Balanced = least
money + value_of_time x time. All three lie on the Pareto front (no plan is
both cheaper and faster), which is returned too, so another value of time
only needs `pick_balanced`, not a new search.
"""

from __future__ import annotations

import bisect
import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import numpy as np

from bolo.hours import HolidayCalendar, OpeningHours
from bolo.optimizer.prices import Offer

INF = math.inf
WINDOW_MIN = 8 * 60  # opening hours are considered for 8 hours after departure
TRIANGLE_SLACK = 0.95


@dataclass(frozen=True)
class Overhead:
    park_min: float
    base_min: float
    per_item_min: float

    def minutes(self, items: int) -> float:
        return self.park_min + self.base_min + self.per_item_min * items


@dataclass(frozen=True)
class Candidate:
    id: str
    chain_id: str
    name: str
    format: str
    lat: float
    lon: float
    hours: OpeningHours | None  # None = unknown, treated as open
    offers: dict[str, Offer]


@dataclass
class Problem:
    items: tuple[str, ...]  # what to buy
    stores: list[Candidate]  # matrix index = position + 1
    durations_s: list[list[float | None]]  # (n+1) x (n+1), index 0 = start
    distances_m: list[list[float | None]]
    depart: datetime
    overheads: dict[str, Overhead]  # by store format
    fuel_lei_per_km: float
    value_of_time: float  # lei per minute
    max_stops: int = 4
    calendar: HolidayCalendar = field(default_factory=HolidayCalendar)


@dataclass(frozen=True)
class Stop:
    store: Candidate
    arrive: datetime
    leave: datetime
    offers: tuple[Offer, ...]

    @property
    def groceries(self) -> float:
        return sum(o.cost for o in self.offers)


@dataclass(frozen=True)
class Plan:
    stops: tuple[Stop, ...]
    groceries: float
    fuel: float
    km: float
    drive_min: float
    shop_min: float
    back: datetime

    @property
    def money(self) -> float:
        return self.groceries + self.fuel

    @property
    def minutes(self) -> float:
        return self.drive_min + self.shop_min

    def score(self, value_of_time: float) -> float:
        return self.money + value_of_time * self.minutes

    @property
    def store_ids(self) -> tuple[str, ...]:
        return tuple(s.store.id for s in self.stops)


@dataclass
class Result:
    cheapest: Plan | None
    fastest: Plan | None
    balanced: Plan | None
    front: list[Plan]  # Pareto front, cheapest first
    missing: list[str]  # items no candidate store sells
    candidates: int
    subsets_tried: int
    plans_feasible: int


# ------------------------------------------------------------------ helpers


def open_spans(
    hours: OpeningHours | None, depart: datetime, calendar: HolidayCalendar
) -> list[tuple[float, float]]:
    """Opening spans in minutes after departure, within the planning window."""
    if hours is None:
        return [(-INF, INF)]
    spans = []
    for day in range(-1, 2 + WINDOW_MIN // (24 * 60)):
        d = depart.date() + timedelta(days=day)
        midnight = datetime.combine(d, datetime.min.time())
        offset = (midnight - depart).total_seconds() / 60
        for s, e in hours.day_intervals(d, calendar):
            if offset + e > 0 and offset + s < WINDOW_MIN + 24 * 60:
                spans.append((offset + s, offset + e))
    return _merge(spans)


def _merge(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[list[float]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def _is_open(spans: list[tuple[float, float]], t: float, stay: float) -> bool:
    return any(s <= t and t + stay <= e for s, e in spans)


def _covers(outer: list[tuple[float, float]], inner: list[tuple[float, float]]) -> bool:
    """Every part of `inner` within the window is inside `outer`."""
    for s, e in inner:
        s, e = max(s, 0.0), min(e, float(WINDOW_MIN))
        if s >= e:
            continue
        if not any(os <= s and e <= oe for os, oe in outer):
            return False
    return True


# ------------------------------------------------------------------ pruning


def prune(
    stores: Sequence[Candidate],
    drive_from_start_s: Sequence[float | None],
    overheads: dict[str, Overhead],
    depart: datetime,
    calendar: HolidayCalendar,
) -> list[int]:
    """Indexes of stores that survive dominance.

    Store B makes store A redundant when B is no farther from the start, sells
    every item A sells at no higher price, needs no more fixed time inside, and
    is open whenever A is. Ties keep the first. Unreachable stores and stores
    with no offers go too. This keeps the nearest store of each chain and price
    profile, and drops stores that are both farther and dearer than another.
    """
    n = len(stores)
    spans = [open_spans(s.hours, depart, calendar) for s in stores]
    fixed = [overheads[s.format].park_min + overheads[s.format].base_min for s in stores]
    alive = [
        i
        for i in range(n)
        if stores[i].offers
        and drive_from_start_s[i] is not None
        and any(e > 0 and s < WINDOW_MIN for s, e in spans[i])
    ]

    def dominates(b: int, a: int) -> bool:
        if drive_from_start_s[b] > drive_from_start_s[a] + 1e-9 or fixed[b] > fixed[a] + 1e-9:
            return False
        ob, oa = stores[b].offers, stores[a].offers
        for item, offer in oa.items():
            other = ob.get(item)
            if other is None or other.cost > offer.cost + 1e-9:
                return False
        return _covers(spans[b], spans[a])

    keep = []
    for a in alive:
        beaten = False
        for b in alive:
            if b == a or not dominates(b, a):
                continue
            # Mutual dominance (identical in every respect): keep the lower index.
            if dominates(a, b) and a < b:
                continue
            beaten = True
            break
        if not beaten:
            keep.append(a)
    return keep


# --------------------------------------------------------------- the search


def solve(p: Problem) -> Result:
    """Exact Cheapest, Fastest, Balanced and Pareto front.

    Store sets are screened with numpy: coverage, groceries (each item at its
    cheapest store in the set), whether the shopping can end before the set's
    last store closes, and lower bounds on money and time (round trips, legs
    between stores). Sets are then taken in order of their money bound, and a
    set's visiting orders are only tried when no plan found so far is at least
    as cheap and as fast as the set's bounds. A set skipped that way can't be
    on the Pareto front, and all three answers lie on it.
    """
    p = _without_unreachable(p)
    n = len(p.stores)
    sold = {item for s in p.stores for item in s.offers}
    missing = [i for i in p.items if i not in sold]
    items = [i for i in p.items if i in sold]
    if not items or n == 0:
        return Result(None, None, None, [], missing, n, 0, 0)

    exact = np.array(
        [[s.offers[i].cost if i in s.offers else np.inf for i in items] for s in p.stores]
    )
    cost = exact.astype(np.float32)  # for screening; bounds keep a margin for rounding
    spans = [open_spans(s.hours, p.depart, p.calendar) for s in p.stores]
    dur = [[INF if v is None else v / 60 for v in row] for row in p.durations_s]
    dist = [[INF if v is None else v / 1000 for v in row] for row in p.distances_m]
    oh = [p.overheads[s.format] for s in p.stores]
    fixed = np.array([o.park_min + o.base_min for o in oh])
    per_item = np.array([o.per_item_min for o in oh])
    # A tour through a store is at least its round trip if times obey the triangle
    # inequality. Shortest-path times nearly do; the slack covers snapping effects.
    round_min = np.array([dur[0][i + 1] + dur[i + 1][0] for i in range(n)]) * TRIANGLE_SLACK
    round_km = np.array([dist[0][i + 1] + dist[i + 1][0] for i in range(n)]) * TRIANGLE_SLACK

    # Minutes after departure until each store closes, if it is open at departure:
    # an arrival with t + stay before that needs no further check.
    open_until = [max((e for a, e in sp if a <= 0 < e), default=-INF) for sp in spans]
    # The latest any store closes in the window, and the drive out from the start.
    last_close = np.array([max((e for _, e in sp), default=-INF) for sp in spans])
    out_min = np.array([dur[0][i + 1] for i in range(n)])
    back_min = np.array([dur[i + 1][0] for i in range(n)])
    out_km = np.array([dist[0][i + 1] for i in range(n)])
    back_km = np.array([dist[i + 1][0] for i in range(n)])
    inner = np.array([row[1:] for row in dur[1:]])
    leg_min = np.minimum(inner, inner.T)  # shortest leg between two stores, either way
    inner_km = np.array([row[1:] for row in dist[1:]])
    leg_km = np.minimum(inner_km, inner_km.T)
    pair = np.minimum(cost[:, None, :], cost[None, :, :])  # best price per item, any 2 stores
    n_items = len(items)

    front = _Front()
    tried = feasible = 0
    for k in range(1, min(p.max_stops, n) + 1):
        # Screen every k-store set at once; smaller sets first, so the front they
        # build rules out most bigger sets before any visiting order is tried.
        rows = []
        for combos in _combinations(n, k):
            best = _set_minimum(cost, pair, combos)  # (sets, items)
            covered = np.isfinite(best).all(axis=1)
            tried += int(covered.sum())
            if not covered.any():
                continue
            combos, best = combos[covered], best[covered]
            groceries = best.sum(axis=1, dtype=np.float64) - 1e-3  # float32 margin
            # Lower bounds: the farthest store's round trip for the drive; every
            # item at the quickest per-item time in the set.
            shop_lb = fixed[combos].sum(axis=1) + n_items * per_item[combos].min(axis=1)
            t_lb = shop_lb + round_min[combos].max(axis=1)
            m_lb = groceries + round_km[combos].max(axis=1) * p.fuel_lei_per_km
            # All the shopping must be done before the last of the set's stores closes.
            in_time = out_min[combos].min(axis=1) + shop_lb <= last_close[combos].max(axis=1)
            keep = in_time & ~front.dominated_many(m_lb, t_lb)
            if k > 1 and keep.any():
                # Second stage, survivors only: the drive is also at least the
                # shortest way out + back + (k-1) of the shortest legs in the set.
                c = combos[keep]
                pairs = list(itertools.combinations(range(k), 2))
                legs = np.min([leg_min[c[:, x], c[:, y]] for x, y in pairs], axis=0)
                lkm = np.min([leg_km[c[:, x], c[:, y]] for x, y in pairs], axis=0)
                ends = out_min[c].min(axis=1) + back_min[c].min(axis=1) + (k - 1) * legs
                ends_km = out_km[c].min(axis=1) + back_km[c].min(axis=1) + (k - 1) * lkm
                t2 = np.maximum(t_lb[keep], shop_lb[keep] + ends)
                m2 = np.maximum(m_lb[keep], groceries[keep] + ends_km * p.fuel_lei_per_km)
                t_lb[keep], m_lb[keep] = t2, m2
                keep[keep] = ~front.dominated_many(m2, t2)
            rows.append((m_lb[keep], t_lb[keep], combos[keep], groceries[keep]))
        if not rows:
            continue
        m_lb, t_lb, combos, groceries = (np.concatenate(c) for c in zip(*rows, strict=True))
        order_idx = np.lexsort((t_lb, m_lb))
        m_list, t_list = m_lb[order_idx].tolist(), t_lb[order_idx].tolist()
        for j, m0, t0 in zip(order_idx.tolist(), m_list, t_list, strict=True):
            if front.dominated(m0, t0):
                continue
            combo_t = tuple(combos[j].tolist())
            arg = cost[list(combo_t)].argmin(axis=0)  # each item at its cheapest store
            counts = np.bincount(arg, minlength=k).tolist()
            if 0 in counts:
                continue  # a store with nothing to buy: the smaller set is better
            shop = {i: oh[i].minutes(c) for i, c in zip(combo_t, counts, strict=True)}
            g = float(exact[np.array(combo_t)[arg], np.arange(n_items)].sum())
            for t, km, order in _best_orders(combo_t, shop, dur, dist, spans, open_until):
                feasible += 1
                front.add(g + km * p.fuel_lei_per_km, t, (order, arg, combo_t, shop, g))

    plans = []
    for _, _, (order, arg, combo_t, shop, g) in front.points:
        choice = [combo_t[int(a)] for a in arg]
        plans.append(_build(p, order, choice, items, shop, dur, dist, g))
    plans = pareto(plans)  # same set; float rounding of the rebuilt totals aside
    return Result(
        cheapest=min(plans, key=lambda x: (x.money, x.minutes), default=None),
        fastest=min(plans, key=lambda x: (x.minutes, x.money), default=None),
        balanced=pick_balanced(plans, p.value_of_time),
        front=plans,
        missing=missing,
        candidates=n,
        subsets_tried=tried,
        plans_feasible=feasible,
    )


def _without_unreachable(p: Problem) -> Problem:
    """Drop stores that can't be visited at all: closed whenever one could get there."""
    keep = []
    for idx, store in enumerate(p.stores):
        direct = p.durations_s[0][idx + 1]
        if direct is None:
            continue
        arrive = direct / 60
        stay = p.overheads[store.format].minutes(1)
        spans = open_spans(store.hours, p.depart, p.calendar)
        if any(max(a, arrive) + stay <= e for a, e in spans):
            keep.append(idx)
    if len(keep) == len(p.stores):
        return p
    rows = [0, *(i + 1 for i in keep)]
    return replace(
        p,
        stores=[p.stores[i] for i in keep],
        durations_s=[[p.durations_s[a][b] for b in rows] for a in rows],
        distances_m=[[p.distances_m[a][b] for b in rows] for a in rows],
    )


class _Front:
    """Pareto points (money, minutes, payload), sorted by money; minutes fall along it."""

    def __init__(self) -> None:
        self.money: list[float] = []
        self.minutes: list[float] = []
        self.points: list[tuple[float, float, object]] = []

    def dominated(self, money: float, minutes: float) -> bool:
        i = bisect.bisect_right(self.money, money + 1e-9) - 1
        return i >= 0 and self.minutes[i] <= minutes + 1e-9

    def dominated_many(self, money, minutes):
        if not self.money:
            return np.zeros(np.shape(money), dtype=bool)
        idx = np.searchsorted(np.array(self.money), money + 1e-9, side="right") - 1
        best = np.array(self.minutes)[np.maximum(idx, 0)]
        return (idx >= 0) & (best <= minutes + 1e-9)

    def add(self, money: float, minutes: float, payload: object) -> None:
        if self.dominated(money, minutes):
            return
        kept = [pt for pt in self.points if not (pt[0] >= money and pt[1] >= minutes)]
        kept.append((money, minutes, payload))
        kept.sort(key=lambda pt: (pt[0], pt[1]))
        self.points = kept
        self.money = [pt[0] for pt in kept]
        self.minutes = [pt[1] for pt in kept]


def _combinations(n: int, k: int, chunk: int = 100_000):
    """All k-subsets of range(n) as int arrays, in chunks."""
    it = itertools.combinations(range(n), k)
    while True:
        block = np.fromiter(
            itertools.chain.from_iterable(itertools.islice(it, chunk)), dtype=np.intp
        )
        if block.size == 0:
            return
        yield block.reshape(-1, k)


def _set_minimum(cost, pair, combos):
    """Per item, the lowest price among each set's stores, using precomputed pairs."""
    k = combos.shape[1]
    if k == 1:
        return cost[combos[:, 0]]
    best = pair[combos[:, 0], combos[:, 1]]
    if k == 3:
        best = np.minimum(best, cost[combos[:, 2]])
    elif k >= 4:
        best = np.minimum(best, pair[combos[:, 2], combos[:, 3]])
        for c in range(4, k):
            best = np.minimum(best, cost[combos[:, c]])
    return best


def _best_orders(combo, shop, dur, dist, spans, open_until):
    """(time, km, order) of the fastest and the shortest feasible visiting orders."""
    best_time = best_km = None
    bt = bk = INF
    for order in itertools.permutations(combo):
        t = km = 0.0
        prev = 0
        for i in order:
            t += dur[prev][i + 1]
            km += dist[prev][i + 1]
            if t >= bt and km >= bk:
                break  # already slower and longer than the best orders
            stay = shop[i]
            if t + stay > open_until[i] and not _is_open(spans[i], t, stay):
                break
            t += stay
            prev = i + 1
        else:
            t += dur[prev][0]
            km += dist[prev][0]
            if t == INF:
                continue
            if t < bt - 1e-9:
                best_time, bt = (t, km, order), t
            if km < bk - 1e-9:
                best_km, bk = (t, km, order), km
    if best_time is None:
        return []
    return [best_time] if best_km[2] == best_time[2] else [best_time, best_km]


def _build(
    p: Problem,
    order: tuple[int, ...],
    choice: list[int],
    items: list[str],
    shop: dict[int, float],
    dur: list[list[float]],
    dist: list[list[float]],
    groceries: float,
) -> Plan:
    stops = []
    t = 0.0
    km = 0.0
    drive = 0.0
    prev = 0
    for i in order:
        leg = dur[prev][i + 1]
        t += leg
        drive += leg
        km += dist[prev][i + 1]
        arrive = p.depart + timedelta(minutes=t)
        t += shop[i]
        store = p.stores[i]
        offers = tuple(store.offers[items[k]] for k in range(len(items)) if choice[k] == i)
        stops.append(Stop(store, arrive, p.depart + timedelta(minutes=t), offers))
        prev = i + 1
    drive += dur[prev][0]
    km += dist[prev][0]
    t += dur[prev][0]
    return Plan(
        stops=tuple(stops),
        groceries=groceries,
        fuel=km * p.fuel_lei_per_km,
        km=km,
        drive_min=drive,
        shop_min=sum(shop.values()),
        back=p.depart + timedelta(minutes=t),
    )


def pareto(plans: Sequence[Plan]) -> list[Plan]:
    """Plans no other plan beats on both money and time, cheapest first."""
    front: list[Plan] = []
    best_time = INF
    for plan in sorted(plans, key=lambda x: (x.money, x.minutes)):
        if plan.minutes < best_time - 1e-9:
            front.append(plan)
            best_time = plan.minutes
    return front


def pick_balanced(front: Sequence[Plan], value_of_time: float) -> Plan | None:
    """The plan with the least money + value_of_time x minutes."""
    return min(front, key=lambda x: (x.score(value_of_time), x.minutes), default=None)
