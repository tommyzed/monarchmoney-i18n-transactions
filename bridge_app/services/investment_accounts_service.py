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
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from .net_worth_service import _retry_monarch_call, classify_account, format_utc_iso

logger = logging.getLogger(__name__)

_SCHEMA_INITIALIZED = False
_SP500_CACHE_TTL_SECONDS = 3600
_SP500_CACHE: Dict[str, Tuple[float, Dict[str, float], str]] = {}
_INVESTMENTS_SYNC_PROGRESS: Dict[str, Dict[str, Any]] = {}
DEFAULT_TRANSACTION_PAGE_CONCURRENCY = 4
DEFAULT_ACCOUNT_SNAPSHOT_CONCURRENCY = 4


def _resolve_target_years_desc(
    start_date: str = "2024-01-01",
    years: Optional[List[int]] = None,
    end_year: Optional[int] = None,
) -> List[int]:
    """Return target calendar years in descending order."""
    if years:
        return sorted({int(y) for y in years}, reverse=True)
    start_yr = int(start_date[:4])
    resolved_end_yr = int(end_year or datetime.now().year)
    if start_yr > resolved_end_yr:
        return [resolved_end_yr]
    return list(range(resolved_end_yr, start_yr - 1, -1))


def init_investments_sync_progress(
    start_date: str = "2024-01-01",
    years: Optional[List[int]] = None,
    end_year: Optional[int] = None,
) -> Dict[str, Any]:
    """Initialize in-memory per-year progress state for an investments refresh."""
    target_years_desc = _resolve_target_years_desc(
        start_date=start_date, years=years, end_year=end_year
    )
    _INVESTMENTS_SYNC_PROGRESS[start_date] = {
        "status": "syncing",
        "stage": "init",
        "years": target_years_desc,
        "year_states": {str(y): "pending" for y in target_years_desc},
        "completed_years": 0,
        "total_years": len(target_years_desc),
        "percent": 5,
        "current_year": target_years_desc[0] if target_years_desc else None,
        "detail": f"Starting refresh for {', '.join(str(y) for y in target_years_desc)}...",
        "error_message": None,
    }
    return get_investments_sync_progress(start_date) or {}


def get_investments_sync_progress(
    start_date: str = "2024-01-01",
) -> Optional[Dict[str, Any]]:
    """Return a copy of the in-memory sync progress for `start_date`, if present."""
    progress = _INVESTMENTS_SYNC_PROGRESS.get(start_date)
    if progress is None:
        return None
    copied = dict(progress)
    copied["years"] = list(progress.get("years") or [])
    copied["year_states"] = dict(progress.get("year_states") or {})
    return copied


def _update_investments_sync_progress(
    start_date: str,
    **updates: Any,
) -> Optional[Dict[str, Any]]:
    """Merge updates into in-memory sync progress and recompute completion stats."""
    progress = _INVESTMENTS_SYNC_PROGRESS.get(start_date)
    if progress is None:
        return None
    explicit_percent = updates.pop("percent", None)
    if "year_states" in updates and isinstance(updates["year_states"], dict):
        progress["year_states"] = dict(updates.pop("year_states"))
    if "years" in updates and isinstance(updates["years"], list):
        progress["years"] = list(updates.pop("years"))
    progress.update(updates)
    completed = sum(1 for state in progress["year_states"].values() if state == "done")
    total = len(progress["years"])
    progress["completed_years"] = completed
    progress["total_years"] = total
    if explicit_percent is not None:
        clamped = max(0, min(100, int(explicit_percent)))
        if progress.get("status") == "syncing":
            progress["percent"] = max(int(progress.get("percent") or 0), clamped)
        else:
            progress["percent"] = clamped
    else:
        progress["percent"] = round((completed / total) * 100) if total > 0 else 0
    return get_investments_sync_progress(start_date)


def clear_investments_sync_progress(start_date: str = "2024-01-01") -> None:
    """Remove stored in-memory sync progress for `start_date`."""
    _INVESTMENTS_SYNC_PROGRESS.pop(start_date, None)

