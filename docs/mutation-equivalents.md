# Equivalent mutants

Mutants that `mutmut` reports as surviving but that change no observable behaviour. They are listed here, by cause,
instead of being silenced in the source: no `# pragma: no mutate`, no module left out of `paths_to_mutate`, and the
gate in `scripts/mutation_gate.py` is unchanged. Each one was checked by hand against the source and by running the
module's tests with that single mutant switched on (mutmut's own trampoline, `MUTANT_UNDER_TEST=<id>`). A mutant
that a later run kills simply leaves this list; a new survivor is a test to write first, and only then an entry here.
A survivor that is a real gap but has no test yet is listed at the end as owed, never as equivalent.

Baseline: run 47608181679 on `acfac4f` (#4, the first run whose mutants tree was importable) left 619 survivors of
1 771 (65 %). #5 brought that to 37 (run 47611052847), the same 37 ids on every run since (47918573899 on
`integration`, 47924521903 on #9). Of the 37, seven were real gaps that the runner's own configuration hid (it is in
UTC and in a UTF-8 locale) or that no test reached, and have their tests now (below); one is owed; the 29 in the table
are equivalent.

| Cause | Where (mutants per function) | Count |
|---|---|---|
| Text-encoding spellings: `"utf-8"` → `"UTF-8"` is the same codec (codec names are case-insensitive aliases); and in `kill.py`, `None` or dropped (the locale encoding) changes nothing because every string a kill record can hold is an ASCII pattern in the control contract: `_kill_record` validates before `_write`, and a non-ASCII file read by `_read_one` ends in `(NO_ENTRIES, True)` by either route (the contract refuses it, or the decode fails into the same `except`) | `clock.py` `load_macro_csv` 1; `kill.py` `_read_one` 2, `_write` 3; `ledger.py` `_record` 1, `append` 1, `create` 1 (all `UTF-8` on `encode`/`decode`); `safety.py` `AccountPolicy.from_file` 1 | 10 |
| Dead or unreachable code: no input reaches the mutated expression | `ids.py` `canonical_json` 2 (`allow_nan`: `_norm` has already raised `ID_NOT_CANONICAL` on any non-finite float) | 2 |
| The same result by another route: a guard the line before already made, or every alternative failing the same check | `ids.py` `_diff` 3 (`zip(..., strict=...)`: the lengths were compared on the line before), `_diff` 1 (`and` → `or` in the type test: after `_norm` the values are `None`, bool, str, int, float, dict or list, and a number never equals a non-number, so both arms append the same path); `intent_id_for` 3 (a missing `engine` defaults to `""`, `"None"` or `"XXXX"`, and each fails `ENGINE_RE` with the same `ID_BAD_ENGINE`); `ledger.py` `_last_line` 1 (`>` → `>=`: the loop breaks on `pos == 0` before the condition is tested again) | 8 |
| A value only tested for truth, where `None`, `""` and `False` agree | `ids.py` `canonical_json` 2 (`ensure_ascii=None`, `allow_nan=None` are falsy like `False`), `compare_terms` 1 (a `None` root path is falsy like `""` in `_diff`); `kill.py` `read` 1 (`folder_ok = None`); `ledger.py` `verify_chain` 1 (`r = ""` is not a dict either) | 5 |
| A flag or argument with no effect on the inputs this code can see | `kill.py` `KillFiles.__init__` 1 (`re.ASCII` dropped: the temp-name pattern has no `\w`, `\d`, `\s`, `\b` or case folding, and the engine names are `re.escape`d); `clock.py` `load_macro_csv` 2 (`newline=""` → `None` or dropped: every column is parsed as a date or time or matched against a fixed grammar or set, so an embedded line break fails the row either way, and the CSV module reads `\r\n` and `\n` endings alike) | 3 |

