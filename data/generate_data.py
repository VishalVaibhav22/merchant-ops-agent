"""Generate deterministic synthetic data for the merchant ops agent.

Usage:
    python data/generate_data.py                       # data ends yesterday
    python data/generate_data.py --end-date 2026-01-31  # fixed end date

The random seed is fixed, so the same merchants, order patterns and campaigns are
produced every time. Only the calendar dates move with --end-date. That keeps the
expected labels below valid no matter when the script runs.
"""

import argparse
import csv
import random
from datetime import date, timedelta
from pathlib import Path

SEED = 42
NUM_MERCHANTS = 50
NUM_DAYS = 60
DATA_DIR = Path(__file__).resolve().parent

# Ground truth: these merchants get a deliberate 35-55% cut in their last 7 days.
# Tests and the eval script import this list rather than re-deriving it.
DECLINING_MERCHANT_IDS = ["M004", "M009", "M013", "M021", "M027", "M033", "M040", "M046"]

CITIES = ["Bengaluru", "Mumbai", "Delhi", "Pune", "Hyderabad", "Chennai", "Jaipur", "Chandigarh"]

# Category -> typical order value in Rs, so revenue figures look plausible.
CATEGORIES = {
    "Restaurant": 350,
    "Grocery": 600,
    "Pharmacy": 450,
    "Bakery": 250,
    "Electronics": 2500,
    "Fashion": 1200,
}
NAME_SUFFIX = {
    "Restaurant": ["Kitchen", "Dhaba", "Bistro", "Eatery"],
    "Grocery": ["Mart", "Stores", "Provisions", "Fresh"],
    "Pharmacy": ["Pharmacy", "Medicals", "Chemists", "Health"],
    "Bakery": ["Bakers", "Bakehouse", "Cakes", "Oven"],
    "Electronics": ["Electronics", "Digital", "Gadgets", "Tech"],
    "Fashion": ["Fashions", "Boutique", "Threads", "Wardrobe"],
}
NAME_PREFIX = [
    "Sunrise", "Green Leaf", "Royal", "Urban", "Lotus", "Silver Spoon", "Metro",
    "Golden", "Blue Sky", "Saffron", "Evergreen", "Northstar", "Maple", "Coral",
    "Riverside", "Peacock", "Harbour", "Indigo", "Banyan", "Monsoon",
]

# Campaign fixtures with their expected rule violations (the eval's ground truth).
# Dates are day offsets from the data's end date ("as of" date); None = left blank.
# (campaign_id, merchant_id, title, discount_text, start_offset, end_offset, expected)
CAMPAIGN_SPECS = [
    ("C001", "M001", "Weekend Feast", "20% off", -5, 10, []),
    ("C002", "M002", "Grocery Saver Week", "Flat Rs 100 off", -3, 14, []),
    ("C003", "M005", "Health Week", "15% off", -1, 6, []),
    ("C004", "M007", "Festive Bake Sale", "25% off", 0, 7, []),
    ("C005", "M010", "Gadget Days", "Flat Rs 500 off", -2, 12, []),
    ("C006", "M012", "Style Refresh", "40% off", -7, 3, []),
    ("C007", "M015", "Lunch Combo", "10% off", 1, 15, []),
    ("C008", "M018", "Weekly Essentials", "Flat Rs 50 off", -4, 3, []),
    ("C009", "M020", "Clearance Sale", "60% off", -10, 5, []),
    ("C010", "M023", "New Year Countdown", "30% off", 2, 20, []),
    ("C011", "M025", "Midweek Treat", "Flat Rs 75 off", -6, 8, []),
    ("C012", "M030", "Season Opener", "35% off", -3, 9, []),
    # Deliberately broken campaigns below.
    ("C013", "M004", "Summer Blast", "20% off", -30, -2, ["EXPIRED"]),
    ("C014", "M008", "Mega Discount", "95% off", -2, 10, ["DISCOUNT_OVER_90"]),
    ("C015", "M021", "Open Ended Offer", "15% off", -5, None, ["MISSING_END_DATE"]),
    ("C016", "M014", "Big Savings", "Flat Rs. 1,50 off", -1, 10, ["BAD_PRICE_FORMAT"]),
    ("C017", "M017", "Dollar Deal", "$20 off", -1, 10, ["BAD_PRICE_FORMAT"]),
    ("C018", "M019", "Last Chance", "99% off", -20, -1, ["EXPIRED", "DISCOUNT_OVER_90"]),
    ("C019", "M022", "Backwards Sale", "10% off", 5, 2, ["END_BEFORE_START"]),
    ("C020", "M099", "Ghost Merchant Promo", "20% off", -1, 7, ["UNKNOWN_MERCHANT"]),
]

