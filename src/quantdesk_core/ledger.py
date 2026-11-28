# Ported from trading-lab-research@96b66c09 src/wt/core/ledger.py; changes: every line chained (no legacy prefix), fsync always, writer raises LedgerWriteError, anchors.
"""Hash-chained append-only JSONL journal.

Every line is one JSON object (canonical JSON, see `quantdesk_core.ids.canonical_json`) that carries `prev_sha256`:
the sha256 of the previous line's bytes, or GENESIS on the first line. An edit, a deletion, an insertion or a
reordering of any line but the last breaks the chain at the next line, and `verify_chain` reports it.

An edit to the *last* line, or a cut of the tail, cannot be seen from inside the file. That is what `anchor` is for:
record its digest off the host (the api stores it with each snapshot) and check it later with `verify_anchor`.

A journal is expected to exist (review R1). `create` starts one: it writes the genesis line to a temporary file,
fsyncs it, links it into place only if nothing is there yet, and fsyncs the folder. After that, a missing or empty
journal is a BREAK, not an empty chain: `verify_chain` reports it, `assert_chain` raises, `anchor` refuses, and
`append` refuses to recreate it. So a lost volume, a wrong path, a deletion or a truncation stops arming instead of
passing silently, and an off-host anchor taken earlier no longer verifies.

Failing closed (audit H4, the PR #713/#717 lesson):

  * `append` fsyncs the line before it returns; `create` also fsyncs the folder. It never swallows an
    exception: every failure, a full disk or an unserialisable value alike, is raised as `LedgerWriteError`.
  * A caller that gets `LedgerWriteError` MUST stop entries at once (disarm with `JOURNAL_FAILURE`) and page. It may
    keep managing exits and protection: those are journalled again when the journal is back.
  * A torn last line (a writer killed mid-write) is a break, not something to repair: `append` refuses to write after
    one, and `verify_chain` reports it, so arming is refused until the owner has looked.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from quantdesk_core.errors import FailClosedError
from quantdesk_core.ids import IdError, canonical_json

GENESIS: Final = "0" * 64
CHAIN_KEY: Final = "prev_sha256"
TAIL: Final = 65_536
_ANCHOR_RE: Final = re.compile(r"([1-9][0-9]*):([0-9a-f]{64})", re.ASCII)


class LedgerWriteError(FailClosedError):
    """The journal could not be written. Fail closed: no new entries until it can be (H4)."""

    def __init__(self, detail: str) -> None:
        super().__init__("JOURNAL_FAILURE", detail)


class LedgerChainError(FailClosedError):
    """The journal's chain is broken, or does not match its anchor."""

    def __init__(self, detail: str) -> None:
        super().__init__("JOURNAL_CHAIN_BROKEN", detail)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _read_locked(path: Path) -> bytes:
    with path.open("rb") as fh:
        fcntl.flock(fh, fcntl.LOCK_SH)
        try:
            return fh.read()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _last_line(fh: Any) -> bytes | None:
    """The file's last complete line (without its newline), None for an empty file. Raises LedgerWriteError when
    the file does not end with a newline: a torn line is never written after."""
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    if size == 0:
        return None
    pos = size
    buf = b""
    while pos > 0:
        step = min(TAIL, pos)
        pos -= step
        fh.seek(pos)
        buf = fh.read(step) + buf
        if not buf.endswith(b"\n"):
            raise LedgerWriteError("the journal ends with a torn line")
        if buf.count(b"\n") >= 2 or pos == 0:
            break
    lines = buf[:-1].split(b"\n")
    last = lines[-1]
    if not last:
        raise LedgerWriteError("the journal holds an empty line")
    return last


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _record(rec: Mapping[str, Any], prev: str) -> bytes:
    if CHAIN_KEY in rec:
        raise LedgerWriteError(f"the record already carries {CHAIN_KEY}")
    try:
        body = dict(rec)
    except (TypeError, ValueError) as e:
        raise LedgerWriteError("the record is not a mapping") from e
    body[CHAIN_KEY] = prev
    return canonical_json(body).encode("utf-8")


def _fail(e: BaseException) -> LedgerWriteError:
    if isinstance(e, LedgerWriteError):
        return e
    if isinstance(e, IdError):
        return LedgerWriteError("the record has no canonical JSON form")
    return LedgerWriteError(f"write failed ({e.__class__.__name__})")


