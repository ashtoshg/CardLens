from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.models import Transaction
from src.storage import SpendStorage
from web.ai_chat import (
    build_anonymized_context,
    run_ai_chat,
    sanitize_text_for_ai,
)
from web.demo_data import (
    DEMO_ACCOUNT,
    clear_demo_data,
    has_demo_transactions,
    has_real_transactions,
    load_demo_data,
)


def test_sanitize_text_for_ai_redacts_pii():
    fake_card = "4111" + "2222" + "3333" + "4444"
    raw = (
        f"Email rahul.sharma@example.com, phone +91 9876543210, "
        f"PAN ABCDE1234F, card {fake_card}, spent ₹4,500 at Swiggy."
    )
    cleaned = sanitize_text_for_ai(raw)
    assert "rahul.sharma@example.com" not in cleaned
    assert "9876543210" not in cleaned
    assert "ABCDE1234F" not in cleaned
    assert fake_card not in cleaned
    assert "[email-redacted]" in cleaned
    assert "[phone-redacted]" in cleaned
    assert "[pan-redacted]" in cleaned
    assert "[number-redacted]" in cleaned
    assert "₹4,500 at Swiggy" in cleaned


def test_build_anonymized_context_strips_card_digits_and_summarizes():
    overview = {
        "empty": False,
        "window_months": 12,
        "data_coverage": {"first_date": "2026-01-01", "last_date": "2026-12-20"},
        "kpis": {
            "total_spend": 650000,
            "monthly_avg": 54166,
            "tx_count": 210,
            "card_count": 3,
            "local_upi_qr_spend": 42000,
        },
        "monthly_trend": [{"month": "2026-11", "net": 58000, "tx_count": 19}],
        "categories": [
            {"category": "Dining & Food Delivery", "net": 95000, "tx_count": 80},
            {"category": "Travel - Flights", "net": 120000, "tx_count": 8},
        ],
        "cards": [
            {"bank": "HDFC - Regalia Gold 4321", "net": 320000, "tx_count": 70},
            {"bank": "HSBC - Live+", "net": 110000, "tx_count": 95},
        ],
        "top_merchants": [
            {"merchant": "Swiggy", "category": "Dining & Food Delivery", "net": 52000, "tx_count": 48}
        ],
    }
    pts = {
        "total_estimated_value_inr": 2500,
        "cards": [{"card": "HDFC Regalia Gold", "points": 5000, "estimated_value_inr": 2500, "statement_month": "2026-12"}],
    }
    aud = {"summary": {"total_cycles": 10, "verified": 9, "shortfalls": 1, "total_claimable_inr": 450}}
    cred = {
        "bureaus": [{"bureau": "CIBIL", "latest_score": 785, "latest_date": "2026-11-10", "late_payments": 0}],
        "enquiries_summary": {"last_3m": 0, "last_6m": 1, "last_12m": 2},
    }

    text, stats = build_anonymized_context(overview, pts, aud, cred)
    assert stats["has_data"] is True
    assert stats["transactions"] == 210
    assert "4321" not in text
    assert "HDFC - Regalia Gold" in text
    assert "Dining & Food Delivery" in text
    assert "CIBIL: 785" in text
    assert "Total Claimable: ₹450" in text


def test_run_ai_chat_gemini_uses_interactions_api_stateless():
    fake_interaction = MagicMock()
    fake_interaction.output_text = "Use HSBC Live+ for 10% back on dining and groceries."
    fake_interaction.usage.total_tokens = 321

    fake_client = MagicMock()
    fake_client.interactions.create.return_value = fake_interaction

    with patch("google.genai.Client", return_value=fake_client):
        res = run_ai_chat(
            messages=[{"role": "user", "content": "Which card for Swiggy?"}],
            context_text="Total Net Spend: ₹500,000",
            provider_override="gemini",
            model_override="gemini-4-hydrogen",
            api_key_override="test-key-123",
        )

    assert res["provider"] == "gemini"
    assert res["model"] == "gemini-4-hydrogen"
    assert "HSBC Live+" in res["reply"]
    assert res["total_tokens"] == 321

    call_kwargs = fake_client.interactions.create.call_args.kwargs
    assert call_kwargs["store"] is False
    assert call_kwargs["model"] == "gemini-4-hydrogen"
    assert call_kwargs["input"][0]["type"] == "user_input"
    assert "CardLens AI Advisor" in call_kwargs["system_instruction"]


