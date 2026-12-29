from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import pdfplumber
from dateutil import parser as date_parser

from src.config_loader import PROJECT_ROOT

logger = logging.getLogger("bank_parser")

AMT_RE = r"[0-9]{1,3}(?:,[0-9]{2,3})*\.\d{2}|[0-9]+\.\d{2}"


@dataclass
class BankTransaction:
    tx_date: date
    bank: str
    narration: str
    debit: float
    credit: float
    balance: float
    flow_type: str
    category: str
    source_pdf: str
    statement_month: str


@dataclass
class BankStatementSummary:
    bank: str
    source_pdf: str
    statement_month: str
    period_start: str
    period_end: str
    opening_balance: float
    closing_balance: float
    total_debits: float
    total_credits: float
    tx_count: int
    reconciled: bool
    balance_diff: float
    fd_balance: float = 0.0
    other_inv_balance: float = 0.0


def _to_float(raw: str) -> float:
    cleaned = re.sub(r"[₹,\s]", "", raw or "").replace("CR", "").replace("DR", "").strip()
    if not cleaned or cleaned in ("-", "null"):
        return 0.0
    return float(cleaned)


def _parse_date(raw: str) -> Optional[date]:
    s = (raw or "").strip().replace("'", " 20")
    try:
        dt = date_parser.parse(s, dayfirst=True)
        if 2015 <= dt.year <= 2035:
            return dt.date()
    except Exception:
        return None
    return None


_PRIVATE_BANK_PATTERNS_CACHE: Optional[dict[str, list[str]]] = None


def _load_private_bank_patterns() -> dict[str, list[str]]:
    """Optionally load personal employer / self-transfer / family patterns from gitignored secrets/config.yaml."""
    global _PRIVATE_BANK_PATTERNS_CACHE
    if _PRIVATE_BANK_PATTERNS_CACHE is not None:
        return _PRIVATE_BANK_PATTERNS_CACHE
    out: dict[str, list[str]] = {"employer": [], "self_transfer": [], "family": []}
    cfg_path = PROJECT_ROOT / "secrets" / "config.yaml"
    if cfg_path.exists():
        try:
            import yaml

            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            bp = raw.get("bank_parser") or {}
            out["employer"] = [str(x).strip() for x in (bp.get("employer_patterns") or []) if str(x).strip()]
            out["self_transfer"] = [str(x).strip() for x in (bp.get("self_transfer_patterns") or []) if str(x).strip()]
            out["family"] = [str(x).strip() for x in (bp.get("family_patterns") or []) if str(x).strip()]
            prof = raw.get("pdf_profile") or {}
            first = re.sub(r"[^a-z]", "", str(prof.get("first_name") or "").lower())
            last = re.sub(r"[^a-z]", "", str(prof.get("last_name") or "").lower())
            if first and last:
                out["self_transfer"].extend(
                    [
                        rf"{re.escape(first)}-?{re.escape(last)}",
                        rf"{re.escape(first)}\.{re.escape(last)}",
                        rf"statebankofindia/{re.escape(first)}",
                        rf"{re.escape(first)}/(?:yesb|hdfc|sbin|idfb|slice)",
                    ]
                )
        except Exception:
            pass
    _PRIVATE_BANK_PATTERNS_CACHE = out
    return out


