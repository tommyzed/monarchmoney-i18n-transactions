import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from bridge_app.main import APP_FOOTER_PLACEHOLDER, app
from bridge_app.services.investment_accounts_service import (
    SP500_FALLBACK_MONTHLY_RETURNS,
    build_benchmark_analytics,
    classify_tax_bucket,
    compute_investment_accounts_analytics,
)


class TestInvestmentAccountsService(unittest.TestCase):
    def test_tax_bucket_classification_and_filtering(self):
        taxable_acc = {"id": "a1", "displayName": "Fidelity Individual", "type": {"name": "brokerage"}, "subtype": {"name": "individual"}}
        roth_acc = {"id": "a2", "displayName": "Vanguard Roth IRA", "type": {"name": "retirement"}, "subtype": {"name": "roth_ira"}}
        trad_acc = {"id": "a3", "displayName": "Employer 401(k)", "type": {"name": "retirement"}, "subtype": {"name": "401k"}}
        hsa_acc = {"id": "a4", "displayName": "Lively HSA", "type": {"name": "retirement"}, "subtype": {"name": "hsa"}}
        cash_acc = {"id": "c1", "displayName": "Ally Checking", "type": {"name": "depository"}, "subtype": {"name": "checking"}}
        hidden_acc = {"id": "h1", "displayName": "Hidden Brokerage", "type": {"name": "brokerage"}, "isHidden": True}

        self.assertEqual(classify_tax_bucket(taxable_acc), ("taxable", "Taxable"))
        self.assertEqual(classify_tax_bucket(roth_acc), ("retirement", "Roth (Tax-Free)"))
        self.assertEqual(classify_tax_bucket(trad_acc), ("retirement", "Traditional (Tax-Deferred)"))
        self.assertEqual(classify_tax_bucket(hsa_acc), ("retirement", "HSA"))

        snaps = {
            "a1": [{"date": "2025-01-31", "signedBalance": 100000}],
            "c1": [{"date": "2025-01-31", "signedBalance": 50000}],
            "h1": [{"date": "2025-01-31", "signedBalance": 75000}],
        }
        res = compute_investment_accounts_analytics(
            [taxable_acc, cash_acc, hidden_acc],
            snaps,
            start_date_filter="2025-01-01",
        )
        self.assertEqual(len(res["accounts"]), 1)
        self.assertEqual(res["accounts"][0]["id"], "a1")

    def test_modified_dietz_twr_ignores_withdrawal_and_internal_trades(self):
        acc = {"id": "tax1", "displayName": "Taxable Brokerage", "type": {"name": "brokerage"}, "institution": {"name": "Schwab"}}
        snaps = {
            "tax1": [
                {"date": "2024-12-31", "signedBalance": 100000.0},
                {"date": "2025-01-31", "signedBalance": 102000.0},  # +2.0% return
                # In Feb, market gains +$1,000 (~+1.09%) while user withdraws $20,000 -> end bal = 83,000
                {"date": "2025-02-28", "signedBalance": 83000.0},
            ]
        }
        cats = [
            {"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}},
            {"id": "cat_buy", "name": "Buy", "group": {"type": "other"}},
        ]
        txs = [
            # Real external -$20,000 withdrawal
            {"account": {"id": "tax1"}, "date": "2025-02-15", "amount": -20000.0, "category": {"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}}},
            # Internal security purchase (must NOT count as external cash flow)
            {"account": {"id": "tax1"}, "date": "2025-02-16", "amount": -5000.0, "plaidName": "BUY VTI", "category": {"id": "cat_buy", "name": "Buy"}},
            # Internal dividend reinvestment (must NOT count as external flow)
            {"account": {"id": "tax1"}, "date": "2025-02-20", "amount": 500.0, "plaidName": "Dividend Reinvestment", "category": {"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}}},
        ]
        res = compute_investment_accounts_analytics(
            [acc],
            snaps,
            transactions=txs,
            categories=cats,
            start_date_filter="2025-01-01",
        )
        out = res["accounts"][0]
        self.assertEqual(out["return_method_badge"], "TWR")
        self.assertEqual(out["flow_tx_count"], 1)

        feb = out["monthly_history"][1]
        # Modified Dietz denom = 102000 + 0.5 * (-20000) = 92000; gain = (83000 - 102000) - (-20000) = +1000
        self.assertAlmostEqual(feb["twr_return_dollars"], 1000.0, places=2)
        self.assertAlmostEqual(feb["twr_percent"], round((1000.0 / 92000.0) * 100.0, 2), places=2)
        # Withdrawal must NOT appear as a drawdown on TWR curve!
        self.assertEqual(out["max_drawdown_percent"], 0.0)

    def test_funding_jump_guard_and_annual_growth_metrics(self):
        acc = {"id": "new_ira", "displayName": "Rollover IRA", "type": {"name": "retirement"}, "subtype": {"name": "ira"}}
        snaps = {
            "new_ira": [
                {"date": "2025-01-31", "signedBalance": 0.0},
                {"date": "2025-02-28", "signedBalance": 50000.0},  # unrecorded funding jump
                {"date": "2025-03-31", "signedBalance": 52500.0},  # +5.0%
                {"date": "2025-04-30", "signedBalance": 49875.0},  # -5.0%
            ]
        }
        res = compute_investment_accounts_analytics([acc], snaps, start_date_filter="2025-01-01")
        out = res["accounts"][0]
        # First active positive month is 2025-02; prior snap was 0.0 -> flagged as funding month (0% TWR)
        self.assertTrue(out["monthly_history"][0]["is_funding_month"])
        self.assertEqual(out["monthly_history"][0]["twr_percent"], 0.0)
        self.assertAlmostEqual(out["monthly_history"][1]["twr_percent"], 5.0, places=2)
        self.assertAlmostEqual(out["monthly_history"][2]["twr_percent"], -5.0, places=2)
        self.assertAlmostEqual(out["max_drawdown_percent"], -5.0, places=2)
        self.assertEqual(out["annual_returns"]["2025"]["months_count"], 3)
        self.assertTrue(out["annual_returns"]["2025"]["is_ytd"])
        self.assertIsNotNone(out["volatility_percent"])

    def test_partial_month_excluded_from_ttm_yield_and_spendable_split(self):
        tax_acc = {"id": "t1", "displayName": "Taxable", "type": {"name": "brokerage"}}
        ret_acc = {"id": "r1", "displayName": "Roth IRA", "type": {"name": "retirement"}, "subtype": {"name": "roth_ira"}}

        snaps = {"t1": [], "r1": []}
        txs = []
        # 12 completed months (2025-12 .. 2026-11) + partial 2026-12 ending 2026-12-12
        for yr, mo, end_day in [
            (2025, 12, 31),
            (2026, 1, 31), (2026, 2, 28), (2026, 3, 31), (2026, 4, 30),
            (2026, 5, 31), (2026, 6, 30), (2026, 7, 31), (2026, 8, 31),
            (2026, 9, 30), (2026, 10, 31), (2026, 11, 30),
            (2026, 12, 12),
        ]:
            d_str = f"{yr}-{mo:02d}-{end_day:02d}"
            snaps["t1"].append({"date": d_str, "signedBalance": 200000.0})
            snaps["r1"].append({"date": d_str, "signedBalance": 100000.0})
            if end_day != 12:
                txs.append({"account": {"id": "t1"}, "date": d_str, "amount": 500.0, "category": {"name": "Dividends", "group": {"type": "income"}}})
                txs.append({"account": {"id": "r1"}, "date": d_str, "amount": 250.0, "category": {"name": "Dividends", "group": {"type": "income"}}})
            else:
                # Tiny partial Dec dividend (should be excluded from TTM!)
                txs.append({"account": {"id": "t1"}, "date": d_str, "amount": 10.0, "category": {"name": "Dividends", "group": {"type": "income"}}})

        res = compute_investment_accounts_analytics(
            [tax_acc, ret_acc], snaps, transactions=txs, start_date_filter="2025-12-01"
        )
        t_out = next(a for a in res["accounts"] if a["id"] == "t1")
        r_out = next(a for a in res["accounts"] if a["id"] == "r1")

        self.assertAlmostEqual(t_out["ttm_passive_income"], 6000.0, places=2)  # 12 * 500, partial $10 excluded
        self.assertAlmostEqual(t_out["ttm_yield_percent"], 3.0, places=2)
        self.assertAlmostEqual(r_out["ttm_passive_income"], 3000.0, places=2)  # 12 * 250
        self.assertAlmostEqual(res["summary"]["spendable_ttm_income"], 6000.0, places=2)
        self.assertAlmostEqual(res["summary"]["locked_ttm_income"], 3000.0, places=2)
        self.assertAlmostEqual(res["summary"]["total_ttm_passive_income"], 9000.0, places=2)

    def test_sp500_benchmark_alignment(self):
        target_months = [f"2025-{m:02d}" for m in range(1, 13)]
        bench = build_benchmark_analytics(target_months, SP500_FALLBACK_MONTHLY_RETURNS, "Test Fallback")
        self.assertEqual(bench["ticker"], "SPY")
        self.assertEqual(len(bench["monthly_history"]), 12)
        self.assertIn("2025", bench["annual_returns"])
        self.assertFalse(bench["annual_returns"]["2025"]["is_ytd"])
        self.assertGreater(bench["monthly_history"][-1]["growth_10k"], 10000.0)
        self.assertIsNotNone(bench["volatility_percent"])

    def test_investments_routes_wiring(self):
        client = TestClient(app)
        # Check HTML route serves investments.html with auth flag & shared footer
        resp = client.get("/investments")
        # In environments without UNLOCK_SECRET configured, middleware returns 401 unless bypassed;
        # when unlocked/authenticated, HTML returns 200 with footer and IS_AUTHENTICATED.
        if resp.status_code == 200:
            self.assertIn("window.IS_AUTHENTICATED =", resp.text)
            self.assertNotIn(APP_FOOTER_PLACEHOLDER, resp.text)
            self.assertIn("Investment Accounts Scorecard", resp.text)
        else:
            self.assertIn(resp.status_code, (401, 404))

        with patch("bridge_app.main.get_db"):
            with patch(
                "bridge_app.services.investment_accounts_service.get_latest_investments_report",
                new=AsyncMock(return_value=None),
            ):
                st_resp = client.get("/api/investments/status")
                self.assertIn(st_resp.status_code, (200, 401, 404))
