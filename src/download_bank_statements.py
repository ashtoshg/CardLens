from __future__ import annotations

import argparse
import io
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pypdf import PdfReader

from src.config_loader import PROJECT_ROOT, load_config
from src.pdf_parser import PDFDecryptionError, decrypt_pdf_bytes, find_pdf_password
from src.plugin_sync import get_connected_accounts, gmail_fetch_message, gmail_search

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("download_bank_statements")

# Per-bank Gmail queries (including RBI .bank.in domains); accounts are resolved from secrets/config.yaml
BANK_STATEMENT_QUERIES: list[tuple[str, str, str]] = [
    (
        "HDFC_Bank",
        "hdfc",
        '(from:hdfcbank OR from:hdfc.bank.in) ("Smart Statement" OR "Combined Email Statement" OR "Email Account Statement" OR "Account Statement") -"Credit Card" has:attachment',
    ),
    (
        "IDFC_FIRST_Bank",
        "idfc",
        '(from:idfcfirstbank OR from:idfcfirst.bank.in) ("Account Statement" OR "Statement for the month" OR "Statement of Account") -"Credit Card" has:attachment',
    ),
    (
        "slice_Bank",
        "slice",
        '(from:slice OR from:nesfb) ("bank statement" OR "account statement" OR "monthly statement") has:attachment',
    ),
    (
        "YES_Bank",
        "yes",
        '(from:yesbank OR from:yes.bank.in) ("e-Statement" OR "Retail Account Statement" OR "Account Statement") -"Credit Card" -Nomination has:attachment',
    ),
    (
        "SBI_Bank",
        "sbi",
        '(from:sbi.co.in OR from:sbi.bank.in OR from:onlinesbi) ("E-account statement" OR "Account Statement" OR "e-Statement") -"Credit Card" has:attachment',
    ),
]

SKIP_SUBJECT_RE = re.compile(
    r"\b(nomination|kyc|closure|no dues|welcome|approved|loan|credit card|mutual fund|demat|tds|interest certificate|form 16)\b",
    re.I,
)


def _safe_filename(name: str) -> str:
    name = Path(name).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return name or "statement.pdf"


def _build_bank_passwords(cfg, bank_key: str) -> list[str]:
    pwds = list(cfg.get_passwords_for_bank(bank_key))
    # Also check bank_pdf_passwords in secrets/config.yaml if configured
    raw_cfg = cfg.pdf_passwords or {}
    for k in (f"{bank_key}_bank", f"{bank_key}_savings", "bank_fallback"):
        for p in raw_cfg.get(k, []):
            if p and p not in pwds:
                pwds.insert(0, str(p))
    return pwds


def _process_message(args: tuple) -> dict:
    folder_name, bank_key, account, msg_id, out_dir, passwords = args
    result = {"unlocked": 0, "locked": 0, "skipped": 0, "files": []}
    try:
        msg = gmail_fetch_message(account, msg_id, query_type="statement")
    except Exception as exc:
        logger.warning("[%s] Failed fetching %s: %s", folder_name, msg_id, exc)
        result["skipped"] += 1
        return result

    if SKIP_SUBJECT_RE.search(msg.subject or "") or not msg.attachments:
        result["skipped"] += 1
        return result

    ym_prefix = msg.received_at.strftime("%Y-%m")
    for att in msg.attachments:
        if not att.filename.lower().endswith(".pdf"):
            continue
        safe_name = _safe_filename(att.filename)
        out_path = out_dir / f"{ym_prefix}_{safe_name}"

        # Skip if already downloaded and unencrypted
        if out_path.exists():
            try:
                existing = PdfReader(str(out_path))
                if not existing.is_encrypted:
                    result["unlocked"] += 1
                    result["files"].append((out_path.name, True))
                    continue
            except Exception:
                pass

        pdf_bytes = att.data
        unlocked_bytes: bytes | None = None
        try:
            reader = PdfReader(io.BytesIO(pdf_bytes))
            if not reader.is_encrypted:
                unlocked_bytes = pdf_bytes
            else:
                find_pdf_password(pdf_bytes, passwords)
                cand = decrypt_pdf_bytes(pdf_bytes, passwords)
                check = PdfReader(io.BytesIO(cand))
                if not check.is_encrypted:
                    unlocked_bytes = cand
        except PDFDecryptionError:
            unlocked_bytes = None
        except Exception as exc:
            logger.warning("[%s] Unlock error on %s: %s", folder_name, att.filename, exc)
            unlocked_bytes = None

        if unlocked_bytes is not None:
            out_path.write_bytes(unlocked_bytes)
            result["unlocked"] += 1
            result["files"].append((out_path.name, True))
        else:
            out_path.write_bytes(pdf_bytes)
            result["locked"] += 1
            result["files"].append((out_path.name, False))

    return result


