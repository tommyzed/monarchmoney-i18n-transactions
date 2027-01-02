from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bridge_app.services.spending_service import (
    CC_ANNUAL_FEE_CATEGORY_ID,
    CC_BENEFIT_TAG_ID,
    DE_CAPITAL_GAINS_CATEGORY_ID,
    DE_DIVIDENDS_CATEGORY_ID,
    DE_TAXABLE_INCOME_ACCOUNT_IDS,
    DE_TAXABLE_INCOME_CATEGORY_IDS,
    DE_UNEMPLOYMENT_INCOME_CATEGORY_ID,
    EXPENSE_OFFSET_CATEGORY_IDS,
    calculate_and_save_spending_report,
    calculate_coupled_us_de_taxes,
    calculate_de_dividend_tax,
    calculate_de_gkv_liability,
    calculate_de_income_tax_32a,
    calculate_de_soli,
    calculate_us_form_1116_attribution,
    calculate_us_pre_ftc_tax,
    calculate_us_residency_comparison,
    calculate_us_state_tax,
    classify_de_investment_transaction,
    classify_holding_security,
    compute_cc_fees_vs_benefits,
    fetch_and_compute_spending_report,
    is_credit_card_account,
    is_taxable_earnings_account,
    simulate_tax_impact,
)
from scripts import spending_report as spending_report_script


def test_de_taxable_income_account_ids_updated():
    expected_ids = {
        "165678505356837668",
        "165766005491385245",
        "173196443058061630",
        "189288389787664529",
        "260973476790551490",
        "260973476855563203",
        "260973477077861319",
        "260973477159650248",
    }
    removed_legacy_ids = {
        "161771648750862611",
        "161771648799097108",
        "219467442390712365",
    }

    assert DE_TAXABLE_INCOME_ACCOUNT_IDS == expected_ids
    assert DE_TAXABLE_INCOME_ACCOUNT_IDS.isdisjoint(removed_legacy_ids)
    assert (
        spending_report_script.DE_TAXABLE_INCOME_ACCOUNT_IDS
        == DE_TAXABLE_INCOME_ACCOUNT_IDS
    )
    assert DE_TAXABLE_INCOME_CATEGORY_IDS == {
        "207418185825534724",
        "169645499485667936",
    }


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        (
            {
                "id": "260973476529456064",
                "displayName": "Rollover IRA",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {
                    "name": "ira",
                    "display": "Individual Retirement Account (IRA)",
                },
            },
            False,
        ),
        (
            {
                "id": "260973476790551490",
                "displayName": "Bonds -2525",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "brokerage", "display": "Brokerage (Taxable)"},
            },
            True,
        ),
        (
            {
                "id": "260973476855563203",
                "displayName": "Gemini Stocks",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "brokerage", "display": "Brokerage (Taxable)"},
            },
            True,
        ),
        (
            {
                "id": "260973477159650248",
                "displayName": "Stocks",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "brokerage", "display": "Brokerage (Taxable)"},
            },
            True,
        ),
        (
            {
                "id": "260973477077861319",
                "displayName": "ORCL ESPP",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "stock_plan", "display": "Stock Plan"},
            },
            True,
        ),
        (
            {
                "id": "260973476909040580",
                "displayName": "Premium Savings - 3.25%",
                "type": {"name": "depository", "display": "Depository"},
                "subtype": {"name": "savings", "display": "Savings"},
            },
            True,
        ),
    ],
)
def test_is_taxable_earnings_account_etrade_classification(account, expected):
    assert is_taxable_earnings_account(account) is expected


async def test_calculate_and_save_spending_report_de_taxable_income():
    mock_categories = {
        "categories": [
            {
                "id": "169645499485667936",
                "name": "Dividends",
                "group": {"name": "Income", "type": "income"},
            },
            {
                "id": "207418185825534724",
                "name": "Capital Gains",
                "group": {"name": "Income", "type": "income"},
            },
            {
                "id": "999999",
                "name": "Interest",
                "group": {"name": "Income", "type": "income"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {
                "id": "260973477159650248",
                "displayName": "Stocks",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "brokerage", "display": "Brokerage (Taxable)"},
            },
            {
                "id": "260973476855563203",
                "displayName": "Gemini Stocks",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "brokerage", "display": "Brokerage (Taxable)"},
            },
            {
                "id": "260973476790551490",
                "displayName": "Bonds -2525",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "brokerage", "display": "Brokerage (Taxable)"},
            },
            {
                "id": "260973477077861319",
                "displayName": "ORCL ESPP",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "stock_plan", "display": "Stock Plan"},
            },
            {
                "id": "189288389787664529",
                "displayName": "Brokerage",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {"name": "brokerage", "display": "Brokerage (Taxable)"},
            },
            {
                "id": "260973476529456064",
                "displayName": "Rollover IRA",
                "type": {"name": "brokerage", "display": "Brokerage"},
                "subtype": {
                    "name": "ira",
                    "display": "Individual Retirement Account (IRA)",
                },
            },
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 0.0,
                    "sumIncome": 3524.75,
                    "savings": 3524.75,
                    "savingsRate": 1.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 8,
            "results": [
                {
                    "date": "2026-03-15",
                    "amount": 1000.50,
                    "category": {"id": "169645499485667936", "name": "Dividends"},
                    "account": {"id": "260973477159650248", "displayName": "Stocks"},
                },
                {
                    "date": "2026-04-10",
                    "amount": 500.25,
                    "category": {"id": "207418185825534724", "name": "Capital Gains"},
                    "account": {
                        "id": "260973476855563203",
                        "displayName": "Gemini Stocks",
                    },
                },
                {
                    "date": "2026-05-01",
                    "amount": 200.00,
                    "category": {"id": "169645499485667936", "name": "Dividends"},
                    "account": {
                        "id": "260973476790551490",
                        "displayName": "Bonds -2525",
                    },
                },
                {
                    "date": "2026-06-01",
                    "amount": 50.00,
                    "category": {"id": "169645499485667936", "name": "Dividends"},
                    "account": {
                        "id": "260973477077861319",
                        "displayName": "ORCL ESPP",
                    },
                },
                {
                    "date": "2026-07-01",
                    "amount": 300.00,
                    "category": {"id": "169645499485667936", "name": "Dividends"},
                    "account": {"id": "189288389787664529", "displayName": "Brokerage"},
                },
                {
                    "date": "2026-08-01",
                    "amount": 999.00,
                    "category": {"id": "169645499485667936", "name": "Dividends"},
                    "account": {
                        "id": "161771648750862611",
                        "displayName": "Legacy E*TRADE",
                    },
                },
                {
                    "date": "2026-09-01",
                    "amount": 400.00,
                    "category": {"id": "169645499485667936", "name": "Dividends"},
                    "account": {
                        "id": "260973476529456064",
                        "displayName": "Rollover IRA",
                    },
                },
                {
                    "date": "2026-10-01",
                    "amount": 75.00,
                    "category": {"id": "999999", "name": "Interest"},
                    "account": {"id": "260973477159650248", "displayName": "Stocks"},
                },
            ],
        }
    }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    with (
        patch(
            "bridge_app.services.spending_service.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "bridge_app.services.spending_service.get_monarch_client",
            new=AsyncMock(return_value=mock_mm),
        ),
    ):
        result = await calculate_and_save_spending_report(year=2026)

    assert result["status"] == "success"
    assert result["summary"]["de_taxable_income"] == 2050.75
    assert result["summary"]["taxable_earnings"] == 3124.75


async def test_calculate_and_save_spending_report_expense_offset_category_id():
    assert "261971193764397207" in EXPENSE_OFFSET_CATEGORY_IDS
    assert "261971193764397207" in spending_report_script.EXPENSE_OFFSET_CATEGORY_IDS

    mock_categories = {
        "categories": [
            {
                "id": "cat_groceries",
                "name": "Groceries",
                "group": {"id": "grp_food", "name": "Food & Dining", "type": "expense"},
            },
            {
                "id": "261971193764397207",
                "name": "Custom Offset",
                "group": {"id": "grp_other", "name": "Other", "type": "income"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {
                "id": "acc_checking",
                "displayName": "Checking",
                "type": {"name": "depository", "display": "Depository"},
                "subtype": {"name": "checking", "display": "Checking"},
            }
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 75.0,
                    "sumIncome": 0.0,
                    "savings": -75.0,
                    "savingsRate": 0.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 2,
            "results": [
                {
                    "date": "2026-05-01",
                    "amount": -100.00,
                    "category": {"id": "cat_groceries", "name": "Groceries"},
                    "account": {"id": "acc_checking", "displayName": "Checking"},
                },
                {
                    "date": "2026-05-02",
                    "amount": 25.00,
                    "category": {"id": "261971193764397207", "name": "Custom Offset"},
                    "account": {"id": "acc_checking", "displayName": "Checking"},
                },
            ],
        }
    }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    with (
        patch(
            "bridge_app.services.spending_service.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "bridge_app.services.spending_service.get_monarch_client",
            new=AsyncMock(return_value=mock_mm),
        ),
    ):
        result = await calculate_and_save_spending_report(year=2026)

    assert result["status"] == "success"
    assert result["summary"]["itemized_expense"] == 75.0
    assert result["summary"]["itemized_income"] == 0.0
    assert "Custom Offset" in result["summary"]["expense_offset_categories"]
    assert result["summary"]["category_ids"]["Custom Offset"] == "261971193764397207"
    assert "Other" not in result["summary"]["expense_offset_groups"]


def test_cc_fees_vs_benefits_constants():
    assert CC_ANNUAL_FEE_CATEGORY_ID == "261986342131876249"
    assert CC_BENEFIT_TAG_ID == "237332030317543485"
    assert spending_report_script.CC_ANNUAL_FEE_CATEGORY_ID == CC_ANNUAL_FEE_CATEGORY_ID
    assert spending_report_script.CC_BENEFIT_TAG_ID == CC_BENEFIT_TAG_ID


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        (
            {
                "id": "cc_1",
                "displayName": "Amex Platinum",
                "type": {"name": "credit", "display": "Credit Cards"},
                "subtype": {"name": "credit_card", "display": "Credit Card"},
            },
            True,
        ),
        (
            {
                "id": "cc_2",
                "displayName": "Sapphire Reserve",
                "type": {"name": "liability", "display": "Credit Card"},
                "subtype": {"name": "credit_card", "display": "Credit Card"},
            },
            True,
        ),
        (
            {
                "id": "chk_1",
                "displayName": "Checking",
                "type": {"name": "depository", "display": "Cash"},
                "subtype": {"name": "checking", "display": "Checking"},
            },
            False,
        ),
        (
            {
                "id": "brk_1",
                "displayName": "Brokerage",
                "type": {"name": "brokerage", "display": "Investments"},
                "subtype": {"name": "brokerage", "display": "Brokerage"},
            },
            False,
        ),
        ({}, False),
        (None, False),
    ],
)
def test_is_credit_card_account(account, expected):
    assert is_credit_card_account(account) is expected


def test_compute_cc_fees_vs_benefits_aggregation():
    accounts_map = {
        "cc_plat": {
            "id": "cc_plat",
            "displayName": "Amex Platinum",
            "mask": "1001",
            "institution": {"name": "American Express"},
            "type": {"name": "credit", "display": "Credit Cards"},
            "subtype": {"name": "credit_card", "display": "Credit Card"},
        },
        "cc_csr": {
            "id": "cc_csr",
            "displayName": "Chase Sapphire Reserve",
            "mask": "2002",
            "institution": {"name": "Chase"},
            "type": {"name": "credit", "display": "Credit Cards"},
            "subtype": {"name": "credit_card", "display": "Credit Card"},
        },
        "cc_nofee": {
            "id": "cc_nofee",
            "displayName": "Chase Freedom",
            "mask": "3003",
            "institution": {"name": "Chase"},
            "type": {"name": "credit", "display": "Credit Cards"},
            "subtype": {"name": "credit_card", "display": "Credit Card"},
        },
        "cc_idle": {
            "id": "cc_idle",
            "displayName": "Idle Card",
            "mask": "4004",
            "institution": {"name": "Citi"},
            "type": {"name": "credit", "display": "Credit Cards"},
            "subtype": {"name": "credit_card", "display": "Credit Card"},
        },
        "chk_main": {
            "id": "chk_main",
            "displayName": "Main Checking",
            "type": {"name": "depository", "display": "Cash"},
            "subtype": {"name": "checking", "display": "Checking"},
        },
    }

    all_txs = [
        # Amex Platinum: $695 annual fee, $200 + $150 benefits, -$25 clawback => fees 695, benefits 325, net -370
        {
            "amount": -695.0,
            "category": {"id": CC_ANNUAL_FEE_CATEGORY_ID, "name": "Annual Fee"},
            "account": {"id": "cc_plat", "displayName": "Amex Platinum"},
            "tags": None,
        },
        {
            "amount": 200.0,
            "category": {"id": "cat_travel", "name": "Travel"},
            "account": {"id": "cc_plat", "displayName": "Amex Platinum"},
            "tags": [{"id": CC_BENEFIT_TAG_ID, "name": "CC Benefit"}],
        },
        {
            "amount": 150.0,
            "category": {"id": "cat_dining", "name": "Dining"},
            "account": {"id": "cc_plat", "displayName": "Amex Platinum"},
            "tags": [{"id": CC_BENEFIT_TAG_ID, "name": "CC Benefit"}],
        },
        {
            "amount": -25.0,
            "category": {"id": "cat_dining", "name": "Dining"},
            "account": {"id": "cc_plat", "displayName": "Amex Platinum"},
            "tags": [{"id": CC_BENEFIT_TAG_ID, "name": "CC Benefit"}],
        },
        # Chase Sapphire Reserve: $550 fee, $95 fee refund => net fees 455; $50 benefit => net -405
        {
            "amount": -550.0,
            "category": {"id": CC_ANNUAL_FEE_CATEGORY_ID, "name": "Annual Fee"},
            "account": {"id": "cc_csr", "displayName": "Chase Sapphire Reserve"},
            "tags": [],
        },
        {
            "amount": 95.0,
            "category": {"id": CC_ANNUAL_FEE_CATEGORY_ID, "name": "Annual Fee"},
            "account": {"id": "cc_csr", "displayName": "Chase Sapphire Reserve"},
            "tags": [],
        },
        {
            "amount": 50.0,
            "category": {"id": "cat_travel", "name": "Travel"},
            "account": {"id": "cc_csr", "displayName": "Chase Sapphire Reserve"},
            "tags": [{"id": CC_BENEFIT_TAG_ID, "name": "CC Benefit"}],
        },
        # Chase Freedom: $0 fee, $40 benefit => net +40
        {
            "amount": 40.0,
            "category": {"id": "cat_shopping", "name": "Shopping"},
            "account": {"id": "cc_nofee", "displayName": "Chase Freedom"},
            "tags": [{"id": CC_BENEFIT_TAG_ID, "name": "CC Benefit"}],
        },
        # Idle Card: unrelated transaction should not include card
        {
            "amount": -12.0,
            "category": {"id": "cat_dining", "name": "Dining"},
            "account": {"id": "cc_idle", "displayName": "Idle Card"},
            "tags": [{"id": "other_tag", "name": "Other"}],
        },
        # Checking account: matching category & tag should be excluded
        {
            "amount": -100.0,
            "category": {"id": CC_ANNUAL_FEE_CATEGORY_ID, "name": "Annual Fee"},
            "account": {"id": "chk_main", "displayName": "Main Checking"},
            "tags": [{"id": CC_BENEFIT_TAG_ID, "name": "CC Benefit"}],
        },
    ]

    res = compute_cc_fees_vs_benefits(all_txs, accounts_map)

    assert res["annual_fee_category_id"] == CC_ANNUAL_FEE_CATEGORY_ID
    assert res["benefit_tag_id"] == CC_BENEFIT_TAG_ID
    assert res["totals"] == {
        "annual_fees": 1150.0,
        "benefits": 415.0,
        "net_value": -735.0,
        "fee_count": 3,
        "benefit_count": 5,
        "card_count": 3,
    }
    assert [c["account_id"] for c in res["cards"]] == ["cc_plat", "cc_csr", "cc_nofee"]
    assert res["cards"][0] == {
        "account_id": "cc_plat",
        "account_name": "Amex Platinum",
        "mask": "1001",
        "institution": "American Express",
        "annual_fees": 695.0,
        "benefits": 325.0,
        "net_value": -370.0,
        "fee_count": 1,
        "benefit_count": 3,
    }
    assert res["cards"][1]["annual_fees"] == 455.0
    assert res["cards"][1]["benefits"] == 50.0
    assert res["cards"][1]["net_value"] == -405.0
    assert res["cards"][1]["fee_count"] == 2
    assert res["cards"][1]["benefit_count"] == 1
    assert res["cards"][2]["annual_fees"] == 0.0
    assert res["cards"][2]["benefits"] == 40.0
    assert res["cards"][2]["net_value"] == 40.0


