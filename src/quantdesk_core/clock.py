# Ported from trading-lab-research@96b66c09 src/wt/core/clock.py and src/wt/ops/window.py (sessions); changes: injected, validated calendar with coverage, no weekday fallback, skew monitor, strict macro rows.
"""New York time, the broker-checked session calendar, clock skew and macro-event rows.

Market logic runs in America/New_York; storage is UTC ISO-8601 with an offset; naive datetimes are refused.

The calendar is *injected*: quantdesk-market-data reads the broker's calendar and hands the rows to `Calendar`, which
validates them and records the range they cover. There is no fallback. A date outside the covered range raises
`CalendarError`; it is never assumed to be a session because it is a weekday (audit M4).

A macro-event row that cannot be parsed raises `MacroRowError` (the #725 lesson: a row whose time could not be read
was skipped, and its blackout with it). Bad data never opens a gate.
"""

from __future__ import annotations

import csv
import datetime as dt
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

from quantdesk_core.errors import FailClosedError

ET: Final = ZoneInfo("America/New_York")
UTC: Final = dt.UTC
REGULAR_OPEN: Final = dt.time(9, 30)
REGULAR_CLOSE: Final = dt.time(16, 0)
_HHMM: Final = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
_OCC: Final = re.compile(r"[A-Z]{1,6}(\d{2})(\d{2})(\d{2})[CP]\d{8}")
_KIND: Final = re.compile(r"[a-z][a-z0-9_]{1,39}")


class ClockError(FailClosedError):
    """A time that cannot be trusted: naive, unparseable, or skewed."""


class CalendarError(FailClosedError):
    """The calendar is invalid, or does not cover the date asked about (M4)."""


class MacroRowError(FailClosedError):
    """A macro-event row that cannot be read. Fail closed: entries stay off for the day (#725)."""


