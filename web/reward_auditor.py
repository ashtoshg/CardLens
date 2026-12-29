from __future__ import annotations

import math
import re
import sqlite3
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

from src.config_loader import PROJECT_ROOT, load_yaml
from src.points_tracker import CARD_REWARD_META
from web.cache_store import get_or_extract_pdf_points

POLICIES_PATH = PROJECT_ROOT / "config" / "card_policies.yaml"

BANK_SUPPORT_EMAILS: dict[str, str] = {
    "HDFC": "customerservices.cards@hdfcbank.com",
    "SBI": "customercare@sbicard.com",
    "ICICI": "customer.care@icicibank.com",
    "Axis": "nodal.officer@axisbank.com",
    "IDFC": "creditcard@idfcfirstbank.com",
    "IndusInd": "priority.care@indusind.com",
    "HSBC": "hsbc.cards@hsbc.co.in",
    "PNB": "creditcardpnb@pnb.co.in",
}

PHONEPE_RE = re.compile(
    r"phonepe|bbps|bharat\s*connect|electricity|bescom|airtel|jio|vi\s|act\s*fibernet|hexacom|broadband|fastag|insurance|gas|water|confirm\s*t(?:icket|kt)",
    re.I,
)
PHONEPE_ULTIMO_10_RE = re.compile(
    r"phonepe|bbps|bharat\s*connect|electricity|bescom|airtel|jio|vi\s|act\s*fibernet|hexacom|broadband|fastag|insurance|gas|water|confirm\s*t(?:icket|kt)|makemytrip",
    re.I,
)
PHONEPE_ULTIMO_5_RE = re.compile(
    r"amazon|flipkart|myntra|ajio|swiggy|instamart|zomato|uber",
    re.I,
)
SBI_PHONEPE_10_RE = re.compile(
    r"phonepe|bbps|bharat\s*connect|electricity|bescom|airtel|jio|vi\s|act\s*fibernet|hexacom|broadband|fastag|insurance|gas|water|confirm\s*t(?:icket|kt)|makemytrip|ixigo",
    re.I,
)
SBI_ACTITP_RE = re.compile(r"actitp", re.I)
SBI_ONLINE_5_RE = re.compile(
    r"ownly|ctrlx|getaway|bookmyshow|eazydiner|swiggy|instamart|zomato|amazon|\basspl\b|flipkart|meesho|ajio|myntra|zepto|blinkit|bigbasket|swish|gyftr|irctc|indigo|abhibus|actitp|cleartrip|goibibo|yatra|nykaa|uber|ola|rapido|woohoo|zingoy|munchmart|\bcred\b|dreamplug",
    re.I,
)
IDFC_1X_RE = re.compile(
    r"irctc|railway|fastag|insurance|\blic\b|electricity|bescom|bbps|broadband|airtel|jio",
    re.I,
)
INTL_RE = re.compile(
    r"\b(?:USD|EUR|GBP|JPY|SGD|AED|AUD|CAD|THB|CHF|MYR|VND)\b|forex|intl\s*spend",
    re.I,
)
AXIS_SUPERMARKET_EXCL_RE = re.compile(
    r"avenue\s*supermart|dmart|d-mart|reliance\s*fresh|more\s*supermarket|\bspar\b|star\s*bazaar|big\s*bazaar",
    re.I,
)
UPI_PREFIX_RE = re.compile(r"^UPI[-/\s]", re.I)
UPI_CC_CREDIT_RE = re.compile(r"^UPI\s*CC-", re.I)
REDEMPTION_CREDIT_RE = re.compile(r"cashback\s+for\s+redemption|reward\s+point\s+redemption|points\s+redemption|swiggy\s+cashback", re.I)
SWIGGY_RE = re.compile(r"swiggy|instamart|dineout|bundl\s*technolog", re.I)
AMAZON_RE = re.compile(r"amazon", re.I)
TATA_RE = re.compile(r"bigbasket|1mg|croma|westside|air\s*india|tata|taj|titan|zudio", re.I)
REGALIA_5X_RE = re.compile(r"myntra|nykaa|reliance\s*digital|marks\s*&?\s*spencer|gyftr|smartbuy", re.I)
UPI_RE = re.compile(r"\bupi\b|paytmqr|bharatpe|@ybl|@pty|@ok|@ibl|@axl|superyes|vyapar", re.I)
# Standard Indian CC excluded categories (aligned with ccreward.app / major Indian bank MITCs)
# NOTE: Do NOT exclude leading "EMI " badge on HDFC statements (HDFC prints "EMI" on normal >₹2.5k txns!)
EXCLUDED_JEWELLERY_RE = re.compile(
    r"gold|jewel|tanishq|kalyan|malabar|caratlane|joyalukkas|bhima|mmtc|augmont|bullion|lalitha|pc\s*jewel|senco|png\s*jewel",
    re.I,
)
EXCLUDED_GOVT_TAX_RE = re.compile(
    r"income\s*tax|tin\s*nsdl|cbdt|gst\s*portal|challan|parivahan|passport\s*seva|municipal|govt\s*of",
    re.I,
)
EXCLUDED_RE = re.compile(
    r"fuel|petrol|hpcl|bpcl|iocl|rent|cred\s*rent|wallet\s*load|cash\s*advance|smart\s*emi|emi\s*principal|emi\s*interest|annual\s*fee|joining\s*fee|igst|finance\s*charge|late\s*fee|lounge\s*usage\s*charge|redemption\s*fee|processing\s*fee|closure\s*fee|markup\s*fee|membership\s*fee",
    re.I,
)


@dataclass
class AuditRow:
    card: str
    folder: str
    spend_month: str
    statement_month: str
    timing_label: str
    spend_inr: float
    tx_count: int
    expected_pts: float
    actual_pts: float
    diff_pts: float
    value_per_pt: float
    diff_inr: float
    status: str  # "verified" | "shortfall" | "pending_lag" | "bonus"
    variance_note: str
    policy_summary: str
    breakdown: str
    support_email: str
    dispute_subject: str
    dispute_body: str
    tx_breakdown: list[dict[str, Any]]
    pdf_filename: str = ""


