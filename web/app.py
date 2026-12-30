from __future__ import annotations

import csv
import io
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.alert_parser import parse_alert_email
from src.categorizer import MerchantCategorizer
from src.config_loader import EmailAccountConfig, PROJECT_ROOT, build_passwords_from_profile, load_yaml
from src.gmail_client import GmailAccountClient, get_credentials
from src.pdf_parser import PDFDecryptionError, decrypt_pdf_bytes, detect_bank_key, extract_text_from_pdf
from src.plugin_sync import CONNECTED_ACCOUNTS, _extract_card_name_hint, gmail_fetch_message, gmail_search
from src.points_tracker import CARD_REWARD_META
from src.statement_parser import parse_statement_text
from src.storage import SpendStorage
from web.ai_chat import (
    build_anonymized_context,
    get_public_ai_status,
    list_available_models,
    run_ai_chat,
    save_ai_settings,
)
from web.cache_store import (
    compute_data_version,
    ensure_cache_schema,
    get_or_compute_cached,
    get_or_extract_pdf_points,
    warm_caches_in_background,
)
from web.credit_bureau import (
    BUREAU_PDF_DIR,
    BureauReport,
    archive_unlocked_bureau_pdf,
    build_bureau_passwords,
    get_credit_score_dashboard,
    parse_bureau_pdf_text,
    parse_cibil_enquiry_alert,
    parse_uploaded_bureau_pdf,
    save_bureau_report,
)
from web.demo_data import (
    clear_demo_data,
    has_demo_transactions,
    has_real_transactions,
    load_demo_data,
)
from web.milestones import compute_milestones_dashboard, save_card_milestone_setting
from web.recommender import compute_llm_recommendations, compute_recommendations
from web.reward_auditor import run_reward_audit

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("cardlens_web")

DATA_DIR = Path(os.environ.get("CARDLENS_DATA_DIR", str(PROJECT_ROOT / "data")))
STATEMENTS_DIR = Path(os.environ.get("CARDLENS_STATEMENTS_DIR", str(PROJECT_ROOT / "card_statement")))
SECRETS_DIR = Path(os.environ.get("CARDLENS_SECRETS_DIR", str(PROJECT_ROOT / "secrets")))
DB_PATH = DATA_DIR / "spend.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"
BANKS_CFG = load_yaml(PROJECT_ROOT / "config" / "banks.yaml")
MERCHANT_RULES = load_yaml(PROJECT_ROOT / "config" / "merchant_rules.yaml")

ONLINE_EXCLUSIONS = re.compile(
    r"ajio|flipkart|amazon|swiggy|zomato|instamart|hospital|cred|bbps|makemytrip|ixigo|agoda|myntra|reliance|indigo|airtel",
    re.I,
)
UPI_PATTERN = re.compile(r"\bupi\b|paytmqr|bharatpe|@ybl|@pty|@ok|@ibl|@axl|superyes|vyapar", re.I)

