"""`bolo route check`: routed times from the start point vs the seed stores' measured times."""

from __future__ import annotations

from dataclasses import dataclass

from bolo.config import AppConfig, GeoPoint
from bolo.routing.base import Point
from bolo.routing.router import Router


@dataclass(frozen=True)
class SeedCheck:
    name: str
    expected_min: float
    expected_km: float
    routed_min: float | None
    routed_km: float | None

    @property
    def error(self) -> float | None:
        """Relative error of the duration; None when unroutable."""
        if self.routed_min is None or self.expected_min == 0:
            return None
        return self.routed_min / self.expected_min - 1


def check_seeds(cfg: AppConfig, router: Router, start: GeoPoint) -> list[SeedCheck]:
    seeds = cfg.seed_stores
    if not seeds:
        return []
    m = router.matrix([Point(start.lat, start.lon)], [Point(s.lat, s.lon) for s in seeds])
    out = []
    for j, s in enumerate(seeds):
        d, km = m.durations_s[0][j], m.distances_m[0][j]
        out.append(
            SeedCheck(
                s.name,
                s.drive_min,
                s.drive_km,
                None if d is None else d / 60,
                None if km is None else km / 1000,
            )
        )
    return out


def format_checks(checks: list[SeedCheck], tolerance: float, provider: str) -> tuple[str, bool]:
    lines = [
        f"Routed with {provider}; tolerance ±{tolerance:.0%} on drive time.",
        f"{'store':22} {'measured':>15} {'routed':>15} {'time diff':>9}",
    ]
    ok = True
    for c in checks:
        routed = (
            "no route" if c.routed_min is None else f"{c.routed_min:4.1f} min {c.routed_km:4.2f} km"
        )
        err = c.error
        good = err is not None and abs(err) <= tolerance
        ok &= good
        lines.append(
            f"{c.name[:22]:22} {c.expected_min:4.1f} min {c.expected_km:4.2f} km {routed:>15} "
            f"{'' if err is None else f'{err:+.0%}':>9} {'ok' if good else 'OUT'}"
        )
    errs = [abs(c.error) for c in checks if c.error is not None]
    if errs:
        lines.append(f"Mean absolute difference: {sum(errs) / len(errs):.0%}")
    lines.append("PASS: every store within tolerance." if ok else "FAIL: some stores are out.")
    return "\n".join(lines), ok
