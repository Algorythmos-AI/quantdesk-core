"""Pushover beside Telegram (decision D-031): channels, per-channel spool and latches, the priority-5 loss rules,
the Pager's per-channel threads, the relay's PAGE_LOST and the 09:05 probe. Test values only; no network."""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpcore
import httpx
import pytest
from pydantic import SecretStr

from quantdesk_core import alerts as alerts_mod
from quantdesk_core import pushover
from quantdesk_core.alerts import Alerts, PageLostError, Pager
from quantdesk_core.config import ConfigError
from quantdesk_core.pushover import PushoverTarget
from quantdesk_core.sanitise import render
from quantdesk_core.telegram import TelegramTarget

TG_TOKEN = "4242:fake-token-for-tests-only_x"  # test value, the shape of a Bot API token
TARGET = TelegramTarget.of(SecretStr(TG_TOKEN), "-1007")
PO_TOKEN = "t" * 30  # test values, the shape of a Pushover token and user key
PO_USER = "u" * 30
PO = PushoverTarget(SecretStr(PO_TOKEN), SecretStr(PO_USER))
RELAY = "http://api:8000/internal/alerts"
PUB_KEY = SecretStr("p" * 32)

Handler = Callable[[httpx.Request], httpx.Response]


class Clock:
    def __init__(self, t: float = 1764421800.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def ok_tg(req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True})


