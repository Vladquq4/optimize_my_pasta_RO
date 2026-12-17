"""`bolo gui`: the planner as a local web page (map, the three answers, Pareto front).

Serves app.html on 127.0.0.1 only. Every request opens its own database
connection; the last search is kept so the MILP check can run on it.
"""

from __future__ import annotations

import json
import threading
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

from bolo.config import AppConfig, GeoPoint, Recipe
from bolo.db import connect, db_path
from bolo.optimizer.engine import Plan, Result
from bolo.optimizer.planner import PlanReport, make_plans
from bolo.routing import RoutingError, make_router

PAGE = Path(__file__).with_name("app.html")


def _plan_json(plan: Plan, labels: dict[str, str]) -> dict:
    return {
        "money": plan.money,
        "groceries": plan.groceries,
        "fuel": plan.fuel,
        "km": plan.km,
        "drive_min": plan.drive_min,
        "shop_min": plan.shop_min,
        "minutes": plan.minutes,
        "back": plan.back.strftime("%H:%M"),
        "stops": [
            {
                "id": s.store.id,
                "name": s.store.name,
                "chain": s.store.chain_id,
                "format": s.store.format,
                "lat": s.store.lat,
                "lon": s.store.lon,
                "arrive": s.arrive.strftime("%H:%M"),
                "leave": s.leave.strftime("%H:%M"),
                "groceries": s.groceries,
                "offers": [
                    {
                        "item": o.item_id,
                        "label": labels.get(o.item_id, o.item_id),
                        "cost": o.cost,
                        "product": o.describe(),
                        "promo": o.promo,
                    }
                    for o in s.offers
                ],
            }
            for s in plan.stops
        ],
    }


def result_json(result: Result, report: PlanReport, recipe: Recipe) -> dict:
    labels = {i.id: i.label for i in recipe.items}
    front = result.front

    def index(plan: Plan | None) -> int | None:
        return next((k for k, p in enumerate(front) if p is plan), None)

    p = report.problem
    return {
        "front": [_plan_json(x, labels) for x in front],
        "cheapest": index(result.cheapest),
        "fastest": index(result.fastest),
        "balanced": index(result.balanced),
        "missing": [labels.get(m, m) for m in result.missing],
        "candidates": [
            {"id": s.id, "name": s.name, "chain": s.chain_id, "lat": s.lat, "lon": s.lon}
            for s in (p.stores if p else [])
        ],
        "stats": {
            "stores_in_radius": report.stores_in_radius,
            "stores_with_prices": report.stores_with_prices,
            "candidates": report.candidates,
            "sets_screened": result.subsets_tried,
            "plans_evaluated": result.plans_feasible,
            "fuel_price": report.fuel_price,
            "fuel_source": report.fuel_source,
            "unknown_hours": len(report.unknown_hours),
            "seconds": report.seconds.get("total", 0.0),
        },
    }


def data_status(conn, cfg: AppConfig) -> dict:
    stores = conn.execute("SELECT id, chain_id, name, lat, lon, format FROM stores").fetchall()
    enabled = {c.id for c in cfg.enabled_chains}
    totals = conn.execute(
        """SELECT (SELECT COUNT(*) FROM price_snapshots),
                  (SELECT COUNT(DISTINCT substr(fetched_at,1,10)) FROM price_snapshots),
                  (SELECT MAX(started_at) FROM collect_runs WHERE status IN ('ok','partial'))"""
    ).fetchone()
    return {
        "stores": [
            {"id": r[0], "chain": r[1], "name": r[2], "lat": r[3], "lon": r[4], "format": r[5]}
            for r in stores
            if r[1] in enabled
        ],
        "snapshots": totals[0],
        "days": totals[1],
        "last_run": totals[2],
    }


def road_geometry(cfg: AppConfig, points: list[list[float]]) -> list[list[float]] | None:
    """The driven road line through the points, from the OSRM router if it is running."""
    if cfg.routing.provider != "osrm" or len(points) < 2:
        return None
    coords = ";".join(f"{lon},{lat}" for lat, lon in points)
    try:
        r = httpx.get(
            f"{cfg.routing.osrm_url}/route/v1/driving/{coords}",
            params={"overview": "full", "geometries": "geojson"},
            timeout=3,
        )
        r.raise_for_status()
        line = r.json()["routes"][0]["geometry"]["coordinates"]
    except (httpx.HTTPError, KeyError, IndexError, ValueError):
        return None
    return [[lat, lon] for lon, lat in line]


