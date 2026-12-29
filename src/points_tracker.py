from __future__ import annotations

import json
import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pdfplumber

from src.config_loader import PROJECT_ROOT, load_config
from src.plugin_sync import _format_header, _run_cli, _write_tab_via_batch

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("points_tracker")

POINTS_TAB = "Reward Points"

POINTS_HEADERS = [
    "Card",
    "Latest Statement",
    "Reward Type",
    "Opening",
    "Earned (Cycle)",
    "Redeemed / Xfer",
    "Closing Balance",
    "Est. Value / Pt (₹)",
    "Est. Balance Value (₹)",
    "Expiry",
    "Best Redemption Action",
]

# Card valuation metadata: (reward_type, inr_per_point, best_action, auto_credit)
CARD_REWARD_META: dict[str, tuple[str, float, str, bool]] = {
    "HDFC_Regalia_Gold": ("HDFC Reward Points", 0.92, "Transfer 2:1 to Accor (~₹0.92/pt) or SmartBuy Flights (₹0.50/pt)", False),
    "HDFC_PhonePe_Ultimo": ("HDFC Cash Points", 1.00, "Redeem as statement credit BEFORE closing in Mar 2027", False),
    "HDFC_Swiggy": ("Auto Statement Cashback", 1.00, "Auto-credited to monthly statement", True),
    "HDFC_Tata_Neu_Infinity": ("Tata NeuCoins", 1.00, "Auto-transferred to Tata Neu app (use on BigBasket/1mg/Air India)", True),
    "SBI_PhonePe_SELECT": ("SBI Reward Points", 1.00, "Redeem in multiples of 500/2000 against statement credit", False),
    "ICICI_Amazon_Pay": ("Amazon Pay Balance", 1.00, "Auto-credited to Amazon Pay wallet monthly", True),
    "ICICI_Sapphiro": ("ICICI Reward Points", 0.25, "Redeem on iShop / vouchers (statement shows cycle earned only)", False),
    "IDFC_FIRST_Wealth": ("IDFC Reward Points", 0.25, "Never expire — redeem on IDFC Rewards / online checkout", False),
    "IDFC_FIRST_WOW": ("IDFC Reward Points", 0.25, "Never expire — redeem on IDFC Rewards / online checkout", False),
    "IndusInd_Tiger": ("IndusInd Reward Points", 1.00, "Redeem for Airmiles / Vouchers / Cash (₹0.40–₹1.20/pt)", False),
    "Axis_SuperMoney_RuPay": ("Auto Statement Cashback", 1.00, "Auto-credited next cycle (capped at ₹100/mo w/o non-UPI)", True),
    "Axis_Rewards": ("Axis EDGE Rewards", 0.20, "Pool with Axis EDGE Rewards; redeem for vouchers/miles", False),
    "Axis_Amex_Privilege": ("Axis EDGE Rewards", 0.20, "Shared Axis EDGE Rewards pool", False),
    "HSBC_Live_Plus": ("Auto Statement Cashback", 1.00, "Auto-credited to statement (10% up to ₹1,200/mo)", True),
    "PNB_Kiwi_RuPay": ("Kiwis (Cashback)", 1.00, "Redeem directly to bank account inside Kiwi app", True),
}


@dataclass
class CardPointsSnapshot:
    card_name: str
    statement_month: str
    reward_type: str
    opening: float
    earned: float
    redeemed: float
    closing: float
    value_per_pt: float
    expiry: str
    best_action: str

    @property
    def est_value_inr(self) -> float:
        return round(self.closing * self.value_per_pt, 2)


def _to_num(raw: str) -> float:
    return float(raw.replace(",", "").strip())


