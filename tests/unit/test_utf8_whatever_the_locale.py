"""The macro CSV and the account policy are decoded as UTF-8 whatever the host's locale (the `encoding="utf-8"`
mutants of `clock.load_macro_csv` and `safety.AccountPolicy.from_file`: `None` or dropped means the locale's encoding).

What this shows differs between the two files. The macro CSV may hold non-ASCII text, so the test reads one and checks
its rows. A valid account policy is ASCII only (refs and numbers are ASCII patterns), so for it the test can only tell
the decodings apart by the refusal: a non-ASCII ref decoded as UTF-8 is refused as `allow`, while an ASCII decode would
fail first and say `ACCOUNT_POLICY_UNREADABLE`.

The runner and the image are UTF-8, so in-process the two cannot be told apart: the check runs a child interpreter that
switches its locale to ASCII. The child inherits the parent's environment (so mutmut's `MUTANT_UNDER_TEST` reaches it)
and the parent's `sys.path` (so it imports the same tree, the mutants tree included). The test also calls both loaders
in-process: mutmut runs a test against a function's mutants only when its stats pass saw the test reach that function,
and a call made in a child process is invisible to it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from quantdesk_core.clock import load_macro_csv
from quantdesk_core.safety import AccountPolicy, AccountPolicyError

CHILD = """
import locale, os, sys
# The locale is switched here, at run time, not with LC_ALL at start-up: Python fixes the filesystem encoding at
# start-up, and under an ASCII one the U+01C1 in a method mutant's name (x\\u01c1AccountPolicy\\u01c1from_file__mutmut_3)
# comes out of os.environ as surrogates, so the trampoline finds no such mutant and runs the original (run 47933591318).
locale.setlocale(locale.LC_CTYPE, "C")
enc = locale.getencoding().upper().replace("-", "_")
assert enc in {"US_ASCII", "ANSI_X3.4_1968", "ASCII"}, f"the child is not in an ASCII locale: {enc}"
assert not sys.flags.utf8_mode, "UTF-8 mode is on in the child"
want = os.environb.get(b"MUTANT_UNDER_TEST", b"").decode("utf-8")
assert os.environ.get("MUTANT_UNDER_TEST", "") == want, "the mutant's name did not survive the trip into the child"
from pathlib import Path

import pytest
from quantdesk_core.clock import load_macro_csv
from quantdesk_core.safety import AccountPolicy, AccountPolicyError
root = Path(sys.argv[1])
events = load_macro_csv(root / "macro.csv")
assert len(events) == 1 and events[0].kind == "fomc_decision", events
try:
    AccountPolicy.from_file(root / "policy.json")
except AccountPolicyError as e:  # read as UTF-8, the ref is not core's account_ref; read as ASCII it is unreadable
    assert (e.codes, e.detail) == (("ACCOUNT_POLICY_INVALID",), "allow"), (e.codes, e.detail)
else:
    raise AssertionError("a policy with a non-ASCII ref was accepted")
print("ok")
"""


def test_macro_csv_and_account_policy_are_read_as_utf8_in_an_ascii_locale(tmp_path: Path) -> None:
    (tmp_path / "macro.csv").write_text(
        "date,time_et,type,severity,policy,note\n2026-12-09,14:00,fomc_decision,high,blackout_window,café\n",
        encoding="utf-8",
    )
    (tmp_path / "policy.json").write_text(
        json.dumps(
            {"env": "live", "allow": {"livé-main": "ZZ000111"}, "deny": ["ZZ000222"]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # In-process first (a UTF-8 locale here, so both spellings agree): this is what lets mutmut select the test.
    assert [e.kind for e in load_macro_csv(tmp_path / "macro.csv")] == ["fomc_decision"]
    with pytest.raises(AccountPolicyError) as e:
        AccountPolicy.from_file(tmp_path / "policy.json")
    assert (e.value.codes, e.value.detail) == (("ACCOUNT_POLICY_INVALID",), "allow")
    # UTF-8 mode off, so that open() follows the locale; the locale itself is switched inside the child (see CHILD).
    env = {**os.environ, "PYTHONUTF8": "0", "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    done = subprocess.run(
        [sys.executable, "-c", CHILD, str(tmp_path)], env=env, capture_output=True, text=True, check=False, timeout=60
    )
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr
