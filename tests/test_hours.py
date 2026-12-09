from datetime import date, datetime

import pytest

from bolo.hours import (
    HolidayCalendar,
    HoursParseError,
    orthodox_easter,
    parse_any,
    parse_osm,
    ro_to_osm,
    romanian_public_holidays,
)

THU = date(2026, 12, 10)
SAT = date(2026, 12, 12)
SUN = date(2026, 12, 13)

# --------------------------------------------------------------- OSM syntax


def test_weekdays_and_sunday() -> None:
    h = parse_osm("Mo-Sa 07:00-22:00; Su 08:00-20:00")
    assert h.describe_day(THU) == "07:00-22:00"
    assert h.describe_day(SUN) == "08:00-20:00"
    assert h.ph is None


def test_24_7_and_unlisted_days_closed() -> None:
    assert parse_osm("24/7").describe_day(SUN) == "00:00-24:00"
    assert parse_osm("Mo-Fr 08:00-20:00").describe_day(SAT) == "closed"


def test_split_times_and_comma_separated_rules() -> None:
    h = parse_osm("Mo-Fr 08:00-12:00,13:00-20:00, Sa 09:00-14:00")
    assert h.describe_day(THU) == "08:00-12:00, 13:00-20:00"
    assert h.describe_day(SAT) == "09:00-14:00"
    assert h.describe_day(SUN) == "closed"


@pytest.mark.parametrize(
    "text",
    [
        "Mo-Sa 07:30 - 23:00, Su 08:00 - 21:00",  # real Kaufland tags
        "Mo- Sa 07:30 - 23:00, Su 08:00 - 21:00",
        "Mo-Sa 07:30-23:00;Su 08:00-21:00",
    ],
)
def test_loose_spacing(text: str) -> None:
    h = parse_osm(text)
    assert h.describe_day(THU) == "07:30-23:00"
    assert h.describe_day(SUN) == "08:00-21:00"


def test_later_rule_overrides_and_day_lists() -> None:
    h = parse_osm("Mo-Su 07:00-22:00; Su 09:00-14:00")
    assert h.describe_day(SUN) == "09:00-14:00"
    h = parse_osm("Mo,We-Fr 08:00-18:00")
    assert h.describe_day(date(2026, 12, 8)) == "closed"  # Tuesday
    assert h.describe_day(THU) == "08:00-18:00"


def test_wraparound_day_range_and_time_without_days() -> None:
    assert parse_osm("Sa-Mo 10:00-12:00").describe_day(SUN) == "10:00-12:00"
    assert parse_osm("08:00-22:00").describe_day(SUN) == "08:00-22:00"


def test_past_midnight_counts_on_the_next_morning() -> None:
    h = parse_osm("Mo-Su 18:00-02:00")
    assert h.is_open(datetime(2026, 12, 10, 1, 30))
    assert not h.is_open(datetime(2026, 12, 10, 2, 30))


def test_ph_rule_and_skipped_date_rules() -> None:
    h = parse_osm('Mo-Su 07:00-22:00; Dec 25 off; PH 09:00-14:00 "holidays"')
    assert h.ph == ((9 * 60, 14 * 60),)
    assert h.describe_day(date(2026, 12, 1)) == "09:00-14:00"  # Romania's national day


@pytest.mark.parametrize("bad", ["", "sunrise-sunset", "Mo-Fr", "Mo-Fr 25:00-26:00x", "Dec 25 off"])
def test_unreadable(bad: str) -> None:
    with pytest.raises(HoursParseError):
        parse_osm(bad)


# --------------------------------------------- the price service's Romanian text


@pytest.mark.parametrize(
    ("text", "osm"),
    [
        (
            "Program lucru Luni - Sâmbătă: 07:00 - 22:00\nProgram lucru Duminică: 08:00 - 20:00",
            "Mo-Sa 07:00-22:00; Su 08:00-20:00",
        ),
        ("L-S: 7:30 - 21:00; D: 8:00 - 20:00", "Mo-Sa 07:30-21:00; Su 08:00-20:00"),
        ("L - S: 07.30-22.00; D - 08.00-20.00", "Mo-Sa 07:30-22:00; Su 08:00-20:00"),
        ("8:00 - 22:00", "Mo-Su 08:00-22:00"),
        (
            "Luni-Vineri 8-20, Sambata 9-14, Duminica inchis",
            "Mo-Fr 08:00-20:00; Sa 09:00-14:00; Su off",
        ),
        ("NON-STOP", "24/7"),
    ],
)
def test_romanian_text(text: str, osm: str) -> None:
    assert ro_to_osm(text) == osm


def test_parse_any() -> None:
    assert parse_any("L-S: 7:30 - 21:00; D: 8:00 - 20:00").describe_day(SUN) == "08:00-20:00"
    assert parse_any("Mo-Su 07:00-23:00").describe_day(SUN) == "07:00-23:00"
    assert parse_any("") is None
    assert parse_any("sunati inainte") is None


# ------------------------------------------------------------------ holidays


@pytest.mark.parametrize(
    ("year", "easter"),
    [(2024, date(2024, 5, 5)), (2025, date(2025, 4, 20)), (2026, date(2026, 4, 12)),
     (2027, date(2027, 5, 2))],
)  # fmt: skip
def test_orthodox_easter(year: int, easter: date) -> None:
    assert orthodox_easter(year) == easter


def test_public_holidays_2027() -> None:
    hol = romanian_public_holidays(2027)
    assert date(2027, 1, 24) in hol
    assert {date(2027, 4, 30), date(2027, 5, 2), date(2027, 5, 3)} <= hol  # Easter
    assert {date(2027, 6, 20), date(2027, 6, 21)} <= hol  # Rusalii
    assert date(2027, 3, 1) not in hol


def test_special_days_narrow_hours() -> None:
    cal = HolidayCalendar({"12-24": "00:00-18:00", "12-25": "off", "easter": "off"})
    h = parse_osm("Mo-Sa 07:00-22:00; Su 08:00-20:00")
    assert h.describe_day(date(2026, 12, 24), cal) == "07:00-18:00"
    assert h.describe_day(date(2026, 12, 25), cal) == "closed"
    assert h.describe_day(date(2027, 5, 2), cal) == "closed"
    assert h.describe_day(THU, cal) == "07:00-22:00"


def test_bad_special_day_key() -> None:
    with pytest.raises(HoursParseError):
        HolidayCalendar({"Christmas": "off"}).special(THU)


# --------------------------------------------------------------- open checks


def test_is_open_with_stay_and_minutes_left() -> None:
    h = parse_osm("Mo-Su 07:00-22:00")
    at = datetime(2026, 12, 10, 21, 40)
    assert h.is_open(at, stay_min=15)
    assert not h.is_open(at, stay_min=25)
    assert h.minutes_until_close(at) == 20
    assert h.minutes_until_close(datetime(2026, 12, 10, 6, 0)) is None
