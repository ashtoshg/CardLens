"""Privacy-first AI Credit Card Advisor for CardLens.

Works 100% standalone via three provider options (plus zero-key prompt export):
  1. Google Gemini API (`google-genai` SDK Interactions API, `store=False` for privacy)
  2. Local Ollama (`http://localhost:11434/v1` — 100% offline, zero data leaves machine)
  3. OpenAI-compatible API (OpenAI / OpenRouter / Groq / LiteLLM)
  4. Zero-key fallback: copy an anonymized spend summary prompt to paste anywhere
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

import requests
import yaml

from src.config_loader import PROJECT_ROOT

logger = logging.getLogger("cardlens_ai")

DEFAULT_PROVIDER = "gemini"
DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "ollama": "llama3.2",
    "openai": "gpt-4o-mini",
}
_GEMINI_FALLBACK_CHAIN: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-4-helium",
    "gemini-3.1-flash-lite",
)
PROVIDER_MODEL_OPTIONS: dict[str, list[dict[str, str]]] = {
    "gemini": [
        {"id": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash-Lite (Recommended — fast & Free-Tier friendly)"},
        {"id": "gemini-4-helium", "label": "Gemini 4 Helium (Balanced reasoning & Free-Tier friendly)"},
        {"id": "gemini-3.1-flash-lite", "label": "Gemini 3.1 Flash-Lite (Ultra-lightweight)"},
        {"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen (Fast & balanced)"},
        {"id": "gemini-4-neon", "label": "Gemini 4 Neon (Frontier intelligence — paid tier)"},
        {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon (Deep reasoning — paid tier)"},
    ],
    "ollama": [
        {"id": "llama3.2", "label": "Llama 3.2 (Local / Offline)"},
        {"id": "qwen2.5:7b", "label": "Qwen 2.5 7B (Local / Offline)"},
        {"id": "gemma3", "label": "Gemma 3 (Local / Offline)"},
        {"id": "deepseek-r1:8b", "label": "DeepSeek R1 8B (Local / Offline)"},
    ],
    "openai": [
        {"id": "gpt-4o-mini", "label": "GPT-4o Mini"},
        {"id": "gpt-4o", "label": "GPT-4o"},
        {"id": "claude-sonnet-4", "label": "Claude Sonnet 4 (via OpenRouter)"},
    ],
}

SYSTEM_PROMPT_TEMPLATE = """You are CardLens AI Advisor, an expert Indian credit card, personal finance, and rewards optimization specialist.

You are answering the user's questions using ONLY the anonymized spending, rewards, and credit summary provided below from their local CardLens database.

Strict guidelines:
1. Be concrete and quantitative — cite exact INR figures, percentages, card names, and monthly/annual caps from the user's data.
2. Focus on actionable advice for Indian credit cards (HDFC, ICICI, Axis, SBI Card, HSBC, IDFC FIRST, IndusInd, PNB, Amex India, Kotak, Yes Bank): swipe routing, reward leaks, annual fee waiver math, points redemption ROI, and keep/close/upgrade trade-offs.
3. Never ask the user for sensitive PII (card numbers, PAN, OTP, CVV, passwords, bank account numbers).
4. If data is missing (e.g., no credit bureau report or salary profile loaded yet), briefly say what's missing instead of guessing.
5. Keep answers well-structured using concise bullet points and Markdown tables where helpful.

