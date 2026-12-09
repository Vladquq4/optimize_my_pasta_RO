"""A routing backend plus a persistent cache, so each pair is routed once.

Points are snapped to a grid (`routing.cache_round_m`, 50 m by default) for the
cache key: a start point moved a few metres, or the same store seen again,
reuses stored times. Store-to-store pairs don't depend on the start point, so
a new start point only needs one new row and one new column.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from datetime import datetime

from bolo.routing.base import Backend, Matrix, Point, snap_key


class Router:
    def __init__(
        self,
        backend: Backend,
        conn: sqlite3.Connection | None = None,
        *,
        round_m: float = 50,
        duration_factor: float = 1.0,
        now: Callable[[], datetime] = datetime.now,
    ) -> None:
        self.backend = backend
        self.conn = conn
        self.round_m = round_m
        self.duration_factor = duration_factor
        self._now = now
        self._memory: dict[tuple[str, str], tuple[float | None, float | None]] = {}
        self.backend_calls = 0

    @property
    def provider(self) -> str:
        return self.backend.name

    def key(self, p: Point) -> str:
        return snap_key(p, self.round_m)

    def matrix(self, origins: Sequence[Point], destinations: Sequence[Point]) -> Matrix:
        """Durations (s, times duration_factor) and distances (m) for every origin/destination."""
        okeys = [self.key(p) for p in origins]
        dkeys = [self.key(p) for p in destinations]
        self._load_cached(set(okeys), set(dkeys))

        # One representative point per key; route only pairs not cached yet.
        o_pts = dict(zip(okeys, origins, strict=True))
        d_pts = dict(zip(dkeys, destinations, strict=True))
        missing = {(a, b) for a in o_pts for b in d_pts if a != b and (a, b) not in self._memory}
        if missing:
            # Rows missing entirely (a new start point) first, against every destination;
            # then whatever is left (the new point as a destination) as a second block.
            # That routes one row and one column, not the whole rectangle.
            full = sorted(a for a in o_pts if all((a, b) in missing for b in d_pts if b != a))
            if full:
                self._fetch(full, sorted(d_pts), o_pts, d_pts)
            missing = {(a, b) for a, b in missing if (a, b) not in self._memory}
            if missing:
                rows = sorted({a for a, _ in missing})
                cols = sorted({b for _, b in missing})
                self._fetch(rows, cols, o_pts, d_pts)

        dur: list[list[float | None]] = []
        dist: list[list[float | None]] = []
        for a in okeys:
            drow, mrow = [], []
            for b in dkeys:
                d, m = (0.0, 0.0) if a == b else self._memory[(a, b)]
                drow.append(None if d is None else d * self.duration_factor)
                mrow.append(m)
            dur.append(drow)
            dist.append(mrow)
        return Matrix(dur, dist)

    def route(self, a: Point, b: Point) -> tuple[float | None, float | None]:
        """(duration_s, distance_m) for one trip."""
        m = self.matrix([a], [b])
        return m.durations_s[0][0], m.distances_m[0][0]

    # ----------------------------------------------------------------- internals

    def _load_cached(self, okeys: set[str], dkeys: set[str]) -> None:
        if self.conn is None or not okeys:
            return
        need = okeys - {a for a, _ in self._memory}
        if not need:
            return
        need_list = sorted(need)
        for i in range(0, len(need_list), 500):
            chunk = need_list[i : i + 500]
            marks = ",".join("?" * len(chunk))
            for r in self.conn.execute(
                f"""SELECT from_key, to_key, duration_s, distance_m FROM route_cache
                    WHERE provider = ? AND from_key IN ({marks})""",
                [self.provider, *chunk],
            ):
                if r[1] in dkeys:
                    self._memory[(r[0], r[1])] = (r[2], r[3])

    def _fetch(
        self,
        rows: list[str],
        cols: list[str],
        o_pts: dict[str, Point],
        d_pts: dict[str, Point],
    ) -> None:
        mo, md = self.backend.max_origins, self.backend.max_destinations
        stamp = self._now().isoformat(timespec="seconds")
        for i in range(0, len(rows), mo):
            r_chunk = rows[i : i + mo]
            for j in range(0, len(cols), md):
                c_chunk = cols[j : j + md]
                result = self.backend.table(
                    [o_pts[k] for k in r_chunk], [d_pts[k] for k in c_chunk]
                )
                self.backend_calls += 1
                fresh = []
                for ri, a in enumerate(r_chunk):
                    for ci, b in enumerate(c_chunk):
                        value = (result.durations_s[ri][ci], result.distances_m[ri][ci])
                        if a == b:
                            value = (0.0, 0.0)
                        self._memory[(a, b)] = value
                        fresh.append((self.provider, a, b, value[0], value[1], stamp))
                if self.conn is not None:
                    self.conn.executemany(
                        """INSERT OR REPLACE INTO route_cache
                           (provider, from_key, to_key, duration_s, distance_m, fetched_at)
                           VALUES (?,?,?,?,?,?)""",
                        fresh,
                    )
                    self.conn.commit()
