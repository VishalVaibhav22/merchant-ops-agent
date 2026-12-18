"""The agent's tools: plain, deterministic Python functions over the CSV data.

Every function returns JSON-serialisable dicts/lists (dates as ISO strings) so the
same code can be handed to Gemini as a tool, called by the no-LLM fallback, the API,
the tests and the eval without any adapters.

Tools return {"error": ...} instead of raising for bad input: when the LLM passes a
wrong ID, it should see the problem and recover, not crash the whole run.

Note: no `from __future__ import annotations` here. The Gemini SDK builds tool
schemas from the real type hints and docstrings, so they must stay concrete.
"""

import csv
import os
import re
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MAX_DISCOUNT_PCT = 90
# The only two discount formats the (made-up) campaign policy accepts.
PCT_RE = re.compile(r"^(\d{1,3})% off$")
FLAT_RE = re.compile(r"^Flat Rs (\d+) off$")


# ---------- data access ----------

def _data_dir() -> Path:
    # Read at call time (not import time) so tests can point tools at a temp dataset.
    return Path(os.environ.get("DATA_DIR", ROOT / "data"))


def _read_csv(name: str) -> list[dict]:
    path = _data_dir() / name
    if not path.exists():
        raise FileNotFoundError(f"{path} not found. Run: python data/generate_data.py")
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _merchants() -> dict[str, dict]:
    return {row["merchant_id"]: row for row in _read_csv("merchants.csv")}


def _orders_by_merchant() -> dict[str, dict[date, tuple[int, float]]]:
    out: dict[str, dict[date, tuple[int, float]]] = {}
    for row in _read_csv("orders.csv"):
        day = date.fromisoformat(row["date"])
        out.setdefault(row["merchant_id"], {})[day] = (int(row["orders"]), float(row["revenue"]))
    return out


def _campaigns() -> dict[str, dict]:
    return {row["campaign_id"]: row for row in _read_csv("campaigns.csv")}


def data_as_of() -> date:
    """Latest day in orders.csv. Reports and campaign checks are relative to this
    date (not the wall clock) so results stay reproducible on synthetic data."""
    return max(date.fromisoformat(row["date"]) for row in _read_csv("orders.csv"))


def _summarise(merchant: dict, daily: dict[date, tuple[int, float]], as_of: date, days: int) -> dict:
    cur_start = as_of - timedelta(days=days - 1)
    prev_end = cur_start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=days - 1)

    def window(start: date, end: date) -> tuple[int, float]:
        rows = [v for d, v in daily.items() if start <= d <= end]
        return sum(r[0] for r in rows), round(sum(r[1] for r in rows), 2)

    cur_orders, cur_rev = window(cur_start, as_of)
    prev_orders, prev_rev = window(prev_start, prev_end)
    pct = round((cur_orders - prev_orders) / prev_orders * 100, 1) if prev_orders else None
    return {
        "merchant_id": merchant["merchant_id"],
        "name": merchant["name"],
        "city": merchant["city"],
        "category": merchant["category"],
        "days": days,
        "current_period": f"{cur_start.isoformat()} to {as_of.isoformat()}",
        "previous_period": f"{prev_start.isoformat()} to {prev_end.isoformat()}",
        "current_orders": cur_orders,
        "previous_orders": prev_orders,
        "orders_pct_change": pct,
        "current_revenue": cur_rev,
        "previous_revenue": prev_rev,
    }


# ---------- tools ----------

def get_sales_summary(merchant_id: str, days: int = 7) -> dict:
    """Get a merchant's order and revenue totals for the last `days` days and the
    % change in orders versus the `days` days before that.

    Args:
        merchant_id: Merchant ID such as "M004".
        days: Length of each comparison window in days (1-30). Default 7.
    """
    days = int(days)  # LLMs sometimes send 7.0
    if not 1 <= days <= 30:
        return {"error": "days must be between 1 and 30"}
    merchants = _merchants()
    if merchant_id not in merchants:
        return {"error": f"unknown merchant_id {merchant_id!r}"}
    daily = _orders_by_merchant().get(merchant_id, {})
    return _summarise(merchants[merchant_id], daily, data_as_of(), days)


def find_declining_merchants(threshold_pct: float = 20.0, days: int = 7) -> list[dict]:
    """Find merchants whose orders in the last `days` days dropped by at least
    `threshold_pct` percent versus the previous `days` days. Sorted worst first.

    Args:
        threshold_pct: Minimum drop in percent, as a positive number (20 = a 20% drop).
        days: Length of each comparison window in days. Default 7.
    """
    days = int(days)
    threshold = abs(float(threshold_pct))
    merchants = _merchants()
    orders = _orders_by_merchant()
    as_of = data_as_of()
    results = []
    for mid, merchant in merchants.items():
        s = _summarise(merchant, orders.get(mid, {}), as_of, days)
        if s["orders_pct_change"] is not None and s["orders_pct_change"] <= -threshold:
            results.append(s)
    return sorted(results, key=lambda s: s["orders_pct_change"])


