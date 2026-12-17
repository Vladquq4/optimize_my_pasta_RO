"""The same problem as a mixed-integer linear program, solved with HiGHS.

`engine.solve` is the fast exact search the app uses. This module states the
problem as a MILP (a Traveling Purchaser Problem with time windows and two
objectives) and solves it with a general solver, to check the search and to
show the model. Nodes: 0 = start, 1..n = stores. Times in minutes, money in lei.

Variables
  y[s]    1 if store s is visited
  x[i,s]  1 if item i is bought at store s (only where s sells i)
  z[u,v]  1 if the car drives from node u straight to node v
  w[s,k]  1 if store s is visited in its k-th opening span
  a[s]    arrival time at store s (minutes after departure)
  q[s]    position of store s in the tour (Miller-Tucker-Zemlin)

  money = sum c[i,s] x[i,s] + fuel_per_km * sum km[u,v] z[u,v]
  time  = sum t[u,v] z[u,v] + sum_s (fixed[s] y[s] + per_item[s] sum_i x[i,s])

Constraints
  sum_s x[i,s] = 1                       every item bought once
  x[i,s] <= y[s] <= sum_i x[i,s]         only at visited stores; no empty visits
  sum_v z[u,v] = sum_v z[v,u] = y[u]     one way in, one way out of a visited store
  sum_v z[0,v] = sum_v z[v,0] = 1        leave from and come back to the start
  sum_s y[s] <= K                        at most K stores
  q[v] >= q[u] + 1 - K (1 - z[u,v])      no subtours (MTZ)
  a[v] = a[u] + stay[u] + t[u,v]         if z[u,v] = 1 (two big-M rows; no waiting)
  sum_k w[s,k] = y[s];  open[s,k] <= a[s];  a[s] + stay[s] <= close[s,k]  if w[s,k] = 1

Objectives: Cheapest = min money; Fastest = min time; Balanced = min money +
value_of_time x time. The Pareto front comes from the epsilon-constraint method:
min money subject to time <= eps, eps lowered past each point found.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import lil_matrix

from bolo.optimizer.engine import WINDOW_MIN, Problem, _without_unreachable, open_spans

STEP = 1e-3  # minutes: how far below a point the next epsilon-constraint goes


@dataclass(frozen=True)
class MilpPlan:
    money: float
    minutes: float
    stores: tuple[str, ...]  # store ids in visiting order
    buy: dict[str, str]  # item -> store id


@dataclass(frozen=True)
class MilpSize:
    variables: int
    binaries: int
    constraints: int


class Model:
    """The MILP for one Problem; `optimize` solves it for any objective weights."""

    def __init__(self, p: Problem) -> None:
        p = _without_unreachable(p)
        self.p = p
        n = self.n = len(p.stores)
        sold = {item for s in p.stores for item in s.offers}
        self.items = [i for i in p.items if i in sold]
        self.missing = [i for i in p.items if i not in sold]
        K = self.K = min(p.max_stops, n)
        dur = [[math.inf if v is None else v / 60 for v in row] for row in p.durations_s]
        km = [[math.inf if v is None else v / 1000 for v in row] for row in p.distances_m]
        oh = [p.overheads[s.format] for s in p.stores]

        # ---- variable layout
        names: list[tuple] = []

        def var(*key) -> int:
            names.append(key)
            return len(names) - 1

        self.y = [var("y", s) for s in range(n)]
        self.x = {
            (i, s): var("x", i, s)
            for i, item in enumerate(self.items)
            for s in range(n)
            if item in p.stores[s].offers
        }
        self.z = {
            (u, v): var("z", u, v)
            for u in range(n + 1)
            for v in range(n + 1)
            if u != v and math.isfinite(dur[u][v]) and math.isfinite(km[u][v])
        }
        spans = []
        for s in range(n):
            sp = [
                (max(a, 0.0), min(e, WINDOW_MIN + 24 * 60))
                for a, e in open_spans(p.stores[s].hours, p.depart, p.calendar)
                if e > 0
            ]
            spans.append(sp)
        self.w = {(s, k): var("w", s, k) for s in range(n) for k in range(len(spans[s]))}
        self.a = [var("a", s) for s in range(n)]
        self.q = [var("q", s) for s in range(n)]
        nv = len(names)
        binary = np.zeros(nv)
        for idx, key in enumerate(names):
            binary[idx] = key[0] in ("y", "x", "z", "w")
        lo, hi = np.zeros(nv), np.ones(nv)
        horizon = WINDOW_MIN + 24 * 60
        big = 2 * horizon + sum(o.minutes(len(self.items)) for o in oh) + 1
        for s in range(n):
            hi[self.a[s]] = horizon
            lo[self.q[s]], hi[self.q[s]] = 0, K

        # ---- objective pieces
        self.money = np.zeros(nv)
        self.time = np.zeros(nv)
        for (i, s), j in self.x.items():
            self.money[j] = p.stores[s].offers[self.items[i]].cost
            self.time[j] = oh[s].per_item_min
        for (u, v), j in self.z.items():
            self.money[j] = km[u][v] * p.fuel_lei_per_km
            self.time[j] = dur[u][v]
        for s in range(n):
            self.time[self.y[s]] = oh[s].park_min + oh[s].base_min

        # ---- constraints, one row at a time
        rows: list[tuple[dict[int, float], float, float]] = []

        def row(coefs: dict[int, float], lb: float, ub: float) -> None:
            rows.append((coefs, lb, ub))

        def stay(s: int, sign: float = 1.0) -> dict[int, float]:
            """Coefficients of the time spent in store s."""
            c = {self.y[s]: sign * (oh[s].park_min + oh[s].base_min)}
            for (_i, t), j in self.x.items():
                if t == s:
                    c[j] = sign * oh[s].per_item_min
            return c

        for i in range(len(self.items)):
            row({j: 1 for (ii, _), j in self.x.items() if ii == i}, 1, 1)
        for (_, s), j in self.x.items():
            row({j: 1, self.y[s]: -1}, -np.inf, 0)
        for s in range(n):
            c = {j: -1.0 for (_, t), j in self.x.items() if t == s}
            c[self.y[s]] = 1
            row(c, -np.inf, 0)
        for u in range(n + 1):
            out = {j: 1.0 for (a, _), j in self.z.items() if a == u}
            inn = {j: 1.0 for (_, b), j in self.z.items() if b == u}
            if u == 0:
                row(out, 1, 1)
                row(inn, 1, 1)
            else:
                row({**out, self.y[u - 1]: -1}, 0, 0)
                row({**inn, self.y[u - 1]: -1}, 0, 0)
        row({self.y[s]: 1 for s in range(n)}, -np.inf, K)
        for (u, v), j in self.z.items():
            if u == 0 or v == 0:
                continue
            # q[v] - q[u] - K z >= 1 - K
            row({self.q[v - 1]: 1, self.q[u - 1]: -1, j: -K}, 1 - K, np.inf)
        for (u, v), j in self.z.items():
            if v == 0:
                continue
            t = dur[u][v]
            # a[v] - a[u] - stay[u] - t z  in  [-(1 - z) big, (1 - z) big]  (as two rows)
            base = {self.a[v - 1]: 1.0}
            if u > 0:
                base[self.a[u - 1]] = -1.0
                for k, c in stay(u - 1, -1.0).items():
                    base[k] = base.get(k, 0.0) + c
            lower = dict(base)
            lower[j] = lower.get(j, 0.0) - t - big
            row(lower, -big, np.inf)  # a[v] >= ... - big (1 - z)
            upper = dict(base)
            upper[j] = upper.get(j, 0.0) - t + big
            row(upper, -np.inf, big)  # a[v] <= ... + big (1 - z)
        for s in range(n):
            row({**{self.w[s, k]: 1 for k in range(len(spans[s]))}, self.y[s]: -1}, 0, 0)
            for k, (o, c) in enumerate(spans[s]):
                j = self.w[s, k]
                # a[s] >= o - big (1 - w)
                row({self.a[s]: 1, j: -big}, o - big, np.inf)
                # a[s] + stay[s] <= c + big (1 - w)
                row({self.a[s]: 1, **stay(s), j: big}, -np.inf, c + big)

        A = lil_matrix((len(rows), nv))
        lb, ub = np.empty(len(rows)), np.empty(len(rows))
        for r, (coefs, lo_r, hi_r) in enumerate(rows):
            for j, c in coefs.items():
                A[r, j] += c
            lb[r], ub[r] = lo_r, hi_r
        self.A, self.lb, self.ub = A.tocsr(), lb, ub
        self.bounds = Bounds(lo, hi)
        self.integrality = binary
        self.size = MilpSize(nv, int(binary.sum()), len(rows))

    def optimize(
        self,
        w_money: float,
        w_time: float,
        *,
        max_minutes: float | None = None,
        max_money: float | None = None,
        time_limit: float | None = None,
    ) -> MilpPlan | None:
        if not self.items or self.n == 0:
            return None
        cons = [LinearConstraint(self.A, self.lb, self.ub)]
        if max_minutes is not None:
            cons.append(LinearConstraint(self.time[None, :], -np.inf, max_minutes))
        if max_money is not None:
            cons.append(LinearConstraint(self.money[None, :], -np.inf, max_money))
        options = {"mip_rel_gap": 1e-9}
        if time_limit:
            options["time_limit"] = time_limit
        res = milp(
            w_money * self.money + w_time * self.time,
            constraints=cons,
            integrality=self.integrality,
            bounds=self.bounds,
            options=options,
        )
        if res.x is None or res.status not in (0,):
            return None
        return self._plan(res.x)

    def _plan(self, xv: np.ndarray) -> MilpPlan:
        nxt = {u: v for (u, v), j in self.z.items() if xv[j] > 0.5}
        order, node = [], nxt[0]
        while node != 0:
            order.append(self.p.stores[node - 1].id)
            node = nxt[node]
        buy = {self.items[i]: self.p.stores[s].id for (i, s), j in self.x.items() if xv[j] > 0.5}
        return MilpPlan(
            money=float(self.money @ xv),
            minutes=float(self.time @ xv),
            stores=tuple(order),
            buy=buy,
        )

    # ------------------------------------------------------------- the answers

    def cheapest(self) -> MilpPlan | None:
        best = self.optimize(1, 0)
        # Among plans that cheap, the fastest (lexicographic).
        return best and self.optimize(0, 1, max_money=best.money + 1e-6) or best

    def fastest(self) -> MilpPlan | None:
        best = self.optimize(0, 1)
        return best and self.optimize(1, 0, max_minutes=best.minutes + 1e-6) or best

    def balanced(self, value_of_time: float) -> MilpPlan | None:
        return self.optimize(1, value_of_time)

    def front(self, limit: int = 100) -> list[MilpPlan]:
        """The Pareto front by the epsilon-constraint method, cheapest first."""
        out: list[MilpPlan] = []
        eps = None
        while len(out) < limit:
            cheap = self.optimize(1, 0, max_minutes=eps)
            if cheap is None:
                break
            point = self.optimize(0, 1, max_money=cheap.money + 1e-6) or cheap
            out.append(point)
            eps = point.minutes - STEP
        return out


@dataclass(frozen=True)
class Check:
    """One answer from the search next to the MILP's, for `bolo plan --milp` and the GUI."""

    name: str
    measure: str  # what is compared
    search: float
    milp: float | None
    seconds: float

    @property
    def agrees(self) -> bool:
        return self.milp is not None and abs(self.search - self.milp) < 1e-3


def verify(
    p: Problem, cheapest, fastest, balanced, time_limit: float = 120
) -> tuple[MilpSize, list[Check]]:
    """Solve Cheapest, Fastest and Balanced again as MILPs and compare the optimum values."""
    import time

    model = Model(p)
    out = []
    v = p.value_of_time
    for name, measure, plan, weights in (
        ("Cheapest", "lei", cheapest, (1.0, 0.0)),
        ("Fastest", "min", fastest, (0.0, 1.0)),
        ("Balanced", "lei + time", balanced, (1.0, v)),
    ):
        if plan is None:
            continue
        t0 = time.perf_counter()
        got = model.optimize(*weights, time_limit=time_limit)
        secs = time.perf_counter() - t0
        value = {"lei": plan.money, "min": plan.minutes}.get(measure, plan.score(v))
        mv = None
        if got is not None:
            mv = {"lei": got.money, "min": got.minutes}.get(measure, got.money + v * got.minutes)
        out.append(Check(name, measure, value, mv, secs))
    return model.size, out