async def test_calculate_and_save_spending_report_includes_cc_fees_vs_benefits():
    mock_categories = {
        "categories": [
            {
                "id": CC_ANNUAL_FEE_CATEGORY_ID,
                "name": "CC Annual Fee",
                "group": {"id": "grp_fees", "name": "Financial", "type": "expense"},
            },
            {
                "id": "cat_travel",
                "name": "Travel",
                "group": {"id": "grp_travel", "name": "Travel", "type": "expense"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {
                "id": "cc_1",
                "displayName": "Sapphire Reserve",
                "mask": "4242",
                "institution": {"name": "Chase"},
                "type": {"name": "credit", "display": "Credit Cards"},
                "subtype": {"name": "credit_card", "display": "Credit Card"},
            },
            {
                "id": "chk_1",
                "displayName": "Checking",
                "type": {"name": "depository", "display": "Depository"},
                "subtype": {"name": "checking", "display": "Checking"},
            },
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 250.0,
                    "sumIncome": 0.0,
                    "savings": -250.0,
                    "savingsRate": 0.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 3,
            "results": [
                {
                    "date": "2026-02-01",
                    "amount": -550.0,
                    "category": {"id": CC_ANNUAL_FEE_CATEGORY_ID, "name": "CC Annual Fee"},
                    "account": {"id": "cc_1", "displayName": "Sapphire Reserve"},
                    "tags": [],
                },
                {
                    "date": "2026-03-01",
                    "amount": 300.0,
                    "category": {"id": "cat_travel", "name": "Travel"},
                    "account": {"id": "cc_1", "displayName": "Sapphire Reserve"},
                    "tags": [{"id": CC_BENEFIT_TAG_ID, "name": "CC Benefit"}],
                },
                {
                    "date": "2026-04-01",
                    "amount": -99.0,
                    "category": {"id": CC_ANNUAL_FEE_CATEGORY_ID, "name": "CC Annual Fee"},
                    "account": {"id": "chk_1", "displayName": "Checking"},
                    "tags": [],
                },
            ],
        }
    }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    with (
        patch(
            "bridge_app.services.spending_service.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "bridge_app.services.spending_service.get_monarch_client",
            new=AsyncMock(return_value=mock_mm),
        ),
    ):
        result = await calculate_and_save_spending_report(year=2026)

    assert result["status"] == "success"
    cc_data = result["summary"]["cc_fees_vs_benefits"]
    assert cc_data["totals"] == {
        "annual_fees": 550.0,
        "benefits": 300.0,
        "net_value": -250.0,
        "fee_count": 1,
        "benefit_count": 1,
        "card_count": 1,
    }
    assert len(cc_data["cards"]) == 1
    assert cc_data["cards"][0]["account_name"] == "Sapphire Reserve"
    assert cc_data["cards"][0]["net_value"] == -250.0


def test_spending_html_contains_cc_fees_vs_benefits_table():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert "ccFeesBenefitsCard" in html
    assert "renderCcFeesVsBenefitsTable" in html
    assert "cc_fees_vs_benefits" in html


def test_spending_html_sticky_controls_bar():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert "overflow-x: clip;" in html
    assert "top: var(--header-actual-height" in html
    assert "setupStickyControlsBar" in html


def test_de_income_tax_32a_2026_zone_continuity_and_soli():
    # Zero inside Grundfreibetrag
    assert calculate_de_income_tax_32a(12348.0, year=2026)["est_eur"] == 0.0
    assert calculate_de_income_tax_32a(12348.99, year=2026)["est_eur"] == 0.0
    assert calculate_de_income_tax_32a(12349.0, year=2026)["est_eur"] >= 0.0

    # Smooth continuity across 2026 tariff boundaries
    z2_top = calculate_de_income_tax_32a(17799.0, year=2026)["est_eur"]
    z3_start = calculate_de_income_tax_32a(17800.0, year=2026)["est_eur"]
    assert 0 <= (z3_start - z2_top) <= 1.0

    z3_top = calculate_de_income_tax_32a(69878.0, year=2026)["est_eur"]
    z4_start = calculate_de_income_tax_32a(69879.0, year=2026)["est_eur"]
    assert 0 <= (z4_start - z3_top) <= 1.0

    z4_top = calculate_de_income_tax_32a(277825.0, year=2026)["est_eur"]
    z5_start = calculate_de_income_tax_32a(277826.0, year=2026)["est_eur"]
    assert 0 <= (z5_start - z4_top) <= 1.0

    # Soli Freigrenze (20,350 EUR ESt) & 11.9% Milderungszone
    assert calculate_de_soli(20350.0, 20350.0) == 0.0
    assert calculate_de_soli(21350.0, 20350.0) == 119.0
    assert calculate_de_soli(100000.0, 20350.0) == 5500.0


def test_de_dividend_tax_year_gate():
    assert calculate_de_dividend_tax(100000.0, year=2024, usd_to_eur_rate=0.90) is None
    assert calculate_de_dividend_tax(100000.0, year=2025, usd_to_eur_rate=0.90) is None

    res_2026 = calculate_de_dividend_tax(100000.0, year=2026, usd_to_eur_rate=0.88)
    assert res_2026 is not None
    assert res_2026["tax_year"] == 2026
    assert res_2026["tariff_year"] == 2026

    res_2027 = calculate_de_dividend_tax(100000.0, year=2027, usd_to_eur_rate=0.88)
    assert res_2027 is not None
    assert res_2027["tax_year"] == 2027
    assert res_2027["tariff_year"] == 2026


def test_de_dividend_tax_scenarios():
    assert calculate_de_dividend_tax(None, year=2026, usd_to_eur_rate=0.88) is None

    zero_res = calculate_de_dividend_tax(0.0, year=2026, usd_to_eur_rate=0.88)
    assert zero_res["applied_method"] == "tax_free"
    assert zero_res["gross_tax_eur"] == 0.0
    assert zero_res["net_tax_eur"] == 0.0

    neg_res = calculate_de_dividend_tax(-500.0, year=2026, usd_to_eur_rate=0.88)
    assert neg_res["applied_method"] == "tax_free"
    assert neg_res["gross_tax_eur"] == 0.0

    # Below Grundfreibetrag after 30% TFS + €1,000 Sparer-Pauschbetrag
    low_res = calculate_de_dividend_tax(15000.0, year=2026, usd_to_eur_rate=0.88)
    assert low_res["taxable_base_eur"] == 8240.0
    assert low_res["applied_method"] == "guenstigerpruefung"
    assert low_res["gross_tax_eur"] == 0.0
    assert low_res["net_tax_eur"] == 0.0

    # Mid income ($100,000 @ 0.88 -> €88,000 gross, €60,600 taxable base): Günstigerprüfung wins
    mid_res = calculate_de_dividend_tax(100000.0, year=2026, usd_to_eur_rate=0.88)
    assert mid_res["gross_eur"] == 88000.0
    assert mid_res["teilfreistellung_exempt_eur"] == 26400.0
    assert mid_res["taxable_base_eur"] == 60600.0
    assert mid_res["applied_method"] == "guenstigerpruefung"
    assert mid_res["gross_est_eur"] == 14465.0
    assert mid_res["gross_soli_eur"] == 0.0
    assert mid_res["gross_tax_eur"] == 14465.0
    assert mid_res["us_treaty_credit_applied_eur"] == 9240.0
    assert mid_res["net_est_eur"] == 5225.0
    assert mid_res["net_soli_eur"] == 0.0
    assert mid_res["net_tax_eur"] == 5225.0

    # High income ($250,000 @ 0.88 -> €220,000 gross, €153,000 taxable base): Abgeltungsteuer wins
    high_res = calculate_de_dividend_tax(250000.0, year=2026, usd_to_eur_rate=0.88)
    assert high_res["applied_method"] == "abgeltungsteuer"
    assert high_res["gross_est_eur"] == 38250.0
    assert high_res["gross_soli_eur"] == 2103.75
    assert high_res["gross_tax_eur"] == 40353.75
    assert high_res["us_treaty_credit_applied_eur"] == 23100.0
    assert high_res["net_est_eur"] == 15150.0
    assert high_res["net_soli_eur"] == 833.25
    assert high_res["net_tax_eur"] == 15983.25

    # Credit cap ($30,000 @ 0.88 -> 10.5% credit = €2,772 > DE ESt ~€1,196): net floors at €0
    cap_res = calculate_de_dividend_tax(30000.0, year=2026, usd_to_eur_rate=0.88)
    assert cap_res["gross_tax_eur"] > 0.0
    assert cap_res["us_treaty_credit_applied_eur"] == cap_res["gross_est_eur"]
    assert cap_res["net_est_eur"] == 0.0
    assert cap_res["net_soli_eur"] == 0.0
    assert cap_res["net_tax_eur"] == 0.0


async def test_get_annual_average_rate_frankfurter():
    from bridge_app.services import currency

    currency._ANNUAL_FX_CACHE.clear()
    currency._HISTORICAL_ANNUAL_FX_CACHE.clear()

    # 1. Current year YTD average
    mock_resp_2026 = SimpleNamespace(
        json=lambda: {
            "rates": {
                "2026-01-02": {"EUR": 0.90},
                "2026-01-05": {"EUR": 0.92},
                "2026-01-06": {"EUR": 0.94},
            }
        }
    )
    fetch_mock = AsyncMock(return_value=mock_resp_2026)
    with patch.object(currency, "_fetch_with_retry", new=fetch_mock):
        res = await currency.get_annual_average_rate("USD", "EUR", 2026)
        assert res["rate"] == 0.92
        assert res["start_date"] == "2026-01-02"
        assert res["end_date"] == "2026-01-06"
        assert res["days_count"] == 3
        assert res["source"] == "frankfurter_annual_avg"
        assert res["is_fallback"] is False
        assert "2026-01-01..?" in fetch_mock.call_args[0][0]

        # Cached on second call
        res_cached = await currency.get_annual_average_rate("USD", "EUR", 2026)
        assert res_cached == res
        assert fetch_mock.call_count == 1

    # 2. Past year full range
    mock_resp_2025 = SimpleNamespace(
        json=lambda: {
            "rates": {
                "2025-01-02": {"EUR": 0.88},
                "2025-12-31": {"EUR": 0.92},
            }
        }
    )
    fetch_2025 = AsyncMock(return_value=mock_resp_2025)
    with patch.object(currency, "_fetch_with_retry", new=fetch_2025):
        res_2025 = await currency.get_annual_average_rate("USD", "EUR", 2025)
        assert res_2025["rate"] == 0.9
        assert "2025-01-01..2025-12-31" in fetch_2025.call_args[0][0]

    # 3. Empty/error fallback to get_latest_rate
    currency._ANNUAL_FX_CACHE.clear()
    with (
        patch.object(
            currency,
            "_fetch_with_retry",
            new=AsyncMock(side_effect=RuntimeError("network error")),
        ),
        patch.object(currency, "get_latest_rate", new=AsyncMock(return_value=0.915)),
    ):
        fallback_res = await currency.get_annual_average_rate("USD", "EUR", 2026)
        assert fallback_res["rate"] == 0.915
        assert fallback_res["source"] == "frankfurter_latest"
        assert fallback_res["is_fallback"] is True

    currency._ANNUAL_FX_CACHE.clear()
    currency._HISTORICAL_ANNUAL_FX_CACHE.clear()


async def test_spending_api_de_tax_estimate_year_gate():
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal
    from bridge_app.main import get_spending_report_endpoint
    from bridge_app.models import SpendingReport

    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpendingReport).where(SpendingReport.year.in_([2025, 2026])))
        db.add(
            SpendingReport(
                user_id=1,
                year=2025,
                start_date="2025-01-01",
                end_date="2025-12-31",
                summary={"de_taxable_income": 100000.0},
                sync_status="ready",
            )
        )
        db.add(
            SpendingReport(
                user_id=1,
                year=2026,
                start_date="2026-01-01",
                end_date="2026-12-31",
                summary={"de_taxable_income": 100000.0},
                sync_status="ready",
            )
        )
        await db.commit()

    fx_mock = AsyncMock(
        return_value={
            "rate": 0.88,
            "start_date": "2026-01-02",
            "end_date": "2026-12-17",
            "days_count": 245,
            "year": 2026,
            "source": "frankfurter_annual_avg",
            "is_fallback": False,
        }
    )

    dummy_request = SimpleNamespace()
    with patch("bridge_app.services.currency.get_annual_average_rate", new=fx_mock):
        async with AsyncSessionLocal() as db:
            res_2025 = await get_spending_report_endpoint(dummy_request, year=2025, db=db)
            assert res_2025["status"] == "ok"
            assert res_2025["de_tax_estimate"] is None
            assert res_2025["de_gkv_estimate"] is None
            assert fx_mock.call_count == 0

            res_2026 = await get_spending_report_endpoint(dummy_request, year=2026, db=db)
            assert res_2026["status"] == "ok"
            assert res_2026["de_gkv_estimate"] is not None
            assert res_2026["de_gkv_estimate"]["already_paid_eur"] == 2460.25
            assert res_2026["de_gkv_estimate"]["remaining_owed_eur"] > 0.0
            assert res_2026["de_tax_estimate"] is not None
            assert res_2026["de_tax_estimate"]["gkv_sonderausgaben_eur"] == 2460.25
            assert res_2026["de_tax_estimate"]["gross_tax_eur"] == 13521.0
            assert res_2026["de_tax_estimate"]["net_tax_eur"] == 4281.0
            assert fx_mock.call_count == 1


def test_de_gkv_liability_year_gate():
    assert calculate_de_gkv_liability(100000.0, year=2024, usd_to_eur_rate=0.88) is None
    assert calculate_de_gkv_liability(100000.0, year=2025, usd_to_eur_rate=0.88) is None
    assert calculate_de_gkv_liability(None, year=2026, usd_to_eur_rate=0.88) is None

    res_2026 = calculate_de_gkv_liability(50000.0, year=2026, usd_to_eur_rate=0.88)
    assert res_2026 is not None
    assert res_2026["sv_days"] == 236
    assert res_2026["already_paid_eur"] == 2460.25
    assert res_2026["is_partial_year"] is True

    res_2027 = calculate_de_gkv_liability(50000.0, year=2027, usd_to_eur_rate=0.88)
    assert res_2027 is not None
    assert res_2027["sv_days"] == 360
    assert res_2027["coverage_months"] == 12.0
    assert res_2027["already_paid_eur"] == 0.0
    assert res_2027["is_partial_year"] is False


