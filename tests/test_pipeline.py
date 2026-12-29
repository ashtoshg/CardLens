from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

from src.alert_parser import parse_alert_email
from src.categorizer import MerchantCategorizer
from src.config_loader import PROJECT_ROOT, build_passwords_from_profile, load_yaml
from src.models import EmailMessage, Transaction
from src.sheets_sync import SheetsSync
from src.statement_parser import parse_statement_text
from src.storage import SpendStorage


BANKS_CFG = load_yaml(PROJECT_ROOT / "config" / "banks.yaml")
MERCHANT_RULES = load_yaml(PROJECT_ROOT / "config" / "merchant_rules.yaml")


def _make_email(sender: str, subject: str, body: str, msg_id: str = "m1") -> EmailMessage:
    return EmailMessage(
        message_id=msg_id,
        account_name="personal",
        account_email="user@example.com",
        sender=sender,
        subject=subject,
        received_at=datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc),
        body_text=body,
        query_type="alert",
    )


def test_parse_hdfc_alert():
    email = _make_email(
        sender="alerts@hdfcbank.net",
        subject="Alert : Update on your HDFC Bank Credit Card",
        body="Dear Customer, Rs. 645.50 has been spent on your HDFC Bank Credit Card ending 4321 at SWIGGY BANGALORE on 18-11-2026.",
    )
    txs = parse_alert_email(email, BANKS_CFG)
    assert len(txs) == 1
    tx = txs[0]
    assert tx.bank == "HDFC Bank"
    assert tx.card_last4 == "4321"
    assert tx.amount == 645.50
    assert tx.tx_date == date(2026, 11, 18)
    assert tx.tx_type == "DEBIT"
    assert "SWIGGY" in tx.merchant_raw.upper()


def test_parse_icici_and_skip_otp():
    otp_email = _make_email(
        sender="credit_cards@icicibank.com",
        subject="OTP for your ICICI Bank Credit Card transaction",
        body="Your OTP is 123456 for Rs 500 at AMAZON.",
    )
    assert parse_alert_email(otp_email, BANKS_CFG) == []

    spend_email = _make_email(
        sender="credit_cards@icicibank.com",
        subject="Transaction alert for your ICICI Bank Credit Card",
        body="INR 2,499.00 spent on ICICI Bank Card XX9012 on 15-Nov-2026. Info: AMAZON PAY INDIA.",
    )
    txs = parse_alert_email(spend_email, BANKS_CFG)
    assert len(txs) == 1
    assert txs[0].bank == "ICICI Bank"
    assert txs[0].card_last4 == "9012"
    assert txs[0].amount == 2499.00
    assert txs[0].tx_date == date(2026, 11, 15)


def test_parse_statement_text_and_exclude_bill_payment():
    sample_pdf_text = """
    HDFC BANK CREDIT CARD STATEMENT
    Card No: 4321 XXXX XXXX 4321
    Date        Description                                   Amount
    05/11/2026  SWIGGY INSTAMART BENGALURU                    842.00
    07/11/2026  INDIAN OIL PETROL PUMP                       2,500.00
    08/11/2026  NEFT PAYMENT RECEIVED                       15,000.00 Cr
    10/11/2026  INDIGO AIRLINES GURGAON                      6,450.00
    12/11/2026  AMAZON REFUND                                  499.00 Cr
    """
    txs = parse_statement_text(
        text=sample_pdf_text,
        bank_display="HDFC Bank",
        message_id="stmt1",
        account_email="user@example.com",
    )
    assert len(txs) == 4  # NEFT PAYMENT RECEIVED must be excluded
    assert txs[0].card_last4 == "4321"
    assert txs[0].amount == 842.00
    assert txs[1].amount == 2500.00
    assert txs[2].amount == 6450.00
    assert txs[3].tx_type == "CREDIT"
    assert txs[3].amount == 499.00


