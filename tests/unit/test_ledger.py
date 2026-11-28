from __future__ import annotations

import fcntl
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantdesk_core import ledger
from quantdesk_core.ledger import (
    GENESIS,
    LedgerChainError,
    LedgerWriteError,
    anchor,
    append,
    assert_chain,
    create,
    verify_anchor,
    verify_chain,
)

records = st.lists(
    st.dictionaries(st.sampled_from(["a", "b", "event", "qty"]), st.integers(0, 9) | st.text(max_size=5), max_size=3),
    min_size=2,
    max_size=8,
)


def _write(path: Path, recs: list[dict[str, Any]]) -> list[bytes]:
    create(path, recs[0])
    for r in recs[1:]:
        append(path, r)
    return path.read_bytes().split(b"\n")[:-1]


def test_first_line_is_genesis_and_each_line_chains(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    append(p, {"event": "b"})
    lines = p.read_bytes().split(b"\n")
    assert json.loads(lines[0])["prev_sha256"] == GENESIS
    assert verify_chain(p) == []
    assert ledger.read(p) == [json.loads(lines[0]), json.loads(lines[1])]


# ---- R1: a missing or empty journal is broken, not an empty chain ------------------------------------------------


def test_r1_missing_journal_is_broken_and_anchor_refuses(tmp_path: Path) -> None:
    p = tmp_path / "none.jsonl"
    assert verify_chain(p) == ["missing"]
    with pytest.raises(LedgerChainError):
        assert_chain(p)
    with pytest.raises(LedgerChainError):
        anchor(p)
    with pytest.raises(LedgerChainError):
        ledger.read(p)
    assert not verify_anchor(p, "1:" + "0" * 64)


def test_r1_zero_byte_journal_is_broken_and_anchor_refuses(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    p.write_bytes(b"")
    assert verify_chain(p) == ["empty"]
    with pytest.raises(LedgerChainError):
        anchor(p)
    with pytest.raises(LedgerWriteError):
        append(p, {"event": "a"})


def test_r1_append_never_recreates_a_lost_journal(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    digest = anchor(p)
    p.unlink()
    with pytest.raises(LedgerWriteError):
        append(p, {"event": "b"})
    assert not p.exists()
    assert not verify_anchor(p, digest)


def test_r1_create_refuses_an_existing_journal_even_an_empty_one(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    p.write_bytes(b"")
    with pytest.raises(LedgerWriteError):
        create(p, {"event": "a"})
    q = tmp_path / "k.jsonl"
    create(q, {"event": "a"})
    with pytest.raises(LedgerWriteError):
        create(q, {"event": "again"})
    assert verify_chain(q) == []
    assert not [x for x in tmp_path.iterdir() if x.name.startswith(".")]  # no temp file left


def test_r1_anchor_digest_never_names_zero_lines(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    assert anchor(p).startswith("1:")
    assert not verify_anchor(p, f"0:{GENESIS}")


# ---- H4: the writer fails closed ---------------------------------------------------------------------------------


def _fsync_spy(monkeypatch: pytest.MonkeyPatch, fail_on: str | None = None) -> list[str]:
    """Record the kind ("file" or "dir") of every fsync; raise on `fail_on`."""
    real = os.fsync
    kinds: list[str] = []

    def spy(fd: int) -> None:
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        kinds.append(kind)
        if kind == fail_on:
            raise OSError(28, "No space left on device")
        real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    return kinds


def test_h4_append_fsyncs_the_line_before_returning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    kinds = _fsync_spy(monkeypatch)
    append(p, {"event": "b"})
    assert kinds == ["file"]


def test_h4_create_fsyncs_the_line_and_the_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kinds = _fsync_spy(monkeypatch)
    create(tmp_path / "j.jsonl", {"event": "a"})
    assert kinds == ["file", "dir"]


@pytest.mark.parametrize("fail_on", ["file", "dir"])
def test_h4_fsync_failure_raises_ledger_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_on: str
) -> None:
    p = tmp_path / "j.jsonl"
    if fail_on == "file":
        create(p, {"event": "a"})
        _fsync_spy(monkeypatch, fail_on)
        with pytest.raises(LedgerWriteError) as e:
            append(p, {"event": "b"})
    else:
        _fsync_spy(monkeypatch, fail_on)
        with pytest.raises(LedgerWriteError) as e:
            create(p, {"event": "a"})
    assert e.value.codes == ("JOURNAL_FAILURE",)


def test_h4_append_holds_an_exclusive_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    calls: list[int] = []
    real = fcntl.flock

    def spy(fd: Any, op: int) -> None:
        calls.append(op)
        real(fd, op)

    monkeypatch.setattr(fcntl, "flock", spy)
    append(p, {"event": "b"})
    assert calls[0] == fcntl.LOCK_EX and calls[-1] == fcntl.LOCK_UN


def test_h4_unwritable_folder_raises_ledger_write_error(tmp_path: Path) -> None:
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(0o500)
    try:
        with pytest.raises(LedgerWriteError):
            create(d / "j.jsonl", {"event": "a"})
    finally:
        d.chmod(0o700)


@pytest.mark.parametrize("rec", [{"v": float("nan")}, {"v": object()}, {"prev_sha256": "x"}, {1: "a"}])
def test_h4_unserialisable_record_raises_and_writes_nothing(tmp_path: Path, rec: dict[Any, Any]) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    before = p.read_bytes()
    with pytest.raises(LedgerWriteError):
        append(p, rec)
    assert p.read_bytes() == before


def test_h4_torn_last_line_is_never_written_after(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    with p.open("ab") as fh:
        fh.write(b'{"event":"b","prev')
    with pytest.raises(LedgerWriteError):
        append(p, {"event": "c"})
    assert verify_chain(p) != []
    with pytest.raises(LedgerChainError):
        assert_chain(p)


def test_h4_torn_tail_with_a_complete_json_line_is_a_break(tmp_path: Path) -> None:
    """A last line that is valid, correctly chained JSON but lacks only its final newline is still torn."""
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    append(p, {"event": "b"})
    p.write_bytes(p.read_bytes()[:-1])
    assert json.loads(p.read_bytes().split(b"\n")[-1])["event"] == "b"
    assert verify_chain(p) == ["line 2: torn (no newline)"]
    with pytest.raises(LedgerWriteError):
        append(p, {"event": "c"})


def test_h4_writer_never_swallows_an_unexpected_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})

    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(ledger, "canonical_json", boom)
    with pytest.raises(LedgerWriteError) as e:
        append(p, {"event": "b"})
    assert isinstance(e.value.__cause__, RuntimeError)


# ---- property tests on the chain ---------------------------------------------------------------------------------

_tmp = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], max_examples=60, deadline=None)


@_tmp
@given(records, st.data())
def test_any_edit_of_a_line_but_the_last_breaks_the_chain(
    tmp_path: Path, recs: list[dict[str, Any]], data: st.DataObject
) -> None:
    p = tmp_path / f"j{os.getpid()}-{id(recs)}.jsonl"
    p.unlink(missing_ok=True)
    lines = _write(p, recs)
    i = data.draw(st.integers(0, len(lines) - 2))
    obj = json.loads(lines[i])
    obj["tampered"] = data.draw(st.integers())
    lines[i] = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    p.write_bytes(b"\n".join(lines) + b"\n")
    assert verify_chain(p) != []


@_tmp
@given(records, st.data())
def test_any_deletion_or_swap_breaks_the_chain(tmp_path: Path, recs: list[dict[str, Any]], data: st.DataObject) -> None:
    p = tmp_path / f"d{os.getpid()}-{id(recs)}.jsonl"
    p.unlink(missing_ok=True)
    lines = _write(p, recs)
    i = data.draw(st.integers(0, len(lines) - 2))
    if data.draw(st.booleans()):
        del lines[i]
    else:
        lines[i], lines[i + 1] = lines[i + 1], lines[i]
    p.write_bytes(b"\n".join(lines) + b"\n")
    assert verify_chain(p) != []


@_tmp
@given(records, st.data())
def test_an_edit_or_cut_of_the_tail_is_caught_by_the_anchor(
    tmp_path: Path, recs: list[dict[str, Any]], data: st.DataObject
) -> None:
    p = tmp_path / f"a{os.getpid()}-{id(recs)}.jsonl"
    p.unlink(missing_ok=True)
    lines = _write(p, recs)
    digest = anchor(p)
    assert verify_anchor(p, digest)
    if data.draw(st.booleans()):
        obj = json.loads(lines[-1])
        obj["tampered"] = 1
        lines[-1] = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    else:
        lines = lines[:-1]
    p.write_bytes(b"\n".join(lines) + b"\n")
    assert verify_chain(p) == []  # invisible from inside the file ...
    assert not verify_anchor(p, digest)  # ... but not to the anchor


def test_anchor_still_verifies_after_more_appends(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    digest = anchor(p)
    append(p, {"event": "b"})
    assert verify_anchor(p, digest)
    assert not verify_anchor(p, "garbage")


def test_long_lines_chain_across_the_tail_window(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"blob": "x" * (ledger.TAIL * 2)})
    append(p, {"blob": "y" * (ledger.TAIL + 7)})
    append(p, {"event": "c"})
    assert verify_chain(p) == []