def ok_po(req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": 1, "request": "r"})


def down(req: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down")


class Wire:
    """Records what reached each channel's wire."""

    def __init__(self, tg: Handler = ok_tg, po: Handler = ok_po) -> None:
        self.tg_handler, self.po_handler = tg, po
        self.tg: list[httpx.Request] = []
        self.po: list[httpx.Request] = []

    def _tg(self, req: httpx.Request) -> httpx.Response:
        self.tg.append(req)
        return self.tg_handler(req)

    def _po(self, req: httpx.Request) -> httpx.Response:
        self.po.append(req)
        return self.po_handler(req)

    def alerts(self, root: Path, clock: Clock | None = None, pushover_target: PushoverTarget | None = PO) -> Alerts:
        return Alerts(
            root,
            TARGET,
            transport=httpx.MockTransport(self._tg),
            pushover_target=pushover_target,
            pushover_transport=httpx.MockTransport(self._po),
            clock=clock or Clock(),
        )

    def po_forms(self, path: str = pushover.MESSAGES_PATH) -> list[dict[str, str]]:
        return [{k: v[0] for k, v in parse_qs(r.content.decode()).items()} for r in self.po if r.url.path == path]

    def tg_texts(self) -> list[str]:
        return [json.loads(r.content)["text"] for r in self.tg]


def _files(root: Path, ch: str) -> list[Path]:
    return sorted((root / "spool" / ch).glob("*.json")) if (root / "spool" / ch).is_dir() else []


def _secrets(tmp_path: Path, token: str | None, user: str | None) -> Path:
    d = tmp_path / "secrets"
    d.mkdir()
    (d / "qd_telegram_bot_token").write_text(TG_TOKEN + "\n")
    (d / "qd_telegram_chat_id").write_text("123456789\n")
    if token is not None:
        (d / "qd_pushover_app_token").write_text(token)
    if user is not None:
        (d / "qd_pushover_user_key").write_text(user)
    return d


# ---- the priority table ----------------------------------------------------------------------------------------------


def test_priority_table_obeys_pushover_limits() -> None:
    t = pushover.PRIORITY_TABLE
    assert set(t) == {1, 2, 3, 4, 5}
    for prio in (4, 5):
        assert [name for name, _ in t[prio]] == ["pushover", "telegram"]  # Pushover first: the sending order
    for prio in (1, 2, 3):
        assert [name for name, _ in t[prio]] == ["telegram"]
    emergency = dict(t[5])["pushover"]
    assert emergency is not None and emergency["priority"] == 2
    assert emergency["retry"] >= pushover.RETRY_MIN_S
    assert emergency["expire"] <= pushover.EXPIRE_MAX_S
    assert emergency["expire"] // emergency["retry"] <= pushover.REPEATS_MAX
    assert (emergency["retry"], emergency["expire"]) == (60, 3000)
    high = dict(t[4])["pushover"]
    assert high is not None and dict(high) == {"priority": 1}
    assert (pushover.RETRY_MIN_S, pushover.EXPIRE_MAX_S, pushover.REPEATS_MAX) == (30, 10800, 50)


def test_pages_follow_the_table_on_the_wire(tmp_path: Path) -> None:
    w = Wire()
    a = w.alerts(tmp_path)
    for prio in (1, 2, 3, 4, 5):
        assert a.notify("t", "m", priority=prio)
    forms = w.po_forms()
    assert [f["priority"] for f in forms] == ["1", "2"]
    assert forms[1]["retry"] == "60" and forms[1]["expire"] == "3000" and "retry" not in forms[0]
    assert forms[1]["title"].startswith("QuantDesk URGENT") and forms[0]["title"].startswith("QuantDesk ALERT")
    assert len(w.tg) == 5
    assert a.channels_configured == ("pushover", "telegram") and a.pushover_configured


# ---- secrets: optional Pushover, never silencing Telegram ------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "user", "state"),
    [
        (PO_TOKEN, None, "missing:qd_pushover_user_key"),
        (None, PO_USER, "missing:qd_pushover_app_token"),
        ("", PO_USER, "empty:qd_pushover_app_token"),
        (PO_TOKEN[:29], PO_USER, "malformed:qd_pushover_app_token"),
        (PO_TOKEN, PO_USER + "x", "malformed:qd_pushover_user_key"),
        (PO_TOKEN[:29] + "-", PO_USER, "malformed:qd_pushover_app_token"),
        (PO_TOKEN, "u" * 29 + "é", "malformed:qd_pushover_user_key"),
        ("__qd_absent__\n\n", PO_USER, "malformed:qd_pushover_app_token"),
    ],
)
def test_a_malformed_or_half_present_pushover_pair_keeps_telegram(
    tmp_path: Path, token: str | None, user: str | None, state: str
) -> None:
    d = _secrets(tmp_path, token, user)
    a = Alerts.from_secrets(tmp_path / "state", secrets_dir=d)
    assert not a.pushover_configured and a.channels_configured == ("telegram",)
    assert a.pushover_status == state  # names the file, never the value
    assert PO_TOKEN not in a.pushover_status and PO_USER not in a.pushover_status
    w = Wire()
    assert w.alerts(tmp_path / "s2", pushover_target=pushover.load(d).target).notify("t", "m", priority=5)
    assert len(w.tg) == 1 and w.po == []  # Telegram still pages, alone


def test_a_bad_telegram_pair_is_still_a_config_error(tmp_path: Path) -> None:
    d = _secrets(tmp_path, PO_TOKEN, PO_USER)
    (d / "qd_telegram_chat_id").unlink()
    with pytest.raises(ConfigError):
        Alerts.from_secrets(tmp_path / "state", secrets_dir=d)


@pytest.mark.parametrize("marker", ["__qd_absent__", "__qd_absent__\n"])
def test_the_absent_marker_means_pushover_not_configured(tmp_path: Path, marker: str) -> None:
    d = _secrets(tmp_path, marker, marker)
    a = Alerts.from_secrets(tmp_path / "state", secrets_dir=d)
    assert not a.pushover_configured and a.pushover_status == "absent:qd_pushover_app_token"
    assert pushover.load(d).state == "absent" and pushover.load(d).target is None
    d2 = tmp_path / "half"
    d2.mkdir()
    (d2 / "qd_pushover_app_token").write_text(PO_TOKEN)
    (d2 / "qd_pushover_user_key").write_text(marker)
    assert pushover.load(d2).state == "absent" and not pushover.load(d2).configured


def test_a_good_pair_turns_pushover_on(tmp_path: Path) -> None:
    d = _secrets(tmp_path, PO_TOKEN + "\n", PO_USER + "\n")
    a = Alerts.from_secrets(tmp_path / "state", secrets_dir=d)
    assert a.pushover_configured and a.pushover_status == "configured"
    assert a.channels_configured == ("pushover", "telegram")


def test_no_environment_read_for_pushover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("qd_pushover_app_token", "QD_PUSHOVER_APP_TOKEN"):
        monkeypatch.setenv(name, PO_TOKEN)
    for name in ("qd_pushover_user_key", "QD_PUSHOVER_USER_KEY"):
        monkeypatch.setenv(name, PO_USER)
    d = _secrets(tmp_path, None, None)
    a = Alerts.from_secrets(tmp_path / "state", secrets_dir=d)
    assert not a.pushover_configured
    assert pushover.load(d).state == "missing"


def test_relay_mode_holds_no_pushover_secret(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Alerts(tmp_path, None, relay_url=RELAY, relay_key_id="k", relay_key=PUB_KEY, pushover_target=PO)


# ---- the wire: placeholders, a rebuilt body, allowed paths -----------------------------------------------------------


def test_pushover_body_content_length_matches_on_the_wire(tmp_path: Path) -> None:
    w = Wire()
    assert w.alerts(tmp_path).notify("stop missing", "entries off", priority=5)
    req = w.po[0]
    assert int(req.headers["content-length"]) == len(req.content)
    form = w.po_forms()[0]
    assert form["token"] == PO_TOKEN and form["user"] == PO_USER
    assert pushover.TOKEN_PLACEHOLDER not in req.content.decode()
    assert pushover.USER_PLACEHOLDER not in req.content.decode()
    assert len(pushover.TOKEN_PLACEHOLDER) != 30 and len(pushover.USER_PLACEHOLDER) != 30
    assert str(req.url) == "https://api.pushover.net/1/messages.json"
    assert PO_TOKEN not in str(req.url) and PO_USER not in str(req.url)


def test_pushover_transport_refuses_anything_but_the_two_paths(tmp_path: Path) -> None:
    w = Wire()
    a = w.alerts(tmp_path)
    po = a.channels[0]
    assert po.name == "pushover"
    client: httpx.Client = po.client  # type: ignore[attr-defined]
    form = pushover.validate_form()
    for url in (
        "https://api.pushover.net/1/receipts/x.json",
        "https://api.pushover.net/1/messages.json?token=x",
        "https://pushover.net/1/messages.json",
        "https://api.pushover.net:8443/1/messages.json",
    ):
        with pytest.raises(httpx.UnsupportedProtocol):
            client.post(url, content=form)
    with pytest.raises(httpx.UnsupportedProtocol):
        client.get("https://api.pushover.net/1/messages.json")
    for body in (b"token=x&user=y", b"user=" + pushover.USER_PLACEHOLDER.encode(), b"\xff"):
        with pytest.raises(httpx.UnsupportedProtocol):
            client.post("https://api.pushover.net/1/messages.json", content=body)
    with pytest.raises(ValueError):
        pushover.url_of(pushover.DEFAULT_BASE, "/1/receipts/x.json")
    assert w.po == []


def test_a_delayed_prefix_still_fits_1024_characters(tmp_path: Path) -> None:
    w = Wire(po=down)
    a = w.alerts(tmp_path)
    long = " ".join(["entries off and stop missing"] * 60)
    assert a.notify("t", long, priority=4)  # Telegram sent it; Pushover spooled it
    (f,) = _files(tmp_path, "pushover")
    msg = json.loads(f.read_text())
    msg["at"] = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)).isoformat()
    f.write_text(json.dumps(msg))
    w.po_handler = ok_po
    a._clock.t += 10  # type: ignore[attr-defined]  # past the 5 s retry gap
    assert a.flush().sent == 1
    form = w.po_forms()[-1]
    assert form["message"].startswith("(delayed: raised ")
    assert len(form["message"]) <= pushover.MESSAGE_MAX and len(form["title"]) <= pushover.TITLE_MAX
    huge = pushover.form_of("x" * 400, "y" * 2000, 5, pushover.EMERGENCY).decode()
    parsed = {k: v[0] for k, v in parse_qs(huge).items()}
    assert len(parsed["title"]) == pushover.TITLE_MAX and len(parsed["message"]) == pushover.MESSAGE_MAX
    empty = {k: v[0] for k, v in parse_qs(pushover.form_of("t", "", 4, pushover.HIGH).decode()).items()}
    assert empty["message"] == pushover.EMPTY_MESSAGE  # Pushover refuses an empty message


