from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from src.alert_parser import parse_alert_email
from src.categorizer import MerchantCategorizer
from src.config_loader import PROJECT_ROOT, load_config, save_spreadsheet_id
from src.models import EmailAttachment, EmailMessage, Transaction
from src.pdf_parser import PDFDecryptionError, detect_bank_key, extract_text_from_pdf
from src.sheets_sync import MONTHLY_HEADERS, SUMMARY_TAB, SheetsSync
from src.statement_parser import parse_statement_text
from src.storage import SpendStorage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cc_plugin_sync")

def get_connected_accounts() -> list[str]:
    """Load connected Gmail account emails dynamically from env or gitignored secrets/config.yaml."""
    env_raw = os.environ.get("CARDLENS_PLUGIN_ACCOUNTS", "").strip()
    if env_raw:
        return [a.strip() for a in env_raw.split(",") if a.strip()]
    cfg_path = PROJECT_ROOT / "secrets" / "config.yaml"
    if cfg_path.exists():
        try:
            import yaml

            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            accounts: list[str] = []
            for key in ("plugin_accounts",):
                for item in raw.get(key) or []:
                    s = str(item).strip()
                    if s and s not in accounts:
                        accounts.append(s)
            for item in raw.get("email_accounts") or []:
                if isinstance(item, dict) and item.get("email"):
                    s = str(item["email"]).strip()
                    if s and s not in accounts:
                        accounts.append(s)
            return accounts
        except Exception:
            return []
    return []


CONNECTED_ACCOUNTS: list[str] = get_connected_accounts()


def _run_cli(cmd: list[str], account: str | None = None, timeout: int = 60) -> str:
    env = os.environ.copy()
    if account:
        env["AGY_ACCOUNT"] = account
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\nSTDERR: {proc.stderr.strip()}"
        )
    return proc.stdout


def gmail_search(account: str, query: str, max_results: int = 250) -> list[str]:
    out = _run_cli(
        ["gmail", "readonly", "search", query, "--max", str(max_results), "--json"],
        account=account,
    )
    out = out.strip()
    if not out or out == "null":
        return []
    data = json.loads(out)
    if isinstance(data, list):
        return [item["id"] for item in data if isinstance(item, dict) and "id" in item]
    return []


def _walk_parts(
    part: dict[str, Any],
    plain_parts: list[str],
    html_parts: list[str],
    pdf_meta: list[tuple[str, str, str | None]],
) -> None:
    mime_type = part.get("mimeType") or ""
    filename = part.get("filename") or ""
    body = part.get("body") or {}

    if filename and (filename.lower().endswith(".pdf") or mime_type == "application/pdf"):
        pdf_meta.append((filename, mime_type or "application/pdf", body.get("attachmentId")))
    elif mime_type == "text/plain" and body.get("data"):
        plain_parts.append(_decode_b64(body["data"]))
    elif mime_type == "text/html" and body.get("data"):
        html_parts.append(_decode_b64(body["data"]))

    for sub in part.get("parts") or []:
        _walk_parts(sub, plain_parts, html_parts, pdf_meta)


def _decode_b64(data: str) -> str:
    # Gmail uses URL-safe base64 without padding sometimes
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")


