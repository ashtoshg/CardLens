from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
import yaml


PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class EmailAccountConfig:
    name: str
    email: str
    token_file: Path
    sheets_owner: bool = False


@dataclass
class AppConfig:
    credentials_file: Path
    email_accounts: list[EmailAccountConfig]
    spreadsheet_id: str
    spreadsheet_title: str
    pdf_profile: dict[str, Any]
    pdf_passwords: dict[str, list[str]]
    gemini_api_key: str
    gemini_model: str
    gemini_enabled: bool
    default_lookback_days: int
    save_pdfs: bool
    banks_config: dict[str, Any] = field(default_factory=dict)
    merchant_rules: dict[str, Any] = field(default_factory=dict)
    config_path: Path = field(default_factory=lambda: PROJECT_ROOT / "secrets" / "config.yaml")

    def get_passwords_for_bank(
        self, bank_key: str, extra_card_last4s: list[str] | None = None
    ) -> list[str]:
        """Return candidate PDF passwords: manual overrides first, then auto-generated from pdf_profile."""
        seen: set[str] = set()
        candidates: list[str] = []

        def _add(items: list[str]) -> None:
            for pwd in items:
                if pwd is None:
                    continue
                s = str(pwd).strip()
                if s and not s.startswith("YOUR_") and s not in seen:
                    seen.add(s)
                    candidates.append(s)

        _add(self.pdf_passwords.get(bank_key.lower(), []))
        _add(build_passwords_from_profile(self.pdf_profile, bank_key, extra_card_last4s))
        _add(self.pdf_passwords.get("fallback", []))
        return candidates

    def get_sheets_owner_account(self) -> EmailAccountConfig:
        for acct in self.email_accounts:
            if acct.sheets_owner:
                return acct
        return self.email_accounts[0]


def _resolve_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config(config_path: Path | None = None) -> AppConfig:
    cfg_path = config_path or (PROJECT_ROOT / "secrets" / "config.yaml")
    if not cfg_path.exists():
        raise FileNotFoundError(
            f"Missing confidential config file: {cfg_path}\n"
            f"Copy secrets/config.example.yaml -> secrets/config.yaml, fill in your details, "
            f"and run `chmod 600 secrets/config.yaml`."
        )

    raw = load_yaml(cfg_path)
    banks_config = load_yaml(PROJECT_ROOT / "config" / "banks.yaml")
    merchant_rules = load_yaml(PROJECT_ROOT / "config" / "merchant_rules.yaml")

    oauth_cfg = raw.get("google_oauth", {})
    credentials_file = _resolve_path(oauth_cfg.get("credentials_file", "secrets/credentials.json"))

    accounts: list[EmailAccountConfig] = []
    for item in raw.get("email_accounts", []):
        accounts.append(
            EmailAccountConfig(
                name=str(item["name"]).strip(),
                email=str(item["email"]).strip(),
                token_file=_resolve_path(item["token_file"]),
                sheets_owner=bool(item.get("sheets_owner", False)),
            )
        )
    if not accounts:
        raise ValueError("At least one entry is required under `email_accounts` in secrets/config.yaml")

    sheets_cfg = raw.get("google_sheets", {})
    gemini_cfg = raw.get("gemini", {})
    sync_cfg = raw.get("sync", {})

    raw_passwords = raw.get("pdf_passwords", {}) or {}
    pdf_passwords: dict[str, list[str]] = {}
    for bank_key, val in raw_passwords.items():
        if isinstance(val, list):
            pdf_passwords[bank_key.lower()] = [str(v) for v in val if v is not None]
        elif val is not None:
            pdf_passwords[bank_key.lower()] = [str(val)]

    return AppConfig(
        credentials_file=credentials_file,
        email_accounts=accounts,
        spreadsheet_id=str(sheets_cfg.get("spreadsheet_id", "") or "").strip(),
        spreadsheet_title=str(sheets_cfg.get("spreadsheet_title", "Credit Card Monthly Spend Tracker")).strip(),
        pdf_profile=raw.get("pdf_profile", {}) or {},
        pdf_passwords=pdf_passwords,
        gemini_api_key=str(gemini_cfg.get("api_key", "") or "").strip(),
        gemini_model=str(gemini_cfg.get("model", "gemini-3.5-flash-lite")).strip(),
        gemini_enabled=bool(gemini_cfg.get("enabled", True)),
        default_lookback_days=int(sync_cfg.get("default_lookback_days", 45)),
        save_pdfs=bool(sync_cfg.get("save_pdfs", False)),
        banks_config=banks_config,
        merchant_rules=merchant_rules,
        config_path=cfg_path,
    )


