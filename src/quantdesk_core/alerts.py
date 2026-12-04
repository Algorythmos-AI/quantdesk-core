# Ported from trading-lab-research@96b66c09 src/wt/ops/alerts.py; changes: Telegram not ntfy (owner 2026-12-05), secrets from files only, httpx without redirects, stricter scrubber (no symbols, prices, accounts), NY dates, no silent pager.
"""Pages to the owner's phone through a Telegram bot (`quantdesk_core.telegram`; ntfy was removed on 2026-12-05).

  * Every title and message goes through `sanitise.render` before it is sent, spooled or recorded (#637).
  * Alerts fire on state transitions: `fire(key)` sends only when `key` was not already firing; `resolve(key)` sends
    a recovery only when it was; `once_per_day` is keyed by the New York date.
  * Delivery never raises for priority 1-4. When Telegram cannot be reached the page goes to a spool that the next call
    flushes, oldest first. A priority-5 page that can be neither delivered nor spooled raises `PageLostError`, so the
    caller fails closed (review R11). A key is latched as firing only after its page was delivered or spooled, so a
    lost page is retried by the next `fire`.
  * Telegram's permanent refusals (400 wrong chat id, 401/404 revoked or wrong token, 403 bot blocked or never
    started) are not spooled: no retry can deliver them. Such a page is lost, so a priority-5 page raises
    `PageLostError` and the caller fails closed instead of trading with a dead pager (core#2 review).
  * The bot token is only ever swapped into the request path by the transport, at the wire (`telegram.py`); the chat
    id goes in the JSON body. Every client is built by `config.http_client` (no environment, no redirects, quiet
    httpx logs), so no key reaches a log (reviews R6, R7). Each phase of a send (connect, write, read) waits at most
    5 seconds. Priority 1-3 pages
    older than a day are dropped from the spool; priority 4-5 pages are kept for a week. At most 200.
  * `Pager` puts pages on a bounded queue drained by one thread, so a slow Telegram can never delay an exit.
  * The bot token and chat id are secret files (`qd_telegram_bot_token`, `qd_telegram_chat_id`); nothing is read
    from the environment by this library.
  * Relay mode, for services with no egress (the engines): when the caller passes `relay_url` (the value of the
    `QD_ALERT_RELAY_URL` setting, read with `relay_url_from`), pages are POSTed as JSON
    `{key, priority, title, message, at}` to that internal URL (quantdesk-api's `/internal/alerts`, which forwards to
    Telegram) instead of to Telegram. The POST is signed exactly like a snapshot (`quantdesk_core.publish`: `x-qd-timestamp`,
    `x-qd-key-id`, `x-qd-signature`, key `qd_publish_key`), and every re-send of a page is signed at a later second
    than the one before, so the api never sees a replay. The body is sanitised first, exactly as for Telegram;
    transitions and the spool behave the same. Unset means direct Telegram.

Priorities: 5 trading-critical (unprotected position, latch, journal failure) · 4 job failed · 3 refusal · 2 summary.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import queue
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from quantdesk_core.clock import ET
from quantdesk_core.config import (
    SECRETS_DIR,
    http_client,
    http_transport,
    https_origin,
    internal_label,
    quiet_http_logs,
)
from quantdesk_core.errors import FailClosedError
from quantdesk_core.publish import PublishSecrets, signed_headers
from quantdesk_core.sanitise import render, scrub
from quantdesk_core.telegram import (
    DEFAULT_BASE,
    TelegramSecrets,
    TelegramTarget,
    accepted,
    body_of,
    refused,
    send_url,
    token_transport,
)

SPOOL_MAX_AGE: Final = dt.timedelta(days=1)
SPOOL_MAX_AGE_URGENT: Final = dt.timedelta(days=7)
SPOOL_MAX_FILES: Final = 200
LATE_AFTER: Final = dt.timedelta(minutes=2)
SEND_TIMEOUT_S: Final = 5.0
RELAY_SETTING: Final = "QD_ALERT_RELAY_URL"
REPAGE_S: Final = 1800  # a key that keeps firing pages again every 30 minutes (review R11)
KEEP_BUCKETS: Final = 96  # latches older than two days are pruned
KEY_MAX: Final = 80


class PageLostError(FailClosedError):
    """A priority-5 page could be neither delivered nor spooled. The caller must fail closed (stop entries)."""

    def __init__(self) -> None:
        super().__init__("PAGE_LOST")


def internal_relay_url(url: str) -> str:
    """`url` when it is an internal relay: http or https to one DNS label that names a service (`api`; never a
    numeric or hex IP, `localhost` or `metadata`, review R12), an optional port, a path, and no user part, query or
    fragment. ValueError otherwise, so a relay can never point outside the internal network."""
    p = urlsplit(url) if isinstance(url, str) else None
    if (
        p is None
        or p.scheme not in ("http", "https")
        or p.username
        or p.password
        or p.query
        or p.fragment
        or not p.path.startswith("/")
    ):
        raise ValueError("not an internal relay URL")
    internal_label(p.hostname)
    _ = p.port  # raises ValueError for a port that is not a number
    return url


def relay_url_from(settings: Mapping[str, str]) -> str | None:
    """The relay URL from `settings[QD_ALERT_RELAY_URL]` (the caller passes the mapping), None when unset or blank.
    A value that is set but not an internal relay URL raises ValueError rather than falling back to Telegram."""
    raw = settings.get(RELAY_SETTING)
    if raw is None or not raw.strip():
        return None
    return internal_relay_url(raw.strip())


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


@contextlib.contextmanager
def _locked(root: Path) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read_state(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((root / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(root: Path, state: dict[str, Any]) -> None:
    tmp = root / f".state.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        tmp.replace(root / "state.json")
    finally:
        tmp.unlink(missing_ok=True)


class Alerts:
    """Telegram delivery with a spool and transition state under `root`."""

    def __init__(
        self,
        root: Path,
        telegram: TelegramTarget | None,
        base: str = DEFAULT_BASE,
        *,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        relay_url: str | None = None,
        relay_key_id: str | None = None,
        relay_key: SecretStr | None = None,
        clock: Callable[[], float] = time.time,
        proxy: str | None = None,
    ) -> None:
        """Direct Telegram (`telegram` set, `relay_url` None) or relay mode (`relay_url`, `relay_key_id` and
        `relay_key` set; `telegram` must be None).

        Direct mode builds its own client around the token transport; `transport` replaces the network transport
        under it (tests pass a mock). `client` is for relay mode only: an injected client would bypass the token
        transport, so direct mode refuses one."""
        self.root = root
        self.relay_url = internal_relay_url(relay_url) if relay_url is not None else None
        if self.relay_url is None and telegram is None:
            raise ValueError("a Telegram bot token and chat id are needed when no relay is set")
        if self.relay_url is not None:
            if telegram is not None:
                raise ValueError("relay mode holds no Telegram token")
            if relay_key_id is None or relay_key is None:
                raise ValueError("a relay needs the publish key id and key: its POSTs are signed")
            signed_headers(b"", relay_key_id, relay_key, 1_000_000_000)  # checks the key id now, not at the first page
        elif client is not None:
            raise ValueError("direct mode builds its own client around the token transport; pass transport")
        self._relay_key_id, self._relay_key = relay_key_id, relay_key
        self._clock = clock
        self._telegram = telegram
        self.server = https_origin(base)
        quiet_http_logs()  # also for an injected client
        if telegram is not None:
            inner = transport or http_transport(proxy)
            self._client = http_client(SEND_TIMEOUT_S, transport=token_transport(inner, telegram))
        else:
            self._client = client or http_client(SEND_TIMEOUT_S, proxy, transport=transport)

    def __repr__(self) -> str:
        mode = "relay" if self.relay_url is not None else "telegram"
        return f"Alerts(root={str(self.root)!r}, mode={mode!r})"

    @classmethod
    def from_secrets(
        cls, root: Path, secrets_dir: Path = SECRETS_DIR, base: str = DEFAULT_BASE, proxy: str | None = None
    ) -> Alerts:
        """Direct Telegram with `<secrets_dir>/qd_telegram_bot_token` and `<secrets_dir>/qd_telegram_chat_id`.
        ConfigError when either is missing, empty or the wrong shape."""
        return cls(root, TelegramTarget.from_secrets(TelegramSecrets.load(secrets_dir)), base, proxy=proxy)

    @classmethod
    def for_relay(
        cls,
        root: Path,
        relay_url: str,
        key_id: str,
        key: SecretStr,
        *,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ) -> Alerts:
        """Relay mode: no Telegram token on this host; POSTs are signed with the publish key."""
        return cls(root, None, client=client, relay_url=relay_url, relay_key_id=key_id, relay_key=key, clock=clock)

    @classmethod
    def for_relay_from_secrets(cls, root: Path, relay_url: str, key_id: str, secrets_dir: Path = SECRETS_DIR) -> Alerts:
        """Relay mode with the key read from `<secrets_dir>/qd_publish_key`."""
        return cls.for_relay(root, relay_url, key_id, PublishSecrets.load(secrets_dir).qd_publish_key)

    def _post(self, msg: dict[str, Any]) -> str:
        """ "sent", "retry" (worth spooling) or "refused" (Telegram will never take it: wrong token or chat id, bot
        blocked)."""
        if self.relay_url is not None:
            return "sent" if self._post_relay(msg) else "retry"
        if self._telegram is None:
            return "retry"
        try:
            body = body_of(self._telegram, msg["title"], msg["message"], int(msg["priority"]))
            r = self._client.post(send_url(self.server), content=body, headers={"content-type": "application/json"})
            if accepted(r):
                return "sent"
            return "refused" if refused(r) else "retry"
        except Exception:  # noqa: BLE001 — delivery never raises; the page is spooled
            return "retry"

    def _post_relay(self, msg: dict[str, Any]) -> bool:
        """Sign and POST one page. `msg["signed_ts"]` records the second it was last signed at; a re-send is signed at
        a later second (ahead of the clock by at most the number of sends within one second)."""
        if self._relay_key_id is None or self._relay_key is None:
            return False
        body = json.dumps(
            {k: msg[k] for k in ("key", "priority", "title", "message", "at")}, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        try:
            last = int(msg.get("signed_ts", -1))
        except (TypeError, ValueError):
            last = -1
        ts = max(int(self._clock()), last + 1)
        msg["signed_ts"] = ts
        try:
            headers = signed_headers(body, self._relay_key_id, self._relay_key, ts)
            r = self._client.post(str(self.relay_url), content=body, headers=headers)
        except Exception:  # noqa: BLE001 — delivery never raises; the page is spooled
            return False
        return 200 <= r.status_code < 300

    def notify(self, title: str, message: str, priority: int = 3, key: str = "page") -> bool:
        """Send now (after flushing older spooled pages). True when delivered, False when spooled. Raises
        PageLostError for a priority-5 page that could not be spooled either."""
        return self._deliver(title, message, priority, key) == "sent"

    def _deliver(self, title: str, message: str, priority: int, key: str) -> str:
        """ "sent", "spooled" or "lost" (priority 1-4 only; a lost priority-5 page raises PageLostError)."""
        t, m = render(title, message)
        msg: dict[str, Any] = {
            "key": scrub(key)[:KEY_MAX] or "page",
            "id": uuid.uuid4().hex,
            "at": _now().isoformat(),
            "title": t,
            "message": m,
            "priority": max(1, min(5, int(priority))),
        }
        with contextlib.suppress(Exception):  # a broken spool must not stop a new page
            self.flush()
        outcome = self._post(msg)
        if outcome == "sent":
            return "sent"
        if outcome == "refused":  # spooling cannot help: lost, and a priority-5 page fails closed
            if msg["priority"] >= 5:
                raise PageLostError()
            return "lost"
        try:
            spool = self.root / "spool"
            spool.mkdir(parents=True, exist_ok=True)
            (spool / f"{time.time_ns():020d}-{msg['id']}.json").write_text(json.dumps(msg), encoding="utf-8")
            for old in sorted(spool.glob("*.json"))[:-SPOOL_MAX_FILES]:
                old.unlink(missing_ok=True)
        except OSError:
            if msg["priority"] >= 5:
                raise PageLostError() from None
            return "lost"
        return "spooled"

    def flush(self) -> int:
        """Deliver spooled pages oldest first, dropping expired ones. Returns the number delivered."""
        spool = self.root / "spool"
        if not spool.is_dir():
            return 0
        sent = 0
        for f in sorted(spool.glob("*.json")):
            try:
                msg = json.loads(f.read_text(encoding="utf-8"))
                msg.setdefault("key", "page")
                raised = dt.datetime.fromisoformat(msg["at"])
                age = _now() - raised
                urgent = int(msg.get("priority", 3)) >= 4
            except (OSError, ValueError, KeyError, TypeError):
                f.unlink(missing_ok=True)
                continue
            if age > (SPOOL_MAX_AGE_URGENT if urgent else SPOOL_MAX_AGE):
                f.unlink(missing_ok=True)
                continue
            stored = msg
            if age > LATE_AFTER:
                late = f"(delayed: raised {raised.astimezone(ET):%Y-%m-%d %H:%M} ET) {msg['message']}"
                msg = {**msg, "message": render("", late)[1]}
            if self._post(msg) != "sent":
                with contextlib.suppress(OSError):  # keep the last signed second for the next try
                    if "signed_ts" in msg:
                        f.write_text(json.dumps({**stored, "signed_ts": msg["signed_ts"]}), encoding="utf-8")
                break
            f.unlink(missing_ok=True)
            sent += 1
        return sent

    def _bucket(self) -> int:
        return int(self._clock() // REPAGE_S)

    def fire(self, key: str, title: str, message: str, priority: int = 4) -> bool:
        """Page when `key` starts firing; True when the page was delivered or spooled.

        Repeats while it keeps firing are not sent, but the latch lives only for one 30-minute bucket (state key
        `<key>@<bucket>`, review R11): a condition that is still firing pages again in the next bucket, so a lasting
        problem is never silent. The key is latched only after the page was delivered or spooled, so a lost page
        leaves it unlatched and the next `fire` tries again. A lost priority-5 page raises PageLostError."""
        return self._fire(f"{key}@{self._bucket()}", key, title, message, priority)

    def _fire(self, state_key: str, page_key: str, title: str, message: str, priority: int) -> bool:
        try:
            with _locked(self.root):
                if (_read_state(self.root).get(state_key) or {}).get("firing"):
                    return False
        except OSError:
            pass  # no state: page anyway rather than stay silent
        if self._deliver(title, message, priority, page_key) == "lost":
            return False
        with contextlib.suppress(OSError), _locked(self.root):
            state = self._pruned(_read_state(self.root))
            state[state_key] = {"firing": True, "since": _now().isoformat()}
            _write_state(self.root, state)
        return True

    def _pruned(self, state: dict[str, Any]) -> dict[str, Any]:
        """Drop latches of buckets more than two days old, so the state file stays small."""
        oldest = self._bucket() - KEEP_BUCKETS
        out = {}
        for k, v in state.items():
            _, at, bucket = k.rpartition("@")
            if at and bucket.isdigit() and int(bucket) < oldest:
                continue
            out[k] = v
        return out

    def resolve(self, key: str, title: str, message: str, priority: int = 2) -> bool:
        """A recovery page when `key` was firing (in any bucket); otherwise nothing."""
        try:
            with _locked(self.root):
                state = _read_state(self.root)
                mine = [
                    k for k, v in state.items() if (k == key or k.startswith(f"{key}@")) and (v or {}).get("firing")
                ]
                if not mine:
                    return False
                for k in mine:
                    state[k] = {"firing": False, "resolved": _now().isoformat()}
                _write_state(self.root, state)
        except OSError:
            return False
        self.notify(title, message, priority, key)
        return True

    def once_per_day(self, key: str, title: str, message: str, priority: int = 3, day: dt.date | None = None) -> bool:
        """At most one page per `key` per New York day (no 30-minute re-page)."""
        d = day or _now().astimezone(ET).date()
        return self._fire(f"{key}:{d.isoformat()}", key, title, message, priority)


class Pager:
    """Pages for a trading loop that must never wait on the network: a bounded queue and one daemon thread.
    A full queue drops the page and counts it in `dropped`.

    Caller contract (re-review N5): a priority-5 page that the thread could neither deliver nor spool is NOT
    swallowed. It is counted in `lost` and the `PageLostError` is re-raised in the caller's thread by the next
    `fire`, `resolve`, `check` or `close`. The caller must treat it as fail closed: stop entries (disarm) at once and
    keep managing exits. Trading loops call `check()` in their entry gate."""

    def __init__(self, alerts: Alerts, maxsize: int = 64) -> None:
        self.alerts = alerts
        self.dropped = 0
        self.lost = 0
        self._pending: PageLostError | None = None
        self._mu = threading.Lock()
        self._q: queue.Queue[tuple[Callable[..., bool], tuple[Any, ...]] | None] = queue.Queue(maxsize=maxsize)
        self._t = threading.Thread(target=self._drain, name="pager", daemon=True)
        self._t.start()

    def fire(self, key: str, title: str, message: str, priority: int = 4) -> None:
        """Queue a page. Raises PageLostError if an earlier priority-5 page was lost."""
        self._put(self.alerts.fire, (key, title, message, priority))

    def resolve(self, key: str, title: str, message: str) -> None:
        self._put(self.alerts.resolve, (key, title, message))

    def check(self) -> None:
        """Raise the PageLostError of a lost priority-5 page, once; nothing otherwise."""
        with self._mu:
            err, self._pending = self._pending, None
        if err is not None:
            raise err

    def _put(self, fn: Callable[..., bool], args: tuple[Any, ...]) -> None:
        try:
            self._q.put_nowait((fn, args))
        except queue.Full:
            self.dropped += 1
        self.check()

    def _drain(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            fn, args = item
            try:
                fn(*args)
            except PageLostError as e:
                with self._mu:
                    self.lost += 1
                    self._pending = e
            except Exception:  # noqa: BLE001, S110 — any other delivery fault must not take the pager thread down
                pass

    def close(self, timeout_s: float = 15.0) -> None:
        """Deliver what is queued (waiting at most `timeout_s`), then raise any lost priority-5 page."""
        with contextlib.suppress(queue.Full):
            self._q.put(None, timeout=timeout_s)
            self._t.join(timeout_s)
        self.check()