Dead code found this way, left as it is (a change to `src/` is its own review): `allow_nan=False` in `canonical_json`
(a belt over `_norm`'s braces). `arming_violations`' "not an Environment or not LIVE" clause was one condition while
`Environment` had one member; since 0.4.0 (D-032, `live` and `paper`) its `or` → `and` mutant is killed.

## Gaps found among the survivors, with their tests

- `clock.x_to_utc_iso__mutmut_1`: `astimezone(None)` converts to the host's zone, and the runner and the image are in
  UTC, so no test could tell it from `astimezone(UTC)`. `test_storage_form_stays_utc_when_the_host_zone_is_not`
  (unit/test_clock.py) moves the host zone (`TZ=JST-9`, `time.tzset()`) for one test.
- `ids.x__diff__mutmut_23/48/54`: the `path or "$"` fallbacks are reachable, a top-level key of `""` gives the leaf an
  empty path. `test_h3_a_difference_under_an_empty_key_is_reported_at_the_root` (unit/test_ids.py).
- `clock.x_load_macro_csv__mutmut_2/4` and `safety.xǁAccountPolicyǁfrom_file__mutmut_3`: `encoding="utf-8"` → `None` or
  dropped means the locale encoding, which is UTF-8 on the runner and in the image but not everywhere; a macro CSV
  with a non-ASCII note column, or a policy file with a non-ASCII account ref, then fails to load.
  `test_macro_csv_and_account_policy_are_read_as_utf8_in_an_ascii_locale` (unit/test_utf8_whatever_the_locale.py) runs
  a child interpreter that switches its own locale to ASCII (`setlocale(LC_CTYPE, "C")` with UTF-8 mode off) and loads
  both files there; it also calls both loaders in-process. Two harness facts fixed its first two forms (runs 47932524955
  and 47933591318): mutmut runs a test against a function's mutants only when the stats pass saw the test reach the
  function in-process, so a kill that happens only in a child process is never tried; and a child started with
  `LC_ALL=C` has an ASCII filesystem encoding on Linux, so the `ǁ` in a method mutant's name comes out of `os.environ`
  as surrogates and the trampoline runs the original (the two `x_` clock mutants died, the `xǁ…ǁ` one did not).

## Owed: a gap without a test yet

- `ledger.x_create__mutmut_3`: `id(rec)` → `id(None)` in the genesis temp-file name (`ledger.py`, `create`). Equivalent
  in single-threaded use (the pid separates processes, and the temp file is unlinked in `finally`), but two threads of
  one process creating the same journal at once would share a temp name under the mutant: the loser's `finally`
  removes the winner's temp file and both fail, where the original lets one succeed. A deterministic test for that
  race is not obvious; until one exists this mutant is a gap, not an equivalent.

## Survivors by id (runs 47611052847, 47918573899, 47924521903: 37; 29 equivalent, 7 killed, 1 owed)

With the tests above, run 47936355979 (this PR's head) reports 1741 killed of 1771 and exactly the 30 survivors marked
equivalent or owed below.

- clock (6): `x_load_macro_csv__mutmut_1/3` (newline), `x_load_macro_csv__mutmut_7` (`UTF-8`);
  `x_load_macro_csv__mutmut_2/4` and `x_to_utc_iso__mutmut_1` killed.
- ids (15): `x__diff__mutmut_27/30/31` (`strict`), `x__diff__mutmut_45` (type test), `x_canonical_json__mutmut_4/5`
  (falsy `None`), `x_canonical_json__mutmut_10/20` (`allow_nan` after `_norm`), `x_compare_terms__mutmut_4` (`None` root
  path), `x_intent_id_for__mutmut_9/11/14` (every default fails `ENGINE_RE`); `x__diff__mutmut_23/48/54` killed.
- kill (7): `xǁKillFilesǁ__init____mutmut_26` (`re.ASCII`), `xǁKillFilesǁ_read_one__mutmut_7/9` and
  `xǁKillFilesǁ_write__mutmut_4/6/10` (encoding, ASCII by contract), `xǁKillFilesǁread__mutmut_2` (`None` for `False`).
- ledger (6): `x__last_line__mutmut_12` (`>=`), `x__record__mutmut_12`, `x_append__mutmut_35`,
  `x_create__mutmut_32` (`UTF-8`), `x_verify_chain__mutmut_19` (`""` for `None`); `x_create__mutmut_3` owed.
- safety (3): `x_arming_violations__mutmut_18` (one `Environment` member; killed since 0.4.0),
  `xǁAccountPolicyǁfrom_file__mutmut_5` (`UTF-8`); `xǁAccountPolicyǁfrom_file__mutmut_3` killed.

Core 0.4.0 (D-032, #16), before `config.py` and `sanitise.py` were mutated: run 50432364177 on `18b7fdc`, 1777 killed
of 1806 and 29 survivors, the ones above less `x_arming_violations__mutmut_18`.

## Core 0.4.0: `config.py` and `sanitise.py` mutated too

From 0.4.0 `paths_to_mutate` also holds `config.py` and `sanitise.py` (the review of #16). That adds 773 mutants and
about a minute to the job (2 min 38 s against 1 min 28 s). Run 50440436175 on `f5f0e7a`: 2287 caught of
2579 (88.7 %), floor 80 %; the 29 above are unchanged.

Code new in 0.4.0, every non-killed mutant checked by hand (generated with mutmut's own `create_mutants_for_file` and
compared with the original):

- `safety.xǁAccountPolicyǁfrom_file__mutmut_8`, `config.x__broker_file__mutmut_8`: `"utf-8"` → `"UTF-8"` (the same
  codec, as in the table).
- `config.x_read_broker_keys__mutmut_29`: `and` → `or` in the `assert` that narrows the key pair's type for mypy; the
  `all(isinstance(v, str) ...)` check above has already refused the pair unless both are strings.
- `sanitise.x__in_family__mutmut_19`: `rstrip(".")` → `rstrip("XX.XX")`; the token is made only of `a`-`z`, `_` and
  `.`, so the extra `X` changes nothing.
- `sanitise.x__in_family__mutmut_8` (`a -= 1` → `a = 1`) loops for ever on a family not at the start: a timeout,
  which the gate counts as caught.
- `sanitise.x__host__mutmut_18` (`":."` → `"XX:.XX"`) was equivalent (the host pattern is case-insensitive, so a
  letter is never the character after a match); the check is now a tuple, `(":", ".")`, whose mutants the tests kill.

Owed: code from before 0.4.0, mutated for the first time, not yet reviewed one by one. These are neither claimed
equivalent nor gaps until each is checked; a test comes first, as above. By function, from run 50440436175:

- config: `FileSecrets.load` 54, `https_url` 22, `http_client` 12, `https_origin` 9, `quiet_http_logs` 6,
  `_is_empty` 3 (all "suspicious": mutmut flagged the test run, so they are a runner question first);
  `internal_proxy_url` 16, `read_secret` 8, `http_transport` 3, `internal_label` 3 (survived).
- sanitise: `_trade_pass` 37, `_pass` 12, `pct` 10, `_big` 6, `_sep_digits_text` 5, `_ticker_word` 5, `exc_name` 5,
  `r_multiple` 5, `scrub` 5, `_account_like` 2, `_caps` 2, `count` 2, `is_page_safe` 2 (survived); `word` 10, `day` 8,
  `hhmm` 7 ("no tests": no test reached them in mutmut's stats pass).
