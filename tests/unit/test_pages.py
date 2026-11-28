from __future__ import annotations

import datetime as dt
import json
import threading
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr

from quantdesk_core import sanitise
from quantdesk_core.alerts import Alerts, Pager, relay_url_from
from quantdesk_core.config import ConfigError
from quantdesk_core.hc import HealthChecks
from quantdesk_core.sanitise import PAGE_CHARS, code, count, exc_name, pct, r_multiple, render, scrub
from tests.unit.helpers import FAKE_LIVE_ACCOUNT, FAKE_PAPER_ACCOUNT

HOSTILE = [
    "ABCD filled 100 @ 191.23",
    "bought $ABCD at 191 limit 190.5 stop 188",
    f"account {FAKE_LIVE_ACCOUNT} and {FAKE_PAPER_ACCOUNT} and 123456789012",
    "loss US$1,250.50 or 300 USD or 12 dollars",
    "see https://api.example.com/v2/orders?id=1 or /var/lib/quantdesk/journal.jsonl",
    "ABCD261218C00200000 and ABCD 261218P00150000",
    "mail owner@example.com",
    "BRK.B and SPY and QQQ",
    'quotes "x" <b> {json} [list] = \\ $',
    "order 191.23 Rejected and 188.40 Risk and 190.5Rx and 187.25.",
]


# ---- PR #637: no symbol, price or account number in a page -------------------------------------------------------


@pytest.mark.parametrize("text", HOSTILE)
def test_pr637_page_strips_symbols_prices_accounts(text: str) -> None:
    out = scrub(text)
    for leak in (
        "ABCD",
        "191.23",
        "191",
        "190.5",
        "188",
        FAKE_LIVE_ACCOUNT,
        FAKE_PAPER_ACCOUNT,
        "123456789012",
        "1,250.50",
        "300 USD",
        "example.com",
        "/var/lib",
        "261218",
        "BRK",
        "SPY",
        "QQQ",
        "owner@",
    ):
        assert leak not in out, (leak, out)
    assert PAGE_CHARS.fullmatch(out)


def test_pr637_page_keeps_codes_times_r_and_percent() -> None:
    text = (
        f"gateway {code('JOURNAL_FAILURE')} at 09:30 ET on 2026-12-01: {count(3)} entries off, "
        f"{r_multiple(1.25)} today, {pct(-0.031)}, version 0.1.0"
    )
    assert scrub(text) == text
    assert "journal_failure" in text and "+1.25R" in text and "-3%" in text


@given(st.text(max_size=200))
def test_pr637_scrub_output_is_always_page_safe(text: str) -> None:
    out = scrub(text)
    assert PAGE_CHARS.fullmatch(out)
    assert scrub(out) == out


@given(st.from_regex(r"[A-Z]{1,5}", fullmatch=True), st.decimals(min_value=1, max_value=99999, places=2))
def test_pr637_any_symbol_and_price_pair_is_stripped(sym: str, price: Decimal) -> None:
    out = scrub(f"{sym} {price} Rejected")
    if sym not in sanitise.ALLOWED_CAPS:
        assert sym not in out.split()
    assert str(price) not in out


def test_guards_never_let_a_large_number_or_text_through() -> None:
    assert count(123456789) == "?" and count(True) == "?" and count("12") == "?"
    assert code("journal failure") == "unknown"
    assert r_multiple(float("nan")) == "?" and r_multiple(-0.0001) == "+0.00R"
    assert exc_name(ValueError("/secret/path")) == "ValueError"
    assert render("t" * 500, "m")[0] == "t" * sanitise.TITLE_MAX


# ---- ntfy --------------------------------------------------------------------------------------------------------


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_alerts_send_only_scrubbed_text(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200)

    a = Alerts(tmp_path, SecretStr("topic-x"), client=_client(ok))
    assert a.notify("ABCD stop missing", f"account {FAKE_LIVE_ACCOUNT} at 191.23", priority=5)
    body = seen[0].content.decode()
    assert "ABCD" not in seen[0].headers["Title"] and FAKE_LIVE_ACCOUNT not in body and "191.23" not in body
    assert seen[0].url.path == "/topic-x" and seen[0].headers["Priority"] == "5"