def _extract_points_from_pdf(folder_name: str, pdf_path: Path) -> CardPointsSnapshot:
    card_name = folder_name.replace("_", " ")
    stmt_month = pdf_path.name[:7] if re.match(r"^\d{4}-\d{2}", pdf_path.name) else "Unknown"
    r_type, val_pt, action, _ = CARD_REWARD_META.get(
        folder_name, ("Reward Points", 0.25, "Check bank app", False)
    )

    with pdfplumber.open(str(pdf_path)) as pdf:
        text = "\n".join((pg.extract_text(layout=True) or pg.extract_text() or "") for pg in pdf.pages)

    opening = earned = redeemed = closing = 0.0
    expiry = "Check App"

    if folder_name in ("HDFC_Regalia_Gold", "HDFC_PhonePe_Ultimo"):
        # Closing balance appears right below "Reward Points" / "Cash Points", then line: Opening Earned Disbursed Adjusted
        m = re.search(
            r"(?:Reward Points|Cash Points).*?\n\s*([0-9,]+)\b.*?\n\s*([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)",
            text,
            re.I | re.S,
        )
        if m:
            closing = _to_num(m.group(1))
            opening = _to_num(m.group(2))
            gross_earned = _to_num(m.group(3))
            redeemed = _to_num(m.group(4))
            adjusted = _to_num(m.group(5))
            # Net points credited in cycle = Gross Earned - Adjusted/Reversed
            earned = max(gross_earned - adjusted, 0.0)
        # Card-upgrade migration (e.g. HDFC Freedom -> Regalia Gold): transferred points appear
        # under Earned/Adjusted with Opening=0 and zero retail debit transactions.
        if (
            folder_name == "HDFC_Regalia_Gold"
            and opening == 0.0
            and closing > 0.0
            and re.search(r"TRANSFERRED\s+TO\s*YOUR\s+NEW\s+CARD\s+ACCOUNT", text, re.I)
        ):
            has_retail_debit = False
            for line in text.splitlines():
                m_tx = re.match(
                    r"^\s*\d{2}/\d{2}/\d{4}\s*\|\s*\d{2}:\d{2}\s+(.*?)\s+"
                    r"(?:[+-]\s*\d+\s+)?C\s*[0-9,]+\.\d{2}\s*[lI|]?\s*$",
                    line,
                )
                if m_tx:
                    desc_part = m_tx.group(1).strip()
                    if desc_part and not desc_part.endswith("+"):
                        has_retail_debit = True
                        break
            if not has_retail_debit:
                opening = closing
                earned = 0.0
        m_exp = re.search(r"EXPIRING IN 30 DAYS\s+(\d+)\s+IN 60 DAYS\s+(\d+)", text, re.I)
        if m_exp:
            expiry = f"30d: {m_exp.group(1)}, 60d: {m_exp.group(2)}"

    elif folder_name == "HDFC_Tata_Neu_Infinity":
        m = re.search(
            r"NeuCoins with Bank.*?\n.*?\n\s*([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)",
            text,
            re.I,
        )
        if m:
            closing = _to_num(m.group(1))
            opening = _to_num(m.group(2))
            earned = _to_num(m.group(3))
            redeemed = _to_num(m.group(4))
        expiry = "Auto-xfer to Tata Neu"

    elif folder_name == "HDFC_Swiggy":
        # Sum cashback credit lines (+ C) and subtract debit clawbacks (ADJ / Cashback_Reversal without + C)
        cbs = re.findall(r"Swiggy(?:\s+\w+)?\s+CashBack\s+\+\s*C\s*([0-9,]+\.\d{2})", text, re.I)
        revs = re.findall(
            r"(?:ADJ[_ ][^\n]*?Swiggy[^\n]*?CashBack|Swiggy[^\n]*?CashBack_Reversal)\s+(?!\+\s*)C\s*([0-9,]+\.\d{2})",
            text,
            re.I,
        )
        gross_cb = sum(_to_num(x) for x in cbs)
        rev_cb = sum(_to_num(x) for x in revs)
        earned = round(max(gross_cb - rev_cb, 0.0), 2)
        redeemed = earned
        closing = 0.0
        expiry = "Auto-redeemed monthly"

    elif folder_name == "SBI_PhonePe_SELECT":
        m = re.search(
            r"Previous Balance\s+Earned\s*/?(?:Reversed|Forfeited)\s+Closing Balance\s+Points Expiry Details\s*\n\s*([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)\s+(\S+)",
            text,
            re.I,
        )
        if m:
            opening = _to_num(m.group(1))
            earned = _to_num(m.group(2))
            redeemed = _to_num(m.group(3))
            closing = _to_num(m.group(4))
            expiry = m.group(5)

    elif folder_name == "ICICI_Amazon_Pay":
        m = re.search(r"Amazon Pay balance\*\s*\n\s*([0-9,]+)\s+([0-9,]+)", text, re.I)
        if m:
            earned = _to_num(m.group(1))
            redeemed = _to_num(m.group(2))
            closing = 0.0
        expiry = "Auto-credited to Amazon Pay"

    elif folder_name == "ICICI_Sapphiro":
        m = re.search(r"Total Points earned\*\s+([0-9,]+)", text, re.I)
        if m:
            earned = _to_num(m.group(1))
            closing = earned  # Statement only shows cycle earned
        expiry = "Cycle earned only (check iMobile)"

    elif folder_name in ("IDFC_FIRST_Wealth", "IDFC_FIRST_WOW"):
        m_op = re.search(r"Opening Balance\s+([0-9,]+)\s*$", text, re.I | re.M)
        m_ea = re.search(r"Earned this Month\s*\+?\s*([0-9,]+)", text, re.I)
        m_ad = re.search(r"Adjusted/Redeemed\s*-?\s*([0-9,]+)", text, re.I)
        if m_op:
            opening = _to_num(m_op.group(1))
        if m_ea:
            earned = _to_num(m_ea.group(1))
        if m_ad:
            redeemed = _to_num(m_ad.group(1))
        closing = max(opening + earned - redeemed, 0.0)
        expiry = "Never expires"

    elif folder_name == "IndusInd_Tiger":
        m = re.search(
            r"Opening Balance\s+Accelerated.*?\n.*?\n\s*([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)",
            text,
            re.I,
        )
        if m:
            opening = _to_num(m.group(1))
            earned = _to_num(m.group(2)) + _to_num(m.group(3))
        m_cl = re.search(r"Closing\s*Balance\s*\n\s*([0-9,]+)", text, re.I)
        if m_cl:
            closing = _to_num(m_cl.group(1))
        else:
            closing = opening + earned
        expiry = "Never expires"

    elif folder_name == "Axis_SuperMoney_RuPay":
        m = re.search(r"Cashback Earned\s+Cashback Credited\s*\n\s*([0-9,]+\.\d{2})\s+([0-9,]+\.\d{2})", text, re.I)
        if m:
            earned = _to_num(m.group(1))
            redeemed = _to_num(m.group(2))
            closing = 0.0
        expiry = "Auto-credited next cycle"

    elif folder_name in ("Axis_Rewards", "Axis_Amex_Privilege"):
        m = re.search(r"eDGE REWARD BALANCE.*?\n.*?\n.*?\n\s*([0-9,]+)\s+(\d{2}-\d{2}-\d{4})", text, re.I)
        if m:
            closing = _to_num(m.group(1))
            expiry = f"As of {m.group(2)}"
        else:
            expiry = "Shared Axis EDGE pool"

    elif folder_name == "HSBC_Live_Plus":
        # HSBC India Live+ posts monthly billing cashback on the next statement as "<DDMON> CASHBACK CREDIT <AMT> CR".
        # Exclude one-time welcome/intro offer credits (e.g. "Cashback posted as per Live+ Intro Offer") from cycle spend cashback!
        cb_credits = [
            m.group(2)
            for m in re.finditer(
                r"^\s*\d{2}\s?[A-Z]{3}\s+([^\n]*?\bCASH\s*BACK\b[^\n]*?)\s+([0-9,]+\.\d{2})\s*CR\b",
                text,
                re.I | re.M,
            )
            if not re.search(r"intro\s*offer|welcome|milestone", m.group(1), re.I)
        ]
        cb_debits = [
            m.group(2)
            for m in re.finditer(
                r"^\s*\d{2}\s?[A-Z]{3}\s+([^\n]*?\bCASH\s*BACK\b[^\n]*?)\s+([0-9,]+\.\d{2})\s*(?!CR\b)(?:DR\b)?$",
                text,
                re.I | re.M,
            )
            if not re.search(r"intro\s*offer|welcome|milestone", m.group(1), re.I)
        ]
        earned = round(
            max(sum(_to_num(x) for x in cb_credits) - sum(_to_num(x) for x in cb_debits), 0.0),
            2,
        )
        redeemed = earned
        closing = 0.0
        expiry = "Auto-credited to statement"

    return CardPointsSnapshot(
        card_name=card_name,
        statement_month=stmt_month,
        reward_type=r_type,
        opening=opening,
        earned=earned,
        redeemed=redeemed,
        closing=closing,
        value_per_pt=val_pt,
        expiry=expiry,
        best_action=action,
    )


