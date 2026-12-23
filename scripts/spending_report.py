#!/usr/bin/env python3
"""
Spending Report Generator (Read-Only)
Fetches and analyzes transactions and cash flow aggregates from Monarch Money.

Usage:
    python scripts/spending_report.py --year 2026
    python scripts/spending_report.py --start-date 2026-01-01 --end-date 2026-06-30
    python scripts/spending_report.py --year 2026 --top 20
    python scripts/spending_report.py --year 2026 --json
"""

import argparse
import asyncio
import datetime
import json
import logging
import os
import sys
import time

logger = logging.getLogger("spending_report")
UNCATEGORIZED = 'Uncategorized'

# Ensure repository root is on sys.path
repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from bridge_app.database import AsyncSessionLocal
from bridge_app.services.monarch import get_latest_credentials, get_monarch_client
from bridge_app.services.spending_service import (
    fetch_and_compute_spending_report,
    is_taxable_earnings_account,
    is_expense_offset_match,
    compute_cc_fees_vs_benefits,
    TAXABLE_EARNINGS_CATEGORIES,
    DE_TAXABLE_INCOME_ACCOUNT_IDS,
    DE_TAXABLE_INCOME_CATEGORY_IDS,
    EXPENSE_OFFSET_CATEGORY_IDS,
    CC_ANNUAL_FEE_CATEGORY_ID,
    CC_BENEFIT_TAG_ID,
    CC_ANNUAL_FEE_CATEGORY_IDS,
    CC_BENEFIT_TAG_IDS,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate read-only spending and cash flow reports from Monarch Money."
    )
    current_year = datetime.date.today().year
    parser.add_argument(
        "--year",
        type=int,
        default=current_year,
        help=f"Calendar year to analyze (default: {current_year})",
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default=None,
        help="Custom start date (YYYY-MM-DD). Overrides --year.",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default=None,
        help="Custom end date (YYYY-MM-DD). Overrides --year.",
    )
    parser.add_argument(
        "--include-hidden",
        action="store_true",
        default=False,
        help="Include transactions marked as hidden from reports (default: False).",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=15,
        help="Number of top categories to display (default: 15).",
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



async def fetch_spending_report(
    start_date: str,
    end_date: str,
    include_hidden: bool = False,
    email: str = None,
    save_db: bool = False,
):
    t_start = time.monotonic()
    if email:
        os.environ["MM_EMAIL"] = email

    logger.info(
        f"Starting spending report run: start_date={start_date}, end_date={end_date}, "
        f"include_hidden={include_hidden}, save_db={save_db}"
    )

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

        computed = await fetch_and_compute_spending_report(
            mm,
            start_date=start_date,
            end_date=end_date,
            include_hidden=include_hidden,
        )

        if save_db:
            from bridge_app.models import SpendingReport
            from sqlalchemy.future import select
            t_db = time.monotonic()
            try:
                report_year = int(start_date[:4])
                logger.info(f"Saving {report_year} spending report to database...")
                stmt = select(SpendingReport).where(SpendingReport.year == report_year).order_by(SpendingReport.updated_at.desc())
                res = await session.execute(stmt)
                db_report = res.scalars().first()
                if not db_report:
                    db_report = SpendingReport(
                        user_id=creds.id,
                        year=report_year,
                        start_date=start_date,
                        end_date=end_date,
                        include_hidden=include_hidden,
                        sync_status="ready",
                    )
                    session.add(db_report)
                db_report.start_date = start_date
                db_report.end_date = end_date
                db_report.include_hidden = include_hidden
                db_report.summary = computed["summary"]
                db_report.category_groups = computed["category_groups"]
                db_report.categories = computed["categories"]
                db_report.category_to_group = computed["category_to_group"]
                db_report.monthly_spending = computed["monthly_spending"]
                db_report.monthly_category_groups = computed["monthly_category_groups"]
                db_report.monthly_categories = computed["monthly_categories"]
                db_report.sync_status = "ready"
                db_report.error_message = None
                db_report.last_synced_at = datetime.datetime.now(datetime.timezone.utc)
                await session.commit()
                logger.info(
                    f"Saved {report_year} spending report to database in "
                    f"{time.monotonic() - t_db:.2f}s"
                )
            except Exception as save_err:
                logger.warning(f"Could not save spending report to DB: {save_err}")

        logger.info(
            f"Completed spending report run in {time.monotonic() - t_start:.2f}s "
            f"(transactions={computed['total_transactions']}, "
            f"total_expense=${computed['server_summary']['total_expense']:,.2f})"
        )

        return {
            "period": computed["period"],
            "include_hidden": computed["include_hidden"],
            "total_transactions": computed["total_transactions"],
            "server_summary": computed["server_summary"],
            "itemized_summary": computed["itemized_summary"],
            "server_group_aggregates": computed["server_group_aggregates"],
            "category_groups": computed["category_groups"],
            "category_to_group": computed["category_to_group"],
            "categories": computed["categories"],
            "monthly_spending": computed["monthly_spending"],
        }



def print_formatted_report(data: dict, top_n: int = 15):
    period = data["period"]
    server_sum = data["server_summary"]
    itemized_sum = data["itemized_summary"]
    cat_groups = data["category_groups"]
    categories = data["categories"]
    monthly = data["monthly_spending"]
    include_hidden = data["include_hidden"]
    savings_rate = server_sum.get("savings_rate") or 0.0

    header = f"MONARCH MONEY SPENDING REPORT ({period['start_date']} to {period['end_date']})"
    print("=" * len(header))
    print(header)
    print("=" * len(header))
    print(f"Hidden Transactions: {'INCLUDED' if include_hidden else 'EXCLUDED'}")
    print(f"Total Transactions Processed: {data['total_transactions']:,}")
    print()

    print("--- EXECUTIVE SUMMARY ---")
    print(f"Total Spending (Net)          : ${server_sum['total_expense']:>12,.2f}")
    print(f"Total Income                  : ${server_sum['total_income']:>12,.2f}")
    print(f"Taxable Earnings              : ${itemized_sum.get('taxable_earnings', 0.0):>12,.2f}")
    print(f"DE Taxable Income             : ${itemized_sum.get('de_taxable_income', 0.0):>12,.2f}")
    print(f"Net Savings                   : ${server_sum['net_savings']:>12,.2f} ({savings_rate*100:.1f}%)")
    print(f"Itemized Gross Sum            : ${itemized_sum['total_expense']:>12,.2f}")
    print()

    cat_to_group = data.get("category_to_group") or {}
    offset_cats = set(itemized_sum.get("expense_offset_categories") or [])
    offset_groups = set(itemized_sum.get("expense_offset_groups") or [])

    print("--- SPENDING BY CATEGORY GROUP ---")
    total_exp = server_sum["total_expense"] if server_sum["total_expense"] > 0 else 1.0
    for g_name, amt in sorted(cat_groups.items(), key=lambda x: abs(x[1]), reverse=True):
        is_offset = (g_name in offset_groups) or ((g_name or "").strip().lower() == "expense offsets")
        display_amt = abs(amt) if is_offset else amt
        pct = (abs(amt) if is_offset else amt) / total_exp * 100
        tag = " [OFFSET]" if is_offset else ""
        print(f"  {g_name + tag:<30} : ${display_amt:>10,.2f}  ({pct:>5.1f}%)")
    print()

    print(f"--- TOP {top_n} SPENDING CATEGORIES ---")
    sorted_cats = sorted(categories.items(), key=lambda x: abs(x[1]), reverse=True)[:top_n]
    for c_name, amt in sorted_cats:
        is_offset = (
            c_name in offset_cats
            or cat_to_group.get(c_name, "").strip().lower() == "expense offsets"
            or amt < 0
        )
        display_amt = abs(amt) if is_offset else amt
        pct = (abs(amt) if is_offset else amt) / total_exp * 100
        tag = " [OFFSET]" if is_offset else ""
        print(f"  {c_name + tag:<35} : ${display_amt:>10,.2f}  ({pct:>5.1f}%)")
    print()

    print("--- MONTHLY SPENDING BREAKDOWN ---")
    for m_key in sorted(monthly.keys()):
        amt = monthly[m_key]
        print(f"  {m_key} : ${amt:>10,.2f}")

    cc_data = itemized_sum.get("cc_fees_vs_benefits") or {}
    cc_cards = cc_data.get("cards") or []
    if cc_cards:
        cc_totals = cc_data.get("totals") or {}
        print()
        print("--- CREDIT CARD ANNUAL FEES VS. BENEFITS ---")
        print(
            f"  {'All Credit Cards':<30} | Fees: ${cc_totals.get('annual_fees', 0.0):>8,.2f} | "
            f"Benefits: ${cc_totals.get('benefits', 0.0):>8,.2f} | "
            f"Net: ${cc_totals.get('net_value', 0.0):>+9,.2f}"
        )
        for card in cc_cards:
            print(
                f"  {card.get('account_name', 'Unknown'):<30} | Fees: ${card.get('annual_fees', 0.0):>8,.2f} | "
                f"Benefits: ${card.get('benefits', 0.0):>8,.2f} | "
                f"Net: ${card.get('net_value', 0.0):>+9,.2f}"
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

    if args.start_date and args.end_date:
        start_date = args.start_date
        end_date = args.end_date
    else:
        start_date = f"{args.year}-01-01"
        end_date = f"{args.year}-12-31"

    try:
        report_data = asyncio.run(
            fetch_spending_report(
                start_date=start_date,
                end_date=end_date,
                include_hidden=args.include_hidden,
                email=args.email,
                save_db=args.save_db,
            )
        )

        if args.json:
            print(json.dumps(report_data, indent=2))
        else:
            print_formatted_report(report_data, top_n=args.top)

    except Exception as e:
        import traceback
        err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        print(f"❌ Error generating spending report: {err_detail}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()