@dataclass
class CardRollup:
    card: str
    folder: str
    cycles_audited: int
    period_label: str
    timing_label: str
    timing_note: str
    total_spend_inr: float
    total_expected_pts: float
    total_actual_pts: float
    net_diff_pts: float
    net_diff_inr: float
    status: str  # "verified" | "shortfall" | "bonus"
    variance_note: str = ""


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower().replace("+", "plus"))


def _prev_month(ym: str, offset: int = 1) -> str:
    y, m = map(int, ym.split("-"))
    total = y * 12 + (m - 1) - offset
    return f"{total // 12:04d}-{(total % 12) + 1:02d}"


def _load_policies() -> dict[str, Any]:
    if not POLICIES_PATH.exists():
        return {}
    raw = load_yaml(POLICIES_PATH) or {}
    return dict(raw.get("cards") or {})


def resolve_policy_version(card_policy: dict[str, Any], spend_month: str) -> Optional[dict[str, Any]]:
    """Return the policy version effective during `spend_month` (YYYY-MM)."""
    versions = card_policy.get("versions") or []
    if not versions:
        return None
    for v in versions:
        eff_from = str(v.get("effective_from") or "1900-01")
        eff_to = v.get("effective_to")
        if eff_from <= spend_month and (eff_to is None or spend_month <= str(eff_to)):
            return v
    # Fallback to earliest or latest version if outside explicit bounds
    return versions[-1] if spend_month >= str(versions[-1].get("effective_from", "")) else versions[0]


def _matches_tier(match_key: str, m_raw: str, cat: str) -> bool:
    if match_key == "base":
        return True
    if match_key == "phonepe_utilities":
        return cat == "Utilities & Telecom" or bool(PHONEPE_RE.search(m_raw))
    if match_key == "phonepe_ultimo_10":
        return cat == "Utilities & Telecom" or bool(PHONEPE_ULTIMO_10_RE.search(m_raw))
    if match_key == "phonepe_ultimo_5":
        return bool(PHONEPE_ULTIMO_5_RE.search(m_raw))
    if match_key == "sbi_phonepe_10pct":
        if SBI_ACTITP_RE.search(m_raw):
            return False
        return cat == "Utilities & Telecom" or bool(SBI_PHONEPE_10_RE.search(m_raw))
    if match_key == "sbi_online_5pct":
        if SBI_ONLINE_5_RE.search(m_raw):
            return True
        if UPI_PREFIX_RE.match(m_raw.strip()):
            return False
        return cat in (
            "Online Shopping",
            "Dining & Food Delivery",
            "Groceries & Quick Commerce",
            "Travel - Flights",
            "Travel - Hotels",
            "Travel - Cabs & Transit",
            "Entertainment & OTT",
            "Entertainment & Subscriptions",
        )
    if match_key == "online_travel":
        return cat in (
            "Online Shopping",
            "Dining & Food Delivery",
            "Groceries & Quick Commerce",
            "Travel - Flights",
            "Travel - Hotels",
            "Travel - Cabs & Transit",
        )
    if match_key == "online_shopping":
        return cat in (
            "Online Shopping",
            "Dining & Food Delivery",
            "Groceries & Quick Commerce",
            "Travel - Cabs & Transit",
            "Entertainment & Subscriptions",
        )
    if match_key == "swiggy":
        return bool(SWIGGY_RE.search(m_raw))
    if match_key == "regalia_5x":
        return bool(REGALIA_5X_RE.search(m_raw))
    if match_key == "tata":
        return bool(TATA_RE.search(m_raw))
    if match_key == "amazon":
        return bool(AMAZON_RE.search(m_raw))
    if match_key == "utilities":
        return cat == "Utilities & Telecom"
    if match_key == "utilities_insurance":
        return cat in ("Utilities & Telecom", "Insurance")
    if match_key == "idfc_1x":
        return cat in ("Utilities & Telecom", "Insurance") or bool(IDFC_1X_RE.search(m_raw))
    if match_key == "international":
        return cat in ("International", "Forex", "International / Forex") or bool(INTL_RE.search(m_raw))
    if match_key == "axis_rewards_10x":
        return cat == "Departmental & Apparel" and not bool(AXIS_SUPERMARKET_EXCL_RE.search(m_raw))
    if match_key == "upi":
        return bool(UPI_RE.search(m_raw))
    if match_key == "dining_grocery":
        return cat in ("Dining & Food Delivery", "Groceries & Quick Commerce")
    if match_key == "dining_grocery_util":
        return cat in ("Dining & Food Delivery", "Groceries & Quick Commerce", "Utilities & Telecom")
    return False


