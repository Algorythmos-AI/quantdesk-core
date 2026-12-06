from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from quantdesk_core.errors import FailClosedError
from quantdesk_core.ids import canonical_json
from quantdesk_core.kill import KillError, KillFiles, KillReading, KillState
from tests.unit.helpers import NOW

ENGINES = ("gap_hunter", "options_clone")


def _kf(tmp_path: Path, engine: str = "gap_hunter") -> KillFiles:
    (tmp_path / "kill").mkdir(exist_ok=True)
    return KillFiles(tmp_path / "kill", engine, engines=ENGINES)


def test_no_kill_files_means_entries_allowed(tmp_path: Path) -> None:
    r = _kf(tmp_path).read()
    assert r.state is None and r.entries_allowed and not r.unreadable


def test_pr709_root_kill_stops_every_engine(tmp_path: Path) -> None:
    gap, opt = _kf(tmp_path, "gap_hunter"), _kf(tmp_path, "options_clone")
    gap.set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    for kf in (gap, opt):
        r = kf.read()
        assert r.state is KillState.NO_ENTRIES and r.source == "root" and not r.entries_allowed


def test_engine_kill_stops_only_that_engine_and_the_higher_state_wins(tmp_path: Path) -> None:
    gap, opt = _kf(tmp_path, "gap_hunter"), _kf(tmp_path, "options_clone")
    gap.set(KillState.FLATTEN, "engine", "owner", "OWNER_KILL", NOW)
    assert gap.read().state is KillState.FLATTEN
    assert opt.read().state is None
    opt.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    r = gap.read()
    assert r.state is KillState.FLATTEN and r.source == "root+engine"
    assert opt.read().state is KillState.CANCEL_ALL


@pytest.mark.parametrize("content", ["", "{", "[]", '{"state": 9}', json.dumps({"type": "kill", "state": 2})])
def test_unreadable_kill_file_is_on(tmp_path: Path, content: str) -> None:
    kf = _kf(tmp_path)
    kf.root_path.write_text(content)
    r = kf.read()
    assert r.state is KillState.NO_ENTRIES and r.unreadable and not r.entries_allowed


def test_unreadable_permissions_are_on(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.NO_ENTRIES, "engine", "owner", "OWNER_KILL", NOW)
    kf.engine_path.chmod(0o000)
    try:
        r = kf.read()
        assert r.state is KillState.NO_ENTRIES and r.unreadable
    finally:
        kf.engine_path.chmod(0o600)


def test_a_missing_kill_folder_is_on(tmp_path: Path) -> None:
    r = KillFiles(tmp_path / "nowhere", "gap_hunter", engines=ENGINES).read()
    assert r.state is KillState.NO_ENTRIES and r.unreadable


def test_a_record_in_the_wrong_file_is_not_trusted(tmp_path: Path) -> None:
    gap, opt = _kf(tmp_path, "gap_hunter"), _kf(tmp_path, "options_clone")
    rec = gap.set(KillState.FLATTEN, "engine", "owner", "OWNER_KILL", NOW)
    opt.engine_path.write_text(json.dumps(rec))  # gap_hunter's record in options_clone's file
    r = opt.read()
    assert r.state is KillState.NO_ENTRIES and r.unreadable


