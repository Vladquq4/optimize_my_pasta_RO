from datetime import date, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from bolo import schedule
from bolo.collector import collect, collect_with_retries, status_report
from bolo.config import GeoPoint, load_config
from bolo.db import SCHEMA_VERSION, connect
from bolo.geo import haversine_m, offset, quadrants
from bolo.matching.decisions import Decision, Status
from bolo.sources.http import FetchError, SourceBlockedError
from bolo.sources.monitorul import (
    STORE_CAP,
    GasPrice,
    GasProductType,
    GasResult,
    GasStation,
    Store,
    StorePrice,
    StoresResult,
)

CENTRE = GeoPoint(lat=45.75372, lon=21.22571)
NOW = datetime(2026, 12, 10, 7, 30)

# ------------------------------------------------------------------------- geo


def test_quadrants_cover_the_circle() -> None:
    r = 5000
    circles = quadrants(CENTRE.lat, CENTRE.lon, r)
    assert len(circles) == 4
    # every point of the original circle lies in at least one sub-circle
    for north in range(-5000, 5001, 500):
        for east in range(-5000, 5001, 500):
            if north**2 + east**2 > r**2:
                continue
            lat, lon = offset(CENTRE.lat, CENTRE.lon, north, east)
            assert any(
                haversine_m(lat, lon, c_lat, c_lon) <= c_r + 1 for c_lat, c_lon, c_r in circles
            )


def test_haversine_known_distance() -> None:
    lat, lon = offset(CENTRE.lat, CENTRE.lon, 1000, 0)
    assert haversine_m(CENTRE.lat, CENTRE.lon, lat, lon) == pytest.approx(1000, rel=1e-3)


# -------------------------------------------------------------- fake service


def _store(sid: str, net: str, north_m: float, east_m: float) -> Store:
    lat, lon = offset(CENTRE.lat, CENTRE.lon, north_m, east_m)
    return Store(
        sid, f"Store {sid}", net, "addr", lat, lon, "155243", None, "Supermarket", None, None, None
    )


class FakeClient:
    """PROFI has 80 stores spread around the centre; others have 2. The service
    returns at most 50 stores, nearest to the query point first."""

    def __init__(
        self, price_date: datetime = datetime(2026, 12, 10, 4, 0), fail: set[str] = frozenset()
    ):
        self.price_date = price_date
        self.fail = fail
        self.calls: list[tuple[str, float]] = []
        self.stores: dict[str, list[Store]] = {
            "PROFI": [
                _store(f"p{i}", "PROFI", (i % 9 - 4) * 1000, (i // 9 - 4) * 1000) for i in range(80)
            ],
            "PENNY": [_store("n1", "PENNY", 100, 100), _store("n2", "PENNY", 9000, 0)],
        }

    def stores_near(self, at, ids, *, buffer_m=None, network_ids=()):
        net = network_ids[0]
        self.calls.append((net, buffer_m))
        if net in self.fail:
            raise FetchError(f"{net} down")
        near = [
            s
            for s in self.stores.get(net, [])
            if haversine_m(at.lat, at.lon, s.lat, s.lon) <= buffer_m
        ]
        near.sort(key=lambda s: haversine_m(at.lat, at.lon, s.lat, s.lon))
        near = near[:STORE_CAP]
        prices = tuple(
            StorePrice(
                s.id,
                net,
                pid,
                f"r{pid}",
                f"P{pid}",
                None,
                9.99,
                self.price_date,
                pid == "1",
                "BUC",
                None,
            )
            for s in near
            for pid in ids
        )
        return StoresResult(stores=tuple(near), prices=prices)

    def gas_products(self):
        return [GasProductType("11", "Benzină standard")]

    def gas_near(self, at, ids, *, buffer_m=None):
        st = GasStation(
            "g1",
            "Station",
            "OMV",
            "addr",
            CENTRE.lat,
            CENTRE.lon,
            None,
            datetime(2026, 12, 10, 6, 0),
        )
        return GasResult(stations=(st,), prices=(GasPrice("g1", "OMV", "11", "95", 8.99, 0.5),))


def _approved(*pids: str) -> list[Decision]:
    return [Decision("bolognese", "sugar", "white", p, f"P{p}", Status.APPROVED, "") for p in pids]


@pytest.fixture
def conn(tmp_path: Path):
    c = connect(tmp_path / "test.db")
    yield c
    c.close()


def _run(conn, client, **kw):
    return collect(
        conn,
        load_config(),
        client,
        _approved("1", "2"),
        at=CENTRE,
        label="Test",
        radius_km=5,
        now=lambda: NOW,
        **kw,
    )


# --------------------------------------------------------------------- collect


def test_schema_created(conn) -> None:
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"stores", "price_snapshots", "fuel_prices", "collect_runs", "matches"} <= tables


def test_cap_triggers_split_and_finds_every_store(conn) -> None:
    client = FakeClient()
    stats = _run(conn, client)
    profi = {r[0] for r in conn.execute("SELECT id FROM stores WHERE chain_id='profi'")}
    expected = {
        s.id
        for s in client.stores["PROFI"]
        if haversine_m(CENTRE.lat, CENTRE.lon, s.lat, s.lon) <= 5050
    }
    assert profi == expected and len(expected) > STORE_CAP
    assert any(buf < 5000 for net, buf in client.calls if net == "PROFI")  # it split
    assert not any(buf < 5000 for net, buf in client.calls if net == "PENNY")  # no need
    assert stats.status == "ok" and not stats.capped


def test_stores_outside_radius_are_dropped(conn) -> None:
    _run(conn, FakeClient())
    penny = {r[0] for r in conn.execute("SELECT id FROM stores WHERE chain_id='penny'")}
    assert penny == {"n1"}  # n2 is 9 km away


def test_prices_and_fuel_stored(conn) -> None:
    stats = _run(conn, FakeClient())
    n_stores = conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0]
    assert stats.prices_new == n_stores * 2
    assert (
        conn.execute("SELECT COUNT(*) FROM price_snapshots WHERE promo=1").fetchone()[0] == n_stores
    )
    assert stats.fuel_prices == 1
    run = conn.execute("SELECT status, area_label, stores FROM collect_runs").fetchone()
    assert tuple(run) == ("ok", "Test", n_stores)
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 2