def scan_all_active_points(sync_sheet: bool = True) -> list[CardPointsSnapshot]:
    root = PROJECT_ROOT / "card_statement"
    active_folders = [
        "HDFC_Regalia_Gold",
        "HDFC_PhonePe_Ultimo",
        "HDFC_Swiggy",
        "HDFC_Tata_Neu_Infinity",
        "SBI_PhonePe_SELECT",
        "ICICI_Amazon_Pay",
        "ICICI_Sapphiro",
        "IDFC_FIRST_Wealth",
        "IDFC_FIRST_WOW",
        "IndusInd_Tiger",
        "Axis_SuperMoney_RuPay",
        "Axis_Rewards",
        "Axis_Amex_Privilege",
        "HSBC_Live_Plus",
        "PNB_Kiwi_RuPay",
    ]

    snapshots: list[CardPointsSnapshot] = []
    for folder in active_folders:
        p = root / folder
        pdfs = [f for f in sorted(p.glob("*.pdf")) if "payslip" not in f.name.lower()] if p.exists() else []
        if not pdfs:
            continue
        snap = _extract_points_from_pdf(folder, pdfs[-1])
        # IndusInd 0-spend statements print 0 Opening/Closing; carry forward last non-zero balance.
        if folder == "IndusInd_Tiger" and snap.closing == 0 and snap.opening == 0 and snap.earned == 0:
            for prev_pdf in reversed(pdfs[:-1]):
                prev_snap = _extract_points_from_pdf(folder, prev_pdf)
                if prev_snap.closing > 0:
                    snap.opening = prev_snap.closing
                    snap.closing = prev_snap.closing
                    snap.expiry = f"Carried from {prev_snap.statement_month} stmt"
                    break
        # Axis Rewards PDFs omit a cycle Earned column; derive delta from previous statement when no redemption occurred.
        if folder == "Axis_Rewards" and snap.earned == 0 and len(pdfs) >= 2:
            prev_snap = _extract_points_from_pdf(folder, pdfs[-2])
            snap.opening = prev_snap.closing
            if snap.closing >= prev_snap.closing:
                snap.earned = max(snap.closing - prev_snap.closing, 0.0)
        snapshots.append(snap)

    # Add newly added cards awaiting their first statement
    for new_folder in ("HSBC_Live_Plus", "PNB_Kiwi_RuPay"):
        p = root / new_folder
        pdfs = sorted(p.glob("*.pdf")) if p.exists() else []
        if pdfs:
            snapshots.append(_extract_points_from_pdf(new_folder, pdfs[-1]))
        else:
            r_type, val_pt, action, _ = CARD_REWARD_META[new_folder]
            snapshots.append(
                CardPointsSnapshot(
                    card_name=new_folder.replace("_", " "),
                    statement_month="Pending 1st Stmt",
                    reward_type=r_type,
                    opening=0,
                    earned=0,
                    redeemed=0,
                    closing=0,
                    value_per_pt=val_pt,
                    expiry="Awaiting 1st statement",
                    best_action=action,
                )
            )

    # Print clean summary table
    total_val = sum(s.est_value_inr for s in snapshots)
    print("\n=== LATEST REWARD POINTS TRACKER (FROM STATEMENTS) ===")
    for s in snapshots:
        print(
            f"  {s.card_name:24s} | {s.statement_month:16s} | "
            f"Closing: {s.closing:7.0f} | Earned: {s.earned:6.0f} | Est ₹{s.est_value_inr:7,.0f} | {s.expiry}"
        )
    print(f"\n  TOTAL UNREDEEMED POINTS VALUE: ₹{total_val:,.0f}")

    if sync_sheet:
        cfg = load_config()
        if cfg.spreadsheet_id:
            _sync_points_tab(cfg.spreadsheet_id, snapshots)

    return snapshots