def test_de_gkv_liability_scenarios():
    # 1. Floor scenario: $10,000 @ 0.88 -> below €1,318.33/mo floor
    floor_res = calculate_de_gkv_liability(10000.0, year=2026, usd_to_eur_rate=0.88)
    assert floor_res["is_at_floor"] is True
    assert floor_res["is_at_cap"] is False
    assert floor_res["monthly_base_eur"] == 1318.33
    assert floor_res["monthly_kv_eur"] == 220.03
    assert floor_res["monthly_pv_eur"] == 55.37
    assert floor_res["monthly_total_eur"] == 275.40
    assert floor_res["total_assessed_eur"] < 2460.25
    assert floor_res["remaining_owed_eur"] == 0.0
    assert floor_res["overpayment_eur"] > 0.0

    # 2. Mid-income scenario (~€37,264 gross)
    mid_res = calculate_de_gkv_liability(42778.79, year=2026, usd_to_eur_rate=0.871089)
    assert mid_res["is_at_floor"] is False
    assert mid_res["is_at_cap"] is False
    assert abs(mid_res["monthly_base_eur"] - 2169.49) < 0.05
    assert abs(mid_res["total_assessed_eur"] - 3565.25) < 0.50
    assert abs(mid_res["remaining_owed_eur"] - 1105.00) < 0.50
    assert mid_res["overpayment_eur"] == 0.0

    # 3. Cap scenario: $200,000 @ 0.88 -> capped at BBG €5,812.50/mo
    cap_res = calculate_de_gkv_liability(200000.0, year=2026, usd_to_eur_rate=0.88)
    assert cap_res["is_at_floor"] is False
    assert cap_res["is_at_cap"] is True
    assert cap_res["monthly_base_eur"] == 5812.50
    assert cap_res["monthly_kv_eur"] == 970.11
    assert cap_res["monthly_pv_eur"] == 244.13
    assert cap_res["monthly_total_eur"] == 1214.24
    assert cap_res["remaining_owed_eur"] > 0.0

    # 4. 2027 full-year scenario ($100,000 @ 0.88)
    y27_res = calculate_de_gkv_liability(100000.0, year=2027, usd_to_eur_rate=0.88)
    assert y27_res["sv_days"] == 360
    assert y27_res["already_paid_eur"] == 0.0
    assert y27_res["remaining_owed_eur"] == y27_res["total_assessed_eur"]


def test_de_dividend_tax_with_gkv_sonderausgaben():
    res = calculate_de_dividend_tax(
        100000.0,
        year=2026,
        usd_to_eur_rate=0.88,
        gkv_sonderausgaben_eur=2460.25,
    )
    assert res["taxable_base_eur"] == 60600.0
    assert res["gkv_sonderausgaben_eur"] == 2460.25
    assert res["prog_taxable_base_eur"] == 58139.75
    assert res["applied_method"] == "guenstigerpruefung"
    assert res["gross_est_eur"] == 13521.0
    assert res["net_tax_eur"] == 4281.0


def test_spending_html_de_tax_card_and_modal():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert "DE_TAX_MIN_YEAR = 2026" in html
    assert "usTaxModal" in html
    assert "deTaxModal" in html
    assert "combinedTaxModal" in html
    assert "deGkvModal" in html
    assert "kpi-grid-8" in html
    assert "formatEur" in html
    assert "US Tax Liability (Est.)" in html
    assert "DE Tax Liability (Est.)" in html
    assert "Total Owed (Est.)" in html
    assert "DE Health Ins. (Est.)" in html
    assert "openUsTaxModal" in html
    assert "openCombinedTaxModal" in html
    assert "openDeGkvModal" in html
    assert "gkv_sonderausgaben_eur" in html
    assert "carryforward_2025_would_help" in html
    assert '<div class="kpi-sub">≈ ${formatEur(usTax.net_tax_eur)}</div>' in html
    assert '<div class="kpi-value" style="color: #fcd34d;">${formatEur(deTax.net_tax_eur)}</div>' in html
    assert '<div class="kpi-sub">≈ ${formatCurrency(deTax.net_tax_usd)}</div>' in html
    assert "Eff. Tax Rate: ${Number(deTax.net_effective_rate).toFixed(1)}%" in html
    assert "Eff. Tax Rate: ${Number(deGkv.effective_rate).toFixed(1)}%" in html
    assert '<div class="kpi-value" style="color: #f9a8d4;">${formatCurrency(combinedTax.total_owed_usd)}</div>' in html
    assert '<div class="kpi-sub">≈ ${formatEur(combinedTax.total_owed_eur)}</div>' in html
    assert "Statutory Burden: ${formatCurrency(combinedTax.total_tax_and_gkv_usd)}" in html
    assert '<div class="kpi-sub">≈ ${formatEur(combinedTax.total_tax_and_gkv_eur)}</div>' in html
    assert "Eff. Tax Rate: ${Number(combinedTax.statutory_effective_rate).toFixed(1)}%" in html
    assert "US ${formatCurrency(combinedTax.us_net_tax_usd)} + DE" not in html
    assert html.index("${deGkvCardHtml}") < html.index("${combinedTaxCardHtml}")
    assert "TAX_KPI_EXPANDED_STORAGE_KEY" in html
    assert "getTaxKpiExpandedPref" in html
    assert "toggleTaxKpiSection" in html
    assert "taxKpiToggleBtn" in html
    assert "taxKpiPanel" in html
    assert "tax-kpi-divider-line" in html
    assert "is-collapsed" in html


def test_us_pre_ftc_tax_2026_scenarios():
    # Year gate
    assert (
        calculate_us_pre_ftc_tax(year=2025, dividends_usd=50000.0, capital_gains_usd=0.0)
        is None
    )
    y27 = calculate_us_pre_ftc_tax(year=2027, dividends_usd=50000.0, capital_gains_usd=0.0)
    assert y27 is not None
    assert y27["tax_year"] == 2027
    assert y27["tariff_year"] == 2026

    # Zero / below standard deduction ($16,100)
    zero_res = calculate_us_pre_ftc_tax(
        year=2026, dividends_usd=0.0, capital_gains_usd=0.0
    )
    assert zero_res["gross_tax_usd"] == 0.0
    low_res = calculate_us_pre_ftc_tax(
        year=2026, dividends_usd=10000.0, capital_gains_usd=5000.0, interest_usd=1000.0
    )
    assert low_res["total_taxable_income_usd"] == 0.0
    assert low_res["gross_tax_usd"] == 0.0

    # $50,000 dividends at 85% QD ($42,500) / 15% NQD ($7,500):
    # Std ded ($16,100) wipes $7,500 NQD and leaves $8,600 against QD -> $33,900 taxable QD
    # $33,900 <= $49,450 (0% QD bracket) -> $0 tax
    qd_zero = calculate_us_pre_ftc_tax(
        year=2026, dividends_usd=50000.0, capital_gains_usd=0.0
    )
    assert qd_zero["qualified_dividends_usd"] == 42500.0
    assert qd_zero["non_qualified_dividends_usd"] == 7500.0
    assert qd_zero["taxable_ordinary_usd"] == 0.0
    assert qd_zero["taxable_preferential_usd"] == 33900.0
    assert qd_zero["ordinary_tax_usd"] == 0.0
    assert qd_zero["preferential_tax_usd"] == 0.0
    assert qd_zero["niit_usd"] == 0.0
    assert qd_zero["gross_tax_usd"] == 0.0

    # Mixed Dividends ($40k) + STCG ($10k) + Interest ($5k):
    # Ord = 6,000 NQD + 10,000 STCG + 5,000 Int = 21,000; taxable ord = 4,900 @ 10% = $490
    # Pref = 34,000 QD stacked on 4,900 -> total 38,900 <= 49,450 -> $0 QD tax
    mixed = calculate_us_pre_ftc_tax(
        year=2026,
        dividends_usd=40000.0,
        capital_gains_usd=10000.0,
        interest_usd=5000.0,
    )
    assert mixed["ordinary_income_usd"] == 21000.0
    assert mixed["taxable_ordinary_usd"] == 4900.0
    assert mixed["ordinary_tax_usd"] == 490.0
    assert mixed["preferential_income_usd"] == 34000.0
    assert mixed["preferential_tax_usd"] == 0.0
    assert mixed["regular_tax_pre_ftc_usd"] == 490.0
    assert mixed["marginal_ordinary_rate"] == 0.10
    assert mixed["marginal_preferential_rate"] == 0.00

    # High income (> $200k MAGI & > $545,500 QD threshold): verify NIIT & 20% QD bracket
    high = calculate_us_pre_ftc_tax(
        year=2026,
        dividends_usd=600000.0,
        capital_gains_usd=150000.0,
        interest_usd=10000.0,
    )
    assert high["gross_income_usd"] == 760000.0
    assert high["niit_base_usd"] == 560000.0
    assert high["niit_usd"] == round(560000.0 * 0.038, 2)
    assert high["marginal_preferential_rate"] == 0.20
    assert high["gross_tax_usd"] == round(
        high["regular_tax_pre_ftc_usd"] + high["niit_usd"], 2
    )


def test_coupled_us_de_taxes_scenarios():
    # 1. Low income (0% US tax): $50,000 dividends only -> DE credit drops to €0 (not 10.5%!)
    low = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=0.88,
        us_dividends_usd=50000.0,
        us_capital_gains_usd=0.0,
        de_dividends_usd=50000.0,
        de_capital_gains_usd=0.0,
    )
    assert low is not None
    assert low["us_tax_estimate"]["gross_tax_usd"] == 0.0
    assert low["us_tax_estimate"]["net_tax_usd"] == 0.0
    assert low["de_tax_estimate"]["us_credit_source"] == "coupled_us_tax"
    assert low["de_tax_estimate"]["us_treaty_credit_applied_eur"] == 0.0
    assert low["de_tax_estimate"]["net_tax_eur"] == low["de_tax_estimate"]["gross_tax_eur"]
    assert low["us_tax_estimate"]["coupled_converged"] is True
    assert low["us_tax_estimate"]["carryforward_2025_would_help"] is False

    # 2. Mid income (dividends + STCG + interest w/ GKV Sonderausgaben)
    mid = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=0.88,
        us_dividends_usd=40000.0,
        us_capital_gains_usd=10000.0,
        us_interest_usd=5000.0,
        de_dividends_usd=40000.0,
        de_capital_gains_usd=10000.0,
        gkv_sonderausgaben_eur=2460.25,
        de_gkv_assessed_eur=3565.25,
        de_gkv_remaining_owed_eur=1105.00,
        de_gkv_already_paid_eur=2460.25,
    )
    us_mid = mid["us_tax_estimate"]
    de_mid = mid["de_tax_estimate"]
    comb_mid = mid["combined_tax_summary"]
    assert us_mid["coupled_converged"] is True
    assert us_mid["coupled_iterations"] <= 10
    # Actual US div eff rate is well under 15% (only NQD share of $490 ord tax)
    assert 0.0 < de_mid["us_actual_div_effective_rate"] < 15.0
    assert de_mid["us_credit_source"] == "coupled_us_tax"
    assert de_mid["us_treaty_credit_applied_eur"] < de_mid["gross_eur"] * 0.105
    # Accrued DE tax covers 100% of US STCG tax
    assert us_mid["ftc_cg_applied_usd"] == us_mid["us_tax_on_de_cg_usd"]
    assert comb_mid["total_tax_usd"] == round(
        us_mid["net_tax_usd"] + de_mid["net_tax_usd"], 2
    )
    assert comb_mid["total_tax_and_gkv_eur"] == round(
        comb_mid["total_tax_eur"] + 3565.25, 2
    )
    assert comb_mid["total_owed_eur"] == round(comb_mid["total_tax_eur"] + 1105.00, 2)
    assert comb_mid["total_owed_usd"] == round(
        comb_mid["total_tax_usd"] + round(1105.00 / 0.88, 2), 2
    )
    assert comb_mid["statutory_effective_rate"] == round(
        (comb_mid["total_tax_and_gkv_usd"] / comb_mid["gross_us_income_usd"]) * 100.0, 2
    )
    assert comb_mid["statutory_effective_rate"] > comb_mid["combined_effective_rate"]

    # 3. 2025 Carryforward headroom scenario: high ordinary interest + moderate DE STCG
    #    US marginal rate on STCG reaches 22%/24%, while DE effective rate under Günstigerprüfung
    #    with Grundfreibetrag + GKV is much lower -> shortfall > 0.
    cf = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=0.88,
        us_dividends_usd=0.0,
        us_capital_gains_usd=35000.0,
        us_interest_usd=120000.0,
        de_dividends_usd=0.0,
        de_capital_gains_usd=35000.0,
        gkv_sonderausgaben_eur=2460.25,
    )
    us_cf = cf["us_tax_estimate"]
    assert us_cf["carryforward_2025_would_help"] is True
    assert us_cf["ftc_carryforward_headroom_usd"] > 0.0
    assert us_cf["ftc_cg_headroom_usd"] > 0.0
    assert us_cf["coupled_converged"] is True

    # 4. High income (> $200k MAGI, > 15% US div tax, NIIT, DE Abgeltungsteuer)
    high = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=0.88,
        us_dividends_usd=400000.0,
        us_capital_gains_usd=300000.0,
        de_dividends_usd=400000.0,
        de_capital_gains_usd=300000.0,
    )
    us_hi = high["us_tax_estimate"]
    de_hi = high["de_tax_estimate"]
    assert de_hi["applied_method"] == "abgeltungsteuer"
    assert us_hi["niit_usd"] > 0.0
    # NIIT cannot be offset by Form 1116 FTC
    assert us_hi["net_tax_usd"] >= us_hi["niit_usd"]
    # Effective US tax on dividends > 15% triggers Bite-3 re-sourcing & caps DE US credit at 15% * 70%
    assert us_hi["ftc_div_limit_usd"] > 0.0
    assert us_hi["ftc_div_applied_usd"] > 0.0
    expected_de_div_credit_cap = round(400000.0 * 0.15 * 0.88 * 0.70, 2)
    assert de_hi["us_treaty_credit_max_eur"] == expected_de_div_credit_cap
    assert us_hi["coupled_converged"] is True


