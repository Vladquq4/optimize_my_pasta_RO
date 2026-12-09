"""Routing engines: OSRM (self-hosted), OpenRouteService (hosted), and an offline estimate."""

from __future__ import annotations

import time
from collections.abc import Sequence

import httpx

from bolo.geo import haversine_m
from bolo.routing.base import Matrix, Point, RoutingError
from bolo.sources.http import USER_AGENT


class OsrmBackend:
    """OSRM's /table service. Run your own with `bolo osrm setup` (Docker)."""

    name = "osrm"
    # The container runs with --max-table-size 1000; stay well below it.
    max_origins = 100
    max_destinations = 100

    def __init__(self, url: str, *, timeout_s: float = 30, transport=None) -> None:
        self.url = url.rstrip("/")
        self._client = httpx.Client(
            timeout=timeout_s, headers={"User-Agent": USER_AGENT}, transport=transport
        )

    def table(self, origins: Sequence[Point], destinations: Sequence[Point]) -> Matrix:
        points = [*origins, *destinations]
        coords = ";".join(f"{p.lon:.6f},{p.lat:.6f}" for p in points)
        n = len(origins)
        params = {
            "sources": ";".join(str(i) for i in range(n)),
            "destinations": ";".join(str(i) for i in range(n, len(points))),
            "annotations": "duration,distance",
        }
        try:
            r = self._client.get(f"{self.url}/table/v1/driving/{coords}", params=params)
        except httpx.TransportError as exc:
            raise RoutingError(
                f"OSRM at {self.url} is not reachable ({exc.__class__.__name__}). "
                "Is Docker running? Check with: uv run bolo osrm status"
            ) from exc
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or data.get("code") != "Ok":
            raise RoutingError(f"OSRM error {r.status_code}: {data.get('message', r.text[:200])}")
        return Matrix(data["durations"], data["distances"])


class OrsBackend:
    """OpenRouteService's matrix API (free key: 500 requests a day, 40 a minute)."""

    name = "ors"
    max_origins = 50  # free plan: origins x destinations <= 3500
    max_destinations = 70

    def __init__(
        self,
        api_key: str,
        url: str = "https://api.openrouteservice.org",
        *,
        timeout_s: float = 60,
        min_interval_s: float = 1.6,
        transport=None,
    ) -> None:
        if not api_key:
            raise RoutingError("OpenRouteService needs a key: set BOLO_ORS_API_KEY in .env")
        self.url = url.rstrip("/")
        self._min_interval = min_interval_s
        self._last = 0.0
        self._client = httpx.Client(
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT, "Authorization": api_key},
            transport=transport,
        )

    def table(self, origins: Sequence[Point], destinations: Sequence[Point]) -> Matrix:
        points = [*origins, *destinations]
        n = len(origins)
        body = {
            "locations": [[p.lon, p.lat] for p in points],
            "sources": list(range(n)),
            "destinations": list(range(n, len(points))),
            "metrics": ["duration", "distance"],
            "units": "m",
        }
        for attempt in range(4):
            wait = self._min_interval - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                r = self._client.post(f"{self.url}/v2/matrix/driving-car", json=body)
            except httpx.TransportError as exc:
                raise RoutingError(f"OpenRouteService not reachable: {exc}") from exc
            if r.status_code == 429 and attempt < 3:
                time.sleep(15 * (attempt + 1))
                continue
            break
        if r.status_code != 200:
            raise RoutingError(f"OpenRouteService error {r.status_code}: {r.text[:200]}")
        data = r.json()
        return Matrix(data["durations"], data["distances"])


class EstimateBackend:
    """Straight line x detour factor at an average city speed. Offline; for tests and fallback."""

    name = "estimate"
    max_origins = 10_000
    max_destinations = 10_000

    def __init__(self, detour: float = 1.35, speed_kmh: float = 28.0) -> None:
        self.detour = detour
        self.speed_ms = speed_kmh / 3.6

    def table(self, origins: Sequence[Point], destinations: Sequence[Point]) -> Matrix:
        dist = [
            [haversine_m(o.lat, o.lon, d.lat, d.lon) * self.detour for d in destinations]
            for o in origins
        ]
        return Matrix([[m / self.speed_ms for m in row] for row in dist], dist)
