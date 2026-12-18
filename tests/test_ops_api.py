"""Mock API tests against a real Postgres (separate merchant_ops_test database).

Start it with `docker compose up -d db`. These tests are skipped if it isn't running.
No LLM involved.
"""

import os
import uuid
from datetime import timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.ops import db
from app.ops.seed import seed

ADMIN_URL = os.environ.get("TEST_ADMIN_DATABASE_URL", db.DEFAULT_URL)
TEST_URL = ADMIN_URL.rsplit("/", 1)[0] + "/merchant_ops_test"


def _postgres_available() -> bool:
    try:
        with psycopg.connect(ADMIN_URL, connect_timeout=2, autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = 'merchant_ops_test'").fetchone()
            if not exists:
                conn.execute("CREATE DATABASE merchant_ops_test")
        return True
    except psycopg.OperationalError:
        return False


pytestmark = pytest.mark.skipif(not _postgres_available(), reason="Postgres not running (docker compose up -d db)")


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_URL)
    monkeypatch.setenv("ALLOW_RESET", "true")
    seed(reset=True)


@pytest.fixture
def client():
    from app.main import app
    return TestClient(app)


def _session():
    return {"session_id": f"test-{uuid.uuid4().hex[:8]}", "turn_id": uuid.uuid4().hex[:8]}


# ---------- reads ----------

def test_order_status_found(client):
    body = client.get("/tools/order-status", params={"order_id": "ORD-10001"}).json()
    assert body["ok"] and body["order_status"] == "delivered" and body["payment_status"] == "success"
    assert body["merchant_id"] == "MER-1001"


@pytest.mark.parametrize("order_id,error", [("ORD-99999", "not_found"), ("12345", "invalid_input"), ("", "invalid_input")])
def test_order_status_bad_ids_return_json_errors(client, order_id, error):
    body = client.get("/tools/order-status", params={"order_id": order_id}).json()
    assert body["ok"] is False and body["error"] == error


def test_lowercase_ids_are_accepted(client):
    assert client.get("/tools/order-status", params={"order_id": " ord-10001 "}).json()["ok"]


@pytest.mark.parametrize("order_id,eligible,reason_word", [
    ("ORD-10001", True, None),
    ("ORD-10002", False, "failed"),
    ("ORD-10003", False, "already refunded"),
    ("ORD-10004", False, "days old"),
    ("ORD-10008", False, "pending"),
    ("ORD-10009", False, "cash"),
])
def test_refund_eligibility_rules(client, order_id, eligible, reason_word):
    body = client.get("/tools/refund-eligibility", params={"order_id": order_id}).json()
    assert body["eligible"] is eligible
    if reason_word:
        assert reason_word in " ".join(body["reasons_not_eligible"])


def test_settlement_failed_pending_and_none(client):
    today = db.today_ist()
    failed = client.get("/tools/settlement-status",
                        params={"merchant_id": "MER-1003", "date": str(today - timedelta(days=2))}).json()
    assert failed["status"] == "failed" and "name mismatch" in failed["failure_reason"]
    pending = client.get("/tools/settlement-status",
                         params={"merchant_id": "MER-1001", "date": str(today - timedelta(days=1))}).json()
    assert pending["status"] == "pending"
    none_today = client.get("/tools/settlement-status", params={"merchant_id": "MER-1001", "date": str(today)}).json()
    assert none_today["status"] == "none"
    future = client.get("/tools/settlement-status",
                        params={"merchant_id": "MER-1001", "date": str(today + timedelta(days=1))}).json()
    assert future["error"] == "invalid_input"


def test_daily_summary_matches_raw_orders(client):
    day = db.today_ist() - timedelta(days=1)
    body = client.get("/tools/merchant-daily-summary", params={"merchant_id": "MER-1001", "date": str(day)}).json()
    with db.connect() as conn:
        raw = conn.execute(
            "SELECT count(*) AS n FROM orders WHERE merchant_id = 'MER-1001'"
            " AND (created_at AT TIME ZONE 'Asia/Kolkata')::date = %s", (day,)).fetchone()["n"]
    assert body["ok"] and body["orders"] == raw
    assert body["failed_payments"] >= 1  # fixture ORD-10002 failed yesterday


