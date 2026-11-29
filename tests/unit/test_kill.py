from __future__ import annotations

import json
from pathlib import Path

import pytest

from quantdesk_core.kill import KillError, KillFiles, KillState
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