def test_categorizer_rules_and_specificity():
    cat = MerchantCategorizer(merchant_rules=MERCHANT_RULES, gemini_enabled=False)

    # Swiggy Instamart should match Groceries (5411), NOT generic Swiggy Dining (5812)
    r1 = cat.categorize("RAZORPAY*SWIGGY INSTAMART BENGALURU")
    assert r1.mcc == "5411"
    assert r1.category == "Groceries & Quick Commerce"

    r2 = cat.categorize("SWIGGY BANGALORE IN")
    assert r2.mcc == "5812"
    assert r2.category == "Dining & Food Delivery"

    r3 = cat.categorize("INDIAN OIL CORPORATION")
    assert r3.mcc == "5541"
    assert r3.category == "Fuel"

    r4 = cat.categorize("LOCAL UNKNOWN KIRANA SHOP")
    assert r4.mcc == "5999"
    assert r4.category == "Other"


def test_storage_reconciliation_between_alert_and_statement(tmp_path: Path):
    storage = SpendStorage(tmp_path / "test.db")
    try:
        alert_tx = Transaction(
            tx_date=date(2026, 11, 10),
            bank="HDFC Bank",
            card_last4="4321",
            merchant_raw="SWIGGY BANGALORE",
            merchant_clean="SWIGGY",
            amount=645.50,
            tx_type="DEBIT",
            mcc="5812",
            category="Dining & Food Delivery",
            source_type="alert",
            source_message_id="alert_1",
            account_email="user@example.com",
        )
        ins, rec = storage.upsert_transactions([alert_tx])
        assert (ins, rec) == (1, 0)

        # Monthly statement arrives 1 day later with settlement date Nov 11
        stmt_tx = Transaction(
            tx_date=date(2026, 11, 11),
            bank="HDFC Bank",
            card_last4="4321",
            merchant_raw="SWIGGY INDIA PVT LTD",
            merchant_clean="SWIGGY INDIA PVT LTD",
            amount=645.50,
            tx_type="DEBIT",
            mcc="5812",
            category="Dining & Food Delivery",
            source_type="statement",
            source_message_id="stmt_1",
            account_email="user@example.com",
        )
        ins2, rec2 = storage.upsert_transactions([stmt_tx])
        assert ins2 == 1
        assert rec2 == 1  # Alert reconciled!

        active = storage.get_active_transactions()
        assert len(active) == 1
        assert active[0].source_type == "statement"
    finally:
        storage.close()


def test_monthly_summary_builder():
    by_month = {
        "2026-10": [
            Transaction(date(2026, 10, 5), "HDFC Bank", "4321", "SWIGGY", "SWIGGY", 1000.0, category="Dining & Food Delivery"),
            Transaction(date(2026, 10, 8), "ICICI Bank", "9012", "AMAZON", "AMAZON", 2000.0, category="Online Shopping"),
        ],
        "2026-11": [
            Transaction(date(2026, 11, 2), "HDFC Bank", "4321", "SWIGGY", "SWIGGY", 500.0, category="Dining & Food Delivery"),
            Transaction(date(2026, 11, 4), "HDFC Bank", "4321", "SWIGGY REFUND", "SWIGGY", 100.0, tx_type="CREDIT", category="Dining & Food Delivery"),
        ],
    }
    rows = SheetsSync._build_summary_rows(by_month)
    assert rows[0] == ["Category Spend (INR)", "2026-10", "2026-11", "Total", "Monthly Avg"]
    # Dining: Oct=1000, Nov=400 (500-100), Total=1400, Avg=700
    assert ["Dining & Food Delivery", 1000.0, 400.0, 1400.0, 700.0] in rows
    assert ["TOTAL SPEND", 3000.0, 400.0, 3400.0, 1700.0] in rows


def test_auto_pdf_password_generation():
    profile = {
        "first_name": "Rahul",
        "last_name": "Sharma",
        "dob": "1999-05-14",
        "mobile_last4": "6789",
        "pan": "ABCDE1234F",
        "card_last4_list": ["4321"],
    }
    pwds = build_passwords_from_profile(profile, bank_key="sbi", extra_card_last4s=["9012"])
    # HDFC / Axis: RAHU1405, RAHU140599, RAHU4321
    assert "RAHU1405" in pwds
    assert "RAHU140599" in pwds
    assert "RAHU4321" in pwds
    # ICICI / Kotak / IndusInd: rahu1405
    assert "rahu1405" in pwds
    # SBI Card: DDMMYYYY + card last4 (both from profile and email-extracted)
    assert "140519994321" in pwds
    assert "140519999012" in pwds
    # IDFC FIRST: DDMM
    assert "1405" in pwds
    # OneCard / PAN fallback
    assert "ABCDE1234F" in pwds


