"""Driving times: a routing interface, OSRM / OpenRouteService / estimate backends, a cache."""

from __future__ import annotations

import sqlite3

from bolo.config import AppConfig, Settings
from bolo.routing.backends import EstimateBackend, OrsBackend, OsrmBackend
from bolo.routing.base import Backend, Matrix, Point, RoutingError
from bolo.routing.router import Router

__all__ = ["Matrix", "Point", "Router", "RoutingError", "make_backend", "make_router"]


def make_backend(cfg: AppConfig, provider: str | None = None) -> Backend:
    rc = cfg.routing
    provider = provider or rc.provider
    if provider == "osrm":
        return OsrmBackend(rc.osrm_url)
    if provider == "ors":
        return OrsBackend(Settings().ors_api_key or "", rc.ors_url)
    if provider == "estimate":
        return EstimateBackend(rc.estimate_detour, rc.estimate_speed_kmh)
    raise RoutingError(f"unknown routing provider {provider!r}")


def make_router(
    cfg: AppConfig, conn: sqlite3.Connection | None, provider: str | None = None
) -> Router:
    return Router(
        make_backend(cfg, provider),
        conn,
        round_m=cfg.routing.cache_round_m,
        duration_factor=cfg.routing.duration_factor,
    )
