"""Seed the ops database with realistic but clearly fake data.

Usage:
    python -m app.ops.seed            # create schema; seed only if the DB is empty
    python -m app.ops.seed --reset    # wipe business data and reseed (keeps tool_calls log)

Fixed random seed, but dates are relative to today (IST): "yesterday" always has
data. Re-run with --reset on another day to move the data forward.

The first ten orders, two settlements and some menu items are hand-written
"scenario fixtures" (eligible refund, failed payment, cash order...). The eval set
refers to them by ID, so change them only together with eval/ops_eval_cases.json.
"""

import argparse
import random
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from app.ops.db import TZ, connect, create_schema, now_ist, today_ist

SEED = 7
NUM_ORDERS = 200
HISTORY_DAYS = 14
FEE_RATE = Decimal("0.02")  # platform fee deducted before settlement

MERCHANTS = [
    # All names are invented for this demo.
    ("MER-1001", "Spice Route Kitchen", "Bengaluru", "North Indian"),
    ("MER-1002", "Green Bowl Cafe", "Pune", "Salads & Bowls"),
    ("MER-1003", "Tandoor Junction", "Delhi", "Mughlai"),
    ("MER-1004", "Coastal Curry House", "Mumbai", "Seafood"),
    ("MER-1005", "Dosa Corner Express", "Chennai", "South Indian"),
]

MENU = {
    "MER-1001": [("Paneer Butter Masala", "Mains", 280), ("Dal Makhani", "Mains", 220),
                 ("Butter Naan", "Breads", 60), ("Jeera Rice", "Rice", 150),
                 ("Chicken Tikka", "Starters", 320), ("Gulab Jamun", "Desserts", 90),
                 ("Masala Chaas", "Drinks", 60), ("Veg Biryani", "Rice", 240)],
    "MER-1002": [("Quinoa Power Bowl", "Bowls", 320), ("Greek Salad", "Salads", 260),
                 ("Paneer Tikka Wrap", "Wraps", 210), ("Cold Pressed Orange Juice", "Drinks", 150),
                 ("Avocado Toast", "Breakfast", 280), ("Protein Smoothie", "Drinks", 190),
                 ("Chicken Caesar Salad", "Salads", 300), ("Millet Khichdi Bowl", "Bowls", 240)],
    "MER-1003": [("Mutton Seekh Kebab", "Starters", 360), ("Chicken Biryani", "Rice", 320),
                 ("Tandoori Roti", "Breads", 30), ("Butter Chicken", "Mains", 340),
                 ("Paneer Tikka", "Starters", 280), ("Phirni", "Desserts", 110),
                 ("Mutton Rogan Josh", "Mains", 420), ("Lassi", "Drinks", 90)],
    "MER-1004": [("Prawn Gassi", "Mains", 420), ("Fish Thali", "Thali", 380),
                 ("Neer Dosa", "Breads", 80), ("Bombil Fry", "Starters", 300),
                 ("Crab Masala", "Mains", 560), ("Sol Kadhi", "Drinks", 70),
                 ("Steamed Rice", "Rice", 90), ("Prawn Koliwada", "Starters", 360)],
    "MER-1005": [("Masala Dosa", "Dosa", 120), ("Ghee Roast Dosa", "Dosa", 150),
                 ("Idli Vada Combo", "Breakfast", 100), ("Mini Tiffin", "Combos", 170),
                 ("Filter Coffee", "Drinks", 50), ("Rava Kesari", "Desserts", 70),
                 ("Onion Uttapam", "Dosa", 130), ("Curd Rice", "Rice", 110)],
}
# Items that start the demo switched off (so "mark it available again" has a target).
INITIALLY_UNAVAILABLE = {"ITM-1038", "ITM-1045"}  # Lassi (MER-1003), Crab Masala (MER-1004)

PAYMENT_METHODS = ["upi"] * 60 + ["card"] * 20 + ["wallet"] * 10 + ["cash"] * 10


def _ts(day: date, hour: int, minute: int) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=TZ)


