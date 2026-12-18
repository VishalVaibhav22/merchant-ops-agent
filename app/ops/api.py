"""Mock backend for the ops assistant: one endpoint per agent tool.

Design choices:
- Business errors (unknown ID, bad date, not eligible) return HTTP 200 with
  {"ok": false, ...}. The n8n agent then reads a clear JSON message and can ask
  the user for a correct ID, instead of getting an opaque HTTP error.
- Every call is logged to the tool_calls table (args, result, outcome, duration).
- Write endpoints have a server-side confirmation guard (see _confirmation_gate).
  The system prompt asks the model to confirm first; the guard makes sure a write
  cannot happen even if the model forgets.
"""

import json
import os
import re
import time
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.ops.db import TZ, connect, today_ist

router = APIRouter()

REFUND_WINDOW_DAYS = 7
TICKET_CATEGORIES = {"payments", "settlements", "orders", "menu", "technical", "account", "other"}
TICKET_PRIORITIES = {"low", "medium", "high", "urgent"}
ORDER_RE = re.compile(r"^ORD-\d{5}$")
MERCHANT_RE = re.compile(r"^MER-\d{4}$")
ITEM_RE = re.compile(r"^ITM-\d{4}$")

# The human's own chat message must be one of these for a write to run.
AFFIRMATIVE = {
    "yes", "y", "yes please", "yes go ahead", "go ahead", "yes proceed", "proceed",
    "confirm", "confirmed", "yes confirm", "yes confirmed", "i confirm", "do it", "yes do it",
    "ok", "okay", "ok go ahead", "sure", "approve", "approved", "yep", "yeah",
}


class ToolError(Exception):
    """A business-level failure the agent should see and react to."""

    def __init__(self, outcome: str, message: str):
        super().__init__(message)
        self.outcome = outcome
        self.message = message


def _jsonable(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date,)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _run_tool(tool: str, args: dict, fn) -> dict:
    """Run a tool body, turn errors into {"ok": false}, and log the call."""
    started = time.perf_counter()
    try:
        result = _jsonable(fn())
        outcome = result.pop("_outcome", "ok")
        result = {"ok": outcome in ("ok", "executed"), **result}
    except ToolError as exc:
        outcome = exc.outcome
        result = {"ok": False, "error": exc.outcome, "message": exc.message}
    except Exception as exc:  # unexpected bug: still log it, still answer in JSON
        outcome = "error"
        result = {"ok": False, "error": "internal_error", "message": f"{type(exc).__name__}: {exc}"}
    duration_ms = round((time.perf_counter() - started) * 1000)
    with connect() as conn:
        conn.execute(
            "INSERT INTO tool_calls (session_id, turn_id, tool, arguments, result, success, outcome, duration_ms)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (args.get("session_id"), args.get("turn_id"), tool, json.dumps(args, default=str),
             json.dumps(result, default=str), result["ok"], outcome, duration_ms))
    return result


# ---------- validation helpers ----------

def _clean(value: str | None) -> str:
    return (value or "").strip().upper()


def _check_id(value: str | None, pattern: re.Pattern, example: str, label: str) -> str:
    v = _clean(value)
    if not v:
        raise ToolError("invalid_input", f"{label} is missing. Ask the user for it (format {example}).")
    if not pattern.match(v):
        raise ToolError("invalid_input", f"{label} {value!r} is not valid. Expected format like {example}. Ask the user to check it.")
    return v


def _parse_date(value: str | None) -> date:
    try:
        d = date.fromisoformat((value or "").strip())
    except ValueError:
        raise ToolError("invalid_input", f"date {value!r} must be YYYY-MM-DD")
    if d > today_ist():
        raise ToolError("invalid_input", f"date {d} is in the future")
    return d


def _merchant(conn, merchant_id: str) -> dict:
    row = conn.execute("SELECT * FROM merchants WHERE merchant_id = %s", (merchant_id,)).fetchone()
    if row is None:
        raise ToolError("not_found", f"No merchant with ID {merchant_id}. Ask the user to check the ID.")
    return row


def _order(conn, order_id: str) -> dict:
    row = conn.execute("SELECT * FROM orders WHERE order_id = %s", (order_id,)).fetchone()
    if row is None:
        raise ToolError("not_found", f"No order with ID {order_id}. Ask the user to check the ID.")
    return row


def _is_affirmative(message: str | None) -> bool:
    normalized = re.sub(r"[^a-z ]", "", (message or "").lower())
    return " ".join(normalized.split()) in AFFIRMATIVE


