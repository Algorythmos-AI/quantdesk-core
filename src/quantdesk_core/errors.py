"""The one base class for every refusal in this library.

A caller that catches `FailClosedError` must treat it as "do not trade": no entry is sent, and the reason is
journalled and paged. Every error carries reason codes (`[A-Z0-9_]{2,32}`) and never an account number, a key, a
price or a symbol, so its text is safe in a structured log line.
"""

from __future__ import annotations


class FailClosedError(RuntimeError):
    """A check could not prove it is safe to go on. `codes` says why, in fixed words."""

    def __init__(self, codes: list[str] | tuple[str, ...] | str, detail: str = "") -> None:
        self.codes: tuple[str, ...] = (codes,) if isinstance(codes, str) else tuple(codes)
        self.detail = detail
        super().__init__(", ".join(self.codes) + (f": {detail}" if detail else ""))
