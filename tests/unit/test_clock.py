from __future__ import annotations

import datetime as dt
import os
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from quantdesk_core.clock import (
    ET,
    Calendar,
    CalendarError,
    ClockError,
    MacroEvent,
    MacroRowError,
    SkewMonitor,
    et,
    is_expiry_day,
    last_trading_day,
    load_macro_csv,
    ny_now,
    occ_expiry,
    parse_macro_row,
    parse_macro_rows,
    parse_ts,
    require_aware,
    session_for,
    to_utc_iso,
)

# Late November 2026: Thanksgiving Thursday the 26th, half day Friday the 27th.
ROWS = [
    {"date": "2026-11-23", "open": "09:30", "close": "16:00"},
    {"date": "2026-11-24", "open": "09:30", "close": "16:00"},
    {"date": "2026-11-25", "open": "09:30", "close": "16:00"},
    {"date": "2026-11-27", "open": "09:30", "close": "13:00"},
    {"date": "2026-11-30", "open": "09:30", "close": "16:00"},
]
CAL = Calendar(ROWS, dt.date(2026, 11, 22), dt.date(2026, 11, 30))


def test_ny_now_is_aware_new_york_time() -> None:
    fixed = dt.datetime(2026, 7, 1, 13, 30, tzinfo=dt.UTC)
    n = ny_now(lambda: fixed)
    assert n.tzinfo is ET and n.hour == 9
    with pytest.raises(ClockError):
        ny_now(lambda: dt.datetime(2026, 7, 1, 13, 30))


def test_storage_form_is_utc_with_an_offset_and_naive_is_refused() -> None:
    assert to_utc_iso(dt.datetime(2026, 12, 1, 9, 30, tzinfo=ET)) == "2026-12-01T14:30:00+00:00"
    with pytest.raises(ClockError):
        to_utc_iso(dt.datetime(2026, 12, 1, 9, 30))
    with pytest.raises(ClockError):
        parse_ts("2026-12-01T09:30:00")
    assert parse_ts("2026-12-01T14:30:00Z").utcoffset() == dt.timedelta(0)


def test_sessions_with_half_days_and_holidays() -> None:
    fri = session_for(dt.date(2026, 11, 27), CAL)
    assert fri is not None and fri.half_day and fri.close.hour == 13
    mon = session_for(dt.date(2026, 11, 30), CAL)
    assert mon is not None and not mon.half_day
    assert session_for(dt.date(2026, 11, 26), CAL) is None  # Thanksgiving
    assert session_for(dt.date(2026, 11, 28), CAL) is None  # Saturday
    assert fri.is_open(dt.datetime(2026, 11, 27, 12, 59, tzinfo=ET))
    assert not fri.is_open(dt.datetime(2026, 11, 27, 13, 0, tzinfo=ET))


def test_m4_calendar_never_falls_back_to_weekdays() -> None:
    """A weekday the calendar does not cover is unknown, not a 09:30-16:00 session (audit M4)."""
    with pytest.raises(CalendarError) as e:
        session_for(dt.date(2026, 12, 1), CAL)  # a Tuesday, past the covered range
    assert e.value.codes == ("CALENDAR_NOT_COVERED",)
    empty = Calendar([], dt.date(2026, 12, 1), dt.date(2026, 12, 1))
    assert session_for(dt.date(2026, 12, 1), empty) is None  # covered and closed: never a guessed session
    with pytest.raises(CalendarError):
        session_for(dt.date(2026, 11, 30), empty)


@pytest.mark.parametrize(
    "rows",
    [
        [{"date": "2026-11-28", "open": "09:30", "close": "16:00"}],  # a Saturday session
        [{"date": "2026-11-24", "open": "16:00", "close": "09:30"}],  # close before open
        [{"date": "2026-11-24", "open": "9:30", "close": "16:00"}],  # not HH:MM
        [{"date": "2026-11-24", "open": "09:30"}],  # missing close
        [{"date": "2026-12-24", "open": "09:30", "close": "13:00"}],  # outside coverage
        [ROWS[0], ROWS[0]],  # duplicate
        [{"date": "24/11/2026", "open": "09:30", "close": "16:00"}],  # bad date
    ],
)
def test_m4_an_invalid_calendar_row_raises(rows: list[dict[str, str]]) -> None:
    with pytest.raises(CalendarError):
        Calendar(rows, dt.date(2026, 11, 22), dt.date(2026, 11, 30))