def test_run_ai_chat_ollama_offline_endpoint():
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": "Offline Ollama advice: optimize UPI QR spend."}}],
        "usage": {"total_tokens": 180},
    }
    with patch("web.ai_chat.requests.post", return_value=fake_resp) as mock_post:
        res = run_ai_chat(
            messages=[{"role": "user", "content": "Optimize UPI spend"}],
            context_text="UPI QR Spend: ₹42,000",
            provider_override="ollama",
            model_override="llama3.2",
        )

    assert res["provider"] == "ollama"
    assert "Offline Ollama advice" in res["reply"]
    assert mock_post.call_args.args[0] == "http://localhost:11434/v1/chat/completions"


def test_demo_data_load_safety_and_clear(tmp_path: Path):
    db = tmp_path / "demo_test.db"
    assert not has_demo_transactions(db)
    assert not has_real_transactions(db)

    res = load_demo_data(db, months=6)
    assert res["inserted"] > 50
    assert has_demo_transactions(db)
    assert not has_real_transactions(db)

    deleted = clear_demo_data(db)
    assert deleted == res["inserted"]
    assert not has_demo_transactions(db)

    # Real user data must block demo mode from polluting DB
    st = SpendStorage(db)
    try:
        st.upsert_transactions(
            [
                Transaction(
                    tx_date=date(2026, 11, 1),
                    bank="HDFC Bank",
                    card_last4="1111",
                    merchant_raw="SWIGGY",
                    merchant_clean="Swiggy",
                    amount=500.0,
                    category="Dining & Food Delivery",
                    account_email="real@example.com",
                )
            ]
        )
    finally:
        st.close()

    assert has_real_transactions(db)
    with pytest.raises(ValueError, match="already contains real credit card transactions"):
        load_demo_data(db, months=6)

    # clear_demo_data must NEVER delete real user rows
    assert clear_demo_data(db) == 0
    assert has_real_transactions(db)


def test_web_ai_and_demo_endpoints_smoke():
    from fastapi.testclient import TestClient
    from web.app import app

    client = TestClient(app)

    r_status = client.get("/api/ai/status?months=12")
    assert r_status.status_code == 200
    st = r_status.json()
    assert st["provider"] in ("gemini", "ollama", "openai")
    assert "api_key" not in st  # API key must NEVER be returned by status endpoint!
    gemini_ids = {m["id"] for m in st["model_options"]["gemini"]}
    assert {"gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon", "gemini-3.5-flash-lite"}.issubset(gemini_ids)

    r_prompt = client.get("/api/ai/context-prompt?months=12")
    assert r_prompt.status_code == 200
    prompt_body = r_prompt.json()["prompt"]
    assert "Indian credit card optimization advisor" in prompt_body

    r_demo = client.get("/api/demo/status")
    assert r_demo.status_code == 200
    assert "has_demo" in r_demo.json()


