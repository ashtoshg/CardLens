from __future__ import annotations

import re
from datetime import date, datetime
from typing import Optional

from dateutil import parser as date_parser

from src.models import EmailMessage, Transaction
from src.pdf_parser import detect_bank_key

# Common non-spend / promotional / OTP / bill-payment subjects to skip
SKIP_SUBJECT_PATTERNS = [
    r"\botp\b",
    r"one time password",
    r"payment received",
    r"thank you for your payment",
    r"bill payment confirmation",
    r"statement is ready",
    r"e-statement",
    r"credit card statement",
    r"offer",
    r"reward points",
    r"limit enhancement",
    r"due date reminder",
    r"autopay",
    r"declined",
    r"unsuccessful",
    r"incorrect cvv",
    r"credited within 48 hours",
    r"\bdebit\s*card\b",
]

# Amount extraction patterns (INR / Rs. / ₹)
# Put comma-grouped pattern (requiring at least one comma) before uncomma'd digits so 4+ digit
# uncomma'd amounts like "INR 5480.00" are never truncated to 3 digits ("548").
AMOUNT_PATTERNS = [
    re.compile(r"(?:INR|Rs\.?|₹)\s*((?:[0-9]{1,3}(?:,[0-9]{2,3})+|[0-9]+)(?:\.[0-9]{1,2})?)", re.I),
    re.compile(r"amount\s*(?:of|:)?\s*(?:INR|Rs\.?|₹)?\s*((?:[0-9]{1,3}(?:,[0-9]{2,3})+|[0-9]+)(?:\.[0-9]{1,2})?)", re.I),
]

# Card last 4 digits patterns
CARD_PATTERNS = [
    re.compile(r"(?:card|a/c|ending|no\.?|number|xx|x{2,4}|\*{2,4})\s*(?:ending\s*(?:with|in)?\s*)?(?:xx+|x+|\*+)?\s*(\d{4})\b", re.I),
    re.compile(r"(?:XX|xx|\*\*)\s*(\d{4})\b"),
]

# Merchant extraction patterns across HDFC, ICICI, Axis, SBI, IDFC, Kotak, IndusInd, HSBC, OneCard, Amex
MERCHANT_PATTERNS = [
    re.compile(r"(?:spent|used|debited|charged|transacted|purchase|transaction)\s+(?:of\s+)?(?:INR|Rs\.?|₹)?\s*[0-9,]+(?:\.\d{1,2})?\s+(?:at|on|towards|to)\s+([A-Za-z0-9 &*._/'-]{2,60}?)(?:\s+on\s+\d|\s+dated|\s+via|\s+using|\s+with|\s+for\s+INR|\.|,|\n|$)", re.I),
    re.compile(r"(?:at|towards)\s+([A-Za-z0-9 &*._/'-]{2,60}?)\s+on\s+(?:\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}\s+[A-Za-z]{3})", re.I),
    re.compile(r"merchant\s*(?:name)?\s*[:\-]\s*([A-Za-z0-9 &*._/'-]{2,60}?)(?:\n|\.|,|$)", re.I),
    re.compile(r"info\s*[:\-]\s*([A-Za-z0-9 &*._/'-]{2,60}?)(?:\n|\.|,|$)", re.I),
    re.compile(r"(?:at|to)\s+([A-Z0-9][A-Za-z0-9 &*._/'-]{2,50}?)(?:\s+on\s+|\s+has\s+been|\.|,|\n|$)"),
]

DATE_PATTERNS = [
    re.compile(r"\bon\s+(\d{1,2}[-/\s](?:[A-Za-z]{3,9}|\d{1,2})[-/\s]\d{2,4})\b", re.I),
    re.compile(r"date\s*(?:& time)?\s*[:\-]\s*(\d{1,2}[-/\s](?:[A-Za-z]{3,9}|\d{1,2})[-/\s]\d{2,4})", re.I),
]

CREDIT_HINTS = re.compile(r"\b(refund|reversed|reversal|credited back|cashback credited)\b", re.I)
DEBIT_HINTS = re.compile(r"\b(spent|debited|charged|purchase|used|transaction|paid|authorized|authorised)\b", re.I)


def _clean_whitespace(text: str) -> str:
    return re.sub(r"[ \t]+", " ", text).strip()


def _parse_amount(text: str) -> Optional[float]:
    for pat in AMOUNT_PATTERNS:
        m = pat.search(text)
        if m:
            raw = m.group(1).replace(",", "")
            try:
                val = float(raw)
                if 0.01 <= val <= 50_000_000:
                    return val
            except ValueError:
                continue
    return None


def _parse_card_last4(text: str) -> str:
    for pat in CARD_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return ""


def _parse_tx_date(text: str, fallback_dt: datetime) -> date:
    for pat in DATE_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                parsed = date_parser.parse(m.group(1), dayfirst=True)
                # Guard against absurd years
                if 2015 <= parsed.year <= 2035:
                    return parsed.date()
            except Exception:
                continue
    return fallback_dt.date()


def _parse_merchant(text: str) -> str:
    for pat in MERCHANT_PATTERNS:
        m = pat.search(text)
        if m:
            candidate = _clean_whitespace(m.group(1)).strip(" -:,.*")
            # Avoid capturing generic words like "your credit card"
            if len(candidate) >= 2 and not re.match(r"^(your|the|card|credit|hdfc|icici|axis|sbi)\b", candidate, re.I):
                return candidate
    return ""


def parse_alert_email(email: EmailMessage, banks_config: dict) -> list[Transaction]:
    """Parse a credit card transaction alert email into 0 or 1 Transaction."""
    subj_l = (email.subject or "").lower()
    for skip_pat in SKIP_SUBJECT_PATTERNS:
        if re.search(skip_pat, subj_l):
            return []

    combined = f"{email.subject}\n{email.body_text}"
    if not (DEBIT_HINTS.search(combined) or CREDIT_HINTS.search(combined)):
        return []

    amount = _parse_amount(combined)
    if amount is None:
        return []

    merchant = _parse_merchant(combined)
    if not merchant:
        return []

    _, bank_display = detect_bank_key(email.sender, email.subject, email.body_text, banks_config)
    card_last4 = _parse_card_last4(combined)
    # Resolve specific card name from card_last4_map (if configured in secrets/config.yaml or passed via banks_config)
    if card_last4:
        last4_map = (banks_config or {}).get("_last4_map") or {}
        if not last4_map:
            try:
                from src.config_loader import PROJECT_ROOT, load_yaml
                cfg_p = PROJECT_ROOT / "secrets" / "config.yaml"
                if cfg_p.exists():
                    last4_map = (load_yaml(cfg_p) or {}).get("card_last4_map") or {}
            except Exception:
                last4_map = {}
        mapped = last4_map.get(str(card_last4)) or last4_map.get(int(card_last4) if card_last4.isdigit() else "")
        if mapped:
            bank_display = str(mapped)
    tx_date = _parse_tx_date(combined, email.received_at)
    tx_type = "CREDIT" if CREDIT_HINTS.search(combined) and not re.search(r"\bspent\b", combined, re.I) else "DEBIT"

    return [
        Transaction(
            tx_date=tx_date,
            bank=bank_display,
            card_last4=card_last4,
            merchant_raw=merchant,
            merchant_clean=merchant,
            amount=amount,
            currency="INR",
            tx_type=tx_type,
            source_type="alert",
            source_message_id=email.message_id,
            account_email=email.account_email,
        )
    ]
