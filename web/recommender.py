from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Optional

import requests

from web.ai_chat import DEFAULT_MODELS, get_ai_settings, sanitize_text_for_ai

logger = logging.getLogger("cardlens_recommender")


@dataclass
class CardRecommendation:
    card: str
    issuer: str
    role: str
    annual_fee: str
    eligibility: str  # "Eligible Today", "Spend Upgrade", "Post-Promotion"
    est_annual_value: int
    best_redemption: str
    why: str
    action: str = "Add"  # "Keep", "Add", "Upgrade", "Close"


REC_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "executive_summary": {
            "type": "string",
            "description": "2-3 concise sentences summarizing the user's optimal Indian credit card strategy grounded in their actual INR spend and owned cards.",
        },
        "recommendations": {
            "type": "array",
            "minItems": 4,
            "maxItems": 8,
            "items": {
                "type": "object",
                "properties": {
                    "card": {"type": "string"},
                    "issuer": {"type": "string"},
                    "role": {"type": "string"},
                    "action": {"type": "string", "enum": ["Keep", "Add", "Upgrade", "Close"]},
                    "annual_fee": {"type": "string"},
                    "eligibility": {"type": "string"},
                    "est_annual_value": {"type": "integer"},
                    "best_redemption": {"type": "string"},
                    "why": {"type": "string"},
                },
                "required": [
                    "card",
                    "issuer",
                    "role",
                    "action",
                    "annual_fee",
                    "eligibility",
                    "est_annual_value",
                    "best_redemption",
                    "why",
                ],
            },
        },
        "portfolio_actions": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "properties": {
                    "card": {"type": "string"},
                    "action": {"type": "string", "enum": ["Keep", "Upgrade", "Close", "Watch"]},
                    "reason": {"type": "string"},
                },
                "required": ["card", "action", "reason"],
            },
        },
        "routing_playbook": {
            "type": "array",
            "minItems": 5,
            "maxItems": 10,
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string"},
                    "card": {"type": "string"},
                    "rate": {"type": "string"},
                },
                "required": ["category", "card", "rate"],
            },
        },
    },
    "required": ["executive_summary", "recommendations", "portfolio_actions", "routing_playbook"],
}


def _owns(owned_cards: list[str], keyword: str) -> bool:
    kw = keyword.lower()
    return any(kw in c.lower() for c in owned_cards)