# ---- classification ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "verdict"),
    [
        (httpx.Response(200, json={"status": 1}), "sent"),
        (httpx.Response(200, json={"status": 0}), "retry"),
        (httpx.Response(200, text="not json"), "retry"),
        (httpx.Response(400, json={"status": 0}), "refused"),
        (httpx.Response(400, json={"status": 0, "token": "invalid"}), "blocked"),
        (httpx.Response(400, json={"status": 0, "user": "invalid"}), "blocked"),
        (httpx.Response(401), "blocked"),
        (httpx.Response(403), "blocked"),
        (httpx.Response(404), "blocked"),
        (httpx.Response(413), "refused"),
        (httpx.Response(429), "retry"),
        (httpx.Response(500), "retry"),
        (httpx.Response(503), "retry"),
        (httpx.Response(302, headers={"location": "https://x"}), "retry"),
    ],
)
def test_pushover_classification(answer: httpx.Response, verdict: str) -> None:
    assert pushover.classify(answer) == verdict


def test_pushover_401_is_refused_never_spooled_never_retried(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(po=lambda r: httpx.Response(401, json={"status": 0}))
    a = w.alerts(tmp_path, clock)
    assert a.fire("unprotected", "stop missing", "m", priority=5)  # Telegram took it
    assert len(w.po_forms()) == 1 and _files(tmp_path, "pushover") == []
    clock.t += 60
    assert a.notify("t", "m", priority=4)
    assert a.flush().sent == 0
    assert len(w.po_forms()) == 1  # held: no priority-4 request to an address Pushover refused
    assert a.fire("journal", "journal failure", "m", priority=5)  # another key, inside the hold
    assert len(w.po_forms()) == 2  # a priority-5 page always tries Pushover
    clock.t += alerts_mod.REFUSED_HOLD_S + 1
    assert a.notify("t", "m", priority=4)
    assert len(w.po_forms()) == 3  # the hold ends; one request, refused again, and held again
    assert _files(tmp_path, "pushover") == []


def test_pushover_429_is_spooled_and_retried_no_sooner_than_5_s(tmp_path: Path) -> None:
    clock = Clock()
    answers = [httpx.Response(429, json={"status": 0}), httpx.Response(200, json={"status": 1})]
    stamps: list[float] = []

    def po(req: httpx.Request) -> httpx.Response:
        stamps.append(clock.t)
        return answers.pop(0) if len(answers) > 1 else answers[0]

    w = Wire(po=po)
    a = w.alerts(tmp_path, clock)
    assert a.notify("t", "m", priority=4)  # Telegram sent; Pushover answered 429: spooled
    assert len(_files(tmp_path, "pushover")) == 1
    clock.t += 4.9
    assert a.flush().sent == 0 and len(stamps) == 1  # too soon after the previous request
    fresh = w.alerts(tmp_path, clock)  # the api builds an Alerts per request: the gap is on disk too
    assert fresh.flush().sent == 0 and len(stamps) == 1
    clock.t += 0.1
    assert a.flush().sent == 1
    assert stamps == [1764421800.0, 1764421805.0]
    assert _files(tmp_path, "pushover") == []


def test_telegram_classification_is_unchanged(tmp_path: Path) -> None:
    for status, spooled in ((429, True), (502, True), (403, False)):
        w = Wire(tg=lambda r, s=status: httpx.Response(s, json={"ok": False}))  # type: ignore[misc]
        a = w.alerts(tmp_path / str(status), pushover_target=None)
        assert a.notify("t", "m", priority=3) is False
        assert bool(_files(tmp_path / str(status), "telegram")) is spooled


# ---- two channels: delivery, notices, latches ------------------------------------------------------------------------


def test_telegram_down_pushover_up_is_delivered_and_names_the_failed_channel_once_a_day(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down)
    a = w.alerts(tmp_path, clock)
    assert a.notify("stop missing", "entries off", priority=5) is True  # delivered: Pushover sent it
    titles = [f["title"] for f in w.po_forms()]
    assert titles == ["QuantDesk URGENT: stop missing", "QuantDesk ALERT: Telegram did not accept a page"]
    assert w.po_forms()[1]["priority"] == "1"
    assert a.notify("stop missing", "entries off", priority=5) is True
    assert a.notify("job failed", "m", priority=4) is True
    assert [f["title"] for f in w.po_forms()].count("QuantDesk ALERT: Telegram did not accept a page") == 1
    clock.t += 86400  # the next New York day
    assert a.notify("stop missing", "entries off", priority=5) is True
    assert [f["title"] for f in w.po_forms()].count("QuantDesk ALERT: Telegram did not accept a page") == 2
    assert all("did not accept" not in t for t in w.tg_texts())  # never on the channel that failed
    assert render(alerts_mod.NOTICE["pushover"], "")[0] == "Pushover did not accept a page"


def test_pushover_down_telegram_up_names_pushover(tmp_path: Path) -> None:
    w = Wire(po=lambda r: httpx.Response(500))
    a = w.alerts(tmp_path)
    assert a.notify("stop missing", "m", priority=5) is True
    assert any(t.startswith("QuantDesk ALERT: Pushover did not accept a page") for t in w.tg_texts())
    assert len(w.po_forms()) == 1  # the notice goes on Telegram only


def test_a_retry_does_not_page_twice_on_the_channel_that_took_it(tmp_path: Path) -> None:
    w = Wire(tg=lambda r: httpx.Response(403, json={"ok": False}))  # Telegram refuses: lost on that channel
    a = w.alerts(tmp_path)
    assert a.fire("unprotected", "stop missing", "m", priority=5)
    assert a.fire("unprotected", "stop missing", "m", priority=5) is False  # nothing new was sent or spooled
    urgent = [f for f in w.po_forms() if f["title"].startswith("QuantDesk URGENT")]
    assert len(urgent) == 1  # Pushover took it once and is latched
    assert len([t for t in w.tg_texts() if t.startswith("QuantDesk URGENT")]) == 2  # Telegram tried again
    w.tg_handler = ok_tg
    assert a.fire("unprotected", "stop missing", "m", priority=5)  # Telegram takes it now
    assert a.fire("unprotected", "stop missing", "m", priority=5) is False  # and both are latched
    assert len([f for f in w.po_forms() if f["title"].startswith("QuantDesk URGENT")]) == 1
    state = json.loads((tmp_path / "state.json").read_text())
    assert {k.split("|")[0] for k in state if "unprotected" in k} == {"pushover", "telegram"}
    assert a.resolve("unprotected", "stop back", "m")  # clears every channel's latches
    assert not a.resolve("unprotected", "stop back", "m")
    assert a.fire("unprotected", "stop missing", "m", priority=5)
    assert len([f for f in w.po_forms() if f["title"].startswith("QuantDesk URGENT")]) == 2


def test_a_core_0_2_latch_still_counts_for_telegram_and_resolves(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire()
    a = w.alerts(tmp_path, clock)
    (tmp_path / "state.json").write_text(json.dumps({f"k@{a._bucket()}": {"firing": True}}))
    assert a.fire("k", "t", "m", priority=4)  # Pushover was never latched: it pages
    assert len(w.po_forms()) == 1 and w.tg == []  # Telegram's old latch holds
    assert a.resolve("k", "t", "m")
    assert not any(v.get("firing") for v in json.loads((tmp_path / "state.json").read_text()).values())


# ---- spool: per channel, upgrade, flush losses -----------------------------------------------------------------------


def _flat(root: Path, name: str, priority: int, message: str = "m") -> None:
    spool = root / "spool"
    spool.mkdir(parents=True, exist_ok=True)
    at = dt.datetime.now(dt.UTC).isoformat()
    (spool / name).write_text(
        json.dumps({"key": "k", "id": name[:-5], "at": at, "title": "t", "message": message, "priority": priority})
    )


def test_flat_spool_is_read_as_telegrams_on_upgrade(tmp_path: Path) -> None:
    _flat(tmp_path, "00000000000000000001-a.json", 5, "first")
    _flat(tmp_path, "00000000000000000002-b.json", 3, "second")
    w = Wire()
    a = w.alerts(tmp_path)
    assert a.spool_count() == 2
    assert a.flush().sent == 2
    assert [t.split("\n", 1)[1] for t in w.tg_texts()] == ["first", "second"]
    assert w.po == []  # read as Telegram's, not re-sent on Pushover
    assert not list((tmp_path / "spool").glob("*.json")) and a.spool_count() == 0


def test_flat_spool_is_read_as_the_relays_in_relay_mode(tmp_path: Path) -> None:
    _flat(tmp_path, "00000000000000000001-a.json", 5, "first")
    seen: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202)

    a = Alerts.for_relay(tmp_path, RELAY, "gap-hunter", PUB_KEY, client=httpx.Client(transport=httpx.MockTransport(ok)))
    assert a.flush().sent == 1 and json.loads(seen[0].content)["message"] == "first"


def test_flush_drops_a_page_its_channel_now_refuses(tmp_path: Path) -> None:
    w = Wire(tg=down)
    a = w.alerts(tmp_path, pushover_target=None)
    assert not a.notify("one", "first", priority=3)
    assert not a.notify("two", "second", priority=3)
    assert len(_files(tmp_path, "telegram")) == 2

    def refuse_first(req: httpx.Request) -> httpx.Response:
        if json.loads(req.content)["text"].endswith("first"):
            return httpx.Response(400, json={"ok": False})
        return ok_tg(req)

    w.tg_handler = refuse_first
    assert a.flush() == alerts_mod.Flushed(sent=1, dropped=1, lost=0)  # dropped and counted, not kept blocking
    assert _files(tmp_path, "telegram") == []
    assert w.tg_texts()[-1].endswith("second")


def test_flush_loss_reaches_the_caller(tmp_path: Path) -> None:
    w = Wire(tg=down)
    a = w.alerts(tmp_path, pushover_target=None)
    assert a.notify("stop missing", "m", priority=5) is False  # spooled on Telegram, the only channel
    w.tg_handler = lambda r: (
        httpx.Response(403, json={"ok": False}) if "URGENT" in json.loads(r.content)["text"] else ok_tg(r)
    )
    with pytest.raises(PageLostError):
        a.notify("summary", "m", priority=2)  # the refused priority-5 page is a loss, raised to the caller
    assert w.tg_texts()[-1].startswith("QuantDesk INFO: summary")  # after the new page was sent
    assert a.notify("summary", "m2", priority=2)  # raised once

    # direct flush returns the loss instead of raising
    w.tg_handler = down
    assert a.notify("stop missing", "m", priority=5) is False
    w.tg_handler = lambda r: httpx.Response(401, json={"ok": False})
    assert a.flush()[:3] == (0, 1, 1)

    # and a Pager sets its pending PageLostError
    root = tmp_path / "pager"
    w2 = Wire(tg=down)
    b = w2.alerts(root, pushover_target=None)
    assert b.notify("stop missing", "m", priority=5) is False
    w2.tg_handler = lambda r: (
        httpx.Response(403, json={"ok": False}) if "URGENT" in json.loads(r.content)["text"] else ok_tg(r)
    )
    p = Pager(b, tick_s=0.01)
    p.fire("summary", "t", "m", priority=2)
    with pytest.raises(PageLostError):
        p.close(5)
    assert p.lost == 1


def test_a_refused_page_another_channel_holds_is_not_lost(tmp_path: Path) -> None:
    w = Wire(tg=down, po=down)
    a = w.alerts(tmp_path)
    assert a.notify("stop missing", "m", priority=5) is False  # spooled on both
    w.tg_handler = lambda r: httpx.Response(403, json={"ok": False})
    assert a._flush_channel("telegram") == alerts_mod.Flushed(sent=0, dropped=1, lost=0)  # Pushover still holds it


def test_both_channels_down_and_spool_full_is_page_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alerts_mod, "SPOOL_MAX_FILES", 2)
    w = Wire(tg=down, po=down)
    a = w.alerts(tmp_path)
    assert a.notify("low", "m", priority=4) is False
    assert a.notify("a", "m", priority=5) is False
    assert a.notify("b", "m", priority=5) is False  # the priority-4 page made room on both channels
    assert all(len(_files(tmp_path, ch)) == 2 for ch in ("pushover", "telegram"))
    with pytest.raises(PageLostError):
        a.notify("c", "m", priority=5)  # a spool full of priority-5 pages takes no more, and evicts none
    assert all(len(_files(tmp_path, ch)) == 2 for ch in ("pushover", "telegram"))
    assert a.notify("d", "m", priority=4) is False  # a lower priority page is lost quietly, as before