async def test_calculate_and_save_spending_report_persists_tax_breakdowns():
    de_acc_id = next(iter(DE_TAXABLE_INCOME_ACCOUNT_IDS))
    mock_categories = {
        "categories": [
            {
                "id": DE_DIVIDENDS_CATEGORY_ID,
                "name": "Dividends",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": DE_CAPITAL_GAINS_CATEGORY_ID,
                "name": "Capital Gains",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": "cat_interest",
                "name": "Interest",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": "cat_pay",
                "name": "Paychecks",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {
                "id": de_acc_id,
                "displayName": "Taxable Brokerage",
                "type": {"name": "brokerage", "display": "Investments"},
                "subtype": {"name": "brokerage", "display": "Brokerage"},
            },
            {
                "id": "hysa_1",
                "displayName": "HYSA",
                "type": {"name": "depository", "display": "Cash"},
                "subtype": {"name": "savings", "display": "Savings"},
            },
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 0.0,
                    "sumIncome": 65000.0,
                    "savings": 65000.0,
                    "savingsRate": 1.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 5,
            "results": [
                {
                    "date": "2026-03-01",
                    "amount": 40000.0,
                    "category": {"id": DE_DIVIDENDS_CATEGORY_ID, "name": "Dividends"},
                    "account": {"id": de_acc_id, "displayName": "Taxable Brokerage"},
                    "tags": [],
                },
                {
                    "date": "2026-04-01",
                    "amount": 10000.0,
                    "category": {"id": DE_CAPITAL_GAINS_CATEGORY_ID, "name": "Capital Gains"},
                    "account": {"id": de_acc_id, "displayName": "Taxable Brokerage"},
                    "tags": [],
                },
                {
                    "date": "2026-05-01",
                    "amount": 5000.0,
                    "category": {"id": "cat_interest", "name": "Interest"},
                    "account": {"id": "hysa_1", "displayName": "HYSA"},
                    "tags": [],
                },
                {
                    "date": "2026-06-01",
                    "amount": 2000.0,
                    "category": {"id": DE_DIVIDENDS_CATEGORY_ID, "name": "Dividends"},
                    "account": {"id": "hysa_1", "displayName": "HYSA"},
                    "tags": [],
                },
                {
                    "date": "2026-07-01",
                    "amount": 8000.0,
                    "category": {"id": "cat_pay", "name": "Paychecks"},
                    "account": {"id": "hysa_1", "displayName": "HYSA"},
                    "tags": [],
                },
            ],
        }
    }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    with (
        patch(
            "bridge_app.services.spending_service.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "bridge_app.services.spending_service.get_monarch_client",
            new=AsyncMock(return_value=mock_mm),
        ),
    ):
        result = await calculate_and_save_spending_report(year=2026)

    assert result["status"] == "success"
    summary = result["summary"]
    assert summary["taxable_earnings"] == 65000.0
    assert summary["de_taxable_income"] == 50000.0
    assert summary["taxable_earnings_breakdown"] == {
        "dividends": 42000.0,
        "capital_gains": 10000.0,
        "interest": 5000.0,
        "wages_bonus": 8000.0,
    }
    assert summary["de_progression_income_usd"] == 0.0
    assert summary["de_taxable_income_breakdown"] == {
        "dividends": 40000.0,
        "capital_gains": 10000.0,
        "equity_fund_dividends": 40000.0,
        "bond_fund_dividends": 0.0,
        "stock_dividends": 0.0,
        "equity_fund_capital_gains": 10000.0,
        "bond_fund_capital_gains": 0.0,
        "stock_capital_gains": 0.0,
        "wages_bonus": 0.0,
        "wages_bonus_gross_eur": 0.0,
        "lohnsteuer_withheld_eur": 0.0,
        "progression_income_usd": 0.0,
    }


async def test_spending_api_coupled_us_de_tax_estimates():
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal
    from bridge_app.main import get_spending_report_endpoint
    from bridge_app.models import SpendingReport

    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpendingReport).where(SpendingReport.year.in_([2025, 2026])))
        db.add(
            SpendingReport(
                user_id=1,
                year=2025,
                start_date="2025-01-01",
                end_date="2025-12-31",
                summary={
                    "de_taxable_income": 50000.0,
                    "taxable_earnings": 55000.0,
                    "taxable_earnings_breakdown": {
                        "dividends": 40000.0,
                        "capital_gains": 10000.0,
                        "interest": 5000.0,
                        "wages_bonus": 0.0,
                    },
                    "de_taxable_income_breakdown": {
                        "dividends": 40000.0,
                        "capital_gains": 10000.0,
                    },
                },
                sync_status="ready",
            )
        )
        db.add(
            SpendingReport(
                user_id=1,
                year=2026,
                start_date="2026-01-01",
                end_date="2026-12-31",
                summary={
                    "de_taxable_income": 50000.0,
                    "taxable_earnings": 55000.0,
                    "taxable_earnings_breakdown": {
                        "dividends": 40000.0,
                        "capital_gains": 10000.0,
                        "interest": 5000.0,
                        "wages_bonus": 0.0,
                    },
                    "de_taxable_income_breakdown": {
                        "dividends": 40000.0,
                        "capital_gains": 10000.0,
                    },
                },
                sync_status="ready",
            )
        )
        await db.commit()

    fx_mock = AsyncMock(
        return_value={
            "rate": 0.88,
            "start_date": "2026-01-02",
            "end_date": "2026-12-17",
            "days_count": 245,
            "year": 2026,
            "source": "frankfurter_annual_avg",
            "is_fallback": False,
        }
    )

    dummy_request = SimpleNamespace()
    with patch("bridge_app.services.currency.get_annual_average_rate", new=fx_mock):
        async with AsyncSessionLocal() as db:
            res_2025 = await get_spending_report_endpoint(dummy_request, year=2025, db=db)
            assert res_2025["us_tax_estimate"] is None
            assert res_2025["de_tax_estimate"] is None
            assert res_2025["combined_tax_summary"] is None
            assert fx_mock.call_count == 0

            res_2026 = await get_spending_report_endpoint(dummy_request, year=2026, db=db)
            assert res_2026["us_tax_estimate"] is not None
            assert res_2026["de_tax_estimate"] is not None
            assert res_2026["combined_tax_summary"] is not None
            assert res_2026["de_tax_estimate"]["us_credit_source"] == "coupled_us_tax"
            assert res_2026["combined_tax_summary"]["total_tax_usd"] == round(
                res_2026["us_tax_estimate"]["net_tax_usd"]
                + res_2026["de_tax_estimate"]["net_tax_usd"],
                2,
            )
            assert res_2026["combined_tax_summary"]["total_owed_usd"] == round(
                res_2026["combined_tax_summary"]["total_tax_usd"]
                + res_2026["de_gkv_estimate"]["remaining_owed_usd"],
                2,
            )
            assert res_2026["combined_tax_summary"]["total_owed_usd"] < res_2026["combined_tax_summary"]["total_tax_and_gkv_usd"]
            assert res_2026["combined_tax_summary"]["statutory_effective_rate"] > res_2026["combined_tax_summary"]["combined_effective_rate"]
            assert fx_mock.call_count == 1


async def test_script_fetch_spending_report_retries_paginated_timeout():
    mock_categories = {
        "categories": [
            {
                "id": "cat_exp",
                "name": "Groceries",
                "group": {"id": "grp_exp", "name": "Food", "type": "expense"},
            }
        ]
    }
    mock_accounts = {"accounts": []}
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": -300.0,
                    "sumIncome": 0.0,
                    "savings": -300.0,
                    "savingsRate": 0.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }

    attempts_by_offset: dict[int, int] = {}

    async def fake_get_transactions(
        start_date, end_date, hidden_from_reports, limit, offset
    ):
        attempts_by_offset[offset] = attempts_by_offset.get(offset, 0) + 1
        if offset == 100 and attempts_by_offset[offset] == 1:
            raise TimeoutError()
        return {
            "allTransactions": {
                "totalCount": 250,
                "results": [
                    {
                        "date": "2026-06-01",
                        "amount": -100.0,
                        "category": {"id": "cat_exp", "name": "Groceries"},
                        "account": {"id": "acc_1", "displayName": "Checking"},
                        "tags": [],
                    }
                ],
            }
        }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=fake_get_transactions,
    )

    with (
        patch(
            "scripts.spending_report.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "scripts.spending_report.get_monarch_client",
            new=AsyncMock(return_value=mock_mm),
        ),
        patch("bridge_app.services.spending_service.asyncio.sleep", new=AsyncMock()),
    ):
        result = await spending_report_script.fetch_spending_report(
            start_date="2026-01-01",
            end_date="2026-12-31",
            save_db=False,
        )

    assert attempts_by_offset[0] == 1
    assert attempts_by_offset[100] == 2
    assert attempts_by_offset[200] == 1
    assert result["total_transactions"] == 3
    assert result["itemized_summary"]["total_expense"] == 300.0


async def test_fetch_and_compute_spending_report_enforces_page_concurrency():
    import asyncio as _asyncio
    from bridge_app.services.spending_service import fetch_and_compute_spending_report

    mock_categories = {"categories": []}
    mock_accounts = {"accounts": []}
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 0.0,
                    "sumIncome": 0.0,
                    "savings": 0.0,
                    "savingsRate": 0.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }

    in_flight = 0
    max_in_flight = 0
    page_concurrency = 3
    total_count = 1200

    async def fake_get_transactions(
        start_date, end_date, hidden_from_reports, limit, offset
    ):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await _asyncio.sleep(0.01)
        in_flight -= 1
        return {
            "allTransactions": {
                "totalCount": total_count,
                "results": [
                    {
                        "date": "2026-01-01",
                        "amount": -1.0,
                        "category": {},
                        "account": {},
                        "tags": [],
                    }
                ],
            }
        }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=fake_get_transactions,
    )

    computed = await fetch_and_compute_spending_report(
        mock_mm,
        start_date="2026-01-01",
        end_date="2026-12-31",
        include_hidden=False,
        page_concurrency=page_concurrency,
    )

    assert computed["total_transactions"] == 12
    assert max_in_flight <= page_concurrency
    assert max_in_flight > 1


async def test_script_fetch_spending_report_save_db_persists_tax_breakdowns():
    from sqlalchemy.future import select
    from bridge_app.database import AsyncSessionLocal
    from bridge_app.models import SpendingReport

    de_acc_id = next(iter(DE_TAXABLE_INCOME_ACCOUNT_IDS))
    mock_categories = {
        "categories": [
            {
                "id": DE_DIVIDENDS_CATEGORY_ID,
                "name": "Dividends",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": DE_CAPITAL_GAINS_CATEGORY_ID,
                "name": "Capital Gains",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": "cat_interest",
                "name": "Interest",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": "cat_pay",
                "name": "Paychecks",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {
                "id": de_acc_id,
                "displayName": "Taxable Brokerage",
                "type": {"name": "brokerage", "display": "Investments"},
                "subtype": {"name": "brokerage", "display": "Brokerage"},
            },
            {
                "id": "hysa_1",
                "displayName": "HYSA",
                "type": {"name": "depository", "display": "Cash"},
                "subtype": {"name": "savings", "display": "Savings"},
            },
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 0.0,
                    "sumIncome": 15000.0,
                    "savings": 15000.0,
                    "savingsRate": 1.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 4,
            "results": [
                {
                    "date": "2026-03-01",
                    "amount": 5000.0,
                    "category": {"id": DE_DIVIDENDS_CATEGORY_ID, "name": "Dividends"},
                    "account": {"id": de_acc_id, "displayName": "Taxable Brokerage"},
                    "tags": [],
                },
                {
                    "date": "2026-04-01",
                    "amount": 3000.0,
                    "category": {"id": DE_CAPITAL_GAINS_CATEGORY_ID, "name": "Capital Gains"},
                    "account": {"id": de_acc_id, "displayName": "Taxable Brokerage"},
                    "tags": [],
                },
                {
                    "date": "2026-05-01",
                    "amount": 2000.0,
                    "category": {"id": "cat_interest", "name": "Interest"},
                    "account": {"id": "hysa_1", "displayName": "HYSA"},
                    "tags": [],
                },
                {
                    "date": "2026-06-01",
                    "amount": 5000.0,
                    "category": {"id": "cat_pay", "name": "Paychecks"},
                    "account": {"id": "hysa_1", "displayName": "HYSA"},
                    "tags": [],
                },
            ],
        }
    }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    with (
        patch(
            "scripts.spending_report.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "scripts.spending_report.get_monarch_client",
            new=AsyncMock(return_value=mock_mm),
        ),
    ):
        result = await spending_report_script.fetch_spending_report(
            start_date="2026-01-01",
            end_date="2026-12-31",
            save_db=True,
        )

    assert result["itemized_summary"]["taxable_earnings_breakdown"] == {
        "dividends": 5000.0,
        "capital_gains": 3000.0,
        "interest": 2000.0,
        "wages_bonus": 5000.0,
    }
    assert result["itemized_summary"]["de_progression_income_usd"] == 0.0
    assert result["itemized_summary"]["de_taxable_income_breakdown"] == {
        "dividends": 5000.0,
        "capital_gains": 3000.0,
        "equity_fund_dividends": 5000.0,
        "bond_fund_dividends": 0.0,
        "stock_dividends": 0.0,
        "equity_fund_capital_gains": 3000.0,
        "bond_fund_capital_gains": 0.0,
        "stock_capital_gains": 0.0,
        "wages_bonus": 0.0,
        "wages_bonus_gross_eur": 0.0,
        "lohnsteuer_withheld_eur": 0.0,
        "progression_income_usd": 0.0,
    }

    async with AsyncSessionLocal() as db:
        res = await db.execute(
            select(SpendingReport)
            .where(SpendingReport.year == 2026)
            .order_by(SpendingReport.updated_at.desc())
        )
        saved = res.scalars().first()
        assert saved is not None
        assert saved.summary["taxable_earnings_breakdown"] == {
            "dividends": 5000.0,
            "capital_gains": 3000.0,
            "interest": 2000.0,
            "wages_bonus": 5000.0,
        }
        assert saved.summary["de_progression_income_usd"] == 0.0
        assert saved.summary["de_taxable_income_breakdown"] == {
            "dividends": 5000.0,
            "capital_gains": 3000.0,
            "equity_fund_dividends": 5000.0,
            "bond_fund_dividends": 0.0,
            "stock_dividends": 0.0,
            "equity_fund_capital_gains": 3000.0,
            "bond_fund_capital_gains": 0.0,
            "stock_capital_gains": 0.0,
            "wages_bonus": 0.0,
            "wages_bonus_gross_eur": 0.0,
            "lohnsteuer_withheld_eur": 0.0,
            "progression_income_usd": 0.0,
        }


def test_monarch_default_timeout_and_env_override(monkeypatch):
    from monarchmoney import MonarchMoney
    from bridge_app.services.monarch import (
        DEFAULT_MONARCH_TIMEOUT,
        _get_monarch_timeout,
    )

    assert DEFAULT_MONARCH_TIMEOUT == 30
    assert MonarchMoney().timeout == 30

    monkeypatch.delenv("MONARCH_API_TIMEOUT", raising=False)
    assert _get_monarch_timeout() == 30

    monkeypatch.setenv("MONARCH_API_TIMEOUT", "60")
    assert _get_monarch_timeout() == 60

    monkeypatch.setenv("MONARCH_API_TIMEOUT", "abc")
    assert _get_monarch_timeout() == 30

    monkeypatch.setenv("MONARCH_API_TIMEOUT", "0")
    assert _get_monarch_timeout() == 30

    monkeypatch.setenv("MONARCH_API_TIMEOUT", "-5")
    assert _get_monarch_timeout() == 30


async def test_fetch_and_compute_spending_report_logs_progress_and_retry_offset(caplog):
    import logging
    from bridge_app.services.spending_service import fetch_and_compute_spending_report

    mock_categories = {
        "categories": [
            {
                "id": "cat_exp",
                "name": "Groceries",
                "group": {"id": "grp_exp", "name": "Food", "type": "expense"},
            }
        ]
    }
    mock_accounts = {"accounts": []}
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": -300.0,
                    "sumIncome": 0.0,
                    "savings": -300.0,
                    "savingsRate": 0.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }

    attempts_by_offset: dict[int, int] = {}

    async def fake_get_transactions(
        start_date, end_date, hidden_from_reports, limit, offset
    ):
        attempts_by_offset[offset] = attempts_by_offset.get(offset, 0) + 1
        if offset == 100 and attempts_by_offset[offset] == 1:
            raise TimeoutError()
        return {
            "allTransactions": {
                "totalCount": 250,
                "results": [
                    {
                        "date": "2026-06-01",
                        "amount": -100.0,
                        "category": {"id": "cat_exp", "name": "Groceries"},
                        "account": {"id": "acc_1", "displayName": "Checking"},
                        "tags": [],
                    }
                ],
            }
        }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=fake_get_transactions,
    )

    with (
        caplog.at_level(logging.INFO, logger="spending_service"),
        patch("bridge_app.services.spending_service.asyncio.sleep", new=AsyncMock()),
    ):
        await fetch_and_compute_spending_report(
            mock_mm,
            start_date="2026-01-01",
            end_date="2026-12-31",
            include_hidden=False,
        )

    messages = [r.getMessage() for r in caplog.records]
    assert any("Fetched metadata" in m for m in messages)
    assert any("(offset=100)" in m and "attempt 1/4 failed: TimeoutError" in m for m in messages)
    assert any("Fetched page 2/3 (offset=100)" in m for m in messages)
    assert any("Fetched page 3/3 (offset=200)" in m for m in messages)
    assert any("Aggregated 3 transactions" in m for m in messages)


async def test_script_parse_args_debug_and_logs_lifecycle(caplog):
    import logging

    assert spending_report_script.parse_args([]).debug is False
    assert spending_report_script.parse_args(["--debug"]).debug is True

    mock_mm = SimpleNamespace(
        timeout=30,
        get_transaction_categories=AsyncMock(return_value={"categories": []}),
        get_accounts=AsyncMock(return_value={"accounts": []}),
        get_cashflow=AsyncMock(return_value={"summary": [], "byCategoryGroup": []}),
        get_transactions=AsyncMock(
            return_value={"allTransactions": {"totalCount": 0, "results": []}}
        ),
    )

    with (
        caplog.at_level(logging.INFO, logger="spending_report"),
        patch(
            "scripts.spending_report.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "scripts.spending_report.get_monarch_client",
            new=AsyncMock(return_value=mock_mm),
        ),
    ):
        await spending_report_script.fetch_spending_report(
            start_date="2026-01-01",
            end_date="2026-12-31",
            save_db=False,
        )

    messages = [r.getMessage() for r in caplog.records]
    assert any("Starting spending report run" in m for m in messages)
    assert any("Monarch client ready" in m and "timeout=30s" in m for m in messages)
    assert any("Completed spending report run" in m for m in messages)


