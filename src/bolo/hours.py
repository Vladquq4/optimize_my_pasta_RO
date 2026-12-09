"""Opening hours: parsing, holidays, and "is this store open when I get there?".

Two input formats:

- OpenStreetMap's `opening_hours` tag, in the subset shops use in practice:
  `Mo-Sa 07:00-22:00; Su 08:00-20:00; PH off`, `24/7`, several time ranges,
  ranges past midnight, later rules overriding earlier ones.
- The price service's free Romanian text: `L-S: 7:30 - 21:00; D: 8:00 - 20:00`,
  `Program lucru Luni - Sâmbătă: 07:00 - 22:00`, `8:00 - 22:00`. It is converted
  to OpenStreetMap syntax first, so one parser handles both.

Holidays: Romania's public holidays are computed for any year (including the
Orthodox Easter dates). On those days a store uses its `PH` rule when it has
one. Config `special_days` then narrow every store's hours on given dates,
such as closing on 25 December.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache

from bolo.text import fold

DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
FULL_DAY = ((0, 24 * 60),)
Intervals = tuple[tuple[int, int], ...]  # minutes from midnight; end may pass 1440


class HoursParseError(ValueError):
    pass


@dataclass(frozen=True)
class OpeningHours:
    week: tuple[Intervals, ...]  # 7 entries, Monday first; () = closed
    ph: Intervals | None  # public holidays; None = no PH rule, normal hours apply
    text: str

    def day_intervals(self, d: date, calendar: HolidayCalendar | None = None) -> Intervals:
        cal = calendar or HolidayCalendar()
        base = self.week[d.weekday()]
        if self.ph is not None and cal.is_public_holiday(d):
            base = self.ph
        special = cal.special(d)
        return base if special is None else _intersect(base, special)

    def open_spans(
        self, around: datetime, calendar: HolidayCalendar | None = None
    ) -> list[tuple[datetime, datetime]]:
        """Opening spans that touch `around`'s day, including last night's past-midnight span."""
        spans = []
        for offset_days in (-1, 0):
            d = around.date() + timedelta(days=offset_days)
            midnight = datetime.combine(d, datetime.min.time())
            for start, end in self.day_intervals(d, calendar):
                spans.append(
                    (midnight + timedelta(minutes=start), midnight + timedelta(minutes=end))
                )
        return spans

    def is_open(
        self, at: datetime, stay_min: float = 0, calendar: HolidayCalendar | None = None
    ) -> bool:
        """Open at `at` and still open `stay_min` minutes later."""
        leave = at + timedelta(minutes=stay_min)
        return any(s <= at and leave <= e for s, e in self.open_spans(at, calendar))

    def minutes_until_close(
        self, at: datetime, calendar: HolidayCalendar | None = None
    ) -> float | None:
        """Minutes the store stays open from `at`; None when it is closed then."""
        best = None
        for s, e in self.open_spans(at, calendar):
            if s <= at < e:
                left = (e - at).total_seconds() / 60
                best = left if best is None else max(best, left)
        return best

    def describe_day(self, d: date, calendar: HolidayCalendar | None = None) -> str:
        spans = self.day_intervals(d, calendar)
        return ", ".join(f"{_hhmm(s)}-{_hhmm(e)}" for s, e in spans) if spans else "closed"


# ----------------------------------------------------------------- calendar


def orthodox_easter(year: int) -> date:
    """Orthodox Easter Sunday (Meeus' Julian algorithm, shifted to the Gregorian calendar)."""
    a, b, c = year % 4, year % 7, year % 19
    d = (19 * c + 15) % 30
    e = (2 * a + 4 * b - d + 34) % 7
    month, day = divmod(d + e + 114, 31)
    julian = date(year, month, day + 1)
    return julian + timedelta(days=(year // 100) - (year // 400) - 2)


@lru_cache(maxsize=64)
def romanian_public_holidays(year: int) -> frozenset[date]:
    """Legal public holidays in Romania (Codul muncii, art. 139)."""
    fixed = [(1, 1), (1, 2), (1, 6), (1, 7), (1, 24), (5, 1), (6, 1), (8, 15), (11, 30),
             (12, 1), (12, 25), (12, 26)]  # fmt: skip
    easter = orthodox_easter(year)
    moving = [easter + timedelta(days=k) for k in (-2, 0, 1, 49, 50)]  # Good Friday .. Rusalii
    return frozenset([date(year, m, d) for m, d in fixed] + moving)


@dataclass(frozen=True)
class HolidayCalendar:
    """Public holidays plus `special_days` from config (intersected with normal hours)."""

    special_days: Mapping[str, str] | None = None

    def is_public_holiday(self, d: date) -> bool:
        return d in romanian_public_holidays(d.year)

    def special(self, d: date) -> Intervals | None:
        if not self.special_days:
            return None
        easter = orthodox_easter(d.year)
        for key, spec in self.special_days.items():
            if _special_key_matches(key, d, easter):
                return _parse_times(spec.strip())
        return None


def _special_key_matches(key: str, d: date, easter: date) -> bool:
    key = key.strip().lower()
    if key.startswith("easter"):
        shift = int(key[6:] or 0)
        return d == easter + timedelta(days=shift)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", key):
        return d.isoformat() == key
    if re.fullmatch(r"\d{2}-\d{2}", key):
        return d.strftime("%m-%d") == key
    raise HoursParseError(f"bad special_days key {key!r}; use MM-DD, YYYY-MM-DD or easter+N")


def validate_special_days(special_days: Mapping[str, str]) -> None:
    for key, spec in special_days.items():
        _special_key_matches(key, date(2000, 1, 1), date(2000, 4, 30))
        _parse_times(spec.strip())


# ------------------------------------------------------- OpenStreetMap syntax

_DAY = r"(?:Mo|Tu|We|Th|Fr|Sa|Su)"
_SELECTOR = re.compile(rf"^((?:(?:{_DAY}(?:\s*-\s*{_DAY})?|PH)\s*(?:,\s*)?)+)\s*(.*)$")
_TIME_RANGE = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})(\+)?$")
_OPEN_END = re.compile(r"^(\d{1,2}):(\d{2})\+$")
# Rules that select by month, date, week or school holiday: skipped (special days cover them).
_SKIPPABLE = re.compile(
    r"^(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|SH|week|easter|\d{4})\b"
)
OPEN_END_ASSUMED_MIN = 22 * 60  # "08:00+" (open end): assume it closes at 22:00


def parse_osm(text: str) -> OpeningHours:
    """Parse an OpenStreetMap opening_hours value (common subset)."""
    raw = text
    text = re.sub(r'"[^"]*"', "", text).strip()  # comments
    if not text:
        raise HoursParseError("empty opening hours")
    week: list[Intervals] = [()] * 7
    ph: Intervals | None = None
    parsed_any = False
    for rule in _split_rules(text):
        if _SKIPPABLE.match(rule):
            continue
        days, is_ph, times = _parse_rule(rule)
        for day in days:
            week[day] = times
        if is_ph:
            ph = times
        parsed_any = True
    if not parsed_any:
        raise HoursParseError(f"no usable rule in {raw!r}")
    return OpeningHours(tuple(week), ph, raw)


def _split_rules(text: str) -> list[str]:
    rules = []
    for part in re.split(r";|\|\|", text):
        # ", Sa 08:00-14:00" after a time (or off) starts another rule
        rules.extend(re.split(rf"(?<=[\d+fd])\s*,\s*(?=(?:{_DAY}|PH)\b)", part.strip()))
    return [r.strip() for r in rules if r.strip()]


def _parse_rule(rule: str) -> tuple[list[int], bool, Intervals]:
    if rule == "24/7":
        return list(range(7)), False, FULL_DAY
    m = _SELECTOR.match(rule)
    if m:
        selector, spec = m.group(1), m.group(2).strip()
        if not spec:
            raise HoursParseError(f"rule {rule!r} has days but no times")
    else:
        selector, spec = "", rule
    days: list[int] = []
    is_ph = False
    for item in filter(None, (s.strip() for s in selector.split(","))):
        if item == "PH":
            is_ph = True
            continue
        a, _, b = (p.strip() for p in item.partition("-"))
        i, j = DAYS.index(a), DAYS.index(b or a)
        days.extend((i + k) % 7 for k in range((j - i) % 7 + 1))
    if not selector:
        days = list(range(7))
    return days, is_ph, _parse_times(spec)


def _parse_times(spec: str) -> Intervals:
    if spec in ("off", "closed"):
        return ()
    if spec == "24/7" or spec == "00:00-24:00":
        return FULL_DAY
    out = []
    for part in (p.strip() for p in spec.split(",")):
        if m := _OPEN_END.match(part):
            start = int(m.group(1)) * 60 + int(m.group(2))
            out.append((start, max(OPEN_END_ASSUMED_MIN, start + 60)))
            continue
        m = _TIME_RANGE.match(part)
        if not m:
            raise HoursParseError(f"can't read time range {part!r}")
        h1, m1, h2, m2 = (int(g) for g in m.groups()[:4])
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if h1 > 24 or h2 > 48 or m1 > 59 or m2 > 59:
            raise HoursParseError(f"bad time in {part!r}")
        if end <= start:
            end += 24 * 60  # past midnight
        out.append((start, end))
    return tuple(sorted(out))


# ---------------------------------------------- the price service's Romanian text

_RO_DAYS = {
    "luni": 0, "lu": 0, "l": 0,
    "marti": 1, "ma": 1,
    "miercuri": 2, "mi": 2,
    "joi": 3, "jo": 3, "j": 3,
    "vineri": 4, "vi": 4, "v": 4,
    "sambata": 5, "sa": 5, "s": 5,
    "duminica": 6, "du": 6, "d": 6,
}  # fmt: skip
_RO_DAY = "(?:" + "|".join(sorted(_RO_DAYS, key=len, reverse=True)) + ")"
_RO_TIME = r"\d{1,2}(?:[:.]\d{2})?"
_RO_RULE = re.compile(
    rf"(?:(?<![a-z])(?P<d1>{_RO_DAY})(?![a-z])"
    rf"(?:\s*-\s*(?P<d2>{_RO_DAY})(?![a-z]))?\s*[:\-]?\s*)?"
    rf"(?:(?P<t1>{_RO_TIME})\s*-\s*(?P<t2>{_RO_TIME})|(?P<closed>inchis|closed))"
)


def ro_to_osm(text: str) -> str:
    """Convert the service's Romanian hours text to OpenStreetMap syntax."""
    t = fold(text)
    if re.search(r"non[\s-]?stop|24\s*/\s*7|24\s*h", t):
        return "24/7"
    rules = []
    for m in _RO_RULE.finditer(t):
        if m.group("d1"):
            a = _RO_DAYS[m.group("d1")]
            b = _RO_DAYS[m.group("d2")] if m.group("d2") else a
            days = DAYS[a] if a == b else f"{DAYS[a]}-{DAYS[b]}"
        else:
            if m.group("closed"):
                continue
            days = "Mo-Su"
        if m.group("closed"):
            rules.append(f"{days} off")
        else:
            rules.append(f"{days} {_ro_time(m.group('t1'))}-{_ro_time(m.group('t2'))}")
    if not rules:
        raise HoursParseError(f"no hours found in {text!r}")
    return "; ".join(rules)


def _ro_time(t: str) -> str:
    h, _, m = t.replace(".", ":").partition(":")
    return f"{int(h):02d}:{int(m or 0):02d}"


def parse_ro(text: str) -> OpeningHours:
    hours = parse_osm(ro_to_osm(text))
    return OpeningHours(hours.week, hours.ph, text)


# ------------------------------------------------------------------- helpers


def parse_any(text: str | None) -> OpeningHours | None:
    """OSM syntax first, then the Romanian text format; None when neither reads."""
    if not text or not text.strip():
        return None
    for parser in (parse_osm, parse_ro):
        try:
            return parser(text)
        except (HoursParseError, ValueError):
            continue
    return None


def _intersect(a: Iterable[tuple[int, int]], b: Iterable[tuple[int, int]]) -> Intervals:
    out = []
    for s1, e1 in a:
        for s2, e2 in b:
            s, e = max(s1, s2), min(e1, e2)
            if s < e:
                out.append((s, e))
    return tuple(sorted(out))


def _hhmm(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h:02d}:{m:02d}" if minutes <= 24 * 60 else f"{h - 24:02d}:{m:02d}+1"
