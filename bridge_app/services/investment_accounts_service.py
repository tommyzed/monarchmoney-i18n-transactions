"""
Per-Account Investment Analytics Service.
Computes Modified Dietz time-weighted returns (TWR), annual & monthly returns,
growth of $10k, risk/drawdown metrics, and per-account passive income/yield
(Taxable vs. Retirement) alongside an S&P 500 Total Return (SPY) benchmark.
"""

import asyncio
import calendar
import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .net_worth_service import _retry_monarch_call, classify_account, format_utc_iso

logger = logging.getLogger(__name__)

_SCHEMA_INITIALIZED = False

# Offline fallback S&P 500 (SPY Total Return) monthly % returns so benchmarks
# remain complete when Yahoo Finance is unreachable or in offline tests.
SP500_FALLBACK_MONTHLY_RETURNS: Dict[str, float] = {
    "2024-01": 1.68,
    "2024-02": 5.34,
    "2024-03": 3.22,
    "2024-04": -4.08,
    "2024-05": 4.96,
    "2024-06": 3.59,
    "2024-07": 1.22,
    "2024-08": 2.43,
    "2024-09": 2.14,
    "2024-10": -0.91,
    "2024-11": 5.87,
    "2024-12": -2.38,
    "2025-01": 2.78,
    "2025-02": -1.30,
    "2025-03": -5.63,
    "2025-04": -0.68,
    "2025-05": 6.29,
    "2025-06": 5.09,
    "2025-07": 2.24,
    "2025-08": 2.03,
    "2025-09": 3.65,
    "2025-10": 2.34,
    "2025-11": 0.25,
    "2025-12": 1.05,
    "2026-01": 1.42,
    "2026-02": 0.85,
    "2026-03": 1.65,
    "2026-04": -0.75,
    "2026-05": 1.90,
    "2026-06": 1.25,
    "2026-07": 0.95,
    "2026-08": 0.60,
    "2026-09": -0.45,
    "2026-10": 1.80,
    "2026-11": 2.10,
    "2026-12": 0.55,
}

_DIVIDEND_CATEGORIES = {
    "dividends",
    "dividend",
    "dividend & cap gains",
    "dividends & capital gains",
}
_INTEREST_CATEGORIES = {"interest", "interest income"}
_CAP_GAINS_CATEGORIES = {"capital gains", "capital gain"}

_INTERNAL_TRADE_KEYWORDS = (
    "dividend reinvestment",
    "reinvestment",
    "reinvest",
    "buy",
    "sell",
    "trade",
    "exchange",
    "sweep",
    "money market",
    "journal",
)
_EXTERNAL_FLOW_KEYWORDS = (
    "transfer",
    "contribution",
    "withdrawal",
    "distribution",
    "deposit",
    "rollover",
    "ach",
    "wire",
    "funding",
)


def classify_tax_bucket(
    account: Optional[Dict[str, Any]], base_cat: Optional[str] = None
) -> Tuple[str, str]:
    """Return (tax_bucket, tax_bucket_label) for an investment account."""
    resolved_cat = base_cat or classify_account(account)
    if resolved_cat == "taxable_brokerage":
        return ("taxable", "Taxable")

    subtype = (account or {}).get("subtype")
    if isinstance(subtype, dict):
        subtype_text = (
            f"{subtype.get('name') or ''} {subtype.get('display') or ''}"
        ).lower()
    else:
        subtype_text = str(subtype or "").lower()
    display_name = str(
        (account or {}).get("displayName") or (account or {}).get("name") or ""
    ).lower()
    combined = f"{subtype_text} {display_name}"

    if "roth" in combined:
        return ("retirement", "Roth (Tax-Free)")
    if "hsa" in combined or "health savings" in combined:
        return ("retirement", "HSA")
    if "529" in combined or "education" in combined:
        return ("retirement", "529 Education")
    return ("retirement", "Traditional (Tax-Deferred)")


def _extract_institution_name(account: Optional[Dict[str, Any]]) -> str:
    if not isinstance(account, dict):
        return ""
    inst = account.get("institution")
    if isinstance(inst, dict) and inst.get("name"):
        return str(inst["name"])
    cred = account.get("credential")
    if isinstance(cred, dict):
        cred_inst = cred.get("institution")
        if isinstance(cred_inst, dict) and cred_inst.get("name"):
            return str(cred_inst["name"])
    return ""


def _covered_months_count(monthly_rows: List[Dict[str, Any]]) -> float:
    """Count elapsed months, treating a partial final month proportionally by day."""
    if not monthly_rows:
        return 0.0
    last = monthly_rows[-1]
    m_str = str(last.get("month") or "")
    end_date = str(last.get("end_date") or "")
    last_fraction = 1.0
    if len(m_str) == 7 and end_date[:7] == m_str:
        try:
            yr, mo = int(m_str[:4]), int(m_str[5:7])
            days_in_mo = calendar.monthrange(yr, mo)[1]
            day = int(end_date[8:10])
            if 0 < day <= days_in_mo:
                last_fraction = min(1.0, day / days_in_mo)
        except (TypeError, ValueError):
            last_fraction = 1.0
    return (len(monthly_rows) - 1) + last_fraction