def gmail_fetch_message(account: str, message_id: str, query_type: str) -> EmailMessage:
    raw_json = _run_cli(
        ["gmail", "readonly", "get", message_id, "--json"],
        account=account,
    )
    msg = json.loads(raw_json)
    payload = msg.get("payload") or {}
    headers = {str(h.get("name", "")).lower(): str(h.get("value", "")) for h in payload.get("headers") or []}

    sender = headers.get("from", "")
    subject = headers.get("subject", "")
    date_hdr = headers.get("date", "")
    try:
        received_at = parsedate_to_datetime(date_hdr)
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
    except Exception:
        internal_ms = int(msg.get("internalDate", "0") or 0)
        received_at = datetime.fromtimestamp(internal_ms / 1000.0, tz=timezone.utc)

    plain_parts: list[str] = []
    html_parts: list[str] = []
    pdf_meta: list[tuple[str, str, str | None]] = []
    _walk_parts(payload, plain_parts, html_parts, pdf_meta)

    if plain_parts:
        body_text = "\n".join(plain_parts)
    elif html_parts:
        soup = BeautifulSoup("\n".join(html_parts), "html.parser")
        for tag in soup(["script", "style"]):
            tag.decompose()
        body_text = soup.get_text(separator="\n", strip=True)
    else:
        body_text = msg.get("snippet", "")

    attachments: list[EmailAttachment] = []
    if query_type == "statement" and pdf_meta:
        with tempfile.TemporaryDirectory() as tmpdir:
            for idx, (fname, mtype, att_id) in enumerate(pdf_meta):
                if not att_id:
                    continue
                out_path = Path(tmpdir) / f"att_{idx}.pdf"
                try:
                    _run_cli(
                        [
                            "gmail",
                            "readonly",
                            "download-attachment",
                            message_id,
                            att_id,
                            str(out_path),
                        ],
                        account=account,
                    )
                    if out_path.exists():
                        attachments.append(
                            EmailAttachment(
                                filename=fname,
                                mime_type=mtype,
                                data=out_path.read_bytes(),
                            )
                        )
                except Exception as exc:
                    logger.warning("Failed downloading attachment %s (%s): %s", fname, message_id, exc)

    return EmailMessage(
        message_id=message_id,
        account_name=account.split("@")[0],
        account_email=account,
        sender=sender,
        subject=subject,
        received_at=received_at,
        body_text=body_text,
        attachments=attachments,
        query_type=query_type,
    )


def _extract_card_name_hint(subject: str, filename: str, bank_display: str, pdf_text: str = "") -> str:
    """Detect the exact card product name from subject, filename, and statement PDF header text."""
    s = f"{subject} {filename} {pdf_text[:2500]}".lower()
    known_cards = [
        ("swiggy hdfc", "HDFC - Swiggy"),
        ("regalia gold", "HDFC - Regalia Gold"),
        ("regalia", "HDFC - Regalia"),
        ("millennia", "HDFC - Millennia"),
        ("freedom", "HDFC - Freedom"),
        ("moneyback", "HDFC - MoneyBack"),
        ("tata neu infinity", "HDFC - Tata Neu Infinity"),
        ("tata neu plus", "HDFC - Tata Neu Plus"),
        ("phonepe ultimo", "HDFC - PhonePe Ultimo"),
        ("phonepe sbi", "SBI - PhonePe SELECT"),
        ("cashback sbi", "SBI - Cashback"),
        ("simplyclick", "SBI - SimplyCLICK"),
        ("simplysave", "SBI - SimplySAVE"),
        ("first wealth", "IDFC - FIRST Wealth"),
        ("first wow", "IDFC - FIRST WOW!"),
        ("first select", "IDFC - FIRST Select"),
        ("first millennia", "IDFC - FIRST Millennia"),
        ("tiger", "IndusInd - Tiger"),
        ("platinum rupay", "IndusInd - Platinum RuPay"),
        ("platinum aura", "IndusInd - Platinum Aura"),
        ("legend credit", "IndusInd - Legend"),
        ("eazydiner", "IndusInd - EazyDiner"),
        ("amazon pay icici", "ICICI - Amazon Pay"),
        ("retail_amazon", "ICICI - Amazon Pay"),
        ("sapphiro", "ICICI - Sapphiro"),
        ("coral", "ICICI - Coral"),
        ("rubyx", "ICICI - Rubyx"),
        ("amex privilege", "Axis - Amex Privilege"),
        ("supermoney", "Axis - SuperMoney RuPay"),
        ("axis rewards", "Axis - Rewards"),
        ("flipkart axis", "Axis - Flipkart"),
        ("neo rupay", "Axis - Neo RuPay"),
        ("neo credit", "Axis - Neo"),
        ("airtel axis", "Axis - Airtel"),
        ("ace credit", "Axis - ACE"),
        ("my zone", "Axis - My Zone"),
        ("scapia", "Federal - Scapia"),
        ("klick", "Yes Bank - Klick Kiwi"),
        ("pnb", "PNB - Kiwi RuPay"),
        ("live+", "HSBC - Live+"),
        ("hsbc", "HSBC - Live+"),
        ("kiwi", "Yes Bank - Kiwi"),
        ("yes prosperity", "Yes Bank - Prosperity"),
        ("yes first", "Yes Bank - FIRST"),
        ("ace credit", "Yes Bank - ACE"),
    ]
    for needle, label in known_cards:
        if needle in s:
            return label
    return bank_display


