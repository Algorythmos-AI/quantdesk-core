"""The mutation kill-rate gate for CI (review R25). Reads mutmut's `mutmut-cicd-stats.json` and fails when the score
is below the floor.

    mutmut run; mutmut export-cicd-stats; python scripts/mutation_gate.py [--min 0.80] [--stats PATH]

Score = (killed + timeout) / (total - skipped): mutmut's own badge formula, and the same denominator as
quantdesk-execution's gate. Until 2026-12-08 the workflow scored killed / (killed + survived), so a mutant that no
test reached ("no tests"), one whose test run was "suspicious" or a segfault never counted against the rate. The gate
fails closed: a missing or malformed stats file, a run with no mutants, a mutant left unchecked or an interrupted run
is a failure, not a pass. Standard library only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

DEFAULT_STATS = Path("mutants") / "mutmut-cicd-stats.json"
DEFAULT_MIN = 0.80
# Every status mutmut writes to the stats file. `total` also counts mutants with no status here (not checked, or caught
# by the type check in newer mutmut); the gate treats those as unchecked.
COUNTED = (
    "killed",
    "survived",
    "no_tests",
    "skipped",
    "suspicious",
    "timeout",
    "segfault",
    "check_was_interrupted_by_user",
)


class GateError(ValueError):
    """The stats cannot prove a score (missing, malformed, empty or incomplete run)."""


def _int(stats: dict[str, object], key: str) -> int:
    value = stats.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GateError(f"{key}: not a count: {value!r}")
    return value


def score(stats: dict[str, object]) -> tuple[float, str]:
    """The kill rate in [0, 1] and a one-line summary; raises GateError when the run cannot be scored."""
    counts = {k: _int(stats, k) for k in COUNTED}
    total = _int(stats, "total")
    unchecked = total - sum(counts.values())
    if unchecked < 0:
        raise GateError(f"total {total} is below the sum of the statuses {sum(counts.values())}")
    if counts["check_was_interrupted_by_user"]:
        raise GateError(f"{counts['check_was_interrupted_by_user']} mutants interrupted")
    if unchecked:
        raise GateError(f"{unchecked} of {total} mutants not checked")
    tested = total - counts["skipped"]
    if tested <= 0:
        raise GateError(f"no mutants tested (total {total}, skipped {counts['skipped']})")
    killed = counts["killed"] + counts["timeout"]
    shown = {k: v for k, v in counts.items() if v and k != "check_was_interrupted_by_user"}
    return killed / tested, f"killed {killed} of {tested} tested ({total} total): {100 * killed / tested:.1f}%; {shown}"


def load(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise GateError(f"{path}: {e}") from e
    if not isinstance(data, dict):
        raise GateError(f"{path}: not a JSON object")
    return data


def main(argv: list[str]) -> int:
    floor = float(argv[argv.index("--min") + 1]) if "--min" in argv else DEFAULT_MIN
    path = Path(argv[argv.index("--stats") + 1]) if "--stats" in argv else DEFAULT_STATS
    if not 0.0 < floor <= 1.0:
        print(f"mutation gate: --min must be a fraction in (0, 1], got {floor}", file=sys.stderr)
        return 2
    try:
        rate, line = score(load(path))
    except GateError as e:
        print(f"mutation gate: FAIL (cannot score): {e}", file=sys.stderr)
        return 1
    verdict = "PASS" if rate >= floor else "FAIL"
    print(f"mutation gate: {verdict}; {line}; floor {floor:.0%}")
    return 0 if rate >= floor else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