def test_bank_specific_statement_parsers():
    # Axis: two amount columns (spend Dr + cashback Cr)
    axis_text = """
    652984******9876 400,000.00 395,842.00
    02/10/2026 UPI/CINEPOLIS/CINEPOLIS@YBL ENTERTAINMENT 670.00 Dr 20.00 Cr
    03/10/2026 UPI/SENDHOOR COFFEE RESTAURANTS 105.00 Dr 3.00 Cr
    06/10/2026 BBPS PAYMENT RECEIVED 5,526.00 Cr 0.00 Dr
    27/10/2026 CASHBACK CREDIT OCT26 100.00 Cr 0.00 Dr
    """
    axis_txs = parse_statement_text(axis_text, "Axis - SuperMoney RuPay", "a1", "e@x")
    assert len(axis_txs) == 2
    assert axis_txs[0].amount == 670.0 and axis_txs[0].tx_type == "DEBIT"
    assert axis_txs[1].amount == 105.0 and axis_txs[1].tx_type == "DEBIT"
    assert axis_txs[0].card_last4 == "9876"

    # HDFC 2026 new layout: pipe after date, C = ₹, + C = CREDIT
    hdfc_text = """
    03/10/2026| 16:37 EMI MyntraBangalore     + 150   C 6,159.00 l
    03/10/2026| 00:00 MyntraBangalore         - 30   + C 1,326.67 l
    04/10/2026| 20:33 OWNLYBengaluru          + 5     C 228.89 l
    06/10/2026| 00:00 10% Swiggy CashBack           + C 339.40 l
    06/10/2026| 13:45 BPPY PYMT MK216279            + C 1,972.00 l
    """
    hdfc_txs = parse_statement_text(hdfc_text, "HDFC - Regalia Gold", "h1", "e@x")
    assert len(hdfc_txs) == 3
    assert hdfc_txs[0].amount == 6159.0 and hdfc_txs[0].tx_type == "DEBIT"
    assert hdfc_txs[1].amount == 1326.67 and hdfc_txs[1].tx_type == "CREDIT"
    assert hdfc_txs[2].amount == 228.89 and hdfc_txs[2].tx_type == "DEBIT"

    # ICICI: left-sidebar pie chart prefix before date + serial number + points
    icici_text = """
    02/10/2026 14283153750 AMAZON PAY IN E COMMERC BANGALORE 558 11,167.10
    13%    11/10/2026 14341681397 AMAZON PAY IN GROCERY BANGALORE IN 10 212.00
    Apparel/Grocery-13% Others-87% 20/10/2026 14409202716 AMAZON PAY IN E COMMERC BANGALORE 12 249.00
    03/10/2026 14289446294 AMAZON PAY IN E COMMERC BANGALORE -556 11,138.10 CR
    """
    icici_txs = parse_statement_text(icici_text, "ICICI - Amazon Pay", "i1", "e@x")
    assert len(icici_txs) == 4
    assert [t.amount for t in icici_txs] == [11167.10, 212.00, 249.00, 11138.10]
    assert icici_txs[3].tx_type == "CREDIT"

    # SBI Card: DD MMM YY + D/C
    sbi_text = """
    02 Oct 26 REWARD POINT REDEMPTION - CREDIT IN RS 2,000.00 C
    24 Oct 26 UPI-RAHUL SHARMA                     1,842.00 C
    05 Oct 26 UPI-CONFIRM TICKET                   1,426.00 D
    """
    sbi_txs = parse_statement_text(sbi_text, "SBI - PhonePe SELECT", "s1", "e@x")
    assert len(sbi_txs) == 1
    assert sbi_txs[0].amount == 1426.0 and sbi_txs[0].tx_type == "DEBIT"