def _estimate_expected_rewards(
    folder_name: str,
    spend_month: str,
    txs: list[dict[str, Any]],
    policies_map: dict[str, Any],
) -> tuple[float, str, str, list[dict[str, Any]]]:
    """Evaluate cycle transactions against the effective-dated YAML policy active during `spend_month`."""
    ordered_txs = sorted(txs, key=lambda x: x["tx_date"])
    if not ordered_txs:
        return 0.0, "No transactions in billing cycle", "₹0 spend", []

    card_cfg = policies_map.get(folder_name) or {}
    version = resolve_policy_version(card_cfg, spend_month)
    if not version:
        # Generic 1% fallback for cards without a custom YAML policy yet
        version = {
            "effective_from": "2020-01",
            "effective_to": None,
            "summary": "Standard ~1% base reward estimate (<₹100 = 0)",
            "min_amount": 100,
            "step": 0,
            "rate_mode": "percent",
            "tiers": [{"name": "1% Base", "match": "base", "rate": 0.01}],
        }

    eff_from = version.get("effective_from", "")
    eff_to = version.get("effective_to") or "Present"
    policy_summary = f"[{eff_from} → {eff_to}] {version.get('summary', '')}"

    min_amt = float(version.get("min_amount", 0) or 0)
    step = float(version.get("step", 0) or 0)
    rate_mode = str(version.get("rate_mode", "percent"))
    rounding = str(version.get("rounding", "floor"))  # "floor" | "nearest" (half-up) | "exact"
    tiers = version.get("tiers") or [{"name": "1% Base", "match": "base", "rate": 0.01}]
    global_cap = version.get("global_cap")
    inc_thresh = float(version.get("incremental_threshold", 0) or 0)
    inc_extra = float(version.get("incremental_extra_rate", 0) or 0)
    cap_period = str(version.get("cap_period") or (card_cfg.get("timing") or {}).get("cap_period") or "cycle")
    excl_cats = set(version.get("excluded_categories") or [])
    excl_mccs = {str(m).strip() for m in (version.get("excluded_mccs") or [])}
    excl_merch_pat = version.get("excluded_merchants_re")
    excl_merch_re = re.compile(str(excl_merch_pat), re.I) if excl_merch_pat else None

    def _eff_amt(amt: float, req_min: float = min_amt) -> float:
        if amt < req_min:
            return 0.0
        if step > 0:
            return float(int(amt // step) * step)
        return amt

    tx_rows: list[dict[str, Any]] = []
    tier_bucket_totals: dict[tuple[str, str], float] = defaultdict(float)
    tier_caps: dict[str, Optional[float]] = {t["name"]: t.get("cap") for t in tiers}
    total_eff_net = 0.0

    for t in ordered_txs:
        is_credit = t["tx_type"] == "CREDIT"
        amt = float(t["amount"])
        m_raw = t["merchant_raw"]
        cat = t["category"]
        mcc = str(t.get("mcc") or "").strip()
        # Skip reward/cashback redemption credits & generic UPI CC- adjustment credits
        if is_credit and (REDEMPTION_CREDIT_RE.search(m_raw) or UPI_CC_CREDIT_RE.match(m_raw.strip())):
            continue
        row_info = {
            "date": t["tx_date"],
            "merchant": t["merchant_clean"],
            "category": cat,
            "amount": round(-amt if is_credit else amt, 2),
            "tier": "",
            "rate": "",
            "expected": 0.0,
            "note": "Refund / Credit reversal" if is_credit else "",
        }

        if EXCLUDED_JEWELLERY_RE.search(m_raw):
            row_info["tier"] = "Excluded (Jewellery/Gold)"
            row_info["rate"] = "0%"
            row_info["note"] = "Jewellery / Gold (MCC 5944/5094) excluded from rewards on most Indian cards"
            tx_rows.append(row_info)
            continue

        if EXCLUDED_GOVT_TAX_RE.search(m_raw):
            row_info["tier"] = "Excluded (Govt/Tax)"
            row_info["rate"] = "0%"
            row_info["note"] = "Government / Tax payment (MCC 9399/9311) excluded from rewards"
            tx_rows.append(row_info)
            continue

        if mcc in {"6513"}:
            row_info["tier"] = "Excluded (Rent MCC 6513)"
            row_info["rate"] = "0%"
            row_info["note"] = "Rent transaction (MCC 6513) excluded from rewards"
            tx_rows.append(row_info)
            continue

        if EXCLUDED_RE.search(m_raw):
            row_info["tier"] = "Excluded"
            row_info["rate"] = "0%"
            row_info["note"] = "Excluded MCC (Fuel/Rent/Wallet/Fees)"
            tx_rows.append(row_info)
            continue

        if mcc and mcc in excl_mccs:
            row_info["tier"] = f"Excluded (MCC {mcc})"
            row_info["rate"] = "0%"
            row_info["note"] = f"MCC {mcc} excluded under card reward policy"
            tx_rows.append(row_info)
            continue

        if cat in excl_cats:
            row_info["tier"] = f"Excluded ({cat})"
            row_info["rate"] = "0%"
            row_info["note"] = f"{cat} excluded under card reward policy"
            tx_rows.append(row_info)
            continue

        if excl_merch_re and excl_merch_re.search(m_raw):
            row_info["tier"] = "Excluded (Card Policy)"
            row_info["rate"] = "0%"
            row_info["note"] = "Excluded merchant / category under active card policy version"
            tx_rows.append(row_info)
            continue

        # Resolve matched tier BEFORE enforcing min_amount (supports per-tier min_amount!)
        matched_tier = tiers[-1]
        for tier_def in tiers:
            if _matches_tier(str(tier_def.get("match", "base")), m_raw, cat):
                matched_tier = tier_def
                break

        tier_min_amt = (
            float(matched_tier["min_amount"])
            if matched_tier.get("min_amount") is not None
            else min_amt
        )
        eff = _eff_amt(amt, tier_min_amt)
        if eff <= 0:
            row_info["tier"] = "Below Minimum"
            row_info["rate"] = "0%"
            row_info["note"] = (
                f"Refund below ₹{tier_min_amt:.0f} minimum — no reward reversal"
                if is_credit
                else f"Below ₹{tier_min_amt:.0f} minimum transaction rule"
            )
            tx_rows.append(row_info)
            continue

        sign = -1.0 if is_credit else 1.0
        total_eff_net += sign * eff

        rate = float(matched_tier.get("rate", 0.01))
        if rate_mode == "per_step" and step > 0:
            raw_pts = (eff / step) * rate
            rate_label = f"{rate:g} RP/₹{step:g}"
        else:
            raw_pts = eff * rate
            rate_label = f"{rate * 100:g}%"

        if rounding == "floor":
            mag_pts = float(math.floor(round(raw_pts, 10)))
        elif rounding == "nearest":
            mag_pts = float(math.floor(round(raw_pts, 10) + 0.5))
        else:
            mag_pts = round(raw_pts, 2)
        pts = sign * mag_pts

        t_name = str(matched_tier["name"])
        row_info["tier"] = f"Refund ({t_name})" if is_credit else t_name
        row_info["rate"] = rate_label
        row_info["expected"] = round(pts, 2)
        if step > 0 and eff < amt:
            step_note = f"Rounded to ₹{eff:,.0f} (₹{step:.0f} step)"
            row_info["note"] = f"Refund reversal; {step_note}" if is_credit else step_note
        bucket_key = t["tx_date"][:7] if cap_period == "calendar_month" else "cycle"
        tier_bucket_totals[(t_name, bucket_key)] += pts
        tx_rows.append(row_info)

    # Apply per-tier monthly caps (per calendar month when cap_period == "calendar_month", else per cycle)
    capped_parts: list[str] = []
    grand_total = 0.0
    for tier_def in tiers:
        t_name = str(tier_def["name"])
        cap = tier_caps.get(t_name)
        bucket_keys = sorted(bk for (tn, bk) in tier_bucket_totals if tn == t_name)
        val = 0.0
        for bk in bucket_keys:
            raw_val = max(tier_bucket_totals.get((t_name, bk), 0.0), 0.0)
            val += min(raw_val, float(cap)) if cap is not None else raw_val
        grand_total += val
        if val > 0:
            capped_parts.append(f"{t_name}: {val:.0f}")

    # Optional incremental threshold boost (e.g. IDFC Wealth 10x above ₹20k/mo)
    if inc_thresh > 0 and inc_extra > 0 and total_eff_net > inc_thresh:
        if rate_mode == "per_step" and step > 0:
            extra_pts = ((total_eff_net - inc_thresh) / step) * inc_extra
        else:
            extra_pts = (total_eff_net - inc_thresh) * inc_extra
        grand_total += extra_pts
        capped_parts.append(f"Incremental Boost: {extra_pts:.0f}")

    if global_cap is not None and grand_total > float(global_cap):
        grand_total = float(global_cap)
        capped_parts.append(f"Global Cap: {float(global_cap):.0f}")

    inelig_cnt = sum(1 for r in tx_rows if r["expected"] == 0)
    inelig_note = f" ({inelig_cnt} txns <₹{min_amt:.0f}/excluded)" if inelig_cnt else ""
    bd = (" + ".join(capped_parts) or "₹0 eligible") + inelig_note
    floor_final = bool(version.get("floor_final", False))
    if rounding == "floor" or floor_final:
        final_total = float(math.floor(round(grand_total, 10)))
    elif rounding == "nearest":
        final_total = float(math.floor(round(grand_total, 10) + 0.5))
    else:
        final_total = round(grand_total, 2)
    return final_total, policy_summary, bd, tx_rows


def _build_dispute_draft(
    card_name: str,
    spend_month: str,
    statement_month: str,
    expected_pts: float,
    actual_pts: float,
    diff_inr: float,
    policy: str,
    top_txs: list[dict[str, Any]],
) -> tuple[str, str, str]:
    bank_prefix = card_name.split()[0]
    email = BANK_SUPPORT_EMAILS.get(bank_prefix, "customercare@yourbank.com")
    subject = f"Reward Points / Cashback Discrepancy — {card_name} ({statement_month} Statement)"
    tx_lines = "\n".join(
        f"  - {t['tx_date']}: {t['merchant_clean']} — ₹{t['amount']:,.2f} ({t['category']})"
        for t in top_txs[:5]
    )
    body = (
        f"Dear {bank_prefix} Credit Card Support Team,\n\n"
        f"I am writing to request a review and manual credit of missing reward points/cashback on my "
        f"{card_name} statement generated in {statement_month} (covering {spend_month} spends).\n\n"
        f"Summary of Discrepancy:\n"
        f"• Applicable Policy: {policy}\n"
        f"• Expected Rewards for Cycle: {expected_pts:,.0f} pts/₹\n"
        f"• Actual Credited on Statement: {actual_pts:,.0f} pts/₹\n"
        f"• Estimated Shortfall: {abs(actual_pts - expected_pts):,.0f} pts/₹ (~₹{abs(diff_inr):,.0f})\n\n"
        f"Key Eligible Transactions in This Cycle:\n{tx_lines}\n\n"
        f"Kindly verify the MCC classification and accelerated reward calculation for the above transactions "
        f"and credit the missing reward points/cashback to my card account.\n\n"
        f"Thank you,\n[Your Name]\n[Card Last 4 Digits]"
    )
    return email, subject, body


_MON_MAP: dict[str, str] = {
    "jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
    "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12",
}


def _extract_hdfc_exception_credits(pdf_path: Path) -> list[tuple[str, float]]:
    """Parse HDFC 'ExceptionRewardsAug26  308 pts' lines so delayed exception credits are attributed to their true month."""
    import pdfplumber
    found: list[tuple[str, float]] = []
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            txt = "\n".join((pg.extract_text(layout=True) or "") for pg in pdf.pages)
        for m in re.finditer(r"ExceptionRewards([A-Za-z]{3})(\d{2})\s+([0-9,]+)\s*pts", txt, re.I):
            mm = _MON_MAP.get(m.group(1).lower())
            if mm:
                target_ym = f"20{m.group(2)}-{mm}"
                pts = float(m.group(3).replace(",", ""))
                found.append((target_ym, pts))
    except Exception:
        pass
    return found


def _extract_hdfc_swiggy_carryin(pdf_path: Path, spend_month: str, billing_start_day: int = 2) -> float:
    """Detect post-May 2026 HDFC Swiggy T+2 carry-in cashback credits dated in the first 2 days of a cycle.

    Because post-Apr 2026 Swiggy cashback posts strictly T+2/T+3 after each transaction, any cashback
    credit line dated `< spend_month-04` (days 02–03 of a `02 M-1 – 01 M` cycle) necessarily belongs
    to a late-month spend from the preceding cycle (`spend_month - 1`).
    """
    import pdfplumber
    if spend_month < "2026-05":
        return 0.0
    cycle_start = f"{spend_month}-{billing_start_day:02d}"
    carryin_cutoff = f"{spend_month}-{billing_start_day + 2:02d}"
    carryin = 0.0
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            txt = "\n".join((pg.extract_text(layout=True) or "") for pg in pdf.pages)
        for m in re.finditer(
            r"(\d{2})/(\d{2})/(\d{4})\|\s*\d{2}:\d{2}\s+[^\n]*?Swiggy\s+CashBack\s+\+\s*C\s*([0-9,]+\.\d{2})",
            txt,
            re.I,
        ):
            line_iso = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
            if cycle_start <= line_iso < carryin_cutoff:
                carryin += float(m.group(4).replace(",", ""))
    except Exception:
        pass
    return round(carryin, 2)


def _extract_hdfc_ultimo_program_points(pdf_path: Path) -> dict[str, Any]:
    """Extract HDFC PhonePe Ultimo program-level points for T+1 (5%), T+2 (net 10%+1%), and ExceptionRewards."""
    import pdfplumber
    stmt_month = pdf_path.name[:7] if re.match(r"^\d{4}-\d{2}", pdf_path.name) else ""
    p5 = p10 = p1 = adjusted = 0.0
    exceptions: list[tuple[str, float]] = []
    try:
        with pdfplumber.open(str(pdf_path)) as pdf:
            txt = "\n".join((pg.extract_text(layout=True) or "") for pg in pdf.pages)
        m_box = re.search(
            r"(?:Reward Points|Cash Points).*?\n\s*([0-9,]+)\b.*?\n\s*([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)\s+([0-9,]+)",
            txt,
            re.I | re.S,
        )
        if m_box:
            adjusted = float(m_box.group(5).replace(",", ""))
        for m in re.finditer(r"5%_CP_Select_Online_Brands_UPI\s+([0-9,]+)\s*pts", txt, re.I):
            p5 += float(m.group(1).replace(",", ""))
        for m in re.finditer(r"Rewards\s+on\s+Phonepe\s+UPI\s*&\s*3DS\s+([0-9,]+)\s*pts", txt, re.I):
            p10 += float(m.group(1).replace(",", ""))
        for m in re.finditer(r"Rewards\s+on\s+Scan\s*&\s*Pay\s+([0-9,]+)\s*pts", txt, re.I):
            p1 += float(m.group(1).replace(",", ""))
        for m in re.finditer(r"ExceptionRewards([A-Za-z]{3})(\d{2})\s+([0-9,]+)\s*pts", txt, re.I):
            mm = _MON_MAP.get(m.group(1).lower())
            if mm:
                exceptions.append((f"20{m.group(2)}-{mm}", float(m.group(3).replace(",", ""))))
    except Exception:
        pass
    return {
        "stmt_month": stmt_month,
        "p5": p5,
        "p10": p10,
        "p1": p1,
        "adjusted": adjusted,
        "t2_net": max((p10 + p1) - adjusted, 0.0),
        "exceptions": exceptions,
    }


def _matches_pdf_source(tx: dict[str, Any], pdf_filename: str) -> bool:
    src_id = str(tx.get("source_message_id") or "")
    return (
        src_id.endswith("/" + pdf_filename)
        or src_id == f"local:{pdf_filename}"
        or src_id == pdf_filename
    )


def _select_cycle_txs(
    card_txs: list[dict[str, Any]],
    stmt_month: str,
    spend_month: str,
    billing_start_day: int,
    match_by_pdf: bool,
    pdf_filename: str,
) -> list[dict[str, Any]]:
    """Select transactions belonging to a statement cycle.

    When `match_by_pdf` is True, statement-sourced transactions with a `.pdf` source_message_id are
    pinned strictly to their exact PDF filename (preventing empty statements from falling back to date
    slicing and pulling in boundary-date spends billed on a neighboring statement), while non-statement
    alerts inside the date window are still included.
    """
    if billing_start_day > 1:
        cycle_start_month = _prev_month(stmt_month, 1)
        start_iso = f"{cycle_start_month}-{billing_start_day:02d}"
        end_iso = f"{stmt_month}-{billing_start_day - 1:02d}"

        def _in_window(t: dict[str, Any]) -> bool:
            return start_iso <= t["tx_date"] <= end_iso
    else:
        def _in_window(t: dict[str, Any]) -> bool:
            return t["year_month"] == spend_month

    if not match_by_pdf:
        return [t for t in card_txs if _in_window(t)]

    selected: list[dict[str, Any]] = []
    for t in card_txs:
        src_id = str(t.get("source_message_id") or "")
        if t.get("source_type") == "statement" and src_id.lower().endswith(".pdf"):
            if _matches_pdf_source(t, pdf_filename):
                selected.append(t)
        elif _in_window(t):
            selected.append(t)
    return selected


def _classify_row_status(
    spend_inr: float,
    exp_pts: float,
    act_pts: float,
    diff_pts: float,
    diff_inr: float,
    bonus_lag: int,
    stmt_month: str,
    latest_stmt_month: str,
) -> tuple[str, str]:
    if spend_inr == 0 and act_pts > 0:
        return (
            "bonus",
            "Bank credited points for spends not present in DB for this cycle (or delayed prior-cycle credit).",
        )
    if diff_pts < -max(exp_pts * 0.22, 35.0) and abs(diff_inr) >= 40:
        if bonus_lag >= 1 and stmt_month >= _prev_month(latest_stmt_month, bonus_lag - 1):
            return (
                "pending_lag",
                f"Expected bonus points typically post with a {bonus_lag}-month delay.",
            )
        return (
            "shortfall",
            "Bank credited less than policy expectation — click 🔍 Expected to inspect MCCs or draft dispute.",
        )
    if diff_pts > max(exp_pts * 0.30, 50.0):
        return (
            "bonus",
            "Higher than base policy — typically delayed prior-month exception/bonus credits or SmartBuy/milestone points.",
        )
    if abs(diff_inr) >= 5:
        return ("verified", "Minor variance from billing-cycle cutoff dates or bank rounding.")
    return ("verified", "")


def _derive_balance_delta_earned(
    prev_closing: Optional[float],
    closing: float,
    snap_earned: float,
) -> tuple[float, bool]:
    """Derive cycle earned points from closing balance delta when statement prints no Earned column.

    Returns `(actual_pts, pool_redemption_occurred)`.
    """
    if snap_earned > 0 or prev_closing is None:
        return round(float(snap_earned), 1), False
    if closing >= prev_closing:
        return round(float(closing - prev_closing), 1), False
    return 0.0, True


def run_reward_audit(db_path: Path, months_per_card: int = 5) -> dict[str, Any]:
    stmt_root = PROJECT_ROOT / "card_statement"
    if not stmt_root.exists():
        return {
            "summary": {"audited": 0, "verified": 0, "shortfalls": 0, "bonuses": 0, "pending_lag": 0, "potential_claim_inr": 0},
            "card_rollups": [],
            "rows": [],
        }

    policies_map = _load_policies()

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        all_txs = [dict(r) for r in conn.execute("SELECT * FROM transactions WHERE status='ACTIVE'").fetchall()]
    finally:
        conn.close()

    txs_by_norm_bank: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in all_txs:
        txs_by_norm_bank[_norm_name(t["bank"])].append(t)

    rows: list[AuditRow] = []
    rollups: list[CardRollup] = []

    for folder in sorted(stmt_root.iterdir()):
        if not folder.is_dir() or folder.name not in CARD_REWARD_META:
            continue
        pdfs = [p for p in sorted(folder.glob("*.pdf")) if "payslip" not in p.name.lower()]
        if not pdfs:
            continue

        norm_folder = _norm_name(folder.name)
        card_txs = txs_by_norm_bank.get(norm_folder, [])
        card_cfg = policies_map.get(folder.name) or {}
        timing = card_cfg.get("timing") or {
            "statement_offset": 1,
            "bonus_lag": 0,
            "label": "Next statement (T+1)",
            "note": "Standard monthly billing cycle.",
        }
        offset = int(timing.get("statement_offset", 1))
        billing_start_day = int(timing.get("billing_start_day", 1))
        match_by_pdf = bool(timing.get("match_by_pdf", False))
        balance_delta_earned = bool(timing.get("balance_delta_earned", False))
        next_statement_credit = bool(timing.get("next_statement_credit", False))
        bonus_lag = int(timing.get("bonus_lag", 0))
        timing_label = str(timing.get("label", "Next statement (T+1)"))
        timing_note = str(timing.get("note", ""))

        card_rows: list[AuditRow] = []
        recent_pdfs = pdfs[-months_per_card:]
        latest_stmt_month = recent_pdfs[-1].name[:7] if recent_pdfs else ""

        # For balance-delta cards (e.g. Axis Rewards), load 1 preceding PDF to compute closing[t] - closing[t-1]
        prev_closing_by_pdf: dict[str, Optional[float]] = {}
        if balance_delta_earned and recent_pdfs:
            ext_pdfs = pdfs[-(months_per_card + 1):]
            running_prev: Optional[float] = None
            for p_ext in ext_pdfs:
                try:
                    s_ext = get_or_extract_pdf_points(db_path, folder.name, p_ext)
                except Exception:
                    continue
                prev_closing_by_pdf[p_ext.name] = running_prev
                if s_ext.closing > 0 or running_prev is not None:
                    running_prev = float(s_ext.closing)

        # For next-statement-credit cards (e.g. HSBC Live+ where month M spends credit on M+1 statement),
        # build a lookup of next-month statement earned credits by statement_month.
        next_stmt_earned_by_month: dict[str, Optional[float]] = {}
        if next_statement_credit and recent_pdfs:
            snaps_by_m: dict[str, float] = {}
            for p_all in pdfs:
                try:
                    s_all = get_or_extract_pdf_points(db_path, folder.name, p_all)
                    if re.match(r"^\d{4}-\d{2}$", s_all.statement_month):
                        snaps_by_m[s_all.statement_month] = float(s_all.earned)
                except Exception:
                    continue
            for m_str in snaps_by_m:
                y_i, mo_i = int(m_str[:4]), int(m_str[5:7])
                next_m = f"{y_i + 1:04d}-01" if mo_i == 12 else f"{y_i:04d}-{mo_i + 1:02d}"
                next_stmt_earned_by_month[m_str] = snaps_by_m.get(next_m)

        for pdf_path in reversed(recent_pdfs):
            try:
                snap = get_or_extract_pdf_points(db_path, folder.name, pdf_path)
            except Exception:
                continue
            stmt_month = snap.statement_month
            if not re.match(r"^\d{4}-\d{2}$", stmt_month):
                continue

            spend_month = _prev_month(stmt_month, offset)
            month_txs = _select_cycle_txs(
                card_txs, stmt_month, spend_month, billing_start_day, match_by_pdf, pdf_path.name
            )
            spend_inr = round(sum(t["amount"] for t in month_txs if t["tx_type"] == "DEBIT"), 2)

            pool_redemption = False
            if balance_delta_earned:
                act_pts, pool_redemption = _derive_balance_delta_earned(
                    prev_closing_by_pdf.get(pdf_path.name),
                    float(snap.closing),
                    float(snap.earned),
                )
            elif next_statement_credit:
                nxt = next_stmt_earned_by_month.get(stmt_month)
                act_pts = round(float(nxt), 1) if nxt is not None else 0.0
            else:
                act_pts = round(float(snap.earned), 1)

            if spend_inr <= 0 and act_pts <= 0 and not pool_redemption:
                continue

            exp_pts, policy, breakdown, tx_breakdown = _estimate_expected_rewards(
                folder.name, spend_month, month_txs, policies_map
            )
            diff_pts = round(act_pts - exp_pts, 1)
            diff_inr = round(diff_pts * snap.value_per_pt, 0)

            if pool_redemption:
                status = "verified"
                variance_note = "Shared Axis EDGE pool redemption occurred this cycle; verify earned points in Axis Open app."
            else:
                status, variance_note = _classify_row_status(
                    spend_inr, exp_pts, act_pts, diff_pts, diff_inr, bonus_lag, stmt_month, latest_stmt_month
                )
                if balance_delta_earned:
                    if stmt_month == latest_stmt_month and bonus_lag >= 1 and diff_pts < 0:
                        late_expected = sum(
                            float(r_tx["expected"])
                            for r_tx in tx_breakdown
                            if float(r_tx["expected"]) > 0
                            and (int(str(r_tx["date"])[8:10]) >= 28 or int(str(r_tx["date"])[8:10]) <= 1)
                        )
                        if late_expected > 0 and late_expected >= abs(diff_pts) - 0.5:
                            status = "pending_lag"
                            variance_note = "End-of-cycle spend (28th–1st) misses EDGE balance snapshot cutoff — points post on next statement."
                    elif diff_pts < 0 and act_pts == 0 and status == "verified":
                        variance_note = "Derived from EDGE balance Δ (0 pts credited; may reflect instant-discount promo exclusion — check Axis Open app)."
                elif folder.name == "SBI_PhonePe_SELECT" and spend_month >= "2026-07" and diff_pts < 0 and status == "verified":
                    variance_note = "Post-Jul 2026 SBI pays 0 RP on non-PhonePe UPI (indistinguishable from PhonePe UPI on statements)."

            top_txs = sorted(
                [t for t in month_txs if t["tx_type"] == "DEBIT"],
                key=lambda x: -x["amount"],
            )
            sup_email, subj, body = _build_dispute_draft(
                snap.card_name, spend_month, stmt_month, exp_pts, act_pts, diff_inr, policy, top_txs
            )

            row = AuditRow(
                card=snap.card_name,
                folder=folder.name,
                spend_month=spend_month,
                statement_month=stmt_month,
                timing_label=timing_label,
                spend_inr=spend_inr,
                tx_count=len(month_txs),
                expected_pts=exp_pts,
                actual_pts=act_pts,
                diff_pts=diff_pts,
                value_per_pt=snap.value_per_pt,
                diff_inr=diff_inr,
                status=status,
                variance_note=variance_note,
                policy_summary=policy,
                breakdown=breakdown,
                support_email=sup_email,
                dispute_subject=subj,
                dispute_body=body,
                tx_breakdown=tx_breakdown,
                pdf_filename=pdf_path.name,
            )
            card_rows.append(row)
            rows.append(row)

        if card_rows:
            if folder.name == "HDFC_PhonePe_Ultimo":
                # Program-level attribution across ALL PDFs in HDFC_PhonePe_Ultimo/:
                # 5% Select Online Brands -> stmt - 1 (T+1), net (10% + 1% - adjusted) -> stmt - 2 (T+2),
                # ExceptionRewards<Mon><YY> -> named spend month.
                attr_pts: dict[str, float] = defaultdict(float)
                attr_parts: dict[str, list[str]] = defaultdict(list)
                all_stmt_months: set[str] = set()
                for p_all in pdfs:
                    info = _extract_hdfc_ultimo_program_points(p_all)
                    sm = info["stmt_month"]
                    if not re.match(r"^\d{4}-\d{2}$", sm):
                        continue
                    all_stmt_months.add(sm)
                    t1_spend = _prev_month(sm, 1)
                    t2_spend = _prev_month(sm, 2)
                    if info["p5"] > 0:
                        attr_pts[t1_spend] += info["p5"]
                        attr_parts[t1_spend].append(f"5%: {info['p5']:.0f} ({sm})")
                    if info["t2_net"] > 0:
                        attr_pts[t2_spend] += info["t2_net"]
                        attr_parts[t2_spend].append(f"10%/1% T+2: {info['t2_net']:.0f} ({sm})")
                    for target_ym, exc_pts in info["exceptions"]:
                        attr_pts[target_ym] += exc_pts
                        attr_parts[target_ym].append(f"Exception: +{exc_pts:.0f} ({sm})")

                for r in card_rows:
                    r.actual_pts = round(attr_pts.get(r.spend_month, 0.0), 1)
                    r.diff_pts = round(r.actual_pts - r.expected_pts, 1)
                    r.diff_inr = round(r.diff_pts * r.value_per_pt, 0)
                    t2_stmt_expected = _prev_month(r.spend_month, -2)
                    t2_arrived = t2_stmt_expected in all_stmt_months
                    parts_str = ", ".join(attr_parts.get(r.spend_month, []))
                    if not t2_arrived and r.expected_pts > r.actual_pts:
                        r.status = "pending_lag"
                        r.variance_note = (
                            f"10%/1% PhonePe CashPoints post on T+2 (expected in {t2_stmt_expected} statement)."
                            + (f" Credited so far: {parts_str}." if parts_str else "")
                        )
                    else:
                        r.status, r.variance_note = _classify_row_status(
                            r.spend_inr, r.expected_pts, r.actual_pts, r.diff_pts, r.diff_inr,
                            bonus_lag=0, stmt_month=r.statement_month, latest_stmt_month=latest_stmt_month,
                        )
                        if r.diff_pts == 0:
                            r.variance_note = f"Program-attributed exact match ({parts_str})." if parts_str else ""
                        elif parts_str:
                            r.variance_note = f"Program-attributed ({parts_str}); residual {r.diff_pts:+.0f} pts from bank Scan & Pay posting."

            elif folder.name == "HDFC_Swiggy":
                # Post-May 2026 HDFC Swiggy cashback posts T+2 days per txn; carry-in lines dated
                # < spend_month-04 belong to the prior spend month.
                row_by_spend = {r.spend_month: r for r in card_rows}
                for r in card_rows:
                    if not r.pdf_filename or r.spend_month < "2026-05":
                        continue
                    carryin = _extract_hdfc_swiggy_carryin(folder / r.pdf_filename, r.spend_month, billing_start_day)
                    if carryin > 0:
                        prev_ym = _prev_month(r.spend_month, 1)
                        r.actual_pts = round(max(r.actual_pts - carryin, 0.0), 1)
                        r.diff_pts = round(r.actual_pts - r.expected_pts, 1)
                        r.diff_inr = round(r.diff_pts * r.value_per_pt, 0)
                        r.status, _ = _classify_row_status(
                            r.spend_inr, r.expected_pts, r.actual_pts, r.diff_pts, r.diff_inr,
                            bonus_lag, r.statement_month, latest_stmt_month,
                        )
                        if prev_ym in row_by_spend:
                            p_row = row_by_spend[prev_ym]
                            p_row.actual_pts = round(p_row.actual_pts + carryin, 1)
                            p_row.diff_pts = round(p_row.actual_pts - p_row.expected_pts, 1)
                            p_row.diff_inr = round(p_row.diff_pts * p_row.value_per_pt, 0)
                            p_row.status, _ = _classify_row_status(
                                p_row.spend_inr, p_row.expected_pts, p_row.actual_pts, p_row.diff_pts, p_row.diff_inr,
                                bonus_lag, p_row.statement_month, latest_stmt_month,
                            )
                            p_row.variance_note = f"Includes +₹{carryin:.2f} T+2 cashback carry-in posted on {r.statement_month} statement."
                            r.variance_note = f"Moved ₹{carryin:.2f} T+2 carry-in cashback back to {prev_ym}."
                        else:
                            r.variance_note = f"Excluded ₹{carryin:.2f} T+2 carry-in cashback from prior cycle ({prev_ym}, outside window)."

            elif folder.name.startswith("HDFC_"):
                # Re-attribute HDFC delayed ExceptionRewards<Mon><YY> credits (e.g. ExceptionRewardsAug26 credited in Nov)
                row_by_spend = {r.spend_month: r for r in card_rows}
                for r in card_rows:
                    if not r.pdf_filename:
                        continue
                    exc_list = _extract_hdfc_exception_credits(folder / r.pdf_filename)
                    for target_ym, exc_pts in exc_list:
                        if target_ym != r.spend_month and target_ym in row_by_spend:
                            t_row = row_by_spend[target_ym]
                            r.actual_pts = round(max(r.actual_pts - exc_pts, 0.0), 1)
                            r.diff_pts = round(r.actual_pts - r.expected_pts, 1)
                            r.diff_inr = round(r.diff_pts * r.value_per_pt, 0)
                            r.variance_note = f"Moved {exc_pts:.0f} pts delayed ExceptionRewards back to {target_ym}."

                            t_row.actual_pts = round(t_row.actual_pts + exc_pts, 1)
                            t_row.diff_pts = round(t_row.actual_pts - t_row.expected_pts, 1)
                            t_row.diff_inr = round(t_row.diff_pts * t_row.value_per_pt, 0)
                            t_row.variance_note = f"Includes +{exc_pts:.0f} pts ExceptionRewards credited later in {r.statement_month}."
                            if t_row.diff_pts >= -max(t_row.expected_pts * 0.22, 35.0):
                                t_row.status = "verified" if abs(t_row.diff_pts) <= max(t_row.expected_pts * 0.30, 50.0) else "bonus"
                            if r.diff_pts <= max(r.expected_pts * 0.30, 50.0) and r.diff_pts >= -max(r.expected_pts * 0.22, 35.0):
                                r.status = "verified"

            completed_rows = [cr for cr in card_rows if cr.status != "pending_lag"]
            pending_rows = [cr for cr in card_rows if cr.status == "pending_lag"]
            rollup_rows = completed_rows if completed_rows else card_rows

            tot_spend = round(sum(r.spend_inr for r in rollup_rows), 2)
            tot_exp = round(sum(r.expected_pts for r in rollup_rows), 1)
            tot_act = round(sum(r.actual_pts for r in rollup_rows), 1)
            net_diff_pts = round(tot_act - tot_exp, 1)
            vpt = rollup_rows[0].value_per_pt
            net_diff_inr = round(net_diff_pts * vpt, 0)

            if not completed_rows:
                r_status = "pending_lag"
                r_note = "Cashback/bonus posts with a 1-cycle (up to 45-day) delay — verify once next statement arrives."
            elif net_diff_pts < -max(tot_exp * 0.20, 60.0) and abs(net_diff_inr) >= 100:
                r_status = "shortfall"
                r_note = "Multi-month net shortfall — inspect cycle-by-cycle 🔍 Expected math below or draft a dispute."
            elif net_diff_pts > max(tot_exp * 0.25, 60.0):
                r_status = "bonus"
                if any(cr.spend_inr == 0 and cr.actual_pts > 0 for cr in rollup_rows):
                    r_note = "Includes points credited on cycles whose statement transactions are not in DB."
                else:
                    r_note = "Bank credited more than conservative base policy (accelerated / milestone / partner bonus)."
            else:
                r_status = "verified"
                if abs(net_diff_inr) == 0:
                    r_note = ""
                elif folder.name == "Axis_SuperMoney_RuPay":
                    r_note = "Axis prints uncapped Earned on statement before capping bill credit at ₹100/mo."
                elif folder.name == "SBI_PhonePe_SELECT" and net_diff_pts < 0 and any(r.spend_month >= "2026-07" for r in rollup_rows):
                    r_note = "Minor negative variance reflects SBI's Jul 2026 rule paying 0 RP on non-PhonePe UPI (indistinguishable from PhonePe UPI on statements)."
                elif folder.name == "HDFC_PhonePe_Ultimo":
                    r_note = "Program-attributed completed cycles (5% T+1, 10%/1% T+2, ExceptionRewards); minor residual from bank Scan & Pay posting."
                elif folder.name == "Axis_Rewards" and net_diff_pts < 0:
                    r_note = "Derived from EDGE closing balance Δ; uncredited cycle likely reflects instant-discount promo exclusion — verify in Axis Open app."
                elif abs(net_diff_inr) <= 25:
                    r_note = "Exact within ±₹25 (per-transaction rounding & cycle-date cutoffs)."
                else:
                    r_note = "Minor variance from billing-cycle cutoff dates, rounding, or partner bonus adjustments."

            if completed_rows and pending_rows:
                pend_months = ", ".join(sorted(r.spend_month for r in pending_rows))
                pend_note = f"{len(pending_rows)} latest cycle ({pend_months}) pending_lag excluded from completed totals."
                r_note = f"{r_note} {pend_note}".strip()

            months_sorted = sorted(r.spend_month for r in rollup_rows)
            rollups.append(
                CardRollup(
                    card=rollup_rows[0].card,
                    folder=folder.name,
                    cycles_audited=len(rollup_rows),
                    period_label=f"{months_sorted[0]} → {months_sorted[-1]}",
                    timing_label=timing_label,
                    timing_note=timing_note,
                    total_spend_inr=tot_spend,
                    total_expected_pts=tot_exp,
                    total_actual_pts=tot_act,
                    net_diff_pts=net_diff_pts,
                    net_diff_inr=net_diff_inr,
                    status=r_status,
                    variance_note=r_note,
                )
            )

    order = {"shortfall": 0, "pending_lag": 1, "verified": 2, "bonus": 3}
    rows.sort(key=lambda r: (order.get(r.status, 9), -int(r.statement_month.replace("-", ""))))
    rollups.sort(key=lambda r: (order.get(r.status, 9), -r.total_spend_inr))

    shortfalls = [r for r in rows if r.status == "shortfall"]
    pending_lag = [r for r in rows if r.status == "pending_lag"]
    verified = [r for r in rows if r.status == "verified"]
    bonuses = [r for r in rows if r.status == "bonus"]
    potential_claim = sum(abs(r.net_diff_inr) for r in rollups if r.status == "shortfall")

    return {
        "summary": {
            "audited": len(rows),
            "verified": len(verified),
            "shortfalls": len(shortfalls),
            "pending_lag": len(pending_lag),
            "bonuses": len(bonuses),
            "potential_claim_inr": round(potential_claim, 0),
        },
        "card_rollups": [asdict(r) for r in rollups],
        "rows": [asdict(r) for r in rows],
    }
