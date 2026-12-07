"""The CI mutation gate scores (killed + timeout) / (total - skipped) and fails closed on anything it cannot score."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import mutation_gate as gate


def stats(**over: int) -> dict[str, Any]:
    base: dict[str, Any] = {
        "killed": 0,
        "survived": 0,
        "total": 0,
        "no_tests": 0,
        "skipped": 0,
        "suspicious": 0,
        "timeout": 0,
        "check_was_interrupted_by_user": 0,
        "segfault": 0,
    }
    base.update(over)
    if "total" not in over:
        base["total"] = sum(v for k, v in base.items() if k != "total")
    return base


def write(tmp_path: Path, data: object) -> Path:
    p = tmp_path / "mutmut-cicd-stats.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_integration_run_2026_12_07_scores_98_percent() -> None:
    rate, line = gate.score(stats(killed=1734, survived=37))
    assert rate == pytest.approx(1734 / 1771)
    assert line.startswith("killed 1734 of 1771 tested (1771 total): 97.9%")


def test_r25_no_tests_suspicious_and_segfault_count_against_the_rate() -> None:
    # The old workflow arithmetic (killed / (killed + survived)) read this as 100 %.
    rate, _ = gate.score(stats(killed=80, no_tests=10, suspicious=5, segfault=5))
    assert rate == pytest.approx(0.80)
    assert gate.score(stats(killed=79, no_tests=21))[0] < 0.80


def test_timeout_counts_as_killed_and_skipped_leaves_the_denominator() -> None:
    rate, _ = gate.score(stats(killed=70, timeout=10, survived=20, skipped=100))
    assert rate == pytest.approx(0.80)


@pytest.mark.parametrize(
    "data",
    [
        stats(),  # nothing ran
        stats(skipped=5),  # nothing tested
        stats(killed=10, total=12),  # two mutants with no status: not checked
        stats(killed=10, check_was_interrupted_by_user=1),
        stats(killed=10, total=3),  # total below the statuses
        {"killed": "10", "total": 10},  # not a count
        {"killed": -1, "total": 10},
        {"killed": True, "total": 1},
    ],
)
def test_fails_closed_when_the_run_cannot_be_scored(data: dict[str, Any]) -> None:
    with pytest.raises(gate.GateError):
        gate.score(data)


def test_main_passes_at_the_floor_and_fails_below_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = write(tmp_path, stats(killed=80, survived=20))
    assert gate.main(["--stats", str(p), "--min", "0.80"]) == 0
    assert "PASS" in capsys.readouterr().out
    assert gate.main(["--stats", str(p), "--min", "0.81"]) == 1
    assert "FAIL" in capsys.readouterr().out


def test_main_fails_on_a_missing_or_malformed_stats_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.main(["--stats", str(tmp_path / "none.json")]) == 1
    assert "cannot score" in capsys.readouterr().err
    assert gate.main(["--stats", str(write(tmp_path, "[]"))]) == 1
    assert gate.main(["--stats", str(write(tmp_path, [1, 2]))]) == 1
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert gate.main(["--stats", str(tmp_path / "bad.json")]) == 1


def test_main_refuses_a_floor_outside_the_unit_interval(tmp_path: Path) -> None:
    p = write(tmp_path, stats(killed=1))
    assert gate.main(["--stats", str(p), "--min", "80"]) == 2
    assert gate.main(["--stats", str(p), "--min", "0"]) == 2


def test_the_workflow_calls_the_gate_with_the_floor() -> None:
    text = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "mutation.yml").read_text(encoding="utf-8")
    assert "scripts/mutation_gate.py" in text
    assert 'MIN_KILL_RATE: "0.80"' in text
    assert "total = killed + survived" not in text  # the old inline arithmetic
