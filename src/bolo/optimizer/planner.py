"""From the database and the router to the three answers (`bolo plan`)."""

from __future__ import annotations

import sqlite3
import statistics
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from bolo.config import AppConfig, GeoPoint, Recipe
from bolo.geo import haversine_m
from bolo.hours import HolidayCalendar
from bolo.optimizer.engine import Candidate, Overhead, Problem, Result, prune, solve
from bolo.optimizer.prices import PriceStats, load_matches, load_rows, store_offers
from bolo.routing import Point, Router
from bolo.stores import stores_near


@dataclass
class PlanReport:
    """Everything `bolo plan` shows besides the plans themselves."""

    stores_in_radius: int = 0
    stores_with_prices: int = 0
    candidates: int = 0
    fuel_price: float = 0.0
    fuel_source: str = ""
    price_stats: PriceStats = field(default_factory=PriceStats)
    skipped_items: list[str] = field(default_factory=list)
    unknown_hours: list[str] = field(default_factory=list)
    seconds: dict[str, float] = field(default_factory=dict)
    problem: Problem | None = None  # what went into the search, for the MILP check and the GUI


def local_fuel_price(
    conn: sqlite3.Connection, cfg: AppConfig, at: GeoPoint, now: datetime
) -> tuple[float, str]:
    """Median of the latest prices at stations within plan.fuel_radius_km, else the fallback."""
    since = (now - timedelta(days=cfg.plan.fuel_max_age_days)).isoformat(timespec="seconds")
    rows = conn.execute(
        """SELECT g.lat, g.lon, fp.price FROM fuel_prices fp
           JOIN gas_stations g ON g.id = fp.station_id
           JOIN (SELECT station_id, MAX(updated_at) AS u FROM fuel_prices GROUP BY station_id)
             last ON last.station_id = fp.station_id AND last.u = fp.updated_at
           WHERE fp.fetched_at >= ?""",
        (since,),
    ).fetchall()
    radius = cfg.plan.fuel_radius_km * 1000
    prices = [r[2] for r in rows if haversine_m(at.lat, at.lon, r[0], r[1]) <= radius]
    if prices:
        return statistics.median(prices), f"median of {len(prices)} nearby stations"
    return cfg.car.fallback_fuel_price_lei_per_l, "fallback from config"


def build_candidates(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    recipe: Recipe,
    at: GeoPoint,
    radius_km: float,
    skip: Iterable[str],
    now: datetime,
    report: PlanReport,
) -> list[Candidate]:
    infos = stores_near(conn, cfg, at, radius_km)
    report.stores_in_radius = len(infos)
    rows = load_rows(
        conn, [s.id for s in infos], now, cfg.search.stale_after_days, report.price_stats
    )
    offers = store_offers(recipe, load_matches(conn, recipe), rows, skip)
    out = []
    for s in infos:
        if not offers.get(s.id):
            continue
        if s.hours is None:
            report.unknown_hours.append(s.name)
        out.append(Candidate(s.id, s.chain_id, s.name, s.format, s.lat, s.lon, s.hours,
                             offers[s.id]))  # fmt: skip
    report.stores_with_prices = len(out)
    return out


def make_plans(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    recipe: Recipe,
    router: Router,
    *,
    at: GeoPoint,
    depart: datetime,
    value_of_time: float | None = None,
    max_stops: int | None = None,
    radius_km: float | None = None,
    skip: Iterable[str] = (),
    now: datetime | None = None,
) -> tuple[Result, PlanReport]:
    t0 = time.perf_counter()
    now = now or datetime.now()
    report = PlanReport()
    skip = sorted(set(skip) | set(cfg.plan.pantry))
    report.skipped_items = skip
    items = tuple(i.id for i in recipe.items if i.id not in skip)
    calendar = HolidayCalendar(cfg.opening_hours.special_days)
    overheads = {
        f.value: Overhead(o.park_min, o.base_min, o.per_item_min)
        for f, o in cfg.store_formats.items()
    }

    stores = build_candidates(
        conn, cfg, recipe, at, radius_km or cfg.search.radius_km, skip, now, report
    )
    report.seconds["prices"] = time.perf_counter() - t0

    start = Point(at.lat, at.lon)
    row = router.matrix([start], [Point(s.lat, s.lon) for s in stores]).durations_s[0]
    keep = prune(stores, row, overheads, depart, calendar)
    if len(keep) > cfg.plan.max_candidates:
        keep = sorted(keep, key=lambda i: row[i])[: cfg.plan.max_candidates]
    stores = [stores[i] for i in keep]
    report.candidates = len(stores)
    report.seconds["prune"] = time.perf_counter() - t0

    pts = [start, *(Point(s.lat, s.lon) for s in stores)]
    m = router.matrix(pts, pts)
    report.seconds["routing"] = time.perf_counter() - t0

    fuel, source = local_fuel_price(conn, cfg, at, now)
    report.fuel_price, report.fuel_source = fuel, source
    problem = Problem(
        items=items,
        stores=stores,
        durations_s=m.durations_s,
        distances_m=m.distances_m,
        depart=depart,
        overheads=overheads,
        fuel_lei_per_km=fuel * cfg.car.consumption_l_per_100km / 100,
        value_of_time=cfg.value_of_time_lei_per_min if value_of_time is None else value_of_time,
        max_stops=max_stops or cfg.search.max_stops,
        calendar=calendar,
    )
    report.problem = problem
    result = solve(problem)
    report.seconds["total"] = time.perf_counter() - t0
    return result, report