def build_passwords_from_profile(
    profile: dict[str, Any],
    bank_key: str = "unknown",
    extra_card_last4s: list[str] | None = None,
) -> list[str]:
    """Generate common Indian bank credit card PDF passwords from user's pdf_profile."""
    if not profile:
        return []

    import re
    from datetime import date as _date

    first = re.sub(r"[^A-Za-z]", "", str(profile.get("first_name") or ""))
    last = re.sub(r"[^A-Za-z]", "", str(profile.get("last_name") or ""))
    full = first + last
    pan = str(profile.get("pan") or "").strip()
    mobile = re.sub(r"\D", "", str(profile.get("mobile_last4") or ""))
    mob4 = mobile[-4:] if len(mobile) >= 4 else ""

    # Parse DOB (accepts YYYY-MM-DD or DD-MM-YYYY or DD/MM/YYYY)
    dd = mm = yy = yyyy = ""
    raw_dob = str(profile.get("dob") or "").strip()
    if raw_dob:
        m_iso = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", raw_dob)
        m_dmy = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$", raw_dob)
        if m_iso:
            yyyy, mm, dd = m_iso.group(1), m_iso.group(2).zfill(2), m_iso.group(3).zfill(2)
            yy = yyyy[2:]
        elif m_dmy:
            dd, mm, yyyy = m_dmy.group(1).zfill(2), m_dmy.group(2).zfill(2), m_dmy.group(3)
            yy = yyyy[2:]

    ddmm = dd + mm if (dd and mm) else ""
    ddmmyy = dd + mm + yy if (dd and mm and yy) else ""
    ddmmyyyy = dd + mm + yyyy if (dd and mm and yyyy) else ""

    name4_variants: list[str] = []
    for base in (first[:4], full[:4]):
        if base:
            for v in (base.upper(), base.lower(), base.capitalize()):
                if v not in name4_variants:
                    name4_variants.append(v)

    last4s: list[str] = []
    for raw_c in list(profile.get("card_last4_list") or []) + list(extra_card_last4s or []):
        digits = re.sub(r"\D", "", str(raw_c or ""))
        if len(digits) == 4 and digits not in last4s:
            last4s.append(digits)

    out: list[str] = []

    def add(p: str) -> None:
        if p and p not in out:
            out.append(p)

    # 1. Name4 + DDMM / DDMMYY / DDMMYYYY (HDFC, ICICI, Axis, Kotak, IndusInd, OneCard)
    for n4 in name4_variants:
        if ddmm:
            add(f"{n4}{ddmm}")
        if ddmmyy:
            add(f"{n4}{ddmmyy}")
        if ddmmyyyy:
            add(f"{n4}{ddmmyyyy}")
        for c4 in last4s:
            add(f"{n4}{c4}")
        if mob4:
            add(f"{n4}{mob4}")

    # 2. DOB + card last 4 (SBI Card: DDMMYYYY + last4; HSBC: DDMMYY + last4)
    for c4 in last4s:
        if ddmmyyyy:
            add(f"{ddmmyyyy}{c4}")
            add(f"{c4}{ddmmyyyy}")
        if ddmmyy:
            add(f"{ddmmyy}{c4}")
            add(f"{c4}{ddmmyy}")
        if ddmm:
            add(f"{ddmm}{c4}")
            add(f"{c4}{ddmm}")

    # 3. Pure DOB formats (IDFC FIRST: DDMM; Kotak/IndusInd/SBI fallbacks)
    if ddmm:
        add(ddmm)
    if ddmmyy:
        add(ddmmyy)
    if ddmmyyyy:
        add(ddmmyyyy)

    # 4. PAN & mobile fallbacks
    if pan:
        add(pan.upper())
        add(pan.lower())
    if mob4 and ddmm:
        add(f"{mob4}{ddmm}")
        add(f"{ddmm}{mob4}")

    return out


def save_spreadsheet_id(config_path: Path, spreadsheet_id: str) -> None:
    """Persist a newly created spreadsheet_id back into secrets/config.yaml."""
    raw = load_yaml(config_path)
    raw.setdefault("google_sheets", {})["spreadsheet_id"] = spreadsheet_id
    with config_path.open("w", encoding="utf-8") as f:
        yaml.safe_dump(raw, f, sort_keys=False)