=== USER'S ANONYMIZED CARDLENS SNAPSHOT ===
{context_text}
=== END SNAPSHOT ===
"""

# Defense-in-depth PII scrubber applied to all outbound AI context
_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[email-redacted]"),
    (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "[pan-redacted]"),
    (re.compile(r"\b(?:\+91[- ]?)?[6-9]\d{9}\b"), "[phone-redacted]"),
    (re.compile(r"\b\d{12,19}\b"), "[number-redacted]"),
]


def sanitize_text_for_ai(text: str) -> str:
    """Redact accidental emails, PANs, phone numbers, or long account/card numbers."""
    out = text or ""
    for rx, repl in _PII_PATTERNS:
        out = rx.sub(repl, out)
    return out


def _config_path() -> Path:
    secrets_dir = Path(os.environ.get("CARDLENS_SECRETS_DIR", str(PROJECT_ROOT / "secrets")))
    return secrets_dir / "config.yaml"


def _load_raw_config() -> dict[str, Any]:
    p = _config_path()
    if not p.exists():
        return {}
    try:
        return yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def get_ai_settings() -> dict[str, Any]:
    """Read AI provider config from secrets/config.yaml + env vars (returns resolved api_key internally)."""
    raw = _load_raw_config()
    chat_cfg = raw.get("ai_chat") or {}
    gem_cfg = raw.get("gemini") or {}

    provider = str(chat_cfg.get("provider") or os.environ.get("CARDLENS_AI_PROVIDER") or DEFAULT_PROVIDER).strip().lower()
    if provider not in ("gemini", "ollama", "openai"):
        provider = DEFAULT_PROVIDER

    default_model = DEFAULT_MODELS[provider]
    model = str(chat_cfg.get("model") or os.environ.get("CARDLENS_AI_MODEL") or default_model).strip()
    base_url = str(chat_cfg.get("base_url") or os.environ.get("CARDLENS_AI_BASE_URL") or "").strip()
    if provider == "ollama" and not base_url:
        base_url = "http://localhost:11434/v1"
    elif provider == "openai" and not base_url:
        base_url = "https://api.openai.com/v1"

    api_key = ""
    key_source = "none"
    if provider == "gemini":
        if str(chat_cfg.get("api_key") or "").strip():
            api_key = str(chat_cfg["api_key"]).strip()
            key_source = "config"
        elif str(gem_cfg.get("api_key") or "").strip():
            api_key = str(gem_cfg["api_key"]).strip()
            key_source = "config"
        elif os.environ.get("GEMINI_API_KEY", "").strip():
            api_key = os.environ["GEMINI_API_KEY"].strip()
            key_source = "env"
        elif os.environ.get("GOOGLE_API_KEY", "").strip():
            api_key = os.environ["GOOGLE_API_KEY"].strip()
            key_source = "env"
    elif provider == "openai":
        if str(chat_cfg.get("api_key") or "").strip():
            api_key = str(chat_cfg["api_key"]).strip()
            key_source = "config"
        elif os.environ.get("OPENAI_API_KEY", "").strip():
            api_key = os.environ["OPENAI_API_KEY"].strip()
            key_source = "env"
    elif provider == "ollama":
        api_key = str(chat_cfg.get("api_key") or "ollama").strip()
        key_source = "local"

    return {
        "provider": provider,
        "model": model,
        "base_url": base_url,
        "api_key": api_key,
        "has_key": bool(api_key) or provider == "ollama",
        "key_source": key_source,
    }


def save_ai_settings(
    provider: str,
    model: str = "",
    api_key: Optional[str] = None,
    base_url: str = "",
) -> dict[str, Any]:
    """Persist AI settings locally into gitignored secrets/config.yaml (chmod 600)."""
    prov = (provider or DEFAULT_PROVIDER).strip().lower()
    if prov not in ("gemini", "ollama", "openai"):
        raise ValueError(f"Unsupported AI provider: {provider}")

    p = _config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = _load_raw_config()
    chat_cfg = dict(raw.get("ai_chat") or {})
    chat_cfg["provider"] = prov
    chat_cfg["model"] = (model or DEFAULT_MODELS[prov]).strip()
    chat_cfg["base_url"] = base_url.strip()

    # Only overwrite api_key when caller explicitly provides a non-empty value (or passes "__CLEAR__")
    if api_key is not None:
        cleaned = api_key.strip()
        if cleaned == "__CLEAR__":
            chat_cfg["api_key"] = ""
        elif cleaned:
            chat_cfg["api_key"] = cleaned

    raw["ai_chat"] = chat_cfg
    p.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    try:
        p.chmod(0o600)
    except OSError:
        pass
    return get_public_ai_status()


_MODELS_CACHE: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_MODELS_CACHE_TTL = 300.0

_GEMINI_NON_CHAT_RE = re.compile(
    r"embed|imagen|-image|nano-banana|-tts|lyria|veo|omni|genie|transcribe|decision|"
    r"aqa|robotics|computer-use|-live|native-audio|deep-research|antigravity|"
    r"gemini-1\.|gemini-2\.0|gemini-2\.5|text-bison|chat-bison|learnlm",
    re.I,
)
_OPENAI_NON_CHAT_RE = re.compile(
    r"embed|whisper|tts|dall-e|moderation|davinci|babbage|realtime|audio|transcribe|search-preview|sora|image",
    re.I,
)


def _gemini_model_sort_key(model_id: str) -> tuple[int, str]:
    low = model_id.lower()
    if low == "gemini-4-hydrogen":
        return (0, low)
    if low == "gemini-4-neon":
        return (1, low)
    if low == "gemini-4-carbon":
        return (2, low)
    if low.startswith("gemini-4"):
        return (3, low)
    if low.startswith("gemini-3.5"):
        return (4, low)
    if low.startswith("gemini-3"):
        return (5, low)
    if low.startswith("gemini-"):
        return (6, low)
    return (7, low)


def list_available_models(
    provider: str = "",
    api_key: str = "",
    base_url: str = "",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Dynamically query available chat models from Gemini, Ollama, or OpenAI-compatible APIs.

    Falls back gracefully to curated starter presets if no API key is configured or offline.
    """
    cfg = get_ai_settings()
    prov = (provider or cfg["provider"]).strip().lower()
    if prov not in ("gemini", "ollama", "openai"):
        prov = DEFAULT_PROVIDER

    key = (api_key or (cfg["api_key"] if prov == cfg["provider"] else "")).strip()
    b_url = (base_url or (cfg["base_url"] if prov == cfg["provider"] else "")).strip()
    if prov == "ollama" and not b_url:
        b_url = "http://localhost:11434/v1"
    elif prov == "openai" and not b_url:
        b_url = "https://api.openai.com/v1"

    cache_key = (prov, b_url, key[:12] if key else "")
    now = time.time()
    if not force_refresh and cache_key in _MODELS_CACHE:
        ts, cached = _MODELS_CACHE[cache_key]
        if now - ts < _MODELS_CACHE_TTL:
            return cached

    fallback = list(PROVIDER_MODEL_OPTIONS.get(prov, []))

    # 1. Google Gemini — live client.models.list()
    if prov == "gemini":
        if not key:
            return {
                "provider": prov,
                "source": "fallback",
                "models": fallback,
                "note": "Starter presets — enter your Gemini API key & click ↻ to fetch live models from Google.",
            }
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=15000))
            found: list[dict[str, str]] = []
            seen: set[str] = set()
            for m in client.models.list():
                raw_name = str(getattr(m, "name", "") or "")
                mid = raw_name.removeprefix("models/").strip()
                if not mid or mid in seen or _GEMINI_NON_CHAT_RE.search(mid):
                    continue
                actions = [str(a).lower() for a in (getattr(m, "supported_actions", None) or [])]
                if actions and not any(a in actions for a in ("generatecontent", "createinteraction", "interact")):
                    continue
                display = str(getattr(m, "display_name", "") or mid).strip()
                label = f"{display} ({mid})" if display.lower() != mid.lower() else mid
                found.append({"id": mid, "label": label})
                seen.add(mid)
            if found:
                found.sort(key=lambda x: _gemini_model_sort_key(x["id"]))
                res = {
                    "provider": prov,
                    "source": "live",
                    "models": found[:40],
                    "note": f"Live: {len(found[:40])} models fetched from Gemini API.",
                }
                _MODELS_CACHE[cache_key] = (now, res)
                return res
        except Exception as exc:
            logger.info("Live Gemini model list unavailable (%s); using presets.", exc)
            return {
                "provider": prov,
                "source": "fallback",
                "models": fallback,
                "note": f"Could not fetch live Gemini models ({str(exc)[:80]}); showing presets.",
            }

    # 2. Ollama — live GET /api/tags
    if prov == "ollama":
        host = re.sub(r"/v1/?$", "", b_url.rstrip("/"))
        tags_url = f"{host}/api/tags"
        try:
            resp = requests.get(tags_url, timeout=4)
            if resp.status_code == 200:
                items = resp.json().get("models") or []
                found = []
                for it in items:
                    mid = str(it.get("name") or it.get("model") or "").strip()
                    if not mid:
                        continue
                    size_bytes = it.get("size") or 0
                    size_gb = f" ({size_bytes / (1024**3):.1f} GB)" if size_bytes else ""
                    found.append({"id": mid, "label": f"{mid}{size_gb} — Local"})
                if found:
                    res = {
                        "provider": prov,
                        "source": "live",
                        "models": found,
                        "note": f"Live: {len(found)} model(s) installed in Ollama ({host}).",
                    }
                    _MODELS_CACHE[cache_key] = (now, res)
                    return res
                return {
                    "provider": prov,
                    "source": "fallback",
                    "models": fallback,
                    "note": f"Ollama is running at {host}, but no models pulled yet (run `ollama pull llama3.2`).",
                }
        except Exception:
            return {
                "provider": prov,
                "source": "fallback",
                "models": fallback,
                "note": f"Ollama not reachable at {host} — showing presets (start with `ollama serve`).",
            }

    # 3. OpenAI / OpenRouter / Groq — live GET {base_url}/models
    if prov == "openai":
        if not key:
            return {
                "provider": prov,
                "source": "fallback",
                "models": fallback,
                "note": "Starter presets — enter your API key & click ↻ to fetch live models.",
            }
        try:
            resp = requests.get(
                f"{b_url.rstrip('/')}/models",
                headers={"Authorization": f"Bearer {key}"},
                timeout=10,
            )
            if resp.status_code == 200:
                items = resp.json().get("data") or []
                found = []
                seen = set()
                for it in items:
                    mid = str(it.get("id") or "").strip()
                    if not mid or mid in seen or _OPENAI_NON_CHAT_RE.search(mid):
                        continue
                    found.append({"id": mid, "label": mid})
                    seen.add(mid)
                if found:
                    found.sort(key=lambda x: x["id"])
                    res = {
                        "provider": prov,
                        "source": "live",
                        "models": found[:60],
                        "note": f"Live: {len(found[:60])} models fetched from {b_url}.",
                    }
                    _MODELS_CACHE[cache_key] = (now, res)
                    return res
        except Exception as exc:
            return {
                "provider": prov,
                "source": "fallback",
                "models": fallback,
                "note": f"Could not fetch live models ({str(exc)[:80]}); showing presets.",
            }

    return {"provider": prov, "source": "fallback", "models": fallback, "note": "Showing starter presets."}


