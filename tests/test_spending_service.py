from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bridge_app.services.spending_service import (
    CC_ANNUAL_FEE_CATEGORY_ID,
    CC_BENEFIT_TAG_ID,
    DE_TAXABLE_INCOME_ACCOUNT_IDS,
    DE_TAXABLE_INCOME_CATEGORY_IDS,
    EXPENSE_OFFSET_CATEGORY_IDS,
    calculate_and_save_spending_report,
    compute_cc_fees_vs_benefits,
    is_credit_card_account,
    is_taxable_earnings_account,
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