def _fixture_orders(today: date, now: datetime) -> list[dict]:
    y = today - timedelta(days=1)
    # (order_id, merchant, amount, order_status, method, payment_status, created_at)
    rows = [
        ("ORD-10001", "MER-1001", 560, "delivered", "upi", "success", _ts(y, 13, 10)),          # refundable
        ("ORD-10002", "MER-1001", 340, "payment_failed", "card", "failed", _ts(y, 20, 45)),     # never paid
        ("ORD-10003", "MER-1002", 470, "delivered", "upi", "refunded", _ts(today - timedelta(days=3), 12, 5)),
        ("ORD-10004", "MER-1003", 680, "delivered", "card", "success", _ts(today - timedelta(days=10), 21, 0)),  # too old
        ("ORD-10005", "MER-1004", 840, "preparing", "upi", "success", now - timedelta(minutes=40)),
        ("ORD-10006", "MER-1005", 270, "delivered", "wallet", "success", _ts(today - timedelta(days=2), 9, 30)),
        ("ORD-10007", "MER-1002", 510, "cancelled", "upi", "success", _ts(y, 18, 20)),
        ("ORD-10008", "MER-1003", 650, "placed", "upi", "pending", now - timedelta(minutes=20)),
        ("ORD-10009", "MER-1004", 450, "delivered", "cash", "success", _ts(y, 14, 0)),         # cash: no online refund
        ("ORD-10010", "MER-1005", 290, "out_for_delivery", "card", "success", now - timedelta(minutes=25)),
    ]
    keys = ["order_id", "merchant_id", "amount", "order_status", "payment_method", "payment_status", "created_at"]
    return [dict(zip(keys, r)) for r in rows]


def _random_orders(rng: random.Random, today: date, start_num: int) -> list[dict]:
    """Past-day orders: every merchant gets at least one order per day, the rest are random."""
    days = [today - timedelta(days=d) for d in range(HISTORY_DAYS - 1, 0, -1)]
    slots = [(m[0], d) for d in days for m in MERCHANTS]
    while len(slots) < NUM_ORDERS - 10:
        slots.append((rng.choice(MERCHANTS)[0], rng.choice(days)))

    orders = []
    for i, (mid, day) in enumerate(sorted(slots, key=lambda s: s[1]), start=start_num):
        items = rng.sample(MENU[mid], k=rng.randint(1, 3))
        amount = sum(price * rng.randint(1, 2) for _, _, price in items)
        method = rng.choice(PAYMENT_METHODS)
        roll = rng.random()
        if method != "cash" and roll < 0.07:
            order_status, payment_status = "payment_failed", "failed"
        elif roll < 0.10:
            order_status, payment_status = "cancelled", "success"
        else:
            order_status, payment_status = "delivered", "success"
        orders.append({
            "order_id": f"ORD-{i}",
            "merchant_id": mid,
            "amount": amount,
            "order_status": order_status,
            "payment_method": method,
            "payment_status": payment_status,
            "created_at": _ts(day, rng.randint(8, 22), rng.choice([0, 10, 20, 30, 40, 50])),
        })
    return orders


def _settlements(orders: list[dict], today: date) -> list[dict]:
    """T+1 settlements of online payments. Yesterday's batch is still pending."""
    gross: dict[tuple[str, date], Decimal] = {}
    for o in orders:
        day = o["created_at"].astimezone(TZ).date()
        # Cash is collected by the restaurant; refunded orders were paid then reversed.
        if day < today and o["payment_method"] != "cash" and o["payment_status"] in ("success", "refunded"):
            key = (o["merchant_id"], day)
            amount = Decimal(o["amount"]) if o["payment_status"] == "success" else Decimal(0)
            gross[key] = gross.get(key, Decimal(0)) + amount

    # Scenario fixtures: two failed payouts with realistic reasons.
    failures = {
        ("MER-1003", today - timedelta(days=2)): "Bank account verification failed: account holder name mismatch",
        ("MER-1005", today - timedelta(days=4)): "Beneficiary bank timeout; auto-retry scheduled",
    }
    rows = []
    for (mid, day), amount in sorted(gross.items()):
        fee = (amount * FEE_RATE).quantize(Decimal("0.01"))
        expected_on = day + timedelta(days=1)
        status, utr, reason = "settled", f"UTR{mid[-4:]}{day:%y%m%d}", None
        if (mid, day) in failures:
            status, utr, reason = "failed", None, failures[(mid, day)]
        elif expected_on >= today:
            status, utr = "pending", None
        rows.append({
            "settlement_id": f"STL-{mid[-4:]}-{day:%Y%m%d}",
            "merchant_id": mid, "business_date": day,
            "gross_amount": amount, "fee_amount": fee, "net_amount": amount - fee,
            "status": status, "expected_on": expected_on, "utr": utr, "failure_reason": reason,
        })
    return rows


