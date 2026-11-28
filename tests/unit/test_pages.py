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
from quantdesk_core.publish import KEY_HEADER, SIG_HEADER, TS_HEADER, verify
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
    sent = json.loads(seen[0].content)
    raw = seen[0].content.decode()
    assert "ABCD" not in raw and FAKE_LIVE_ACCOUNT not in raw and "191.23" not in raw
    assert sent["topic"] == "topic-x" and sent["priority"] == 5
    assert seen[0].url.path == "/" and "topic-x" not in str(seen[0].url)  # the topic is never in the URL (R6)


def test_alerts_spool_when_offline_and_flush_in_order(tmp_path: Path) -> None:
    up = {"v": False}
    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if not up["v"]:
            raise httpx.ConnectError("down")
        sent.append(json.loads(req.content)["message"])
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


# ---- relay mode (QD_ALERT_RELAY_URL): engines with no egress page through quantdesk-api, signed -------------------

RELAY = "http://api:8000/internal/alerts"
KEY_ID = "gap-hunter"
PUB_KEY = SecretStr("p" * 32)
KEYS = {KEY_ID: PUB_KEY}


class Clock:
    def __init__(self, t: float = 1764421800.2) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _relay(tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response], clock: Clock | None = None) -> Alerts:
    return Alerts.for_relay(tmp_path, RELAY, KEY_ID, PUB_KEY, client=_client(handler), clock=clock or Clock())


def test_relay_used_when_set(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202)

    url = relay_url_from({"QD_ALERT_RELAY_URL": RELAY})
    assert url == RELAY
    a = Alerts(
        tmp_path,
        SecretStr("topic-x"),
        client=_client(ok),
        relay_url=url,
        relay_key_id=KEY_ID,
        relay_key=PUB_KEY,
        clock=Clock(),
    )
    assert a.fire("gateway:latch", "latch on", "entries off", priority=5)
    assert len(seen) == 1 and str(seen[0].url) == RELAY
    body = json.loads(seen[0].content)
    assert set(body) == {"key", "priority", "title", "message", "at"}
    assert body["key"] == "gateway:latch" and body["priority"] == 5
    assert "topic-x" not in seen[0].content.decode()
    assert not a.fire("gateway:latch", "latch on", "entries off")  # once per key, as for ntfy
    assert len(seen) == 1


def test_relay_request_carries_a_signature_the_api_verify_accepts(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202)

    assert _relay(tmp_path, ok).notify("latch on", "entries off", priority=5, key="gateway:latch")
    req = seen[0]
    h = dict(req.headers)
    assert h[TS_HEADER] == "1764421800" and h[KEY_HEADER] == KEY_ID and h[SIG_HEADER].startswith("sha256=")
    assert verify(req.content, h, KEYS, now=1764421805) == KEY_ID
    assert verify(req.content + b" ", h, KEYS, now=1764421805) == ""
    assert verify(req.content, h, {KEY_ID: SecretStr("other" * 8)}, now=1764421805) == ""


def test_relay_spool_flush_re_signs_at_a_later_second(tmp_path: Path) -> None:
    up = {"v": False}
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == RELAY
        seen.append(req)
        return httpx.Response(200 if up["v"] else 503)

    clock = Clock()
    a = _relay(tmp_path, handler, clock)
    assert not a.notify("one", "first", key="k1")  # signed at 1764421800, refused, spooled
    assert len(list((tmp_path / "spool").glob("*.json"))) == 1
    assert a.flush() == 0  # same clock second: still a later ts
    up["v"] = True
    assert a.flush() == 1
    stamps = [int(r.headers[TS_HEADER]) for r in seen]
    assert stamps == [1764421800, 1764421801, 1764421802]  # every send its own second
    for r in seen:
        assert verify(r.content, dict(r.headers), KEYS, now=1764421802) == KEY_ID
    assert json.loads(seen[-1].content)["key"] == "k1" and json.loads(seen[-1].content)["message"] == "first"


def test_ntfy_used_when_relay_unset(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200)

    for settings in ({}, {"QD_ALERT_RELAY_URL": ""}, {"QD_ALERT_RELAY_URL": "  "}):
        assert relay_url_from(settings) is None
    a = Alerts(tmp_path, SecretStr("topic-x"), client=_client(ok), relay_url=relay_url_from({}))
    assert a.notify("t", "m")
    assert seen[0].url.host == "ntfy.sh" and json.loads(seen[0].content)["topic"] == "topic-x"
    assert TS_HEADER not in seen[0].headers


def test_relay_body_is_sanitised_first(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200)

    a = _relay(tmp_path, ok)
    assert a.notify("ABCD stop missing", f"account {FAKE_LIVE_ACCOUNT} at 191.23", priority=5, key="stop:ABCD")
    body = json.loads(seen[0].content)
    for leak in ("ABCD", FAKE_LIVE_ACCOUNT, "191.23"):
        assert leak not in seen[0].content.decode()
    assert all(PAGE_CHARS.fullmatch(body[k]) for k in ("title", "message", "key"))


def test_failed_relay_spools_and_flushes_to_the_relay(tmp_path: Path) -> None:
    up = {"v": False}
    sent: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if not up["v"]:
            raise httpx.ConnectError("api down")
        sent.append(json.loads(req.content))
        return httpx.Response(200)

    a = _relay(tmp_path, handler)
    assert not a.notify("one", "first", key="k1")
    assert len(list((tmp_path / "spool").glob("*.json"))) == 1
    up["v"] = True
    assert a.flush() == 1
    assert sent[0]["key"] == "k1" and sent[0]["message"] == "first"