def test_compute_llm_recommendations_gemini_structured_json():
    import json
    from web.recommender import compute_llm_recommendations

    fake_json = {
        "executive_summary": "Consolidate onto Regalia Gold + HSBC Live+ to net ₹42,000/yr with minimal fees.",
        "recommendations": [
            {
                "card": "HSBC Live+",
                "issuer": "HSBC",
                "role": "10% Dining & Groceries",
                "action": "Keep",
                "annual_fee": "₹999 + GST",
                "eligibility": "Eligible Today",
                "est_annual_value": 10800,
                "best_redemption": "Auto statement credit",
                "why": "Covers ₹1.2L/yr dining and grocery spend at 10%.",
            },
            {
                "card": "HDFC Diners Club Black Metal",
                "issuer": "HDFC",
                "role": "Core Travel & SmartBuy",
                "action": "Upgrade",
                "annual_fee": "₹10,000 + GST (waived ₹8L)",
                "eligibility": "Spend Upgrade (₹5L/6mo)",
                "est_annual_value": 34000,
                "best_redemption": "SmartBuy Flights ₹1/pt",
                "why": "Maximizes travel and voucher yield.",
            },
        ],
        "portfolio_actions": [
            {"card": "HDFC Regalia Gold", "action": "Upgrade", "reason": "Pitch DCB Metal once spend hits ₹5L/6M."},
            {"card": "Axis Amex Privilege", "action": "Close", "reason": "Zero spend and redundant with existing LTF cards."},
        ],
        "routing_playbook": [
            {"category": "Dining & Groceries", "card": "HSBC Live+", "rate": "10%"},
            {"category": "Flights & Hotels", "card": "HDFC DCB Metal", "rate": "10%–33%"},
        ],
    }

    fake_interaction = MagicMock()
    fake_interaction.output_text = json.dumps(fake_json)
    fake_client = MagicMock()
    fake_client.interactions.create.return_value = fake_interaction

    fake_cfg = {
        "provider": "gemini",
        "model": "gemini-4-hydrogen",
        "api_key": "test-key",
        "base_url": "",
        "has_key": True,
        "key_source": "env",
    }
    with (
        patch("web.recommender.get_ai_settings", return_value=fake_cfg),
        patch("google.genai.Client", return_value=fake_client),
    ):
        res = compute_llm_recommendations(
            context_text="Total Net Spend: ₹850,000",
            ltm_by_category={"Dining & Food Delivery": 120000, "Travel - Flights": 150000},
            local_upi_qr_annual=40000,
            monthly_salary=180000,
            itr_lakhs=40.0,
            preference="hybrid",
            goals="Planning Europe trip and term insurance",
            use_web_search=True,
        )

    assert res["mode"] == "llm"
    assert res["provider"] == "gemini"
    assert res["used_web_search"] is True
    assert len(res["recommendations"]) == 2
    assert res["recommendations"][0]["action"] == "Keep"
    assert len(res["portfolio_actions"]) == 2
    assert res["portfolio_actions"][1]["action"] == "Close"
    assert len(res["routing_playbook"]) == 2

    call_kwargs = fake_client.interactions.create.call_args.kwargs
    assert call_kwargs["store"] is False
    assert call_kwargs["response_format"]["mime_type"] == "application/json"
    assert call_kwargs["tools"] == [{"type": "google_search"}]


def test_list_available_models_dynamic_gemini_and_ollama():
    from web.ai_chat import list_available_models

    # 1. Gemini live models.list() filters out embeddings/tts/legacy models and keeps chat models
    m1 = MagicMock(name="m1")
    m1.name = "models/gemini-4-hydrogen"
    m1.display_name = "Gemini 4 Hydrogen"
    m1.supported_actions = ["generateContent"]

    m2 = MagicMock(name="m2")
    m2.name = "models/gemini-4-carbon"
    m2.display_name = "Gemini 4 Carbon"
    m2.supported_actions = ["generateContent"]

    m_embed = MagicMock(name="m_embed")
    m_embed.name = "models/gemini-embedding-2"
    m_embed.display_name = "Gemini Embedding 2"
    m_embed.supported_actions = ["embedContent"]

    m_legacy = MagicMock(name="m_legacy")
    m_legacy.name = "models/gemini-2.0-flash"
    m_legacy.display_name = "Gemini 2.0 Flash"
    m_legacy.supported_actions = ["generateContent"]

    fake_client = MagicMock()
    fake_client.models.list.return_value = [m2, m_embed, m_legacy, m1]

    with patch("google.genai.Client", return_value=fake_client):
        res = list_available_models(provider="gemini", api_key="live-key-abc", force_refresh=True)

    assert res["source"] == "live"
    ids = [m["id"] for m in res["models"]]
    assert ids == ["gemini-4-hydrogen", "gemini-4-carbon"]
    assert "gemini-embedding-2" not in ids
    assert "gemini-2.0-flash" not in ids

    # 2. Ollama live /api/tags returns installed local models
    fake_ollama_resp = MagicMock()
    fake_ollama_resp.status_code = 200
    fake_ollama_resp.json.return_value = {
        "models": [
            {"name": "qwen2.5:7b", "size": 4_700_000_000},
            {"name": "llama3.2:latest", "size": 2_000_000_000},
        ]
    }
    with patch("web.ai_chat.requests.get", return_value=fake_ollama_resp) as mock_get:
        ores = list_available_models(provider="ollama", base_url="http://localhost:11434/v1", force_refresh=True)

    assert ores["source"] == "live"
    assert [m["id"] for m in ores["models"]] == ["qwen2.5:7b", "llama3.2:latest"]
    assert mock_get.call_args.args[0] == "http://localhost:11434/api/tags"



