from __future__ import annotations

import datetime as dt
import json
import threading
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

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
from quantdesk_core.telegram import TOKEN_PLACEHOLDER, TelegramTarget, send_url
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


# ---- Telegram ----------------------------------------------------------------------------------------------------

TG_TOKEN = "4242:fake-token-for-tests-only_x"  # test value, the shape of a Bot API token
TG_CHAT = "-1007"
TARGET = TelegramTarget.of(SecretStr(TG_TOKEN), TG_CHAT)


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def test_alerts_send_only_scrubbed_text(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": True})

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(ok))
    assert a.notify("ABCD stop missing", f"account {FAKE_LIVE_ACCOUNT} at 191.23", priority=5)
    sent = json.loads(seen[0].content)
    raw = seen[0].content.decode()
    assert "ABCD" not in raw and FAKE_LIVE_ACCOUNT not in raw and "191.23" not in raw
    assert sent["chat_id"] == -1007 and set(sent) == {"chat_id", "text", "disable_notification", "link_preview_options"}
    assert sent["text"].startswith("QuantDesk URGENT: (sym) stop missing\n") and sent["disable_notification"] is False
    assert "parse_mode" not in sent  # plain text: nothing in a page is read as markup
    assert seen[0].url.host == "api.telegram.org" and seen[0].url.path == f"/bot{TG_TOKEN}/sendMessage"
    assert TG_TOKEN not in raw  # the token is only in the path, the chat id only in the body


def test_telegram_low_priority_is_silent_and_labelled(tmp_path: Path) -> None:
    seen: list[dict[str, object]] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True})

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(ok))
    for prio in (1, 2, 3, 4, 5):
        assert a.notify("t", "m", priority=prio)
    assert [d["disable_notification"] for d in seen] == [True, True, False, False, False]
    assert [str(d["text"]).split(":")[0] for d in seen] == [
        "QuantDesk INFO",
        "QuantDesk INFO",
        "QuantDesk NOTICE",
        "QuantDesk ALERT",
        "QuantDesk URGENT",
    ]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"ok": False, "description": "Forbidden"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["ok"]),
        httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 3}}),
        httpx.Response(502, text="bad gateway"),
    ],
)
def test_telegram_counts_only_ok_true_as_delivered(tmp_path: Path, answer: httpx.Response) -> None:
    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(lambda r: answer))
    assert a.notify("t", "m") is False
    assert len(list((tmp_path / "spool" / "telegram").glob("*.json"))) == 1  # spooled for the next call


@pytest.mark.parametrize(
    ("token", "chat"),
    [
        ("no-colon-token-aaaaaaaaaaaaaaaaaaaaa", "1"),
        ("4242:short", "1"),
        ("4242:has space aaaaaaaaaaaaaaaaaaaaaa", "1"),
        (TG_TOKEN, "@channelname"),
        (TG_TOKEN, "12a"),
        (TG_TOKEN, "0"),
        (TG_TOKEN, ""),
    ],
)
def test_telegram_secrets_of_the_wrong_shape_are_refused_without_their_value(token: str, chat: str) -> None:
    with pytest.raises(ConfigError) as e:
        TelegramTarget.of(SecretStr(token), chat)
    msg = str(e.value)
    assert "TELEGRAM_SECRET_BAD" in msg and token not in msg
    assert msg.endswith(("qd_telegram_bot_token", "qd_telegram_chat_id"))  # names the file, never the value


def test_telegram_transport_error_does_not_carry_the_token(tmp_path: Path) -> None:
    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"down {req.url}", request=req)

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(down))
    with pytest.raises(httpx.TransportError) as e:
        a._client.post(send_url(a.server), content=b"{}")
    assert TG_TOKEN not in repr(e.value) and TG_TOKEN not in str(e.value)
    assert e.value.__cause__ is None and e.value.__context__ is None
    assert a.notify("t", "m") is False  # and delivery itself never raises


def test_telegram_transport_refuses_a_request_without_the_placeholder(tmp_path: Path) -> None:
    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})))
    with pytest.raises(httpx.UnsupportedProtocol):
        a._client.post("https://api.telegram.org/botX/sendMessage", content=b"{}")
    assert send_url(a.server).path == f"/bot{TOKEN_PLACEHOLDER}/sendMessage"


