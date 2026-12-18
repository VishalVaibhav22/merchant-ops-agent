"""Postgres connection and schema for the ops assistant's mock backend.

Plain SQL through psycopg: the schema is small, and SQL keeps it obvious what each
tool reads and writes.
"""

import os
from contextlib import contextmanager
from datetime import date, datetime
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row

# The platform's ops team works in IST, so "today" and "yesterday" mean IST dates.
TZ = ZoneInfo("Asia/Kolkata")

# Host default matches the port docker-compose publishes; containers override it.
# 127.0.0.1, not localhost: on Windows "localhost" tries IPv6 first and adds ~2 s per connection.
DEFAULT_URL = "postgresql://ops:ops@127.0.0.1:5433/merchant_ops"


def database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


def now_ist() -> datetime:
    return datetime.now(TZ)


def today_ist() -> date:
    return now_ist().date()


@contextmanager
def connect():
    """Yield a connection that commits on success and rolls back on error."""
    with psycopg.connect(database_url(), row_factory=dict_row) as conn:
        yield conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS merchants (
    merchant_id   TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    city          TEXT NOT NULL,
    cuisine       TEXT NOT NULL,
    onboarded_on  DATE NOT NULL
);

CREATE TABLE IF NOT EXISTS menu_items (
    item_id       TEXT PRIMARY KEY,
    merchant_id   TEXT NOT NULL REFERENCES merchants(merchant_id),
    name          TEXT NOT NULL,
    category      TEXT NOT NULL,
    price         NUMERIC(10,2) NOT NULL,
    is_available  BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS orders (
    order_id        TEXT PRIMARY KEY,
    merchant_id     TEXT NOT NULL REFERENCES merchants(merchant_id),
    amount          NUMERIC(10,2) NOT NULL,
    order_status    TEXT NOT NULL,   -- placed, preparing, out_for_delivery, delivered, cancelled, payment_failed
    payment_method  TEXT NOT NULL,   -- upi, card, wallet, cash
    payment_status  TEXT NOT NULL,   -- success, failed, pending, refunded
    created_at      TIMESTAMPTZ NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS settlements (
    settlement_id   TEXT PRIMARY KEY,
    merchant_id     TEXT NOT NULL REFERENCES merchants(merchant_id),
    business_date   DATE NOT NULL,   -- the day the orders happened
    gross_amount    NUMERIC(12,2) NOT NULL,
    fee_amount      NUMERIC(12,2) NOT NULL,
    net_amount      NUMERIC(12,2) NOT NULL,
    status          TEXT NOT NULL,   -- settled, pending, failed
    expected_on     DATE NOT NULL,
    utr             TEXT,            -- bank reference, only when settled
    failure_reason  TEXT,
    UNIQUE (merchant_id, business_date)
);

CREATE TABLE IF NOT EXISTS refunds (
    refund_id   TEXT PRIMARY KEY,
    order_id    TEXT NOT NULL REFERENCES orders(order_id),
    amount      NUMERIC(10,2) NOT NULL,
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL,       -- initiated, processed
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS support_tickets (
    ticket_id    TEXT PRIMARY KEY,
    merchant_id  TEXT NOT NULL REFERENCES merchants(merchant_id),
    category     TEXT NOT NULL,
    summary      TEXT NOT NULL,
    priority     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'open',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per tool call that reaches the API. Never reset by the seed script,
-- so it doubles as an audit trail across demo resets.
CREATE TABLE IF NOT EXISTS tool_calls (
    id           BIGSERIAL PRIMARY KEY,
    ts           TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_id   TEXT,
    turn_id      TEXT,
    tool         TEXT NOT NULL,
    arguments    JSONB NOT NULL,
    result       JSONB,
    success      BOOLEAN NOT NULL,
    outcome      TEXT NOT NULL,      -- ok, executed, confirmation_required, not_found, invalid_input, not_eligible, error
    duration_ms  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_calls_session_idx ON tool_calls (session_id, ts);

CREATE SEQUENCE IF NOT EXISTS refund_seq START 5001;
CREATE SEQUENCE IF NOT EXISTS ticket_seq START 7001;
"""


def create_schema(conn) -> None:
    conn.execute(SCHEMA)
