"""The routing interface: driving-time and distance matrices between points."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from bolo.geo import EARTH_RADIUS_M


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float


@dataclass(frozen=True)
class Matrix:
    """durations_s[i][j], distances_m[i][j] from origins[i] to destinations[j]; None = no route."""

    durations_s: list[list[float | None]]
    distances_m: list[list[float | None]]


class RoutingError(RuntimeError):
    pass


class Backend(Protocol):
    """A routing engine. `table` may assume the request fits its own size limits."""

    name: str
    max_origins: int
    max_destinations: int

    def table(self, origins: Sequence[Point], destinations: Sequence[Point]) -> Matrix: ...


def snap_key(p: Point, round_m: float) -> str:
    """The point snapped to a grid of round_m metres, as a cache key."""
    step_lat = math.degrees(round_m / EARTH_RADIUS_M)
    i = round(p.lat / step_lat)
    step_lon = math.degrees(round_m / (EARTH_RADIUS_M * math.cos(math.radians(i * step_lat))))
    j = round(p.lon / step_lon)
    return f"{i}:{j}@{round_m:g}"
