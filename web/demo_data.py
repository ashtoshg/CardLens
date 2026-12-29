"""Synthetic Indian Credit Card Demo Data Generator for CardLens.

Lets first-time users explore the full CardLens dashboard, charts, recommendations,
and AI Advisor in 1 click without uploading PDFs or connecting Gmail.

Safety guard:
  - Demo transactions are strictly tagged with `account_email = 'demo@example.com'`
    and `source_message_id` starting with `'demo:'`.
  - Refuses to load into a database that already contains real user transactions.
  - `clear_demo_data()` deletes ONLY demo-tagged rows and never touches real data.
"""

from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

from src.models import Transaction
from src.storage import SpendStorage

DEMO_ACCOUNT = "demo@example.com"

# Realistic synthetic Indian credit card spend templates (100% fictional)
_MONTHLY_TEMPLATES: list[tuple[str, str, str, str, str, str, float, float, int]] = [
    # (bank, last4, merchant_raw, merchant_clean, mcc, category, min_amt, max_amt, txns_per_mo)
    ("HSBC - Live+", "4102", "SWIGGY FOOD DELIVERY", "Swiggy", "5812", "Dining & Food Delivery", 320, 890, 5),
    ("HSBC - Live+", "4102", "SWIGGY INSTAMART", "Swiggy Instamart", "5411", "Groceries & Quick Commerce", 450, 1650, 4),
    ("HSBC - Live+", "4102", "ZOMATO ORDER", "Zomato", "5812", "Dining & Food Delivery", 380, 1100, 3),
    ("HSBC - Live+", "4102", "THIRD WAVE COFFEE", "Third Wave Coffee", "5814", "Dining & Food Delivery", 280, 620, 2),
    ("HDFC - Regalia Gold", "5501", "INDIGO AIRLINES", "IndiGo Airlines", "4511", "Travel - Flights", 4800, 12500, 1),
    ("HDFC - Regalia Gold", "5501", "MYNTRA ONLINE", "Myntra", "5651", "Online Shopping", 1800, 6400, 1),
    ("HDFC - Regalia Gold", "5501", "RELIANCE DIGITAL", "Reliance Digital", "5732", "Electronics & Appliances", 2200, 8900, 1),
    ("ICICI - Amazon Pay", "7821", "AMAZON PAY INDIA", "Amazon", "5399", "Online Shopping", 650, 4900, 4),
    ("SBI - PhonePe SELECT", "3390", "PHONEPE BBPS ELECTRICITY", "Electricity Bill (BBPS)", "4900", "Utilities & Telecom", 1600, 3400, 1),
    ("SBI - PhonePe SELECT", "3390", "AIRTEL FIBER BROADBAND", "Airtel Broadband", "4814", "Utilities & Telecom", 999, 1179, 1),
    ("SBI - PhonePe SELECT", "3390", "FLIPKART INTERNET", "Flipkart", "5311", "Online Shopping", 1200, 5200, 2),
    ("Axis - SuperMoney RuPay", "6640", "UPI/LOCAL COFFEE SHOP", "Local Coffee Shop", "5814", "Dining & Food Delivery", 120, 350, 6),
    ("Axis - SuperMoney RuPay", "6640", "UPI/FRESH MART KIRANA", "Fresh Mart Kirana", "5411", "Groceries & Quick Commerce", 180, 750, 5),
    ("IDFC FIRST - Wealth", "9014", "BOOKMYSHOW TICKETS", "BookMyShow", "7832", "Entertainment & OTT", 450, 950, 1),
    ("IDFC FIRST - Wealth", "9014", "UBER INDIA TRIP", "Uber", "4121", "Travel - Cabs & Transit", 240, 780, 3),
]