def test_clear_needs_a_reason_code(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    for bad in ("", "x", "not a code", None):
        with pytest.raises(KillError) as e:
            kf.clear("root", "owner", bad, NOW)  # type: ignore[arg-type]
        assert e.value.codes == ("KILL_CLEAR_NEEDS_REASON",)
    assert kf.read().state is KillState.CANCEL_ALL
    rec = kf.clear("root", "owner", "INCIDENT_CLOSED", NOW)
    assert rec["type"] == "kill_clear" and rec["reason_code"] == "INCIDENT_CLOSED"
    assert kf.read().state is None


def test_set_validates_against_the_contract(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    with pytest.raises(KillError):
        kf.set(KillState.NO_ENTRIES, "root", "Owner Name", "OWNER_KILL", NOW)
    with pytest.raises(KillError):
        kf.set(KillState.NO_ENTRIES, "everything", "owner", "OWNER_KILL", NOW)
    with pytest.raises(ValueError):
        kf.set(4, "root", "owner", "OWNER_KILL", NOW)  # type: ignore[arg-type]


@pytest.mark.parametrize("engine", ["ROOT", "root", "", "Gap-Hunter", "../x"])
def test_bad_engine_names(tmp_path: Path, engine: str) -> None:
    with pytest.raises(KillError):
        KillFiles(tmp_path, engine, engines=(*ENGINES, engine))


# ---- R2: set only raises; lowering is `lower`, with a reason, in one rename -------------------------------------


def test_r2_set_never_lowers_a_kill(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    with pytest.raises(KillError) as e:
        kf.set(KillState.NO_ENTRIES, "root", "breaker", "MWCB_L1", NOW)
    assert e.value.codes == ("KILL_WOULD_LOWER",)
    assert kf.read().state is KillState.FLATTEN
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)  # the same state is fine
    assert kf.read().state is KillState.FLATTEN


def test_r2_set_raises_and_overwrites_a_corrupt_file(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.NO_ENTRIES, "engine", "owner", "OWNER_KILL", NOW)
    kf.set(KillState.CANCEL_ALL, "engine", "owner", "OWNER_KILL", NOW)
    assert kf.read().state is KillState.CANCEL_ALL
    kf.engine_path.write_text("{corrupt")
    kf.set(KillState.NO_ENTRIES, "engine", "owner", "OWNER_KILL", NOW)
    r = kf.read()
    assert r.state is KillState.NO_ENTRIES and not r.unreadable


def test_r2_lower_needs_a_reason_and_replaces_in_one_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    with pytest.raises(KillError) as e:
        kf.lower(KillState.NO_ENTRIES, "root", "owner", "", NOW)
    assert e.value.codes == ("KILL_CLEAR_NEEDS_REASON",)
    unlinks: list[str] = []
    real_unlink = Path.unlink

    def spy(self: Path, missing_ok: bool = False) -> None:
        if not self.name.startswith("."):
            unlinks.append(self.name)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", spy)
    cleared, rec = kf.lower(KillState.NO_ENTRIES, "root", "owner", "FLAT_CONFIRMED", NOW)
    assert unlinks == []  # never removed, only replaced: no moment without a kill
    assert cleared["type"] == "kill_clear" and rec["state"] == 1
    assert kf.read().state is KillState.NO_ENTRIES
    with pytest.raises(KillError) as e:
        kf.lower(KillState.CANCEL_ALL, "root", "owner", "FLAT_CONFIRMED", NOW)
    assert e.value.codes == ("KILL_NOT_LOWER",)


def test_set_fsyncs_the_file_and_the_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import stat

    kinds: list[str] = []
    real = os.fsync

    def spy(fd: int) -> None:
        kinds.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    _kf(tmp_path).set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    assert kinds == ["file", "dir"]


# ---- R3: an unknown file in the kill folder is a kill ------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "KILL",
        "root",
        "Root",
        "kill.txt",
        "GAP_HUNTER",
        "x",
        "kill",
        "stop",
        "halt",
        "killswitch",
        ".kill",
        "ROOT.cleared-20261130T150000+0000",
        "new_engine",
    ],
)
def test_r3_an_unexpected_file_reads_as_state_1_unreadable(tmp_path: Path, name: str) -> None:
    kf = _kf(tmp_path)
    (kf.root / name).touch()
    r = kf.read()
    assert r.state is KillState.NO_ENTRIES and r.unreadable and not r.entries_allowed


