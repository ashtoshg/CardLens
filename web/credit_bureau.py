from __future__ import annotations

import io
import logging
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from pypdf import PdfReader, PdfWriter

from src.config_loader import PROJECT_ROOT
from src.pdf_parser import extract_text_from_pdf

logger = logging.getLogger("cardlens_bureau")

BUREAUS = ["CIBIL", "Experian", "CRIF High Mark", "Equifax"]
BUREAU_PDF_DIR = PROJECT_ROOT / "data" / "bureau_reports"

_BUREAU_PRIORITY = {"CIBIL": 4, "Experian": 3, "CRIF High Mark": 2, "Equifax": 1}

_KNOWN_ACCOUNT_TYPES = (
    "Loan Against Shares/Securities",
    "Loan Against Bank Deposits",
    "Commercial Vehicle Loan",
    "Consumer Durable Loan",
    "Short Term Personal Loan",
    "Loan Against Property",
    "Corporate Credit Card",
    "Secured Credit Card",
    "Two-Wheeler Loan",
    "Two Wheeler Loan",
    "Kisan Credit Card",
    "Microfinance Loan",
    "Education Loan",
    "Personal Loan",
    "Consumer Loan",
    "Business Loan",
    "Property Loan",
    "Housing Loan",
    "Used Car Loan",
    "Vehicle Loan",
    "Tractor Loan",
    "Credit Cards",
    "Credit Card",
    "Cash Credit",
    "Home Loan",
    "Auto Loan",
    "Gold Loan",
    "Staff Loan",
    "Fleet Card",
    "Overdraft",
    "Car Loan",
    "Other",
)
_KNOWN_ACCOUNT_TYPE_RE = re.compile(
    r"\b(" + "|".join(re.escape(t) for t in _KNOWN_ACCOUNT_TYPES) + r")\b",
    re.I,
)

_ENQ_PURPOSES_RE = (
    r"Secured\s+Credit\s+Card|Credit\s+Card|Personal\s+Loan|Consumer\s+Loan|"
    r"Auto\s+Loan|Housing\s+Loan|Home\s+Loan|Education\s+Loan|Gold\s+Loan|"
    r"Two[- ]Wheeler\s+Loan|Business\s+Loan|Property\s+Loan|Overdraft|Other"
)


@dataclass
class BureauAccount:
    lender: str = ""
    account_type: str = ""
    is_active: bool = True
    is_secured: bool = False
    is_revolving: bool = True
    credit_limit: float = 0.0
    high_credit: float = 0.0
    sanctioned_amount: float = 0.0
    current_balance: float = 0.0
    amount_overdue: float = 0.0
    date_opened: str = ""
    date_closed: str = ""
    late_marks: int = 0
    on_time_months: int = 0
    has_collateral: bool = False
    adverse_status: bool = False


@dataclass
class BureauReport:
    bureau: str
    report_date: str
    score: int
    total_accounts: int = 0
    active_accounts: int = 0
    total_limit: float = 0.0
    total_balance: float = 0.0
    utilization_pct: float = 0.0
    enquiries_6m: int = 0
    enquiries_12m: int = 0
    oldest_account_date: str = ""
    late_payments: int = 0
    source: str = "pdf-upload"
    filename: str = ""
    stored_pdf: str = ""
    secured_accounts: int = 0
    unsecured_accounts: int = 0
    secured_total: int = 0
    unsecured_total: int = 0
    revolving_active: int = 0
    installment_active: int = 0
    installment_total: int = 0
    oldest_active_date: str = ""
    avg_active_age_years: float = 0.0
    on_time_months: int = 0
    mix_breakdown: str = ""


@dataclass
class BureauEnquiry:
    bureau: str
    enquiry_date: str
    institution: str
    purpose: str = "Credit Card / Loan"
    amount: float = 0.0


_MIGRATION_COLUMNS: list[tuple[str, str]] = [
    ("stored_pdf", "TEXT DEFAULT ''"),
    ("secured_accounts", "INTEGER DEFAULT 0"),
    ("unsecured_accounts", "INTEGER DEFAULT 0"),
    ("secured_total", "INTEGER DEFAULT 0"),
    ("unsecured_total", "INTEGER DEFAULT 0"),
    ("revolving_active", "INTEGER DEFAULT 0"),
    ("installment_active", "INTEGER DEFAULT 0"),
    ("installment_total", "INTEGER DEFAULT 0"),
    ("oldest_active_date", "TEXT DEFAULT ''"),
    ("avg_active_age_years", "REAL DEFAULT 0"),
    ("on_time_months", "INTEGER DEFAULT 0"),
    ("mix_breakdown", "TEXT DEFAULT ''"),
]