def classify_bank_tx(narration: str, debit: float, credit: float, bank: str) -> tuple[str, str]:
    """Classify a bank transaction into (flow_type, category) to prevent double-counting cards & self-transfers.

    flow_type values:
      - INCOME_SALARY
      - INCOME_INVESTMENT (interest, dividends, MF/bond/stock redemptions)
      - INCOME_OTHER (reimbursements, refunds, P2P inflows)
      - SELF_TRANSFER (own accounts, FD/RD/Sweep internal moves)
      - CC_BILL_PAYMENT (credit card bill payments — excluded from non-card spend!)
      - INVESTMENT_OUTFLOW (MF SIPs, Zerodha/ICCL, PPF, NPS, bonds/Wint/Stable)
      - DIRECT_SPEND (non-card spend: rent, ATM cash, UPI merchants, utilities, P2P outflows)
    """
    n = (narration or "").strip()
    nl = n.lower()
    priv = _load_private_bank_patterns()

    # 1. Salary / Employer credits (check BEFORE Interest/ACH so payroll NEFT never misclassifies)
    employer_rx = "|".join([r"sal-sal-|salary|payroll|stipend", *priv["employer"]])
    if credit > 0 and re.search(employer_rx, nl):
        # Distinguish smaller reimbursements (<₹50k) vs monthly salary / bonus / F&F settlement
        if credit >= 50000:
            return "INCOME_SALARY", "Salary / Bonus / F&F"
        return "INCOME_OTHER", "Employer Reimbursement / Bonus"

    # 2. Interest & Dividends (credit)
    if credit > 0 and re.search(
        r"interest\s*cr|int\.\s*pd|int\s+trf|credit\s+interest|savings\s+interest|quarterly\s+interest|"
        r"embassy\s+office\s+parks|reit|\bdiv\b|dividend|ach\s*cr.*(?:ltd|limited|reit|infy|tcs|hdfc|itc)",
        nl,
    ):
        return "INCOME_INVESTMENT", "Interest & Dividends"

    # 3a. Income Tax / Advance Tax / Self-Assessment Tax (CBDT / TIN / SBMOPS)
    if debit > 0 and re.search(
        r"\bcbdt\b|cbdttin|incometax\.pay|sbitin@|sbmops|tin\s*nsdl|advance\s*tax|income\s*tax",
        nl,
    ):
        return "TAX_PAYMENT", "Income Tax (CBDT / Advance Tax)"

    # 3b. Credit Card Bill Payments (CRITICAL: avoid double-counting card spend!)
    if debit > 0 and re.search(
        r"\bcred\.club\b|\bcred\b|dreamplug|cheq|billdesk.*card|sbi\s*card|sbicard|"
        r"hdfc\s*bank\s*credit|hdfc\s*credit|icici\s*bank\s*credit|icici\s*credit|amz\s*pay|"
        r"axis\s*bank\s*credit|axis\s*credit|idfc\s*first\s*credit|idfc\s*credit|idfc\s*fir/airp|"
        r"hsbc\s*credit|indusind\s*credit|yes\s*bank\s*credit|pnb\s*credit|scapia|federal.*card|"
        r"credit\s*card\s*bill|cc\s*bill|card\s*payment|bbps.*credit|"
        r"mobikwik|mo\s*bikwik|pzcreditcard|payzapp\s*wallet|autopay.*card",
        nl,
    ):
        return "CC_BILL_PAYMENT", "Credit Card Bill / Wallet Float"

    # 4. Internal FD / Sweep / MOD / Own-Account Self-Transfers
    if re.search(
        r"\bfd\s+\d|term\s*deposit|fixed\s*deposit|\bstdr\b|tsfd\s*stdr|sweep\s*trf|sweep-in\s*credit|mod\s*trf|auto\s*sweep|"
        r"\bdep\s*tfr\b|transfer\s+to\s+fd|fd\s+closure|fd\s+maturity|rd\s+instal|"
        r"payzapp_w2a|add\s+funds\s+\d|ift-opt/ift/|savings@slc|payment\s*for\s*slice|chq\s*paid\s*self|addmoney@i",
        nl,
    ):
        return "SELF_TRANSFER", "FD / Sweep / Wallet Self-Transfer"

    # Self-transfer by same-VPA backreference (From:<id>@.../To:<id>@...) or own-account markers
    nl_nospace = re.sub(r"\s+", "", nl)
    self_rx = "|".join(
        [
            r"selftransfer|selftran|addfunds|savings@slc|paymentforslice|from:([a-z0-9._-]{4,})@[^/]+/to:\1@",
            r"(?:hdfc|yesb|ybp|sbin|idfb|icic)-xx\d{3}-[a-z]+/(?:transfer|investment|deposit|internal|selftran|mobtxn|fundtra)",
            r"inbimps\d+/\d+/xx\d{4}/(?:internalt|mobtxn|fundstran)",
            r"rtgsutrno:yesbr",
            *priv["self_transfer"],
        ]
    )
    if re.search(self_rx, nl_nospace):
        # Exception: salary / employer / MF / bond payouts also carry account holder's name in NEFT narration!
        exclude_rx = "|".join(
            [
                r"mutual\s*fund|krazybee|wint|stable|zerodha|iccl|indian\s*clearing|kfintech|cams|"
                r"transactree|liquiloans|ndx\s*p2p|lendbox|grip|jiraaf|embassy|reit|"
                r"bse|nse|nps|ppf|groww|indmoney|navi\s*finserv|cybrilla|utkarsh|salary|payroll",
                *priv["employer"],
            ]
        )
        if not re.search(exclude_rx, nl):
            return "SELF_TRANSFER", "Self Transfer (Own Accounts)"

    # 5. Investments (Inflows & Outflows: MF, Zerodha/Stocks, Bonds/FD Platforms, US Remittance/RFX, PPF, NPS, P2P)
    if re.search(
        r"mutual\s*fund|quant\s*mf|axis\s*mf|edelweiss|nippon|ppfas|parag\s*parikh|dsp\s*mf|uti\s*mf|navi\s*mf|"
        r"aditya\s*birla\s*sun\s*life|hdfc\s*mf|sbi\s*mf|icici\s*pru|iccl|indian\s*clearing|bse\s*star|"
        r"zerodha|kite|coin|groww|indmoney|kuvera|smallcase|upstox|angel\s*one|cybrilla|"
        r"wint\s*wealth|wintsecurities|stable\s*money|stable\s*bonds|stable\s*broking|digitalfd|utkarsh\s*small|"
        r"krazybee|transactree|liquiloans|ndx\s*p2p|grip\s*invest|jiraaf|altgraaf|navi\s*finserv|\brfx\s+\d|"
        r"\bppf\b|public\s*provident|\bnps\b|national\s*pension|kfintech|cams|nsdl|cdsl|deposit\s+or\s+investment",
        nl,
    ):
        if credit > 0:
            return "INCOME_INVESTMENT", "Investment Redemption / Payout"
        return "INVESTMENT_OUTFLOW", "Investments (MF / Stocks / Bonds / US / FD)"

    # 5b. Family / P2P Transfers (optional private patterns configured in secrets/config.yaml)
    if priv["family"] and re.search("|".join(priv["family"]), nl_nospace):
        return ("FAMILY_P2P", "Family / P2P Transfer")

    # 6. Income Tax / Refund / Cashback / Forex Refund
    if credit > 0 and re.search(r"income\s*tax|cbd[t]|cpc\s*refund|refund|cashback|reversal|rev\b|orientexc", nl):
        return "INCOME_OTHER", "Refund / Tax Refund / Cashback"

    # 7. Remaining Credits = P2P / Family / Misc Inflows
    if credit > 0:
        return "INCOME_OTHER", "Other / P2P Credits"

    # 8. Remaining Debits = True Non-Card Direct Spend!
    if re.search(r"\bnwd\b|\batm\b|cash\s*withdrawal", nl):
        return "DIRECT_SPEND", "ATM Cash Withdrawal"
    if re.search(r"\brent\b|nobroker|magicbricks|nestaway|stanza|zolo|landlord|house\s*rent|pg\s*rent", nl):
        return "DIRECT_SPEND", "Rent & Housing"
    if re.search(r"petrol|fuel|indian\s*oil|hpcl|bpcl|iocl|shell", nl):
        return "DIRECT_SPEND", "Fuel"
    if re.search(r"electricity|bescom|water|gas|airtel|jio|broadband|act\s*fibernet|bbps", nl):
        return "DIRECT_SPEND", "Utilities & Telecom"
    if re.search(r"swiggy|zomato|blinkit|zepto|instamart|bigbasket|dmart|amazon|flipkart|myntra|ajio|uber|ola|rapido|irctc|makemytrip|bookmyshow", nl):
        return "DIRECT_SPEND", "Direct Bank Merchant Spend"
    if re.search(r"\bupi\b|imps|neft|rtgs", nl):
        return "DIRECT_SPEND", "Direct UPI / Bank Transfers"
    if re.search(r"charge|fee|gst|sms\s*alert|debit\s*card\s*annual|pos\d", nl):
        return "DIRECT_SPEND", "Debit Card / Bank Charges"
    return "DIRECT_SPEND", "Other Direct Spend"