def _confirmation_gate(conn, tool: str, session_id: str | None, turn_id: str | None,
                       user_message: str | None, preview: str) -> None:
    """Allow a write only if the human's latest chat message is an explicit "yes".

    user_message is filled by n8n from the chat trigger, not by the model, so the
    model cannot fake a confirmation. One "yes" authorises one write: a second
    write in the same turn must be confirmed again.
    """
    if not _is_affirmative(user_message):
        raise ToolError(
            "confirmation_required",
            f"NOT EXECUTED. Planned action: {preview}. Tell the user exactly this and ask them "
            "to reply 'yes' to confirm. Call this tool again only after they say yes.")
    if session_id and turn_id:
        done = conn.execute(
            "SELECT tool FROM tool_calls WHERE session_id = %s AND turn_id = %s AND outcome = 'executed'",
            (session_id, turn_id)).fetchone()
        if done:
            raise ToolError(
                "confirmation_required",
                f"NOT EXECUTED. A {done['tool']} action was already executed for this 'yes'. "
                f"Planned action: {preview}. Ask the user to confirm this one separately.")


def _refund_eligibility(conn, order: dict) -> dict:
    reasons = []
    age_days = (today_ist() - order["created_at"].astimezone(TZ).date()).days
    if order["payment_method"] == "cash":
        reasons.append("cash order: the restaurant refunds cash directly, no online refund possible")
    if order["payment_status"] == "failed":
        reasons.append("payment failed, so no money was collected")
    elif order["payment_status"] == "pending":
        reasons.append("payment is still pending")
    elif order["payment_status"] == "refunded":
        refund = conn.execute("SELECT refund_id FROM refunds WHERE order_id = %s ORDER BY created_at DESC LIMIT 1",
                              (order["order_id"],)).fetchone()
        reasons.append(f"already refunded ({refund['refund_id'] if refund else 'refund on record'})")
    if age_days > REFUND_WINDOW_DAYS:
        reasons.append(f"order is {age_days} days old; refunds are allowed within {REFUND_WINDOW_DAYS} days")
    return {
        "order_id": order["order_id"],
        "eligible": not reasons,
        "refundable_amount": order["amount"] if not reasons else 0,
        "reasons_not_eligible": reasons,
    }


def _session_args(session_id: str | None, turn_id: str | None) -> dict:
    return {"session_id": session_id, "turn_id": turn_id}


# ---------- read tools ----------

@router.get("/tools/order-status")
def get_order_status(order_id: str | None = None, session_id: str | None = None, turn_id: str | None = None):
    args = {"order_id": order_id, **_session_args(session_id, turn_id)}

    def body():
        oid = _check_id(order_id, ORDER_RE, "ORD-10001", "order_id")
        with connect() as conn:
            o = _order(conn, oid)
            m = _merchant(conn, o["merchant_id"])
        return {
            "order_id": o["order_id"], "merchant_id": o["merchant_id"], "merchant_name": m["name"],
            "order_status": o["order_status"], "amount": o["amount"],
            "payment_method": o["payment_method"], "payment_status": o["payment_status"],
            "created_at": o["created_at"].astimezone(TZ).isoformat(timespec="minutes"),
            "updated_at": o["updated_at"].astimezone(TZ).isoformat(timespec="minutes"),
        }
    return _run_tool("get_order_status", args, body)


@router.get("/tools/settlement-status")
def get_settlement_status(merchant_id: str | None = None, date: str | None = None,
                          session_id: str | None = None, turn_id: str | None = None):
    args = {"merchant_id": merchant_id, "date": date, **_session_args(session_id, turn_id)}

    def body():
        mid = _check_id(merchant_id, MERCHANT_RE, "MER-1001", "merchant_id")
        day = _parse_date(date)
        with connect() as conn:
            m = _merchant(conn, mid)
            s = conn.execute("SELECT * FROM settlements WHERE merchant_id = %s AND business_date = %s",
                             (mid, day)).fetchone()
        if s is None:
            reason = ("today's orders settle tomorrow (T+1)" if day == today_ist()
                      else "no online payments that day")
            return {"merchant_id": mid, "merchant_name": m["name"], "business_date": day,
                    "status": "none", "message": f"No settlement for {day}: {reason}."}
        return {"merchant_id": mid, "merchant_name": m["name"], **{k: s[k] for k in (
            "settlement_id", "business_date", "status", "gross_amount", "fee_amount", "net_amount",
            "expected_on", "utr", "failure_reason")}}
    return _run_tool("get_settlement_status", args, body)


