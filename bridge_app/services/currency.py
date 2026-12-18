import asyncio
from datetime import datetime
from typing import Any, Dict, Optional
import httpx
from cachetools import TTLCache

_FX_RATE_CACHE: TTLCache = TTLCache(maxsize=512, ttl=3600)
_ANNUAL_FX_CACHE: TTLCache = TTLCache(maxsize=128, ttl=21600)
_HISTORICAL_ANNUAL_FX_CACHE: Dict[tuple, Dict[str, Any]] = {}
_http_client: Optional[httpx.AsyncClient] = None
_http_client_loop = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client, _http_client_loop
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    if _http_client is None or _http_client.is_closed or _http_client_loop is not current_loop:
        _http_client = httpx.AsyncClient(timeout=10.0)
        _http_client_loop = current_loop
    return _http_client


async def _fetch_with_retry(url: str, max_attempts: int = 3, initial_delay: float = 1.0, report_func=None) -> httpx.Response:
    """
    Fetch a URL with retries on transient errors (network errors, timeouts, HTTP 5xx, or HTTP 429).
    Does not retry on non-transient 4xx errors (like 404).
    """
    delay = initial_delay
    client = _get_http_client()
    for attempt in range(1, max_attempts + 1):
        try:
            response = await client.get(url, timeout=10.0)
            response.raise_for_status()
            return response
        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            # Do not retry on non-transient 4xx errors
            if isinstance(e, httpx.HTTPStatusError):
                status_code = e.response.status_code
                if status_code < 500 and status_code != 429:
                    raise e
            
            if attempt == max_attempts:
                print(f"Frankfurter API call failed after {max_attempts} attempts: {repr(e)}")
                raise e
            
            # Server-side debug log
            print(f"[DEBUG] Frankfurter API call failed (attempt {attempt}/{max_attempts}): {repr(e)}. Retrying in {delay:.1f}s...")
            
            # Push status message to client UI
            if report_func:
                try:
                    await report_func(f"ForEx API error (attempt {attempt}/{max_attempts}). Retrying in {delay:.1f}s...", 62)
                except Exception as report_err:
                    print(f"Failed to report progress during retry: {report_err}")
            
            await asyncio.sleep(delay)
            delay *= 2

async def get_exchange_rate(from_curr: str, to_curr: str, date_str: str, report_func=None) -> float:
    """
    Fetch the exchange rate for a specific date using Frankfurter API.
    date_str: YYYY-MM-DD
    """
    cache_key = (from_curr.upper(), to_curr.upper(), date_str)
    if cache_key in _FX_RATE_CACHE:
        return _FX_RATE_CACHE[cache_key]

    url = f"https://api.frankfurter.dev/v1/{date_str}?base={from_curr}&symbols={to_curr}"
    
    try:
        response = await _fetch_with_retry(url, report_func=report_func)
        data = response.json()
        rate = data["rates"][to_curr]
        _FX_RATE_CACHE[cache_key] = rate
        return rate
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
             # Date might be today/weekend/future. Fallback to latest.
             print(f"Frankfurter 404 for {date_str}, trying without date (latest)")
             rate = await get_latest_rate(from_curr, to_curr, report_func=report_func)
             _FX_RATE_CACHE[cache_key] = rate
             return rate
        raise e
    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"Currency conversion error ({from_curr}->{to_curr}): {repr(e)}")
        raise e

async def get_latest_rate(from_curr: str, to_curr: str, report_func=None) -> float:
    cache_key = (from_curr.upper(), to_curr.upper(), "latest")
    if cache_key in _FX_RATE_CACHE:
        return _FX_RATE_CACHE[cache_key]

    url = f"https://api.frankfurter.dev/v1/latest?base={from_curr}&symbols={to_curr}"
    response = await _fetch_with_retry(url, report_func=report_func)
    data = response.json()
    rate = data["rates"][to_curr]
    _FX_RATE_CACHE[cache_key] = rate
    return rate


async def get_annual_average_rate(
    from_curr: str, to_curr: str, year: int, report_func=None
) -> Dict[str, Any]:
    """
    Fetch the average annual exchange rate from Frankfurter for a calendar year.
    Completed past years use the full-year range (cached indefinitely in memory);
    the current year uses YTD rates (cached for 6 hours).
    """
    from_c = from_curr.upper()
    to_c = to_curr.upper()
    current_year = datetime.now().year

    if from_c == to_c:
        return {
            "rate": 1.0,
            "start_date": f"{year}-01-01",
            "end_date": f"{year}-12-31",
            "days_count": 0,
            "year": year,
            "source": "identity",
            "is_fallback": False,
        }

    cache_key = (from_c, to_c, int(year))
    if year < current_year and cache_key in _HISTORICAL_ANNUAL_FX_CACHE:
        return dict(_HISTORICAL_ANNUAL_FX_CACHE[cache_key])
    if year >= current_year and cache_key in _ANNUAL_FX_CACHE:
        return dict(_ANNUAL_FX_CACHE[cache_key])

    if year > current_year:
        rate = await get_latest_rate(from_c, to_c, report_func=report_func)
        result = {
            "rate": round(float(rate), 6),
            "start_date": None,
            "end_date": None,
            "days_count": 1,
            "year": year,
            "source": "frankfurter_latest",
            "is_fallback": True,
        }
        _ANNUAL_FX_CACHE[cache_key] = dict(result)
        return result

    if year < current_year:
        url = f"https://api.frankfurter.dev/v1/{year}-01-01..{year}-12-31?base={from_c}&symbols={to_c}"
    else:
        url = f"https://api.frankfurter.dev/v1/{year}-01-01..?base={from_c}&symbols={to_c}"

    try:
        response = await _fetch_with_retry(url, report_func=report_func)
        data = response.json()
        rates_map = data.get("rates") or {}
        entries = sorted(
            (date_str, float(vals[to_c]))
            for date_str, vals in rates_map.items()
            if isinstance(vals, dict) and to_c in vals and vals[to_c] is not None
        )
        if entries:
            avg_rate = sum(r for _, r in entries) / len(entries)
            result = {
                "rate": round(avg_rate, 6),
                "start_date": entries[0][0],
                "end_date": entries[-1][0],
                "days_count": len(entries),
                "year": year,
                "source": "frankfurter_annual_avg",
                "is_fallback": False,
            }
            if year < current_year:
                _HISTORICAL_ANNUAL_FX_CACHE[cache_key] = dict(result)
            else:
                _ANNUAL_FX_CACHE[cache_key] = dict(result)
            return result
    except Exception as e:
        print(f"Frankfurter annual average error ({from_c}->{to_c}, {year}): {repr(e)}")

    rate = await get_latest_rate(from_c, to_c, report_func=report_func)
    result = {
        "rate": round(float(rate), 6),
        "start_date": None,
        "end_date": None,
        "days_count": 1,
        "year": year,
        "source": "frankfurter_latest",
        "is_fallback": True,
    }
    _ANNUAL_FX_CACHE[cache_key] = dict(result)
    return result

