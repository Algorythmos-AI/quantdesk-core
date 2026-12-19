"""What a page (Telegram, Pushover, healthchecks.io) may carry, and the scrubber that enforces it (#637).

A page leaves our hosts: Telegram and Pushover keep every message on their servers, show it on a locked phone's
screen, and give it to anyone who holds the bot token or the application token and user key. So a page is built from fixed words in the code plus values that went through a
guard here (counts, closed-set words, reason codes, dates, times, R and %). `scrub` is the last line of defence and
removes anything that looks like:

  * an IPv4 literal (`10.0.0.1`), a URL, an e-mail address, a host path, or a host name without a scheme
    (`hc-ping.com/key`, `qd_api.internal`: any label but the last may hold `_`). The one exception
    is a data-family name in `DATA_FAMILIES` (`calendar.macro`), kept when it stands alone: exactly that text, lower
    case, with no path, port or further label on either side. It is a fixed word from a closed set, so it carries
    nothing but itself (before 0.4.0 it was scrubbed to `(host)` and a pipeline-check page said "(host): 1 failed");
  * a Telegram bot token (`<digits>:<secret>`);
  * a dollar amount, or a decimal number that is not an R multiple or a percentage (a price);
  * a price-like number in front of an R (`450R`, three or more integer digits; the R stays);
  * a strike: a number followed by C, P, call or put (`600C`, `600 call`);
  * a stock symbol (an upper-case word of 1 to 6 letters, a cashtag, a lower-case word of 1 to 5 letters stuck to
    `$ # / ( ) [ ]` or to a colon with no space after it) or an OCC option symbol;
  * an account number: any token of 6+ letters and digits with at least 4 digits, and any run of digits with
    separators (space, comma, dot, dash, slash) holding 7 or more digits (`123-456-789`). A plain YYYY-MM-DD date
    survives.

Trade-shaped text is stripped too (re-review R13): a quantity or price of 3 or more digits next to filled, sold,
bought, x, at, limit, stop, shares, call or put (`filled 450 x 10`); a number with thousands separators
(`1,234 shares`); a lower-case word of 2 to 5 letters next to filled, bought, sold, call, put, strike, stop or limit
(`aapl filled`, `spy puts`, `nvda: stop hit`), after "bought 25", or before an `0dte`; stop and target levels
(`sl 590 tp 620`); the number after a stripped symbol (`ES 6000`); a lower-case word followed by a 3+ digit number
(`aapl 410`); and digits after acct, account, ending, last or number (`acct ending 4321`). R multiples, percentages,
HH:MM times and ISO dates are kept. Over-stripping a fixed word is accepted: pages are built from guards first.

Reason codes survive because pages carry them in lower case (`code()`); upper-case words outside `ALLOWED_CAPS` are
treated as symbols. What is left is cut to the page character set and length.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from collections.abc import Collection
from decimal import Decimal
from typing import Final

TITLE_MAX: Final = 120
MESSAGE_MAX: Final = 1000
PAGE_CHARS: Final = re.compile(r"[A-Za-z0-9 .,:;()'+%/_>?*-]*")
ALLOWED_CAPS: Final = frozenset({"ET", "UTC", "NY", "OK", "QD", "API", "SLO", "HTTP", "SIP", "OPRA", "OTO", "PAPER"})

_URL: Final = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I)
_BOT_TOKEN: Final = re.compile(r"(?<![0-9])\d{3,}:[A-Za-z0-9_-]{20,}", re.ASCII)  # also "bot<token>", "x_<token>"
_EMAIL: Final = re.compile(r"\S+@\S+")
_PATH: Final = re.compile(r"(?<![\w.])/[\w.-]+(?:/[\w.-]+)+")
_MONEY: Final = re.compile(r"(?:US|AU|A)?\$\s?-?\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?\s?(?:USD|AUD|dollars?)\b", re.I)
_CASHTAG: Final = re.compile(r"\$[A-Za-z][A-Za-z.]{0,9}")
_OCC: Final = re.compile(r"\b[A-Z]{1,6}\s?\d{6}[CP]\d{8}\b")
_ALNUM: Final = re.compile(r"[A-Za-z0-9]{6,}")
_SEP_DIGITS: Final = re.compile(r"(?<![\w.])\d[\d ,.\-/]*\d(?![\w])", re.ASCII)
_ISO_DATE: Final = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_STRIKE: Final = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?\s?(?:[CcPp]|calls?|puts?)\b", re.ASCII)
_BIG_R: Final = re.compile(r"(?<![\w.])[-+]?\d{3,}(?:\.\d+)?(?=R\b)", re.ASCII)
_HOST: Final = re.compile(
    r"\b(?:[a-z0-9_-]+\.)+[a-z]{2,}\b(?:/\S*)?", re.I | re.ASCII
)  # `_` in a label: qd_api.internal
# Not followed by a word character or by "." and one (`10.0.0.1.internal` is a host name and goes to _HOST whole); a
# full stop that ends a sentence is allowed.
_IPV4: Final = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?!\w|\.\w)", re.ASCII)
_LOWER_TICKER: Final = re.compile(r"(?<=[$#/(\[])[a-z]{1,5}\b|\b[a-z]{1,5}(?=[/)\]]|:\S)", re.ASCII)
_MARKERS: Final = frozenset({"n", "id", "sym", "usd", "url", "addr", "path", "host"})
# The data families a pipeline check names in a page (options-clone `pipeline_check.FAMILIES`). Closed: a new family is
# added here, in a core release, before an engine pages it; until then it reads "(host)", never anything else.
DATA_FAMILIES: Final = frozenset(
    {
        "data.reachable",
        "data.snapshot",
        "options.present",
        "options.session",
        "options.built_from",
        "options.tape",
        "options.close",
        "options.levels",
        "options.listing",
        "focus.present",
        "focus.premarket",
        "focus.tradeable",
        "focus.earnings",
        "radar.present",
        "radar.date",
        "radar.fresh",
        "radar.close",
        "radar.premarket",
        "calendar.macro",
        "calendar.earnings",
        "calendar.sessions",
    }
)
_GLUE: Final = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-./@:")
_TRADE: Final = r"(?:filled|fills?|bought|buy|sold|sell|calls?|puts?|strike|stop|limit|shares?|x|at|px|tp|sl)"
_TRADE_WORDS: Final = frozenset(
    [
        "filled",
        "fill",
        "fills",
        "bought",
        "buy",
        "sold",
        "sell",
        "call",
        "calls",
        "put",
        "puts",
        "strike",
        "stop",
        "limit",
        "share",
        "shares",
        "x",
        "at",
        "px",
        "tp",
        "sl",
    ]
)
_STOPWORDS: Final = frozenset(
    [
        "a",
        "an",
        "as",
        "at",
        "be",
        "by",
        "do",
        "if",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "to",
        "up",
        "us",
        "we",
        "and",
        "are",
        "but",
        "can",
        "day",
        "for",
        "had",
        "has",
        "its",
        "new",
        "not",
        "now",
        "off",
        "old",
        "one",
        "per",
        "run",
        "set",
        "the",
        "two",
        "via",
        "was",
        "all",
        "any",
        "due",
        "ran",
        "hit",
        "back",
        "down",
        "from",
        "with",
        "then",
        "than",
        "over",
        "each",
        "none",
        "open",
        "close",
        "after",
        "since",
        "until",
        "under",
        "early",
        "late",
        "next",
        "last",
        "entry",
        "jobs",
        "left",
        "more",
        "less",
        "only",
        "same",
        "some",
        "time",
        "once",
        "when",
        "while",
        "ok",
        "no",
        "yes",
    ]
)
_NUM: Final = r"(?<![\w:.\-])\d[\d,]*(?:\.\d+)?(?![\w:\-%]|\.\d)"
_NUM_AFTER_TRADE: Final = re.compile(rf"\b(filled|fills?|sold|bought|buy|sell|x|at|px)(\s+)({_NUM})", re.I | re.ASCII)
_NUM_BEFORE_TRADE: Final = re.compile(
    rf"({_NUM})(?=\s+(?:x|limit|stop|shares?|calls?|puts?|strike)\b)", re.I | re.ASCII
)
_THOUSANDS: Final = re.compile(r"(?<![\w.])\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\w%])", re.ASCII)
_LEVELS: Final = re.compile(rf"\b(sl|tp|target|tgt)(\s*:?\s*)({_NUM})", re.I | re.ASCII)
_ACCT_DIGITS: Final = re.compile(r"\b(acct|account|ending|last|number|no)(\s*[:#]?\s*)\d{2,}\b", re.I | re.ASCII)
_SYM_NUM: Final = re.compile(rf"\(sym\)(\s*[:@]?\s*){_NUM}", re.ASCII)
_WORD_BEFORE_TRADE: Final = re.compile(
    r"\b([a-z]{2,5})(?=:?\s+(?:filled|fills?|bought|sold|calls?|puts?|strike|stop|limit)\b)", re.ASCII
)
_WORD_AFTER_TRADE: Final = re.compile(r"\b(filled|bought|sold|calls|puts|strike)( )([a-z]{2,5})\b", re.ASCII)
_WORD_AFTER_FILL: Final = re.compile(r"\b(bought|sold|filled|buy|sell)(\s+\d[\d,]*\s+)([a-z]{2,5})\b", re.ASCII)
_WORD_BEFORE_N: Final = re.compile(r"\b([a-z]{2,5})(?=\s+\(n\))", re.ASCII)  # "spy (n)" after a strike was cut
_WORD_BEFORE_DTE: Final = re.compile(r"\b([a-z]{2,5})(?=\s+\d+dte\b)", re.ASCII)
_WORD_THEN_BIG: Final = re.compile(r"\b([a-z]{2,5})(\s+)((?<![\w:.\-])\d{3,}(?:\.\d+)?(?![\w:\-%]|\.\d))", re.ASCII)
_DECIMAL: Final = re.compile(r"(?<![\w.])[-+]?(?>\d[\d,]*\.\d+)(?!\.\d|\d|R(?![A-Za-z0-9])|%)")
_PRICE_WORD: Final = re.compile(r"(?:@|\bat|\bpx|\bprice|\blimit|\bstop)\s*[-+]?(?>\d[\d,]*(?:\.\d+)?)(?![:\d])", re.I)
_CAPS: Final = re.compile(r"\b[A-Z]{1,6}(?:\.[A-Z])?\b")
_SPACES: Final = re.compile(r"\s+")
_NOT_PAGE: Final = re.compile(r"[^A-Za-z0-9 .,:;()'+%/_>?*-]")


def _account_like(m: re.Match[str]) -> str:
    tok = m.group(0)
    return "(id)" if sum(c.isdigit() for c in tok) >= 4 else tok


def _caps(m: re.Match[str]) -> str:
    if m.group(0) == "R" and m.start() > 0 and m.string[m.start() - 1] == ")":
        return "R"  # the R kept after a stripped price-like prefix: "(n)R"
    return m.group(0) if m.group(0) in ALLOWED_CAPS else "(sym)"


def _sep_digits_text(tok: str) -> str:
    if _ISO_DATE.fullmatch(tok) or sum(c.isdigit() for c in tok) < 7:
        return tok
    if _ISO_DATE.match(tok) and tok[10:11] == " ":  # a date, then what follows it ("2026-12-01 09:30")
        return tok[:11] + _sep_digits_text(tok[11:])
    return "(id)"


def _sep_digits(m: re.Match[str]) -> str:
    return _sep_digits_text(m.group(0))


def _host(m: re.Match[str]) -> str:
    """`(host)`, unless the match is exactly a data family standing alone: nothing glued before it, and after it only
    the end, a space, or a punctuation mark that is not part of a host (a colon or a full stop only when a space or the
    end follows)."""
    t, a, b = m.string, m.start(), m.end()
    before = t[a - 1 : a]
    after = t[b : b + 1]
    if (
        m.group(0) in DATA_FAMILIES
        and before not in _GLUE
        and (after not in _GLUE or (after in (":", ".") and t[b + 1 : b + 2] in ("", " ")))
    ):
        return m.group(0)
    return "(host)"


_FAMILY_CHARS: Final = frozenset("abcdefghijklmnopqrstuvwxyz_.")


def _in_family(m: re.Match[str]) -> bool:
    """True when the match is a part of a data-family name standing in the text (`macro` in `(calendar.macro)`)."""
    t, a, b = m.string, m.start(), m.end()
    while a > 0 and t[a - 1] in _FAMILY_CHARS:
        a -= 1
    while b < len(t) and t[b] in _FAMILY_CHARS:
        b += 1
    return t[a:b].rstrip(".") in DATA_FAMILIES


def _lower_ticker(m: re.Match[str]) -> str:
    return m.group(0) if m.group(0) in _MARKERS or _in_family(m) else "(sym)"


def _ticker_word(w: str) -> str:
    """A lower-case word that sits where a ticker would: `(sym)`, unless it is a common word, a trade word or a
    marker."""
    return w if w in _STOPWORDS or w in _TRADE_WORDS or w in _MARKERS else "(sym)"


def _big(num: str) -> bool:
    return sum(c.isdigit() for c in num.split(".", maxsplit=1)[0]) >= 3


def _trade_pass(t: str) -> str:
    t = _THOUSANDS.sub("(n)", t)
    t = _ACCT_DIGITS.sub(lambda m: f"{m.group(1)}{m.group(2)}(id)", t)
    t = _LEVELS.sub(lambda m: f"{m.group(1)}{m.group(2)}(n)", t)
    t = _NUM_AFTER_TRADE.sub(lambda m: m.group(0) if not _big(m.group(3)) else f"{m.group(1)}{m.group(2)}(n)", t)
    t = _NUM_BEFORE_TRADE.sub(lambda m: "(n)" if _big(m.group(1)) else m.group(1), t)
    t = _SYM_NUM.sub(lambda m: f"(sym){m.group(1)}(n)", t)
    t = _WORD_AFTER_FILL.sub(lambda m: f"{m.group(1)}{m.group(2)}{_ticker_word(m.group(3))}", t)
    t = _WORD_BEFORE_TRADE.sub(lambda m: _ticker_word(m.group(1)), t)
    t = _WORD_AFTER_TRADE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_ticker_word(m.group(3))}", t)
    t = _WORD_BEFORE_DTE.sub(lambda m: _ticker_word(m.group(1)), t)
    t = _WORD_BEFORE_N.sub(lambda m: _ticker_word(m.group(1)), t)
    return _WORD_THEN_BIG.sub(lambda m: f"{_ticker_word(m.group(1))}{m.group(2)}(n)", t)


def _pass(t: str) -> str:
    t = _URL.sub("(url)", t)
    t = _BOT_TOKEN.sub("(id)", t)
    t = _EMAIL.sub("(addr)", t)
    t = _PATH.sub("(path)", t)
    t = _IPV4.sub("(host)", t)
    t = _HOST.sub(_host, t)
    t = _MONEY.sub("(usd)", t)
    t = _CASHTAG.sub("(sym)", t)
    t = _OCC.sub("(sym)", t)
    t = _ALNUM.sub(_account_like, t)
    t = _SEP_DIGITS.sub(_sep_digits, t)
    t = _STRIKE.sub("(n)", t)
    t = _BIG_R.sub("(n)", t)
    t = _PRICE_WORD.sub("(n)", t)
    t = _DECIMAL.sub("(n)", t)
    t = _CAPS.sub(_caps, t)
    t = _LOWER_TICKER.sub(_lower_ticker, t)
    t = _trade_pass(t)
    t = _NOT_PAGE.sub(" ", t)
    return _SPACES.sub(" ", t).strip()


def scrub(text: object) -> str:
    """`text` with every URL, amount, price, symbol and account-like token removed, cut to the page characters.

    Non-ASCII characters become spaces first (so no Unicode letter can hide a symbol from a word boundary), and the
    passes repeat until nothing changes, so the result is a fixed point: `scrub(scrub(x)) == scrub(x)`."""
    if not isinstance(text, str):
        return ""
    t = "".join(c if c.isascii() else " " for c in text)
    for _ in range(8):
        nxt = _pass(t)
        if nxt == t:
            return t
        t = nxt
    return ""  # does not settle: send nothing rather than something unchecked


def render(title: str, message: str) -> tuple[str, str]:
    """What is actually sent for a title and a message."""
    return scrub(title)[:TITLE_MAX], scrub(message)[:MESSAGE_MAX]


def is_page_safe(text: object) -> bool:
    return isinstance(text, str) and scrub(text) == text and bool(PAGE_CHARS.fullmatch(text))


# ---- guards: the only way a value that is not a fixed word gets into a page --------------------------------------
_COUNT_MAX: Final = 100_000
_CODE: Final = re.compile(r"[A-Z0-9_]{2,32}")
_IDENT: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,60}")
_DAY: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
_HHMM: Final = re.compile(r"\d{2}:\d{2}")


def count(x: object) -> str:
    """A whole number below 100000 (a count, an exit code), or "?". Larger numbers read like account ids."""
    if isinstance(x, bool) or not isinstance(x, int) or abs(x) >= _COUNT_MAX:
        return "?"
    return str(x)


def word(x: object, allowed: Collection[str], other: str = "other") -> str:
    """`x` when it is one of the closed set `allowed`, else `other`."""
    return x if type(x) is str and x in allowed and is_page_safe(x) else other


def code(x: object) -> str:
    """A reason code (`JOURNAL_FAILURE`) in page form (`journal_failure`), or "unknown"."""
    return x.lower() if type(x) is str and _CODE.fullmatch(x) else "unknown"


def day(x: object) -> str:
    if isinstance(x, dt.datetime):
        return x.date().isoformat()
    if isinstance(x, dt.date):
        return x.isoformat()
    return x if type(x) is str and _DAY.fullmatch(x) else "unknown date"


def hhmm(x: object) -> str:
    if isinstance(x, dt.datetime | dt.time):
        return f"{x.hour:02d}:{x.minute:02d}"
    return x if type(x) is str and _HHMM.fullmatch(x) else "?"


def exc_name(e: object) -> str:
    """An exception's class name, never its text (which can hold a path, a URL or a remote's answer)."""
    name = type(e).__name__ if isinstance(e, BaseException) else ""
    return name if _IDENT.fullmatch(name) else "an error"


def r_multiple(x: object) -> str:
    """An R multiple, `+1.25R`. Never a price or an amount."""
    if isinstance(x, bool) or not isinstance(x, int | float | Decimal):
        return "?"
    f = float(x)
    if not math.isfinite(f) or abs(f) >= 100:
        return "?"
    out = f"{f:+.2f}"
    return ("+0.00" if out in ("-0.00", "+0.00") else out) + "R"


def pct(x: object) -> str:
    """A fraction as a whole percentage, `-3%`."""
    if isinstance(x, bool) or not isinstance(x, int | float | Decimal):
        return "?"
    f = float(x)
    if not math.isfinite(f) or abs(f) >= 100:
        return "?"
    out = f"{f:+.0%}"
    return "+0%" if out in ("-0%", "+0%") else out
