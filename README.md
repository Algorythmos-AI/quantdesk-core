# quantdesk-core

The shared safety library of QuantDesk, the owner's live-money trading platform on Alpaca. Every QuantDesk service
pins this package by commit (and, after the first release, by wheel hash). The safety code lives here once, so it
cannot drift between services.

| Module | What it does |
|---|---|
| `contracts/` | JSON Schemas (draft 2020-12, closed objects) for intents, order events, control records, snapshots, health and the routines' ingest documents, with `contracts.lock.json`. See `contracts/README.md`. |
| `quantdesk_core.safety` | `ArmingRecord`, `assert_armed` (expiry, environment, account), the fail-closed live flag (#715), `AccountPolicy` allow and deny lists from config, `DisarmReason`. |
| `quantdesk_core.ledger` | Hash-chained, fsynced JSONL journal; `create` starts one, and a missing or empty journal is a break; `verify_chain`, `anchor`, `verify_anchor`; `LedgerWriteError` (fail closed, H4). |
| `quantdesk_core.ids` | `canonical_json`, deterministic `intent_id`, client order ids, `compare_terms` for duplicates (H3). |
| `quantdesk_core.clock` | `ny_now`, an injected broker calendar with coverage and half days (no weekday fallback, M4), expiry days (H8), `SkewMonitor`, strict macro rows (#725). |
| `quantdesk_core.config` | `Environment` (only `live`), `base_url_for` (the one place for hosts, M1), secrets from `/run/secrets` files only. |
| `quantdesk_core.kill` | `KillState` 1/2/3, `KillFiles` with a root file for every engine (#709); unreadable is on; clearing needs a reason code. |
| `quantdesk_core.alerts`, `telegram`, `hc`, `sanitise` | Telegram pages (secret files `qd_telegram_bot_token`, `qd_telegram_chat_id`) and healthchecks.io pings; pages never carry a symbol, price or account number (#637). |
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
release artifacts. Consumers pin a commit (until the first release) or a wheel hash, vendor `contracts/` with its lock,
and fail CI on drift.

## What it never does

- It never talks to a broker, holds a key, places an order, or arms trading. Those belong to quantdesk-execution and
  the owner.
- It never reads a secret from an environment variable or a dotenv file, and never prints one.
- It never contains a paper profile, a simulator, a shadow mode, a dry-run flag or a fixture switch.
- It never falls back: a missing calendar, an unreadable kill file, a broken journal or an unknown live-flag value
  all mean "do not trade".
- It never puts a symbol, a price or an account number in a page.