def list_campaigns() -> list[dict]:
    """List all campaigns (campaign_id, merchant_id, title) so each can be checked."""
    return [
        {"campaign_id": c["campaign_id"], "merchant_id": c["merchant_id"], "title": c["title"]}
        for c in _campaigns().values()
    ]


def check_campaign(campaign_id: str) -> dict:
    """Run rule-based QC on one campaign and return its rule violations
    (empty list = passed). Rules: unknown merchant, missing/invalid dates,
    expired, end before start, discount over 90%, wrong discount/price format.

    Args:
        campaign_id: Campaign ID such as "C013".
    """
    campaign = _campaigns().get(campaign_id)
    if campaign is None:
        return {"error": f"unknown campaign_id {campaign_id!r}"}

    as_of = data_as_of()
    violations: list[dict] = []

    def flag(code: str, message: str) -> None:
        violations.append({"code": code, "message": message})

    if campaign["merchant_id"] not in _merchants():
        flag("UNKNOWN_MERCHANT", f"merchant {campaign['merchant_id']} does not exist")

    start = end = None
    try:
        start = date.fromisoformat(campaign["start_date"])
    except ValueError:
        flag("INVALID_DATE", f"start_date {campaign['start_date']!r} is not YYYY-MM-DD")
    if not campaign["end_date"].strip():
        flag("MISSING_END_DATE", "end_date is empty, so the campaign would never stop")
    else:
        try:
            end = date.fromisoformat(campaign["end_date"])
        except ValueError:
            flag("INVALID_DATE", f"end_date {campaign['end_date']!r} is not YYYY-MM-DD")

    if end and end < as_of:
        flag("EXPIRED", f"ended {end.isoformat()}, before {as_of.isoformat()}")
    if start and end and end < start:
        flag("END_BEFORE_START", f"end_date {end.isoformat()} is before start_date {start.isoformat()}")

    text = campaign["discount_text"].strip()
    pct_match = PCT_RE.match(text)
    if pct_match:
        if int(pct_match.group(1)) > MAX_DISCOUNT_PCT:
            flag("DISCOUNT_OVER_90", f"{text!r} exceeds the {MAX_DISCOUNT_PCT}% cap")
    elif not FLAT_RE.match(text):
        flag("BAD_PRICE_FORMAT", f"{text!r} must look like '20% off' or 'Flat Rs 100 off'")

    return {
        "campaign_id": campaign_id,
        "merchant_id": campaign["merchant_id"],
        "title": campaign["title"],
        "passed": not violations,
        "violations": violations,
    }


def draft_followup(merchant_id: str) -> dict:
    """Draft a short follow-up message to a merchant based on their last 7 days of
    orders and any campaign problems. The draft is NEVER sent: it is returned with
    status PENDING HUMAN APPROVAL for a person to review.

    Args:
        merchant_id: Merchant ID such as "M004".
    """
    summary = get_sales_summary(merchant_id, 7)
    if "error" in summary:
        return summary

    # Mention campaign problems because they are a likely, fixable cause of a drop.
    own_campaigns = [c for c in _campaigns().values() if c["merchant_id"] == merchant_id]
    campaign_notes = []
    for c in own_campaigns:
        result = check_campaign(c["campaign_id"])
        if result.get("violations"):
            reasons = "; ".join(v["message"] for v in result["violations"])
            campaign_notes.append(f'Your campaign "{c["title"]}" needs attention ({reasons}).')

    pct = summary["orders_pct_change"]
    if pct is not None and pct < 0:
        opener = (f"Your orders over the last 7 days were {summary['current_orders']}, "
                  f"down {abs(pct)}% from {summary['previous_orders']} the week before.")
    else:
        opener = f"Your orders over the last 7 days were {summary['current_orders']}."
    if campaign_notes:
        campaign_line = " ".join(campaign_notes)
    elif own_campaigns:
        campaign_line = ""  # campaigns exist and pass QC: nothing to flag
    else:
        campaign_line = "You don't have a campaign set up right now."

    message = (
        f"Hi {summary['name']} team,\n\n"
        f"{opener} {campaign_line}".rstrip() + "\n\n"
        "Could we set up a quick 10-minute call this week to look at what changed "
        "and whether a short promotion could help? Reply with a time that suits you.\n\n"
        "Thanks,\nMerchant Success Team"
    )
    return {
        "merchant_id": merchant_id,
        "merchant_name": summary["name"],
        "status": "PENDING HUMAN APPROVAL",
        "message": message,
    }