def test_simulate_tax_impact_stcg_stock_1000():
    # 1. Zero-event baseline matches calculate_coupled_us_de_taxes and calculate_de_gkv_liability
    base_us = {
        "dividends": 40000.0,
        "capital_gains": 10000.0,
        "interest": 5000.0,
        "wages_bonus": 0.0,
    }
    base_de = {
        "dividends": 40000.0,
        "capital_gains": 10000.0,
    }
    rate = 0.88
    coupled = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=rate,
        us_dividends_usd=40000.0,
        us_capital_gains_usd=10000.0,
        us_interest_usd=5000.0,
        de_dividends_usd=40000.0,
        de_capital_gains_usd=10000.0,
        gkv_sonderausgaben_eur=2460.25,
    )
    gkv = calculate_de_gkv_liability(50000.0, year=2026, usd_to_eur_rate=rate)

    zero_sim = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        events=[],
    )
    assert zero_sim is not None
    assert zero_sim["baseline"]["converged"] is True
    assert abs(zero_sim["baseline"]["us_net_tax_usd"] - coupled["us_tax_estimate"]["net_tax_usd"]) <= 0.01
    assert abs(zero_sim["baseline"]["de_net_tax_eur"] - coupled["de_tax_estimate"]["net_tax_eur"]) <= 0.01
    assert abs(zero_sim["baseline"]["gkv_total_assessed_eur"] - gkv["total_assessed_eur"]) <= 0.01
    assert all(v == 0.0 for v in zero_sim["delta"].values())

    # 2. +$1,000 STCG stock (0% DE TFS) vs +$1,000 STCG equity ETF (30% DE TFS)
    stock_sim = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        events=[{"event_type": "stcg_stock", "amount": 1000.0, "currency": "USD"}],
    )
    etf_sim = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        events=[{"event_type": "stcg_etf", "amount": 1000.0, "currency": "USD"}],
    )
    assert stock_sim["projected"]["converged"] is True
    assert etf_sim["projected"]["converged"] is True
    assert stock_sim["delta"]["de_net_tax_eur"] > etf_sim["delta"]["de_net_tax_eur"]
    assert stock_sim["delta"]["gkv_total_assessed_eur"] > etf_sim["delta"]["gkv_total_assessed_eur"]
    # Adding +$1,000 STCG lifts taxable ordinary income; DE FTC offsets the STCG slice
    # while US net tax rises slightly on the existing non-credited ordinary income (interest/NQD).
    assert stock_sim["delta"]["us_ftc_applied_usd"] > 0.0
    assert stock_sim["delta"]["us_net_tax_usd"] == round(
        stock_sim["delta"]["us_gross_tax_usd"] - stock_sim["delta"]["us_ftc_applied_usd"],
        2,
    )
    assert stock_sim["net_keep_home_usd"] == round(
        1000.0 - stock_sim["delta"]["total_statutory_usd"], 2
    )

    # 3. QD 0% -> 15% bump-zone insight when ordinary income crosses the $49,450 threshold
    bump_sim = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 50000.0,  # $42,500 QD + $7,500 NQD
            "capital_gains": 0.0,
            "interest": 15000.0,  # Ord = $22,500 -> taxable ord = $6,400 -> total = $48,900 (< $49,450)
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 50000.0, "capital_gains": 0.0},
        events=[{"event_type": "stcg_stock", "amount": 2000.0, "currency": "USD"}],
    )
    assert bump_sim["delta"]["us_preferential_tax_usd"] > 0.0
    assert any("Bump Zone" in msg for msg in bump_sim["insights"])


def test_simulate_tax_impact_gkv_bbg_cap_and_self_employment():
    rate = 0.88
    # 1. Above BBG cap (€5,812.50/mo -> €69,750/yr assessable after 30% TFS -> ~$113,500+ ETF)
    cap_sim = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 200000.0,
            "capital_gains": 0.0,
            "interest": 0.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 200000.0, "capital_gains": 0.0},
        events=[{"event_type": "stcg_stock", "amount": 5000.0, "currency": "USD"}],
    )
    assert cap_sim["baseline"]["gkv_is_at_cap"] is True
    assert cap_sim["delta"]["gkv_total_assessed_eur"] == 0.0
    assert any("BBG Cap" in msg for msg in cap_sim["insights"])

    # 2. German self-employment (€15,000 EUR): progressive § 32a on DE side (+€27 gross ESt above
    #    Grundfreibetrag after GKV deduction); higher US tax on existing dividends raises DE's US
    #    credit (lowering DE net tax), while MAGI lift exposes more existing dividend NII to NIIT.
    se_sim = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 220000.0,
            "capital_gains": 0.0,
            "interest": 0.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 220000.0, "capital_gains": 0.0},
        events=[
            {"event_type": "de_self_employment", "amount": 15000.0, "currency": "EUR"}
        ],
    )
    assert se_sim["projected"]["converged"] is True
    assert abs(se_sim["event_total_usd"] - (15000.0 / rate)) < 0.05
    assert se_sim["delta"]["de_gross_tax_eur"] == 27.0
    assert se_sim["delta"]["de_us_credit_applied_eur"] > 0.0
    assert se_sim["delta"]["total_tax_usd"] > 0.0
    assert abs(se_sim["delta"]["us_niit_usd"] - round((15000.0 / rate) * 0.038, 2)) < 0.05
    assert any("Self-Employment" in msg for msg in se_sim["insights"])

    # Pure SE income with zero NII produces $0 NIIT
    se_only_sim = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 0.0,
            "capital_gains": 0.0,
            "interest": 0.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 0.0, "capital_gains": 0.0},
        events=[
            {"event_type": "de_self_employment", "amount": 250000.0, "currency": "EUR"}
        ],
    )
    assert se_only_sim["delta"]["us_niit_usd"] == 0.0
    assert se_only_sim["delta"]["de_net_tax_eur"] > 0.0

    # 3. Year gate & validation
    assert (
        simulate_tax_impact(
            year=2025,
            usd_to_eur_rate=rate,
            baseline_us_breakdown={},
            baseline_de_breakdown={},
            events=[],
        )
        is None
    )
    with pytest.raises(ValueError):
        simulate_tax_impact(
            year=2026,
            usd_to_eur_rate=rate,
            baseline_us_breakdown={},
            baseline_de_breakdown={},
            events=[{"event_type": "unknown", "amount": 100.0, "currency": "USD"}],
        )
    with pytest.raises(ValueError):
        simulate_tax_impact(
            year=2026,
            usd_to_eur_rate=rate,
            baseline_us_breakdown={},
            baseline_de_breakdown={},
            events=[{"event_type": "interest", "amount": -50.0, "currency": "USD"}],
        )


async def test_spending_api_tax_simulator_endpoint():
    from fastapi import HTTPException
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal
    from bridge_app.main import (
        TaxSimulatorEvent,
        TaxSimulatorRequest,
        tax_simulator_endpoint,
    )
    from bridge_app.models import SpendingReport

    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpendingReport).where(SpendingReport.year.in_([2025, 2026])))
        db.add(
            SpendingReport(
                user_id=1,
                year=2026,
                start_date="2026-01-01",
                end_date="2026-12-31",
                summary={
                    "de_taxable_income": 50000.0,
                    "taxable_earnings": 55000.0,
                    "taxable_earnings_breakdown": {
                        "dividends": 40000.0,
                        "capital_gains": 10000.0,
                        "interest": 5000.0,
                        "wages_bonus": 0.0,
                    },
                    "de_taxable_income_breakdown": {
                        "dividends": 40000.0,
                        "capital_gains": 10000.0,
                    },
                },
                sync_status="ready",
            )
        )
        await db.commit()

    fx_mock = AsyncMock(
        return_value={
            "rate": 0.88,
            "start_date": "2026-01-02",
            "end_date": "2026-12-17",
            "days_count": 245,
            "year": 2026,
            "source": "frankfurter_annual_avg",
            "is_fallback": False,
        }
    )
    dummy_request = SimpleNamespace()
    with patch("bridge_app.services.currency.get_annual_average_rate", new=fx_mock):
        async with AsyncSessionLocal() as db:
            res = await tax_simulator_endpoint(
                TaxSimulatorRequest(
                    year=2026,
                    events=[
                        TaxSimulatorEvent(
                            event_type="stcg_stock", amount=1000.0, currency="USD"
                        )
                    ],
                ),
                dummy_request,
                db=db,
            )
            assert res["status"] == "ok"
            assert res["event_total_usd"] == 1000.0
            assert "baseline" in res and "projected" in res and "delta" in res
            assert isinstance(res["insights"], list)

            with pytest.raises(HTTPException) as exc_2025:
                await tax_simulator_endpoint(
                    TaxSimulatorRequest(
                        year=2025,
                        events=[
                            TaxSimulatorEvent(
                                event_type="stcg_stock", amount=1000.0, currency="USD"
                            )
                        ],
                    ),
                    dummy_request,
                    db=db,
                )
            assert exc_2025.value.status_code == 400


def test_spending_html_tax_simulator_modal():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert "taxSimModal" in html
    assert "openTaxSimModal" in html
    assert "runTaxSimulation" in html
    assert "/api/spending/tax-simulator" in html
    assert "stcg_stock" in html
    assert "ltcg_stock" in html
    assert "stcg_etf" in html
    assert "ltcg_etf" in html
    assert "stcg_bond_fund" in html
    assert "ltcg_bond_fund" in html
    assert "stcl_stock" not in html
    assert "ltcl_stock" not in html
    assert "stcl_etf" not in html
    assert "ltcl_etf" not in html
    assert "stcl_bond_fund" not in html
    assert "ltcl_bond_fund" not in html
    assert "de_self_employment" in html
    assert "tax_shield_pct" in html
    assert "Loss Carryforward" in html
    assert "openTaxSimGuideBtn" in html
    assert "taxSimGuideModal" in html
    assert "openTaxSimGuideModal" in html
    assert "closeTaxSimGuideModal" in html
    assert "Aktienverlusttopf" in html
    assert "Tax What-If" in html


def test_simulate_tax_impact_capital_losses_us_and_de_buckets():
    rate = 0.88

    # Scenario A: -$4,000 ltcl_stock with $10,000 baseline individual stock gain
    with_gain = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 10000.0,
            "interest": 5000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={
            "equity_fund_dividends": 40000.0,
            "stock_capital_gains": 10000.0,
        },
        events=[{"event_type": "ltcl_stock", "amount": 4000.0, "currency": "USD"}],
    )
    assert with_gain["is_net_loss"] is True
    assert with_gain["event_total_usd"] == -4000.0
    assert with_gain["de_stock_loss_used_usd"] == 4000.0
    assert with_gain["de_stock_loss_carryforward_usd"] == 0.0
    assert with_gain["us_cap_loss_deduction_usd"] == 0.0
    assert with_gain["us_cap_loss_carryforward_usd"] == 0.0
    assert with_gain["delta"]["de_net_tax_eur"] < 0.0
    assert with_gain["delta"]["gkv_total_assessed_eur"] < 0.0
    assert with_gain["delta"]["total_statutory_usd"] < 0.0
    assert with_gain["tax_shield_pct"] > 0.0
    assert any("Wash Sale" in msg for msg in with_gain["insights"])

    # Scenario A2 (§ 20 Abs. 6 Satz 4 EStG): -$4,000 ltcl_stock MUST NOT offset baseline ETF capital gains
    vs_etf_gain = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 10000.0,
            "interest": 5000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={
            "equity_fund_dividends": 40000.0,
            "equity_fund_capital_gains": 10000.0,
        },
        events=[{"event_type": "ltcl_stock", "amount": 4000.0, "currency": "USD"}],
    )
    assert vs_etf_gain["de_stock_loss_used_usd"] == 0.0
    assert vs_etf_gain["de_stock_loss_carryforward_usd"] == 4000.0
    assert vs_etf_gain["delta"]["de_gross_tax_eur"] == 0.0
    assert vs_etf_gain["delta"]["gkv_total_assessed_eur"] == 0.0

    # Scenario B: -$4,000 ltcl_stock with $0 baseline stock gain (only ETF dividends + interest)
    no_gain = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,  # $34,000 QD + $6,000 NQD
            "capital_gains": 0.0,
            "interest": 15000.0,  # Total ord = $21,000 -> taxable ord = $4,900
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 40000.0, "capital_gains": 0.0},
        events=[{"event_type": "ltcl_stock", "amount": 4000.0, "currency": "USD"}],
    )
    assert no_gain["is_net_loss"] is True
    assert no_gain["de_stock_loss_used_usd"] == 0.0
    assert no_gain["de_stock_loss_carryforward_usd"] == 4000.0
    assert no_gain["delta"]["de_gross_tax_eur"] == 0.0
    assert no_gain["delta"]["de_us_credit_applied_eur"] < 0.0
    assert no_gain["delta"]["gkv_total_assessed_eur"] == 0.0
    assert no_gain["us_cap_loss_deduction_usd"] == 3000.0
    assert no_gain["us_cap_loss_carryforward_usd"] == 1000.0
    assert no_gain["delta"]["us_net_tax_usd"] == -300.0
    assert no_gain["delta"]["total_statutory_usd"] < 0.0
    assert any("Aktienverlusttopf" in msg for msg in no_gain["insights"])
    assert any("$3,000" in msg for msg in no_gain["insights"])

    # Scenario C: Typing negative -4000 on ltcg_stock matches ltcl_stock with +4000
    neg_gain = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 0.0,
            "interest": 15000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 40000.0, "capital_gains": 0.0},
        events=[{"event_type": "ltcg_stock", "amount": -4000.0, "currency": "USD"}],
    )
    assert neg_gain["delta"] == no_gain["delta"]
    assert neg_gain["us_cap_loss_deduction_usd"] == 3000.0
    assert neg_gain["us_cap_loss_carryforward_usd"] == 1000.0

    # Scenario D: -$4,000 ltcl_etf DOES offset German ETF dividends (70% tax-effective)
    etf_loss = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 0.0,
            "interest": 15000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 40000.0, "capital_gains": 0.0},
        events=[{"event_type": "ltcl_etf", "amount": 4000.0, "currency": "USD"}],
    )
    assert etf_loss["de_etf_loss_used_eur"] == round(4000.0 * rate * 0.70, 2)
    assert etf_loss["de_etf_loss_carryforward_eur"] == 0.0
    assert etf_loss["delta"]["de_net_tax_eur"] < 0.0
    assert etf_loss["delta"]["gkv_total_assessed_eur"] < 0.0

    # Scenario E: -$4,000 ltcl_bond_fund (e.g. PRHYX) offsets German ETF dividends at 100% (0% TFS)
    bond_loss = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 0.0,
            "interest": 15000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 40000.0, "capital_gains": 0.0},
        events=[{"event_type": "ltcl_bond_fund", "amount": 4000.0, "currency": "USD"}],
    )
    assert bond_loss["de_bond_fund_loss_used_eur"] == round(4000.0 * rate, 2)
    assert bond_loss["de_bond_fund_loss_carryforward_eur"] == 0.0
    assert bond_loss["delta"]["de_net_tax_eur"] < etf_loss["delta"]["de_net_tax_eur"]
    assert bond_loss["delta"]["gkv_total_assessed_eur"] < etf_loss["delta"]["gkv_total_assessed_eur"]
    assert bond_loss["us_cap_loss_deduction_usd"] == 3000.0
    assert bond_loss["us_cap_loss_carryforward_usd"] == 1000.0
    assert any("Bond / Non-Equity Fund" in msg for msg in bond_loss["insights"])

    # Negative ltcg_bond_fund (-4000) matches ltcl_bond_fund (+4000)
    neg_bond_gain = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 0.0,
            "interest": 15000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 40000.0, "capital_gains": 0.0},
        events=[{"event_type": "ltcg_bond_fund", "amount": -4000.0, "currency": "USD"}],
    )
    assert neg_bond_gain["delta"] == bond_loss["delta"]

    # Individual stock loss (Aktienverlusttopf) must NOT offset bond fund gain
    mix_stock_loss_bond_gain = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 0.0,
            "interest": 15000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={"dividends": 40000.0, "capital_gains": 0.0},
        events=[
            {"event_type": "ltcg_bond_fund", "amount": 4000.0, "currency": "USD"},
            {"event_type": "ltcl_stock", "amount": 4000.0, "currency": "USD"},
        ],
    )
    assert mix_stock_loss_bond_gain["de_stock_loss_used_usd"] == 0.0
    assert mix_stock_loss_bond_gain["de_stock_loss_carryforward_usd"] == 4000.0


