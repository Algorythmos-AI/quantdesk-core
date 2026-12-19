"""The scrubber keeps the pipeline checks' data-family names (`calendar.macro`, `options.present`) and still removes
every host, URL, path and secret. Before the fix every family but `options.built_from` was scrubbed to `(host)`, so a
pipeline-check page said "(host): 1 failed" and the owner could not tell which family failed."""

from __future__ import annotations

import pytest

from quantdesk_core.sanitise import DATA_FAMILIES, is_page_safe, render, scrub

# options-clone `pipeline_check.FAMILIES` at fc8bd27
CLONE_FAMILIES = (
    "data.reachable",
    "data.snapshot",
    "options.present",
    "options.session",
    "options.built_from",
    "options.tape",
    "options.close",
    "options.levels",
    "options.listing",
    "focus.present",
    "focus.premarket",
    "focus.tradeable",
    "focus.earnings",
    "radar.present",
    "radar.date",
    "radar.fresh",
    "radar.close",
    "radar.premarket",
    "calendar.macro",
    "calendar.earnings",
    "calendar.sessions",
)


def test_every_pipeline_check_family_is_known() -> None:
    assert set(CLONE_FAMILIES) <= DATA_FAMILIES
    assert all(is_page_safe(f) for f in DATA_FAMILIES)


@pytest.mark.parametrize("fam", CLONE_FAMILIES)
def test_a_data_family_name_survives_the_scrubber(fam: str) -> None:
    msg = f"Session 2026-10-20, pre-open. {fam}: 1 failed; {fam}: 2 failed. The run's report has the detail."
    assert scrub(msg) == msg
    assert render(f"Pipeline check pre-open: {fam}", msg) == (f"Pipeline check pre-open: {fam}", msg)
    assert is_page_safe(msg)


def test_the_page_pipeline_check_sends_reads_as_written() -> None:
    msg = "Session 2026-10-21, after-close. calendar.macro: 1 failed; calendar.earnings: 1 failed. The run's report has the detail."
    assert scrub(msg) == msg


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("hc-ping.com/abcdef0123", "(host)"),
        ("api.alpaca.markets", "(host)"),
        ("api.alpaca.markets:443", "(host):443"),
        ("calendar.macro/secretpath", "(host)"),  # a family name with a path is a host path
        ("x.calendar.macro", "(host)"),  # a longer name is not the family
        ("calendar.macro.com", "(host)"),
        ("Calendar.Macro", "(host)"),  # exact, lower case only
        ("calendar.macros", "(host)"),
        ("radar.date.example", "(host)"),
        ("https://calendar.macro/x", "(url)"),
        ("evil.radar", "(host)"),
        ("data.io", "(host)"),
        ("calendar.macro.c0m", "(host).c0m"),
        ("calendar.macro:443", "(host):443"),
        ("calendar.macro.x", "(host).x"),
        ("@calendar.macro", "(host)"),
    ],
)
def test_hosts_and_look_alikes_are_still_scrubbed(text: str, want: str) -> None:
    assert scrub(f"see {text} now") == f"see {want} now"


def test_secrets_are_still_scrubbed_next_to_a_family() -> None:
    out = scrub("calendar.macro: 1 failed; token 123456789:AAbbCCddEEffGGhhIIjjKKll at hc-ping.com/key")
    assert out.startswith("calendar.macro: 1 failed;")
    assert "AAbbCC" not in out and "hc-ping" not in out and "123456789" not in out


# ---- review of #16 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "msg",
    [
        "PAPER: execution: 1 order refused; account_not_paper",
        "PAPER: Pipeline check pre-open: calendar.macro: 1 failed",
        "PAPER: kill state 3 at 09:31 ET",
    ],
)
def test_a_paper_page_prefix_survives(msg: str) -> None:
    """Paper pages start "PAPER: " (D-032 6.3, owner Q9); live pages carry no prefix. The word is in ALLOWED_CAPS."""
    assert scrub(msg) == msg
    assert is_page_safe(msg)


def test_symbols_are_still_scrubbed_after_the_paper_prefix() -> None:
    assert scrub("PAPER: AAPL filled 450 x 10 at 187.25") == "PAPER: (sym) filled (n) x 10 (n)"
    assert scrub("PAPER: $NVDA stop hit") == "PAPER: (sym) stop hit"
    assert scrub("PAPERS: x") == "(sym): x"
    assert scrub("paper: x") == "paper: x"


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("see 10.0.0.1 now", "see (host) now"),
        ("ip 8.8.8.8.", "ip (host)."),
        ("at 192.168.1.20:8080.", "at (host):8080."),
        ("(127.0.0.1)", "((host))"),
        ("my_host.example.com", "(host)"),
        ("x qd_api.internal y", "x (host) y"),
        ("db_1.qd_net.local", "(host)"),
        ("https://my_host.example.com/x", "(url)"),
    ],
)
def test_ipv4_and_underscore_hosts_are_scrubbed(text: str, want: str) -> None:
    assert scrub(text) == want


@pytest.mark.parametrize("fam", CLONE_FAMILIES)
def test_a_family_in_brackets_survives(fam: str) -> None:
    for msg in (f"({fam})", f"failed ({fam}); next", f"{fam}, {fam}.", f"{fam}; {fam}"):
        assert scrub(msg) == msg, msg


def test_versions_and_codes_are_not_hosts() -> None:
    for msg in ("journal_failure: 2", "core 0.4.0", "v1.2.3", "options.built_from: 1 failed"):
        assert scrub(msg) == msg


@pytest.mark.parametrize(
    "msg",
    [
        "calendar.macro) next",  # the family starts the text: the walk back stops at 0
        "x (radar.date",  # the family ends the text: the walk forward stops at the end
        "(data.snapshot.",  # a full stop after the family is not part of it
        "(focus.earnings)",
        "a (options.tape) b",
        "(radar.premarket), (data.reachable)",
        "calendar.macro:",
        "calendar.macro: 1",
        "radar.date.",
    ],
)
def test_family_boundaries_exact(msg: str) -> None:
    assert scrub(msg) == msg


@pytest.mark.parametrize(
    ("msg", "want"),
    [
        ("(xcalendar.macro)", "((host))"),  # glued letters make another name
        ("(calendar.macrox)", "((host))"),
        ("(calendar.macro_x)", "(calendar.macro_x)"),  # not a host (no TLD-like last label), not a family either
        ("(a.calendar.macro)", "((host))"),
        ("(macro)", "((sym))"),  # a family's last word alone is still a ticker shape
        ("(calendar)", "(calendar)"),
        ("calendar.macro:x", "(host):x"),
        ("calendar.macro.x", "(host).x"),
        ("calendar.macro:.", "(host):."),
    ],
)
def test_family_look_alikes_exact(msg: str, want: str) -> None:
    assert scrub(msg) == want


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("see 10.0.0.1.aapl now", "see (host) now"),  # an address glued to a label is a host name, all of it
        ("see 10.0.0.1.internal now", "see (host) now"),
        ("ip 8.8.8.8. next", "ip (host). next"),
        ("ip 8.8.8.8.", "ip (host)."),
    ],
)
def test_ipv4_glued_to_a_label_leaves_nothing(text: str, want: str) -> None:
    assert scrub(text) == want
