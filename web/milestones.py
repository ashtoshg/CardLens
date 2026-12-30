"""Config-driven Credit Card Milestones, Monthly Caps & Annual Fee-Waiver Tracker."""

from __future__ import annotations

import calendar
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from src.config_loader import load_yaml
from web.reward_auditor import _load_policies, _matches_tier, resolve_policy_version

FEE_TX_RE = re.compile(
    r"joining\s*fee|annual\s*fee|renewal\s*fee|membership\s*fee|late\s*(?:payment\s*)?fee|"
    r"finance\s*charge|interest\s*charge|cash\s*advance\s*fee|overlimit\s*fee|\bigst\b|\bcgst\b|\bsgst\b",
    re.I,
)

# Categories generally excluded by Indian banks from annual fee waivers & spend milestones
WAIVER_EXCL_CATEGORIES = {"Wallet & UPI", "Rent & Education", "Government & Tax"}

MONTH_ABBR = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
MONTH_NAMES = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def ensure_milestone_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS card_milestone_settings (
            card_key TEXT PRIMARY KEY,
            anniversary_month INTEGER DEFAULT 0,
            is_ltf INTEGER DEFAULT -1,
            notes TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def save_card_milestone_setting(
    conn: sqlite3.Connection,
    card_key: str,
    anniversary_month: Optional[int] = None,
    is_ltf: Optional[bool] = None,
    notes: Optional[str] = None,
) -> None:
    ensure_milestone_schema(conn)
    row = conn.execute(
        "SELECT anniversary_month, is_ltf, notes FROM card_milestone_settings WHERE card_key = ?",
        (card_key,),
    ).fetchone()
    cur_ann = int(row[0]) if row else 0
    cur_ltf = int(row[1]) if row else -1
    cur_notes = str(row[2]) if row else ""

    if anniversary_month is not None:
        cur_ann = anniversary_month if 0 <= anniversary_month <= 12 else cur_ann
    if is_ltf is not None:
        cur_ltf = 1 if is_ltf else 0
    if notes is not None:
        cur_notes = notes.strip()

    conn.execute(
        """
        INSERT OR REPLACE INTO card_milestone_settings (card_key, anniversary_month, is_ltf, notes, updated_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (card_key, cur_ann, cur_ltf, cur_notes, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def _norm_card_token(name: str) -> str:
    s = (name or "").lower().replace("+", "plus")
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s


def _match_policy_key(bank_label: str, policy_keys: list[str]) -> Optional[str]:
    norm_b = _norm_card_token(bank_label)
    if not norm_b:
        return None
    for pk in policy_keys:
        if _norm_card_token(pk) == norm_b:
            return pk
    for pk in sorted(policy_keys, key=len, reverse=True):
        npk = _norm_card_token(pk)
        if npk and (npk in norm_b or norm_b in npk):
            return pk
    return None


def _load_optional_profile_hints(db_path: Path) -> dict[str, dict[str, Any]]:
    """Optionally read LTF / renewal-month hints from gitignored data/banking_profile.yaml."""
    hints: dict[str, dict[str, Any]] = {}
    prof_path = db_path.parent / "banking_profile.yaml"
    if not prof_path.exists():
        return hints
    try:
        raw = load_yaml(prof_path) or {}
        for grp in raw.get("active_credit_cards") or []:
            for card in grp.get("cards") or []:
                cname = str(card.get("name") or "").strip()
                if not cname:
                    continue
                fee_st = str(card.get("fee_status") or "")
                low = fee_st.lower()
                is_ltf: Optional[bool] = None
                if low.startswith("ltf"):
                    is_ltf = True
                elif any(w in low for w in ("paid", "fyf", "renewal")):
                    is_ltf = False

                ann_month: Optional[int] = None
                m_ren = re.search(
                    r"(?:renewal\s+due|opened|upgraded)\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)",
                    low,
                )
                if m_ren:
                    ann_month = MONTH_ABBR.get(m_ren.group(1))
                elif card.get("added_date"):
                    m_ad = re.match(r"^\d{4}-(\d{2})", str(card["added_date"]))
                    if m_ad:
                        ann_month = int(m_ad.group(1))

                hints[_norm_card_token(cname)] = {
                    "is_ltf": is_ltf,
                    "anniversary_month": ann_month,
                    "fee_note": fee_st,
                }
    except Exception:
        pass
    return hints


def _shift_month(y: int, m: int, delta_months: int) -> tuple[int, int]:
    total = y * 12 + (m - 1) + delta_months
    return total // 12, (total % 12) + 1


def _compute_period_window(
    period: str,
    today: date,
    anniversary_month: int,
    cycle_start_day: int = 1,
    offset: int = 0,
) -> tuple[date, date, str]:
    if period == "calendar_month":
        y, m = _shift_month(today.year, today.month, -offset)
        start = date(y, m, 1)
        end = date(y, m, calendar.monthrange(y, m)[1])
        return start, end, f"{MONTH_NAMES[start.month]} {start.year}"

    if period == "billing_cycle":
        day = max(1, min(28, int(cycle_start_day or 1)))
        if today.day >= day:
            sy, sm = today.year, today.month
        else:
            sy, sm = _shift_month(today.year, today.month, -1)
        if offset:
            sy, sm = _shift_month(sy, sm, -offset)
        start = date(sy, sm, day)
        ny, nm = _shift_month(sy, sm, 1)
        end = date(ny, nm, day) - timedelta(days=1)
        return start, end, f"{start.day} {MONTH_NAMES[start.month]} – {end.day} {MONTH_NAMES[end.month]}"

    if period == "quarter":
        q_idx = (today.month - 1) // 3
        q_start_m = q_idx * 3 + 1
        sy, sm = _shift_month(today.year, q_start_m, -3 * offset)
        ey, em = _shift_month(sy, sm, 2)
        start = date(sy, sm, 1)
        end = date(ey, em, calendar.monthrange(ey, em)[1])
        q_num = ((sm - 1) // 3) + 1
        return start, end, f"Q{q_num} {sy} ({MONTH_NAMES[sm]}–{MONTH_NAMES[em]})"

    # anniversary_year
    ann_m = anniversary_month if 1 <= anniversary_month <= 12 else 1
    start_y = (today.year if today.month >= ann_m else today.year - 1) - offset
    start = date(start_y, ann_m, 1)
    end = date(start_y + 1, ann_m, 1) - timedelta(days=1)
    return start, end, f"{MONTH_NAMES[start.month]} {start.year} – {MONTH_NAMES[end.month]} {end.year}"


def _matches_milestone_rule(match_key: Optional[str], m_raw: str, cat: str) -> bool:
    if not match_key or match_key == "base":
        return True
    if match_key == "hsbc_live_10pct":
        return cat in (
            "Dining & Food Delivery",
            "Groceries & Quick Commerce",
            "Utilities & Telecom",
            "Departmental & Apparel",
        )
    return _matches_tier(match_key, m_raw, cat)


def _sum_eligible_spend(
    txs: list[dict[str, Any]],
    w_start_iso: str,
    w_end_iso: str,
    kind: str,
    match_key: Optional[str],
    excl_cats: set[str],
    excl_mccs: set[str],
    excl_re: Optional[re.Pattern[str]],
) -> tuple[float, int, list[dict[str, Any]]]:
    spent = 0.0
    matched_txs: list[dict[str, Any]] = []
    for t in txs:
        if not (w_start_iso <= t["tx_date"] <= w_end_iso):
            continue
        if FEE_TX_RE.search(t["merchant_raw"]):
            continue
        if kind == "cap":
            if t["category"] in excl_cats or (t["mcc"] and t["mcc"] in excl_mccs):
                continue
            if excl_re and excl_re.search(t["merchant_raw"]):
                continue
        else:
            # Waivers & spend milestones count almost all retail spends except wallet/rent/govt
            if t["category"] in WAIVER_EXCL_CATEGORIES:
                continue
        if not _matches_milestone_rule(match_key, t["merchant_raw"], t["category"]):
            continue
        delta = t["amount"] if t["tx_type"] == "DEBIT" else -t["amount"]
        spent += delta
        matched_txs.append(
            {
                "date": t["tx_date"],
                "merchant": t["merchant_raw"],
                "category": t["category"],
                "amount": round(delta, 2),
            }
        )
    matched_txs.reverse()  # newest first
    return round(max(0.0, spent), 2), len(matched_txs), matched_txs[:150]


def compute_milestones_dashboard(
    conn: sqlite3.Connection,
    db_path: Path,
    cap_offset: int = 0,
    today: Optional[date] = None,
) -> dict[str, Any]:
    ensure_milestone_schema(conn)
    ref_today = today or date.today()
    cap_offset = 1 if cap_offset >= 1 else 0
    policies = _load_policies()
    policy_keys = list(policies.keys())
    profile_hints = _load_optional_profile_hints(db_path)

    saved_settings: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT card_key, anniversary_month, is_ltf, notes FROM card_milestone_settings").fetchall():
        saved_settings[r[0]] = {
            "anniversary_month": int(r[1] or 0),
            "is_ltf": int(r[2] if r[2] is not None else -1),
            "notes": str(r[3] or ""),
        }

    cutoff_iso = (ref_today - timedelta(days=460)).isoformat()
    earliest_by_key: dict[str, str] = {}
    last_by_key: dict[str, str] = {}
    display_by_key: dict[str, str] = {}

    for r in conn.execute(
        "SELECT bank, MIN(tx_date) AS first_d, MAX(tx_date) AS last_d FROM transactions WHERE status='ACTIVE' GROUP BY bank"
    ).fetchall():
        bank_lbl = str(r[0] or "")
        pk = _match_policy_key(bank_lbl, policy_keys)
        if not pk:
            continue
        if pk not in earliest_by_key or (r[1] and r[1] < earliest_by_key[pk]):
            earliest_by_key[pk] = r[1]
        if pk not in last_by_key or (r[2] and r[2] > last_by_key[pk]):
            last_by_key[pk] = r[2]
        if pk not in display_by_key or "+" in bank_lbl:
            display_by_key[pk] = bank_lbl

    txs_by_key: dict[str, list[dict[str, Any]]] = {}
    for r in conn.execute(
        """
        SELECT tx_date, bank, merchant_raw, amount, tx_type, mcc, category
        FROM transactions
        WHERE status='ACTIVE' AND tx_date >= ?
        ORDER BY tx_date ASC
        """,
        (cutoff_iso,),
    ).fetchall():
        pk = _match_policy_key(str(r[1] or ""), policy_keys)
        if not pk:
            continue
        txs_by_key.setdefault(pk, []).append(
            {
                "tx_date": str(r[0]),
                "merchant_raw": str(r[2] or ""),
                "amount": float(r[3] or 0.0),
                "tx_type": str(r[4] or "DEBIT"),
                "mcc": str(r[5] or ""),
                "category": str(r[6] or "Other"),
            }
        )

    monthly_caps: list[dict[str, Any]] = []
    cards_out: list[dict[str, Any]] = []

    summary = {
        "cards_tracked": 0,
        "milestones_achieved": 0,
        "waivers_at_risk": 0,
        "caps_near_limit": 0,
        "total_trackers": 0,
    }

    recent_cutoff = (ref_today - timedelta(days=540)).isoformat()
    for pk, pol in policies.items():
        ms_rules = pol.get("milestones") or []
        if not ms_rules or pk not in earliest_by_key:
            continue
        if (last_by_key.get(pk) or "") < recent_cutoff:
            continue

        card_display = display_by_key.get(pk) or pk.replace("_", " ")
        annual_fee_str = str(pol.get("annual_fee") or "")
        timing = pol.get("timing") or {}
        default_cycle_day = int(timing.get("billing_start_day") or 1)
        active_ver = resolve_policy_version(pol, ref_today.strftime("%Y-%m")) or {}
        excl_cats = set(active_ver.get("excluded_categories") or [])
        excl_mccs = {str(x) for x in (active_ver.get("excluded_mccs") or [])}
        excl_re_str = active_ver.get("excluded_merchants_re") or ""
        excl_re = re.compile(excl_re_str, re.I) if excl_re_str else None

        usr = saved_settings.get(pk, {})
        prof_hint = profile_hints.get(_norm_card_token(pk)) or profile_hints.get(_norm_card_token(card_display)) or {}

        if usr.get("is_ltf", -1) in (0, 1):
            is_ltf = bool(usr["is_ltf"])
        elif prof_hint.get("is_ltf") is not None:
            is_ltf = bool(prof_hint["is_ltf"])
        else:
            is_ltf = annual_fee_str.strip().upper() == "LTF"

        if usr.get("anniversary_month", 0) > 0:
            ann_month = int(usr["anniversary_month"])
        elif prof_hint.get("anniversary_month"):
            ann_month = int(prof_hint["anniversary_month"])
        else:
            try:
                ann_month = int(earliest_by_key[pk].split("-")[1])
            except Exception:
                ann_month = 1

        card_txs = txs_by_key.get(pk) or []
        first_tx_date = date.fromisoformat(earliest_by_key[pk])
        card_trackers: list[dict[str, Any]] = []

        for rule in ms_rules:
            kind = str(rule.get("kind") or "milestone")
            period = str(rule.get("period") or "anniversary_year")
            target = float(rule.get("target") or 0.0)
            if target <= 0:
                continue
            c_day = int(rule.get("cycle_start_day") or default_cycle_day or 1)
            match_key = rule.get("match")
            use_offset = cap_offset if kind == "cap" else 0

            w_start, w_end, w_label = _compute_period_window(period, ref_today, ann_month, c_day, offset=use_offset)
            spent, tx_count, matched_txs = _sum_eligible_spend(
                card_txs, w_start.isoformat(), w_end.isoformat(), kind, match_key, excl_cats, excl_mccs, excl_re
            )

            # For monthly caps on current cycle (offset=0), also compute previous cycle for context
            prev_spent = None
            prev_label = ""
            if kind == "cap" and use_offset == 0:
                p_start, p_end, prev_label = _compute_period_window(period, ref_today, ann_month, c_day, offset=1)
                prev_spent, _, _ = _sum_eligible_spend(
                    card_txs, p_start.isoformat(), p_end.isoformat(), kind, match_key, excl_cats, excl_mccs, excl_re
                )

            remaining = round(max(0.0, target - spent), 2)
            pct = round((spent / target) * 100.0, 1)
            pct_bar = min(100.0, pct)

            days_total = max(1, (w_end - w_start).days + 1)
            active_start = max(w_start, first_tx_date) if kind != "cap" else w_start
            days_elapsed = max(1, min(days_total, (ref_today - active_start).days + 1))
            days_left = max(0, (w_end - ref_today).days)
            pace_pct = round((days_elapsed / days_total) * 100.0, 1)
            projected = (spent / max(days_elapsed, 30)) * days_total if spent > 0 else 0.0

            if kind == "waiver":
                if is_ltf:
                    status, color = "LTF — No Fee", "slate"
                elif spent >= target:
                    status, color = "Fee Waived ✓", "green"
                    summary["milestones_achieved"] += 1
                elif projected >= target * 0.90 or pct >= 75:
                    status, color = "On Pace", "blue"
                elif days_left <= 120:
                    status, color = "Waiver At Risk", "red"
                    summary["waivers_at_risk"] += 1
                else:
                    status, color = "Behind Pace", "amber"
                    summary["waivers_at_risk"] += 1
            elif kind == "cap":
                if spent >= target:
                    status, color = "Cap Hit — Switch Card", "red"
                    summary["caps_near_limit"] += 1
                elif pct >= 80:
                    status, color = "Near Cap", "amber"
                    summary["caps_near_limit"] += 1
                else:
                    status, color = "Headroom Open", "green"
            else:
                if spent >= target:
                    status, color = "Achieved ✓", "green"
                    summary["milestones_achieved"] += 1
                elif projected >= target * 0.90:
                    status, color = "On Pace", "blue"
                elif pct >= 60 and days_left <= 45:
                    status, color = "Close!", "amber"
                else:
                    status, color = "In Progress", "slate"

            item = {
                "card_key": pk,
                "card": card_display,
                "name": str(rule.get("name") or "Milestone"),
                "kind": kind,
                "period": period,
                "window_label": w_label,
                "window_start": w_start.isoformat(),
                "window_end": w_end.isoformat(),
                "days_left": days_left,
                "pace_pct": pace_pct,
                "spent": spent,
                "target": target,
                "remaining": remaining,
                "pct": pct,
                "pct_bar": pct_bar,
                "tx_count": tx_count,
                "reward": str(rule.get("reward") or ""),
                "status": status,
                "color": color,
                "is_ltf": is_ltf,
                "prev_spent": prev_spent,
                "prev_label": prev_label,
                "transactions": matched_txs,
            }
            summary["total_trackers"] += 1
            if kind == "cap":
                monthly_caps.append(item)
            else:
                card_trackers.append(item)

        if card_trackers or any(c["card_key"] == pk for c in monthly_caps):
            summary["cards_tracked"] += 1
        if card_trackers:
            cards_out.append(
                {
                    "card_key": pk,
                    "card": card_display,
                    "annual_fee": "LTF" if is_ltf else (annual_fee_str or "Paid"),
                    "is_ltf": is_ltf,
                    "anniversary_month": ann_month,
                    "anniversary_label": MONTH_NAMES[ann_month],
                    "trackers": card_trackers,
                }
            )

    cards_out.sort(key=lambda c: (1 if c["is_ltf"] else 0, -max((t["pct"] for t in c["trackers"]), default=0.0)))
    monthly_caps.sort(key=lambda x: (-x["pct"], -(x["prev_spent"] or 0.0)))

    return {
        "has_data": summary["total_trackers"] > 0,
        "as_of": ref_today.isoformat(),
        "cap_offset": cap_offset,
        "summary": summary,
        "monthly_caps": monthly_caps,
        "cards": cards_out,
    }
