import asyncio
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, patch

from bridge_app.services.net_worth_service import (
    classify_account,
    compute_net_worth_analytics,
    format_utc_iso,
    generate_net_worth_png,
)
from scripts import net_worth_report as net_worth_report_script


class TestNetWorthService(unittest.TestCase):
    def test_empty_and_filtered_snapshots(self):
        expected_empty = {
            "summary": {},
            "history": [],
            "weekly_history": [],
            "daily_history": [],
        }
        self.assertEqual(
            compute_net_worth_analytics([]),
            expected_empty,
        )
        # Snapshots before start_date_filter or missing balance should be excluded
        snapshots = [
            {"date": "2023-12-31", "balance": 100000.0},
            {"date": "2024-01-05", "balance": None},
        ]
        self.assertEqual(
            compute_net_worth_analytics(snapshots, start_date_filter="2024-01-01"),
            expected_empty,
        )

    def test_multi_month_calculation_and_schema(self):
        # Provide unsorted snapshots across multiple months
        snapshots = [
            {"date": "2024-02-29", "balance": 2093334.48},
            {"date": "2024-01-01", "balance": 1950794.07},
            {"date": "2024-01-15", "balance": 1980000.00},
            {"date": "2024-01-31", "balance": 1998643.82},
            {"date": "2024-02-10", "balance": 2010000.00},
            {"date": "2024-03-15", "balance": 1900000.00},
            {"date": "2024-03-31", "balance": 1950794.07},
        ]
        res = compute_net_worth_analytics(
            snapshots,
            start_date_filter="2024-01-01",
            updated_at_iso="2026-04-04T15:30:00+02:00",
        )

        self.assertIn("summary", res)
        self.assertIn("history", res)

        summary = res["summary"]
        history = res["history"]
        self.assertEqual(len(history), 3)

        # Verify Jan 2024
        jan = history[0]
        self.assertEqual(jan["month"], "2024-01")
        self.assertEqual(jan["start_balance"], 1950794.07)
        self.assertEqual(jan["end_balance"], 1998643.82)
        self.assertEqual(jan["gain_amount"], 47849.75)
        self.assertEqual(jan["gain_percent"], 2.45)
        self.assertEqual(jan["cumulative_gain_amount"], 47849.75)
        self.assertEqual(jan["cumulative_gain_percent"], 2.45)
        self.assertEqual(jan["end_date"], "2024-01-31")

        # Verify Feb 2024 (start_balance = Jan's end_balance)
        feb = history[1]
        self.assertEqual(feb["month"], "2024-02")
        self.assertEqual(feb["start_balance"], 1998643.82)
        self.assertEqual(feb["end_balance"], 2093334.48)
        self.assertEqual(feb["gain_amount"], 94690.66)
        self.assertEqual(feb["gain_percent"], 4.74)
        self.assertEqual(feb["cumulative_gain_amount"], 142540.41)
        self.assertEqual(feb["cumulative_gain_percent"], 7.31)
        self.assertEqual(feb["end_date"], "2024-02-29")

        # Verify Mar 2024 (drawdown back to initial balance)
        mar = history[2]
        self.assertEqual(mar["month"], "2024-03")
        self.assertEqual(mar["start_balance"], 2093334.48)
        self.assertEqual(mar["end_balance"], 1950794.07)
        self.assertEqual(mar["gain_amount"], -142540.41)
        self.assertEqual(mar["gain_percent"], -6.81)
        self.assertEqual(mar["cumulative_gain_amount"], 0.0)
        self.assertEqual(mar["cumulative_gain_percent"], 0.0)
        self.assertEqual(mar["end_date"], "2024-03-31")

        # Verify Summary KPIs
        expected_summary_keys = {
            "start_date",
            "latest_date",
            "starting_net_worth",
            "current_net_worth",
            "total_gain_amount",
            "total_gain_percent",
            "peak_net_worth",
            "peak_month",
            "best_month",
            "best_month_percent",
            "worst_month",
            "worst_month_percent",
            "annualized_gain_percent",
            "avg_monthly_gain_percent",
            "weekly_history",
            "daily_history",
            "updated_at",
        }
        self.assertEqual(set(summary.keys()), expected_summary_keys)
        self.assertEqual(summary["start_date"], "2024-01-01")
        self.assertEqual(summary["latest_date"], "2024-03-31")
        self.assertEqual(summary["starting_net_worth"], 1950794.07)
        self.assertEqual(summary["current_net_worth"], 1950794.07)
        self.assertEqual(summary["total_gain_amount"], 0.0)
        self.assertEqual(summary["total_gain_percent"], 0.0)
        self.assertEqual(summary["peak_net_worth"], 2093334.48)
        self.assertEqual(summary["peak_month"], "2024-02")
        self.assertEqual(summary["best_month"], "2024-02")
        self.assertEqual(summary["best_month_percent"], 4.74)
        self.assertEqual(summary["worst_month"], "2024-03")
        self.assertEqual(summary["worst_month_percent"], -6.81)
        self.assertEqual(summary["annualized_gain_percent"], 0.0)
        self.assertEqual(
            summary["avg_monthly_gain_percent"],
            round((2.45 + 4.74 - 6.81) / 3, 2),
        )
        self.assertEqual(summary["updated_at"], "2026-04-04T15:30:00+02:00")

    def test_zero_initial_balance_handling(self):
        snapshots = [
            {"date": "2024-01-01", "balance": 0.0},
            {"date": "2024-01-31", "balance": 5000.0},
        ]
        res = compute_net_worth_analytics(snapshots)
        self.assertEqual(res["history"][0]["gain_percent"], 0.0)
        self.assertEqual(res["history"][0]["cumulative_gain_percent"], 0.0)
        self.assertEqual(res["summary"]["total_gain_percent"], 0.0)

    def test_generate_png_graceful(self):
        snapshots = [
            {"date": "2024-01-01", "balance": 100000.0},
            {"date": "2024-01-31", "balance": 110000.0},
            {"date": "2024-02-29", "balance": 105000.0},
        ]
        payload = compute_net_worth_analytics(snapshots)
        png_bytes = generate_net_worth_png(payload)
        if png_bytes is not None:
            self.assertTrue(png_bytes.startswith(b"\x89PNG"))

    def test_exact_target_schema_calculations(self):
        # Verify January 2024 exact numbers from Section 1.2 specification
        snapshots = [
            {"date": "2024-01-01", "balance": 5949529.45},
            {"date": "2024-01-31", "balance": 6098548.96},
        ]
        res = compute_net_worth_analytics(snapshots, start_date_filter="2024-01-01")
        jan = res["history"][0]
        self.assertEqual(jan["month"], "2024-01")
        self.assertEqual(jan["start_balance"], 5949529.45)
        self.assertEqual(jan["end_balance"], 6098548.96)
        self.assertEqual(jan["gain_amount"], 149019.51)
        self.assertEqual(jan["gain_percent"], 2.50)
        self.assertEqual(jan["cumulative_gain_amount"], 149019.51)
        self.assertEqual(jan["cumulative_gain_percent"], 2.50)
        self.assertEqual(jan["end_date"], "2024-01-31")

    def test_annualized_gain_calculation(self):
        # 12-month period with 10% gain
        snaps_12m = [
            {"date": f"2024-{m:02d}-28", "balance": 100000.0 * (1 + 0.10 * (m / 12))}
            for m in range(1, 13)
        ]
        snaps_12m.insert(0, {"date": "2024-01-01", "balance": 100000.0})
        res_12m = compute_net_worth_analytics(snaps_12m)
        self.assertEqual(len(res_12m["history"]), 12)
        self.assertEqual(res_12m["summary"]["annualized_gain_percent"], 10.0)

        # 24-month period with 21% cumulative gain -> exactly 10.0% CAGR
        snaps_24m = [
            {"date": "2024-01-01", "balance": 100000.0},
            {"date": "2024-12-31", "balance": 110000.0},
            {"date": "2025-12-31", "balance": 121000.0},
        ]
        # Include monthly points so history length is 24 months
        all_24m = [{"date": "2024-01-01", "balance": 100000.0}]
        for y in (2024, 2025):
            for m in range(1, 13):
                frac = ((y - 2024) * 12 + m) / 24.0
                all_24m.append({"date": f"{y}-{m:02d}-28", "balance": 100000.0 * (1.21 ** frac)})
        res_24m = compute_net_worth_analytics(all_24m)
        self.assertEqual(len(res_24m["history"]), 24)
        self.assertEqual(res_24m["summary"]["annualized_gain_percent"], 10.0)

        # 12-month period with 10% loss
        snaps_loss = [
            {"date": f"2024-{m:02d}-28", "balance": 100000.0 * (1 - 0.10 * (m / 12))}
            for m in range(1, 13)
        ]
        snaps_loss.insert(0, {"date": "2024-01-01", "balance": 100000.0})
        res_loss = compute_net_worth_analytics(snaps_loss)
        self.assertEqual(res_loss["summary"]["annualized_gain_percent"], -10.0)

    def test_weekly_and_daily_sampling(self):
        # Multi-day snapshots across 3 distinct calendar weeks
        snaps = [
            {"date": "2024-01-01", "balance": 100000.0},  # 2024-W01 Monday
            {"date": "2024-01-03", "balance": 102000.0},  # 2024-W01 Wednesday
            {"date": "2024-01-07", "balance": 103000.0},  # 2024-W01 Sunday (latest in W01)
            {"date": "2024-01-08", "balance": 104000.0},  # 2024-W02 Monday
            {"date": "2024-01-14", "balance": 105000.0},  # 2024-W02 Sunday (latest in W02)
            {"date": "2024-01-15", "balance": 106000.0},  # 2024-W03 Monday (latest in W03)
        ]
        res = compute_net_worth_analytics(snaps)
        weekly = res["weekly_history"]
        daily = res["daily_history"]

        self.assertEqual(len(weekly), 3)
        self.assertEqual(weekly[0]["week"], "2024-W01")
        self.assertEqual(weekly[0]["date"], "2024-01-07")
        self.assertEqual(weekly[0]["balance"], 103000.0)

        self.assertEqual(weekly[1]["week"], "2024-W02")
        self.assertEqual(weekly[1]["date"], "2024-01-14")
        self.assertEqual(weekly[1]["balance"], 105000.0)

        self.assertEqual(weekly[2]["week"], "2024-W03")
        self.assertEqual(weekly[2]["date"], "2024-01-15")
        self.assertEqual(weekly[2]["balance"], 106000.0)

        self.assertEqual(len(daily), 6)
        self.assertEqual(daily[0]["date"], "2024-01-01")
        self.assertEqual(daily[-1]["date"], "2024-01-15")

    def test_retirement_return_decomposition_no_double_counting(self):
        # Month with $1,000,000 start, $1,002,500 end (+$2,500 net worth change)
        # Dividends=$3,000, Interest=$1,000, Cap Gains=$500 (inv_income=$4,500)
        # Living spending=$6,000, Transfer=$10,000 (ignored)
        snapshots = [
            {"date": "2024-01-01", "balance": 1000000.0},
            {"date": "2024-01-31", "balance": 1002500.0},
        ]
        categories = [
            {"id": "c_div", "name": "Dividends", "group": {"type": "income"}},
            {"id": "c_int", "name": "Interest", "group": {"type": "income"}},
            {"id": "c_cg", "name": "Capital Gains", "group": {"type": "income"}},
            {"id": "c_exp", "name": "Groceries", "group": {"type": "expense"}},
            {"id": "c_trf", "name": "Transfer", "group": {"type": "transfer"}},
        ]
        transactions = [
            {"date": "2024-01-10", "amount": 3000.0, "category": {"id": "c_div"}},
            {"date": "2024-01-12", "amount": 1000.0, "category": {"id": "c_int"}},
            {"date": "2024-01-15", "amount": 500.0, "category": {"id": "c_cg"}},
            {"date": "2024-01-20", "amount": -6000.0, "category": {"id": "c_exp"}},
            {"date": "2024-01-25", "amount": -10000.0, "category": {"id": "c_trf"}},
        ]
        res = compute_net_worth_analytics(
            snapshots,
            start_date_filter="2024-01-01",
            transactions=transactions,
            categories=categories,
        )
        jan = res["history"][0]
        self.assertEqual(jan["gain_amount"], 2500.0)
        self.assertEqual(jan["dividends"], 3000.0)
        self.assertEqual(jan["interest"], 1000.0)
        self.assertEqual(jan["capital_gains"], 500.0)
        self.assertEqual(jan["inv_income"], 4500.0)
        self.assertEqual(jan["other_income"], 0.0)
        self.assertEqual(jan["spending"], 6000.0)
        self.assertEqual(jan["net_external_flow"], -6000.0)
        self.assertEqual(jan["total_return_dollars"], 8500.0)
        self.assertEqual(jan["price_change_dollars"], 4000.0)
        # Zero double-counting identity:
        self.assertEqual(
            round(
                jan["interest"]
                + jan["dividends"]
                + jan["capital_gains"]
                + jan["price_change_dollars"]
                + jan["other_income"]
                - jan["spending"],
                2,
            ),
            jan["gain_amount"],
        )

    def test_modified_dietz_twr_and_chain_linking(self):
        # Month 1: $1,000,000 start, $50,000 withdrawal, investment return +$19,500 (+2.0% on $975k avg capital)
        # End balance = $969,500 (raw gain_percent = -3.05%, but TWR = +2.00%)
        # Month 2: $969,500 start, $0 flow, +5.0% return -> end balance = $1,017,975.0
        # Chain-linked TWR = (1.02 * 1.05 - 1) * 100 = +7.10%
        snapshots = [
            {"date": "2024-01-01", "balance": 1000000.0},
            {"date": "2024-01-31", "balance": 969500.0},
            {"date": "2024-02-29", "balance": 1017975.0},
        ]
        transactions = [
            {
                "date": "2024-01-15",
                "amount": -50000.0,
                "category": {"id": "c1", "name": "Living Expenses", "group": {"type": "expense"}},
            }
        ]
        res = compute_net_worth_analytics(snapshots, transactions=transactions)
        jan = res["history"][0]
        feb = res["history"][1]

        self.assertEqual(jan["gain_percent"], -3.05)
        self.assertEqual(jan["twr_percent"], 2.0)
        self.assertEqual(jan["cumulative_twr_percent"], 2.0)

        self.assertEqual(feb["twr_percent"], 5.0)
        self.assertEqual(feb["cumulative_twr_percent"], 7.1)
        self.assertEqual(res["retirement_analytics"]["twr_total_percent"], 7.1)

    def test_withdrawal_rate_thresholds_and_coverage(self):
        # 12 months with $2,000,000 investable net worth ($200k cash + $1,800k brokerage)
        # Monthly spending = $5,000 ($60,000/yr -> 3.0% SWR -> "safe")
        # Monthly dividends = $2,500 ($30,000/yr -> 50.0% income coverage, 1.5% yield)
        # Cash buffer = $200,000 / $5,000 = 40.0 months
        snapshots = [{"date": "2024-01-01", "balance": 2000000.0}]
        snapshots_by_type = []
        transactions = []
        for m in range(1, 13):
            m_str = f"2024-{m:02d}"
            snapshots.append({"date": f"{m_str}-28", "balance": 2000000.0})
            snapshots_by_type.append(
                {"accountType": "depository", "month": m_str, "balance": 200000.0}
            )
            snapshots_by_type.append(
                {"accountType": "brokerage", "month": m_str, "balance": 1800000.0}
            )
            transactions.append(
                {
                    "date": f"{m_str}-10",
                    "amount": 2500.0,
                    "category": {"name": "Dividends", "group": {"type": "income"}},
                }
            )
            transactions.append(
                {
                    "date": f"{m_str}-20",
                    "amount": -5000.0,
                    "category": {"name": "Travel", "group": {"type": "expense"}},
                }
            )

        res_safe = compute_net_worth_analytics(
            snapshots,
            snapshots_by_type=snapshots_by_type,
            transactions=transactions,
        )
        ret = res_safe["retirement_analytics"]
        self.assertEqual(ret["trailing_12m_spending"], 60000.0)
        self.assertEqual(ret["trailing_12m_inv_income"], 30000.0)
        self.assertEqual(ret["withdrawal_rate_percent"], 3.0)
        self.assertEqual(ret["withdrawal_rate_status"], "safe")
        self.assertEqual(ret["income_coverage_percent"], 50.0)
        self.assertEqual(ret["yield_on_investable_percent"], 1.5)
        self.assertEqual(ret["cash_buffer_months"], 40.0)

        # Increase spending to $7,500/mo ($90,000/yr -> 4.5% SWR -> "caution")
        tx_caution = [
            {
                "date": f"2024-{m:02d}-20",
                "amount": -7500.0,
                "category": {"name": "Living", "group": {"type": "expense"}},
            }
            for m in range(1, 13)
        ]
        res_caution = compute_net_worth_analytics(
            snapshots,
            snapshots_by_type=snapshots_by_type,
            transactions=tx_caution,
        )
        self.assertEqual(res_caution["retirement_analytics"]["withdrawal_rate_percent"], 4.5)
        self.assertEqual(res_caution["retirement_analytics"]["withdrawal_rate_status"], "caution")

        # Increase spending to $10,000/mo ($120,000/yr -> 6.0% SWR -> "high")
        tx_high = [
            {
                "date": f"2024-{m:02d}-20",
                "amount": -10000.0,
                "category": {"name": "Living", "group": {"type": "expense"}},
            }
            for m in range(1, 13)
        ]
        res_high = compute_net_worth_analytics(
            snapshots,
            snapshots_by_type=snapshots_by_type,
            transactions=tx_high,
        )
        self.assertEqual(res_high["retirement_analytics"]["withdrawal_rate_percent"], 6.0)
        self.assertEqual(res_high["retirement_analytics"]["withdrawal_rate_status"], "high")

    def test_account_type_scopes_and_drawdown(self):
        # Month 1 (2024-01): Total = $2,000,000 (Cash $100k, Brokerage $1,500k, Real Estate $450k, Credit -$10k, Loan -$40k)
        #   Investable = $1,600,000, Liquid = $1,590,000, Illiquid = $400,000
        # Month 2 (2024-02): Market drop -> Total = $1,800,000 (-10% drawdown), spending = $5,000 (withdrawing at a loss!)
        #   Cash $100k, Brokerage $1,300k, Real Estate $450k, Credit -$10k, Loan -$40k
        snapshots = [
            {"date": "2024-01-01", "balance": 2000000.0},
            {"date": "2024-01-31", "balance": 2000000.0},
            {"date": "2024-02-29", "balance": 1800000.0},
        ]
        snapshots_by_type = [
            {"accountType": "depository", "month": "2024-01", "balance": 100000.0},
            {"accountType": "brokerage", "month": "2024-01", "balance": 1500000.0},
            {"accountType": "real_estate", "month": "2024-01", "balance": 450000.0},
            {"accountType": "credit", "month": "2024-01", "balance": 10000.0},
            {"accountType": "loan", "month": "2024-01", "balance": 40000.0},
            {"accountType": "depository", "month": "2024-02", "balance": 100000.0},
            {"accountType": "brokerage", "month": "2024-02", "balance": 1300000.0},
            {"accountType": "real_estate", "month": "2024-02", "balance": 450000.0},
            {"accountType": "credit", "month": "2024-02", "balance": 10000.0},
            {"accountType": "loan", "month": "2024-02", "balance": 40000.0},
        ]
        account_types = [
            {"name": "depository", "group": "asset"},
            {"name": "brokerage", "group": "asset"},
            {"name": "real_estate", "group": "asset"},
            {"name": "credit", "group": "liability"},
            {"name": "loan", "group": "liability"},
        ]
        transactions = [
            {
                "date": "2024-02-15",
                "amount": -5000.0,
                "category": {"name": "Living", "group": {"type": "expense"}},
            }
        ]
        res = compute_net_worth_analytics(
            snapshots,
            snapshots_by_type=snapshots_by_type,
            account_types=account_types,
            transactions=transactions,
        )
        jan, feb = res["history"][0], res["history"][1]
        ret = res["retirement_analytics"]

        self.assertEqual(jan["investable_end_balance"], 1600000.0)
        self.assertEqual(jan["liquid_end_balance"], 1590000.0)
        self.assertEqual(feb["investable_end_balance"], 1400000.0)
        self.assertEqual(feb["liquid_end_balance"], 1390000.0)
        self.assertEqual(feb["drawdown_percent"], -10.0)
        self.assertEqual(feb["investable_drawdown_percent"], -12.5)

        self.assertTrue(ret["has_type_breakdown"])
        self.assertTrue(ret["has_transactions"])
        self.assertEqual(ret["investable_net_worth"], 1400000.0)
        self.assertEqual(ret["liquid_net_worth"], 1390000.0)
        self.assertEqual(ret["illiquid_net_worth"], 400000.0)
        self.assertEqual(ret["cash_balance"], 100000.0)
        self.assertEqual(ret["investments_balance"], 1300000.0)
        self.assertEqual(ret["real_estate_balance"], 450000.0)
        self.assertEqual(ret["liabilities_balance"], -50000.0)
        self.assertEqual(ret["max_drawdown_percent"], -10.0)
        self.assertEqual(ret["max_drawdown_month"], "2024-02")
        self.assertEqual(ret["investable_max_drawdown_percent"], -12.5)
        self.assertEqual(ret["months_withdrawing_at_loss"], 1)

    def test_classify_account(self):
        # Retirement by subtype
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "brokerage"},
                    "subtype": {"name": "ira"},
                    "displayName": "Vanguard IRA",
                }
            ),
            "retirement",
        )
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "brokerage"},
                    "subtype": {"name": "roth_ira"},
                    "displayName": "Fidelity Roth",
                }
            ),
            "retirement",
        )
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "brokerage"},
                    "subtype": {"name": "st_401k"},
                    "displayName": "Employer Plan",
                }
            ),
            "retirement",
        )
        # Retirement by displayName when subtype is generic brokerage
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "brokerage"},
                    "subtype": {"name": "brokerage"},
                    "displayName": "Schwab Rollover 401(k)",
                }
            ),
            "retirement",
        )
        self.assertEqual(
            classify_account(
                {
                    "type": "investment",
                    "subtype": "brokerage",
                    "name": "Federal TSP Account",
                }
            ),
            "retirement",
        )
        # Taxable brokerage
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "brokerage"},
                    "subtype": {"name": "brokerage"},
                    "displayName": "Schwab Individual Brokerage",
                }
            ),
            "taxable_brokerage",
        )
        # Explicit account reclassifications
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "brokerage"},
                    "subtype": {"name": "brokerage"},
                    "displayName": "Schwab Brokerage",
                }
            ),
            "depository",
        )
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "retirement"},
                    "subtype": {"name": "hsa"},
                    "name": "  hsa savings (manual) ",
                }
            ),
            "depository",
        )
        for raw_type in ("depository", "other_asset", "retirement"):
            self.assertEqual(
                classify_account(
                    {
                        "type": {"name": raw_type},
                        "displayName": "HSA Investment (Manual)",
                    }
                ),
                "retirement",
            )
        self.assertEqual(
            classify_account(
                {
                    "type": "investment",
                    "subtype": "individual",
                    "name": "Interactive Brokers",
                }
            ),
            "taxable_brokerage",
        )
        # Depository, Credit, Loan, Other
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "depository"},
                    "subtype": {"name": "checking"},
                    "displayName": "Chase Checking",
                }
            ),
            "depository",
        )
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "credit"},
                    "subtype": {"name": "credit_card"},
                    "displayName": "Amex Platinum",
                }
            ),
            "credit",
        )
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "loan"},
                    "subtype": {"name": "mortgage"},
                    "displayName": "Home Mortgage",
                }
            ),
            "loan",
        )
        self.assertEqual(
            classify_account(
                {
                    "type": {"name": "real_estate"},
                    "subtype": {"name": "home"},
                    "displayName": "Primary Residence",
                }
            ),
            "other",
        )

    def test_taxable_and_retirement_breakdown(self):
        snapshots = [
            {"date": "2024-01-01", "balance": 1600000.0},
            {"date": "2024-01-31", "balance": 1600000.0},
            {"date": "2024-02-29", "balance": 1750000.0},
        ]
        snapshots_by_type = [
            {"accountType": "depository", "month": "2024-01", "balance": 100000.0},
            {"accountType": "brokerage", "month": "2024-01", "balance": 1500000.0},
            {"accountType": "depository", "month": "2024-02", "balance": 100000.0},
            {"accountType": "brokerage", "month": "2024-02", "balance": 1650000.0},
        ]
        # Provide account_monthly_balances for 2024-02 (600k taxable, 1,050k retirement -> sum 1,650k)
        # For 2024-01, test earliest-known-ratio distribution against 1,500k brokerage
        account_monthly_balances = {
            "2024-02": {
                "taxable_brokerage": 600000.0,
                "retirement": 1050000.0,
            }
        }
        res = compute_net_worth_analytics(
            snapshots,
            snapshots_by_type=snapshots_by_type,
            account_monthly_balances=account_monthly_balances,
        )
        jan, feb = res["history"][0], res["history"][1]

        # Feb has exact account_monthly_balances
        self.assertEqual(feb["balances_by_type"]["taxable_brokerage"], 600000.0)
        self.assertEqual(feb["balances_by_type"]["retirement"], 1050000.0)
        self.assertEqual(feb["balances_by_type"]["brokerage"], 1650000.0)
        self.assertEqual(feb["investable_end_balance"], 1750000.0)
        self.assertEqual(feb["taxable_end_balance"], 700000.0)
        self.assertEqual(feb["retirement_end_balance"], 1050000.0)
        self.assertEqual(feb["taxable_start_balance"], jan["taxable_end_balance"])
        self.assertEqual(feb["retirement_start_balance"], jan["retirement_end_balance"])

        # Jan distributed by earliest known ratio (600 / 1650 = 4/11 of 1,500,000)
        self.assertEqual(
            round(
                jan["balances_by_type"]["taxable_brokerage"]
                + jan["balances_by_type"]["retirement"],
                2,
            ),
            1500000.0,
        )
        self.assertEqual(jan["balances_by_type"]["brokerage"], 1500000.0)
        self.assertEqual(jan["investable_end_balance"], 1600000.0)
        self.assertEqual(
            jan["taxable_end_balance"],
            round(100000.0 + jan["balances_by_type"]["taxable_brokerage"], 2),
        )
        self.assertEqual(
            jan["retirement_end_balance"],
            jan["balances_by_type"]["retirement"],
        )
        self.assertEqual(jan["taxable_start_balance"], jan["taxable_end_balance"])
        self.assertEqual(jan["retirement_start_balance"], jan["retirement_end_balance"])

        # Verify summary & retirement_analytics fields
        self.assertTrue(res["summary"]["has_taxable_retirement_breakdown"])
        self.assertEqual(res["summary"]["taxable_investments_balance"], 600000.0)
        self.assertEqual(res["summary"]["retirement_balance"], 1050000.0)
        self.assertTrue(res["retirement_analytics"]["has_taxable_retirement_breakdown"])
        self.assertEqual(
            res["retirement_analytics"]["taxable_investments_balance"], 600000.0
        )
        self.assertEqual(res["retirement_analytics"]["retirement_balance"], 1050000.0)
        self.assertEqual(
            res["retirement_analytics"]["taxable_accessible_balance"], 700000.0
        )
        self.assertEqual(
            res["retirement_analytics"]["retirement_accounts_balance"], 1050000.0
        )

        # Verify daily_history and weekly_history include retirement_balance and taxable_balance
        self.assertEqual(res["daily_history"][-1]["date"], "2024-02-29")
        self.assertEqual(res["daily_history"][-1]["retirement_balance"], 1050000.0)
        self.assertEqual(res["daily_history"][-1]["taxable_balance"], 700000.0)
        self.assertEqual(res["weekly_history"][-1]["retirement_balance"], 1050000.0)
        self.assertEqual(res["weekly_history"][-1]["taxable_balance"], 700000.0)

        # Also test explicit account_daily_balances override
        account_daily_balances = {
            "2024-01-01": {"retirement_balance": 950000.0, "taxable_balance": 650000.0},
            "2024-01-31": {"retirement_balance": 960000.0, "taxable_balance": 640000.0},
            "2024-02-29": {"retirement_balance": 1050000.0, "taxable_balance": 700000.0},
        }
        res_daily = compute_net_worth_analytics(
            snapshots,
            snapshots_by_type=snapshots_by_type,
            account_monthly_balances=account_monthly_balances,
            account_daily_balances=account_daily_balances,
        )
        self.assertEqual(res_daily["daily_history"][0]["retirement_balance"], 950000.0)
        self.assertEqual(res_daily["daily_history"][0]["taxable_balance"], 650000.0)
        self.assertEqual(res_daily["weekly_history"][0]["retirement_balance"], 950000.0)
        self.assertEqual(res_daily["weekly_history"][0]["taxable_balance"], 650000.0)

    def test_format_utc_iso(self):
        self.assertIsNone(format_utc_iso(None))
        naive_dt = datetime(2026, 12, 1, 3, 0, 5)
        self.assertEqual(format_utc_iso(naive_dt), "2026-12-01T03:00:05Z")
        cet_tz = timezone(timedelta(hours=1))
        aware_dt = datetime(2026, 12, 1, 4, 0, 5, tzinfo=cet_tz)
        self.assertEqual(format_utc_iso(aware_dt), "2026-12-01T03:00:05Z")

    def test_fetch_net_worth_report_save_db_delegates_to_full_service(self):
        expected_payload = {
            "status": "ok",
            "summary": {
                "has_taxable_retirement_breakdown": True,
                "retirement_analytics": {"retirement_balance": 1000.0},
                "weekly_history": [{"date": "2026-12-01", "retirement_balance": 1000.0}],
            },
            "history": [],
            "updated_at": "2026-12-01T03:00:05Z",
        }
        mock_calc = AsyncMock(return_value=expected_payload)
        with patch(
            "scripts.net_worth_report.calculate_and_save_net_worth_report",
            new=mock_calc,
        ):
            res = asyncio.run(
                net_worth_report_script.fetch_net_worth_report(
                    start_date="2024-01-01",
                    email="user@example.com",
                    save_db=True,
                    quiet=True,
                )
            )
        mock_calc.assert_awaited_once_with(
            start_date="2024-01-01",
            email="user@example.com",
        )
        self.assertEqual(res, expected_payload)

    def test_parse_args_debug_flag(self):
        self.assertFalse(net_worth_report_script.parse_args([]).debug)
        self.assertTrue(net_worth_report_script.parse_args(["--debug"]).debug)

    def test_retry_monarch_call_logs_bare_timeout_and_offset(self):
        from bridge_app.services.net_worth_service import _retry_monarch_call

        calls = 0

        async def flaky_fetch(offset=0):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TimeoutError()
            return {"ok": True, "offset": offset}

        with (
            self.assertLogs("net_worth_service", level="WARNING") as cm,
            patch("bridge_app.services.net_worth_service.asyncio.sleep", new=AsyncMock()),
        ):
            result = asyncio.run(_retry_monarch_call(flaky_fetch, offset=100))

        self.assertEqual(result, {"ok": True, "offset": 100})
        self.assertEqual(calls, 2)
        joined = "\n".join(cm.output)
        self.assertIn("TimeoutError", joined)
        self.assertIn("(offset=100)", joined)

    def test_failed_sync_preserves_last_synced_at(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from sqlalchemy import delete
        from bridge_app.database import AsyncSessionLocal, engine
        from bridge_app.models import Base, NetWorthReport
        from bridge_app.services.net_worth_service import (
            calculate_and_save_net_worth_report,
            format_utc_iso,
        )

        prior_sync = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)

        async def _run():
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            async with AsyncSessionLocal() as db:
                await db.execute(delete(NetWorthReport))
                db.add(
                    NetWorthReport(
                        user_id=1,
                        start_date="2024-01-01",
                        summary={"current_net_worth": 1000.0},
                        history=[],
                        sync_status="ready",
                        last_synced_at=prior_sync,
                    )
                )
                await db.commit()

            with (
                patch(
                    "bridge_app.services.monarch.get_latest_credentials",
                    new=AsyncMock(return_value=SimpleNamespace(id=1)),
                ),
                patch(
                    "bridge_app.services.monarch.get_monarch_client",
                    new=AsyncMock(side_effect=ValueError("Monarch auth expired")),
                ),
            ):
                with self.assertRaises(ValueError):
                    await calculate_and_save_net_worth_report(start_date="2024-01-01")

            async with AsyncSessionLocal() as db:
                from sqlalchemy.future import select

                row = (await db.execute(select(NetWorthReport))).scalars().first()
                self.assertIsNotNone(row)
                self.assertEqual(row.sync_status, "error")
                self.assertEqual(row.error_message, "Monarch auth expired")
                self.assertEqual(
                    format_utc_iso(row.last_synced_at),
                    format_utc_iso(prior_sync),
                )

        asyncio.run(_run())

    def test_incremental_year_merge_preserves_older_years_and_rechains(self):
        snapshots = [
            {"date": "2024-12-31", "balance": 100000.0},
            {"date": "2025-12-31", "balance": 115000.0},
            {"date": "2026-01-31", "balance": 120000.0},
        ]
        cats = [
            {"id": "c_div", "name": "Dividends", "group": {"type": "income"}},
            {"id": "c_food", "name": "Groceries", "group": {"type": "expense"}},
        ]
        existing_history = [
            {
                "month": "2024-12",
                "interest": 100.0,
                "dividends": 500.0,
                "capital_gains": 200.0,
                "other_income": 3000.0,
                "spending": 2500.0,
                "price_change_dollars": 1234.56,
                "taxable_price_change_dollars": 1000.0,
                "retirement_price_change_dollars": 234.56,
            },
            {
                "month": "2025-12",
                "interest": 150.0,
                "dividends": 800.0,
                "capital_gains": 0.0,
                "other_income": 4000.0,
                "spending": 3200.0,
                "price_change_dollars": 5000.0,
                "taxable_price_change_dollars": 3500.0,
                "retirement_price_change_dollars": 1500.0,
            },
            {
                "month": "2026-01",
                "interest": 0.0,
                "dividends": 1.0,
                "capital_gains": 0.0,
                "other_income": 0.0,
                "spending": 1.0,
            },
        ]
        # Pass txs for BOTH 2025 (should be skipped) and 2026 (should be used)
        transactions = [
            {"date": "2025-12-15", "amount": 9999.0, "category": cats[0]},
            {"date": "2026-01-10", "amount": 450.0, "category": cats[0]},
            {"date": "2026-01-20", "amount": -1200.0, "category": cats[1]},
        ]
        investment_monthly_returns = {
            "2024-12": {
                "price_change_dollars": 99999.0,
                "taxable_price_change_dollars": 99999.0,
                "retirement_price_change_dollars": 0.0,
            },
            "2025-12": {
                "price_change_dollars": 88888.0,
                "taxable_price_change_dollars": 88888.0,
                "retirement_price_change_dollars": 0.0,
            },
            "2026-01": {
                "price_change_dollars": 3200.0,
                "taxable_price_change_dollars": 2200.0,
                "retirement_price_change_dollars": 1000.0,
            },
        }
        res = compute_net_worth_analytics(
            snapshots,
            transactions=transactions,
            categories=cats,
            refresh_years=[2026],
            existing_history=existing_history,
            investment_monthly_returns=investment_monthly_returns,
        )
        by_m = {r["month"]: r for r in res["history"]}
        # 2024 & 2025 preserved (including direct price change fields)
        self.assertEqual(by_m["2024-12"]["dividends"], 500.0)
        self.assertEqual(by_m["2024-12"]["spending"], 2500.0)
        self.assertEqual(by_m["2024-12"]["price_change_dollars"], 1234.56)
        self.assertEqual(by_m["2024-12"]["taxable_price_change_dollars"], 1000.0)
        self.assertEqual(by_m["2024-12"]["retirement_price_change_dollars"], 234.56)
        self.assertEqual(by_m["2025-12"]["interest"], 150.0)
        self.assertEqual(by_m["2025-12"]["dividends"], 800.0)
        self.assertEqual(by_m["2025-12"]["other_income"], 4000.0)
        self.assertEqual(by_m["2025-12"]["spending"], 3200.0)
        self.assertEqual(by_m["2025-12"]["price_change_dollars"], 5000.0)
        self.assertEqual(by_m["2025-12"]["taxable_price_change_dollars"], 3500.0)
        self.assertEqual(by_m["2025-12"]["retirement_price_change_dollars"], 1500.0)
        # 2026 freshly computed
        self.assertEqual(by_m["2026-01"]["dividends"], 450.0)
        self.assertEqual(by_m["2026-01"]["spending"], 1200.0)
        self.assertEqual(by_m["2026-01"]["price_change_dollars"], 3200.0)
        self.assertEqual(by_m["2026-01"]["taxable_price_change_dollars"], 2200.0)
        self.assertEqual(by_m["2026-01"]["retirement_price_change_dollars"], 1000.0)
        self.assertTrue(res["retirement_analytics"]["has_transactions"])

    def test_sync_progress_helpers_and_status_endpoint(self):
        from types import SimpleNamespace
        from bridge_app.main import get_net_worth_status_endpoint
        from bridge_app.services.net_worth_service import (
            _update_net_worth_sync_progress,
            clear_net_worth_sync_progress,
            get_net_worth_sync_progress,
            init_net_worth_sync_progress,
        )

        clear_net_worth_sync_progress("2024-01-01")
        self.assertIsNone(get_net_worth_sync_progress("2024-01-01"))
        initial = init_net_worth_sync_progress("2024-01-01", years=[2025, 2026])
        self.assertEqual(initial["years"], [2026, 2025])
        self.assertEqual(initial["year_states"], {"2026": "pending", "2025": "pending"})
        self.assertEqual(initial["percent"], 5)

        updated = _update_net_worth_sync_progress("2024-01-01", percent=50)
        self.assertEqual(updated["percent"], 50)
        # Monotonic guard prevents going backwards while syncing
        non_regressing = _update_net_worth_sync_progress("2024-01-01", percent=20)
        self.assertEqual(non_regressing["percent"], 50)

        fake_report = SimpleNamespace(
            start_date="2024-01-01",
            sync_status="syncing",
            error_message=None,
            last_synced_at=None,
            updated_at=None,
        )
        try:
            with patch(
                "bridge_app.services.net_worth_service.get_latest_net_worth_report",
                new=AsyncMock(return_value=fake_report),
            ):
                status_res = asyncio.run(
                    get_net_worth_status_endpoint(start_date="2024-01-01", db=None)
                )
        finally:
            clear_net_worth_sync_progress("2024-01-01")

        self.assertEqual(status_res["sync_status"], "syncing")
        self.assertIsNotNone(status_res["progress"])
        self.assertEqual(status_res["progress"]["years"], [2026, 2025])
        self.assertEqual(status_res["progress"]["percent"], 50)

    def test_calculate_and_save_incremental_fetches_only_selected_year_transactions(self):
        from types import SimpleNamespace
        from sqlalchemy import delete
        from bridge_app.database import AsyncSessionLocal, engine
        from bridge_app.models import Base, NetWorthReport
        from bridge_app.services.net_worth_service import (
            calculate_and_save_net_worth_report,
            clear_net_worth_sync_progress,
            get_net_worth_sync_progress,
        )

        cats = [
            {"id": "c_div", "name": "Dividends", "group": {"type": "income"}},
            {"id": "c_food", "name": "Groceries", "group": {"type": "expense"}},
        ]
        fake_mm = SimpleNamespace(
            get_aggregate_snapshots=AsyncMock(
                return_value={
                    "aggregateSnapshots": [
                        {"date": "2025-12-31", "balance": 100000.0},
                        {"date": "2026-01-31", "balance": 105000.0},
                    ]
                }
            ),
            get_account_snapshots_by_type=AsyncMock(
                return_value={"snapshotsByAccountType": [], "accountTypes": []}
            ),
            get_accounts=AsyncMock(return_value={"accounts": []}),
            get_transaction_categories=AsyncMock(return_value={"categories": cats}),
            get_transactions=AsyncMock(
                return_value={
                    "allTransactions": {
                        "totalCount": 2,
                        "results": [
                            {"date": "2026-01-12", "amount": 300.0, "category": cats[0]},
                            {"date": "2026-01-18", "amount": -900.0, "category": cats[1]},
                        ],
                    }
                }
            ),
        )

        existing_history = [
            {
                "month": "2025-12",
                "interest": 50.0,
                "dividends": 700.0,
                "capital_gains": 0.0,
                "other_income": 2000.0,
                "spending": 1500.0,
            },
            {
                "month": "2026-01",
                "interest": 0.0,
                "dividends": 0.0,
                "capital_gains": 0.0,
                "other_income": 0.0,
                "spending": 0.0,
            },
        ]

        async def _run():
            clear_net_worth_sync_progress("2024-01-01")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

            async with AsyncSessionLocal() as db:
                await db.execute(delete(NetWorthReport))
                db.add(
                    NetWorthReport(
                        user_id=1,
                        start_date="2024-01-01",
                        summary={"current_net_worth": 100000.0},
                        history=existing_history,
                        sync_status="ready",
                    )
                )
                await db.commit()

            try:
                with (
                    patch(
                        "bridge_app.services.monarch.get_latest_credentials",
                        new=AsyncMock(return_value=SimpleNamespace(id=1)),
                    ),
                    patch(
                        "bridge_app.services.monarch.get_monarch_client",
                        new=AsyncMock(return_value=fake_mm),
                    ),
                ):
                    result = await calculate_and_save_net_worth_report(
                        start_date="2024-01-01", years=[2026]
                    )

                fake_mm.get_transactions.assert_awaited_once()
                kw = fake_mm.get_transactions.await_args.kwargs
                self.assertEqual(kw["start_date"], "2026-01-01")
                self.assertEqual(kw["end_date"], "2026-12-31")
                self.assertEqual(result["refreshed_years"], [2026])
                by_m = {r["month"]: r for r in result["history"]}
                self.assertEqual(by_m["2025-12"]["dividends"], 700.0)
                self.assertEqual(by_m["2025-12"]["spending"], 1500.0)
                self.assertEqual(by_m["2026-01"]["dividends"], 300.0)
                self.assertEqual(by_m["2026-01"]["spending"], 900.0)

                prog = get_net_worth_sync_progress("2024-01-01")
                self.assertEqual(prog["status"], "ready")
                self.assertEqual(prog["percent"], 100)
                self.assertEqual(prog["year_states"], {"2026": "done"})
            finally:
                clear_net_worth_sync_progress("2024-01-01")

        asyncio.run(_run())

    def test_direct_investment_price_change_excludes_credit_card_spending_leak(self):
        from bridge_app.services.net_worth_service import (
            compute_investment_monthly_price_changes,
        )

        # Reproduce exact Jan 1, 2027 scenario:
        # Net worth dropped -$1,870.03 (N26 rent -$2,011.15 + Chase DE interest +$141.12).
        # Excluded credit cards had -$26.46 and -$71.60 (-$98.06) spending.
        # Investment accounts (taxable + retirement) were completely flat ($10,166,715.73).
        inv_snaps = [
            (
                "tax1",
                "taxable_brokerage",
                [
                    ("2026-12-31", 8341079.43),
                    ("2027-01-01", 8341079.43),
                ],
            ),
            (
                "ret1",
                "retirement",
                [
                    ("2026-12-31", 1825636.30),
                    ("2027-01-01", 1825636.30),
                ],
            ),
        ]
        cats = [
            {"id": "c_int", "name": "Interest", "group": {"type": "income"}},
            {"id": "c_rent", "name": "Rent", "group": {"type": "expense"}},
            {"id": "c_furn", "name": "Furniture & Housewares", "group": {"type": "expense"}},
            {"id": "c_transit", "name": "Public Transit", "group": {"type": "expense"}},
        ]
        inv_monthly = compute_investment_monthly_price_changes(
            inv_snaps,
            inv_transactions=[],
            categories=cats,
            target_months=["2026-12", "2027-01"],
            start_date_filter="2026-12-01",
        )
        self.assertEqual(inv_monthly["2027-01"]["price_change_dollars"], 0.0)
        self.assertEqual(inv_monthly["2027-01"]["taxable_price_change_dollars"], 0.0)
        self.assertEqual(inv_monthly["2027-01"]["retirement_price_change_dollars"], 0.0)

        snapshots = [
            {"date": "2026-12-31", "balance": 10370977.10},
            {"date": "2027-01-01", "balance": 10369107.07},
        ]
        snapshots_by_type = [
            {"accountType": "brokerage", "month": "2026-12", "balance": 10166715.73},
            {"accountType": "depository", "month": "2026-12", "balance": 204261.37},
            {"accountType": "brokerage", "month": "2027-01", "balance": 10166715.73},
            {"accountType": "depository", "month": "2027-01", "balance": 202391.34},
        ]
        transactions = [
            {"date": "2027-01-01", "amount": -2011.15, "category": {"id": "c_rent"}},
            {"date": "2027-01-01", "amount": 141.12, "category": {"id": "c_int"}},
            {"date": "2027-01-01", "amount": -26.46, "category": {"id": "c_furn"}},
            {"date": "2027-01-01", "amount": -71.60, "category": {"id": "c_transit"}},
        ]
        res = compute_net_worth_analytics(
            snapshots,
            start_date_filter="2026-12-01",
            snapshots_by_type=snapshots_by_type,
            transactions=transactions,
            categories=cats,
            investment_monthly_returns=inv_monthly,
        )
        jan = {r["month"]: r for r in res["history"]}["2027-01"]
        self.assertEqual(jan["gain_amount"], -1870.03)
        self.assertEqual(jan["spending"], 2109.21)
        self.assertEqual(jan["inv_income"], 141.12)
        self.assertEqual(jan["price_change_dollars"], 0.0)
        self.assertEqual(jan["investable_price_change_dollars"], 0.0)
        self.assertEqual(jan["taxable_price_change_dollars"], 0.0)
        self.assertEqual(jan["retirement_price_change_dollars"], 0.0)
        self.assertEqual(jan["total_return_dollars"], 141.12)

    def test_direct_investment_price_change_strips_external_transfers_and_dividends(self):
        from bridge_app.services.net_worth_service import (
            compute_investment_monthly_price_changes,
        )

        # Start = $100,000, End = $112,500 (+$12,500 raw Δ)
        # External transfer in = +$10,000, Dividend = +$500, Reinvest = -$500 (ignored)
        # True Market Price Δ = 12,500 - 10,000 - 500 = +$2,000
        inv_snaps = [
            (
                "brok1",
                "taxable_brokerage",
                [
                    ("2026-11-30", 100000.0),
                    ("2026-12-31", 112500.0),
                ],
            )
        ]
        cats = [
            {"id": "c_div", "name": "Dividends", "group": {"type": "income"}},
            {"id": "c_trf", "name": "Transfer", "group": {"type": "transfer"}},
            {"id": "c_buy", "name": "Buy", "group": {"type": "transfer"}},
        ]
        inv_txs = [
            {
                "account": {"id": "brok1"},
                "date": "2026-12-05",
                "amount": 10000.0,
                "category": {"id": "c_trf"},
                "merchant": {"name": "ACH Transfer In"},
            },
            {
                "account": {"id": "brok1"},
                "date": "2026-12-15",
                "amount": 500.0,
                "category": {"id": "c_div"},
                "merchant": {"name": "VTI Dividend"},
            },
            {
                "account": {"id": "brok1"},
                "date": "2026-12-15",
                "amount": -500.0,
                "category": {"id": "c_buy"},
                "merchant": {"name": "Dividend Reinvestment"},
            },
        ]
        inv_monthly = compute_investment_monthly_price_changes(
            inv_snaps,
            inv_transactions=inv_txs,
            categories=cats,
            target_months=["2026-12"],
            start_date_filter="2026-12-01",
        )
        self.assertEqual(inv_monthly["2026-12"]["price_change_dollars"], 2000.0)
        self.assertEqual(inv_monthly["2026-12"]["taxable_price_change_dollars"], 2000.0)
        self.assertEqual(inv_monthly["2026-12"]["retirement_price_change_dollars"], 0.0)
        self.assertEqual(inv_monthly["2026-12"]["inv_passive_income"], 500.0)
        self.assertEqual(inv_monthly["2026-12"]["net_investment_flow"], 10000.0)

    def test_reclassified_monthly_moves_adjust_balances_without_double_counting(self):
        snapshots = [
            {"date": "2026-11-30", "balance": 100000.0},
            {"date": "2026-12-31", "balance": 100000.0},
        ]
        snapshots_by_type = [
            {"accountType": "depository", "month": "2026-12", "balance": 10000.0},
            {"accountType": "brokerage", "month": "2026-12", "balance": 85000.0},
            {"accountType": "other_asset", "month": "2026-12", "balance": 5000.0},
        ]
        moves = {
            "2026-12": [
                # Schwab Brokerage: brokerage -> depository
                ("brokerage", "depository", 15000.0),
                # HSA Investment (Manual) coming from other_asset -> brokerage
                ("other_asset", "brokerage", 5000.0),
                # HSA Investment (Manual) already inside Monarch's brokerage aggregate -> no-op
                ("retirement", "brokerage", 5000.0),
            ]
        }
        res = compute_net_worth_analytics(
            snapshots,
            start_date_filter="2026-11-01",
            snapshots_by_type=snapshots_by_type,
            account_monthly_balances={
                "2026-12": {"taxable_brokerage": 50000.0, "retirement": 25000.0}
            },
            reclassified_monthly_moves=moves,
        )
        dec = next(r for r in res["history"] if r["month"] == "2026-12")
        self.assertEqual(dec["balances_by_type"]["depository"], 25000.0)
        self.assertEqual(dec["balances_by_type"]["brokerage"], 75000.0)
        self.assertEqual(dec["balances_by_type"]["other_asset"], 0.0)
        self.assertEqual(dec["investable_end_balance"], 100000.0)
        self.assertEqual(dec["balances_by_type"]["taxable_brokerage"], 50000.0)
        self.assertEqual(dec["balances_by_type"]["retirement"], 25000.0)


if __name__ == "__main__":
    unittest.main()