def test_both_channels_refuse_is_page_lost(tmp_path: Path) -> None:
    w = Wire(tg=lambda r: httpx.Response(401, json={"ok": False}), po=lambda r: httpx.Response(401))
    with pytest.raises(PageLostError):
        w.alerts(tmp_path).notify("t", "m", priority=5)


# ---- the 60 s rule ----------------------------------------------------------------------------------------------------


def test_priority_5_spooled_on_every_channel_for_60_s_is_page_lost(tmp_path: Path) -> None:
    clock = Clock()
    w = Wire(tg=down, po=down)
    a = w.alerts(tmp_path, clock)
    assert a.notify("stop missing", "m", priority=5) is False  # spooled on both: not yet a loss
    clock.t += 59
    a.flush_and_check()  # within 60 s: nothing
    clock.t += 2
    with pytest.raises(PageLostError):
        a.flush_and_check()
    a.flush_and_check()  # raised once
    assert len(_files(tmp_path, "telegram")) == 1  # still spooled: it may yet be delivered

    # a new Alerts (the api, or a restart) finds it from the disk
    root = tmp_path / "restart"
    assert w.alerts(root, clock).notify("stop missing", "m", priority=5) is False
    clock.t += 61
    with pytest.raises(PageLostError):
        w.alerts(root, clock).notify("other", "m", priority=2)

    # a page one channel sent in time is not lost
    root2 = tmp_path / "sent"
    w.po_handler = ok_po
    assert w.alerts(root2, clock).notify("stop missing", "m", priority=5)
    clock.t += 61
    w.alerts(root2, clock).flush_and_check()

    # and a Pager raises with no further page (watchdog), never waiting for the next fire
    root3 = tmp_path / "pager"
    w.po_handler = down
    p = Pager(w.alerts(root3, clock), tick_s=0.01)
    p.fire("stop", "stop missing", "m", priority=5)
    done = threading.Event()
    for _ in range(500):
        if _files(root3, "telegram") and _files(root3, "pushover"):
            done.set()
            break
        threading.Event().wait(0.01)
    assert done.is_set()
    p.check()  # spooled, inside 60 s
    clock.t += 61
    raised = threading.Event()
    for _ in range(500):
        try:
            p.check()
        except PageLostError:
            raised.set()
            break
        threading.Event().wait(0.01)
    assert raised.is_set() and p.lost == 1
    p.close(5)


