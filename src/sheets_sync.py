from __future__ import annotations

import re
import time
from collections import defaultdict
from datetime import date
from typing import Any

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from src.models import Transaction

MONTHLY_HEADERS = [
    "Date",
    "Bank",
    "Card Last 4",
    "Merchant",
    "Raw Merchant",
    "Inferred MCC",
    "Category",
    "Amount (INR)",
    "Type",
    "Source",
    "Cat Source",
    "Email Account",
]

SUMMARY_TAB = "Monthly Summary"


class SheetsSync:
    """Syncs active transactions into Google Sheets:
      - One tab per month (`YYYY-MM`) with all transactions
      - A `Monthly Summary` tab with Spend by Month x Category and Month x Bank
        (structured for downstream credit card recommendation analysis)
    """

    def __init__(self, credentials: Credentials, spreadsheet_id: str, title: str) -> None:
        self.service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
        self.spreadsheet_id = spreadsheet_id
        self.title = title

    def ensure_spreadsheet(self) -> str:
        """Create a new Google Spreadsheet if spreadsheet_id is empty, and return its ID."""
        if self.spreadsheet_id:
            return self.spreadsheet_id

        body = {
            "properties": {"title": self.title},
            "sheets": [{"properties": {"title": SUMMARY_TAB}}],
        }
        created = self.service.spreadsheets().create(body=body).execute()
        self.spreadsheet_id = created["spreadsheetId"]
        return self.spreadsheet_id

    def _get_existing_sheets(self) -> dict[str, int]:
        meta = (
            self.service.spreadsheets()
            .get(spreadsheetId=self.spreadsheet_id, fields="sheets.properties")
            .execute()
        )
        return {
            s["properties"]["title"]: s["properties"]["sheetId"]
            for s in meta.get("sheets", [])
        }

    def _ensure_tab(self, tab_name: str, existing: dict[str, int]) -> int:
        if tab_name in existing:
            return existing[tab_name]
        resp = (
            self.service.spreadsheets()
            .batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
            )
            .execute()
        )
        sheet_id = resp["replies"][0]["addSheet"]["properties"]["sheetId"]
        existing[tab_name] = sheet_id
        return sheet_id

    def _write_tab_rows(self, tab_name: str, sheet_id: int, rows: list[list[Any]]) -> None:
        self.service.spreadsheets().values().clear(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{tab_name}'!A:Z",
        ).execute()

        self.service.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{tab_name}'!A1",
            valueInputOption="USER_ENTERED",
            body={"values": rows},
        ).execute()

        # Freeze header row & bold it
        self.service.spreadsheets().batchUpdate(
            spreadsheetId=self.spreadsheet_id,
            body={
                "requests": [
                    {
                        "updateSheetProperties": {
                            "properties": {
                                "sheetId": sheet_id,
                                "gridProperties": {"frozenRowCount": 1},
                            },
                            "fields": "gridProperties.frozenRowCount",
                        }
                    },
                    {
                        "repeatCell": {
                            "range": {
                                "sheetId": sheet_id,
                                "startRowIndex": 0,
                                "endRowIndex": 1,
                            },
                            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                            "fields": "userEnteredFormat.textFormat.bold",
                        }
                    },
                ]
            },
        ).execute()
        # Gentle pacing to stay well under Google Sheets' 60 writes/min quota during 18-month backfills
        time.sleep(0.4)

    def sync_all(self, transactions: list[Transaction]) -> str:
        """Write all monthly tabs and rebuild the Monthly Summary tab. Returns Spreadsheet URL."""
        self.ensure_spreadsheet()
        existing = self._get_existing_sheets()

        by_month: dict[str, list[Transaction]] = defaultdict(list)
        for tx in transactions:
            by_month[tx.year_month].append(tx)

        # 1. Write each monthly tab (newest first)
        for ym in sorted(by_month.keys(), reverse=True):
            sheet_id = self._ensure_tab(ym, existing)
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
            self._write_tab_rows(ym, sheet_id, rows)

        # 2. Merge any older YYYY-MM tabs already in the Sheet (preserves history on stateless cloud runners)
        all_by_month: dict[str, list[Transaction]] = dict(by_month)
        ym_pattern = re.compile(r"^\d{4}-\d{2}$")
        for tab_name in existing:
            if ym_pattern.match(tab_name) and tab_name not in all_by_month:
                all_by_month[tab_name] = self._read_month_tab(tab_name)

        # 3. Rebuild Monthly Summary tab (Category pivot + Bank pivot for card recommendation)
        summary_id = self._ensure_tab(SUMMARY_TAB, existing)
        summary_rows = self._build_summary_rows(all_by_month)
        self._write_tab_rows(SUMMARY_TAB, summary_id, summary_rows)

        return f"https://docs.google.com/spreadsheets/d/{self.spreadsheet_id}/edit"

    def _read_month_tab(self, tab_name: str) -> list[Transaction]:
        """Read historical transactions from an existing YYYY-MM tab so Monthly Summary stays complete."""
        resp = (
            self.service.spreadsheets()
            .values()
            .get(spreadsheetId=self.spreadsheet_id, range=f"'{tab_name}'!A2:L")
            .execute()
        )
        txs: list[Transaction] = []
        for row in resp.get("values", []):
            if len(row) < 8:
                continue
            try:
                tx_date = date.fromisoformat(str(row[0]))
                bank = str(row[1])
                card_last4 = str(row[2])
                merchant_clean = str(row[3])
                merchant_raw = str(row[4])
                mcc = str(row[5])
                category = str(row[6])
                signed_amt = float(str(row[7]).replace(",", ""))
                tx_type = str(row[8]) if len(row) > 8 else ("CREDIT" if signed_amt < 0 else "DEBIT")
                txs.append(
                    Transaction(
                        tx_date=tx_date,
                        bank=bank,
                        card_last4=card_last4,
                        merchant_raw=merchant_raw,
                        merchant_clean=merchant_clean,
                        amount=abs(signed_amt),
                        tx_type=tx_type,
                        mcc=mcc,
                        category=category,
                    )
                )
            except Exception:
                continue
        return txs

    @staticmethod
    def _build_summary_rows(by_month: dict[str, list[Transaction]]) -> list[list[Any]]:
        months = sorted(by_month.keys())
        all_categories = sorted({tx.category for txs in by_month.values() for tx in txs})
        all_banks = sorted({tx.bank for txs in by_month.values() for tx in txs})

        # Net spend = DEBIT - CREDIT
        cat_totals: dict[tuple[str, str], float] = defaultdict(float)
        bank_totals: dict[tuple[str, str], float] = defaultdict(float)
        for ym, txs in by_month.items():
            for tx in txs:
                delta = tx.amount if tx.tx_type == "DEBIT" else -tx.amount
                cat_totals[(ym, tx.category)] += delta
                bank_totals[(ym, tx.bank)] += delta

        rows: list[list[Any]] = []
        rows.append(["Category Spend (INR)", *months, "Total", "Monthly Avg"])
        for cat in all_categories:
            vals = [round(cat_totals[(ym, cat)], 2) for ym in months]
            total = round(sum(vals), 2)
            avg = round(total / max(len(months), 1), 2)
            rows.append([cat, *vals, total, avg])

        # Grand total row for categories
        month_totals = [round(sum(cat_totals[(ym, c)] for c in all_categories), 2) for ym in months]
        grand_total = round(sum(month_totals), 2)
        grand_avg = round(grand_total / max(len(months), 1), 2)
        rows.append(["TOTAL SPEND", *month_totals, grand_total, grand_avg])

        rows.append([])
        rows.append(["Bank / Issuer Spend (INR)", *months, "Total", "Monthly Avg"])
        for bank in all_banks:
            vals = [round(bank_totals[(ym, bank)], 2) for ym in months]
            total = round(sum(vals), 2)
            avg = round(total / max(len(months), 1), 2)
            rows.append([bank, *vals, total, avg])

        return rows
