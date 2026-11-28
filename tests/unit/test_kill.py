from __future__ import annotations

import json
from pathlib import Path

import pytest

from quantdesk_core.kill import KillError, KillFiles, KillState
from tests.unit.helpers import NOW


def _kf(tmp_path: Path, engine: str = "gap_hunter") -> KillFiles:
    (tmp_path / "kill").mkdir(exist_ok=True)
    return KillFiles(tmp_path / "kill", engine)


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
    r = KillFiles(tmp_path / "nowhere", "gap_hunter").read()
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
        KillFiles(tmp_path, engine)