def download_all_bank_statements(days: int = 1800, accounts: list[str] | None = None) -> dict[str, dict]:
    cfg = load_config()
    out_root = PROJECT_ROOT / "bank_statement"
    out_root.mkdir(parents=True, exist_ok=True)
    summary: dict[str, dict] = {}
    acct_list = accounts or get_connected_accounts() or [a.email for a in cfg.email_accounts]

    for folder_name, bank_key, base_query in BANK_STATEMENT_QUERIES:
        out_dir = out_root / folder_name
        out_dir.mkdir(parents=True, exist_ok=True)
        q = f"({base_query}) newer_than:{days}d"
        passwords = _build_bank_passwords(cfg, bank_key)

        tasks = []
        total_emails = 0
        for account in acct_list:
            msg_ids = gmail_search(account, q, max_results=200)
            total_emails += len(msg_ids)
            logger.info("[%s] Found %d candidate emails in %s", folder_name, len(msg_ids), account)
            tasks.extend((folder_name, bank_key, account, mid, out_dir, passwords) for mid in msg_ids)

        unlocked = locked = skipped = 0
        with ThreadPoolExecutor(max_workers=6) as ex:
            for res in ex.map(_process_message, tasks):
                unlocked += res["unlocked"]
                locked += res["locked"]
                skipped += res["skipped"]

        pdfs = sorted(out_dir.glob("*.pdf"))
        months = sorted({p.name[:7] for p in pdfs if re.match(r"^\d{4}-\d{2}", p.name)})
        summary[folder_name] = {
            "emails": total_emails,
            "pdfs": len(pdfs),
            "unlocked": unlocked,
            "locked": locked,
            "skipped": skipped,
            "first_month": months[0] if months else "",
            "last_month": months[-1] if months else "",
            "months": months,
        }
        logger.info(
            "[%s] Done: %d PDFs (%d unlocked, %d locked, %d skipped) | %s -> %s",
            folder_name,
            len(pdfs),
            unlocked,
            locked,
            skipped,
            summary[folder_name]["first_month"],
            summary[folder_name]["last_month"],
        )

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Download and unlock Indian bank account statement PDFs from Gmail.")
    parser.add_argument("--days", type=int, default=1800, help="Lookback window in days (default: 1800 / ~5 years)")
    args = parser.parse_args()
    summary = download_all_bank_statements(days=args.days)
    print("\n=== BANK STATEMENT COVERAGE SUMMARY ===")
    for folder, info in summary.items():
        # Compute missing months between first_month and last_month
        missing = []
        if info["first_month"] and info["last_month"]:
            fy, fm = map(int, info["first_month"].split("-"))
            ly, lm = map(int, info["last_month"].split("-"))
            mset = set(info["months"])
            y, m = fy, fm
            while (y, m) <= (ly, lm):
                ym = f"{y:04d}-{m:02d}"
                if ym not in mset:
                    missing.append(ym)
                m += 1
                if m > 12:
                    m = 1
                    y += 1
        print(
            f"  {folder:18s} | PDFs: {info['pdfs']:2d} (unlocked={info['unlocked']}, locked={info['locked']}) "
            f"| {info['first_month']} -> {info['last_month']} | missing={missing}"
        )


if __name__ == "__main__":
    main()
