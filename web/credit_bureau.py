from __future__ import annotations

import io
import logging
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from pypdf import PdfReader, PdfWriter

from src.config_loader import PROJECT_ROOT
from src.pdf_parser import PDFDecryptionError, extract_text_from_pdf

logger = logging.getLogger("cardlens_bureau")

BUREAUS = ["CIBIL", "Experian", "CRIF High Mark", "Equifax"]
BUREAU_PDF_DIR = PROJECT_ROOT / "data" / "bureau_reports"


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


@dataclass
class BureauEnquiry:
    bureau: str
    enquiry_date: str
    institution: str
    purpose: str = "Credit Card / Loan"
    amount: float = 0.0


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
            created_at TEXT NOT NULL,
            UNIQUE(bureau, report_date, score)
        )
        """
    )
    # Migrate older DBs missing stored_pdf column
    cols = {r[1] for r in conn.execute("PRAGMA table_info(credit_reports)").fetchall()}
    if "stored_pdf" not in cols:
        conn.execute("ALTER TABLE credit_reports ADD COLUMN stored_pdf TEXT DEFAULT ''")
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
        # Support DDMMYYYY or YYYYMMDD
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
        # Tata Neu Equifax format: <mobile_last4><Mon><YYYY> (e.g. 1234Sep2026)
        ref = report_ref_date or date.today()
        months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        for yr in (ref.year, ref.year - 1):
            for mon in months:
                pwds.append(f"{m4}{mon}{yr}")
    if clean_name and clean_pan:
        pwds.append(f"{clean_name[:4].upper()}{clean_pan[-4:].upper()}")
    if clean_pan and m4:
        # slice CIBIL format: last 4 of PAN (UPPER) + last 4 of mobile
        pwds.extend([f"{clean_pan[-4:].upper()}{m4}", f"{clean_pan[-4:].lower()}{m4}"])

    # Deduplicate preserving order
    seen: set[str] = set()
    return [p for p in pwds if p and not (p in seen or seen.add(p))]


def _parse_any_date(raw: str) -> Optional[str]:
    raw = raw.strip()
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


def parse_bureau_pdf_text(
    text: str,
    filename: str = "",
    source: str = "pdf-upload",
    fallback_date: Optional[str] = None,
) -> tuple[Optional[BureauReport], list[BureauEnquiry]]:
    """Extract score, accounts, credit limits, utilization, and hard enquiries from Indian bureau PDFs."""
    bureau = _detect_bureau(text, filename)

    # 1. Extract Score (300..900) — carefully avoid "ranges from 300 - 900" / "Range: 300 – 900"!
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

    # 3. Extract Accounts / Limits / Balances
    total_accounts = 0
    active_accounts = 0
    m_tot = re.search(r"total\s+(?:number\s+of\s+)?accounts?\s*[:\-]?\s*(\d{1,3})", text, re.I)
    if m_tot:
        total_accounts = int(m_tot.group(1))
    m_act = re.search(r"active\s+accounts?\s*[:\-]?\s*(\d{1,3})", text, re.I)
    if m_act:
        active_accounts = int(m_act.group(1))

    # Sum Credit Limits & Current Balances if printed per account
    limits = [_to_float(x) for x in re.findall(r"(?:credit\s+limit|sanctioned\s+amount|high\s+credit)\s*[:\-]?\s*(?:rs\.?|inr|₹)?\s*([0-9,]+(?:\.\d{2})?)", text, re.I)]
    balances = [_to_float(x) for x in re.findall(r"(?:current\s+balance|total\s+outstanding)\s*[:\-]?\s*(?:rs\.?|inr|₹)?\s*([0-9,]+(?:\.\d{2})?)", text, re.I)]
    total_limit = round(sum(x for x in limits if x < 50_000_000), 2)
    total_balance = round(sum(x for x in balances if x < 50_000_000), 2)
    utilization_pct = round((total_balance / total_limit) * 100, 1) if total_limit > 0 else 0.0

    # 4. Oldest Account Open Date
    open_dates: list[str] = []
    for raw_d in re.findall(
        r"(?:date\s+opened|opened\s+on|account\s+open\s+date)\s*[:\-]?\s*(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2}|\d{2}-[A-Za-z]{3}-\d{4})",
        text,
        re.I,
    ):
        d = _parse_any_date(raw_d)
        if d and d >= "1990-01-01":
            open_dates.append(d)
    oldest_account_date = min(open_dates) if open_dates else ""

    # 5. Late Payments (strict same-line key:value check — ignore Equifax/CIBIL glossary tables like "1-30 days past due")
    late_payments = 0
    for ln in text.splitlines():
        low = ln.lower()
        if any(skip in low for skip in ("1-30", "31-60", "61-90", "91-120", "121 -", "or more", "nnn", "glossary", "legend", "note:")):
            continue
        m_dpd = re.search(r"(?:days\s+past\s+due|dpd)\s*[:=]\s*([1-9]\d{0,2})\b", ln, re.I)
        if m_dpd:
            late_payments += 1

    # 6. Hard Enquiries section parsing
    enquiries: list[BureauEnquiry] = []
    enq_section = text
    m_enq_hdr = re.search(r"(?:enquir(?:y|ies)\s+information|credit\s+enquir(?:y|ies)|recent\s+enquir(?:y|ies))", text, re.I)
    if m_enq_hdr:
        enq_section = text[m_enq_hdr.start() : m_enq_hdr.start() + 8000]

    for m_e in re.finditer(
        r"(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}-\d{2}-\d{2}|\d{2}-[A-Za-z]{3}-\d{4})\s+([A-Z][A-Za-z0-9 &\.\-]{2,40}?)\s+(Credit\s+Card|Personal\s+Loan|Consumer\s+Loan|Auto\s+Loan|Housing\s+Loan|Other|Business\s+Loan)",
        enq_section,
        re.I,
    ):
        d = _parse_any_date(m_e.group(1))
        if d:
            enquiries.append(
                BureauEnquiry(
                    bureau=bureau,
                    enquiry_date=d,
                    institution=m_e.group(2).strip(),
                    purpose=m_e.group(3).strip(),
                )
            )

    ref_date = date.fromisoformat(report_date)
    d6m = (ref_date - timedelta(days=183)).isoformat()
    d12m = (ref_date - timedelta(days=365)).isoformat()
    enq_6m = sum(1 for e in enquiries if e.enquiry_date >= d6m)
    enq_12m = sum(1 for e in enquiries if e.enquiry_date >= d12m)

    # Also check summary enquiry count printed in report if individual lines weren't parsed
    if enq_6m == 0:
        m_e6 = re.search(
            r"(?:enquir(?:y|ies)\s+(?:in\s+)?(?:last\s+)?(?:6\s*months?|180\s*days?)|last\s+180\s+days?\s+credit\s+enquir(?:y|ies))\s*[:\-]?\s*(\d{1,2})",
            text,
            re.I,
        )
        if m_e6:
            enq_6m = int(m_e6.group(1))
    if enq_12m == 0:
        m_e12 = re.search(r"(?:total\s+enquir(?:y|ies)|enquir(?:y|ies)\s+(?:in\s+)?(?:last\s+)?12\s*months?)\s*[:\-]?\s*(\d{1,2})", text, re.I)
        if m_e12:
            enq_12m = max(int(m_e12.group(1)), enq_6m)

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
            oldest_account_date, late_payments, source, filename, stored_pdf, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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


def get_credit_score_dashboard(conn: sqlite3.Connection) -> dict[str, Any]:
    ensure_bureau_schema(conn)
    reports = [
        dict(r)
        for r in conn.execute("SELECT * FROM credit_reports ORDER BY report_date DESC, id DESC").fetchall()
    ]
    enquiries = [
        dict(r)
        for r in conn.execute("SELECT * FROM credit_enquiries ORDER BY enquiry_date DESC LIMIT 50").fetchall()
    ]

    latest_by_bureau: dict[str, dict[str, Any]] = {}
    for r in reports:
        b = r["bureau"]
        if b not in latest_by_bureau:
            band, color = score_band(r["score"])
            latest_by_bureau[b] = {**r, "band": band, "color": color}

    # Build ordered 4-bureau cards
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

    # Combined health signals from latest reports
    max_enq_6m = max((r["enquiries_6m"] for r in latest_by_bureau.values()), default=0)
    # Also count from enquiry table in last 183 days
    cutoff_6m = (date.today() - timedelta(days=183)).isoformat()
    table_enq_6m = sum(1 for e in enquiries if e["enquiry_date"] >= cutoff_6m)
    enq_6m = max(max_enq_6m, table_enq_6m)

    if enq_6m <= 2:
        apply_status = ("Safe to Apply", "green", f"{enq_6m} hard enquiries in 6M — healthy velocity for HDFC, SBI, HSBC & Axis approvals.")
    elif enq_6m <= 4:
        apply_status = ("Moderate Velocity", "amber", f"{enq_6m} hard enquiries in 6M — space out new applications by 45–60 days.")
    else:
        apply_status = ("Cooldown Recommended", "red", f"{enq_6m} hard enquiries in 6M — high auto-rejection risk; pause applications for 90 days.")

    best_limit = max((r["total_limit"] for r in latest_by_bureau.values()), default=0.0)
    best_util = max((r["utilization_pct"] for r in latest_by_bureau.values()), default=0.0)
    best_active = max((r["active_accounts"] for r in latest_by_bureau.values()), default=0)
    best_total_acc = max((r["total_accounts"] for r in latest_by_bureau.values()), default=0)
    best_balance = max((r["total_balance"] for r in latest_by_bureau.values()), default=0.0)
    oldest_dates = [r["oldest_account_date"] for r in latest_by_bureau.values() if r.get("oldest_account_date")]
    oldest_date = min(oldest_dates) if oldest_dates else ""
    credit_age_years = 0.0
    if oldest_date:
        try:
            credit_age_years = round((date.today() - date.fromisoformat(oldest_date)).days / 365.25, 1)
        except ValueError:
            credit_age_years = 0.0
    total_late = sum(r["late_payments"] for r in latest_by_bureau.values())

    # Next hard-enquiry drop-off date (183 days after oldest enquiry within the last 6 months)
    recent_enq_dates = sorted(e["enquiry_date"] for e in enquiries if e["enquiry_date"] >= cutoff_6m)
    next_drop_date = ""
    if recent_enq_dates:
        try:
            next_drop_date = (date.fromisoformat(recent_enq_dates[0]) + timedelta(days=183)).isoformat()
        except ValueError:
            next_drop_date = ""

    # Hard enquiries grouped by YYYY-MM for velocity bar chart
    enq_by_ym: dict[str, int] = {}
    for e in enquiries:
        ym = e["enquiry_date"][:7]
        enq_by_ym[ym] = enq_by_ym.get(ym, 0) + 1
    enquiries_by_month = [{"month": ym, "count": cnt} for ym, cnt in sorted(enq_by_ym.items())]

    # 5-Factor CIBIL/Experian Credit Health Pillars
    pillars = [
        {
            "name": "Payment History",
            "weight": "35%",
            "value": "100% On-Time" if total_late == 0 else f"{total_late} Late Marks",
            "status": "Excellent" if total_late == 0 else "Action Needed",
            "color": "green" if total_late == 0 else "red",
            "tip": "Zero DPD>0 marks across all parsed bureau reports." if total_late == 0 else "Dispute any incorrect late payment marks immediately.",
        },
        {
            "name": "Credit Utilization",
            "weight": "30%",
            "value": f"{best_util:.1f}%" if best_util > 0 else ("Low (<10%)" if best_balance > 0 else "Check Limit"),
            "status": "Excellent" if best_util < 15 else ("Good" if best_util < 30 else "High"),
            "color": "green" if best_util < 15 else ("amber" if best_util < 30 else "red"),
            "tip": f"Reported balance ₹{best_balance:,.0f} — keep total utilization under 10%–30%." if best_balance > 0 else "Keep statement balances below 30% of your combined credit limit.",
        },
        {
            "name": "Credit Age",
            "weight": "15%",
            "value": f"{credit_age_years} yrs" if credit_age_years > 0 else "—",
            "status": "Strong" if credit_age_years >= 5 else ("Building" if credit_age_years >= 2 else "Young"),
            "color": "green" if credit_age_years >= 5 else ("blue" if credit_age_years >= 2 else "amber"),
            "tip": f"Oldest account opened {oldest_date} — NEVER close your oldest credit line!" if oldest_date else "Upload a full bureau PDF to detect your oldest account date.",
        },
        {
            "name": "Active Credit Mix",
            "weight": "10%",
            "value": f"{best_active} Active / {best_total_acc} Total" if best_total_acc > 0 else "—",
            "status": "Healthy" if best_active > 0 else "—",
            "color": "blue" if best_active > 0 else "slate",
            "tip": "Consolidating unused paid cards won't hurt much as long as you keep your oldest LTF cards open.",
        },
        {
            "name": "Hard Enquiries (6M)",
            "weight": "10%",
            "value": f"{enq_6m} in 6M",
            "status": apply_status[0],
            "color": apply_status[1],
            "tip": f"Oldest 6M enquiry drops off on {next_drop_date}." if next_drop_date else apply_status[2],
        },
    ]

    # Timeline sorted ascending for chart
    trend_asc = sorted(reports, key=lambda r: r["report_date"])

    return {
        "has_data": len(reports) > 0,
        "bureau_cards": bureau_cards,
        "pillars": pillars,
        "enquiries_by_month": enquiries_by_month,
        "health": {
            "enquiries_6m": enq_6m,
            "apply_label": apply_status[0],
            "apply_color": apply_status[1],
            "apply_advice": apply_status[2],
            "next_drop_date": next_drop_date,
            "total_limit": best_limit,
            "total_balance": best_balance,
            "utilization_pct": best_util,
            "active_accounts": best_active,
            "total_accounts": best_total_acc,
            "oldest_account_date": oldest_date,
            "credit_age_years": credit_age_years,
            "late_payments": total_late,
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
