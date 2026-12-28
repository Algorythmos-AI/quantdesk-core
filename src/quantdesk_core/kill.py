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

The folder is an allowlist (review R3, re-review N6): `ROOT`, one regular file per engine named when the
`KillFiles` is built (`engines=`), the lock file `.lock`, and this module's own temporary files. ANY other entry, a
touched `KILL`, `kill`, `stop` or `halt`, a folder, a symlink, a stray dot file or an audit copy of a cleared kill,
reads as ON at state 1 with `unreadable=True`: an unknown file is never ignored. So audit records of a clear must
be kept OUTSIDE the kill folder (infra's `qd-kill clear` moves them elsewhere). A temporary file left by a writer
that crashed mid-write also reads as a kill until the owner removes it.

Writers hold an exclusive lock on `<root>/.lock`. It is opened read-only (flock needs no write access) and created
0664 if missing, so two service users that share the folder's group can both write kills (re-review N3). `set` can only keep or raise the state already in that file: a
lower state raises `KillError(KILL_WOULD_LOWER)` (review R2). Lowering goes through `lower`, which needs a reason code
and replaces the file in one rename, so there is never a moment with no kill in force. Clearing a kill needs a reason
code (`[A-Z0-9_]{2,32}`); `clear` and `lower` return the records for the journal, which the caller writes BEFORE it
acts on the change.

A clear and a lower name the kill the owner SAW (`KillSeen`, from `look`): its state and the identity of the very file
that held it. It is compared with what is there once the folder lock is held, so a kill set at any moment since he
looked, the same level again included, is never removed or lowered unseen: `KILL_NOT_AS_SEEN`, and nothing changes. The
identity is of the file (inode, time of last write, bytes), not of the record: two kills of one second by one actor hold
the same record. A file put back by hand or from a copy is another one, which only means looking again. `set` asks for
none of this.
Exits are never blocked by a kill (#712): that is the gateway's rule, and nothing here refuses an exit.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import enum
import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Iterable, Iterator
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


@dataclass(frozen=True)
class KillSeen:
    """What a clear or a lower names: the kill as it was shown, the state and which file held it."""

    state: KillState | None  # None: no kill file was there
    id: str | None  # None: what is there could not be told apart from another; it matches nothing


NO_KILL: Final = KillSeen(None, "none")


@dataclass(frozen=True)
class KillLook:
    """One kill file (never the merge of root and engine), read once."""

    state: KillState | None
    id: str | None
    unreadable: bool
    record: dict[str, Any] | None  # the kill record, when it can be trusted

    @property
    def seen(self) -> KillSeen:
        return KillSeen(self.state, self.id)


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


LOCK_FILE: Final = ".lock"
LOCK_MODE: Final = 0o664


def _engine_name(name: object) -> str:
    if not isinstance(name, str) or not ENGINE_RE.fullmatch(name) or name.upper() == ROOT_FILE:
        raise KillError("KILL_BAD_ENGINE")
    return name


class KillFiles:
    """The kill switches seen by one engine. `KillFiles(root, engine, engines=ALL).read()` before every entry.

    `engines` is every engine whose file may live in the folder (this one included); anything else there is a kill."""

    def __init__(self, root: Path, engine: str, *, engines: Iterable[str]) -> None:
        self.engine = _engine_name(engine)
        self.engines = frozenset(_engine_name(e) for e in engines)
        if self.engine not in self.engines:
            raise KillError("KILL_BAD_ENGINE", "the engine is not in the engine list")
        self.root = root
        names = "|".join(re.escape(n) for n in sorted(self.engines | {ROOT_FILE}))
        self._tmp = re.compile(rf"\.(?:{names})\.[0-9a-f]{{32}}\.tmp", re.ASCII)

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
            return (KillState(int(doc["state"])), False) if self._trusted(path, doc) else (KillState.NO_ENTRIES, True)
        except Exception:  # noqa: BLE001 — whatever went wrong, an unreadable kill file is a kill
            return KillState.NO_ENTRIES, True

    def _trusted(self, path: Path, doc: Any) -> bool:
        """`doc` is a kill record, and one for `path`: a record in the wrong file is not trusted either way."""
        if contracts.errors("control", doc) or doc.get("type") != "kill":
            return False
        want_scope = "root" if path == self.root_path else "engine"
        return doc["scope"] == want_scope and (want_scope == "root" or doc["engine"] == self.engine)

    def look(self, scope: str) -> KillLook:
        """What is in `scope`'s one file now, and its identity for a later `clear` or `lower`. It changes nothing."""
        return self._look(self._target(scope))

    def _look(self, path: Path) -> KillLook:
        try:
            at = os.lstat(path)
        except FileNotFoundError:
            if self.root.is_dir():
                return KillLook(NO_KILL.state, NO_KILL.id, False, None)
            return KillLook(KillState.NO_ENTRIES, None, True, None)  # a missing folder is a kill, and no file's
        except OSError:
            return KillLook(KillState.NO_ENTRIES, None, True, None)
        raw, doc = b"", None
        with contextlib.suppress(OSError):  # not to be opened: told apart by its inode and time alone
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as fh:
                at = os.fstat(fd)  # of the file that is read, also when another took its name since
                raw = fh.read() if stat.S_ISREG(at.st_mode) else b""
        with contextlib.suppress(Exception):  # whatever is wrong with it, it is a kill that cannot be read
            found = json.loads(raw.decode("utf-8"))
            doc = found if self._trusted(path, found) else None
        name = hashlib.sha256(f"{at.st_ino}:{at.st_mtime_ns}:".encode() + raw).hexdigest()[:32]
        if doc is None:
            return KillLook(KillState.NO_ENTRIES, name, True, None)
        return KillLook(KillState(int(doc["state"])), name, False, doc)

    def _stray(self) -> bool:
        """True when the folder holds anything outside the allowlist (module docstring). Unlistable counts too."""
        try:
            for p in self.root.iterdir():
                name = p.name
                if name == LOCK_FILE or self._tmp.fullmatch(name):
                    continue
                if name not in self.engines and name != ROOT_FILE:
                    return True
                if p.is_symlink() or not p.is_file():
                    return True
        except OSError:
            return True
        return False

    def read(self) -> KillReading:
        try:
            folder_ok = self.root.is_dir()
        except OSError:
            folder_ok = False
        if not folder_ok:
            return KillReading(KillState.NO_ENTRIES, "root", True)
        r, r_bad = self._read_one(self.root_path)
        e, e_bad = self._read_one(self.engine_path)
        if self._stray():
            r, r_bad = max(r or KillState.NO_ENTRIES, KillState.NO_ENTRIES), True
        states = [s for s in (r, e) if s is not None]
        if not states:
            return KillReading(None, "none", False)
        source = "root+engine" if r is not None and e is not None else ("root" if r is not None else "engine")
        return KillReading(max(states), source, r_bad or e_bad)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        lock = self.root / LOCK_FILE
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(lock, os.O_RDONLY | os.O_CREAT | os.O_EXCL, LOCK_MODE)
                os.fchmod(fd, LOCK_MODE)  # the umask must not take the group's access away
            except FileExistsError:
                fd = os.open(lock, os.O_RDONLY)  # another user's lock: reading is all flock needs
        except OSError as e:
            raise KillError("KILL_WRITE_FAILED", e.__class__.__name__) from e
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def _locked_as_seen(self, target: Path, seen: KillSeen) -> Iterator[KillLook]:
        """The folder lock, with `target` still exactly the kill that was `seen`; otherwise KILL_NOT_AS_SEEN."""
        if not self.root.is_dir():  # the lock would make the folder, and so end the kill that a missing one is
            raise KillError("KILL_NOT_AS_SEEN")
        with self._locked():
            there = self._look(target)
            if there.id is None or there.seen != seen:
                raise KillError("KILL_NOT_AS_SEEN")
            yield there

    def _write(self, target: Path, rec: dict[str, Any]) -> None:
        """Temp file, fsync, rename over `target`, folder fsync."""
        try:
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

    def _kill_record(
        self, state: KillState, scope: str, actor: str, reason_code: str, now: dt.datetime
    ) -> dict[str, Any]:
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
        return rec

    def _clear_record(self, scope: str, actor: str, reason_code: str, now: dt.datetime) -> dict[str, Any]:
        if not isinstance(reason_code, str) or not REASON_RE.fullmatch(reason_code):
            raise KillError("KILL_CLEAR_NEEDS_REASON")
        if not isinstance(actor, str) or not ACTOR_RE.fullmatch(actor):
            raise KillError("KILL_BAD_ACTOR")
        return {
            "schema": "quantdesk/control@1",
            "type": "kill_clear",
            "scope": scope,
            "engine": self.engine if scope == "engine" else None,
            "actor": actor,
            "reason_code": reason_code,
            "ts": to_utc_iso(require_aware(now)),
        }

    def _target(self, scope: str) -> Path:
        if scope == "root":
            return self.root_path
        if scope == "engine":
            return self.engine_path
        raise KillError("KILL_BAD_SCOPE")

    def set(self, state: KillState, scope: str, actor: str, reason_code: str, now: dt.datetime) -> dict[str, Any]:
        """Keep or raise the kill in `scope`'s file (atomically, under the folder lock). Returns the record.

        Raises KillError(KILL_WOULD_LOWER) when the file already holds a higher state: lowering is `lower`'s job,
        with a reason. A file that cannot be read is overwritten: a valid kill is better than a corrupt one."""
        rec = self._kill_record(state, scope, actor, reason_code, now)
        target = self._target(scope)
        with self._locked():
            current, unreadable = self._read_one(target)
            if current is not None and not unreadable and current > rec["state"]:
                raise KillError("KILL_WOULD_LOWER")
            self._write(target, rec)
        return rec

    def lower(
        self, state: KillState, scope: str, actor: str, reason_code: str, now: dt.datetime, *, seen: KillSeen
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Replace `scope`'s kill, the one that was `seen`, with a lower one in a single rename. A reason code is
        required. Returns the (kill_clear, kill) records for the journal. Raises KillError: KILL_NOT_AS_SEEN when
        anything else is there by now, KILL_NOT_LOWER when it would not lower."""
        cleared = self._clear_record(scope, actor, reason_code, now)
        rec = self._kill_record(state, scope, actor, reason_code, now)
        target = self._target(scope)
        with self._locked_as_seen(target, seen) as there:
            if there.state is None or there.state <= rec["state"]:
                raise KillError("KILL_NOT_LOWER")
            self._write(target, rec)
        return cleared, rec

    def clear(self, scope: str, actor: str, reason_code: str, now: dt.datetime, *, seen: KillSeen) -> dict[str, Any]:
        """Remove one kill file, the one that was `seen`, under the folder lock. A reason code is required. Returns the
        `kill_clear` record; the caller journals it before acting on the clear. Raises KillError(KILL_NOT_AS_SEEN)
        when anything else is there by now: that stays."""
        rec = self._clear_record(scope, actor, reason_code, now)
        target = self._target(scope)
        with self._locked_as_seen(target, seen):
            try:
                target.unlink(missing_ok=True)
                _fsync_dir(self.root)
            except OSError as e:
                raise KillError("KILL_CLEAR_FAILED", e.__class__.__name__) from e
        return rec
