from __future__ import annotations

from pathlib import Path

import check_no_test_doubles as chk

SRC = Path(__file__).resolve().parents[2] / "src" / "quantdesk_core"


def test_the_package_holds_no_test_double() -> None:
    assert chk.offenders(SRC) == []
    assert chk.main([str(SRC)]) == 0


def test_the_check_catches_doubles_and_test_folders(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "fake_broker.py").write_text("")
    (tmp_path / "ShadowMode").mkdir()
    (tmp_path / "simulator.py").write_text("")
    (tmp_path / "stubs.py").write_text("")
    (tmp_path / "ok.py").write_text("")
    assert len(chk.offenders(tmp_path)) == 5
    assert chk.main([str(tmp_path)]) == 1
    assert chk.main([str(tmp_path / "missing")]) == 1