def _sync_points_tab(spreadsheet_id: str, snapshots: list[CardPointsSnapshot]) -> None:
    sheets_out = _run_cli(["gsheets", "readonly", "list-sheets", spreadsheet_id])
    existing_tabs: dict[str, int] = {}
    for line in sheets_out.splitlines():
        m2 = re.search(r"(.+?)\s*\(id[:=\s]+(\d+)\)", line, re.I)
        if m2:
            existing_tabs[m2.group(1).strip()] = int(m2.group(2))
        else:
            parts = re.split(r"\s{2,}", line.strip())
            if len(parts) >= 2 and parts[0].isdigit():
                existing_tabs[parts[1].strip()] = int(parts[0])

    sid = existing_tabs.get(POINTS_TAB)
    if sid is None:
        add_out = _run_cli(["gsheets", "mutate", "add-sheet", spreadsheet_id, "--title", POINTS_TAB])
        m_id = re.search(r"(\d+)", add_out)
        sid = int(m_id.group(1)) if m_id else None

    rows: list[list[Any]] = [POINTS_HEADERS]
    for s in snapshots:
        rows.append(
            [
                s.card_name,
                s.statement_month,
                s.reward_type,
                round(s.opening, 2),
                round(s.earned, 2),
                round(s.redeemed, 2),
                round(s.closing, 2),
                s.value_per_pt,
                s.est_value_inr,
                s.expiry,
                s.best_action,
            ]
        )
    total_val = round(sum(s.est_value_inr for s in snapshots), 2)
    rows.append(["TOTAL UNREDEEMED VALUE", "", "", "", "", "", "", "", total_val, "", ""])

    with tempfile.TemporaryDirectory() as tmpdir:
        _write_tab_via_batch(spreadsheet_id, POINTS_TAB, rows, tmpdir)
    if sid is not None:
        _format_header(spreadsheet_id, sid, len(POINTS_HEADERS))
    logger.info("Updated '%s' tab in Google Sheet (Total est. value: ₹%.0f)", POINTS_TAB, total_val)


if __name__ == "__main__":
    scan_all_active_points(sync_sheet=True)