app = FastAPI(title="CardLens — Indian Credit Card Spend Analyzer & Optimizer", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# In-memory OAuth state store: state -> {"redirect_uri": ..., "journey_start": ..., "code_verifier": ...}
_oauth_states: dict[str, dict[str, Any]] = {}


def _get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Ensure schema exists
    st = SpendStorage(DB_PATH)
    st.close()
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_checkpoints (
            account_email TEXT PRIMARY KEY,
            journey_start_date TEXT NOT NULL,
            last_synced_date TEXT NOT NULL,
            last_sync_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def _get_checkpoint(account_email: str) -> Optional[dict[str, str]]:
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT account_email, journey_start_date, last_synced_date, last_sync_at "
            "FROM sync_checkpoints WHERE account_email = ?",
            (account_email,),
        ).fetchone()
        if row:
            return dict(row)
        # Fallback: derive from existing transactions if user synced previously via CLI
        agg = conn.execute(
            "SELECT MIN(tx_date) AS min_d, MAX(tx_date) AS max_d FROM transactions WHERE status='ACTIVE' AND account_email = ?",
            (account_email,),
        ).fetchone()
        if agg and agg["max_d"]:
            return {
                "account_email": account_email,
                "journey_start_date": agg["min_d"],
                "last_synced_date": agg["max_d"],
                "last_sync_at": "",
            }
        return None
    finally:
        conn.close()


def _upsert_checkpoint(account_email: str, journey_start_date: str, last_synced_date: str) -> None:
    conn = _get_conn()
    try:
        conn.execute(
            """
            INSERT INTO sync_checkpoints (account_email, journey_start_date, last_synced_date, last_sync_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(account_email) DO UPDATE SET
                journey_start_date = CASE
                    WHEN excluded.journey_start_date < sync_checkpoints.journey_start_date
                    THEN excluded.journey_start_date ELSE sync_checkpoints.journey_start_date
                END,
                last_synced_date = CASE
                    WHEN excluded.last_synced_date > sync_checkpoints.last_synced_date
                    THEN excluded.last_synced_date ELSE sync_checkpoints.last_synced_date
                END,
                last_sync_at = excluded.last_sync_at
            """,
            (account_email, journey_start_date, last_synced_date, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def _normalize_start_date(raw: str) -> str:
    s = (raw or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    if re.fullmatch(r"\d{4}-\d{2}", s):
        return f"{s}-01"
    # Default fallback: 1 year ago
    return (date.today() - timedelta(days=365)).isoformat()


def _compute_fetch_window(account_email: str, requested_journey_start: str = "") -> tuple[str, str, bool]:
    """Return (fetch_after_iso, journey_start_iso, is_incremental).

    - First time: backfills from requested_journey_start (user's credit card journey start date).
    - Subsequent syncs: fetches only after (last_synced_date - 7 days) so already-synced months are skipped!
    """
    cp = _get_checkpoint(account_email)
    if cp and cp.get("last_synced_date"):
        last_d = date.fromisoformat(cp["last_synced_date"])
        # 7-day safety overlap so late-arriving monthly statements are never missed
        after_d = last_d - timedelta(days=7)
        journey_start = cp.get("journey_start_date") or _normalize_start_date(requested_journey_start)
        # If user explicitly asked for an earlier journey start date than we have, honor backfill from there
        if requested_journey_start:
            req_start = _normalize_start_date(requested_journey_start)
            if req_start < journey_start:
                return req_start, req_start, False
        return after_d.isoformat(), journey_start, True

    journey_start = _normalize_start_date(requested_journey_start)
    return journey_start, journey_start, False


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/journey", response_class=HTMLResponse)
@app.get("/insights", response_class=HTMLResponse)
@app.get("/transactions", response_class=HTMLResponse)
@app.get("/points", response_class=HTMLResponse)
@app.get("/reward-audit", response_class=HTMLResponse)
@app.get("/milestones", response_class=HTMLResponse)
@app.get("/credit-score", response_class=HTMLResponse)
@app.get("/best-cards", response_class=HTMLResponse)
@app.get("/connect", response_class=HTMLResponse)
def serve_index() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    return HTMLResponse(
        index_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/api/overview")
def api_overview(
    months: int = Query(default=12, ge=1, le=60),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    return get_or_compute_cached(
        DB_PATH,
        f"overview:{months}",
        lambda: _compute_overview(months),
        force_refresh=refresh,
    )


def _compute_overview(months: int) -> dict[str, Any]:
    conn = _get_conn()
    try:
        all_rows = conn.execute("SELECT * FROM transactions WHERE status='ACTIVE' ORDER BY tx_date").fetchall()
    finally:
        conn.close()

    if not all_rows:
        return {
            "empty": True,
            "data_coverage": {
                "earliest_date": None,
                "latest_date": None,
                "earliest_month": None,
                "latest_month": None,
                "checkpoints": [],
            },
            "kpis": {},
            "monthly_trend": [],
            "categories": [],
            "cards": [],
            "barbell": [],
            "day_of_week": [],
            "top_merchants": [],
            "heatmap": {"categories": [], "cards": [], "values": []},
            "available_months": [],
        }

    distinct_months = sorted({r["year_month"] for r in all_rows})
    # Exclude partial current month if it has < 5 txns when computing clean LTM window
    clean_months = [m for m in distinct_months if not (m == distinct_months[-1] and sum(1 for r in all_rows if r["year_month"] == m) < 5)]
    window_months = set(clean_months[-months:]) if clean_months else set(distinct_months[-months:])
    ltm = [r for r in all_rows if r["year_month"] in window_months]

    # KPIs
    all_net = sum(r["amount"] if r["tx_type"] == "DEBIT" else -r["amount"] for r in all_rows)
    ltm_gross = sum(r["amount"] for r in ltm if r["tx_type"] == "DEBIT")
    ltm_refunds = sum(r["amount"] for r in ltm if r["tx_type"] == "CREDIT")
    ltm_net = ltm_gross - ltm_refunds
    n_months = max(len(window_months), 1)

    # Local UPI QR vs Standard Card
    upi_all_amt = 0.0
    upi_all_cnt = 0
    upi_qr_amt = 0.0
    upi_qr_cnt = 0
    card_amt = 0.0
    card_cnt = 0
    for r in ltm:
        if r["tx_type"] != "DEBIT":
            continue
        if UPI_PATTERN.search(r["merchant_raw"]):
            upi_all_amt += r["amount"]
            upi_all_cnt += 1
            if not ONLINE_EXCLUSIONS.search(r["merchant_raw"]):
                upi_qr_amt += r["amount"]
                upi_qr_cnt += 1
        else:
            card_amt += r["amount"]
            card_cnt += 1

    # Monthly trend (last 18 months)
    by_ym = defaultdict(lambda: {"gross": 0.0, "refunds": 0.0, "net": 0.0, "count": 0})
    for r in all_rows:
        ym = r["year_month"]
        by_ym[ym]["count"] += 1
        if r["tx_type"] == "DEBIT":
            by_ym[ym]["gross"] += r["amount"]
            by_ym[ym]["net"] += r["amount"]
        else:
            by_ym[ym]["refunds"] += r["amount"]
            by_ym[ym]["net"] -= r["amount"]
    monthly_trend = [
        {"month": ym, **{k: round(v, 2) if isinstance(v, float) else v for k, v in by_ym[ym].items()}}
        for ym in distinct_months[-18:]
    ]

    # Categories
    cat_map = defaultdict(lambda: {"net": 0.0, "count": 0})
    for r in ltm:
        delta = r["amount"] if r["tx_type"] == "DEBIT" else -r["amount"]
        cat_map[r["category"]]["net"] += delta
        cat_map[r["category"]]["count"] += 1
    categories = [
        {"category": c, "net": round(d["net"], 2), "count": d["count"], "monthly_avg": round(d["net"] / n_months, 2)}
        for c, d in sorted(cat_map.items(), key=lambda x: -x[1]["net"])
    ]

    # Cards
    card_map = defaultdict(lambda: {"spend": 0.0, "refunds": 0.0, "net": 0.0, "count": 0})
    for r in ltm:
        b = r["bank"]
        card_map[b]["count"] += 1
        if r["tx_type"] == "DEBIT":
            card_map[b]["spend"] += r["amount"]
            card_map[b]["net"] += r["amount"]
        else:
            card_map[b]["refunds"] += r["amount"]
            card_map[b]["net"] -= r["amount"]
    cards = [
        {"card": b, **{k: round(v, 2) if isinstance(v, float) else v for k, v in d.items()}}
        for b, d in sorted(card_map.items(), key=lambda x: -x[1]["net"])
    ]

    # Barbell ticket-size buckets
    debits = [r["amount"] for r in ltm if r["tx_type"] == "DEBIT"]
    tot_n = max(len(debits), 1)
    tot_a = max(sum(debits), 1.0)
    buckets = [
        ("<₹500", 0, 500),
        ("₹500–2k", 500, 2000),
        ("₹2k–10k", 2000, 10000),
        ("₹10k–25k", 10000, 25000),
        (">₹25k", 25000, 1e9),
    ]
    barbell = []
    for lbl, lo, hi in buckets:
        sub = [a for a in debits if lo <= a < hi]
        barbell.append(
            {
                "bucket": lbl,
                "tx_count": len(sub),
                "tx_pct": round(len(sub) / tot_n * 100, 1),
                "spend": round(sum(sub), 2),
                "spend_pct": round(sum(sub) / tot_a * 100, 1),
            }
        )

    # Day of week
    dow_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    dow_amt = [0.0] * 7
    dow_cnt = [0] * 7
    for r in ltm:
        if r["tx_type"] != "DEBIT":
            continue
        idx = date.fromisoformat(r["tx_date"]).weekday()
        dow_amt[idx] += r["amount"]
        dow_cnt[idx] += 1
    day_of_week = [
        {"day": dow_names[i], "spend": round(dow_amt[i], 2), "count": dow_cnt[i]}
        for i in range(7)
    ]

    # Top 10 merchants
    m_map = defaultdict(lambda: {"net": 0.0, "count": 0, "category": ""})
    for r in ltm:
        m = r["merchant_clean"]
        m_map[m]["net"] += r["amount"] if r["tx_type"] == "DEBIT" else -r["amount"]
        m_map[m]["count"] += 1
        m_map[m]["category"] = r["category"]
    top_merchants = [
        {"merchant": m, "category": d["category"], "count": d["count"], "net": round(d["net"], 2)}
        for m, d in sorted(m_map.items(), key=lambda x: -x[1]["net"])[:10]
    ]

    # Card x Category Heatmap (top 7 x top 7)
    hm_cats = [c["category"] for c in categories[:7]]
    hm_cards = [c["card"] for c in cards[:7]]
    hm_grid = defaultdict(float)
    for r in ltm:
        hm_grid[(r["category"], r["bank"])] += r["amount"] if r["tx_type"] == "DEBIT" else -r["amount"]
    hm_values = [
        [round(max(hm_grid[(c, b)], 0.0), 0) for b in hm_cards]
        for c in hm_cats
    ]

    # Monthly Spend Stacked by Top 5 Categories + Other (last 14 months)
    top5_cats = [c["category"] for c in categories[:5]]
    stack_months = distinct_months[-14:]
    stack_grid: dict[str, dict[str, float]] = {m: defaultdict(float) for m in stack_months}
    for r in all_rows:
        ym = r["year_month"]
        if ym not in stack_grid:
            continue
        cat_bucket = r["category"] if r["category"] in top5_cats else "Other"
        delta = r["amount"] if r["tx_type"] == "DEBIT" else -r["amount"]
        stack_grid[ym][cat_bucket] += delta
    stack_series_names = [*top5_cats, "Other"]
    monthly_category_stack = {
        "months": stack_months,
        "series": [
            {"name": name, "values": [round(max(stack_grid[m][name], 0.0), 0) for m in stack_months]}
            for name in stack_series_names
        ],
    }

    # Year-over-Year Evolution (all tracked years)
    yr_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"net": 0.0, "debit_sum": 0.0, "debit_cnt": 0, "months": set(), "cards": set()}
    )
    for r in all_rows:
        yr = r["tx_date"][:4]
        yr_map[yr]["months"].add(r["year_month"])
        yr_map[yr]["cards"].add(r["bank"])
        if r["tx_type"] == "DEBIT":
            yr_map[yr]["net"] += r["amount"]
            yr_map[yr]["debit_sum"] += r["amount"]
            yr_map[yr]["debit_cnt"] += 1
        else:
            yr_map[yr]["net"] -= r["amount"]
    yearly_evolution = [
        {
            "year": yr,
            "net_spend": round(d["net"], 2),
            "monthly_avg": round(d["net"] / max(len(d["months"]), 1), 2),
            "active_months": len(d["months"]),
            "active_cards": len(d["cards"]),
            "avg_ticket": round(d["debit_sum"] / max(d["debit_cnt"], 1), 0),
        }
        for yr, d in sorted(yr_map.items())
    ]

    # Card Journey Timeline (all-time first seen -> last seen per card)
    ct_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"first_date": "9999-99-99", "last_date": "", "months": set(), "net": 0.0, "count": 0}
    )
    for r in all_rows:
        b = r["bank"]
        d = ct_map[b]
        if r["tx_date"] < d["first_date"]:
            d["first_date"] = r["tx_date"]
        if r["tx_date"] > d["last_date"]:
            d["last_date"] = r["tx_date"]
        d["months"].add(r["year_month"])
        d["net"] += r["amount"] if r["tx_type"] == "DEBIT" else -r["amount"]
        d["count"] += 1
    card_timeline = [
        {
            "card": b,
            "first_month": d["first_date"][:7],
            "last_month": d["last_date"][:7],
            "active_months": len(d["months"]),
            "net_spend": round(d["net"], 2),
            "tx_count": d["count"],
        }
        for b, d in sorted(ct_map.items(), key=lambda x: x[1]["first_date"])
    ]

    # Plain-English Executive Takeaways (beginner-friendly summary of the user's real numbers)
    top_cat = categories[0] if categories else None
    top_card = cards[0] if cards else None
    small_bucket = barbell[0] if barbell else None
    big_bucket = barbell[-1] if barbell else None
    peak_dow = max(day_of_week, key=lambda x: x["spend"]) if day_of_week else None
    plain_insights = []
    if top_cat and ltm_net > 0:
        pct = round(top_cat["net"] / ltm_net * 100, 1)
        plain_insights.append(
            f"Your #1 spend category is {top_cat['category']} at ₹{top_cat['net']:,.0f} ({pct}% of spend, ~₹{top_cat['monthly_avg']:,.0f}/mo)."
        )
    if top_card and ltm_net > 0:
        pct = round(top_card["net"] / ltm_net * 100, 1)
        plain_insights.append(
            f"Your most-used card is {top_card['card']} with ₹{top_card['net']:,.0f} ({pct}% share across {top_card['count']} swipes)."
        )
    if small_bucket and big_bucket:
        plain_insights.append(
            f"Classic 'Barbell' habit: {small_bucket['tx_pct']}% of your swipes are under ₹500 (only {small_bucket['spend_pct']}% of spend), while purchases >₹25k make up {big_bucket['spend_pct']}% of total spend."
        )
    if peak_dow:
        plain_insights.append(
            f"You spend the most on {peak_dow['day']}s (₹{peak_dow['spend']:,.0f} across {peak_dow['count']} transactions), and your true offline UPI QR spend averages ₹{upi_qr_amt / n_months:,.0f}/mo."
        )

    # Data coverage metadata ("We have statements from X till Y")
    earliest_date = all_rows[0]["tx_date"]
    latest_date = all_rows[-1]["tx_date"]
    conn2 = _get_conn()
    try:
        cps = [dict(r) for r in conn2.execute("SELECT * FROM sync_checkpoints ORDER BY account_email").fetchall()]
    finally:
        conn2.close()

    return {
        "empty": False,
        "window_months": len(window_months),
        "data_coverage": {
            "earliest_date": earliest_date,
            "latest_date": latest_date,
            "earliest_month": distinct_months[0],
            "latest_month": distinct_months[-1],
            "total_months": len(distinct_months),
            "checkpoints": cps,
        },
        "kpis": {
            "ltm_net_spend": round(ltm_net, 2),
            "ltm_gross_spend": round(ltm_gross, 2),
            "ltm_refunds": round(ltm_refunds, 2),
            "monthly_avg": round(ltm_net / n_months, 2),
            "all_time_net": round(all_net, 2),
            "total_txns": len(all_rows),
            "ltm_txns": len(ltm),
            "distinct_cards": len({r["bank"] for r in all_rows}),
            "upi_all_spend": round(upi_all_amt, 2),
            "upi_all_tx_pct": round(upi_all_cnt / tot_n * 100, 1),
            "local_upi_qr_spend": round(upi_qr_amt, 2),
            "local_upi_qr_monthly": round(upi_qr_amt / n_months, 2),
            "standard_card_spend": round(card_amt, 2),
        },
        "monthly_trend": monthly_trend,
        "monthly_category_stack": monthly_category_stack,
        "yearly_evolution": yearly_evolution,
        "card_timeline": card_timeline,
        "plain_insights": plain_insights,
        "categories": categories,
        "cards": cards,
        "barbell": barbell,
        "day_of_week": day_of_week,
        "top_merchants": top_merchants,
        "heatmap": {"categories": hm_cats, "cards": hm_cards, "values": hm_values},
        "available_months": list(reversed(distinct_months)),
    }


@app.get("/api/transactions")
def api_transactions(
    month: Optional[str] = None,
    card: Optional[str] = None,
    category: Optional[str] = None,
    tx_type: Optional[str] = None,
    search: Optional[str] = None,
    limit: int = Query(default=200, ge=1, le=2000),
) -> dict[str, Any]:
    conn = _get_conn()
    try:
        sql = "SELECT * FROM transactions WHERE status='ACTIVE'"
        params: list[Any] = []
        if month:
            sql += " AND year_month = ?"
            params.append(month)
        if card:
            sql += " AND bank = ?"
            params.append(card)
        if category:
            sql += " AND category = ?"
            params.append(category)
        if tx_type:
            sql += " AND tx_type = ?"
            params.append(tx_type.upper())
        if search:
            sql += " AND (LOWER(merchant_clean) LIKE ? OR LOWER(merchant_raw) LIKE ?)"
            q = f"%{search.lower()}%"
            params.extend([q, q])
        sql += " ORDER BY tx_date DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()
    return {"count": len(rows), "transactions": rows}


@app.get("/api/export.csv")
def api_export_csv() -> StreamingResponse:
    conn = _get_conn()
    try:
        rows = conn.execute(
            "SELECT tx_date, year_month, bank, card_last4, merchant_clean, mcc, category, amount, tx_type, account_email "
            "FROM transactions WHERE status='ACTIVE' ORDER BY tx_date DESC"
        ).fetchall()
    finally:
        conn.close()

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Month", "Card", "Last4", "Merchant", "MCC", "Category", "Amount", "Type", "Account"])
    for r in rows:
        w.writerow(list(r))
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=cardlens_spend_export.csv"},
    )


def _ensure_points_overrides_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS points_overrides (
            card_name TEXT PRIMARY KEY,
            closing_points REAL NOT NULL,
            note TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


class PointsOverrideRequest(BaseModel):
    card_name: str
    closing_points: float
    note: str = "Verified from bank app"


@app.post("/api/points/override")
def api_points_override(req: PointsOverrideRequest) -> dict[str, Any]:
    """Save an exact user-verified points balance (e.g. from iMobile/bank app when PDF omits closing balance)."""
    conn = _get_conn()
    try:
        _ensure_points_overrides_table(conn)
        conn.execute(
            "INSERT OR REPLACE INTO points_overrides (card_name, closing_points, note, updated_at) VALUES (?, ?, ?, ?)",
            (req.card_name.strip(), req.closing_points, req.note.strip(), datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        # Invalidate points cache immediately
        conn.execute("DELETE FROM analytics_cache WHERE cache_key = 'points:latest'")
        conn.commit()
    finally:
        conn.close()
    return _compute_points_snapshot(force_pdf_refresh=False)


def _compute_points_snapshot(force_pdf_refresh: bool = False) -> dict[str, Any]:
    stmt_root = STATEMENTS_DIR
    if not stmt_root.exists():
        return {"total_value_inr": 0, "cards": []}

    conn = _get_conn()
    try:
        _ensure_points_overrides_table(conn)
        overrides = {
            r["card_name"]: (float(r["closing_points"]), r["note"])
            for r in conn.execute("SELECT card_name, closing_points, note FROM points_overrides").fetchall()
        }
    finally:
        conn.close()

    snaps = []
    for folder in sorted(stmt_root.iterdir()):
        if not folder.is_dir() or folder.name not in CARD_REWARD_META:
            continue
        pdfs = [p for p in sorted(folder.glob("*.pdf")) if "payslip" not in p.name.lower()]
        if not pdfs:
            continue
        try:
            snap = get_or_extract_pdf_points(DB_PATH, folder.name, pdfs[-1], force_refresh=force_pdf_refresh)
            # 1. ICICI Sapphiro PDFs ONLY print cycle-earned points (never closing balance):
            #    sum all archived cycle-earned points unless user saved an exact app-verified balance.
            if folder.name == "ICICI_Sapphiro":
                cum_earned = 0.0
                for p in pdfs:
                    try:
                        s_i = get_or_extract_pdf_points(DB_PATH, folder.name, p, force_refresh=False)
                        cum_earned += float(s_i.earned or 0.0)
                    except Exception:
                        continue
                snap.closing = cum_earned
                snap.expiry = "Est. cumulative (PDF omits closing balance)"

            # 2. If latest PDF omitted the Rewards box on a ₹0-spend month (e.g. IndusInd Tiger 2026-10),
            #    carry forward the last non-zero closing balance instead of falsely showing 0!
            elif not CARD_REWARD_META[folder.name][3] and snap.closing == 0 and snap.opening == 0 and snap.earned == 0:
                for prev_p in reversed(pdfs[:-1]):
                    try:
                        prev_s = get_or_extract_pdf_points(DB_PATH, folder.name, prev_p, force_refresh=False)
                        if prev_s.closing > 0:
                            snap.closing = prev_s.closing
                            snap.expiry = f"Carried from {prev_s.statement_month} stmt"
                            break
                    except Exception:
                        continue

            # 3. Apply user-verified exact app balance override if present
            if snap.card_name in overrides:
                ov_pts, ov_note = overrides[snap.card_name]
                snap.closing = ov_pts
                snap.expiry = ov_note or "Verified from bank app"

            snaps.append(snap)
        except Exception as exc:
            logger.warning("Failed to parse points for %s: %s", folder.name, exc)
    snaps.sort(key=lambda s: -s.est_value_inr)
    items = [{**asdict(s), "est_value_inr": s.est_value_inr} for s in snaps]
    return {"total_value_inr": round(sum(s.est_value_inr for s in snaps), 2), "cards": items}


@app.get("/api/points")
def api_points(refresh: bool = Query(default=False)) -> dict[str, Any]:
    try:
        return get_or_compute_cached(
            DB_PATH,
            "points:latest",
            lambda: _compute_points_snapshot(force_pdf_refresh=refresh),
            force_refresh=refresh,
        )
    except Exception as exc:
        logger.warning("Points scan failed: %s", exc)
        return {"total_value_inr": 0, "cards": [], "error": str(exc)}


@app.get("/api/reward-audit")
def api_reward_audit(
    months_per_card: int = Query(default=5, ge=1, le=12),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    try:
        return get_or_compute_cached(
            DB_PATH,
            f"reward_audit_v6:{months_per_card}",
            lambda: run_reward_audit(DB_PATH, months_per_card=months_per_card),
            force_refresh=refresh,
        )
    except Exception as exc:
        logger.exception("Reward audit failed")
        return {"summary": {"audited": 0, "verified": 0, "shortfalls": 0, "bonuses": 0, "potential_claim_inr": 0}, "card_rollups": [], "rows": [], "error": str(exc)}


def _trigger_background_cache_warm() -> bool:
    """Pre-compute and persist overview, points, and reward-audit tables in a background thread."""
    tasks = [
        ("overview:12", lambda: _compute_overview(12)),
        ("overview:60", lambda: _compute_overview(60)),
        ("points:latest", lambda: _compute_points_snapshot(False)),
        ("reward_audit_v6:5", lambda: run_reward_audit(DB_PATH, months_per_card=5)),
    ]
    return warm_caches_in_background(tasks, DB_PATH)


@app.on_event("startup")
def _on_startup_warm_caches() -> None:
    _trigger_background_cache_warm()


def _ensure_verified_months_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS verified_zero_months (
            folder TEXT NOT NULL,
            month TEXT NOT NULL,
            verified_at TEXT NOT NULL,
            PRIMARY KEY (folder, month)
        )
        """
    )
    conn.commit()


class VerifyMissingMonthsRequest(BaseModel):
    folder: str
    months: list[str]
    undo: bool = False


@app.post("/api/statement-coverage/verify")
def api_verify_missing_months(req: VerifyMissingMonthsRequest) -> dict[str, Any]:
    """Mark (or unmark) missing statement months as verified ₹0-spend months in SQLite."""
    conn = _get_conn()
    try:
        _ensure_verified_months_table(conn)
        now = datetime.now(timezone.utc).isoformat()
        for m in req.months:
            if req.undo:
                conn.execute("DELETE FROM verified_zero_months WHERE folder = ? AND month = ?", (req.folder, m))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO verified_zero_months (folder, month, verified_at) VALUES (?, ?, ?)",
                    (req.folder, m, now),
                )
        conn.commit()
    finally:
        conn.close()
    return api_statement_coverage()


@app.get("/api/statement-coverage")
def api_statement_coverage() -> dict[str, Any]:
    """Audit every card's archived PDFs to spot any missing statement months between first & latest statement."""
    stmt_root = STATEMENTS_DIR
    if not stmt_root.exists():
        return {"total_cards": 0, "cards_with_gaps": 0, "total_missing_months": 0, "cards": []}

    conn = _get_conn()
    try:
        _ensure_verified_months_table(conn)
        verified_map: dict[str, set[str]] = defaultdict(set)
        for r in conn.execute("SELECT folder, month FROM verified_zero_months").fetchall():
            verified_map[r["folder"]].add(r["month"])
    finally:
        conn.close()

    def _month_range(start_ym: str, end_ym: str) -> list[str]:
        sy, sm = map(int, start_ym.split("-"))
        ey, em = map(int, end_ym.split("-"))
        out = []
        cur = sy * 12 + (sm - 1)
        end = ey * 12 + (em - 1)
        while cur <= end:
            out.append(f"{cur // 12:04d}-{(cur % 12) + 1:02d}")
            cur += 1
        return out

    cards_out = []
    total_missing = 0
    for folder in sorted(stmt_root.iterdir()):
        if not folder.is_dir() or folder.name.endswith("Summaries"):
            continue
        pdfs = [p for p in sorted(folder.glob("*.pdf")) if "payslip" not in p.name.lower()]
        months = sorted({p.name[:7] for p in pdfs if re.match(r"^\d{4}-\d{2}", p.name)})
        if not months:
            continue
        first_m, last_m = months[0], months[-1]
        expected_all = _month_range(first_m, last_m)
        present_set = set(months)
        ver_set = verified_map.get(folder.name, set())
        missing = [m for m in expected_all if m not in present_set and m not in ver_set]
        verified_zero = sorted(m for m in expected_all if m not in present_set and m in ver_set)
        total_missing += len(missing)
        bank_hint = folder.name.split("_")[0].lower()
        cards_out.append(
            {
                "card": folder.name.replace("_", " "),
                "folder": folder.name,
                "bank_hint": bank_hint,
                "first_month": first_m,
                "last_month": last_m,
                "present_count": len(months),
                "expected_count": len(expected_all),
                "missing_months": missing,
                "verified_zero_months": verified_zero,
                "complete": len(missing) == 0,
            }
        )

    # Sort cards with missing months first
    cards_out.sort(key=lambda c: (-len(c["missing_months"]), c["card"]))
    return {
        "total_cards": len(cards_out),
        "cards_with_gaps": sum(1 for c in cards_out if not c["complete"]),
        "total_missing_months": total_missing,
        "cards": cards_out,
    }


@app.get("/api/bureau-pdfs/{filename}")
def api_serve_bureau_pdf(filename: str):
    """Safely serve an archived unlocked credit bureau PDF inline in a new browser tab."""
    root = BUREAU_PDF_DIR.resolve()
    target = (root / filename).resolve()
    if root not in target.parents or not target.is_file() or target.suffix.lower() != ".pdf":
        raise HTTPException(status_code=404, detail="Bureau PDF not found.")
    return FileResponse(
        str(target),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{target.name}"'},
    )


@app.get("/api/statements/{folder}/{filename}")
def api_serve_statement_pdf(folder: str, filename: str):
    """Safely serve an archived unlocked statement PDF inline in a new browser tab."""
    stmt_root = STATEMENTS_DIR.resolve()
    target = (stmt_root / folder / filename).resolve()
    if stmt_root not in target.parents or not target.is_file() or target.suffix.lower() != ".pdf":
        raise HTTPException(status_code=404, detail="Statement PDF not found.")
    return FileResponse(
        str(target),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{target.name}"'},
    )


@app.get("/api/cache/status")
def api_cache_status() -> dict[str, Any]:
    conn = _get_conn()
    try:
        ensure_cache_schema(conn)
        pdf_cnt = conn.execute("SELECT COUNT(*) FROM pdf_points_cache").fetchone()[0]
        an_rows = [
            dict(r)
            for r in conn.execute("SELECT cache_key, data_version, computed_at FROM analytics_cache ORDER BY cache_key").fetchall()
        ]
    finally:
        conn.close()
    return {
        "data_version": compute_data_version(DB_PATH),
        "pdf_points_cached": pdf_cnt,
        "analytics_cached": an_rows,
    }


class MilestoneSettingRequest(BaseModel):
    card_key: str
    anniversary_month: Optional[int] = None
    is_ltf: Optional[bool] = None
    notes: Optional[str] = None


@app.get("/api/milestones")
def api_milestones(cap_offset: int = Query(default=0, ge=0, le=1)) -> dict[str, Any]:
    conn = _get_conn()
    try:
        return compute_milestones_dashboard(conn, DB_PATH, cap_offset=cap_offset)
    finally:
        conn.close()


@app.post("/api/milestones/settings")
def api_milestones_settings(req: MilestoneSettingRequest) -> dict[str, Any]:
    conn = _get_conn()
    try:
        save_card_milestone_setting(
            conn,
            card_key=req.card_key,
            anniversary_month=req.anniversary_month,
            is_ltf=req.is_ltf,
            notes=req.notes,
        )
        return compute_milestones_dashboard(conn, DB_PATH)
    finally:
        conn.close()


@app.get("/api/credit-score")
def api_credit_score() -> dict[str, Any]:
    conn = _get_conn()
    try:
        return get_credit_score_dashboard(conn)
    finally:
        conn.close()


class ManualCreditScoreRequest(BaseModel):
    bureau: str = "CIBIL"
    score: int
    report_date: str = ""
    enquiries_6m: int = 0
    utilization_pct: float = 0.0
    total_limit: float = 0.0
    late_payments: int = 0


@app.post("/api/credit-score/manual")
def api_credit_score_manual(req: ManualCreditScoreRequest) -> dict[str, Any]:
    if not (300 <= req.score <= 900):
        raise HTTPException(status_code=400, detail="Credit score must be between 300 and 900.")
    r_date = req.report_date.strip() or date.today().isoformat()
    rep = BureauReport(
        bureau=req.bureau,
        report_date=r_date,
        score=req.score,
        enquiries_6m=req.enquiries_6m,
        utilization_pct=req.utilization_pct,
        total_limit=req.total_limit,
        late_payments=req.late_payments,
        source="manual-entry",
    )
    conn = _get_conn()
    try:
        save_bureau_report(conn, rep, [])
        return get_credit_score_dashboard(conn)
    finally:
        conn.close()


@app.post("/api/credit-score/upload")
async def api_credit_score_upload(
    files: list[UploadFile] = File(...),
    first_name: str = Form(default=""),
    dob: str = Form(default=""),
    pan: str = Form(default=""),
    custom_password: str = Form(default=""),
) -> dict[str, Any]:
    results = []
    parsed_count = 0
    conn = _get_conn()
    try:
        for uf in files:
            raw_bytes = await uf.read()
            fname = uf.filename or "credit_report.pdf"
            try:
                rep, enqs = parse_uploaded_bureau_pdf(
                    raw_bytes, fname, first_name=first_name, dob=dob, pan=pan, custom_password=custom_password
                )
            except PDFDecryptionError:
                results.append({"file": fname, "status": "locked", "error": "Wrong or missing PDF password (try PAN or FIRST4+DDMM)"})
                continue

            if not rep:
                results.append({"file": fname, "status": "unparsed", "error": "Could not detect a 300–900 credit score in this PDF"})
                continue

            save_bureau_report(conn, rep, enqs)
            parsed_count += 1
            results.append(
                {
                    "file": fname,
                    "status": "parsed",
                    "bureau": rep.bureau,
                    "score": rep.score,
                    "report_date": rep.report_date,
                    "enquiries": len(enqs),
                }
            )
    finally:
        conn.close()
    return {"parsed_count": parsed_count, "files": results}


class BureauGmailSyncRequest(BaseModel):
    first_name: str = ""
    dob: str = ""
    pan: str = ""


def _plugin_gmail_available() -> bool:
    if os.environ.get("CARDLENS_DISABLE_PLUGIN", "").strip() in ("1", "true", "yes"):
        return False
    return shutil.which("gmail") is not None


def _load_local_profile_defaults() -> dict[str, Any]:
    """Read optional local profile fields from secrets/config.yaml (never exposed raw via API)."""
    cfg_path = SECRETS_DIR / "config.yaml"
    if not cfg_path.exists():
        return {}
    try:
        raw = load_yaml(cfg_path) or {}
        return dict(raw.get("pdf_profile") or raw.get("profile") or {})
    except Exception:
        return {}


def _save_local_pdf_profile(
    first_name: str = "",
    dob: str = "",
    card_last4_list: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Persist optional PDF auto-unlock hints into local gitignored secrets/config.yaml (chmod 600)."""
    import yaml as _yaml

    cfg_path = SECRETS_DIR / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            raw = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception:
            raw = {}
    existing = dict(raw.get("pdf_profile") or {})
    if first_name.strip():
        existing["first_name"] = first_name.strip()
    if dob.strip():
        existing["dob"] = dob.strip()
    if card_last4_list:
        cleaned = sorted({c.strip() for c in card_last4_list if c.strip()})
        if cleaned:
            existing["card_last4_list"] = cleaned
    raw["pdf_profile"] = existing
    cfg_path.write_text(_yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    try:
        cfg_path.chmod(0o600)
    except OSError:
        pass
    return _load_local_profile_defaults()


@app.post("/api/credit-score/sync-gmail")
def api_credit_score_sync_gmail(req: BureauGmailSyncRequest) -> dict[str, Any]:
    """Scan connected Gmail account(s) (OAuth tokens OR local gmail CLI) for bureau PDFs."""
    creds_path = PROJECT_ROOT / "secrets" / "credentials.json"
    tokens = sorted((PROJECT_ROOT / "secrets").glob("token_*.json")) if (PROJECT_ROOT / "secrets").exists() else []
    use_oauth = bool(tokens and creds_path.exists())
    use_plugin = not use_oauth and _plugin_gmail_available()

    if not use_oauth and not use_plugin:
        raise HTTPException(
            status_code=400,
            detail="Connect a Gmail account first (or upload your bureau PDF directly on this page).",
        )

    local_prof = _load_local_profile_defaults()
    pwds = build_bureau_passwords(
        first_name=req.first_name or str(local_prof.get("first_name", "")),
        dob=req.dob or str(local_prof.get("dob", "")),
        pan=req.pan or str(local_prof.get("pan", "")),
        mobile_last4=str(local_prof.get("mobile_last4", "")),
    )

    bureau_query = (
        '(from:experian OR from:cibil OR from:crifhighmark OR from:equifax OR from:onescore OR from:paisabazaar '
        'OR from:slice.bank.in OR from:tataneu OR subject:"credit report" OR subject:"credit score" '
        'OR subject:"cibil score" OR subject:"experian credit report" OR subject:"equifax") '
        'has:attachment filename:pdf'
    )
    enq_query = '(from:cibilenqalert OR subject:"CIBIL Enquiry ALERT")'

    emails_found = 0
    parsed = 0
    enquiries_added = 0
    locked = 0
    storage = SpendStorage(DB_PATH)
    conn = _get_conn()
    try:
        if use_oauth:
            tok = tokens[0]
            email_guess = tok.stem.replace("token_", "")
            acct = EmailAccountConfig(name=email_guess, email=email_guess, token_file=tok, sheets_owner=False)
            creds = get_credentials(acct, creds_path, interactive=False)
            client = GmailAccountClient(acct, creds)
            for q_kind, q_str in [("bureau_pdf", bureau_query), ("bureau_enq", enq_query)]:
                msg_ids = client.search_message_ids(q_str, max_results=20)
                emails_found += len(msg_ids)
                for mid in msg_ids:
                    if storage.is_email_processed(email_guess, mid):
                        continue
                    em = client.fetch_message(mid, query_type="statement" if q_kind == "bureau_pdf" else "alert")
                    if q_kind == "bureau_pdf":
                        ok_any = False
                        for att in em.attachments:
                            try:
                                text = extract_text_from_pdf(att.data, pwds, att.filename)
                                rep, enqs = parse_bureau_pdf_text(text, filename=att.filename, source="gmail-sync")
                                if rep:
                                    save_bureau_report(conn, rep, enqs)
                                    parsed += 1
                                    enquiries_added += len(enqs)
                                    ok_any = True
                            except PDFDecryptionError:
                                locked += 1
                        if ok_any or not em.attachments:
                            storage.mark_email_processed(email_guess, mid, em.subject, q_kind, 1 if ok_any else 0)
                    else:
                        enq = parse_cibil_enquiry_alert(em.body_text, em.received_at.date().isoformat())
                        if enq:
                            conn.execute(
                                "INSERT OR IGNORE INTO credit_enquiries (bureau, enquiry_date, institution, purpose, amount) VALUES (?, ?, ?, ?, ?)",
                                (enq.bureau, enq.enquiry_date, enq.institution, enq.purpose, enq.amount),
                            )
                            conn.commit()
                            enquiries_added += 1
                        storage.mark_email_processed(email_guess, mid, em.subject, q_kind, 1 if enq else 0)
        else:
            # Already connected via local gmail CLI plugin
            for account in CONNECTED_ACCOUNTS:
                for q_kind, q_str in [("bureau_pdf", bureau_query), ("bureau_enq", enq_query)]:
                    try:
                        msg_ids = gmail_search(account, q_str, max_results=15)
                    except Exception as exc:
                        logger.warning("Bureau gmail search failed for %s: %s", account, exc)
                        continue
                    emails_found += len(msg_ids)
                    for mid in msg_ids:
                        if storage.is_email_processed(account, mid):
                            continue
                        try:
                            em = gmail_fetch_message(account, mid, query_type="statement" if q_kind == "bureau_pdf" else "alert")
                        except Exception:
                            continue
                        if q_kind == "bureau_pdf":
                            ok_any = False
                            # Check if email body gives a Tata Neu Equifax password hint like "is 1234MonYear"
                            extra_pwds = list(pwds)
                            m_eq = re.search(r"is\s+(\d{4})MonYear", em.body_text or "", re.I)
                            if m_eq:
                                m_pref = m_eq.group(1)
                                mon_str = em.received_at.strftime("%b%Y")
                                extra_pwds = [f"{m_pref}{mon_str}", *extra_pwds]
                            for att in em.attachments:
                                try:
                                    text = extract_text_from_pdf(att.data, extra_pwds, att.filename)
                                    rep, enqs = parse_bureau_pdf_text(
                                        text,
                                        filename=att.filename,
                                        source=f"gmail:{account}",
                                        fallback_date=em.received_at.date().isoformat(),
                                    )
                                    if rep:
                                        rep.stored_pdf = archive_unlocked_bureau_pdf(
                                            att.data, extra_pwds, rep.bureau, rep.report_date, att.filename
                                        )
                                        save_bureau_report(conn, rep, enqs)
                                        parsed += 1
                                        enquiries_added += len(enqs)
                                        ok_any = True
                                except PDFDecryptionError:
                                    locked += 1
                            if ok_any or not em.attachments:
                                storage.mark_email_processed(account, mid, em.subject, q_kind, 1 if ok_any else 0)
                        else:
                            enq = parse_cibil_enquiry_alert(em.body_text, em.received_at.date().isoformat())
                            if enq:
                                conn.execute(
                                    "INSERT OR IGNORE INTO credit_enquiries (bureau, enquiry_date, institution, purpose, amount) VALUES (?, ?, ?, ?, ?)",
                                    (enq.bureau, enq.enquiry_date, enq.institution, enq.purpose, enq.amount),
                                )
                                conn.commit()
                                enquiries_added += 1
                            storage.mark_email_processed(account, mid, em.subject, q_kind, 1 if enq else 0)
    finally:
        conn.close()
        storage.close()
    return {"emails_found": emails_found, "reports_parsed": parsed, "enquiries_added": enquiries_added, "pdfs_locked": locked}


class RecommendationRequest(BaseModel):
    monthly_salary: int = 150000
    itr_lakhs: float = 25.0
    preference: str = "hybrid"
    months: int = 12
    mode: str = "auto"  # "auto" (cached LLM else baseline) | "llm" (dynamic AI run) | "baseline" (instant math)
    goals: str = ""
    use_web_search: bool = True
    force_refresh: bool = False


@app.post("/api/recommendations")
def api_recommendations(req: RecommendationRequest) -> dict[str, Any]:
    # Always ground annual card recommendations in Last 12 Months (annualized if <12M of data exist),
    # so changing the Dashboard 6M/24M/All filter never distorts annual ROI or fee-waiver thresholds.
    effective_months = 12
    ov = api_overview(months=effective_months, refresh=False)
    if ov.get("empty"):
        return {"error": "No transactions loaded yet. Upload statement PDFs, try Demo Mode, or connect Gmail first."}
    actual_months = len(ov.get("monthly_trend") or [])
    annual_scale = (12.0 / actual_months) if (1 <= actual_months < 12) else 1.0
    basis_label = (
        f"Annualized from {actual_months} months"
        if annual_scale > 1.0
        else "Last 12 Months"
    )
    cat_dict = {c["category"]: round(float(c["net"]) * annual_scale, 2) for c in ov["categories"]}
    local_upi = round(float(ov["kpis"].get("local_upi_qr_spend", 0.0)) * annual_scale, 2)
    owned_cards = [str(c.get("card") or c.get("bank") or "") for c in ov.get("cards") or []]
    ai_st = get_public_ai_status()

    import hashlib as _hashlib

    goals_hash = _hashlib.sha256((req.goals or "").strip().lower().encode("utf-8")).hexdigest()[:10]
    cache_key = (
        f"llm_rec:{effective_months}:{req.monthly_salary}:{round(req.itr_lakhs, 1)}:"
        f"{req.preference}:{int(req.use_web_search)}:{goals_hash}"
    )

    if req.mode == "llm":
        try:
            ctx_text, _ = _gather_ai_context(months=effective_months)
            result = get_or_compute_cached(
                DB_PATH,
                cache_key,
                lambda: compute_llm_recommendations(
                    context_text=ctx_text,
                    ltm_by_category=cat_dict,
                    local_upi_qr_annual=local_upi,
                    monthly_salary=req.monthly_salary,
                    itr_lakhs=req.itr_lakhs,
                    preference=req.preference,
                    goals=req.goals,
                    use_web_search=req.use_web_search,
                ),
                force_refresh=req.force_refresh,
            )
            result["ai_available"] = ai_st["has_key"]
            result["basis_label"] = basis_label
            return result
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        except Exception as exc:
            logger.exception("Dynamic LLM recommendation failed")
            raise HTTPException(status_code=500, detail=f"Dynamic AI recommendation failed: {exc}")

    # mode == "auto": serve previously cached dynamic LLM run if present for current data_version & inputs
    if req.mode == "auto":
        try:
            conn = _get_conn()
            try:
                ensure_cache_schema(conn)
                dv = compute_data_version(DB_PATH)
                row = conn.execute(
                    "SELECT payload_json FROM api_cache WHERE cache_key = ? AND data_version = ?",
                    (cache_key, dv),
                ).fetchone()
                if row:
                    import json as _json

                    cached_res = _json.loads(row["payload_json"])
                    cached_res["ai_available"] = ai_st["has_key"]
                    cached_res["from_cache"] = True
                    cached_res["basis_label"] = basis_label
                    return cached_res
            finally:
                conn.close()
        except Exception:
            pass

    baseline = compute_recommendations(
        ltm_by_category=cat_dict,
        local_upi_qr_annual=local_upi,
        monthly_salary=req.monthly_salary,
        itr_lakhs=req.itr_lakhs,
        preference=req.preference,
        owned_cards=owned_cards,
    )
    baseline["ai_available"] = ai_st["has_key"]
    baseline["ai_provider"] = ai_st["provider"]
    baseline["ai_model"] = ai_st["model"]
    baseline["basis_label"] = basis_label
    return baseline


@app.post("/api/upload-pdfs")
async def api_upload_pdfs(
    files: list[UploadFile] = File(...),
    bank_hint: str = Form(default="auto"),
    first_name: str = Form(default=""),
    dob: str = Form(default=""),
    card_last4: str = Form(default=""),
    custom_password: str = Form(default=""),
) -> dict[str, Any]:
    """Upload one or more (optionally password-protected) statement PDFs, decrypt in memory, parse & save."""
    profile = {
        "first_name": first_name.strip(),
        "dob": dob.strip(),
        "card_last4_list": [c.strip() for c in card_last4.split(",") if c.strip()],
    }
    generated_pwds = build_passwords_from_profile(profile, bank_hint)
    if custom_password.strip():
        generated_pwds = [custom_password.strip(), *generated_pwds]

    storage = SpendStorage(DB_PATH)
    categorizer = MerchantCategorizer(merchant_rules=MERCHANT_RULES, storage=storage, gemini_enabled=False)

    results = []
    total_inserted = 0
    try:
        for uf in files:
            raw_bytes = await uf.read()
            fname = uf.filename or "statement.pdf"
            try:
                text = extract_text_from_pdf(raw_bytes, generated_pwds, fname)
            except PDFDecryptionError:
                results.append({"file": fname, "status": "locked", "inserted": 0, "error": "Wrong or missing PDF password"})
                continue

            if bank_hint and bank_hint != "auto":
                bank_display = BANKS_CFG.get("banks", {}).get(bank_hint.lower(), {}).get("display_name", bank_hint)
            else:
                _, bank_display = detect_bank_key("", fname, text[:2000], BANKS_CFG)

            txs = parse_statement_text(
                text=text,
                bank_display=bank_display,
                message_id=f"upload:{fname}",
                account_email="web-upload",
                gemini_enabled=False,
            )
            if txs:
                cat_map = categorizer.categorize_batch([tx.merchant_raw for tx in txs])
                for tx in txs:
                    res = cat_map[tx.merchant_raw]
                    tx.merchant_clean = res.merchant_clean
                    tx.mcc = res.mcc
                    tx.category = res.category
                    tx.category_source = res.source
                ins, _ = storage.upsert_transactions(txs)
                total_inserted += ins
            else:
                ins = 0
            results.append({"file": fname, "bank": bank_display, "status": "parsed", "found": len(txs), "inserted": ins})
    finally:
        storage.close()

    if total_inserted > 0:
        _trigger_background_cache_warm()

    return {"total_inserted": total_inserted, "files": results}


@app.get("/api/gmail/status")
def api_gmail_status() -> dict[str, Any]:
    creds_path = SECRETS_DIR / "credentials.json"
    tokens = sorted(str(p.name) for p in SECRETS_DIR.glob("token_*.json")) if SECRETS_DIR.exists() else []
    conn = _get_conn()
    try:
        accounts = [r[0] for r in conn.execute("SELECT DISTINCT account_email FROM transactions WHERE account_email != ''").fetchall()]
    finally:
        conn.close()
    prof = _load_local_profile_defaults()
    has_dob = bool(str(prof.get("dob") or "").strip())
    has_fn = bool(str(prof.get("first_name") or "").strip())
    sync_st = api_sync_status()
    return {
        "oauth_configured": creds_path.exists(),
        "plugin_connected": _plugin_gmail_available(),
        "saved_tokens": tokens,
        "synced_accounts": accounts or (CONNECTED_ACCOUNTS if _plugin_gmail_available() else []),
        "pdf_profile": {
            "configured": has_fn and has_dob,
            "first_name": str(prof.get("first_name") or ""),
            "has_dob": has_dob,
            "card_last4_list": list(prof.get("card_last4_list") or []),
        },
        "last_pdfs_locked": int(sync_st.get("pdfs_locked") or 0),
        "locked_examples": list(sync_st.get("locked_examples") or []),
        "setup_hint": (
            "Drop your Google Cloud OAuth Web/Desktop credentials JSON at secrets/credentials.json "
            "to enable live 1-click Gmail OAuth sign-in for external users."
        ),
    }


# Background Gmail sync state (polled by frontend progress banner)
_sync_lock = threading.Lock()
_sync_state: dict[str, Any] = {
    "running": False,
    "account": "",
    "stage": "idle",
    "message": "",
    "emails_total": 0,
    "emails_scanned": 0,
    "pdfs_parsed": 0,
    "pdfs_locked": 0,
    "locked_examples": [],
    "txns_inserted": 0,
    "error": "",
    "started_at": "",
    "finished_at": "",
}


def _update_sync(**kwargs: Any) -> None:
    with _sync_lock:
        _sync_state.update(kwargs)


_NON_STATEMENT_SUBJECTS = re.compile(
    r"\b(no dues|cancellation|emi letter|limit increase|undeliverable|loan payment|closure|application|"
    r"welcome|approved|congratulations|receipt|invoice|salary|payslip|consolidated account statement|"
    r"demat|mutual fund|cibil|experian|equifax|crif|credit report|credit score|savings account|"
    r"bank account statement|passbook|electricity|broadband|airtel bill|jio bill)\b",
    re.I,
)


def _slugify_card_folder(card_label: str) -> str:
    cleaned = card_label.replace(" - ", "_").replace("-", "_")
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "Card_Statements"


def _archive_unlocked_statement_pdf(
    statements_dir: Path,
    card_label: str,
    received_at: datetime,
    orig_filename: str,
    msg_id: str,
    pdf_bytes: bytes,
    passwords: list[str],
) -> None:
    """Best-effort archive unlocked credit card PDF into card_statement/ so Points & Audit work."""
    try:
        from pypdf import PdfReader

        unlocked = decrypt_pdf_bytes(pdf_bytes, passwords)
        if PdfReader(io.BytesIO(unlocked)).is_encrypted:
            return
        folder = statements_dir / _slugify_card_folder(card_label)
        folder.mkdir(parents=True, exist_ok=True)
        ym_prefix = received_at.strftime("%Y-%m")
        safe_fn = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(orig_filename or "statement.pdf").name) or "statement.pdf"
        if not safe_fn.lower().endswith(".pdf"):
            safe_fn += ".pdf"
        target = folder / f"{ym_prefix}_{safe_fn}"
        if target.exists() and target.stat().st_size == len(unlocked):
            return
        if target.exists():
            target = folder / f"{target.stem}_{msg_id[:6]}.pdf"
        target.write_bytes(unlocked)
    except Exception as exc:
        logger.debug("Skipping statement PDF archive for %s: %s", orig_filename, exc)


def _run_gmail_sync_worker(
    email_addr: str,
    token_path: Path,
    journey_start: str = "",
    profile: Optional[dict[str, Any]] = None,
    force_rescan: bool = False,
) -> None:
    creds_path = SECRETS_DIR / "credentials.json"
    saved_prof = _load_local_profile_defaults()
    merged_prof: dict[str, Any] = {**saved_prof}
    for k, v in (profile or {}).items():
        if v:
            merged_prof[k] = v

    if force_rescan:
        fetch_after_iso = f"{journey_start[:7]}-01" if len(journey_start or "") >= 7 else "2023-04-01"
        journey_start_iso = fetch_after_iso
        is_incremental = False
    else:
        fetch_after_iso, journey_start_iso, is_incremental = _compute_fetch_window(email_addr, journey_start)
    gmail_after_str = fetch_after_iso.replace("-", "/")
    mode_label = f"incremental (after {fetch_after_iso})" if is_incremental else f"full backfill (from {fetch_after_iso})"

    _update_sync(
        running=True,
        account=email_addr,
        stage="connecting",
        message=f"Connecting to {email_addr} ({mode_label})...",
        emails_total=0,
        emails_scanned=0,
        pdfs_parsed=0,
        pdfs_locked=0,
        locked_examples=[],
        txns_inserted=0,
        error="",
        started_at=datetime.now(timezone.utc).isoformat(),
        finished_at="",
    )
    storage = SpendStorage(DB_PATH)
    try:
        try:
            storage.conn.execute("DELETE FROM transactions WHERE bank = 'Unknown Bank'")
            storage.conn.commit()
        except Exception:
            pass

        acct = EmailAccountConfig(name=email_addr.split("@")[0], email=email_addr, token_file=token_path, sheets_owner=False)
        creds = get_credentials(acct, creds_path, interactive=False)
        client = GmailAccountClient(acct, creds)
        categorizer = MerchantCategorizer(merchant_rules=MERCHANT_RULES, storage=storage, gemini_enabled=False)

        queries_cfg = BANKS_CFG.get("gmail_queries", {})
        stmt_base = (
            queries_cfg.get("statements")
            or queries_cfg.get("statement_query")
            or 'has:attachment filename:pdf ("credit card" OR "sbicard" OR "onecard") ("statement" OR "e-statement")'
        )
        alert_base = (
            queries_cfg.get("alerts")
            or queries_cfg.get("alert_query")
            or '("credit card" OR "card ending" OR "card xx") ("spent" OR "debited" OR "transaction")'
        )
        stmt_q = f"({stmt_base}) after:{gmail_after_str}"
        # Alerts only needed for recent window (last 45 days or after fetch_after, whichever is more recent)
        recent_cutoff = max(date.fromisoformat(fetch_after_iso), date.today() - timedelta(days=45)).strftime("%Y/%m/%d")
        alert_q = f"({alert_base}) after:{recent_cutoff}"

        _update_sync(stage="searching", message=f"Searching {email_addr} for credit card statements after {fetch_after_iso}...")
        stmt_ids = client.search_message_ids(stmt_q, max_results=500)
        alert_ids = client.search_message_ids(alert_q, max_results=100)
        total_emails = len(stmt_ids) + len(alert_ids)
        _update_sync(
            stage="fetching",
            emails_total=total_emails,
            message=f"Found {len(stmt_ids)} statement emails & {len(alert_ids)} alerts ({mode_label}). Fetching...",
        )

        scanned = 0
        pdfs_parsed = 0
        pdfs_locked = 0
        locked_examples: list[str] = []
        txns_inserted = 0

        for q_type, msg_ids in [("statement", stmt_ids), ("alert", alert_ids)]:
            for msg_id in msg_ids:
                scanned += 1
                _update_sync(
                    emails_scanned=scanned,
                    message=f"Scanning {q_type}s ({scanned}/{max(total_emails, 1)}) · {pdfs_parsed} PDFs parsed · {pdfs_locked} locked · {txns_inserted} new txns",
                )
                if not force_rescan and storage.is_email_processed(email_addr, msg_id):
                    continue

                email_msg = client.fetch_message(msg_id, query_type=q_type)
                extracted_txs = []

                if q_type == "statement":
                    if not email_msg.attachments or _NON_STATEMENT_SUBJECTS.search(email_msg.subject or ""):
                        storage.mark_email_processed(email_addr, msg_id, email_msg.subject, q_type, 0)
                        continue

                    bank_key, bank_display = detect_bank_key(
                        email_msg.sender, email_msg.subject, email_msg.body_text, BANKS_CFG
                    )
                    if bank_key == "unknown" or bank_display == "Unknown Bank":
                        if "credit card statement" not in (email_msg.subject or "").lower():
                            storage.mark_email_processed(email_addr, msg_id, email_msg.subject, q_type, 0)
                            continue

                    att_names = " ".join(a.filename for a in email_msg.attachments)
                    hint_text = f"{email_msg.subject} {att_names} {email_msg.body_text[:2500]}"
                    found_last4s = re.findall(
                        r"(?:xx+|x+|\*{2,4}|ending\s*(?:in|with)?\s*|card\s*(?:no\.?|#)?\s*[:\-]?\s*)(\d{4})\b",
                        hint_text,
                        flags=re.I,
                    )
                    prof = dict(merged_prof)
                    prof["card_last4_list"] = list({*(prof.get("card_last4_list") or []), *found_last4s})
                    passwords = build_passwords_from_profile(prof, bank_key)

                    all_ok = True
                    for att in email_msg.attachments:
                        try:
                            pdf_text = extract_text_from_pdf(att.data, passwords, att.filename)
                            if bank_key == "unknown":
                                bank_key, bank_display = detect_bank_key(
                                    email_msg.sender, email_msg.subject, pdf_text[:2500], BANKS_CFG
                                )
                                if bank_key == "unknown" or bank_display == "Unknown Bank":
                                    continue
                            card_label = _extract_card_name_hint(
                                email_msg.subject, att.filename, bank_display, pdf_text
                            )
                            _archive_unlocked_statement_pdf(
                                STATEMENTS_DIR,
                                card_label,
                                email_msg.received_at,
                                att.filename,
                                msg_id,
                                att.data,
                                passwords,
                            )
                            txs = parse_statement_text(
                                text=pdf_text,
                                bank_display=card_label,
                                message_id=msg_id,
                                account_email=email_addr,
                                gemini_enabled=False,
                            )
                            extracted_txs.extend(txs)
                            pdfs_parsed += 1
                        except PDFDecryptionError:
                            pdfs_locked += 1
                            if len(locked_examples) < 5:
                                label = _extract_card_name_hint(email_msg.subject, att.filename, bank_display)
                                locked_examples.append(f"{label} ({Path(att.filename or 'statement.pdf').name})")
                            all_ok = False
                            break

                    if all_ok:
                        if extracted_txs:
                            cat_map = categorizer.categorize_batch([tx.merchant_raw for tx in extracted_txs])
                            for tx in extracted_txs:
                                res = cat_map[tx.merchant_raw]
                                tx.merchant_clean = res.merchant_clean
                                tx.mcc = res.mcc
                                tx.category = res.category
                                tx.category_source = res.source
                            ins, _ = storage.upsert_transactions(extracted_txs)
                            txns_inserted += ins
                        storage.mark_email_processed(email_addr, msg_id, email_msg.subject, q_type, len(extracted_txs))
                else:
                    extracted_txs = parse_alert_email(email_msg, BANKS_CFG)
                    extracted_txs = [tx for tx in extracted_txs if tx.bank != "Unknown Bank"]
                    if extracted_txs:
                        cat_map = categorizer.categorize_batch([tx.merchant_raw for tx in extracted_txs])
                        for tx in extracted_txs:
                            res = cat_map[tx.merchant_raw]
                            tx.merchant_clean = res.merchant_clean
                            tx.mcc = res.mcc
                            tx.category = res.category
                            tx.category_source = res.source
                        ins, _ = storage.upsert_transactions(extracted_txs)
                        txns_inserted += ins
                    storage.mark_email_processed(email_addr, msg_id, email_msg.subject, q_type, len(extracted_txs))

                _update_sync(
                    pdfs_parsed=pdfs_parsed,
                    pdfs_locked=pdfs_locked,
                    locked_examples=locked_examples,
                    txns_inserted=txns_inserted,
                )

        if pdfs_locked == 0:
            _upsert_checkpoint(email_addr, journey_start_iso, date.today().isoformat())
        _trigger_background_cache_warm()
        locked_hint = (
            f" · {pdfs_locked} PDF(s) are password-locked — enter First Name & DOB under Connect & Import and click Unlock & Full Re-Scan."
            if pdfs_locked > 0
            else ""
        )
        _update_sync(
            running=False,
            stage="done",
            message=(
                f"Sync complete for {email_addr}: "
                f"{pdfs_parsed} PDFs parsed, {txns_inserted} new transactions added.{locked_hint}"
            ),
            pdfs_locked=pdfs_locked,
            locked_examples=locked_examples,
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
    except Exception as exc:
        logger.exception("Background Gmail sync failed for %s", email_addr)
        _update_sync(
            running=False,
            stage="error",
            error=str(exc),
            message=f"Sync failed: {exc}",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
    finally:
        storage.close()


def _start_gmail_sync_background(
    email_addr: str,
    token_path: Path,
    journey_start: str = "",
    profile: Optional[dict[str, Any]] = None,
) -> bool:
    with _sync_lock:
        if _sync_state["running"]:
            return False
    t = threading.Thread(
        target=_run_gmail_sync_worker,
        args=(email_addr, token_path, journey_start, profile),
        daemon=True,
    )
    t.start()
    return True


@app.get("/api/sync/status")
def api_sync_status() -> dict[str, Any]:
    with _sync_lock:
        return dict(_sync_state)


class GmailSyncRequest(BaseModel):
    journey_start: str = ""  # Optional YYYY-MM or YYYY-MM-DD (used for initial backfill; subsequent syncs are incremental)
    first_name: str = ""
    dob: str = ""
    card_last4: str = ""
    force_rescan: bool = False


def _run_plugin_sync_worker(journey_start: str = "", profile: Optional[dict[str, Any]] = None) -> None:
    """Background incremental statement sync using locally authenticated gmail CLI accounts."""
    local_prof = _load_local_profile_defaults()
    merged_prof = {**local_prof, **{k: v for k, v in (profile or {}).items() if v}}
    _update_sync(
        running=True,
        account=f"{len(CONNECTED_ACCOUNTS)} connected Gmail accounts",
        stage="connecting",
        message="Starting incremental sync across connected Gmail accounts...",
        emails_total=0,
        emails_scanned=0,
        pdfs_parsed=0,
        pdfs_locked=0,
        txns_inserted=0,
        error="",
        started_at=datetime.now(timezone.utc).isoformat(),
        finished_at="",
    )
    storage = SpendStorage(DB_PATH)
    try:
        categorizer = MerchantCategorizer(merchant_rules=MERCHANT_RULES, storage=storage, gemini_enabled=False)
        queries_cfg = BANKS_CFG.get("gmail_queries", {})
        scanned = pdfs_parsed = pdfs_locked = txns_inserted = 0

        for account in CONNECTED_ACCOUNTS:
            fetch_after_iso, journey_start_iso, is_inc = _compute_fetch_window(account, journey_start)
            gmail_after = fetch_after_iso.replace("-", "/")
            stmt_q = f"({queries_cfg.get('statement_query', 'has:attachment filename:pdf statement')}) after:{gmail_after}"
            _update_sync(account=account, stage="searching", message=f"Checking {account} for statements after {fetch_after_iso}...")
            try:
                msg_ids = gmail_search(account, stmt_q, max_results=100)
            except Exception as exc:
                logger.warning("Plugin search failed for %s: %s", account, exc)
                continue

            _update_sync(emails_total=_sync_state["emails_total"] + len(msg_ids), stage="fetching")
            for mid in msg_ids:
                scanned += 1
                _update_sync(
                    emails_scanned=scanned,
                    message=f"Scanning {account} ({scanned} checked) · {pdfs_parsed} PDFs parsed · {txns_inserted} new txns",
                )
                if storage.is_email_processed(account, mid):
                    continue
                try:
                    em = gmail_fetch_message(account, mid, query_type="statement")
                except Exception:
                    continue
                bank_key, bank_display = detect_bank_key(em.sender, em.subject, em.body_text, BANKS_CFG)
                if bank_key == "unknown" or bank_display == "Unknown Bank":
                    storage.mark_email_processed(account, mid, em.subject, "statement", 0)
                    continue
                hint = f"{em.subject} {' '.join(a.filename for a in em.attachments)} {em.body_text[:1500]}"
                found_l4 = re.findall(r"(?:xx+|x+|\*{2,4}|ending\s*(?:in|with)?\s*|card\s*(?:no\.?|#)?\s*[:\-]?\s*)(\d{4})\b", hint, re.I)
                prof = dict(merged_prof)
                prof["card_last4_list"] = list({*(prof.get("card_last4_list") or []), *found_l4})
                pwds = build_passwords_from_profile(prof, bank_key)
                extracted = []
                all_ok = True
                for att in em.attachments:
                    try:
                        txt = extract_text_from_pdf(att.data, pwds, att.filename)
                        extracted.extend(
                            parse_statement_text(text=txt, bank_display=bank_display, message_id=mid, account_email=account, gemini_enabled=False)
                        )
                        pdfs_parsed += 1
                    except PDFDecryptionError:
                        pdfs_locked += 1
                        all_ok = False
                        break
                if all_ok:
                    if extracted:
                        cat_map = categorizer.categorize_batch([tx.merchant_raw for tx in extracted])
                        for tx in extracted:
                            res = cat_map[tx.merchant_raw]
                            tx.merchant_clean = res.merchant_clean
                            tx.mcc = res.mcc
                            tx.category = res.category
                            tx.category_source = res.source
                        ins, _ = storage.upsert_transactions(extracted)
                        txns_inserted += ins
                    storage.mark_email_processed(account, mid, em.subject, "statement", len(extracted))
                _update_sync(pdfs_parsed=pdfs_parsed, pdfs_locked=pdfs_locked, txns_inserted=txns_inserted)
            _upsert_checkpoint(account, journey_start_iso, date.today().isoformat())

        _trigger_background_cache_warm()
        _update_sync(
            running=False,
            stage="done",
            message=f"Sync complete across {len(CONNECTED_ACCOUNTS)} accounts: {pdfs_parsed} PDFs parsed, {txns_inserted} new transactions.",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )
    except Exception as exc:
        logger.exception("Plugin background sync failed")
        _update_sync(running=False, stage="error", error=str(exc), message=f"Sync failed: {exc}", finished_at=datetime.now(timezone.utc).isoformat())
    finally:
        storage.close()


def _run_gmail_multi_sync_worker(
    token_files: list[Path],
    journey_start: str = "",
    profile: Optional[dict[str, Any]] = None,
    force_rescan: bool = False,
) -> None:
    for tok_file in token_files:
        email_guess = tok_file.stem.replace("token_", "")
        _run_gmail_sync_worker(
            email_guess,
            tok_file,
            journey_start=journey_start,
            profile=profile,
            force_rescan=force_rescan,
        )


@app.post("/api/gmail/sync")
def api_gmail_sync(req: GmailSyncRequest) -> dict[str, Any]:
    tokens = sorted(SECRETS_DIR.glob("token_*.json")) if SECRETS_DIR.exists() else []
    creds_path = SECRETS_DIR / "credentials.json"
    last4_list = [c.strip() for c in req.card_last4.split(",") if c.strip()]
    if req.first_name.strip() or req.dob.strip() or last4_list:
        _save_local_pdf_profile(req.first_name, req.dob, last4_list)
    profile = {
        "first_name": req.first_name.strip(),
        "dob": req.dob.strip(),
        "card_last4_list": last4_list,
    }
    if tokens and creds_path.exists():
        with _sync_lock:
            if _sync_state["running"]:
                return {"started": False, "status": dict(_sync_state)}
        threading.Thread(
            target=_run_gmail_multi_sync_worker,
            args=(tokens, req.journey_start, profile, req.force_rescan),
            daemon=True,
        ).start()
        return {"started": True, "status": api_sync_status()}
    if _plugin_gmail_available():
        with _sync_lock:
            if _sync_state["running"]:
                return {"started": False, "status": dict(_sync_state)}
        threading.Thread(target=_run_plugin_sync_worker, args=(req.journey_start, profile), daemon=True).start()
        return {"started": True, "status": api_sync_status()}
    raise HTTPException(status_code=400, detail="No connected Gmail account found. Connect Gmail first.")


class OAuthSetupRequest(BaseModel):
    client_id: str
    client_secret: str


@app.post("/api/gmail/setup-oauth")
def api_gmail_setup_oauth(req: OAuthSetupRequest, request: Request) -> dict[str, Any]:
    """Save Google OAuth Client ID & Secret directly from the web UI into secrets/credentials.json."""
    cid = req.client_id.strip()
    csec = req.client_secret.strip()
    if not cid or not csec:
        raise HTTPException(status_code=400, detail="Both Client ID and Client Secret are required.")
    redirect_uri = str(request.url_for("api_gmail_callback"))
    payload = {
        "web": {
            "client_id": cid,
            "client_secret": csec,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [redirect_uri],
        }
    }
    creds_path = PROJECT_ROOT / "secrets" / "credentials.json"
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    import json as _json
    creds_path.write_text(_json.dumps(payload, indent=2), encoding="utf-8")
    creds_path.chmod(0o600)
    return {"saved": True, "redirect_uri": redirect_uri}


@app.post("/api/gmail/upload-credentials")
async def api_gmail_upload_credentials(file: UploadFile = File(...)) -> dict[str, Any]:
    """Upload downloaded Google Cloud OAuth credentials JSON directly via browser."""
    raw = await file.read()
    import json as _json
    try:
        parsed = _json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict) or ("web" not in parsed and "installed" not in parsed):
            raise ValueError("Missing 'web' or 'installed' key")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Google OAuth JSON file: {exc}")
    creds_path = PROJECT_ROOT / "secrets" / "credentials.json"
    creds_path.parent.mkdir(parents=True, exist_ok=True)
    creds_path.write_bytes(raw)
    creds_path.chmod(0o600)
    return {"saved": True}


@app.get("/api/gmail/connect")
def api_gmail_connect(request: Request, journey_start: str = Query(default="")):
    creds_path = SECRETS_DIR / "credentials.json"
    if not creds_path.exists():
        raise HTTPException(
            status_code=400,
            detail="secrets/credentials.json not found. Add your Google Cloud OAuth 2.0 client JSON to enable browser Gmail OAuth.",
        )
    from google_auth_oauthlib.flow import Flow

    redirect_uri = str(request.url_for("api_gmail_callback"))
    flow = Flow.from_client_secrets_file(
        str(creds_path),
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        redirect_uri=redirect_uri,
    )
    auth_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="select_account consent",
    )
    _oauth_states[state] = {
        "redirect_uri": redirect_uri,
        "journey_start": journey_start,
        "code_verifier": getattr(flow, "code_verifier", None) or "",
    }
    return RedirectResponse(auth_url)


@app.get("/api/gmail/callback")
def api_gmail_callback(
    state: str = Query(default=""),
    code: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
):
    from urllib.parse import quote as _quote

    if error or not code:
        return RedirectResponse(url=f"/connect?gmail_error={_quote(error or 'Authorization cancelled')}", status_code=302)

    creds_path = SECRETS_DIR / "credentials.json"
    st_info = _oauth_states.pop(state, None)
    if not st_info or not creds_path.exists():
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state.")
    redirect_uri = st_info["redirect_uri"]
    journey_start = st_info.get("journey_start", "")
    from google_auth_oauthlib.flow import Flow
    from googleapiclient.discovery import build

    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    flow = Flow.from_client_secrets_file(
        str(creds_path),
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        redirect_uri=redirect_uri,
    )
    if st_info.get("code_verifier"):
        flow.code_verifier = st_info["code_verifier"]
    try:
        flow.fetch_token(code=code)
    except Exception as exc:
        logger.exception("Gmail OAuth token exchange failed: %s", exc)
        return RedirectResponse(
            url=f"/connect?gmail_error={_quote('Google token exchange failed. Please try Connect Gmail again.')}",
            status_code=302,
        )
    creds = flow.credentials
    svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
    profile = svc.users().getProfile(userId="me").execute()
    email_addr = profile.get("emailAddress", "user")
    safe_name = re.sub(r"[^a-zA-Z0-9]+", "_", email_addr.lower()).strip("_") or "user"
    tok_path = SECRETS_DIR / f"token_{safe_name}.json"
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text(creds.to_json(), encoding="utf-8")
    tok_path.chmod(0o600)
    # Immediately kick off background statement fetching (full backfill from journey_start, or incremental if already synced!)
    _start_gmail_sync_background(email_addr, tok_path, journey_start=journey_start)
    return RedirectResponse("/?connected=" + _quote(email_addr) + "&syncing=1", status_code=302)


# ==============================================================================
# Built-in Standalone AI Advisor (Gemini / Ollama / OpenAI-Compatible)
# ==============================================================================


class AIConfigRequest(BaseModel):
    provider: str = "gemini"
    model: str = ""
    api_key: Optional[str] = None
    base_url: str = ""


class AIChatMessage(BaseModel):
    role: str = "user"
    content: str = ""


class AIChatRequest(BaseModel):
    messages: list[AIChatMessage]
    months: int = 12
    provider: str = ""
    model: str = ""
    api_key: str = ""
    base_url: str = ""


def _gather_ai_context(months: int = 12) -> tuple[str, dict[str, Any]]:
    ov = api_overview(months=months, refresh=False)
    pts = None
    aud = None
    cred = None
    if not ov.get("empty"):
        try:
            pts = api_points(refresh=False)
        except Exception:
            pts = None
        try:
            aud = api_reward_audit(months_per_card=5, refresh=False)
        except Exception:
            aud = None
        try:
            cred = api_credit_score()
        except Exception:
            cred = None
    return build_anonymized_context(
        overview=ov,
        points_data=pts,
        audit_data=aud,
        credit_data=cred,
        db_path=DB_PATH,
    )


@app.get("/api/ai/status")
def api_ai_status(months: int = Query(default=12, ge=1, le=60)) -> dict[str, Any]:
    st = get_public_ai_status()
    _, ctx_stats = _gather_ai_context(months=months)
    st["context_stats"] = ctx_stats
    return st


@app.post("/api/ai/config")
def api_ai_config(req: AIConfigRequest) -> dict[str, Any]:
    try:
        return save_ai_settings(
            provider=req.provider,
            model=req.model,
            api_key=req.api_key,
            base_url=req.base_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class AIModelsRequest(BaseModel):
    provider: str = ""
    api_key: str = ""
    base_url: str = ""
    force_refresh: bool = False


@app.get("/api/ai/models")
def api_ai_models_get(
    provider: str = Query(default=""),
    base_url: str = Query(default=""),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    return list_available_models(provider=provider, base_url=base_url, force_refresh=refresh)


@app.post("/api/ai/models")
def api_ai_models_post(req: AIModelsRequest) -> dict[str, Any]:
    """Fetch live models dynamically (supports previewing with an unsaved key/URL before saving)."""
    return list_available_models(
        provider=req.provider,
        api_key=req.api_key,
        base_url=req.base_url,
        force_refresh=req.force_refresh,
    )


@app.get("/api/ai/context-prompt")
def api_ai_context_prompt(months: int = Query(default=12, ge=1, le=60)) -> dict[str, Any]:
    """Return a ready-to-copy PII-free summary prompt for users without an API key."""
    ctx_text, stats = _gather_ai_context(months=months)
    prompt = (
        "You are an Indian credit card optimization advisor. Based on my anonymized spend summary below, "
        "tell me:\n"
        "1. Where I am leaking the most rewards\n"
        "2. Which card to swipe for each major category\n"
        "3. Which cards to keep, close, or upgrade next\n\n"
        f"{ctx_text}"
    )
    return {"prompt": prompt, "stats": stats}


@app.post("/api/ai/chat")
def api_ai_chat(req: AIChatRequest) -> dict[str, Any]:
    if not req.messages:
        raise HTTPException(status_code=400, detail="Please enter a question.")
    ctx_text, stats = _gather_ai_context(months=req.months)
    msg_dicts = [{"role": m.role, "content": m.content} for m in req.messages]
    try:
        result = run_ai_chat(
            messages=msg_dicts,
            context_text=ctx_text,
            provider_override=req.provider,
            model_override=req.model,
            api_key_override=req.api_key,
            base_url_override=req.base_url,
        )
        result["context_stats"] = stats
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except Exception as exc:
        logger.exception("AI Advisor chat failed")
        raise HTTPException(status_code=500, detail=f"AI request failed: {exc}")


# ==============================================================================
# Safe Demo Mode (for first-time standalone users with an empty DB)
# ==============================================================================


@app.get("/api/demo/status")
def api_demo_status() -> dict[str, Any]:
    return {
        "has_demo": has_demo_transactions(DB_PATH),
        "has_real": has_real_transactions(DB_PATH),
    }


@app.post("/api/demo/load")
def api_demo_load(months: int = Query(default=12, ge=3, le=24)) -> dict[str, Any]:
    try:
        res = load_demo_data(DB_PATH, months=months)
        _trigger_background_cache_warm()
        return {"loaded": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.post("/api/demo/clear")
def api_demo_clear() -> dict[str, Any]:
    deleted = clear_demo_data(DB_PATH)
    _trigger_background_cache_warm()
    return {"cleared": True, "deleted": deleted}
