# quantdesk-core

The shared safety library of QuantDesk, the owner's live-money trading platform on Alpaca. Every QuantDesk service
pins this package by the commit of a tag (`core.pin` or `CORE_SHA`) and vendors `contracts/` with its lock. The safety code lives here once, so it
cannot drift between services.

| Module | What it does |
|---|---|
| `contracts/` | JSON Schemas (draft 2020-12, closed objects) for intents, order events, control records, snapshots, readiness, the calendar, health and the routines' ingest documents, with `contracts.lock.json`. See `contracts/README.md`. |
| `quantdesk_core.safety` | `ArmingRecord`, `assert_armed` (expiry, environment, account), the fail-closed live flag (#715), `AccountPolicy` from the owner's file (its `env`, exactly one allowed account, a non-empty deny list; the account-prefix check follows the env, D-032), `DisarmReason`. |
| `quantdesk_core.ledger` | Hash-chained, fsynced JSONL journal; `create` starts one, and a missing or empty journal is a break; `verify_chain`, `anchor`, `verify_anchor`; `LedgerWriteError` (fail closed, H4). |
| `quantdesk_core.ids` | `canonical_json`, deterministic `intent_id`, client order ids, `compare_terms` for duplicates (H3). |
| `quantdesk_core.clock` | `ny_now`, an injected broker calendar with coverage and half days (no weekday fallback, M4), expiry days (H8), `SkewMonitor`, strict macro rows (#725). |
| `quantdesk_core.config` | `Environment` (`live`, or `paper` for the owner's own paper account, D-032; chosen only by the account policy), `base_url_for` (the one place for hosts, M1), `read_broker_keys` (the env's key pair present, every other pair absent), secrets from `/run/secrets` files only. |
| `quantdesk_core.kill` | `KillState` 1/2/3, `KillFiles` with a root file for every engine (#709); unreadable is on; clearing needs a reason code and names the kill that was seen (`look`), compared under the folder lock. |
| `quantdesk_core.alerts`, `telegram`, `pushover`, `hc`, `sanitise` | Pages on Telegram (every priority; required secret files `qd_telegram_bot_token`, `qd_telegram_chat_id`) and, for priorities 4 and 5, Pushover (decision D-031; optional secret files `qd_pushover_app_token`, `qd_pushover_user_key`, off when missing, malformed or holding the `__qd_absent__` marker), with a spool and dedupe latches per channel, a priority-5 page lost when no channel sent it within 60 s, and `probe()` for the 09:05 pager check; healthchecks.io pings. Pages never carry a symbol, price or account number (#637). |
| `quantdesk_core.publish` | HMAC-SHA256 signed POSTs to quantdesk-api, and `verify` for the receiver. |

## Run

```
make bootstrap   # installs requirements-dev.txt (hash-locked) into the shared venv ../.venv
make ci          # ruff, mypy --strict, pytest (network blocked), contracts lock, no-test-doubles check
make docker      # build the image (CI also scans it, writes an SBOM and checks it for test doubles)
make lock        # re-lock requirements*.txt with hashes after a dependency change
```

After changing a schema: `make contracts-write`, commit the lock in the same commit, and bump the schema's
`schema` const when the change is not backwards compatible.

## Deploy

Nothing deploys this repository on its own. CI publishes an image to `ghcr.io/algorythmos-ai/quantdesk-core` on
`integration` and `main` (digest in the job summary), and a tag `v*` builds the wheel and the contracts bundle as
release artifacts (Actions artifacts expire, so they are a record, not a distribution channel). Consumers pin the tag's
commit, vendor `contracts/` with its lock, and fail CI on drift. Tags: `v0.1.0` = `bf506f0`, `v0.2.0` = `91eab81`.
`0.3.0` (not tagged yet) changes `alerts` and adds `pushover`: Pushover beside Telegram, per-channel spool folders
(`spool/<channel>/`; 0.2.0's flat spool is read as Telegram's, or the relay's), per-channel latches, `flush()` returning
`Flushed` instead of a count, a relay 503 `PAGE_LOST` on a priority-5 page raising `PageLostError`, and `Alerts.check()`
renamed `Alerts.flush_and_check()` (it does network IO: a trading loop calls only `Pager`, whose `check()` touches
memory only). A 0.2.0 flat priority-5 spool file is put under the 60 s rule from its own `at`. The contract schemas are
unchanged.
`0.3.1` (not tagged yet) adds `owner` to `Alerts` (`from_secrets`, `for_relay`, `for_relay_from_secrets` too): a stable
role name (`^[a-z][a-z0-9-]{0,31}$`; anything else is a `ValueError`) for processes that share one alerts root. A
priority-5 marker records its role and a random id of the `Alerts` instance that raised it. That instance has first
claim and raises the page 60 s after it was raised; any other process (another role, a sibling or a restarted
successor) claims it only 60 s later still (120 s), leaving a tombstone from which the raising instance raises it
too. Unowned (0.3.0, a migrated 0.2.0 spool) and malformed markers are claimed by anyone at 60 s, unreadable ones at
once. Markers are written whole (temporary name, then rename). With an owner, `Pager.close` also counts a spooled
priority-5 page that is still unsent as lost, and `Alerts.flush_and_check(exiting=True)` does the same for a job
without a Pager. `owner=None` claims every marker at 60 s, as in 0.3.0.

## Branches and releases

`integration` is the default branch: branch from `origin/integration`, open the PR into `integration`, let the `ci`
checks pass, squash-merge. Release tags (`v*`) are cut on `integration`. `main` is the release branch: it takes only a
release PR from `integration`, merged by the owner with a merge commit, never squashed. The first release PR (#7,
2026-12-06) was merged as `069fdcf`. Nothing deploys this repository, so `main` changes nothing that runs: consumers pin a
commit (`CORE_SHA`), and quantdesk-infra's `qd-deploy-notify` compares the host against each deployed app's `:main` tag.

Mutation testing (`.github/workflows/mutation.yml`: Saturdays, on demand, and on every pull request that touches
the mutated modules, the tests or the mutation config) mutates the safety modules and fails
below an 80 % kill rate. The gate is `scripts/mutation_gate.py`: (killed + timeout) / (total - skipped), fail closed
on a run with unchecked mutants. Until 2026-12-06 the mutants tree was not importable, so no scheduled run had ever
reached the gate; the first real score was 65 % (#4), raised to 98 % by #5 (1734 of 1771, the same 37 survivors on
every run since). The survivors judged equivalent, by cause and by id, are in
[docs/mutation-equivalents.md](docs/mutation-equivalents.md); a new survivor is a test to write first.

## What it never does

- It never talks to a broker, holds a key, places an order, or arms trading. Those belong to quantdesk-execution and
  the owner.
- It never reads a secret from an environment variable or a dotenv file, and never prints one.
- It never contains a simulator, a shadow mode, a dry-run flag, a fixture switch, or any setting that
  selects an environment: only the owner's account policy names `live` or `paper` (D-032).
- It never falls back: a missing calendar, an unreadable kill file, a broken journal or an unknown live-flag value
  all mean "do not trade".
- It never puts a symbol, a price or an account number in a page.
