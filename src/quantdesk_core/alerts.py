# Ported from trading-lab-research@96b66c09 src/wt/ops/alerts.py; changes: Telegram not ntfy (owner 2026-12-05), secrets from files only, httpx without redirects, stricter scrubber (no symbols, prices, accounts), NY dates, no silent pager.
"""Pages to the owner's phone through Telegram (`quantdesk_core.telegram`) and, for priorities 4 and 5, Pushover
(`quantdesk_core.pushover`). Decision D-031 (2026-12-18): Pushover joins Telegram for URGENT and ALERT; it supersedes
the 2026-12-05 decision "Telegram replaces ntfy, no fallback". ntfy stays removed.

  * Channels. `Alerts` holds an ordered tuple of channels, Pushover first (the sending order). Which channels a page
    goes to is the one table `pushover.PRIORITY_TABLE`: 5 -> Pushover emergency and Telegram, 4 -> Pushover high and
    Telegram, 3 and below -> Telegram only. Pushover is optional: a missing, empty, malformed or "absent"-marker pair
    turns only that channel off (`pushover_configured` False); only a bad Telegram pair is a `ConfigError`.
  * Every title and message goes through `sanitise.render` before it is sent, spooled or recorded (#637).
  * Alerts fire on state transitions: `fire(key)` sends only when `key` was not already firing; `resolve(key)` sends
    a recovery only when it was; `once_per_day` is keyed by the New York date. Latches are per channel
    (`<channel>|<key>@<bucket>`), so a retry never pages twice on the channel that already took the page; `resolve`
    clears every channel's latches (and the unprefixed latches of core 0.2.0).
  * Outcome per channel: sent, spooled, refused or lost. A page is delivered when any channel sent it, and spooled
    when none sent it and at least one spooled it. A priority-5 page raises `PageLostError` (the caller fails closed)
    when every channel refused it or failed to spool it, and also when it was sent on no channel within
    `P5_SEND_WITHIN_S` (60 s) of being raised (a page that is only spooled does not count as safe). When one channel
    failed a priority 4-5 page that another sent, a priority-4 page with fixed words ("Pushover did not accept a page",
    "Telegram did not accept a page") goes on the channel that worked, once per New York day per failed channel.
  * Spool. A page a channel could not deliver goes to `spool/<channel>/`; the next call flushes it, oldest first
    (core 0.2.0's flat `spool/*.json` is read as Telegram's, or the relay's in relay mode). A page its channel now
    refuses is dropped and counted, and a priority-5 one is a loss unless another channel still holds it. `flush`
    returns its losses (`Flushed`) instead of raising, so they are never swallowed: the public calls raise them as
    `PageLostError` after the current page was sent and latched. Priority 1-3 pages older than a day are dropped;
    priority 4-5 pages are kept for a week; at most 200 per channel, and a full spool never evicts a priority-5 page.
  * Telegram's permanent refusals (400 wrong chat id, 401/404 revoked or wrong token, 403 bot blocked or never
    started) are not spooled. Pushover refuses with any 4xx except 429; a refused page is never spooled or retried,
    and the Pushover channel then sends nothing for `REFUSED_HOLD_S`, because Pushover blocks an address that keeps
    sending requests it refused. A Pushover retry waits at least 5 s after the channel's previous request.
  * Secrets reach the wire only through each channel's transport (the bot token in Telegram's path, the Pushover token
    and user key in a rebuilt form body). Every client is built by `config.http_client` (no environment, no redirects,
    quiet httpx logs), so no key reaches a log (reviews R6, R7). Each phase of a send waits at most 5 seconds.
  * `Pager` gives each channel its own bounded queue and drain thread (Pushover first), so a slow Telegram can never
    delay the Pushover page or an exit. A priority-5 page dropped from a full queue is a loss.
  * `probe()` sends one quiet test per configured channel for the 09:05 pager check, outside the spool and the latches.
  * Secrets are files (`qd_telegram_bot_token`, `qd_telegram_chat_id`, `qd_pushover_app_token`,
    `qd_pushover_user_key`); nothing is read from the environment by this library.
  * Relay mode, for services with no egress (the engines): when the caller passes `relay_url` (the value of the
    `QD_ALERT_RELAY_URL` setting, read with `relay_url_from`), pages are POSTed as JSON
    `{key, priority, title, message, at}` to that internal URL (quantdesk-api's `/internal/alerts`, which forwards to
    the channels) instead. The POST is signed exactly like a snapshot (`quantdesk_core.publish`: `x-qd-timestamp`,
    `x-qd-key-id`, `x-qd-signature`, key `qd_publish_key`), and every re-send of a page is signed at a later second
    than the one before, so the api never sees a replay. A 503 whose error is `PAGE_LOST` on a priority-5 page is a
    loss, not a spool: the api could neither deliver nor spool it. Unset means direct.
  * Owner (core 0.3.1). Several processes may share one root (a service and its jobs; the api's requests, its flush
    thread and its jobs). Each passes `owner`, a stable role name (`md-service`, `md-jobs`). The 60 s marker of a
    priority-5 page records the role and a random id of the `Alerts` instance that raised it (`instance`, memory only,
    never logged or paged). That instance has first claim: it raises the page once it is `P5_SEND_WITHIN_S` overdue.
    Any other process (another role, a sibling or a restarted successor of the same role) claims it only after a
    further `P5_FALLBACK_GRACE_S` (120 s after it was raised), so someone always raises it, and leaves a tombstone
    (`<id>.taken`) from which the raising instance, if it still runs, raises it too. Unowned markers (core 0.3.0, a
    migrated 0.2.0 spool) and malformed ones are claimed by anyone at 60 s, unreadable ones at once. `owner=None`
    writes the 0.3.0 marker and claims every marker at 60 s, as in 0.3.0.

Priorities: 5 trading-critical (unprotected position, latch, journal failure) · 4 job failed · 3 refusal · 2 summary.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import queue
import re
import secrets
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NamedTuple, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from quantdesk_core import pushover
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
P5_SEND_WITHIN_S: Final = 60.0  # a priority-5 page sent on no channel this long after it was raised is lost (R3)
P5_FALLBACK_GRACE_S: Final = 60.0  # after the raising instance's first claim, any process claims its marker
TAKEN_KEEP_S: Final = 86400.0  # a tombstone its raising instance never collected is removed after a day
REFUSED_HOLD_S: Final = 300.0  # after a token or user refusal, Pushover sends no page below priority 5 for this long
JOIN_TIMEOUT_S: Final = 2 * SEND_TIMEOUT_S  # a direct send waits at most this for a channel, then spools for it
FUTURE_SLACK_S: Final = 5.0  # a stored time further ahead than this is a clock step, never "not yet"
CHANNEL_NAMES: Final = ("pushover", "telegram", "relay")
NOTICE: Final = {"pushover": "Pushover did not accept a page", "telegram": "Telegram did not accept a page"}
PROBE_TITLE: Final = "pager check"
PROBE_MESSAGE: Final = "quiet test of the paging channel, no action needed"
PROBE_VERDICTS: Final = ("accepted", "refused", "unreachable", "not_configured")
ROLE_PATTERN: Final = re.compile(r"[a-z][a-z0-9-]{0,31}")  # an owner role name, matched whole (re.fullmatch)


class PageLostError(FailClosedError):
    """A priority-5 page was lost: refused or unspoolable on every channel, or sent on none within 60 s. The caller
    must fail closed (stop entries)."""

    def __init__(self) -> None:
        super().__init__("PAGE_LOST")


class Flushed(NamedTuple):
    """What one flush did: pages delivered, pages dropped because their channel now refuses them, and priority-5
    pages lost (refused with no other channel holding them, or sent on no channel within 60 s)."""

    sent: int = 0
    dropped: int = 0
    lost: int = 0
    lost_ids: tuple[str, ...] = ()

    def plus(self, other: Flushed) -> Flushed:
        return Flushed(
            self.sent + other.sent,
            self.dropped + other.dropped,
            self.lost + other.lost,
            self.lost_ids + other.lost_ids,
        )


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


def _role(owner: object) -> str | None:
    """`owner` when it is None or a role name (`ROLE_PATTERN`); ValueError otherwise, without echoing the value."""
    if owner is None:
        return None
    if not isinstance(owner, str) or ROLE_PATTERN.fullmatch(owner) is None:
        raise ValueError("owner must be a role name: a-z first, then a-z, 0-9 or '-', at most 32 characters")
    return owner


def _write_whole(path: Path, text: str) -> None:
    """Write `path` through a temporary name that is not `*.json`, so no reader ever sees it half-written."""
    tmp = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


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


def _unprefixed(state_key: str) -> str:
    head, bar, rest = state_key.partition("|")
    return rest if bar and head in CHANNEL_NAMES else state_key


# ---- channels ------------------------------------------------------------------------------------------------------


class Channel(Protocol):
    """One way to reach the owner. `post` never raises: it answers `sent`, `retry` (worth spooling) or `refused`
    (never deliverable: do not spool). `probe` answers `accepted`, `refused` or `unreachable`."""

    name: str
    retry_gap_s: float  # a spooled page is retried no sooner than this after the channel's previous request
    holds_on_refusal: bool  # after a refusal the channel sends nothing for REFUSED_HOLD_S

    def post(self, msg: dict[str, Any]) -> str: ...

    def probe(self) -> str: ...

    def close(self) -> None: ...


class TelegramChannel:
    name = "telegram"
    retry_gap_s = 0.0
    holds_on_refusal = False

    def __init__(
        self, target: TelegramTarget, base: str, transport: httpx.BaseTransport | None, proxy: str | None
    ) -> None:
        self._target = target
        self.server = https_origin(base)
        self.client = http_client(SEND_TIMEOUT_S, transport=token_transport(transport or http_transport(proxy), target))

    def __repr__(self) -> str:
        return "TelegramChannel()"

    def _send(self, title: str, message: str, priority: int) -> httpx.Response:
        body = body_of(self._target, title, message, priority)
        return self.client.post(send_url(self.server), content=body, headers={"content-type": "application/json"})

    def post(self, msg: dict[str, Any]) -> str:
        try:
            r = self._send(msg["title"], msg["message"], int(msg["priority"]))
        except Exception:  # noqa: BLE001 — delivery never raises; the page is spooled
            return "retry"
        if accepted(r):
            return "sent"
        return "refused" if refused(r) else "retry"

    def probe(self) -> str:
        """One silent message (`disable_notification`, priority 1)."""
        t, m = render(PROBE_TITLE, PROBE_MESSAGE)
        try:
            r = self._send(t, m, 1)
        except Exception:  # noqa: BLE001 — a probe never raises
            return "unreachable"
        if accepted(r):
            return "accepted"
        return "refused" if refused(r) else "unreachable"

    def close(self) -> None:
        self.client.close()


class PushoverChannel:
    name = "pushover"
    retry_gap_s = pushover.RETRY_GAP_S
    holds_on_refusal = True

    def __init__(
        self, target: pushover.PushoverTarget, base: str, transport: httpx.BaseTransport | None, proxy: str | None
    ) -> None:
        self.server = https_origin(base)
        self.client = http_client(
            SEND_TIMEOUT_S, transport=pushover.transport(transport or http_transport(proxy), target)
        )

    def __repr__(self) -> str:
        return "PushoverChannel()"

    def _send(self, path: str, form: bytes) -> httpx.Response:
        return self.client.post(
            pushover.url_of(self.server, path),
            content=form,
            headers={"content-type": "application/x-www-form-urlencoded"},
        )

    def post(self, msg: dict[str, Any]) -> str:
        priority = int(msg["priority"])
        params = dict(pushover.PRIORITY_TABLE.get(priority, ())).get("pushover")
        if params is None:  # the table sends this priority to Telegram only
            return "refused"
        if msg.get("stale"):  # an emergency delivered from the spool long after it was raised must not ring 50 min
            params = pushover.HIGH
        try:
            r = self._send(pushover.MESSAGES_PATH, pushover.form_of(msg["title"], msg["message"], priority, params))
        except Exception:  # noqa: BLE001 — delivery never raises; the page is spooled
            return "retry"
        return pushover.classify(r)

    def probe(self) -> str:
        """`users/validate.json`, then one priority -1 message (no sound, no alert)."""
        t, m = render(PROBE_TITLE, PROBE_MESSAGE)
        for path, form in (
            (pushover.VALIDATE_PATH, pushover.validate_form()),
            (pushover.MESSAGES_PATH, pushover.form_of(t, m, 1, pushover.QUIET)),
        ):
            try:
                verdict = pushover.classify(self._send(path, form))
            except Exception:  # noqa: BLE001 — a probe never raises
                return "unreachable"
            if verdict != "sent":
                return "refused" if verdict in ("refused", "blocked") else "unreachable"
        return "accepted"

    def close(self) -> None:
        self.client.close()


def _relay_error(r: httpx.Response) -> str:
    try:
        data = r.json()
    except ValueError:
        return ""
    err = data.get("error") if isinstance(data, dict) else None
    return err if isinstance(err, str) else ""


class RelayChannel:
    name = "relay"
    retry_gap_s = 0.0
    holds_on_refusal = False

    def __init__(self, url: str, key_id: str, key: SecretStr, client: httpx.Client, clock: Callable[[], float]) -> None:
        self.url, self._key_id, self._key, self.client, self._clock = url, key_id, key, client, clock

    def __repr__(self) -> str:
        return "RelayChannel()"

    def post(self, msg: dict[str, Any]) -> str:
        """Sign and POST one page. `msg["signed_ts"]` records the second it was last signed at; a re-send is signed at
        a later second (ahead of the clock by at most the number of sends within one second). A 503 `PAGE_LOST` on a
        priority-5 page is `refused`: the api could neither send nor spool it (W4)."""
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
            headers = signed_headers(body, self._key_id, self._key, ts)
            r = self.client.post(self.url, content=body, headers=headers)
        except Exception:  # noqa: BLE001 — delivery never raises; the page is spooled
            return "retry"
        if 200 <= r.status_code < 300:
            return "sent"
        if r.status_code == 503 and int(msg["priority"]) >= 5 and _relay_error(r) == "PAGE_LOST":
            return "refused"
        return "retry"

    def probe(self) -> str:
        raise ValueError("no probe in relay mode: the api checks its own channels")

    def close(self) -> None:
        self.client.close()


# ---- one page, on one or more channels -----------------------------------------------------------------------------


@dataclass(eq=False)
class _Page:
    """A page raised once and delivered on each of `channels`. Built without IO, so a `Pager` can make one in the
    caller's thread; the text is rendered by the first channel that runs it."""

    id: str
    raised: float  # the Alerts clock when it was raised
    at: str
    title: str
    message: str
    priority: int
    key: str
    latch: str | None  # the latch's state key without the channel prefix; None for notify
    channels: tuple[str, ...]
    notice: bool  # may raise a "<channel> did not accept a page" notice
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    msg: dict[str, Any] | None = None
    marked: bool | None = None  # priority 5: the 60 s marker was written (None: not tried yet)
    outcomes: dict[str, str] = field(default_factory=dict)
    sent_any: bool = False
    loss_reported: bool = False
    abandoned: set[str] = field(default_factory=set)  # channels the caller stopped waiting for and spooled itself
    claimed: set[str] = field(default_factory=set)  # channels whose own thread is spooling the page