def _extract_fd_and_other_balances(bank: str, full_text: str) -> tuple[float, float]:
    fd_bal = 0.0
    other_bal = 0.0
    if bank == "IDFC FIRST Bank":
        m = re.search(r"Fixed\s+Deposit\s+INR\s+([0-9,]+\.\d{2})", full_text, re.I)
        if m:
            fd_bal = _to_float(m.group(1))
    elif bank == "YES Bank":
        for m in re.finditer(r"Term\s+Deposit\s+INR\s+([0-9,]+\.\d{2})", full_text, re.I):
            fd_bal += _to_float(m.group(1))
    elif bank == "SBI Bank":
        m = re.search(r"Fixed\s+Deposit\*?\s+TERM\s+DEPOSIT\s+INR\s+\d+\s+\d+\s+([0-9,]+\.\d{2})", full_text, re.I)
        if m:
            fd_bal = _to_float(m.group(1))
        m_ppf = re.search(r"\bPPF\s+\S+\s+\d{2}-\d{2}-\d{2}\s+([0-9,]+\.\d{2})", full_text, re.I)
        if m_ppf:
            other_bal = _to_float(m_ppf.group(1))
    return round(fd_bal, 2), round(other_bal, 2)


def _parse_hdfc(pdf_path: Path, stmt_month: str) -> tuple[list[BankTransaction], BankStatementSummary]:
    """Parse both HDFC Smart Statement (Txn Date | Narration | Withdrawals | Deposits | Closing Balance)
    and HDFC Classic Account Statement (Date | Narration | Ref | ValueDt | Withdrawal | Deposit | ClosingBalance)."""
    with pdfplumber.open(str(pdf_path)) as pdf:
        pages_text = [(pg.extract_text(layout=True) or "") for pg in pdf.pages]
    full_text = "\n".join(pages_text)

    # Opening balance & period
    m_open = re.search(r"Opening\s+Balance\s*[:\-]?\s*([0-9,]+\.\d{2})", full_text, re.I)
    opening = _to_float(m_open.group(1)) if m_open else 0.0
    m_per = re.search(
        r"(?:Statement\s+From|From)\s*[:\-]?\s*(\d{2}/\d{2}/\d{2,4})\s+To\s*[:\-]?\s*(\d{2}/\d{2}/\d{2,4})",
        full_text,
        re.I,
    )
    p_start = (_parse_date(m_per.group(1)).isoformat() if m_per and _parse_date(m_per.group(1)) else "")
    p_end = (_parse_date(m_per.group(2)).isoformat() if m_per and _parse_date(m_per.group(2)) else "")

    is_smart = "Txn Date" in full_text and "Withdrawals" in full_text and "Deposits" in full_text

    # Smart statement row: DD/MM/YYYY  <narration>  <withdrawal>  <deposit>  <closing_balance>
    smart_row_re = re.compile(
        rf"^\s*(\d{{2}}/\d{{2}}/\d{{4}})\s+(.+?)\s+({AMT_RE})\s+({AMT_RE})\s+({AMT_RE})\s*$"
    )
    # Classic statement row: DD/MM/YY  <narration>  <ref>  DD/MM/YY  <amt>  <closing_balance>
    classic_row_re = re.compile(
        rf"^\s*(\d{{2}}/\d{{2}}/\d{{2}})\s+(.+?)\s+(\d{{2}}/\d{{2}}/\d{{2}})\s+({AMT_RE})\s+({AMT_RE})\s*$"
    )

    txs: list[BankTransaction] = []
    prev_bal: Optional[float] = opening if m_open else None
    cur_tx: Optional[BankTransaction] = None

    for pg_txt in pages_text:
        for raw_line in pg_txt.splitlines():
            line = raw_line.rstrip()
            s = line.strip()
            if not s or s.startswith("Page ") or "Statement Summary" in s or "END OF STATEMENT" in s.upper():
                cur_tx = None
                continue
            if any(h in s for h in ("Txn Date", "Opening Balance", "Account Branch", "HDFC Bank", "Contents of this", "Registered Office")):
                if "Txn Date" in s or "Opening Balance" in s:
                    cur_tx = None
                continue

            if is_smart:
                m = smart_row_re.match(line)
                if m:
                    dt = _parse_date(m.group(1))
                    if not dt:
                        continue
                    narr = re.sub(r"\s+", " ", m.group(2)).strip()
                    wd = _to_float(m.group(3))
                    dep = _to_float(m.group(4))
                    bal = _to_float(m.group(5))
                    # Running-balance safeguard if PDF column alignment merged/swapped
                    if prev_bal is not None and abs((prev_bal + dep - wd) - bal) > 0.05:
                        if abs((prev_bal + wd - dep) - bal) <= 0.05:
                            wd, dep = dep, wd
                    ft, cat = classify_bank_tx(narr, wd, dep, "HDFC Bank")
                    cur_tx = BankTransaction(dt, "HDFC Bank", narr, wd, dep, bal, ft, cat, pdf_path.name, stmt_month)
                    txs.append(cur_tx)
                    prev_bal = bal
                    continue
            else:
                m = classic_row_re.match(line)
                if m:
                    dt = _parse_date(m.group(1))
                    if not dt:
                        continue
                    narr = re.sub(r"\s+", " ", m.group(2)).strip()
                    amt = _to_float(m.group(4))
                    bal = _to_float(m.group(5))
                    if prev_bal is not None:
                        if abs((prev_bal - amt) - bal) <= 0.05:
                            wd, dep = amt, 0.0
                        elif abs((prev_bal + amt) - bal) <= 0.05:
                            wd, dep = 0.0, amt
                        else:
                            wd, dep = (0.0, amt) if re.search(r"CR\b|NEFTCR|IMPSCR|INT", narr, re.I) else (amt, 0.0)
                    else:
                        # Infer opening from first row + keyword
                        is_cr = bool(re.search(r"CR\b|NEFTCR|IMPSCR|REFUND|SALARY", narr, re.I))
                        wd, dep = (0.0, amt) if is_cr else (amt, 0.0)
                        opening = round(bal - dep + wd, 2)
                    ft, cat = classify_bank_tx(narr, wd, dep, "HDFC Bank")
                    cur_tx = BankTransaction(dt, "HDFC Bank", narr, wd, dep, bal, ft, cat, pdf_path.name, stmt_month)
                    txs.append(cur_tx)
                    prev_bal = bal
                    continue

            # Continuation line for narration (indented text with no trailing numbers)
            if cur_tx is not None and not re.search(r"(?:Closing\s+Balance|Total\s+Withdrawable|Generated\s+On|Statement\s+Summary)", s, re.I):
                if len(s) < 120 and not re.match(r"^\d{2}/\d{2}/\d{2,4}\b", s):
                    cur_tx.narration = (cur_tx.narration + " " + re.sub(r"\s+", " ", s)).strip()
                    ft, cat = classify_bank_tx(cur_tx.narration, cur_tx.debit, cur_tx.credit, "HDFC Bank")
                    cur_tx.flow_type, cur_tx.category = ft, cat

    # Classic / Smart statement summary closing check: prefer exact Statement Summary / last txn ledger balance
    # (Page 1 Account Relationship Summary can reflect pending POS holds not yet posted to the ledger!)
    m_sum_cls = re.search(
        rf"Opening\s+Balance\s+Debit\s+Amount\s+Credit\s+Amount\s+Closing\s+Balance\s+({AMT_RE})\s+({AMT_RE})\s+({AMT_RE})\s+({AMT_RE})",
        full_text,
        re.I,
    )
    if m_sum_cls:
        closing = _to_float(m_sum_cls.group(4))
    else:
        m_cls = re.search(r"INR\s+SAVINGS\s+ACCOUNTS\s+([0-9,]+\.\d{2})\s+CR", full_text, re.I)
        if not m_cls:
            m_cls = re.search(r"Closing\s+Balance\s*[:\-]?\s*([0-9,]+\.\d{2})", full_text, re.I)
        closing = _to_float(m_cls.group(1)) if m_cls else (txs[-1].balance if txs else opening)
        if txs and abs((opening + sum(t.credit for t in txs) - sum(t.debit for t in txs)) - txs[-1].balance) <= 0.10:
            closing = txs[-1].balance
    if not m_open and txs:
        opening = round(txs[0].balance - txs[0].credit + txs[0].debit, 2)

    tot_d = round(sum(t.debit for t in txs), 2)
    tot_c = round(sum(t.credit for t in txs), 2)
    diff = round((opening + tot_c - tot_d) - closing, 2)
    return txs, BankStatementSummary(
        bank="HDFC Bank",
        source_pdf=pdf_path.name,
        statement_month=stmt_month,
        period_start=p_start,
        period_end=p_end,
        opening_balance=round(opening, 2),
        closing_balance=round(closing, 2),
        total_debits=tot_d,
        total_credits=tot_c,
        tx_count=len(txs),
        reconciled=abs(diff) <= 0.10,
        balance_diff=diff,
    )