def test_direct_mode_refuses_an_injected_client(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Alerts(tmp_path, TARGET, client=_client(lambda r: httpx.Response(200)))
    with pytest.raises(ValueError):
        Alerts(tmp_path, TARGET, relay_url=RELAY, relay_key_id=KEY_ID, relay_key=PUB_KEY)


def test_alerts_spool_when_offline_and_flush_in_order(tmp_path: Path) -> None:
    up = {"v": False}
    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if not up["v"]:
            raise httpx.ConnectError("down")
        sent.append(json.loads(req.content)["text"].split("\n", 1)[1])
        return httpx.Response(200, json={"ok": True})

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(handler))
    assert not a.notify("one", "first")
    assert not a.notify("two", "second")
    up["v"] = True
    assert a.flush().sent == 2
    assert sent == ["first", "second"]


def test_alerts_drop_stale_low_priority_pages(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=2)).isoformat()
    (spool / "0001-a.json").write_text(json.dumps({"id": "a", "at": old, "title": "t", "message": "m", "priority": 2}))
    (spool / "0002-b.json").write_text(json.dumps({"id": "b", "at": old, "title": "t", "message": "m", "priority": 5}))
    (spool / "0003-c.json").write_text("{not json")
    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})))
    assert a.flush().sent == 1


def test_alerts_fire_once_and_resolve_once(tmp_path: Path) -> None:
    n = {"v": 0}

    def ok(req: httpx.Request) -> httpx.Response:
        n["v"] += 1
        return httpx.Response(200, json={"ok": True})

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(ok))
    assert a.fire("k", "t", "m") and not a.fire("k", "t", "m")
    assert a.resolve("k", "t", "m") and not a.resolve("k", "t", "m")
    assert a.once_per_day("d", "t", "m", day=dt.date(2026, 12, 1))
    assert not a.once_per_day("d", "t", "m", day=dt.date(2026, 12, 1))
    assert n["v"] == 3


def test_alerts_never_follow_a_redirect_and_never_raise(tmp_path: Path) -> None:
    calls: list[str] = []

    def moved(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(302, headers={"location": f"https://api.telegram.org/bot{TOKEN_PLACEHOLDER}/sendMessage"})

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(moved))
    assert a.notify("t", "m") is False
    assert len(calls) == 1  # the redirect, even to a path the token transport would take, is not followed

    def boom(req: httpx.Request) -> httpx.Response:
        raise RuntimeError("anything")

    assert Alerts(tmp_path, TARGET, transport=httpx.MockTransport(boom)).notify("t", "m") is False


@pytest.mark.parametrize(
    "base",
    ["http://api.telegram.org", "https://u:p@api.telegram.org", "https://api.telegram.org/?x=1", "ftp://x"],
)
def test_alerts_refuse_a_base_that_is_not_plain_https(tmp_path: Path, base: str) -> None:
    with pytest.raises(ValueError):
        Alerts(tmp_path, TARGET, base=base)


def test_alerts_token_and_chat_come_from_secret_files(tmp_path: Path) -> None:
    (tmp_path / "qd_ntfy_topic").write_text("old-topic\n")  # a stale ntfy file is not a source any more
    with pytest.raises(ConfigError):
        Alerts.from_secrets(tmp_path / "state", secrets_dir=tmp_path)
    (tmp_path / "qd_telegram_bot_token").write_text(TG_TOKEN + "\n")
    with pytest.raises(ConfigError):  # the chat id is needed too
        Alerts.from_secrets(tmp_path / "state", secrets_dir=tmp_path)
    (tmp_path / "qd_telegram_chat_id").write_text("123456789\n")
    a = Alerts.from_secrets(tmp_path / "state", secrets_dir=tmp_path)
    for shown in (repr(a), repr(a.__dict__), repr(a._telegram), repr(a._client._transport)):
        assert TG_TOKEN not in shown and "123456789" not in shown


