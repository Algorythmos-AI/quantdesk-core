"""`python -m quantdesk_core`: check the installed contracts against their lock and print the bundle digest.

Exit 0 and one JSON line when they match; exit 1 with the reason codes when they do not. The image's HEALTHCHECK.
"""

from __future__ import annotations

import json
import sys

from quantdesk_core import __version__
from quantdesk_core.contracts import ContractError, assert_lock


def main() -> int:
    try:
        digest = assert_lock()
    except ContractError as e:
        print(json.dumps({"event": "contracts_check", "ok": False, "codes": list(e.codes)}), file=sys.stderr)
        return 1
    print(json.dumps({"event": "contracts_check", "ok": True, "version": __version__, "contracts_sha256": digest}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
