# Security

This repository is proprietary (see LICENSE). Its visibility is the owner's decision: it is temporarily public while the
desk is built, so nothing PRIVATE or RESTRICTED (host details, account facts, balances, key ids, course-derived text) may
be committed. It holds no credentials and must never hold one.

## Reporting

Report a suspected vulnerability or leak privately to the maintainers (`@Algorythmos-AI/maintainers`). Do not open a
public issue and do not put details in a commit message.

## Rules this code enforces

- Secrets are read only from files under `/run/secrets/` (compose file secrets). No environment variable or dotenv
  file is ever read for one, and no secret is printed, logged or returned except as a `SecretStr`.
- Account numbers come from the owner's config file, never from code. Tests use made-up numbers.
- Pages (Telegram, Pushover, healthchecks.io) go through a scrubber that removes symbols, prices, amounts, URLs and
  account-like tokens, because a page leaves our hosts: Telegram and Pushover keep it on their servers, show it on a
  locked phone, and give it to anyone who holds the bot token or the Pushover application token and user key. Those
  secrets only ever enter a request at the transport (Telegram's token in the path, Pushover's pair in a form body
  rebuilt at the wire), never a logged URL, an exception, a `repr` or a spool file.
- HTTP clients refuse redirects and plain `http`.
- gitleaks runs in pre-commit; CI scans the image with Trivy and writes an SBOM.

## If a key is exposed

Only the owner holds and rotates keys. Tell the owner at once; they revoke the key at the broker and replace the
secret file. No agent or script handles the key.