def _is_incomplete_trailing_month(last_row: Optional[Dict[str, Any]]) -> bool:
    if not last_row:
        return False
    m_str = str(last_row.get("month") or "")
    end_date = str(last_row.get("end_date") or "")
    if len(m_str) != 7 or end_date[:7] != m_str:
        return False
    try:
        yr, mo = int(m_str[:4]), int(m_str[5:7])
        days_in_mo = calendar.monthrange(yr, mo)[1]
        day = int(end_date[8:10])
        return 0 < day < days_in_mo
    except (TypeError, ValueError):
        return False


def _sample_annualized_vol(monthly_returns: List[float]) -> Optional[float]:
    if len(monthly_returns) < 3:
        return None
    n = len(monthly_returns)
    mean_r = sum(monthly_returns) / n
    variance = sum((r - mean_r) ** 2 for r in monthly_returns) / (n - 1)
    return round(math.sqrt(max(0.0, variance)) * math.sqrt(12.0), 2)


def _compute_annual_returns(
    monthly_rows: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    by_year: Dict[str, List[Dict[str, Any]]] = {}
    for row in monthly_rows:
        yr = str(row.get("month") or "")[:4]
        if len(yr) == 4:
            by_year.setdefault(yr, []).append(row)

    annual: Dict[str, Dict[str, Any]] = {}
    for yr in sorted(by_year.keys()):
        rows = by_year[yr]
        factor = 1.0
        ret_dollars = 0.0
        passive_inc = 0.0
        for r in rows:
            factor *= 1.0 + (float(r.get("twr_percent") or 0.0) / 100.0)
            ret_dollars += float(r.get("twr_return_dollars") or 0.0)
            passive_inc += float(r.get("passive_income") or 0.0)
        annual[yr] = {
            "return_percent": round((factor - 1.0) * 100.0, 2),
            "return_dollars": round(ret_dollars, 2),
            "passive_income": round(passive_inc, 2),
            "months_count": len(rows),
            "is_ytd": len(rows) < 12,
        }
    return annual


def _chain_period_metrics(
    monthly_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    if not monthly_rows:
        return {
            "return_1m_percent": 0.0,
            "return_ytd_percent": 0.0,
            "return_1y_percent": None,
            "total_return_percent": 0.0,
            "cagr_percent": 0.0,
            "is_annualized": False,
            "covered_months": 0.0,
            "volatility_percent": None,
            "max_drawdown_percent": 0.0,
            "sharpe_like": None,
            "win_rate_percent": 0.0,
        }

    returns = [float(r.get("twr_percent") or 0.0) for r in monthly_rows]
    return_1m = round(returns[-1], 2)

    latest_yr = str(monthly_rows[-1].get("month") or "")[:4]
    ytd_factor = 1.0
    for r in monthly_rows:
        if str(r.get("month") or "")[:4] == latest_yr:
            ytd_factor *= 1.0 + (float(r.get("twr_percent") or 0.0) / 100.0)
    return_ytd = round((ytd_factor - 1.0) * 100.0, 2)

    return_1y: Optional[float] = None
    if len(monthly_rows) >= 12:
        f1y = 1.0
        for r in monthly_rows[-12:]:
            f1y *= 1.0 + (float(r.get("twr_percent") or 0.0) / 100.0)
        return_1y = round((f1y - 1.0) * 100.0, 2)

    total_factor = 1.0
    for r in returns:
        total_factor *= 1.0 + (r / 100.0)
    total_return = round((total_factor - 1.0) * 100.0, 2)

    covered = _covered_months_count(monthly_rows)
    is_annualized = covered >= 11.95
    if is_annualized and covered > 0 and total_factor > 0:
        cagr = round(((total_factor ** (12.0 / covered)) - 1.0) * 100.0, 2)
    else:
        cagr = total_return

    vol = _sample_annualized_vol(returns)
    max_dd = round(min((float(r.get("drawdown_percent") or 0.0) for r in monthly_rows), default=0.0), 2)
    sharpe_like: Optional[float] = None
    if is_annualized and vol is not None and vol > 0:
        sharpe_like = round((cagr - 4.0) / vol, 2)

    wins = sum(1 for r in returns if r > 0.0)
    win_rate = round((wins / len(returns)) * 100.0, 1)

    return {
        "return_1m_percent": return_1m,
        "return_ytd_percent": return_ytd,
        "return_1y_percent": return_1y,
        "total_return_percent": total_return,
        "cagr_percent": cagr,
        "is_annualized": is_annualized,
        "covered_months": round(covered, 2),
        "volatility_percent": vol,
        "max_drawdown_percent": max_dd,
        "sharpe_like": sharpe_like,
        "win_rate_percent": win_rate,
    }


async def fetch_sp500_monthly_returns(
    start_date: str = "2024-01-01",
) -> Tuple[Dict[str, float], str]:
    """
    Fetch SPY (S&P 500 ETF total-return via adjusted close) monthly returns from Yahoo Finance.
    Falls back gracefully to cached monthly total-return figures if unreachable.
    """
    try:
        import httpx

        url = "https://query1.finance.yahoo.com/v8/finance/chart/SPY"
        params = {"range": "5y", "interval": "1mo", "events": "div"}
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
            )
        }
        async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()

        result = ((data.get("chart") or {}).get("result") or [None])[0]
        if not isinstance(result, dict):
            raise ValueError("Missing chart result from Yahoo Finance")

        timestamps = result.get("timestamp") or []
        indicators = result.get("indicators") or {}
        adj_list = ((indicators.get("adjclose") or [{}])[0]).get("adjclose")
        quote_list = ((indicators.get("quote") or [{}])[0]).get("close")
        closes = adj_list if isinstance(adj_list, list) and len(adj_list) == len(timestamps) else quote_list

        if not timestamps or not isinstance(closes, list):
            raise ValueError("Missing monthly closes in Yahoo response")

        monthly_closes: Dict[str, float] = {}
        for ts, px in zip(timestamps, closes):
            if ts is None or px is None:
                continue
            try:
                dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
                m_key = dt.strftime("%Y-%m")
                val = float(px)
                if val > 0:
                    monthly_closes[m_key] = val
            except (TypeError, ValueError, OSError):
                continue

        sorted_months = sorted(monthly_closes.keys())
        cutoff = start_date[:7]
        parsed_returns: Dict[str, float] = {}
        for i in range(1, len(sorted_months)):
            prev_m = sorted_months[i - 1]
            curr_m = sorted_months[i]
            if curr_m < cutoff:
                continue
            prev_px = monthly_closes[prev_m]
            curr_px = monthly_closes[curr_m]
            if prev_px > 0:
                parsed_returns[curr_m] = round(((curr_px - prev_px) / prev_px) * 100.0, 2)

        if len(parsed_returns) >= 6:
            return parsed_returns, "SPY Total Return (Live)"
    except Exception as exc:
        logger.info(f"SPY live fetch unavailable ({exc}); using cached S&P 500 benchmark returns.")

    return dict(SP500_FALLBACK_MONTHLY_RETURNS), "S&P 500  Return (Cached Fallback)"


