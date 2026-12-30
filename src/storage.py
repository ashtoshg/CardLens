from __future__ import annotations

import hashlib
import sqlite3
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

from src.models import CategorizationResult, Transaction


class SpendStorage:
    """SQLite persistence for processed emails, transactions, reconciliation, and MCC cache."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self.conn.close()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS processed_emails (
                account_email TEXT NOT NULL,
                message_id TEXT NOT NULL,
                subject TEXT,
                query_type TEXT,
                processed_at TEXT NOT NULL,
                tx_count INTEGER DEFAULT 0,
                PRIMARY KEY (account_email, message_id)
            );

            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT UNIQUE NOT NULL,
                tx_date TEXT NOT NULL,
                year_month TEXT NOT NULL,
                bank TEXT NOT NULL,
                card_last4 TEXT NOT NULL,
                merchant_raw TEXT NOT NULL,
                merchant_clean TEXT NOT NULL,
                amount REAL NOT NULL,
                currency TEXT NOT NULL DEFAULT 'INR',
                tx_type TEXT NOT NULL DEFAULT 'DEBIT',
                mcc TEXT NOT NULL DEFAULT '5999',
                category TEXT NOT NULL DEFAULT 'Other',
                category_source TEXT NOT NULL DEFAULT 'default',
                source_type TEXT NOT NULL,
                source_message_id TEXT NOT NULL,
                account_email TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tx_year_month ON transactions(year_month);
            CREATE INDEX IF NOT EXISTS idx_tx_status ON transactions(status);
            CREATE INDEX IF NOT EXISTS idx_tx_bank_date ON transactions(bank, tx_date);

            CREATE TABLE IF NOT EXISTS merchant_cache (
                merchant_key TEXT PRIMARY KEY,
                merchant_clean TEXT NOT NULL,
                mcc TEXT NOT NULL,
                category TEXT NOT NULL,
                source TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def is_email_processed(self, account_email: str, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM processed_emails WHERE account_email = ? AND message_id = ?",
            (account_email, message_id),
        ).fetchone()
        return row is not None

    def mark_email_processed(
        self,
        account_email: str,
        message_id: str,
        subject: str,
        query_type: str,
        tx_count: int,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO processed_emails
                (account_email, message_id, subject, query_type, processed_at, tx_count)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                account_email,
                message_id,
                subject,
                query_type,
                datetime.now(timezone.utc).isoformat(),
                tx_count,
            ),
        )
        self.conn.commit()

    def get_cached_merchant(self, merchant_key: str) -> Optional[CategorizationResult]:
        row = self.conn.execute(
            "SELECT merchant_clean, mcc, category, source FROM merchant_cache WHERE merchant_key = ?",
            (merchant_key,),
        ).fetchone()
        if not row:
            return None
        return CategorizationResult(
            mcc=row["mcc"],
            category=row["category"],
            merchant_clean=row["merchant_clean"],
            source="cache",
        )

    def cache_merchant(self, merchant_key: str, result: CategorizationResult) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO merchant_cache
                (merchant_key, merchant_clean, mcc, category, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                merchant_key,
                result.merchant_clean,
                result.mcc,
                result.category,
                result.source,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self.conn.commit()

    @staticmethod
    def _make_fingerprint(tx: Transaction, occurrence: int = 0) -> str:
        raw = (
            f"{tx.tx_date.isoformat()}|{tx.bank.lower()}|{tx.card_last4}|"
            f"{round(tx.amount, 2):.2f}|{tx.tx_type}|{tx.source_type}|"
            f"{tx.merchant_clean.lower()}|{occurrence}"
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _issuer_key(bank_name: str) -> str:
        """Normalize card-level or bank-level label to a common issuer key (e.g. 'hdfc', 'sbi', 'idfc')."""
        first = (bank_name or "").strip().lower().split()
        return first[0] if first else ""

    def _reconcile_alert_with_statement(self, tx: Transaction) -> int:
        """If a statement transaction matches an existing active alert within +/-2 days & same amount, mark alert SUPERSEDED."""
        date_lo = (tx.tx_date - timedelta(days=2)).isoformat()
        date_hi = (tx.tx_date + timedelta(days=2)).isoformat()
        issuer = self._issuer_key(tx.bank)
        rows = self.conn.execute(
            """
            SELECT id, bank, merchant_clean, card_last4 FROM transactions
            WHERE status = 'ACTIVE'
              AND source_type = 'alert'
              AND tx_type = ?
              AND ABS(amount - ?) < 0.02
              AND tx_date BETWEEN ? AND ?
            """,
            (tx.tx_type, tx.amount, date_lo, date_hi),
        ).fetchall()

        best_id: Optional[int] = None
        best_score = 0.0
        for row in rows:
            if issuer and self._issuer_key(row["bank"]) != issuer:
                continue
            # If both have last4 and they disagree, skip
            if tx.card_last4 and row["card_last4"] and tx.card_last4 != row["card_last4"]:
                continue
            alert_merch = (row["merchant_clean"] or "").strip().lower()
            is_generic_alert = (
                not alert_merch
                or alert_merch == "unknown merchant"
                or alert_merch.startswith("rs ")
            )
            ratio = SequenceMatcher(
                None,
                tx.merchant_clean.lower(),
                alert_merch,
            ).ratio()
            # Even if merchant name differs or alert lacked merchant name, same issuer+amount+date is strong
            score = (0.6 if is_generic_alert else ratio) + (
                0.25 if tx.card_last4 and tx.card_last4 == row["card_last4"] else 0.0
            )
            if score > best_score and score >= 0.35:
                best_score = score
                best_id = row["id"]

        if best_id is not None:
            self.conn.execute(
                "UPDATE transactions SET status = 'SUPERSEDED', notes = 'Reconciled by monthly statement' WHERE id = ?",
                (best_id,),
            )
            return 1
        return 0

    def _has_matching_statement(self, tx: Transaction) -> bool:
        """Avoid inserting a late alert if the monthly statement already recorded this transaction."""
        date_lo = (tx.tx_date - timedelta(days=2)).isoformat()
        date_hi = (tx.tx_date + timedelta(days=2)).isoformat()
        issuer = self._issuer_key(tx.bank)
        rows = self.conn.execute(
            """
            SELECT bank, card_last4 FROM transactions
            WHERE status = 'ACTIVE'
              AND source_type = 'statement'
              AND tx_type = ?
              AND ABS(amount - ?) < 0.02
              AND tx_date BETWEEN ? AND ?
            """,
            (tx.tx_type, tx.amount, date_lo, date_hi),
        ).fetchall()
        for row in rows:
            if issuer and self._issuer_key(row["bank"]) != issuer:
                continue
            if tx.card_last4 and row["card_last4"] and tx.card_last4 != row["card_last4"]:
                continue
            return True
        return False

    def upsert_transactions(self, txs: list[Transaction]) -> tuple[int, int]:
        """Insert new transactions and reconcile alerts with statements.

        Returns (inserted_count, reconciled_alerts_count).
        """
        inserted = 0
        reconciled = 0

        # Track duplicates within the same email (e.g. 2 identical Uber rides same day)
        batch_seen: dict[str, int] = {}

        for tx in txs:
            if tx.source_type == "alert" and self._has_matching_statement(tx):
                continue

            base_key = (
                f"{tx.tx_date.isoformat()}|{tx.bank.lower()}|{tx.card_last4}|"
                f"{round(tx.amount, 2):.2f}|{tx.tx_type}|{tx.source_type}|{tx.merchant_clean.lower()}"
            )
            occ = batch_seen.get(base_key, 0)
            batch_seen[base_key] = occ + 1
            fp = self._make_fingerprint(tx, occ)

            existing = self.conn.execute(
                "SELECT 1 FROM transactions WHERE fingerprint = ?", (fp,)
            ).fetchone()
            if existing:
                continue

            if tx.source_type == "statement":
                reconciled += self._reconcile_alert_with_statement(tx)

            self.conn.execute(
                """
                INSERT INTO transactions (
                    fingerprint, tx_date, year_month, bank, card_last4,
                    merchant_raw, merchant_clean, amount, currency, tx_type,
                    mcc, category, category_source, source_type,
                    source_message_id, account_email, status, notes, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fp,
                    tx.tx_date.isoformat(),
                    tx.year_month,
                    tx.bank,
                    tx.card_last4,
                    tx.merchant_raw,
                    tx.merchant_clean,
                    round(tx.amount, 2),
                    tx.currency,
                    tx.tx_type,
                    tx.mcc,
                    tx.category,
                    tx.category_source,
                    tx.source_type,
                    tx.source_message_id,
                    tx.account_email,
                    tx.status,
                    tx.notes,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            inserted += 1

        self.conn.commit()
        return inserted, reconciled

    def get_active_transactions(self, year_month: Optional[str] = None) -> list[Transaction]:
        if year_month:
            rows = self.conn.execute(
                """
                SELECT * FROM transactions
                WHERE status = 'ACTIVE' AND year_month = ?
                ORDER BY tx_date ASC, id ASC
                """,
                (year_month,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM transactions
                WHERE status = 'ACTIVE'
                ORDER BY tx_date ASC, id ASC
                """
            ).fetchall()

        result: list[Transaction] = []
        for r in rows:
            result.append(
                Transaction(
                    tx_date=date.fromisoformat(r["tx_date"]),
                    bank=r["bank"],
                    card_last4=r["card_last4"],
                    merchant_raw=r["merchant_raw"],
                    merchant_clean=r["merchant_clean"],
                    amount=float(r["amount"]),
                    currency=r["currency"],
                    tx_type=r["tx_type"],
                    mcc=r["mcc"],
                    category=r["category"],
                    category_source=r["category_source"],
                    source_type=r["source_type"],
                    source_message_id=r["source_message_id"],
                    account_email=r["account_email"],
                    status=r["status"],
                    notes=r["notes"] or "",
                )
            )
        return result

    def get_distinct_months(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT year_month FROM transactions WHERE status = 'ACTIVE' ORDER BY year_month DESC"
        ).fetchall()
        return [r["year_month"] for r in rows]
