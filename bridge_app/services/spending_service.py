import asyncio
import logging
import re
from typing import Optional, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from ..database import AsyncSessionLocal
from ..models import Credentials, SpendingReport
from .monarch import get_monarch_client, get_latest_credentials

logger = logging.getLogger("spending_service")
UNCATEGORIZED = "Uncategorized"

TAXABLE_EARNINGS_CATEGORIES = {
    "interest",
    "dividends",
    "dividend",
    "capital gains",
    "capital gain",
    "paychecks",
    "paycheck",
    "bonus",
    "bonuses",
}

DE_TAXABLE_INCOME_ACCOUNT_IDS = {
    "165678505356837668",  # Robinhood
    "165766005491385245",  # Schwab Brokerage
    "173196443058061630",  # GSUs
    "189288389787664529",  # Vanguard Brokerage
    "260973476790551490",  # E*TRADE Bonds -2525
    "260973476855563203",  # E*TRADE Gemini Stocks
    "260973477077861319",  # E*TRADE ORCL ESPP
    "260973477159650248",  # E*TRADE Stocks
}

DE_TAXABLE_INCOME_CATEGORY_IDS = {
    "207418185825534724",  # Capital Gains
    "169645499485667936",  # Dividends
}

EXPENSE_OFFSET_CATEGORY_IDS = {
    "261971193764397207",
}

CC_ANNUAL_FEE_CATEGORY_ID = "261986342131876249"
CC_BENEFIT_TAG_ID = "237332030317543485"
CC_ANNUAL_FEE_CATEGORY_IDS = {CC_ANNUAL_FEE_CATEGORY_ID}
CC_BENEFIT_TAG_IDS = {CC_BENEFIT_TAG_ID}


def _round_currency(val: float) -> float:
    """Round currency value to 2 decimals and normalize near-zero to avoid -0.0."""
    return 0.0 if abs(val) < 0.005 else round(val, 2)


def is_credit_card_account(account: Optional[Dict[str, Any]]) -> bool:
    """Return True if the Monarch account object represents a credit card account."""
    if not account:
        return False

    type_info = account.get("type") or {}
    type_name = (type_info.get("name") or "").lower()
    type_display = (type_info.get("display") or "").lower()

    subtype_info = account.get("subtype") or {}
    subtype_name = (subtype_info.get("name") or "").lower()
    subtype_display = (subtype_info.get("display") or "").lower()

    return (
        type_name == "credit"
        or "credit card" in type_display
        or subtype_name == "credit_card"
        or "credit card" in subtype_display
    )