@router.get("/tools/refund-eligibility")
def check_refund_eligibility(order_id: str | None = None, session_id: str | None = None, turn_id: str | None = None):
    args = {"order_id": order_id, **_session_args(session_id, turn_id)}

    def body():
        oid = _check_id(order_id, ORDER_RE, "ORD-10001", "order_id")
        with connect() as conn:
            return _refund_eligibility(conn, _order(conn, oid))
    return _run_tool("check_refund_eligibility", args, body)


@router.get("/tools/menu-items")
def list_menu_items(merchant_id: str | None = None, session_id: str | None = None, turn_id: str | None = None):
    args = {"merchant_id": merchant_id, **_session_args(session_id, turn_id)}

    def body():
        mid = _check_id(merchant_id, MERCHANT_RE, "MER-1001", "merchant_id")
        with connect() as conn:
            m = _merchant(conn, mid)
            items = conn.execute(
                "SELECT item_id, name, category, price, is_available FROM menu_items"
                " WHERE merchant_id = %s ORDER BY item_id", (mid,)).fetchall()
        return {"merchant_id": mid, "merchant_name": m["name"], "items": items}
    return _run_tool("list_menu_items", args, body)


@router.get("/tools/merchant-daily-summary")
def merchant_daily_summary(merchant_id: str | None = None, date: str | None = None,
                           session_id: str | None = None, turn_id: str | None = None):
    args = {"merchant_id": merchant_id, "date": date, **_session_args(session_id, turn_id)}

    def body():
        mid = _check_id(merchant_id, MERCHANT_RE, "MER-1001", "merchant_id")
        day = _parse_date(date)
        with connect() as conn:
            m = _merchant(conn, mid)
            s = conn.execute("""
                SELECT count(*) AS orders,
                       count(*) FILTER (WHERE payment_status IN ('success','refunded')) AS paid_orders,
                       count(*) FILTER (WHERE payment_status = 'failed') AS failed_payments,
                       count(*) FILTER (WHERE payment_status = 'pending') AS pending_payments,
                       count(*) FILTER (WHERE order_status = 'cancelled') AS cancelled_orders,
                       coalesce(sum(amount) FILTER (WHERE payment_status IN ('success','refunded')), 0) AS gmv
                FROM orders
                WHERE merchant_id = %s AND (created_at AT TIME ZONE 'Asia/Kolkata')::date = %s
            """, (mid, day)).fetchone()
            r = conn.execute("""
                SELECT count(*) AS refunds, coalesce(sum(r.amount), 0) AS refund_amount
                FROM refunds r JOIN orders o USING (order_id)
                WHERE o.merchant_id = %s AND (r.created_at AT TIME ZONE 'Asia/Kolkata')::date = %s
            """, (mid, day)).fetchone()
        return {
            "merchant_id": mid, "merchant_name": m["name"], "date": day, **s, **r,
            "definitions": "gmv = value of orders paid that day (including later refunds); "
                           "refunds = refunds issued that day",
        }
    return _run_tool("merchant_daily_summary", args, body)


# ---------- write tools ----------

class RefundRequest(BaseModel):
    order_id: str | None = None
    reason: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    user_message: str | None = None  # set by n8n from the chat trigger, never by the model


class AvailabilityRequest(BaseModel):
    merchant_id: str | None = None
    item_id: str | None = None
    available: bool | str | None = None  # models sometimes send "false" as a string
    session_id: str | None = None
    turn_id: str | None = None
    user_message: str | None = None


class TicketRequest(BaseModel):
    merchant_id: str | None = None
    category: str | None = None
    summary: str | None = None
    priority: str | None = None
    session_id: str | None = None
    turn_id: str | None = None
    user_message: str | None = None


@router.post("/tools/refunds")
def initiate_refund(req: RefundRequest):
    def body():
        oid = _check_id(req.order_id, ORDER_RE, "ORD-10001", "order_id")
        reason = (req.reason or "").strip()
        if not reason:
            raise ToolError("invalid_input", "reason is missing. Ask the user why the refund is needed.")
        with connect() as conn:
            order = _order(conn, oid)
            elig = _refund_eligibility(conn, order)
            if not elig["eligible"]:
                raise ToolError("not_eligible", f"{oid} cannot be refunded: " + "; ".join(elig["reasons_not_eligible"]))
            _confirmation_gate(conn, "initiate_refund", req.session_id, req.turn_id, req.user_message,
                               f"refund Rs {order['amount']} on {oid} (full amount) for reason '{reason}'")
            refund = conn.execute(
                "INSERT INTO refunds (refund_id, order_id, amount, reason, status)"
                " VALUES ('RFD-' || nextval('refund_seq'), %s, %s, %s, 'initiated') RETURNING *",
                (oid, order["amount"], reason)).fetchone()
            conn.execute("UPDATE orders SET payment_status = 'refunded', updated_at = now() WHERE order_id = %s", (oid,))
        return {"_outcome": "executed", "refund_id": refund["refund_id"], "order_id": oid,
                "amount": refund["amount"], "status": "initiated",
                "message": "Refund initiated; money reaches the customer in 5-7 working days."}
    return _run_tool("initiate_refund", req.model_dump(), body)


