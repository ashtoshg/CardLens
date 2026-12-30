from __future__ import annotations

import argparse
import logging
from pathlib import Path

import pdfplumber
from pypdf import PdfReader

from src.categorizer import MerchantCategorizer
from src.config_loader import PROJECT_ROOT, load_config, load_yaml
from src.plugin_sync import sync_to_gsheets_cli
from src.statement_parser import parse_statement_text
from src.storage import SpendStorage

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("rebuild_local")


_FOLDER_LABEL_OVERRIDES = {
    "HSBC_Live_Plus": "HSBC - Live+",
}


def _folder_to_card_label(folder_name: str) -> str:
    """Turn 'HDFC_Regalia_Gold' -> 'HDFC - Regalia Gold' (with clean brand overrides)."""
    if folder_name in _FOLDER_LABEL_OVERRIDES:
        return _FOLDER_LABEL_OVERRIDES[folder_name]
    parts = folder_name.split("_", 1)
    if len(parts) == 2:
        return f"{parts[0]} - {parts[1].replace('_', ' ')}"
    return folder_name.replace("_", " ")


def rebuild_from_local_pdfs(sync_sheet: bool = True) -> int:
    cfg = None
    try:
        cfg = load_config()
        merchant_rules = cfg.merchant_rules
        gemini_model = cfg.gemini_model
        default_email = cfg.email_accounts[0].email if cfg.email_accounts else "local-pdf"
    except FileNotFoundError:
        merchant_rules = load_yaml(PROJECT_ROOT / "config" / "merchant_rules.yaml")
        gemini_model = "gemini-3.5-flash-lite"
        default_email = "local-pdf"

    root = PROJECT_ROOT / "card_statement"
    if not root.exists():
        raise FileNotFoundError(f"Missing folder: {root}")

    db_path = PROJECT_ROOT / "data" / "spend.db"
    storage = SpendStorage(db_path)

    # Clear ONLY transactions table (keep merchant_cache so MCC lookups are instant!)
    storage.conn.execute("DELETE FROM transactions")
    storage.conn.commit()

    categorizer = MerchantCategorizer(
        merchant_rules=merchant_rules,
        storage=storage,
        gemini_api_key="",
        gemini_model=gemini_model,
        gemini_enabled=False,  # Fast offline rebuild using rules + cached SQLite merchants
    )

    total_pdfs = 0
    total_txns = 0
    skipped_locked = 0

    try:
        for folder in sorted(p for p in root.iterdir() if p.is_dir()):
            if "annual_summar" in folder.name.lower():
                continue
            card_label = _folder_to_card_label(folder.name)
            account_email = default_email

            for pdf_path in sorted(folder.glob("*.pdf")):
                # Check if encrypted
                try:
                    r = PdfReader(str(pdf_path))
                    if r.is_encrypted:
                        skipped_locked += 1
                        continue
                except Exception:
                    skipped_locked += 1
                    continue

                pages: list[str] = []
                try:
                    with pdfplumber.open(str(pdf_path)) as pdf:
                        for pg in pdf.pages:
                            t = pg.extract_text(layout=True) or pg.extract_text() or ""
                            if t.strip():
                                pages.append(t)
                except Exception as exc:
                    logger.warning("Failed reading %s: %s", pdf_path, exc)
                    continue

                text = "\n\n--- PAGE BREAK ---\n\n".join(pages)
                txs = parse_statement_text(
                    text=text,
                    bank_display=card_label,
                    message_id=f"local:{folder.name}/{pdf_path.name}",
                    account_email=account_email,
                    gemini_api_key="",
                    gemini_enabled=False,  # Deterministic bank-specific parsers only!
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
                    total_txns += ins
                total_pdfs += 1

        logger.info(
            "Rebuilt DB from %d local unlocked PDFs (%d locked skipped) -> %d clean transactions!",
            total_pdfs,
            skipped_locked,
            total_txns,
        )

        # Print per-card audit table
        print("\n=== CLEAN PER-CARD AUDIT (DEBIT vs CREDIT) ===")
        for r in storage.conn.execute(
            """
            SELECT bank,
                   SUM(CASE WHEN tx_type='DEBIT' THEN 1 ELSE 0 END) as n_dr,
                   ROUND(SUM(CASE WHEN tx_type='DEBIT' THEN amount ELSE 0 END), 0) as sum_dr,
                   SUM(CASE WHEN tx_type='CREDIT' THEN 1 ELSE 0 END) as n_cr,
                   ROUND(SUM(CASE WHEN tx_type='CREDIT' THEN amount ELSE 0 END), 0) as sum_cr
            FROM transactions WHERE status='ACTIVE'
            GROUP BY bank ORDER BY bank
            """
        ):
            print(f"  {r[0]:28s} | DR: {r[1]:4d} (₹{r[2]:10,.0f}) | CR: {r[3]:3d} (₹{r[4]:9,.0f})")

        if sync_sheet and cfg is not None:
            all_active = storage.get_active_transactions()
            _, url = sync_to_gsheets_cli(
                spreadsheet_id=cfg.spreadsheet_id,
                title=cfg.spreadsheet_title,
                transactions=all_active,
                config_path=cfg.config_path,
            )
            logger.info("Updated Google Sheet (%d txns): %s", len(all_active), url)

        return 0
    finally:
        storage.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Rebuild local CardLens SQLite DB from unlocked statement PDFs.")
    parser.add_argument("--no-sheet", action="store_true", help="Skip syncing results to Google Sheets")
    args = parser.parse_args()
    raise SystemExit(rebuild_from_local_pdfs(sync_sheet=not args.no_sheet))