@pytest.mark.asyncio
async def test_spending_failed_sync_preserves_last_synced_at_and_exposes_error():
    from datetime import datetime, timezone
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal, engine
    from bridge_app.main import (
        get_spending_report_endpoint,
        get_spending_status_endpoint,
    )
    from bridge_app.models import Base, SpendingReport
    from bridge_app.services.net_worth_service import format_utc_iso

    prior_sync = datetime(2026, 12, 10, 8, 30, 0, tzinfo=timezone.utc)
    auth_err_msg = (
        "Monarch auth expired or missing. "
        "Run 'python scripts/cookie_login.py' to re-authenticate."
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpendingReport).where(SpendingReport.year == 2026))
        db.add(
            SpendingReport(
                user_id=1,
                year=2026,
                start_date="2026-01-01",
                end_date="2026-12-31",
                summary={"total_expense": 1234.56},
                sync_status="ready",
                last_synced_at=prior_sync,
            )
        )
        await db.commit()

    with (
        patch(
            "bridge_app.services.spending_service.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "bridge_app.services.spending_service.get_monarch_client",
            new=AsyncMock(side_effect=ValueError(auth_err_msg)),
        ),
    ):
        with pytest.raises(ValueError, match="cookie_login.py"):
            await calculate_and_save_spending_report(year=2026)

    dummy_request = SimpleNamespace()
    async with AsyncSessionLocal() as db:
        report_res = await get_spending_report_endpoint(dummy_request, year=2026, db=db)
        status_res = await get_spending_status_endpoint(year=2026, db=db)

    expected_iso = format_utc_iso(prior_sync)
    assert report_res["status"] == "ok"
    assert report_res["sync_status"] == "error"
    assert report_res["error_message"] == auth_err_msg
    assert report_res["last_synced_at"] == expected_iso
    assert status_res["sync_status"] == "error"
    assert status_res["error_message"] == auth_err_msg
    assert status_res["last_synced_at"] == expected_iso


@pytest.mark.asyncio
async def test_spending_brand_new_failed_sync_leaves_last_synced_at_none():
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal, engine
    from bridge_app.main import (
        get_spending_report_endpoint,
        get_spending_status_endpoint,
    )
    from bridge_app.models import Base, SpendingReport

    auth_err_msg = (
        "Monarch auth expired or missing. "
        "Run 'python scripts/cookie_login.py' to re-authenticate."
    )

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpendingReport).where(SpendingReport.year == 2024))
        await db.commit()

    with (
        patch(
            "bridge_app.services.spending_service.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "bridge_app.services.spending_service.get_monarch_client",
            new=AsyncMock(side_effect=ValueError(auth_err_msg)),
        ),
    ):
        with pytest.raises(ValueError, match="cookie_login.py"):
            await calculate_and_save_spending_report(year=2024)

    dummy_request = SimpleNamespace()
    async with AsyncSessionLocal() as db:
        report_res = await get_spending_report_endpoint(dummy_request, year=2024, db=db)
        status_res = await get_spending_status_endpoint(year=2024, db=db)

    assert report_res["sync_status"] == "error"
    assert report_res["last_synced_at"] is None
    assert status_res["sync_status"] == "error"
    assert status_res["last_synced_at"] is None


@pytest.mark.asyncio
async def test_spending_successful_sync_sets_last_synced_at():
    from datetime import datetime, timezone
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal, engine
    from bridge_app.models import Base, SpendingReport

    older_sync = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpendingReport).where(SpendingReport.year == 2025))
        db.add(
            SpendingReport(
                user_id=1,
                year=2025,
                start_date="2025-01-01",
                end_date="2025-12-31",
                summary={"total_expense": 100.0},
                sync_status="error",
                error_message="stale error",
                last_synced_at=older_sync,
            )
        )
        await db.commit()

    fake_computed = {
        "summary": {"total_expense": 500.0},
        "category_groups": {},
        "categories": {},
        "category_to_group": {},
        "monthly_spending": {},
        "monthly_category_groups": {},
        "monthly_categories": {},
    }

    with (
        patch(
            "bridge_app.services.spending_service.get_latest_credentials",
            new=AsyncMock(return_value=SimpleNamespace(id=1)),
        ),
        patch(
            "bridge_app.services.spending_service.get_monarch_client",
            new=AsyncMock(return_value=object()),
        ),
        patch(
            "bridge_app.services.spending_service.fetch_and_compute_spending_report",
            new=AsyncMock(return_value=fake_computed),
        ),
    ):
        res = await calculate_and_save_spending_report(year=2025)

    assert res["status"] == "success"
    assert res["last_synced_at"] is not None
    parsed = datetime.fromisoformat(res["last_synced_at"].replace("Z", "+00:00"))
    assert parsed > older_sync


