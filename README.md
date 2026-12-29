<p align="center">
  <img src="docs/logo.png" alt="CardLens Logo" width="110" />
</p>

<h1 align="center">CardLens</h1>

<p align="center">
  <strong>Privacy-First Indian Credit Card Spend Analyzer, Reward Auditor &amp; Built-In AI Advisor</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/FastAPI-Local%20Web%20App-009688?logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/Privacy-100%25%20Local%20SQLite-16A34A" alt="100% Local SQLite" />
  <img src="https://img.shields.io/badge/AI%20Advisor-Gemini%20%7C%20Ollama%20%7C%20OpenAI-6366F1" alt="AI Advisor" />
  <img src="https://img.shields.io/badge/License-MIT-0EA5E9" alt="MIT License" />
</p>

**CardLens** is a 100% local, self-hosted Indian credit card analytics dashboard, reward-shortfall auditor, credit bureau tracker, and **built-in AI Credit Card Advisor**.

It decrypts password-protected monthly statement PDFs locally in memory, maps every transaction to an inferred **4-digit MCC + reward category**, reconciles alerts against final statements (no double-counting), audits whether banks credited your full points/cashback, recommends the optimal Indian credit card stack for your real spend, and lets you **chat with a built-in AI advisor directly inside the web app**.

<p align="center">
  <img src="docs/demo.gif" alt="CardLens Demo — Dashboard, Card Journey, Spend Insights, Best Cards Optimizer, AI Advisor, and PDF/Gmail Import" width="100%" />
</p>
<p align="center"><em>Recorded using built-in synthetic Demo Mode data — Dark &amp; Light Mode · Dashboard → Spend Insights Heatmap → Dynamic AI Best Cards → Global Ask AI (⌘K) Drawer → Card Journey → PDF &amp; Gmail Import.</em></p>

---

## Features

| Tab / Module | What It Does |
|---|---|
| **📊 Dashboard** | Monthly spend trends, category breakdown, card share, UPI QR vs card split, top merchants, plain-English insights |
| **🧭 Card Journey** | Multi-year growth, stacked category history, and card lifecycle timeline |
| **🔥 Spend Insights** | Card × Category heatmap (spots reward leaks), ticket-size barbell, and day-of-week rhythm |
| **🧾 Transactions** | Searchable, filterable ledger of every parsed debit & refund with 1-click CSV export |
| **💎 Reward Points** | Tracks unredeemed points & INR valuation parsed straight from statement PDFs |
| **🛡️ Reward Audit** | Verifies bank reward credits against policy rules (`config/card_policies.yaml`), flags shortfalls, and drafts claim emails |
| **📈 Credit Score** | Parses CIBIL, Experian, CRIF High Mark & Equifax PDFs locally into a **5-Factor Scorecard** (DPD payment history, shared-limit deduplicated utilization, overall vs. active credit age, **Secured vs. Unsecured credit mix**, and cross-bureau deduplicated hard enquiries) |
| **🎯 Best Cards For You** | **Dynamic LLM-powered** Indian card recommender grounded in your **Last 12 Months (annualized)** spend (Gemini + optional live web search, Ollama, or OpenAI) with Keep/Upgrade/Close verdicts & instant formula baseline |
| **✨ Ask AI Drawer (`⌘K`)** | Global slide-over AI Advisor available on **every tab** with context-aware prompts, **live dynamic model discovery**, **Google Gemini** (`store=False`), **100% offline Ollama**, **OpenAI/OpenRouter**, or **Zero-Key Prompt Copy** |
| **📧 Connect & Import** | Drag-and-drop encrypted PDF upload (works instantly) + optional 1-click Gmail OAuth 2.0 sync + missing statement coverage checker |

**Highlights:** Built-in **Dark & Light Mode** (auto-matches system theme), **clean per-tab URLs** (`/credit-score`, `/best-cards`, `/reward-audit`, etc. — reload & Back/Forward safe), and **1-click Synthetic Demo Mode**.

**Supported Indian Issuers:** HDFC Bank, ICICI Bank, Axis Bank, SBI Card, HSBC India, IDFC FIRST Bank, IndusInd Bank, PNB, Yes Bank, Kotak, OneCard, Amex India *(plus Gemini fallback extraction for unfamiliar layouts)*.

---

## Quick Start (Standalone Local Setup)

CardLens is completely self-contained and runs anywhere with **Python 3.11+** or **Docker** (macOS, Linux, Windows).

### Option 1: Zero-Command Setup with Any AI Coding Agent (Claude Code, Gemini CLI, Codex, Cursor, etc.)

If you use an AI coding assistant with terminal access (**Claude Code**, **Gemini CLI**, **OpenAI Codex**, **Cursor**, **Windsurf**, etc.), just paste this prompt — you don't need to run a single command manually:

```text
Clone https://github.com/ashtoshg/cardlens.git into a local folder named
"cardlens", create a Python 3.11+ virtual environment (.venv), install
requirements.txt, run pytest to verify the setup, and start the CardLens
web dashboard at http://127.0.0.1:8000.

Never commit any PDFs, databases, or secrets.

Once running, give me the local URL and guide me to try Demo Mode, upload
my first statement PDF, or configure my AI Advisor API key.
```

