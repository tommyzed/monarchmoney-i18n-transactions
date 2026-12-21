#!/usr/bin/env python3
"""
Net Worth Performance Report Generator (Read-Only)
Fetches daily aggregate snapshots from Monarch Money and computes monthly and cumulative
net worth performance analytics.

Usage:
    python scripts/net_worth_report.py --start-date 2024-01-01
    python scripts/net_worth_report.py --start-date 2024-01-01 --json
    python scripts/net_worth_report.py --start-date 2024-01-01 --save-db
    python scripts/net_worth_report.py --start-date 2024-01-01 --png net_worth_chart.png
"""

import argparse
import asyncio
import datetime
import json
import logging
import os
import sys
import time

logger = logging.getLogger("net_worth_report")

# Ensure repository root is on sys.path
repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from bridge_app.database import AsyncSessionLocal
from bridge_app.services.monarch import get_latest_credentials, get_monarch_client
from bridge_app.services.net_worth_service import (
    _retry_monarch_call,
    calculate_and_save_net_worth_report,
    compute_net_worth_analytics,
    generate_net_worth_png,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate read-only Net Worth Performance analytics from Monarch Money."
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
        help="Persist calculated report into the database for the web UI.",
    )
    parser.add_argument(
        "--png",
        type=str,
        default=None,
        help="Optional output file path to render a high-res PNG chart.",
    )
    parser.add_argument(
        "--email",
        type=str,
        default=None,
        help="Optional Monarch account email to query credentials for.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        default=False,
        help="Enable verbose debug logging.",
    )
    return parser.parse_args(argv)


async def fetch_net_worth_report(
    start_date: str = "2024-01-01",
    email: str = None,
    save_db: bool = False,
    quiet: bool = False,
):
    t_start = time.monotonic()
    if email:
        os.environ["MM_EMAIL"] = email

    logger.info(
        f"Starting net worth report run: start_date={start_date}, save_db={save_db}"
    )

    if save_db:
        payload = await calculate_and_save_net_worth_report(
            start_date=start_date,
            email=email,
        )
        logger.info(
            f"Completed net worth report run (save_db=True) in {time.monotonic() - t_start:.2f}s"
        )
        if not quiet:
            print(f"💾 Successfully saved Net Worth report (since {start_date}) to database.")
        return payload

    async with AsyncSessionLocal() as session:
        logger.debug("Looking up latest Monarch Money credentials in database...")
        creds = await get_latest_credentials(session)
        if not creds:
            raise RuntimeError(
                "No Monarch Money credentials found in database. Run 'python scripts/cookie_login.py' first."
            )
        logger.debug(f"Found credentials record id={creds.id}")

        t_auth = time.monotonic()
        mm = await get_monarch_client(session, creds.id)
        logger.info(
            f"Monarch client ready in {time.monotonic() - t_auth:.2f}s "
            f"(timeout={getattr(mm, 'timeout', '?')}s)"
        )
        end_date = datetime.date.today().strftime("%Y-%m-%d")

        t_snaps = time.monotonic()
        logger.info(f"Fetching aggregate snapshots ({start_date} to {end_date})...")
        res = await _retry_monarch_call(
            mm.get_aggregate_snapshots,
            start_date=start_date,
            end_date=end_date,
        )
        snapshots = res.get("aggregateSnapshots", []) if isinstance(res, dict) else []
        logger.info(
            f"Fetched {len(snapshots)} aggregate snapshots in {time.monotonic() - t_snaps:.2f}s"
        )

        t_calc = time.monotonic()
        payload = compute_net_worth_analytics(snapshots, start_date_filter=start_date)
        logger.info(
            f"Computed net worth analytics in {time.monotonic() - t_calc:.2f}s "
            f"(total run {time.monotonic() - t_start:.2f}s)"
        )

        return payload