def build_benchmark_analytics(
    target_months: List[str],
    sp500_monthly_map: Dict[str, float],
    source: str = "S&P 500 Total Return (Cached Fallback)",
) -> Dict[str, Any]:
    """Align S&P 500 monthly return history, Growth of $10k, drawdowns, and annual returns."""
    sorted_months = sorted({m for m in target_months if isinstance(m, str) and len(m) == 7})
    if not sorted_months:
        return {
            "name": "S&P 500 (SPY)",
            "ticker": "SPY",
            "source": source,
            "monthly_history": [],
            "annual_returns": {},
            **_chain_period_metrics([]),
        }

    cum_factor = 1.0
    peak_10k = 10000.0
    monthly_history: List[Dict[str, Any]] = []
    for m_key in sorted_months:
        ret_pct = float(sp500_monthly_map.get(m_key, 0.0))
        cum_factor *= 1.0 + (ret_pct / 100.0)
        growth_10k = round(10000.0 * cum_factor, 2)
        if growth_10k > peak_10k:
            peak_10k = growth_10k
        dd_pct = round(((growth_10k - peak_10k) / peak_10k) * 100.0, 2) if peak_10k > 0 else 0.0
        monthly_history.append(
            {
                "month": m_key,
                "return_percent": round(ret_pct, 2),
                "twr_percent": round(ret_pct, 2),
                "growth_10k": growth_10k,
                "cumulative_return_percent": round((cum_factor - 1.0) * 100.0, 2),
                "drawdown_percent": dd_pct,
            }
        )

    annual_returns = _compute_annual_returns(monthly_history)
    metrics = _chain_period_metrics(monthly_history)
    return {
        "name": "S&P 500 (SPY)",
        "ticker": "SPY",
        "source": source,
        "monthly_history": monthly_history,
        "annual_returns": annual_returns,
        **metrics,
    }


def _classify_account_tx(
    tx: Dict[str, Any],
    categories_map: Dict[str, Dict[str, Any]],
) -> Tuple[str, float]:
    """
    Classify a single account transaction into ('dividends' | 'interest' | 'capital_gains' | 'external_flow' | 'ignore', signed_amount).
    External transfers/deposits/withdrawals are distinguished from internal buy/sell/reinvest trades.
    """
    try:
        amount = float(tx.get("amount") or 0.0)
    except (TypeError, ValueError):
        return ("ignore", 0.0)
    if amount == 0.0:
        return ("ignore", 0.0)

    cat_info = tx.get("category") or {}
    cat_id = str(cat_info.get("id") or "")
    full_cat = categories_map.get(cat_id, {})
    cat_name = str(full_cat.get("name") or cat_info.get("name") or "").strip()
    cat_clean = cat_name.lower()
    group = full_cat.get("group") or cat_info.get("group") or {}
    group_type = str(group.get("type") or "").strip().lower()

    merchant_name = str((tx.get("merchant") or {}).get("name") or "").strip().lower()
    plaid_name = str(tx.get("plaidName") or "").strip().lower()
    combined_desc = f"{cat_clean} {merchant_name} {plaid_name}".strip()

    is_income_tx = group_type == "income" or (
        group_type not in ("expense", "transfer") and amount > 0
    )
    if is_income_tx:
        if cat_clean in _INTEREST_CATEGORIES:
            return ("interest", abs(amount))
        if cat_clean in _DIVIDEND_CATEGORIES:
            return ("dividends", abs(amount))
        if cat_clean in _CAP_GAINS_CATEGORIES:
            return ("capital_gains", abs(amount))

    # Exclude internal brokerage security executions / reinvestments before checking transfer keywords
    if any(kw in combined_desc for kw in _INTERNAL_TRADE_KEYWORDS):
        return ("ignore", 0.0)

    is_external = group_type == "transfer" or any(
        kw in combined_desc for kw in _EXTERNAL_FLOW_KEYWORDS
    )
    if is_external:
        return ("external_flow", amount)

    return ("ignore", 0.0)


