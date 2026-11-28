"""Shared test values. Every account number here is made up and shaped so it can never be a real one."""

from __future__ import annotations

import datetime as dt
from typing import Any

from quantdesk_core.clock import ET

FAKE_LIVE_ACCOUNT = "ZZ000111"  # not a broker format; used only as an allowlisted number
OTHER_ACCOUNT = "ZZ000222"
DENIED_ACCOUNT = "ZZ000999"
FAKE_PAPER_ACCOUNT = "PAZZ0001"

NOW = dt.datetime(2026, 12, 1, 10, 0, tzinfo=ET)


def arm_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "quantdesk/control@1",
        "type": "arm",
        "account_ref": "live-main",
        "env": "live",
        "budgets": [{"engine": "gap_hunter", "usd": 500}, {"engine": "options_clone", "usd": 300}],
        "per_trade_max_loss_usd": 25,
        "per_day_max_loss_usd": 75,
        "per_week_max_loss_usd": 150,
        "max_positions": 4,
        "max_gross_usd": 2000,
        "issued_at": "2026-12-01T09:00:00-05:00",
        "expires_at": "2026-12-01T16:00:00-05:00",
        "actor": "owner",
    }
    doc.update(over)
    return doc


def intent_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "quantdesk/intent@1",
        "intent_id": "qd-gap_hunter-20261201-0000000000000000",
        "engine": "gap_hunter",
        "account_ref": "live-main",
        "asset_class": "stock",
        "symbol": "ABCD",
        "occ": None,
        "side": "buy",
        "kind": "entry",
        "order": {"type": "limit", "limit_price": 10.25, "stop_price": None, "tif": "day", "ttl_s": 30},
        "qty": 10,
        "protection": {"stop_price": 9.8, "stop_limit_price": None},
        "risk": {"max_loss_usd": 4.5, "decision_price": 10.2, "decision_ts": "2026-12-01T14:31:00+00:00"},
        "reason_code": "GAP_BREAK",
        "created_at": "2026-12-01T14:31:01+00:00",
    }
    doc.update(over)
    return doc
