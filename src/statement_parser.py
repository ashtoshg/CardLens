from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Optional

from dateutil import parser as date_parser

from src.models import Transaction

logger = logging.getLogger(__name__)

# Non-spend / summary / bill payment / cashback credit rows to exclude from spend
IGNORE_DESCRIPTION_PATTERNS = re.compile(
    r"\b("
    r"payment received|payment_received|billdesk|neft payment|imps payment|upi payment received|"
    r"bppy|bbps payment|bbps pmt|autopay payment|credit card payment|thank you|"
    r"fund transfer|emi conversion|conversion into emi|"
    r"opening balance|closing balance|total amount due|minimum amount due|"
    r"previous balance|statement summary|credit limit|available limit|"
    r"reward points|reward point redemption|cashback summary|cashback credit|cashback posted|intro offer|"
    r"swiggy cashback|sub ?total|grand total|"
    r"igst|cgst|sgst|surcharge waiver|fuel surcharge waiver|"
    r"late payment fee|finance charges|by transfer|to transfer|bulk posting"
    r")\b|^ift/",
    re.I,
)

CARD_LAST4_IN_TEXT = re.compile(
    r"(?:card\s*(?:no\.?|number|#)?\s*[:\-]?\s*(?:[\dxX*]{4}[\s\-]+){2,3}|XXXX[\s\-]*XXXX[\s\-]*XXXX[\s\-]*|\d{6}\*{6}|ending\s*(?:in|with)?\s*)(\d{4})\b",
    re.I,
)

# --- Bank-specific patterns ---

# 1. Axis Bank: 02/10/2026 UPI/CINEPOLIS/... ENTERTAINMENT 670.00 Dr 20.00 Cr
AXIS_LINE_RE = re.compile(
    r"^\s*(\d{2}/\d{2}/\d{4})\s+"
    r"(.+?)\s+"
    r"([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*(Dr|Cr)"
    r"(?:\s+[0-9,]+\.[0-9]{2}\s*(?:Dr|Cr))?\s*$",
    re.I,
)
AXIS_TRAILING_CAT = re.compile(
    r"\s+(?:RESTAURANTS|ENTERTAINMENT|MISCELLANEOUS|SERVICES|DEPT STORES|DEPARTMENTAL STORES|"
    r"GROCERY|GROCERIES|FUEL|TRAVEL|UTILITIES|APPAREL|ELECTRONICS|ONLINE|HOTELS|AIRLINES|"
    r"MEDICAL|HEALTHCARE|INSURANCE|EDUCATION|TELECOM|SUPERMARKETS|SHOPPING|DINING|OTHERS)\s*$",
    re.I,
)

# 2. HDFC Bank (2025/2026 layout):
#    03/10/2026| 15:31 RAZ*SWIGGYBengaluru              C 25.00 l
#    03/10/2026| 16:37 EMI MyntraBangalore     + 150   C 6,159.00 l
#    03/10/2026| 00:00 MyntraBangalore         - 30   + C 1,326.67 l
#    06/10/2026| 00:00 10% Swiggy CashBack            + C 339.40 l
HDFC_NEW_LINE_RE = re.compile(
    r"^\s*(\d{2}/\d{2}/\d{4})\s*\|\s*\d{2}:\d{2}\s+"
    r"(.+?)\s+"
    r"(?:[+-]\s*\d+\s+)?"
    r"(\+\s*)?C\s*([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*[lI|]?\s*$"
)

# 3. ICICI Bank (handles left-sidebar chart text before date + 8-14 digit serial number):
#    13%    11/10/2026 14341681397 AMAZON PAY IN GROCERY BANGALORE IN 10 212.00
#    03/10/2026 14289446294 AMAZON PAY IN E COMMERC BANGALORE -556 11,138.10 CR
ICICI_LINE_RE = re.compile(
    r"(\d{2}/\d{2}/\d{4})\s+\d{8,14}\s+"
    r"(.+?)\s+"
    r"(?:-?\d+\s+)?"
    r"([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*(CR|DR)?\s*$",
    re.I,
)

# 4. SBI Card: 04 Oct 26 UPI-RAGHUNATHA REDDY ENRI   90.00 D
SBI_LINE_RE = re.compile(
    r"^\s*(\d{2}\s+[A-Za-z]{3}\s+\d{2,4})\s+"
    r"(.+?)\s+"
    r"([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*(C|D|CR|DR)\s*$",
    re.I,
)