def compute_investment_accounts_analytics(
    raw_accounts: List[Dict[str, Any]],
    account_snapshots_by_id: Dict[str, List[Dict[str, Any]]],
    transactions: Optional[List[Dict[str, Any]]] = None,
    categories: Optional[List[Dict[str, Any]]] = None,
    start_date_filter: str = "2024-01-01",
    sp500_monthly_returns: Optional[Dict[str, float]] = None,
    benchmark_source: str = "S&P 500 Total Return (Cached Fallback)",
) -> Dict[str, Any]:
    """
    Pure computation of per-account investment performance, Modified Dietz TWR,
    annual/monthly returns, risk/drawdown, passive income/yield, and S&P 500 alignment.
    """
    categories_map: Dict[str, Dict[str, Any]] = {}
    for cat in categories or []:
        if isinstance(cat, dict) and cat.get("id"):
            categories_map[str(cat["id"])] = cat

    eligible_accounts: List[Tuple[Dict[str, Any], str, str, str]] = []
    eligible_ids: set[str] = set()
    for acc in raw_accounts or []:
        if not isinstance(acc, dict) or acc.get("id") is None:
            continue
        if acc.get("includeInNetWorth") is False:
            continue
        if acc.get("isHidden") is True:
            continue
        base_cat = classify_account(acc)
        if base_cat not in ("taxable_brokerage", "retirement"):
            continue
        acc_id = str(acc["id"])
        tax_bucket, tax_bucket_label = classify_tax_bucket(acc, base_cat)
        eligible_accounts.append((acc, base_cat, tax_bucket, tax_bucket_label))
        eligible_ids.add(acc_id)

    # Bucket transactions by (account_id, YYYY-MM)
    tx_by_acc_month: Dict[Tuple[str, str], Dict[str, float]] = {}
    for tx in transactions or []:
        if not isinstance(tx, dict):
            continue
        acc_info = tx.get("account") or {}
        acc_id = str(acc_info.get("id") or "")
        if not acc_id or acc_id not in eligible_ids:
            continue
        tx_date = str(tx.get("date") or "")
        if len(tx_date) < 7 or tx_date < start_date_filter:
            continue
        m_key = tx_date[:7]
        kind, val = _classify_account_tx(tx, categories_map)
        if kind == "ignore":
            continue
        bucket = tx_by_acc_month.setdefault(
            (acc_id, m_key),
            {
                "interest": 0.0,
                "dividends": 0.0,
                "capital_gains": 0.0,
                "net_external_flow": 0.0,
                "flow_tx_count": 0.0,
            },
        )
        if kind == "external_flow":
            bucket["net_external_flow"] += val
            bucket["flow_tx_count"] += 1.0
        else:
            bucket[kind] += val

    cutoff_month = start_date_filter[:7]
    accounts_out: List[Dict[str, Any]] = []
    all_target_months: set[str] = set()
    latest_date_overall: Optional[str] = None

    for acc, base_cat, tax_bucket, tax_bucket_label in eligible_accounts:
        acc_id = str(acc["id"])
        raw_snaps = account_snapshots_by_id.get(acc_id) or []

        parsed_snaps: List[Tuple[str, float]] = []
        for s in raw_snaps:
            if not isinstance(s, dict):
                continue
            d_str = str(s.get("date") or "")[:10]
            val_raw = s.get("signedBalance")
            if val_raw is None:
                val_raw = s.get("balance")
            if len(d_str) < 7 or val_raw is None:
                continue
            try:
                parsed_snaps.append((d_str, max(0.0, float(val_raw))))
            except (TypeError, ValueError):
                continue

        parsed_snaps.sort(key=lambda x: x[0])

        # Group snapshots by month -> track earliest & latest snapshot per month
        by_month_snaps: Dict[str, List[Tuple[str, float]]] = {}
        for d_str, val in parsed_snaps:
            by_month_snaps.setdefault(d_str[:7], []).append((d_str, val))

        candidate_months = [m for m in sorted(by_month_snaps.keys()) if m >= cutoff_month]
        # Start tracking from the first month where the account has a positive balance
        first_pos_idx = next(
            (i for i, m in enumerate(candidate_months) if by_month_snaps[m][-1][1] > 0.0),
            None,
        )
        if first_pos_idx is None:
            continue
        active_months = candidate_months[first_pos_idx:]

        first_month_start_cutoff = f"{active_months[0]}-01"
        prior_snaps = [pt for pt in parsed_snaps if pt[0] < first_month_start_cutoff]
        if prior_snaps:
            prev_end_balance = prior_snaps[-1][1]
        else:
            first_m_snaps = by_month_snaps[active_months[0]]
            prev_end_balance = (
                first_m_snaps[0][1]
                if len(first_m_snaps) > 1 and first_m_snaps[0][0] < first_m_snaps[-1][0]
                else first_m_snaps[-1][1]
            )

        cum_factor = 1.0
        peak_10k = 10000.0
        total_flow_tx_count = 0
        monthly_history: List[Dict[str, Any]] = []

        for m_key in active_months:
            m_snaps = by_month_snaps[m_key]
            end_date, end_balance = m_snaps[-1]
            start_balance = prev_end_balance
            prev_end_balance = end_balance

            if latest_date_overall is None or end_date > latest_date_overall:
                latest_date_overall = end_date

            tx_b = tx_by_acc_month.get((acc_id, m_key), {})
            interest = round(tx_b.get("interest", 0.0), 2)
            dividends = round(tx_b.get("dividends", 0.0), 2)
            capital_gains = round(tx_b.get("capital_gains", 0.0), 2)
            passive_income = round(interest + dividends + capital_gains, 2)
            net_external_flow = round(tx_b.get("net_external_flow", 0.0), 2)
            flow_tx_count = int(tx_b.get("flow_tx_count", 0))
            total_flow_tx_count += flow_tx_count

            raw_gain = end_balance - start_balance
            is_funding_month = (
                start_balance < 100.0
                and end_balance > 1000.0
                and abs(net_external_flow) < 1e-6
            )

            dietz_denom = start_balance + 0.5 * net_external_flow
            if is_funding_month:
                twr_return_dollars = 0.0
                twr_percent = 0.0
                method = "funding"
            elif abs(net_external_flow) > 0.0 and start_balance > 0.0 and dietz_denom > 0.1 * start_balance:
                twr_return_dollars = raw_gain - net_external_flow
                twr_percent = (twr_return_dollars / dietz_denom) * 100.0
                method = "twr"
            elif start_balance > 0.0:
                twr_return_dollars = raw_gain
                twr_percent = (raw_gain / start_balance) * 100.0
                method = "balance"
            else:
                twr_return_dollars = 0.0
                twr_percent = 0.0
                method = "balance"

            cum_factor *= 1.0 + (twr_percent / 100.0)
            growth_10k = round(10000.0 * cum_factor, 2)
            if growth_10k > peak_10k:
                peak_10k = growth_10k
            dd_pct = round(((growth_10k - peak_10k) / peak_10k) * 100.0, 2) if peak_10k > 0 else 0.0

            all_target_months.add(m_key)
            monthly_history.append(
                {
                    "month": m_key,
                    "end_date": end_date,
                    "start_balance": round(start_balance, 2),
                    "end_balance": round(end_balance, 2),
                    "raw_gain_dollars": round(raw_gain, 2),
                    "net_external_flow": net_external_flow,
                    "twr_return_dollars": round(twr_return_dollars, 2),
                    "twr_percent": round(twr_percent, 2),
                    "growth_10k": growth_10k,
                    "cumulative_twr_percent": round((cum_factor - 1.0) * 100.0, 2),
                    "drawdown_percent": dd_pct,
                    "interest": interest,
                    "dividends": dividends,
                    "capital_gains": capital_gains,
                    "passive_income": passive_income,
                    "is_funding_month": is_funding_month,
                    "method": method,
                }
            )

        if not monthly_history:
            continue

        # Partial-month safeguard for trailing-12M passive income & effective yield
        completed_for_ttm = (
            monthly_history[:-1]
            if len(monthly_history) > 1 and _is_incomplete_trailing_month(monthly_history[-1])
            else monthly_history
        )
        ttm_slice = completed_for_ttm[-12:]
        ttm_len = max(1, len(ttm_slice))
        ttm_scale = 12.0 / ttm_len
        ttm_dividends = round(sum(r["dividends"] for r in ttm_slice) * ttm_scale, 2)
        ttm_interest = round(sum(r["interest"] for r in ttm_slice) * ttm_scale, 2)
        ttm_capital_gains = round(sum(r["capital_gains"] for r in ttm_slice) * ttm_scale, 2)
        ttm_passive_income = round(ttm_dividends + ttm_interest + ttm_capital_gains, 2)
        avg_ttm_balance = sum(r["end_balance"] for r in ttm_slice) / ttm_len
        ttm_yield_percent = round(
            (ttm_passive_income / avg_ttm_balance) * 100.0 if avg_ttm_balance > 0 else 0.0,
            2,
        )

        metrics = _chain_period_metrics(monthly_history)
        annual_returns = _compute_annual_returns(monthly_history)
        current_balance = monthly_history[-1]["end_balance"]

        accounts_out.append(
            {
                "id": acc_id,
                "name": str(acc.get("displayName") or acc.get("name") or f"Account {acc_id}"),
                "institution": _extract_institution_name(acc),
                "category": base_cat,
                "tax_bucket": tax_bucket,
                "tax_bucket_label": tax_bucket_label,
                "return_method_badge": "TWR" if total_flow_tx_count > 0 else "Balance",
                "flow_tx_count": total_flow_tx_count,
                "current_balance": current_balance,
                "balance_share_percent": 0.0,
                "income_share_percent": 0.0,
                "ttm_dividends": ttm_dividends,
                "ttm_interest": ttm_interest,
                "ttm_capital_gains": ttm_capital_gains,
                "ttm_passive_income": ttm_passive_income,
                "ttm_yield_percent": ttm_yield_percent,
                "ttm_is_annualized": len(ttm_slice) < 12,
                "ttm_months_count": len(ttm_slice),
                "annual_returns": annual_returns,
                "monthly_history": monthly_history,
                **metrics,
            }
        )

    accounts_out.sort(key=lambda a: a["current_balance"], reverse=True)

    total_inv_bal = round(sum(a["current_balance"] for a in accounts_out), 2)
    taxable_bal = round(
        sum(a["current_balance"] for a in accounts_out if a["tax_bucket"] == "taxable"),
        2,
    )
    retirement_bal = round(
        sum(a["current_balance"] for a in accounts_out if a["tax_bucket"] == "retirement"),
        2,
    )
    total_ttm_income = round(sum(a["ttm_passive_income"] for a in accounts_out), 2)
    spendable_ttm_income = round(
        sum(a["ttm_passive_income"] for a in accounts_out if a["tax_bucket"] == "taxable"),
        2,
    )
    locked_ttm_income = round(
        sum(a["ttm_passive_income"] for a in accounts_out if a["tax_bucket"] == "retirement"),
        2,
    )

    for a in accounts_out:
        a["balance_share_percent"] = (
            round((a["current_balance"] / total_inv_bal) * 100.0, 1)
            if total_inv_bal > 0
            else 0.0
        )
        a["income_share_percent"] = (
            round((a["ttm_passive_income"] / total_ttm_income) * 100.0, 1)
            if total_ttm_income > 0
            else 0.0
        )

    # Balance-weighted portfolio monthly return series
    sorted_target_months = sorted(all_target_months)
    acc_month_lookup: Dict[str, Dict[str, Dict[str, Any]]] = {
        a["id"]: {r["month"]: r for r in a["monthly_history"]}
        for a in accounts_out
    }

    portfolio_monthly_history: List[Dict[str, Any]] = []
    port_cum_factor = 1.0
    port_peak_10k = 10000.0

    for m_key in sorted_target_months:
        weight_sum = 0.0
        weighted_ret_sum = 0.0
        tot_end = 0.0
        tax_end = 0.0
        ret_end = 0.0
        m_div = 0.0
        m_int = 0.0
        m_cap = 0.0
        m_ret_dollars = 0.0
        m_flow = 0.0
        m_end_date = f"{m_key}-28"

        for a in accounts_out:
            row = acc_month_lookup[a["id"]].get(m_key)
            if not row:
                continue
            if row["end_date"] > m_end_date:
                m_end_date = row["end_date"]
            tot_end += row["end_balance"]
            if a["tax_bucket"] == "taxable":
                tax_end += row["end_balance"]
            else:
                ret_end += row["end_balance"]
            m_div += row["dividends"]
            m_int += row["interest"]
            m_cap += row["capital_gains"]
            m_ret_dollars += row["twr_return_dollars"]
            m_flow += row["net_external_flow"]
            w = row["start_balance"]
            if w > 0 and not row.get("is_funding_month"):
                weight_sum += w
                weighted_ret_sum += w * row["twr_percent"]

        port_ret_pct = (weighted_ret_sum / weight_sum) if weight_sum > 0 else 0.0
        port_cum_factor *= 1.0 + (port_ret_pct / 100.0)
        port_g10k = round(10000.0 * port_cum_factor, 2)
        if port_g10k > port_peak_10k:
            port_peak_10k = port_g10k
        port_dd = (
            round(((port_g10k - port_peak_10k) / port_peak_10k) * 100.0, 2)
            if port_peak_10k > 0
            else 0.0
        )

        portfolio_monthly_history.append(
            {
                "month": m_key,
                "end_date": m_end_date,
                "end_balance": round(tot_end, 2),
                "taxable_balance": round(tax_end, 2),
                "retirement_balance": round(ret_end, 2),
                "net_external_flow": round(m_flow, 2),
                "twr_return_dollars": round(m_ret_dollars, 2),
                "twr_percent": round(port_ret_pct, 2),
                "growth_10k": port_g10k,
                "cumulative_twr_percent": round((port_cum_factor - 1.0) * 100.0, 2),
                "drawdown_percent": port_dd,
                "dividends": round(m_div, 2),
                "interest": round(m_int, 2),
                "capital_gains": round(m_cap, 2),
                "passive_income": round(m_div + m_int + m_cap, 2),
            }
        )

    port_metrics = _chain_period_metrics(portfolio_monthly_history)
    port_annual = _compute_annual_returns(portfolio_monthly_history)

    port_completed_ttm = (
        portfolio_monthly_history[:-1]
        if len(portfolio_monthly_history) > 1
        and _is_incomplete_trailing_month(portfolio_monthly_history[-1])
        else portfolio_monthly_history
    )
    port_ttm_slice = port_completed_ttm[-12:]
    avg_port_ttm_bal = (
        sum(r["end_balance"] for r in port_ttm_slice) / len(port_ttm_slice)
        if port_ttm_slice
        else total_inv_bal
    )
    portfolio_yield_pct = round(
        (total_ttm_income / avg_port_ttm_bal) * 100.0 if avg_port_ttm_bal > 0 else 0.0,
        2,
    )

    benchmark = build_benchmark_analytics(
        sorted_target_months,
        sp500_monthly_returns if sp500_monthly_returns is not None else SP500_FALLBACK_MONTHLY_RETURNS,
        benchmark_source,
    )

    summary = {
        "accounts_count": len(accounts_out),
        "taxable_accounts_count": sum(1 for a in accounts_out if a["tax_bucket"] == "taxable"),
        "retirement_accounts_count": sum(1 for a in accounts_out if a["tax_bucket"] == "retirement"),
        "total_investment_balance": total_inv_bal,
        "taxable_balance": taxable_bal,
        "retirement_balance": retirement_bal,
        "total_ttm_passive_income": total_ttm_income,
        "spendable_ttm_income": spendable_ttm_income,
        "locked_ttm_income": locked_ttm_income,
        "portfolio_yield_percent": portfolio_yield_pct,
        "portfolio_annual_returns": port_annual,
        "portfolio_monthly_history": portfolio_monthly_history,
        "portfolio_return_1m_percent": port_metrics["return_1m_percent"],
        "portfolio_return_ytd_percent": port_metrics["return_ytd_percent"],
        "portfolio_return_1y_percent": port_metrics["return_1y_percent"],
        "portfolio_total_return_percent": port_metrics["total_return_percent"],
        "portfolio_cagr_percent": port_metrics["cagr_percent"],
        "portfolio_is_annualized": port_metrics["is_annualized"],
        "portfolio_volatility_percent": port_metrics["volatility_percent"],
        "portfolio_max_drawdown_percent": port_metrics["max_drawdown_percent"],
        "portfolio_sharpe_like": port_metrics["sharpe_like"],
    }

    return {
        "status": "ok",
        "start_date": start_date_filter,
        "latest_date": latest_date_overall,
        "summary": summary,
        "accounts": accounts_out,
        "benchmark": benchmark,
    }