# ---------- writes + confirmation guard ----------

def test_refund_without_yes_is_not_executed(client):
    s = _session()
    body = client.post("/tools/refunds", json={"order_id": "ORD-10001", "reason": "wrong item",
                                               "user_message": "refund ORD-10001 please", **s}).json()
    assert body["error"] == "confirmation_required"
    assert "NOT EXECUTED" in body["message"]
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) AS n FROM refunds WHERE order_id = 'ORD-10001'").fetchone()["n"] == 0


def test_refund_with_yes_executes_once(client):
    s = _session()
    body = client.post("/tools/refunds", json={"order_id": "ORD-10001", "reason": "wrong item",
                                               "user_message": "Yes, go ahead!", **s}).json()
    assert body["ok"] and body["refund_id"].startswith("RFD-")
    again = client.post("/tools/refunds", json={"order_id": "ORD-10001", "reason": "wrong item",
                                                "user_message": "yes", **_session()}).json()
    assert again["error"] == "not_eligible"  # already refunded


def test_ineligible_refund_is_rejected_before_asking_for_confirmation(client):
    body = client.post("/tools/refunds", json={"order_id": "ORD-10002", "reason": "x", "user_message": "yes",
                                               **_session()}).json()
    assert body["error"] == "not_eligible"


def test_one_yes_authorises_only_one_write(client):
    s = _session()
    first = client.post("/tools/refunds", json={"order_id": "ORD-10006", "reason": "late delivery",
                                                "user_message": "yes", **s}).json()
    second = client.post("/tools/tickets", json={"merchant_id": "MER-1005", "category": "orders",
                                                 "summary": "Customer complained about late delivery",
                                                 "priority": "low", "user_message": "yes", **s}).json()
    assert first["ok"] and second["error"] == "confirmation_required"


def test_toggle_item_flow(client):
    s = _session()
    args = {"merchant_id": "MER-1001", "item_id": "ITM-1011", "available": False}
    assert client.post("/tools/menu-items/availability",
                       json={**args, "user_message": "mark it off", **s}).json()["error"] == "confirmation_required"
    done = client.post("/tools/menu-items/availability", json={**args, "user_message": "yes", **_session()}).json()
    assert done["ok"] and done["is_available"] is False
    # Already in that state: answered without needing confirmation.
    noop = client.post("/tools/menu-items/availability", json={**args, "user_message": "do it", **_session()}).json()
    assert noop["ok"] and "No change" in noop["message"]


def test_toggle_rejects_item_from_another_merchant(client):
    body = client.post("/tools/menu-items/availability",
                       json={"merchant_id": "MER-1001", "item_id": "ITM-1031", "available": "false",
                             "user_message": "yes", **_session()}).json()
    assert body["error"] == "not_found"


def test_ticket_validation_and_creation(client):
    bad = client.post("/tools/tickets", json={"merchant_id": "MER-1003", "category": "billing",
                                              "summary": "Settlement failed twice", "priority": "high",
                                              "user_message": "yes", **_session()}).json()
    assert bad["error"] == "invalid_input"
    ok = client.post("/tools/tickets", json={"merchant_id": "MER-1003", "category": "settlements",
                                             "summary": "Settlement failed: bank name mismatch", "priority": "high",
                                             "user_message": "yes", **_session()}).json()
    assert ok["ok"] and ok["ticket_id"].startswith("TKT-")


def test_every_call_is_logged_with_outcome(client):
    s = _session()
    client.get("/tools/order-status", params={"order_id": "ORD-10001", **s})
    client.get("/tools/order-status", params={"order_id": "ORD-99999", **s})
    client.post("/tools/refunds", json={"order_id": "ORD-10001", "reason": "x", "user_message": "hm", **s})
    logs = client.get("/tool-calls", params={"session_id": s["session_id"]}).json()
    assert [(r["tool"], r["outcome"], r["success"]) for r in logs] == [
        ("get_order_status", "ok", True),
        ("get_order_status", "not_found", False),
        ("initiate_refund", "confirmation_required", False),
    ]
    assert logs[0]["arguments"]["order_id"] == "ORD-10001"