def create(path: Path, rec: Mapping[str, Any]) -> str:
    """Start a new journal at `path` with `rec` as its genesis line. Refuses (LedgerWriteError) when anything is
    already at `path`, an empty file included: a journal is never silently restarted."""
    tmp = path.parent / f".{path.name}.{os.getpid()}.{id(rec):x}.genesis"
    try:
        line = _record(rec, GENESIS)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("xb") as fh:
            fh.write(line + b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, path)  # atomic, and fails if anything is already there
        except FileExistsError as e:
            raise LedgerWriteError("a journal already exists at this path") from e
        _fsync_dir(path.parent)
        return line.decode("utf-8")
    except Exception as e:  # every failure becomes the one fail-closed error
        raise _fail(e) from e
    finally:
        tmp.unlink(missing_ok=True)


def append(path: Path, rec: Mapping[str, Any]) -> str:
    """Append `rec` as one chained line, fsynced before returning. Returns the line written (without newline).

    The journal must exist and hold at least its genesis line (`create`). Raises LedgerWriteError on ANY failure,
    a missing or empty journal included; see the module docstring for what the caller must then do."""
    try:
        with path.open("r+b") as fh:  # never creates: a missing journal is refused, not restarted
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                last = _last_line(fh)
                if last is None:
                    raise LedgerWriteError("the journal is empty")
                line = _record(rec, _sha(last))
                fh.seek(0, os.SEEK_END)
                fh.write(line + b"\n")
                fh.flush()
                os.fsync(fh.fileno())
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        return line.decode("utf-8")
    except FileNotFoundError as e:
        raise LedgerWriteError("the journal is missing") from e
    except Exception as e:  # every failure becomes the one fail-closed error
        raise _fail(e) from e


def _lines(data: bytes) -> tuple[list[bytes], bool]:
    """(lines, ends_with_newline). A trailing newline does not make an extra empty line."""
    if not data:
        return [], True
    ends = data.endswith(b"\n")
    parts = data.split(b"\n")
    if ends:
        parts = parts[:-1]
    return parts, ends


def verify_chain(path: Path) -> list[str]:
    """Every break in the journal's chain; empty only when it exists, holds lines and is intact.

    Breaks: a missing or empty journal (review R1), a line that is not a JSON object, an empty line, a line whose
    prev_sha256 is missing or does not match the previous line, a first line that is not GENESIS, and a last line
    with no newline (torn), even when that line is complete JSON."""
    try:
        data = _read_locked(path)
    except FileNotFoundError:
        return ["missing"]
    except OSError as e:
        return [f"unreadable ({e.__class__.__name__})"]
    if not data:
        return ["empty"]
    lines, ends = _lines(data)
    out: list[str] = []
    prev = GENESIS
    for i, line in enumerate(lines, 1):
        try:
            r = json.loads(line)
        except ValueError:
            r = None
        if not isinstance(r, dict):
            out.append(f"line {i}: not a JSON object")
        elif r.get(CHAIN_KEY) != prev:
            out.append(f"line {i}: {CHAIN_KEY} does not match line {i - 1}" if i > 1 else "line 1: not genesis")
        prev = _sha(line)
    if not ends:
        out.append(f"line {len(lines)}: torn (no newline)")
    return out


def assert_chain(path: Path) -> None:
    """Raise LedgerChainError when `verify_chain` finds anything (arming calls this on every journal)."""
    breaks = verify_chain(path)
    if breaks:
        raise LedgerChainError("; ".join(breaks[:5]))


def anchor(path: Path) -> str:
    """`<line count>:<sha256 of the last line>` of an intact journal. Store it off the host. Raises LedgerChainError
    for a missing, empty or broken journal: there is nothing trustworthy to anchor (review R1)."""
    assert_chain(path)
    try:
        lines, _ = _lines(_read_locked(path))
    except OSError as e:
        raise LedgerChainError(f"unreadable ({e.__class__.__name__})") from e
    return f"{len(lines)}:{_sha(lines[-1])}"


def verify_anchor(path: Path, digest: str) -> bool:
    """True when the journal is intact and still holds, as line n, the line it held when `anchor` returned `digest`.
    With the chain this proves lines 1..n are unchanged; lines after n are new. A missing or empty journal never
    verifies."""
    m = _ANCHOR_RE.fullmatch(digest) if isinstance(digest, str) else None
    if m is None or verify_chain(path):
        return False
    n, head = int(m.group(1)), m.group(2)
    try:
        lines, _ = _lines(_read_locked(path))
    except OSError:
        return False
    return len(lines) >= n and _sha(lines[n - 1]) == head


def read(path: Path) -> list[dict[str, Any]]:
    """Every record, after `assert_chain`. Raises LedgerChainError on a missing, empty or broken journal."""
    assert_chain(path)
    lines, _ = _lines(_read_locked(path))
    return [json.loads(x) for x in lines]
