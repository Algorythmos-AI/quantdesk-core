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
        ("@calendar.macro", "(host)"),
    ],
)
def test_hosts_and_look_alikes_are_still_scrubbed(text: str, want: str) -> None:
    assert scrub(f"see {text} now") == f"see {want} now"


def test_secrets_are_still_scrubbed_next_to_a_family() -> None:
    out = scrub("calendar.macro: 1 failed; token 123456789:AAbbCCddEEffGGhhIIjjKKll at hc-ping.com/key")
    assert out.startswith("calendar.macro: 1 failed;")
    assert "AAbbCC" not in out and "hc-ping" not in out and "123456789" not in out