def ensure_bureau_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS credit_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bureau TEXT NOT NULL,
            report_date TEXT NOT NULL,
            score INTEGER NOT NULL,
            total_accounts INTEGER DEFAULT 0,
            active_accounts INTEGER DEFAULT 0,
            total_limit REAL DEFAULT 0,
            total_balance REAL DEFAULT 0,
            utilization_pct REAL DEFAULT 0,
            enquiries_6m INTEGER DEFAULT 0,
            enquiries_12m INTEGER DEFAULT 0,
            oldest_account_date TEXT DEFAULT '',
            late_payments INTEGER DEFAULT 0,
            source TEXT DEFAULT 'pdf-upload',
            filename TEXT DEFAULT '',
            stored_pdf TEXT DEFAULT '',
            secured_accounts INTEGER DEFAULT 0,
            unsecured_accounts INTEGER DEFAULT 0,
            secured_total INTEGER DEFAULT 0,
            unsecured_total INTEGER DEFAULT 0,
            revolving_active INTEGER DEFAULT 0,
            installment_active INTEGER DEFAULT 0,
            installment_total INTEGER DEFAULT 0,
            oldest_active_date TEXT DEFAULT '',
            avg_active_age_years REAL DEFAULT 0,
            on_time_months INTEGER DEFAULT 0,
            mix_breakdown TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(bureau, report_date, score)
        )
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(credit_reports)").fetchall()}
    for col_name, col_def in _MIGRATION_COLUMNS:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE credit_reports ADD COLUMN {col_name} {col_def}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS credit_enquiries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bureau TEXT NOT NULL,
            enquiry_date TEXT NOT NULL,
            institution TEXT NOT NULL,
            purpose TEXT DEFAULT 'Credit Card / Loan',
            amount REAL DEFAULT 0,
            UNIQUE(bureau, enquiry_date, institution)
        )
        """
    )
    conn.commit()


def build_bureau_passwords(
    first_name: str = "",
    dob: str = "",
    pan: str = "",
    mobile_last4: str = "",
    custom_password: str = "",
    report_ref_date: Optional[date] = None,
) -> list[str]:
    """Generate common Indian credit bureau PDF password combinations (CIBIL, Experian, CRIF, Equifax)."""
    pwds: list[str] = []
    if custom_password.strip():
        pwds.append(custom_password.strip())

    clean_pan = re.sub(r"[^A-Za-z0-9]", "", pan or "")
    if clean_pan:
        pwds.extend([clean_pan.upper(), clean_pan.lower()])

    clean_name = re.sub(r"[^A-Za-z]", "", first_name or "")
    m4 = re.sub(r"\D", "", mobile_last4 or "")[-4:]
    digits = re.sub(r"\D", "", dob or "")
    dd, mm, yyyy = "", "", ""
    if len(digits) == 8:
        if digits.startswith(("19", "20")):
            yyyy, mm, dd = digits[:4], digits[4:6], digits[6:8]
        else:
            dd, mm, yyyy = digits[:2], digits[2:4], digits[4:8]

    if dd and mm and yyyy:
        pwds.extend([f"{dd}{mm}{yyyy}", f"{dd}{mm}{yyyy[2:]}", f"{dd}-{mm}-{yyyy}", f"{yyyy}{mm}{dd}"])
        if len(clean_name) >= 4:
            f4 = clean_name[:4]
            pwds.extend(
                [
                    f"{f4.upper()}{dd}{mm}",
                    f"{f4.lower()}{dd}{mm}",
                    f"{f4.title()}{dd}{mm}",
                    f"{f4.upper()}{dd}{mm}{yyyy}",
                    f"{f4.lower()}{dd}{mm}{yyyy}",
                    f"{f4.upper()}{yyyy}",
                    f"{f4.lower()}{yyyy}",
                ]
            )
    if m4:
        if len(clean_name) >= 4:
            f4 = clean_name[:4]
            pwds.extend([f"{f4.upper()}{m4}", f"{f4.lower()}{m4}", f"{f4.title()}{m4}"])
        ref = report_ref_date or date.today()
        months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        for yr in (ref.year, ref.year - 1):
            for mon in months:
                pwds.append(f"{m4}{mon}{yr}")
    if clean_name and clean_pan:
        pwds.append(f"{clean_name[:4].upper()}{clean_pan[-4:].upper()}")
    if clean_pan and m4:
        pwds.extend([f"{clean_pan[-4:].upper()}{m4}", f"{clean_pan[-4:].lower()}{m4}"])

    seen: set[str] = set()
    return [p for p in pwds if p and not (p in seen or seen.add(p))]


def _parse_any_date(raw: str) -> Optional[str]:
    raw = raw.strip()
    if re.fullmatch(r"(?:19|20)\d{6}", raw):
        try:
            return datetime.strptime(raw, "%Y%m%d").date().isoformat()
        except ValueError:
            return None
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _detect_bureau(text: str, filename: str = "") -> str:
    combined = f"{filename}\n{text[:4000]}".lower()
    if "transunion" in combined or "cibil" in combined:
        return "CIBIL"
    if "experian" in combined:
        return "Experian"
    if "crif" in combined or "high mark" in combined or "highmark" in combined:
        return "CRIF High Mark"
    if "equifax" in combined:
        return "Equifax"
    return "CIBIL"


def _to_float(raw: str) -> float:
    try:
        return float(re.sub(r"[^0-9.]", "", raw))
    except ValueError:
        return 0.0


def _normalize_lender(raw: str) -> str:
    """Normalize lender names across CIBIL/Experian/Equifax for shared-limit & enquiry dedup."""
    s = (raw or "").upper()
    s = re.sub(r"[^A-Z0-9 ]+", " ", s)
    # Collapse common bank brand aliases
    aliases = [
        ("HDFC", "hdfc"),
        ("ICICI", "icici"),
        ("AXIS", "axis"),
        ("SBI", "sbi"),
        ("STATE BANK", "sbi"),
        ("IDFC", "idfcfirst"),
        ("INDUSIND", "indusind"),
        ("HSBC", "hsbc"),
        ("KOTAK", "kotak"),
        ("YES BANK", "yesbank"),
        ("FEDERAL", "federal"),
        ("PUNJAB NATIONAL", "pnb"),
        ("PNB", "pnb"),
        ("AMEX", "amex"),
        ("AMERICAN EXPRESS", "amex"),
        ("BOBCARD", "bob"),
        ("BANK OF BARODA", "bob"),
        ("RBL", "rbl"),
        ("STANDARD CHARTERED", "scb"),
        ("AU SMALL", "aubank"),
        ("ONE CARD", "onecard"),
        ("SBM", "sbm"),
    ]
    for needle, canon in aliases:
        if needle in s:
            return canon
    # Strip boilerplate suffixes
    s = re.sub(r"\b(BANK|LIMITED|LTD|PRIVATE|PVT|INDIA|FINANCIAL|SERVICES|CARDS?|PAYMENT)\b", "", s)
    return re.sub(r"\s+", "", s).lower() or "unknown"


def _classify_account_type(account_type: str, has_collateral: bool = False) -> tuple[bool, bool]:
    """Return (is_secured, is_revolving) following Indian bureau (CIBIL/Experian/Equifax) definitions."""
    at = (account_type or "").strip().lower()
    is_revolving = any(
        kw in at
        for kw in ("credit card", "credit cards", "overdraft", "cash credit", "line of credit", "fleet card")
    )
    is_secured = bool(has_collateral)
    if not is_secured and "unsecured" not in at:
        secured_keywords = (
            "secured",
            "housing",
            "home loan",
            "mortgage",
            "auto",
            "vehicle",
            "two-wheeler",
            "two wheeler",
            "car loan",
            "tractor",
            "gold loan",
            "property",
            "lap",
            "against",
            "deposit",
            "shares",
            "securities",
            "kisan",
            "pledge",
            "hypothec",
        )
        is_secured = any(kw in at for kw in secured_keywords)
    return is_secured, is_revolving


def _canonical_type_label(account_type: str, is_secured: bool, is_revolving: bool) -> str:
    at = (account_type or "").strip().lower()
    if "secured" in at and "credit card" in at:
        return "Secured Credit Card"
    if "credit card" in at:
        return "Secured Credit Card" if is_secured else "Credit Card"
    if "housing" in at or "home loan" in at:
        return "Home Loan"
    if "auto" in at or "car loan" in at or "vehicle" in at:
        return "Auto Loan"
    if "two-wheeler" in at or "two wheeler" in at:
        return "Two-Wheeler Loan"
    if "gold" in at:
        return "Gold Loan"
    if "education" in at:
        return "Education Loan"
    if "personal" in at:
        return "Personal Loan"
    if "consumer" in at:
        return "Consumer Loan"
    if "property" in at or "lap" in at:
        return "Loan Against Property"
    if "business" in at:
        return "Business Loan"
    if "overdraft" in at or "cash credit" in at:
        return "Secured Overdraft" if is_secured else "Overdraft"
    if is_revolving:
        return "Secured Revolving" if is_secured else "Credit Card"
    return "Secured Loan" if is_secured else "Installment Loan"


def _tally_dpd_tokens(tokens: list[str]) -> tuple[int, int]:
    """Return (on_time_months, late_marks) from DPD/status row tokens."""
    on_time = 0
    late = 0
    clean_tokens = {"0", "00", "000", "STD", "S", "NEW", "CLSD", "N"}
    skip_tokens = {"-", "--", "---", "*", "XXX", "NA", "N/A", "NNN"}
    adverse_tokens = {"SMA", "SUB", "DBT", "LSS", "WOF", "SET", "M", "B", "D", "L", "SFWO", "WDWO", "FPD"}
    for raw in tokens:
        tok = raw.strip().upper()
        if not tok or tok in skip_tokens:
            continue
        if tok in clean_tokens:
            on_time += 1
        elif tok in adverse_tokens:
            late += 1
        elif tok.isdigit():
            if int(tok) == 0:
                on_time += 1
            elif int(tok) <= 999:
                late += 1
    return on_time, late


def _parse_cibil_accounts(text: str) -> list[BureauAccount]:
    lines = text.splitlines()
    member_anchors = [i for i, ln in enumerate(lines) if "(MEMBER NAME)" in ln.upper()]
    if not member_anchors:
        return []

    # Locate the header line (above `(MEMBER NAME)`, skipping page breaks/blanks) for each account
    header_indices: list[int] = []
    for m_idx in member_anchors:
        hdr = m_idx - 1
        for k in range(m_idx - 1, max(-1, m_idx - 9), -1):
            s = lines[k].strip()
            if not s or "PAGE BREAK" in s.upper() or s.upper() in ("ACCOUNT INFORMATION", "CIBIL REPORT"):
                continue
            hdr = k
            break
        header_indices.append(hdr)

    accounts: list[BureauAccount] = []
    for pos, m_idx in enumerate(member_anchors):
        hdr_idx = header_indices[pos]
        end_idx = header_indices[pos + 1] if pos + 1 < len(header_indices) else len(lines)
        header_line = lines[hdr_idx].strip()
        block_lines = lines[m_idx:end_idx]
        block = "\n".join(block_lines)
        # Truncate before Enquiry / End of report if this is the final account
        for stop_marker in ("ENQUIRY INFORMATION", "END OF CREDIT INFORMATION"):
            sp = block.upper().find(stop_marker)
            if sp != -1:
                block = block[:sp]

        lender = ""
        acct_type = "Credit Card"
        m_t = _KNOWN_ACCOUNT_TYPE_RE.search(header_line)
        if m_t:
            acct_type = m_t.group(1).strip()
            lender = header_line[: m_t.start()].strip()
        else:
            parts = re.split(r"\s{2,}", header_line)
            if parts:
                lender = parts[0].strip()
            if len(parts) >= 2:
                acct_type = parts[1].strip()

        def _grab_num(label: str) -> float:
            m = re.search(rf"{label}[ \t]+(?:Rs\.?|INR|₹)?[ \t]*([0-9,]+(?:\.\d+)?)\b", block, re.I)
            return _to_float(m.group(1)) if m else 0.0

        credit_limit = _grab_num(r"CREDIT[ \t]+LIMIT")
        high_credit = _grab_num(r"HIGH[ \t]+CREDIT")
        sanctioned_amount = _grab_num(r"SANCTIONED[ \t]+AMOUNT")
        current_balance = _grab_num(r"CURRENT[ \t]+BALANCE")
        amount_overdue = _grab_num(r"AMOUNT[ \t]+OVERDUE")

        date_opened = ""
        m_do = re.search(
            r"DATE[ \t]+OPENED(?:/DISBURSED)?[ \t]+(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2}|\d{2}-[A-Za-z]{3}-\d{4})",
            block,
            re.I,
        )
        if m_do:
            date_opened = _parse_any_date(m_do.group(1)) or ""

        date_closed = ""
        m_dc = re.search(
            r"DATE[ \t]+CLOSED[ \t]+(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2}|\d{2}-[A-Za-z]{3}-\d{4})",
            block,
            re.I,
        )
        if m_dc:
            date_closed = _parse_any_date(m_dc.group(1)) or ""

        has_collateral = False
        if _grab_num(r"VALUE[ \t]+OF[ \t]+COLLATERAL") > 0:
            has_collateral = True
        m_ct = re.search(r"TYPE[ \t]+OF[ \t]+COLLATERAL[ \t]+([^\n]+?)(?:[ \t]{2,}|CREDIT[ \t]+FACILITY|$)", block, re.I | re.M)
        if m_ct:
            ct_val = m_ct.group(1).strip(" -")
            if ct_val and ct_val.lower() not in ("no collateral", "none", "na", "n/a"):
                has_collateral = True

        adverse = (
            _grab_num(r"WRITTEN-OFF[ \t]+AMOUNT\(TOTAL\)") > 0
            or _grab_num(r"SETTLEMENT[ \t]+AMOUNT") > 0
        )
        m_sf = re.search(r"SUIT[ \t]+FILED[ \t]*/[ \t]*WILFUL[ \t]+DEFAULT[ \t]+([^\n]+)", block, re.I)
        if m_sf:
            sf_val = m_sf.group(1).strip(" -").lower()
            if sf_val and not sf_val.startswith("no ") and sf_val not in ("none", "na", "0"):
                adverse = True

        on_time, late = 0, 0
        in_dpd = False
        for bl in block.splitlines():
            up = bl.upper()
            if "MONTH/YEAR" in up:
                in_dpd = True
                continue
            if "COLLATERAL" in up:
                in_dpd = False
                continue
            if in_dpd:
                m_yr = re.match(r"^\s*(?:19|20)\d{2}\s+(.+)$", bl)
                if m_yr:
                    ot, lt = _tally_dpd_tokens(m_yr.group(1).split())
                    on_time += ot
                    late += lt

        if amount_overdue > 0 or adverse:
            late = max(late, 1)

        is_secured, is_revolving = _classify_account_type(acct_type, has_collateral)
        accounts.append(
            BureauAccount(
                lender=lender,
                account_type=acct_type,
                is_active=not bool(date_closed),
                is_secured=is_secured,
                is_revolving=is_revolving,
                credit_limit=credit_limit,
                high_credit=high_credit,
                sanctioned_amount=sanctioned_amount,
                current_balance=current_balance,
                amount_overdue=amount_overdue,
                date_opened=date_opened,
                date_closed=date_closed,
                late_marks=late,
                on_time_months=on_time,
                has_collateral=has_collateral,
                adverse_status=adverse,
            )
        )
    return accounts


def _parse_experian_accounts(text: str) -> list[BureauAccount]:
    lines = text.splitlines()
    # Find detailed account section headers: "<ACCOUNT TYPE>   <Lender Name>   Acct <N>"
    detail_start = 0
    for i, ln in enumerate(lines):
        if "CREDIT ACCOUNT" in ln.upper() and "DETAILS" in ln.upper():
            detail_start = i
            break

    hdr_matches: list[tuple[int, str, str]] = []
    hdr_re = re.compile(r"^\s*([A-Z][A-Z0-9 /&\-]{2,34}?)\s{2,}(.+?)\s+Acct\s+\d+\s*$")
    for i in range(detail_start, len(lines)):
        m = hdr_re.match(lines[i])
        if m:
            hdr_matches.append((i, m.group(1).strip(), m.group(2).strip()))

    if not hdr_matches:
        return []

    accounts: list[BureauAccount] = []
    for pos, (start_i, acct_type, lender) in enumerate(hdr_matches):
        end_i = hdr_matches[pos + 1][0] if pos + 1 < len(hdr_matches) else len(lines)
        block = "\n".join(lines[start_i:end_i])
        for stop_marker in ("CREDIT ENQUIRIES", "CONTACTING US", "END OF REPORT"):
            sp = block.upper().find(stop_marker)
            if sp != -1:
                block = block[:sp]

        def _grab_num(pat: str) -> float:
            m = re.search(rf"{pat}[ \t]+(?:Rs\.?|INR|₹)?[ \t]*([0-9,]+(?:\.\d+)?)\b", block, re.I)
            return _to_float(m.group(1)) if m else 0.0

        credit_limit = _grab_num(r"Credit[ \t]+Limit[ \t]+Amt")
        high_credit = _grab_num(r"Highest[ \t]+Credit")
        sanctioned_amount = _grab_num(r"Sanctioned[ \t]+Amt")
        current_balance = _grab_num(r"Current[ \t]+Balance")
        amount_overdue = _grab_num(r"Amount[ \t]+Overdue")

        date_opened = ""
        m_do = re.search(r"Date[ \t]+Opened[ \t]+(\d{2}[-/]\d{2}[-/]\d{4}|\d{8})", block, re.I)
        if m_do:
            date_opened = _parse_any_date(m_do.group(1)) or ""

        date_closed = ""
        m_dc = re.search(r"Date[ \t]+Closed[ \t]+(\d{2}[-/]\d{2}[-/]\d{4}|\d{8})", block, re.I)
        if m_dc:
            date_closed = _parse_any_date(m_dc.group(1)) or ""

        m_st = re.search(r"Account[ \t]+Status[ \t]+([A-Z]+)", block, re.I)
        status_word = (m_st.group(1).upper() if m_st else "")
        is_active = ("CLOSED" not in status_word) and (not bool(date_closed))

        has_collateral = _grab_num(r"Value[ \t]+of[ \t]+Collateral") > 0
        m_ct = re.search(r"Type[ \t]+of[ \t]+Collateral[ \t]+([^\n]+?)(?:[ \t]+Last[ \t]+Payment|[ \t]{2,}|$)", block, re.I | re.M)
        if m_ct:
            ct_val = m_ct.group(1).strip(" -")
            if ct_val and ct_val.lower() not in ("no collateral", "none", "na", "n/a"):
                has_collateral = True

        adverse = (
            _grab_num(r"Total[ \t]+Write-off[ \t]+Amt") > 0
            or _grab_num(r"Principal[ \t]+Write-off") > 0
            or _grab_num(r"Settlement[ \t]+Amt") > 0
        )

        on_time, late = 0, 0
        in_dpd = False
        for bl in block.splitlines():
            up = bl.upper()
            if "DPD" in up and "DEC" in up and "JAN" in up:
                in_dpd = True
                continue
            if "CONSUMER PERSONAL DETAILS" in up:
                in_dpd = False
                continue
            if in_dpd:
                m_yr = re.match(r"^\s*(?:19|20)\d{2}\s+(.+)$", bl)
                if m_yr:
                    ot, lt = _tally_dpd_tokens(m_yr.group(1).split())
                    on_time += ot
                    late += lt

        if amount_overdue > 0 or adverse:
            late = max(late, 1)

        is_secured, is_revolving = _classify_account_type(acct_type, has_collateral)
        accounts.append(
            BureauAccount(
                lender=lender,
                account_type=acct_type,
                is_active=is_active,
                is_secured=is_secured,
                is_revolving=is_revolving,
                credit_limit=credit_limit,
                high_credit=high_credit,
                sanctioned_amount=sanctioned_amount,
                current_balance=current_balance,
                amount_overdue=amount_overdue,
                date_opened=date_opened,
                date_closed=date_closed,
                late_marks=late,
                on_time_months=on_time,
                has_collateral=has_collateral,
                adverse_status=adverse,
            )
        )
    return accounts


def _parse_equifax_accounts(text: str) -> list[BureauAccount]:
    lines = text.splitlines()
    acct_starts = [i for i, ln in enumerate(lines) if re.search(r"Acct\s*#\s*:", ln, re.I)]
    if not acct_starts:
        return []

    accounts: list[BureauAccount] = []
    seen_acct_keys: set[tuple[str, str, str]] = set()
    for pos, start_i in enumerate(acct_starts):
        end_i = acct_starts[pos + 1] if pos + 1 < len(acct_starts) else len(lines)
        block = "\n".join(lines[start_i:end_i])
        for stop_marker in ("Enquiry Summary:", "Enquiries:", "Input Enquiry:"):
            sp = block.find(stop_marker)
            if sp != -1:
                block = block[:sp]

        m_ano = re.search(r"Acct\s*#\s*:\s*([A-Za-z0-9_\-]+)", block, re.I)
        acct_no = m_ano.group(1).strip() if m_ano else ""

        m_inst = re.search(r"Institution\s*:\s*(.+?)(?:\s+Past\s+Due\s+Amount|\n)", block, re.I)
        lender = m_inst.group(1).strip() if m_inst else ""

        m_type = re.search(r"Type\s*:\s*([A-Za-z0-9 /&\-]+?)(?:\s+Last\s+Payment|\s{2,}|\n)", block, re.I)
        acct_type = m_type.group(1).strip() if m_type else "Credit Card"

        m_open = re.search(r"Open\s*:\s*(Yes|No)\b", block, re.I)
        open_yes = (m_open.group(1).lower() == "yes") if m_open else True

        date_opened = ""
        m_do = re.search(r"Date\s+Opened\s*:\s*(\d{2}[-/]\d{2}[-/]\d{4})", block, re.I)
        if m_do:
            date_opened = _parse_any_date(m_do.group(1)) or ""

        date_closed = ""
        m_dc = re.search(r"Date\s+Closed\s*:\s*(\d{2}[-/]\d{2}[-/]\d{4})", block, re.I)
        if m_dc:
            date_closed = _parse_any_date(m_dc.group(1)) or ""

        # Deduplicate exact duplicate account number if reported twice in Equifax
        dedup_key = (_normalize_lender(lender), acct_no, date_opened)
        if acct_no and dedup_key in seen_acct_keys:
            continue
        if acct_no:
            seen_acct_keys.add(dedup_key)

        def _grab_eq_num(pat: str) -> float:
            m = re.search(rf"{pat}[ \t]*:[ \t]*(?:Rs\.?[ \t]*|INR[ \t]*|₹[ \t]*)?([0-9,]+(?:\.\d+)?)\b", block, re.I)
            return _to_float(m.group(1)) if m else 0.0

        credit_limit = _grab_eq_num(r"Credit[ \t]+Limit")
        high_credit = _grab_eq_num(r"High[ \t]+Credit")
        sanctioned_amount = _grab_eq_num(r"Sanction(?:ed)?[ \t]+Amount")
        current_balance = _grab_eq_num(r"\bBalance")
        amount_overdue = _grab_eq_num(r"Past[ \t]+Due[ \t]+Amount")

        has_collateral = _grab_eq_num(r"Collateral[ \t]+Value") > 0
        m_ct = re.search(r"Collateral[ \t]+Type[ \t]*:[ \t]*([^\n]+)", block, re.I)
        if m_ct:
            ct_val = m_ct.group(1).strip(" -")
            if ct_val and ct_val.lower() not in ("no collateral", "none", "na", "n/a"):
                has_collateral = True

        adverse = _grab_eq_num(r"Write-off[ \t]+Amount") > 0
        m_as = re.search(r"Account[ \t]+Status[ \t]*:[ \t]*([^\n]+)", block, re.I)
        if m_as and any(w in m_as.group(1).lower() for w in ("written", "settled", "suit", "wilful")):
            adverse = True

        on_time, late = 0, 0
        hist_pos = block.find("History")
        if hist_pos != -1:
            hist_block = block[hist_pos:]
            m_hs = re.search(r"Account\s+Status\s*:\s*(.+)", hist_block, re.I)
            if m_hs:
                ot, lt = _tally_dpd_tokens(m_hs.group(1).split())
                on_time += ot
                late += lt
            m_dpd = re.search(r"Days\s+Past\s+Due\s*:\s*(.+)", hist_block, re.I)
            if m_dpd and late == 0:
                _, lt2 = _tally_dpd_tokens(m_dpd.group(1).split())
                late += lt2

        if amount_overdue > 0 or adverse:
            late = max(late, 1)

        is_active = open_yes and (not bool(date_closed))
        is_secured, is_revolving = _classify_account_type(acct_type, has_collateral)
        accounts.append(
            BureauAccount(
                lender=lender,
                account_type=acct_type,
                is_active=is_active,
                is_secured=is_secured,
                is_revolving=is_revolving,
                credit_limit=credit_limit,
                high_credit=high_credit,
                sanctioned_amount=sanctioned_amount,
                current_balance=current_balance,
                amount_overdue=amount_overdue,
                date_opened=date_opened,
                date_closed=date_closed,
                late_marks=late,
                on_time_months=on_time,
                has_collateral=has_collateral,
                adverse_status=adverse,
            )
        )
    return accounts


def _compute_dedup_revolving_limit(active_revolving: list[BureauAccount]) -> float:
    """Sum active revolving credit limits while deduplicating shared same-bank limits.

    In India, banks like HDFC, Axis, ICICI, Kotak, and IndusInd share one credit limit across
    multiple active cards (e.g., 4 HDFC cards all reporting ₹6,77,000 share ₹6,77,000 — not ₹27L).
    Distinct limits or secured vs. unsecured cards at the same lender (e.g., IDFC Wealth ₹4.9L +
    FD-backed IDFC WOW ₹50k) are counted separately.
    """
    seen_shared: set[tuple[str, int, bool]] = set()
    total = 0.0
    for acct in active_revolving:
        eff_lim = acct.credit_limit if acct.credit_limit > 0 else acct.high_credit
        if eff_lim <= 0 or eff_lim >= 50_000_000:
            continue
        lender_key = _normalize_lender(acct.lender)
        shared_key = (lender_key, int(round(eff_lim)), acct.is_secured)
        if lender_key != "unknown" and shared_key in seen_shared:
            continue
        seen_shared.add(shared_key)
        total += eff_lim
    return round(total, 2)


def _format_mix_breakdown(accounts: list[BureauAccount]) -> str:
    active = [a for a in accounts if a.is_active]
    if not active:
        return ""
    counts = Counter(_canonical_type_label(a.account_type, a.is_secured, a.is_revolving) for a in active)
    # Put Secured items first, then sorted by count descending
    ordered = sorted(counts.items(), key=lambda kv: (0 if "Secured" in kv[0] or "Home" in kv[0] or "Auto" in kv[0] or "Gold" in kv[0] else 1, -kv[1], kv[0]))
    parts = []
    for label, cnt in ordered:
        plural = label if cnt == 1 or label.endswith("s") else f"{label}s"
        parts.append(f"{cnt} {plural}")
    return " · ".join(parts)


def _parse_enquiries(text: str, bureau: str) -> list[BureauEnquiry]:
    enquiries: list[BureauEnquiry] = []
    seen: set[tuple[str, str]] = set()

    def _add(enq_date: str, inst: str, purpose: str, amount: float = 0.0) -> None:
        inst_clean = re.sub(r"\s+", " ", inst).strip(" .:-")
        if not enq_date or not inst_clean or len(inst_clean) < 2:
            return
        key = (enq_date, _normalize_lender(inst_clean))
        if key in seen:
            return
        seen.add(key)
        enquiries.append(
            BureauEnquiry(
                bureau=bureau,
                enquiry_date=enq_date,
                institution=inst_clean,
                purpose=re.sub(r"\s+", " ", purpose).strip() or "Credit Card / Loan",
                amount=amount,
            )
        )

    # 1. Experian multi-line key-value CREDIT ENQUIRIES blocks
    if bureau == "Experian" or "Credit Institution Name" in text:
        m_sec = re.search(r"CREDIT\s+ENQUIRIES", text, re.I)
        sec = text[m_sec.start() :] if m_sec else text
        m_end = re.search(r"(?:CONTACTING\s+US|END\s+OF\s+REPORT)", sec, re.I)
        if m_end:
            sec = sec[: m_end.start()]
        for m_blk in re.finditer(
            r"Search\s+Type\s+([A-Za-z0-9 /&\.\-]+?)\s*\n"
            r".{0,240}?Credit\s+Institution\s+Name\s+([A-Za-z0-9 &\.\-\(\)]+?)\s*\n"
            r".{0,240}?Application\s+date\s+(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2})"
            r"(?:.{0,120}?Amount\s+applied\s+for\s+([0-9,]+))?",
            sec,
            re.I | re.S,
        ):
            d = _parse_any_date(m_blk.group(3))
            if d:
                amt = _to_float(m_blk.group(4)) if m_blk.group(4) else 0.0
                _add(d, m_blk.group(2), m_blk.group(1), amt)

    # 2. Equifax tabular "Enquiries:" section (Institution  Date  Time  Purpose  Amount)
    if bureau == "Equifax" or re.search(r"^\s*Enquiries\s*:", text, re.I | re.M):
        m_eq = re.search(r"^\s*Enquiries\s*:\s*$", text, re.I | re.M)
        if m_eq:
            sec = text[m_eq.end() : m_eq.end() + 5000]
            m_stop = re.search(r"Input\s+Enquiry\s*:", sec, re.I)
            if m_stop:
                sec = sec[: m_stop.start()]
            for ln in sec.splitlines():
                m_row = re.match(
                    rf"^\s*([A-Za-z][A-Za-z0-9 &\.\-\(\)]{{2,45}}?)\s+"
                    rf"(\d{{2}}[-/]\d{{2}}[-/]\d{{4}}|\d{{4}}-\d{{2}}-\d{{2}})\s+"
                    rf"(?:\d{{2}}:\d{{2}}\s+)?({_ENQ_PURPOSES_RE})"
                    rf"(?:\s+(?:Rs\.?\s*|INR\s*|₹\s*)?([0-9,]+(?:\.\d+)?))?",
                    ln,
                    re.I,
                )
                if m_row:
                    d = _parse_any_date(m_row.group(2))
                    if d:
                        amt = _to_float(m_row.group(4)) if m_row.group(4) else 0.0
                        _add(d, m_row.group(1), m_row.group(3), amt)

    # 3. CIBIL / CRIF / generic tabular enquiry lines (Date  Institution  Purpose)
    enq_section = text
    m_enq_hdr = re.search(r"(?:enquir(?:y|ies)\s+information|credit\s+enquir(?:y|ies)|recent\s+enquir(?:y|ies))", text, re.I)
    if m_enq_hdr:
        enq_section = text[m_enq_hdr.start() : m_enq_hdr.start() + 8000]

    for m_e in re.finditer(
        rf"(\d{{2}}[-/]\d{{2}}[-/]\d{{4}}|\d{{4}}-\d{{2}}-\d{{2}}|\d{{2}}-[A-Za-z]{{3}}-\d{{4}})\s+"
        rf"([A-Z][A-Za-z0-9 &\.\-]{{2,40}}?)\s+({_ENQ_PURPOSES_RE})",
        enq_section,
        re.I,
    ):
        d = _parse_any_date(m_e.group(1))
        if d:
            _add(d, m_e.group(2), m_e.group(3))

    return enquiries


def parse_bureau_pdf_text(
    text: str,
    filename: str = "",
    source: str = "pdf-upload",
    fallback_date: Optional[str] = None,
) -> tuple[Optional[BureauReport], list[BureauEnquiry]]:
    """Extract score, structured accounts (Secured/Unsecured mix, deduped active limits, DPD), and enquiries."""
    # Clean pdfplumber glyph artifacts like `(cid:9)` (tabs in older Equifax PDFs)
    text = re.sub(r"\(cid:\d+\)", " ", text)
    bureau = _detect_bureau(text, filename)

    # 1. Extract Score (300..900) — avoid "ranges from 300 - 900" / "Range: 300 – 900"
    cleaned_for_score = re.sub(r"ranges?\s*(?:from|:)?\s*300\s*[-–to]+\s*900", " ", text, flags=re.I)
    score: Optional[int] = None
    score_patterns = [
        r"Equifax\s+Risk\s+Score\s+[\d\.]+\s+([3-8]\d{2}|900)\b",
        r"YOUR\s+EXPERIAN.{0,220}?\n\s*([3-8]\d{2}|900)\s*\n",
        r"(?:cibil\s+transunion\s+score|cibil\s+score|experian\s+credit\s+score|crif\s+high\s*mark\s+score|equifax\s+(?:credit\s+)?score|perform\s+consumer\s+2\.0|your\s+credit\s+score)\s*[:\-]?\s*\n?\s*([3-8]\d{2}|900)\b",
        r"\bCREDIT\s+SCORE\b.{0,220}?\n\s*([5-8]\d{2}|900)\s*(?:\n|$)",
        r"\bscore\s*[:\-]\s*([3-8]\d{2}|900)\b",
        r"\b([6-8]\d{2}|900)\s*/\s*900\b",
    ]
    for pat in score_patterns:
        m = re.search(pat, cleaned_for_score, re.I | re.S)
        if m:
            val = int(m.group(1))
            if 300 <= val <= 900:
                score = val
                break

    if score is None:
        return None, []

    # 2. Extract Report Date
    report_date = fallback_date or date.today().isoformat()
    m_dt = re.search(
        r"(?:report\s+created|report\s+date|date\s+of\s+issue|generated\s+on|as\s+of|date)\s*[:\-]?\s*"
        r"(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{2}-[A-Za-z]{3}-\d{4})",
        text[:4000],
        re.I,
    )
    if m_dt:
        parsed = _parse_any_date(m_dt.group(1))
        if parsed:
            report_date = parsed
    ref_date = date.fromisoformat(report_date)

    # 3. Parse Structured Per-Account Tradelines (CIBIL / Experian / Equifax)
    accounts: list[BureauAccount] = []
    if bureau == "CIBIL":
        accounts = _parse_cibil_accounts(text)
    elif bureau == "Experian":
        accounts = _parse_experian_accounts(text)
    elif bureau == "Equifax":
        accounts = _parse_equifax_accounts(text)
    else:
        accounts = _parse_cibil_accounts(text) or _parse_experian_accounts(text) or _parse_equifax_accounts(text)

    total_accounts = 0
    active_accounts = 0
    secured_accounts = 0
    unsecured_accounts = 0
    secured_total = 0
    unsecured_total = 0
    revolving_active = 0
    installment_active = 0
    installment_total = 0
    total_limit = 0.0
    total_balance = 0.0
    utilization_pct = 0.0
    oldest_account_date = ""
    oldest_active_date = ""
    avg_active_age_years = 0.0
    late_payments = 0
    on_time_months = 0
    mix_breakdown = ""

    if accounts:
        active_list = [a for a in accounts if a.is_active]
        total_accounts = len(accounts)
        active_accounts = len(active_list)
        secured_accounts = sum(1 for a in active_list if a.is_secured)
        unsecured_accounts = sum(1 for a in active_list if not a.is_secured)
        secured_total = sum(1 for a in accounts if a.is_secured)
        unsecured_total = sum(1 for a in accounts if not a.is_secured)
        revolving_active = sum(1 for a in active_list if a.is_revolving)
        installment_active = sum(1 for a in active_list if not a.is_revolving)
        installment_total = sum(1 for a in accounts if not a.is_revolving)

        # Credit Utilization: Active Revolving Balance / Deduplicated Active Revolving Credit Limit
        active_revolving = [a for a in active_list if a.is_revolving]
        total_limit = _compute_dedup_revolving_limit(active_revolving)
        total_balance = round(sum(a.current_balance for a in active_revolving if 0 <= a.current_balance < 50_000_000), 2)
        utilization_pct = round((total_balance / total_limit) * 100, 1) if total_limit > 0 else 0.0

        # Credit Age: Oldest overall account + Oldest ACTIVE account + Avg Active Age
        all_open_dates = [a.date_opened for a in accounts if a.date_opened and a.date_opened >= "1990-01-01"]
        active_open_dates = [a.date_opened for a in active_list if a.date_opened and a.date_opened >= "1990-01-01"]
        oldest_account_date = min(all_open_dates) if all_open_dates else ""
        oldest_active_date = min(active_open_dates) if active_open_dates else ""
        if active_open_dates:
            ages = [max(0.0, (ref_date - date.fromisoformat(d)).days / 365.25) for d in active_open_dates]
            avg_active_age_years = round(sum(ages) / len(ages), 2)

        # Payment History: DPD > 0, Overdue, Adverse across all tradelines
        late_payments = sum(a.late_marks for a in accounts)
        on_time_months = sum(a.on_time_months for a in accounts)
        mix_breakdown = _format_mix_breakdown(accounts)
    else:
        # Generic / CRIF / compact text fallback
        m_tot = re.search(r"(?:total\s+(?:number\s+of\s+)?accounts?|number\s+of\s+accounts)\s*[:\-]?\s*(\d{1,3})", text, re.I)
        if m_tot:
            total_accounts = int(m_tot.group(1))
        m_act = re.search(r"(?:active\s+accounts?|number\s+of\s+open\s+accounts)\s*[:\-]?\s*(\d{1,3})", text, re.I)
        if m_act:
            active_accounts = int(m_act.group(1))

        limits = [
            _to_float(x)
            for x in re.findall(
                r"credit\s+limit(?:\s+amt)?\s*[:\-]?\s*(?:rs\.?|inr|₹)?\s*([0-9,]+(?:\.\d{2})?)",
                text,
                re.I,
            )
        ]
        balances = [
            _to_float(x)
            for x in re.findall(
                r"(?:current\s+balance|total\s+outstanding)\s*[:\-]?\s*(?:rs\.?|inr|₹)?\s*([0-9,]+(?:\.\d{2})?)",
                text,
                re.I,
            )
        ]
        total_limit = round(sum(x for x in limits if x < 50_000_000), 2)
        total_balance = round(sum(x for x in balances if x < 50_000_000), 2)
        utilization_pct = round((total_balance / total_limit) * 100, 1) if total_limit > 0 else 0.0

        open_dates: list[str] = []
        for raw_d in re.findall(
            r"(?:date\s+opened(?:/disbursed)?|opened\s+on|account\s+open\s+date)\s*[:\-]?\s*"
            r"(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2}|\d{2}-[A-Za-z]{3}-\d{4})",
            text,
            re.I,
        ):
            d = _parse_any_date(raw_d)
            if d and d >= "1990-01-01":
                open_dates.append(d)
        oldest_account_date = min(open_dates) if open_dates else ""

        for ln in text.splitlines():
            low = ln.lower()
            if any(skip in low for skip in ("1-30", "31-60", "61-90", "91-120", "121 -", "or more", "nnn", "glossary", "legend", "note:")):
                continue
            m_dpd = re.search(r"(?:days\s+past\s+due|dpd)\s*[:=]\s*([1-9]\d{0,2})\b", ln, re.I)
            if m_dpd:
                late_payments += 1

    # 4. Hard Enquiries Parsing (all bureau formats)
    enquiries = _parse_enquiries(text, bureau)
    d6m = (ref_date - timedelta(days=183)).isoformat()
    d12m = (ref_date - timedelta(days=365)).isoformat()
    enq_6m = sum(1 for e in enquiries if e.enquiry_date >= d6m)
    enq_12m = sum(1 for e in enquiries if e.enquiry_date >= d12m)

    # Fallback to summary enquiry counts only if individual enquiries weren't parsed
    if enq_6m == 0:
        m_e6 = re.search(
            r"(?:enquir(?:y|ies)\s+(?:in\s+)?(?:last\s+)?(?:6\s*months?|180\s*days?)|last\s+180\s+days?\s+credit\s+enquir(?:y|ies))\s*[:\-]?\s*(\d{1,2})",
            text,
            re.I,
        )
        if m_e6:
            enq_6m = int(m_e6.group(1))
    if enq_12m == 0:
        m_e12 = re.search(
            r"(?:total\s+enquir(?:y|ies)|enquir(?:y|ies)\s+(?:in\s+)?(?:last\s+)?12\s*months?)\s*[:\-]?\s*(\d{1,2})",
            text,
            re.I,
        )
        if m_e12:
            enq_12m = int(m_e12.group(1))
    enq_12m = max(enq_12m, enq_6m)

    report = BureauReport(
        bureau=bureau,
        report_date=report_date,
        score=score,
        total_accounts=total_accounts,
        active_accounts=active_accounts,
        total_limit=total_limit,
        total_balance=total_balance,
        utilization_pct=utilization_pct,
        enquiries_6m=enq_6m,
        enquiries_12m=enq_12m,
        oldest_account_date=oldest_account_date,
        late_payments=late_payments,
        source=source,
        filename=filename,
        secured_accounts=secured_accounts,
        unsecured_accounts=unsecured_accounts,
        secured_total=secured_total,
        unsecured_total=unsecured_total,
        revolving_active=revolving_active,
        installment_active=installment_active,
        installment_total=installment_total,
        oldest_active_date=oldest_active_date,
        avg_active_age_years=avg_active_age_years,
        on_time_months=on_time_months,
        mix_breakdown=mix_breakdown,
    )
    return report, enquiries


def parse_cibil_enquiry_alert(body_text: str, received_date: str) -> Optional[BureauEnquiry]:
    """Parse CIBIL 'Attention! CIBIL Enquiry ALERT' email body into a BureauEnquiry."""
    if not body_text or "enquiry" not in body_text.lower():
        return None
    m_inst = re.search(
        r"(?:bank\s+name|institution|member\s+name|lender)\s*[:\-]\s*([A-Za-z0-9 &\.\-\(\)]{2,55}?)(?:\s+(?:Enquiry|Date|Loan|Type|Purpose|Amount)|\n|$)",
        body_text,
        re.I,
    )
    inst = m_inst.group(1).strip(" .:-") if m_inst else "CIBIL Enquiry Alert"
    m_purp = re.search(r"(Credit\s+Card|Personal\s+Loan|Consumer\s+Loan|Auto\s+Loan|Housing\s+Loan|Two[- ]Wheeler)", body_text, re.I)
    purp = m_purp.group(1).strip() if m_purp else "Credit Card / Loan"
    m_dt = re.search(r"(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})", body_text)
    enq_date = _parse_any_date(m_dt.group(1)) if m_dt else None
    return BureauEnquiry(
        bureau="CIBIL",
        enquiry_date=enq_date or received_date,
        institution=inst,
        purpose=purp,
    )


def archive_unlocked_bureau_pdf(pdf_bytes: bytes, passwords: list[str], bureau: str, report_date: str, orig_name: str) -> str:
    """Decrypt and save an unlocked bureau PDF in data/bureau_reports/ (gitignored) so UI can open it in 1 click."""
    BUREAU_PDF_DIR.mkdir(parents=True, exist_ok=True)
    safe_b = re.sub(r"[^a-zA-Z0-9]+", "_", bureau).strip("_")
    safe_f = re.sub(r"[^a-zA-Z0-9._-]+", "_", orig_name or "report.pdf").strip("_")
    out_name = f"{safe_b}_{report_date}_{safe_f}"
    if not out_name.lower().endswith(".pdf"):
        out_name += ".pdf"
    out_path = BUREAU_PDF_DIR / out_name

    reader = PdfReader(io.BytesIO(pdf_bytes))
    if reader.is_encrypted:
        unlocked = False
        for pwd in ["", *passwords]:
            r_try = PdfReader(io.BytesIO(pdf_bytes))
            try:
                if r_try.decrypt(pwd):
                    reader = r_try
                    unlocked = True
                    break
            except Exception:
                continue
        if not unlocked:
            return ""

    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    with open(out_path, "wb") as f:
        writer.write(f)
    return out_name


def save_bureau_report(conn: sqlite3.Connection, report: BureauReport, enquiries: list[BureauEnquiry]) -> None:
    ensure_bureau_schema(conn)
    conn.execute(
        """
        INSERT OR REPLACE INTO credit_reports (
            bureau, report_date, score, total_accounts, active_accounts,
            total_limit, total_balance, utilization_pct, enquiries_6m, enquiries_12m,
            oldest_account_date, late_payments, source, filename, stored_pdf,
            secured_accounts, unsecured_accounts, secured_total, unsecured_total,
            revolving_active, installment_active, installment_total,
            oldest_active_date, avg_active_age_years, on_time_months, mix_breakdown,
            created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            report.bureau,
            report.report_date,
            report.score,
            report.total_accounts,
            report.active_accounts,
            report.total_limit,
            report.total_balance,
            report.utilization_pct,
            report.enquiries_6m,
            report.enquiries_12m,
            report.oldest_account_date,
            report.late_payments,
            report.source,
            report.filename,
            report.stored_pdf,
            report.secured_accounts,
            report.unsecured_accounts,
            report.secured_total,
            report.unsecured_total,
            report.revolving_active,
            report.installment_active,
            report.installment_total,
            report.oldest_active_date,
            report.avg_active_age_years,
            report.on_time_months,
            report.mix_breakdown,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    for e in enquiries:
        conn.execute(
            """
            INSERT OR IGNORE INTO credit_enquiries (bureau, enquiry_date, institution, purpose, amount)
            VALUES (?, ?, ?, ?, ?)
            """,
            (e.bureau, e.enquiry_date, e.institution, e.purpose, e.amount),
        )
    conn.commit()


def score_band(score: int) -> tuple[str, str]:
    if score >= 780:
        return "Excellent", "green"
    if score >= 740:
        return "Very Good", "blue"
    if score >= 700:
        return "Good", "amber"
    return "Needs Work", "red"


def _deduplicate_enquiries(enquiries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse cross-bureau pulls from the same lender within ±7 days into 1 real credit application."""
    ordered = sorted(enquiries, key=lambda e: (e.get("enquiry_date", ""), e.get("bureau", "")), reverse=True)
    merged: list[dict[str, Any]] = []
    for e in ordered:
        dt_str = e.get("enquiry_date") or ""
        try:
            dt = date.fromisoformat(dt_str)
        except ValueError:
            continue
        norm_inst = _normalize_lender(e.get("institution", ""))
        matched = None
        for existing in merged:
            if existing["_norm_inst"] == norm_inst:
                try:
                    ex_dt = date.fromisoformat(existing["enquiry_date"])
                    if abs((ex_dt - dt).days) <= 7:
                        matched = existing
                        break
                except ValueError:
                    continue
        if matched is not None:
            b = e.get("bureau", "")
            if b and b not in matched["bureaus"]:
                matched["bureaus"].append(b)
                matched["bureau"] = " + ".join(sorted(matched["bureaus"], key=lambda x: -_BUREAU_PRIORITY.get(x, 0)))
            # Keep earliest date of the pull cluster
            if dt_str < matched["enquiry_date"]:
                matched["enquiry_date"] = dt_str
        else:
            b = e.get("bureau", "CIBIL")
            merged.append(
                {
                    "enquiry_date": dt_str,
                    "institution": e.get("institution", ""),
                    "purpose": (e.get("purpose") or "Credit Card / Loan").title()
                    if (e.get("purpose") or "").islower()
                    else (e.get("purpose") or "Credit Card / Loan"),
                    "amount": e.get("amount", 0.0),
                    "bureau": b,
                    "bureaus": [b],
                    "_norm_inst": norm_inst,
                }
            )
    for item in merged:
        item.pop("_norm_inst", None)
    merged.sort(key=lambda x: x["enquiry_date"], reverse=True)
    return merged


def _select_primary_report(latest_by_bureau: dict[str, dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Pick the single freshest, most complete bureau report so balance, limit, util & mix are 100% consistent."""
    if not latest_by_bureau:
        return None

    def _rank(r: dict[str, Any]) -> tuple[int, int, str, int]:
        has_mix = 1 if ((r.get("secured_accounts") or 0) + (r.get("unsecured_accounts") or 0)) > 0 else 0
        has_lim = 1 if (r.get("total_limit") or 0) > 0 else 0
        return (has_mix, has_lim, r.get("report_date") or "", _BUREAU_PRIORITY.get(r.get("bureau", ""), 0))

    return max(latest_by_bureau.values(), key=_rank)


def get_credit_score_dashboard(conn: sqlite3.Connection) -> dict[str, Any]:
    ensure_bureau_schema(conn)
    reports = [
        dict(r)
        for r in conn.execute("SELECT * FROM credit_reports ORDER BY report_date DESC, id DESC").fetchall()
    ]
    raw_enquiries = [
        dict(r)
        for r in conn.execute("SELECT * FROM credit_enquiries ORDER BY enquiry_date DESC LIMIT 100").fetchall()
    ]
    enquiries = _deduplicate_enquiries(raw_enquiries)

    latest_by_bureau: dict[str, dict[str, Any]] = {}
    for r in reports:
        b = r["bureau"]
        if b not in latest_by_bureau:
            band, color = score_band(r["score"])
            latest_by_bureau[b] = {**r, "band": band, "color": color}

    bureau_cards = []
    for b in BUREAUS:
        if b in latest_by_bureau:
            bureau_cards.append(latest_by_bureau[b])
        else:
            bureau_cards.append(
                {
                    "bureau": b,
                    "score": None,
                    "report_date": None,
                    "band": "Not Uploaded",
                    "color": "slate",
                    "enquiries_6m": 0,
                    "utilization_pct": 0,
                }
            )

    today = date.today()
    cutoff_6m = (today - timedelta(days=183)).isoformat()
    cutoff_12m = (today - timedelta(days=365)).isoformat()

    # Live rolling 6M / 12M hard enquiries (deduplicated across bureaus)
    table_enq_6m = sum(1 for e in enquiries if e["enquiry_date"] >= cutoff_6m)
    table_enq_12m = sum(1 for e in enquiries if e["enquiry_date"] >= cutoff_12m)

    # Fallback to report summary enquiry count ONLY for fresh reports (<183d old) that had no individual
    # enquiries logged in `credit_enquiries` for that bureau within 183d of the report date
    fresh_summary_enq_6m = 0
    for b_name, r in latest_by_bureau.items():
        r_dt = r.get("report_date") or ""
        if r_dt < cutoff_6m:
            continue
        b_has_rows = any(
            (e.get("bureau") == b_name) and (e.get("enquiry_date", "") >= (date.fromisoformat(r_dt) - timedelta(days=183)).isoformat())
            for e in raw_enquiries
        )
        if not b_has_rows:
            fresh_summary_enq_6m = max(fresh_summary_enq_6m, int(r.get("enquiries_6m") or 0))
    enq_6m = max(table_enq_6m, fresh_summary_enq_6m)
    enq_12m = max(table_enq_12m, enq_6m)

    if enq_6m <= 2:
        apply_status = ("Safe to Apply", "green", f"{enq_6m} unique hard enquiries in 6M — healthy velocity for HDFC, SBI, HSBC & Axis approvals.")
    elif enq_6m <= 4:
        apply_status = ("Moderate Velocity", "amber", f"{enq_6m} unique hard enquiries in 6M — space out new applications by 45–60 days.")
    else:
        apply_status = ("Cooldown Recommended", "red", f"{enq_6m} unique hard enquiries in 6M — high auto-rejection risk; pause applications for 90 days.")

    # Coherent Primary Bureau Snapshot for Utilization & Credit Mix
    primary = _select_primary_report(latest_by_bureau)
    primary_bureau = primary["bureau"] if primary else ""
    best_limit = float(primary.get("total_limit") or 0.0) if primary else 0.0
    best_balance = float(primary.get("total_balance") or 0.0) if primary else 0.0
    best_util = float(primary.get("utilization_pct") or 0.0) if primary else 0.0
    if best_limit > 0 and best_util == 0.0 and best_balance > 0:
        best_util = round((best_balance / best_limit) * 100, 1)

    best_active = int(primary.get("active_accounts") or 0) if primary else 0
    best_total_acc = int(primary.get("total_accounts") or 0) if primary else 0
    sec_active = int(primary.get("secured_accounts") or 0) if primary else 0
    unsec_active = int(primary.get("unsecured_accounts") or 0) if primary else 0
    sec_total = int(primary.get("secured_total") or 0) if primary else 0
    unsec_total = int(primary.get("unsecured_total") or 0) if primary else 0
    rev_active = int(primary.get("revolving_active") or 0) if primary else 0
    inst_active = int(primary.get("installment_active") or 0) if primary else 0
    inst_total = int(primary.get("installment_total") or 0) if primary else 0
    mix_breakdown = (primary.get("mix_breakdown") or "") if primary else ""

    # Credit Age: Oldest account overall (incl. closed) + Oldest ACTIVE account + Live Avg Active Age
    oldest_dates = [r["oldest_account_date"] for r in latest_by_bureau.values() if r.get("oldest_account_date")]
    oldest_date = min(oldest_dates) if oldest_dates else ""
    oldest_active_dates = [r["oldest_active_date"] for r in latest_by_bureau.values() if r.get("oldest_active_date")]
    oldest_active_date = min(oldest_active_dates) if oldest_active_dates else ""

    credit_age_years = 0.0
    if oldest_date:
        try:
            credit_age_years = round((today - date.fromisoformat(oldest_date)).days / 365.25, 1)
        except ValueError:
            credit_age_years = 0.0

    active_age_years = 0.0
    if oldest_active_date:
        try:
            active_age_years = round((today - date.fromisoformat(oldest_active_date)).days / 365.25, 1)
        except ValueError:
            active_age_years = 0.0

    avg_active_age = 0.0
    if primary and (primary.get("avg_active_age_years") or 0) > 0:
        avg_active_age = float(primary["avg_active_age_years"])
        try:
            delta_yrs = max(0.0, (today - date.fromisoformat(primary["report_date"])).days / 365.25)
            avg_active_age = round(avg_active_age + delta_yrs, 1)
        except ValueError:
            avg_active_age = round(avg_active_age, 1)

    # Payment History: max across bureaus (never sum across CIBIL + Experian + Equifax!)
    max_late = max((int(r.get("late_payments") or 0) for r in latest_by_bureau.values()), default=0)
    max_ontime = max((int(r.get("on_time_months") or 0) for r in latest_by_bureau.values()), default=0)

    # Next hard-enquiry drop-off date (183 days after oldest unique enquiry within the last 6 months)
    recent_enq_dates = sorted(e["enquiry_date"] for e in enquiries if e["enquiry_date"] >= cutoff_6m)
    next_drop_date = ""
    if recent_enq_dates:
        try:
            next_drop_date = (date.fromisoformat(recent_enq_dates[0]) + timedelta(days=183)).isoformat()
        except ValueError:
            next_drop_date = ""

    # Deduplicated hard enquiries grouped by YYYY-MM for velocity bar chart
    enq_by_ym: dict[str, int] = {}
    for e in enquiries:
        ym = e["enquiry_date"][:7]
        enq_by_ym[ym] = enq_by_ym.get(ym, 0) + 1
    enquiries_by_month = [{"month": ym, "count": cnt} for ym, cnt in sorted(enq_by_ym.items())]

    # --- Build 5-Factor CIBIL/Experian/Equifax Credit Score Scorecard ---
    # 1. Payment History (35%)
    if max_late == 0:
        pay_val = "100% On-Time"
        pay_status, pay_color = "Excellent", "green"
        pay_tip = (
            f"Zero DPD>0, overdue, or write-off marks across {max_ontime} verified payment months."
            if max_ontime > 0
            else "Zero DPD>0 marks across all parsed bureau reports."
        )
    else:
        if max_ontime > 0:
            pct = round(max_ontime / (max_ontime + max_late) * 100, 1)
            pay_val = f"{pct}% ({max_late} Late)"
        else:
            pay_val = f"{max_late} Late Marks"
        pay_status, pay_color = "Action Needed", "red"
        pay_tip = "Dispute any incorrect DPD>0 / overdue marks immediately via the bureau portal."

    # 2. Credit Utilization (30%)
    if best_limit > 0:
        util_val = f"{best_util:.1f}%"
        if best_util < 10:
            util_status, util_color = "Excellent", "green"
        elif best_util < 30:
            util_status, util_color = "Good", "blue"
        elif best_util < 50:
            util_status, util_color = "Elevated", "amber"
        else:
            util_status, util_color = "High", "red"
        util_tip = (
            f"₹{best_balance:,.0f} balance of ₹{best_limit:,.0f} active revolving limit "
            f"({primary_bureau}, shared bank limits deduped) — ideal is <10% (stay under 30%)."
        )
    elif best_util > 0:
        util_val = f"{best_util:.1f}%"
        util_status = "Excellent" if best_util < 10 else ("Good" if best_util < 30 else "High")
        util_color = "green" if best_util < 10 else ("blue" if best_util < 30 else "red")
        util_tip = "Keep statement balances under 10%–30% of your combined active credit limit."
    else:
        util_val = "No Limit Data"
        util_status, util_color = "Upload PDF", "slate"
        util_tip = "Upload a full CIBIL, Experian, or Equifax PDF to compute active revolving utilization."

    # 3. Credit Age (15%)
    if credit_age_years > 0:
        if oldest_active_date and oldest_active_date != oldest_date and active_age_years > 0:
            age_val = f"{credit_age_years} yrs ({active_age_years}y active)"
            avg_note = f" · Avg active age: {avg_active_age} yrs" if avg_active_age > 0 else ""
            age_tip = (
                f"Oldest history: {oldest_date} (closed) · Oldest active line: {oldest_active_date} "
                f"({active_age_years} yrs){avg_note} — NEVER close your oldest active LTF card!"
            )
        else:
            age_val = f"{credit_age_years} yrs"
            avg_note = f" · Avg active age: {avg_active_age} yrs" if avg_active_age > 0 else ""
            age_tip = f"Oldest active account opened {oldest_date}{avg_note} — NEVER close your oldest credit line!"
        age_status = "Strong" if credit_age_years >= 5 else ("Building" if credit_age_years >= 2 else "Young")
        age_color = "green" if credit_age_years >= 5 else ("blue" if credit_age_years >= 2 else "amber")
    else:
        age_val, age_status, age_color = "—", "Upload PDF", "slate"
        age_tip = "Upload a full bureau PDF to detect your oldest account and average active card age."

    # 4. Credit Mix — Secured vs. Unsecured (10%)
    mix_active_total = sec_active + unsec_active
    closed_cnt = max(0, best_total_acc - best_active)
    if mix_active_total > 0:
        sec_pct = round((sec_active / mix_active_total) * 100)
        unsec_pct = 100 - sec_pct
        mix_val = f"{sec_active} Secured · {unsec_active} Unsecured"
        closed_note = ""
        if closed_cnt > 0:
            closed_loans = max(0, inst_total - inst_active)
            loan_part = f" incl. {closed_loans} loan" + ("s" if closed_loans > 1 else "") if closed_loans > 0 else ""
            closed_note = f"; {closed_cnt} closed{loan_part}"
        detail_str = f"{mix_breakdown}{closed_note}" if mix_breakdown else f"{sec_active} secured, {unsec_active} unsecured{closed_note}"

        if sec_active > 0 and unsec_active > 0:
            if 20 <= sec_pct <= 80:
                mix_status, mix_color = "Balanced", "green"
                mix_tip = (
                    f"{sec_pct}% secured / {unsec_pct}% unsecured active mix ({detail_str}). "
                    "Healthy balance of collateral-backed & unsecured credit."
                )
            elif sec_pct < 20:
                mix_status, mix_color = "Unsecured-Heavy", "blue"
                mix_tip = (
                    f"{sec_pct}% secured / {unsec_pct}% unsecured active mix ({detail_str}). "
                    "Your secured credit line helps; closing unused unsecured cards improves mix without taking new debt."
                )
            else:
                mix_status, mix_color = "Secured-Heavy", "blue"
                mix_tip = f"{sec_pct}% secured / {unsec_pct}% unsecured active mix ({detail_str})."
        elif sec_active == 0:
            mix_status, mix_color = "Unsecured Only", "amber"
            mix_tip = (
                f"100% unsecured active credit ({detail_str}). Still fine for 780+ scores, though bureaus favor "
                "a secured + unsecured mix (e.g., FD-backed card or home/auto loan) — never borrow just for mix."
            )
        else:
            mix_status, mix_color = "Secured Only", "amber"
            mix_tip = f"100% secured active credit ({detail_str}). Adding one LTF unsecured card builds broader bureau history."
    elif best_total_acc > 0:
        mix_val = f"{best_active} Active / {best_total_acc} Total"
        mix_status, mix_color = "Upload PDF", "slate"
        mix_tip = "Upload a full bureau PDF to break down Secured vs. Unsecured credit mix."
    else:
        mix_val, mix_status, mix_color = "—", "Upload PDF", "slate"
        mix_tip = "Credit Mix measures Secured (FD cards, Home/Auto/Gold loans) vs. Unsecured (Credit Cards, Personal loans)."

    # 5. Hard Enquiries / New Credit (10%)
    enq_tip = (
        f"Oldest 6M enquiry drops off on {next_drop_date} ({enq_12m} unique pulls in 12M, deduped across bureaus)."
        if next_drop_date
        else apply_status[2]
    )

    pillars = [
        {
            "name": "Payment History",
            "weight": "35%",
            "value": pay_val,
            "status": pay_status,
            "color": pay_color,
            "tip": pay_tip,
        },
        {
            "name": "Credit Utilization",
            "weight": "30%",
            "value": util_val,
            "status": util_status,
            "color": util_color,
            "tip": util_tip,
        },
        {
            "name": "Credit Age",
            "weight": "15%",
            "value": age_val,
            "status": age_status,
            "color": age_color,
            "tip": age_tip,
        },
        {
            "name": "Credit Mix (Secured / Unsecured)",
            "weight": "10%",
            "value": mix_val,
            "status": mix_status,
            "color": mix_color,
            "tip": mix_tip,
        },
        {
            "name": "Hard Enquiries (6M)",
            "weight": "10%",
            "value": f"{enq_6m} in 6M",
            "status": apply_status[0],
            "color": apply_status[1],
            "tip": enq_tip,
        },
    ]

    trend_asc = sorted(reports, key=lambda r: r["report_date"])

    return {
        "has_data": len(reports) > 0,
        "bureau_cards": bureau_cards,
        "pillars": pillars,
        "enquiries_by_month": enquiries_by_month,
        "health": {
            "primary_bureau": primary_bureau,
            "enquiries_6m": enq_6m,
            "enquiries_12m": enq_12m,
            "apply_label": apply_status[0],
            "apply_color": apply_status[1],
            "apply_advice": apply_status[2],
            "next_drop_date": next_drop_date,
            "total_limit": best_limit,
            "total_balance": best_balance,
            "utilization_pct": best_util,
            "active_accounts": best_active,
            "total_accounts": best_total_acc,
            "secured_accounts": sec_active,
            "unsecured_accounts": unsec_active,
            "secured_total": sec_total,
            "unsecured_total": unsec_total,
            "revolving_active": rev_active,
            "installment_active": inst_active,
            "installment_total": inst_total,
            "mix_breakdown": mix_breakdown,
            "oldest_account_date": oldest_date,
            "oldest_active_date": oldest_active_date,
            "credit_age_years": credit_age_years,
            "active_age_years": active_age_years,
            "avg_active_age_years": avg_active_age,
            "late_payments": max_late,
            "on_time_months": max_ontime,
        },
        "trend": trend_asc,
        "reports": reports,
        "enquiries": enquiries,
    }


def parse_uploaded_bureau_pdf(
    pdf_bytes: bytes,
    filename: str,
    first_name: str = "",
    dob: str = "",
    pan: str = "",
    custom_password: str = "",
) -> tuple[Optional[BureauReport], list[BureauEnquiry]]:
    pwds = build_bureau_passwords(first_name=first_name, dob=dob, pan=pan, custom_password=custom_password)
    text = extract_text_from_pdf(pdf_bytes, pwds, filename)
    rep, enqs = parse_bureau_pdf_text(text, filename=filename, source="pdf-upload")
    if rep:
        rep.stored_pdf = archive_unlocked_bureau_pdf(pdf_bytes, pwds, rep.bureau, rep.report_date, filename)
    return rep, enqs
