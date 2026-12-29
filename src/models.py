from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional


@dataclass
class EmailAttachment:
    filename: str
    mime_type: str
    data: bytes


@dataclass
class EmailMessage:
    message_id: str
    account_name: str
    account_email: str
    sender: str
    subject: str
    received_at: datetime
    body_text: str
    attachments: list[EmailAttachment] = field(default_factory=list)
    query_type: str = "alert"  # "statement" or "alert"


@dataclass
class Transaction:
    tx_date: date
    bank: str
    card_last4: str
    merchant_raw: str
    merchant_clean: str
    amount: float
    currency: str = "INR"
    tx_type: str = "DEBIT"  # "DEBIT" or "CREDIT" (refund/reversal)
    mcc: str = "5999"
    category: str = "Other"
    category_source: str = "default"  # "rule", "gemini", "cache", "default"
    source_type: str = "alert"  # "statement" or "alert"
    source_message_id: str = ""
    account_email: str = ""
    status: str = "ACTIVE"  # "ACTIVE" or "SUPERSEDED" (when statement reconciles alert)
    notes: str = ""

    @property
    def year_month(self) -> str:
        return self.tx_date.strftime("%Y-%m")


@dataclass
class CategorizationResult:
    mcc: str
    category: str
    merchant_clean: str
    source: str  # "rule", "cache", "gemini", "default"
    confidence: float = 1.0