def _parse_idfc(pdf_path: Path, stmt_month: str) -> tuple[list[BankTransaction], BankStatementSummary]:
    """Parse IDFC FIRST Bank consolidated statement using pdfplumber word/line positions + running-balance verification."""
    with pdfplumber.open(str(pdf_path)) as pdf:
        pages_text = [(pg.extract_text(layout=True) or "") for pg in pdf.pages]
    full_text = "\n".join(pages_text)

    m_per = re.search(
        r"STATEMENT\s+PERIOD\s*[:\-]\s*(\d{2}-[A-Z]{3}-\d{4})\s+to\s+(\d{2}-[A-Z]{3}-\d{4})",
        full_text,
        re.I,
    )
    p_start = (_parse_date(m_per.group(1)).isoformat() if m_per and _parse_date(m_per.group(1)) else "")
    p_end = (_parse_date(m_per.group(2)).isoformat() if m_per and _parse_date(m_per.group(2)) else "")

    # Summary box: OpeningBalance CR  #WD  #DEP  Withdrawals  Deposits  ClosingBalance CR
    m_sum = re.search(
        rf"({AMT_RE})\s+CR\s+\d+\s+\d+\s+({AMT_RE})\s+({AMT_RE})\s+({AMT_RE})\s+CR",
        full_text,
        re.I,
    )
    opening = _to_float(m_sum.group(1)) if m_sum else 0.0
    closing = _to_float(m_sum.group(4)) if m_sum else opening

    # Transaction row: supports both newer (DD Mon YY HH:MM  DD Mon YY ...) and older (DD Mon YY ...) IDFC layouts
    row_re = re.compile(
        rf"^\s*(\d{{2}}\s+[A-Za-z]{{3}}\s+\d{{2}})(?:\s+\d{{2}}:\d{{2}})?(?:\s+\d{{2}}\s+[A-Za-z]{{3}}\s+\d{{2}})?\s*(.*?)\s+({AMT_RE})\s+({AMT_RE})\s+CR\s*$"
    )
    txs: list[BankTransaction] = []
    prev_bal = opening
    in_tx_table = False

    for pg_txt in pages_text:
        lines = pg_txt.splitlines()
        pending_above: list[str] = []
        for idx, raw_line in enumerate(lines):
            s = raw_line.strip()
            if not s:
                continue
            if ("Date and Time" in s or "Transaction Date" in s or "Txn Date" in s) and ("Transaction Details" in s or "Particulars" in s or "Withdrawals" in s):
                in_tx_table = True
                pending_above = []
                continue
            if any(stop in s for stop in ("SUMMARY OF FIXED DEPOSITS", "IMPORTANT MESSAGE", "TDS DETAILS", "REGISTERED OFFICE:")):
                in_tx_table = False
                pending_above = []
                continue
            if not in_tx_table:
                continue
            if "Opening Balance" in s or "Closing Balance" in s or "(INR)" in s:
                pending_above = []
                continue

            m = row_re.match(raw_line)
            if m:
                dt = _parse_date(m.group(1))
                if not dt:
                    continue
                inline_txt = re.sub(r"\s+", " ", m.group(2)).strip()
                amt = _to_float(m.group(3))
                bal = _to_float(m.group(4))
                # Determine debit vs credit with 100% accuracy from running balance!
                if abs((prev_bal - amt) - bal) <= 0.05:
                    wd, dep = amt, 0.0
                elif abs((prev_bal + amt) - bal) <= 0.05:
                    wd, dep = 0.0, amt
                else:
                    # Fallback if a prior row was missed
                    wd, dep = (0.0, amt) if bal > prev_bal else (amt, 0.0)

                # Collect wrapped narration lines immediately above and 1-2 lines below
                below: list[str] = []
                for nxt in lines[idx + 1 : idx + 3]:
                    ns = nxt.strip()
                    if not ns or row_re.match(nxt) or any(k in ns for k in ("Closing Balance", "REGISTERED OFFICE", "SUMMARY OF", "IMPORTANT MESSAGE")):
                        break
                    # Only include continuation text if next line isn't start of the following tx's above-block
                    if len(ns) < 90:
                        below.append(re.sub(r"\s+", " ", ns))
                narr = " ".join(pending_above + ([inline_txt] if inline_txt else []) + below).strip()
                narr = re.sub(r"\s+", " ", narr)
                pending_above = []
                ft, cat = classify_bank_tx(narr, wd, dep, "IDFC FIRST Bank")
                txs.append(BankTransaction(dt, "IDFC FIRST Bank", narr, wd, dep, bal, ft, cat, pdf_path.name, stmt_month))
                prev_bal = bal
            else:
                # Could be wrapped narration line above next date row (keep last 2 short lines)
                if len(s) < 90:
                    pending_above = (pending_above + [re.sub(r"\s+", " ", s)])[-2:]

    fd_bal, other_bal = _extract_fd_and_other_balances("IDFC FIRST Bank", full_text)
    tot_d = round(sum(t.debit for t in txs), 2)
    tot_c = round(sum(t.credit for t in txs), 2)
    diff = round((opening + tot_c - tot_d) - closing, 2)
    return txs, BankStatementSummary(
        bank="IDFC FIRST Bank",
        source_pdf=pdf_path.name,
        statement_month=stmt_month,
        period_start=p_start,
        period_end=p_end,
        opening_balance=round(opening, 2),
        closing_balance=round(closing, 2),
        total_debits=tot_d,
        total_credits=tot_c,
        tx_count=len(txs),
        reconciled=abs(diff) <= 0.10,
        balance_diff=diff,
        fd_balance=fd_bal,
        other_inv_balance=other_bal,
    )


