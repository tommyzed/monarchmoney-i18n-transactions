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
import os
import sys

UNCATEGORIZED = 'Uncategorized'

# Ensure repository root is on sys.path
repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from bridge_app.database import AsyncSessionLocal
from bridge_app.services.monarch import get_latest_credentials, get_monarch_client
from bridge_app.services.spending_service import (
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


def parse_args():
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
    return parser.parse_args()



async def fetch_spending_report(
    start_date: str,
    end_date: str,
    include_hidden: bool = False,
    email: str = None,
    save_db: bool = False,
):
    if email:
        os.environ["MM_EMAIL"] = email

    async with AsyncSessionLocal() as session:
        creds = await get_latest_credentials(session)
        if not creds:
            raise RuntimeError(
                "No Monarch Money credentials found in database. Run 'python scripts/cookie_login.py' first."
            )

        mm = await get_monarch_client(session, creds.id)

        # 1. Fetch Categories for metadata and classification (READ-ONLY)
        categories_data = await mm.get_transaction_categories()
        categories_map = {c["id"]: c for c in categories_data.get("categories", [])}

        # 1b. Fetch Accounts for metadata and classification (READ-ONLY)
        accounts_data = await mm.get_accounts()
        accounts_map = {acc["id"]: acc for acc in accounts_data.get("accounts", [])}

        # 2. Fetch Cash Flow Aggregates (READ-ONLY)
        cashflow_data = await mm.get_cashflow(start_date=start_date, end_date=end_date)
        summary_list = cashflow_data.get("summary", [])
        server_summary = summary_list[0].get("summary", {}) if summary_list else {}

        server_group_aggregates = []
        for item in cashflow_data.get("byCategoryGroup", []):
            group = item.get("groupBy", {}).get("categoryGroup", {})
            group_sum = item.get("summary", {}).get("sum", 0.0)
            server_group_aggregates.append(
                {
                    "name": group.get("name") or UNCATEGORIZED,
                    "type": group.get("type") or "other",
                    "amount": abs(group_sum) if (group.get("type") == "expense" and group_sum < 0) else group_sum,
                    "raw_sum": group_sum,
                }
            )

        # 3. Fetch Itemized Transactions (READ-ONLY)
        limit = 100
        hidden_filter = None if include_hidden else False

        first_res = await mm.get_transactions(
            start_date=start_date,
            end_date=end_date,
            hidden_from_reports=hidden_filter,
            limit=limit,
            offset=0,
        )
        first_data = first_res.get("allTransactions", {})
        total_count = first_data.get("totalCount", 0)
        all_txs = list(first_data.get("results", []))

        if total_count > limit:
            remaining_offsets = range(limit, total_count, limit)
            tasks = [
                mm.get_transactions(
                    start_date=start_date,
                    end_date=end_date,
                    hidden_from_reports=hidden_filter,
                    limit=limit,
                    offset=off,
                )
                for off in remaining_offsets
            ]
            pages = await asyncio.gather(*tasks)
            for page in pages:
                all_txs.extend(page.get("allTransactions", {}).get("results", []))

        # 4. Itemized Calculation & Aggregation
        itemized_expense_total = 0.0
        itemized_income_total = 0.0
        itemized_transfers_total = 0.0
        itemized_taxable_earnings_total = 0.0
        itemized_de_taxable_income_total = 0.0

        categorized_breakdown = {}
        category_group_breakdown = {}
        category_to_group_map = {}
        category_ids_map = {}
        expense_offset_categories = set()
        expense_offset_groups = set()
        monthly_breakdown = {}
        monthly_category_group_breakdown = {}
        monthly_categorized_breakdown = {}

        # Pre-populate category -> group mapping from categories dictionary
        for c in categories_data.get("categories", []):
            c_id = str(c.get("id") or "")
            c_name = c.get("name")
            g = c.get("group") or {}
            g_id = str(g.get("id") or "")
            g_name = g.get("name")
            if c_name and g_name:
                category_to_group_map[c_name] = g_name
            if c_name and c_id:
                category_ids_map[c_name] = c_id
            if g_name and is_expense_offset_match(group_id=g_id, group_name=g_name):
                expense_offset_groups.add(g_name)
            if c_name and is_expense_offset_match(cat_id=c_id, group_id=g_id, group_name=g_name):
                expense_offset_categories.add(c_name)

        for tx in all_txs:
            amount = tx.get("amount", 0.0)
            tx_date = tx.get("date", "")
            month_key = tx_date[:7] if tx_date else "Unknown"
            cat_info = tx.get("category") or {}
            cat_id = cat_info.get("id")

            full_cat = categories_map.get(cat_id, {})
            cat_name = full_cat.get("name") or cat_info.get("name") or UNCATEGORIZED
            group = full_cat.get("group") or {}
            group_id_str = str(group.get("id") or "")
            group_name = group.get("name") or "Other"
            group_type = group.get("type", "unknown")

            if cat_name and group_name:
                category_to_group_map[cat_name] = group_name

            # Taxable Earnings calculation:
            # Match "Interest", "Dividends", "Capital Gains", "Paychecks", or "Bonus"
            # in non-credit, non-retirement, non-tax-sheltered accounts.
            cat_name_clean = (cat_name or "").strip().lower()
            tx_acc = tx.get("account") or {}
            acc_id = tx_acc.get("id")
            full_acc = accounts_map.get(acc_id) or tx_acc

            if cat_name_clean in TAXABLE_EARNINGS_CATEGORIES and is_taxable_earnings_account(full_acc):
                if group_type == "income" or amount > 0:
                    itemized_taxable_earnings_total += amount

            # DE Taxable Income: total transactions matching specified accounts and categories
            acc_id_str = str(acc_id or "")
            cat_id_str = str(cat_id or "")
            if cat_name and cat_id_str:
                category_ids_map[cat_name] = cat_id_str

            is_offset_tx = is_expense_offset_match(
                cat_id=cat_id_str, group_id=group_id_str, group_name=group_name
            )
            if is_offset_tx:
                if cat_name:
                    expense_offset_categories.add(cat_name)
                if group_name and is_expense_offset_match(
                    group_id=group_id_str, group_name=group_name
                ):
                    expense_offset_groups.add(group_name)

            if (
                acc_id_str in DE_TAXABLE_INCOME_ACCOUNT_IDS
                and cat_id_str in DE_TAXABLE_INCOME_CATEGORY_IDS
            ):
                itemized_de_taxable_income_total += amount

            if is_offset_tx or group_type == "expense" or (group_type not in ("income", "transfer") and amount < 0):
                expense_val = -amount
                itemized_expense_total += expense_val
                categorized_breakdown[cat_name] = (
                    categorized_breakdown.get(cat_name, 0.0) + expense_val
                )
                category_group_breakdown[group_name] = (
                    category_group_breakdown.get(group_name, 0.0) + expense_val
                )
                monthly_breakdown[month_key] = (
                    monthly_breakdown.get(month_key, 0.0) + expense_val
                )
                if month_key not in monthly_category_group_breakdown:
                    monthly_category_group_breakdown[month_key] = {}
                monthly_category_group_breakdown[month_key][group_name] = (
                    monthly_category_group_breakdown[month_key].get(group_name, 0.0) + expense_val
                )
                if month_key not in monthly_categorized_breakdown:
                    monthly_categorized_breakdown[month_key] = {}
                monthly_categorized_breakdown[month_key][cat_name] = (
                    monthly_categorized_breakdown[month_key].get(cat_name, 0.0) + expense_val
                )
            elif group_type == "income" or (group_type not in ("expense", "transfer") and amount >= 0):
                itemized_income_total += amount
            elif group_type == "transfer":
                itemized_transfers_total += amount

        sum_expense = abs(server_summary.get("sumExpense") or 0.0)
        sum_income = server_summary.get("sumIncome") or 0.0
        sum_savings = server_summary.get("savings") or 0.0
        sum_savings_rate = server_summary.get("savingsRate") or 0.0
        cc_fees_vs_benefits = compute_cc_fees_vs_benefits(all_txs, accounts_map)

        if save_db:
            from bridge_app.models import SpendingReport
            from sqlalchemy.future import select
            try:
                report_year = int(start_date[:4])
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
                db_report.summary = {
                    "total_expense": sum_expense,
                    "total_income": sum_income,
                    "net_savings": sum_savings,
                    "savings_rate": sum_savings_rate,
                    "taxable_earnings": round(itemized_taxable_earnings_total, 2),
                    "de_taxable_income": round(itemized_de_taxable_income_total, 2),
                    "itemized_expense": itemized_expense_total,
                    "itemized_income": itemized_income_total,
                    "itemized_transfers": itemized_transfers_total,
                    "total_transactions": len(all_txs),
                    "category_ids": category_ids_map,
                    "expense_offset_categories": sorted(expense_offset_categories),
                    "expense_offset_groups": sorted(expense_offset_groups),
                    "cc_fees_vs_benefits": cc_fees_vs_benefits,
                }
                db_report.category_groups = category_group_breakdown
                db_report.categories = categorized_breakdown
                db_report.category_to_group = category_to_group_map
                db_report.monthly_spending = monthly_breakdown
                db_report.monthly_category_groups = monthly_category_group_breakdown
                db_report.monthly_categories = monthly_categorized_breakdown
                db_report.sync_status = "ready"
                db_report.error_message = None
                await session.commit()
                print(f"💾 Successfully saved {report_year} report to database.")
            except Exception as save_err:
                print(f"⚠️ Warning: Could not save to DB: {save_err}")

        return {
            "period": {"start_date": start_date, "end_date": end_date},
            "include_hidden": include_hidden,
            "total_transactions": len(all_txs),
            "server_summary": {
                "total_expense": sum_expense,
                "total_income": sum_income,
                "net_savings": sum_savings,
                "savings_rate": sum_savings_rate,
                "taxable_earnings": round(itemized_taxable_earnings_total, 2),
                "de_taxable_income": round(itemized_de_taxable_income_total, 2),
            },
            "itemized_summary": {
                "total_expense": itemized_expense_total,
                "total_income": itemized_income_total,
                "total_transfers": itemized_transfers_total,
                "taxable_earnings": round(itemized_taxable_earnings_total, 2),
                "de_taxable_income": round(itemized_de_taxable_income_total, 2),
                "category_ids": category_ids_map,
                "expense_offset_categories": sorted(expense_offset_categories),
                "expense_offset_groups": sorted(expense_offset_groups),
                "cc_fees_vs_benefits": cc_fees_vs_benefits,
            },
            "server_group_aggregates": server_group_aggregates,
            "category_groups": category_group_breakdown,
            "category_to_group": category_to_group_map,
            "categories": categorized_breakdown,
            "monthly_spending": monthly_breakdown,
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
        print(f"❌ Error generating spending report: {e}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()