_INSTANCES: weakref.WeakSet[Alerts] = weakref.WeakSet()  # every live Alerts, for the fork hook


def _after_fork_in_child() -> None:
    """In a forked child, every `Alerts` copied from the parent becomes a new instance (`Alerts._after_fork`)."""
    for a in list(_INSTANCES):
        a._after_fork()


if hasattr(os, "register_at_fork"):  # POSIX; elsewhere there is no fork to copy an instance id
    os.register_at_fork(after_in_child=_after_fork_in_child)


class Alerts:
    """Delivery on an ordered tuple of channels with a per-channel spool and per-channel latches under `root`.

    Every public call here may do network and disk IO (a direct send waits up to `JOIN_TIMEOUT_S` per page). A trading
    loop never calls `Alerts`; it uses `Pager`, whose `fire`, `resolve` and `check` only touch memory."""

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
        pushover_target: pushover.PushoverTarget | None = None,
        pushover_base: str = pushover.DEFAULT_BASE,
        pushover_transport: httpx.BaseTransport | None = None,
        pushover_state: str = "not_configured",
        owner: str | None = None,
    ) -> None:
        """Direct (`telegram` set, `relay_url` None; Pushover too when `pushover_target` is set) or relay mode
        (`relay_url`, `relay_key_id` and `relay_key` set; `telegram` and `pushover_target` must be None).

        Direct mode builds its own clients around the secret transports; `transport` (Telegram) and
        `pushover_transport` (Pushover, default `transport`) replace the network transport under them (tests pass a
        mock). `client` is for relay mode only: an injected client would bypass the secret transports.

        `owner` is the role name of the process (see the module notes); ValueError when it is not one."""
        self.owner = _role(owner)
        self.instance = secrets.token_hex(8)  # not a secret: tells this instance's markers from a sibling's
        self.root = root
        self.relay_url = internal_relay_url(relay_url) if relay_url is not None else None
        if self.relay_url is None and telegram is None:
            raise ValueError("a Telegram bot token and chat id are needed when no relay is set")
        if self.relay_url is not None:
            if telegram is not None or pushover_target is not None:
                raise ValueError("relay mode holds no Telegram or Pushover secret")
            if relay_key_id is None or relay_key is None:
                raise ValueError("a relay needs the publish key id and key: its POSTs are signed")
            signed_headers(b"", relay_key_id, relay_key, 1_000_000_000)  # checks the key id now, not at the first page
        elif client is not None:
            raise ValueError("direct mode builds its own client around the token transport; pass transport")
        self._clock = clock
        self._telegram = telegram
        self.server = https_origin(base)
        quiet_http_logs()  # also for an injected client
        self._mu = threading.Lock()
        self._losses: set[str] = set()
        self._raised: dict[str, None] = {}  # lost pages already raised, oldest first: one page raises once
        self._last_request: dict[str, float] = {}
        self._marked: set[str] = set()  # priority-5 pages this instance marked: `flush_and_check(exiting=True)`
        channels: list[Channel] = []
        if self.relay_url is not None:
            assert relay_key_id is not None and relay_key is not None
            self._client = client or http_client(SEND_TIMEOUT_S, proxy, transport=transport)
            channels.append(RelayChannel(self.relay_url, relay_key_id, relay_key, self._client, clock))
            self._legacy = "relay"
        else:
            assert telegram is not None
            if pushover_target is not None:
                channels.append(PushoverChannel(pushover_target, pushover_base, pushover_transport or transport, proxy))
            tg = TelegramChannel(telegram, base, transport, proxy)
            channels.append(tg)
            self._client = tg.client
            self._legacy = "telegram"
        self.channels: tuple[Channel, ...] = tuple(channels)
        self._by_name: dict[str, Channel] = {c.name: c for c in channels}
        self.pushover_status = "configured" if pushover_target is not None else pushover_state
        _INSTANCES.add(self)

    def _after_fork(self) -> None:
        """A forked child's copy is a different instance from its parent: a new id (or a sibling would take the
        parent's markers as its own and leave no tombstone), a fresh lock (another thread may have held it at the
        fork), and none of the parent's pages or losses (they are the parent's to raise)."""
        self.instance = secrets.token_hex(8)
        self._mu = threading.Lock()
        self._marked = set()
        self._losses = set()

    def __repr__(self) -> str:
        mode = "relay" if self.relay_url is not None else "direct"
        return f"Alerts(root={str(self.root)!r}, mode={mode!r}, channels={self.channels_configured!r})"

    @property
    def channels_configured(self) -> tuple[str, ...]:
        """The configured channels' names in sending order (`("pushover", "telegram")`, `("telegram",)`, `("relay",)`)."""
        return tuple(c.name for c in self.channels)

    @property
    def pushover_configured(self) -> bool:
        return "pushover" in self._by_name

    @classmethod
    def from_secrets(
        cls,
        root: Path,
        secrets_dir: Path = SECRETS_DIR,
        base: str = DEFAULT_BASE,
        proxy: str | None = None,
        *,
        owner: str | None = None,
    ) -> Alerts:
        """Direct mode from the secret files under `secrets_dir`. Telegram (`qd_telegram_bot_token`,
        `qd_telegram_chat_id`) is required: ConfigError when either is missing, empty or the wrong shape. Pushover
        (`qd_pushover_app_token`, `qd_pushover_user_key`) is optional: a pair that is not usable leaves it off, and
        `pushover_status` says why (`absent`, `missing`, `empty` or `malformed`, with the first file at fault)."""
        target = TelegramTarget.from_secrets(TelegramSecrets.load(secrets_dir))
        po = pushover.load(secrets_dir)
        state = po.state if po.configured else f"{po.state}:{po.file}"
        return cls(root, target, base, proxy=proxy, pushover_target=po.target, pushover_state=state, owner=owner)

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
        owner: str | None = None,
    ) -> Alerts:
        """Relay mode: no Telegram or Pushover secret on this host; POSTs are signed with the publish key."""
        return cls(
            root, None, client=client, relay_url=relay_url, relay_key_id=key_id, relay_key=key, clock=clock, owner=owner
        )

    @classmethod
    def for_relay_from_secrets(
        cls, root: Path, relay_url: str, key_id: str, secrets_dir: Path = SECRETS_DIR, *, owner: str | None = None
    ) -> Alerts:
        """Relay mode with the key read from `<secrets_dir>/qd_publish_key`."""
        return cls.for_relay(root, relay_url, key_id, PublishSecrets.load(secrets_dir).qd_publish_key, owner=owner)

    # ---- routing and pages -----------------------------------------------------------------------------------------

    def _route(self, priority: int) -> tuple[str, ...]:
        if self.relay_url is not None:
            return ("relay",)
        return tuple(name for name, _ in pushover.PRIORITY_TABLE[priority] if name in self._by_name)

    def _new_page(
        self,
        title: str,
        message: str,
        priority: int,
        key: str,
        *,
        latch: str | None,
        only: tuple[str, ...] | None = None,
        notice: bool = True,
    ) -> _Page:
        prio = max(1, min(5, int(priority)))
        route = self._route(prio)
        return _Page(
            id=uuid.uuid4().hex,
            raised=self._clock(),
            at=_now().isoformat(),
            title=title,
            message=message,
            priority=prio,
            key=key,
            latch=latch,
            channels=route if only is None else tuple(c for c in route if c in only),
            notice=notice,
        )

    def _msg(self, page: _Page) -> dict[str, Any]:
        with page.lock:
            if page.msg is None:
                t, m = render(page.title, page.message)
                page.msg = {
                    "key": scrub(page.key)[:KEY_MAX] or "page",
                    "id": page.id,
                    "at": page.at,
                    "title": t,
                    "message": m,
                    "priority": page.priority,
                    "channels": list(page.channels),
                    "latch": page.latch,
                }
            return dict(page.msg)

    def _run(self, page: _Page, ch: str) -> str:
        """Deliver `page` on channel `ch`: `suppressed` (the channel already took it), `held` (priority 5: an earlier
        copy for the same latch waits in this channel's spool), `sent`, `spooled`, `refused` or `lost`. Never raises;
        losses found by the flush are collected for the caller.

        A priority-5 page latches a channel only when that channel sent it, and always tries Pushover, hold or not."""
        try:
            p5 = page.priority >= 5
            if page.latch is not None and self._latched(ch, page.latch, p5):
                return "suppressed"
            chan = self._by_name[ch]
            msg = self._msg(page)
            held = self._held(ch)
            if held and not p5:
                return "refused"
            if p5:  # before any IO: a process that dies mid-flush leaves the page under the 60 s rule
                self._mark(page)
            if not held:  # a held channel retries nothing from its spool
                self._collect(self._flush_channel(ch).lost_ids)
            if p5 and page.latch is not None:
                if self._latched(ch, page.latch, True):  # the flush just delivered an earlier copy
                    return "suppressed"
                delivered = any(self._latched(c, page.latch, True) for c in page.channels if c != ch)
                if self._holds_latch(ch, page.latch, marked=not delivered):  # no second copy of a waiting page
                    return "held"
            out = chan.post(msg)
            self._note_request(ch)
            if out == "blocked":
                self._hold(ch)
                out = "refused"
            if out == "sent":
                with page.lock:
                    page.sent_any = True
                if p5:
                    self._unmark(page.id)
            elif out == "retry":
                with page.lock:
                    if ch in page.abandoned:
                        return "spooled"  # the caller gave up waiting and spooled it already
                    page.claimed.add(ch)
                out = "spooled" if self._spool(ch, msg) else "lost"
            if page.latch is not None and (out == "sent" or (out == "spooled" and not p5)):
                self._latch(ch, page.latch, out)
            return out
        except Exception:  # noqa: BLE001 — a fault in one channel never stops another; counted as lost
            return "lost"

    def _settle(self, page: _Page) -> tuple[str, bool, list[tuple[str, tuple[str, ...]]]]:
        """(status, lost, notices) once every channel of `page` has an outcome. `lost` is True for a priority-5 page
        that no channel sent, spooled, holds or had already sent, or that was spooled but could not be marked for the
        60 s rule. A priority-5 latch is only ever a channel that sent the page, so `suppressed` means delivered."""
        outs = [page.outcomes.get(c, "lost") for c in page.channels]
        sent = tuple(c for c in page.channels if page.outcomes.get(c) == "sent")
        if sent:
            status = "sent"
        elif page.priority >= 5 and "suppressed" in outs:  # a channel sent this alert in this bucket: delivered
            status = "suppressed"
        elif "spooled" in outs:
            status = "spooled"
        elif "suppressed" in outs or "held" in outs:  # taken earlier, or an earlier copy waits (its marker counts)
            status = "suppressed"
        else:
            status = "lost"
        lost = False
        if page.priority >= 5 and not page.loss_reported:
            lost = status == "lost" or (status == "spooled" and page.marked is not True and "held" not in outs)
        if lost:
            page.loss_reported = True
        if page.marked and (status != "spooled" or page.loss_reported or "spooled" not in outs):
            self._unmark(page.id)
        notices: list[tuple[str, tuple[str, ...]]] = []
        if page.notice and page.priority >= 4 and sent:
            failed = [c for c in page.channels if page.outcomes.get(c) in ("spooled", "held", "refused", "lost")]
            notices = [(c, sent) for c in failed if c in NOTICE]
        return status, lost, notices

    def _notice_page(self, failed: str, working: tuple[str, ...]) -> _Page:
        day = dt.datetime.fromtimestamp(self._clock(), dt.UTC).astimezone(ET).date()
        names = " and ".join(w.capitalize() for w in working)
        return self._new_page(
            NOTICE[failed],
            f"The page went out on {names} only.",
            4,
            f"qd:channel:{failed}",
            latch=f"qd:channel:{failed}:{day.isoformat()}",
            only=working,
            notice=False,
        )

    def _run_all(self, page: _Page) -> None:
        """Run every channel of `page` concurrently, so a slow one never delays another, and wait at most
        `JOIN_TIMEOUT_S`. A channel still running then is spooled by the caller (a hung read cannot hold the caller)."""

        def one(ch: str) -> None:
            out = self._run(page, ch)
            with page.lock:
                if ch not in page.abandoned:
                    page.outcomes[ch] = out

        threads = [threading.Thread(target=one, args=(ch,), name=f"page-{ch}", daemon=True) for ch in page.channels]
        for t in threads:
            t.start()
        deadline = time.monotonic() + JOIN_TIMEOUT_S
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        for ch in page.channels:
            with page.lock:
                if ch in page.outcomes:
                    continue
                page.abandoned.add(ch)
                claimed = ch in page.claimed
            if claimed:
                out = "spooled"
            else:
                if page.priority >= 5:
                    self._mark(page)
                out = "spooled" if self._spool(ch, self._msg(page)) else "lost"
                if out == "spooled" and page.latch is not None and page.priority < 5:
                    self._latch(ch, page.latch, out)
            with page.lock:
                page.outcomes[ch] = out

    def _deliver(
        self,
        title: str,
        message: str,
        priority: int,
        key: str,
        latch: str | None = None,
        *,
        only: tuple[str, ...] | None = None,
        notice: bool = True,
    ) -> str:
        """`sent`, `spooled`, `suppressed` or `lost` (priority 1-4 only; a lost priority-5 page raises
        PageLostError)."""
        self._collect(self._overdue())
        page = self._new_page(title, message, priority, key, latch=latch, only=only, notice=notice)
        self._run_all(page)
        status, lost, notices = self._settle(page)
        for failed, working in notices:
            with contextlib.suppress(Exception):  # a notice never raises and never raises a notice of its own
                self._run_all(self._notice_page(failed, working))
        if lost:
            self._note_raised((page.id,))
            raise PageLostError()
        return status

    # ---- public API ------------------------------------------------------------------------------------------------

    def notify(self, title: str, message: str, priority: int = 3, key: str = "page") -> bool:
        """Send now on every channel of `priority` (after flushing older spooled pages). True when delivered on some
        channel, False when only spooled or lost. Raises PageLostError for a lost priority-5 page, this one or an
        earlier one found lost by the flush (after this one was sent)."""
        status = self._deliver(title, message, priority, key)
        self._raise_earlier()
        return status == "sent"

    def fire(self, key: str, title: str, message: str, priority: int = 4) -> bool:
        """Page when `key` starts firing; True when the page was delivered or spooled on some channel now.

        Repeats while it keeps firing are not sent, but the latch lives only for one 30-minute bucket (state key
        `<channel>|<key>@<bucket>`, review R11): a condition that is still firing pages again in the next bucket, so a
        lasting problem is never silent. A channel latches only after it delivered or spooled the page, so a channel
        that lost it tries again at the next `fire` while a channel that took it does not page twice. A lost
        priority-5 page raises PageLostError."""
        return self._fire(f"{key}@{self._bucket()}", key, title, message, priority)

    def _fire(self, latch: str, page_key: str, title: str, message: str, priority: int) -> bool:
        status = self._deliver(title, message, priority, page_key, latch)
        self._raise_earlier()
        return status in ("sent", "spooled")

    def resolve(self, key: str, title: str, message: str, priority: int = 2) -> bool:
        """A recovery page when `key` was firing (on any channel, in any bucket); otherwise nothing. Clears every
        channel's latches for `key`."""
        try:
            with _locked(self.root):
                state = _read_state(self.root)
                mine = []
                for k, v in state.items():
                    base = _unprefixed(k)
                    if (base == key or base.startswith(f"{key}@")) and (v or {}).get("firing"):
                        mine.append(k)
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
        """At most one page per `key` per New York day per channel (no 30-minute re-page)."""
        d = day or _now().astimezone(ET).date()
        return self._fire(f"{key}:{d.isoformat()}", key, title, message, priority)

    def flush_and_check(self, *, exiting: bool = False) -> None:
        """Flush every channel (network IO) and raise PageLostError, once per page, when a priority-5 page was lost
        since the last call: for a job or service without a Pager that wants the 60 s rule enforced with no new
        page. Never from a trading loop.

        `exiting=True` is a job's last call: every priority-5 page this instance raised that is still unsent counts as
        lost now, even inside its 60 s, because no later sweep of this process will see it. Its marker stays, so
        another process raises it again after the grace if it is still unsent. Call it after this instance's other
        senders (threads, a Pager) have stopped: a page still being posted then counts as lost too, a false alarm in
        the fail-closed direction, where excluding it would let a send that never finishes go uncounted."""
        self._collect(self.flush().lost_ids)
        if exiting:
            self._collect(self._unsent_mine())
        self._raise_earlier()

    def flush(self) -> Flushed:
        """Deliver spooled pages oldest first on every channel, dropping expired ones and ones their channel now
        refuses. Never raises: the losses are returned, with the priority-5 pages sent on no channel within 60 s."""
        ids = self._overdue()
        total = Flushed(lost=len(ids), lost_ids=tuple(ids))
        for c in self.channels:
            total = total.plus(self._flush_channel(c.name))
        unique = tuple(dict.fromkeys(total.lost_ids))
        return total._replace(lost=len(unique), lost_ids=unique)

    def spool_count(self) -> int:
        """How many pages wait in every channel's spool (and core 0.2.0's flat spool)."""
        n = 0
        for c in self.channels:
            with contextlib.suppress(OSError):
                n += len(list((self.root / "spool" / c.name).glob("*.json")))
        with contextlib.suppress(OSError):
            n += len(list((self.root / "spool").glob("*.json")))
        return n

    def probe(self) -> dict[str, str]:
        """One quiet test per channel for the 09:05 pager check: Telegram silent, Pushover `users/validate.json` then
        a priority -1 message. Outside the spool, the latches and the refusal hold: nothing is written, nothing is
        retried later. Each verdict is `accepted`, `refused`, `unreachable` or `not_configured`. ValueError in relay
        mode (the api checks its own channels)."""
        if self.relay_url is not None:
            raise ValueError("no probe in relay mode")
        out = {"pushover": "not_configured", "telegram": "not_configured"}
        for c in self.channels:
            held = self._held(c.name)
            out[c.name] = c.probe()
            if c.retry_gap_s:  # a spooled retry keeps its gap after the probe's requests
                self._note_request(c.name)
            if held:  # on hold after a token or user refusal: the 09:05 check must see it broken
                out[c.name] = "refused"
        return out

    # ---- losses ----------------------------------------------------------------------------------------------------

    def _collect(self, ids: Iterable[str]) -> None:
        ids = set(ids)
        if ids:
            with self._mu:
                self._losses |= ids

    def _take_losses(self) -> set[str]:
        """The ids of priority-5 pages found lost since the last call and not raised yet."""
        with self._mu:
            ids, self._losses = self._losses - self._raised.keys(), set()
        return ids

    def _note_raised(self, ids: Iterable[str]) -> None:
        """Remember pages already raised in this process (by this Alerts or its Pager), so none raises twice."""
        with self._mu:
            for i in ids:
                self._raised.pop(i, None)
                self._raised[i] = None  # the most recent last
            if len(self._raised) > 4096:  # bounded: keep the most recent; old ids cannot come back
                self._raised = dict.fromkeys(list(self._raised)[-1024:])

    def _raise_earlier(self) -> None:
        ids = self._take_losses()
        if ids:
            self._note_raised(ids)
            raise PageLostError()

    # ---- the 60 s marker of a priority-5 page ----------------------------------------------------------------------

    def _marks(self) -> Path:
        return self.root / "spool" / ".p5"

    def _mark(self, page: _Page) -> None:
        with page.lock:  # claim it; the write happens outside the lock, which Pager.check never waits on
            if page.marked is not None:
                return
            page.marked = False
        body: dict[str, Any] = {"raised": page.raised}
        if self.owner is not None:
            body["owner"], body["instance"] = self.owner, self.instance
        try:
            self._marks().mkdir(parents=True, exist_ok=True)
            _write_whole(self._marks() / f"{page.id}.json", json.dumps(body))
        except OSError:
            return
        page.marked = True
        with self._mu:
            self._marked.add(page.id)
            known = set(self._marked) if len(self._marked) > 1024 else None
        if known is not None:  # bounded: forget the ids whose page was sent or counted (no disk IO under the lock)
            gone = {i for i in known if not self._is_marked(i)}
            with self._mu:
                self._marked -= gone

    def _unmark(self, page_id: str) -> None:
        with contextlib.suppress(OSError):
            (self._marks() / f"{page_id}.json").unlink(missing_ok=True)

    def _is_marked(self, page_id: str) -> bool:
        return (self._marks() / f"{page_id}.json").is_file()

    def _read_marker(self, path: Path) -> tuple[float, str, str | None]:
        """(raised, claim, instance) for one marker. `claim` says who may take it now:

          * `own`: this instance raised it; it claims it at 60 s.
          * `first`: anyone claims it at 60 s, as in 0.3.0: this instance has no owner, or the marker has no owner or a
            malformed one (core 0.3.0, a migrated 0.2.0 spool), or cannot be read at all.
          * `fallback`: another instance raised it (another role, or a sibling or predecessor of this role); this
            instance claims it only after the grace, so the raising instance has first claim.

        An unreadable marker, or an unreadable time, is `-inf`: overdue at once for everyone (fail closed: a page
        nobody can prove was sent must be raised by someone). `instance` is the raising instance's id, if any."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return float("-inf"), "first", None
        if not isinstance(data, dict):
            return float("-inf"), "first", None
        try:
            raised = float(data["raised"])
        except (KeyError, TypeError, ValueError):
            raised = float("-inf")
        owner, inst = data.get("owner"), data.get("instance")
        instance = inst if isinstance(inst, str) else None
        if self.owner is None or not isinstance(owner, str) or ROLE_PATTERN.fullmatch(owner) is None:
            claim = "first"
        elif owner == self.owner and instance == self.instance:
            claim = "own"
        else:
            claim = "fallback"
        return raised, claim, instance

    def _may_claim_now(self, path: Path) -> bool:
        """This instance may take the marker at once (a refused page, a copy that holds a repeat): its own, or one
        anyone may claim. A marker another instance raised stays for that instance's first claim."""
        return self._read_marker(path)[1] != "fallback"

    def _overdue(self) -> list[str]:
        """The ids of priority-5 pages sent on no channel in time: this instance's own and unowned ones 60 s after they
        were raised, another instance's 60 s later still (`_read_marker`). Each marker is claimed (removed, or renamed
        to a tombstone) by exactly one caller, so it is counted once per process. Also the ids of this instance's own
        pages that another process claimed after the grace (their tombstones), so the raising instance learns of
        them too."""
        self._migrate()
        out: list[str] = []
        try:
            marks = sorted(self._marks().glob("*.json"))
        except OSError:
            return out
        now = self._clock()
        made: set[str] = set()  # tombstones this sweep made: never removed in the same pass
        for m in marks:
            raised, claim, instance = self._read_marker(m)  # an unreadable marker is a page we cannot prove was sent
            limit = P5_SEND_WITHIN_S + (P5_FALLBACK_GRACE_S if claim == "fallback" else 0.0)
            # a marker raised in the future means the wall clock stepped back: overdue, never "not yet"
            if 0 <= now - raised <= limit or 0 < raised - now <= FUTURE_SLACK_S:
                continue
            try:
                if instance is not None and instance != self.instance:
                    stone = m.with_suffix(".taken")
                    m.rename(stone)  # the claim; its raising instance raises it too, if it still runs
                    made.add(stone.name)
                    self._stamp(stone, now)
                else:
                    m.unlink()
            except OSError:
                continue  # another caller claimed it
            out.append(m.stem)
        out += self._taken_mine(now, made)
        return out

    @staticmethod
    def _json(path: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _stamp(self, stone: Path, now: float) -> None:
        """Record when a tombstone was taken (`taken`), written whole. A tombstone ages from that, never from the
        page's own `raised`: a page raised long ago, or a corrupt `raised`, must not remove the stone at once."""
        with contextlib.suppress(OSError):
            _write_whole(stone, json.dumps({**(self._json(stone) or {}), "taken": now}))

    def _taken_mine(self, now: float, made: set[str] | frozenset[str] = frozenset()) -> list[str]:
        """Collect this instance's tombstones (its pages another process claimed after the grace) and remove the
        tombstones nobody collected within `TAKEN_KEEP_S` of being taken (their raising instance is gone). A stone
        made in this pass is never removed; one with no readable claim time is stamped now and aged from then."""
        out: list[str] = []
        try:
            stones = sorted(self._marks().glob("*.taken"))
        except OSError:
            return out
        for t in stones:
            data = self._json(t)
            if data is not None and data.get("instance") == self.instance:
                with contextlib.suppress(OSError):
                    t.unlink()
                    out.append(t.stem)
                continue
            if t.name in made:
                continue
            try:
                taken = float((data or {})["taken"])
            except (KeyError, TypeError, ValueError):
                self._stamp(t, now)
                continue
            if now - taken > TAKEN_KEEP_S:
                with contextlib.suppress(OSError):
                    t.unlink()
        return out

    def _unsent_mine(self) -> list[str]:
        """The ids of priority-5 pages this instance raised that are not sent and not counted yet: its markers still
        there, which are left in place (another process still raises them after the grace), and its tombstones (a
        sibling took the marker meanwhile), which are collected, so a page is counted once either way."""
        with self._mu:
            ids = sorted(self._marked)
        out = [i for i in ids if self._is_marked(i)]
        out += self._taken_mine(self._clock())
        return list(dict.fromkeys(out))

    # ---- spool, latches, refusal hold --------------------------------------------------------------------------------

    def _files(self, ch: str) -> list[Path]:
        if ch == self._legacy:
            self._migrate()
        try:
            return sorted((self.root / "spool" / ch).glob("*.json"), key=lambda p: p.name)
        except OSError:
            return []

    def _migrate(self) -> None:
        """Move core 0.2.0's flat `spool/*.json` into the spool of Telegram (or the relay in relay mode). A priority-5
        page gets its 60 s marker from its own `at`, so an upgrade never hides an unsent page."""
        spool = self.root / "spool"
        try:
            flat = sorted(spool.glob("*.json"))
        except OSError:
            return
        for f in flat:
            try:
                msg = json.loads(f.read_text(encoding="utf-8"))
                if not isinstance(msg, dict):
                    raise ValueError("not a page")
            except (OSError, ValueError):
                f.unlink(missing_ok=True)
                continue
            page_id = str(msg.get("id") or f.stem.partition("-")[2] or f.stem)
            msg["id"] = page_id
            msg.setdefault("channels", [self._legacy])
            try:
                d = spool / self._legacy
                d.mkdir(parents=True, exist_ok=True)
                if int(msg.get("priority", 3)) >= 5 and not self._is_marked(page_id):
                    try:
                        raised = dt.datetime.fromisoformat(msg["at"]).timestamp()
                    except (KeyError, TypeError, ValueError):
                        raised = 0.0  # no time: overdue at once
                    self._marks().mkdir(parents=True, exist_ok=True)
                    _write_whole(self._marks() / f"{page_id}.json", json.dumps({"raised": raised}))  # unowned
                tmp = d / f"{f.name}.tmp"  # not *.json: no reader sees it half-written
                tmp.write_text(json.dumps(msg), encoding="utf-8")
                tmp.replace(d / f.name)
                f.unlink()
            except (OSError, ValueError, TypeError):
                continue

    def _spool(self, ch: str, msg: dict[str, Any]) -> bool:
        """Write `msg` to `ch`'s spool. When the spool is full, the oldest pages below priority 5 make room; a
        priority-5 page is never evicted, so a spool full of them refuses the new page (False)."""
        try:
            spool = self.root / "spool" / ch
            spool.mkdir(parents=True, exist_ok=True)
            files = sorted(spool.glob("*.json"))
            excess = len(files) - SPOOL_MAX_FILES + 1
            for old in files:
                if excess <= 0:
                    break
                if _priority_of(old) < 5:
                    old.unlink(missing_ok=True)
                    excess -= 1
            if excess > 0:
                return False
            (spool / f"{time.time_ns():020d}-{msg['id']}.json").write_text(json.dumps(msg), encoding="utf-8")
        except OSError:
            return False
        return True

    def _flush_channel(self, ch: str) -> Flushed:
        """Retry `ch`'s spooled pages, oldest first. A channel with a retry gap (Pushover) sends at most one, and only
        when its previous request is at least the gap ago; a held channel sends none. A copy dropped (refused or
        expired) clears its channel's latch, so a later page for the same key is never suppressed by it."""
        chan = self._by_name[ch]
        files = self._files(ch)
        if not files or self._held(ch):
            return Flushed()
        if chan.retry_gap_s and self._clock() - self._last(ch) < chan.retry_gap_s:
            return Flushed()
        sent = dropped = 0
        lost: list[str] = []
        for f in files:
            got = self._spooled(ch, f)
            if got is None:
                continue
            stored, msg, prio, latch = got
            out = chan.post(msg)
            self._note_request(ch)
            if out == "sent":
                f.unlink(missing_ok=True)
                sent += 1
                if prio >= 5:
                    self._unmark(str(msg.get("id", "")))
                if latch is not None:
                    self._latch(ch, latch, "sent")
            elif out in ("refused", "blocked"):  # W5: a page its channel now refuses is dropped, never kept blocking
                f.unlink(missing_ok=True)
                dropped += 1
                self._unlatch(ch, latch)
                if prio >= 5 and self._lost_on_refusal(ch, msg):
                    lost.append(str(msg.get("id", "")))
                if out == "blocked":
                    self._hold(ch)
                    break
                continue
            else:
                with contextlib.suppress(OSError):  # keep the last signed second for the next try
                    if "signed_ts" in msg:
                        f.write_text(json.dumps({**stored, "signed_ts": msg["signed_ts"]}), encoding="utf-8")
                break
            if chan.retry_gap_s:
                break
        return Flushed(sent, dropped, len(lost), tuple(lost))

    def _spooled(self, ch: str, f: Path) -> tuple[dict[str, Any], dict[str, Any], int, str | None] | None:
        """(stored, to send, priority, latch) for one spool file; None when it was unreadable or expired (removed, and
        an expired copy's latch cleared). A page older than two minutes carries the "(delayed: ...)" prefix; an
        emergency older than `pushover.STALE_EMERGENCY_S` is marked stale (Pushover sends it as high, not 2)."""
        try:
            msg = json.loads(f.read_text(encoding="utf-8"))
            msg.setdefault("key", "page")
            raised = dt.datetime.fromisoformat(msg["at"])
            age = _now() - raised
            prio = int(msg.get("priority", 3))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            f.unlink(missing_ok=True)
            return None
        latch = msg.get("latch") if isinstance(msg.get("latch"), str) else None
        if age > (SPOOL_MAX_AGE_URGENT if prio >= 4 else SPOOL_MAX_AGE):
            f.unlink(missing_ok=True)
            self._unlatch(ch, latch)
            return None
        out = msg
        if age > LATE_AFTER:
            late = f"(delayed: raised {raised.astimezone(ET):%Y-%m-%d %H:%M} ET) {msg['message']}"
            out = {**out, "message": render("", late)[1]}
        if prio >= 5 and age.total_seconds() > pushover.STALE_EMERGENCY_S:
            out = {**out, "stale": True}
        return msg, out, prio, latch

    def _lost_on_refusal(self, ch: str, msg: dict[str, Any]) -> bool:
        """A refused priority-5 page is lost unless another channel sent it already (its marker is gone) or still
        holds it in its spool. The marker is claimed by removing it, so only one caller counts the page. A page
        another instance raised (the spools are shared) keeps its marker: that instance raises it at 60 s, and anyone
        after the grace (120 s)."""
        page_id = str(msg.get("id", ""))
        raw = msg.get("channels")
        channels = [str(c) for c in raw] if isinstance(raw, list) else [ch]
        for other in channels:
            if (
                other != ch
                and other in self._by_name
                and any(p.name.endswith(f"-{page_id}.json") for p in self._files(other))
            ):
                return False
        marker = self._marks() / f"{page_id}.json"
        if not self._may_claim_now(marker):
            return False
        try:
            marker.unlink()
        except OSError:
            return False  # sent elsewhere, already counted, or claimed by another caller
        return True

    def _holds_latch(self, ch: str, latch: str, *, marked: bool) -> bool:
        """`ch`'s spool holds a priority-5 copy for `latch`. With `marked`, only a copy the 60 s rule still covers for
        this instance (its marker is there, and is this instance's own or anyone's to claim) counts: a copy without
        one (already counted lost, or sent elsewhere) or under another instance's marker (another role, or a sibling
        of this role, which has first claim) stands in for a new page only when another channel already sent the
        alert. A copy that stands in for this process's page is counted by its exit check (`Pager.close`,
        `flush_and_check(exiting=True)`) as if this instance had raised it."""
        for f in self._files(ch):
            with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
                held = json.loads(f.read_text(encoding="utf-8"))
                if held.get("latch") != latch or int(held.get("priority", 0)) < 5:
                    continue
                if not marked:
                    return True
                marker = self._marks() / f"{held['id']}.json"
                if marker.is_file() and self._may_claim_now(marker):
                    with self._mu:  # it stands in for this process's page: its exit check counts it
                        self._marked.add(str(held["id"]))
                    return True
        return False

    def _note_request(self, ch: str) -> None:
        now = self._clock()
        with self._mu:
            self._last_request[ch] = now
        if self._by_name[ch].retry_gap_s:  # on disk too: the api builds an Alerts per request
            with contextlib.suppress(OSError):
                d = self.root / "spool" / ch
                d.mkdir(parents=True, exist_ok=True)
                (d / ".last").write_text(repr(now), encoding="utf-8")

    def _last(self, ch: str) -> float:
        """The channel's previous request. A time in the future (the wall clock stepped back) counts as absent, so a
        clock step never stalls the retries."""
        with self._mu:
            mem = self._last_request.get(ch, float("-inf"))
        try:
            disk = float((self.root / "spool" / ch / ".last").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            disk = float("-inf")
        now = self._clock()
        return max((t for t in (mem, disk) if t <= now + FUTURE_SLACK_S), default=float("-inf"))

    def _hold(self, ch: str) -> None:
        with contextlib.suppress(OSError):
            d = self.root / "spool" / ch
            d.mkdir(parents=True, exist_ok=True)
            (d / ".held").write_text(repr(self._clock()), encoding="utf-8")

    def _held(self, ch: str) -> bool:
        if not self._by_name[ch].holds_on_refusal:
            return False
        try:
            since = float((self.root / "spool" / ch / ".held").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return 0 <= self._clock() - since < REFUSED_HOLD_S

    def _bucket(self) -> int:
        return int(self._clock() // REPAGE_S)

    def _latched(self, ch: str, latch: str, sent_only: bool = False) -> bool:
        """`ch` already took the page for `latch`. With `sent_only` (priority 5) only a latch the channel set when it
        sent the page counts: never one from a spooled copy, nor a core 0.2.0 latch."""
        try:
            with _locked(self.root):
                state = _read_state(self.root)
        except OSError:
            return False  # no state: page anyway rather than stay silent
        mine = state.get(f"{ch}|{latch}") or {}
        if isinstance(mine, dict) and mine.get("firing") and (not sent_only or mine.get("via") == "sent"):
            return True
        if sent_only or ch != self._legacy:
            return False
        old = state.get(latch) or {}
        return isinstance(old, dict) and bool(old.get("firing"))  # a core 0.2.0 latch

    def _latch(self, ch: str, latch: str, via: str) -> None:
        with contextlib.suppress(OSError), _locked(self.root):
            state = self._pruned(_read_state(self.root))
            state[f"{ch}|{latch}"] = {"firing": True, "via": via, "since": _now().isoformat()}
            _write_state(self.root, state)

    def _unlatch(self, ch: str, latch: str | None) -> None:
        if latch is None:
            return
        with contextlib.suppress(OSError), _locked(self.root):
            state = _read_state(self.root)
            if state.pop(f"{ch}|{latch}", None) is not None:
                _write_state(self.root, state)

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


def _priority_of(path: Path) -> int:
    try:
        return int(json.loads(path.read_text(encoding="utf-8")).get("priority", 3))
    except (OSError, ValueError, TypeError, AttributeError):
        return 0  # unreadable: the first to make room


class Pager:
    """Pages for a trading loop that must never wait on the network: one bounded queue and one daemon thread per
    channel (Pushover first), so a slow channel never delays another, plus a watchdog thread. A full queue drops the
    page and counts it in `dropped`; a dropped priority-5 page is also a loss.

    Caller contract (re-review N5): a priority-5 page that was lost (refused or unspoolable on every channel, dropped
    from a full queue, or sent on no channel within 60 s of `fire`) is NOT swallowed. It is counted in `lost` and the
    `PageLostError` is re-raised in the caller's thread by the next `fire`, `resolve`, `check` or `close`. The caller
    must treat it as fail closed: stop entries (disarm) at once and keep managing exits. Trading loops call `check()`
    in their entry gate; it does no IO. The 60 s rule in memory runs on `monotonic`, so a wall-clock step cannot
    defer it; `close` counts every priority-5 page it leaves unsent as lost. With an `owner` (core 0.3.1) that includes
    a page that was spooled and is still unsent inside its 60 s: its marker is left, and another process raises it
    after the grace if it is still unsent."""

    def __init__(
        self,
        alerts: Alerts,
        maxsize: int = 64,
        *,
        tick_s: float = 1.0,
        flush_every_s: float = 5.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.alerts = alerts
        self._mono = monotonic
        self.dropped = 0
        self.lost = 0
        self._pending: PageLostError | None = None
        self._mu = threading.Lock()
        self._open: dict[str, tuple[_Page, float]] = {}  # priority-5 pages not yet settled, with their monotonic time
        self._reported: set[str] = set()
        self._deferred: list[_Page] = []
        self._tick_s, self._flush_every_s = tick_s, flush_every_s
        self._stop = threading.Event()
        self._queues: dict[str, queue.Queue[tuple[Any, ...] | None]] = {
            name: queue.Queue(maxsize=maxsize) for name in alerts.channels_configured
        }
        self._threads = [
            threading.Thread(target=self._drain, args=(name,), name=f"pager-{name}", daemon=True)
            for name in alerts.channels_configured
        ]
        self._watch = threading.Thread(target=self._watchdog, name="pager-watchdog", daemon=True)
        for t in self._threads:
            t.start()
        self._watch.start()

    def fire(self, key: str, title: str, message: str, priority: int = 4) -> None:
        """Queue a page on each of its channels. Raises PageLostError if an earlier priority-5 page was lost."""
        a = self.alerts
        self._enqueue(a._new_page(title, message, priority, key, latch=f"{key}@{a._bucket()}"))
        self.check()

    def resolve(self, key: str, title: str, message: str) -> None:
        name = self.alerts._route(2)[0]
        self._put(name, ("call", self.alerts.resolve, (key, title, message)))
        self.check()

    def check(self) -> None:
        """Raise the PageLostError of a lost priority-5 page, once; nothing otherwise. Memory only: also raises for a
        queued or running priority-5 page sent on no channel 60 s after it was fired."""
        self._overdue_in_memory()
        with self._mu:
            err, self._pending = self._pending, None
        if err is not None:
            raise err

    def close(self, timeout_s: float = 15.0) -> None:
        """Deliver what is queued, notices included (waiting at most `timeout_s`), then raise any lost priority-5
        page."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and any(q.unfinished_tasks for q in self._queues.values()):
            self._stop.wait(0.01)  # a page being sent may still queue a notice on another channel
        for q in self._queues.values():
            with contextlib.suppress(queue.Full):
                q.put(None, timeout=max(0.0, deadline - time.monotonic()))
        for t in self._threads:
            t.join(max(0.0, deadline - time.monotonic()))
        self._stop.set()
        self._watch.join(max(0.0, deadline - time.monotonic()))
        self._sweep()
        left: list[_Page] = []
        for q in self._queues.values():  # pages no thread reached in time
            while True:
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    break
                if item is not None and item[0] == "page":
                    left.append(item[1])
        with self._mu:
            left += [p for p, _ in self._open.values()]
        for p in left:
            if p.priority >= 5 and not p.sent_any and not p.loss_reported:
                p.loss_reported = True
                self._lose(p.id)
        if self.alerts.owner is not None:  # spooled and settled, still unsent: no later sweep of this process sees it
            for page_id in self.alerts._unsent_mine():
                self._lose(page_id)
        self.check()

    # ---- internals -------------------------------------------------------------------------------------------------

    def _lose(self, page_id: str | None = None) -> None:
        with self._mu:
            if page_id is not None:
                if page_id in self._reported:
                    return
                self._reported.add(page_id)
            self.lost += 1
            self._pending = PageLostError()
        if page_id is not None:  # a later flush_and_check on the same Alerts does not raise it again
            self.alerts._note_raised((page_id,))

    def _put(self, name: str, item: tuple[Any, ...]) -> bool:
        try:
            self._queues[name].put_nowait(item)
        except queue.Full:
            with self._mu:
                self.dropped += 1
            return False
        return True

    def _enqueue(self, page: _Page) -> None:
        if not page.channels:
            return
        if page.priority >= 5:
            with self._mu:
                self._open[page.id] = (page, self._mono())
        for name in page.channels:
            if not self._put(name, ("page", page)):
                if page.priority >= 5:
                    with page.lock:
                        page.loss_reported = True
                    self._lose(page.id)
                self._record(page, name, "lost", in_caller=True)

    def _record(self, page: _Page, name: str, out: str, *, in_caller: bool) -> None:
        with page.lock:
            page.outcomes[name] = out
            done = len(page.outcomes) == len(page.channels)
        if not done:
            return
        if in_caller:  # settling may touch the disk: the watchdog does it, never the caller's thread
            with self._mu:
                self._deferred.append(page)
        else:
            self._settle(page)

    def _settle(self, page: _Page) -> None:
        _, lost, notices = self.alerts._settle(page)
        if lost:
            self._lose(page.id)
        with self._mu:
            self._open.pop(page.id, None)
        for failed, working in notices:
            n = self.alerts._notice_page(failed, working)
            for name in n.channels:
                if not self._put(name, ("page", n)):
                    self._record(n, name, "lost", in_caller=False)

    def _drain(self, name: str) -> None:
        last_flush = time.monotonic()
        while True:
            try:
                item = self._queues[name].get(timeout=self._tick_s)
            except queue.Empty:
                if time.monotonic() - last_flush >= self._flush_every_s:
                    last_flush = time.monotonic()
                    with contextlib.suppress(Exception):
                        self.alerts._collect(self.alerts._flush_channel(name).lost_ids)
                self._take()
                continue
            if item is None:
                self._queues[name].task_done()
                return
            try:
                if item[0] == "page":
                    page: _Page = item[1]
                    self._record(page, name, self.alerts._run(page, name), in_caller=False)
                else:
                    fn, args = item[1], item[2]
                    fn(*args)
            except PageLostError:
                self._lose()
            except Exception:  # noqa: BLE001, S110 — any other delivery fault must not take the pager thread down
                pass
            self._take()
            self._queues[name].task_done()

    def _take(self) -> None:
        for page_id in self.alerts._take_losses():
            self._lose(page_id)

    def _watchdog(self) -> None:
        while not self._stop.wait(self._tick_s):
            with contextlib.suppress(Exception):
                self._sweep()

    def _sweep(self) -> None:
        for page_id in self.alerts._overdue():
            self._lose(page_id)
        with self._mu:
            deferred, self._deferred = self._deferred, []
        for page in deferred:
            self._settle(page)
        self._overdue_in_memory()
        self._take()

    def _overdue_in_memory(self) -> None:
        now = self._mono()
        with self._mu:
            late = [
                p
                for p, at in self._open.values()
                if not p.sent_any and not p.loss_reported and now - at > P5_SEND_WITHIN_S
            ]
        for p in late:
            p.loss_reported = True  # a plain flag: the caller's thread never waits on a page's lock
            self._lose(p.id)
