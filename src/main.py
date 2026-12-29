from __future__ import annotations

import argparse
import csv
import logging
import re
import sys
from pathlib import Path

from src.alert_parser import parse_alert_email
from src.categorizer import MerchantCategorizer
from src.config_loader import PROJECT_ROOT, load_config, save_spreadsheet_id
from src.gmail_client import GmailAccountClient, get_credentials
from src.models import Transaction
from src.pdf_parser import PDFDecryptionError, detect_bank_key, extract_text_from_pdf
from src.sheets_sync import SheetsSync
from src.statement_parser import parse_statement_text
from src.storage import SpendStorage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("cc_tracker")


def cmd_auth(config_path: Path | None) -> int:
    cfg = load_config(config_path)
    for acct in cfg.email_accounts:
        get_credentials(acct, cfg.credentials_file, interactive=True)
    print("\nAll accounts authorized successfully!")
    return 0


def cmd_sync(
    config_path: Path | None,
    days: int | None,
    dry_run: bool,
    statements_only: bool = False,
    max_emails: int = 2500,
) -> int:
    cfg = load_config(config_path)
    lookback = days if days is not None else cfg.default_lookback_days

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
    stmt_query = f"({queries.get('statements', '')}) newer_than:{lookback}d"
    alert_query = f"({queries.get('alerts', '')}) newer_than:{lookback}d"

    total_new_tx = 0
    total_reconciled = 0
    sheets_creds = None

    try:
        for acct in cfg.email_accounts:
            logger.info("Connecting to Gmail account: %s (%s)", acct.name, acct.email)
            creds = get_credentials(acct, cfg.credentials_file, interactive=False)
            if acct.sheets_owner or sheets_creds is None:
                sheets_creds = creds

            client = GmailAccountClient(acct, creds)

            # Process statements FIRST so statements take precedence over alerts
            query_plan = [("statement", stmt_query)]
            if not statements_only:
                query_plan.append(("alert", alert_query))

            for q_type, query in query_plan:
                msg_ids = client.search_message_ids(query, max_results=max_emails)
                logger.info("[%s] %s query matched %d messages", acct.email, q_type, len(msg_ids))

                for msg_id in msg_ids:
                    if storage.is_email_processed(acct.email, msg_id):
                        continue

                    email_msg = client.fetch_message(msg_id, query_type=q_type)
                    extracted_txs: list[Transaction] = []

                    if q_type == "statement":
                        bank_key, bank_display = detect_bank_key(
                            email_msg.sender,
                            email_msg.subject,
                            email_msg.body_text,
                            cfg.banks_config,
                        )
                        # Extract any card last-4 digits from email subject/body/filename for SBI/HDFC/HSBC PDF passwords
                        att_names = " ".join(a.filename for a in email_msg.attachments)
                        hint_text = f"{email_msg.subject} {att_names} {email_msg.body_text[:2000]}"
                        found_last4s = re.findall(
                            r"(?:xx+|x+|\*{2,4}|ending\s*(?:in|with)?\s*|card\s*(?:no\.?|#)?\s*[:\-]?\s*)(\d{4})\b",
                            hint_text,
                            flags=re.I,
                        )
                        passwords = cfg.get_passwords_for_bank(bank_key, extra_card_last4s=found_last4s)
                        for att in email_msg.attachments:
                            try:
                                pdf_text = extract_text_from_pdf(att.data, passwords, att.filename)
                                txs = parse_statement_text(
                                    text=pdf_text,
                                    bank_display=bank_display,
                                    message_id=msg_id,
                                    account_email=acct.email,
                                    gemini_api_key=cfg.gemini_api_key,
                                    gemini_model=cfg.gemini_model,
                                    gemini_enabled=cfg.gemini_enabled,
                                )
                                extracted_txs.extend(txs)
                                logger.info(
                                    "Parsed %d txns from PDF '%s' (%s)",
                                    len(txs),
                                    att.filename,
                                    bank_display,
                                )
                            except PDFDecryptionError as exc:
                                logger.error(
                                    "Failed to decrypt PDF '%s' (%s, subject='%s'): %s",
                                    att.filename,
                                    bank_display,
                                    email_msg.subject,
                                    exc,
                                )
                                # Do NOT mark processed so user can fix password and re-run
                                extracted_txs = []
                                break
                        else:
                            # Categorize & persist only if all PDFs decrypted cleanly
                            _categorize_all(extracted_txs, categorizer)
                            if not dry_run:
                                ins, rec = storage.upsert_transactions(extracted_txs)
                                storage.mark_email_processed(
                                    acct.email, msg_id, email_msg.subject, q_type, len(extracted_txs)
                                )
                                total_new_tx += ins
                                total_reconciled += rec
                            else:
                                _log_dry_run(extracted_txs)
                    else:
                        extracted_txs = parse_alert_email(email_msg, cfg.banks_config)
                        _categorize_all(extracted_txs, categorizer)
                        if not dry_run:
                            ins, rec = storage.upsert_transactions(extracted_txs)
                            storage.mark_email_processed(
                                acct.email, msg_id, email_msg.subject, q_type, len(extracted_txs)
                            )
                            total_new_tx += ins
                            total_reconciled += rec
                        else:
                            _log_dry_run(extracted_txs)

        if dry_run:
            logger.info("Dry run complete. No database or Google Sheets changes were made.")
            return 0

        logger.info(
            "Sync summary: %d new transactions inserted, %d alert(s) reconciled by statements.",
            total_new_tx,
            total_reconciled,
        )

        # Sync active transactions to Google Sheets
        all_active = storage.get_active_transactions()
        if sheets_creds is not None:
            syncer = SheetsSync(
                credentials=sheets_creds,
                spreadsheet_id=cfg.spreadsheet_id,
                title=cfg.spreadsheet_title,
            )
            was_new = not bool(cfg.spreadsheet_id)
            url = syncer.sync_all(all_active)
            if was_new and syncer.spreadsheet_id:
                save_spreadsheet_id(cfg.config_path, syncer.spreadsheet_id)
                logger.info("Saved new spreadsheet_id=%s to %s", syncer.spreadsheet_id, cfg.config_path)
            logger.info("Google Sheet updated (%d active transactions): %s", len(all_active), url)
        return 0
    finally:
        storage.close()