def test_alerts_spool_when_offline_and_flush_in_order(tmp_path: Path) -> None:
    up = {"v": False}
    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if not up["v"]:
            raise httpx.ConnectError("down")
        sent.append(req.content.decode())
        return httpx.Response(200)

    a = Alerts(tmp_path, SecretStr("t"), client=_client(handler))
    assert not a.notify("one", "first")
    assert not a.notify("two", "second")
    up["v"] = True
    assert a.flush() == 2
    assert sent == ["first", "second"]


def test_alerts_drop_stale_low_priority_pages(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=2)).isoformat()
    (spool / "0001-a.json").write_text(json.dumps({"id": "a", "at": old, "title": "t", "message": "m", "priority": 2}))
    (spool / "0002-b.json").write_text(json.dumps({"id": "b", "at": old, "title": "t", "message": "m", "priority": 5}))
    (spool / "0003-c.json").write_text("{not json")
    a = Alerts(tmp_path, SecretStr("t"), client=_client(lambda r: httpx.Response(200)))
    assert a.flush() == 1


def test_alerts_fire_once_and_resolve_once(tmp_path: Path) -> None:
    n = {"v": 0}

    def ok(req: httpx.Request) -> httpx.Response:
        n["v"] += 1
        return httpx.Response(200)

    a = Alerts(tmp_path, SecretStr("t"), client=_client(ok))
    assert a.fire("k", "t", "m") and not a.fire("k", "t", "m")
    assert a.resolve("k", "t", "m") and not a.resolve("k", "t", "m")
    assert a.once_per_day("d", "t", "m", day=dt.date(2026, 12, 1))
    assert not a.once_per_day("d", "t", "m", day=dt.date(2026, 12, 1))
    assert n["v"] == 3


def test_alerts_never_follow_a_redirect_and_never_raise(tmp_path: Path) -> None:
    a = Alerts(
        tmp_path, SecretStr("t"), client=_client(lambda r: httpx.Response(302, headers={"location": "https://x"}))
    )
    assert a.notify("t", "m") is False

    def boom(req: httpx.Request) -> httpx.Response:
        raise RuntimeError("anything")

    assert Alerts(tmp_path, SecretStr("t"), client=_client(boom)).notify("t", "m") is False


@pytest.mark.parametrize("server", ["http://ntfy.sh", "https://u:p@ntfy.sh", "https://ntfy.sh/?x=1", "ftp://x"])
def test_alerts_refuse_a_server_that_is_not_plain_https(tmp_path: Path, server: str) -> None:
    with pytest.raises(ValueError):
        Alerts(tmp_path, SecretStr("t"), server=server)


def test_alerts_topic_comes_from_a_secret_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        Alerts.from_secrets(tmp_path / "state", secrets_dir=tmp_path)
    (tmp_path / "qd_ntfy_topic").write_text("topic-from-file\n")
    a = Alerts.from_secrets(tmp_path / "state", secrets_dir=tmp_path)
    assert "topic-from-file" not in repr(a.__dict__)


def test_pager_never_blocks_and_counts_drops(tmp_path: Path) -> None:
    gate = threading.Event()

    def slow(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        return httpx.Response(200)

    p = Pager(Alerts(tmp_path, SecretStr("t"), client=_client(slow)), maxsize=1)
    for i in range(5):
        p.fire(f"k{i}", "t", "m")
    assert p.dropped >= 3
    gate.set()
    p.close(5)


# ---- healthchecks.io ---------------------------------------------------------------------------------------------


def test_hc_ping_urls_and_scrubbed_bodies() -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200)

    hc = HealthChecks(SecretStr("pk"), "gw-1", client=_client(ok))
    assert hc.ping("qd-gateway", "fail", f"ABCD at 191.23 {FAKE_LIVE_ACCOUNT}")
    assert seen[0].url.path == "/pk/qd-gateway/fail"
    body = seen[0].content.decode()
    assert body.startswith("host gw-1") and "ABCD" not in body and "191.23" not in body
    assert hc.heartbeat() and seen[1].url.path == "/pk/qd-host-gw-1"
    assert not hc.ping("Bad Slug") and not hc.ping("ok", "bogus")