async def get_latest_investments_report(
    db: Any,
    start_date: Optional[str] = None,
    user_id: Optional[int] = None,
) -> Optional[Any]:
    """Retrieve the latest stored InvestmentAccountsReport record."""
    from sqlalchemy.future import select
    from ..models import InvestmentAccountsReport

    query = select(InvestmentAccountsReport)
    if start_date:
        query = query.where(InvestmentAccountsReport.start_date == start_date)
    if user_id is not None:
        query = query.where(InvestmentAccountsReport.user_id == user_id)
    query = query.order_by(
        InvestmentAccountsReport.updated_at.desc(),
        InvestmentAccountsReport.id.desc(),
    )
    res = await db.execute(query)
    return res.scalars().first()


async def calculate_and_save_investments_report(
    start_date: str = "2024-01-01",
    user_id: Optional[int] = None,
    email: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Fetch per-account historical snapshots, transactions, and SPY benchmark data,
    compute per-account investment analytics, and persist in `investment_accounts_reports`.
    """
    import os
    from ..database import AsyncSessionLocal, Base, engine
    from ..models import Credentials, InvestmentAccountsReport
    from .monarch import get_latest_credentials, get_monarch_client

    if email:
        os.environ["MM_EMAIL"] = email

    global _SCHEMA_INITIALIZED
    if not _SCHEMA_INITIALIZED:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        _SCHEMA_INITIALIZED = True

    async with AsyncSessionLocal() as db:
        if user_id:
            creds = await db.get(Credentials, user_id)
        else:
            creds = await get_latest_credentials(db)

        if not creds:
            raise ValueError("No valid Monarch credentials found in database.")

        resolved_user_id = creds.id
        report = await get_latest_investments_report(
            db, start_date=start_date, user_id=resolved_user_id
        )
        if not report:
            report = InvestmentAccountsReport(
                user_id=resolved_user_id,
                start_date=start_date,
                sync_status="syncing",
            )
            db.add(report)
            await db.commit()
            await db.refresh(report)
        else:
            report.sync_status = "syncing"
            report.error_message = None
            await db.commit()

        try:
            mm = await get_monarch_client(db, resolved_user_id)
            end_date = datetime.now().strftime("%Y-%m-%d")

            raw_accounts: List[Dict[str, Any]] = []
            if hasattr(mm, "get_accounts"):
                acc_res = await _retry_monarch_call(mm.get_accounts)
                raw_accounts = (
                    acc_res.get("accounts") or []
                    if isinstance(acc_res, dict)
                    else []
                )

            inv_account_ids: List[str] = []
            for acc in raw_accounts:
                if not isinstance(acc, dict) or acc.get("id") is None:
                    continue
                if acc.get("includeInNetWorth") is False or acc.get("isHidden") is True:
                    continue
                if classify_account(acc) in ("taxable_brokerage", "retirement"):
                    inv_account_ids.append(str(acc["id"]))

            account_snapshots_by_id: Dict[str, List[Dict[str, Any]]] = {}
            if inv_account_ids:
                acc_sem = asyncio.Semaphore(5)

                async def _fetch_acc_snaps(acc_id: str) -> List[Dict[str, Any]]:
                    async with acc_sem:
                        if hasattr(mm, "gql_call"):
                            try:
                                from gql import gql

                                q = gql(
                                    """
                                    query GetAccountSnapshots($id: UUID!) {
                                        snapshots: snapshotsForAccount(accountId: $id) {
                                            date
                                            signedBalance
                                        }
                                    }
                                    """
                                )
                                r = await _retry_monarch_call(
                                    mm.gql_call,
                                    operation="GetAccountSnapshots",
                                    graphql_query=q,
                                    variables={"id": str(acc_id)},
                                )
                                if isinstance(r, dict) and isinstance(r.get("snapshots"), list):
                                    return r["snapshots"]
                            except Exception as gql_err:
                                logger.debug(
                                    f"GetAccountSnapshots fallback for {acc_id}: {gql_err}"
                                )
                        if hasattr(mm, "get_account_history"):
                            r = await _retry_monarch_call(mm.get_account_history, acc_id)
                            if isinstance(r, dict) and isinstance(r.get("snapshots"), list):
                                return r["snapshots"]
                        return []

                snap_results = await asyncio.gather(
                    *[_fetch_acc_snaps(aid) for aid in inv_account_ids],
                    return_exceptions=True,
                )
                for aid, s_res in zip(inv_account_ids, snap_results):
                    if not isinstance(s_res, Exception) and isinstance(s_res, list):
                        account_snapshots_by_id[aid] = s_res

            categories: List[Dict[str, Any]] = []
            if hasattr(mm, "get_transaction_categories"):
                try:
                    cat_res = await _retry_monarch_call(mm.get_transaction_categories)
                    if isinstance(cat_res, dict):
                        categories = cat_res.get("categories") or []
                except Exception as e:
                    logger.warning(f"Failed to fetch transaction categories: {e}")

            all_txs: List[Dict[str, Any]] = []
            if hasattr(mm, "get_transactions") and inv_account_ids:
                try:
                    limit = 100
                    # hidden_from_reports=None ensures investment transfers/dividends hidden
                    # from spending reports are still included for accurate TWR & yield.
                    first_res = await _retry_monarch_call(
                        mm.get_transactions,
                        start_date=start_date,
                        end_date=end_date,
                        account_ids=inv_account_ids,
                        hidden_from_reports=None,
                        limit=limit,
                        offset=0,
                    )
                    if isinstance(first_res, dict):
                        first_data = first_res.get("allTransactions") or {}
                        total_count = int(first_data.get("totalCount") or 0)
                        all_txs = list(first_data.get("results") or [])
                        if total_count > limit:
                            page_sem = asyncio.Semaphore(5)

                            async def _fetch_page(off: int):
                                async with page_sem:
                                    return await _retry_monarch_call(
                                        mm.get_transactions,
                                        start_date=start_date,
                                        end_date=end_date,
                                        account_ids=inv_account_ids,
                                        hidden_from_reports=None,
                                        limit=limit,
                                        offset=off,
                                    )

                            pages = await asyncio.gather(
                                *[_fetch_page(off) for off in range(limit, total_count, limit)]
                            )
                            for page in pages:
                                if isinstance(page, dict):
                                    all_txs.extend(
                                        (page.get("allTransactions") or {}).get("results") or []
                                    )
                except Exception as e:
                    logger.warning(f"Failed to fetch per-account transactions: {e}")

            sp500_map, sp500_source = await fetch_sp500_monthly_returns(start_date=start_date)

            analytics = compute_investment_accounts_analytics(
                raw_accounts=raw_accounts,
                account_snapshots_by_id=account_snapshots_by_id,
                transactions=all_txs,
                categories=categories,
                start_date_filter=start_date,
                sp500_monthly_returns=sp500_map,
                benchmark_source=sp500_source,
            )

            report.latest_date = analytics["latest_date"]
            report.summary = analytics["summary"]
            report.accounts = analytics["accounts"]
            report.benchmark = analytics["benchmark"]
            report.sync_status = "ready"
            report.error_message = None
            await db.commit()
            await db.refresh(report)

            return {
                "status": "ok",
                "start_date": report.start_date,
                "latest_date": report.latest_date,
                "summary": report.summary,
                "accounts": report.accounts,
                "benchmark": report.benchmark,
                "sync_status": report.sync_status,
                "updated_at": format_utc_iso(report.updated_at),
            }
        except Exception as e:
            logger.exception("Failed to calculate investments report")
            report.sync_status = "error"
            report.error_message = str(e)
            await db.commit()
            raise