def test_previous_session_stays_inside_coverage() -> None:
    assert CAL.previous_session(dt.date(2026, 11, 27)).date == dt.date(2026, 11, 25)
    with pytest.raises(CalendarError):
        CAL.previous_session(dt.date(2026, 11, 23))


def test_h8_expiry_day_moves_to_the_session_before_a_holiday() -> None:
    assert occ_expiry("ABCD261127C00100000") == dt.date(2026, 11, 27)
    assert is_expiry_day(dt.date(2026, 11, 27), dt.date(2026, 11, 27), CAL)
    assert last_trading_day(dt.date(2026, 11, 26), CAL) == dt.date(2026, 11, 25)
    assert is_expiry_day(dt.date(2026, 11, 26), dt.date(2026, 11, 25), CAL)
    assert not is_expiry_day(dt.date(2026, 11, 30), dt.date(2026, 11, 27), CAL)
    with pytest.raises(CalendarError):
        occ_expiry("ABCD261327C00100000")


# ---- skew --------------------------------------------------------------------------------------------------------


class Mono:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_skew_monitor_raises_over_the_limit() -> None:
    mono = Mono()
    m = SkewMonitor(max_s=2.0, max_age_s=60, monotonic=mono)
    broker = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    assert m.observe(broker, broker + dt.timedelta(seconds=1.5)) == 1.5
    assert m.check() == 1.5
    with pytest.raises(ClockError) as e:
        m.observe(broker, broker - dt.timedelta(seconds=2.5))
    assert e.value.codes == ("CLOCK_SKEW",)
    with pytest.raises(ClockError):
        m.check()  # the last sample is the bad one


def test_skew_monitor_raises_with_no_sample_or_a_stale_one() -> None:
    mono = Mono()
    m = SkewMonitor(monotonic=mono)
    with pytest.raises(ClockError):
        m.check()
    t = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    m.observe(t, t)
    mono.t = 121
    with pytest.raises(ClockError):
        m.check()
    with pytest.raises(ClockError):
        m.observe(t, dt.datetime(2026, 12, 1, 15, 0))


# ---- PR #725: macro rows -----------------------------------------------------------------------------------------

GOOD = {
    "date": "2026-12-09",
    "time_et": "14:00",
    "type": "fomc_decision",
    "severity": "high",
    "policy": "blackout_window",
    "source": "x",
    "quality": "exact",
}


def test_macro_row_parses() -> None:
    e = parse_macro_row(GOOD)
    assert e.at == dt.datetime(2026, 12, 9, 14, 0, tzinfo=ET) and e.policy == "blackout_window"


@pytest.mark.parametrize(
    "over",
    [
        {"time_et": ""},
        {"time_et": "2pm"},
        {"time_et": "24:00"},
        {"time_et": None},
        {"date": "2026-13-01"},
        {"policy": "maybe"},
        {"severity": "huge"},
        {"type": ""},
        {"type": "FOMC!"},
    ],
)
def test_pr725_unparseable_macro_row_raises(over: dict[str, object]) -> None:
    with pytest.raises(MacroRowError) as e:
        parse_macro_row({**GOOD, **over})
    assert e.value.codes == ("MACRO_ROW_UNREADABLE",)


def test_pr725_one_bad_row_fails_the_whole_list_not_just_itself() -> None:
    with pytest.raises(MacroRowError):
        parse_macro_rows([GOOD, {**GOOD, "time_et": "??"}, GOOD])


def test_pr725_macro_csv(tmp_path: Path) -> None:
    p = tmp_path / "macro.csv"
    p.write_text(
        "date,time_et,type,severity,policy,source,quality\n2026-12-09,14:00,fomc_decision,high,"
        "blackout_window,x,exact\n"
    )
    assert len(load_macro_csv(p)) == 1
    p.write_text("date,time_et,type,severity,policy\n2026-12-09,,fomc_decision,high,blackout_window\n")
    with pytest.raises(MacroRowError):
        load_macro_csv(p)
    p.write_text("date,type,severity,policy\n2026-12-09,cpi,high,skip\n")
    with pytest.raises(MacroRowError):
        load_macro_csv(p)
    p.write_text("date,time_et,type,severity,policy\n2026-12-09,08:30,cpi\n")
    with pytest.raises(MacroRowError):
        load_macro_csv(p)
    with pytest.raises(MacroRowError):
        load_macro_csv(tmp_path / "missing.csv")