def compute_recommendations(
    ltm_by_category: dict[str, float],
    local_upi_qr_annual: float,
    monthly_salary: int = 150000,
    itr_lakhs: float = 25.0,
    preference: str = "hybrid",  # "cashback", "travel", "hybrid"
    owned_cards: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Fast zero-API-call deterministic baseline for Indian credit card ROI from actual MCC spend."""
    owned = owned_cards or []
    dining = max(ltm_by_category.get("Dining & Food Delivery", 0.0), 0.0)
    groceries = max(ltm_by_category.get("Groceries & Quick Commerce", 0.0), 0.0)
    utilities = max(ltm_by_category.get("Utilities & Telecom", 0.0), 0.0)
    online = max(ltm_by_category.get("Online Shopping", 0.0), 0.0)
    flights = max(ltm_by_category.get("Travel - Flights", 0.0), 0.0)
    hotels = max(ltm_by_category.get("Travel - Hotels", 0.0), 0.0)
    cabs = max(ltm_by_category.get("Travel - Cabs & Transit", 0.0), 0.0)
    healthcare = max(ltm_by_category.get("Healthcare & Pharmacy", 0.0), 0.0)
    other = max(ltm_by_category.get("Other", 0.0), 0.0)

    total_ltm = sum(max(v, 0.0) for v in ltm_by_category.values())
    travel_total = flights + hotels + cabs
    live_plus_eligible = dining + groceries

    recs: list[CardRecommendation] = []

    # 1. HSBC Live+ (10% up to ₹1,200/mo on Dining + Groceries + Food Delivery)
    live_plus_val = int(min(live_plus_eligible, 144000) * 0.10 - 1179)
    recs.append(
        CardRecommendation(
            card="HSBC Live+",
            issuer="HSBC",
            role="Dining & Groceries 10% MVP",
            annual_fee="₹999 + GST (waived ₹2L)",
            eligibility="Eligible Today",
            est_annual_value=max(live_plus_val, 0),
            best_redemption="Auto statement cashback (₹1 = ₹1)",
            action="Keep" if _owns(owned, "live+") or _owns(owned, "live plus") else "Add",
            why=(
                f"Your Dining + Groceries total ₹{live_plus_eligible:,.0f}/yr "
                f"(~₹{live_plus_eligible/12:,.0f}/mo). Earns 10% cashback up to ₹1,200/mo on ₹12k/mo dining & grocery spend."
            ),
        )
    )

    # 2. SBI PhonePe SELECT Black / Utility + Online 5% workhorse
    util_val = int(min(utilities, 180000) * 0.10 + min(online * 0.4, 240000) * 0.05 - 270)
    recs.append(
        CardRecommendation(
            card="SBI PhonePe SELECT Black",
            issuer="SBI Card",
            role="10% Utilities/BBPS & 5% Direct Online",
            annual_fee="₹1,499 + GST (offset by 1.5k RP)",
            eligibility="Eligible Today",
            est_annual_value=max(util_val, 0),
            best_redemption="Statement credit (1 RP = ₹1)",
            action="Keep" if _owns(owned, "phonepe") else "Add",
            why=(
                f"Covers ₹{utilities:,.0f}/yr utilities at 10% via PhonePe BBPS (cap 1,500 RP/mo) "
                f"plus 5% on direct online checkout up to ₹20k/mo."
            ),
        )
    )

    # 3. HSBC TravelOne (Active mid-tier travel card)
    if travel_total >= 50000 and preference in ("hybrid", "travel"):
        t1_gross = int((flights * 0.16 + hotels * 0.24 + (healthcare + other * 0.5) * 0.025) * 0.85)
        t1_net = max(t1_gross - 5899, 0)
        recs.append(
            CardRecommendation(
                card="HSBC TravelOne",
                issuer="HSBC",
                role="Core Travel & Accor Maximizer",
                annual_fee="₹4,999 + GST",
                eligibility="Eligible Today",
                est_annual_value=t1_net,
                best_redemption="1:1 Accor Live Limitless (ibis/Novotel ~₹1.85/pt)",
                action="Keep" if _owns(owned, "travelone") else "Add",
                why=(
                    f"On ₹{travel_total:,.0f}/yr travel, 16–24% via Hopper transferred 1:1 to Accor "
                    f"delivers strong net value if annual travel stays above ₹1.2L."
                ),
            )
        )

    # 4. HDFC Regalia Gold (Core travel & SmartBuy anchor)
    rg_gross = int(flights * 0.08 + hotels * 0.16 + min(online, 120000) * 0.06 + (healthcare + other) * 0.018)
    rg_fee = 0 if total_ltm >= 400000 else 2950
    recs.append(
        CardRecommendation(
            card="HDFC Regalia Gold",
            issuer="HDFC",
            role="Core Travel & HDFC Ladder Anchor",
            annual_fee="₹2,500 + GST (waived ₹4L)",
            eligibility="Eligible Today",
            est_annual_value=max(rg_gross - rg_fee, 0),
            best_redemption="2:1 Accor ALL (~₹0.92/RP) or SmartBuy Flights (₹0.50/RP)",
            action="Keep" if _owns(owned, "regalia") else "Add",
            why=(
                "Routing core travel, SmartBuy vouchers & big-ticket retail here waives the ₹2,500+GST fee "
                "at ₹4L and builds spend history toward HDFC Diners Club Black Metal."
            ),
        )
    )

    # 5. ICICI Amazon Pay (Zero-fee unlimited 5% Amazon)
    amz_val = int(min(online * 0.5, 300000) * 0.05)
    recs.append(
        CardRecommendation(
            card="ICICI Amazon Pay",
            issuer="ICICI",
            role="5% Unlimited Amazon Prime (LTF)",
            annual_fee="₹0 (Lifetime Free)",
            eligibility="Eligible Today",
            est_annual_value=max(amz_val, 0),
            best_redemption="Auto Amazon Pay balance (₹1 = ₹1)",
            action="Keep" if _owns(owned, "amazon") else "Add",
            why=f"Zero annual fee, uncapped 5% back on Amazon Prime shopping (part of your ₹{online:,.0f}/yr online spend).",
        )
    )

    # 6. Local UPI QR Combo
    sm_cap_annual = min(local_upi_qr_annual, 3333 * 12)
    overflow_qr = max(local_upi_qr_annual - sm_cap_annual, 0.0)
    upi_val = int(sm_cap_annual * 0.03 + overflow_qr * 0.015)
    recs.append(
        CardRecommendation(
            card="Axis SuperMoney Pro + PNB Kiwi RuPay",
            issuer="Axis / PNB",
            role="Zero-Fee Local UPI QR Combo",
            annual_fee="₹0 (LTF)",
            eligibility="Eligible Today",
            est_annual_value=upi_val,
            best_redemption="Direct statement / bank cashback",
            action="Keep" if (_owns(owned, "supermoney") or _owns(owned, "kiwi")) else "Add",
            why=(
                f"Your offline UPI QR is ₹{local_upi_qr_annual:,.0f}/yr (~₹{local_upi_qr_annual/12:,.0f}/mo). "
                f"First ₹3,333/mo on SuperMoney (3%) + overflow on Kiwi (1.5% on ₹100+ scans) keeps fees at ₹0."
            ),
        )
    )

    # 7. Super-Premium Endgame Targets
    dcb_elig = "Eligible Today" if (monthly_salary >= 250000 or itr_lakhs >= 60) else "Spend Upgrade (₹5L/6mo)"
    dcb_val = int((flights * 0.10 + hotels * 0.30 + min(online, 150000) * 0.10 + (healthcare + other) * 0.033) * 0.8 + 10000)
    if total_ltm < 800000:
        dcb_val -= 11800
    recs.append(
        CardRecommendation(
            card="HDFC Diners Club Black Metal",
            issuer="HDFC",
            role="Super-Premium Core & SmartBuy",
            annual_fee="₹10,000 + GST (waived ₹8L)",
            eligibility=dcb_elig,
            est_annual_value=max(dcb_val, 0),
            best_redemption="₹1/pt SmartBuy Flights/Hotels or 1:1 Airline Transfers",
            action="Upgrade" if _owns(owned, "regalia") else "Add",
            why="3.33% flat base + 10%–33% SmartBuy travel + 10k bonus RP per ₹4L quarterly spend.",
        )
    )

    epm_elig = "Eligible Today" if monthly_salary >= 300000 else "Post-Promotion (₹3L+/mo)"
    epm_val = int((flights * 0.18 + hotels * 0.36 + min(online, 180000) * 0.18 + (healthcare + other) * 0.03) * 0.8 - 2250)
    recs.append(
        CardRecommendation(
            card="ICICI Emeralde Private Metal (EPM)",
            issuer="ICICI",
            role="Endgame Super-Premium (Visa/MC)",
            annual_fee="₹12,499 + GST (offset by 12.5k pts)",
            eligibility=epm_elig,
            est_annual_value=max(epm_val, 0),
            best_redemption="₹1/pt on ICICI iShop Flights, Hotels & Vouchers",
            action="Upgrade" if _owns(owned, "sapphiro") else "Add",
            why="Top-tier Visa/MC ROI via iShop (18%–36% travel/vouchers + 3% base, high acceptance).",
        )
    )

    routing = [
        {"category": "Dining & Groceries (≤₹12k/mo)", "card": "HSBC Live+", "rate": "10% Cashback"},
        {"category": "Utilities / BBPS & Direct Online", "card": "SBI PhonePe SELECT Black", "rate": "10% Util / 5% Online"},
        {"category": "Local UPI QR (First ₹3.33k/mo)", "card": "Axis SuperMoney Pro (LTF)", "rate": "3% Cashback"},
        {"category": "Local UPI QR (Overflow >₹3.33k/mo)", "card": "PNB Kiwi RuPay (LTF)", "rate": "1.5% (₹100+ scans)"},
        {"category": "Flights & Hotels", "card": "HDFC Regalia Gold / DCB Metal (SmartBuy) or HSBC TravelOne", "rate": "10%–33% Travel"},
        {"category": "Amazon Prime Shopping", "card": "ICICI Amazon Pay (LTF)", "rate": "5% Unlimited"},
        {"category": "International / Zero Forex", "card": "IDFC FIRST Wealth (LTF)", "rate": "0% Forex Markup"},
    ]

    return {
        "mode": "baseline",
        "provider": "formula",
        "model": "deterministic-v2",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "used_web_search": False,
        "executive_summary": (
            f"Fast deterministic estimate across ₹{total_ltm:,.0f} tracked spend "
            f"(₹{travel_total:,.0f} travel, ₹{live_plus_eligible:,.0f} dining/groceries, ₹{local_upi_qr_annual:,.0f} local UPI QR). "
            f"Click 'Run Dynamic AI Analysis' to let your configured LLM dynamically evaluate live Indian card rules, "
            f"your owned cards, and custom goals."
        ),
        "total_ltm_spend": round(total_ltm, 2),
        "travel_spend": round(travel_total, 2),
        "live_plus_eligible_spend": round(live_plus_eligible, 2),
        "local_upi_qr_spend": round(local_upi_qr_annual, 2),
        "recommendations": [asdict(r) for r in recs],
        "portfolio_actions": [],
        "routing_playbook": routing,
    }


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    """Parse JSON safely from LLM output (handles optional markdown ```json fences)."""
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.I)
        txt = re.sub(r"\s*```$", "", txt)
    try:
        parsed = json.loads(txt)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fallback: locate outermost {...}
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(txt[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("LLM did not return valid JSON recommendations.")


def _normalize_llm_payload(
    parsed: dict[str, Any],
    *,
    provider: str,
    model: str,
    used_web_search: bool,
    total_ltm: float,
    travel_total: float,
    live_plus_eligible: float,
    local_upi_qr_annual: float,
) -> dict[str, Any]:
    valid_actions = {"Keep", "Add", "Upgrade", "Close"}
    valid_port_actions = {"Keep", "Upgrade", "Close", "Watch"}

    recs_clean: list[dict[str, Any]] = []
    for item in parsed.get("recommendations") or []:
        if not isinstance(item, dict) or not item.get("card"):
            continue
        act = str(item.get("action") or "Add").strip().title()
        if act not in valid_actions:
            act = "Add"
        try:
            est_val = max(int(round(float(item.get("est_annual_value") or 0))), 0)
        except (TypeError, ValueError):
            est_val = 0
        recs_clean.append(
            {
                "card": str(item.get("card")).strip(),
                "issuer": str(item.get("issuer") or "").strip(),
                "role": str(item.get("role") or "").strip(),
                "action": act,
                "annual_fee": str(item.get("annual_fee") or "").strip(),
                "eligibility": str(item.get("eligibility") or "Eligible Today").strip(),
                "est_annual_value": est_val,
                "best_redemption": str(item.get("best_redemption") or "").strip(),
                "why": str(item.get("why") or "").strip(),
            }
        )

    port_clean: list[dict[str, str]] = []
    for item in parsed.get("portfolio_actions") or []:
        if not isinstance(item, dict) or not item.get("card"):
            continue
        act = str(item.get("action") or "Keep").strip().title()
        if act not in valid_port_actions:
            act = "Watch"
        port_clean.append(
            {
                "card": str(item.get("card")).strip(),
                "action": act,
                "reason": str(item.get("reason") or "").strip(),
            }
        )

    routing_clean: list[dict[str, str]] = []
    for row in parsed.get("routing_playbook") or []:
        if not isinstance(row, dict) or not row.get("category"):
            continue
        routing_clean.append(
            {
                "category": str(row.get("category")).strip(),
                "card": str(row.get("card") or "").strip(),
                "rate": str(row.get("rate") or "").strip(),
            }
        )

    if not recs_clean:
        raise ValueError("LLM returned an empty recommendations list.")

    return {
        "mode": "llm",
        "provider": provider,
        "model": model,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "used_web_search": used_web_search,
        "executive_summary": str(parsed.get("executive_summary") or "").strip(),
        "total_ltm_spend": round(total_ltm, 2),
        "travel_spend": round(travel_total, 2),
        "live_plus_eligible_spend": round(live_plus_eligible, 2),
        "local_upi_qr_spend": round(local_upi_qr_annual, 2),
        "recommendations": recs_clean,
        "portfolio_actions": port_clean,
        "routing_playbook": routing_clean,
    }


def compute_llm_recommendations(
    context_text: str,
    ltm_by_category: dict[str, float],
    local_upi_qr_annual: float,
    monthly_salary: int = 150000,
    itr_lakhs: float = 25.0,
    preference: str = "hybrid",
    goals: str = "",
    use_web_search: bool = True,
) -> dict[str, Any]:
    """Run a dynamic, structured-JSON LLM recommendation tailored to live spend, owned cards & user goals."""
    cfg = get_ai_settings()
    provider = cfg["provider"]
    model = cfg["model"] or DEFAULT_MODELS.get(provider, "gemini-4-hydrogen")
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]

    if provider != "ollama" and not api_key:
        raise ValueError(
            f"No API key configured for {provider.upper()}. "
            "Add a free Gemini key or configure local Ollama under ✨ AI Advisor → ⚙️ AI Settings."
        )

    total_ltm = sum(max(v, 0.0) for v in ltm_by_category.values())
    travel_total = (
        max(ltm_by_category.get("Travel - Flights", 0.0), 0.0)
        + max(ltm_by_category.get("Travel - Hotels", 0.0), 0.0)
        + max(ltm_by_category.get("Travel - Cabs & Transit", 0.0), 0.0)
    )
    live_plus_eligible = (
        max(ltm_by_category.get("Dining & Food Delivery", 0.0), 0.0)
        + max(ltm_by_category.get("Groceries & Quick Commerce", 0.0), 0.0)
    )

    clean_goals = sanitize_text_for_ai(goals.strip()) if goals else "Maximize net reward yield with minimal annual fee drag and simple card routing."
    pref_map = {
        "hybrid": "Hybrid (cashback for everyday dining/groceries/UPI + high-value travel points for flights/hotels)",
        "cashback": "Pure Cashback (direct statement credit / zero travel-transfer hassle)",
        "travel": "Maximum Travel / Miles (Accor, airlines, luxury hotel redemptions)",
    }

    system_instruction = (
        "You are an expert Indian Credit Card Portfolio Strategist. "
        "Analyze the user's anonymized real spending breakdown, currently owned cards, credit bureau status, "
        "income eligibility, and personal goals to recommend the optimal Indian credit card stack. "
        "Use current Indian credit card rules, caps, annual fee waivers, and recent devaluations "
        "(e.g., discontinued cards must NOT be recommended as new applications). "
        "Calculate realistic net annual INR value (`est_annual_value`) AFTER subtracting annual fees+18% GST "
        "unless the user's actual eligible spend comfortably clears the waiver threshold. "
        "Keep recommendations sharp, realistic, and personalized to the user's actual spend numbers. "
        "Return ONLY valid JSON matching the required schema."
    )

    user_prompt = (
        f"## User Financial Eligibility & Preferences\n"
        f"- Monthly Net Salary: ₹{monthly_salary:,}/month\n"
        f"- Annual ITR / Gross Income: ₹{itr_lakhs:.1f} Lakhs\n"
        f"- Reward Preference: {pref_map.get(preference, preference)}\n"
        f"- User Goals / Upcoming Spends: {clean_goals}\n\n"
        f"## User's Anonymized Live CardLens Data\n"
        f"{context_text}\n\n"
        f"Generate:\n"
        f"1. `executive_summary`: 2–3 crisp sentences summarizing the best strategy with concrete INR figures.\n"
        f"2. `recommendations`: 5–7 top Indian credit cards (mix of Keep / Add / Upgrade) ranked by net annual INR value "
        f"with exact eligibility (`Eligible Today`, `Spend Upgrade (...)`, or `Post-Promotion (...)`), realistic `est_annual_value` in INR, "
        f"`best_redemption`, and `why` citing the user's real category numbers.\n"
        f"3. `portfolio_actions`: Concrete `Keep` / `Upgrade` / `Close` / `Watch` verdicts for the user's currently owned cards seen in the snapshot.\n"
        f"4. `routing_playbook`: 6–8 daily spend categories mapped to the best card and effective return %."
    )

    raw_json_text = ""
    actually_used_search = False

    if provider == "gemini":
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise RuntimeError("`google-genai` is not installed. Run `pip install google-genai`.") from exc

        http_kw: dict[str, Any] = {"timeout": 60000}
        if hasattr(types, "HttpRetryOptions"):
            http_kw["retry_options"] = types.HttpRetryOptions(attempts=1)
        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(**http_kw))
        fallback_models = [model, *[m for m in ("gemini-3.5-flash-lite", "gemini-4-helium", "gemini-3.1-flash-lite") if m != model]]
        interaction = None
        last_exc: Optional[Exception] = None
        for idx, cand in enumerate(fallback_models):
            req_kwargs: dict[str, Any] = {
                "model": cand,
                "input": user_prompt,
                "system_instruction": system_instruction,
                "store": False,
                "response_format": {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": REC_JSON_SCHEMA,
                },
            }
            try:
                if use_web_search:
                    try:
                        interaction = client.interactions.create(
                            **req_kwargs,
                            tools=[{"type": "google_search"}],
                        )
                        actually_used_search = True
                    except Exception as exc:
                        err_l = str(exc).lower()
                        if any(k in err_l for k in ("429", "rate limit", "quota", "404", "no longer available", "503", "timed out")):
                            raise
                        logger.info("Gemini structured+google_search fallback to pure structured JSON: %s", exc)
                        interaction = client.interactions.create(**req_kwargs)
                else:
                    interaction = client.interactions.create(**req_kwargs)
                model = cand
                break
            except Exception as exc:
                last_exc = exc
                err_l = str(exc).lower()
                retryable = any(k in err_l for k in ("429", "rate limit", "quota", "404", "no longer available", "503", "high demand", "timed out", "timeout"))
                if not retryable or idx == len(fallback_models) - 1:
                    raise RuntimeError(f"Gemini recommendation error ({cand}): {str(exc)[:220]}") from exc
        if interaction is None:
            raise RuntimeError(f"Gemini recommendation failed: {last_exc}")

        raw_json_text = (getattr(interaction, "output_text", None) or "").strip()
        if not raw_json_text:
            for step in getattr(interaction, "steps", None) or []:
                if getattr(step, "type", "") == "model_output":
                    for item in getattr(step, "content", None) or []:
                        if getattr(item, "type", "") == "text" and getattr(item, "text", None):
                            raw_json_text += item.text

    elif provider in ("ollama", "openai"):
        url = f"{base_url.rstrip('/')}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        schema_hint = (
            "\n\nRespond ONLY with a single JSON object with exact keys: "
            "`executive_summary` (string), `recommendations` (array of objects with `card`, `issuer`, `role`, "
            "`action` [Keep|Add|Upgrade|Close], `annual_fee`, `eligibility`, `est_annual_value` [int], "
            "`best_redemption`, `why`), `portfolio_actions` (array of `{card, action, reason}`), "
            "and `routing_playbook` (array of `{category, card, rate}`)."
        )
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_prompt + schema_hint},
            ],
            "temperature": 0.25,
            "response_format": {"type": "json_object"},
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=110)
        except requests.ConnectionError as exc:
            if provider == "ollama":
                raise RuntimeError(
                    f"Cannot reach Ollama at {base_url}. Make sure Ollama is running (`ollama serve`)."
                ) from exc
            raise RuntimeError(f"Failed to connect to {base_url}: {exc}") from exc

        if resp.status_code >= 400:
            raise RuntimeError(f"AI provider error ({resp.status_code}): {resp.text[:300]}")
        choices = (resp.json().get("choices") or [])
        raw_json_text = str(((choices[0].get("message") or {}).get("content")) if choices else "").strip()
    else:
        raise ValueError(f"Unsupported AI provider: {provider}")

    parsed = _extract_json_object(raw_json_text)
    return _normalize_llm_payload(
        parsed,
        provider=provider,
        model=model,
        used_web_search=actually_used_search,
        total_ltm=total_ltm,
        travel_total=travel_total,
        live_plus_eligible=live_plus_eligible,
        local_upi_qr_annual=local_upi_qr_annual,
    )