def test_ensure_report_sync_columns_migration_and_backfill():
    from sqlalchemy import create_engine, inspect, text
    from bridge_app.main import _ensure_report_sync_columns

    tmp_engine = create_engine("sqlite:///:memory:")
    with tmp_engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE spending_reports (
                    id INTEGER PRIMARY KEY,
                    year INTEGER,
                    summary JSON,
                    sync_status VARCHAR,
                    updated_at DATETIME
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO spending_reports (id, year, summary, sync_status, updated_at) VALUES
                    (1, 2025, '{"total_expense": 10}', 'ready', '2026-11-01 12:00:00'),
                    (2, 2026, '{"total_expense": 20}', 'error', '2026-12-23 09:00:00'),
                    (3, 2024, NULL, 'ready', '2026-12-23 09:30:00')
                """
            )
        )
        _ensure_report_sync_columns(conn)
        # Idempotent second call
        _ensure_report_sync_columns(conn)

        cols = {c["name"] for c in inspect(conn).get_columns("spending_reports")}
        assert "last_synced_at" in cols

        rows = conn.execute(
            text("SELECT id, last_synced_at FROM spending_reports ORDER BY id")
        ).all()
        assert rows[0][1] == "2026-11-01 12:00:00"
        assert rows[1][1] is None
        assert rows[2][1] is None


def test_spending_html_sync_error_and_last_synced_at():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert "Try refreshing again." not in html
    assert "last_synced_at" in html
    assert "getReportSyncedAt" in html
    assert "classifySyncError" in html
    assert "python scripts/cookie_login.py" in html
    assert "showSingleYearErrorBanner" in html
    assert "mainRefreshDismissBtn" in html


async def test_de_progressionsvorbehalt_32b_and_unemployment_income():
    # 1. § 32b EStG special rate is truncated (not rounded) after 4 decimal places (H 32b EStH)
    no_prog = calculate_de_income_tax_32a(12000.0, year=2026)
    assert no_prog["est_eur"] == 0.0
    assert no_prog["special_rate_pct"] is None

    with_prog = calculate_de_income_tax_32a(12000.0, year=2026, progression_net_eur=12000.0)
    # Fictitious § 32a tax on €24,000 > €0 -> €12,000 zvE becomes taxable under § 32b!
    fict = calculate_de_income_tax_32a(24000.0, year=2026)["est_eur"]
    expected_rate_x10000 = int((fict * 1_000_000.0) // 24000)
    expected_est = float(int((12000 * expected_rate_x10000) // 1_000_000))
    assert with_prog["rate_income_eur_floored"] == 24000
    assert with_prog["special_rate_pct"] == expected_rate_x10000 / 10000.0
    assert with_prog["est_eur"] == expected_est
    assert with_prog["est_eur"] > 0.0

    zero_zve = calculate_de_income_tax_32a(0.0, year=2026, progression_net_eur=10000.0)
    assert zero_zve["est_eur"] == 0.0
    assert zero_zve["special_rate_pct"] == 0.0

    # 2. Unemployment Income is excluded from US tax and DE/GKV base, stored in de_progression_income_usd
    mock_categories = {
        "categories": [
            {
                "id": DE_DIVIDENDS_CATEGORY_ID,
                "name": "Dividends",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": DE_UNEMPLOYMENT_INCOME_CATEGORY_ID,
                "name": "Unemployment Income",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {
                "id": "189288389787664529",
                "displayName": "Brokerage",
                "type": {"name": "brokerage", "display": "Investments"},
                "subtype": {"name": "brokerage", "display": "Brokerage"},
            },
            {
                "id": "246277269637972505",
                "displayName": "N26",
                "type": {"name": "depository", "display": "Cash"},
                "subtype": {"name": "checking", "display": "Checking"},
            },
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 0.0,
                    "sumIncome": 29254.34,
                    "savings": 29254.34,
                    "savingsRate": 1.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 2,
            "results": [
                {
                    "date": "2026-06-26",
                    "amount": 20000.0,
                    "category": {"id": DE_DIVIDENDS_CATEGORY_ID, "name": "Dividends"},
                    "account": {"id": "189288389787664529", "displayName": "Brokerage"},
                    "merchant": {"name": "VTSAX Dividend"},
                    "tags": [],
                },
                {
                    "date": "2026-02-25",
                    "amount": 9254.34,
                    "category": {
                        "id": DE_UNEMPLOYMENT_INCOME_CATEGORY_ID,
                        "name": "Unemployment Income",
                    },
                    "account": {"id": "246277269637972505", "displayName": "N26"},
                    "merchant": {"name": "Bundesagentur für Arbeit"},
                    "tags": [],
                },
            ],
        }
    }
    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    computed = await fetch_and_compute_spending_report(
        mock_mm, start_date="2026-01-01", end_date="2026-12-31"
    )
    summary = computed["summary"]
    assert summary["taxable_earnings"] == 20000.0
    assert summary["de_taxable_income"] == 20000.0
    assert summary["de_progression_income_usd"] == 9254.34
    assert summary["de_taxable_income_breakdown"]["progression_income_usd"] == 9254.34

    # Check Arbeitnehmer-Pauschbetrag (€1,230) is subtracted before § 32b calculation
    de_no_prog = calculate_de_dividend_tax(
        20000.0, year=2026, usd_to_eur_rate=0.88, de_progression_income_usd=0.0
    )
    de_with_prog = calculate_de_dividend_tax(
        20000.0, year=2026, usd_to_eur_rate=0.88, de_progression_income_usd=9254.34
    )
    assert de_no_prog["gross_tax_eur"] == 0.0
    assert de_with_prog["progression_gross_eur"] == round(9254.34 * 0.88, 2)
    assert de_with_prog["progression_pauschbetrag_eur"] == 1230.0
    assert de_with_prog["progression_net_eur"] == round(9254.34 * 0.88 - 1230.0, 2)
    assert de_with_prog["gross_tax_eur"] > 0.0


async def test_de_security_classification_and_mixed_tfs():
    # Static + keyword holding classification
    assert classify_holding_security("VTSAX", "Vanguard Total Stock Market", "mutual_fund") == "equity_fund"
    assert classify_holding_security("VEXAX", "Vanguard Extended Market", "mutual_fund") == "equity_fund"
    assert classify_holding_security("VIGAX", "Vanguard Growth Index", "mutual_fund") == "equity_fund"
    assert classify_holding_security("IVV", "iShares Core S&P 500 ETF", "etf") == "equity_fund"
    assert classify_holding_security("RFG", "Invesco S&P MidCap 400 Pure Growth ETF", "mutual_fund") == "equity_fund"
    assert classify_holding_security("SGOV", "iShares 0-3 Month Treasury Bond ETF", "etf") == "bond_fund"
    assert classify_holding_security("PRHYX", "T. Rowe Price High Yield", "mutual_fund") == "bond_fund"
    assert classify_holding_security("MWHYX", "Metropolitan West High Yield", "mutual_fund") == "bond_fund"
    assert classify_holding_security("GOOG", "Alphabet Inc.", "equity") == "stock"
    assert classify_holding_security("ORCL", "Oracle Corp", "equity") == "stock"
    assert classify_holding_security("XYZ", "New Unknown Stock", "equity", "Stock") == "stock"
    assert classify_holding_security("FOO", "New Treasury Bond ETF", "etf", "ETF") == "bond_fund"
    assert classify_holding_security("BAR", "New Growth Equity ETF", "etf", "ETF") == "equity_fund"

    # Transaction classification (ticker, plaidName, notes, dynamic holdings, account fallback)
    assert classify_de_investment_transaction({"merchant": {"name": "VTSAX Dividend"}}) == "equity_fund"
    assert classify_de_investment_transaction({"merchant": {"name": "PRHYX Dividend"}}) == "bond_fund"
    assert classify_de_investment_transaction({"merchant": {"name": "SGOV Dividend"}}) == "bond_fund"
    assert (
        classify_de_investment_transaction(
            {"merchant": {"name": "Short Term Capital Gains"}, "notes": "STCG\nVarious stock sales"},
            {"displayName": "Gemini Stocks"},
        )
        == "stock"
    )
    assert (
        classify_de_investment_transaction(
            {"merchant": {"name": "DYNX Dividend"}},
            {"displayName": "Stocks"},
            dynamic_ticker_map={"DYNX": "equity_fund"},
        )
        == "equity_fund"
    )
    assert classify_de_investment_transaction({"merchant": {"name": "Unknown"}}, {"displayName": "GSUs"}) == "stock"
    assert classify_de_investment_transaction({"merchant": {"name": "Unknown"}}, {"displayName": "Bonds -2525"}) == "bond_fund"
    assert classify_de_investment_transaction({"merchant": {"name": "Unknown"}}, {"displayName": "Taxable Brokerage"}) == "equity_fund"

    # Mixed 30% TFS (equity_fund) + 0% TFS (stock + bond_fund) in GKV and coupled US/DE tax
    mixed_de = {
        "equity_fund_dividends": 10000.0,
        "stock_dividends": 20000.0,
        "bond_fund_dividends": 5000.0,
        "equity_fund_capital_gains": 0.0,
        "stock_capital_gains": 2500.0,
        "bond_fund_capital_gains": 0.0,
    }
    rate = 0.88
    gkv = calculate_de_gkv_liability(37500.0, year=2026, usd_to_eur_rate=rate, de_breakdown=mixed_de)
    expected_etf_eur = round(10000.0 * rate, 2)
    expected_tfs = round(expected_etf_eur * 0.30, 2)
    expected_zero_eur = round(27500.0 * rate, 2)
    assert gkv["etf_gross_eur"] == expected_etf_eur
    assert gkv["zero_tfs_eur"] == expected_zero_eur
    assert gkv["teilfreistellung_exempt_eur"] == expected_tfs
    assert gkv["effective_tfs_rate"] < 0.30

    # Zero-TFS stock dividends get 100% of US dividend tax credited (up to 15%), not 70%!
    all_stock_de = {
        "stock_dividends": 300000.0,
        "equity_fund_dividends": 0.0,
        "bond_fund_dividends": 0.0,
        "equity_fund_capital_gains": 0.0,
        "stock_capital_gains": 0.0,
        "bond_fund_capital_gains": 0.0,
    }
    standalone_stock = calculate_de_dividend_tax(
        300000.0, year=2026, usd_to_eur_rate=rate, de_breakdown=all_stock_de
    )
    assert standalone_stock["div_taxable_ratio"] == 1.0
    assert standalone_stock["us_treaty_credit_rate"] == 0.15
    assert standalone_stock["us_treaty_credit_max_eur"] == round(
        300000.0 * 0.15 * rate, 2
    )

    coupled_stock = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=rate,
        us_dividends_usd=300000.0,
        us_capital_gains_usd=0.0,
        qualified_dividend_ratio=0.0,
        de_breakdown=all_stock_de,
    )
    assert coupled_stock["de_tax_estimate"]["div_taxable_ratio"] == 1.0
    assert coupled_stock["de_tax_estimate"]["teilfreistellung_exempt_eur"] == 0.0
    assert coupled_stock["de_tax_estimate"]["us_treaty_credit_max_eur"] == round(
        300000.0 * 0.15 * rate, 2
    )

    # Zero-event simulator matches coupled + GKV on mixed stock + ETF + Unemployment progression
    sim_mixed = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 35000.0,
            "capital_gains": 2500.0,
            "interest": 10000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown=mixed_de,
        events=[],
        de_progression_income_usd=9254.34,
    )
    coupled_mixed = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=rate,
        us_dividends_usd=35000.0,
        us_capital_gains_usd=2500.0,
        us_interest_usd=10000.0,
        de_breakdown=mixed_de,
        gkv_sonderausgaben_eur=2460.25,
        de_progression_income_usd=9254.34,
    )
    assert abs(sim_mixed["baseline"]["us_net_tax_usd"] - coupled_mixed["us_tax_estimate"]["net_tax_usd"]) <= 0.01
    assert abs(sim_mixed["baseline"]["de_net_tax_eur"] - coupled_mixed["de_tax_estimate"]["net_tax_eur"]) <= 0.01
    assert abs(sim_mixed["baseline"]["gkv_total_assessed_eur"] - gkv["total_assessed_eur"]) <= 0.01
    assert all(v == 0.0 for v in sim_mixed["delta"].values())


def test_de_guenstigerpruefung_post_credit_crossover():
    # zvE = €68,000 (stock_dividends €69,000 - €1,000 SPB = €68,000 at FX 1.0) with €10,300 US credit:
    # Pre-credit: § 32a = €17,430 < Abgeltung = €17,935 (€17,000 ESt + €935 Soli)
    # Post-credit: § 32a = €7,130.00 > Abgeltung = €7,068.50 (€6,700 ESt + €368.50 Soli)
    # § 32d Abs. 6 EStG requires choosing Abgeltungsteuer!
    res = calculate_de_dividend_tax(
        69000.0,
        year=2026,
        usd_to_eur_rate=1.0,
        us_credit_max_eur_override=10300.0,
        de_breakdown={"stock_dividends": 69000.0},
    )
    assert res["taxable_base_eur"] == 68000.0
    assert res["guenstigerpruefung"]["total_eur"] < res["abgeltung"]["total_eur"]
    assert res["abgeltung"]["net_total_eur"] < res["guenstigerpruefung"]["net_total_eur"]
    assert res["abgeltung"]["net_total_eur"] == 7068.50
    assert res["guenstigerpruefung"]["net_total_eur"] == 7130.00
    assert res["applied_method"] == "abgeltungsteuer"
    assert res["net_tax_eur"] == 7068.50


def test_us_form_1116_ratable_deduction_and_qd_rate_diff():
    # Edge case: $16,100 STCG + $80,000 100%-QD -> std ded zeroes taxable_ordinary_usd,
    # ordinary_tax_usd is $0.00, yet Form 1116 ratably apportions std ded and applies
    # § 904(b)(2)(B) QD rate-differential adjustment (0.4054 for 15% bracket).
    us_pre = calculate_us_pre_ftc_tax(
        year=2026,
        dividends_usd=80000.0,
        capital_gains_usd=16100.0,
        qualified_dividend_ratio=1.0,
        stcg_ratio=1.0,
    )
    assert us_pre["taxable_ordinary_usd"] == 0.0
    assert us_pre["ordinary_tax_usd"] == 0.0
    assert us_pre["preferential_tax_usd"] == 4582.50

    attrib = calculate_us_form_1116_attribution(
        us_pre,
        {"de_div": (0.0, 80000.0), "de_cg": (16100.0, 0.0)},
    )
    assert attrib["attributed_tax"]["de_cg"] == 2590.08
    assert attrib["attributed_tax"]["de_div"] == 1992.42
    assert round(attrib["attributed_tax"]["de_cg"] + attrib["attributed_tax"]["de_div"], 2) == 4582.50

    coupled = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=0.88,
        us_dividends_usd=80000.0,
        us_capital_gains_usd=16100.0,
        qualified_dividend_ratio=1.0,
        stcg_ratio=1.0,
        de_breakdown={
            "equity_fund_dividends": 80000.0,
            "stock_capital_gains": 16100.0,
        },
    )
    us_est = coupled["us_tax_estimate"]
    assert us_est["us_tax_on_de_cg_usd"] == 2590.08
    assert us_est["ftc_cg_applied_usd"] > 0.0
    # Art. 23(5)(c): no 10-year excess Box f carryforward generated on US-source items
    assert us_est["ftc_excess_carryforward_usd"] == 0.0
    assert us_est["ftc_uncredited_de_tax_usd"] >= 0.0


async def test_de_2026_german_bonus_lohnsteuer_and_us_general_ftc():
    # 1. Ingestion grosses up N26 March 2026 bonus (€2,842 net + €358 Lohnsteuer = €3,200 gross)
    mock_categories = {
        "categories": [
            {
                "id": DE_DIVIDENDS_CATEGORY_ID,
                "name": "Dividends",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": "205512028735291851",
                "name": "Bonus",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": DE_UNEMPLOYMENT_INCOME_CATEGORY_ID,
                "name": "Unemployment Income",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {
                "id": "189288389787664529",
                "displayName": "Brokerage",
                "type": {"name": "brokerage", "display": "Investments"},
                "subtype": {"name": "brokerage", "display": "Brokerage"},
            },
            {
                "id": "246277269637972505",
                "displayName": "N26",
                "type": {"name": "depository", "display": "Cash"},
                "subtype": {"name": "checking", "display": "Checking"},
            },
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": 0.0,
                    "sumIncome": 52543.10,
                    "savings": 52543.10,
                    "savingsRate": 1.0,
                }
            }
        ],
        "byCategoryGroup": [],
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 3,
            "results": [
                {
                    "date": "2026-06-26",
                    "amount": 40000.0,
                    "category": {"id": DE_DIVIDENDS_CATEGORY_ID, "name": "Dividends"},
                    "account": {"id": "189288389787664529", "displayName": "Brokerage"},
                    "merchant": {"name": "VTSAX Dividend"},
                    "tags": [],
                },
                {
                    "date": "2026-03-25",
                    "amount": 3288.76,
                    "category": {"id": "205512028735291851", "name": "Bonus"},
                    "account": {"id": "246277269637972505", "displayName": "N26"},
                    "merchant": {"name": "Google Annual Bonus"},
                    "notes": "Original Price: EUR 2842.00\nExchange Rate: 1.1572 USD/EUR",
                    "tags": [],
                },
                {
                    "date": "2026-02-25",
                    "amount": 9254.34,
                    "category": {
                        "id": DE_UNEMPLOYMENT_INCOME_CATEGORY_ID,
                        "name": "Unemployment Income",
                    },
                    "account": {"id": "246277269637972505", "displayName": "N26"},
                    "merchant": {"name": "Bundesagentur für Arbeit"},
                    "tags": [],
                },
            ],
        }
    }
    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )
    computed = await fetch_and_compute_spending_report(
        mock_mm, start_date="2026-01-01", end_date="2026-12-31"
    )
    summary = computed["summary"]
    expected_lohn_usd = round(358.00 * 1.1572, 2)  # 414.28
    expected_bonus_gross_usd = round(3288.76 + expected_lohn_usd, 2)  # 3703.04
    assert summary["taxable_earnings_breakdown"]["wages_bonus"] == expected_bonus_gross_usd
    assert summary["taxable_earnings"] == round(40000.0 + expected_bonus_gross_usd, 2)
    assert summary["de_taxable_income"] == round(40000.0 + expected_bonus_gross_usd, 2)
    de_bd = summary["de_taxable_income_breakdown"]
    assert de_bd["wages_bonus"] == expected_bonus_gross_usd
    assert de_bd["wages_bonus_gross_eur"] == 3200.0
    assert de_bd["lohnsteuer_withheld_eur"] == 358.0

    # 2. TK GKV excludes March 2026 employment bonus completely
    rate = 0.88
    gkv_with_bonus = calculate_de_gkv_liability(
        summary["de_taxable_income"], year=2026, usd_to_eur_rate=rate, de_breakdown=de_bd
    )
    gkv_no_bonus = calculate_de_gkv_liability(
        40000.0,
        year=2026,
        usd_to_eur_rate=rate,
        de_breakdown={"equity_fund_dividends": 40000.0},
    )
    assert gkv_with_bonus["gross_eur"] == gkv_no_bonus["gross_eur"]
    assert gkv_with_bonus["total_assessed_eur"] == gkv_no_bonus["total_assessed_eur"]

    # 3. Single €1,230 AN-Pauschbetrag consumed by wages (€3,200 - €1,230 = €1,970),
    #    NOT double-deducted from Unemployment Income; Lohnsteuer reduces owed only, not statutory tax;
    #    US Form 1116 General Category credits DE tax on wages.
    coupled = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=rate,
        us_dividends_usd=40000.0,
        us_capital_gains_usd=0.0,
        us_interest_usd=20000.0,
        us_wages_bonus_usd=expected_bonus_gross_usd,
        de_breakdown=de_bd,
        gkv_sonderausgaben_eur=2460.25,
        de_gkv_assessed_eur=gkv_with_bonus["total_assessed_eur"],
        de_gkv_remaining_owed_eur=gkv_with_bonus["remaining_owed_eur"],
        de_gkv_already_paid_eur=2460.25,
        de_progression_income_usd=9254.34,
    )
    de_est = coupled["de_tax_estimate"]
    us_est = coupled["us_tax_estimate"]
    comb = coupled["combined_tax_summary"]

    assert de_est["wages_gross_eur"] == 3200.0
    assert de_est["wages_pauschbetrag_eur"] == 1230.0
    assert de_est["wages_taxable_eur"] == 1970.0
    assert de_est["progression_pauschbetrag_eur"] == 0.0
    assert de_est["progression_net_eur"] == de_est["progression_gross_eur"]
    assert de_est["lohnsteuer_withheld_eur"] == 358.0
    assert de_est["net_tax_on_wages_eur"] > 0.0
    assert de_est["remaining_owed_eur"] == round(max(0.0, de_est["net_tax_eur"] - 358.0), 2)
    assert comb["total_owed_eur"] == round(
        max(
            0.0,
            us_est["net_tax_eur"]
            + (de_est["net_tax_eur"] - 358.0)
            + gkv_with_bonus["remaining_owed_eur"],
        ),
        2,
    )
    assert comb["total_tax_and_gkv_eur"] == round(
        us_est["net_tax_eur"] + de_est["net_tax_eur"] + gkv_with_bonus["total_assessed_eur"],
        2,
    )
    assert us_est["us_tax_on_de_wages_usd"] > 0.0
    assert us_est["ftc_wages_applied_usd"] > 0.0
    assert us_est["ftc_wages_applied_usd"] == round(
        min(us_est["de_accrued_tax_on_wages_usd"], us_est["us_tax_on_de_wages_usd"]), 2
    )
    assert us_est["coupled_converged"] is True

    # 4. Zero-event simulator matches coupled_us_de_taxes to within $0.01 / €0.01
    sim_zero = simulate_tax_impact(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 0.0,
            "interest": 20000.0,
            "wages_bonus": expected_bonus_gross_usd,
        },
        baseline_de_breakdown=de_bd,
        events=[],
        de_progression_income_usd=9254.34,
    )
    assert abs(sim_zero["baseline"]["us_net_tax_usd"] - us_est["net_tax_usd"]) <= 0.01
    assert abs(sim_zero["baseline"]["de_net_tax_eur"] - de_est["net_tax_eur"]) <= 0.01
    assert abs(sim_zero["baseline"]["gkv_total_assessed_eur"] - gkv_with_bonus["total_assessed_eur"]) <= 0.01
    assert sim_zero["baseline"]["de_lohnsteuer_withheld_eur"] == 358.0
    assert sim_zero["baseline"]["de_remaining_owed_eur"] == de_est["remaining_owed_eur"]

    # 5. Refund edge case: bonus is sole income (€3,200 gross -> €1,970 zvE < Grundfreibetrag)
    refund_case = calculate_coupled_us_de_taxes(
        year=2026,
        usd_to_eur_rate=rate,
        us_dividends_usd=0.0,
        us_capital_gains_usd=0.0,
        us_interest_usd=0.0,
        us_wages_bonus_usd=expected_bonus_gross_usd,
        de_breakdown={
            "wages_bonus": expected_bonus_gross_usd,
            "wages_bonus_gross_eur": 3200.0,
            "lohnsteuer_withheld_eur": 358.0,
        },
    )
    assert refund_case["de_tax_estimate"]["applied_method"] == "guenstigerpruefung"
    assert refund_case["de_tax_estimate"]["net_tax_eur"] == 0.0
    assert refund_case["de_tax_estimate"]["refund_eur"] == 358.0
    assert refund_case["de_tax_estimate"]["remaining_owed_eur"] == 0.0
    assert refund_case["us_tax_estimate"]["ftc_wages_applied_usd"] == 0.0


def test_us_residency_comparison_2026_and_2027_future_proof():
    base_us = {
        "dividends": 38481.76,
        "capital_gains": 2616.90,
        "interest": 13623.11,
        "wages_bonus": 3711.28,
    }
    base_de = {
        "equity_fund_dividends": 13307.46,
        "stock_dividends": 25174.30,
        "stock_capital_gains": 2616.90,
        "wages_bonus": 3711.28,
        "wages_bonus_gross_eur": 3207.00,
        "lohnsteuer_withheld_eur": 358.00,
    }
    rate = 0.865

    # 1. Year gate (< 2026 returns None)
    assert (
        calculate_us_residency_comparison(
            year=2025,
            usd_to_eur_rate=rate,
            baseline_us_breakdown=base_us,
            baseline_de_breakdown=base_de,
        )
        is None
    )

    # 2. 2026 default counterfactual (100% STCG, 85% QD, 0% state tax, $0 health)
    res_2026 = calculate_us_residency_comparison(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        de_progression_income_usd=9254.34,
    )
    assert res_2026 is not None
    assert res_2026["using_fallback_tariffs"] is False
    us_26 = res_2026["us_resident"]
    de_26 = res_2026["de_resident"]
    cmp_26 = res_2026["comparison"]
    assert us_26["gross_income_usd"] == 58433.05
    assert us_26["federal_tax_usd"] == 962.36
    assert us_26["federal_effective_rate_pct"] == 1.65
    assert us_26["state_tax_usd"] == 0.0
    assert us_26["preferential_tax_usd"] == 0.0
    assert us_26["zero_pct_qd_headroom_usd"] == round(49450.0 - 42333.05, 2)
    assert de_26["gkv_is_partial_year"] is True
    assert cmp_26["income_tax_savings_usd"] == round(
        de_26["total_tax_usd"] - us_26["total_tax_usd"], 2
    )
    assert cmp_26["income_tax_savings_usd"] > 5000.0
    assert any("0% US Qualified Dividend" in msg for msg in res_2026["insights"])
    assert any("Progressionsvorbehalt" in msg for msg in res_2026["insights"])
    assert any("Partial-Year TK GKV" in msg for msg in res_2026["insights"])

    # 3. All LTCG sensitivity drops federal tax to $700.66 (1.20%)
    ltcg_res = calculate_us_residency_comparison(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        de_progression_income_usd=9254.34,
        stcg_ratio=0.0,
    )
    assert ltcg_res["us_resident"]["federal_tax_usd"] == 700.66
    assert ltcg_res["us_resident"]["federal_effective_rate_pct"] == 1.20

    # 4. State tax presets (CA, NY, custom 5.0%)
    ca_res = calculate_us_residency_comparison(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        state_code="ca",
    )
    ny_res = calculate_us_residency_comparison(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        state_code="ny",
    )
    custom_res = calculate_us_residency_comparison(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        state_code="custom",
        custom_state_rate_pct=5.0,
    )
    assert ca_res["us_resident"]["state_tax_usd"] > 0.0
    assert ny_res["us_resident"]["state_tax_usd"] > 0.0
    assert custom_res["us_resident"]["state_tax_usd"] == round(42333.05 * 0.05, 2)

    # 5. ACA health insurance affects total burden savings only, not income tax savings
    aca_res = calculate_us_residency_comparison(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        de_progression_income_usd=9254.34,
        us_health_insurance_usd=5500.0,
    )
    assert aca_res["comparison"]["income_tax_savings_usd"] == cmp_26["income_tax_savings_usd"]
    assert aca_res["comparison"]["total_burden_savings_usd"] == round(
        cmp_26["total_burden_savings_usd"] - 5500.0, 2
    )
    assert any("Health Insurance Included" in msg for msg in aca_res["insights"])

    # 6. Excluding wages removes bonus from US-resident gross income
    no_wages = calculate_us_residency_comparison(
        year=2026,
        usd_to_eur_rate=rate,
        baseline_us_breakdown=base_us,
        baseline_de_breakdown=base_de,
        include_wages_bonus=False,
    )
    assert no_wages["us_resident"]["gross_income_usd"] == round(58433.05 - 3711.28, 2)

    # 7. Future-proof 2027 rollover: full-year 12-mo TK GKV + fallback tariff metadata
    res_2027 = calculate_us_residency_comparison(
        year=2027,
        usd_to_eur_rate=rate,
        baseline_us_breakdown={
            "dividends": 40000.0,
            "capital_gains": 5000.0,
            "interest": 10000.0,
            "wages_bonus": 0.0,
        },
        baseline_de_breakdown={
            "equity_fund_dividends": 15000.0,
            "stock_dividends": 25000.0,
            "stock_capital_gains": 5000.0,
        },
    )
    assert res_2027 is not None
    assert res_2027["tax_year"] == 2027
    assert res_2027["using_fallback_tariffs"] is True
    assert res_2027["us_resident"]["tariff_year"] == 2026
    assert res_2027["de_resident"]["gkv_is_partial_year"] is False
    assert res_2027["assumptions"]["has_wages_bonus"] is False
    assert any("2027 statutory tables" in msg for msg in res_2027["insights"])
    assert any("Full-Year TK GKV" in msg for msg in res_2027["insights"])

    # 8. Input validation
    with pytest.raises(ValueError):
        calculate_us_state_tax(
            gross_income_usd=50000.0,
            total_taxable_income_usd=30000.0,
            year=2026,
            state_code="tx_invalid",
        )
    with pytest.raises(ValueError):
        calculate_us_state_tax(
            gross_income_usd=50000.0,
            total_taxable_income_usd=30000.0,
            year=2026,
            state_code="custom",
            custom_state_rate_pct=30.0,
        )
    with pytest.raises(ValueError):
        calculate_us_residency_comparison(
            year=2026,
            usd_to_eur_rate=rate,
            baseline_us_breakdown=base_us,
            us_health_insurance_usd=-100.0,
        )


async def test_spending_api_residency_comparison_endpoint():
    from fastapi import HTTPException
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal
    from bridge_app.main import (
        ResidencyComparisonRequest,
        get_spending_report_endpoint,
        residency_comparison_endpoint,
    )
    from bridge_app.models import SpendingReport

    async with AsyncSessionLocal() as db:
        await db.execute(
            delete(SpendingReport).where(SpendingReport.year.in_([2025, 2026, 2027]))
        )
        for yr in (2025, 2026, 2027):
            db.add(
                SpendingReport(
                    user_id=1,
                    year=yr,
                    start_date=f"{yr}-01-01",
                    end_date=f"{yr}-12-31",
                    summary={
                        "de_taxable_income": 40000.0,
                        "taxable_earnings": 52000.0,
                        "taxable_earnings_breakdown": {
                            "dividends": 38000.0,
                            "capital_gains": 2000.0,
                            "interest": 12000.0,
                            "wages_bonus": 0.0,
                        },
                        "de_taxable_income_breakdown": {
                            "equity_fund_dividends": 13000.0,
                            "stock_dividends": 25000.0,
                            "stock_capital_gains": 2000.0,
                        },
                    },
                    sync_status="ready",
                )
            )
        await db.commit()

    fx_mock = AsyncMock(
        return_value={
            "rate": 0.88,
            "start_date": "2026-01-02",
            "end_date": "2026-12-23",
            "days_count": 250,
            "year": 2026,
            "source": "frankfurter_annual_avg",
            "is_fallback": False,
        }
    )
    dummy_request = SimpleNamespace()
    with patch("bridge_app.services.currency.get_annual_average_rate", new=fx_mock):
        async with AsyncSessionLocal() as db:
            get_2025 = await get_spending_report_endpoint(dummy_request, year=2025, db=db)
            assert get_2025["us_residency_comparison"] is None

            get_2026 = await get_spending_report_endpoint(dummy_request, year=2026, db=db)
            assert get_2026["us_residency_comparison"] is not None
            assert get_2026["us_residency_comparison"]["us_resident"]["state_tax_usd"] == 0.0

            post_2026 = await residency_comparison_endpoint(
                ResidencyComparisonRequest(
                    year=2026,
                    state_code="ca",
                    us_health_insurance_usd=5000.0,
                    stcg_ratio=0.0,
                ),
                dummy_request,
                db=db,
            )
            assert post_2026["status"] == "ok"
            assert post_2026["us_resident"]["state_code"] == "ca"
            assert post_2026["us_resident"]["state_tax_usd"] > 0.0
            assert post_2026["us_resident"]["health_insurance_usd"] == 5000.0

            post_2027 = await residency_comparison_endpoint(
                ResidencyComparisonRequest(year=2027, state_code="none"),
                dummy_request,
                db=db,
            )
            assert post_2027["status"] == "ok"
            assert post_2027["tax_year"] == 2027
            assert post_2027["using_fallback_tariffs"] is True
            assert post_2027["de_resident"]["gkv_is_partial_year"] is False

            with pytest.raises(HTTPException) as exc_2025:
                await residency_comparison_endpoint(
                    ResidencyComparisonRequest(year=2025), dummy_request, db=db
                )
            assert exc_2025.value.status_code == 400

            with pytest.raises(HTTPException) as exc_bad_state:
                await residency_comparison_endpoint(
                    ResidencyComparisonRequest(year=2026, state_code="mars"),
                    dummy_request,
                    db=db,
                )
            assert exc_bad_state.value.status_code == 400


def test_spending_html_us_residency_what_if():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert "taxSimTabResidency" in html
    assert "taxSimResidencyPane" in html
    assert "/api/spending/residency-comparison" in html
    assert "runResidencyComparison" in html
    assert "switchTaxSimTab" in html
    assert "resSimState" in html
    assert "resSimHealthUsd" in html
    assert "CURRENT_CALENDAR_YEAR" in html
    assert "Compare US vs. DE" in html
    assert ".res-sim-field[hidden]" in html
    assert "customInput.disabled = !isCustom;" in html
    assert "customInput.value = '';" in html
    assert 'placeholder="—" disabled onchange="runResidencyComparison()"' in html
    assert 'value="5.0"' not in html


def test_spending_html_annual_net_card():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert 'id="annualNetCard"' in html
    assert ".annual-net-card" in html
    assert "container: annual-net / inline-size;" in html
    assert "@container annual-net" in html
    assert "annual-net-equation" in html
    assert "is-simplified" in html
    assert "combinedTax.total_owed_usd" in html
    assert "totalIncome - totalExpense - totalTaxOwed" in html
    assert "totalIncome - totalExpense" in html
    assert "annual-net-mode-chip" not in html
    assert "annual-net-pill" not in html
    assert "annual-net-term-btn" not in html
    assert "Est. after US/DE Tax & GKV" not in html
    assert "▲ Net Gain" not in html
    assert "Gross inflow" not in html
    assert "Net expenses" not in html
    assert "US + DE + Health" not in html
    assert "Est Annual Gain" in html
    assert "of income retained" not in html
    card_pos = html.index("${annualNetCardHtml}")
    kpi_pos = html.index("<!-- KPI Grid -->")
    assert card_pos < kpi_pos


@pytest.mark.asyncio
async def test_fetch_and_compute_spending_report_monthly_income():
    from bridge_app.services.spending_service import fetch_and_compute_spending_report

    mock_categories = {
        "categories": [
            {
                "id": "cat_salary",
                "name": "Paychecks",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": "cat_div",
                "name": "Dividends",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
            {
                "id": "cat_food",
                "name": "Groceries",
                "group": {"id": "grp_exp", "name": "Food", "type": "expense"},
            },
            {
                "id": "cat_xfer",
                "name": "Transfer",
                "group": {"id": "grp_xfer", "name": "Transfers", "type": "transfer"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {"id": "acc_chk", "displayName": "Checking", "type": {"name": "depository"}}
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": -250.0,
                    "sumIncome": 5300.5,
                    "savings": 5050.5,
                    "savingsRate": 5050.5 / 5300.5,
                }
            }
        ]
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 5,
            "results": [
                {
                    "date": "2026-01-15",
                    "amount": 2000.25,
                    "category": {"id": "cat_salary", "name": "Paychecks"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-01-20",
                    "amount": 100.25,
                    "category": {"id": "cat_div", "name": "Dividends"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-02-15",
                    "amount": 3200.00,
                    "category": {"id": "cat_salary", "name": "Paychecks"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-02-18",
                    "amount": -250.00,
                    "category": {"id": "cat_food", "name": "Groceries"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-02-19",
                    "amount": 900.00,
                    "category": {"id": "cat_xfer", "name": "Transfer"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
            ],
        }
    }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    result = await fetch_and_compute_spending_report(
        mock_mm, start_date="2026-01-01", end_date="2026-12-31"
    )

    assert result["summary"]["monthly_income"] == {
        "2026-01": 2100.5,
        "2026-02": 3200.0,
    }
    assert result["itemized_summary"]["monthly_income"] == {
        "2026-01": 2100.5,
        "2026-02": 3200.0,
    }
    assert result["monthly_spending"] == {"2026-02": 250.0}


def test_spending_html_multi_year_and_last_12m_controls():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert 'role="toolbar"' in html
    assert 'focusgroup="toolbar wrap"' in html
    assert "aria-pressed" in html
    assert "Last 12M" in html
    assert "function buildMultiYearReport(" in html
    assert "function buildLast12MonthsReport(" in html
    assert "function mergeCcFeesVsBenefits(" in html
    assert "function toggleYearSelection(" in html
    assert "function selectLast12Months(" in html
    assert "function getLast12MonthKeys(" in html
    assert "function renderPeriodCategorySection(" in html
    assert "sum.monthly_income" in html


@pytest.mark.asyncio
async def test_fetch_and_compute_spending_report_daily_breakdowns():
    from bridge_app.services.spending_service import fetch_and_compute_spending_report

    mock_categories = {
        "categories": [
            {
                "id": "cat_travel",
                "name": "Travel & Vacation",
                "group": {"id": "grp_travel", "name": "Travel & Lifestyle", "type": "expense"},
            },
            {
                "id": "cat_food",
                "name": "Groceries",
                "group": {"id": "grp_food", "name": "Food", "type": "expense"},
            },
            {
                "id": "261971193764397207",
                "name": "Expense Offset",
                "group": {"id": "grp_offset", "name": "Expense Offset", "type": "expense"},
            },
            {
                "id": "cat_salary",
                "name": "Paychecks",
                "group": {"id": "grp_inc", "name": "Income", "type": "income"},
            },
        ]
    }
    mock_accounts = {
        "accounts": [
            {"id": "acc_chk", "displayName": "Checking", "type": {"name": "depository"}}
        ]
    }
    mock_cashflow = {
        "summary": [
            {
                "summary": {
                    "sumExpense": -315.45,
                    "sumIncome": 1000.0,
                    "savings": 684.55,
                    "savingsRate": 0.68455,
                }
            }
        ]
    }
    mock_transactions = {
        "allTransactions": {
            "totalCount": 5,
            "results": [
                {
                    "date": "2026-03-15",
                    "amount": -120.123,
                    "category": {"id": "cat_travel", "name": "Travel & Vacation"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-03-15",
                    "amount": -80.456,
                    "category": {"id": "cat_food", "name": "Groceries"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-01-05",
                    "amount": -150.00,
                    "category": {"id": "cat_travel", "name": "Travel & Vacation"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-03-16",
                    "amount": 35.129,
                    "category": {"id": "261971193764397207", "name": "Expense Offset"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
                {
                    "date": "2026-03-15",
                    "amount": 1000.0,
                    "category": {"id": "cat_salary", "name": "Paychecks"},
                    "account": {"id": "acc_chk", "displayName": "Checking"},
                },
            ],
        }
    }

    mock_mm = SimpleNamespace(
        get_transaction_categories=AsyncMock(return_value=mock_categories),
        get_accounts=AsyncMock(return_value=mock_accounts),
        get_cashflow=AsyncMock(return_value=mock_cashflow),
        get_transactions=AsyncMock(return_value=mock_transactions),
    )

    result = await fetch_and_compute_spending_report(
        mock_mm, start_date="2026-01-01", end_date="2026-12-31"
    )

    expected_daily_spending = {
        "2026-01-05": 150.0,
        "2026-03-15": 200.58,
        "2026-03-16": -35.13,
    }
    expected_daily_groups = {
        "2026-01-05": {"Travel & Lifestyle": 150.0},
        "2026-03-15": {"Food": 80.46, "Travel & Lifestyle": 120.12},
        "2026-03-16": {"Expense Offset": -35.13},
    }
    expected_daily_cats = {
        "2026-01-05": {"Travel & Vacation": 150.0},
        "2026-03-15": {"Groceries": 80.46, "Travel & Vacation": 120.12},
        "2026-03-16": {"Expense Offset": -35.13},
    }

    assert list(result["daily_spending"].keys()) == ["2026-01-05", "2026-03-15", "2026-03-16"]
    for container in (result, result["summary"], result["itemized_summary"]):
        assert container["daily_spending"] == expected_daily_spending
        assert container["daily_category_groups"] == expected_daily_groups
        assert container["daily_categories"] == expected_daily_cats


@pytest.mark.asyncio
async def test_spending_api_exposes_daily_breakdowns_with_empty_fallback():
    from sqlalchemy import delete
    from bridge_app.database import AsyncSessionLocal
    from bridge_app.main import get_spending_report_endpoint
    from bridge_app.models import SpendingReport

    daily_spending = {"2026-03-15": 200.58}
    daily_groups = {"2026-03-15": {"Travel & Lifestyle": 200.58}}
    daily_cats = {"2026-03-15": {"Travel & Vacation": 200.58}}

    async with AsyncSessionLocal() as db:
        await db.execute(delete(SpendingReport).where(SpendingReport.year.in_([2024, 2026])))
        db.add(
            SpendingReport(
                user_id=1,
                year=2024,
                start_date="2024-01-01",
                end_date="2024-12-31",
                summary={"total_expense": 5000.0},
                sync_status="ready",
            )
        )
        db.add(
            SpendingReport(
                user_id=1,
                year=2026,
                start_date="2026-01-01",
                end_date="2026-12-31",
                summary={
                    "total_expense": 200.58,
                    "daily_spending": daily_spending,
                    "daily_category_groups": daily_groups,
                    "daily_categories": daily_cats,
                },
                sync_status="ready",
            )
        )
        await db.commit()

    dummy_request = SimpleNamespace()
    async with AsyncSessionLocal() as db:
        res_2024 = await get_spending_report_endpoint(dummy_request, year=2024, db=db)
        assert res_2024["daily_spending"] == {}
        assert res_2024["daily_category_groups"] == {}
        assert res_2024["daily_categories"] == {}

        res_2026 = await get_spending_report_endpoint(dummy_request, year=2026, db=db)
        assert res_2026["daily_spending"] == daily_spending
        assert res_2026["daily_category_groups"] == daily_groups
        assert res_2026["daily_categories"] == daily_cats


def test_spending_html_annual_yoy_dollar_and_ytd_baseline():
    html = Path("bridge_app/static/spending.html").read_text(encoding="utf-8")
    assert "function getAnnualYoYBaseline(" in html
    assert "Y/Y vs ${prevTargetYear} (thru ${baseline.cutoffLabel})" in html
    assert "Refresh ${prevTargetYear} for Y/Y thru ${baseline.cutoffLabel}" in html
    assert 'style="text-align:right; width:125px;">Y/Y</th>' in html
    assert "const delta = displayAmt - prevAmt;" in html
    assert "const delta = pct - prevPct;" not in html
    assert "▲ +${formatCurrency(delta)} vs ${prevLabel}" in html
    assert "🔻-${formatCurrency(Math.abs(delta))} vs ${prevLabel}" in html


