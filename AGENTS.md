# AGENTS.md: rules for automated contributors in quantdesk-core

This is the shared safety library of a live-money trading platform. A defect here reaches every service.

## Owner-only (D-030, D-032)

The owner alone:

- opens and funds the brokerage account;
- holds and enters keys;
- sets every dollar limit;
- arms trading sessions.

Agents never see a key, reach the host or the cloud project, arm trading, or place an order.

## Rules

1. **Real money, no dummies.** Nothing that ships may contain a shadow mode, simulator, fixture switch or dry-run
   flag. No setting, flag or default selects an environment: the owner's account policy may name `env: paper` for the
   one paper account he opened for QuantDesk (D-032); core derives from it only the trading hosts, the key-pair file
   names and the account-prefix direction, and no code in the order path branches on it (the page prefix, the api's
   `ENV_MISMATCH` check and the console's label may). Test doubles live only under `tests/`;
   `scripts/check_no_test_doubles.py` fails the build on any shipped file or folder named `*fake*`, `*stub*`,
   `*shadow*`, `*sim*` or `tests`.
2. **Keys and arming are the owner's.** No code, script or test reads, writes, prints or hard-codes a credential.
   Secrets come only from `/run/secrets/<name>` files (`quantdesk_core.config.FileSecrets`). No dotenv.
3. **Copy, never import, from `trading-lab-research`**, and only at the pinned commit via `git show`. Every ported
   file starts with `# Ported from trading-lab-research@<sha> <path>; changes: <one line>` (JSON files carry it in
   `$comment`). Nothing RESTRICTED is copied: no `research/specs/**`, no `knowledge/**`, no hypothesis or decision
   prose, no setup names, no headlines.
4. **D-016.** No `Co-Authored-By` trailer and no AI-tool mention anywhere: commits, PR text, code, docs.
   Author and committer: `skalaliya <skalaliya@gmail.com>`.
5. **Python 3.12, `mypy --strict`, ruff, pytest, hypothesis.** Hash-locked requirements (`make lock`). Tests run
   with the network blocked (`tests/conftest.py`).
6. **Branches.** Branch from `origin/integration`, open the PR into `integration`, only when `make ci` passes and
   your own review found nothing. The owner merges. Two independent reviews (one adversarial, live-money focused)
   for every change here. Release tags are cut on `integration`; `main` takes only a release PR from `integration`,
   merged by the owner with a merge commit, never squashed (none merged yet).
7. **Contracts are the source of truth.** A schema change updates `contracts/contracts.lock.json` in the same commit
   (`make contracts-write`); consumers fail CI on drift.
8. **Fail closed.** A check that cannot prove it is safe raises a `FailClosedError` with reason codes. Never add a
   fallback (a weekday calendar, a default account, an "assume on" flag).
9. **Every known failure gets a named test** (`test_h4_...`, `test_pr709_...`) that fails without the fix.
10. **Pages carry no symbol, price or account number.** Logs are structured JSON, one event per line, no secrets.
11. **Time.** Market logic in America/New_York via zoneinfo; storage in UTC ISO-8601 with an offset; never naive.