def test_relay_key_comes_from_the_publish_secret_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        Alerts.for_relay_from_secrets(tmp_path / "state", RELAY, KEY_ID, secrets_dir=tmp_path)
    (tmp_path / "qd_publish_key").write_text("k" * 32 + "\n")
    a = Alerts.for_relay_from_secrets(tmp_path / "state", RELAY, KEY_ID, secrets_dir=tmp_path)
    assert a.relay_url == RELAY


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
        Alerts.for_relay(tmp_path, url, KEY_ID, PUB_KEY)


def test_no_topic_and_no_relay_is_refused_and_a_relay_needs_its_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Alerts(tmp_path, None)
    with pytest.raises(ValueError):
        Alerts(tmp_path, None, relay_url=RELAY)
    with pytest.raises(ValueError):
        Alerts.for_relay(tmp_path, RELAY, "Bad Key Id", PUB_KEY)


# ---- review fixes: logs, clients, latching, relay hosts, scrubber ----------------------------------------------


def test_r6_no_key_or_topic_in_any_log_line(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    from quantdesk_core.config import http_client

    http_client(1.0).close()  # sets httpx and httpcore to WARNING
    caplog.set_level(logging.DEBUG)
    ok = _client(lambda r: httpx.Response(200))
    HealthChecks(SecretStr("PINGKEY123"), "gw-1", client=ok).heartbeat()
    Alerts(tmp_path, SecretStr("TOPIC123"), client=ok).notify("t", "m")
    assert "PINGKEY123" not in caplog.text and "TOPIC123" not in caplog.text
    logging.getLogger("httpx").setLevel(logging.NOTSET)  # control: without the guard the key does leak
    try:
        HealthChecks(SecretStr("PINGKEY123"), "gw-1", client=ok).heartbeat()
        assert "PINGKEY123" in caplog.text
    finally:
        http_client(1.0).close()
    assert "PINGKEY123" not in repr(HealthChecks(SecretStr("PINGKEY123"), "gw-1", client=ok))


def test_r7_default_clients_ignore_the_environment_and_refuse_redirects(tmp_path: Path) -> None:
    a = Alerts(tmp_path, SecretStr("t"))
    h = HealthChecks(SecretStr("k"), "gw-1")
    r = Alerts.for_relay(tmp_path, RELAY, KEY_ID, PUB_KEY)
    for c in (a._client, h._client, r._client):
        assert c.follow_redirects is False and c.trust_env is False


def _dead_spool(tmp_path: Path) -> Path:
    root = tmp_path / "state"
    root.mkdir()
    (root / "spool").write_text("not a folder")  # the spool cannot be created
    return root


def test_r11_unspoolable_priority_5_page_raises_and_is_not_latched(tmp_path: Path) -> None:
    from quantdesk_core.alerts import PageLostError

    root = _dead_spool(tmp_path)
    up = {"v": False}

    def h(req: httpx.Request) -> httpx.Response:
        if not up["v"]:
            raise httpx.ConnectError("down")
        return httpx.Response(200)

    a = Alerts(root, SecretStr("t"), client=_client(h))
    with pytest.raises(PageLostError):
        a.fire("journal", "journal failure", "entries off", priority=5)
    up["v"] = True
    assert a.fire("journal", "journal failure", "entries off", priority=5)  # not latched: tried again


def test_r11_lost_lower_priority_page_returns_false_and_is_retried(tmp_path: Path) -> None:
    root = _dead_spool(tmp_path)
    n = {"v": 0}

    def h(req: httpx.Request) -> httpx.Response:
        n["v"] += 1
        raise httpx.ConnectError("down")

    a = Alerts(root, SecretStr("t"), client=_client(h))
    assert a.fire("k", "t", "m", priority=4) is False
    assert a.fire("k", "t", "m", priority=4) is False
    assert n["v"] == 2


def test_r11_a_spooled_page_latches(tmp_path: Path) -> None:
    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    a = Alerts(tmp_path, SecretStr("t"), client=_client(down))
    assert a.fire("k", "t", "m", priority=5) is True
    assert a.fire("k", "t", "m", priority=5) is False


@pytest.mark.parametrize(
    "url",
    [
        "http://134744072/x",
        "http://0x7f000001/x",
        "http://localhost:8000/x",
        "http://metadata/x",
        "http://8api/x",
        "http://api:http/x",
        "http://[::1]:8000/x",
    ],
)
def test_r12_relay_host_is_one_service_label(tmp_path: Path, url: str) -> None:
    with pytest.raises(ValueError):
        relay_url_from({"QD_ALERT_RELAY_URL": url})


R13_CASES = {
    "acct 123-456-789": ["123-456-789"],
    "9876-5432 or 12 34 56 78": ["9876-5432", "12 34 56 78"],
    "SPY 600C and spy 600 call and 450P": ["600C", "600 call", "450P", "SPY"],
    "$aapl, (spy) and qqq:600": ["aapl", "spy", "qqq"],
    "see ntfy.sh/mytopic and hc-ping.com/abcDEFghiJKL/slug": ["ntfy.sh", "mytopic", "hc-ping.com", "abcDEFghiJKL"],
    "450R and 450.00R": ["450"],
}


@pytest.mark.parametrize(("text", "leaks"), R13_CASES.items())
def test_r13_scrubber_strips_the_review_cases(text: str, leaks: list[str]) -> None:
    out = scrub(text)
    for leak in leaks:
        assert leak not in out, (leak, out)
    assert PAGE_CHARS.fullmatch(out) and scrub(out) == out


def test_r13_scrubber_keeps_dates_times_and_small_r() -> None:
    text = "(delayed: raised 2026-12-01 09:30 ET) 12R and +1.25R, 3 entries"
    assert scrub(text) == text
    assert scrub("450R") == "(n)R"
    assert r_multiple(150) == "?"