def sync_to_gsheets_cli(
    spreadsheet_id: str,
    title: str,
    transactions: list[Transaction],
    config_path: Path,
) -> tuple[str, str]:
    """Create/update Google Sheet using the authenticated `gsheets` plugin CLI."""
    if not spreadsheet_id:
        out = _run_cli(["gsheets", "mutate", "create", "--title", title])
        m = re.search(r"([a-zA-Z0-9_-]{25,})", out)
        if not m:
            raise RuntimeError(f"Could not parse spreadsheet ID from gsheets create output:\n{out}")
        spreadsheet_id = m.group(1)
        save_spreadsheet_id(config_path, spreadsheet_id)
        logger.info("Created new Google Spreadsheet: %s", spreadsheet_id)

    # Get existing tabs
    sheets_out = _run_cli(["gsheets", "readonly", "list-sheets", spreadsheet_id])
    existing_tabs: dict[str, int] = {}
    for line in sheets_out.splitlines():
        # Match formats like: "0: Sheet1" or "Sheet1 (id: 0)" or table rows
        m1 = re.search(r"^\s*(\d+)\s+(.+?)\s*$", line)
        m2 = re.search(r"(.+?)\s*\(id[:=\s]+(\d+)\)", line, re.I)
        if m2:
            existing_tabs[m2.group(1).strip()] = int(m2.group(2))
        elif m1 and not line.strip().lower().startswith("id"):
            # Could be "ID  Title ..."
            parts = re.split(r"\s{2,}", line.strip())
            if len(parts) >= 2 and parts[0].isdigit():
                existing_tabs[parts[1].strip()] = int(parts[0])

    def ensure_tab(tab_name: str) -> int | None:
        if tab_name in existing_tabs:
            return existing_tabs[tab_name]
        add_out = _run_cli(["gsheets", "mutate", "add-sheet", spreadsheet_id, "--title", tab_name])
        m_id = re.search(r"(\d+)", add_out)
        sid = int(m_id.group(1)) if m_id else None
        if sid is not None:
            existing_tabs[tab_name] = sid
        return sid

    by_month: dict[str, list[Transaction]] = defaultdict(list)
    for tx in transactions:
        by_month[tx.year_month].append(tx)

    # Prepare batch ops per tab using temp JSON files
    with tempfile.TemporaryDirectory() as tmpdir:
        # 1. Summary tab first
        summary_sid = ensure_tab(SUMMARY_TAB)
        summary_rows = SheetsSync._build_summary_rows(by_month)
        _write_tab_via_batch(spreadsheet_id, SUMMARY_TAB, summary_rows, tmpdir)
        if summary_sid is not None:
            _format_header(spreadsheet_id, summary_sid, len(summary_rows[0]) if summary_rows else 10)

        # 2. One tab per YYYY-MM (newest first)
        for ym in sorted(by_month.keys(), reverse=True):
            sid = ensure_tab(ym)
            rows: list[list[Any]] = [MONTHLY_HEADERS]
            for tx in by_month[ym]:
                signed_amt = tx.amount if tx.tx_type == "DEBIT" else -tx.amount
                rows.append(
                    [
                        tx.tx_date.isoformat(),
                        tx.bank,
                        tx.card_last4,
                        tx.merchant_clean,
                        tx.merchant_raw,
                        tx.mcc,
                        tx.category,
                        round(signed_amt, 2),
                        tx.tx_type,
                        tx.source_type,
                        tx.category_source,
                        tx.account_email,
                    ]
                )
            _write_tab_via_batch(spreadsheet_id, ym, rows, tmpdir)
            if sid is not None:
                _format_header(spreadsheet_id, sid, len(MONTHLY_HEADERS))
            time.sleep(0.35)

    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
    return spreadsheet_id, url


