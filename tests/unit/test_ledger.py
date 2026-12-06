from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from quantdesk_core import ledger
from quantdesk_core.ids import IdError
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


# ---- exact errors, boundaries and branches (mutation survivors, 2026-12-06) --------------------------------------


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class _CountingReader(io.BytesIO):
    """A file that records how many bytes each read returned."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.reads: list[int] = []

    def read(self, size: int | None = -1, /) -> bytes:
        out = super().read(size)
        self.reads.append(len(out))
        return out


def _journal(path: Path, n: int) -> list[bytes]:
    """A real, intact journal of `n` lines; returns its lines without newlines."""
    create(path, {"event": "e1"})
    for i in range(2, n + 1):
        append(path, {"event": f"e{i}"})
    return path.read_bytes().split(b"\n")[:-1]


def test_ledger_write_error_carries_its_code_and_detail() -> None:
    e = LedgerWriteError("the journal is missing")
    assert e.codes == ("JOURNAL_FAILURE",)
    assert e.detail == "the journal is missing"
    assert str(e) == "JOURNAL_FAILURE: the journal is missing"


def test_ledger_chain_error_carries_its_code_and_detail() -> None:
    e = LedgerChainError("line 2: not a JSON object")
    assert e.codes == ("JOURNAL_CHAIN_BROKEN",)
    assert e.detail == "line 2: not a JSON object"
    assert str(e) == "JOURNAL_CHAIN_BROKEN: line 2: not a JSON object"


def test_fail_returns_a_ledger_write_error_unchanged() -> None:
    err = LedgerWriteError("the journal is empty")
    assert ledger._fail(err) is err


@pytest.mark.parametrize(
    ("exc", "detail"),
    [
        (IdError("ID_NOT_CANONICAL", "$: not a finite number"), "the record has no canonical JSON form"),
        (OSError(28, "No space left on device"), "write failed (OSError)"),
        (PermissionError(13, "Permission denied"), "write failed (PermissionError)"),
        (RuntimeError("unexpected"), "write failed (RuntimeError)"),
    ],
)
def test_fail_maps_every_other_exception_to_one_write_error(exc: BaseException, detail: str) -> None:
    out = ledger._fail(exc)
    assert type(out) is LedgerWriteError
    assert out.codes == ("JOURNAL_FAILURE",)
    assert out.detail == detail


def test_last_line_of_an_empty_file_is_none() -> None:
    assert ledger._last_line(io.BytesIO(b"")) is None


@pytest.mark.parametrize(
    ("data", "detail"),
    [
        (b"\n", "the journal holds an empty line"),
        (b"a\n\n", "the journal holds an empty line"),
        (b'{"a":1}\n\n', "the journal holds an empty line"),
        (b"x", "the journal ends with a torn line"),
        (b'{"a":1}\n{"b":2}', "the journal ends with a torn line"),
    ],
)
def test_last_line_refuses_an_empty_or_torn_tail(data: bytes, detail: str) -> None:
    with pytest.raises(LedgerWriteError) as e:
        ledger._last_line(io.BytesIO(data))
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == detail


@pytest.mark.parametrize(
    ("data", "last"),
    [
        (b"a\n", b"a"),
        (b"a b\nc d\n", b"c d"),
        (b"a\tb\nc\td e\n", b"c\td e"),
        (b"one\ntwo\nthree\n", b"three"),
    ],
)
def test_last_line_returns_exactly_the_last_line(data: bytes, last: bytes) -> None:
    assert ledger._last_line(io.BytesIO(data)) == last


@pytest.mark.parametrize(
    "data",
    [
        b"y" * 7 + b"\n",  # exactly TAIL bytes
        b"y" * 8 + b"\n",  # TAIL + 1
        b"y" * 16 + b"\n",  # 2 * TAIL + 1
        b"y" * 23 + b"\n",  # 3 * TAIL
        b"ab\n" + b"y" * 20 + b"\n",  # a last line longer than TAIL after a short one
        b"ab\ncd\n" + b"y" * 9 + b"\n",
    ],
)
def test_last_line_reads_back_across_a_small_tail_window(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr(ledger, "TAIL", 8)
    assert ledger._last_line(io.BytesIO(data)) == data[:-1].split(b"\n")[-1]


def test_last_line_stops_reading_once_it_holds_a_whole_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger, "TAIL", 8)
    fh = _CountingReader(b"xyz\nabcdef\n")  # the last 8 bytes hold exactly two newlines
    assert ledger._last_line(fh) == b"abcdef"
    assert fh.reads == [8]


def test_last_line_keeps_reading_while_the_window_holds_one_newline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ledger, "TAIL", 8)
    fh = _CountingReader(b"xy\nabcdefg\n")  # the last 8 bytes hold one newline
    assert ledger._last_line(fh) == b"abcdefg"
    assert fh.reads == [8, 3]


@pytest.mark.parametrize(
    ("data", "detail"),
    [
        (b"", "the journal is empty"),
        (b"\n", "the journal holds an empty line"),
        (b"x", "the journal ends with a torn line"),
    ],
)
def test_append_refuses_a_one_byte_or_empty_journal_with_the_reason(tmp_path: Path, data: bytes, detail: str) -> None:
    p = tmp_path / "j.jsonl"
    p.write_bytes(data)
    with pytest.raises(LedgerWriteError) as e:
        append(p, {"event": "a"})
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == detail
    assert p.read_bytes() == data


def test_append_after_a_line_with_spaces_chains_to_that_whole_line(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    first = create(p, {"event": "a b c"})
    line = append(p, {"event": "d"})
    assert json.loads(line)["prev_sha256"] == _sha(first.encode())
    assert verify_chain(p) == []


def test_create_returns_the_exact_genesis_line_and_writes_only_it(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    line = create(p, {"qty": 2, "event": "a"})
    assert line == '{"event":"a","prev_sha256":"' + GENESIS + '","qty":2}'
    assert p.read_bytes() == line.encode() + b"\n"
    assert [x.name for x in tmp_path.iterdir()] == ["j.jsonl"]


def test_create_makes_missing_parent_folders(tmp_path: Path) -> None:
    p = tmp_path / "a" / "b" / "j.jsonl"
    create(p, {"event": "a"})
    assert verify_chain(p) == []


def test_create_refuses_an_existing_journal_with_the_reason(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    before = p.read_bytes()
    with pytest.raises(LedgerWriteError) as e:
        create(p, {"event": "b"})
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == "a journal already exists at this path"
    assert p.read_bytes() == before


@pytest.mark.parametrize(
    ("rec", "detail"),
    [
        ({"prev_sha256": "x"}, "the record already carries prev_sha256"),
        ({"v": float("nan")}, "the record has no canonical JSON form"),
        ({1: "a"}, "the record has no canonical JSON form"),
        ({"v": object()}, "the record has no canonical JSON form"),
    ],
)
def test_create_refuses_a_bad_record_and_leaves_nothing(tmp_path: Path, rec: dict[Any, Any], detail: str) -> None:
    p = tmp_path / "j.jsonl"
    with pytest.raises(LedgerWriteError) as e:
        create(p, rec)
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == detail
    assert list(tmp_path.iterdir()) == []


def test_append_returns_the_exact_line_chained_to_the_previous_one(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    first = create(p, {"event": "a"})
    line = append(p, {"qty": 3, "event": "b"})
    assert line == '{"event":"b","prev_sha256":"' + _sha(first.encode()) + '","qty":3}'
    assert p.read_bytes() == (first + "\n" + line + "\n").encode()


def test_append_to_a_missing_journal_says_so(tmp_path: Path) -> None:
    with pytest.raises(LedgerWriteError) as e:
        append(tmp_path / "none.jsonl", {"event": "a"})
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == "the journal is missing"
    assert isinstance(e.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize(
    ("rec", "detail"),
    [
        ({"prev_sha256": "x"}, "the record already carries prev_sha256"),
        ({"v": float("nan")}, "the record has no canonical JSON form"),
        (["abc"], "the record is not a mapping"),
        ([1], "the record is not a mapping"),
    ],
)
def test_append_refuses_a_bad_record_with_the_reason(tmp_path: Path, rec: Any, detail: str) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    before = p.read_bytes()
    with pytest.raises(LedgerWriteError) as e:
        append(p, rec)
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == detail
    assert p.read_bytes() == before


def test_append_names_the_failure_when_the_disk_is_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "j.jsonl"
    create(p, {"event": "a"})
    _fsync_spy(monkeypatch, "file")
    with pytest.raises(LedgerWriteError) as e:
        append(p, {"event": "b"})
    assert e.value.detail == "write failed (OSError)"


@pytest.mark.parametrize(("rec", "cause"), [(["abc"], ValueError), ([1], TypeError)])
def test_record_refuses_a_non_mapping_and_keeps_the_cause(rec: Any, cause: type[Exception]) -> None:
    with pytest.raises(LedgerWriteError) as e:
        ledger._record(rec, GENESIS)
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == "the record is not a mapping"
    assert isinstance(e.value.__cause__, cause)


def test_record_refuses_a_record_that_carries_the_chain_key() -> None:
    with pytest.raises(LedgerWriteError) as e:
        ledger._record({"prev_sha256": GENESIS}, GENESIS)
    assert e.value.codes == ("JOURNAL_FAILURE",)
    assert e.value.detail == "the record already carries prev_sha256"


def test_record_is_the_canonical_utf8_line() -> None:
    assert ledger._record({"b": "é", "a": 1.0}, GENESIS) == ('{"a":1,"b":"é","prev_sha256":"' + GENESIS + '"}').encode()


@pytest.mark.parametrize(
    ("data", "out"),
    [
        (b"", ([], True)),
        (b"a\n", ([b"a"], True)),
        (b"a\nb", ([b"a", b"b"], False)),
        (b"a\n\nb\n", ([b"a", b"", b"b"], True)),
    ],
)
def test_lines_splits_without_an_extra_empty_line(data: bytes, out: tuple[list[bytes], bool]) -> None:
    assert ledger._lines(data) == out


@pytest.mark.parametrize(
    "first",
    [
        b'{"event":"a","prev_sha256":"' + b"1" * 64 + b'"}',
        b'{"event":"a"}',
        b'{"event":"a","prev_sha256":null}',
    ],
)
def test_verify_chain_names_a_first_line_that_is_not_genesis(tmp_path: Path, first: bytes) -> None:
    p = tmp_path / "j.jsonl"
    p.write_bytes(first + b"\n")
    assert verify_chain(p) == ["line 1: not genesis"]


def test_verify_chain_names_each_line_that_does_not_match_its_predecessor(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    lines = _journal(p, 3)
    obj = json.loads(lines[1])
    obj["prev_sha256"] = GENESIS
    lines[1] = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    p.write_bytes(b"\n".join(lines) + b"\n")
    assert verify_chain(p) == [
        "line 2: prev_sha256 does not match line 1",
        "line 3: prev_sha256 does not match line 2",
    ]


def test_verify_chain_names_a_mismatch_on_the_third_line(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    lines = _journal(p, 4)
    obj = json.loads(lines[2])
    obj["prev_sha256"] = _sha(lines[0])
    lines[2] = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    p.write_bytes(b"\n".join(lines) + b"\n")
    assert verify_chain(p) == [
        "line 3: prev_sha256 does not match line 2",
        "line 4: prev_sha256 does not match line 3",
    ]


@pytest.mark.parametrize("bad", [b"not json", b"[1]", b'"x"', b"", b"null", b"{"])
def test_verify_chain_names_a_line_that_is_not_a_json_object(tmp_path: Path, bad: bytes) -> None:
    p = tmp_path / "j.jsonl"
    first = create(p, {"event": "a"}).encode()
    third = json.dumps({"event": "c", "prev_sha256": _sha(bad)}, sort_keys=True, separators=(",", ":")).encode()
    p.write_bytes(first + b"\n" + bad + b"\n" + third + b"\n")
    assert verify_chain(p) == ["line 2: not a JSON object"]


def test_verify_chain_names_a_torn_first_line(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    p.write_bytes(b'{"a":1}')
    assert verify_chain(p) == ["line 1: not genesis", "line 1: torn (no newline)"]


def test_verify_chain_names_an_unreadable_journal(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    p.mkdir()
    assert verify_chain(p) == ["unreadable (IsADirectoryError)"]


def test_assert_chain_raises_the_first_five_breaks(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    p.write_bytes(b"x\n" * 7)
    assert len(verify_chain(p)) == 7
    with pytest.raises(LedgerChainError) as e:
        assert_chain(p)
    assert e.value.codes == ("JOURNAL_CHAIN_BROKEN",)
    assert e.value.detail == "; ".join(f"line {i}: not a JSON object" for i in range(1, 6))


@pytest.mark.parametrize(("data", "detail"), [(None, "missing"), (b"", "empty")])
def test_assert_chain_names_a_missing_or_empty_journal(tmp_path: Path, data: bytes | None, detail: str) -> None:
    p = tmp_path / "j.jsonl"
    if data is not None:
        p.write_bytes(data)
    with pytest.raises(LedgerChainError) as e:
        assert_chain(p)
    assert e.value.codes == ("JOURNAL_CHAIN_BROKEN",)
    assert e.value.detail == detail
    assert str(e.value) == f"JOURNAL_CHAIN_BROKEN: {detail}"


def test_assert_chain_passes_an_intact_journal(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    _journal(p, 2)
    assert_chain(p)


def test_anchor_is_the_line_count_and_the_hash_of_the_last_line(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    lines = _journal(p, 3)
    assert anchor(p) == f"3:{_sha(lines[2])}"


def _fail_second_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The journal reads normally once (the chain check), then cannot be read."""
    real = ledger._read_locked
    calls: list[Path] = []

    def flaky(path: Path) -> bytes:
        calls.append(path)
        if len(calls) > 1:
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(ledger, "_read_locked", flaky)