@router.post("/tools/menu-items/availability")
def toggle_item_availability(req: AvailabilityRequest):
    def body():
        mid = _check_id(req.merchant_id, MERCHANT_RE, "MER-1001", "merchant_id")
        iid = _check_id(req.item_id, ITEM_RE, "ITM-1011", "item_id")
        available = req.available
        if isinstance(available, str):
            available = {"true": True, "false": False}.get(available.strip().lower())
        if not isinstance(available, bool):
            raise ToolError("invalid_input", "available must be true or false")
        with connect() as conn:
            m = _merchant(conn, mid)
            item = conn.execute("SELECT * FROM menu_items WHERE item_id = %s AND merchant_id = %s",
                                (iid, mid)).fetchone()
            if item is None:
                raise ToolError("not_found", f"{iid} is not on {mid}'s menu. Use list_menu_items to find the right item_id.")
            state = "available" if available else "unavailable"
            if item["is_available"] == available:
                return {"item_id": iid, "name": item["name"], "is_available": available,
                        "message": f"No change needed: {item['name']} is already {state}."}
            _confirmation_gate(conn, "toggle_item_availability", req.session_id, req.turn_id, req.user_message,
                               f"mark {item['name']} ({iid}) at {m['name']} as {state}")
            conn.execute("UPDATE menu_items SET is_available = %s, updated_at = now() WHERE item_id = %s",
                         (available, iid))
        return {"_outcome": "executed", "item_id": iid, "name": item["name"], "merchant_id": mid,
                "is_available": available, "message": f"{item['name']} is now {state}."}
    return _run_tool("toggle_item_availability", req.model_dump(), body)


@router.post("/tools/tickets")
def create_support_ticket(req: TicketRequest):
    def body():
        mid = _check_id(req.merchant_id, MERCHANT_RE, "MER-1001", "merchant_id")
        category = (req.category or "").strip().lower()
        priority = (req.priority or "").strip().lower()
        summary = (req.summary or "").strip()
        if category not in TICKET_CATEGORIES:
            raise ToolError("invalid_input", f"category must be one of {sorted(TICKET_CATEGORIES)}")
        if priority not in TICKET_PRIORITIES:
            raise ToolError("invalid_input", f"priority must be one of {sorted(TICKET_PRIORITIES)}")
        if len(summary) < 10:
            raise ToolError("invalid_input", "summary is too short; describe the issue in a sentence")
        with connect() as conn:
            m = _merchant(conn, mid)
            _confirmation_gate(conn, "create_support_ticket", req.session_id, req.turn_id, req.user_message,
                               f"create a {priority}-priority {category} ticket for {m['name']} ({mid}): '{summary}'")
            ticket = conn.execute(
                "INSERT INTO support_tickets (ticket_id, merchant_id, category, summary, priority)"
                " VALUES ('TKT-' || nextval('ticket_seq'), %s, %s, %s, %s) RETURNING *",
                (mid, category, summary, priority)).fetchone()
        return {"_outcome": "executed", "ticket_id": ticket["ticket_id"], "merchant_id": mid,
                "category": category, "priority": priority, "status": "open"}
    return _run_tool("create_support_ticket", req.model_dump(), body)


# ---------- admin / inspection (not agent tools) ----------

@router.get("/tool-calls")
def recent_tool_calls(session_id: str | None = None, limit: int = 50):
    with connect() as conn:
        if session_id:
            rows = conn.execute("SELECT * FROM tool_calls WHERE session_id = %s ORDER BY id", (session_id,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tool_calls ORDER BY id DESC LIMIT %s", (min(limit, 500),)).fetchall()
    return [{**r, "ts": r["ts"].astimezone(TZ).isoformat(timespec="seconds")} for r in rows]


@router.post("/admin/reset")
def reset_demo_data():
    # Lets the eval start from the same state every run. Off unless explicitly enabled.
    if os.environ.get("ALLOW_RESET", "").lower() != "true":
        raise HTTPException(status_code=403, detail="Set ALLOW_RESET=true to enable resets.")
    from app.ops.seed import seed
    return {"message": seed(reset=True)}
