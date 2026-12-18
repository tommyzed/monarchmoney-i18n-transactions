#!/usr/bin/env python3
"""
Investment Accounts Performance Report Generator
Fetches per-account historical balance snapshots, cash-flow/yield transactions,
and S&P 500 Total Return benchmark data, then computes per-account TWR,
volatility, drawdown, and TTM passive yield analytics.

Usage:
    python scripts/investments_report.py --start-date 2024-01-01
    python scripts/investments_report.py --start-date 2024-01-01 --json
    python scripts/investments_report.py --save-db
"""

import argparse
import asyncio
import json
import os
import sys
from typing import Optional

# Ensure repository root is on sys.path
repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from bridge_app.database import AsyncSessionLocal, engine
from bridge_app.services.investment_accounts_service import (
    calculate_and_save_investments_report,
    fetch_and_compute_investments_analytics,
)
from bridge_app.services.monarch import get_latest_credentials, get_monarch_client


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate per-account Investment Performance analytics from Monarch Money."
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default="2024-01-01",
        help="Start date in YYYY-MM-DD format (default: 2024-01-01).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output raw structured JSON instead of formatted text tables.",
    )
    parser.add_argument(
        "--save-db",
        action="store_true",
        default=False,
        help="Persist calculated report into the database for the /investments web UI.",
    )
    parser.add_argument(
        "--email",
        type=str,
        default=None,
        help="Optional Monarch account email to query credentials for.",
    )
    return parser.parse_args(argv)


def _fmt_pct(value: Optional[float], signed: bool = True, width: int = 8) -> str:
    if value is None:
        return f"{'—':>{width}}"
    sign = "+" if (signed and value > 0) else ""
    return f"{sign}{value:.2f}%".rjust(width)


async def fetch_investments_report(
    start_date: str = "2024-01-01",
    email: Optional[str] = None,
    save_db: bool = False,
    quiet: bool = False,
):
    if email:
        os.environ["MM_EMAIL"] = email

    try:
        if save_db:
            payload = await calculate_and_save_investments_report(
                start_date=start_date,
                email=email,
            )
            if not quiet:
                print(
                    f"💾 Successfully saved Investment Accounts report (since {start_date}) to database."
                )
            return payload

        async with AsyncSessionLocal() as session:
            creds = await get_latest_credentials(session)
            if not creds:
                raise RuntimeError(
                    "No Monarch Money credentials found in database. Run 'python scripts/cookie_login.py' first."
                )

            mm = await get_monarch_client(session, creds.id)
            return await fetch_and_compute_investments_analytics(mm, start_date=start_date)
    finally:
        await engine.dispose()


def print_formatted_report(data: dict):
    summary = data.get("summary") or {}
    accounts = data.get("accounts") or []
    benchmark = data.get("benchmark") or {}

    if not summary or not accounts:
        print("No investment account data found for the specified date range.")
        return

    start_date = data.get("start_date", "")
    latest_date = data.get("latest_date", "")
    header = f"MONARCH MONEY INVESTMENT ACCOUNTS PERFORMANCE ({start_date} to {latest_date})"
    print("=" * len(header))
    print(header)
    print("=" * len(header))
    print()

    print("--- PORTFOLIO SUMMARY ---")
    print(f"Total Investment Balance      : ${summary.get('total_investment_balance', 0.0):>14,.2f} ({summary.get('accounts_count', len(accounts))} accounts)")
    print(f"  Taxable                     : ${summary.get('taxable_balance', 0.0):>14,.2f} ({summary.get('taxable_accounts_count', 0)} accounts)")
    print(f"  Retirement                  : ${summary.get('retirement_balance', 0.0):>14,.2f} ({summary.get('retirement_accounts_count', 0)} accounts)")
    print(f"Portfolio Return (1M / YTD)   : {_fmt_pct(summary.get('portfolio_return_1m_percent'), width=8)} / {_fmt_pct(summary.get('portfolio_return_ytd_percent'), width=8)}")
    period_label = "CAGR" if summary.get("portfolio_is_annualized") else "Period"
    print(f"Portfolio Return (1Y / {period_label:<6}): {_fmt_pct(summary.get('portfolio_return_1y_percent'), width=8)} / {_fmt_pct(summary.get('portfolio_cagr_percent'), width=8)}")
    print(f"Portfolio Max DD / Vol (σ)    : {_fmt_pct(summary.get('portfolio_max_drawdown_percent'), signed=False, width=8)} / {_fmt_pct(summary.get('portfolio_volatility_percent'), signed=False, width=8)}")
    print(
        f"TTM Passive Income            : ${summary.get('total_ttm_passive_income', 0.0):>14,.2f}/yr "
        f"({summary.get('portfolio_yield_percent', 0.0):.2f}% yield)"
    )
    if benchmark:
        print(
            f"Benchmark ({benchmark.get('name', 'S&P 500')})".ljust(30)
            + f": YTD {_fmt_pct(benchmark.get('return_ytd_percent'), width=8)} | "
            f"{period_label} {_fmt_pct(benchmark.get('cagr_percent'), width=8)} | "
            f"Source: {benchmark.get('source', 'unknown')}"
        )
    print()

    print("--- PER-ACCOUNT SCORECARD ---")
    print(
        f"  {'Account':<28} | {'Bucket':<10} | {'Method':<7} | {'Balance':>13} | "
        f"{'1M %':>8} | {'YTD %':>8} | {'CAGR %':>8} | {'Max DD':>8} | {'TTM Yield':>11}"
    )
    print("  " + "-" * 124)
    for acc in accounts:
        name = str(acc.get("name", ""))[:28]
        bucket = str(acc.get("tax_bucket_label", acc.get("tax_bucket", "")))[:10]
        method = str(acc.get("return_method_badge", ""))[:7]
        bal = float(acc.get("current_balance", 0.0))
        ttm_inc = float(acc.get("ttm_passive_income", 0.0))
        print(
            f"  {name:<28} | {bucket:<10} | {method:<7} | ${bal:>12,.0f} | "
            f"{_fmt_pct(acc.get('return_1m_percent'))} | {_fmt_pct(acc.get('return_ytd_percent'))} | "
            f"{_fmt_pct(acc.get('cagr_percent'))} | {_fmt_pct(acc.get('max_drawdown_percent'), signed=False)} | "
            f"${ttm_inc:>8,.0f}/yr"
        )
    print("=" * len(header))


def main():
    args = parse_args()

    try:
        report_data = asyncio.run(
            fetch_investments_report(
                start_date=args.start_date,
                email=args.email,
                save_db=args.save_db,
                quiet=args.json,
            )
        )

        if args.json:
            print(json.dumps(report_data, indent=2))
        else:
            print_formatted_report(report_data)

    except Exception as e:
        import traceback

        print(f"❌ Error generating investments report: {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