def make_handler(cfg: AppConfig, recipe: Recipe):
    lock = threading.Lock()
    last: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args) -> None:
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: dict, status: int = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json")

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/init":
                conn = connect(db_path(cfg))
                try:
                    status = data_status(conn, cfg)
                finally:
                    conn.close()
                self._json(
                    {
                        "start": {
                            "lat": cfg.start.lat,
                            "lon": cfg.start.lon,
                            "label": cfg.start.label,
                        },
                        "recipe": recipe.label,
                        "items": [{"id": i.id, "label": i.label} for i in recipe.items],
                        "pantry": list(cfg.plan.pantry),
                        "vot": cfg.value_of_time_lei_per_min,
                        "max_stops": cfg.search.max_stops,
                        "radius_km": cfg.search.radius_km,
                        "provider": cfg.routing.provider,
                        "chains": {c.id: c.name for c in cfg.enabled_chains},
                        "now": datetime.now().strftime("%Y-%m-%dT%H:%M"),
                        **status,
                    }
                )
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_POST(self) -> None:
            try:
                body = self._body()
                if self.path == "/api/plan":
                    self._json(self._plan(body))
                elif self.path == "/api/milp":
                    self._json(self._milp())
                elif self.path == "/api/geometry":
                    self._json({"line": road_geometry(cfg, body.get("points") or [])})
                else:
                    self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
            except Exception as exc:  # shown in the page, never a dead request
                self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.BAD_REQUEST)

        def _plan(self, body: dict) -> dict:
            at = GeoPoint(lat=float(body["lat"]), lon=float(body["lon"]))
            depart = datetime.fromisoformat(body["when"]) if body.get("when") else datetime.now()
            known = {i.id for i in recipe.items}
            skip = [s for s in body.get("skip") or [] if s in known]
            warning = None
            conn = connect(db_path(cfg))
            try:
                for provider in (body.get("provider") or None, "estimate"):
                    try:
                        router = make_router(cfg, conn, provider)
                        result, report = make_plans(
                            conn, cfg, recipe, router, at=at, depart=depart,
                            value_of_time=float(body.get("vot", cfg.value_of_time_lei_per_min)),
                            max_stops=int(body.get("max_stops") or cfg.search.max_stops),
                            radius_km=float(body.get("radius_km") or cfg.search.radius_km),
                            skip=skip,
                        )  # fmt: skip
                        break
                    except RoutingError as exc:
                        if provider == "estimate":
                            raise
                        warning = (
                            f"The router is not reachable ({exc}). Drive times for new "
                            "points are estimated from straight-line distance. Start Docker "
                            "Desktop for real road times."
                        )
            finally:
                conn.close()
            with lock:
                last["result"], last["report"] = result, report
            out = result_json(result, report, recipe)
            out["warning"] = warning
            out["depart"] = depart.strftime("%a %d %b %Y, %H:%M")
            if report.stores_in_radius == 0:
                out["error"] = (
                    "No stores with collected prices around this point. Prices are collected "
                    "around the configured start point; pick a point inside that area."
                )
            return out

        def _milp(self) -> dict:
            from bolo.optimizer.milp import verify

            with lock:
                result, report = last.get("result"), last.get("report")
            if result is None or result.cheapest is None:
                return {"error": "Plan a trip first."}
            size, checks = verify(report.problem, result.cheapest, result.fastest, result.balanced)
            return {
                "variables": size.variables,
                "binaries": size.binaries,
                "constraints": size.constraints,
                "search_seconds": report.seconds.get("total", 0.0),
                "checks": [
                    {
                        "name": c.name,
                        "measure": c.measure,
                        "search": c.search,
                        "milp": c.milp,
                        "seconds": c.seconds,
                        "agrees": c.agrees,
                    }
                    for c in checks
                ],
            }

    return Handler


def serve(cfg: AppConfig, recipe: Recipe, port: int = 8766, open_browser: bool = True) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(cfg, recipe))
    url = f"http://127.0.0.1:{port}"
    print(f"bolo GUI at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