def seed(reset: bool = False) -> str:
    rng = random.Random(SEED)
    today, now = today_ist(), now_ist()
    with connect() as conn:
        create_schema(conn)
        has_data = conn.execute("SELECT count(*) AS n FROM merchants").fetchone()["n"] > 0
        if has_data and not reset:
            return "Database already seeded (use --reset to reseed)."
        conn.execute("TRUNCATE refunds, support_tickets, settlements, orders, menu_items, merchants")
        conn.execute("ALTER SEQUENCE refund_seq RESTART WITH 5001")
        conn.execute("ALTER SEQUENCE ticket_seq RESTART WITH 7001")

        for i, (mid, name, city, cuisine) in enumerate(MERCHANTS):
            conn.execute("INSERT INTO merchants VALUES (%s, %s, %s, %s, %s)",
                         (mid, name, city, cuisine, today - timedelta(days=200 + 90 * i)))
        for mid, items in MENU.items():
            for n, (name, category, price) in enumerate(items, start=1):
                item_id = f"ITM-{mid[4:6]}{mid[-1]}{n}"  # MER-1003 -> ITM-1031 ... ITM-1038
                conn.execute(
                    "INSERT INTO menu_items (item_id, merchant_id, name, category, price, is_available)"
                    " VALUES (%s, %s, %s, %s, %s, %s)",
                    (item_id, mid, name, category, price, item_id not in INITIALLY_UNAVAILABLE))

        orders = _fixture_orders(today, now) + _random_orders(rng, today, start_num=10011)
        # A few historical refunds so "refunds" in daily summaries isn't always zero.
        refunded = [o for o in orders[10:] if o["payment_method"] != "cash"
                    and o["order_status"] == "delivered"][::37][:3]
        for o in refunded:
            o["payment_status"] = "refunded"

        for o in orders:
            conn.execute(
                "INSERT INTO orders VALUES (%(order_id)s, %(merchant_id)s, %(amount)s, %(order_status)s,"
                " %(payment_method)s, %(payment_status)s, %(created_at)s, %(created_at)s)", o)

        for o in [orders[2]] + refunded:  # orders[2] is fixture ORD-10003
            conn.execute(
                "INSERT INTO refunds VALUES ('RFD-' || nextval('refund_seq'), %s, %s, %s, 'processed', %s)",
                (o["order_id"], o["amount"], "Customer reported missing items",
                 o["created_at"] + timedelta(hours=3)))

        for s in _settlements(orders, today):
            conn.execute(
                "INSERT INTO settlements VALUES (%(settlement_id)s, %(merchant_id)s, %(business_date)s,"
                " %(gross_amount)s, %(fee_amount)s, %(net_amount)s, %(status)s, %(expected_on)s,"
                " %(utr)s, %(failure_reason)s)", s)

    return f"Seeded {len(MERCHANTS)} merchants, {sum(map(len, MENU.values()))} menu items, {len(orders)} orders (as of {today})."


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the ops database.")
    parser.add_argument("--reset", action="store_true", help="Wipe business data and reseed.")
    print(seed(parser.parse_args().reset))


if __name__ == "__main__":
    main()