def _write_tab_via_batch(
    spreadsheet_id: str, tab_name: str, rows: list[list[Any]], tmpdir: str
) -> None:
    req_file = Path(tmpdir) / f"{tab_name}.json"
    ops = [
        {"op": "clear", "range": f"'{tab_name}'!A1:Z5000"},
        {"op": "write", "range": f"'{tab_name}'!A1", "data": rows},
    ]
    req_file.write_text(json.dumps(ops), encoding="utf-8")
    _run_cli(["gsheets", "mutate", "batch", spreadsheet_id, "-f", str(req_file)])


def _format_header(spreadsheet_id: str, sheet_id: int, num_cols: int) -> None:
    try:
        _run_cli(
            [
                "gsheets",
                "mutate",
                "format",
                spreadsheet_id,
                "--sheet-id",
                str(sheet_id),
                "--start-row",
                "0",
                "--end-row",
                "1",
                "--start-col",
                "0",
                "--end-col",
                str(max(num_cols, 1)),
                "--bold",
                "--bg-color",
                "#E8F0FE",
            ]
        )
        _run_cli(
            [
                "gsheets",
                "mutate",
                "freeze",
                spreadsheet_id,
                "--sheet-id",
                str(sheet_id),
                "--rows",
                "1",
            ]
        )
    except Exception as exc:
        logger.debug("Optional header formatting skipped for sheet_id=%s: %s", sheet_id, exc)