# 5. IDFC FIRST: "16 Aug 26  DISTRICT MOVIE TICKET  290.24 DR" OR "24/04/2026  RELIANCE RETAIL LTD Convert  46,510.48 DR"
IDFC_LINE_RE = re.compile(
    r"^\s*(\d{2}\s+[A-Za-z]{3}\s+\d{2,4}|\d{2}/\d{2}/\d{4})\s+"
    r"(.+?)\s+"
    r"(?:r\s*)?([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*(DR|CR)\s*$",
    re.I,
)

# 5b. HSBC India: "05NOV  IAP SWIGGY INSTAMART PRI Bengaluru       14,601.00" (optional CR)
HSBC_LINE_RE = re.compile(
    r"^\s*(\d{2}[A-Z]{3})\s+(.+?)\s+([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*(CR)?\s*$",
    re.I,
)
HSBC_PERIOD_RE = re.compile(
    r"\d{1,2}\s+[A-Z]{3}\s+(\d{4})\s+To\s+\d{1,2}\s+([A-Z]{3})\s+(\d{4})",
    re.I,
)

# 5c. IndusInd Bank:
#     17/06/2026 CTRLX TECHNOLOGIES P HYDERABAD IN RESTAURANTS 3 283.95 DR 03/07/2026
#     07/11/2025 BOOKMYSHOW MUMBAI IN CINEMA     1         83.78 DR   15/11/2025
#     26/06/2026 BOOK MY SHOW SMART G MUMBAI IN CINEMA 3   299.12 DR
INDUSIND_LINE_RE = re.compile(
    r"^\s*(\d{2}/\d{2}/\d{4})\s+"
    r"(.+?)\s+"
    r"([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*(DR|CR)"
    r"(?:\s+(?:\d{2}/\d{2}/\d{4}|[0-9,]+\.\d{2}\s*(?:DR|CR)|Statement\s+Date|\(including\s*Loans\)|Total\s+Outstanding.*))?\s*$",
    re.I,
)
INDUSIND_TRAILING_CAT = re.compile(
    r"\s+(?:RESTAURANTS|CINEMA|MISCELLANEOUS|GROCERY\s*&\s*SUPERMARKET|GROCERY\s*&|"
    r"RECREATION|ENTERTAINMENT|DEPARTMENTAL|APPAREL|UTILITIES|PETROL|MEDICAL|"
    r"PERSONAL\s+CARE|HOTELS\s*&\s*RESORTS|AIRLINES\s*&\s*INTERNET|ART\s*&\s*CRAFT|"
    r"CONSUMER|FOOTWEAR|MERCHANDISE|RAILWAYS|STATIONERY|TELECOMMUNICATIO\w*|TRAVEL)\s*$",
    re.I,
)

# 6. Generic fallback patterns (older HDFC, IndusInd, etc.)
GENERIC_LINE_PATTERNS = [
    re.compile(
        r"^\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\s+"
        r"(?:\d{2}:\d{2}(?::\d{2})?\s+)?"
        r"(.+?)\s+"
        r"(?:(?:INR|Rs\.?|₹)\s*)?"
        r"([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*"
        r"(CR|DR|Cr|Dr|C|D)?\s*$"
    ),
    re.compile(
        r"^\s*(\d{1,2}\s+[A-Za-z]{3}\s+\d{2,4})\s+"
        r"(.+?)\s+"
        r"(?:(?:INR|Rs\.?|₹)\s*)?"
        r"([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})\s*"
        r"(CR|DR|Cr|Dr|C|D)?\s*$"
    ),
]


def _extract_card_last4(text: str) -> str:
    m = CARD_LAST4_IN_TEXT.search(text[:4000])
    return m.group(1) if m else ""


def _parse_date(raw: str) -> Optional[date]:
    try:
        dt = date_parser.parse(raw, dayfirst=True)
        today = date.today()
        if date(2022, 12, 1) <= dt.date() <= today:
            return dt.date()
    except Exception:
        return None
    return None


def _clean_description(desc: str) -> str:
    # Strip trailing reward point columns or reference numbers
    desc = re.sub(r"\s{2,}[+-]?\s*\d+\s*$", "", desc)
    desc = re.sub(r"\s+Ref\.?\s*No\.?.*$", "", desc, flags=re.I)
    desc = re.sub(r"\s+", " ", desc).strip(" -|")
    return desc