def _parse_slice(pdf_path: Path, stmt_month: str) -> tuple[list[BankTransaction], BankStatementSummary]:
    """Parse slice Small Finance Bank monthly savings statement."""
    with pdfplumber.open(str(pdf_path)) as pdf:
        pages_text = [(pg.extract_text(layout=True) or "") for pg in pdf.pages]
    full_text = "\n".join(pages_text)

    m_per = re.search(r"(\d{2}\s+[A-Za-z]{3}\s+'\d{2})\s*-\s*(\d{2}\s+[A-Za-z]{3}\s+'\d{2})", full_text)
    p_start = (_parse_date(m_per.group(1)).isoformat() if m_per and _parse_date(m_per.group(1)) else "")
    p_end = (_parse_date(m_per.group(2)).isoformat() if m_per and _parse_date(m_per.group(2)) else "")

    # Summary line: ₹Opening  ₹Credits  ₹Interest  ₹Debits  ₹Closing
    m_sum = re.search(
        rf"₹({AMT_RE})\s+₹({AMT_RE})\s+₹({AMT_RE})\s+₹({AMT_RE})\s+₹({AMT_RE})",
        full_text,
    )
    opening = _to_float(m_sum.group(1)) if m_sum else 0.0
    closing = _to_float(m_sum.group(5)) if m_sum else opening

    row_re = re.compile(
        rf"^\s*(\d{{2}}\s+[A-Za-z]{{3}}\s+'\d{{2}})\s+(.+?)\s+([-+]?₹(?:{AMT_RE}))\s+₹({AMT_RE})\s*$"
    )
    txs: list[BankTransaction] = []
    cur_tx: Optional[BankTransaction] = None
    prev_bal = opening

    for pg_txt in pages_text:
        for raw_line in pg_txt.splitlines():
            s = raw_line.strip()
            if not s or s.startswith("DATE ") or "Opening balance" in s or "slice small finance" in s.lower() or "Page " in s:
                cur_tx = None
                continue
            m = row_re.match(raw_line)
            if m:
                dt = _parse_date(m.group(1))
                if not dt:
                    continue
                narr = re.sub(r"\s+", " ", m.group(2)).strip()
                raw_amt = m.group(3)
                amt = _to_float(raw_amt.lstrip("+-"))
                bal = _to_float(m.group(4))
                if raw_amt.startswith("-"):
                    wd, dep = amt, 0.0
                elif abs((prev_bal + amt) - bal) <= 0.05:
                    wd, dep = 0.0, amt
                elif abs((prev_bal - amt) - bal) <= 0.05:
                    wd, dep = amt, 0.0
                else:
                    wd, dep = (0.0, amt)
                ft, cat = classify_bank_tx(narr, wd, dep, "slice Bank")
                cur_tx = BankTransaction(dt, "slice Bank", narr, wd, dep, bal, ft, cat, pdf_path.name, stmt_month)
                txs.append(cur_tx)
                prev_bal = bal
            elif cur_tx is not None and not re.search(r"^\d{2}\s+[A-Za-z]{3}", s) and len(s) < 90:
                if not any(k in s.lower() for k in ("registered office", "cin:", "customer", "note:", "this is a system")):
                    cur_tx.narration = (cur_tx.narration + " " + re.sub(r"\s+", " ", s)).strip()
                    ft, cat = classify_bank_tx(cur_tx.narration, cur_tx.debit, cur_tx.credit, "slice Bank")
                    cur_tx.flow_type, cur_tx.category = ft, cat

    tot_d = round(sum(t.debit for t in txs), 2)
    tot_c = round(sum(t.credit for t in txs), 2)
    diff = round((opening + tot_c - tot_d) - closing, 2)
    return txs, BankStatementSummary(
        bank="slice Bank",
        source_pdf=pdf_path.name,
        statement_month=stmt_month,
        period_start=p_start,
        period_end=p_end,
        opening_balance=round(opening, 2),
        closing_balance=round(closing, 2),
        total_debits=tot_d,
        total_credits=tot_c,
        tx_count=len(txs),
        reconciled=abs(diff) <= 0.10,
        balance_diff=diff,
    )