def test_second_run_does_not_duplicate(conn) -> None:
    first = _run(conn, FakeClient())
    second = _run(conn, FakeClient())
    assert first.prices_new > 0 and second.prices_new == 0
    assert second.prices_seen == first.prices_seen
    # a new price date is a new snapshot
    third = _run(conn, FakeClient(price_date=datetime(2026, 12, 11, 4, 0)))
    assert third.prices_new == first.prices_new


def test_stale_prices_flagged(conn) -> None:
    stats = _run(conn, FakeClient(price_date=NOW - timedelta(days=10)))
    assert stats.stale == stats.prices_seen > 0
    assert conn.execute("SELECT COUNT(*) FROM latest_prices WHERE age_days > 7").fetchone()[0] > 0


def test_one_chain_failing_gives_partial(conn) -> None:
    stats = _run(conn, FakeClient(fail={"PENNY"}))
    assert stats.status == "partial"
    assert any("Penny" in e for e in stats.errors)
    assert conn.execute("SELECT COUNT(*) FROM stores WHERE chain_id='profi'").fetchone()[0] > 0


def test_blocked_network_marks_run_failed_and_raises(conn) -> None:
    class Blocked(FakeClient):
        def stores_near(self, *a, **k):
            raise SourceBlockedError("handshake refused")

    with pytest.raises(SourceBlockedError):
        _run(conn, Blocked())
    assert conn.execute("SELECT status FROM collect_runs").fetchone()[0] == "failed"


def test_retries_until_success() -> None:
    outcomes = iter([FetchError("down"), FetchError("down"), "ok"])
    sleeps: list[float] = []

    class Stats:
        status = "ok"

    def run():
        o = next(outcomes)
        if isinstance(o, Exception):
            raise o
        return Stats()

    assert collect_with_retries(run, attempts=3, wait_s=60, sleep=sleeps.append).status == "ok"
    assert sleeps == [60, 60]


def test_retries_give_up() -> None:
    def run():
        raise FetchError("down")

    with pytest.raises(FetchError):
        collect_with_retries(run, attempts=2, wait_s=1, sleep=lambda _s: None)


# ---------------------------------------------------------------------- status


def test_status_needs_two_consecutive_days(conn) -> None:
    def add_run(day: str, status: str = "ok") -> None:
        conn.execute(
            "INSERT INTO collect_runs (started_at, status) VALUES (?, ?)",
            (f"{day}T07:30:00", status),
        )

    today = date.today()
    add_run((today - timedelta(days=3)).isoformat())
    add_run((today - timedelta(days=1)).isoformat())
    _, done = status_report(conn)
    assert not done
    add_run(today.isoformat(), "failed")
    _, done = status_report(conn)
    assert not done
    add_run(today.isoformat(), "partial")
    text, done = status_report(conn)
    assert done and "Done" in text


# -------------------------------------------------------------------- schedule


def test_task_xml_is_valid() -> None:
    xml = schedule.task_xml(
        ("07:30", "18:30"),
        python=Path(r"C:\x\pythonw.exe"),
        workdir=Path(r"C:\x"),
        start=date(2026, 12, 10),
    )
    root = ET.fromstring(xml.replace('encoding="UTF-16"', ""))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    starts = [e.text for e in root.findall(".//t:CalendarTrigger/t:StartBoundary", ns)]
    assert starts == ["2026-12-10T07:30:00", "2026-12-10T18:30:00"]
    assert root.find(".//t:StartWhenAvailable", ns).text == "true"
    assert root.find(".//t:Exec/t:Arguments", ns).text == "-m bolo.cli collect --quiet"


def test_cron_lines() -> None:
    lines = schedule.cron_lines(("07:30", "18:30")).splitlines()
    assert lines[0].startswith("30 7 * * * ") and lines[1].startswith("30 18 * * * ")
