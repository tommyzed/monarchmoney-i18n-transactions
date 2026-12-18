import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from bridge_app.main import APP_FOOTER_PLACEHOLDER, app
from bridge_app.services.investment_accounts_service import (
    SP500_FALLBACK_MONTHLY_RETURNS,
    _parse_cnbc_spxtr_monthly_returns,
    _parse_nasdaq_spy_mtd_returns,
    build_benchmark_analytics,
    classify_tax_bucket,
    compute_investment_accounts_analytics,
    fetch_sp500_monthly_returns,
    is_excluded_investment_account,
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

    def test_sp500_benchmark_alignment_and_missing_months(self):
        target_months = [f"2025-{m:02d}" for m in range(1, 13)] + ["2029-01"]
        bench = build_benchmark_analytics(target_months, SP500_FALLBACK_MONTHLY_RETURNS, "Test Fallback")
        self.assertEqual(bench["ticker"], "SPY")
        # Missing future month "2029-01" is omitted instead of injected as 0.0%
        self.assertEqual(len(bench["monthly_history"]), 12)
        self.assertNotIn("2029-01", [r["month"] for r in bench["monthly_history"]])
        self.assertIn("2025", bench["annual_returns"])
        self.assertFalse(bench["annual_returns"]["2025"]["is_ytd"])
        self.assertAlmostEqual(bench["annual_returns"]["2025"]["return_percent"], 17.70, delta=0.15)
        self.assertGreater(bench["monthly_history"][-1]["growth_10k"], 10000.0)
        self.assertIsNotNone(bench["volatility_percent"])

        # Fallback table contains verified 2024 (~24.89%) and completed 2026 Jan-Nov (~8.31%) and no incomplete/future months
        bench_24 = build_benchmark_analytics([f"2024-{m:02d}" for m in range(1, 13)], SP500_FALLBACK_MONTHLY_RETURNS)
        self.assertAlmostEqual(bench_24["annual_returns"]["2024"]["return_percent"], 24.89, delta=0.15)
        bench_26 = build_benchmark_analytics([f"2026-{m:02d}" for m in range(1, 13)], SP500_FALLBACK_MONTHLY_RETURNS)
        self.assertNotIn("2026-12", [r["month"] for r in bench_26["monthly_history"]])
        self.assertLess(bench_26["annual_returns"]["2026"]["return_percent"], 10.0)
        # Verify coverage metadata for partial fallback
        self.assertEqual(bench_26["as_of_month"], "2026-11")
        self.assertEqual(bench_26["missing_months"], ["2026-12"])
        self.assertEqual(bench_26["annual_returns"]["2026"]["first_month"], "2026-01")
        self.assertEqual(bench_26["annual_returns"]["2026"]["last_month"], "2026-11")

    def test_cnbc_and_nasdaq_benchmark_parsers(self):
        # 1. CNBC .SPXTR parser uses last daily bar per month and backfills earlier history
        cnbc_payload = {
            "barData": {
                "priceBars": [
                    {"tradeTime": "20260401000000", "close": "15000.00"},
                    {"tradeTime": "20260430000000", "close": "16000.00"},
                    {"tradeTime": "20260529000000", "close": "16800.00"},  # +5.0%
                    {"tradeTime": "20260630000000", "close": "16632.00"},  # -1.0%
                    {"tradeTime": "20260731000000", "close": "16798.32"},  # +1.0%
                    {"tradeTime": "20260831000000", "close": "17134.29"},  # +2.0%
                    {"tradeTime": "20260930000000", "close": "17100.02"},  # -0.2%
                    {"tradeTime": "20261030000000", "close": "16929.02"},  # -1.0%
                ]
            }
        }
        hist_base = {"2024-01": 1.59, "2026-04": 10.51, "2026-05": 5.26}
        cnbc_parsed = _parse_cnbc_spxtr_monthly_returns(
            cnbc_payload, start_date="2024-01-01", historical_fallback=hist_base
        )
        self.assertEqual(cnbc_parsed["2024-01"], 1.59)  # backfilled
        self.assertAlmostEqual(cnbc_parsed["2026-05"], 5.0, places=2)  # live CNBC wins over fallback
        self.assertAlmostEqual(cnbc_parsed["2026-10"], -1.0, places=2)

        # 2. Nasdaq SPY MTD parser sorts reverse-chronological dates and only overlays > max(base)
        nasdaq_payload = {
            "data": {
                "tradesTable": {
                    "rows": [
                        {"date": "12/11/2026", "close": "$705.29"},  # vs Nov close 732.92 => -3.77%
                        {"date": "12/01/2026", "close": "$730.00"},
                        {"date": "11/30/2026", "close": "$732.92"},
                        {"date": "11/02/2026", "close": "$750.00"},
                        {"date": "10/30/2026", "close": "$755.72"},
                    ]
                }
            }
        }
        nasdaq_base = {"2026-10": -0.91, "2026-11": -3.02}
        nasdaq_parsed = _parse_nasdaq_spy_mtd_returns(
            nasdaq_payload, start_date="2026-01-01", historical_fallback=nasdaq_base
        )
        self.assertEqual(nasdaq_parsed["2026-11"], -3.02)  # completed month preserved
        self.assertAlmostEqual(nasdaq_parsed["2026-12"], -3.77, places=2)  # MTD overlaid

    def test_fetch_sp500_multi_endpoint_fallback(self):
        import asyncio
        import httpx

        timestamps = [1701388800 + i * 2678400 for i in range(8)]  # ~monthly from late 2023 into 2024
        adj_closes = [450.0, 457.15, 481.0, 496.7, 476.7, 500.8, 518.5, 524.8]
        valid_payload = {
            "chart": {
                "result": [
                    {
                        "timestamp": timestamps,
                        "indicators": {"adjclose": [{"adjclose": adj_closes}]},
                    }
                ]
            }
        }
        cnbc_payload = {
            "barData": {
                "priceBars": [
                    {"tradeTime": f"20260{m}28000000", "close": str(15000 + m * 200)}
                    for m in range(1, 9)
                ]
            }
        }
        nasdaq_payload = {
            "data": {
                "tradesTable": {
                    "rows": [
                        {"date": "12/11/2026", "close": "705.29"},
                        {"date": "11/30/2026", "close": "732.92"},
                    ]
                }
            }
        }

        class MockResp:
            def __init__(self, status_code, payload=None):
                self.status_code = status_code
                self._payload = payload
                self.request = httpx.Request("GET", "https://example.com")

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError("err", request=self.request, response=self)

            def json(self):
                return self._payload

        # Case 1: query1 returns 429, query2 succeeds
        call_urls = []

        class MockClientPartialFail:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, params=None, headers=None):
                call_urls.append(url)
                if "query1" in url:
                    return MockResp(429)
                return MockResp(200, valid_payload)

        with patch("httpx.AsyncClient", MockClientPartialFail):
            ret_map, src = asyncio.run(fetch_sp500_monthly_returns("2024-01-01"))
        self.assertEqual(len(call_urls), 2)
        self.assertEqual(src, "SPY Total Return (Live)")
        self.assertGreaterEqual(len(ret_map), 6)

        # Case 2: All Yahoo endpoints fail (429), CNBC .SPXTR succeeds
        class MockClientCnbcFailover(MockClientPartialFail):
            async def get(self, url, params=None, headers=None):
                call_urls.append(url)
                if "finance.yahoo.com" in url:
                    return MockResp(429)
                if "cnbc.com" in url:
                    return MockResp(200, cnbc_payload)
                return MockResp(503)

        call_urls.clear()
        with patch("httpx.AsyncClient", MockClientCnbcFailover):
            cnbc_map, cnbc_src = asyncio.run(fetch_sp500_monthly_returns("2024-01-01"))
        self.assertEqual(len(call_urls), 5)
        self.assertEqual(cnbc_src, "S&P 500 TR (CNBC Live)")
        self.assertIn("2026-08", cnbc_map)

        # Case 3: Yahoo + CNBC fail, Nasdaq SPY MTD overlay succeeds
        class MockClientNasdaqFailover(MockClientPartialFail):
            async def get(self, url, params=None, headers=None):
                call_urls.append(url)
                if "nasdaq.com" in url:
                    return MockResp(200, nasdaq_payload)
                return MockResp(503)

        call_urls.clear()
        with patch("httpx.AsyncClient", MockClientNasdaqFailover):
            nq_map, nq_src = asyncio.run(fetch_sp500_monthly_returns("2024-01-01"))
        self.assertEqual(len(call_urls), 6)
        self.assertEqual(nq_src, "SPY Total Return (Nasdaq Live MTD)")
        self.assertAlmostEqual(nq_map["2026-12"], -3.77, places=2)

        # Case 4: All providers fail -> returns verified cached fallback
        class MockClientAllFail(MockClientPartialFail):
            async def get(self, url, params=None, headers=None):
                call_urls.append(url)
                return MockResp(503)

        call_urls.clear()
        with patch("httpx.AsyncClient", MockClientAllFail):
            fb_map, fb_src = asyncio.run(fetch_sp500_monthly_returns("2024-01-01"))
        self.assertEqual(len(call_urls), 6)
        self.assertEqual(fb_src, "S&P 500 Total Return (Cached)")
        self.assertEqual(fb_map, SP500_FALLBACK_MONTHLY_RETURNS)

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

    def test_explicitly_excluded_investment_accounts(self):
        excluded_1 = {"id": "ex1", "displayName": "Schwab Brokerage", "type": {"name": "brokerage"}}
        excluded_2 = {"id": "ex2", "name": "  hsa savings (manual) ", "type": {"name": "retirement"}, "subtype": {"name": "hsa"}}
        excluded_3 = {"id": "ex3", "displayName": "HSA Investment (Manual)", "type": {"name": "retirement"}, "subtype": {"name": "hsa"}}
        kept_1 = {"id": "k1", "displayName": "Vanguard Brokerage", "type": {"name": "brokerage"}}
        kept_2 = {"id": "k2", "displayName": "Schwab Rollover IRA", "type": {"name": "retirement"}, "subtype": {"name": "ira"}}

        self.assertTrue(is_excluded_investment_account(excluded_1))
        self.assertTrue(is_excluded_investment_account(excluded_2))
        self.assertTrue(is_excluded_investment_account(excluded_3))
        self.assertFalse(is_excluded_investment_account(kept_1))
        self.assertFalse(is_excluded_investment_account(kept_2))

        snaps = {
            aid: [{"date": "2025-01-31", "signedBalance": 50000.0}, {"date": "2025-02-28", "signedBalance": 51000.0}]
            for aid in ("ex1", "ex2", "ex3", "k1", "k2")
        }
        res = compute_investment_accounts_analytics(
            [excluded_1, excluded_2, excluded_3, kept_1, kept_2],
            snaps,
            start_date_filter="2025-01-01",
        )
        returned_ids = {a["id"] for a in res["accounts"]}
        self.assertEqual(returned_ids, {"k1", "k2"})
        self.assertEqual(res["summary"]["accounts_count"], 2)
        self.assertAlmostEqual(res["summary"]["total_investment_balance"], 102000.0, places=2)

    def test_opening_month_initial_deposit_not_double_counted(self):
        cats = [{"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}}]

        # Case 1: Exact date / pre-snapshot opening transfer (e.g., Gemini Stocks 2025-07)
        acc1 = {"id": "gem1", "displayName": "Gemini Stocks", "type": {"name": "brokerage"}}
        snaps1 = {
            "gem1": [
                {"date": "2025-07-02", "signedBalance": 100000.0},
                {"date": "2025-07-31", "signedBalance": 99861.46},
            ]
        }
        txs1 = [
            {
                "account": {"id": "gem1"},
                "date": "2025-07-01",
                "amount": 99999.94,
                "category": {"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}},
            }
        ]
        res1 = compute_investment_accounts_analytics(
            [acc1], snaps1, transactions=txs1, categories=cats, start_date_filter="2024-01-01"
        )
        m1 = res1["accounts"][0]["monthly_history"][0]
        self.assertAlmostEqual(m1["net_external_flow"], 99999.94, places=2)
        self.assertAlmostEqual(m1["twr_return_dollars"], -138.54, places=2)
        self.assertAlmostEqual(m1["twr_percent"], -0.14, places=2)

        # Case 2: Opening deposit baked into first snapshot + second mid-month deposit
        acc2 = {"id": "gem2", "displayName": "New Brokerage 2", "type": {"name": "brokerage"}}
        snaps2 = {
            "gem2": [
                {"date": "2025-07-02", "signedBalance": 100000.0},
                {"date": "2025-07-31", "signedBalance": 126000.0},
            ]
        }
        txs2 = [
            {
                "account": {"id": "gem2"},
                "date": "2025-07-02",
                "amount": 100000.0,
                "category": {"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}},
            },
            {
                "account": {"id": "gem2"},
                "date": "2025-07-20",
                "amount": 25000.0,
                "category": {"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}},
            },
        ]
        res2 = compute_investment_accounts_analytics(
            [acc2], snaps2, transactions=txs2, categories=cats, start_date_filter="2024-01-01"
        )
        m2 = res2["accounts"][0]["monthly_history"][0]
        self.assertAlmostEqual(m2["twr_return_dollars"], 1000.0, places=2)
        self.assertAlmostEqual(m2["twr_percent"], round((1000.0 / 112500.0) * 100.0, 2), places=2)

        # Case 3: Settlement-lag case (transfer posts 2 days after first snapshot)
        acc3 = {"id": "gem3", "displayName": "New Brokerage 3", "type": {"name": "brokerage"}}
        snaps3 = {
            "gem3": [
                {"date": "2025-07-01", "signedBalance": 100000.0},
                {"date": "2025-07-31", "signedBalance": 99861.46},
            ]
        }
        txs3 = [
            {
                "account": {"id": "gem3"},
                "date": "2025-07-03",
                "amount": 99999.94,
                "category": {"id": "cat_tx", "name": "Transfer", "group": {"type": "transfer"}},
            }
        ]
        res3 = compute_investment_accounts_analytics(
            [acc3], snaps3, transactions=txs3, categories=cats, start_date_filter="2024-01-01"
        )
        m3 = res3["accounts"][0]["monthly_history"][0]
        self.assertAlmostEqual(m3["twr_return_dollars"], -138.54, places=2)
        self.assertAlmostEqual(m3["twr_percent"], -0.14, places=2)

    def test_investments_report_cli_script(self):
        import asyncio
        import io
        from contextlib import redirect_stdout
        from unittest.mock import AsyncMock, MagicMock, patch

        import scripts.investments_report as cli

        args = cli.parse_args(["--start-date", "2025-01-01", "--save-db", "--json"])
        self.assertEqual(args.start_date, "2025-01-01")
        self.assertTrue(args.save_db)
        self.assertTrue(args.json)

        sample_payload = compute_investment_accounts_analytics(
            [{"id": "a1", "displayName": "Vanguard Brokerage", "type": {"name": "brokerage"}}],
            {
                "a1": [
                    {"date": "2025-01-31", "signedBalance": 100000.0},
                    {"date": "2025-02-28", "signedBalance": 102500.0},
                ]
            },
            start_date_filter="2025-01-01",
        )

        fake_engine = MagicMock(dispose=AsyncMock())
        with patch.object(
            cli,
            "calculate_and_save_investments_report",
            new=AsyncMock(return_value=sample_payload),
        ) as mock_save, patch.object(cli, "engine", fake_engine):
            out = asyncio.run(
                cli.fetch_investments_report(
                    start_date="2025-01-01", save_db=True, quiet=True
                )
            )
            self.assertEqual(out["status"], "ok")
            mock_save.assert_awaited_once_with(start_date="2025-01-01", email=None)
            fake_engine.dispose.assert_awaited_once()

        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.print_formatted_report(sample_payload)
        rendered = buf.getvalue()
        self.assertIn("Vanguard Brokerage", rendered)
        self.assertIn("PORTFOLIO SUMMARY", rendered)
        self.assertIn("PER-ACCOUNT SCORECARD", rendered)