def test_anchor_refuses_a_journal_it_cannot_read_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "j.jsonl"
    _journal(p, 2)
    _fail_second_read(monkeypatch)
    with pytest.raises(LedgerChainError) as e:
        anchor(p)
    assert e.value.codes == ("JOURNAL_CHAIN_BROKEN",)
    assert e.value.detail == "unreadable (PermissionError)"
    assert isinstance(e.value.__cause__, PermissionError)


def test_verify_anchor_is_false_for_a_journal_it_cannot_read_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "j.jsonl"
    _journal(p, 2)
    digest = anchor(p)
    _fail_second_read(monkeypatch)
    assert verify_anchor(p, digest) is False


@pytest.mark.parametrize("digest", [None, 1, b"1:" + b"0" * 64, ["1:" + "0" * 64]])
def test_verify_anchor_is_false_for_a_digest_that_is_not_text(tmp_path: Path, digest: Any) -> None:
    p = tmp_path / "j.jsonl"
    _journal(p, 2)
    assert verify_anchor(p, digest) is False


def test_verify_anchor_checks_the_named_line_and_count(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    lines = _journal(p, 3)
    assert verify_anchor(p, f"3:{_sha(lines[2])}") is True
    assert verify_anchor(p, f"2:{_sha(lines[1])}") is True
    assert verify_anchor(p, f"1:{_sha(lines[0])}") is True
    assert verify_anchor(p, f"2:{_sha(lines[2])}") is False
    assert verify_anchor(p, f"4:{_sha(lines[2])}") is False
    assert verify_anchor(p, f"3:{_sha(lines[2])} ") is False