def _make_tx(
    raw_date: str,
    raw_desc: str,
    raw_amt: str,
    tx_type: str,
    bank_display: str,
    card_last4: str,
    message_id: str,
    account_email: str,
) -> Optional[Transaction]:
    tx_date = _parse_date(raw_date)
    if not tx_date:
        return None
    desc = _clean_description(raw_desc)
    if len(desc) < 2 or IGNORE_DESCRIPTION_PATTERNS.search(desc):
        return None
    try:
        amount = float(raw_amt.replace(",", ""))
    except ValueError:
        return None
    if amount <= 0 or amount > 2_000_000:
        return None
    return Transaction(
        tx_date=tx_date,
        bank=bank_display,
        card_last4=card_last4,
        merchant_raw=desc,
        merchant_clean=desc,
        amount=amount,
        currency="INR",
        tx_type=tx_type,
        source_type="statement",
        source_message_id=message_id,
        account_email=account_email,
    )


def _parse_axis(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    txs: list[Transaction] = []
    for line in text.splitlines():
        m = AXIS_LINE_RE.match(line)
        if not m:
            continue
        raw_date, raw_desc, raw_amt, raw_crdr = m.groups()
        raw_desc = AXIS_TRAILING_CAT.sub("", raw_desc).strip()
        tx_type = "CREDIT" if raw_crdr.upper().startswith("C") else "DEBIT"
        tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
        if tx:
            txs.append(tx)
    return txs


def _parse_hdfc(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    txs: list[Transaction] = []
    for line in text.splitlines():
        m = HDFC_NEW_LINE_RE.match(line)
        if m:
            raw_date, raw_desc, plus_sign, raw_amt = m.groups()
            tx_type = "CREDIT" if plus_sign else "DEBIT"
            tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
            if tx:
                txs.append(tx)
    if txs:
        return txs
    return _parse_generic(text, bank_display, card_last4, message_id, account_email)


def _parse_icici(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    txs: list[Transaction] = []
    for line in text.splitlines():
        m = ICICI_LINE_RE.search(line)
        if not m:
            continue
        raw_date, raw_desc, raw_amt, raw_crdr = m.groups()
        tx_type = "CREDIT" if raw_crdr and raw_crdr.upper().startswith("C") else "DEBIT"
        tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
        if tx:
            txs.append(tx)
    return txs


def _get_cardholder_first_name() -> str:
    """Optionally read cardholder first_name from gitignored secrets/config.yaml (never hardcoded)."""
    try:
        from src.config_loader import PROJECT_ROOT, load_yaml

        cfg_path = PROJECT_ROOT / "secrets" / "config.yaml"
        if cfg_path.exists():
            raw = load_yaml(cfg_path)
            return str((raw.get("pdf_profile") or {}).get("first_name") or "").strip()
    except Exception:
        pass
    return ""


def _parse_sbi(
    text: str,
    bank_display: str,
    card_last4: str,
    message_id: str,
    account_email: str,
    cardholder_name: str = "",
) -> list[Transaction]:
    txs: list[Transaction] = []
    first_name = (cardholder_name or _get_cardholder_first_name()).strip()
    patterns = [r"payment", r"billdesk", r"bbps", r"cred\s*club", r"\bself\b", r"^upi-[a-z]+\s+[a-z]+$"]
    if first_name:
        patterns.append(rf"upi-{re.escape(first_name)}")
    self_upi_re = re.compile("|".join(patterns), re.I)
    for line in text.splitlines():
        m = SBI_LINE_RE.match(line)
        if not m:
            continue
        raw_date, raw_desc, raw_amt, raw_crdr = m.groups()
        # Exclude self-payment UPI credits to SBI card (e.g., UPI-<CARDHOLDER NAME> ... C)
        if raw_crdr.upper().startswith("C") and self_upi_re.search(raw_desc.strip()):
            continue
        tx_type = "CREDIT" if raw_crdr.upper().startswith("C") else "DEBIT"
        tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
        if tx:
            txs.append(tx)
    return txs


def _parse_idfc(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    txs: list[Transaction] = []
    for line in text.splitlines():
        m = IDFC_LINE_RE.match(line)
        if not m:
            continue
        raw_date, raw_desc, raw_amt, raw_crdr = m.groups()
        # Strip IDFC's "Convert" EMI-eligibility column badge
        raw_desc = re.sub(r"\s+Convert\s*$", "", raw_desc, flags=re.I).strip()
        if not raw_desc:
            continue
        tx_type = "CREDIT" if raw_crdr.upper().startswith("C") else "DEBIT"
        tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
        if tx:
            txs.append(tx)
    return txs


def _parse_hsbc(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    """Parse HSBC India PDF statements (DDMON lines with year inferred from Statement period)."""
    txs: list[Transaction] = []
    m_per = HSBC_PERIOD_RE.search(text[:3000])
    start_year = int(m_per.group(1)) if m_per else date.today().year
    end_mon = m_per.group(2).upper() if m_per else "DEC"
    end_year = int(m_per.group(3)) if m_per else date.today().year

    for line in text.splitlines():
        m = HSBC_LINE_RE.match(line)
        if not m:
            continue
        ddmon, raw_desc, raw_amt, raw_cr = m.groups()
        if re.search(r"net\s+outstanding|opening\s+balance|payment\s+received|thank\s+you", raw_desc, re.I):
            continue
        mon_str = ddmon[2:].upper()
        # Handle Dec->Jan year boundary
        yr = start_year if (start_year < end_year and mon_str == "DEC" and end_mon == "JAN") else end_year
        raw_date = f"{ddmon[:2]} {mon_str} {yr}"
        tx_type = "CREDIT" if raw_cr else "DEBIT"
        tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
        if tx:
            txs.append(tx)
    return txs


def _parse_indusind(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    """Parse IndusInd Bank PDF statements (handling optional right-sidebar text after DR/CR and '<CATEGORY> <PTS>')."""
    txs: list[Transaction] = []
    for line in text.splitlines():
        m = INDUSIND_LINE_RE.match(line)
        if not m:
            continue
        raw_date, raw_desc, raw_amt, raw_crdr = m.groups()
        raw_desc = re.sub(r"\s+-?\d+\s*$", "", raw_desc).strip()
        raw_desc = INDUSIND_TRAILING_CAT.sub("", raw_desc).strip()
        if not raw_desc:
            continue
        tx_type = "CREDIT" if raw_crdr.upper().startswith("C") else "DEBIT"
        tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
        if tx:
            txs.append(tx)
    return txs


def _parse_generic(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    txs: list[Transaction] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        for pat in GENERIC_LINE_PATTERNS:
            m = pat.match(line)
            if not m:
                continue
            raw_date, raw_desc, raw_amt, raw_crdr = m.groups()
            tx_type = "CREDIT" if raw_crdr and raw_crdr.upper().startswith("C") else "DEBIT"
            tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, card_last4, message_id, account_email)
            if tx:
                txs.append(tx)
            break
    return txs


def _parse_pnb(text: str, bank_display: str, card_last4: str, message_id: str, account_email: str) -> list[Transaction]:
    """Parse PNB Credit Card PDF statements (e.g. '21-NOV-2026 22-NOV-2026 RUPAY - 2434 The Kalki Cafe 70.00')."""
    txs: list[Transaction] = []
    pnb_re = re.compile(
        r"^\s*(\d{2}-[A-Z]{3}-\d{4})\s+\d{2}-[A-Z]{3}-\d{4}\s+"
        r"(?:RUPAY|VISA|MASTERCARD)\s*-\s*(\d{4})\s+"
        r"(.+?)\s+([0-9]{1,3}(?:,[0-9]{2,3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})"
        r"(?:\s+(Cr|Dr))?(?:\s+.*)?$",
        re.I,
    )
    for line in text.splitlines():
        m = pnb_re.match(line)
        if not m:
            continue
        raw_date, l4, raw_desc, raw_amt, raw_crdr = m.groups()
        tx_type = "CREDIT" if raw_crdr and raw_crdr.upper().startswith("C") else "DEBIT"
        tx = _make_tx(raw_date, raw_desc, raw_amt, tx_type, bank_display, l4 or card_last4, message_id, account_email)
        if tx:
            txs.append(tx)
    return txs


def parse_statement_text(
    text: str,
    bank_display: str,
    message_id: str,
    account_email: str,
    gemini_api_key: str = "",
    gemini_model: str = "gemini-3.5-flash-lite",
    gemini_enabled: bool = False,
) -> list[Transaction]:
    """Parse extracted PDF statement text using bank-specific Strategy parsers, with optional Gemini fallback."""
    card_last4 = _extract_card_last4(text)
    b = bank_display.lower()

    if "axis" in b:
        txs = _parse_axis(text, bank_display, card_last4, message_id, account_email)
    elif "hdfc" in b:
        txs = _parse_hdfc(text, bank_display, card_last4, message_id, account_email)
    elif "icici" in b:
        txs = _parse_icici(text, bank_display, card_last4, message_id, account_email)
    elif "sbi" in b:
        txs = _parse_sbi(text, bank_display, card_last4, message_id, account_email)
    elif "idfc" in b:
        txs = _parse_idfc(text, bank_display, card_last4, message_id, account_email)
    elif "hsbc" in b:
        txs = _parse_hsbc(text, bank_display, card_last4, message_id, account_email)
    elif "indusind" in b:
        txs = _parse_indusind(text, bank_display, card_last4, message_id, account_email)
    elif "pnb" in b:
        txs = _parse_pnb(text, bank_display, card_last4, message_id, account_email)
    else:
        txs = _parse_generic(text, bank_display, card_last4, message_id, account_email)

    if not txs and gemini_enabled and gemini_api_key and len(text.strip()) > 100:
        logger.info("Bank parser found 0 statement transactions for %s; trying Gemini fallback...", bank_display)
        txs = _parse_statement_with_gemini(
            text=text,
            bank_display=bank_display,
            card_last4=card_last4,
            message_id=message_id,
            account_email=account_email,
            api_key=gemini_api_key,
            model=gemini_model,
        )

    return txs


def _parse_statement_with_gemini(
    text: str,
    bank_display: str,
    card_last4: str,
    message_id: str,
    account_email: str,
    api_key: str,
    model: str,
) -> list[Transaction]:
    """Use Gemini Interactions API with structured JSON output to extract statement transactions."""
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        logger.warning("google-genai not installed; skipping Gemini statement fallback.")
        return []

    schema = {
        "type": "object",
        "properties": {
            "card_last4": {"type": "string"},
            "transactions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "date": {"type": "string", "description": "YYYY-MM-DD"},
                        "merchant": {"type": "string"},
                        "amount": {"type": "number"},
                        "tx_type": {"type": "string", "enum": ["DEBIT", "CREDIT"]},
                    },
                    "required": ["date", "merchant", "amount", "tx_type"],
                },
            },
        },
        "required": ["transactions"],
    }

    prompt = (
        "Extract all credit card purchase and refund transactions from this Indian credit card statement text. "
        "Exclude bill payments made by the cardholder (e.g., NEFT/BBPS/UPI payment received), cashback credits, "
        "opening/closing balances, and summary totals. Return dates in YYYY-MM-DD format and positive numeric amounts in INR.\n\n"
        f"STATEMENT TEXT:\n{text[:30000]}"
    )

    try:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=45000),
        )
        interaction = client.interactions.create(
            model=model,
            input=prompt,
            store=False,
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": schema,
            },
        )
        data = json.loads(interaction.output_text or "{}")
    except Exception as exc:
        logger.warning("Gemini statement extraction failed: %s", exc)
        return []

    resolved_last4 = card_last4 or str(data.get("card_last4") or "")[-4:]
    results: list[Transaction] = []
    for item in data.get("transactions", []):
        try:
            tx_date = date.fromisoformat(item["date"])
            if not (date(2022, 12, 1) <= tx_date <= date.today()):
                continue
            amount = float(item["amount"])
            merchant = str(item["merchant"]).strip()
            if not merchant or amount <= 0 or IGNORE_DESCRIPTION_PATTERNS.search(merchant):
                continue
            results.append(
                Transaction(
                    tx_date=tx_date,
                    bank=bank_display,
                    card_last4=resolved_last4,
                    merchant_raw=merchant,
                    merchant_clean=merchant,
                    amount=amount,
                    currency="INR",
                    tx_type=item.get("tx_type", "DEBIT"),
                    source_type="statement",
                    source_message_id=message_id,
                    account_email=account_email,
                )
            )
        except Exception:
            continue

    return results