> **Note:** Regular browser-only chats (**ChatGPT web, Claude.ai web, Gemini web**) don't have access to your computer's terminal to run local commands — if you only use browser chat, follow **Option 2** or **Option 3** below (it takes ~60 seconds), and you can still use **📋 Copy Prompt** inside the **✨ Ask AI** drawer to analyze your anonymized spend in any browser chat!

### Option 2: Local Python (Fastest Manual Setup — 60 seconds)

**macOS / Linux (1-command launcher):**
```bash
git clone https://github.com/ashtoshg/cardlens.git cardlens
cd cardlens
chmod +x start.sh
./start.sh
```

**Or manually (macOS / Linux / Windows):**
```bash
git clone https://github.com/ashtoshg/cardlens.git cardlens
cd cardlens

# Create virtual environment (requires Python 3.11+; on macOS use python3.12 if python3 is 3.9)
python3.12 -m venv .venv   # or: python3 -m venv .venv (if >= 3.11)
# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
# .venv\Scripts\Activate.ps1

# Install dependencies
pip install -r requirements.txt

# Launch CardLens
uvicorn web.app:app --host 127.0.0.1 --port 8000
```

Open **[http://127.0.0.1:8000](http://127.0.0.1:8000)** in your browser!

### Option 3: Docker (Zero Python Setup)

```bash
git clone https://github.com/ashtoshg/cardlens.git cardlens
cd cardlens
docker compose up --build
```
Open **[http://127.0.0.1:8000](http://127.0.0.1:8000)**. Your SQLite DB (`data/`), local config (`secrets/`), and PDFs stay mounted only on your local machine.

---

## Using CardLens Immediately (3 Ways to Load Data)

1. **Try Instant Demo Mode (Zero setup):** On first open, click **🚀 Try Instant Demo Data** to load 12 months of realistic synthetic Indian credit card spend and explore every chart, recommender, and AI chat immediately. Click **Clear Demo Data** anytime before loading your own statements.
2. **Drag-and-Drop PDF Upload (Zero OAuth setup):** Go to **Connect & Import → Upload Statement PDFs**, drop your monthly credit card PDFs, enter either your exact password or Name + DOB + Card Last 4 (auto-tries standard Indian bank password patterns), and click **Decrypt, Parse & Import PDFs**.
3. **Optional 1-Click Gmail Auto-Sync (Gmail & Google Workspace only — via Google Cloud OAuth 2.0):**
   > **Using Outlook, Yahoo, iCloud, Zoho, Proton, or another email provider?** Built-in OAuth auto-sync uses the Gmail API and supports Gmail / Google Workspace only. Use **Drag-and-Drop PDF Upload** above (works with *any* provider immediately) or see **[docs/OTHER_EMAIL_PROVIDERS.md](docs/OTHER_EMAIL_PROVIDERS.md)** for Outlook/Yahoo/iCloud/Zoho setup, auto-forwarding, and bulk local import instructions.

   - Go to [Google Cloud Console](https://console.cloud.google.com/) → create a project → enable **Gmail API** (and optionally **Google Sheets API**).
   - Under *OAuth consent screen*, pick **External** and add your own Gmail address under **Test users**.
   - Under *Credentials → Create Credentials → OAuth client ID → Web application*, add authorized redirect URI:
     ```
     http://127.0.0.1:8000/api/gmail/callback
     ```
   - Paste your Client ID & Client Secret (or upload `credentials.json`) directly in **Connect & Import → Configure 1-Click Google OAuth Sign-In**, then click **Connect Another Gmail (OAuth)**.

---

## Setting Up the Built-In AI Advisor

Click **✨ Ask AI** (`⌘K` / `Ctrl+K`) in the top header bar — or **⚙️ AI Model & Key** inside **Best Cards For You** — and pick whichever option fits your privacy & budget preference:

### Option A: Google Gemini API (Recommended — Free Tier Available)
1. Get a free API key from [Google AI Studio](https://aistudio.google.com/apikey).
2. Paste it inside CardLens (**✨ Ask AI → ⚙️ Model & Key → Save Locally**), **or** set an environment variable before launching:
   ```bash
   export GEMINI_API_KEY="your-key-here"
   ./start.sh
   ```
3. Click **↻** next to the Model dropdown to **dynamically fetch all live Gemini models** available to your API key (or choose `Custom model ID...`). CardLens uses the official `google-genai` Interactions API with **`store=False`** so your anonymized financial summary is not retained server-side.

### Option B: 100% Offline Local AI via Ollama (Zero Cloud Calls)
1. Install [Ollama](https://ollama.com/) and pull a local model:
   ```bash
   ollama pull llama3.2   # or: ollama pull qwen2.5:7b
   ollama serve
   ```
2. In CardLens (**✨ Ask AI → ⚙️ Model & Key**), pick **Ollama (100% Offline Local)**, keep `http://localhost:11434/v1`, click **↻** to auto-detect your locally pulled models, and click **Save Locally**. No API key needed — zero bytes ever leave your computer.

### Option C: OpenAI / OpenRouter / Groq (Any OpenAI-Compatible API)
In **✨ Ask AI → ⚙️ Model & Key**, choose **OpenAI / OpenRouter / Groq**, set the base URL (e.g. `https://api.openai.com/v1` or `https://openrouter.ai/api/v1`), paste your API key (or set `OPENAI_API_KEY`), click **↻** to load live models, and click **Save Locally**.

### Option D: Zero API Key Mode
Click **📋 Copy Prompt** inside the **✨ Ask AI** drawer to copy a clean, PII-stripped spend summary and paste it straight into ChatGPT, Gemini, or Claude in your browser.

---

## Privacy & Leak-Prevention Architecture

CardLens is built to keep personal financial data **strictly off GitHub**:

- **Hardened `.gitignore`:** Blocks `secrets/*` (except `secrets/config.example.yaml`), `data/` (SQLite DB, bureau PDFs, personal banking profile), `card_statement/`, `bank_statement/`, `*.pdf`, `*.db`, `*.csv`, `.env*`, and OAuth tokens.
- **PII-Stripped AI Context:** The AI Advisor only sends aggregated spend totals, category shares, card names, and audit counts — **never** full card numbers, PAN, emails, phone numbers, addresses, or raw statement PDFs (plus regex redaction as defense-in-depth).
- **Automated Pre-Commit PII Guard (`scripts/check_pii.py`):** Scans staged/tracked files for PDFs, DBs, API keys, OAuth secrets, unmasked card numbers, local paths, non-placeholder emails, and dynamically checks against your own local `secrets/config.yaml` values!
  ```bash
  # Run manually anytime before pushing:
  python scripts/check_pii.py

  # Install as an automatic git pre-commit hook:
  ln -sf ../../scripts/check_pii.py .git/hooks/pre-commit
  ```

---

## Optional: CLI Batch Sync & Automated Schedules

If you also want automated daily Gmail → SQLite → Google Sheets syncing:

1. Copy the template config and restrict permissions:
   ```bash
   cp secrets/config.example.yaml secrets/config.yaml
   chmod 600 secrets/config.yaml
   ```
2. Optional: copy `config/banking_profile.example.yaml` → `data/banking_profile.yaml` for salary/reward preferences.
3. Authorize Gmail & Sheets (Desktop OAuth JSON at `secrets/credentials.json`):
   ```bash
   .venv/bin/python -m src.main auth
   .venv/bin/python -m src.main sync --days 30 --dry-run
   .venv/bin/python -m src.main sync --days 90
   ```
4. Export CSV anytime:
   ```bash
   .venv/bin/python -m src.main export-csv
   ```
5. **Automate daily runs** via:
   - **GitHub Actions** (`.github/workflows/daily_sync.yml`, upload secrets using `./scripts/export_cloud_secrets.sh`)
   - **Google Cloud Run Jobs** (override Docker CMD with `python -m src.main sync`)
   - **Local macOS `launchd`** (`./scripts/install_schedule.sh 9 0` / `./scripts/uninstall_schedule.sh`)

---

## Project Structure

```text
├── config/
│   ├── banks.yaml                    # Indian bank domains & Gmail search queries
│   ├── card_policies.yaml            # Reward rates, caps & exclusions for Reward Audit
│   ├── merchant_rules.yaml           # Indian merchant -> 4-digit MCC + category rules
│   └── banking_profile.example.yaml  # Optional personal profile template
├── docs/
│   ├── logo.png                      # CardLens brand logo (transparent PNG)
│   ├── demo.gif                      # Demo walkthrough (synthetic data only)
│   └── OTHER_EMAIL_PROVIDERS.md      # Guide for Outlook, Yahoo, iCloud, Zoho, Proton & IMAP users
├── CONTRIBUTING.md                   # Contributor guide & zero-PII PR rules
├── secrets/
│   └── config.example.yaml           # Safe config template (real secrets/config.yaml is gitignored)
├── src/                              # PDF decryption, bank/statement/alert parsers & SQLite sync
├── web/                              # FastAPI backend (app, ai_chat, credit_bureau, recommender, audit)
│   └── static/                       # Zero-build Vanilla HTML/CSS/JS frontend (Dark/Light + Chart.js)
├── scripts/
│   ├── check_pii.py                  # Automated PII & secret leak scanner
│   ├── export_cloud_secrets.sh       # Helper for GitHub Actions secrets
│   └── install_schedule.sh           # Optional macOS launchd scheduler
├── tests/                            # Unit & integration tests (pytest)
├── start.sh                          # 1-command local launcher (macOS / Linux)
├── Dockerfile & docker-compose.yml   # Standalone container deployment
└── requirements.txt                  # Python dependencies
```

---

## Development, Testing & Contributing

```bash
# Run full test suite
.venv/bin/pytest -v

# Run PII & secret leak check
.venv/bin/python scripts/check_pii.py
```

Contributions are welcome! See **[CONTRIBUTING.md](CONTRIBUTING.md)** for local setup, zero-PII PR rules, and adding new bank parsers, card reward policies, MCC rules, or IMAP support.