def require_aware(ts: dt.datetime, what: str = "time") -> dt.datetime:
    if not isinstance(ts, dt.datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise ClockError("CLOCK_NAIVE", f"{what} has no time zone")
    return ts


def ny_now(now: Callable[[], dt.datetime] | None = None) -> dt.datetime:
    """The current time in New York (aware). `now` returns an aware time; tests pass a fixed one."""
    t = now() if now is not None else dt.datetime.now(UTC)
    return require_aware(t).astimezone(ET)


def et(date: dt.date, hhmm: str) -> dt.datetime:
    """`date` at `hhmm` New York time. Raises ClockError for anything but a valid HH:MM."""
    m = _HHMM.fullmatch(hhmm) if isinstance(hhmm, str) else None
    if m is None:
        raise ClockError("CLOCK_BAD_TIME", "not HH:MM")
    return dt.datetime(date.year, date.month, date.day, int(m.group(1)), int(m.group(2)), tzinfo=ET)


def to_utc_iso(ts: dt.datetime) -> str:
    """Storage form: UTC, ISO-8601, explicit +00:00 offset, microseconds kept."""
    return require_aware(ts).astimezone(UTC).isoformat()


def parse_ts(value: str) -> dt.datetime:
    """An ISO-8601 time WITH an offset (`Z` or `+hh:mm`); a naive or unparseable one raises ClockError."""
    if not isinstance(value, str):
        raise ClockError("CLOCK_BAD_TIME")
    try:
        ts = dt.datetime.fromisoformat(value)
    except ValueError as e:
        raise ClockError("CLOCK_BAD_TIME") from e
    return require_aware(ts)


# ---- sessions -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    date: dt.date
    open: dt.datetime  # aware, America/New_York
    close: dt.datetime

    @property
    def half_day(self) -> bool:
        """An early close (13:00 on the day after Thanksgiving, Christmas Eve, ...)."""
        return self.close.timetz().replace(tzinfo=None) < REGULAR_CLOSE

    def is_open(self, now: dt.datetime) -> bool:
        return self.open <= require_aware(now) < self.close


def _parse_date(x: object) -> dt.date:
    if isinstance(x, dt.datetime):
        raise CalendarError("CALENDAR_INVALID", "a datetime where a date belongs")
    if isinstance(x, dt.date):
        return x
    if isinstance(x, str) and _DATE.fullmatch(x):
        try:
            return dt.date.fromisoformat(x)
        except ValueError as e:
            raise CalendarError("CALENDAR_INVALID", "bad date") from e
    raise CalendarError("CALENDAR_INVALID", "bad date")


class Calendar:
    """Sessions from the broker's calendar rows, covering [start, end] inclusive.

    Rows are `{date: "YYYY-MM-DD", open: "HH:MM", close: "HH:MM"}` (Alpaca /v2/calendar's shape). Inside the range a
    date with no row is a closed day (a weekend or a holiday); outside it, nothing is known and `CalendarError` is
    raised. Rows are validated: no duplicates, no weekend session, open before close, inside the range."""

    def __init__(self, rows: Iterable[Mapping[str, Any]], start: dt.date, end: dt.date) -> None:
        start, end = _parse_date(start), _parse_date(end)
        if end < start:
            raise CalendarError("CALENDAR_INVALID", "coverage ends before it starts")
        sessions: dict[dt.date, Session] = {}
        for r in rows:
            try:
                d = _parse_date(r["date"])
                o, c = et(d, str(r["open"])), et(d, str(r["close"]))  # exactly HH:MM, never truncated (R14)
            except (KeyError, TypeError, ClockError) as e:
                raise CalendarError("CALENDAR_INVALID", "unreadable row") from e
            if not start <= d <= end:
                raise CalendarError("CALENDAR_INVALID", f"row {d} outside the covered range")
            if d in sessions:
                raise CalendarError("CALENDAR_INVALID", f"two rows for {d}")
            if d.weekday() >= 5:
                raise CalendarError("CALENDAR_INVALID", f"a weekend session on {d}")
            if not o < c:
                raise CalendarError("CALENDAR_INVALID", f"open is not before close on {d}")
            if o.time() < REGULAR_OPEN or c.time() > REGULAR_CLOSE:
                raise CalendarError("CALENDAR_INVALID", f"a session outside 09:30-16:00 on {d}")
            sessions[d] = Session(d, o, c)
        self.start, self.end = start, end
        self._sessions = sessions

    def covers(self, date: dt.date) -> bool:
        return self.start <= date <= self.end

    def session_for(self, date: dt.date) -> Session | None:
        if isinstance(date, dt.datetime) or not isinstance(date, dt.date):
            raise CalendarError("CALENDAR_INVALID", "a date, not a datetime")
        if not self.covers(date):
            raise CalendarError("CALENDAR_NOT_COVERED", f"{date} is outside {self.start}..{self.end}")
        return self._sessions.get(date)

    def previous_session(self, date: dt.date) -> Session:
        """The last session strictly before `date`, within the covered range."""
        d = date - dt.timedelta(days=1)
        while True:
            s = self.session_for(d)  # raises once it walks out of the range
            if s is not None:
                return s
            d -= dt.timedelta(days=1)


def session_for(date: dt.date, calendar: Calendar) -> Session | None:
    """The session on `date` (None for a closed day). Raises CalendarError outside the calendar's range (M4)."""
    return calendar.session_for(date)


def occ_expiry(occ: str) -> dt.date:
    """The expiration date in an OCC option symbol (`AAPL261218C00200000` -> 2026-12-18)."""
    m = _OCC.fullmatch(occ) if isinstance(occ, str) else None
    if m is None:
        raise CalendarError("OCC_MALFORMED")
    try:
        return dt.date(2000 + int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError as e:
        raise CalendarError("OCC_MALFORMED", "bad date") from e


def last_trading_day(expiry: dt.date, calendar: Calendar) -> dt.date:
    """The session a contract expiring on `expiry` last trades: `expiry`, or the session before it when the exchange
    is closed that day (a Good Friday expiry trades last on the Thursday)."""
    s = calendar.session_for(expiry)
    return s.date if s is not None else calendar.previous_session(expiry).date


def is_expiry_day(expiry: dt.date, today: dt.date, calendar: Calendar) -> bool:
    """True when `today` is the last trading day of a contract expiring on `expiry` (H8)."""
    return last_trading_day(expiry, calendar) == today


# ---- clock skew ---------------------------------------------------------------------------------------------------


MAX_SKEW_S: Final = 2.0
MAX_SAMPLE_AGE_S: Final = 600.0


class SkewMonitor:
    """Compares the host clock with the broker's. Raises ClockError (disarm reason CLOCK_SKEW) when they differ by
    more than `max_s`, and when there is no sample fresher than `max_age_s` to compare: no sample is not "no skew"."""

    def __init__(
        self, max_s: float = 2.0, max_age_s: float = 120.0, monotonic: Callable[[], float] = time.monotonic
    ) -> None:
        if not 0 < max_s <= MAX_SKEW_S or not 0 < max_age_s <= MAX_SAMPLE_AGE_S:
            raise ValueError("skew limit must be in (0, 2] s and sample age in (0, 600] s")  # never off (R23)
        self.max_s, self.max_age_s = max_s, max_age_s
        self._monotonic = monotonic
        self._last: tuple[float, float] | None = None  # (skew seconds, monotonic time of the sample)

    def observe(self, broker_time: dt.datetime, host_time: dt.datetime) -> float:
        """Record one comparison; returns the skew in seconds (host minus broker). Raises when it is too large."""
        skew = (require_aware(host_time, "host time") - require_aware(broker_time, "broker time")).total_seconds()
        self._last = (skew, self._monotonic())
        self._raise_if_skewed(skew)
        return skew

    def _raise_if_skewed(self, skew: float) -> None:
        if abs(skew) > self.max_s:
            raise ClockError("CLOCK_SKEW", f"host and broker clocks differ by {abs(skew):.3f} s")

    def check(self) -> float:
        """The last skew, if it is fresh and within the limit; raises ClockError otherwise."""
        if self._last is None:
            raise ClockError("CLOCK_SKEW", "no clock comparison yet")
        skew, at = self._last
        if self._monotonic() - at > self.max_age_s:
            raise ClockError("CLOCK_SKEW", "the last clock comparison is stale")
        self._raise_if_skewed(skew)
        return skew


# ---- macro events -------------------------------------------------------------------------------------------------

MACRO_POLICIES: Final = frozenset({"skip", "blackout_window", "reduce"})
MACRO_SEVERITIES: Final = frozenset({"high", "medium", "low"})
MACRO_REQUIRED: Final = ("date", "time_et", "type", "severity", "policy")


@dataclass(frozen=True)
class MacroEvent:
    at: dt.datetime  # aware, America/New_York
    kind: str  # nfp, fomc_decision, cpi, ...
    severity: str
    policy: str  # skip the day, a blackout window around `at`, or reduce size


def parse_macro_row(row: Mapping[str, Any], line: int = 0) -> MacroEvent:
    """One macro row (`date,time_et,type,severity,policy`; other columns are ignored). Raises MacroRowError for a
    missing field, an unreadable date or time, or a type, severity or policy outside the known set."""
    where = f"row {line}" if line else "row"
    try:
        missing = [k for k in MACRO_REQUIRED if row.get(k) in (None, "")]
    except AttributeError as e:
        raise MacroRowError("MACRO_ROW_UNREADABLE", f"{where}: not a mapping") from e
    if missing:
        raise MacroRowError("MACRO_ROW_UNREADABLE", f"{where}: missing {','.join(missing)}")
    try:
        at = et(_parse_date(str(row["date"]).strip()), str(row["time_et"]).strip())
    except (CalendarError, ClockError) as e:
        raise MacroRowError("MACRO_ROW_UNREADABLE", f"{where}: bad date or time") from e
    kind, sev, pol = (str(row[k]).strip() for k in ("type", "severity", "policy"))
    if not _KIND.fullmatch(kind):
        raise MacroRowError("MACRO_ROW_UNREADABLE", f"{where}: bad type")
    if sev not in MACRO_SEVERITIES:
        raise MacroRowError("MACRO_ROW_UNREADABLE", f"{where}: unknown severity")
    if pol not in MACRO_POLICIES:
        raise MacroRowError("MACRO_ROW_UNREADABLE", f"{where}: unknown policy")
    return MacroEvent(at, kind, sev, pol)


def parse_macro_rows(rows: Iterable[Mapping[str, Any]]) -> list[MacroEvent]:
    """Every row, or MacroRowError on the first one that cannot be read. Never a partial list."""
    return [parse_macro_row(r, i) for i, r in enumerate(rows, 1)]


def load_macro_csv(path: Path) -> list[MacroEvent]:
    try:
        with path.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            header = reader.fieldnames or []
            if any(k not in header for k in MACRO_REQUIRED):
                raise MacroRowError("MACRO_ROW_UNREADABLE", "header lacks a required column")
            events = parse_macro_rows(reader)
    except UnicodeError as e:
        raise MacroRowError("MACRO_FILE_UNREADABLE", "not UTF-8") from e
    except OSError as e:
        raise MacroRowError("MACRO_FILE_UNREADABLE", e.__class__.__name__) from e
    except csv.Error as e:
        raise MacroRowError("MACRO_ROW_UNREADABLE", "malformed CSV") from e
    if not events:
        raise MacroRowError("MACRO_FILE_EMPTY", "a macro file with no rows removes every blackout")  # R15
    return events
