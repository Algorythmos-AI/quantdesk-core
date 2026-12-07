# Equivalent mutants

Mutants that `mutmut` reports as surviving but that change no observable behaviour. They are listed here, by cause,
instead of being silenced in the source: no `# pragma: no mutate`, no module left out of `paths_to_mutate`, and the
gate in `scripts/mutation_gate.py` is unchanged. Each one was checked by hand against the source and by running the
module's tests with that single mutant switched on (mutmut's own trampoline, `MUTANT_UNDER_TEST=<id>`). A mutant
that a later run kills simply leaves this list; a new survivor is a test to write first, and only then an entry here.

Baseline: run 47608181679 on `acfac4f` (#4, the first run whose mutants tree was importable) left 619 survivors of
1 771 (65 %). #5 brought that to 37 (run 47611052847), the same 37 ids on every run since (47918573899 on
`integration`, 47924521903 on #9). One of the 37, `clock.x_to_utc_iso__mutmut_1`, was a real gap: `astimezone(None)`
converts to the host's zone, and the runner and the image are in UTC, so no test could tell it from `astimezone(UTC)`.
`test_storage_form_stays_utc_when_the_host_zone_is_not` (unit/test_clock.py) moves the host zone and kills it. The
36 below are what is left.

| Cause | Where (mutants per function) | Count |
|---|---|---|
| Text-encoding spellings: `"utf-8"` → `"UTF-8"` is the same codec (names are case-insensitive aliases); `None` or dropped means the interpreter's locale encoding, which is UTF-8 on the runner and in the image (Python coerces a C locale to UTF-8 and the images set `LANG=C.UTF-8`), so the files are read and written the same. A deliberately non-UTF-8 host locale would make the `None`/dropped forms differ; no test can set one without changing the interpreter's own locale | `clock.py` `load_macro_csv` 3 (`encoding` `UTF-8`, `None`, dropped); `kill.py` `_read_one` 2, `_write` 3; `ledger.py` `_record` 1, `append` 1, `create` 1 (all `UTF-8` on `encode`/`decode`); `safety.py` `AccountPolicy.from_file` 2 | 13 |
| Dead or unreachable code: no input reaches the mutated expression | `ids.py` `_diff` 3 (`path or "$"`: the only caller, `compare_terms`, passes two dicts from `_norm(intent_terms(...))`, so the top level always takes the dict branch and every leaf has a path); `canonical_json` 2 (`allow_nan`: `_norm` has already raised `ID_NOT_CANONICAL` on any non-finite float) | 5 |
| The same result by another route: a guard the line before already made, or every alternative failing the same check | `ids.py` `_diff` 3 (`zip(..., strict=...)`: the lengths were compared on the line before), `_diff` 1 (`and` → `or` in the type test: after `_norm` the values are `None`, bool, str, int, float, dict or list, and a number never equals a non-number, so both arms append the same path); `intent_id_for` 3 (a missing `engine` defaults to `""`, `"None"` or `"XXXX"`, and each fails `ENGINE_RE` with the same `ID_BAD_ENGINE`); `ledger.py` `_last_line` 1 (`>` → `>=`: the loop breaks on `pos == 0` before the condition is tested again) | 8 |
| A value only tested for truth, where `None`, `""` and `False` agree | `ids.py` `canonical_json` 2 (`ensure_ascii=None`, `allow_nan=None` are falsy like `False`), `compare_terms` 1 (a `None` root path is falsy like `""` in `_diff`); `kill.py` `read` 1 (`folder_ok = None`); `ledger.py` `verify_chain` 1 (`r = ""` is not a dict either) | 5 |
| A flag or argument with no effect on the inputs this code can see | `kill.py` `KillFiles.__init__` 1 (`re.ASCII` dropped: the temp-name pattern has no `\w`, `\d`, `\s`, `\b` or case folding, and the engine names are `re.escape`d); `clock.py` `load_macro_csv` 2 (`newline=""` → `None` or dropped: every column is parsed as a date or time or matched against a fixed grammar or set, so an embedded line break fails the row either way, and the CSV module reads `\r\n` and `\n` endings alike); `ledger.py` `create` 1 (`id(rec)` → `id(None)` in the genesis temp name: the name is unlinked in `finally` and is no contract; the pid already separates processes, and a same-process race on one path ends in the same `LedgerWriteError` from `os.link`); `safety.py` `arming_violations` 1 (`or` → `and` between "not an Environment" and "not LIVE": `Environment` has one member, so the two conditions are the same; the clause guards a future member and `parse_environment` admits no other) | 5 |

Dead code found this way, left as it is (a change to `src/` is its own review): the `path or "$"` fallbacks in
`ids._diff` (the `_norm` ones are live) and `allow_nan=False` in `canonical_json` (a belt over `_norm`'s braces).

## Survivors by id (runs 47611052847, 47918573899, 47924521903; 37, of which 36 remain)

- clock (6): `x_load_macro_csv__mutmut_1/3` (newline), `x_load_macro_csv__mutmut_2/4/7` (encoding);
  `x_to_utc_iso__mutmut_1` killed by `test_storage_form_stays_utc_when_the_host_zone_is_not`.
- ids (15): `x__diff__mutmut_23/48/54` (`"$"` unreachable), `x__diff__mutmut_27/30/31` (`strict`),
  `x__diff__mutmut_45` (type test), `x_canonical_json__mutmut_4/5` (falsy `None`), `x_canonical_json__mutmut_10/20`
  (`allow_nan` after `_norm`), `x_compare_terms__mutmut_4` (`None` root path), `x_intent_id_for__mutmut_9/11/14`
  (every default fails `ENGINE_RE`).
- kill (7): `xǁKillFilesǁ__init____mutmut_26` (`re.ASCII`), `xǁKillFilesǁ_read_one__mutmut_7/9` and
  `xǁKillFilesǁ_write__mutmut_4/6/10` (encoding), `xǁKillFilesǁread__mutmut_2` (`None` for `False`).
- ledger (6): `x__last_line__mutmut_12` (`>=`), `x__record__mutmut_12`, `x_append__mutmut_35`,
  `x_create__mutmut_32` (`UTF-8`), `x_create__mutmut_3` (temp name), `x_verify_chain__mutmut_19` (`""` for `None`).
- safety (3): `x_arming_violations__mutmut_18` (one `Environment` member), `xǁAccountPolicyǁfrom_file__mutmut_3/5`
  (encoding).