def test_pager_never_blocks_and_counts_drops(tmp_path: Path) -> None:
    gate = threading.Event()

    def slow(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        return httpx.Response(200, json={"ok": True})

    p = Pager(Alerts(tmp_path, TARGET, transport=httpx.MockTransport(slow)), maxsize=1)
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
        return httpx.Response(200, json={"ok": True})

    hc = HealthChecks(SecretStr("pk"), "gw-1", transport=httpx.MockTransport(ok))
    assert hc.ping("qd-gateway", "fail", f"ABCD at 191.23 {FAKE_LIVE_ACCOUNT}")
    assert seen[0].url.path == "/pk/qd-gateway/fail"
    body = seen[0].content.decode()
    assert body.startswith("host gw-1") and "ABCD" not in body and "191.23" not in body
    assert hc.heartbeat() and seen[1].url.path == "/pk/qd-host-gw-1"
    assert not hc.ping("Bad Slug") and not hc.ping("ok", "bogus")


def test_hc_never_raises() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    hc = HealthChecks(SecretStr("pk"), "gw-1", transport=httpx.MockTransport(boom))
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
        None,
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
    assert "chat_id" not in seen[0].content.decode()
    assert not a.fire("gateway:latch", "latch on", "entries off")  # once per key, as for Telegram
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
    assert len(list((tmp_path / "spool" / "relay").glob("*.json"))) == 1
    assert a.flush().sent == 0  # same clock second: still a later ts
    up["v"] = True
    assert a.flush().sent == 1
    stamps = [int(r.headers[TS_HEADER]) for r in seen]
    assert stamps == [1764421800, 1764421801, 1764421802]  # every send its own second
    for r in seen:
        assert verify(r.content, dict(r.headers), KEYS, now=1764421802) == KEY_ID
    assert json.loads(seen[-1].content)["key"] == "k1" and json.loads(seen[-1].content)["message"] == "first"


def test_telegram_used_when_relay_unset(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": True})

    for settings in ({}, {"QD_ALERT_RELAY_URL": ""}, {"QD_ALERT_RELAY_URL": "  "}):
        assert relay_url_from(settings) is None
    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(ok), relay_url=relay_url_from({}))
    assert a.notify("t", "m")
    assert seen[0].url.host == "api.telegram.org" and json.loads(seen[0].content)["chat_id"] == -1007
    assert TS_HEADER not in seen[0].headers


def test_relay_body_is_sanitised_first(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": True})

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
        return httpx.Response(200, json={"ok": True})

    a = _relay(tmp_path, handler)
    assert not a.notify("one", "first", key="k1")
    assert len(list((tmp_path / "spool" / "relay").glob("*.json"))) == 1
    up["v"] = True
    assert a.flush().sent == 1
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


def test_no_telegram_and_no_relay_is_refused_and_a_relay_needs_its_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Alerts(tmp_path, None)
    with pytest.raises(ValueError):
        Alerts(tmp_path, None, relay_url=RELAY)
    with pytest.raises(ValueError):
        Alerts.for_relay(tmp_path, RELAY, "Bad Key Id", PUB_KEY)


# ---- review fixes: logs, clients, latching, relay hosts, scrubber ----------------------------------------------


def test_r6_no_key_or_token_in_any_log_line(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": True})

    caplog.set_level(logging.DEBUG)
    hc = HealthChecks(SecretStr("PINGKEY123"), "gw-1", transport=httpx.MockTransport(ok))
    tg = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(ok))
    assert tg.notify("t", "m")
    for name in ("httpx", "httpcore"):  # an application that raises the httpx logs to DEBUG
        logging.getLogger(name).setLevel(logging.DEBUG)
    try:
        assert hc.heartbeat()
        assert hc.ping("qd-gateway", "fail", "x")
        assert tg.notify("t", "m2")
    finally:
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)
    assert "HTTP Request" in caplog.text and "__qd_ping_key__" in caplog.text  # the logs ran, with the placeholder
    assert TOKEN_PLACEHOLDER in caplog.text
    assert "PINGKEY123" not in caplog.text and TG_TOKEN not in caplog.text and TG_CHAT not in caplog.text
    assert seen[0].url.path == f"/bot{TG_TOKEN}/sendMessage"  # the wire still carries the token
    assert seen[1].url.path == "/PINGKEY123/qd-host-gw-1"  # and the key
    assert seen[2].url.path == "/PINGKEY123/qd-gateway/fail"
    assert "PINGKEY123" not in repr(hc) and "PINGKEY123" not in repr(hc._client._transport)


def test_r6_injected_clients_still_quieten_the_httpx_logs(tmp_path: Path) -> None:
    import logging

    logging.getLogger("httpx").setLevel(logging.NOTSET)
    Alerts(tmp_path, TARGET, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})))
    assert logging.getLogger("httpx").level == logging.WARNING


def test_r7_default_clients_ignore_the_environment_and_refuse_redirects(tmp_path: Path) -> None:
    a = Alerts(tmp_path, TARGET)
    h = HealthChecks(SecretStr("k"), "gw-1")
    assert isinstance(h._client._transport._inner, httpx.HTTPTransport)  # type: ignore[attr-defined]
    assert isinstance(a._client._transport._inner, httpx.HTTPTransport)  # type: ignore[attr-defined]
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
        return httpx.Response(200, json={"ok": True})

    a = Alerts(root, TARGET, transport=httpx.MockTransport(h))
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

    a = Alerts(root, TARGET, transport=httpx.MockTransport(h))
    assert a.fire("k", "t", "m", priority=4) is False
    assert a.fire("k", "t", "m", priority=4) is False
    assert n["v"] == 2


