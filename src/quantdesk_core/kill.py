"""Kill files: one for the root (every engine, #709) and one per engine.

Layout under `root` (for example /var/lib/quantdesk/kill):

    <root>/ROOT            covers every engine
    <root>/<engine>        covers that engine only

A file holds the kill record from control.schema.json (`type: kill`, `state` 1, 2 or 3). An engine's effective state
is the higher of the root file and its own:

    1  no entries          2  cancel all working orders          3  flatten

Fail closed: a kill file that exists but cannot be read or parsed, or a missing kill folder, counts as ON at state 1
(no entries) with `unreadable=True`, so the caller pages. It is not escalated to 2 or 3: cancelling or flattening on a
corrupt file could remove the broker-side stops that protect open positions.

Clearing a kill needs a reason code (`[A-Z0-9_]{2,32}`); `clear` returns the `kill_clear` record for the journal.
Exits are never blocked by a kill (#712): that is the gateway's rule, and nothing here refuses an exit.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from quantdesk_core import contracts
from quantdesk_core.clock import require_aware, to_utc_iso
from quantdesk_core.errors import FailClosedError
from quantdesk_core.ids import ENGINE_RE, canonical_json

ROOT_FILE: Final = "ROOT"
REASON_RE: Final = re.compile(r"[A-Z0-9_]{2,32}")
ACTOR_RE: Final = re.compile(r"[a-z][a-z0-9_.-]{1,31}")


class KillError(FailClosedError):
    """A kill could not be set or cleared."""


class KillState(enum.IntEnum):
    NO_ENTRIES = 1
    CANCEL_ALL = 2
    FLATTEN = 3


@dataclass(frozen=True)
class KillReading:
    state: KillState | None  # None: no kill in force for this engine
    source: str  # "none", "root", "engine", "root+engine"
    unreadable: bool  # a file or the folder could not be read: page the owner

    @property
    def entries_allowed(self) -> bool:
        return self.state is None


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class KillFiles:
    """The kill switches seen by one engine. `KillFiles(root, engine).read()` before every entry."""

    def __init__(self, root: Path, engine: str) -> None:
        if not isinstance(engine, str) or not ENGINE_RE.fullmatch(engine) or engine.upper() == ROOT_FILE:
            raise KillError("KILL_BAD_ENGINE")
        self.root, self.engine = root, engine

    @property
    def root_path(self) -> Path:
        return self.root / ROOT_FILE

    @property
    def engine_path(self) -> Path:
        return self.root / self.engine

    def _read_one(self, path: Path) -> tuple[KillState | None, bool]:
        """(state, unreadable) for one file."""
        try:
            if not path.exists() and not path.is_symlink():
                return None, False
            doc = json.loads(path.read_text(encoding="utf-8"))
            if contracts.errors("control", doc) or doc.get("type") != "kill":
                return KillState.NO_ENTRIES, True
            want_scope = "root" if path == self.root_path else "engine"
            if doc["scope"] != want_scope or (want_scope == "engine" and doc["engine"] != self.engine):
                return KillState.NO_ENTRIES, True  # a record in the wrong file is not trusted either way
            return KillState(int(doc["state"])), False
        except Exception:  # noqa: BLE001 — whatever went wrong, an unreadable kill file is a kill
            return KillState.NO_ENTRIES, True

    def read(self) -> KillReading:
        try:
            folder_ok = self.root.is_dir()
        except OSError:
            folder_ok = False
        if not folder_ok:
            return KillReading(KillState.NO_ENTRIES, "root", True)
        r, r_bad = self._read_one(self.root_path)
        e, e_bad = self._read_one(self.engine_path)
        states = [s for s in (r, e) if s is not None]
        if not states:
            return KillReading(None, "none", False)
        source = "root+engine" if r is not None and e is not None else ("root" if r is not None else "engine")
        return KillReading(max(states), source, r_bad or e_bad)

    def _target(self, scope: str) -> Path:
        if scope == "root":
            return self.root_path
        if scope == "engine":
            return self.engine_path
        raise KillError("KILL_BAD_SCOPE")

    def set(self, state: KillState, scope: str, actor: str, reason_code: str, now: dt.datetime) -> dict[str, Any]:
        """Write the kill record atomically (temp file, fsync, rename, folder fsync). Returns the record."""
        rec: dict[str, Any] = {
            "schema": "quantdesk/control@1",
            "type": "kill",
            "state": int(KillState(state)),
            "scope": scope,
            "engine": self.engine if scope == "engine" else None,
            "actor": actor,
            "reason_code": reason_code,
            "ts": to_utc_iso(require_aware(now)),
        }
        if contracts.errors("control", rec):
            raise KillError("KILL_INVALID")
        target = self._target(scope)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.root / f".{target.name}.{uuid.uuid4().hex}.tmp"
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(canonical_json(rec) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                tmp.replace(target)
            finally:
                tmp.unlink(missing_ok=True)
            _fsync_dir(self.root)
        except OSError as e:
            raise KillError("KILL_WRITE_FAILED", e.__class__.__name__) from e
        return rec

    def clear(self, scope: str, actor: str, reason_code: str, now: dt.datetime) -> dict[str, Any]:
        """Remove one kill file. A reason code is required. Returns the `kill_clear` record to journal."""
        if not isinstance(reason_code, str) or not REASON_RE.fullmatch(reason_code):
            raise KillError("KILL_CLEAR_NEEDS_REASON")
        if not isinstance(actor, str) or not ACTOR_RE.fullmatch(actor):
            raise KillError("KILL_BAD_ACTOR")
        rec: dict[str, Any] = {
            "schema": "quantdesk/control@1",
            "type": "kill_clear",
            "scope": scope,
            "engine": self.engine if scope == "engine" else None,
            "actor": actor,
            "reason_code": reason_code,
            "ts": to_utc_iso(require_aware(now)),
        }
        target = self._target(scope)
        try:
            target.unlink(missing_ok=True)
            _fsync_dir(self.root)
        except OSError as e:
            raise KillError("KILL_CLEAR_FAILED", e.__class__.__name__) from e
        return rec