def _parse_yes_bank(pdf_path: Path, stmt_month: str) -> tuple[list[BankTransaction], BankStatementSummary]:
    """Parse YES Bank e-Statement (both 2023 and 2026 layouts)."""
    with pdfplumber.open(str(pdf_path)) as pdf:
        pages_text = [(pg.extract_text(layout=True) or "") for pg in pdf.pages]
    full_text = "\n".join(pages_text)

    # Opening balance (B/F ...)
    m_bf = re.search(rf"(\d{{2}}/\d{{2}}/\d{{4}})\s+\d{{2}}/\d{{2}}/\d{{4}}\s+B/F\s*\.{{2,}}\s+({AMT_RE})", full_text, re.I)
    opening = _to_float(m_bf.group(2)) if m_bf else 0.0
    p_start = (_parse_date(m_bf.group(1)).isoformat() if m_bf and _parse_date(m_bf.group(1)) else "")

    m_as_on = re.search(r"Account\s+Relationship\s+Summary\s+as\s+on\s+(\d{2}/\d{2}/\d{4})", full_text, re.I)
    p_end = (_parse_date(m_as_on.group(1)).isoformat() if m_as_on and _parse_date(m_as_on.group(1)) else "")

    m_cls = re.search(rf"Saving\s+Account\s+INR\s+({AMT_RE})", full_text, re.I)
    closing = _to_float(m_cls.group(1)) if m_cls else opening

    signed_amt = rf"-?(?:{AMT_RE})"
    row_re = re.compile(
        rf"^\s*(\d{{2}}/\d{{2}}/\d{{4}})\s+\d{{2}}/\d{{2}}/\d{{4}}\s+(.*?)\s+({signed_amt})\s+({signed_amt})\s+({signed_amt})\s*$"
    )
    txs: list[BankTransaction] = []
    prev_bal = opening

    for pg_txt in pages_text:
        lines = pg_txt.splitlines()
        above_buf: list[str] = []
        for idx, raw_line in enumerate(lines):
            s = raw_line.strip()
            if not s:
                continue
            if any(h in s for h in ("Running Balance", "Value Date", "B/F ...", "Page ", "Total ", "Closing Balance", "CIN:", "Account Relationship")):
                above_buf = []
                continue
            m = row_re.match(raw_line)
            if m:
                dt = _parse_date(m.group(1))
                if not dt:
                    continue
                inline = re.sub(r"\s+", " ", m.group(2)).strip()
                wd = _to_float(m.group(3))
                dep = _to_float(m.group(4))
                bal = _to_float(m.group(5))
                # Normalize negative reversal entries (e.g. withdrawal = -2.00 -> credit = +2.00)
                if wd < 0 and dep == 0:
                    dep, wd = abs(wd), 0.0
                elif dep < 0 and wd == 0:
                    wd, dep = abs(dep), 0.0
                if abs((prev_bal + dep - wd) - bal) > 0.05 and abs((prev_bal + wd - dep) - bal) <= 0.05:
                    wd, dep = dep, wd
                below = []
                for nxt in lines[idx + 1 : idx + 2]:
                    ns = nxt.strip()
                    if ns and not row_re.match(nxt) and not any(k in ns for k in ("Page ", "Total ", "Closing", "B/F", "Running Balance", "UPI/", "NEFT", "IMPS", "ATM")):
                        if len(ns) < 90:
                            below.append(re.sub(r"\s+", " ", ns))
                narr = " ".join(above_buf + ([inline] if inline else []) + below).strip()
                narr = re.sub(r"\s+", " ", narr)
                above_buf = []
                ft, cat = classify_bank_tx(narr, wd, dep, "YES Bank")
                txs.append(BankTransaction(dt, "YES Bank", narr, wd, dep, bal, ft, cat, pdf_path.name, stmt_month))
                prev_bal = bal
            else:
                if len(s) < 90 and not s.startswith("Say ") and not s.startswith("Email "):
                    above_buf = (above_buf + [re.sub(r"\s+", " ", s)])[-2:]

    if not m_cls and txs:
        closing = txs[-1].balance
    fd_bal, other_bal = _extract_fd_and_other_balances("YES Bank", full_text)
    tot_d = round(sum(t.debit for t in txs), 2)
    tot_c = round(sum(t.credit for t in txs), 2)
    diff = round((opening + tot_c - tot_d) - closing, 2)
    return txs, BankStatementSummary(
        bank="YES Bank",
        source_pdf=pdf_path.name,
        statement_month=stmt_month,
        period_start=p_start,
        period_end=p_end,
        opening_balance=round(opening, 2),
        closing_balance=round(closing, 2),
        total_debits=tot_d,
        total_credits=tot_c,
        tx_count=len(txs),
        reconciled=abs(diff) <= 0.10,
        balance_diff=diff,
        fd_balance=fd_bal,
        other_inv_balance=other_bal,
    )