def test_r11_a_spooled_page_latches(tmp_path: Path) -> None:
    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(down))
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
    "bot 4242:fake-token-for-tests-only_x and 123456789:AAHfakefakefakefakefake": ["fake-token", "AAHfake", "4242:"],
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


# ---- N5: the Pager never swallows a lost priority-5 page ---------------------------------------------------------


def test_n5_pager_re_raises_a_lost_priority_5_page(tmp_path: Path) -> None:
    from quantdesk_core.alerts import PageLostError

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    p = Pager(Alerts(_dead_spool(tmp_path), TARGET, transport=httpx.MockTransport(down)))
    p.fire("journal", "journal failure", "entries off", priority=5)
    with pytest.raises(PageLostError):
        p.close(5)
    assert p.lost == 1
    p.check()  # raised once, then cleared


def test_n5_pager_raises_on_the_next_fire_and_on_check(tmp_path: Path) -> None:
    from quantdesk_core.alerts import PageLostError

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    p = Pager(Alerts(_dead_spool(tmp_path), TARGET, transport=httpx.MockTransport(down)))
    p.fire("a", "t", "m", priority=5)
    for _ in range(200):
        if p.lost:
            break
        threading.Event().wait(0.01)
    with pytest.raises(PageLostError):
        p.fire("b", "t", "m", priority=3)
    p.fire("c", "t", "m", priority=3)  # once raised, it is cleared
    p.close(5)


# ---- R11: a key that keeps firing pages again every 30 minutes ---------------------------------------------------


def test_r11_a_persistent_condition_re_pages_every_30_minutes(tmp_path: Path) -> None:
    sent: list[str] = []
    clock = {"t": 1764421800.0}

    def ok(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content)["text"].split("\n", 1)[0])
        return httpx.Response(200, json={"ok": True})

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(ok), clock=lambda: clock["t"])
    assert a.fire("unprotected", "stop missing", "m", priority=5)
    clock["t"] += 600
    assert not a.fire("unprotected", "stop missing", "m", priority=5)  # same 30-minute bucket
    clock["t"] += 1800
    assert a.fire("unprotected", "stop missing", "m", priority=5)  # next bucket: pages again
    assert len(sent) == 2
    state = json.loads((tmp_path / "state.json").read_text())
    assert all("@" in k for k in state) and len(state) == 2
    assert a.resolve("unprotected", "stop back", "m")  # one recovery for every bucket
    assert not a.resolve("unprotected", "stop back", "m")
    assert a.once_per_day("summary", "t", "m", day=dt.date(2026, 12, 1))
    clock["t"] += 3600
    assert not a.once_per_day("summary", "t", "m", day=dt.date(2026, 12, 1))  # no re-page for a daily key


def test_r11_old_latches_are_pruned(tmp_path: Path) -> None:
    clock = {"t": 1764421800.0}
    a = Alerts(
        tmp_path,
        TARGET,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ok": True})),
        clock=lambda: clock["t"],
    )
    a.fire("k", "t", "m")
    clock["t"] += 3 * 86400
    a.fire("other", "t", "m")
    assert list(json.loads((tmp_path / "state.json").read_text())) == [f"telegram|other@{int(clock['t'] // 1800)}"]


@pytest.mark.parametrize("host", ["host-gateway", "ip6-localhost", "ip6-loopback"])
def test_r12_names_the_resolver_maps_to_the_host_are_refused(host: str) -> None:
    with pytest.raises(ValueError):
        relay_url_from({"QD_ALERT_RELAY_URL": f"http://{host}:8000/internal/alerts"})
    assert relay_url_from({"QD_ALERT_RELAY_URL": "http://api:8000/internal/alerts"})


# ---- R13 (re-review): the reviewer's exact inputs --------------------------------------------------------------

R13_REREVIEW = {
    "filled 450 x 10": ["450"],
    "1,234 shares": ["1,234", "234"],
    "aapl filled": ["aapl"],
    "spy 600 call": ["spy", "600"],
    "bought 25 tsla": ["tsla"],
    "spy puts": ["spy"],
    "qqq 0dte": ["qqq"],
    "nvda: stop hit": ["nvda"],
    "410 limit": ["410"],
    "sl 590 tp 620": ["590", "620"],
    "ES 6000": ["ES", "6000"],
    "pos 3 aapl 410": ["aapl", "410"],
    "acct ending 4321": ["4321"],
}


@pytest.mark.parametrize(("text", "leaks"), R13_REREVIEW.items())
def test_r13_rereview_inputs_are_stripped(text: str, leaks: list[str]) -> None:
    out = scrub(text)
    for leak in leaks:
        assert leak not in out.split() and leak not in out.replace("(", " ").replace(")", " ").split(), (leak, out)
    assert PAGE_CHARS.fullmatch(out) and scrub(out) == out


