# Contributing to CardLens

Thank you for helping make **CardLens** a better, privacy-first credit card analyzer for Indian cardholders! Every contribution — from adding a single merchant MCC rule or updating a bank's latest reward devaluation to adding a new bank statement parser or IMAP support — is welcome.

---

## 1. Local Development Setup

```bash
git clone https://github.com/ashtoshg/cardlens.git cardlens
cd cardlens
python3.12 -m venv .venv          # requires Python 3.11+
source .venv/bin/activate         # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Install the automatic pre-commit PII guard so sensitive data can never be committed by accident:

```bash
cat > .git/hooks/pre-commit <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
PY=".venv/bin/python"
[[ -x "$PY" ]] || PY="python3"
exec "$PY" scripts/check_pii.py --staged
EOF
chmod +x .git/hooks/pre-commit
```

Run CardLens locally with **Demo Mode** (no personal PDFs or API keys needed):

```bash
uvicorn web.app:app --reload --port 8000
```

Open `http://127.0.0.1:8000` and click **🚀 Try Instant Demo Data** to populate 12 months of synthetic Indian credit card spend.

---

## 2. Strict Privacy & Zero-PII Policy

Because this project deals with financial statements, **privacy hygiene is mandatory on every PR**:

- **Never commit** real statement PDFs, credit bureau PDFs, SQLite databases (`*.db`), CSV exports, `secrets/config.yaml`, `data/banking_profile.yaml`, API keys, or OAuth tokens.
- **Never include real personal identifiers** in code, comments, tests, or screenshots — no real names, personal email addresses, phone numbers, PANs, addresses, employer names, or real card last-4 digits.
- **Always use synthetic test fixtures** (e.g., `Rahul Sharma`, `user@example.com`, `4321`, `ABCDE1234F`) in `tests/`.
- Run the automated leak checker before opening any PR:
  ```bash
  .venv/bin/python scripts/check_pii.py
  ```

---

## 3. High-Impact Ways to Contribute

### A. Add or Update Credit Card Reward Policies (`config/card_policies.yaml`)
Indian issuers frequently revise reward rates, monthly caps, exclusions, and devaluations.
1. Update or add the card rule in `config/card_policies.yaml` (base rate, accelerated tiers, caps, rounding mode, excluded MCCs/merchants, effective dates).
2. Add a unit test in `tests/test_web.py` verifying earn math, refunds, exclusions, and caps.

### B. Expand Merchant → MCC Rules (`config/merchant_rules.yaml`)
1. Add Indian merchant regexes/keywords mapped to ISO 18245 4-digit MCCs and CardLens categories.
2. Put more specific rules **above** generic ones (e.g., `swiggy instamart` → `5411` Groceries before generic `swiggy` → `5812` Dining).
3. Verify no existing rule regressions with `.venv/bin/pytest tests/test_pipeline.py`.

### C. Add a New Bank Statement or Alert Parser (`src/statement_parser.py`, `src/alert_parser.py`)
1. Add the issuer's domains & sender keywords to `config/banks.yaml`.
2. Add a deterministic regex parser in `src/statement_parser.py` (excluding bill payments, cashback credits, and summary totals).
3. Add a **fully anonymized synthetic snippet** test in `tests/test_pipeline.py` (never paste a raw personal statement!).

### D. Native IMAP Support for Non-Gmail Providers
Currently, 1-click OAuth sync supports Gmail & Google Workspace. Contributions adding `src/imap_client.py` (yielding the same `EmailMessage` model from `src/models.py`) for **Outlook, Yahoo, iCloud, and Zoho** will plug directly into the existing PDF decryption, categorization, and SQLite pipeline!

### E. Web Dashboard & AI Advisor (`web/`)
- Frontend uses zero-build Vanilla HTML/CSS/JS (`web/static/`) + Chart.js — please keep it lightweight with no heavy frontend build toolchains unless discussed first.
- Any AI Advisor enhancements (`web/ai_chat.py`) must preserve strict PII redaction (`sanitize_text_for_ai`) and stateless/non-retained defaults (`store=False` on Gemini, plus Ollama offline compatibility).

---

## 4. Pull Request Checklist

Before opening a PR, please verify:

- [ ] `.venv/bin/pytest -v` passes with 0 failures.
- [ ] `.venv/bin/python scripts/check_pii.py` reports **0 leaks**.
- [ ] New bank parsers / policy updates include synthetic unit tests.
- [ ] Any UI changes are tested in Demo Mode and work cleanly on desktop and mobile widths.
- [ ] PR description clearly summarizes what changed and why.