def has_real_transactions(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE status='ACTIVE' AND account_email != ?",
            (DEMO_ACCOUNT,),
        ).fetchone()
        return bool(row and row[0] > 0)
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def has_demo_transactions(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE status='ACTIVE' AND account_email = ?",
            (DEMO_ACCOUNT,),
        ).fetchone()
        return bool(row and row[0] > 0)
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def load_demo_data(db_path: Path, months: int = 12) -> dict[str, int]:
    """Seed realistic synthetic Indian CC transactions over the past `months` months."""
    if has_real_transactions(db_path):
        raise ValueError(
            "Your database already contains real credit card transactions. "
            "Demo mode is disabled to protect your real data from mixing with sample data."
        )

    rng = random.Random(42)
    today = date.today()
    txs: list[Transaction] = []
    idx = 0

    for m_offset in range(months):
        # First day of target month
        year = today.year
        month = today.month - m_offset
        while month <= 0:
            month += 12
            year -= 1
        month_start = date(year, month, 1)
        max_day = min(27, today.day if m_offset == 0 else 27)

        for bank, last4, m_raw, m_clean, mcc, cat, lo, hi, freq in _MONTHLY_TEMPLATES:
            # Travel / Electronics happen ~every 2-3 months for realistic variance
            if cat in ("Travel - Flights", "Electronics & Appliances") and (m_offset % 3 != 0):
                continue
            for _ in range(freq):
                idx += 1
                day = rng.randint(1, max(1, max_day))
                amt = round(rng.uniform(lo, hi), 2)
                txs.append(
                    Transaction(
                        tx_date=month_start + timedelta(days=day - 1),
                        bank=bank,
                        card_last4=last4,
                        merchant_raw=m_raw,
                        merchant_clean=m_clean,
                        amount=amt,
                        tx_type="DEBIT",
                        mcc=mcc,
                        category=cat,
                        category_source="demo",
                        source_type="statement",
                        source_message_id=f"demo:{year:04d}-{month:02d}:{idx}",
                        account_email=DEMO_ACCOUNT,
                    )
                )

        # Add an occasional hotel stay & refund for realistic chart variety
        if m_offset in (2, 7):
            idx += 1
            txs.append(
                Transaction(
                    tx_date=month_start + timedelta(days=14),
                    bank="HDFC - Regalia Gold",
                    card_last4="5501",
                    merchant_raw="AGODA HOTEL BOOKING",
                    merchant_clean="Agoda Hotels",
                    amount=round(rng.uniform(14500, 24000), 2),
                    tx_type="DEBIT",
                    mcc="7011",
                    category="Travel - Hotels",
                    category_source="demo",
                    source_type="statement",
                    source_message_id=f"demo:{year:04d}-{month:02d}:hotel-{idx}",
                    account_email=DEMO_ACCOUNT,
                )
            )
        if m_offset in (1, 5):
            idx += 1
            txs.append(
                Transaction(
                    tx_date=month_start + timedelta(days=18),
                    bank="ICICI - Amazon Pay",
                    card_last4="7821",
                    merchant_raw="AMAZON REFUND",
                    merchant_clean="Amazon",
                    amount=round(rng.uniform(499, 1499), 2),
                    tx_type="CREDIT",
                    mcc="5399",
                    category="Online Shopping",
                    category_source="demo",
                    source_type="statement",
                    source_message_id=f"demo:{year:04d}-{month:02d}:ref-{idx}",
                    account_email=DEMO_ACCOUNT,
                )
            )

    storage = SpendStorage(db_path)
    try:
        inserted, _ = storage.upsert_transactions(txs)
    finally:
        storage.close()

    return {"generated": len(txs), "inserted": inserted, "months": months}


def clear_demo_data(db_path: Path) -> int:
    """Remove ONLY demo-tagged transactions (never touches real data)."""
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute("DELETE FROM transactions WHERE account_email = ?", (DEMO_ACCOUNT,))
        deleted = cur.rowcount or 0
        conn.commit()
        return deleted
    except sqlite3.OperationalError:
        return 0
    finally:
        conn.close()