@pytest.mark.parametrize(
    "row",
    [
        {"date": "2026-11-24", "open": "09:30PM", "close": "16:00"},
        {"date": "2026-11-24", "open": "09:30", "close": "16:00garbage"},
        {"date": "2026-11-24", "open": "00:00", "close": "23:59"},
        {"date": "2026-11-24", "open": "09:00", "close": "16:00"},
        {"date": "2026-11-24", "open": "09:30", "close": "16:15"},
    ],
)
def test_r14_calendar_rows_are_matched_whole_and_bounded(row: dict[str, str]) -> None:
    with pytest.raises(CalendarError):
        Calendar([row], dt.date(2026, 11, 22), dt.date(2026, 11, 30))


def test_r15_macro_file_not_utf8_or_without_rows_raises(tmp_path: Path) -> None:
    p = tmp_path / "macro.csv"
    p.write_bytes(b"date,time_et,type,severity,policy\n2026-12-09,14:00,cpi,high,skip\xff\n")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert e.value.codes == ("MACRO_FILE_UNREADABLE",)
    p.write_text("date,time_et,type,severity,policy\n")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert e.value.codes == ("MACRO_FILE_EMPTY",)


@pytest.mark.parametrize(
    ("max_s", "max_age_s"), [(float("inf"), 60), (2.5, 60), (0, 60), (1, float("inf")), (float("nan"), 60)]
)
def test_r23_skew_monitor_cannot_be_turned_off(max_s: float, max_age_s: float) -> None:
    with pytest.raises(ValueError):
        SkewMonitor(max_s=max_s, max_age_s=max_age_s)


# ---- exact codes, messages and boundaries (mutation survivors, 2026-12-06) ---------------------------------------


class _NoOffset(dt.tzinfo):
    """A tzinfo that answers None: aware in name only, so it must be refused like a naive time."""

    def utcoffset(self, d: dt.datetime | None) -> dt.timedelta | None:
        return None

    def dst(self, d: dt.datetime | None) -> dt.timedelta | None:
        return None

    def tzname(self, d: dt.datetime | None) -> str | None:
        return None


def test_require_aware_names_what_has_no_zone() -> None:
    with pytest.raises(ClockError) as e:
        require_aware(dt.datetime(2026, 12, 1, 10, 0))
    assert e.value.codes == ("CLOCK_NAIVE",) and str(e.value) == "CLOCK_NAIVE: time has no time zone"
    with pytest.raises(ClockError) as e:
        require_aware(dt.datetime(2026, 12, 1, 10, 0, tzinfo=_NoOffset()), "fill time")
    assert str(e.value) == "CLOCK_NAIVE: fill time has no time zone"
    with pytest.raises(ClockError) as e:
        require_aware("2026-12-01T10:00:00+00:00")  # type: ignore[arg-type]
    assert e.value.codes == ("CLOCK_NAIVE",)
    aware = dt.datetime(2026, 12, 1, 10, 0, tzinfo=ET)
    assert require_aware(aware) is aware


def test_ny_now_without_a_source_reads_the_real_clock_in_new_york() -> None:
    before = dt.datetime.now(dt.UTC)
    n = ny_now()
    after = dt.datetime.now(dt.UTC)
    assert n.tzinfo is ET and before <= n <= after


def test_et_builds_an_aware_new_york_time_and_refuses_anything_else() -> None:
    assert et(dt.date(2026, 7, 1), "09:30") == dt.datetime(2026, 7, 1, 9, 30, tzinfo=ET)
    t = et(dt.date(2026, 12, 1), "23:59")
    assert t.tzinfo is ET and (t.hour, t.minute) == (23, 59)
    assert to_utc_iso(t) == "2026-12-02T04:59:00+00:00"
    for bad in ("24:00", "9:30", "09:60", "", 930):
        with pytest.raises(ClockError) as e:
            et(dt.date(2026, 12, 1), bad)  # type: ignore[arg-type]
        assert str(e.value) == "CLOCK_BAD_TIME: not HH:MM"


