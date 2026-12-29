#!/usr/bin/env python3
"""CardLens PII & Secret Leak Guard.

Scans staged (or all non-ignored) repository files to prevent accidental commits of:
  - PDF statements, SQLite databases, CSV exports, or secret files
  - API keys / OAuth secrets (Gemini AIza..., OpenAI sk-..., GitHub ghp_..., private keys)
  - Personal identifiers dynamically loaded from your local gitignored secrets/config.yaml
    (emails, full name, PAN, PDF passwords, phone numbers, real card last-4s)
  - Hardcoded personal paths (/Users/<name>/...) or real non-example email addresses

Usage:
  python scripts/check_pii.py            # Scan all git-tracked + untracked non-ignored files
  python scripts/check_pii.py --staged   # Scan only git-staged files (ideal for pre-commit hook)
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_EXTENSIONS = {".pdf", ".db", ".sqlite", ".sqlite3", ".pem", ".key", ".csv", ".xlsx"}
FORBIDDEN_PATH_PARTS = ("card_statement/", "bank_statement/", "credit_reports/", "data/")
ALLOWED_SECRET_FILES = {"secrets/config.example.yaml"}

# Built-in secret / PII patterns
SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Google/Gemini API Key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("OpenAI/Anthropic Key", re.compile(r"\bsk-[A-Za-z0-9\-_]{20,}\b")),
    ("GitHub Token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("Google OAuth Client Secret", re.compile(r"\bGOCSPX-[A-Za-z0-9\-_]{15,}\b")),
    ("Private Key Header", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("16-digit Unmasked Card Number", re.compile(r"\b(?:4\d{3}|5[1-5]\d{2}|6[05]\d{2}|3[47]\d{2})[- ]?\d{4}[- ]?\d{4}[- ]?\d{3,4}\b")),
    ("Local Home Directory Path", re.compile(r"/Users/[a-zA-Z0-9._-]+/|/home/[a-zA-Z0-9._-]+/")),
]

# Allowed synthetic/example email domains in docs, tests & configs
ALLOWED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "bank.com",
    "yourbank.com",
    "gmail.com",  # checked below: only placeholder usernames allowed
    "axis.bank.in",
    "axisbank.com",
    "hdfc.bank.in",
    "hdfcbank.com",
    "hdfcbank.net",
    "icicibank.com",
    "sbicard.com",
    "idfcfirstbank.com",
    "indusind.com",
    "hsbc.co.in",
    "yesbank.in",
    "pnb.co.in",
}
ALLOWED_PLACEHOLDER_EMAILS = {
    "you@gmail.com",
    "user@gmail.com",
    "your.email@gmail.com",
    "alice@gmail.com",
    "rahul@gmail.com",
    "priya@gmail.com",
}
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def _load_local_private_terms() -> list[tuple[str, str]]:
    """Dynamically extract private tokens from gitignored secrets/config.yaml so they never leak."""
    terms: list[tuple[str, str]] = []
    cfg_path = PROJECT_ROOT / "secrets" / "config.yaml"
    if not cfg_path.exists():
        return terms
    try:
        import yaml

        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return terms

    for item in raw.get("email_accounts") or []:
        if isinstance(item, dict) and item.get("email"):
            terms.append(("Personal email from secrets/config.yaml", str(item["email"]).strip()))
    for item in raw.get("plugin_accounts") or []:
        if item:
            terms.append(("Plugin email from secrets/config.yaml", str(item).strip()))

    prof = raw.get("pdf_profile") or {}
    for field_name in ("first_name", "last_name", "pan", "dob"):
        val = str(prof.get(field_name) or "").strip()
        if len(val) >= 4:
            terms.append((f"Profile {field_name}", val))

    # Manual PDF passwords & card last 4s
    for bank_pwds in (raw.get("pdf_passwords") or {}).values():
        items = bank_pwds if isinstance(bank_pwds, list) else [bank_pwds]
        for pwd in items:
            s = str(pwd or "").strip()
            if len(s) >= 6:
                terms.append(("Configured PDF password", s))

    # Gemini / AI keys
    for sec in ("gemini", "ai_chat"):
        key = str((raw.get(sec) or {}).get("api_key") or "").strip()
        if len(key) >= 10:
            terms.append((f"{sec}.api_key", key))

    sheet_id = str((raw.get("google_sheets") or {}).get("spreadsheet_id") or "").strip()
    if len(sheet_id) >= 15:
        terms.append(("Personal Google Spreadsheet ID", sheet_id))

    return terms


def _get_files(staged_only: bool) -> list[Path]:
    git_dir = PROJECT_ROOT / ".git"
    if git_dir.exists():
        if staged_only:
            cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"]
        else:
            cmd = ["git", "ls-files", "--cached", "--others", "--exclude-standard"]
        res = subprocess.run(cmd, cwd=PROJECT_ROOT, capture_output=True, text=True, check=True)
        return [PROJECT_ROOT / line.strip() for line in res.stdout.splitlines() if line.strip()]

    # Fallback before `git init`: walk directory respecting basic ignores
    skip_dirs = {".venv", "venv", ".git", "__pycache__", ".pytest_cache", "data", "card_statement", "bank_statement", "logs", "scratch"}
    out: list[Path] = []
    for p in PROJECT_ROOT.rglob("*"):
        if p.is_dir():
            continue
        rel = p.relative_to(PROJECT_ROOT).as_posix()
        if any(part in skip_dirs for part in p.relative_to(PROJECT_ROOT).parts):
            continue
        if rel.startswith("secrets/") and rel not in ALLOWED_SECRET_FILES:
            continue
        if p.name == ".DS_Store":
            continue
        out.append(p)
    return sorted(out)


def scan(staged_only: bool = False) -> list[str]:
    findings: list[str] = []
    private_terms = _load_local_private_terms()
    files = _get_files(staged_only)

    for path in files:
        if not path.exists() or path.is_dir():
            continue
        rel = path.relative_to(PROJECT_ROOT).as_posix()

        # 1. Forbidden files / folders
        if rel.startswith("secrets/") and rel not in ALLOWED_SECRET_FILES:
            findings.append(f"[FORBIDDEN SECRET FILE] {rel}")
            continue
        if any(rel.startswith(prefix) for prefix in FORBIDDEN_PATH_PARTS):
            findings.append(f"[FORBIDDEN DATA PATH] {rel}")
            continue
        if path.suffix.lower() in FORBIDDEN_EXTENSIONS:
            findings.append(f"[FORBIDDEN EXTENSION {path.suffix}] {rel}")
            continue

        # 2. Text content scan
        try:
            text = path.read_text(encoding="utf-8", errors="strict")
        except (UnicodeDecodeError, OSError):
            continue

        for lineno, line in enumerate(text.splitlines(), 1):
            # Secret regexes
            for label, rx in SECRET_PATTERNS:
                if rx.search(line):
                    # Allow explicit GOCSPX placeholder in index.html
                    if label == "Google OAuth Client Secret" and "GOCSPX-..." in line:
                        continue
                    findings.append(f"[{label}] {rel}:{lineno}")

            # Non-placeholder email check
            for email in EMAIL_RE.findall(line):
                el = email.lower()
                domain = el.split("@", 1)[1]
                if el in ALLOWED_PLACEHOLDER_EMAILS:
                    continue
                if domain in ALLOWED_EMAIL_DOMAINS and domain != "gmail.com":
                    continue
                if domain.endswith(".example.com") or el.startswith(("noreply@", "no-reply@", "alerts@", "support@", "statements@", "customerservice")):
                    continue
                findings.append(f"[UNEXPECTED EMAIL] {rel}:{lineno} ({el[:3]}***@{domain})")

            # Private local terms check (case-insensitive)
            low_line = line.lower()
            for label, term in private_terms:
                if term.lower() in low_line:
                    findings.append(f"[LOCAL PRIVATE DATA: {label}] {rel}:{lineno}")

    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan CardLens repository for accidental PII or secret leaks.")
    parser.add_argument("--staged", action="store_true", help="Scan only git-staged files (for pre-commit hook).")
    args = parser.parse_args()

    findings = scan(staged_only=args.staged)
    if findings:
        print("PII / SECRET LEAK CHECK FAILED:")
        for item in findings:
            print(f"  - {item}")
        print(f"\nFound {len(findings)} issue(s). Fix or .gitignore them before committing.")
        return 1

    print("PII / Secret check PASSED: 0 leaks detected across scanned files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