@pytest.mark.parametrize(
    "text",
    [
        "gateway journal_failure at 09:30 ET on 2026-12-01: 3 entries off, +1.25R today, -3%",
        "(delayed: raised 2026-12-01 09:30 ET) 12R and +1.25R, 3 entries",
        "latch: entries off, stop missing",
        "version 0.1.0 at 16:00 ET",
        "+12.5% and -0.75R",
    ],
)
def test_r13_keeps_r_multiples_percentages_times_and_dates(text: str) -> None:
    assert scrub(text) == text


# ---- core#2 review: the token transports keep the client's timeout; tokens in error text are scrubbed ----------------


def test_core2_b1_telegram_send_carries_the_client_timeout(tmp_path: Path) -> None:
    """Without the request's extensions the inner transport gets no timeout and a stalled connection blocks a send
    for ever (and a Pager drops later priority-5 pages without PageLostError)."""
    seen: list[dict[str, Any]] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(dict(req.extensions))
        return httpx.Response(200, json={"ok": True})

    assert Alerts(tmp_path, TARGET, transport=httpx.MockTransport(ok)).notify("t", "m")
    timeout = seen[0]["timeout"]
    assert {timeout[k] for k in ("connect", "read", "write", "pool")} == {5.0}


def test_core2_b1_hc_ping_carries_the_client_timeout() -> None:
    seen: list[dict[str, Any]] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(dict(req.extensions))
        return httpx.Response(200)

    assert HealthChecks(SecretStr("pk"), "gw-1", transport=httpx.MockTransport(ok)).heartbeat()
    assert {seen[0]["timeout"][k] for k in ("connect", "read", "write", "pool")} == {5.0}


@pytest.mark.parametrize(
    "text",
    [
        "HTTPError for url: https://api.telegram.org/bot4242:fakeTokenNoDigitsHereAtAllx/sendMessage",
        "path /bot4242:fakeTokenNoDigitsHereAtAllx/sendMessage failed",
        "x_4242:fakeTokenNoDigitsHereAtAllx and bot4242:fakeTokenNoDigitsHereAtAllx",
    ],
)
def test_core2_s1_scrubber_strips_a_bot_prefixed_token(text: str) -> None:
    out = scrub(text)
    assert "fakeToken" not in out and "4242" not in out


def test_core2_n2_transport_error_has_no_context_holding_the_token(tmp_path: Path) -> None:
    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"down {req.url}", request=req)

    a = Alerts(tmp_path, TARGET, transport=httpx.MockTransport(down))
    with pytest.raises(httpx.TransportError) as e:
        a._client.post(send_url(a.server), content=b"{}")
    assert e.value.__context__ is None and e.value.__cause__ is None
    tb = e.value.__traceback__
    while tb is not None:
        for v in tb.tb_frame.f_locals.values():
            assert not (isinstance(v, httpx.Request) and TG_TOKEN in str(v.url))
        tb = tb.tb_next


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_core2_r1_a_permanent_refusal_is_lost_not_spooled(tmp_path: Path, status: int) -> None:
    """A revoked token, a blocked bot or a wrong chat id never delivers: spooling would latch the key and hide a dead
    pager for a week. Priority 1-4: lost and not latched. Priority 5: PageLostError, so the caller fails closed."""
    from quantdesk_core.alerts import PageLostError

    no = httpx.MockTransport(lambda r: httpx.Response(status, json={"ok": False, "description": "x"}))
    a = Alerts(tmp_path, TARGET, transport=no)
    assert a.notify("t", "m", priority=4) is False
    assert not (tmp_path / "spool").exists() or not list((tmp_path / "spool" / "telegram").glob("*.json"))
    assert a.fire("k", "t", "m", priority=4) is False
    assert a.fire("k", "t", "m", priority=4) is False  # not latched: tried again
    with pytest.raises(PageLostError):
        a.notify("t", "m", priority=5)
    p = Pager(Alerts(tmp_path / "p", TARGET, transport=no))
    p.fire("unprotected", "stop missing", "m", priority=5)
    with pytest.raises(PageLostError):
        p.close(5)
    assert p.lost == 1


def test_core2_r1_token_shape_needs_the_digits_the_scrubber_strips() -> None:
    with pytest.raises(ConfigError):
        TelegramTarget.of(SecretStr("12:fake-token-for-tests-only_x"), "1")
    assert "fake-token" not in scrub("12345:fake-token-for-tests-only_x")
