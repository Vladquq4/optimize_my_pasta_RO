import json
from pathlib import Path

import httpx
import pytest

from bolo.config import PROJECT_ROOT, GeoPoint, SeedStore, load_config
from bolo.db import connect
from bolo.geo import haversine_m, offset
from bolo.routing import make_router
from bolo.routing.backends import EstimateBackend, OrsBackend, OsrmBackend
from bolo.routing.base import Matrix, Point, RoutingError, snap_key
from bolo.routing.check import check_seeds, format_checks
from bolo.routing.router import Router

CENTRE = Point(45.75372, 21.22571)


def _p(north: float, east: float) -> Point:
    return Point(*offset(CENTRE.lat, CENTRE.lon, north, east))


class CountingBackend:
    """Duration = metres / 10, distance = metres; records each table call."""

    name = "fake"
    max_origins = 2
    max_destinations = 3

    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def table(self, origins, destinations) -> Matrix:
        assert len(origins) <= self.max_origins and len(destinations) <= self.max_destinations
        self.calls.append((len(origins), len(destinations)))
        dist = [[haversine_m(o.lat, o.lon, d.lat, d.lon) for d in destinations] for o in origins]
        return Matrix([[m / 10 for m in row] for row in dist], dist)


# ------------------------------------------------------------------- snapping


def test_snap_key_groups_nearby_points() -> None:
    assert snap_key(CENTRE, 50) == snap_key(_p(10, 10), 50)
    assert snap_key(CENTRE, 50) != snap_key(_p(200, 0), 50)


# ---------------------------------------------------------------------- cache


def test_matrix_chunks_and_values() -> None:
    backend = CountingBackend()
    router = Router(backend)
    pts = [_p(i * 500, 0) for i in range(5)]
    m = router.matrix(pts, pts)
    assert all(m.durations_s[i][i] == 0 for i in range(5))
    assert m.distances_m[0][2] == pytest.approx(1000, rel=0.01)
    assert m.durations_s[0][2] == pytest.approx(100, rel=0.01)
    assert len(backend.calls) == 3 * 2  # 5 origins in chunks of 2, 5 destinations in chunks of 3


def test_cache_persists_and_new_start_needs_one_row(tmp_path: Path) -> None:
    conn = connect(tmp_path / "r.db")
    stores = [_p(0, i * 400) for i in range(1, 4)]
    first = Router(CountingBackend(), conn)
    first.matrix([CENTRE, *stores], [CENTRE, *stores])

    again = Router(CountingBackend(), conn)  # a fresh process: memory empty, DB warm
    again.matrix([_p(5, 5), *stores], [_p(5, 5), *stores])  # start moved 7 m: same key
    assert again.backend.calls == []

    moved = Router(CountingBackend(), conn)
    new_start = _p(1000, 0)
    moved.matrix([new_start, *stores], [new_start, *stores])
    routed = sum(o * d for o, d in moved.backend.calls)
    assert routed <= 2 * 3 * 2  # only pairs involving the new start, not the store-store block


def test_duration_factor_applies_on_read(tmp_path: Path) -> None:
    conn = connect(tmp_path / "r.db")
    Router(CountingBackend(), conn).matrix([CENTRE], [_p(1000, 0)])
    slow = Router(CountingBackend(), conn, duration_factor=1.5)
    d, m = slow.route(CENTRE, _p(1000, 0))
    assert d == pytest.approx(150, rel=0.01) and m == pytest.approx(1000, rel=0.01)


def test_unroutable_pair_is_none() -> None:
    class Island(CountingBackend):
        def table(self, origins, destinations):
            return Matrix([[None] * len(destinations)] * len(origins),
                          [[None] * len(destinations)] * len(origins))  # fmt: skip

    assert Router(Island()).route(CENTRE, _p(500, 0)) == (None, None)


# ------------------------------------------------------------------- backends


def test_estimate_backend() -> None:
    m = EstimateBackend(detour=1.5, speed_kmh=36).table([CENTRE], [_p(1000, 0)])
    assert m.distances_m[0][0] == pytest.approx(1500, rel=0.01)
    assert m.durations_s[0][0] == pytest.approx(150, rel=0.01)


def test_osrm_request_and_response() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(
            200, json={"code": "Ok", "durations": [[60.0, 120.0]], "distances": [[500, 900]]}
        )

    osrm = OsrmBackend("http://osrm:5000/", transport=httpx.MockTransport(handler))
    m = osrm.table([CENTRE], [_p(500, 0), _p(900, 0)])
    assert m.durations_s == [[60.0, 120.0]] and m.distances_m == [[500, 900]]
    assert "/table/v1/driving/21.225710,45.753720;" in seen["url"]
    assert "sources=0" in seen["url"] and "destinations=1%3B2" in seen["url"]


def test_osrm_errors() -> None:
    def down(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(RoutingError, match="not reachable"):
        OsrmBackend("http://osrm:5000", transport=httpx.MockTransport(down)).table(
            [CENTRE], [CENTRE]
        )

    def bad(request):
        return httpx.Response(400, json={"code": "InvalidQuery", "message": "nope"})

    with pytest.raises(RoutingError, match="nope"):
        OsrmBackend("http://osrm:5000", transport=httpx.MockTransport(bad)).table(
            [CENTRE], [CENTRE]
        )


def test_ors_request_and_response() -> None:
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"durations": [[61.0]], "distances": [[480.0]]})

    ors = OrsBackend("k3y", transport=httpx.MockTransport(handler), min_interval_s=0)
    m = ors.table([CENTRE], [_p(500, 0)])
    assert m.durations_s == [[61.0]]
    assert seen["auth"] == "k3y"
    assert seen["body"]["sources"] == [0] and seen["body"]["destinations"] == [1]
    assert seen["body"]["locations"][0] == [CENTRE.lon, CENTRE.lat]


def test_ors_needs_key() -> None:
    with pytest.raises(RoutingError, match="BOLO_ORS_API_KEY"):
        OrsBackend("")


# ---------------------------------------------------------------- seed check


def test_seed_check() -> None:
    cfg = load_config(PROJECT_ROOT / "config.yaml")
    near = _p(0, 1000)
    far = _p(0, 3000)
    seeds = (
        SeedStore(chain="lidl", name="Near", address="x", lat=near.lat, lon=near.lon,
                  drive_km=1.35, drive_min=1.35 * 60 / 28),
        SeedStore(chain="lidl", name="Far", address="x", lat=far.lat, lon=far.lon,
                  drive_km=4, drive_min=2.0),
    )  # fmt: skip
    cfg = cfg.model_copy(update={"seed_stores": seeds})
    start = GeoPoint(lat=CENTRE.lat, lon=CENTRE.lon)
    checks = check_seeds(cfg, make_router(cfg, None, "estimate"), start)
    assert checks[0].error == pytest.approx(0, abs=0.02)
    assert checks[1].error > 0.2
    text, ok = format_checks(checks, 0.2, "estimate")
    assert not ok and "OUT" in text
