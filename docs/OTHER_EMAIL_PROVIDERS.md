# Using CardLens with Non-Gmail Email Providers

CardLens's built-in **1-click OAuth Auto-Sync** uses the **Gmail REST API**, so it works specifically with **Gmail** (`@gmail.com`) and **Google Workspace** accounts (including custom-domain work/alumni emails hosted on Google Workspace).

If your bank statements go to **Outlook / Hotmail / Live, Yahoo Mail, Apple iCloud Mail, Zoho Mail, Proton Mail, Rediffmail**, or a corporate/custom IMAP inbox, you can still use every CardLens feature with zero friction using any of the options below.

---

## Option 1: Drag-and-Drop PDF Upload (Fastest — Zero Setup)

Works with **any** email provider and takes under 2 minutes:

1. Search your inbox for credit card statement attachments using your provider's search bar:
   * **Outlook / Hotmail / Live:** `hasattachments:yes ("credit card statement" OR "e-statement" OR "card statement")`
   * **Yahoo Mail:** `has:attachment ("credit card statement" OR "e-statement")`
   * **Apple iCloud Mail / Apple Mail:** Search `"credit card statement"` and filter by *Attachments*
   * **Zoho Mail:** `has:attachment "credit card statement"`
   * **Proton Mail:** Search `"statement"` with *Has attachment* enabled
2. Download the PDF attachments to a folder on your computer.
3. Open CardLens (`http://127.0.0.1:8000`) → **Connect & Import** → **2. Upload Statement PDFs**.
4. Drag-and-drop all PDFs at once (leave Bank on **Auto-Detect**), optionally fill in your **First Name**, **DOB**, and **Card Last 4** so CardLens auto-unlocks encrypted PDFs in memory, and click **Decrypt, Parse & Import PDFs**.

> **Tip:** You can also drop CIBIL, Experian, CRIF High Mark, and Equifax PDFs directly into the **Credit Score** tab — no email connection required!

---

## Option 2: Bulk Local Folder Import (Great for Multi-Year Backfills)

If you already organize statements locally (or export them via **Thunderbird** / **Apple Mail**):

1. Place your unlocked statement PDFs under `card_statement/<Bank_CardName>/` (e.g., `card_statement/HDFC_Regalia_Gold/2026-11.pdf`).
2. Run the offline local rebuild script:
   ```bash
   .venv/bin/python -m src.rebuild_from_local_pdfs --no-sheet
   ```
3. Refresh CardLens — all transactions, reward points, and reward audits populate immediately.

---

## Option 3: Auto-Forward Statements to a Dedicated Gmail Inbox (Automated Sync)

If you want hands-free automatic syncing even though your cards are registered with **Outlook, Yahoo, iCloud, or Zoho**:

1. Create a forwarding rule/filter in your primary email provider matching bank statement senders (e.g. `hdfc.bank.in`, `hdfcbank.net`, `icicibank.com`, `axis.bank.in`, `sbicard.com`, `hsbc.co.in`, `idfcfirstbank.com`, `indusind.com`) with subject containing `statement`.
2. Forward matching emails automatically to a personal Gmail address.
3. Connect that Gmail address once in CardLens (**Connect & Import → Connect Gmail**), and CardLens will sync new statements incrementally from then on.

---

## Roadmap: Native IMAP Support (Outlook / Yahoo / iCloud / Zoho)

Native IMAP sync (`imaplib` with app-specific passwords or Microsoft Graph OAuth for Outlook) is not built in yet because each provider uses different attachment/search quirks and app-password policies. If you'd like to add native IMAP support:
- Add an `imap_client.py` under `src/` yielding the same `EmailMessage` dataclass (`src/models.py`) used by `src/gmail_client.py`.
- All downstream decryption (`src/pdf_parser.py`), bank statement parsers (`src/statement_parser.py`), MCC categorization (`src/categorizer.py`), SQLite deduplication (`src/storage.py`), and the CardLens web dashboard will work automatically with zero changes!