def test_a_queued_priority_5_page_is_lost_after_60_s_by_check_alone(tmp_path: Path) -> None:
    clock = Clock()
    gate = threading.Event()

    def stuck(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        return ok_tg(req)

    w = Wire(tg=stuck)
    p = Pager(w.alerts(tmp_path, clock, pushover_target=None), tick_s=10, monotonic=clock)  # no sweep in the test
    p.fire("a", "t", "m", priority=3)  # holds the Telegram thread
    p.fire("stop", "stop missing", "m", priority=5)  # queued behind it
    p.check()
    clock.t += 61
    with pytest.raises(PageLostError):
        p.check()  # memory only, from the caller's thread
    gate.set()
    p.close(5)


# ---- the Pager ----------------------------------------------------------------------------------------------------------


def test_a_priority_5_page_dropped_from_a_full_queue_is_lost(tmp_path: Path) -> None:
    gate = threading.Event()

    def slow(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        return ok_tg(req)

    p = Pager(Wire(tg=slow).alerts(tmp_path, pushover_target=None), maxsize=1)
    p.fire("a", "t", "m", priority=3)
    assert _wait(lambda: p._queues["telegram"].qsize() == 0)  # the thread holds "a"
    p.fire("b", "t", "m", priority=3)  # fills the queue
    with pytest.raises(PageLostError):
        p.fire("stop", "stop missing", "m", priority=5)  # dropped: lost, raised at once
    assert p.dropped == 1 and p.lost == 1
    p.check()  # raised once
    gate.set()
    p.close(5)
    assert p.lost == 1


def test_a_slow_telegram_does_not_delay_pushover(tmp_path: Path) -> None:
    gate = threading.Event()
    got = threading.Event()

    def slow(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        return ok_tg(req)

    def po(req: httpx.Request) -> httpx.Response:
        if len(w.po_forms()) >= 2:
            got.set()
        return ok_po(req)

    w = Wire(tg=slow, po=po)
    p = Pager(w.alerts(tmp_path))
    p.fire("one", "stop missing", "m", priority=5)
    p.fire("two", "job failed", "m", priority=4)
    assert got.wait(3)  # both reached Pushover while Telegram still hangs on the first
    assert not gate.is_set()
    gate.set()
    p.close(10)
    assert len(w.tg) == 2

    # and one direct notify sends its channels concurrently: a slow Pushover does not delay Telegram either
    gate2 = threading.Event()
    seen_tg = threading.Event()

    def held(req: httpx.Request) -> httpx.Response:
        gate2.wait(5)
        return ok_po(req)

    def seen(req: httpx.Request) -> httpx.Response:
        seen_tg.set()
        return ok_tg(req)

    a = Wire(tg=seen, po=held).alerts(tmp_path / "direct")
    t = threading.Thread(target=a.notify, args=("t", "m", 5))
    t.start()
    assert seen_tg.wait(3)
    assert not gate2.is_set()
    gate2.set()
    t.join(10)


def test_pager_sends_each_channel_and_one_notice(tmp_path: Path) -> None:
    w = Wire(tg=down)
    p = Pager(w.alerts(tmp_path), tick_s=0.01)
    p.fire("stop", "stop missing", "m", priority=5)
    p.close(5)
    titles = [f["title"] for f in w.po_forms()]
    assert titles == ["QuantDesk URGENT: stop missing", "QuantDesk ALERT: Telegram did not accept a page"]
    assert p.lost == 0


# ---- relay ---------------------------------------------------------------------------------------------------------------


def _relay(tmp_path: Path, handler: Handler) -> Alerts:
    return Alerts.for_relay(
        tmp_path, RELAY, "gap-hunter", PUB_KEY, client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def test_relay_503_page_lost_is_a_loss_not_a_spool(tmp_path: Path) -> None:
    lost = httpx.Response(503, json={"error": "PAGE_LOST", "codes": ["PAGE_LOST", "PAGE_NOT_SPOOLED"]})
    a = _relay(tmp_path, lambda r: lost)
    with pytest.raises(PageLostError):
        a.notify("stop missing", "m", priority=5)
    assert _files(tmp_path, "relay") == []
    for other in (
        httpx.Response(503, json={"error": "PAGER_UNAVAILABLE", "codes": ["PAGER_UNAVAILABLE"]}),
        httpx.Response(503, text="not json"),
        httpx.Response(503, json=["PAGE_LOST"]),
        httpx.Response(500, json={"error": "PAGE_LOST"}),
    ):
        root = tmp_path / str(id(other))
        assert _relay(root, lambda r, o=other: o).notify("stop missing", "m", priority=5) is False  # type: ignore[misc]
        assert len(_files(root, "relay")) == 1  # retried from the spool
    root = tmp_path / "p4"
    assert _relay(root, lambda r: lost).notify("t", "m", priority=4) is False
    assert len(_files(root, "relay")) == 1


# ---- probe -----------------------------------------------------------------------------------------------------------------


def test_probe_reports_per_channel_and_spools_nothing(tmp_path: Path) -> None:
    w = Wire()
    a = w.alerts(tmp_path)
    a.fire("k", "t", "m", priority=4)  # a latch must not stop a probe
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*.json"))
    w.po.clear()
    w.tg.clear()
    assert a.probe() == {"pushover": "accepted", "telegram": "accepted"}
    assert [r.url.path for r in w.po] == [pushover.VALIDATE_PATH, pushover.MESSAGES_PATH]
    assert w.po_forms()[0]["priority"] == "-1"
    assert json.loads(w.tg[0].content)["disable_notification"] is True
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*.json")) == before  # no page spooled

    w.tg_handler, w.po_handler = down, (lambda r: httpx.Response(401))
    assert a.probe() == {"pushover": "refused", "telegram": "unreachable"}
    w.tg_handler, w.po_handler = (lambda r: httpx.Response(403, json={"ok": False})), (lambda r: httpx.Response(500))
    assert a.probe() == {"pushover": "unreachable", "telegram": "refused"}
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*.json")) == before

    only_tg = w.alerts(tmp_path / "tg", pushover_target=None)
    w.tg_handler = ok_tg
    assert only_tg.probe() == {"pushover": "not_configured", "telegram": "accepted"}
    assert not (tmp_path / "tg").exists()
    assert set(alerts_mod.PROBE_VERDICTS) >= {"accepted", "refused", "unreachable", "not_configured"}
    with pytest.raises(ValueError):
        _relay(tmp_path / "r", ok_tg).probe()


# ---- leaks: no Pushover token or user key anywhere but the wire's body -----------------------------------------------


def test_no_pushover_secret_in_logs_repr_exceptions_urls_or_spool(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    d = _secrets(tmp_path, PO_TOKEN + "\n", PO_USER + "\n")
    a = Alerts.from_secrets(tmp_path / "state", secrets_dir=d)
    for name in ("httpx", "httpcore"):  # an application that raises the httpx logs to DEBUG
        logging.getLogger(name).setLevel(logging.DEBUG)
    # the real HTTPTransport and httpcore pool over httpcore's socket-free backend: httpcore's DEBUG path runs
    wire = httpx.HTTPTransport()
    wire._pool = httpcore.ConnectionPool(
        network_backend=httpcore.MockBackend(
            [b"HTTP/1.1 503 Service Unavailable\r\n", b"Content-Length: 0\r\n", b"Connection: close\r\n\r\n"]
        )
    )
    try:
        a.channels[0].client._transport._inner = wire  # type: ignore[attr-defined]
        a.channels[1].client._transport._inner = httpx.MockTransport(down)  # type: ignore[attr-defined]
        assert a.notify("stop missing", "m", priority=5) is False  # spooled on both
        a.probe()
        assert a.flush().sent == 0
    finally:
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.WARNING)
    assert "HTTP Request" in caplog.text  # the httpx log ran
    assert "send_request_body" in caplog.text  # and httpcore's DEBUG log
    shown = [caplog.text, repr(a), repr(a.__dict__), repr(a.channels), repr(pushover.load(d))]
    shown += [repr(c.client._transport) for c in a.channels]  # type: ignore[attr-defined]
    shown += [p.read_text() for p in (tmp_path / "state").rglob("*") if p.is_file()]
    for text in shown:
        assert PO_TOKEN not in text and PO_USER not in text

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"down {req.url} {req.content!r}", request=req)

    a.channels[0].client._transport._inner = httpx.MockTransport(boom)  # type: ignore[attr-defined]
    with pytest.raises(httpx.TransportError) as e:
        a.channels[0].client.post(  # type: ignore[attr-defined]
            "https://api.pushover.net/1/messages.json", content=pushover.validate_form()
        )
    assert e.value.__cause__ is None and e.value.__context__ is None
    for text in (str(e.value), repr(e.value), repr(e.value.args)):
        assert PO_TOKEN not in text and PO_USER not in text
    tb = e.value.__traceback__
    while tb is not None:
        for v in tb.tb_frame.f_locals.values():
            assert not (isinstance(v, httpx.Request) and PO_TOKEN.encode() in v.content)
            assert not (isinstance(v, bytes | str) and (PO_TOKEN in str(v)))
        tb = tb.tb_next


def test_r7_pushover_client_ignores_the_environment_and_refuses_redirects(tmp_path: Path) -> None:
    a = Alerts(tmp_path, TARGET, pushover_target=PO)
    po = a.channels[0]
    client: httpx.Client = po.client  # type: ignore[attr-defined]
    assert client.follow_redirects is False and client.trust_env is False
    assert isinstance(client._transport._inner, httpx.HTTPTransport)  # type: ignore[attr-defined]
    assert {client.timeout.connect, client.timeout.read, client.timeout.write, client.timeout.pool} == {5.0}


def test_pushover_send_carries_the_client_timeout(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    def po(req: httpx.Request) -> httpx.Response:
        seen.append(dict(req.extensions))
        return ok_po(req)

    assert Wire(po=po).alerts(tmp_path).notify("t", "m", priority=4)
    assert {seen[0]["timeout"][k] for k in ("connect", "read", "write", "pool")} == {5.0}


# ---- review regressions (each failed before its fix) -------------------------------------------------------------------


def _wait(cond: Callable[[], bool], s: float = 5.0) -> bool:
    done = threading.Event()
    for _ in range(int(s / 0.01)):
        if cond():
            return True
        done.wait(0.01)
    return cond()


def test_close_with_an_unsent_priority_5_page_raises(tmp_path: Path) -> None:
    gate = threading.Event()
    texts: list[str] = []

    def stuck(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        texts.append(json.loads(req.content)["text"])
        return ok_tg(req)

    p = Pager(Wire(tg=stuck).alerts(tmp_path, pushover_target=None), tick_s=0.01)
    for i in range(3):
        p.fire(f"k{i}", "job failed", "m", priority=3)
    p.fire("stop", "stop missing", "m", priority=5)  # queued behind pages that never finish in time
    with pytest.raises(PageLostError):
        p.close(timeout_s=0.3)
    assert p.lost == 1
    gate.set()
    assert not any("URGENT" in t for t in texts)


def test_a_backward_clock_step_does_not_defer_a_priority_5_loss(tmp_path: Path) -> None:
    clock = Clock()
    a = Wire(tg=down, po=down).alerts(tmp_path / "direct", clock)
    assert a.notify("stop missing", "m", priority=5) is False  # spooled on both, marker written
    clock.t -= 3600  # the wall clock steps back an hour
    clock.t += 120  # two real minutes later; nothing was sent anywhere
    with pytest.raises(PageLostError):
        a.flush_and_check()

    clock2, mono = Clock(), Clock(100.0)
    gate = threading.Event()

    def stuck(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        return ok_tg(req)

    w = Wire(tg=stuck)
    p = Pager(w.alerts(tmp_path / "pager", clock2, pushover_target=None), tick_s=10, monotonic=mono)
    p.fire("a", "t", "m", priority=3)  # holds the Telegram thread
    p.fire("stop", "stop missing", "m", priority=5)
    clock2.t -= 3600
    mono.t += 61
    with pytest.raises(PageLostError):
        p.check()  # monotonic time decides, not the wall clock
    gate.set()
    p.close(5)


def test_a_backward_clock_step_does_not_stall_pushover_retries(tmp_path: Path) -> None:
    clock = Clock()
    answers = [httpx.Response(503)]
    w = Wire(po=lambda r: answers.pop(0) if answers else ok_po(r))
    a = w.alerts(tmp_path, clock)
    assert a.notify("t", "m", priority=4)  # Pushover 503: spooled
    clock.t -= 3600
    clock.t += 600  # ten real minutes later; the stored last request is now "in the future"
    assert a.flush().sent == 1
    assert _files(tmp_path, "pushover") == []


def test_a_priority_5_page_is_never_suppressed_by_a_latch_of_a_dropped_copy(tmp_path: Path) -> None:
    clock = Clock()
    answers = {"po": httpx.Response(503)}
    w = Wire(tg=lambda r: httpx.Response(403, json={"ok": False}), po=lambda r: answers["po"])
    a = w.alerts(tmp_path, clock)
    assert a.fire("unprotected", "stop missing", "m", priority=5)  # Pushover spooled it; Telegram refused
    assert not [k for k in alerts_mod._read_state(tmp_path) if k.startswith("pushover|")]  # a spooled copy: no latch
    answers["po"] = httpx.Response(401, json={"status": 0})
    clock.t += 6
    with pytest.raises(PageLostError):
        a.flush_and_check()  # the spooled copy is refused: lost
    clock.t += alerts_mod.REFUSED_HOLD_S + 1
    assert a._bucket() == int(Clock().t // alerts_mod.REPAGE_S)  # still the same repage bucket
    with pytest.raises(PageLostError):
        a.fire("unprotected", "another stop missing", "m", priority=5)  # nothing takes it: lost, not suppressed
    assert len(w.po_forms()) == 3  # and it was tried on Pushover


def test_the_hold_never_skips_pushover_for_a_priority_5_page(tmp_path: Path) -> None:
    answers = [httpx.Response(401, json={"status": 0})]
    w = Wire(po=lambda r: answers.pop(0) if answers else ok_po(r))
    a = w.alerts(tmp_path)
    assert a.notify("job failed", "m", priority=4)  # Telegram sent; Pushover 401: held
    assert a.notify("job failed again", "m", priority=4)
    assert len(w.po_forms()) == 1  # priority 4 respects the hold
    assert a.notify("stop missing", "m", priority=5)
    assert len(w.po_forms()) == 2 and w.po_forms()[1]["priority"] == "2"  # the emergency page went to Pushover


def test_a_plain_400_does_not_hold_pushover(tmp_path: Path) -> None:
    answers = [httpx.Response(400, json={"status": 0, "errors": ["message is too long"]})]
    w = Wire(po=lambda r: answers.pop(0) if answers else ok_po(r))
    a = w.alerts(tmp_path)
    assert a.notify("job failed", "m", priority=4)
    assert a.notify("job failed again", "m", priority=4)
    assert len(w.po_forms()) == 2  # only a token or user refusal holds
    assert not a._held("pushover")


def test_a_hung_channel_holds_a_direct_send_at_most_the_join_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert alerts_mod.JOIN_TIMEOUT_S == 2 * alerts_mod.SEND_TIMEOUT_S
    monkeypatch.setattr(alerts_mod, "JOIN_TIMEOUT_S", 0.2)
    gate, finished = threading.Event(), threading.Event()

    def hung(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        finished.set()
        raise httpx.ReadTimeout("hung", request=req)

    a = Wire(tg=hung).alerts(tmp_path)
    started = time.monotonic()
    assert a.notify("stop missing", "m", priority=5)  # Pushover sent; Telegram still hung
    assert time.monotonic() - started < 2.0
    assert len(_files(tmp_path, "telegram")) == 1  # the caller spooled it for the hung channel
    gate.set()
    assert finished.wait(5)
    assert _wait(lambda: not any(t.name == "page-telegram" for t in threading.enumerate()))
    assert len(_files(tmp_path, "telegram")) == 1  # the late thread does not spool a second copy


def test_a_legacy_priority_5_spool_file_is_covered_by_the_60_s_rule(tmp_path: Path) -> None:
    clock = Clock(dt.datetime.now(dt.UTC).timestamp())
    _flat(tmp_path, "00000000000000000001-a.json", 5, "first")  # raised now, by core 0.2.0
    a = Wire(tg=down).alerts(tmp_path, clock, pushover_target=None)
    a.flush_and_check()  # inside 60 s
    assert len(_files(tmp_path, "telegram")) == 1
    clock.t += 61
    with pytest.raises(PageLostError):
        a.flush_and_check()


def test_one_lost_page_raises_once(tmp_path: Path) -> None:
    clock, mono = Clock(), Clock(100.0)
    gate = threading.Event()

    def hung(req: httpx.Request) -> httpx.Response:
        gate.wait(5)
        return ok_po(req)

    w = Wire(tg=down, po=hung)
    p = Pager(w.alerts(tmp_path, clock), tick_s=0.01, flush_every_s=0.01, monotonic=mono)
    p.fire("stop", "stop missing", "m", priority=5)  # Pushover hangs on it; Telegram spools it
    assert _wait(lambda: len(_files(tmp_path, "telegram")) == 1)
    mono.t += 61  # lost in memory: sent on no channel within 60 s
    assert _wait(lambda: p.lost >= 1)
    with pytest.raises(PageLostError):
        p.check()
    w.tg_handler = lambda r: httpx.Response(403, json={"ok": False})  # the spooled copy is refused: the same page
    assert _wait(lambda: not _files(tmp_path, "telegram"))
    threading.Event().wait(0.1)  # the watchdog takes what the flush collected
    p.check()
    assert p.lost == 1
    gate.set()
    p.close(5)
    assert p.lost == 1


def test_probe_keeps_the_retry_gap_and_reports_a_hold_as_refused(tmp_path: Path) -> None:
    clock = Clock()
    answers = [httpx.Response(429, json={"status": 0})]
    w = Wire(po=lambda r: answers.pop(0) if answers else ok_po(r))
    a = w.alerts(tmp_path, clock)
    assert a.notify("t", "m", priority=4)  # Pushover 429: spooled
    clock.t += 4
    assert a.probe()["pushover"] == "accepted"
    clock.t += 4  # 8 s after the page, 4 s after the probe
    assert a.flush().sent == 0
    clock.t += 1.1
    assert a.flush().sent == 1

    a._hold("pushover")
    w.po.clear()
    assert a.probe() == {"pushover": "refused", "telegram": "accepted"}
    assert [r.url.path for r in w.po] == [pushover.VALIDATE_PATH, pushover.MESSAGES_PATH]  # still ran


def test_a_stale_spooled_emergency_goes_as_high_priority(tmp_path: Path) -> None:
    clock = Clock(dt.datetime.now(dt.UTC).timestamp())
    answers = [httpx.Response(503), httpx.Response(503)]
    w = Wire(po=lambda r: answers.pop(0) if answers else ok_po(r))
    a = w.alerts(tmp_path, clock)
    assert a.notify("stop missing", "m", priority=5)  # Telegram sent; Pushover 503: spooled
    assert a.notify("stop missing", "fresh", priority=5)
    f_old, _ = _files(tmp_path, "pushover")
    msg = json.loads(f_old.read_text())
    msg["at"] = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=11)).isoformat()
    f_old.write_text(json.dumps(msg))
    clock.t += 6
    assert a.flush().sent == 1
    stale = w.po_forms()[-1]
    assert stale["priority"] == "1" and "retry" not in stale and "expire" not in stale
    assert stale["message"].startswith("(delayed: ")
    clock.t += 6
    assert a.flush().sent == 1
    fresh = w.po_forms()[-1]
    assert fresh["priority"] == "2" and fresh["message"] == "fresh"  # under 10 minutes: still an emergency


def test_a_spooled_copy_without_its_marker_never_stands_in_for_a_new_priority_5_page(tmp_path: Path) -> None:
    w = Wire(tg=lambda r: httpx.Response(403, json={"ok": False}), po=lambda r: httpx.Response(503))
    a = w.alerts(tmp_path)
    assert a.fire("unprotected", "stop missing", "m", priority=5)  # spooled on Pushover, marked
    for m in (tmp_path / "spool" / ".p5").glob("*.json"):
        m.unlink()  # its loss was already counted elsewhere
    assert a.fire("unprotected", "stop missing again", "m", priority=5)  # posted and spooled again, not "held"
    assert len(w.po_forms()) == 2 and len(_files(tmp_path, "pushover")) == 2
    assert len(list((tmp_path / "spool" / ".p5").glob("*.json"))) == 1  # the new page is under the 60 s rule


@pytest.mark.parametrize("down_channel", ["pushover", "telegram"])
def test_a_repeated_priority_5_page_with_one_channel_down_is_neither_lost_nor_duplicated(
    tmp_path: Path, down_channel: str
) -> None:
    clock = Clock()
    w = Wire(**{"po" if down_channel == "pushover" else "tg": lambda r: httpx.Response(503)})
    a = w.alerts(tmp_path, clock)
    assert a.fire("unprotected", "stop missing", "m", priority=5)  # one channel sent it, the other spooled it
    a.fire("unprotected", "stop missing", "m", priority=5)  # the same alert again, same bucket
    assert len(_files(tmp_path, down_channel)) == 1  # no second copy
    assert not list((tmp_path / "spool" / ".p5").glob("*.json"))  # delivered: nothing under the 60 s rule
    clock.t += 61
    a.flush_and_check()  # no PAGE_LOST: the alert went out
