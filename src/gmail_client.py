from __future__ import annotations

import base64
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from src.config_loader import EmailAccountConfig
from src.models import EmailAttachment, EmailMessage

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"


def get_scopes_for_account(account: EmailAccountConfig) -> list[str]:
    scopes = [GMAIL_READONLY_SCOPE]
    if account.sheets_owner:
        scopes.append(SHEETS_SCOPE)
    return scopes


def get_credentials(
    account: EmailAccountConfig,
    credentials_file: Path,
    interactive: bool = False,
) -> Credentials:
    """Load, refresh, or interactively authorize OAuth 2.0 credentials for an account."""
    scopes = get_scopes_for_account(account)
    creds: Credentials | None = None

    if account.token_file.exists():
        creds = Credentials.from_authorized_user_file(str(account.token_file), scopes)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        account.token_file.parent.mkdir(parents=True, exist_ok=True)
        account.token_file.write_text(creds.to_json(), encoding="utf-8")
        return creds

    if not interactive:
        raise RuntimeError(
            f"OAuth token missing or expired for {account.email} ({account.token_file}). "
            f"Run `python -m src.main auth` interactively once to authorize."
        )

    if not credentials_file.exists():
        raise FileNotFoundError(
            f"Google OAuth client file not found: {credentials_file}\n"
            f"Download Desktop App OAuth credentials from Google Cloud Console and save it there."
        )

    print(f"\n>>> Authorizing Google account: {account.name} ({account.email})")
    print(f">>> Please sign in as {account.email} in the browser window that opens...")
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_file), scopes)
    creds = flow.run_local_server(port=0, login_hint=account.email)
    account.token_file.parent.mkdir(parents=True, exist_ok=True)
    account.token_file.write_text(creds.to_json(), encoding="utf-8")
    account.token_file.chmod(0o600)
    print(f">>> Saved token for {account.email} -> {account.token_file}")
    return creds


class GmailAccountClient:
    def __init__(self, account: EmailAccountConfig, credentials: Credentials) -> None:
        self.account = account
        self.service = build("gmail", "v1", credentials=credentials, cache_discovery=False)

    def search_message_ids(self, query: str, max_results: int = 200) -> list[str]:
        ids: list[str] = []
        page_token: str | None = None

        while len(ids) < max_results:
            resp = (
                self.service.users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    maxResults=min(100, max_results - len(ids)),
                    pageToken=page_token,
                )
                .execute()
            )
            for item in resp.get("messages", []):
                ids.append(item["id"])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return ids

    def fetch_message(self, message_id: str, query_type: str) -> EmailMessage:
        msg = (
            self.service.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )
        payload = msg.get("payload", {})
        headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}

        sender = headers.get("from", "")
        subject = headers.get("subject", "")
        date_hdr = headers.get("date", "")
        try:
            received_at = parsedate_to_datetime(date_hdr)
            if received_at.tzinfo is None:
                received_at = received_at.replace(tzinfo=timezone.utc)
        except Exception:
            internal_ms = int(msg.get("internalDate", "0"))
            received_at = datetime.fromtimestamp(internal_ms / 1000.0, tz=timezone.utc)

        plain_parts: list[str] = []
        html_parts: list[str] = []
        attachments: list[EmailAttachment] = []

        self._walk_parts(message_id, payload, plain_parts, html_parts, attachments)

        if plain_parts:
            body_text = "\n".join(plain_parts)
        elif html_parts:
            soup = BeautifulSoup("\n".join(html_parts), "html.parser")
            for tag in soup(["script", "style"]):
                tag.decompose()
            body_text = soup.get_text(separator="\n", strip=True)
        else:
            body_text = msg.get("snippet", "")

        return EmailMessage(
            message_id=message_id,
            account_name=self.account.name,
            account_email=self.account.email,
            sender=sender,
            subject=subject,
            received_at=received_at,
            body_text=body_text,
            attachments=attachments,
            query_type=query_type,
        )

    def _walk_parts(
        self,
        message_id: str,
        part: dict[str, Any],
        plain_parts: list[str],
        html_parts: list[str],
        attachments: list[EmailAttachment],
    ) -> None:
        mime_type = part.get("mimeType", "")
        filename = part.get("filename", "") or ""
        body = part.get("body", {})

        if filename and (filename.lower().endswith(".pdf") or mime_type == "application/pdf"):
            att_id = body.get("attachmentId")
            raw_data = body.get("data")
            if att_id:
                att = (
                    self.service.users()
                    .messages()
                    .attachments()
                    .get(userId="me", messageId=message_id, id=att_id)
                    .execute()
                )
                raw_data = att.get("data")
            if raw_data:
                attachments.append(
                    EmailAttachment(
                        filename=filename,
                        mime_type=mime_type or "application/pdf",
                        data=base64.urlsafe_b64decode(raw_data),
                    )
                )
        elif mime_type == "text/plain" and body.get("data"):
            plain_parts.append(self._decode_b64(body["data"]))
        elif mime_type == "text/html" and body.get("data"):
            html_parts.append(self._decode_b64(body["data"]))

        for sub in part.get("parts", []) or []:
            self._walk_parts(message_id, sub, plain_parts, html_parts, attachments)

    @staticmethod
    def _decode_b64(data: str) -> str:
        return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