def compute_cc_fees_vs_benefits(
    all_txs: list[Dict[str, Any]],
    accounts_map: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Aggregate annual credit card fees vs. tagged credit card benefits
    across all credit card accounts and per card.
    """
    card_buckets: Dict[str, Dict[str, Any]] = {}

    for tx in all_txs:
        tx_acc = tx.get("account") or {}
        acc_id = tx_acc.get("id")
        full_acc = accounts_map.get(acc_id) or tx_acc

        if not is_credit_card_account(full_acc):
            continue

        amount = float(tx.get("amount") or 0.0)
        cat_id_str = str((tx.get("category") or {}).get("id") or "")
        tx_tag_ids = {
            str(t.get("id") or "")
            for t in (tx.get("tags") or [])
            if isinstance(t, dict)
        }

        is_fee = cat_id_str in CC_ANNUAL_FEE_CATEGORY_IDS
        is_benefit = bool(tx_tag_ids & CC_BENEFIT_TAG_IDS)

        if not is_fee and not is_benefit:
            continue

        acc_name = (
            full_acc.get("displayName")
            or tx_acc.get("displayName")
            or "Unknown Credit Card"
        )
        acc_id_str = str(acc_id or "")
        bucket_key = acc_id_str or acc_name

        bucket = card_buckets.get(bucket_key)
        if bucket is None:
            institution_info = full_acc.get("institution") or {}
            bucket = {
                "account_id": acc_id_str,
                "account_name": acc_name,
                "mask": str(full_acc.get("mask") or ""),
                "institution": str(institution_info.get("name") or ""),
                "annual_fees": 0.0,
                "benefits": 0.0,
                "fee_count": 0,
                "benefit_count": 0,
            }
            card_buckets[bucket_key] = bucket

        if is_fee:
            bucket["annual_fees"] += -amount
            bucket["fee_count"] += 1
        if is_benefit:
            bucket["benefits"] += amount
            bucket["benefit_count"] += 1

    raw_total_fees = 0.0
    raw_total_benefits = 0.0
    total_fee_count = 0
    total_benefit_count = 0
    cards = []

    for bucket in card_buckets.values():
        raw_fees = bucket["annual_fees"]
        raw_benefits = bucket["benefits"]
        raw_total_fees += raw_fees
        raw_total_benefits += raw_benefits
        total_fee_count += bucket["fee_count"]
        total_benefit_count += bucket["benefit_count"]

        cards.append(
            {
                "account_id": bucket["account_id"],
                "account_name": bucket["account_name"],
                "mask": bucket["mask"],
                "institution": bucket["institution"],
                "annual_fees": _round_currency(raw_fees),
                "benefits": _round_currency(raw_benefits),
                "net_value": _round_currency(raw_benefits - raw_fees),
                "fee_count": bucket["fee_count"],
                "benefit_count": bucket["benefit_count"],
            }
        )

    cards.sort(
        key=lambda c: (-c["annual_fees"], -c["benefits"], c["account_name"].lower())
    )

    totals = {
        "annual_fees": _round_currency(raw_total_fees),
        "benefits": _round_currency(raw_total_benefits),
        "net_value": _round_currency(raw_total_benefits - raw_total_fees),
        "fee_count": total_fee_count,
        "benefit_count": total_benefit_count,
        "card_count": len(cards),
    }

    return {
        "annual_fee_category_id": CC_ANNUAL_FEE_CATEGORY_ID,
        "benefit_tag_id": CC_BENEFIT_TAG_ID,
        "totals": totals,
        "cards": cards,
    }


def is_expense_offset_match(
    cat_id: Optional[str] = None,
    group_id: Optional[str] = None,
    group_name: Optional[str] = None,
) -> bool:
    """Return True if a category or group belongs to Expense Offsets."""
    if str(cat_id or "") in EXPENSE_OFFSET_CATEGORY_IDS:
        return True
    if str(group_id or "") in EXPENSE_OFFSET_CATEGORY_IDS:
        return True
    return (group_name or "").strip().lower() == "expense offsets"

TAX_SHELTERED_SUBTYPES = {
    # US Defined Contribution & Retirement
    "st_401k",
    "st_401a",
    "st_403b",
    "st_457b",
    "roth_401k",
    "ira",
    "roth",
    "sep_ira",
    "simple_ira",
    "sarsep_pension",
    "keogh_plan",
    "pension",
    "retirement",
    "profit_sharing_plan",
    "thrift_savings_plan",
    "sipp",
    # Canadian Registered Retirement Accounts
    "rrsp",
    "rrif",
    "lif",
    "lira",
    "lrif",
    "lrsp",
    "prif",
    "rlif",
    # Tax-Free / Non-taxable
    "non_taxable_brokerage_account",
    "tfsa",
    # Health & Education Tax-Advantaged
    "health_savings_account",
    "health_reimbursement_arrangement",
    "st_529",
    "education_savings_account",
}

TAX_SHELTERED_KEYWORDS = [
    "401k",
    "401(k)",
    "403b",
    "403(b)",
    "457",
    "roth",
    "sep ira",
    "simple ira",
    "traditional ira",
    "rollover ira",
    "pension",
    "retirement",
    "superannuation",
    "rrsp",
    "rrif",
    "lira",
    "lif",
    "tfsa",
    "hsa",
    "529",
    "health savings",
]

_BROKERAGE_TAX_SHELTERED_RE = re.compile(
    r"\b(ira|roth|401k|401\(k\)|403b|403\(b\)|457b?|sep\s+ira|simple\s+ira|pension|hsa|529)\b"
)


def is_taxable_earnings_account(account: Optional[Dict[str, Any]]) -> bool:
    """
    Determine if an account is eligible for taxable earnings.
    Excludes credit accounts, retirement accounts, and tax-sheltered accounts (HSA/529).
    """
    if not account:
        return True

    type_info = account.get("type") or {}
    type_name = (type_info.get("name") or "").lower()
    type_display = (type_info.get("display") or "").lower()

    # Completely ignore credit accounts
    if type_name == "credit" or "credit card" in type_display:
        return False

    subtype_info = account.get("subtype") or {}
    subtype_name = (subtype_info.get("name") or "").lower()
    subtype_display = (subtype_info.get("display") or "").lower()
    display_name = (account.get("displayName") or "").lower()

    if subtype_name in TAX_SHELTERED_SUBTYPES:
        return False

    for kw in TAX_SHELTERED_KEYWORDS:
        if kw in subtype_display:
            return False

    # Check display name for explicit tax-sheltered markers (especially for investment accounts)
    if type_name == "brokerage":
        if _BROKERAGE_TAX_SHELTERED_RE.search(display_name):
            return False

    return True


async def get_or_create_spending_report(
    db: AsyncSession, year: int, user_id: Optional[int] = None
) -> Optional[SpendingReport]:
    """Retrieve existing spending report for year/user, or None."""
    query = select(SpendingReport).where(SpendingReport.year == year)
    if user_id is not None:
        query = query.where(SpendingReport.user_id == user_id)
    query = query.order_by(SpendingReport.updated_at.desc())
    res = await db.execute(query)
    return res.scalars().first()


async def _retry_monarch_call(func, *args, max_retries=4, initial_delay=1.5, **kwargs):
    """Execute a Monarch API call with automatic retries on transient errors."""
    delay = initial_delay
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            last_err = e
            logger.warning(
                f"Monarch call {func.__name__} attempt {attempt}/{max_retries} failed: {e}. Retrying in {delay:.1f}s..."
            )
            if attempt < max_retries:
                await asyncio.sleep(delay)
                delay *= 2
    raise last_err


async def calculate_and_save_spending_report(
    year: int,
    user_id: Optional[int] = None,
    include_hidden: bool = False,
    email: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Executes read-only Monarch queries to compute annual spending
    and persists the snapshot to the database.
    """
    start_date = f"{year}-01-01"
    end_date = f"{year}-12-31"

    async with AsyncSessionLocal() as db:
        # 1. Fetch credentials
        if user_id:
            creds = await db.get(Credentials, user_id)
        else:
            creds = await get_latest_credentials(db)

        if not creds:
            raise ValueError("No valid Monarch credentials found in database.")

        resolved_user_id = creds.id

        # 2. Find or initialize report record
        report = await get_or_create_spending_report(
            db, year=year, user_id=resolved_user_id
        )
        if not report:
            report = SpendingReport(
                user_id=resolved_user_id,
                year=year,
                start_date=start_date,
                end_date=end_date,
                include_hidden=include_hidden,
                sync_status="syncing",
            )
            db.add(report)
        else:
            report.sync_status = "syncing"
            report.error_message = None

        await db.commit()
        await db.refresh(report)

        try:
            mm = await get_monarch_client(db, resolved_user_id)

            # 3. Read Categories, Accounts, and Cash Flow Aggregates concurrently (READ-ONLY)
            cat_res, accounts_res, cashflow_res = await asyncio.gather(
                _retry_monarch_call(mm.get_transaction_categories),
                _retry_monarch_call(mm.get_accounts),
                _retry_monarch_call(
                    mm.get_cashflow, start_date=start_date, end_date=end_date
                ),
            )
            categories_map = {c["id"]: c for c in cat_res.get("categories", [])}
            accounts_map = {acc["id"]: acc for acc in accounts_res.get("accounts", [])}
            summary_list = cashflow_res.get("summary", [])
            server_sum = summary_list[0].get("summary", {}) if summary_list else {}

            server_group_aggregates = []
            for item in cashflow_res.get("byCategoryGroup", []):
                group = item.get("groupBy", {}).get("categoryGroup", {})
                g_sum = item.get("summary", {}).get("sum", 0.0)
                server_group_aggregates.append(
                    {
                        "name": group.get("name") or UNCATEGORIZED,
                        "type": group.get("type") or "other",
                        "amount": (
                            abs(g_sum)
                            if (group.get("type") == "expense" and g_sum < 0)
                            else g_sum
                        ),
                        "raw_sum": g_sum,
                    }
                )

            # 5. Read Itemized Transactions (READ-ONLY)
            limit = 100
            hidden_filter = None if include_hidden else False

            first_res = await _retry_monarch_call(
                mm.get_transactions,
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
                page_sem = asyncio.Semaphore(5)

                async def _fetch_page(off: int):
                    async with page_sem:
                        return await _retry_monarch_call(
                            mm.get_transactions,
                            start_date=start_date,
                            end_date=end_date,
                            hidden_from_reports=hidden_filter,
                            limit=limit,
                            offset=off,
                        )

                tasks = [_fetch_page(off) for off in remaining_offsets]
                pages = await asyncio.gather(*tasks)
                for page in pages:
                    all_txs.extend(page.get("allTransactions", {}).get("results", []))

            # 6. Aggregate Calculations
            itemized_expense_total = 0.0
            itemized_income_total = 0.0
            itemized_transfers_total = 0.0
            itemized_taxable_earnings_total = 0.0
            itemized_de_taxable_income_total = 0.0

            categorized_breakdown = {}
            category_group_breakdown = {}
            category_to_group_map = {}
            category_ids_map: Dict[str, str] = {}
            expense_offset_categories: set[str] = set()
            expense_offset_groups: set[str] = set()
            monthly_breakdown = {}
            monthly_category_group_breakdown = {}
            monthly_categorized_breakdown = {}

            # Pre-populate category -> group mapping from categories dictionary
            for c in cat_res.get("categories", []):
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

                if (
                    cat_name_clean in TAXABLE_EARNINGS_CATEGORIES
                    and is_taxable_earnings_account(full_acc)
                ):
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

                if (
                    is_offset_tx
                    or group_type == "expense"
                    or (group_type not in ("income", "transfer") and amount < 0)
                ):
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
                        monthly_category_group_breakdown[month_key].get(group_name, 0.0)
                        + expense_val
                    )
                    if month_key not in monthly_categorized_breakdown:
                        monthly_categorized_breakdown[month_key] = {}
                    monthly_categorized_breakdown[month_key][cat_name] = (
                        monthly_categorized_breakdown[month_key].get(cat_name, 0.0)
                        + expense_val
                    )
                elif group_type == "income" or (
                    group_type not in ("expense", "transfer") and amount >= 0
                ):
                    itemized_income_total += amount
                elif group_type == "transfer":
                    itemized_transfers_total += amount

            sum_expense = abs(server_sum.get("sumExpense") or 0.0)
            sum_income = server_sum.get("sumIncome") or 0.0
            sum_savings = server_sum.get("savings") or 0.0
            sum_savings_rate = server_sum.get("savingsRate") or 0.0
            cc_fees_vs_benefits = compute_cc_fees_vs_benefits(all_txs, accounts_map)

            # 7. Update and Commit Report Record
            report.summary = {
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

            report.category_groups = category_group_breakdown
            report.categories = categorized_breakdown
            report.category_to_group = category_to_group_map
            report.monthly_spending = monthly_breakdown
            report.monthly_category_groups = monthly_category_group_breakdown
            report.monthly_categories = monthly_categorized_breakdown
            report.sync_status = "ready"
            report.error_message = None

            await db.commit()
            await db.refresh(report)

            return {
                "status": "success",
                "year": year,
                "summary": report.summary,
                "updated_at": (
                    report.updated_at.isoformat() if report.updated_at else None
                ),
            }

        except Exception as e:
            logger.error(
                f"Error calculating spending report for {year}: {e}", exc_info=True
            )
            report.sync_status = "error"
            report.error_message = str(e)
            await db.commit()
            raise e
