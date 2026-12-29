from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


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


def compute_recommendations(
    ltm_by_category: dict[str, float],
    local_upi_qr_annual: float,
    monthly_salary: int = 180000,
    itr_lakhs: float = 50.0,
    preference: str = "hybrid",  # "cashback", "travel", "hybrid"
) -> dict[str, Any]:
    """Compute personalized Nov 2026 Indian credit card recommendations from actual MCC spend."""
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
    live_plus_eligible = dining + groceries + utilities  # Jul 26, 2026 HSBC Live+ includes Utilities (4900/4814)!

    recs: list[CardRecommendation] = []

    # 1. HSBC Live+ (10% up to ₹1,200/mo = ₹1,44,000/yr on Dining + Groceries + Utilities/Telecom)
    live_plus_val = int(min(live_plus_eligible, 144000) * 0.10 - 1179)
    recs.append(
        CardRecommendation(
            card="HSBC Live+",
            issuer="HSBC",
            role="Dining, Groceries & Utilities MVP",
            annual_fee="₹999 + GST (waived ₹2L)",
            eligibility="Eligible Today",
            est_annual_value=max(live_plus_val, 0),
            best_redemption="Auto statement cashback (₹1 = ₹1)",
            why=(
                f"Your Dining + Groceries + Utilities total ₹{live_plus_eligible:,.0f}/yr "
                f"(~₹{live_plus_eligible/12:,.0f}/mo). Post-Jul 2026 revision covers Utilities (MCC 4900/4814) "
                f"at 10% up to ₹1,200/mo."
            ),
        )
    )

    # 2. HSBC TravelOne (Best active 2026 travel card replacing discontinued Axis Atlas)
    if travel_total >= 50000 and preference in ("hybrid", "travel"):
        # Conservative 80% Hopper realization -> 1:1 Accor (~₹1.85/pt)
        t1_gross = int((flights * 0.14 + hotels * 0.25 + (healthcare + other * 0.5) * 0.025) * 0.85)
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
                why=(
                    f"Best active 2026 travel card (Axis Atlas discontinued). On ₹{travel_total:,.0f}/yr travel, "
                    f"16–24 pts/₹100 via Hopper transferred 1:1 to Accor matches practical mid-range hotels."
                ),
            )
        )

    # 3. HDFC Regalia Gold (Zero-new-card spend ladder to DCB Metal)
    rg_gross = int(flights * 0.08 + hotels * 0.16 + min(online, 120000) * 0.06 + (healthcare + other) * 0.018)
    rg_fee = 0 if total_ltm >= 400000 else 2950
    recs.append(
        CardRecommendation(
            card="HDFC Regalia Gold",
            issuer="HDFC",
            role="HDFC Ladder Anchor (→ DCB Metal)",
            annual_fee="₹2,500 + GST (waived ₹4L)",
            eligibility="Eligible Today",
            est_annual_value=max(rg_gross - rg_fee, 0),
            best_redemption="2:1 Accor ALL (~₹0.92/RP) or SmartBuy Flights (₹0.50/RP)",
            why=(
                "Routing ₹5L–₹6L in 6 months here waives the fee, earns ₹5k flight milestones, "
                "and unlocks HDFC's spend-based DCB Metal upgrade even below ₹2.5L/mo cash salary."
            ),
        )
    )

    # 4. Online Shopping 5% Stack (HDFC Swiggy LTF + ICICI Amazon Pay LTF vs SBI Cashback)
    online_val = int(min(online, 360000) * 0.05)
    recs.append(
        CardRecommendation(
            card="HDFC Swiggy (LTF) + ICICI Amazon Pay (LTF)",
            issuer="HDFC / ICICI",
            role="5% Online Shopping Stack (Zero Fee)",
            annual_fee="₹0 (LTF)",
            eligibility="Eligible Today",
            est_annual_value=online_val,
            best_redemption="Auto statement credit / Amazon Pay balance",
            why=(
                f"Covers your ₹{online:,.0f}/yr online shopping at 5% across Amazon (unlimited) and "
                f"Flipkart/Myntra/Swiggy (up to ₹30k/mo) — making paid SBI Cashback redundant."
            ),
        )
    )

    # 5. Optimal Local UPI QR Combo (SuperMoney Pro first ₹3.33k/mo + PNB Kiwi overflow, NO Neon)
    sm_cap_annual = min(local_upi_qr_annual, 3333 * 12)
    overflow_qr = max(local_upi_qr_annual - sm_cap_annual, 0.0)
    upi_val = int(sm_cap_annual * 0.03 + overflow_qr * 0.015)
    recs.append(
        CardRecommendation(
            card="Axis SuperMoney Pro + PNB Kiwi RuPay",
            issuer="Axis / PNB",
            role="Zero-Fee Local UPI QR Combo",
            annual_fee="₹0 (LTF, skip paid Neon)",
            eligibility="Eligible Today",
            est_annual_value=upi_val,
            best_redemption="Direct cashback to statement / bank account",
            why=(
                f"Your true local UPI QR is ₹{local_upi_qr_annual:,.0f}/yr (~₹{local_upi_qr_annual/12:,.0f}/mo). "
                f"First ₹3,333/mo on SuperMoney (3%) + overflow on Kiwi (1.5% on ₹100+ scans) beats paid Kiwi Neon!"
            ),
        )
    )

    # 6. Super-Premium Endgame Targets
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
            best_redemption="1:1 Accor / Airlines or ₹1/pt SmartBuy Flights & Hotels",
            why="3.33% flat base + 10%–33% SmartBuy travel + 10k bonus pts per ₹4L quarterly milestone.",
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
            why="Highest ROI card in India via iShop (18%–36% travel/vouchers + 3% flat base, zero acceptance issues).",
        )
    )

    # Routing playbook
    routing = [
        {"category": "Dining, Groceries & Utilities (≤₹12k/mo)", "card": "HSBC Live+", "rate": "10% Cashback"},
        {"category": "Swiggy ₹500 Orders / Overflow", "card": "Axis Rewards LTF (₹150 off) → HDFC Swiggy LTF", "rate": "10%–30%"},
        {"category": "Local UPI QR (First ₹3.33k/mo)", "card": "Axis SuperMoney Pro (LTF)", "rate": "3% Cashback"},
        {"category": "Local UPI QR (Overflow >₹3.33k/mo)", "card": "PNB Kiwi RuPay (LTF, No Neon)", "rate": "1.5% (₹100+ scans)"},
        {"category": "Flights & Hotels", "card": "HSBC TravelOne (Hopper) or Regalia Gold (SmartBuy)", "rate": "12%–35% via Accor"},
        {"category": "AJIO, Flipkart, Myntra", "card": "HDFC Swiggy LTF / Core Card Vouchers", "rate": "5%–10%"},
        {"category": "Amazon Direct", "card": "ICICI Amazon Pay (LTF)", "rate": "5% Unlimited"},
        {"category": "International / Forex", "card": "IDFC FIRST WOW (LTF)", "rate": "0% Forex Markup"},
    ]

    return {
        "total_ltm_spend": round(total_ltm, 2),
        "travel_spend": round(travel_total, 2),
        "live_plus_eligible_spend": round(live_plus_eligible, 2),
        "local_upi_qr_spend": round(local_upi_qr_annual, 2),
        "recommendations": [asdict(r) for r in recs],
        "routing_playbook": routing,
    }