def test_r3_a_folder_or_symlink_in_the_kill_folder_is_a_kill(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    (kf.root / "options_clone").mkdir()
    assert kf.read().unreadable
    (kf.root / "options_clone").rmdir()
    (kf.root / "options_clone").symlink_to(tmp_path)
    assert kf.read().state is KillState.NO_ENTRIES


def test_r3_another_engines_file_and_dot_files_are_not_strays(tmp_path: Path) -> None:
    gap, opt = _kf(tmp_path, "gap_hunter"), _kf(tmp_path, "options_clone")
    opt.set(KillState.FLATTEN, "engine", "owner", "OWNER_KILL", NOW)
    (gap.root / ".lock").touch()
    (gap.root / f".ROOT.{'0' * 32}.tmp").touch()
    r = gap.read()
    assert r.state is None and not r.unreadable


def test_r3_a_stray_never_lowers_a_real_kill(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    (kf.root / "KILL").touch()
    r = kf.read()
    assert r.state is KillState.FLATTEN and r.unreadable


def test_n6_the_engine_list_is_validated() -> None:
    with pytest.raises(KillError):
        KillFiles(Path("/nonexistent"), "gap_hunter", engines=("options_clone",))
    with pytest.raises(KillError):
        KillFiles(Path("/nonexistent"), "gap_hunter", engines=("gap_hunter", "ROOT"))


def test_n6_own_temp_files_and_the_lock_are_not_strays(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.NO_ENTRIES, "engine", "owner", "OWNER_KILL", NOW)
    (kf.root / f".gap_hunter.{'a' * 32}.tmp").touch()
    assert (kf.root / ".lock").exists()
    r = kf.read()
    assert r.state is KillState.NO_ENTRIES and not r.unreadable
    (kf.root / f".other.{'a' * 32}.tmp").touch()
    assert kf.read().unreadable


# ---- N3: the lock works for a second writer that cannot write the lock file ------------------------------------


def test_n3_lock_is_created_0664_and_opened_read_only(tmp_path: Path) -> None:
    import stat

    kf = _kf(tmp_path)
    kf.set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    assert stat.S_IMODE((kf.root / ".lock").stat().st_mode) == 0o664
    (kf.root / ".lock").chmod(0o444)  # another uid's lock that this writer cannot write
    try:
        kf.set(KillState.FLATTEN, "root", "api", "OWNER_KILL", NOW)
        assert kf.read().state is KillState.FLATTEN
        kf.clear("root", "owner", "RESUME", NOW)
        assert kf.read().state is None
    finally:
        (kf.root / ".lock").chmod(0o664)


# ---- R2: every write holds the folder lock ----------------------------------------------------------------------


def test_r2_set_lower_and_clear_hold_the_folder_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl
    import os

    import quantdesk_core.kill as kill_mod

    kf = _kf(tmp_path)
    held: list[bool] = []
    real_flock, real_write = fcntl.flock, kill_mod.KillFiles._write
    state = {"locked": False}

    def flock(fd: int, op: int) -> None:
        real_flock(fd, op)
        assert os.fstat(fd).st_ino == (kf.root / ".lock").stat().st_ino  # the folder's lock, nothing else
        state["locked"] = op == fcntl.LOCK_EX

    def write(self: KillFiles, target: Path, rec: dict[str, object]) -> None:
        held.append(state["locked"])
        real_write(self, target, rec)

    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(kill_mod.KillFiles, "_write", write)
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    kf.lower(KillState.NO_ENTRIES, "root", "owner", "FLAT_CONFIRMED", NOW)
    assert held == [True, True]
    real_unlink = Path.unlink
    unlinked_locked: list[bool] = []

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "ROOT":
            unlinked_locked.append(state["locked"])
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    kf.clear("root", "owner", "RESUME", NOW)
    assert unlinked_locked == [True]


# ---- Boundary and exact-value tests (mutation survivors, 2026-12-06) --------------------------------------------

NOW_UTC = "2026-12-01T15:00:00+00:00"


def _clear_rec(scope: str, engine: str | None, actor: str = "owner", reason: str = "INCIDENT_CLOSED") -> dict[str, Any]:
    return {
        "schema": "quantdesk/control@1",
        "type": "kill_clear",
        "scope": scope,
        "engine": engine,
        "actor": actor,
        "reason_code": reason,
        "ts": NOW_UTC,
    }


def _kill_rec(state: int, scope: str, engine: str | None, reason: str = "OWNER_KILL") -> dict[str, Any]:
    return {
        "schema": "quantdesk/control@1",
        "type": "kill",
        "state": state,
        "scope": scope,
        "engine": engine,
        "actor": "owner",
        "reason_code": reason,
        "ts": NOW_UTC,
    }


@pytest.mark.parametrize("engine", ["ROOT", "root", "", "Gap-Hunter", "../x", "g", 5, None])
def test_engine_name_refusal_has_the_exact_code_and_no_detail(tmp_path: Path, engine: object) -> None:
    with pytest.raises(KillError) as e:
        KillFiles(tmp_path, engine, engines=ENGINES)  # type: ignore[arg-type]
    assert e.value.codes == ("KILL_BAD_ENGINE",)
    assert e.value.detail == ""
    assert str(e.value) == "KILL_BAD_ENGINE"


def test_engine_list_refusal_has_the_exact_code_and_no_detail(tmp_path: Path) -> None:
    with pytest.raises(KillError) as e:
        KillFiles(tmp_path, "gap_hunter", engines=("gap_hunter", "ROOT"))
    assert e.value.codes == ("KILL_BAD_ENGINE",)
    assert str(e.value) == "KILL_BAD_ENGINE"


def test_engine_missing_from_the_list_has_the_exact_code_and_detail(tmp_path: Path) -> None:
    with pytest.raises(KillError) as e:
        KillFiles(tmp_path, "gap_hunter", engines=("options_clone",))
    assert e.value.codes == ("KILL_BAD_ENGINE",)
    assert e.value.detail == "the engine is not in the engine list"
    assert str(e.value) == "KILL_BAD_ENGINE: the engine is not in the engine list"


@pytest.mark.parametrize("stem", ["ROOT", "gap_hunter", "options_clone"])
def test_temp_files_of_every_known_name_are_not_strays(tmp_path: Path, stem: str) -> None:
    kf = _kf(tmp_path)
    (kf.root / f".{stem}.{'0123456789abcdef' * 2}.tmp").touch()
    assert kf.read() == KillReading(None, "none", False)


@pytest.mark.parametrize(
    "name",
    [
        f".gap_hunter.{'a' * 31}.tmp",
        f".gap_hunter.{'a' * 33}.tmp",
        f".gap_hunter.{'A' * 32}.tmp",
        f".gap_hunter.{'g' * 32}.tmp",
        f"gap_hunter.{'a' * 32}.tmp",
        f".gap_hunter.{'a' * 32}.tm",
        f".gap_hunter.{'a' * 32}.tmpx",
        f".gap_hunterx.{'a' * 32}.tmp",
        f".ROOTX.{'a' * 32}.tmp",
        f"..{'a' * 32}.tmp",
        f".gap_hunter|options_clone.{'a' * 32}.tmp",
        ".lock2",
        "lock",
    ],
)
def test_near_miss_temp_and_lock_names_are_strays(tmp_path: Path, name: str) -> None:
    kf = _kf(tmp_path)
    (kf.root / name).touch()
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)


def test_read_returns_the_exact_reading_for_each_source(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    assert kf.read() == KillReading(None, "none", False)
    kf.set(KillState.CANCEL_ALL, "engine", "owner", "OWNER_KILL", NOW)
    assert kf.read() == KillReading(KillState.CANCEL_ALL, "engine", False)
    kf.set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    assert kf.read() == KillReading(KillState.CANCEL_ALL, "root+engine", False)
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    assert kf.read() == KillReading(KillState.FLATTEN, "root+engine", False)
    kf.clear("engine", "owner", "INCIDENT_CLOSED", NOW)
    assert kf.read() == KillReading(KillState.FLATTEN, "root", False)


def test_read_a_missing_folder_is_the_exact_root_reading(tmp_path: Path) -> None:
    kf = KillFiles(tmp_path / "nowhere", "gap_hunter", engines=ENGINES)
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)
    (tmp_path / "file").touch()
    assert KillFiles(tmp_path / "file", "gap_hunter", engines=ENGINES).read() == KillReading(
        KillState.NO_ENTRIES, "root", True
    )


def test_read_a_folder_check_that_raises_is_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kf = _kf(tmp_path)
    real = Path.is_dir

    def is_dir(self: Path) -> bool:
        if self == kf.root:
            raise PermissionError("denied")
        return real(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)


def test_read_a_stray_alone_and_with_an_engine_kill(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    (kf.root / "KILL").touch()
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)
    kf.set(KillState.FLATTEN, "engine", "owner", "OWNER_KILL", NOW)
    assert kf.read() == KillReading(KillState.FLATTEN, "root+engine", True)


def test_read_a_bad_engine_file_with_a_good_root_is_unreadable(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    kf.engine_path.write_text("{")
    assert kf.read() == KillReading(KillState.FLATTEN, "root+engine", True)


def test_read_a_bad_root_file_with_a_good_engine_kill_is_unreadable(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.CANCEL_ALL, "engine", "owner", "OWNER_KILL", NOW)
    kf.root_path.write_text("{")
    assert kf.read() == KillReading(KillState.CANCEL_ALL, "root+engine", True)


def test_read_one_exact_results(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    assert kf._read_one(kf.root_path) == (None, False)
    kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    assert kf._read_one(kf.root_path) == (KillState.CANCEL_ALL, False)
    kf.root_path.write_bytes(b"\xff\xfe")
    assert kf._read_one(kf.root_path) == (KillState.NO_ENTRIES, True)


def test_read_one_a_dangling_symlink_is_on(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.engine_path.symlink_to(tmp_path / "gone")
    assert kf._read_one(kf.engine_path) == (KillState.NO_ENTRIES, True)


def test_read_one_a_kill_with_an_extra_key_is_not_trusted(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.root_path.write_text(json.dumps({**_kill_rec(3, "root", None), "extra": 1}))
    assert kf._read_one(kf.root_path) == (KillState.NO_ENTRIES, True)
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)


def test_read_one_a_valid_non_kill_control_record_is_not_trusted(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.root_path.write_text(json.dumps(_clear_rec("root", None)))
    assert kf._read_one(kf.root_path) == (KillState.NO_ENTRIES, True)


def test_read_one_an_engine_record_in_the_root_file_is_not_trusted(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.root_path.write_text(json.dumps(_kill_rec(3, "engine", "gap_hunter")))
    assert kf._read_one(kf.root_path) == (KillState.NO_ENTRIES, True)
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)


def test_read_one_a_root_record_in_the_engine_file_is_not_trusted(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.engine_path.write_text(json.dumps(_kill_rec(3, "root", None)))
    assert kf._read_one(kf.engine_path) == (KillState.NO_ENTRIES, True)
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "engine", True)


def test_read_one_trusts_a_valid_record_in_the_right_file(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.root_path.write_text(json.dumps(_kill_rec(2, "root", None)))
    kf.engine_path.write_text(json.dumps(_kill_rec(3, "engine", "gap_hunter")))
    assert kf._read_one(kf.root_path) == (KillState.CANCEL_ALL, False)
    assert kf._read_one(kf.engine_path) == (KillState.FLATTEN, False)


@pytest.mark.parametrize("first", [".lock", f".gap_hunter.{'a' * 32}.tmp"])
def test_stray_is_found_after_an_allowed_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    kf = _kf(tmp_path)
    (kf.root / first).touch()
    (kf.root / "KILL").touch()
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([self / first, self / "KILL"]))
    assert kf._stray() is True
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)


def test_stray_an_unlistable_folder_is_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kf = _kf(tmp_path)

    def iterdir(self: Path) -> Iterator[Path]:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert kf._stray() is True
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)


def test_stray_a_symlink_to_a_regular_file_is_a_kill(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    target = tmp_path / "elsewhere"
    target.write_text("")
    (kf.root / "options_clone").symlink_to(target)
    assert kf._stray() is True
    assert kf.read() == KillReading(KillState.NO_ENTRIES, "root", True)


def test_stray_known_regular_files_are_not_strays(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    (kf.root / "options_clone").write_text("")
    assert kf._stray() is False


def test_set_writes_the_exact_canonical_record(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    rec = kf.set(KillState.CANCEL_ALL, "engine", "owner", "OWNER_KILL", NOW)
    assert rec == _kill_rec(2, "engine", "gap_hunter")
    assert kf.engine_path.read_text(encoding="utf-8") == canonical_json(rec) + "\n"
    rec = kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    assert rec == _kill_rec(3, "root", None)
    assert kf.root_path.read_text(encoding="utf-8") == canonical_json(rec) + "\n"
    assert sorted(p.name for p in kf.root.iterdir()) == [".lock", "ROOT", "gap_hunter"]


def test_write_uses_a_temp_file_with_the_allowlisted_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kf = _kf(tmp_path)
    seen: list[tuple[str, str]] = []
    real = Path.replace

    def replace(self: Path, target: Path) -> Path:
        seen.append((self.name, Path(target).name))
        assert self.parent == kf.root
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    kf.set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    kf.set(KillState.NO_ENTRIES, "engine", "owner", "OWNER_KILL", NOW)
    assert [t for _, t in seen] == ["ROOT", "gap_hunter"]
    assert re.fullmatch(r"\.ROOT\.[0-9a-f]{32}\.tmp", seen[0][0])
    assert re.fullmatch(r"\.gap_hunter\.[0-9a-f]{32}\.tmp", seen[1][0])
    assert kf._tmp.fullmatch(seen[0][0]) and kf._tmp.fullmatch(seen[1][0])


def test_write_failure_is_kill_write_failed_and_leaves_no_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    before = kf.root_path.read_text(encoding="utf-8")
    boom = PermissionError("denied")

    def replace(self: Path, target: Path) -> Path:
        raise boom

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(KillError) as e:
        kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    assert e.value.codes == ("KILL_WRITE_FAILED",)
    assert e.value.detail == "PermissionError"
    assert str(e.value) == "KILL_WRITE_FAILED: PermissionError"
    assert e.value.__cause__ is boom
    assert kf.root_path.read_text(encoding="utf-8") == before
    assert sorted(p.name for p in kf.root.iterdir()) == [".lock", "ROOT"]


def test_write_folder_fsync_failure_is_kill_write_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import quantdesk_core.kill as kill_mod

    kf = _kf(tmp_path)

    def fsync_dir(d: Path) -> None:
        raise OSError("io")

    monkeypatch.setattr(kill_mod, "_fsync_dir", fsync_dir)
    with pytest.raises(KillError) as e:
        kf.set(KillState.FLATTEN, "engine", "owner", "OWNER_KILL", NOW)
    assert e.value.codes == ("KILL_WRITE_FAILED",)
    assert str(e.value) == "KILL_WRITE_FAILED: OSError"


@pytest.mark.parametrize("actor", ["Owner Name", "o", "a" * 33, "1owner"])
def test_kill_record_refusal_is_kill_invalid(tmp_path: Path, actor: str) -> None:
    kf = _kf(tmp_path)
    with pytest.raises(KillError) as e:
        kf.set(KillState.NO_ENTRIES, "root", actor, "OWNER_KILL", NOW)
    assert e.value.codes == ("KILL_INVALID",)
    assert str(e.value) == "KILL_INVALID"
    with pytest.raises(KillError) as e:
        kf.set(KillState.NO_ENTRIES, "everything", "owner", "OWNER_KILL", NOW)
    assert e.value.codes == ("KILL_INVALID",)
    assert not kf.root_path.exists()


@pytest.mark.parametrize(("scope", "engine"), [("root", None), ("engine", "gap_hunter")])
def test_clear_returns_the_exact_record(tmp_path: Path, scope: str, engine: str | None) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.FLATTEN, scope, "owner", "OWNER_KILL", NOW)
    rec = kf.clear(scope, "owner", "INCIDENT_CLOSED", NOW)
    assert rec == _clear_rec(scope, engine)
    assert kf.read() == KillReading(None, "none", False)


def test_clear_record_keeps_the_given_actor_and_reason(tmp_path: Path) -> None:
    kf = _kf(tmp_path, "options_clone")
    rec = kf.clear("engine", "ops.bot-1", "Z9", NOW)
    assert rec == _clear_rec("engine", "options_clone", actor="ops.bot-1", reason="Z9")
    long_actor, long_reason = "a" * 32, "R" * 32
    assert kf.clear("root", long_actor, long_reason, NOW) == _clear_rec("root", None, long_actor, long_reason)


@pytest.mark.parametrize("actor", [None, 7, "", "o", "Owner", "Owner Name", "1owner", "a" * 33, "own er"])
def test_clear_needs_a_well_formed_actor(tmp_path: Path, actor: object) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    with pytest.raises(KillError) as e:
        kf.clear("root", actor, "INCIDENT_CLOSED", NOW)  # type: ignore[arg-type]
    assert e.value.codes == ("KILL_BAD_ACTOR",)
    assert str(e.value) == "KILL_BAD_ACTOR"
    assert kf.read() == KillReading(KillState.CANCEL_ALL, "root", False)


@pytest.mark.parametrize("reason", [None, 7, "A", "R" * 33, "lower_case", "BAD CODE"])
def test_clear_reason_refusal_is_exact_and_checked_before_the_actor(tmp_path: Path, reason: object) -> None:
    kf = _kf(tmp_path)
    with pytest.raises(KillError) as e:
        kf.clear("root", None, reason, NOW)  # type: ignore[arg-type]
    assert e.value.codes == ("KILL_CLEAR_NEEDS_REASON",)
    assert str(e.value) == "KILL_CLEAR_NEEDS_REASON"


def test_clear_with_a_naive_time_is_refused(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    with pytest.raises(FailClosedError) as e:
        kf.clear("root", "owner", "INCIDENT_CLOSED", NOW.replace(tzinfo=None))
    assert e.value.codes == ("CLOCK_NAIVE",)


def test_clear_a_bad_scope_is_kill_bad_scope(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    for scope in ("everything", "ROOT", "Engine", ""):
        with pytest.raises(KillError) as e:
            kf.clear(scope, "owner", "INCIDENT_CLOSED", NOW)
        assert e.value.codes == ("KILL_BAD_SCOPE",)
        assert str(e.value) == "KILL_BAD_SCOPE"
    assert kf.read() == KillReading(KillState.CANCEL_ALL, "root", False)


def test_target_maps_each_scope_to_its_file(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    assert kf._target("root") == kf.root / "ROOT"
    assert kf._target("engine") == kf.root / "gap_hunter"


def test_clear_without_a_kill_file_succeeds(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    assert kf.clear("root", "owner", "INCIDENT_CLOSED", NOW) == _clear_rec("root", None)
    assert kf.clear("engine", "owner", "INCIDENT_CLOSED", NOW) == _clear_rec("engine", "gap_hunter")
    assert kf.read() == KillReading(None, "none", False)


def test_clear_only_removes_its_own_scope(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    kf.set(KillState.FLATTEN, "engine", "owner", "OWNER_KILL", NOW)
    kf.clear("root", "owner", "INCIDENT_CLOSED", NOW)
    assert kf.read() == KillReading(KillState.FLATTEN, "engine", False)
    assert not kf.root_path.exists() and kf.engine_path.exists()


def test_clear_unlink_failure_is_kill_clear_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    boom = PermissionError("denied")
    real = Path.unlink

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == "ROOT":
            raise boom
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(KillError) as e:
        kf.clear("root", "owner", "INCIDENT_CLOSED", NOW)
    assert e.value.codes == ("KILL_CLEAR_FAILED",)
    assert e.value.detail == "PermissionError"
    assert str(e.value) == "KILL_CLEAR_FAILED: PermissionError"
    assert e.value.__cause__ is boom
    assert kf.read() == KillReading(KillState.CANCEL_ALL, "root", False)


def test_clear_folder_fsync_failure_is_kill_clear_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import quantdesk_core.kill as kill_mod

    kf = _kf(tmp_path)
    kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)

    def fsync_dir(d: Path) -> None:
        raise OSError("io")

    monkeypatch.setattr(kill_mod, "_fsync_dir", fsync_dir)
    with pytest.raises(KillError) as e:
        kf.clear("root", "owner", "INCIDENT_CLOSED", NOW)
    assert e.value.codes == ("KILL_CLEAR_FAILED",)
    assert e.value.detail == "OSError"


@pytest.mark.parametrize(("scope", "engine"), [("root", None), ("engine", "gap_hunter")])
def test_lower_returns_exact_records_and_leaves_a_readable_kill(tmp_path: Path, scope: str, engine: str | None) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.FLATTEN, scope, "owner", "OWNER_KILL", NOW)
    cleared, rec = kf.lower(KillState.CANCEL_ALL, scope, "owner", "FLAT_CONFIRMED", NOW)
    assert cleared == _clear_rec(scope, engine, reason="FLAT_CONFIRMED")
    assert rec == _kill_rec(2, scope, engine, reason="FLAT_CONFIRMED")
    target = kf.root_path if scope == "root" else kf.engine_path
    assert target.read_text(encoding="utf-8") == canonical_json(rec) + "\n"
    assert kf.read() == KillReading(KillState.CANCEL_ALL, scope, False)


@pytest.mark.parametrize("state", [KillState.NO_ENTRIES, KillState.CANCEL_ALL, KillState.FLATTEN])
def test_lower_to_the_same_state_is_not_lower(tmp_path: Path, state: KillState) -> None:
    kf = _kf(tmp_path)
    kf.set(state, "root", "owner", "OWNER_KILL", NOW)
    before = kf.root_path.read_text(encoding="utf-8")
    with pytest.raises(KillError) as e:
        kf.lower(state, "root", "owner", "FLAT_CONFIRMED", NOW)
    assert e.value.codes == ("KILL_NOT_LOWER",)
    assert str(e.value) == "KILL_NOT_LOWER"
    assert kf.root_path.read_text(encoding="utf-8") == before


def test_lower_without_a_kill_file_is_not_lower(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    with pytest.raises(KillError) as e:
        kf.lower(KillState.NO_ENTRIES, "engine", "owner", "FLAT_CONFIRMED", NOW)
    assert e.value.codes == ("KILL_NOT_LOWER",)
    assert not kf.engine_path.exists()
    assert kf.read() == KillReading(None, "none", False)


def test_lower_checks_actor_and_scope(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.FLATTEN, "root", "owner", "OWNER_KILL", NOW)
    with pytest.raises(KillError) as e:
        kf.lower(KillState.NO_ENTRIES, "root", "Owner Name", "FLAT_CONFIRMED", NOW)
    assert e.value.codes == ("KILL_BAD_ACTOR",)
    with pytest.raises(KillError) as e:
        kf.lower(KillState.NO_ENTRIES, "everything", "owner", "FLAT_CONFIRMED", NOW)
    assert e.value.codes == ("KILL_INVALID",)
    assert kf.read() == KillReading(KillState.FLATTEN, "root", False)


def test_set_over_a_lower_state_keeps_the_reading_exact(tmp_path: Path) -> None:
    kf = _kf(tmp_path)
    kf.set(KillState.NO_ENTRIES, "root", "owner", "OWNER_KILL", NOW)
    rec = kf.set(KillState.CANCEL_ALL, "root", "owner", "OWNER_KILL", NOW)
    assert rec == _kill_rec(2, "root", None)
    assert kf.read() == KillReading(KillState.CANCEL_ALL, "root", False)
