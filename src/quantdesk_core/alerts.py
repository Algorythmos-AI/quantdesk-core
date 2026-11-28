# Ported from trading-lab-research@96b66c09 src/wt/ops/alerts.py; changes: topic from a secret file only, httpx without redirects, stricter scrubber (no symbols, prices, accounts), NY dates, no silent pager.
"""Pages to the owner's phone through ntfy.

  * Every title and message goes through `sanitise.render` before it is sent, spooled or recorded (#637).
  * Alerts fire on state transitions: `fire(key)` sends only when `key` was not already firing; `resolve(key)` sends
    a recovery only when it was; `once_per_day` is keyed by the New York date.
  * Delivery never raises. When ntfy cannot be reached the page goes to a spool that the next call flushes, oldest
    first. Priority 1-3 pages older than a day are dropped; priority 4-5 pages are kept for a week. At most 200.
  * `Pager` puts pages on a bounded queue drained by one thread, so a slow ntfy can never delay an exit.
  * The topic is a secret file (`qd_ntfy_topic`); nothing is read from the environment.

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
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from quantdesk_core.clock import ET
from quantdesk_core.config import SECRETS_DIR, FileSecrets
from quantdesk_core.sanitise import render

DEFAULT_SERVER: Final = "https://ntfy.sh"
SPOOL_MAX_AGE: Final = dt.timedelta(days=1)
SPOOL_MAX_AGE_URGENT: Final = dt.timedelta(days=7)
SPOOL_MAX_FILES: Final = 200
LATE_AFTER: Final = dt.timedelta(minutes=2)
SEND_TIMEOUT_S: Final = 5.0


class AlertSecrets(FileSecrets):
    qd_ntfy_topic: SecretStr


def https_origin(url: str) -> str:
    """`url` when it is a plain https origin (no user part, query or fragment); ValueError otherwise."""
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("not a plain https URL")
    return url.rstrip("/")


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
    """ntfy delivery with a spool and transition state under `root`."""

    def __init__(
        self, root: Path, topic: SecretStr, server: str = DEFAULT_SERVER, client: httpx.Client | None = None
    ) -> None:
        self.root = root
        self._topic = topic
        self.server = https_origin(server)
        self._client = client or httpx.Client(timeout=SEND_TIMEOUT_S, follow_redirects=False)

    @classmethod
    def from_secrets(cls, root: Path, secrets_dir: Path = SECRETS_DIR, server: str = DEFAULT_SERVER) -> Alerts:
        return cls(root, AlertSecrets.load(secrets_dir).qd_ntfy_topic, server)

    def _post(self, msg: dict[str, Any]) -> bool:
        headers = {"Title": msg["title"], "Priority": str(msg["priority"])}
        try:
            r = self._client.post(
                f"{self.server}/{self._topic.get_secret_value()}",
                content=msg["message"].encode("utf-8"),
                headers=headers,
            )
        except Exception:  # noqa: BLE001 — delivery never raises; the page is spooled
            return False
        return 200 <= r.status_code < 300

    def notify(self, title: str, message: str, priority: int = 3) -> bool:
        """Send now (after flushing older spooled pages). True when delivered; otherwise it is spooled."""
        t, m = render(title, message)
        msg: dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "at": _now().isoformat(),
            "title": t,
            "message": m,
            "priority": max(1, min(5, int(priority))),
        }
        with contextlib.suppress(Exception):  # a broken spool must not stop a new page
            self.flush()
        if self._post(msg):
            return True
        try:
            spool = self.root / "spool"
            spool.mkdir(parents=True, exist_ok=True)
            (spool / f"{time.time_ns():020d}-{msg['id']}.json").write_text(json.dumps(msg), encoding="utf-8")
            for old in sorted(spool.glob("*.json"))[:-SPOOL_MAX_FILES]:
                old.unlink(missing_ok=True)
        except OSError:
            pass
        return False

    def flush(self) -> int:
        """Deliver spooled pages oldest first, dropping expired ones. Returns the number delivered."""
        spool = self.root / "spool"
        if not spool.is_dir():
            return 0
        sent = 0
        for f in sorted(spool.glob("*.json")):
            try:
                msg = json.loads(f.read_text(encoding="utf-8"))
                raised = dt.datetime.fromisoformat(msg["at"])
                age = _now() - raised
                urgent = int(msg.get("priority", 3)) >= 4
            except (OSError, ValueError, KeyError, TypeError):
                f.unlink(missing_ok=True)
                continue
            if age > (SPOOL_MAX_AGE_URGENT if urgent else SPOOL_MAX_AGE):
                f.unlink(missing_ok=True)
                continue
            if age > LATE_AFTER:
                late = f"(delayed: raised {raised.astimezone(ET):%Y-%m-%d %H:%M} ET) {msg['message']}"
                msg = {**msg, "message": render("", late)[1]}
            if not self._post(msg):
                break
            f.unlink(missing_ok=True)
            sent += 1
        return sent

    def fire(self, key: str, title: str, message: str, priority: int = 4) -> bool:
        """Page when `key` starts firing. Repeats while it keeps firing are recorded, not sent."""
        try:
            with _locked(self.root):
                state = _read_state(self.root)
                cur = state.get(key) or {}
                if cur.get("firing"):
                    return False
                state[key] = {"firing": True, "since": _now().isoformat()}
                _write_state(self.root, state)
        except OSError:
            pass  # no state: page anyway rather than stay silent
        self.notify(title, message, priority)
        return True

    def resolve(self, key: str, title: str, message: str, priority: int = 2) -> bool:
        """A recovery page when `key` was firing; otherwise nothing."""
        try:
            with _locked(self.root):
                state = _read_state(self.root)
                if not (state.get(key) or {}).get("firing"):
                    return False
                state[key] = {"firing": False, "resolved": _now().isoformat()}
                _write_state(self.root, state)
        except OSError:
            return False
        self.notify(title, message, priority)
        return True

    def once_per_day(self, key: str, title: str, message: str, priority: int = 3, day: dt.date | None = None) -> bool:
        d = day or _now().astimezone(ET).date()
        return self.fire(f"{key}:{d.isoformat()}", title, message, priority)


class Pager:
    """Pages for a trading loop that must never wait on the network: a bounded queue and one daemon thread.
    A full queue drops the page and counts it in `dropped`."""

    def __init__(self, alerts: Alerts, maxsize: int = 64) -> None:
        self.alerts = alerts
        self.dropped = 0
        self._q: queue.Queue[tuple[Callable[..., bool], tuple[Any, ...]] | None] = queue.Queue(maxsize=maxsize)
        self._t = threading.Thread(target=self._drain, name="pager", daemon=True)
        self._t.start()

    def fire(self, key: str, title: str, message: str, priority: int = 4) -> None:
        self._put(self.alerts.fire, (key, title, message, priority))

    def resolve(self, key: str, title: str, message: str) -> None:
        self._put(self.alerts.resolve, (key, title, message))

    def _put(self, fn: Callable[..., bool], args: tuple[Any, ...]) -> None:
        try:
            self._q.put_nowait((fn, args))
        except queue.Full:
            self.dropped += 1

    def _drain(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            fn, args = item
            with contextlib.suppress(Exception):
                fn(*args)

    def close(self, timeout_s: float = 15.0) -> None:
        with contextlib.suppress(queue.Full):
            self._q.put(None, timeout=timeout_s)
            self._t.join(timeout_s)
