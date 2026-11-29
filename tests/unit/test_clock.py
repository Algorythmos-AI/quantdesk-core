from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest

from quantdesk_core.clock import (
    ET,
    Calendar,
    CalendarError,
    ClockError,
    MacroRowError,
    SkewMonitor,
    is_expiry_day,
    last_trading_day,
    load_macro_csv,
    ny_now,
    occ_expiry,
    parse_macro_row,
    parse_macro_rows,
    parse_ts,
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