def _parse_sbi(pdf_path: Path, stmt_month: str) -> tuple[list[BankTransaction], BankStatementSummary]:
    """Parse SBI monthly E-account statement (Savings + FD + PPF summary)."""
    with pdfplumber.open(str(pdf_path)) as pdf:
        pages_text = [(pg.extract_text(layout=True) or "") for pg in pdf.pages]
    full_text = "\n".join(pages_text)

    # Opening / Closing lines (handle SBI's overlapping 'Yourn Oupllening nBualllance on DD-MM-YY: AMT')
    m_open = re.search(rf"on\s+(\d{{2}}-\d{{2}}-\d{{2}})\s*:\s*({AMT_RE}|0(?:\.00)?)", full_text, re.I)
    opening = _to_float(m_open.group(2)) if m_open else 0.0
    p_start = (_parse_date(m_open.group(1)).isoformat() if m_open and _parse_date(m_open.group(1)) else "")

    m_cls = re.search(rf"Closing\s+Balance\s+on\s+(\d{{2}}-\d{{2}}-\d{{2}})\s*:\s*({AMT_RE}|0(?:\.00)?)", full_text, re.I)
    closing = _to_float(m_cls.group(2)) if m_cls else opening
    p_end = (_parse_date(m_cls.group(1)).isoformat() if m_cls and _parse_date(m_cls.group(1)) else "")

    if not m_cls:
        m_avail = re.search(rf"Available\s+Balance\s+({AMT_RE})", full_text, re.I)
        if m_avail:
            closing = _to_float(m_avail.group(1))
            if not m_open:
                opening = closing

    # SBI row: DD-MM-YY  <narr>  <ref or ->  <credit or 0 or ->  <debit or 0 or ->  <balance>
    val_tok = rf"(?:{AMT_RE}|0|-)"
    row_re = re.compile(
        rf"^\s*(\d{{2}}-\d{{2}}-\d{{2}})\s+(.*?)\s+({val_tok})\s+({val_tok})\s+({AMT_RE})\s*$"
    )

    txs: list[BankTransaction] = []
    prev_bal = opening
    in_tx = False

    for pg_txt in pages_text:
        if "Transaction Reference" in pg_txt or "Closing Balance on" in pg_txt:
            in_tx = True
        if not in_tx:
            continue
        lines = pg_txt.splitlines()
        above_buf: list[str] = []
        for idx, raw_line in enumerate(lines):
            s = raw_line.strip()
            if not s:
                continue
            if any(h in s for h in ("Transaction Reference", "Closing Balance on", "nBualllance", "Opening Balance", "*All dates", "Visithttps", "Contents of this")):
                above_buf = []
                continue
            m = row_re.match(raw_line)
            if m:
                dt = _parse_date(m.group(1))
                if not dt:
                    continue
                inline = re.sub(r"\s+", " ", m.group(2)).strip()
                # Strip trailing standalone '-' ref token
                inline = re.sub(r"\s+-\s*$", "", inline).strip()
                cr = _to_float(m.group(3))
                dr = _to_float(m.group(4))
                bal = _to_float(m.group(5))
                if abs((prev_bal + cr - dr) - bal) > 0.05 and abs((prev_bal + dr - cr) - bal) <= 0.05:
                    cr, dr = dr, cr
                below = []
                for nxt in lines[idx + 1 : idx + 2]:
                    ns = nxt.strip()
                    if ns and not row_re.match(nxt) and not any(k in ns for k in ("Closing Balance", "*All dates", "Visithttps", "Contents", "UPI/", "INB ", "IMPS/", "NEFT*", "CMP ", "INT TRF", "SWEEP")):
                        if len(ns) < 70:
                            below.append(re.sub(r"\s+", " ", ns))
                narr = " ".join(above_buf + ([inline] if inline else []) + below).strip()
                narr = re.sub(r"\s+", " ", narr)
                above_buf = []
                ft, cat = classify_bank_tx(narr, dr, cr, "SBI Bank")
                txs.append(BankTransaction(dt, "SBI Bank", narr, dr, cr, bal, ft, cat, pdf_path.name, stmt_month))
                prev_bal = bal
            else:
                if len(s) < 90 and not re.match(r"^(?:Welcome|Customer|As on|Balance|Summary|My Name|TRANSACTION)", s):
                    above_buf = (above_buf + [re.sub(r"\s+", " ", s)])[-2:]

    fd_bal, other_bal = _extract_fd_and_other_balances("SBI Bank", full_text)
    tot_d = round(sum(t.debit for t in txs), 2)
    tot_c = round(sum(t.credit for t in txs), 2)
    diff = round((opening + tot_c - tot_d) - closing, 2)
    return txs, BankStatementSummary(
        bank="SBI Bank",
        source_pdf=pdf_path.name,
        statement_month=stmt_month,
        period_start=p_start,
        period_end=p_end,
        opening_balance=round(opening, 2),
        closing_balance=round(closing, 2),
        total_debits=tot_d,
        total_credits=tot_c,
        tx_count=len(txs),
        reconciled=abs(diff) <= 0.10,
        balance_diff=diff,
        fd_balance=fd_bal,
        other_inv_balance=other_bal,
    )


PARSER_MAP = {
    "HDFC_Bank": _parse_hdfc,
    "IDFC_FIRST_Bank": _parse_idfc,
    "slice_Bank": _parse_slice,
    "YES_Bank": _parse_yes_bank,
    "SBI_Bank": _parse_sbi,
}