# Exposed for the eval script: campaign_id -> sorted list of expected violation codes.
EXPECTED_CAMPAIGN_VIOLATIONS = {spec[0]: sorted(spec[6]) for spec in CAMPAIGN_SPECS}


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def generate(out_dir: Path = DATA_DIR, end_date: date | None = None) -> date:
    """Write merchants.csv, orders.csv and campaigns.csv. Returns the end date used."""
    # Default to yesterday: "today" is never a complete day of orders.
    end_date = end_date or (date.today() - timedelta(days=1))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(SEED)

    merchants = []
    used_names = set()
    for i in range(1, NUM_MERCHANTS + 1):
        category = rng.choice(list(CATEGORIES))
        # Re-roll on collision so every merchant name is unique.
        while True:
            name = f"{rng.choice(NAME_PREFIX)} {rng.choice(NAME_SUFFIX[category])}"
            if name not in used_names:
                used_names.add(name)
                break
        merchants.append({
            "merchant_id": f"M{i:03d}",
            "name": name,
            "city": rng.choice(CITIES),
            "category": category,
            "onboarded_date": (end_date - timedelta(days=rng.randint(90, 900))).isoformat(),
        })

    start_date = end_date - timedelta(days=NUM_DAYS - 1)
    orders = []
    for m in merchants:
        base = rng.randint(15, 120)
        avg_value = CATEGORIES[m["category"]]
        declining = m["merchant_id"] in DECLINING_MERCHANT_IDS
        cut = rng.uniform(0.45, 0.65) if declining else 1.0
        for day in range(NUM_DAYS):
            d = start_date + timedelta(days=day)
            # Weekend bump adds realism; it cancels out in 7-vs-7 day comparisons.
            weekend = 1.2 if d.weekday() >= 5 else 1.0
            # Small, clipped noise keeps healthy merchants well clear of a 20% drop.
            noise = min(1.2, max(0.8, rng.gauss(1.0, 0.08)))
            factor = cut if day >= NUM_DAYS - 7 else 1.0
            n = max(0, round(base * weekend * noise * factor))
            orders.append({
                "date": d.isoformat(),
                "merchant_id": m["merchant_id"],
                "orders": n,
                "revenue": round(n * avg_value * rng.uniform(0.9, 1.1), 2),
            })

    campaigns = []
    for cid, mid, title, discount, start_off, end_off, _expected in CAMPAIGN_SPECS:
        campaigns.append({
            "campaign_id": cid,
            "merchant_id": mid,
            "title": title,
            "discount_text": discount,
            "start_date": (end_date + timedelta(days=start_off)).isoformat(),
            "end_date": "" if end_off is None else (end_date + timedelta(days=end_off)).isoformat(),
        })

    _write_csv(out_dir / "merchants.csv", list(merchants[0]), merchants)
    _write_csv(out_dir / "orders.csv", list(orders[0]), orders)
    _write_csv(out_dir / "campaigns.csv", list(campaigns[0]), campaigns)
    return end_date


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--end-date", type=date.fromisoformat, help="Last day of order data (YYYY-MM-DD). Default: yesterday.")
    parser.add_argument("--out-dir", type=Path, default=DATA_DIR, help="Where to write the CSVs.")
    args = parser.parse_args()
    end = generate(args.out_dir, args.end_date)
    print(f"Wrote merchants.csv ({NUM_MERCHANTS}), orders.csv ({NUM_MERCHANTS * NUM_DAYS}), "
          f"campaigns.csv ({len(CAMPAIGN_SPECS)}) to {args.out_dir} (data ends {end})")


if __name__ == "__main__":
    main()