def print_formatted_report(data: dict):
    summary = data.get("summary") or {}
    history = data.get("history") or []

    if not summary or not history:
        print("No net worth snapshot data found for the specified date range.")
        return

    header = (
        f"MONARCH MONEY NET WORTH PERFORMANCE ({summary['start_date']} to {summary['latest_date']})"
    )
    print("=" * len(header))
    print(header)
    print("=" * len(header))
    print()

    print("--- EXECUTIVE SUMMARY ---")
    print(f"Current Net Worth             : ${summary['current_net_worth']:>14,.2f}")
    print(f"Starting Net Worth            : ${summary['starting_net_worth']:>14,.2f}")
    total_sign = "+" if summary["total_gain_amount"] >= 0 else ""
    pct_sign = "+" if summary["total_gain_percent"] >= 0 else ""
    print(
        f"Total Cumulative Gain         : {total_sign}${summary['total_gain_amount']:>13,.2f} ({pct_sign}{summary['total_gain_percent']:.2f}%)"
    )
    print(
        f"All-Time High Net Worth       : ${summary['peak_net_worth']:>14,.2f} ({summary['peak_month']})"
    )
    best_sign = "+" if summary["best_month_percent"] >= 0 else ""
    worst_sign = "+" if summary["worst_month_percent"] >= 0 else ""
    avg_sign = "+" if summary["avg_monthly_gain_percent"] >= 0 else ""
    print(
        f"Best Month                    : {summary['best_month']:>15} ({best_sign}{summary['best_month_percent']:.2f}%)"
    )
    print(
        f"Worst Month                   : {summary['worst_month']:>15} ({worst_sign}{summary['worst_month_percent']:.2f}%)"
    )
    ann_val = summary.get("annualized_gain_percent", 0.0)
    ann_sign = "+" if ann_val >= 0 else ""
    print(f"Annualized Yearly Return      : {ann_sign}{ann_val:>14.2f}%")
    print(f"Avg Monthly Return            : {avg_sign}{summary['avg_monthly_gain_percent']:>14.2f}%")
    print()

    print("--- MONTHLY PERFORMANCE BREAKDOWN ---")
    print(
        f"  {'Month':<10} | {'Start Balance':>15} | {'End Balance':>15} | {'Monthly Gain ($)':>16} | {'Monthly (%)':>11} | {'Cumulative (%)':>14}"
    )
    print("  " + "-" * 94)
    for row in history:
        m_sign = "+" if row["gain_amount"] >= 0 else ""
        mp_sign = "+" if row["gain_percent"] >= 0 else ""
        cp_sign = "+" if row["cumulative_gain_percent"] >= 0 else ""
        print(
            f"  {row['month']:<10} | ${row['start_balance']:>14,.2f} | ${row['end_balance']:>14,.2f} | "
            f"{m_sign}${row['gain_amount']:>14,.2f} | {mp_sign}{row['gain_percent']:>9.2f}% | {cp_sign}{row['cumulative_gain_percent']:>12.2f}%"
        )
    print("=" * len(header))


def main():
    args = parse_args()

    if args.debug:
        log_level = logging.DEBUG
    else:
        env_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
        log_level = getattr(logging, env_level, logging.INFO)

    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr if args.json else sys.stdout,
        force=True,
    )
    logging.getLogger("gql").setLevel(logging.WARNING)

    try:
        report_data = asyncio.run(
            fetch_net_worth_report(
                start_date=args.start_date,
                email=args.email,
                save_db=args.save_db,
                quiet=args.json,
            )
        )

        if args.png:
            png_bytes = generate_net_worth_png(report_data)
            if png_bytes is None:
                print(
                    "⚠️ Warning: Could not generate PNG chart (matplotlib not installed or empty data).",
                    file=sys.stderr,
                )
            else:
                with open(args.png, "wb") as f:
                    f.write(png_bytes)
                if not args.json:
                    print(f"🖼️  Saved Net Worth chart PNG to {args.png}")

        if args.json:
            print(json.dumps(report_data, indent=2))
        else:
            print_formatted_report(report_data)

    except Exception as e:
        import traceback

        err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        print(f"❌ Error generating net worth report: {err_detail}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()