def test_parse_ts_refuses_a_non_string_and_garbage_with_one_code() -> None:
    for bad in (1764601200, "not a time", "2026-12-01T09:30:00"):
        with pytest.raises(ClockError) as e:
            parse_ts(bad)  # type: ignore[arg-type]
        assert e.value.codes[0] in ("CLOCK_BAD_TIME", "CLOCK_NAIVE")
    with pytest.raises(ClockError) as e:
        parse_ts(1764601200)  # type: ignore[arg-type]
    assert str(e.value) == "CLOCK_BAD_TIME"
    with pytest.raises(ClockError) as e:
        parse_ts("not a time")
    assert str(e.value) == "CLOCK_BAD_TIME"
    assert parse_ts("2026-12-01T09:30:00-05:00") == dt.datetime(2026, 12, 1, 14, 30, tzinfo=dt.UTC)


def test_session_is_open_from_the_open_inclusive_to_the_close_exclusive() -> None:
    tue = session_for(dt.date(2026, 11, 24), CAL)
    assert tue is not None
    assert tue.is_open(dt.datetime(2026, 11, 24, 9, 30, tzinfo=ET))
    assert not tue.is_open(dt.datetime(2026, 11, 24, 9, 29, 59, tzinfo=ET))
    assert tue.is_open(dt.datetime(2026, 11, 24, 15, 59, 59, tzinfo=ET))
    assert not tue.is_open(dt.datetime(2026, 11, 24, 16, 0, tzinfo=ET))


def test_calendar_accepts_rows_on_both_edges_of_its_range_and_string_bounds() -> None:
    rows = [ROWS[1], ROWS[3]]  # Tuesday the 24th and Friday the 27th
    cal = Calendar(rows, "2026-11-24", "2026-11-27")  # type: ignore[arg-type]
    assert (cal.start, cal.end) == (dt.date(2026, 11, 24), dt.date(2026, 11, 27))
    first, last = cal.session_for(dt.date(2026, 11, 24)), cal.session_for(dt.date(2026, 11, 27))
    assert first is not None and first.open == dt.datetime(2026, 11, 24, 9, 30, tzinfo=ET)
    assert first.close == dt.datetime(2026, 11, 24, 16, 0, tzinfo=ET) and not first.half_day
    assert last is not None and last.close == dt.datetime(2026, 11, 27, 13, 0, tzinfo=ET) and last.half_day
    assert cal.covers(dt.date(2026, 11, 24)) and cal.covers(dt.date(2026, 11, 27))
    assert not cal.covers(dt.date(2026, 11, 23)) and not cal.covers(dt.date(2026, 11, 28))
    one_day = Calendar([ROWS[1]], dt.date(2026, 11, 24), dt.date(2026, 11, 24))
    assert one_day.session_for(dt.date(2026, 11, 24)) is not None


def test_calendar_accepts_a_session_from_exactly_0930_to_exactly_1600_on_a_friday() -> None:
    cal = Calendar(
        [{"date": "2026-11-27", "open": "09:30", "close": "16:00"}], dt.date(2026, 11, 27), dt.date(2026, 11, 27)
    )
    s = cal.session_for(dt.date(2026, 11, 27))
    assert s is not None and s.date == dt.date(2026, 11, 27) and not s.half_day


