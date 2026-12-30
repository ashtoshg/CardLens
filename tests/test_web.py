from fastapi.testclient import TestClient

from web.app import app

client = TestClient(app)


def test_index_serves_html():
    resp = client.get("/")
    assert resp.status_code == 200
    assert "CardLens" in resp.text


def test_overview_endpoint():
    resp = client.get("/api/overview?months=12")
    assert resp.status_code == 200
    data = resp.json()
    assert "empty" in data
    assert "kpis" in data
    assert "monthly_trend" in data
    assert "data_coverage" in data
    assert "earliest_date" in data["data_coverage"]
    assert "latest_date" in data["data_coverage"]


def test_transactions_endpoint():
    resp = client.get("/api/transactions?limit=10")
    assert resp.status_code == 200
    data = resp.json()
    assert "transactions" in data
    assert data["count"] <= 10


def test_recommendations_endpoint():
    resp = client.post(
        "/api/recommendations",
        json={"monthly_salary": 180000, "itr_lakhs": 50, "preference": "hybrid", "months": 12},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "recommendations" in data or "error" in data


def test_gmail_status_endpoint():
    resp = client.get("/api/gmail/status")
    assert resp.status_code == 200
    data = resp.json()
    assert "oauth_configured" in data
    assert "synced_accounts" in data


def test_sync_status_endpoint():
    resp = client.get("/api/sync/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["running"] is False
    assert "stage" in data
    assert "emails_scanned" in data


def test_reward_audit_endpoint():
    resp = client.get("/api/reward-audit?months_per_card=2")
    assert resp.status_code == 200
    data = resp.json()
    assert "summary" in data
    assert "rows" in data
    assert "audited" in data["summary"]


def test_credit_score_endpoint_and_parser():
    from web.credit_bureau import parse_bureau_pdf_text

    resp = client.get("/api/credit-score")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["bureau_cards"]) == 4

    sample_cibil = """
    TransUnion CIBIL Consumer Credit Information Report
    Report Date: 15-11-2026
    CIBIL TransUnion Score: 786
    Active Accounts: 12
    Credit Limit: Rs. 5,00,000
    Current Balance: Rs. 45,000
    Date Opened: 10-04-2023
    Enquiry Information
    01-10-2026 HDFC BANK Credit Card
    15-08-2026 HSBC INDIA Credit Card
    """
    rep, enqs = parse_bureau_pdf_text(sample_cibil, filename="cibil_nov2026.pdf")
    assert rep is not None
    assert rep.bureau == "CIBIL"
    assert rep.score == 786
    assert rep.report_date == "2026-11-15"
    assert rep.utilization_pct == 9.0
    assert rep.oldest_account_date == "2023-04-10"
    assert len(enqs) == 2
    assert rep.enquiries_6m == 2


def test_cache_status_and_fast_hit():
    # First call populates SQLite cache; second call hits cache directly
    r1 = client.get("/api/overview?months=12")
    r2 = client.get("/api/overview?months=12")
    assert r1.status_code == 200 and r2.status_code == 200
    st = client.get("/api/cache/status")
    assert st.status_code == 200
    body = st.json()
    assert "data_version" in body
    assert len(body["analytics_cached"]) >= 1


def _mk_tx(
    tx_date: str,
    merchant: str,
    amount: float,
    category: str = "Other",
    tx_type: str = "DEBIT",
    mcc: str = "5999",
    source_type: str = "statement",
    source_message_id: str = "",
) -> dict:
    return {
        "tx_date": tx_date,
        "year_month": tx_date[:7],
        "merchant_raw": merchant,
        "merchant_clean": merchant,
        "amount": amount,
        "category": category,
        "tx_type": tx_type,
        "mcc": mcc,
        "source_type": source_type,
        "source_message_id": source_message_id,
    }


def test_per_tier_min_amount_and_refund_eff_amt():
    from web.reward_auditor import _estimate_expected_rewards, _load_policies

    policies = _load_policies()
    # Post-May 2026 HDFC_Swiggy: 10% Swiggy requires >= ₹249; 5% Online & 1% Base require >= ₹100.
    # Refunds must also pass through _eff_amt using the matched tier's min_amount.
    txs = [
        _mk_tx("2026-08-04", "SwiggyBENGALURU", 280.0, "Dining & Food Delivery", "DEBIT", "5812"),   # 28.0
        _mk_tx("2026-08-04", "SwiggyBENGALURU", 70.0, "Dining & Food Delivery", "CREDIT", "5812"),   # <249 -> 0 reversal
        _mk_tx("2026-08-18", "SwiggyBENGALURU", 235.0, "Dining & Food Delivery", "DEBIT", "5812"),   # <249 -> 0
        _mk_tx("2026-08-20", "SwiggyBENGALURU", 300.0, "Dining & Food Delivery", "CREDIT", "5812"),  # >=249 -> -30.0
        _mk_tx("2026-08-21", "SwiggyBENGALURU", 721.0, "Dining & Food Delivery", "DEBIT", "5812"),   # 72.1
        _mk_tx("2026-08-22", "FLIPKART INTERNET", 150.0, "Online Shopping", "DEBIT", "5999"),        # >=100 (5%) -> 7.5
        _mk_tx("2026-08-23", "FLIPKART INTERNET", 80.0, "Online Shopping", "DEBIT", "5999"),         # <100 -> 0
    ]
    pts, _, _, rows = _estimate_expected_rewards("HDFC_Swiggy", "2026-08", txs, policies)
    # 10% Swiggy net = 28.0 + 0 - 30.0 + 72.1 = 70.1; 5% Online = 7.5 -> total = 77.6
    assert pts == 77.6
    by_amt = {r["amount"]: r["expected"] for r in rows}
    assert by_amt[-70.0] == 0.0
    assert by_amt[235.0] == 0.0
    assert by_amt[-300.0] == -30.0
    assert by_amt[150.0] == 7.5

    # Pre-May 2026 HDFC_Swiggy: ₹100 min across all tiers -> ₹235 Swiggy earns 23.5
    pre_pts, _, _, _ = _estimate_expected_rewards(
        "HDFC_Swiggy",
        "2026-04",
        [_mk_tx("2026-04-16", "SwiggyBENGALURU", 235.0, "Dining & Food Delivery", "DEBIT", "5812")],
        policies,
    )
    assert pre_pts == 23.5


def test_rounding_nearest_half_up_and_exclusions():
    from web.reward_auditor import _estimate_expected_rewards, _load_policies

    policies = _load_policies()
    # IndusInd Tiger: 1 RP/₹100, min=0, rounding="nearest" (half-up)
    tiger_txs = [
        _mk_tx("2026-06-10", "SMALL SHOP", 42.0),           # 0.42 -> 0
        _mk_tx("2026-06-11", "HALF UP SHOP", 50.0),         # 0.50 -> 1
        _mk_tx("2026-06-12", "BOOKMYSHOW", 83.78),          # 0.8378 -> 1
        _mk_tx("2026-06-17", "DEMO BISTRO", 283.95),        # 2.8395 -> 3
        _mk_tx("2026-06-26", "BOOKMYSHOW", 299.12),         # 2.9912 -> 3
        _mk_tx("2026-06-27", "LOUNGE USAGE CHARGES ON PRIORITY PASS", 2769.87),  # excluded -> 0
    ]
    tiger_pts, _, _, _ = _estimate_expected_rewards("IndusInd_Tiger", "2026-06", tiger_txs, policies)
    assert tiger_pts == 8.0

    # HDFC PhonePe Ultimo: min=0, rounding="nearest", exact 7 brands for 5%, MMT in 10%, MCC 6513 Rent excl,
    # Cashback Redemption Fee excl, and generic UPI CC- credit skipped.
    ultimo_txs = [
        _mk_tx("2026-09-03", "Cashback Redemption Fee Rev", 50.0, "Other", "CREDIT"),
        _mk_tx("2026-09-05", "EMI UPI-MAKEMYTRIP INDIA PRIVATE", 3196.48, "Travel - Flights", "DEBIT", "4722"),  # 10% -> 320
        _mk_tx("2026-09-10", "UPI-SWIGGY", 69.0, "Dining & Food Delivery", "DEBIT", "5812"),                      # 5% = 3.45 -> 3
        _mk_tx("2026-09-11", "UPI-MYNTRA", 677.50, "Online Shopping", "DEBIT", "5651"),                           # 5% = 33.875 -> 34
        _mk_tx("2026-09-12", "UPI-EAZYDINER PRIVATE", 936.0, "Dining & Food Delivery", "DEBIT", "5812"),          # NOT in 7 brands -> 1% = 9
        _mk_tx("2026-09-20", "UPI-DEMO PROPERTY MGMT", 60.0, "Rent & Education", "DEBIT", "6513"),                # MCC 6513 -> 0
        _mk_tx("2026-09-22", "UPI CC-30-08-2026-123456789012", 1987.38, "Wallet & UPI", "CREDIT", "6012"),        # skipped
    ]
    ultimo_pts, _, _, _ = _estimate_expected_rewards("HDFC_PhonePe_Ultimo", "2026-09", ultimo_txs, policies)
    assert ultimo_pts == 366.0  # 320 + 3 + 34 + 9


def test_match_by_pdf_selection():
    from web.reward_auditor import _select_cycle_txs

    txs = [
        # Boundary-date txn on 01 Aug billed on 2026-09 PDF (must NOT leak into empty 2026-08 PDF)
        _mk_tx(
            "2026-08-01", "WOOHOO IN IN", 403.0, "Online Shopping",
            source_type="statement",
            source_message_id="local:SBI_PhonePe_SELECT/2026-09_0000000000001234_01092026.pdf",
        ),
        # Out-of-window txn on 24 Apr billed on 45-day 2026-06 PDF (MUST match 2026-06 PDF)
        _mk_tx(
            "2026-04-24", "RELIANCE RETAIL", 46510.48, "Groceries & Quick Commerce",
            source_type="statement",
            source_message_id="local:2026-06_00000000005678_01062026.pdf",
        ),
        # Non-statement alert inside 2026-08 cycle (02 Jul -> 01 Aug)
        _mk_tx(
            "2026-07-15", "SWIGGY", 300.0, "Dining & Food Delivery",
            source_type="alert",
            source_message_id="gmail_msg_123",
        ),
        # Non-statement alert outside 2026-08 cycle
        _mk_tx(
            "2026-08-10", "ZOMATO", 250.0, "Dining & Food Delivery",
            source_type="alert",
            source_message_id="gmail_msg_456",
        ),
    ]

    # Empty 2026-08 statement: does NOT pull in 01 Aug WOOHOO, DOES keep in-window alert
    aug_selected = _select_cycle_txs(
        txs, stmt_month="2026-08", spend_month="2026-07",
        billing_start_day=2, match_by_pdf=True,
        pdf_filename="2026-08_0000000000001234_01082026.pdf",
    )
    assert [t["merchant_raw"] for t in aug_selected] == ["SWIGGY"]

    # 2026-09 statement pulls its pinned 01 Aug WOOHOO plus its in-window alert
    sep_selected = _select_cycle_txs(
        txs, stmt_month="2026-09", spend_month="2026-08",
        billing_start_day=2, match_by_pdf=True,
        pdf_filename="2026-09_0000000000001234_01092026.pdf",
    )
    assert sorted(t["merchant_raw"] for t in sep_selected) == ["WOOHOO IN IN", "ZOMATO"]

    # 45-day cycle 2026-06 pulls its pinned 24 Apr RELIANCE RETAIL
    jun_selected = _select_cycle_txs(
        txs, stmt_month="2026-06", spend_month="2026-05",
        billing_start_day=2, match_by_pdf=True,
        pdf_filename="2026-06_00000000005678_01062026.pdf",
    )
    assert [t["merchant_raw"] for t in jun_selected] == ["RELIANCE RETAIL"]


def test_balance_delta_earned_and_axis_rewards_policy():
    from web.reward_auditor import _derive_balance_delta_earned, _estimate_expected_rewards, _load_policies

    # Normal closing delta when statement lacks Earned column
    assert _derive_balance_delta_earned(360.0, 366.0, 0.0) == (6.0, False)
    assert _derive_balance_delta_earned(366.0, 366.0, 0.0) == (0.0, False)
    # Pool redemption: closing dropped below prev_closing
    assert _derive_balance_delta_earned(5186.0, 286.0, 0.0) == (0.0, True)
    # No preceding statement available
    assert _derive_balance_delta_earned(None, 366.0, 0.0) == (0.0, False)

    policies = _load_policies()
    txs = [
        _mk_tx("2026-06-27", "RAZ*SWIGGY", 464.0, "Dining & Food Delivery", "DEBIT", "5812"),         # floor(464/125)*2 = 6
        _mk_tx("2026-06-15", "UNIQLO INDIA", 265.0, "Departmental & Apparel", "DEBIT", "5651"),       # 10x: floor(265/125)*20 = 40
        _mk_tx("2026-06-16", "AVENUE SUPERMARTS DMART", 597.0, "Departmental & Apparel", "DEBIT"),    # DMart excl from 10x -> base: 4*2 = 8
        _mk_tx("2026-06-18", "BESCOM ELECTRICITY", 1000.0, "Utilities & Telecom", "DEBIT", "4900"),   # excluded -> 0
    ]
    pts, _, _, _ = _estimate_expected_rewards("Axis_Rewards", "2026-06", txs, policies)
    assert pts == 54.0  # 6 + 40 + 8


def test_hdfc_regalia_gold_may_2026_devaluation_and_refund_steps():
    from web.reward_auditor import _estimate_expected_rewards, _load_policies

    policies = _load_policies()
    # Pre-May 2026: 4 RP/₹150 base, 20 RP/₹150 on 5x partners (<₹150 = 0)
    pre_txs = [
        _mk_tx("2026-04-10", "LOCAL MERCHANT", 198.0, "Other"),           # 1 step of 150 -> 4
        _mk_tx("2026-04-12", "MYNTRA BANGALORE", 600.0, "Online Shopping"),  # 4 steps -> 80
    ]
    pre_pts, _, _, _ = _estimate_expected_rewards("HDFC_Regalia_Gold", "2026-04", pre_txs, policies)
    assert pre_pts == 84.0

    # Post-May 2026: 5 RP/₹200 base, 25 RP/₹200 on 5x partners (<₹200 = 0), step=200 applied to refunds too
    post_txs = [
        _mk_tx("2026-10-03", "EMI MyntraBangalore", 6159.0, "Online Shopping", "DEBIT"),   # 30 * 25 = 750
        _mk_tx("2026-10-03", "MyntraBangalore", 1326.67, "Online Shopping", "CREDIT"),     # -6 * 25 = -150
        _mk_tx("2026-10-03", "MyntraBangalore", 1055.33, "Online Shopping", "CREDIT"),     # -5 * 25 = -125
        _mk_tx("2026-10-03", "MyntraBangalore", 2990.0, "Online Shopping", "CREDIT"),      # -14 * 25 = -350
        _mk_tx("2026-10-03", "MyntraBangalore", 764.0, "Online Shopping", "CREDIT"),       # -3 * 25 = -75
        _mk_tx("2026-10-10", "SWIGGY_FOOD", 198.0, "Dining & Food Delivery", "DEBIT"),     # <200 -> 0
        _mk_tx("2026-10-25", "EMI GYFTR SMARTBUY", 4118.0, "Travel - Flights", "DEBIT"),   # 20 * 25 = 500
        _mk_tx("2026-10-29", "Demo Store", 402.0, "Other", "DEBIT"),                       # 2 * 5 = 10
    ]
    post_pts, _, _, _ = _estimate_expected_rewards("HDFC_Regalia_Gold", "2026-10", post_txs, policies)
    # Myntra net = 750 - 700 = 50; GyFTR = 500; Base = 10 -> 560
    assert post_pts == 560.0


def test_sbi_calendar_month_caps_exclusions_and_wow_sapphiro_hsbc_policies():
    from web.reward_auditor import _estimate_expected_rewards, _load_policies

    policies = _load_policies()

    # SBI post-Jul 2026: 10% cap 1500 incl. MakeMyTrip, Woohoo/CRED excluded, offline UPI dining stays 1%
    sbi_txs = [
        _mk_tx("2026-09-08", "UPI-Bharat Connect Uties", 12000.0, "Utilities & Telecom"),  # 1200
        _mk_tx("2026-09-24", "MAKEMYTRIP INDIA PRIVA IN", 4504.20, "Travel - Flights"),    # 450 -> 10% capped at 1500
        _mk_tx("2026-09-12", "UPI-Getaway", 647.0, "Wallet & UPI"),                        # 5% = 30
        _mk_tx("2026-09-27", "UPI-LOCAL VEG CAFE", 115.0, "Dining & Food Delivery"),          # offline UPI -> 1% = 1
        _mk_tx("2026-09-28", "WOOHOO IN IN", 403.0, "Online Shopping"),                    # excluded -> 0
        _mk_tx("2026-09-28", "UPI-CRED", 2865.0, "Wallet & UPI"),                          # excluded -> 0
    ]
    sbi_pts, _, _, _ = _estimate_expected_rewards("SBI_PhonePe_SELECT", "2026-09", sbi_txs, policies)
    assert sbi_pts == 1531.0  # 1500 + 30 + 1

    # SBI calendar-month cap splitting: Jun + 01 Jul each get independent 5% caps
    sbi_cal_txs = [
        _mk_tx("2026-06-20", "FLIPKART INTERNET", 40000.0, "Online Shopping"),  # Jun 5% capped at 2000
        _mk_tx("2026-07-01", "UPI-AJIO", 43105.17, "Online Shopping"),          # Jul 5% capped at 2000
    ]
    sbi_cal_pts, _, _, _ = _estimate_expected_rewards("SBI_PhonePe_SELECT", "2026-06", sbi_cal_txs, policies)
    assert sbi_cal_pts == 4000.0

    # IDFC FIRST WOW: 4 RP/₹200 pro-rata floor (0.02)
    wow_pts, _, _, _ = _estimate_expected_rewards(
        "IDFC_FIRST_WOW", "2026-05",
        [_mk_tx("2026-04-24", "RELIANCE RETAIL LTD", 46510.48, "Groceries & Quick Commerce")],
        policies,
    )
    assert wow_pts == 930.0

    # ICICI Sapphiro: 2% domestic, 4% intl, 1% util/ins, pro-rata floor
    sap_pts, _, _, _ = _estimate_expected_rewards(
        "ICICI_Sapphiro", "2026-10",
        [
            _mk_tx("2026-10-11", "FLIPKART", 4196.0, "Online Shopping"),
            _mk_tx("2026-10-12", "HOTEL TOKYO JPY", 1000.0, "Travel - Hotels"),
            _mk_tx("2026-10-13", "BESCOM", 500.0, "Utilities & Telecom"),
        ],
        policies,
    )
    assert sap_pts == 128.0  # 83 + 40 + 5

    # HSBC Live+: MCC 8062 Hospital excluded
    hsbc_pts, _, _, _ = _estimate_expected_rewards(
        "HSBC_Live_Plus", "2026-11",
        [
            _mk_tx("2026-11-05", "SWIGGY INSTAMART", 14601.0, "Groceries & Quick Commerce", "DEBIT", "5411"),  # capped 1200
            _mk_tx("2026-11-06", "APOLLO HOSPITAL", 5000.0, "Healthcare & Pharmacy", "DEBIT", "8062"),         # excl -> 0
        ],
        policies,
    )
    assert hsbc_pts == 1200.0


def test_credit_score_5factor_mix_shared_limits_dpd_and_enq_dedup(tmp_path):
    import sqlite3
    from datetime import date, timedelta
    from web.credit_bureau import (
        BureauEnquiry,
        get_credit_score_dashboard,
        parse_bureau_pdf_text,
        save_bureau_report,
    )

    recent_d1 = (date.today() - timedelta(days=30)).isoformat()
    recent_d2 = (date.today() - timedelta(days=29)).isoformat()
    ddmmyyyy_1 = f"{recent_d1[8:10]}-{recent_d1[5:7]}-{recent_d1[0:4]}"
    ddmmyyyy_2 = f"{recent_d2[8:10]}-{recent_d2[5:7]}-{recent_d2[0:4]}"
    today_ddmmyyyy = date.today().strftime("%d-%m-%Y")

    # Synthetic CIBIL with 2 shared-limit HDFC active cards, 1 active FD-backed Secured CC,
    # 1 closed Education Loan (oldest overall), and 1 DPD=30 mark on a closed card.
    cibil_text = f"""
    CIBIL REPORT
    Date: {today_ddmmyyyy}
    CIBIL SCORE
    775
    ACCOUNT INFORMATION
    HDFC BANK            Credit Card   1000000000001   Individual
    (MEMBER NAME)        (ACCOUNT TYPE) (ACCOUNT NUMBER)     (OWNERSHIP)
    ACCOUNT DETAILS
    CREDIT LIMIT         500000        RATE OF INTEREST      -
    HIGH CREDIT          40000         REPAYMENT TENURE      -
    CURRENT BALANCE      20000         EMI AMOUNT            -
    AMOUNT OVERDUE       0             ACTUAL PAYMENT AMOUNT -
    DATES
    DATE OPENED/DISBURSED 10-05-2024   DATE OF LAST PAYMENT  01-09-2026
    DATE CLOSED          -             DATE REPORTED AND CERTIFIED {today_ddmmyyyy}
    PAYMENT HISTORY(UP TO 36 MONTHS)
      MONTH/YEAR DEC NOV OCT SEP AUG JUL JUN MAY APR MAR FEB JAN
        2026    -   -   -   0   0   0   0   0   0   0   0   0
    COLLATERAL                         DEFAULT STATUS
    VALUE OF COLLATERAL  -             SUIT FILED / WILFUL DEFAULT -
    TYPE OF COLLATERAL   -             CREDIT FACILITY STATUS -

    HDFC BANK            Credit Card   1000000000002   Individual
    (MEMBER NAME)        (ACCOUNT TYPE) (ACCOUNT NUMBER)     (OWNERSHIP)
    ACCOUNT DETAILS
    CREDIT LIMIT         500000        RATE OF INTEREST      -
    HIGH CREDIT          15000         REPAYMENT TENURE      -
    CURRENT BALANCE      5000          EMI AMOUNT            -
    AMOUNT OVERDUE       0             ACTUAL PAYMENT AMOUNT -
    DATES
    DATE OPENED/DISBURSED 15-08-2025   DATE OF LAST PAYMENT  01-09-2026
    DATE CLOSED          -             DATE REPORTED AND CERTIFIED {today_ddmmyyyy}
    PAYMENT HISTORY(UP TO 36 MONTHS)
      MONTH/YEAR DEC NOV OCT SEP AUG JUL JUN MAY APR MAR FEB JAN
        2026    -   -   -   0   0   0   0   0   0   0   0   0
    COLLATERAL                         DEFAULT STATUS
    VALUE OF COLLATERAL  -             SUIT FILED / WILFUL DEFAULT -
    TYPE OF COLLATERAL   -             CREDIT FACILITY STATUS -

    DEMO BANK            Secured Credit Card 2000000000003   Individual
    (MEMBER NAME)        (ACCOUNT TYPE) (ACCOUNT NUMBER)     (OWNERSHIP)
    ACCOUNT DETAILS
    CREDIT LIMIT         100000        RATE OF INTEREST      -
    HIGH CREDIT          10000         REPAYMENT TENURE      -
    CURRENT BALANCE      5000          EMI AMOUNT            -
    AMOUNT OVERDUE       0             ACTUAL PAYMENT AMOUNT -
    DATES
    DATE OPENED/DISBURSED 01-02-2026   DATE OF LAST PAYMENT  -
    DATE CLOSED          -             DATE REPORTED AND CERTIFIED {today_ddmmyyyy}
    PAYMENT HISTORY(UP TO 36 MONTHS)
      MONTH/YEAR DEC NOV OCT SEP AUG JUL JUN MAY APR MAR FEB JAN
        2026    -   -   -   0   0   0   0   0   0   0   -   -
    COLLATERAL                         DEFAULT STATUS
    VALUE OF COLLATERAL  -             SUIT FILED / WILFUL DEFAULT -
    TYPE OF COLLATERAL   -             CREDIT FACILITY STATUS -

    STATE LOAN BANK      Education Loan 3000000000004   Individual
    (MEMBER NAME)        (ACCOUNT TYPE) (ACCOUNT NUMBER)     (OWNERSHIP)
    ACCOUNT DETAILS
    CREDIT LIMIT         -             RATE OF INTEREST      8.50
    SANCTIONED AMOUNT    600000        REPAYMENT TENURE      120
    CURRENT BALANCE      0             EMI AMOUNT            5000
    AMOUNT OVERDUE       0             ACTUAL PAYMENT AMOUNT 0
    DATES
    DATE OPENED/DISBURSED 01-08-2019   DATE OF LAST PAYMENT  01-10-2024
    DATE CLOSED          15-10-2024    DATE REPORTED AND CERTIFIED 31-10-2024
    PAYMENT HISTORY(UP TO 36 MONTHS)
      MONTH/YEAR DEC NOV OCT SEP AUG JUL JUN MAY APR MAR FEB JAN
        2024    -   -   0   0   0   0   0   0   0   0   0   0
    COLLATERAL                         DEFAULT STATUS
    VALUE OF COLLATERAL  -             SUIT FILED / WILFUL DEFAULT -
    TYPE OF COLLATERAL   -             CREDIT FACILITY STATUS -
    END OF CREDIT INFORMATION
    """

    rep_cibil, _ = parse_bureau_pdf_text(cibil_text, filename="cibil_test.pdf")
    assert rep_cibil is not None
    assert rep_cibil.total_accounts == 4
    assert rep_cibil.active_accounts == 3
    assert rep_cibil.secured_accounts == 1
    assert rep_cibil.unsecured_accounts == 2
    # Two HDFC cards share ₹5,00,000 -> deduped active limit = 5,00,000 + 1,00,000 = 6,00,000
    # Closed Education Loan (₹6L sanctioned) MUST NOT inflate revolving limit!
    assert rep_cibil.total_limit == 600000.0
    assert rep_cibil.total_balance == 30000.0
    assert rep_cibil.utilization_pct == 5.0
    assert rep_cibil.oldest_account_date == "2019-08-01"
    assert rep_cibil.oldest_active_date == "2024-05-10"
    assert rep_cibil.late_payments == 0
    assert rep_cibil.on_time_months == 35

    # Synthetic Experian with key-value CREDIT ENQUIRIES pulling the SAME bank 1 day later
    exp_text = f"""
    Experian Credit Report
    Report Created: {today_ddmmyyyy}
    YOUR EXPERIAN CREDIT SCORE
    840
    CREDIT ACCOUNT DETAILS
    SECURED CREDIT CARD     DEMO BANK                        Acct 1
      Account Number    2000000000003 Date Reported 20260909 Credit Limit Amt 1,00,000
      Date Opened       01-02-2026 Loan Type              EMI                -
      Date Closed       -       Account Status    ACTIVE  Repayment Tenure   0
      Current Balance   5,000   Principal Write-off -
      Amount Overdue    0       Settlement Amt     -
      DPD Dec Nov Oct Sep Aug Jul Jun May Apr Mar Feb Jan
      2026 0 0 0 0 0
    CREDIT ENQUIRIES
      Search Type Credit Card
      Credit Institution Name Axis Bank
      Application date {ddmmyyyy_2}
      Amount applied for 1,00,000
    CONTACTING US
    """
    rep_exp, enqs_exp = parse_bureau_pdf_text(exp_text, filename="exp_test.pdf")
    assert rep_exp is not None
    assert rep_exp.secured_accounts == 1
    assert len(enqs_exp) == 1
    assert enqs_exp[0].institution == "Axis Bank"

    # Save both reports + CIBIL enquiry for AXIS BANK 1 day earlier -> MUST dedup to 1 enquiry!
    conn = sqlite3.connect(str(tmp_path / "bureau.db"))
    conn.row_factory = sqlite3.Row
    save_bureau_report(conn, rep_cibil, [BureauEnquiry("CIBIL", recent_d1, "AXIS BANK", "Credit Card")])
    save_bureau_report(conn, rep_exp, enqs_exp)

    dash = get_credit_score_dashboard(conn)
    conn.close()

    assert dash["health"]["enquiries_6m"] == 1
    assert len(dash["enquiries"]) == 1
    assert "CIBIL" in dash["enquiries"][0]["bureau"] and "Experian" in dash["enquiries"][0]["bureau"]

    by_name = {p["name"]: p for p in dash["pillars"]}
    mix_p = by_name["Credit Mix (Secured / Unsecured)"]
    assert mix_p["value"] == "1 Secured · 2 Unsecured"
    assert mix_p["status"] == "Balanced"
    assert by_name["Credit Utilization"]["value"] == "5.0%"
    assert "2024-05-10" in by_name["Credit Age"]["tip"]


def test_recommendations_locked_to_12m_window():
    # Passing months=6 vs months=24 must produce identical annualized ROI
    r6 = client.post(
        "/api/recommendations",
        json={"monthly_salary": 180000, "itr_lakhs": 35, "preference": "hybrid", "months": 6, "mode": "baseline"},
    )
    r24 = client.post(
        "/api/recommendations",
        json={"monthly_salary": 180000, "itr_lakhs": 35, "preference": "hybrid", "months": 24, "mode": "baseline"},
    )
    assert r6.status_code == 200 and r24.status_code == 200
    d6, d24 = r6.json(), r24.json()
    if "recommendations" in d6 and "recommendations" in d24:
        assert d6["recommendations"] == d24["recommendations"]
        assert "basis_label" in d6


def test_spa_tab_routes_serve_html():
    for path in (
        "/",
        "/dashboard",
        "/journey",
        "/insights",
        "/transactions",
        "/points",
        "/reward-audit",
        "/milestones",
        "/credit-score",
        "/best-cards",
        "/connect",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} failed with {resp.status_code}"
        assert "CardLens" in resp.text
    assert client.get("/api/does-not-exist").status_code == 404


def test_cold_start_cache_without_data_dir(tmp_path):
    from web.cache_store import get_or_compute_cached

    # Brand-new clone where data/ directory does not exist yet must NOT raise OperationalError
    fresh_db = tmp_path / "nonexistent_data_dir" / "spend.db"
    assert not fresh_db.parent.exists()
    res = get_or_compute_cached(fresh_db, "cold:test", lambda: {"empty": True})
    assert res == {"empty": True}
    assert fresh_db.exists()


def test_milestones_and_monthly_caps_endpoint_and_settings(tmp_path):
    from datetime import date
    from src.models import Transaction
    from src.storage import SpendStorage
    from web.milestones import compute_milestones_dashboard, save_card_milestone_setting

    db_file = tmp_path / "ms_test.db"
    st = SpendStorage(db_file)
    st.upsert_transactions(
        [
            Transaction(
                tx_date=date(2026, 12, 10),
                bank="HSBC - Live+",
                card_last4="4102",
                merchant_raw="ZOMATO ORDER",
                merchant_clean="Zomato",
                amount=10500.0,
                tx_type="DEBIT",
                mcc="5812",
                category="Dining & Food Delivery",
                category_source="test",
                source_type="statement",
                source_message_id="ms:1",
                account_email="demo@example.com",
            ),
            Transaction(
                tx_date=date(2026, 12, 12),
                bank="HSBC - Live+",
                card_last4="4102",
                merchant_raw="JOINING FEE",
                merchant_clean="Joining Fee",
                amount=999.0,
                tx_type="DEBIT",
                mcc="5999",
                category="Other",
                category_source="test",
                source_type="statement",
                source_message_id="ms:2",
                account_email="demo@example.com",
            ),
            Transaction(
                tx_date=date(2026, 11, 20),
                bank="HDFC - Regalia Gold",
                card_last4="5501",
                merchant_raw="INDIGO AIRLINES",
                merchant_clean="IndiGo",
                amount=160000.0,
                tx_type="DEBIT",
                mcc="4511",
                category="Travel - Flights",
                category_source="test",
                source_type="statement",
                source_message_id="ms:3",
                account_email="demo@example.com",
            ),
        ]
    )
    conn = st.conn
    dash = compute_milestones_dashboard(conn, db_file, cap_offset=0, today=date(2026, 12, 20))
    assert dash["has_data"] is True

    # HSBC Live+ 10% cap: ₹10,500 / ₹12,000 -> Near Cap (87.5%), Joining Fee excluded!
    hsbc_cap = [c for c in dash["monthly_caps"] if c["card_key"] == "HSBC_Live_Plus"][0]
    assert hsbc_cap["spent"] == 10500.0
    assert hsbc_cap["status"] == "Near Cap"

    # Regalia Gold Q4 milestone: ₹160,000 / ₹150,000 -> Achieved!
    reg_card = [c for c in dash["cards"] if c["card_key"] == "HDFC_Regalia_Gold"][0]
    q_ms = [t for t in reg_card["trackers"] if t["period"] == "quarter"][0]
    assert q_ms["status"] == "Achieved ✓"

    # Toggle HSBC Live+ to LTF & Anniversary Month = May -> Waiver updates to LTF — No Fee!
    save_card_milestone_setting(conn, "HSBC_Live_Plus", anniversary_month=5, is_ltf=True)
    dash2 = compute_milestones_dashboard(conn, db_file, cap_offset=0, today=date(2026, 12, 20))
    hsbc_card2 = [c for c in dash2["cards"] if c["card_key"] == "HSBC_Live_Plus"][0]
    assert hsbc_card2["is_ltf"] is True
    assert hsbc_card2["anniversary_month"] == 5
    assert hsbc_card2["trackers"][0]["status"] == "LTF — No Fee"
    st.close()

    # Live FastAPI endpoint smoke test
    resp = client.get("/api/milestones")
    assert resp.status_code == 200
    assert "monthly_caps" in resp.json() and "cards" in resp.json()