def init_bank_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bank_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint TEXT UNIQUE NOT NULL,
            tx_date TEXT NOT NULL,
            year_month TEXT NOT NULL,
            bank TEXT NOT NULL,
            narration TEXT NOT NULL,
            debit REAL NOT NULL DEFAULT 0.0,
            credit REAL NOT NULL DEFAULT 0.0,
            balance REAL NOT NULL DEFAULT 0.0,
            flow_type TEXT NOT NULL,
            category TEXT NOT NULL,
            source_pdf TEXT NOT NULL,
            statement_month TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bank_tx_ym ON bank_transactions(year_month);
        CREATE INDEX IF NOT EXISTS idx_bank_tx_bank ON bank_transactions(bank);
        CREATE INDEX IF NOT EXISTS idx_bank_tx_flow ON bank_transactions(flow_type);

        CREATE TABLE IF NOT EXISTS bank_statement_summaries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bank TEXT NOT NULL,
            source_pdf TEXT UNIQUE NOT NULL,
            statement_month TEXT NOT NULL,
            period_start TEXT,
            period_end TEXT,
            opening_balance REAL NOT NULL DEFAULT 0.0,
            closing_balance REAL NOT NULL DEFAULT 0.0,
            total_debits REAL NOT NULL DEFAULT 0.0,
            total_credits REAL NOT NULL DEFAULT 0.0,
            tx_count INTEGER NOT NULL DEFAULT 0,
            reconciled INTEGER NOT NULL DEFAULT 0,
            balance_diff REAL NOT NULL DEFAULT 0.0,
            fd_balance REAL NOT NULL DEFAULT 0.0,
            other_inv_balance REAL NOT NULL DEFAULT 0.0
        );
        """
    )
    conn.commit()


def _tx_fingerprint(tx: BankTransaction, occ: int) -> str:
    raw = f"{tx.bank}|{tx.tx_date.isoformat()}|{tx.debit:.2f}|{tx.credit:.2f}|{tx.balance:.2f}|{occ}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def ingest_all_bank_statements(db_path: Path | None = None) -> dict[str, Any]:
    db_path = db_path or (PROJECT_ROOT / "data" / "spend.db")
    root = PROJECT_ROOT / "bank_statement"
    conn = sqlite3.connect(str(db_path))
    init_bank_schema(conn)
    # Clean re-ingest so overlapping duplicate PDFs (e.g. HDFC mid-month + month-end) deduplicate cleanly by balance fingerprint
    conn.execute("DELETE FROM bank_transactions")
    conn.execute("DELETE FROM bank_statement_summaries")
    conn.commit()

    stats: dict[str, Any] = {}
    total_inserted = 0

    for folder_name, parser_fn in PARSER_MAP.items():
        folder = root / folder_name
        if not folder.exists():
            continue
        pdfs = sorted(folder.glob("*.pdf"))
        ok_cnt = 0
        fail_pdfs: list[tuple[str, float]] = []
        bank_txs_inserted = 0

        for pdf_path in pdfs:
            stmt_month = pdf_path.name[:7] if re.match(r"^\d{4}-\d{2}", pdf_path.name) else ""
            try:
                txs, summ = parser_fn(pdf_path, stmt_month)
            except Exception as exc:
                logger.warning("Parser error on %s/%s: %s", folder_name, pdf_path.name, exc)
                fail_pdfs.append((pdf_path.name, -999999.0))
                continue

            if summ.reconciled:
                ok_cnt += 1
            else:
                fail_pdfs.append((pdf_path.name, summ.balance_diff))

            conn.execute(
                """
                INSERT OR REPLACE INTO bank_statement_summaries
                (bank, source_pdf, statement_month, period_start, period_end,
                 opening_balance, closing_balance, total_debits, total_credits,
                 tx_count, reconciled, balance_diff, fd_balance, other_inv_balance)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    summ.bank,
                    summ.source_pdf,
                    summ.statement_month,
                    summ.period_start,
                    summ.period_end,
                    summ.opening_balance,
                    summ.closing_balance,
                    summ.total_debits,
                    summ.total_credits,
                    summ.tx_count,
                    1 if summ.reconciled else 0,
                    summ.balance_diff,
                    summ.fd_balance,
                    summ.other_inv_balance,
                ),
            )

            occ_counter: dict[str, int] = {}
            for tx in txs:
                base_k = f"{tx.bank}|{tx.tx_date.isoformat()}|{tx.debit:.2f}|{tx.credit:.2f}|{tx.balance:.2f}"
                occ = occ_counter.get(base_k, 0)
                occ_counter[base_k] = occ + 1
                fp = _tx_fingerprint(tx, occ)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO bank_transactions
                    (fingerprint, tx_date, year_month, bank, narration, debit, credit, balance,
                     flow_type, category, source_pdf, statement_month)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fp,
                        tx.tx_date.isoformat(),
                        tx.tx_date.strftime("%Y-%m"),
                        tx.bank,
                        tx.narration,
                        tx.debit,
                        tx.credit,
                        tx.balance,
                        tx.flow_type,
                        tx.category,
                        tx.source_pdf,
                        tx.statement_month,
                    ),
                )
                if cur.rowcount > 0:
                    bank_txs_inserted += 1
                    total_inserted += 1

        conn.commit()
        stats[folder_name] = {
            "pdfs": len(pdfs),
            "reconciled": ok_cnt,
            "unreconciled": fail_pdfs,
            "txs_inserted": bank_txs_inserted,
        }

    conn.close()
    return {"total_inserted": total_inserted, "banks": stats}


if __name__ == "__main__":
    res = ingest_all_bank_statements()
    print(f"Total unique bank transactions ingested: {res['total_inserted']}")
    for b, st in res["banks"].items():
        print(
            f"  {b:18s} | PDFs: {st['pdfs']:2d} | reconciled: {st['reconciled']:2d}/{st['pdfs']:2d} "
            f"| unique_txs: {st['txs_inserted']:4d} | fails={st['unreconciled'][:5]}"
        )