# Verified completed monthly SPY (S&P 500 ETF) Total Return % via Yahoo adjclose
# for 2024-01 through 2026-11 (excludes incomplete/future months so placeholders
# are never invented when live market endpoints are unreachable).
SP500_FALLBACK_MONTHLY_RETURNS: Dict[str, float] = {
    "2024-01": 1.59,
    "2024-02": 5.22,
    "2024-03": 3.27,
    "2024-04": -4.03,
    "2024-05": 5.06,
    "2024-06": 3.53,
    "2024-07": 1.21,
    "2024-08": 2.34,
    "2024-09": 2.10,
    "2024-10": -0.89,
    "2024-11": 5.96,
    "2024-12": -2.41,
    "2025-01": 2.69,
    "2025-02": -1.27,
    "2025-03": -5.57,
    "2025-04": -0.87,
    "2025-05": 6.28,
    "2025-06": 5.14,
    "2025-07": 2.30,
    "2025-08": 2.05,
    "2025-09": 3.56,
    "2025-10": 2.38,
    "2025-11": 0.19,
    "2025-12": 0.08,
    "2026-01": 1.47,
    "2026-02": -0.86,
    "2026-03": -4.94,
    "2026-04": 10.51,
    "2026-05": 5.26,
    "2026-06": -1.03,
    "2026-07": 0.03,
    "2026-08": 2.68,
    "2026-09": -0.33,
    "2026-10": -0.91,
    "2026-11": -3.02,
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

EXCLUDED_INVESTMENT_ACCOUNT_NAMES = {
    "schwab brokerage",
    "hsa savings (manual)",
    "hsa investment (manual)",
}


def is_excluded_investment_account(account: Optional[Dict[str, Any]]) -> bool:
    """Return True if an investment account is explicitly excluded from /investments tracking."""
    if not isinstance(account, dict):
        return False
    display_name = str(account.get("displayName") or "").strip().lower()
    raw_name = str(account.get("name") or "").strip().lower()
    return (
        display_name in EXCLUDED_INVESTMENT_ACCOUNT_NAMES
        or raw_name in EXCLUDED_INVESTMENT_ACCOUNT_NAMES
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
            "first_month": str(rows[0].get("month") or ""),
            "last_month": str(rows[-1].get("month") or ""),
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


def _compute_monthly_returns_from_closes(
    monthly_closes: Dict[str, float], cutoff: str
) -> Dict[str, float]:
    """Compute month-over-month total-return percentages from month-end closes."""
    sorted_months = sorted(monthly_closes.keys())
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
    return parsed_returns


def _parse_yahoo_monthly_returns(
    data: Dict[str, Any], start_date: str = "2024-01-01"
) -> Dict[str, float]:
    """Parse Yahoo Finance chart JSON (preferring adjclose) into YYYY-MM MoM % returns."""
    result = ((data.get("chart") or {}).get("result") or [None])[0]
    if not isinstance(result, dict):
        raise ValueError("Missing chart result from Yahoo Finance")

    timestamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    adj_list = ((indicators.get("adjclose") or [{}])[0]).get("adjclose")
    quote_list = ((indicators.get("quote") or [{}])[0]).get("close")
    closes = (
        adj_list
        if isinstance(adj_list, list) and len(adj_list) == len(timestamps)
        else quote_list
    )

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

    return _compute_monthly_returns_from_closes(monthly_closes, start_date[:7])


def _parse_cnbc_spxtr_monthly_returns(
    data: Dict[str, Any],
    start_date: str = "2024-01-01",
    historical_fallback: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    """Parse CNBC .SPXTR barData into YYYY-MM Total Returns, backfilling older months."""
    bars = (data.get("barData") or {}).get("priceBars") or []
    if not isinstance(bars, list):
        return {}

    sorted_bars = sorted(
        (b for b in bars if isinstance(b, dict)),
        key=lambda b: str(b.get("tradeTime") or ""),
    )
    monthly_closes: Dict[str, float] = {}
    for bar in sorted_bars:
        tt = str(bar.get("tradeTime") or "")
        if len(tt) < 6 or not tt[:6].isdigit():
            continue
        m_key = f"{tt[:4]}-{tt[4:6]}"
        try:
            val = float(str(bar.get("close")).replace(",", "").strip())
            if val > 0:
                monthly_closes[m_key] = val
        except (TypeError, ValueError):
            continue

    cutoff = start_date[:7]
    live_returns = _compute_monthly_returns_from_closes(monthly_closes, cutoff)
    if len(live_returns) < 6:
        return {}

    base = historical_fallback if historical_fallback is not None else SP500_FALLBACK_MONTHLY_RETURNS
    earliest_live = min(live_returns.keys())
    combined: Dict[str, float] = {}
    for m_key, ret_val in sorted(base.items()):
        if cutoff <= m_key < earliest_live:
            combined[m_key] = ret_val
    combined.update(live_returns)
    return combined


def _parse_nasdaq_spy_mtd_returns(
    data: Dict[str, Any],
    start_date: str = "2024-01-01",
    historical_fallback: Optional[Dict[str, float]] = None,
) -> Dict[str, float]:
    """Parse Nasdaq SPY historical rows and overlay newer MTD months onto historical base."""
    rows = ((data.get("data") or {}).get("tradesTable") or {}).get("rows") or []
    if not isinstance(rows, list):
        return {}

    dated_closes: List[Tuple[str, float]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        d_raw = str(row.get("date") or "").strip()
        c_raw = str(row.get("close") or "").replace("$", "").replace(",", "").strip()
        parts = d_raw.split("/")
        if len(parts) != 3:
            continue
        try:
            iso_date = f"{int(parts[2]):04d}-{int(parts[0]):02d}-{int(parts[1]):02d}"
            val = float(c_raw)
            if val > 0:
                dated_closes.append((iso_date, val))
        except (TypeError, ValueError):
            continue

    if not dated_closes:
        return {}

    dated_closes.sort(key=lambda x: x[0])
    monthly_closes: Dict[str, float] = {}
    for iso_date, val in dated_closes:
        monthly_closes[iso_date[:7]] = val

    cutoff = start_date[:7]
    live_returns = _compute_monthly_returns_from_closes(monthly_closes, cutoff)
    if not live_returns:
        return {}

    base = historical_fallback if historical_fallback is not None else SP500_FALLBACK_MONTHLY_RETURNS
    combined = {m_key: ret_val for m_key, ret_val in sorted(base.items()) if m_key >= cutoff}
    if combined:
        max_base_month = max(combined.keys())
        newer = {m: v for m, v in live_returns.items() if m > max_base_month}
        if not newer:
            return {}
        combined.update(newer)
        return combined

    return live_returns


async def fetch_sp500_monthly_returns(
    start_date: str = "2024-01-01",
    force_refresh: bool = False,
) -> Tuple[Dict[str, float], str]:
    """
    Fetch S&P 500 Total Return monthly returns across multiple live providers:
      1. CNBC (.SPXTR official S&P 500 Total Return index — cloud/Railway-friendly)
      2. Yahoo Finance (SPY adjclose & ^SP500TR — short-circuits immediately on HTTP 429)
      3. Nasdaq (SPY live MTD overlay)
      4. Verified completed historical fallback (excludes incomplete months)
    """
    import time
    import httpx

    cache_key = start_date[:7]
    if not force_refresh:
        cached = _SP500_CACHE.get(cache_key)
        if cached and (time.monotonic() - cached[0]) < _SP500_CACHE_TTL_SECONDS:
            return dict(cached[1]), cached[2]

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        ),
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }

    def _cache_and_return(
        returns_map: Dict[str, float], source_label: str
    ) -> Tuple[Dict[str, float], str]:
        _SP500_CACHE[cache_key] = (time.monotonic(), dict(returns_map), source_label)
        return returns_map, source_label

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True, headers=headers) as client:
        # Tier 1: CNBC Official S&P 500 Total Return (.SPXTR)
        # Covers 2 full years of daily closes (e.g. 2024-12..today) without cloud IP 429s.
        cnbc_url = "https://ts-api.cnbc.com/harmony/app/charts/1Y.json"
        try:
            resp = await client.get(cnbc_url, params={"symbol": ".SPXTR"})
            resp.raise_for_status()
            parsed_cnbc = _parse_cnbc_spxtr_monthly_returns(
                resp.json(),
                start_date=start_date,
                historical_fallback=SP500_FALLBACK_MONTHLY_RETURNS,
            )
            if len(parsed_cnbc) >= 6:
                return _cache_and_return(parsed_cnbc, "S&P 500 TR (CNBC Live)")
            logger.warning("S&P 500 CNBC .SPXTR endpoint returned insufficient months")
        except httpx.HTTPStatusError as exc:
            logger.warning(
                f"S&P 500 CNBC fetch HTTP {exc.response.status_code} from {cnbc_url}"
            )
        except Exception as exc:
            logger.warning(f"S&P 500 CNBC fetch failed for {cnbc_url}: {exc}")

        # Tier 2: Yahoo Finance (SPY / ^SP500TR) — fallback only; abort immediately on HTTP 429
        yahoo_candidates = [
            (
                "https://query1.finance.yahoo.com/v8/finance/chart/SPY",
                {"range": "5y", "interval": "1mo", "events": "div"},
                "SPY Total Return (Live)",
            ),
            (
                "https://query2.finance.yahoo.com/v8/finance/chart/SPY",
                {"range": "5y", "interval": "1mo", "events": "div"},
                "SPY Total Return (Live)",
            ),
            (
                "https://query1.finance.yahoo.com/v8/finance/chart/%5ESP500TR",
                {"range": "5y", "interval": "1mo"},
                "S&P 500 TR (Live)",
            ),
            (
                "https://query2.finance.yahoo.com/v8/finance/chart/%5ESP500TR",
                {"range": "5y", "interval": "1mo"},
                "S&P 500 TR (Live)",
            ),
        ]
        for url, params, source_label in yahoo_candidates:
            try:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                parsed_returns = _parse_yahoo_monthly_returns(resp.json(), start_date=start_date)
                if len(parsed_returns) >= 6:
                    return _cache_and_return(parsed_returns, source_label)
                logger.warning(
                    f"S&P 500 endpoint {url} returned insufficient months ({len(parsed_returns)})"
                )
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code == 429:
                    logger.info(
                        "S&P 500 Yahoo Finance rate-limited (HTTP 429); skipping remaining Yahoo endpoints."
                    )
                    break
                logger.warning(f"S&P 500 live fetch HTTP {status_code} from {url}")
            except Exception as exc:
                logger.warning(f"S&P 500 live fetch failed for {url}: {exc}")

        # Tier 3: Nasdaq Live SPY MTD overlay
        nasdaq_url = "https://api.nasdaq.com/api/quote/SPY/historical"
        try:
            now_utc = datetime.now(timezone.utc)
            today_str = now_utc.strftime("%Y-%m-%d")
            from_str = (now_utc - timedelta(days=90)).strftime("%Y-%m-%d")
            resp = await client.get(
                nasdaq_url,
                params={
                    "assetclass": "etf",
                    "fromdate": from_str,
                    "todate": today_str,
                    "limit": "70",
                },
                headers={
                    "Origin": "https://www.nasdaq.com",
                    "Referer": "https://www.nasdaq.com/",
                },
            )
            resp.raise_for_status()
            parsed_nasdaq = _parse_nasdaq_spy_mtd_returns(
                resp.json(),
                start_date=start_date,
                historical_fallback=SP500_FALLBACK_MONTHLY_RETURNS,
            )
            if parsed_nasdaq:
                return _cache_and_return(parsed_nasdaq, "SPY Total Return (Nasdaq Live MTD)")
            logger.warning("S&P 500 Nasdaq SPY endpoint returned no newer MTD month")
        except httpx.HTTPStatusError as exc:
            logger.warning(
                f"S&P 500 Nasdaq fetch HTTP {exc.response.status_code} from {nasdaq_url}"
            )
        except Exception as exc:
            logger.warning(f"S&P 500 Nasdaq fetch failed for {nasdaq_url}: {exc}")

    return dict(SP500_FALLBACK_MONTHLY_RETURNS), "S&P 500 Total Return (Cached)"


def build_benchmark_analytics(
    target_months: List[str],
    sp500_monthly_map: Dict[str, float],
    source: str = "S&P 500 Total Return (Cached)",
) -> Dict[str, Any]:
    """Align S&P 500 monthly return history, Growth of $10k, drawdowns, and annual returns."""
    sorted_months = sorted({m for m in target_months if isinstance(m, str) and len(m) == 7})
    if not sorted_months:
        return {
            "name": "S&P 500 (SPY)",
            "ticker": "SPY",
            "source": source,
            "as_of_month": None,
            "missing_months": [],
            "monthly_history": [],
            "annual_returns": {},
            **_chain_period_metrics([]),
        }

    cum_factor = 1.0
    peak_10k = 10000.0
    monthly_history: List[Dict[str, Any]] = []
    for m_key in sorted_months:
        if m_key not in sp500_monthly_map or sp500_monthly_map[m_key] is None:
            continue
        ret_pct = float(sp500_monthly_map[m_key])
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

    present_months = {row["month"] for row in monthly_history}
    missing_months = [m for m in sorted_months if m not in present_months]
    as_of_month = monthly_history[-1]["month"] if monthly_history else None

    annual_returns = _compute_annual_returns(monthly_history)
    metrics = _chain_period_metrics(monthly_history)
    return {
        "name": "S&P 500 (SPY)",
        "ticker": "SPY",
        "source": source,
        "as_of_month": as_of_month,
        "missing_months": missing_months,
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
    benchmark_source: str = "S&P 500 Total Return (Cached)",
    refresh_years: Optional[List[int]] = None,
    existing_accounts: Optional[List[Dict[str, Any]]] = None,
    existing_benchmark: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Pure computation of per-account investment performance, Modified Dietz TWR,
    annual/monthly returns, risk/drawdown, passive income/yield, and S&P 500 alignment.

    When both `refresh_years` and `existing_accounts` are provided, months belonging
    to untouched years are preserved from `existing_accounts` while months in
    `refresh_years` (and any newly added accounts) are recomputed fresh, then all
    cumulative/annual/TTM/portfolio series are re-chained across the full history.
    """
    refresh_year_strs: Optional[set[str]] = (
        {str(int(y)) for y in refresh_years}
        if refresh_years and existing_accounts
        else None
    )
    existing_by_id: Dict[str, Dict[str, Any]] = {}
    if refresh_year_strs:
        for ea in existing_accounts or []:
            if isinstance(ea, dict) and ea.get("id") is not None:
                existing_by_id[str(ea["id"])] = ea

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
        if is_excluded_investment_account(acc):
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
    flow_events_by_acc_month: Dict[Tuple[str, str], List[Tuple[str, float]]] = {}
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
            flow_events_by_acc_month.setdefault((acc_id, m_key), []).append(
                (tx_date[:10], val)
            )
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

        preserved_by_month: Dict[str, Dict[str, Any]] = {}
        if refresh_year_strs and acc_id in existing_by_id:
            for row in existing_by_id[acc_id].get("monthly_history") or []:
                m_str = str(row.get("month") or "")
                if len(m_str) == 7 and m_str >= cutoff_month:
                    preserved_by_month[m_str] = row

        candidate_months = sorted(
            m
            for m in (set(by_month_snaps.keys()) | set(preserved_by_month.keys()))
            if m >= cutoff_month
        )

        def _month_end_bal(m_key: str) -> float:
            if refresh_year_strs and m_key[:4] not in refresh_year_strs and m_key in preserved_by_month:
                return float(preserved_by_month[m_key].get("end_balance") or 0.0)
            if m_key in by_month_snaps:
                return by_month_snaps[m_key][-1][1]
            if m_key in preserved_by_month:
                return float(preserved_by_month[m_key].get("end_balance") or 0.0)
            return 0.0

        # Start tracking from the first month where the account has a positive balance
        first_pos_idx = next(
            (i for i, m in enumerate(candidate_months) if _month_end_bal(m) > 0.0),
            None,
        )
        if first_pos_idx is None:
            continue
        active_months = candidate_months[first_pos_idx:]

        first_month_start_cutoff = f"{active_months[0]}-01"
        prior_snaps = [pt for pt in parsed_snaps if pt[0] < first_month_start_cutoff]
        first_month_start_snap_date: Optional[str] = None
        if prior_snaps:
            prev_end_balance = prior_snaps[-1][1]
        elif active_months[0] in by_month_snaps:
            first_m_snaps = by_month_snaps[active_months[0]]
            if len(first_m_snaps) > 1 and first_m_snaps[0][0] < first_m_snaps[-1][0]:
                first_month_start_snap_date, prev_end_balance = first_m_snaps[0]
            else:
                first_month_start_snap_date, prev_end_balance = first_m_snaps[-1]
        else:
            prev_end_balance = float(
                preserved_by_month[active_months[0]].get("start_balance") or 0.0
            )

        cum_factor = 1.0
        peak_10k = 10000.0
        total_flow_tx_count = 0
        monthly_history: List[Dict[str, Any]] = []

        for m_idx, m_key in enumerate(active_months):
            use_preserved = (
                refresh_year_strs is not None
                and m_key[:4] not in refresh_year_strs
                and m_key in preserved_by_month
            )
            if use_preserved:
                p_row = preserved_by_month[m_key]
                end_date = str(p_row.get("end_date") or f"{m_key}-28")
                start_balance = float(p_row.get("start_balance") or 0.0)
                end_balance = float(p_row.get("end_balance") or 0.0)
                prev_end_balance = end_balance
                if latest_date_overall is None or end_date > latest_date_overall:
                    latest_date_overall = end_date

                raw_gain = float(p_row.get("raw_gain_dollars") or (end_balance - start_balance))
                net_external_flow = round(float(p_row.get("net_external_flow") or 0.0), 2)
                twr_return_dollars = float(p_row.get("twr_return_dollars") or 0.0)
                twr_percent = float(p_row.get("twr_percent") or 0.0)
                interest = round(float(p_row.get("interest") or 0.0), 2)
                dividends = round(float(p_row.get("dividends") or 0.0), 2)
                capital_gains = round(float(p_row.get("capital_gains") or 0.0), 2)
                passive_income = round(
                    float(p_row.get("passive_income") or (interest + dividends + capital_gains)),
                    2,
                )
                is_funding_month = bool(p_row.get("is_funding_month", False))
                method = str(p_row.get("method") or "balance")
                if "flow_tx_count" in p_row:
                    flow_tx_count = int(p_row.get("flow_tx_count") or 0)
                else:
                    flow_tx_count = 1 if (method == "twr" or abs(net_external_flow) > 0.0) else 0
                total_flow_tx_count += flow_tx_count
            else:
                m_snaps = by_month_snaps.get(m_key)
                if not m_snaps:
                    continue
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

                # Avoid double-counting opening deposits already baked into the first snapshot
                # when an account has no prior-month balance snapshot.
                effective_dietz_flow = net_external_flow
                if (
                    m_idx == 0
                    and first_month_start_snap_date is not None
                    and start_balance > 0.0
                    and net_external_flow > 0.0
                ):
                    flow_events = flow_events_by_acc_month.get((acc_id, m_key), [])
                    baked_flow = sum(
                        v for d, v in flow_events if d <= first_month_start_snap_date
                    )
                    if baked_flow <= 0.0 and len(first_month_start_snap_date) == 10:
                        try:
                            lag_cutoff = (
                                datetime.strptime(first_month_start_snap_date, "%Y-%m-%d")
                                + timedelta(days=7)
                            ).strftime("%Y-%m-%d")
                            lag_flow = sum(
                                v
                                for d, v in flow_events
                                if first_month_start_snap_date < d <= lag_cutoff
                            )
                            if (
                                lag_flow > 0.0
                                and 0.85 * lag_flow <= start_balance <= 1.15 * lag_flow
                                and end_balance < start_balance + 0.5 * lag_flow
                            ):
                                baked_flow = lag_flow
                        except ValueError:
                            pass
                    if baked_flow > 0.0:
                        effective_dietz_flow = round(net_external_flow - baked_flow, 2)

                raw_gain = end_balance - start_balance
                is_funding_month = (
                    start_balance < 100.0
                    and end_balance > 1000.0
                    and abs(net_external_flow) < 1e-6
                )

                dietz_denom = start_balance + 0.5 * effective_dietz_flow
                if is_funding_month:
                    twr_return_dollars = 0.0
                    twr_percent = 0.0
                    method = "funding"
                elif (
                    abs(effective_dietz_flow) > 0.0
                    and start_balance > 0.0
                    and dietz_denom > 0.1 * start_balance
                ):
                    twr_return_dollars = raw_gain - effective_dietz_flow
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
                    "flow_tx_count": flow_tx_count,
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

    effective_bench_returns: Dict[str, float] = (
        dict(sp500_monthly_returns)
        if sp500_monthly_returns is not None
        else dict(SP500_FALLBACK_MONTHLY_RETURNS)
    )
    if refresh_year_strs and isinstance(existing_benchmark, dict):
        preserved_bench: Dict[str, float] = {}
        for row in existing_benchmark.get("monthly_history") or []:
            m_str = str(row.get("month") or "")
            ret_val = row.get("return_percent")
            if len(m_str) == 7 and ret_val is not None:
                try:
                    preserved_bench[m_str] = float(ret_val)
                except (TypeError, ValueError):
                    continue
        if preserved_bench:
            merged_bench = dict(preserved_bench)
            for m_str, ret_val in effective_bench_returns.items():
                if m_str[:4] in refresh_year_strs or m_str not in merged_bench:
                    merged_bench[m_str] = ret_val
            effective_bench_returns = merged_bench

    benchmark = build_benchmark_analytics(
        sorted_target_months,
        effective_bench_returns,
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


async def fetch_and_compute_investments_analytics(
    mm: Any,
    start_date: str = "2024-01-01",
    refresh_years: Optional[List[int]] = None,
    existing_accounts: Optional[List[Dict[str, Any]]] = None,
    existing_benchmark: Optional[Dict[str, Any]] = None,
    page_concurrency: int = DEFAULT_TRANSACTION_PAGE_CONCURRENCY,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Fetch per-account historical snapshots, transactions, and S&P 500 benchmark data
    from Monarch Money and compute per-account investment analytics (read-only).

    When `refresh_years` and `existing_accounts` are both provided, transactions
    for existing accounts are fetched ONLY for the selected calendar year(s) while
    any brand-new accounts are backfilled from `start_date`.
    """
    end_date = datetime.now().strftime("%Y-%m-%d")
    normalized_years: Optional[List[int]] = (
        sorted({int(y) for y in refresh_years}) if refresh_years else None
    )
    is_incremental = bool(normalized_years) and bool(existing_accounts)
    target_years_desc = _resolve_target_years_desc(
        start_date=start_date,
        years=normalized_years if is_incremental else None,
        end_year=int(end_date[:4]),
    )
    year_states: Dict[str, str] = {str(y): "pending" for y in target_years_desc}

    def _emit_progress(
        stage: str,
        detail: str,
        current_year: Optional[int] = None,
        percent: Optional[int] = None,
    ) -> None:
        if progress_callback is None:
            return
        completed = sum(1 for s in year_states.values() if s == "done")
        total = len(target_years_desc)
        resolved_pct = (
            max(0, min(100, int(percent)))
            if percent is not None
            else (round((completed / total) * 100) if total > 0 else 0)
        )
        payload: Dict[str, Any] = {
            "status": "syncing",
            "stage": stage,
            "years": list(target_years_desc),
            "year_states": dict(year_states),
            "completed_years": completed,
            "total_years": total,
            "percent": resolved_pct,
            "detail": detail,
        }
        if current_year is not None:
            payload["current_year"] = current_year
        progress_callback(payload)

    logger.info(
        f"Starting investments analytics fetch: start_date={start_date}, end_date={end_date}, "
        f"incremental={is_incremental}, refresh_years={normalized_years}"
    )
    _emit_progress(
        "accounts",
        "Fetching investment accounts...",
        current_year=target_years_desc[0] if target_years_desc else None,
        percent=8,
    )

    raw_accounts: List[Dict[str, Any]] = []
    if hasattr(mm, "get_accounts"):
        t_accs = time.monotonic()
        logger.info("Fetching accounts list...")
        acc_res = await _retry_monarch_call(mm.get_accounts)
        raw_accounts = (
            acc_res.get("accounts") or []
            if isinstance(acc_res, dict)
            else []
        )
        logger.info(
            f"Fetched {len(raw_accounts)} accounts in {time.monotonic() - t_accs:.2f}s"
        )

    inv_account_ids: List[str] = []
    for acc in raw_accounts:
        if not isinstance(acc, dict) or acc.get("id") is None:
            continue
        if acc.get("includeInNetWorth") is False or acc.get("isHidden") is True:
            continue
        if is_excluded_investment_account(acc):
            continue
        if classify_account(acc) in ("taxable_brokerage", "retirement"):
            inv_account_ids.append(str(acc["id"]))

    logger.info(f"Selected {len(inv_account_ids)} investment accounts for analysis")
    _emit_progress(
        "accounts",
        f"Found {len(inv_account_ids)} investment accounts...",
        percent=10,
    )

    account_snapshots_by_id: Dict[str, List[Dict[str, Any]]] = {}
    if inv_account_ids:
        acc_sem = asyncio.Semaphore(DEFAULT_ACCOUNT_SNAPSHOT_CONCURRENCY)
        t_snaps = time.monotonic()
        completed_snaps = 0
        total_inv = len(inv_account_ids)
        logger.info(
            f"Fetching snapshots for {total_inv} investment accounts "
            f"(concurrency={DEFAULT_ACCOUNT_SNAPSHOT_CONCURRENCY})..."
        )

        async def _fetch_acc_snaps(acc_id: str) -> List[Dict[str, Any]]:
            nonlocal completed_snaps
            async with acc_sem:
                t_one = time.monotonic()
                snaps: List[Dict[str, Any]] = []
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
                            snaps = r["snapshots"]
                    except Exception as gql_err:
                        logger.debug(
                            f"GetAccountSnapshots fallback for {acc_id}: {gql_err}"
                        )
                if not snaps and hasattr(mm, "get_account_history"):
                    r = await _retry_monarch_call(mm.get_account_history, acc_id)
                    if isinstance(r, dict) and isinstance(r.get("snapshots"), list):
                        snaps = r["snapshots"]
                completed_snaps += 1
                snap_pct = 10 + round(25 * (completed_snaps / max(1, total_inv)))
                _emit_progress(
                    "snapshots",
                    f"Fetching account snapshots ({completed_snaps}/{total_inv})...",
                    percent=snap_pct,
                )
                logger.info(
                    f"Fetched account snapshots (account_id={acc_id}): "
                    f"{len(snaps)} points in {time.monotonic() - t_one:.2f}s "
                    f"[{completed_snaps}/{total_inv} accounts done]"
                )
                return snaps

        snap_results = await asyncio.gather(
            *[_fetch_acc_snaps(aid) for aid in inv_account_ids],
            return_exceptions=True,
        )
        for aid, s_res in zip(inv_account_ids, snap_results):
            if not isinstance(s_res, Exception) and isinstance(s_res, list):
                account_snapshots_by_id[aid] = s_res
        logger.info(
            f"Finished fetching snapshots for {len(account_snapshots_by_id)}/{total_inv} "
            f"investment accounts in {time.monotonic() - t_snaps:.2f}s"
        )

    categories: List[Dict[str, Any]] = []
    if hasattr(mm, "get_transaction_categories"):
        try:
            t_cats = time.monotonic()
            logger.info("Fetching transaction categories...")
            cat_res = await _retry_monarch_call(mm.get_transaction_categories)
            if isinstance(cat_res, dict):
                categories = cat_res.get("categories") or []
            logger.info(
                f"Fetched {len(categories)} transaction categories in {time.monotonic() - t_cats:.2f}s"
            )
        except Exception as e:
            logger.warning(f"Failed to fetch transaction categories: {e}")
    _emit_progress(
        "categories",
        "Fetching transaction categories...",
        percent=38,
    )

    effective_page_concurrency = max(1, page_concurrency)
    tx_page_sem = asyncio.Semaphore(effective_page_concurrency)

    async def _fetch_tx_window(
        account_ids_subset: List[str],
        win_start: str,
        win_end: str,
        on_page_progress: Optional[Callable[[int, int], None]] = None,
    ) -> List[Dict[str, Any]]:
        if not account_ids_subset or win_start > win_end:
            return []
        limit = 100
        win_label = f"{win_start}..{win_end}"
        t_win = time.monotonic()
        logger.info(
            f"Fetching transactions window {win_label} "
            f"({len(account_ids_subset)} accounts, page_concurrency={effective_page_concurrency})..."
        )
        # hidden_from_reports=None ensures investment transfers/dividends hidden
        # from spending reports are still included for accurate TWR & yield.
        async with tx_page_sem:
            first_res = await _retry_monarch_call(
                mm.get_transactions,
                start_date=win_start,
                end_date=win_end,
                account_ids=account_ids_subset,
                hidden_from_reports=None,
                limit=limit,
                offset=0,
            )
        if not isinstance(first_res, dict):
            return []
        first_data = first_res.get("allTransactions") or {}
        total_count = int(first_data.get("totalCount") or 0)
        window_txs = list(first_data.get("results") or [])
        total_pages = max(1, math.ceil(total_count / limit)) if total_count > 0 else 1
        logger.info(
            f"Window {win_label} fetched page 1/{total_pages} (offset=0): "
            f"{len(window_txs)} txs (totalCount={total_count}) in {time.monotonic() - t_win:.2f}s"
        )
        if on_page_progress is not None:
            on_page_progress(1, total_pages)
        if total_count > limit:
            remaining_offsets = list(range(limit, total_count, limit))
            completed_pages = 1
            logger.info(
                f"Window {win_label} fetching {len(remaining_offsets)} remaining pages "
                f"(offsets {remaining_offsets[0]}..{remaining_offsets[-1]})..."
            )

            async def _fetch_page(page_num: int, off: int):
                nonlocal completed_pages
                async with tx_page_sem:
                    t_page = time.monotonic()
                    res_page = await _retry_monarch_call(
                        mm.get_transactions,
                        start_date=win_start,
                        end_date=win_end,
                        account_ids=account_ids_subset,
                        hidden_from_reports=None,
                        limit=limit,
                        offset=off,
                    )
                    page_txs = (
                        (res_page.get("allTransactions") or {}).get("results") or []
                        if isinstance(res_page, dict)
                        else []
                    )
                    completed_pages += 1
                    if on_page_progress is not None:
                        on_page_progress(completed_pages, total_pages)
                    logger.info(
                        f"Window {win_label} fetched page {page_num}/{total_pages} "
                        f"(offset={off}): {len(page_txs)} txs in {time.monotonic() - t_page:.2f}s "
                        f"[{completed_pages}/{total_pages} pages done]"
                    )
                    return res_page

            pages = await asyncio.gather(
                *[
                    _fetch_page(idx, off)
                    for idx, off in enumerate(remaining_offsets, start=2)
                ]
            )
            for page in pages:
                if isinstance(page, dict):
                    window_txs.extend(
                        (page.get("allTransactions") or {}).get("results") or []
                    )
        logger.info(
            f"Finished window {win_label}: {len(window_txs)} txs across "
            f"{total_pages} pages in {time.monotonic() - t_win:.2f}s"
        )
        return window_txs

    all_txs: List[Dict[str, Any]] = []
    if hasattr(mm, "get_transactions") and inv_account_ids:
        t_all_txs = time.monotonic()
        year_fractions: Dict[str, float] = {str(y): 0.0 for y in target_years_desc}

        def _tx_percent() -> int:
            return 38 + round(
                50 * (sum(year_fractions.values()) / max(1, len(target_years_desc)))
            )

        async def _fetch_year_tx_window(
            yr: int,
            acc_ids: List[str],
            win_start: str,
            win_end: str,
        ) -> List[Dict[str, Any]]:
            year_states[str(yr)] = "syncing"
            _emit_progress(
                "transactions",
                f"Querying Monarch Money & calculating {yr}...",
                current_year=yr,
                percent=_tx_percent(),
            )

            def _on_page(done_pages: int, total_pages: int) -> None:
                year_fractions[str(yr)] = min(0.95, done_pages / max(1, total_pages))
                _emit_progress(
                    "transactions",
                    f"Querying Monarch Money & calculating {yr}...",
                    current_year=yr,
                    percent=_tx_percent(),
                )

            fetched = (
                await _fetch_tx_window(
                    acc_ids, win_start, win_end, on_page_progress=_on_page
                )
                if (acc_ids and win_start <= win_end)
                else []
            )
            year_fractions[str(yr)] = 1.0
            year_states[str(yr)] = "done"
            remaining_yr = next(
                (y for y in target_years_desc if year_states.get(str(y)) in ("syncing", "pending")),
                None,
            )
            if remaining_yr is not None:
                _emit_progress(
                    "transactions",
                    f"Querying Monarch Money & calculating {remaining_yr}...",
                    current_year=remaining_yr,
                    percent=_tx_percent(),
                )
            else:
                _emit_progress(
                    "benchmark",
                    "Fetching S&P 500 benchmark & computing analytics...",
                    percent=_tx_percent(),
                )
            return fetched

        try:
            if is_incremental and normalized_years:
                existing_ids = {
                    str(a["id"])
                    for a in (existing_accounts or [])
                    if isinstance(a, dict) and a.get("id") is not None
                }
                existing_inv_ids = [aid for aid in inv_account_ids if aid in existing_ids]
                new_inv_ids = [aid for aid in inv_account_ids if aid not in existing_ids]

                tx_tasks = []
                for yr in target_years_desc:
                    win_start = max(start_date, f"{yr}-01-01")
                    win_end = min(end_date, f"{yr}-12-31")
                    if existing_inv_ids and win_start <= win_end:
                        tx_tasks.append(
                            _fetch_year_tx_window(yr, existing_inv_ids, win_start, win_end)
                        )
                if new_inv_ids:
                    async def _fetch_new_accounts_backfill() -> List[Dict[str, Any]]:
                        fetched = await _fetch_tx_window(new_inv_ids, start_date, end_date)
                        if not existing_inv_ids:
                            for y in target_years_desc:
                                year_fractions[str(y)] = 1.0
                                year_states[str(y)] = "done"
                            _emit_progress(
                                "benchmark",
                                "Fetching S&P 500 benchmark & computing analytics...",
                                percent=_tx_percent(),
                            )
                        return fetched

                    tx_tasks.append(_fetch_new_accounts_backfill())

                if tx_tasks:
                    tx_chunks = await asyncio.gather(*tx_tasks)
                    for chunk in tx_chunks:
                        all_txs.extend(chunk)
            else:
                tx_tasks = [
                    _fetch_year_tx_window(
                        yr,
                        inv_account_ids,
                        max(start_date, f"{yr}-01-01"),
                        min(end_date, f"{yr}-12-31"),
                    )
                    for yr in target_years_desc
                ]
                if tx_tasks:
                    tx_chunks = await asyncio.gather(*tx_tasks)
                    for chunk in tx_chunks:
                        all_txs.extend(chunk)
            logger.info(
                f"Finished fetching {len(all_txs)} total investment transactions "
                f"in {time.monotonic() - t_all_txs:.2f}s"
            )
        except Exception as e:
            logger.warning(f"Failed to fetch per-account transactions: {e}")

    t_bench = time.monotonic()
    _emit_progress(
        "benchmark",
        "Fetching S&P 500 benchmark & computing analytics...",
        percent=92,
    )
    logger.info(f"Fetching S&P 500 benchmark returns (start_date={start_date})...")
    sp500_map, sp500_source = await fetch_sp500_monthly_returns(start_date=start_date)
    logger.info(
        f"Fetched S&P 500 benchmark ({len(sp500_map)} months, source={sp500_source}) "
        f"in {time.monotonic() - t_bench:.2f}s"
    )

    t_calc = time.monotonic()
    _emit_progress(
        "computing",
        "Computing per-account returns & passive yield...",
        percent=96,
    )
    analytics = compute_investment_accounts_analytics(
        raw_accounts=raw_accounts,
        account_snapshots_by_id=account_snapshots_by_id,
        transactions=all_txs,
        categories=categories,
        start_date_filter=start_date,
        sp500_monthly_returns=sp500_map,
        benchmark_source=sp500_source,
        refresh_years=normalized_years if is_incremental else None,
        existing_accounts=existing_accounts if is_incremental else None,
        existing_benchmark=existing_benchmark if is_incremental else None,
    )
    for y in target_years_desc:
        year_states[str(y)] = "done"
    _emit_progress(
        "computed",
        "Saving updated investment analytics...",
        percent=100,
    )
    logger.info(
        f"Computed investment analytics for {len(analytics.get('accounts') or [])} accounts "
        f"in {time.monotonic() - t_calc:.2f}s"
    )
    return analytics


async def calculate_and_save_investments_report(
    start_date: str = "2024-01-01",
    user_id: Optional[int] = None,
    email: Optional[str] = None,
    years: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """
    Fetch per-account historical snapshots, transactions, and SPY benchmark data,
    compute per-account investment analytics, and persist in `investment_accounts_reports`.

    If `years` is provided and a stored report already exists for `start_date`, only
    those calendar year(s) are incrementally refreshed and merged into the stored history.
    If no prior report exists (or `years` is None), a full recompute from `start_date` runs.
    """
    import os
    from ..database import AsyncSessionLocal, Base, engine
    from ..models import Credentials, InvestmentAccountsReport, ensure_report_sync_columns
    from .monarch import get_latest_credentials, get_monarch_client

    if email:
        os.environ["MM_EMAIL"] = email

    global _SCHEMA_INITIALIZED
    if not _SCHEMA_INITIALIZED:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(ensure_report_sync_columns)
        _SCHEMA_INITIALIZED = True

    async with AsyncSessionLocal() as db:
        if user_id:
            creds = await db.get(Credentials, user_id)
        else:
            creds = await get_latest_credentials(db)

        if not creds:
            existing_report = await get_latest_investments_report(db, start_date=start_date)
            if existing_report and existing_report.sync_status == "syncing":
                existing_report.sync_status = "error"
                existing_report.error_message = "No valid Monarch credentials found in database."
                await db.commit()
            raise ValueError("No valid Monarch credentials found in database.")

        resolved_user_id = creds.id
        report = await get_latest_investments_report(
            db, start_date=start_date, user_id=resolved_user_id
        )
        existing_accounts_snapshot = (
            list(report.accounts)
            if (report and isinstance(report.accounts, list) and len(report.accounts) > 0)
            else None
        )
        existing_benchmark_snapshot = (
            dict(report.benchmark)
            if (report and isinstance(report.benchmark, dict) and report.benchmark)
            else None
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
            t_start = time.monotonic()
            effective_years = (
                sorted({int(y) for y in years})
                if (years and existing_accounts_snapshot)
                else None
            )
            init_investments_sync_progress(start_date=start_date, years=effective_years)
            logger.info(
                f"Starting investments report calculation (start_date={start_date}, years={years})..."
            )
            t_auth = time.monotonic()
            mm = await get_monarch_client(db, resolved_user_id)
            logger.info(
                f"Monarch client ready in {time.monotonic() - t_auth:.2f}s "
                f"(timeout={getattr(mm, 'timeout', '?')}s)"
            )
            _update_investments_sync_progress(
                start_date,
                stage="auth",
                detail="Connected to Monarch Money...",
                percent=7,
            )
            mode_label = f"incremental ({effective_years})" if effective_years else "full"
            logger.info(f"Running investments analytics in {mode_label} mode...")
            analytics = await fetch_and_compute_investments_analytics(
                mm,
                start_date=start_date,
                refresh_years=effective_years,
                existing_accounts=existing_accounts_snapshot,
                existing_benchmark=existing_benchmark_snapshot,
                progress_callback=lambda payload: _update_investments_sync_progress(
                    start_date, **payload
                ),
            )

            report.latest_date = analytics["latest_date"]
            report.summary = analytics["summary"]
            report.accounts = analytics["accounts"]
            report.benchmark = analytics["benchmark"]
            now_utc = datetime.now(timezone.utc)
            report.sync_status = "ready"
            report.error_message = None
            report.last_synced_at = now_utc
            report.updated_at = now_utc
            t_db = time.monotonic()
            await db.commit()
            await db.refresh(report)
            current_progress = get_investments_sync_progress(start_date) or {}
            _update_investments_sync_progress(
                start_date,
                status="ready",
                stage="done",
                year_states={
                    str(y): "done" for y in (current_progress.get("years") or [])
                },
                percent=100,
                detail="Investment performance, returns, and yield are fully updated.",
            )
            logger.info(
                f"Saved investments report to database in {time.monotonic() - t_db:.2f}s "
                f"(total run {time.monotonic() - t_start:.2f}s)"
            )

            return {
                "status": "ok",
                "start_date": report.start_date,
                "latest_date": report.latest_date,
                "summary": report.summary,
                "accounts": report.accounts,
                "benchmark": report.benchmark,
                "sync_status": report.sync_status,
                "refreshed_years": effective_years,
                "last_synced_at": format_utc_iso(report.last_synced_at),
                "updated_at": format_utc_iso(report.updated_at),
            }
        except Exception as e:
            logger.exception("Failed to calculate investments report")
            err_msg = str(e) or type(e).__name__
            current_progress = get_investments_sync_progress(start_date)
            if current_progress is not None:
                updated_states = {
                    y_str: ("error" if st in ("pending", "syncing") else st)
                    for y_str, st in (current_progress.get("year_states") or {}).items()
                }
                _update_investments_sync_progress(
                    start_date,
                    status="error",
                    stage="error",
                    year_states=updated_states,
                    error_message=err_msg,
                    detail=err_msg,
                )
            report.sync_status = "error"
            report.error_message = err_msg
            await db.commit()
            raise