def run_plugin_sync(
    days: int = 550,
    statements_only: bool = True,
    max_emails: int = 300,
    dry_run: bool = False,
) -> int:
    cfg = load_config()
    db_path = PROJECT_ROOT / "data" / "spend.db"
    storage = SpendStorage(db_path)
    categorizer = MerchantCategorizer(
        merchant_rules=cfg.merchant_rules,
        storage=storage,
        gemini_api_key=cfg.gemini_api_key,
        gemini_model=cfg.gemini_model,
        gemini_enabled=cfg.gemini_enabled,
    )

    queries = cfg.banks_config.get("gmail_queries", {})
    stmt_query = f"({queries.get('statements', '')}) newer_than:{days}d"
    alert_query = f"({queries.get('alerts', '')}) newer_than:{min(days, 45)}d"

    total_new = 0
    total_reconciled = 0
    decrypt_failures: list[str] = []

    try:
        for account in CONNECTED_ACCOUNTS:
            query_plan = [("statement", stmt_query)]
            if not statements_only:
                query_plan.append(("alert", alert_query))

            for q_type, query in query_plan:
                msg_ids = gmail_search(account, query, max_results=max_emails)
                logger.info("[%s] %s query matched %d messages", account, q_type, len(msg_ids))

                for msg_id in msg_ids:
                    if not dry_run and storage.is_email_processed(account, msg_id):
                        continue

                    email_msg = gmail_fetch_message(account, msg_id, query_type=q_type)
                    extracted: list[Transaction] = []

                    if q_type == "statement":
                        bank_key, bank_display = detect_bank_key(
                            email_msg.sender,
                            email_msg.subject,
                            email_msg.body_text,
                            cfg.banks_config,
                        )
                        # Skip non-bank emails (e.g. Airtel bills, apartment invoices/receipts)
                        if bank_key == "unknown" and "credit card statement" not in email_msg.subject.lower():
                            logger.info("  Skipping non-CC email: %s (%s)", email_msg.subject[:60], email_msg.sender[:40])
                            if not dry_run:
                                storage.mark_email_processed(account, msg_id, email_msg.subject, q_type, 0)
                            continue

                        att_names = " ".join(a.filename for a in email_msg.attachments)
                        hint_text = f"{email_msg.subject} {att_names} {email_msg.body_text[:2500]}"
                        found_last4s = re.findall(
                            r"(?:xx+|x+|\*{2,4}|ending\s*(?:in|with)?\s*|card\s*(?:no\.?|#)?\s*[:\-]?\s*)(\d{4})\b",
                            hint_text,
                            flags=re.I,
                        )
                        passwords = cfg.get_passwords_for_bank(bank_key, extra_card_last4s=found_last4s)

                        failed_pdf = False
                        for att in email_msg.attachments:
                            try:
                                pdf_text = extract_text_from_pdf(att.data, passwords, att.filename)
                                card_label = _extract_card_name_hint(
                                    email_msg.subject, att.filename, bank_display, pdf_text
                                )
                                txs = parse_statement_text(
                                    text=pdf_text,
                                    bank_display=card_label,
                                    message_id=msg_id,
                                    account_email=account,
                                    gemini_api_key=cfg.gemini_api_key,
                                    gemini_model=cfg.gemini_model,
                                    gemini_enabled=cfg.gemini_enabled,
                                )
                                extracted.extend(txs)
                                logger.info(
                                    "  [%s] %s -> %d txns (%s)",
                                    card_label,
                                    att.filename,
                                    len(txs),
                                    email_msg.subject[:60],
                                )
                            except PDFDecryptionError:
                                failed_pdf = True
                                card_label = _extract_card_name_hint(email_msg.subject, att.filename, bank_display)
                                msg_info = f"{card_label} | {att.filename} | {email_msg.subject}"
                                decrypt_failures.append(msg_info)
                                logger.warning("  DECRYPT FAILED: %s", msg_info)
                                break

                        if failed_pdf:
                            continue
                    else:
                        extracted = parse_alert_email(email_msg, cfg.banks_config)

                    if extracted:
                        cat_map = categorizer.categorize_batch([tx.merchant_raw for tx in extracted])
                        for tx in extracted:
                            res = cat_map[tx.merchant_raw]
                            tx.merchant_clean = res.merchant_clean
                            tx.mcc = res.mcc
                            tx.category = res.category
                            tx.category_source = res.source

                    if dry_run:
                        logger.info(
                            "[DRY-RUN] %s | %s -> %d txns",
                            account,
                            email_msg.subject[:60],
                            len(extracted),
                        )
                    else:
                        ins, rec = storage.upsert_transactions(extracted)
                        storage.mark_email_processed(
                            account, msg_id, email_msg.subject, q_type, len(extracted)
                        )
                        total_new += ins
                        total_reconciled += rec

        logger.info(
            "Done scanning! New txns: %d | Reconciled alerts: %d | PDF decrypt failures: %d",
            total_new,
            total_reconciled,
            len(decrypt_failures),
        )
        if decrypt_failures:
            logger.warning("PDFs that could not be decrypted:")
            for item in decrypt_failures[:20]:
                logger.warning("  - %s", item)

        if not dry_run:
            all_active = storage.get_active_transactions()
            if all_active:
                _, url = sync_to_gsheets_cli(
                    spreadsheet_id=cfg.spreadsheet_id,
                    title=cfg.spreadsheet_title,
                    transactions=all_active,
                    config_path=cfg.config_path,
                )
                logger.info("Google Sheet updated (%d active txns): %s", len(all_active), url)
            else:
                logger.warning("No active transactions to sync to Google Sheets yet.")

        return 0
    finally:
        storage.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync credit card spends using local Gmail & Sheets CLI plugins")
    parser.add_argument("--days", type=int, default=550, help="Lookback window in days (default: 550 ~18 months)")
    parser.add_argument("--include-alerts", action="store_true", help="Also parse recent transaction alert emails")
    parser.add_argument("--max-emails", type=int, default=300, help="Max emails per query per account")
    parser.add_argument("--dry-run", action="store_true", help="Test decryption & parsing without writing DB/Sheets")
    args = parser.parse_args()
    raise SystemExit(
        run_plugin_sync(
            days=args.days,
            statements_only=not args.include_alerts,
            max_emails=args.max_emails,
            dry_run=args.dry_run,
        )
    )
