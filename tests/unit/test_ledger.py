from __future__ import annotations

import json
import os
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
    verify_anchor,
    verify_chain,
)

records = st.lists(
    st.dictionaries(st.sampled_from(["a", "b", "event", "qty"]), st.integers(0, 9) | st.text(max_size=5), max_size=3),
    min_size=2,
    max_size=8,
)


def _write(path: Path, recs: list[dict[str, Any]]) -> list[bytes]:
    for r in recs:
        append(path, r)
    return path.read_bytes().split(b"\n")[:-1]


def test_first_line_is_genesis_and_each_line_chains(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    append(p, {"event": "a"})
    append(p, {"event": "b"})
    lines = p.read_bytes().split(b"\n")
    assert json.loads(lines[0])["prev_sha256"] == GENESIS
    assert verify_chain(p) == []
    assert ledger.read(p) == [json.loads(lines[0]), json.loads(lines[1])]


def test_missing_file_is_an_empty_intact_chain(tmp_path: Path) -> None:
    assert verify_chain(tmp_path / "none.jsonl") == []
    assert anchor(tmp_path / "none.jsonl") == f"0:{GENESIS}"


# ---- H4: the writer fails closed ---------------------------------------------------------------------------------


def test_h4_fsync_failure_raises_ledger_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(LedgerWriteError) as e:
        append(tmp_path / "j.jsonl", {"event": "a"})
    assert e.value.codes == ("JOURNAL_FAILURE",)


def test_h4_unwritable_folder_raises_ledger_write_error(tmp_path: Path) -> None:
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(0o500)
    try:
        with pytest.raises(LedgerWriteError):
            append(d / "j.jsonl", {"event": "a"})
    finally:
        d.chmod(0o700)


@pytest.mark.parametrize("rec", [{"v": float("nan")}, {"v": object()}, {"prev_sha256": "x"}, {1: "a"}])
def test_h4_unserialisable_record_raises_and_writes_nothing(tmp_path: Path, rec: dict[Any, Any]) -> None:
    p = tmp_path / "j.jsonl"
    append(p, {"event": "a"})
    before = p.read_bytes()
    with pytest.raises(LedgerWriteError):
        append(p, rec)
    assert p.read_bytes() == before


def test_h4_torn_last_line_is_never_written_after(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    append(p, {"event": "a"})
    with p.open("ab") as fh:
        fh.write(b'{"event":"b","prev')
    with pytest.raises(LedgerWriteError):
        append(p, {"event": "c"})
    assert verify_chain(p) != []
    with pytest.raises(LedgerChainError):
        assert_chain(p)


def test_h4_writer_never_swallows_an_unexpected_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(ledger, "canonical_json", boom)
    with pytest.raises(LedgerWriteError) as e:
        append(tmp_path / "j.jsonl", {"event": "a"})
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
    append(p, {"event": "a"})
    digest = anchor(p)
    append(p, {"event": "b"})
    assert verify_anchor(p, digest)
    assert not verify_anchor(p, "garbage")
    assert verify_anchor(tmp_path / "none.jsonl", f"0:{GENESIS}")


def test_long_lines_chain_across_the_tail_window(tmp_path: Path) -> None:
    p = tmp_path / "j.jsonl"
    append(p, {"blob": "x" * (ledger.TAIL * 2)})
    append(p, {"blob": "y" * (ledger.TAIL + 7)})
    append(p, {"event": "c"})
    assert verify_chain(p) == []