def test_hc_never_raises() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    hc = HealthChecks(SecretStr("pk"), "gw-1", client=_client(boom))
    assert hc.ping("qd-gateway") is False
    hc.ping_async("qd-gateway").join(5)


# ---- relay mode (QD_ALERT_RELAY_URL): engines with no egress page through quantdesk-api ----------------------------

RELAY = "http://api:8000/internal/alerts"


def test_relay_used_when_set(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202)

    url = relay_url_from({"QD_ALERT_RELAY_URL": RELAY})
    assert url == RELAY
    a = Alerts(tmp_path, SecretStr("topic-x"), client=_client(ok), relay_url=url)
    assert a.fire("gateway:latch", "latch on", "entries off", priority=5)
    assert len(seen) == 1 and str(seen[0].url) == RELAY
    body = json.loads(seen[0].content)
    assert set(body) == {"key", "priority", "title", "message", "at"}
    assert body["key"] == "gateway:latch" and body["priority"] == 5
    assert "topic-x" not in seen[0].content.decode()
    assert not a.fire("gateway:latch", "latch on", "entries off")  # once per key, as for ntfy
    assert len(seen) == 1


def test_ntfy_used_when_relay_unset(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200)

    for settings in ({}, {"QD_ALERT_RELAY_URL": ""}, {"QD_ALERT_RELAY_URL": "  "}):
        assert relay_url_from(settings) is None
    a = Alerts(tmp_path, SecretStr("topic-x"), client=_client(ok), relay_url=relay_url_from({}))
    assert a.notify("t", "m")
    assert seen[0].url.host == "ntfy.sh" and seen[0].url.path == "/topic-x"


def test_relay_body_is_sanitised_first(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200)

    a = Alerts.for_relay(tmp_path, RELAY, client=_client(ok))
    assert a.notify("ABCD stop missing", f"account {FAKE_LIVE_ACCOUNT} at 191.23", priority=5, key="stop:ABCD")
    body = json.loads(seen[0].content)
    for leak in ("ABCD", FAKE_LIVE_ACCOUNT, "191.23"):
        assert leak not in seen[0].content.decode()
    assert all(PAGE_CHARS.fullmatch(body[k]) for k in ("title", "message", "key"))


def test_failed_relay_spools_and_flushes_to_the_relay(tmp_path: Path) -> None:
    up = {"v": False}
    sent: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == RELAY
        if not up["v"]:
            return httpx.Response(503)
        sent.append(json.loads(req.content))
        return httpx.Response(200)

    a = Alerts.for_relay(tmp_path, RELAY, client=_client(handler))
    assert not a.notify("one", "first", key="k1")
    assert len(list((tmp_path / "spool").glob("*.json"))) == 1
    up["v"] = True
    assert a.flush() == 1
    assert sent[0]["key"] == "k1" and sent[0]["message"] == "first"


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/internal/alerts",
        "http://10.0.0.5:8000/x",
        "ftp://api/x",
        "http://u:p@api/x",
        "http://api:8000/x?y=1",
        "http://api:8000",
        "api:8000/x",
    ],
)
def test_relay_must_be_an_internal_url(tmp_path: Path, url: str) -> None:
    with pytest.raises(ValueError):
        relay_url_from({"QD_ALERT_RELAY_URL": url})
    with pytest.raises(ValueError):
        Alerts.for_relay(tmp_path, url)


def test_no_topic_and_no_relay_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Alerts(tmp_path, None)