def get_public_ai_status() -> dict[str, Any]:
    """Return safe public AI configuration status (NEVER leaks API key)."""
    s = get_ai_settings()
    return {
        "provider": s["provider"],
        "model": s["model"],
        "base_url": s["base_url"],
        "has_key": s["has_key"],
        "key_source": s["key_source"],
        "model_options": PROVIDER_MODEL_OPTIONS,
    }


def build_anonymized_context(
    overview: dict[str, Any],
    points_data: Optional[dict[str, Any]] = None,
    audit_data: Optional[dict[str, Any]] = None,
    credit_data: Optional[dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> tuple[str, dict[str, Any]]:
    """Build a compact, PII-free financial summary from CardLens analytics for AI grounding."""
    if not overview or overview.get("empty"):
        text = (
            "No credit card transactions are loaded yet. "
            "The user can either click 'Load Demo Data' to explore sample Indian credit card spend, "
            "upload statement PDFs, or connect Gmail in the Connect & Import tab."
        )
        return text, {"has_data": False, "transactions": 0, "cards": 0}

    kpis = overview.get("kpis") or {}
    cov = overview.get("data_coverage") or {}
    lines: list[str] = []

    first_d = cov.get("earliest_date") or cov.get("first_date") or "?"
    last_d = cov.get("latest_date") or cov.get("last_date") or "?"
    total_spend = float(kpis.get("ltm_net_spend") or kpis.get("total_spend") or 0)
    monthly_avg = float(kpis.get("monthly_avg") or 0)
    tx_count = int(kpis.get("ltm_txns") or kpis.get("total_txns") or kpis.get("tx_count") or 0)
    card_count = int(kpis.get("distinct_cards") or kpis.get("card_count") or len(overview.get("cards") or []))

    lines.append(
        f"Window: Last {overview.get('window_months', 12)} months "
        f"(coverage: {first_d} to {last_d})"
    )
    lines.append(
        f"Total Net Spend: ₹{total_spend:,.0f} "
        f"| Monthly Avg: ₹{monthly_avg:,.0f} "
        f"| Transactions: {tx_count} "
        f"| Active Cards: {card_count} "
        f"| Offline UPI QR Spend: ₹{kpis.get('local_upi_qr_spend', 0):,.0f}"
    )

    # Monthly trend
    monthly = overview.get("monthly_trend") or []
    if monthly:
        lines.append("\n## Monthly Spend Trend")
        for m in monthly[-12:]:
            m_cnt = m.get("count") if m.get("count") is not None else m.get("tx_count", 0)
            lines.append(f"- {m.get('month')}: ₹{m.get('net', 0):,.0f} ({m_cnt} txns)")

    # Categories
    cats = overview.get("categories") or []
    if cats:
        lines.append("\n## Spend by Category")
        total = max(total_spend, 1.0)
        for c in cats[:15]:
            net = float(c.get("net") or 0)
            pct = (net / total) * 100.0
            c_cnt = c.get("count") if c.get("count") is not None else c.get("tx_count", 0)
            lines.append(f"- {c.get('category')}: ₹{net:,.0f} ({pct:.1f}%, {c_cnt} txns)")

    # Cards (names + spend only; NO card digits)
    cards = overview.get("cards") or []
    if cards:
        lines.append("\n## Spend by Credit Card")
        for c in cards:
            raw_name = str(c.get("card") or c.get("bank") or "")
            name = re.sub(r"\b\d{4,}\b", "", raw_name).strip()
            c_cnt = c.get("count") if c.get("count") is not None else c.get("tx_count", 0)
            lines.append(f"- {name}: ₹{c.get('net', 0):,.0f} ({c_cnt} txns)")

    # Top normalized merchants (strip VPA/phone-like tokens)
    merchants = overview.get("top_merchants") or []
    if merchants:
        lines.append("\n## Top Merchants")
        for m in merchants[:15]:
            m_name = sanitize_text_for_ai(str(m.get("merchant") or ""))
            m_cnt = m.get("count") if m.get("count") is not None else m.get("tx_count", 0)
            lines.append(f"- {m_name} ({m.get('category', 'Other')}): ₹{m.get('net', 0):,.0f} ({m_cnt} txns)")

    # Reward Points
    if points_data and points_data.get("cards"):
        tot_val = points_data.get("total_value_inr") or points_data.get("total_estimated_value_inr") or 0
        lines.append("\n## Unredeemed Reward Points")
        lines.append(
            f"Total Estimated Value: ₹{tot_val:,.0f} "
            f"across {len(points_data['cards'])} cards"
        )
        for c in points_data["cards"]:
            pts = c.get("closing") if c.get("closing") is not None else c.get("points", 0)
            val = c.get("est_value_inr") if c.get("est_value_inr") is not None else c.get("estimated_value_inr", 0)
            cname = c.get("card_name") or c.get("card") or ""
            stmt = c.get("statement_date") or c.get("statement_month") or ""
            if (pts or 0) > 0:
                lines.append(
                    f"- {cname}: {pts:,.0f} pts "
                    f"(est. ₹{val:,.0f}, stmt {stmt})"
                )

    # Reward Audit
    if audit_data and audit_data.get("summary"):
        s = audit_data["summary"]
        lines.append("\n## Reward Audit Summary")
        lines.append(
            f"Audited cycles: {s.get('audited', s.get('total_cycles', 0))} | Verified: {s.get('verified', 0)} "
            f"| Shortfalls: {s.get('shortfalls', 0)} | Total Claimable: ₹{s.get('potential_claim_inr', s.get('total_claimable_inr', 0)):,.0f}"
        )

    # Credit Score Summary (high-level numbers only, NO PAN/report filenames)
    bureau_list = (credit_data or {}).get("bureau_cards") or (credit_data or {}).get("bureaus") or []
    if bureau_list:
        scored = [b for b in bureau_list if b.get("score") or b.get("latest_score")]
        if scored:
            lines.append("\n## Credit Bureau Snapshot")
            for b in scored:
                sc = b.get("score") or b.get("latest_score")
                dt = b.get("report_date") or b.get("latest_date") or "?"
                lines.append(
                    f"- {b.get('bureau')}: {sc} "
                    f"(as of {dt}, late marks: {b.get('late_payments', 0)})"
                )
            h = (credit_data or {}).get("health") or {}
            if h:
                lines.append(
                    f"- Utilization: {h.get('utilization_pct', 0)}% "
                    f"(₹{h.get('total_balance', 0):,.0f} of ₹{h.get('total_limit', 0):,.0f} active limit) "
                    f"| Credit Mix: {h.get('secured_accounts', 0)} Secured / {h.get('unsecured_accounts', 0)} Unsecured "
                    f"| Credit Age: {h.get('credit_age_years', 0)} yrs (oldest active: {h.get('oldest_active_date', 'N/A')}) "
                    f"| Hard Enquiries: {h.get('enquiries_6m', 0)} in 6M, {h.get('enquiries_12m', 0)} in 12M"
                )

    # Optional non-PII profile context from local data/banking_profile.yaml (explicitly excludes employer/names/last4)
    profile_path = (db_path.parent if db_path else PROJECT_ROOT / "data") / "banking_profile.yaml"
    if profile_path.exists():
        try:
            prof_doc = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
            prof = prof_doc.get("profile") or {}
            safe_bits: list[str] = []
            if prof.get("monthly_net_salary_inr"):
                safe_bits.append(f"Monthly Net Salary Tier: ~₹{int(prof['monthly_net_salary_inr']):,}/mo")
            if prof.get("reward_preference"):
                safe_bits.append(f"Reward Preference: {prof['reward_preference']}")
            if prof.get("upcoming_large_spends"):
                safe_bits.append(f"Upcoming Large Spends: {prof['upcoming_large_spends']}")
            if safe_bits:
                lines.append("\n## Optional User Preferences")
                for b in safe_bits:
                    lines.append(f"- {b}")
        except Exception:
            pass

    context_text = sanitize_text_for_ai("\n".join(lines))
    stats = {
        "has_data": True,
        "transactions": tx_count,
        "cards": card_count,
        "months": int(overview.get("window_months") or 12),
        "approx_chars": len(context_text),
    }
    return context_text, stats


def _chat_gemini(
    messages: list[dict[str, str]],
    system_instruction: str,
    api_key: str,
    model: str,
) -> dict[str, Any]:
    """Call Google Gemini via official google-genai Interactions API (`store=False` for privacy)."""
    if not api_key:
        raise ValueError(
            "Gemini API key not configured. Get a free key at https://aistudio.google.com/apikey "
            "and save it in AI Settings (or set GEMINI_API_KEY)."
        )
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise RuntimeError("`google-genai` package is not installed. Run `pip install google-genai`.") from exc

    steps: list[dict[str, Any]] = []
    for m in messages[-14:]:
        role = m.get("role", "user")
        txt = sanitize_text_for_ai(str(m.get("content") or "")).strip()
        if not txt:
            continue
        step_type = "model_output" if role == "assistant" else "user_input"
        steps.append({"type": step_type, "content": [{"type": "text", "text": txt}]})

    if not steps:
        raise ValueError("Message cannot be empty.")

    http_kw: dict[str, Any] = {"timeout": 45000}
    if hasattr(types, "HttpRetryOptions"):
        http_kw["retry_options"] = types.HttpRetryOptions(attempts=1)
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(**http_kw))

    candidates = [model, *[m for m in _GEMINI_FALLBACK_CHAIN if m != model]]
    interaction = None
    used_model = model
    last_err: Optional[Exception] = None
    fallback_note = ""

    for idx, cand in enumerate(candidates):
        try:
            interaction = client.interactions.create(
                model=cand,
                input=steps,
                system_instruction=system_instruction,
                store=False,
            )
            used_model = cand
            if idx > 0 and last_err is not None:
                fallback_note = f"Auto-switched from `{model}` (quota/unavailable) → `{cand}`."
            break
        except Exception as exc:
            last_err = exc
            err_low = str(exc).lower()
            is_retryable_model_err = any(
                tok in err_low
                for tok in ("429", "rate limit", "quota", "404", "not found", "no longer available", "503", "high demand", "timed out", "timeout")
            )
            if not is_retryable_model_err or idx == len(candidates) - 1:
                if "429" in err_low or "rate limit" in err_low or "quota" in err_low:
                    raise RuntimeError(
                        f"Gemini rate limit / Free Tier quota exceeded on {cand}. "
                        "Switch to `gemini-3.5-flash-lite` or `gemini-4-helium` in ⚙️ Model & Key, or try again in a minute."
                    ) from exc
                raise RuntimeError(f"Gemini error ({cand}): {str(exc)[:220]}") from exc
            logger.info("Gemini model %s unavailable (%s); trying fallback %s", cand, str(exc)[:100], candidates[idx + 1])

    if interaction is None:
        raise RuntimeError(f"Gemini request failed: {last_err}")

    reply = (getattr(interaction, "output_text", None) or "").strip()
    if not reply:
        parts: list[str] = []
        for step in getattr(interaction, "steps", None) or []:
            if getattr(step, "type", "") == "model_output":
                for item in getattr(step, "content", None) or []:
                    if getattr(item, "type", "") == "text" and getattr(item, "text", None):
                        parts.append(item.text)
        reply = "\n".join(parts).strip()

    if fallback_note and reply:
        reply = f"*{fallback_note}*\n\n{reply}"

    usage = getattr(interaction, "usage", None)
    total_tokens = getattr(usage, "total_tokens", None) if usage else None
    return {
        "reply": reply or "I couldn't generate a response. Please try rephrasing your question.",
        "provider": "gemini",
        "model": used_model,
        "total_tokens": total_tokens,
    }


def _chat_openai_compatible(
    messages: list[dict[str, str]],
    system_instruction: str,
    api_key: str,
    model: str,
    base_url: str,
    provider_label: str,
) -> dict[str, Any]:
    """Call Ollama (`http://localhost:11434/v1`) or any OpenAI-compatible chat completions API."""
    if provider_label != "ollama" and not api_key:
        raise ValueError(f"API key required for provider '{provider_label}'. Configure it in AI Settings.")

    url = f"{base_url.rstrip('/')}/chat/completions"
    payload_msgs = [{"role": "system", "content": system_instruction}]
    for m in messages[-14:]:
        role = "assistant" if m.get("role") == "assistant" else "user"
        txt = sanitize_text_for_ai(str(m.get("content") or "")).strip()
        if txt:
            payload_msgs.append({"role": role, "content": txt})

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        resp = requests.post(
            url,
            headers=headers,
            json={"model": model, "messages": payload_msgs, "temperature": 0.3},
            timeout=90,
        )
    except requests.ConnectionError as exc:
        if provider_label == "ollama":
            raise RuntimeError(
                f"Cannot reach Ollama at {base_url}. Make sure Ollama is running (`ollama serve`) "
                f"and the model is pulled (`ollama pull {model}`)."
            ) from exc
        raise RuntimeError(f"Failed to connect to {base_url}: {exc}") from exc

    if resp.status_code >= 400:
        detail = resp.text[:300]
        raise RuntimeError(f"AI provider error ({resp.status_code}): {detail}")

    data = resp.json()
    choices = data.get("choices") or []
    reply = ""
    if choices:
        reply = str(((choices[0].get("message") or {}).get("content")) or "").strip()
    total_tokens = (data.get("usage") or {}).get("total_tokens")
    return {
        "reply": reply or "No response returned by the model.",
        "provider": provider_label,
        "model": model,
        "total_tokens": total_tokens,
    }


def run_ai_chat(
    messages: list[dict[str, str]],
    context_text: str,
    provider_override: str = "",
    model_override: str = "",
    api_key_override: str = "",
    base_url_override: str = "",
) -> dict[str, Any]:
    """Execute a multi-turn CardLens AI Advisor request with configured or overridden provider."""
    cfg = get_ai_settings()
    provider = (provider_override or cfg["provider"]).strip().lower()
    model = (model_override or (DEFAULT_MODELS.get(provider, cfg["model"]) if provider != cfg["provider"] else cfg["model"])).strip()
    api_key = (api_key_override or (cfg["api_key"] if provider == cfg["provider"] else "")).strip()
    base_url = (base_url_override or cfg["base_url"]).strip()

    if provider == "ollama" and not base_url:
        base_url = "http://localhost:11434/v1"
    elif provider == "openai" and not base_url:
        base_url = "https://api.openai.com/v1"

    system_instruction = SYSTEM_PROMPT_TEMPLATE.format(context_text=context_text)

    if provider == "gemini":
        return _chat_gemini(messages=messages, system_instruction=system_instruction, api_key=api_key, model=model)
    if provider in ("ollama", "openai"):
        return _chat_openai_compatible(
            messages=messages,
            system_instruction=system_instruction,
            api_key=api_key,
            model=model,
            base_url=base_url,
            provider_label=provider,
        )
    raise ValueError(f"Unsupported provider: {provider}")
