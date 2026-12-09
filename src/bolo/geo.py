"""Small geometry helpers on the WGS84 sphere (good enough at city scale)."""

from __future__ import annotations

import math

EARTH_RADIUS_M = 6_371_000.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def offset(lat: float, lon: float, north_m: float, east_m: float) -> tuple[float, float]:
    """The point north_m metres north and east_m metres east of (lat, lon)."""
    dlat = math.degrees(north_m / EARTH_RADIUS_M)
    dlon = math.degrees(east_m / (EARTH_RADIUS_M * math.cos(math.radians(lat))))
    return lat + dlat, lon + dlon


def quadrants(lat: float, lon: float, radius_m: float) -> list[tuple[float, float, float]]:
    """Four circles that together cover the circle (lat, lon, radius_m).

    Centres sit at (+-r/2, +-r/2) with radius r/sqrt(2): each covers one quarter
    of the bounding square, so together they cover the whole original circle.
    The shared edges would be covered only exactly, and the Earth's curvature
    leaves hairline gaps there, so the radius gets a 2% overlap margin.
    """
    half = radius_m / 2
    sub_r = radius_m / math.sqrt(2) * 1.02
    return [(*offset(lat, lon, n * half, e * half), sub_r) for n in (1, -1) for e in (1, -1)]