def _categorize_all(txs: list[Transaction], categorizer: MerchantCategorizer) -> None:
    for tx in txs:
        res = categorizer.categorize(tx.merchant_raw)
        tx.merchant_clean = res.merchant_clean
        tx.mcc = res.mcc
        tx.category = res.category
        tx.category_source = res.source


def _log_dry_run(txs: list[Transaction]) -> None:
    for tx in txs:
        logger.info(
            "[DRY-RUN] %s | %s (%s) | %-28s | MCC %s | %-24s | %.2f %s (%s)",
            tx.tx_date.isoformat(),
            tx.bank,
            tx.card_last4 or "----",
            tx.merchant_clean[:28],
            tx.mcc,
            tx.category,
            tx.amount,
            tx.tx_type,
            tx.source_type,
        )


def cmd_test_pdf(config_path: Path | None, pdf_file: Path, bank_key: str) -> int:
    cfg = load_config(config_path)
    if not pdf_file.exists():
        print(f"File not found: {pdf_file}", file=sys.stderr)
        return 1

    passwords = cfg.get_passwords_for_bank(bank_key)
    bank_display = (
        cfg.banks_config.get("banks", {}).get(bank_key.lower(), {}).get("display_name", bank_key.upper())
    )
    text = extract_text_from_pdf(pdf_file.read_bytes(), passwords, pdf_file.name)
    txs = parse_statement_text(
        text=text,
        bank_display=bank_display,
        message_id="local-test",
        account_email="local",
        gemini_api_key=cfg.gemini_api_key,
        gemini_model=cfg.gemini_model,
        gemini_enabled=cfg.gemini_enabled,
    )
    categorizer = MerchantCategorizer(
        merchant_rules=cfg.merchant_rules,
        storage=None,
        gemini_api_key=cfg.gemini_api_key,
        gemini_model=cfg.gemini_model,
        gemini_enabled=cfg.gemini_enabled,
    )
    _categorize_all(txs, categorizer)
    print(f"Extracted {len(txs)} transactions from {pdf_file.name}:")
    for tx in txs:
        print(
            f"  {tx.tx_date} | {tx.bank} (xx{tx.card_last4 or '----'}) | "
            f"{tx.merchant_clean:30s} | MCC {tx.mcc} | {tx.category:26s} | "
            f"INR {tx.amount:10.2f} ({tx.tx_type})"
        )
    return 0


def cmd_export_csv(output_path: Path) -> int:
    db_path = PROJECT_ROOT / "data" / "spend.db"
    if not db_path.exists():
        print(f"No database found yet at {db_path}. Run `sync` first.", file=sys.stderr)
        return 1

    storage = SpendStorage(db_path)
    try:
        txs = storage.get_active_transactions()
    finally:
        storage.close()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "date",
                "year_month",
                "bank",
                "card_last4",
                "merchant_clean",
                "merchant_raw",
                "mcc",
                "category",
                "amount",
                "tx_type",
                "source_type",
                "account_email",
            ]
        )
        for tx in txs:
            writer.writerow(
                [
                    tx.tx_date.isoformat(),
                    tx.year_month,
                    tx.bank,
                    tx.card_last4,
                    tx.merchant_clean,
                    tx.merchant_raw,
                    tx.mcc,
                    tx.category,
                    round(tx.amount, 2),
                    tx.tx_type,
                    tx.source_type,
                    tx.account_email,
                ]
            )
    print(f"Exported {len(txs)} active transactions to {output_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Daily Credit Card Spend Tracker (Gmail -> MCC -> Google Sheets)")
    p.add_argument("--config", type=Path, default=None, help="Path to confidential config.yaml")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("auth", help="Authorize configured Gmail & Google Sheets accounts via OAuth 2.0")

    p_sync = sub.add_parser("sync", help="Fetch new CC emails, categorize spends, and update Google Sheets")
    p_sync.add_argument("--days", type=int, default=None, help="Lookback window in days (e.g. 550 for ~18 months)")
    p_sync.add_argument("--dry-run", action="store_true", help="Parse and print without saving to DB or Sheets")
    p_sync.add_argument("--statements-only", action="store_true", help="Only process monthly PDF statement emails")
    p_sync.add_argument("--max-emails", type=int, default=2500, help="Max emails to fetch per query (default: 2500)")

    p_pdf = sub.add_parser("test-pdf", help="Test decrypting & parsing a local statement PDF")
    p_pdf.add_argument("pdf_file", type=Path, help="Path to local statement PDF")
    p_pdf.add_argument("--bank", default="hdfc", help="Bank key from config/banks.yaml (e.g. hdfc, icici, axis, sbi)")

    p_csv = sub.add_parser("export-csv", help="Export active transactions from local SQLite DB to CSV")
    p_csv.add_argument("--output", type=Path, default=PROJECT_ROOT / "data" / "spend_export.csv")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "auth":
        return cmd_auth(args.config)
    if args.command == "sync":
        return cmd_sync(
            args.config,
            days=args.days,
            dry_run=args.dry_run,
            statements_only=args.statements_only,
            max_emails=args.max_emails,
        )
    if args.command == "test-pdf":
        return cmd_test_pdf(args.config, args.pdf_file, args.bank)
    if args.command == "export-csv":
        return cmd_export_csv(args.output)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
