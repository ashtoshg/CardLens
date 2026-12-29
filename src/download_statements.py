from __future__ import annotations

import argparse
import io
import logging
import re
from pathlib import Path

from pypdf import PdfReader

from src.config_loader import PROJECT_ROOT, load_config
from src.pdf_parser import (
    PDFDecryptionError,
    decrypt_pdf_bytes,
    detect_bank_key,
    extract_text_from_pdf,
    find_pdf_password,
)
from src.plugin_sync import (
    CONNECTED_ACCOUNTS,
    _extract_card_name_hint,
    gmail_fetch_message,
    gmail_search,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("download_statements")

NON_STATEMENT_SUBJECTS = re.compile(
    r"\b(no dues|cancellation|emi letter|limit increase|undeliverable|loan payment|closure|application|welcome|approved|congratulations|receipt|invoice)\b",
    re.I,
)


def _slugify_folder(card_label: str) -> str:
    """Turn 'HDFC - Regalia Gold' -> 'HDFC_Regalia_Gold'."""
    cleaned = card_label.replace(" - ", "_").replace("-", "_")
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "Unknown_Card"


def _safe_filename(name: str) -> str:
    name = Path(name).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
    return name or "statement.pdf"


def download_all_statements(days: int = 1450, max_emails: int = 1000) -> int:
    cfg = load_config()
    out_root = PROJECT_ROOT / "card_statement"
    out_root.mkdir(parents=True, exist_ok=True)

    queries = cfg.banks_config.get("gmail_queries", {})
    stmt_query = f"({queries.get('statements', '')}) newer_than:{days}d"

    saved_unlocked = 0
    saved_locked = 0
    skipped = 0
    folder_passwords: dict[Path, set[str]] = {}

    for account in CONNECTED_ACCOUNTS:
        msg_ids = gmail_search(account, stmt_query, max_results=max_emails)
        logger.info("[%s] Matched %d statement emails", account, len(msg_ids))

        for msg_id in msg_ids:
            email_msg = gmail_fetch_message(account, msg_id, query_type="statement")
            if not email_msg.attachments:
                skipped += 1
                continue

            if NON_STATEMENT_SUBJECTS.search(email_msg.subject or ""):
                skipped += 1
                continue

            bank_key, bank_display = detect_bank_key(
                email_msg.sender,
                email_msg.subject,
                email_msg.body_text,
                cfg.banks_config,
            )
            if bank_key == "unknown" and "credit card statement" not in email_msg.subject.lower():
                skipped += 1
                continue

            att_names = " ".join(a.filename for a in email_msg.attachments)
            hint_text = f"{email_msg.subject} {att_names} {email_msg.body_text[:2500]}"
            found_last4s = re.findall(
                r"(?:xx+|x+|\*{2,4}|ending\s*(?:in|with)?\s*|card\s*(?:no\.?|#)?\s*[:\-]?\s*)(\d{4})\b",
                hint_text,
                flags=re.I,
            )
            passwords = cfg.get_passwords_for_bank(bank_key, extra_card_last4s=found_last4s)
            ym_prefix = email_msg.received_at.strftime("%Y-%m")

            for att in email_msg.attachments:
                pdf_bytes = att.data
                unlocked_bytes: bytes | None = None
                used_password: str | None = None
                pdf_text = ""

                try:
                    used_password = find_pdf_password(pdf_bytes, passwords)
                    pdf_text = extract_text_from_pdf(pdf_bytes, passwords, att.filename)
                    # Try to save a completely password-free PDF
                    candidate_bytes = decrypt_pdf_bytes(pdf_bytes, passwords)
                    # Verify the saved PDF opens without any password
                    check_reader = PdfReader(io.BytesIO(candidate_bytes))
                    if not check_reader.is_encrypted:
                        unlocked_bytes = candidate_bytes
                except PDFDecryptionError:
                    unlocked_bytes = None
                except Exception as exc:
                    logger.warning("Unlock rewrite failed for %s (%s); keeping original PDF", att.filename, exc)
                    unlocked_bytes = None

                card_label = _extract_card_name_hint(
                    email_msg.subject, att.filename, bank_display, pdf_text
                )
                folder = out_root / _slugify_folder(card_label)
                folder.mkdir(parents=True, exist_ok=True)

                fname = f"{ym_prefix}_{_safe_filename(att.filename)}"
                target = folder / fname
                if target.exists():
                    # Avoid clobbering if two statements in same month share filename (e.g. Axis 'Credit Card Statement.pdf')
                    stem = target.stem
                    target = folder / f"{stem}_{msg_id[:6]}.pdf"

                if unlocked_bytes is not None:
                    target.write_bytes(unlocked_bytes)
                    saved_unlocked += 1
                    logger.info("  [UNLOCKED] %s/%s", folder.name, target.name)
                else:
                    target.write_bytes(pdf_bytes)
                    saved_locked += 1
                    folder_passwords.setdefault(folder, set())
                    if used_password:
                        folder_passwords[folder].add(used_password)
                    logger.info("  [LOCKED]   %s/%s", folder.name, target.name)

    # Write README.md in any folder that still has password-locked PDFs
    for folder, pwds in folder_passwords.items():
        readme = folder / "README.md"
        if pwds:
            pwd_lines = "\n".join(f"- `{p}`" for p in sorted(pwds))
            content = (
                f"# {folder.name} — PDF Password\n\n"
                "Some PDFs in this folder could not be saved without encryption. Use the password(s) below to open them:\n\n"
                f"{pwd_lines}\n"
            )
        else:
            content = (
                f"# {folder.name} — Password Locked\n\n"
                "These PDFs could not be auto-decrypted with the current `pdf_profile` in `secrets/config.yaml`.\n"
                "Check the password hint in the bank's statement email and add it under `pdf_passwords` in `secrets/config.yaml`.\n"
            )
        readme.write_text(content, encoding="utf-8")
        readme.chmod(0o600)

    logger.info(
        "Statement archive complete! Unlocked PDFs: %d | Locked PDFs: %d | Skipped non-statements: %d | Folder: %s",
        saved_unlocked,
        saved_locked,
        skipped,
        out_root,
    )
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Download & unlock all credit card statements into card_statement/<bank>_<variant>/")
    p.add_argument("--days", type=int, default=1450)
    p.add_argument("--max-emails", type=int, default=1000)
    args = p.parse_args()
    raise SystemExit(download_all_statements(days=args.days, max_emails=args.max_emails))