@pytest.mark.parametrize(
    ("rows", "start", "end", "message"),
    [
        ([], dt.date(2026, 11, 30), dt.date(2026, 11, 29), "CALENDAR_INVALID: coverage ends before it starts"),
        (
            [{"date": "2026-11-24", "open": "09:30"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: unreadable row",
        ),
        (
            [{"date": "2026-11-24", "open": "9:30", "close": "16:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: unreadable row",
        ),
        (
            [{"date": "2026-11-21", "open": "09:30", "close": "16:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: row 2026-11-21 outside the covered range",
        ),
        (
            [{"date": "2026-12-01", "open": "09:30", "close": "16:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: row 2026-12-01 outside the covered range",
        ),
        ([ROWS[0], ROWS[0]], dt.date(2026, 11, 22), dt.date(2026, 11, 30), "CALENDAR_INVALID: two rows for 2026-11-23"),
        (
            [{"date": "2026-11-28", "open": "09:30", "close": "16:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: a weekend session on 2026-11-28",
        ),
        (
            [{"date": "2026-11-29", "open": "09:30", "close": "16:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: a weekend session on 2026-11-29",
        ),
        (
            [{"date": "2026-11-24", "open": "12:00", "close": "12:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: open is not before close on 2026-11-24",
        ),
        (
            [{"date": "2026-11-24", "open": "09:29", "close": "16:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: a session outside 09:30-16:00 on 2026-11-24",
        ),
        (
            [{"date": "2026-11-24", "open": "09:30", "close": "16:01"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: a session outside 09:30-16:00 on 2026-11-24",
        ),
        (
            [{"date": "2026-02-30", "open": "09:30", "close": "16:00"}],
            dt.date(2026, 2, 1),
            dt.date(2026, 3, 31),
            "CALENDAR_INVALID: bad date",
        ),
        (
            [{"date": "24/11/2026", "open": "09:30", "close": "16:00"}],
            dt.date(2026, 11, 22),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: bad date",
        ),
        (
            [],
            dt.datetime(2026, 11, 22, tzinfo=ET),
            dt.date(2026, 11, 30),
            "CALENDAR_INVALID: a datetime where a date belongs",
        ),
        ([], dt.date(2026, 11, 22), "2026-11-31", "CALENDAR_INVALID: bad date"),
        ([], 20261122, dt.date(2026, 11, 30), "CALENDAR_INVALID: bad date"),
    ],
)
def test_calendar_refusal_says_exactly_why(
    rows: list[dict[str, str]], start: object, end: object, message: str
) -> None:
    with pytest.raises(CalendarError) as e:
        Calendar(rows, start, end)  # type: ignore[arg-type]
    assert e.value.codes == ("CALENDAR_INVALID",) and str(e.value) == message


def test_calendar_session_for_refuses_a_datetime_or_a_string_and_names_the_range() -> None:
    for bad in (dt.datetime(2026, 11, 24, 10, 0, tzinfo=ET), "2026-11-24", None):
        with pytest.raises(CalendarError) as e:
            CAL.session_for(bad)  # type: ignore[arg-type]
        assert str(e.value) == "CALENDAR_INVALID: a date, not a datetime"
    with pytest.raises(CalendarError) as e:
        CAL.session_for(dt.date(2026, 11, 21))
    assert str(e.value) == "CALENDAR_NOT_COVERED: 2026-11-21 is outside 2026-11-22..2026-11-30"
    assert CAL.session_for(dt.date(2026, 11, 22)) is None  # the first covered day, a Sunday


def test_occ_expiry_reads_every_field_and_refuses_with_a_code() -> None:
    assert occ_expiry("SPY270115P00450000") == dt.date(2027, 1, 15)
    assert occ_expiry("A300301C00001000") == dt.date(2030, 3, 1)
    for bad in ("ABCD261327C00100000", "ABCD260230C00100000"):
        with pytest.raises(CalendarError) as e:
            occ_expiry(bad)
        assert str(e.value) == "OCC_MALFORMED: bad date"
    for bad2 in ("abcd261127C00100000", "ABCD261127X00100000", "", 261127):
        with pytest.raises(CalendarError) as e:
            occ_expiry(bad2)  # type: ignore[arg-type]
        assert str(e.value) == "OCC_MALFORMED" and e.value.detail == ""


def test_skew_monitor_defaults_and_limits_on_the_edge() -> None:
    m = SkewMonitor()
    assert (m.max_s, m.max_age_s) == (2.0, 120.0)
    edge = SkewMonitor(max_s=2.0, max_age_s=600.0)
    assert (edge.max_s, edge.max_age_s) == (2.0, 600.0)
    tiny = SkewMonitor(max_s=0.001, max_age_s=0.001)
    assert (tiny.max_s, tiny.max_age_s) == (0.001, 0.001)
    for max_s, max_age_s in ((2.0001, 60.0), (-1.0, 60.0), (1.0, 600.0001), (1.0, 0.0), (1.0, -1.0)):
        with pytest.raises(ValueError, match=r"^skew limit must be in \(0, 2\] s and sample age in \(0, 600\] s$"):
            SkewMonitor(max_s=max_s, max_age_s=max_age_s)


def test_skew_monitor_default_sample_age_is_120_seconds() -> None:
    mono = Mono()
    m = SkewMonitor(monotonic=mono)
    t = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    mono.t = 1000.0
    assert m.observe(t, t) == 0.0
    mono.t = 1120.0
    assert m.check() == 0.0
    mono.t = 1120.5
    with pytest.raises(ClockError) as e:
        m.check()
    assert str(e.value) == "CLOCK_SKEW: the last clock comparison is stale"


def test_skew_monitor_exact_limit_passes_and_the_sign_is_host_minus_broker() -> None:
    mono = Mono()
    m = SkewMonitor(max_s=2.0, max_age_s=60.0, monotonic=mono)
    broker = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    mono.t = 100.0
    assert m.observe(broker, broker + dt.timedelta(seconds=2)) == 2.0
    assert m.observe(broker, broker - dt.timedelta(seconds=2)) == -2.0
    mono.t = 160.0
    assert m.check() == -2.0  # exactly max_age_s old is still fresh
    with pytest.raises(ClockError) as e:
        m.observe(broker, broker + dt.timedelta(seconds=2.5))
    assert str(e.value) == "CLOCK_SKEW: host and broker clocks differ by 2.500 s"
    with pytest.raises(ClockError) as e:
        m.check()
    assert str(e.value) == "CLOCK_SKEW: host and broker clocks differ by 2.500 s"


def test_skew_monitor_messages_for_no_sample_and_naive_times() -> None:
    m = SkewMonitor(monotonic=Mono())
    with pytest.raises(ClockError) as e:
        m.check()
    assert str(e.value) == "CLOCK_SKEW: no clock comparison yet"
    aware = dt.datetime(2026, 12, 1, 15, 0, tzinfo=dt.UTC)
    naive = dt.datetime(2026, 12, 1, 15, 0)
    with pytest.raises(ClockError) as e:
        m.observe(aware, naive)
    assert str(e.value) == "CLOCK_NAIVE: host time has no time zone"
    with pytest.raises(ClockError) as e:
        m.observe(naive, aware)
    assert str(e.value) == "CLOCK_NAIVE: broker time has no time zone"


def test_macro_row_returns_every_field_stripped() -> None:
    row = {
        "date": " 2026-12-09 ",
        "time_et": " 08:30 ",
        "type": " cpi ",
        "severity": " medium ",
        "policy": " reduce ",
    }
    assert parse_macro_row(row) == MacroEvent(dt.datetime(2026, 12, 9, 8, 30, tzinfo=ET), "cpi", "medium", "reduce")
    for sev in ("high", "medium", "low"):
        assert parse_macro_row({**GOOD, "severity": sev}).severity == sev
    for pol in ("skip", "blackout_window", "reduce"):
        assert parse_macro_row({**GOOD, "policy": pol}).policy == pol
    assert parse_macro_row({**GOOD, "type": "ab"}).kind == "ab"
    assert parse_macro_row({**GOOD, "type": "a" * 40}).kind == "a" * 40


@pytest.mark.parametrize(
    ("over", "line", "detail"),
    [
        ({"time_et": ""}, 0, "row: missing time_et"),
        ({"date": None, "time_et": ""}, 3, "row 3: missing date,time_et"),
        ({"severity": None, "policy": ""}, 1, "row 1: missing severity,policy"),
        ({"type": ""}, 0, "row: missing type"),
        ({"time_et": "2pm"}, 7, "row 7: bad date or time"),
        ({"date": "2026-13-01"}, 0, "row: bad date or time"),
        ({"date": "09/12/2026"}, 0, "row: bad date or time"),
        ({"type": "FOMC!"}, 2, "row 2: bad type"),
        ({"type": "a"}, 0, "row: bad type"),
        ({"type": "a" * 41}, 0, "row: bad type"),
        ({"severity": "huge"}, 0, "row: unknown severity"),
        ({"severity": "HIGH"}, 0, "row: unknown severity"),
        ({"policy": "maybe"}, 4, "row 4: unknown policy"),
        ({"policy": "SKIP"}, 0, "row: unknown policy"),
    ],
)
def test_pr725_macro_row_refusal_names_the_row_and_the_field(over: dict[str, object], line: int, detail: str) -> None:
    with pytest.raises(MacroRowError) as e:
        if line:
            parse_macro_row({**GOOD, **over}, line)
        else:
            parse_macro_row({**GOOD, **over})
    assert e.value.codes == ("MACRO_ROW_UNREADABLE",) and e.value.detail == detail


def test_pr725_macro_row_that_is_not_a_mapping() -> None:
    with pytest.raises(MacroRowError) as e:
        parse_macro_row(["2026-12-09", "14:00"], 5)  # type: ignore[arg-type]
    assert str(e.value) == "MACRO_ROW_UNREADABLE: row 5: not a mapping"


def test_pr725_macro_rows_are_numbered_from_one() -> None:
    assert parse_macro_rows([GOOD, GOOD]) == [parse_macro_row(GOOD)] * 2
    assert parse_macro_rows([]) == []
    with pytest.raises(MacroRowError) as e:
        parse_macro_rows([GOOD, {**GOOD, "time_et": "??"}, GOOD])
    assert e.value.detail == "row 2: bad date or time"
    with pytest.raises(MacroRowError) as e:
        parse_macro_rows([{**GOOD, "policy": "x"}])
    assert e.value.detail == "row 1: unknown policy"


def test_pr725_macro_csv_returns_the_events_in_order(tmp_path: Path) -> None:
    p = tmp_path / "macro.csv"
    p.write_text(
        "policy,severity,type,time_et,date,note\n"
        "skip,high,nfp,08:30,2026-12-04,a, b\n"
        "reduce,low,cpi,08:30,2026-12-10,\n",
        encoding="utf-8",
    )
    assert load_macro_csv(p) == [
        MacroEvent(dt.datetime(2026, 12, 4, 8, 30, tzinfo=ET), "nfp", "high", "skip"),
        MacroEvent(dt.datetime(2026, 12, 10, 8, 30, tzinfo=ET), "cpi", "low", "reduce"),
    ]


def test_pr725_macro_csv_refusals_say_exactly_why(tmp_path: Path) -> None:
    p = tmp_path / "macro.csv"
    p.write_text("date,type,severity,policy\n2026-12-09,cpi,high,skip\n")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert str(e.value) == "MACRO_ROW_UNREADABLE: header lacks a required column"
    p.write_text("")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert str(e.value) == "MACRO_ROW_UNREADABLE: header lacks a required column"
    p.write_text("date,time_et,type,severity,policy\n2026-12-09,08:30,cpi\n")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert str(e.value) == "MACRO_ROW_UNREADABLE: row 1: missing severity,policy"
    p.write_text("date,time_et,type,severity,policy\n")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert str(e.value) == "MACRO_FILE_EMPTY: a macro file with no rows removes every blackout"
    p.write_bytes(b"date,time_et,type,severity,policy\n2026-12-09,14:00,cpi,high,skip\xff\n")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert str(e.value) == "MACRO_FILE_UNREADABLE: not UTF-8"
    p.write_text("date,time_et,type,severity,policy\n2026-12-09,14:00,cpi,high," + "x" * 200_000 + "\n")
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(p)
    assert str(e.value) == "MACRO_ROW_UNREADABLE: malformed CSV"
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(tmp_path / "missing.csv")
    assert str(e.value) == "MACRO_FILE_UNREADABLE: FileNotFoundError"
    with pytest.raises(MacroRowError) as e:
        load_macro_csv(tmp_path)
    assert e.value.codes == ("MACRO_FILE_UNREADABLE",) and e.value.detail in ("IsADirectoryError", "PermissionError")


def test_pr725_macro_csv_keeps_a_quoted_newline_inside_one_field(tmp_path: Path) -> None:
    p = tmp_path / "macro.csv"
    p.write_bytes(b'date,time_et,type,severity,policy,note\r\n2026-12-09,14:00,cpi,high,skip,"a\r\nb"\r\n')
    assert len(load_macro_csv(p)) == 1


@pytest.fixture
def tokyo_host_zone() -> Iterator[None]:
    """The process's local zone moved off UTC (and off New York) for one test, then put back. A POSIX zone string,
    so the test needs no tzdata."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = "JST-9"
    time.tzset()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()


def test_storage_form_stays_utc_when_the_host_zone_is_not(tokyo_host_zone: None) -> None:
    """Mutation survivor `clock.x_to_utc_iso__mutmut_1`: `astimezone(None)` converts to the host's zone, which is UTC
    on the CI runner and in the image, so the earlier tests could not tell the two apart. Rule 11: storage is UTC
    whatever the host's clock says."""
    assert to_utc_iso(dt.datetime(2026, 12, 1, 9, 30, tzinfo=ET)) == "2026-12-01T14:30:00+00:00"
    assert to_utc_iso(dt.datetime(2026, 12, 1, 23, 30, tzinfo=dt.UTC)) == "2026-12-01T23:30:00+00:00"
    assert to_utc_iso(dt.datetime(2026, 12, 2, 8, 30, tzinfo=dt.timezone(dt.timedelta(hours=9)))).endswith("+00:00")
