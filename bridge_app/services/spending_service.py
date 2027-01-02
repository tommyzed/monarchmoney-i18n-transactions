import asyncio
import logging
import math
import re
import time
from datetime import datetime, timezone
from typing import Optional, Dict, Any, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from ..database import AsyncSessionLocal
from ..models import Credentials, SpendingReport
from .monarch import get_monarch_client, get_latest_credentials
from .net_worth_service import format_utc_iso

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

DE_CAPITAL_GAINS_CATEGORY_ID = "207418185825534724"  # Capital Gains
DE_DIVIDENDS_CATEGORY_ID = "169645499485667936"  # Dividends

DE_TAXABLE_INCOME_CATEGORY_IDS = {
    DE_CAPITAL_GAINS_CATEGORY_ID,
    DE_DIVIDENDS_CATEGORY_ID,
}

DE_UNEMPLOYMENT_INCOME_CATEGORY_ID = "253898038362653356"
DE_UNEMPLOYMENT_INCOME_CATEGORIES = {"unemployment income", "unemployment"}
DE_ARBEITNEHMER_PAUSCHBETRAG_EUR = 1230.0

DE_EMPLOYMENT_ACCOUNT_IDS = {
    "246277269637972505",  # N26
}
DE_EMPLOYMENT_CATEGORIES = {
    "paychecks",
    "paycheck",
    "bonus",
    "bonuses",
}
DE_2026_LOHNSTEUER_WITHHELD_EUR = 358.00
DE_LOHNSTEUER_WITHHELD_EUR_BY_YEAR: Dict[int, float] = {
    2026: DE_2026_LOHNSTEUER_WITHHELD_EUR,
}

DE_EQUITY_FUND_TICKERS = {
    "VTSAX", "VEXAX", "VIGAX", "VFIAX", "VWUAX", "VFFSX", "VONG",
    "IVV", "RSP", "PKW", "RFG", "XNTK", "SOXQ", "FM",
    "VTI", "VOO", "SPY", "QQQ", "VXUS", "VT", "VEA", "VWO",
    "SCHB", "SCHD", "SCHG", "SCHX", "ITOT", "IJH", "IJR", "IWM", "IWF",
    "VUG", "VTV", "VO", "VB", "VGT", "XLK", "XLF", "XLV", "XLE", "XLI",
    "XLP", "XLY", "XLU", "XLB", "XLC", "DIA", "MDY",
}
DE_BOND_FUND_TICKERS = {
    "SGOV", "PRHYX", "MWHYX", "VMFXX", "CMF",
    "BND", "BNDX", "AGG", "TLT", "IEF", "SHY", "BIL", "USFR", "TFLO",
    "LQD", "HYG", "JNK", "VCIT", "VCSH", "VGSH", "VGIT", "VGLT",
    "MUB", "VTEB", "VBTLX", "VWIUX", "VWEHX",
    "SPAXX", "SWVXX", "FDRXX", "FZDXX", "VMRXX", "VUSXX",
    "GLD", "IAU", "SLV",
}
DE_SINGLE_STOCK_TICKERS = {
    "GOOG", "GOOGL", "AAPL", "ORCL", "MRVL", "ASML", "NVDA", "DOCS",
    "RDDT", "PLTR", "ANT", "MSFT", "AMZN", "META", "TSLA", "AMD",
    "AVGO", "CRM", "NFLX", "BRK.B",
}

_DE_NON_TICKER_WORDS = {
    "REC", "PAY", "RATE", "QTY", "ETF", "INC", "CL", "STCG", "LTCG",
    "USD", "EUR", "SELL", "BUY", "OF", "THE", "AND", "FOR", "DIV",
    "CORP", "CO", "CLASS", "FUND", "IDX", "ADM", "CAP", "GR", "PURE",
    "HIGH", "YLD", "CORE", "NYSE", "PHLX", "SPDR", "TRUST",
}

_DE_BOND_NAME_KEYWORDS = (
    "bond", "treasury", "high yield", "high yld", "fixed income",
    "municipal", "muni", "money market", "0-3 month", "short-term",
    "govt", "government", "tips", "gold", "commodity", "reit", "real estate",
)

_DE_GRANULAR_BREAKDOWN_KEYS = {
    "equity_fund_dividends",
    "bond_fund_dividends",
    "stock_dividends",
    "equity_fund_capital_gains",
    "bond_fund_capital_gains",
    "stock_capital_gains",
}

FORM_1116_QD_15_RATE_DIFF = 0.4054
FORM_1116_QD_20_RATE_DIFF = 0.5405

EXPENSE_OFFSET_CATEGORY_IDS = {
    "261971193764397207",
}

CC_ANNUAL_FEE_CATEGORY_ID = "261986342131876249"
CC_BENEFIT_TAG_ID = "237332030317543485"
CC_ANNUAL_FEE_CATEGORY_IDS = {CC_ANNUAL_FEE_CATEGORY_ID}
CC_BENEFIT_TAG_IDS = {CC_BENEFIT_TAG_ID}

DE_TAX_ESTIMATE_MIN_YEAR = 2026
DE_EQUITY_ETF_TEILFREISTELLUNG_RATE = 0.30
DE_SPARER_PAUSCHBETRAG_SINGLE_EUR = 1000.0
DE_ABGELTUNG_RATE = 0.25
DE_SOLI_RATE = 0.055
DE_SOLI_MILDERUNG_RATE = 0.119
DE_US_TREATY_WITHHOLDING_RATE = 0.15

_DE_EST_TARIFFS: Dict[int, Dict[str, float]] = {
    2026: {
        "grundfreibetrag": 12348.0,
        "z2_max": 17799.0,
        "z2_a": 914.51,
        "z2_b": 1400.0,
        "z3_max": 69878.0,
        "z3_a": 173.10,
        "z3_b": 2397.0,
        "z3_c": 1034.87,
        "z4_max": 277825.0,
        "z4_rate": 0.42,
        "z4_sub": 11135.63,
        "z5_rate": 0.45,
        "z5_sub": 19470.38,
        "soli_freigrenze": 20350.0,
    },
}

DE_GKV_WERBUNGSKOSTEN_EUR = 51.0
DE_GKV_2026_ALREADY_PAID_EUR = 2460.25
DE_GKV_2026_SV_DAYS = 236  # 7 full months Jun-Dec (210) + May 6-31 (26 calendar days) per § 1 BVV

_DE_GKV_CONFIGS: Dict[int, Dict[str, Any]] = {
    2026: {
        "insurer": "Techniker Krankenkasse (TK)",
        "kv_reduced_rate": 0.14,
        "kv_zusatz_rate": 0.0269,
        "pv_rate": 0.042,  # Childless 23+ (kinderlos: 3.60% + 0.60%)
        "monthly_floor_eur": 1318.33,
        "monthly_cap_eur": 5812.50,
    },
}

US_TAX_ESTIMATE_MIN_YEAR = 2026
US_QUALIFIED_DIVIDEND_RATIO = 0.85  # 85% qualified / 15% non-qualified (per 2025 return)
US_STCG_RATIO = 1.0  # 100% short-term capital gains (amendable)
US_NIIT_RATE = 0.038
US_NIIT_THRESHOLD_SINGLE_USD = 200000.0
US_CAPITAL_LOSS_DEDUCTION_CAP_USD = 3000.0  # IRC § 1211(b), Single
DE_US_COUPLED_MAX_ITERATIONS = 10
DE_US_COUPLED_CONVERGENCE_TOL = 0.005

_US_TAX_PARAMS: Dict[int, Dict[str, Any]] = {
    2026: {
        "standard_deduction": 16100.0,
        "ordinary_brackets": [
            (12400.0, 0.10),
            (50400.0, 0.12),
            (105700.0, 0.22),
            (201775.0, 0.24),
            (256225.0, 0.32),
            (640600.0, 0.35),
            (float("inf"), 0.37),
        ],
        "preferential_brackets": [
            (49450.0, 0.00),
            (545500.0, 0.15),
            (float("inf"), 0.20),
        ],
        "niit_threshold": US_NIIT_THRESHOLD_SINGLE_USD,
    },
}

_US_STATE_TAX_PARAMS: Dict[int, Dict[str, Any]] = {
    2026: {
        "none": {
            "label": "No State Income Tax (TX / FL / WA / NV)",
            "standard_deduction": 0.0,
            "personal_credit": 0.0,
            "brackets": [],
        },
        "ca": {
            "label": "California (CA)",
            "standard_deduction": 5706.0,
            "personal_credit": 153.0,
            "brackets": [
                (11079.0, 0.01),
                (26264.0, 0.02),
                (41452.0, 0.04),
                (57542.0, 0.06),
                (72724.0, 0.08),
                (371479.0, 0.093),
                (445771.0, 0.103),
                (742953.0, 0.113),
                (1000000.0, 0.123),
                (float("inf"), 0.133),
            ],
        },
        "ny": {
            "label": "New York (NY)",
            "standard_deduction": 8000.0,
            "personal_credit": 0.0,
            "brackets": [
                (8500.0, 0.04),
                (11700.0, 0.045),
                (13900.0, 0.0525),
                (80650.0, 0.055),
                (215400.0, 0.06),
                (1077550.0, 0.0685),
                (5000000.0, 0.0965),
                (25000000.0, 0.103),
                (float("inf"), 0.109),
            ],
        },
    },
}


def calculate_us_state_tax(
    *,
    gross_income_usd: float,
    total_taxable_income_usd: float,
    year: int,
    state_code: str = "none",
    custom_state_rate_pct: float = 0.0,
) -> Dict[str, Any]:
    """
    Estimate US state income tax for a single filer. Preset states (CA/NY) use
    year-versioned progressive brackets (falling back to the latest configured
    year for 2027+). Taxes qualified dividends & LTCG as ordinary income.
    """
    code = str(state_code or "none").strip().lower()
    if code not in ("none", "ca", "ny", "custom"):
        raise ValueError(f"Unsupported state_code: {state_code}")

    tariff_year = (
        year if year in _US_STATE_TAX_PARAMS else max(_US_STATE_TAX_PARAMS.keys())
    )
    gross = max(0.0, float(gross_income_usd or 0.0))

    if code == "none":
        cfg = _US_STATE_TAX_PARAMS[tariff_year]["none"]
        taxable_usd = 0.0
        state_tax_usd = 0.0
        label = cfg["label"]
    elif code == "custom":
        rate_pct = float(custom_state_rate_pct)
        if rate_pct < 0.0 or rate_pct > 25.0:
            raise ValueError("custom_state_rate_pct must be between 0 and 25")
        taxable_usd = _round_currency(max(0.0, float(total_taxable_income_usd or 0.0)))
        state_tax_usd = _round_currency(taxable_usd * (rate_pct / 100.0))
        label = f"Custom State ({rate_pct:.2f}%)"
    else:
        cfg = _US_STATE_TAX_PARAMS[tariff_year][code]
        taxable_usd = _round_currency(max(0.0, gross - float(cfg["standard_deduction"])))
        raw_tax = _calculate_progressive_tax_usd(taxable_usd, cfg["brackets"])
        state_tax_usd = _round_currency(max(0.0, raw_tax - float(cfg["personal_credit"])))
        label = cfg["label"]

    eff_rate_pct = round((state_tax_usd / gross) * 100.0, 2) if gross > 0 else 0.0
    return {
        "state_code": code,
        "state_label": label,
        "state_tariff_year": tariff_year,
        "taxable_income_usd": taxable_usd,
        "state_tax_usd": state_tax_usd,
        "effective_rate_pct": eff_rate_pct,
    }


def _round_currency(val: float) -> float:
    """Round currency value to 2 decimals and normalize near-zero to avoid -0.0."""
    return 0.0 if abs(val) < 0.005 else round(val, 2)


def _parse_original_eur_from_notes(
    notes: Optional[str],
) -> Tuple[Optional[float], Optional[float]]:
    """Extract (original_eur, usd_per_eur_rate) from Monarch FX notes if present."""
    if not notes:
        return (None, None)
    eur_match = re.search(
        r"Original\s+Price:\s*EUR\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
        str(notes),
        re.IGNORECASE,
    )
    fx_match = re.search(
        r"Exchange\s+Rate:\s*([0-9]+(?:\.[0-9]+)?)\s*USD/EUR",
        str(notes),
        re.IGNORECASE,
    )
    eur_val: Optional[float] = None
    fx_val: Optional[float] = None
    if eur_match:
        try:
            eur_val = float(eur_match.group(1).replace(",", ""))
        except ValueError:
            eur_val = None
    if fx_match:
        try:
            parsed_fx = float(fx_match.group(1))
            if parsed_fx > 0:
                fx_val = parsed_fx
        except ValueError:
            fx_val = None
    return (eur_val, fx_val)


def classify_holding_security(
    ticker: Optional[str],
    name: Optional[str] = None,
    sec_type: Optional[str] = None,
    type_display: Optional[str] = None,
) -> Optional[str]:
    """Classify a holding into 'equity_fund', 'bond_fund', or 'stock' for DE TFS rules."""
    t_norm = str(ticker or "").strip().upper()
    if t_norm in DE_BOND_FUND_TICKERS:
        return "bond_fund"
    if t_norm in DE_EQUITY_FUND_TICKERS:
        return "equity_fund"
    if t_norm in DE_SINGLE_STOCK_TICKERS:
        return "stock"

    s_type = str(sec_type or "").strip().lower()
    t_disp = str(type_display or "").strip().lower()
    n_low = str(name or "").strip().lower()

    if s_type in ("equity", "stock") or "stock" in t_disp:
        return "stock"
    if s_type in ("cash", "fixed_income", "bond") or any(
        kw in n_low for kw in _DE_BOND_NAME_KEYWORDS
    ):
        return "bond_fund"
    if s_type in ("etf", "mutual_fund") or "etf" in t_disp or "mutual fund" in t_disp:
        return "equity_fund"
    return None


def classify_de_investment_transaction(
    tx: Dict[str, Any],
    account: Optional[Dict[str, Any]] = None,
    dynamic_ticker_map: Optional[Dict[str, str]] = None,
) -> str:
    """
    Classify a DE taxable investment transaction into 'equity_fund' (30% TFS),
    'bond_fund' (0% TFS, general loss pot), or 'stock' (0% TFS, Aktienverlusttopf).
    Static curated ticker registries take precedence over dynamic holdings data.
    """
    ticker_lookup: Dict[str, str] = {}
    if dynamic_ticker_map:
        for k, v in dynamic_ticker_map.items():
            if k and v in ("equity_fund", "bond_fund", "stock"):
                ticker_lookup[str(k).strip().upper()] = v
    for t in DE_BOND_FUND_TICKERS:
        ticker_lookup[t] = "bond_fund"
    for t in DE_EQUITY_FUND_TICKERS:
        ticker_lookup[t] = "equity_fund"
    for t in DE_SINGLE_STOCK_TICKERS:
        ticker_lookup[t] = "stock"

    merchant_name = str(((tx.get("merchant") or {}).get("name")) or "")
    plaid_name = str(tx.get("plaidName") or "")
    notes = str(tx.get("notes") or "")
    combined_raw = " ".join(p for p in (merchant_name, plaid_name, notes) if p)

    # 1. Exact uppercase ticker token match
    for token in re.findall(r"\b[A-Z]{2,6}(?:\.[A-Z])?\b", combined_raw):
        if token in _DE_NON_TICKER_WORDS:
            continue
        matched = ticker_lookup.get(token)
        if matched:
            return matched

    # 2. Keyword match on transaction text
    combined_low = combined_raw.lower()
    if any(
        kw in combined_low
        for kw in (
            "high yld",
            "high yield",
            "treasury",
            "bond fund",
            "municipal",
            "money market",
        )
    ):
        return "bond_fund"
    if any(kw in combined_low for kw in ("etf", "index fund", "s&p 500", "midcap")):
        return "equity_fund"
    if any(
        kw in combined_low
        for kw in ("sell stock", "stock sales", "stock sale", "alphabet", "apple inc", "oracle")
    ):
        return "stock"

    # 3. Account-name fallback (default to equity_fund for generic brokerage accounts)
    acc = account or (tx.get("account") or {})
    acc_name = str(acc.get("displayName") or acc.get("name") or "").strip().lower()
    if any(kw in acc_name for kw in ("gsu", "espp", "stock")):
        return "stock"
    if "bond" in acc_name:
        return "bond_fund"
    return "equity_fund"


def _resolve_de_income_components(
    de_taxable_income_usd: Optional[float],
    de_breakdown: Optional[Dict[str, Any]] = None,
    de_progression_income_usd: Optional[float] = None,
) -> Optional[Dict[str, float]]:
    """
    Normalize scalar, legacy 2-key, or granular 6-key German income breakdowns
    into canonical USD components plus optional ALG I progression income.
    """
    has_breakdown = isinstance(de_breakdown, dict)
    if de_taxable_income_usd is None and not has_breakdown:
        return None

    if has_breakdown and (_DE_GRANULAR_BREAKDOWN_KEYS & set(de_breakdown.keys())):
        eq_div = max(0.0, float(de_breakdown.get("equity_fund_dividends", 0.0) or 0.0))
        bd_div = max(0.0, float(de_breakdown.get("bond_fund_dividends", 0.0) or 0.0))
        st_div = max(0.0, float(de_breakdown.get("stock_dividends", 0.0) or 0.0))
        eq_cg = max(0.0, float(de_breakdown.get("equity_fund_capital_gains", 0.0) or 0.0))
        bd_cg = max(0.0, float(de_breakdown.get("bond_fund_capital_gains", 0.0) or 0.0))
        st_cg = max(0.0, float(de_breakdown.get("stock_capital_gains", 0.0) or 0.0))
    elif has_breakdown:
        eq_div = max(0.0, float(de_breakdown.get("dividends", 0.0) or 0.0))
        eq_cg = max(0.0, float(de_breakdown.get("capital_gains", 0.0) or 0.0))
        bd_div = 0.0
        st_div = 0.0
        bd_cg = 0.0
        st_cg = 0.0
    else:
        eq_div = max(0.0, float(de_taxable_income_usd or 0.0))
        eq_cg = 0.0
        bd_div = 0.0
        st_div = 0.0
        bd_cg = 0.0
        st_cg = 0.0

    if de_progression_income_usd is not None:
        prog_usd = max(0.0, float(de_progression_income_usd))
    elif has_breakdown and "progression_income_usd" in de_breakdown:
        prog_usd = max(0.0, float(de_breakdown.get("progression_income_usd") or 0.0))
    else:
        prog_usd = 0.0

    wages_bonus_usd = (
        max(0.0, float(de_breakdown.get("wages_bonus", 0.0) or 0.0))
        if has_breakdown
        else 0.0
    )
    wages_bonus_gross_eur = (
        max(0.0, float(de_breakdown.get("wages_bonus_gross_eur", 0.0) or 0.0))
        if has_breakdown
        else 0.0
    )
    lohnsteuer_withheld_eur = (
        max(0.0, float(de_breakdown.get("lohnsteuer_withheld_eur", 0.0) or 0.0))
        if has_breakdown
        else 0.0
    )

    etf_gross_usd = eq_div + eq_cg
    zero_tfs_gross_usd = bd_div + st_div + bd_cg + st_cg
    total_dividends_usd = eq_div + bd_div + st_div
    total_capital_gains_usd = eq_cg + bd_cg + st_cg
    gross_usd = etf_gross_usd + zero_tfs_gross_usd

    return {
        "equity_fund_dividends": eq_div,
        "bond_fund_dividends": bd_div,
        "stock_dividends": st_div,
        "equity_fund_capital_gains": eq_cg,
        "bond_fund_capital_gains": bd_cg,
        "stock_capital_gains": st_cg,
        "etf_gross_usd": etf_gross_usd,
        "zero_tfs_gross_usd": zero_tfs_gross_usd,
        "total_dividends_usd": total_dividends_usd,
        "total_capital_gains_usd": total_capital_gains_usd,
        "gross_usd": gross_usd,
        "progression_usd": prog_usd,
        "wages_bonus_usd": wages_bonus_usd,
        "wages_bonus_gross_eur": wages_bonus_gross_eur,
        "lohnsteuer_withheld_eur": lohnsteuer_withheld_eur,
    }


def _compute_de_wages_and_progression_eur(
    wages_usd: float,
    wages_gross_eur_override: float,
    progression_usd: float,
    usd_to_eur_rate: float,
) -> Dict[str, float]:
    """
    Convert German § 19 employment income and § 32b ALG I progression income to EUR
    and apply the single €1,230 Arbeitnehmer-Pauschbetrag (§ 9a Satz 1 Nr. 1a EStG)
    to wages first, then only the unused remainder to ALG I (§ 32b Abs. 2 Nr. 1 EStG)
    so it is never double-counted.
    """
    if wages_gross_eur_override > 0.0:
        wages_gross_eur = _round_currency(wages_gross_eur_override)
    else:
        wages_gross_eur = _round_currency(max(0.0, float(wages_usd)) * usd_to_eur_rate)

    if wages_gross_eur > 0.0:
        wages_pauschbetrag_eur = _round_currency(
            min(wages_gross_eur, DE_ARBEITNEHMER_PAUSCHBETRAG_EUR)
        )
    else:
        wages_pauschbetrag_eur = 0.0
    wages_taxable_eur = _round_currency(max(0.0, wages_gross_eur - wages_pauschbetrag_eur))
    rem_an_pb_eur = _round_currency(
        max(0.0, DE_ARBEITNEHMER_PAUSCHBETRAG_EUR - wages_pauschbetrag_eur)
    )

    prog_gross_eur = _round_currency(max(0.0, float(progression_usd)) * usd_to_eur_rate)
    if prog_gross_eur > 0.0:
        prog_pb_eur = _round_currency(min(prog_gross_eur, rem_an_pb_eur))
    else:
        prog_pb_eur = 0.0
    prog_net_eur = _round_currency(max(0.0, prog_gross_eur - prog_pb_eur))

    return {
        "wages_gross_eur": wages_gross_eur,
        "wages_pauschbetrag_eur": wages_pauschbetrag_eur,
        "wages_taxable_eur": wages_taxable_eur,
        "progression_gross_eur": prog_gross_eur,
        "progression_pauschbetrag_eur": prog_pb_eur,
        "progression_net_eur": prog_net_eur,
    }


def _compute_de_progression_eur(
    progression_usd: float, usd_to_eur_rate: float
) -> Tuple[float, float, float]:
    """
    Convert German Unemployment Income (ALG I) to EUR and subtract unused
    Arbeitnehmer-Pauschbetrag (€1,230) per § 32b Abs. 2 Satz 1 Nr. 1 EStG.
    Returns (gross_eur, pauschbetrag_eur, net_eur).
    """
    res = _compute_de_wages_and_progression_eur(
        0.0, 0.0, progression_usd, usd_to_eur_rate
    )
    return (
        res["progression_gross_eur"],
        res["progression_pauschbetrag_eur"],
        res["progression_net_eur"],
    )


def _compute_est_32a_from_floored(x: int, t: Dict[str, float]) -> float:
    """Apply statutory § 32a EStG formula to an integer-floored taxable income."""
    if x <= t["grundfreibetrag"]:
        return 0.0
    if x <= t["z2_max"]:
        y = (x - t["grundfreibetrag"]) / 10000.0
        return float(math.floor((t["z2_a"] * y + t["z2_b"]) * y))
    if x <= t["z3_max"]:
        z = (x - t["z2_max"]) / 10000.0
        return float(math.floor((t["z3_a"] * z + t["z3_b"]) * z + t["z3_c"]))
    if x <= t["z4_max"]:
        return float(math.floor(t["z4_rate"] * x - t["z4_sub"]))
    return float(math.floor(t["z5_rate"] * x - t["z5_sub"]))


def calculate_de_soli(est_eur: float, soli_freigrenze: Optional[float]) -> float:
    """Compute German Solidaritätszuschlag (5.5%), applying Freigrenze and 11.9% Milderungszone when set."""
    if est_eur <= 0:
        return 0.0
    if soli_freigrenze is None:
        return _round_currency(est_eur * DE_SOLI_RATE)
    if est_eur <= soli_freigrenze:
        return 0.0
    return _round_currency(
        min(est_eur * DE_SOLI_RATE, (est_eur - soli_freigrenze) * DE_SOLI_MILDERUNG_RATE)
    )


def calculate_de_income_tax_32a(
    taxable_eur: float,
    year: int = 2026,
    progression_net_eur: float = 0.0,
) -> Dict[str, Any]:
    """
    Compute statutory German Einkommensteuer (§ 32a EStG Grundtarif, single) and Soli,
    with optional § 32b EStG Progressionsvorbehalt (special tax rate truncated after
    4 decimal places per H 32b EStH).
    """
    tariff_year = year if year in _DE_EST_TARIFFS else max(_DE_EST_TARIFFS.keys())
    t = _DE_EST_TARIFFS[tariff_year]
    taxable_clean = max(0.0, float(taxable_eur))
    x = math.floor(taxable_clean)
    prog_net = max(0.0, float(progression_net_eur or 0.0))

    if prog_net <= 0.0:
        est = _compute_est_32a_from_floored(x, t)
        rate_income_floored = x
        special_rate_pct: Optional[float] = None
    else:
        rate_income_floored = math.floor(max(0.0, taxable_clean + prog_net))
        if x <= 0 or rate_income_floored <= 0:
            est = 0.0
            special_rate_pct = 0.0
        else:
            fict_est = _compute_est_32a_from_floored(rate_income_floored, t)
            # H 32b EStH: truncate (do not round) percentage after 4 decimal places
            rate_pct_x10000 = int(
                math.floor((fict_est * 1_000_000.0) / rate_income_floored + 1e-9)
            )
            special_rate_pct = rate_pct_x10000 / 10000.0
            est = float(math.floor((x * rate_pct_x10000) / 1_000_000.0 + 1e-9))

    soli = calculate_de_soli(est, t["soli_freigrenze"])
    return {
        "tariff_year": tariff_year,
        "taxable_eur_floored": x,
        "est_eur": _round_currency(est),
        "soli_eur": soli,
        "total_eur": _round_currency(est + soli),
        "grundfreibetrag_eur": float(t["grundfreibetrag"]),
        "soli_freigrenze_eur": float(t["soli_freigrenze"]),
        "progression_net_eur": _round_currency(prog_net),
        "rate_income_eur_floored": rate_income_floored,
        "special_rate_pct": special_rate_pct,
    }


def calculate_de_dividend_tax(
    de_taxable_income_usd: Optional[float],
    year: int,
    usd_to_eur_rate: float,
    fx_meta: Optional[Dict[str, Any]] = None,
    gkv_sonderausgaben_eur: float = 0.0,
    us_credit_max_eur_override: Optional[float] = None,
    de_dividends_share: float = 1.0,
    us_credit_source: str = "treaty_cap_15pct",
    us_actual_div_tax_usd: Optional[float] = None,
    us_actual_div_effective_rate: Optional[float] = None,
    de_breakdown: Optional[Dict[str, Any]] = None,
    de_progression_income_usd: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """
    Estimate German investment tax liability for years >= 2026 with asset-level
    Teilfreistellung (30% equity ETFs / equity mutual funds, 0% single stocks &
    bond/money-market funds), €1,000 Sparer-Pauschbetrag, optional paid GKV
    Sonderausgaben (§ 10 Abs. 1 Nr. 3 EStG), optional § 32b Progressionsvorbehalt
    (ALG I), post-credit Günstigerprüfung (§ 32d Abs. 6 EStG), and 15% US treaty
    credit (or coupled actual US dividend tax credit capped at DE ESt on dividends).
    """
    if year < DE_TAX_ESTIMATE_MIN_YEAR:
        return None
    comp = _resolve_de_income_components(
        de_taxable_income_usd,
        de_breakdown=de_breakdown,
        de_progression_income_usd=de_progression_income_usd,
    )
    if comp is None:
        return None
    if usd_to_eur_rate <= 0:
        raise ValueError("usd_to_eur_rate must be positive")

    etf_gross_usd = comp["etf_gross_usd"]
    zero_tfs_gross_usd = comp["zero_tfs_gross_usd"]
    investment_gross_usd = comp["gross_usd"]

    etf_gross_eur = _round_currency(etf_gross_usd * usd_to_eur_rate)
    tfs_exempt_eur = _round_currency(
        etf_gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE
    )
    etf_after_tfs_eur = _round_currency(etf_gross_eur - tfs_exempt_eur)
    zero_tfs_eur = _round_currency(zero_tfs_gross_usd * usd_to_eur_rate)
    investment_gross_eur = _round_currency(etf_gross_eur + zero_tfs_eur)
    after_tfs_eur = _round_currency(etf_after_tfs_eur + zero_tfs_eur)
    effective_tfs_rate = (
        round(tfs_exempt_eur / investment_gross_eur, 6)
        if investment_gross_eur > 0
        else DE_EQUITY_ETF_TEILFREISTELLUNG_RATE
    )

    wp = _compute_de_wages_and_progression_eur(
        comp["wages_bonus_usd"],
        comp["wages_bonus_gross_eur"],
        comp["progression_usd"],
        usd_to_eur_rate,
    )
    wages_gross_eur = wp["wages_gross_eur"]
    wages_pauschbetrag_eur = wp["wages_pauschbetrag_eur"]
    wages_taxable_eur = wp["wages_taxable_eur"]
    progression_gross_eur = wp["progression_gross_eur"]
    progression_pauschbetrag_eur = wp["progression_pauschbetrag_eur"]
    progression_net_eur = wp["progression_net_eur"]

    wages_gross_usd = _round_currency(
        comp["wages_bonus_usd"]
        if comp["wages_bonus_usd"] > 0.0
        else (wages_gross_eur / usd_to_eur_rate if wages_gross_eur > 0.0 else 0.0)
    )
    gross_usd = _round_currency(investment_gross_usd + wages_gross_usd)
    gross_eur = _round_currency(investment_gross_eur + wages_gross_eur)

    spb_eur = DE_SPARER_PAUSCHBETRAG_SINGLE_EUR
    taxable_base_eur = _round_currency(max(0.0, after_tfs_eur - spb_eur))
    gkv_ded = _round_currency(max(0.0, float(gkv_sonderausgaben_eur or 0.0)))
    prog_taxable_base_eur = _round_currency(
        max(0.0, taxable_base_eur + wages_taxable_eur - gkv_ded)
    )

    # Option A: Abgeltungsteuer (25% + 5.5% Soli on capital) + progressive § 32a on wages
    abg_cap_est = _round_currency(taxable_base_eur * DE_ABGELTUNG_RATE)
    abg_cap_soli = calculate_de_soli(abg_cap_est, None)
    abg_wages_zve_eur = _round_currency(max(0.0, wages_taxable_eur - gkv_ded))
    abg_wages_prog = (
        calculate_de_income_tax_32a(
            abg_wages_zve_eur,
            year=year,
            progression_net_eur=progression_net_eur,
        )
        if wages_taxable_eur > 0.0
        else {"est_eur": 0.0, "soli_eur": 0.0, "total_eur": 0.0}
    )
    abg_est = _round_currency(abg_cap_est + abg_wages_prog["est_eur"])
    abg_soli = _round_currency(abg_cap_soli + abg_wages_prog["soli_eur"])
    abg_total = _round_currency(abg_est + abg_soli)

    # Option B: Günstigerprüfung (§ 32a EStG pooled capital + wages) with GKV Sonderausgaben & § 32b
    prog = calculate_de_income_tax_32a(
        prog_taxable_base_eur,
        year=year,
        progression_net_eur=progression_net_eur,
    )
    prog_est = prog["est_eur"]
    prog_soli = prog["soli_eur"]
    prog_total = prog["total_eur"]
    total_de_base_eur = taxable_base_eur + wages_taxable_eur
    cap_share_of_pooled = (
        (taxable_base_eur / total_de_base_eur) if total_de_base_eur > 0.0 else 0.0
    )
    wages_share_of_pooled = (
        (wages_taxable_eur / total_de_base_eur) if total_de_base_eur > 0.0 else 0.0
    )

    # Effective taxable dividend ratio after asset-level TFS (§ 20 InvStG / § 34c EStG)
    etf_div_eur = _round_currency(comp["equity_fund_dividends"] * usd_to_eur_rate)
    etf_div_after_tfs_eur = _round_currency(
        etf_div_eur - _round_currency(etf_div_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    )
    zero_tfs_div_eur = _round_currency(
        (comp["stock_dividends"] + comp["bond_fund_dividends"]) * usd_to_eur_rate
    )
    div_gross_eur = _round_currency(etf_div_eur + zero_tfs_div_eur)
    div_after_tfs_eur = _round_currency(etf_div_after_tfs_eur + zero_tfs_div_eur)
    div_taxable_ratio = (
        (div_after_tfs_eur / div_gross_eur)
        if div_gross_eur > 0
        else (1.0 - DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    )
    div_share = min(1.0, max(0.0, float(de_dividends_share)))
    us_credit_rate = round(DE_US_TREATY_WITHHOLDING_RATE * div_taxable_ratio, 4)
    if us_credit_max_eur_override is None:
        us_credit_max_eur = _round_currency(div_gross_eur * us_credit_rate)
        abg_est_cap = abg_cap_est
        prog_est_cap = _round_currency(prog_est * cap_share_of_pooled)
    else:
        us_credit_max_eur = _round_currency(max(0.0, float(us_credit_max_eur_override)))
        # Per § 34c Abs. 1 Satz 2 EStG, US dividend credit only offsets DE ESt on dividends
        abg_est_cap = _round_currency(abg_cap_est * div_share)
        prog_est_cap = _round_currency(prog_est * cap_share_of_pooled * div_share)

    abg_credit_applied = _round_currency(min(us_credit_max_eur, abg_est_cap))
    abg_net_cap_est = _round_currency(max(0.0, abg_cap_est - abg_credit_applied))
    abg_net_cap_soli = calculate_de_soli(abg_net_cap_est, None)
    abg_net_est = _round_currency(abg_net_cap_est + abg_wages_prog["est_eur"])
    abg_net_soli = _round_currency(abg_net_cap_soli + abg_wages_prog["soli_eur"])
    abg_net_total = _round_currency(abg_net_est + abg_net_soli)

    prog_credit_applied = _round_currency(min(us_credit_max_eur, prog_est_cap))
    prog_net_est = _round_currency(max(0.0, prog_est - prog_credit_applied))
    prog_net_soli = calculate_de_soli(prog_net_est, prog["soli_freigrenze_eur"])
    prog_net_total = _round_currency(prog_net_est + prog_net_soli)

    # § 32d Abs. 6 EStG Günstigerprüfung compares post-credit net tax + Soli
    if taxable_base_eur <= 0.0 and wages_taxable_eur <= 0.0:
        applied_method = "tax_free"
        gross_est, gross_soli, gross_total = 0.0, 0.0, 0.0
        net_est, net_soli, net_total = 0.0, 0.0, 0.0
        gross_est_on_capital_eur = 0.0
        net_est_on_wages_eur, net_soli_on_wages_eur = 0.0, 0.0
        net_est_on_capital_eur, net_soli_on_capital_eur = 0.0, 0.0
    elif (
        taxable_base_eur <= 0.0
        or prog_net_total < abg_net_total
        or (prog_net_total == abg_net_total and prog_total < abg_total)
    ):
        applied_method = "guenstigerpruefung"
        gross_est, gross_soli, gross_total = prog_est, prog_soli, prog_total
        net_est, net_soli, net_total = prog_net_est, prog_net_soli, prog_net_total
        gross_est_on_capital_eur = _round_currency(prog_est * cap_share_of_pooled)
        net_est_on_wages_eur = _round_currency(
            min(net_est, prog_est * wages_share_of_pooled)
        )
        net_est_on_capital_eur = _round_currency(max(0.0, net_est - net_est_on_wages_eur))
        if net_est > 0.0:
            net_soli_on_wages_eur = _round_currency(
                net_soli * (net_est_on_wages_eur / net_est)
            )
            net_soli_on_capital_eur = _round_currency(
                max(0.0, net_soli - net_soli_on_wages_eur)
            )
        else:
            net_soli_on_wages_eur, net_soli_on_capital_eur = 0.0, 0.0
    else:
        applied_method = "abgeltungsteuer"
        gross_est, gross_soli, gross_total = abg_est, abg_soli, abg_total
        net_est, net_soli, net_total = abg_net_est, abg_net_soli, abg_net_total
        gross_est_on_capital_eur = abg_cap_est
        net_est_on_wages_eur = abg_wages_prog["est_eur"]
        net_soli_on_wages_eur = abg_wages_prog["soli_eur"]
        net_est_on_capital_eur = abg_net_cap_est
        net_soli_on_capital_eur = abg_net_cap_soli

    net_tax_on_wages_eur = _round_currency(net_est_on_wages_eur + net_soli_on_wages_eur)
    net_tax_on_capital_eur = _round_currency(
        net_est_on_capital_eur + net_soli_on_capital_eur
    )

    us_credit_applied_eur = _round_currency(max(0.0, gross_est - net_est))
    gross_tax_usd = _round_currency(gross_total / usd_to_eur_rate)
    net_tax_usd = _round_currency(net_total / usd_to_eur_rate)
    gross_effective_rate = (
        round((gross_total / gross_eur) * 100.0, 2) if gross_eur > 0 else 0.0
    )
    net_effective_rate = (
        round((net_total / gross_eur) * 100.0, 2) if gross_eur > 0 else 0.0
    )
    us_credit_effective_rate_pct = (
        round((us_credit_applied_eur / gross_eur) * 100.0, 2) if gross_eur > 0 else 0.0
    )

    # Lohnsteuer withholding settlement (§ 36 Abs. 2 Nr. 2 EStG)
    lohnsteuer_withheld_eur = _round_currency(comp["lohnsteuer_withheld_eur"])
    lohnsteuer_withheld_usd = _round_currency(lohnsteuer_withheld_eur / usd_to_eur_rate)
    balance_due_eur = _round_currency(net_total - lohnsteuer_withheld_eur)
    remaining_owed_eur = _round_currency(max(0.0, balance_due_eur))
    remaining_owed_usd = _round_currency(remaining_owed_eur / usd_to_eur_rate)
    refund_eur = _round_currency(max(0.0, -balance_due_eur))
    refund_usd = _round_currency(refund_eur / usd_to_eur_rate)

    return {
        "tax_year": year,
        "tariff_year": prog["tariff_year"],
        "filing_status": "single",
        "church_tax": False,
        "gross_usd": _round_currency(gross_usd),
        "gross_eur": gross_eur,
        "investment_gross_usd": _round_currency(investment_gross_usd),
        "investment_gross_eur": investment_gross_eur,
        "wages_gross_usd": wages_gross_usd,
        "wages_gross_eur": wages_gross_eur,
        "wages_pauschbetrag_eur": wages_pauschbetrag_eur,
        "wages_taxable_eur": wages_taxable_eur,
        "etf_gross_usd": _round_currency(etf_gross_usd),
        "etf_gross_eur": etf_gross_eur,
        "zero_tfs_gross_usd": _round_currency(zero_tfs_gross_usd),
        "zero_tfs_eur": zero_tfs_eur,
        "equity_fund_dividends_usd": _round_currency(comp["equity_fund_dividends"]),
        "equity_fund_capital_gains_usd": _round_currency(
            comp["equity_fund_capital_gains"]
        ),
        "bond_fund_dividends_usd": _round_currency(comp["bond_fund_dividends"]),
        "bond_fund_capital_gains_usd": _round_currency(
            comp["bond_fund_capital_gains"]
        ),
        "stock_dividends_usd": _round_currency(comp["stock_dividends"]),
        "stock_capital_gains_usd": _round_currency(comp["stock_capital_gains"]),
        "effective_tfs_rate": effective_tfs_rate,
        "div_taxable_ratio": round(div_taxable_ratio, 6),
        "usd_to_eur_rate": round(float(usd_to_eur_rate), 6),
        "fx_start_date": (fx_meta or {}).get("start_date"),
        "fx_end_date": (fx_meta or {}).get("end_date"),
        "fx_days": (fx_meta or {}).get("days_count"),
        "fx_source": (fx_meta or {}).get("source", "frankfurter_annual_avg"),
        "fx_is_fallback": bool((fx_meta or {}).get("is_fallback", False)),
        "teilfreistellung_rate": DE_EQUITY_ETF_TEILFREISTELLUNG_RATE,
        "teilfreistellung_exempt_eur": tfs_exempt_eur,
        "after_teilfreistellung_eur": after_tfs_eur,
        "sparer_pauschbetrag_eur": spb_eur,
        "taxable_base_eur": taxable_base_eur,
        "gkv_sonderausgaben_eur": gkv_ded,
        "prog_taxable_base_eur": prog_taxable_base_eur,
        "progression_income_usd": _round_currency(comp["progression_usd"]),
        "progression_gross_eur": progression_gross_eur,
        "progression_pauschbetrag_eur": progression_pauschbetrag_eur,
        "progression_net_eur": progression_net_eur,
        "progression_special_rate_pct": prog["special_rate_pct"],
        "progression_rate_income_eur": prog["rate_income_eur_floored"],
        "applied_method": applied_method,
        "abgeltung": {
            "est_eur": abg_est,
            "soli_eur": abg_soli,
            "total_eur": abg_total,
            "wages_est_eur": abg_wages_prog["est_eur"],
            "wages_soli_eur": abg_wages_prog["soli_eur"],
            "us_credit_applied_eur": abg_credit_applied,
            "net_est_eur": abg_net_est,
            "net_soli_eur": abg_net_soli,
            "net_total_eur": abg_net_total,
        },
        "guenstigerpruefung": {
            "taxable_base_eur": prog_taxable_base_eur,
            "est_eur": prog_est,
            "soli_eur": prog_soli,
            "total_eur": prog_total,
            "us_credit_applied_eur": prog_credit_applied,
            "net_est_eur": prog_net_est,
            "net_soli_eur": prog_net_soli,
            "net_total_eur": prog_net_total,
            "grundfreibetrag_eur": prog["grundfreibetrag_eur"],
            "soli_freigrenze_eur": prog["soli_freigrenze_eur"],
            "progression_net_eur": progression_net_eur,
            "rate_income_eur_floored": prog["rate_income_eur_floored"],
            "special_rate_pct": prog["special_rate_pct"],
        },
        "gross_est_eur": gross_est,
        "gross_soli_eur": gross_soli,
        "gross_tax_eur": gross_total,
        "gross_tax_usd": gross_tax_usd,
        "gross_effective_rate": gross_effective_rate,
        "gross_est_on_capital_eur": gross_est_on_capital_eur,
        "net_est_on_wages_eur": net_est_on_wages_eur,
        "net_soli_on_wages_eur": net_soli_on_wages_eur,
        "net_tax_on_wages_eur": net_tax_on_wages_eur,
        "net_est_on_capital_eur": net_est_on_capital_eur,
        "net_soli_on_capital_eur": net_soli_on_capital_eur,
        "net_tax_on_capital_eur": net_tax_on_capital_eur,
        "us_treaty_credit_rate": us_credit_rate,
        "us_treaty_credit_max_eur": us_credit_max_eur,
        "us_treaty_credit_applied_eur": us_credit_applied_eur,
        "us_credit_source": us_credit_source,
        "de_dividends_share": round(div_share, 6),
        "us_actual_div_tax_usd": (
            _round_currency(us_actual_div_tax_usd)
            if us_actual_div_tax_usd is not None
            else None
        ),
        "us_actual_div_effective_rate": (
            round(float(us_actual_div_effective_rate), 2)
            if us_actual_div_effective_rate is not None
            else None
        ),
        "us_credit_effective_rate_pct": us_credit_effective_rate_pct,
        "net_est_eur": net_est,
        "net_soli_eur": net_soli,
        "net_tax_eur": net_total,
        "net_tax_usd": net_tax_usd,
        "net_effective_rate": net_effective_rate,
        "lohnsteuer_withheld_eur": lohnsteuer_withheld_eur,
        "lohnsteuer_withheld_usd": lohnsteuer_withheld_usd,
        "remaining_owed_eur": remaining_owed_eur,
        "remaining_owed_usd": remaining_owed_usd,
        "refund_eur": refund_eur,
        "refund_usd": refund_usd,
    }


def calculate_de_gkv_liability(
    de_taxable_income_usd: Optional[float],
    year: int,
    usd_to_eur_rate: float,
    fx_meta: Optional[Dict[str, Any]] = None,
    de_breakdown: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Estimate voluntary German statutory health + long-term care insurance (TK GKV + PV)
    for years >= 2026 with asset-level Teilfreistellung (30% equity funds, 0% single
    stocks & bond/money-market funds), €51 Werbungskostenpauschale (no Sparer-Pauschbetrag),
    childless 23+ PV rate, and May 6 – Dec 31, 2026 voluntary coverage (Jan 1 – May 5
    exempt on ALG I).
    """
    if year < DE_TAX_ESTIMATE_MIN_YEAR:
        return None
    comp = _resolve_de_income_components(
        de_taxable_income_usd, de_breakdown=de_breakdown
    )
    if comp is None:
        return None
    if usd_to_eur_rate <= 0:
        raise ValueError("usd_to_eur_rate must be positive")

    config_year = year if year in _DE_GKV_CONFIGS else max(_DE_GKV_CONFIGS.keys())
    cfg = _DE_GKV_CONFIGS[config_year]

    kv_rate = round(float(cfg["kv_reduced_rate"]) + float(cfg["kv_zusatz_rate"]), 6)
    pv_rate = float(cfg["pv_rate"])
    combined_rate = round(kv_rate + pv_rate, 6)

    etf_gross_usd = comp["etf_gross_usd"]
    zero_tfs_gross_usd = comp["zero_tfs_gross_usd"]
    gross_usd = comp["gross_usd"]

    etf_gross_eur = _round_currency(etf_gross_usd * usd_to_eur_rate)
    tfs_exempt_eur = _round_currency(
        etf_gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE
    )
    etf_after_tfs_eur = _round_currency(etf_gross_eur - tfs_exempt_eur)
    zero_tfs_eur = _round_currency(zero_tfs_gross_usd * usd_to_eur_rate)
    gross_eur = _round_currency(etf_gross_eur + zero_tfs_eur)
    after_tfs_eur = _round_currency(etf_after_tfs_eur + zero_tfs_eur)
    effective_tfs_rate = (
        round(tfs_exempt_eur / gross_eur, 6)
        if gross_eur > 0
        else DE_EQUITY_ETF_TEILFREISTELLUNG_RATE
    )
    werbungskosten_eur = DE_GKV_WERBUNGSKOSTEN_EUR
    annual_assessable_eur = _round_currency(max(0.0, after_tfs_eur - werbungskosten_eur))

    raw_monthly_income_eur = _round_currency(annual_assessable_eur / 12.0)
    monthly_floor = float(cfg["monthly_floor_eur"])
    monthly_cap = float(cfg["monthly_cap_eur"])
    monthly_base_eur = _round_currency(
        min(monthly_cap, max(monthly_floor, raw_monthly_income_eur))
    )
    is_at_floor = raw_monthly_income_eur < monthly_floor
    is_at_cap = raw_monthly_income_eur > monthly_cap

    monthly_kv_eur = _round_currency(monthly_base_eur * kv_rate)
    monthly_pv_eur = _round_currency(monthly_base_eur * pv_rate)
    monthly_total_eur = _round_currency(monthly_kv_eur + monthly_pv_eur)

    if year == 2026:
        sv_days = DE_GKV_2026_SV_DAYS
        coverage_months = round(sv_days / 30.0, 6)
        coverage_period_label = "May 6 – Dec 31, 2026"
        is_partial_year = True
        already_paid_eur = DE_GKV_2026_ALREADY_PAID_EUR
    else:
        sv_days = 360
        coverage_months = 12.0
        coverage_period_label = f"Jan 1 – Dec 31, {year}"
        is_partial_year = False
        already_paid_eur = 0.0

    period_factor = sv_days / 30.0
    total_kv_eur = _round_currency(monthly_kv_eur * period_factor)
    total_pv_eur = _round_currency(monthly_pv_eur * period_factor)
    total_assessed_eur = _round_currency(total_kv_eur + total_pv_eur)
    total_assessed_usd = _round_currency(total_assessed_eur / usd_to_eur_rate)

    remaining_owed_eur = _round_currency(max(0.0, total_assessed_eur - already_paid_eur))
    remaining_owed_usd = _round_currency(remaining_owed_eur / usd_to_eur_rate)
    overpayment_eur = _round_currency(max(0.0, already_paid_eur - total_assessed_eur))
    effective_rate = (
        round((total_assessed_eur / gross_eur) * 100.0, 2) if gross_eur > 0 else 0.0
    )

    return {
        "tax_year": year,
        "config_year": config_year,
        "insurer": cfg["insurer"],
        "gross_usd": _round_currency(gross_usd),
        "gross_eur": gross_eur,
        "etf_gross_usd": _round_currency(etf_gross_usd),
        "etf_gross_eur": etf_gross_eur,
        "zero_tfs_gross_usd": _round_currency(zero_tfs_gross_usd),
        "zero_tfs_eur": zero_tfs_eur,
        "stock_gross_usd": _round_currency(
            comp["stock_dividends"] + comp["stock_capital_gains"]
        ),
        "bond_fund_gross_usd": _round_currency(
            comp["bond_fund_dividends"] + comp["bond_fund_capital_gains"]
        ),
        "effective_tfs_rate": effective_tfs_rate,
        "usd_to_eur_rate": round(float(usd_to_eur_rate), 6),
        "fx_start_date": (fx_meta or {}).get("start_date"),
        "fx_end_date": (fx_meta or {}).get("end_date"),
        "fx_days": (fx_meta or {}).get("days_count"),
        "fx_source": (fx_meta or {}).get("source", "frankfurter_annual_avg"),
        "fx_is_fallback": bool((fx_meta or {}).get("is_fallback", False)),
        "teilfreistellung_rate": DE_EQUITY_ETF_TEILFREISTELLUNG_RATE,
        "teilfreistellung_exempt_eur": tfs_exempt_eur,
        "after_teilfreistellung_eur": after_tfs_eur,
        "werbungskosten_eur": werbungskosten_eur,
        "annual_assessable_eur": annual_assessable_eur,
        "raw_monthly_income_eur": raw_monthly_income_eur,
        "monthly_floor_eur": monthly_floor,
        "monthly_cap_eur": monthly_cap,
        "monthly_base_eur": monthly_base_eur,
        "is_at_floor": is_at_floor,
        "is_at_cap": is_at_cap,
        "kv_reduced_rate": float(cfg["kv_reduced_rate"]),
        "kv_zusatz_rate": float(cfg["kv_zusatz_rate"]),
        "kv_rate": kv_rate,
        "pv_rate": pv_rate,
        "combined_rate": combined_rate,
        "monthly_kv_eur": monthly_kv_eur,
        "monthly_pv_eur": monthly_pv_eur,
        "monthly_total_eur": monthly_total_eur,
        "sv_days": sv_days,
        "coverage_months": coverage_months,
        "coverage_period_label": coverage_period_label,
        "is_partial_year": is_partial_year,
        "total_kv_eur": total_kv_eur,
        "total_pv_eur": total_pv_eur,
        "total_assessed_eur": total_assessed_eur,
        "total_assessed_usd": total_assessed_usd,
        "already_paid_eur": already_paid_eur,
        "remaining_owed_eur": remaining_owed_eur,
        "remaining_owed_usd": remaining_owed_usd,
        "overpayment_eur": overpayment_eur,
        "effective_rate": effective_rate,
    }


def _calculate_progressive_tax_usd(
    taxable_amount: float, brackets: list[tuple[float, float]]
) -> float:
    """Compute piecewise progressive US federal tax across (upper_bound, rate) tuples."""
    if taxable_amount <= 0:
        return 0.0
    tax = 0.0
    prev = 0.0
    for upper, rate in brackets:
        if taxable_amount <= prev:
            break
        slice_amt = min(taxable_amount, upper) - prev
        if slice_amt > 0:
            tax += slice_amt * rate
        prev = upper
    return tax


def _marginal_rate_for_income(
    taxable_amount: float, brackets: list[tuple[float, float]]
) -> float:
    """Return marginal bracket rate for the given taxable income."""
    if taxable_amount <= 0:
        return 0.0
    for upper, rate in brackets:
        if taxable_amount <= upper:
            return rate
    return brackets[-1][1] if brackets else 0.0


def calculate_us_pre_ftc_tax(
    *,
    year: int,
    dividends_usd: float,
    capital_gains_usd: float,
    interest_usd: float = 0.0,
    wages_bonus_usd: float = 0.0,
    qualified_dividend_ratio: float = US_QUALIFIED_DIVIDEND_RATIO,
    stcg_ratio: float = US_STCG_RATIO,
    capital_loss_deduction_usd: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """
    Compute 2026+ US Federal income tax before Foreign Tax Credit (Single filer,
    age 52, no children, no state tax) using IRS Rev. Proc. 2025-32 brackets and
    the Form 1040 Qualified Dividends and Capital Gain Tax Worksheet ordering.
    """
    if year < US_TAX_ESTIMATE_MIN_YEAR:
        return None

    tariff_year = year if year in _US_TAX_PARAMS else max(_US_TAX_PARAMS.keys())
    params = _US_TAX_PARAMS[tariff_year]

    div_usd = max(0.0, float(dividends_usd))
    cg_usd = max(0.0, float(capital_gains_usd))
    int_usd = max(0.0, float(interest_usd))
    wages_usd = max(0.0, float(wages_bonus_usd))
    qd_ratio = min(1.0, max(0.0, float(qualified_dividend_ratio)))
    stcg_r = min(1.0, max(0.0, float(stcg_ratio)))
    cap_loss_ded = max(0.0, float(capital_loss_deduction_usd))

    qualified_dividends_usd = _round_currency(div_usd * qd_ratio)
    non_qualified_dividends_usd = _round_currency(div_usd - qualified_dividends_usd)
    stcg_usd = _round_currency(cg_usd * stcg_r)
    ltcg_usd = _round_currency(cg_usd - stcg_usd)

    raw_ordinary_income_usd = _round_currency(
        non_qualified_dividends_usd + stcg_usd + int_usd + wages_usd
    )
    raw_preferential_income_usd = _round_currency(qualified_dividends_usd + ltcg_usd)
    ordinary_income_usd = _round_currency(
        max(0.0, raw_ordinary_income_usd - cap_loss_ded)
    )
    rem_loss_ded = max(0.0, cap_loss_ded - raw_ordinary_income_usd)
    preferential_income_usd = _round_currency(
        max(0.0, raw_preferential_income_usd - rem_loss_ded)
    )
    gross_income_usd = _round_currency(ordinary_income_usd + preferential_income_usd)

    std_ded = float(params["standard_deduction"])
    taxable_ordinary_usd = _round_currency(max(0.0, ordinary_income_usd - std_ded))
    remaining_ded = max(0.0, std_ded - ordinary_income_usd)
    taxable_preferential_usd = _round_currency(
        max(0.0, preferential_income_usd - remaining_ded)
    )
    total_taxable_income_usd = _round_currency(
        taxable_ordinary_usd + taxable_preferential_usd
    )

    ord_brackets = params["ordinary_brackets"]
    pref_brackets = params["preferential_brackets"]

    ordinary_tax_usd = _round_currency(
        _calculate_progressive_tax_usd(taxable_ordinary_usd, ord_brackets)
    )
    preferential_tax_usd = _round_currency(
        _calculate_progressive_tax_usd(
            taxable_ordinary_usd + taxable_preferential_usd, pref_brackets
        )
        - _calculate_progressive_tax_usd(taxable_ordinary_usd, pref_brackets)
    )
    regular_tax_pre_ftc_usd = _round_currency(ordinary_tax_usd + preferential_tax_usd)

    nii_usd = _round_currency(max(0.0, div_usd + cg_usd + int_usd - cap_loss_ded))
    niit_threshold = float(params["niit_threshold"])
    niit_base_usd = _round_currency(
        min(nii_usd, max(0.0, gross_income_usd - niit_threshold))
    )
    niit_usd = _round_currency(niit_base_usd * US_NIIT_RATE)
    gross_tax_usd = _round_currency(regular_tax_pre_ftc_usd + niit_usd)

    marginal_ordinary_rate = _marginal_rate_for_income(
        taxable_ordinary_usd, ord_brackets
    )
    marginal_preferential_rate = (
        _marginal_rate_for_income(total_taxable_income_usd, pref_brackets)
        if taxable_preferential_usd > 0
        else 0.0
    )

    return {
        "tax_year": year,
        "tariff_year": tariff_year,
        "filing_status": "single",
        "qualified_dividend_ratio": qd_ratio,
        "stcg_ratio": stcg_r,
        "dividends_usd": _round_currency(div_usd),
        "qualified_dividends_usd": qualified_dividends_usd,
        "non_qualified_dividends_usd": non_qualified_dividends_usd,
        "capital_gains_usd": _round_currency(cg_usd),
        "stcg_usd": stcg_usd,
        "ltcg_usd": ltcg_usd,
        "interest_usd": _round_currency(int_usd),
        "wages_bonus_usd": _round_currency(wages_usd),
        "capital_loss_deduction_usd": _round_currency(cap_loss_ded),
        "raw_ordinary_income_usd": raw_ordinary_income_usd,
        "raw_preferential_income_usd": raw_preferential_income_usd,
        "ordinary_income_usd": ordinary_income_usd,
        "preferential_income_usd": preferential_income_usd,
        "gross_income_usd": gross_income_usd,
        "standard_deduction_usd": std_ded,
        "taxable_ordinary_usd": taxable_ordinary_usd,
        "taxable_preferential_usd": taxable_preferential_usd,
        "total_taxable_income_usd": total_taxable_income_usd,
        "ordinary_tax_usd": ordinary_tax_usd,
        "preferential_tax_usd": preferential_tax_usd,
        "regular_tax_pre_ftc_usd": regular_tax_pre_ftc_usd,
        "nii_usd": nii_usd,
        "niit_threshold_usd": niit_threshold,
        "niit_base_usd": niit_base_usd,
        "niit_usd": niit_usd,
        "gross_tax_usd": gross_tax_usd,
        "marginal_ordinary_rate": marginal_ordinary_rate,
        "marginal_preferential_rate": marginal_preferential_rate,
    }


def calculate_us_form_1116_attribution(
    us_pre: Dict[str, Any],
    baskets: Dict[str, Tuple[float, float]],
) -> Dict[str, Any]:
    """
    Attribute pre-FTC regular US federal tax across income baskets using Form 1116
    Line 17 / Line 18 mechanics:
      - Ratable apportionment of standard deduction across all gross income
        (Treas. Reg. § 1.861-8(c)(3), Form 1116 Lines 3d-3g).
      - IRC § 904(b)(2)(B) qualified-dividend / LTCG rate-differential adjustment
        (0.0 for 0% bracket, 0.4054 for 15%, 0.5405 for 20%).
    """
    reg_tax = float(us_pre.get("regular_tax_pre_ftc_usd") or 0.0)
    gross_inc = float(us_pre.get("gross_income_usd") or 0.0)
    total_taxable = float(us_pre.get("total_taxable_income_usd") or 0.0)
    if reg_tax <= 0.0 or gross_inc <= 0.0 or total_taxable <= 0.0:
        return {
            "attributed_tax": {k: 0.0 for k in baskets},
            "line_18_adjusted_usd": 0.0,
            "qd_rate_diff_factor": 0.0,
        }

    tariff_year = int(us_pre.get("tariff_year") or 2026)
    params = _US_TAX_PARAMS.get(tariff_year) or _US_TAX_PARAMS[max(_US_TAX_PARAMS.keys())]
    pref_brackets = params["preferential_brackets"]
    b0_max = float(pref_brackets[0][0])
    b15_max = float(pref_brackets[1][0])

    taxable_ord = float(us_pre.get("taxable_ordinary_usd") or 0.0)
    taxable_pref = float(us_pre.get("taxable_preferential_usd") or 0.0)
    ord_inc = float(us_pre.get("ordinary_income_usd") or 0.0)
    pref_inc = float(us_pre.get("preferential_income_usd") or 0.0)
    raw_ord = float(us_pre.get("raw_ordinary_income_usd", ord_inc) or 0.0)
    raw_pref = float(us_pre.get("raw_preferential_income_usd", pref_inc) or 0.0)

    pref_0 = max(0.0, min(total_taxable, b0_max) - taxable_ord)
    pref_15 = max(0.0, min(total_taxable, b15_max) - max(taxable_ord, b0_max))
    pref_20 = max(0.0, total_taxable - max(taxable_ord, b15_max))
    qd_rate_diff_factor = (
        (
            0.0 * pref_0
            + FORM_1116_QD_15_RATE_DIFF * pref_15
            + FORM_1116_QD_20_RATE_DIFF * pref_20
        )
        / taxable_pref
        if taxable_pref > 0.0
        else 0.0
    )

    net_taxable_ratio = total_taxable / gross_inc
    line_18 = net_taxable_ratio * (ord_inc + qd_rate_diff_factor * pref_inc)
    ord_loss_scale = (ord_inc / raw_ord) if raw_ord > 0.0 else 0.0
    pref_loss_scale = (pref_inc / raw_pref) if raw_pref > 0.0 else 0.0

    attributed: Dict[str, float] = {}
    for key, (g_ord_raw, g_pref_raw) in baskets.items():
        g_ord = min(ord_inc, max(0.0, float(g_ord_raw)) * ord_loss_scale)
        g_pref = min(pref_inc, max(0.0, float(g_pref_raw)) * pref_loss_scale)
        line_17 = net_taxable_ratio * (g_ord + qd_rate_diff_factor * g_pref)
        share = min(1.0, max(0.0, line_17 / line_18)) if line_18 > 0.0 else 0.0
        attributed[key] = _round_currency(reg_tax * share)

    return {
        "attributed_tax": attributed,
        "line_18_adjusted_usd": _round_currency(line_18),
        "qd_rate_diff_factor": round(qd_rate_diff_factor, 6),
    }


def calculate_coupled_us_de_taxes(
    *,
    year: int,
    usd_to_eur_rate: float,
    us_dividends_usd: float,
    us_capital_gains_usd: float,
    us_interest_usd: float = 0.0,
    us_wages_bonus_usd: float = 0.0,
    de_dividends_usd: Optional[float] = None,
    de_capital_gains_usd: Optional[float] = None,
    gkv_sonderausgaben_eur: float = 0.0,
    de_gkv_assessed_eur: Optional[float] = None,
    de_gkv_remaining_owed_eur: Optional[float] = None,
    de_gkv_already_paid_eur: Optional[float] = None,
    fx_meta: Optional[Dict[str, Any]] = None,
    qualified_dividend_ratio: float = US_QUALIFIED_DIVIDEND_RATIO,
    stcg_ratio: float = US_STCG_RATIO,
    de_breakdown: Optional[Dict[str, Any]] = None,
    de_progression_income_usd: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """
    Solve the coupled US <-> German income tax credit equilibrium for years >= 2026
    using fixed-point iteration under the US-Germany Income Tax Treaty (Articles 10,
    13(5), and 23(5)), German § 34c EStG / § 20 InvStG / § 32b EStG, and US Form 1116
    (accrued method with ratable standard deduction & § 904(b)(2)(B) QD adjustment).
    """
    if year < US_TAX_ESTIMATE_MIN_YEAR:
        return None
    if usd_to_eur_rate <= 0:
        raise ValueError("usd_to_eur_rate must be positive")

    if de_breakdown is not None:
        comp = _resolve_de_income_components(
            None,
            de_breakdown=de_breakdown,
            de_progression_income_usd=de_progression_income_usd,
        )
        assert comp is not None
        de_div_usd = comp["total_dividends_usd"]
        de_cg_usd = comp["total_capital_gains_usd"]
        progression_usd = comp["progression_usd"]
        resolved_de_breakdown: Dict[str, Any] = {
            "equity_fund_dividends": comp["equity_fund_dividends"],
            "bond_fund_dividends": comp["bond_fund_dividends"],
            "stock_dividends": comp["stock_dividends"],
            "equity_fund_capital_gains": comp["equity_fund_capital_gains"],
            "bond_fund_capital_gains": comp["bond_fund_capital_gains"],
            "stock_capital_gains": comp["stock_capital_gains"],
            "wages_bonus": comp["wages_bonus_usd"],
            "wages_bonus_gross_eur": comp["wages_bonus_gross_eur"],
            "lohnsteuer_withheld_eur": comp["lohnsteuer_withheld_eur"],
        }
    else:
        de_div_usd = (
            max(0.0, float(us_dividends_usd))
            if de_dividends_usd is None
            else max(0.0, float(de_dividends_usd))
        )
        de_cg_usd = (
            max(0.0, float(us_capital_gains_usd))
            if de_capital_gains_usd is None
            else max(0.0, float(de_capital_gains_usd))
        )
        progression_usd = max(0.0, float(de_progression_income_usd or 0.0))
        resolved_de_breakdown = {
            "equity_fund_dividends": de_div_usd,
            "bond_fund_dividends": 0.0,
            "stock_dividends": 0.0,
            "equity_fund_capital_gains": de_cg_usd,
            "bond_fund_capital_gains": 0.0,
            "stock_capital_gains": 0.0,
            "wages_bonus": 0.0,
            "wages_bonus_gross_eur": 0.0,
            "lohnsteuer_withheld_eur": 0.0,
        }
        comp = _resolve_de_income_components(
            None,
            de_breakdown=resolved_de_breakdown,
            de_progression_income_usd=progression_usd,
        )
        assert comp is not None

    de_wages_usd = comp["wages_bonus_usd"]
    effective_us_wages_usd = max(0.0, float(us_wages_bonus_usd or 0.0), de_wages_usd)

    qd_ratio = min(1.0, max(0.0, float(qualified_dividend_ratio)))
    stcg_r = min(1.0, max(0.0, float(stcg_ratio)))

    us_pre = calculate_us_pre_ftc_tax(
        year=year,
        dividends_usd=us_dividends_usd,
        capital_gains_usd=us_capital_gains_usd,
        interest_usd=us_interest_usd,
        wages_bonus_usd=effective_us_wages_usd,
        qualified_dividend_ratio=qd_ratio,
        stcg_ratio=stcg_r,
    )
    assert us_pre is not None

    de_qd_usd = de_div_usd * qd_ratio
    de_nqd_usd = de_div_usd * (1.0 - qd_ratio)
    de_stcg_usd = de_cg_usd * stcg_r
    de_ltcg_usd = de_cg_usd * (1.0 - stcg_r)

    f1116 = calculate_us_form_1116_attribution(
        us_pre,
        {
            "de_div": (de_nqd_usd, de_qd_usd),
            "de_cg": (de_stcg_usd, de_ltcg_usd),
            "de_wages": (de_wages_usd, 0.0),
        },
    )
    us_tax_on_de_div_usd = f1116["attributed_tax"]["de_div"]
    us_tax_on_de_cg_usd = f1116["attributed_tax"]["de_cg"]
    us_tax_on_de_wages_usd = f1116["attributed_tax"]["de_wages"]
    us_tax_on_other_usd = _round_currency(
        max(
            0.0,
            us_pre["regular_tax_pre_ftc_usd"]
            - us_tax_on_de_div_usd
            - us_tax_on_de_cg_usd
            - us_tax_on_de_wages_usd,
        )
    )

    de_total_usd = _round_currency(de_div_usd + de_cg_usd)
    etf_gross_eur = _round_currency(comp["etf_gross_usd"] * usd_to_eur_rate)
    tfs_exempt_eur = _round_currency(
        etf_gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE
    )
    etf_after_tfs_eur = _round_currency(etf_gross_eur - tfs_exempt_eur)
    zero_tfs_eur = _round_currency(comp["zero_tfs_gross_usd"] * usd_to_eur_rate)
    after_tfs_eur = _round_currency(etf_after_tfs_eur + zero_tfs_eur)

    etf_div_eur = _round_currency(comp["equity_fund_dividends"] * usd_to_eur_rate)
    etf_div_after_tfs_eur = _round_currency(
        etf_div_eur - _round_currency(etf_div_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    )
    zero_tfs_div_eur = _round_currency(
        (comp["stock_dividends"] + comp["bond_fund_dividends"]) * usd_to_eur_rate
    )
    div_gross_eur = _round_currency(etf_div_eur + zero_tfs_div_eur)
    div_after_tfs_eur = _round_currency(etf_div_after_tfs_eur + zero_tfs_div_eur)

    div_taxable_ratio = (
        (div_after_tfs_eur / div_gross_eur)
        if div_gross_eur > 0
        else (1.0 - DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    )
    div_share_of_de = (div_after_tfs_eur / after_tfs_eur) if after_tfs_eur > 0 else 0.0
    cg_share_of_de = max(0.0, 1.0 - div_share_of_de) if after_tfs_eur > 0 else 0.0

    net_us_div_tax_usd = us_tax_on_de_div_usd
    prev_de_net_eur: Optional[float] = None
    converged = False
    iterations = 0

    de_tax: Optional[Dict[str, Any]] = None
    de_net_tax_on_cg_eur = 0.0
    de_net_tax_on_div_eur = 0.0
    de_net_tax_on_wages_eur = 0.0
    de_net_tax_on_cg_usd = 0.0
    de_net_tax_on_div_usd = 0.0
    de_net_tax_on_wages_usd = 0.0
    ftc_cg_limit_usd = 0.0
    ftc_cg_applied_usd = 0.0
    ftc_cg_headroom_usd = 0.0
    ftc_cg_excess_usd = 0.0
    us_div_first_bite_cap_usd = 0.0
    ftc_div_limit_usd = 0.0
    ftc_div_applied_usd = 0.0
    ftc_div_headroom_usd = 0.0
    ftc_div_excess_usd = 0.0
    ftc_wages_limit_usd = 0.0
    ftc_wages_applied_usd = 0.0
    ftc_wages_headroom_usd = 0.0
    ftc_wages_excess_usd = 0.0

    for it in range(1, DE_US_COUPLED_MAX_ITERATIONS + 1):
        iterations = it
        creditable_us_div_usd = min(
            net_us_div_tax_usd, DE_US_TREATY_WITHHOLDING_RATE * de_div_usd
        )
        us_credit_max_eur = _round_currency(
            creditable_us_div_usd * usd_to_eur_rate * div_taxable_ratio
        )
        us_div_eff_rate = (
            (net_us_div_tax_usd / de_div_usd * 100.0) if de_div_usd > 0 else 0.0
        )

        de_tax = calculate_de_dividend_tax(
            de_total_usd,
            year=year,
            usd_to_eur_rate=usd_to_eur_rate,
            fx_meta=fx_meta,
            gkv_sonderausgaben_eur=gkv_sonderausgaben_eur,
            us_credit_max_eur_override=us_credit_max_eur,
            de_dividends_share=div_share_of_de,
            us_credit_source="coupled_us_tax",
            us_actual_div_tax_usd=net_us_div_tax_usd,
            us_actual_div_effective_rate=us_div_eff_rate,
            de_breakdown=resolved_de_breakdown,
            de_progression_income_usd=progression_usd,
        )
        assert de_tax is not None

        de_net_est_on_cap_eur = de_tax["net_est_on_capital_eur"]
        de_net_soli_on_cap_eur = de_tax["net_soli_on_capital_eur"]
        de_gross_est_on_cap_eur = de_tax["gross_est_on_capital_eur"]
        de_net_est_on_cg_eur = _round_currency(
            min(de_net_est_on_cap_eur, de_gross_est_on_cap_eur * cg_share_of_de)
        )
        de_net_est_on_div_eur = _round_currency(
            max(0.0, de_net_est_on_cap_eur - de_net_est_on_cg_eur)
        )
        de_net_soli_on_cg_eur = (
            _round_currency(
                de_net_soli_on_cap_eur * (de_net_est_on_cg_eur / de_net_est_on_cap_eur)
            )
            if de_net_est_on_cap_eur > 0
            else 0.0
        )
        de_net_soli_on_div_eur = _round_currency(
            max(0.0, de_net_soli_on_cap_eur - de_net_soli_on_cg_eur)
        )
        de_net_tax_on_cg_eur = _round_currency(
            de_net_est_on_cg_eur + de_net_soli_on_cg_eur
        )
        de_net_tax_on_div_eur = _round_currency(
            de_net_est_on_div_eur + de_net_soli_on_div_eur
        )
        de_net_tax_on_wages_eur = de_tax["net_tax_on_wages_eur"]
        de_net_tax_on_cg_usd = _round_currency(de_net_tax_on_cg_eur / usd_to_eur_rate)
        de_net_tax_on_div_usd = _round_currency(de_net_tax_on_div_eur / usd_to_eur_rate)
        de_net_tax_on_wages_usd = _round_currency(
            de_net_tax_on_wages_eur / usd_to_eur_rate
        )

        # US Form 1116 Accrued FTC (Treaty Art. 23(5) re-sourced + Art. 15/23 General Cat. wages)
        ftc_cg_limit_usd = us_tax_on_de_cg_usd
        ftc_cg_applied_usd = _round_currency(
            min(de_net_tax_on_cg_usd, ftc_cg_limit_usd)
        )
        ftc_cg_headroom_usd = _round_currency(
            max(0.0, ftc_cg_limit_usd - ftc_cg_applied_usd)
        )
        ftc_cg_excess_usd = _round_currency(
            max(0.0, de_net_tax_on_cg_usd - ftc_cg_applied_usd)
        )

        us_div_first_bite_cap_usd = _round_currency(
            DE_US_TREATY_WITHHOLDING_RATE * de_div_usd
        )
        ftc_div_limit_usd = _round_currency(
            max(0.0, us_tax_on_de_div_usd - us_div_first_bite_cap_usd)
        )
        ftc_div_applied_usd = _round_currency(
            min(de_net_tax_on_div_usd, ftc_div_limit_usd)
        )
        ftc_div_headroom_usd = _round_currency(
            max(0.0, ftc_div_limit_usd - ftc_div_applied_usd)
        )
        ftc_div_excess_usd = _round_currency(
            max(0.0, de_net_tax_on_div_usd - ftc_div_applied_usd)
        )

        ftc_wages_limit_usd = us_tax_on_de_wages_usd
        ftc_wages_applied_usd = _round_currency(
            min(de_net_tax_on_wages_usd, ftc_wages_limit_usd)
        )
        ftc_wages_headroom_usd = _round_currency(
            max(0.0, ftc_wages_limit_usd - ftc_wages_applied_usd)
        )
        ftc_wages_excess_usd = _round_currency(
            max(0.0, de_net_tax_on_wages_usd - ftc_wages_applied_usd)
        )

        new_net_us_div_tax_usd = _round_currency(
            max(0.0, us_tax_on_de_div_usd - ftc_div_applied_usd)
        )

        if (
            abs(new_net_us_div_tax_usd - net_us_div_tax_usd)
            < DE_US_COUPLED_CONVERGENCE_TOL
            and prev_de_net_eur is not None
            and abs(de_tax["net_tax_eur"] - prev_de_net_eur)
            < DE_US_COUPLED_CONVERGENCE_TOL
        ):
            converged = True
            net_us_div_tax_usd = new_net_us_div_tax_usd
            break

        net_us_div_tax_usd = new_net_us_div_tax_usd
        prev_de_net_eur = de_tax["net_tax_eur"]

    assert de_tax is not None

    ftc_limit_usd = _round_currency(
        ftc_cg_limit_usd + ftc_div_limit_usd + ftc_wages_limit_usd
    )
    ftc_applied_usd = _round_currency(
        min(
            us_pre["regular_tax_pre_ftc_usd"],
            ftc_cg_applied_usd + ftc_div_applied_usd + ftc_wages_applied_usd,
        )
    )
    ftc_box_f_headroom_usd = _round_currency(ftc_cg_headroom_usd + ftc_div_headroom_usd)
    ftc_carryforward_headroom_usd = _round_currency(
        ftc_box_f_headroom_usd + ftc_wages_headroom_usd
    )
    # Art. 23(5)(c) re-sources US-source income only to the extent necessary; excess
    # DE tax above the US tax on US-source items is uncredited (no 10-yr Box f CF).
    # Excess German wage tax (General Category, Box c) qualifies for 10-yr CF (IRC § 904(c)).
    ftc_uncredited_de_tax_usd = _round_currency(ftc_cg_excess_usd + ftc_div_excess_usd)
    ftc_excess_carryforward_usd = _round_currency(ftc_wages_excess_usd)
    net_regular_tax_usd = _round_currency(
        max(0.0, us_pre["regular_tax_pre_ftc_usd"] - ftc_applied_usd)
    )
    net_tax_usd = _round_currency(net_regular_tax_usd + us_pre["niit_usd"])
    net_tax_eur = _round_currency(net_tax_usd * usd_to_eur_rate)
    gross_effective_rate = (
        round((us_pre["gross_tax_usd"] / us_pre["gross_income_usd"]) * 100.0, 2)
        if us_pre["gross_income_usd"] > 0
        else 0.0
    )
    net_effective_rate = (
        round((net_tax_usd / us_pre["gross_income_usd"]) * 100.0, 2)
        if us_pre["gross_income_usd"] > 0
        else 0.0
    )

    us_tax_estimate = {
        **us_pre,
        "usd_to_eur_rate": round(float(usd_to_eur_rate), 6),
        "fx_start_date": (fx_meta or {}).get("start_date"),
        "fx_end_date": (fx_meta or {}).get("end_date"),
        "fx_days": (fx_meta or {}).get("days_count"),
        "fx_source": (fx_meta or {}).get("source", "frankfurter_annual_avg"),
        "fx_is_fallback": bool((fx_meta or {}).get("is_fallback", False)),
        "de_dividends_usd": _round_currency(de_div_usd),
        "de_capital_gains_usd": _round_currency(de_cg_usd),
        "de_wages_bonus_usd": _round_currency(de_wages_usd),
        "us_tax_on_de_div_usd": us_tax_on_de_div_usd,
        "us_tax_on_de_cg_usd": us_tax_on_de_cg_usd,
        "us_tax_on_de_wages_usd": us_tax_on_de_wages_usd,
        "us_tax_on_other_usd": us_tax_on_other_usd,
        "us_div_first_bite_cap_usd": us_div_first_bite_cap_usd,
        "de_accrued_tax_eur": de_tax["net_tax_eur"],
        "de_accrued_tax_usd": de_tax["net_tax_usd"],
        "de_accrued_tax_on_cg_eur": de_net_tax_on_cg_eur,
        "de_accrued_tax_on_cg_usd": de_net_tax_on_cg_usd,
        "de_accrued_tax_on_div_eur": de_net_tax_on_div_eur,
        "de_accrued_tax_on_div_usd": de_net_tax_on_div_usd,
        "de_accrued_tax_on_wages_eur": de_net_tax_on_wages_eur,
        "de_accrued_tax_on_wages_usd": de_net_tax_on_wages_usd,
        "ftc_cg_limit_usd": ftc_cg_limit_usd,
        "ftc_cg_applied_usd": ftc_cg_applied_usd,
        "ftc_cg_headroom_usd": ftc_cg_headroom_usd,
        "ftc_cg_excess_usd": ftc_cg_excess_usd,
        "ftc_div_limit_usd": ftc_div_limit_usd,
        "ftc_div_applied_usd": ftc_div_applied_usd,
        "ftc_div_headroom_usd": ftc_div_headroom_usd,
        "ftc_div_excess_usd": ftc_div_excess_usd,
        "ftc_wages_limit_usd": ftc_wages_limit_usd,
        "ftc_wages_applied_usd": ftc_wages_applied_usd,
        "ftc_wages_headroom_usd": ftc_wages_headroom_usd,
        "ftc_wages_excess_usd": ftc_wages_excess_usd,
        "ftc_limit_usd": ftc_limit_usd,
        "ftc_applied_usd": ftc_applied_usd,
        "ftc_box_f_headroom_usd": ftc_box_f_headroom_usd,
        "ftc_carryforward_headroom_usd": ftc_carryforward_headroom_usd,
        "ftc_uncredited_de_tax_usd": ftc_uncredited_de_tax_usd,
        "ftc_excess_carryforward_usd": ftc_excess_carryforward_usd,
        "form_1116_line_18_adjusted_usd": f1116["line_18_adjusted_usd"],
        "form_1116_qd_rate_diff_factor": f1116["qd_rate_diff_factor"],
        "carryforward_2025_would_help": ftc_carryforward_headroom_usd > 0.0,
        "net_regular_tax_usd": net_regular_tax_usd,
        "net_tax_usd": net_tax_usd,
        "net_tax_eur": net_tax_eur,
        "gross_effective_rate": gross_effective_rate,
        "net_effective_rate": net_effective_rate,
        "coupled_iterations": iterations,
        "coupled_converged": converged,
    }

    gkv_eur = (
        _round_currency(float(de_gkv_assessed_eur))
        if de_gkv_assessed_eur is not None
        else 0.0
    )
    gkv_usd = (
        _round_currency(gkv_eur / usd_to_eur_rate)
        if de_gkv_assessed_eur is not None
        else 0.0
    )
    gkv_remaining_eur = (
        _round_currency(float(de_gkv_remaining_owed_eur))
        if de_gkv_remaining_owed_eur is not None
        else gkv_eur
    )
    gkv_remaining_usd = (
        _round_currency(gkv_remaining_eur / usd_to_eur_rate)
        if gkv_remaining_eur > 0
        else 0.0
    )
    gkv_paid_eur = (
        _round_currency(float(de_gkv_already_paid_eur))
        if de_gkv_already_paid_eur is not None
        else 0.0
    )
    de_lohnsteuer_withheld_eur = de_tax["lohnsteuer_withheld_eur"]
    de_lohnsteuer_withheld_usd = de_tax["lohnsteuer_withheld_usd"]
    de_remaining_owed_eur = de_tax["remaining_owed_eur"]
    de_remaining_owed_usd = de_tax["remaining_owed_usd"]
    de_refund_eur = de_tax["refund_eur"]
    de_refund_usd = de_tax["refund_usd"]
    de_balance_due_eur = _round_currency(
        de_tax["net_tax_eur"] - de_lohnsteuer_withheld_eur
    )
    de_balance_due_usd = _round_currency(
        de_tax["net_tax_usd"] - de_lohnsteuer_withheld_usd
    )

    total_tax_usd = _round_currency(net_tax_usd + de_tax["net_tax_usd"])
    total_tax_eur = _round_currency(net_tax_eur + de_tax["net_tax_eur"])
    combined_effective_rate = (
        round((total_tax_usd / us_pre["gross_income_usd"]) * 100.0, 2)
        if us_pre["gross_income_usd"] > 0
        else 0.0
    )
    total_tax_and_gkv_usd = _round_currency(total_tax_usd + gkv_usd)
    total_tax_and_gkv_eur = _round_currency(total_tax_eur + gkv_eur)
    total_owed_usd = _round_currency(
        max(0.0, net_tax_usd + de_balance_due_usd + gkv_remaining_usd)
    )
    total_owed_eur = _round_currency(
        max(0.0, net_tax_eur + de_balance_due_eur + gkv_remaining_eur)
    )
    statutory_effective_rate = (
        round((total_tax_and_gkv_usd / us_pre["gross_income_usd"]) * 100.0, 2)
        if us_pre["gross_income_usd"] > 0
        else 0.0
    )

    combined_tax_summary = {
        "tax_year": year,
        "usd_to_eur_rate": round(float(usd_to_eur_rate), 6),
        "fx_start_date": (fx_meta or {}).get("start_date"),
        "fx_end_date": (fx_meta or {}).get("end_date"),
        "fx_days": (fx_meta or {}).get("days_count"),
        "fx_source": (fx_meta or {}).get("source", "frankfurter_annual_avg"),
        "fx_is_fallback": bool((fx_meta or {}).get("is_fallback", False)),
        "us_net_tax_usd": net_tax_usd,
        "us_net_tax_eur": net_tax_eur,
        "de_net_tax_usd": de_tax["net_tax_usd"],
        "de_net_tax_eur": de_tax["net_tax_eur"],
        "de_lohnsteuer_withheld_eur": de_lohnsteuer_withheld_eur,
        "de_lohnsteuer_withheld_usd": de_lohnsteuer_withheld_usd,
        "de_remaining_owed_eur": de_remaining_owed_eur,
        "de_remaining_owed_usd": de_remaining_owed_usd,
        "de_refund_eur": de_refund_eur,
        "de_refund_usd": de_refund_usd,
        "total_tax_usd": total_tax_usd,
        "total_tax_eur": total_tax_eur,
        "gross_us_income_usd": us_pre["gross_income_usd"],
        "combined_effective_rate": combined_effective_rate,
        "de_gkv_assessed_eur": gkv_eur,
        "de_gkv_assessed_usd": gkv_usd,
        "de_gkv_already_paid_eur": gkv_paid_eur,
        "de_gkv_remaining_owed_eur": gkv_remaining_eur,
        "de_gkv_remaining_owed_usd": gkv_remaining_usd,
        "total_tax_and_gkv_usd": total_tax_and_gkv_usd,
        "total_tax_and_gkv_eur": total_tax_and_gkv_eur,
        "total_owed_usd": total_owed_usd,
        "total_owed_eur": total_owed_eur,
        "statutory_effective_rate": statutory_effective_rate,
        "coupled_iterations": iterations,
        "coupled_converged": converged,
    }

    return {
        "us_tax_estimate": us_tax_estimate,
        "de_tax_estimate": de_tax,
        "combined_tax_summary": combined_tax_summary,
    }


SIMULATOR_EVENT_TYPES: Dict[str, Dict[str, Any]] = {
    "stcg_stock": {
        "label": "Short-Term Stock Sale (Gain)",
        "de_tfs_rate": 0.0,
        "is_loss": False,
    },
    "ltcg_stock": {
        "label": "Long-Term Stock Sale (Gain)",
        "de_tfs_rate": 0.0,
        "is_loss": False,
    },
    "stcg_etf": {
        "label": "Short-Term Equity ETF Sale (Gain)",
        "de_tfs_rate": DE_EQUITY_ETF_TEILFREISTELLUNG_RATE,
        "is_loss": False,
    },
    "ltcg_etf": {
        "label": "Long-Term Equity ETF Sale (Gain)",
        "de_tfs_rate": DE_EQUITY_ETF_TEILFREISTELLUNG_RATE,
        "is_loss": False,
    },
    "stcl_stock": {
        "label": "Short-Term Stock Sale (Loss)",
        "de_tfs_rate": 0.0,
        "is_loss": True,
    },
    "ltcl_stock": {
        "label": "Long-Term Stock Sale (Loss)",
        "de_tfs_rate": 0.0,
        "is_loss": True,
    },
    "stcl_etf": {
        "label": "Short-Term Equity ETF Sale (Loss)",
        "de_tfs_rate": DE_EQUITY_ETF_TEILFREISTELLUNG_RATE,
        "is_loss": True,
    },
    "ltcl_etf": {
        "label": "Long-Term Equity ETF Sale (Loss)",
        "de_tfs_rate": DE_EQUITY_ETF_TEILFREISTELLUNG_RATE,
        "is_loss": True,
    },
    "stcg_bond_fund": {
        "label": "Short-Term Bond / Non-Equity Fund (Gain — 0% TFS)",
        "de_tfs_rate": 0.0,
        "is_loss": False,
    },
    "ltcg_bond_fund": {
        "label": "Long-Term Bond / Non-Equity Fund (Gain — 0% TFS)",
        "de_tfs_rate": 0.0,
        "is_loss": False,
    },
    "stcl_bond_fund": {
        "label": "Short-Term Bond / Non-Equity Fund (Loss — 0% TFS, General Pot)",
        "de_tfs_rate": 0.0,
        "is_loss": True,
    },
    "ltcl_bond_fund": {
        "label": "Long-Term Bond / Non-Equity Fund (Loss — 0% TFS, General Pot)",
        "de_tfs_rate": 0.0,
        "is_loss": True,
    },
    "us_etf_dividends": {
        "label": "US Equity ETF Dividends",
        "de_tfs_rate": DE_EQUITY_ETF_TEILFREISTELLUNG_RATE,
        "is_loss": False,
    },
    "interest": {
        "label": "Bank / HYSA Interest",
        "de_tfs_rate": 0.0,
        "is_loss": False,
    },
    "de_self_employment": {
        "label": "German Self-Employment (Net Profit)",
        "de_tfs_rate": 0.0,
        "is_loss": False,
    },
}

_NEGATIVE_GAIN_TO_LOSS_TYPE = {
    "stcg_stock": "stcl_stock",
    "ltcg_stock": "ltcl_stock",
    "stcg_etf": "stcl_etf",
    "ltcg_etf": "ltcl_etf",
    "stcg_bond_fund": "stcl_bond_fund",
    "ltcg_bond_fund": "ltcl_bond_fund",
}


def _evaluate_tax_and_gkv_scenario(
    *,
    year: int,
    usd_to_eur_rate: float,
    us_dividends_usd: float,
    us_stcg_usd: float,
    us_ltcg_usd: float,
    us_interest_usd: float,
    us_wages_bonus_usd: float,
    de_self_employment_usd: float,
    de_etf_dividends_usd: float,
    de_etf_cg_usd: float,
    de_non_etf_cg_usd: float,
    de_interest_usd: float,
    gkv_sonderausgaben_eur: float,
    us_stcl_usd: float = 0.0,
    us_ltcl_usd: float = 0.0,
    de_stock_loss_usd: float = 0.0,
    de_etf_loss_usd: float = 0.0,
    de_bond_fund_cg_usd: float = 0.0,
    de_bond_fund_loss_usd: float = 0.0,
    de_zero_tfs_dividends_usd: float = 0.0,
    de_progression_income_usd: float = 0.0,
    de_wages_bonus_usd: float = 0.0,
    de_wages_gross_eur: float = 0.0,
    de_lohnsteuer_withheld_eur: float = 0.0,
    fx_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Evaluate a coupled US + German income tax + TK GKV/PV scenario supporting
    mixed 30%-TFS equity ETFs/funds, 0%-TFS individual stocks/bond funds/interest,
    Schedule D / Aktienverlusttopf / Sonstiger Verlusttopf capital loss rules,
    § 32b Progressionsvorbehalt (ALG I), post-credit Günstigerprüfung, and
    progressive-only German self-employment profit.
    """
    config_year = year if year in _DE_GKV_CONFIGS else max(_DE_GKV_CONFIGS.keys())
    cfg = _DE_GKV_CONFIGS[config_year]
    kv_rate = round(float(cfg["kv_reduced_rate"]) + float(cfg["kv_zusatz_rate"]), 6)
    pv_rate = float(cfg["pv_rate"])
    monthly_floor = float(cfg["monthly_floor_eur"])
    monthly_cap = float(cfg["monthly_cap_eur"])

    if year == 2026:
        sv_days = DE_GKV_2026_SV_DAYS
        already_paid_eur = DE_GKV_2026_ALREADY_PAID_EUR
    else:
        sv_days = 360
        already_paid_eur = 0.0

    # German Aktienverlusttopf (§ 20 Abs. 6 Satz 4 EStG): individual stock losses
    # offset realized individual stock gains ONLY (never ETF gains, ETF dividends,
    # bond funds, interest, or SE profit).
    stock_loss_rem = max(0.0, float(de_stock_loss_usd))
    used_vs_stock_cg = min(stock_loss_rem, max(0.0, float(de_non_etf_cg_usd)))
    adj_de_non_etf_cg_usd = max(0.0, float(de_non_etf_cg_usd)) - used_vs_stock_cg
    adj_de_etf_cg_usd = max(0.0, float(de_etf_cg_usd))
    de_stock_loss_used_usd = _round_currency(used_vs_stock_cg)
    de_stock_loss_carryforward_usd = _round_currency(
        max(0.0, float(de_stock_loss_usd) - de_stock_loss_used_usd)
    )
    de_stock_loss_carryforward_eur = _round_currency(
        de_stock_loss_carryforward_usd * usd_to_eur_rate
    )

    # Capital income EUR base (exact parity with calculate_de_gkv_liability / calculate_de_dividend_tax)
    etf_gross_usd = max(0.0, float(de_etf_dividends_usd)) + adj_de_etf_cg_usd
    etf_gross_eur = _round_currency(etf_gross_usd * usd_to_eur_rate)
    etf_tfs_exempt_eur = _round_currency(
        etf_gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE
    )
    etf_after_tfs_eur = _round_currency(etf_gross_eur - etf_tfs_exempt_eur)
    non_etf_eur = _round_currency(
        (
            max(0.0, float(de_zero_tfs_dividends_usd))
            + adj_de_non_etf_cg_usd
            + max(0.0, float(de_bond_fund_cg_usd))
            + max(0.0, float(de_interest_usd))
        )
        * usd_to_eur_rate
    )
    cap_after_tfs_pre_etf_loss_eur = _round_currency(etf_after_tfs_eur + non_etf_eur)

    # German Sonstiger Verlusttopf: equity ETF losses (30% TFS -> 70% effective)
    # and bond/non-equity fund losses (0% TFS -> 100% effective) offset all German
    # capital income (including ETF dividends & interest).
    etf_loss_gross_eur = _round_currency(max(0.0, float(de_etf_loss_usd)) * usd_to_eur_rate)
    etf_loss_after_tfs_eur = _round_currency(
        etf_loss_gross_eur
        - _round_currency(etf_loss_gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    )
    de_etf_loss_used_eur = _round_currency(
        min(etf_loss_after_tfs_eur, cap_after_tfs_pre_etf_loss_eur)
    )
    de_etf_loss_carryforward_eur = _round_currency(
        max(0.0, etf_loss_after_tfs_eur - de_etf_loss_used_eur)
    )
    bond_loss_eur = _round_currency(
        max(0.0, float(de_bond_fund_loss_usd)) * usd_to_eur_rate
    )
    de_bond_fund_loss_used_eur = _round_currency(
        min(
            bond_loss_eur,
            max(0.0, cap_after_tfs_pre_etf_loss_eur - de_etf_loss_used_eur),
        )
    )
    de_bond_fund_loss_carryforward_eur = _round_currency(
        max(0.0, bond_loss_eur - de_bond_fund_loss_used_eur)
    )
    cap_after_tfs_eur = _round_currency(
        max(
            0.0,
            cap_after_tfs_pre_etf_loss_eur
            - de_etf_loss_used_eur
            - de_bond_fund_loss_used_eur,
        )
    )
    se_eur = _round_currency(max(0.0, float(de_self_employment_usd)) * usd_to_eur_rate)

    # TK GKV + PV
    annual_assessable_eur = _round_currency(
        max(0.0, cap_after_tfs_eur - DE_GKV_WERBUNGSKOSTEN_EUR) + se_eur
    )
    raw_monthly_income_eur = _round_currency(annual_assessable_eur / 12.0)
    monthly_base_eur = _round_currency(
        min(monthly_cap, max(monthly_floor, raw_monthly_income_eur))
    )
    gkv_is_at_floor = raw_monthly_income_eur < monthly_floor
    gkv_is_at_cap = raw_monthly_income_eur > monthly_cap
    monthly_kv_eur = _round_currency(monthly_base_eur * kv_rate)
    monthly_pv_eur = _round_currency(monthly_base_eur * pv_rate)
    period_factor = sv_days / 30.0
    total_kv_eur = _round_currency(monthly_kv_eur * period_factor)
    total_pv_eur = _round_currency(monthly_pv_eur * period_factor)
    gkv_total_assessed_eur = _round_currency(total_kv_eur + total_pv_eur)
    gkv_total_assessed_usd = _round_currency(gkv_total_assessed_eur / usd_to_eur_rate)
    gkv_remaining_owed_eur = _round_currency(
        max(0.0, gkv_total_assessed_eur - already_paid_eur)
    )

    # US Schedule D Netting (Part III)
    us_st_net = max(0.0, float(us_stcg_usd)) - max(0.0, float(us_stcl_usd))
    us_lt_net = max(0.0, float(us_ltcg_usd)) - max(0.0, float(us_ltcl_usd))
    if us_st_net >= 0.0 and us_lt_net >= 0.0:
        net_stcg, net_ltcg, net_cap_loss = us_st_net, us_lt_net, 0.0
    elif us_st_net >= 0.0 and us_lt_net < 0.0:
        combined = us_st_net + us_lt_net
        if combined >= 0.0:
            net_stcg, net_ltcg, net_cap_loss = combined, 0.0, 0.0
        else:
            net_stcg, net_ltcg, net_cap_loss = 0.0, 0.0, -combined
    elif us_st_net < 0.0 and us_lt_net >= 0.0:
        combined = us_st_net + us_lt_net
        if combined >= 0.0:
            net_stcg, net_ltcg, net_cap_loss = 0.0, combined, 0.0
        else:
            net_stcg, net_ltcg, net_cap_loss = 0.0, 0.0, -combined
    else:
        net_stcg, net_ltcg, net_cap_loss = 0.0, 0.0, -(us_st_net + us_lt_net)

    us_cap_loss_deduction_usd = _round_currency(
        min(US_CAPITAL_LOSS_DEDUCTION_CAP_USD, net_cap_loss)
    )
    us_cap_loss_carryforward_usd = _round_currency(
        max(0.0, net_cap_loss - us_cap_loss_deduction_usd)
    )

    # US Pre-FTC Tax
    total_cg_usd = _round_currency(net_stcg + net_ltcg)
    stcg_ratio = (net_stcg / total_cg_usd) if total_cg_usd > 0 else 1.0
    effective_us_wages_usd = max(
        0.0, float(us_wages_bonus_usd), float(de_wages_bonus_usd)
    )
    us_pre = calculate_us_pre_ftc_tax(
        year=year,
        dividends_usd=us_dividends_usd,
        capital_gains_usd=total_cg_usd,
        interest_usd=us_interest_usd,
        wages_bonus_usd=effective_us_wages_usd
        + max(0.0, float(de_self_employment_usd)),
        qualified_dividend_ratio=US_QUALIFIED_DIVIDEND_RATIO,
        stcg_ratio=stcg_ratio,
        capital_loss_deduction_usd=us_cap_loss_deduction_usd,
    )
    assert us_pre is not None

    pref_inc = us_pre["preferential_income_usd"]
    ord_inc = us_pre["ordinary_income_usd"]

    de_etf_div_usd = max(0.0, float(de_etf_dividends_usd))
    de_zero_div_usd = max(0.0, float(de_zero_tfs_dividends_usd))
    de_div_usd = de_etf_div_usd + de_zero_div_usd
    de_qd_usd = de_div_usd * US_QUALIFIED_DIVIDEND_RATIO
    de_nqd_usd = de_div_usd * (1.0 - US_QUALIFIED_DIVIDEND_RATIO)
    de_cg_total_usd = (
        adj_de_etf_cg_usd
        + adj_de_non_etf_cg_usd
        + max(0.0, float(de_bond_fund_cg_usd))
    )
    de_int_usd = max(0.0, float(de_interest_usd))
    de_se_usd = max(0.0, float(de_self_employment_usd))
    de_wages_usd = max(0.0, float(de_wages_bonus_usd))

    # Attribute US STCG vs LTCG for German-taxed CG (exact when baseline has pure STCG; proportional otherwise)
    if total_cg_usd > 0:
        de_stcg_share = min(1.0, de_cg_total_usd / total_cg_usd)
        de_stcg_usd = net_stcg * de_stcg_share
        de_ltcg_usd = net_ltcg * de_stcg_share
    else:
        de_stcg_usd = 0.0
        de_ltcg_usd = 0.0

    f1116 = calculate_us_form_1116_attribution(
        us_pre,
        {
            "de_div": (de_nqd_usd, de_qd_usd),
            "de_cg_int": (de_stcg_usd + de_int_usd, de_ltcg_usd),
            "de_se": (de_wages_usd + de_se_usd, 0.0),
        },
    )
    us_tax_on_de_div_usd = f1116["attributed_tax"]["de_div"]
    us_tax_on_de_cg_and_int_usd = f1116["attributed_tax"]["de_cg_int"]
    us_tax_on_se_usd = f1116["attributed_tax"]["de_se"]

    # DE taxable base & shares
    cap_taxable_base_eur = _round_currency(
        max(0.0, cap_after_tfs_eur - DE_SPARER_PAUSCHBETRAG_SINGLE_EUR)
    )
    etf_div_gross_eur = _round_currency(de_etf_div_usd * usd_to_eur_rate)
    etf_div_after_tfs_eur = _round_currency(
        etf_div_gross_eur
        - _round_currency(etf_div_gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    )
    zero_tfs_div_eur = _round_currency(de_zero_div_usd * usd_to_eur_rate)
    div_gross_eur = _round_currency(etf_div_gross_eur + zero_tfs_div_eur)
    div_after_tfs_eur = _round_currency(etf_div_after_tfs_eur + zero_tfs_div_eur)
    div_taxable_ratio = (
        (div_after_tfs_eur / div_gross_eur)
        if div_gross_eur > 0
        else (1.0 - DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    )
    div_share_of_cap = (
        min(1.0, div_after_tfs_eur / cap_after_tfs_pre_etf_loss_eur)
        if cap_after_tfs_pre_etf_loss_eur > 0
        else 0.0
    )
    cg_int_share_of_cap = (
        max(0.0, 1.0 - div_share_of_cap) if cap_after_tfs_pre_etf_loss_eur > 0 else 0.0
    )
    gkv_ded = _round_currency(max(0.0, float(gkv_sonderausgaben_eur or 0.0)))
    wp = _compute_de_wages_and_progression_eur(
        de_wages_usd,
        de_wages_gross_eur,
        de_progression_income_usd,
        usd_to_eur_rate,
    )
    wages_taxable_eur = wp["wages_taxable_eur"]
    progression_net_eur = wp["progression_net_eur"]
    gen_prog_eur = _round_currency(wages_taxable_eur + se_eur)

    # Coupled fixed-point loop
    net_us_div_tax_usd = us_tax_on_de_div_usd
    prev_de_net_eur: Optional[float] = None
    converged = False
    iterations = 0

    de_applied_method = "tax_free"
    de_gross_tax_eur = 0.0
    de_us_credit_applied_eur = 0.0
    de_net_tax_eur = 0.0
    ftc_se_applied_usd = 0.0
    ftc_cg_int_applied_usd = 0.0
    ftc_div_applied_usd = 0.0
    ftc_carryforward_headroom_usd = 0.0

    for it in range(1, DE_US_COUPLED_MAX_ITERATIONS + 1):
        iterations = it
        creditable_us_div_usd = min(
            net_us_div_tax_usd, DE_US_TREATY_WITHHOLDING_RATE * de_div_usd
        )
        us_credit_max_eur = _round_currency(
            creditable_us_div_usd * usd_to_eur_rate * div_taxable_ratio
        )

        # Option A: Abgeltungsteuer on capital income + Progressive § 32a on wages & SE
        abg_cap_est = _round_currency(cap_taxable_base_eur * DE_ABGELTUNG_RATE)
        abg_cap_soli = calculate_de_soli(abg_cap_est, None)
        se_zve = _round_currency(max(0.0, gen_prog_eur - gkv_ded))
        se_prog = (
            calculate_de_income_tax_32a(
                se_zve, year=year, progression_net_eur=progression_net_eur
            )
            if gen_prog_eur > 0.0
            else {"est_eur": 0.0, "soli_eur": 0.0, "total_eur": 0.0}
        )
        opt_a_gross_est = _round_currency(abg_cap_est + se_prog["est_eur"])
        opt_a_gross_soli = _round_currency(abg_cap_soli + se_prog["soli_eur"])
        opt_a_gross_total = _round_currency(opt_a_gross_est + opt_a_gross_soli)
        opt_a_credit = _round_currency(
            min(us_credit_max_eur, _round_currency(abg_cap_est * div_share_of_cap))
        )
        opt_a_net_cap_est = _round_currency(max(0.0, abg_cap_est - opt_a_credit))
        opt_a_net_cap_soli = calculate_de_soli(opt_a_net_cap_est, None)
        opt_a_net_est = _round_currency(opt_a_net_cap_est + se_prog["est_eur"])
        opt_a_net_soli = _round_currency(opt_a_net_cap_soli + se_prog["soli_eur"])
        opt_a_net_total = _round_currency(opt_a_net_est + opt_a_net_soli)

        # Option B: Günstigerprüfung (capital + wages + SE pooled into Progressive § 32a)
        pooled_zve = _round_currency(
            max(0.0, cap_taxable_base_eur + gen_prog_eur - gkv_ded)
        )
        pooled_prog = calculate_de_income_tax_32a(
            pooled_zve, year=year, progression_net_eur=progression_net_eur
        )
        total_de_base = cap_taxable_base_eur + gen_prog_eur
        cap_share_of_pooled = (
            (cap_taxable_base_eur / total_de_base) if total_de_base > 0 else 0.0
        )
        se_share_of_pooled = (gen_prog_eur / total_de_base) if total_de_base > 0 else 0.0
        opt_b_gross_est = pooled_prog["est_eur"]
        opt_b_gross_soli = pooled_prog["soli_eur"]
        opt_b_gross_total = pooled_prog["total_eur"]
        opt_b_credit = _round_currency(
            min(
                us_credit_max_eur,
                _round_currency(opt_b_gross_est * cap_share_of_pooled * div_share_of_cap),
            )
        )
        opt_b_net_est = _round_currency(max(0.0, opt_b_gross_est - opt_b_credit))
        opt_b_net_soli = calculate_de_soli(
            opt_b_net_est, pooled_prog["soli_freigrenze_eur"]
        )
        opt_b_net_total = _round_currency(opt_b_net_est + opt_b_net_soli)

        if cap_taxable_base_eur <= 0 and gen_prog_eur <= 0:
            de_applied_method = "tax_free"
            de_gross_tax_eur = 0.0
            de_us_credit_applied_eur = 0.0
            de_net_tax_eur = 0.0
            de_net_tax_on_se_eur = 0.0
            de_net_tax_on_cg_int_eur = 0.0
            de_net_tax_on_div_eur = 0.0
        elif (
            cap_taxable_base_eur <= 0
            or opt_b_net_total < opt_a_net_total
            or (
                opt_b_net_total == opt_a_net_total
                and opt_b_gross_total < opt_a_gross_total
            )
        ):
            de_applied_method = "guenstigerpruefung"
            de_gross_tax_eur = opt_b_gross_total
            de_us_credit_applied_eur = _round_currency(
                max(0.0, opt_b_gross_est - opt_b_net_est)
            )
            de_net_tax_eur = opt_b_net_total

            est_se = _round_currency(
                min(opt_b_net_est, opt_b_gross_est * se_share_of_pooled)
            )
            est_cg_int = _round_currency(
                min(
                    max(0.0, opt_b_net_est - est_se),
                    opt_b_gross_est * cap_share_of_pooled * cg_int_share_of_cap,
                )
            )
            est_div = _round_currency(max(0.0, opt_b_net_est - est_se - est_cg_int))
            if opt_b_net_est > 0:
                soli_se = _round_currency(opt_b_net_soli * (est_se / opt_b_net_est))
                soli_cg_int = _round_currency(
                    opt_b_net_soli * (est_cg_int / opt_b_net_est)
                )
                soli_div = _round_currency(max(0.0, opt_b_net_soli - soli_se - soli_cg_int))
            else:
                soli_se, soli_cg_int, soli_div = 0.0, 0.0, 0.0
            de_net_tax_on_se_eur = _round_currency(est_se + soli_se)
            de_net_tax_on_cg_int_eur = _round_currency(est_cg_int + soli_cg_int)
            de_net_tax_on_div_eur = _round_currency(est_div + soli_div)
        else:
            de_applied_method = "abgeltungsteuer"
            de_gross_tax_eur = opt_a_gross_total
            de_us_credit_applied_eur = _round_currency(
                max(0.0, abg_cap_est - opt_a_net_cap_est)
            )
            de_net_tax_eur = opt_a_net_total

            de_net_tax_on_se_eur = se_prog["total_eur"]
            est_cg_int = _round_currency(
                min(opt_a_net_cap_est, abg_cap_est * cg_int_share_of_cap)
            )
            est_div = _round_currency(max(0.0, opt_a_net_cap_est - est_cg_int))
            if opt_a_net_cap_est > 0:
                soli_cg_int = _round_currency(
                    opt_a_net_cap_soli * (est_cg_int / opt_a_net_cap_est)
                )
                soli_div = _round_currency(max(0.0, opt_a_net_cap_soli - soli_cg_int))
            else:
                soli_cg_int, soli_div = 0.0, 0.0
            de_net_tax_on_cg_int_eur = _round_currency(est_cg_int + soli_cg_int)
            de_net_tax_on_div_eur = _round_currency(est_div + soli_div)

        de_net_tax_on_se_usd = _round_currency(de_net_tax_on_se_eur / usd_to_eur_rate)
        de_net_tax_on_cg_int_usd = _round_currency(
            de_net_tax_on_cg_int_eur / usd_to_eur_rate
        )
        de_net_tax_on_div_usd = _round_currency(de_net_tax_on_div_eur / usd_to_eur_rate)

        # US Form 1116 Accrued FTC (3 isolated baskets)
        ftc_se_applied_usd = _round_currency(
            min(de_net_tax_on_se_usd, us_tax_on_se_usd)
        )
        ftc_se_headroom = _round_currency(max(0.0, us_tax_on_se_usd - ftc_se_applied_usd))

        ftc_cg_int_applied_usd = _round_currency(
            min(de_net_tax_on_cg_int_usd, us_tax_on_de_cg_and_int_usd)
        )
        ftc_cg_int_headroom = _round_currency(
            max(0.0, us_tax_on_de_cg_and_int_usd - ftc_cg_int_applied_usd)
        )

        ftc_div_limit_usd = _round_currency(
            max(0.0, us_tax_on_de_div_usd - DE_US_TREATY_WITHHOLDING_RATE * de_div_usd)
        )
        ftc_div_applied_usd = _round_currency(
            min(de_net_tax_on_div_usd, ftc_div_limit_usd)
        )
        ftc_div_headroom = _round_currency(
            max(0.0, ftc_div_limit_usd - ftc_div_applied_usd)
        )

        ftc_carryforward_headroom_usd = _round_currency(
            ftc_se_headroom + ftc_cg_int_headroom + ftc_div_headroom
        )
        new_net_us_div_tax_usd = _round_currency(
            max(0.0, us_tax_on_de_div_usd - ftc_div_applied_usd)
        )

        if (
            abs(new_net_us_div_tax_usd - net_us_div_tax_usd)
            < DE_US_COUPLED_CONVERGENCE_TOL
            and prev_de_net_eur is not None
            and abs(de_net_tax_eur - prev_de_net_eur) < DE_US_COUPLED_CONVERGENCE_TOL
        ):
            converged = True
            net_us_div_tax_usd = new_net_us_div_tax_usd
            break

        net_us_div_tax_usd = new_net_us_div_tax_usd
        prev_de_net_eur = de_net_tax_eur

    us_ftc_applied_usd = _round_currency(
        min(
            us_pre["regular_tax_pre_ftc_usd"],
            ftc_se_applied_usd + ftc_cg_int_applied_usd + ftc_div_applied_usd,
        )
    )
    us_net_regular_tax_usd = _round_currency(
        max(0.0, us_pre["regular_tax_pre_ftc_usd"] - us_ftc_applied_usd)
    )
    us_net_tax_usd = _round_currency(us_net_regular_tax_usd + us_pre["niit_usd"])
    us_net_tax_eur = _round_currency(us_net_tax_usd * usd_to_eur_rate)
    de_net_tax_usd = _round_currency(de_net_tax_eur / usd_to_eur_rate)

    total_tax_usd = _round_currency(us_net_tax_usd + de_net_tax_usd)
    total_tax_eur = _round_currency(us_net_tax_eur + de_net_tax_eur)
    total_statutory_usd = _round_currency(total_tax_usd + gkv_total_assessed_usd)
    total_statutory_eur = _round_currency(total_tax_eur + gkv_total_assessed_eur)

    return {
        "us_net_tax_usd": us_net_tax_usd,
        "us_net_tax_eur": us_net_tax_eur,
        "us_gross_tax_usd": us_pre["gross_tax_usd"],
        "us_ftc_applied_usd": us_ftc_applied_usd,
        "us_niit_usd": us_pre["niit_usd"],
        "us_preferential_tax_usd": us_pre["preferential_tax_usd"],
        "us_ordinary_tax_usd": us_pre["ordinary_tax_usd"],
        "us_marginal_ordinary_rate": us_pre["marginal_ordinary_rate"],
        "us_marginal_preferential_rate": us_pre["marginal_preferential_rate"],
        "us_carryforward_headroom_usd": ftc_carryforward_headroom_usd,
        "de_applied_method": de_applied_method,
        "de_gross_tax_eur": de_gross_tax_eur,
        "de_us_credit_applied_eur": de_us_credit_applied_eur,
        "de_net_tax_eur": de_net_tax_eur,
        "de_net_tax_usd": de_net_tax_usd,
        "de_lohnsteuer_withheld_eur": _round_currency(de_lohnsteuer_withheld_eur),
        "de_remaining_owed_eur": _round_currency(
            max(0.0, de_net_tax_eur - _round_currency(de_lohnsteuer_withheld_eur))
        ),
        "gkv_total_assessed_eur": gkv_total_assessed_eur,
        "gkv_total_assessed_usd": gkv_total_assessed_usd,
        "gkv_remaining_owed_eur": gkv_remaining_owed_eur,
        "gkv_is_at_floor": gkv_is_at_floor,
        "gkv_is_at_cap": gkv_is_at_cap,
        "total_tax_usd": total_tax_usd,
        "total_tax_eur": total_tax_eur,
        "total_statutory_usd": total_statutory_usd,
        "total_statutory_eur": total_statutory_eur,
        "us_cap_loss_deduction_usd": us_cap_loss_deduction_usd,
        "us_cap_loss_carryforward_usd": us_cap_loss_carryforward_usd,
        "de_stock_loss_used_usd": de_stock_loss_used_usd,
        "de_stock_loss_carryforward_usd": de_stock_loss_carryforward_usd,
        "de_stock_loss_carryforward_eur": de_stock_loss_carryforward_eur,
        "de_etf_loss_used_eur": de_etf_loss_used_eur,
        "de_etf_loss_carryforward_eur": de_etf_loss_carryforward_eur,
        "de_bond_fund_loss_used_eur": de_bond_fund_loss_used_eur,
        "de_bond_fund_loss_carryforward_eur": de_bond_fund_loss_carryforward_eur,
        "converged": converged,
        "iterations": iterations,
    }


def simulate_tax_impact(
    *,
    year: int,
    usd_to_eur_rate: float,
    baseline_us_breakdown: Dict[str, Any],
    baseline_de_breakdown: Dict[str, Any],
    events: list[Dict[str, Any]],
    fx_meta: Optional[Dict[str, Any]] = None,
    de_progression_income_usd: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Model the marginal US tax, German tax, and TK GKV/PV impact of one or more
    incremental income events stacked on top of a year's actual baseline.
    """
    if year < US_TAX_ESTIMATE_MIN_YEAR:
        return None
    if usd_to_eur_rate <= 0:
        raise ValueError("usd_to_eur_rate must be positive")

    base_us_div = max(0.0, float(baseline_us_breakdown.get("dividends", 0.0) or 0.0))
    base_us_cg = max(0.0, float(baseline_us_breakdown.get("capital_gains", 0.0) or 0.0))
    base_us_stcg = base_us_cg * US_STCG_RATIO
    base_us_ltcg = base_us_cg * (1.0 - US_STCG_RATIO)
    base_us_int = max(0.0, float(baseline_us_breakdown.get("interest", 0.0) or 0.0))
    base_us_wages = max(
        0.0, float(baseline_us_breakdown.get("wages_bonus", 0.0) or 0.0)
    )
    de_comp = _resolve_de_income_components(
        None,
        de_breakdown=baseline_de_breakdown or {},
        de_progression_income_usd=de_progression_income_usd,
    )
    assert de_comp is not None
    base_de_etf_div = de_comp["equity_fund_dividends"]
    base_de_zero_tfs_div = de_comp["stock_dividends"] + de_comp["bond_fund_dividends"]
    base_de_etf_cg = de_comp["equity_fund_capital_gains"]
    base_de_stock_cg = de_comp["stock_capital_gains"]
    base_de_bond_fund_cg = de_comp["bond_fund_capital_gains"]
    base_de_prog_usd = de_comp["progression_usd"]
    base_de_wages_usd = de_comp["wages_bonus_usd"]
    base_de_wages_gross_eur = de_comp["wages_bonus_gross_eur"]
    base_de_lohnsteuer_eur = de_comp["lohnsteuer_withheld_eur"]
    gkv_sonderausgaben_eur = DE_GKV_2026_ALREADY_PAID_EUR if year == 2026 else 0.0

    add_us_div = 0.0
    add_us_stcg = 0.0
    add_us_ltcg = 0.0
    add_us_stcl = 0.0
    add_us_ltcl = 0.0
    add_us_int = 0.0
    add_de_se = 0.0
    add_de_etf_div = 0.0
    add_de_etf_cg = 0.0
    add_de_non_etf_cg = 0.0
    add_de_stock_loss = 0.0
    add_de_etf_loss = 0.0
    add_de_bond_fund_cg = 0.0
    add_de_bond_fund_loss = 0.0
    add_de_int = 0.0
    event_total_usd = 0.0
    normalized_events: list[Dict[str, Any]] = []

    for ev in events:
        ev_type = str(ev.get("event_type") or "").strip()
        if ev_type not in SIMULATOR_EVENT_TYPES:
            raise ValueError(f"Unsupported event_type: {ev_type}")
        raw_amount = float(ev.get("amount") if ev.get("amount") is not None else -1.0)
        currency = str(ev.get("currency") or "USD").strip().upper()
        if currency not in ("USD", "EUR"):
            raise ValueError(f"Unsupported currency: {currency}")

        if ev_type in _NEGATIVE_GAIN_TO_LOSS_TYPE and raw_amount < 0:
            ev_type = _NEGATIVE_GAIN_TO_LOSS_TYPE[ev_type]
            amount = abs(raw_amount)
        elif SIMULATOR_EVENT_TYPES[ev_type].get("is_loss"):
            amount = abs(raw_amount)
        else:
            if raw_amount < 0:
                raise ValueError("Event amount must be non-negative")
            amount = raw_amount

        is_loss_event = bool(SIMULATOR_EVENT_TYPES[ev_type].get("is_loss"))
        amount_usd = amount if currency == "USD" else (amount / usd_to_eur_rate)
        amount_eur = amount if currency == "EUR" else (amount * usd_to_eur_rate)
        event_total_usd += (-amount_usd if is_loss_event else amount_usd)

        if ev_type == "stcg_stock":
            add_us_stcg += amount_usd
            add_de_non_etf_cg += amount_usd
        elif ev_type == "ltcg_stock":
            add_us_ltcg += amount_usd
            add_de_non_etf_cg += amount_usd
        elif ev_type == "stcg_etf":
            add_us_stcg += amount_usd
            add_de_etf_cg += amount_usd
        elif ev_type == "ltcg_etf":
            add_us_ltcg += amount_usd
            add_de_etf_cg += amount_usd
        elif ev_type == "stcl_stock":
            add_us_stcl += amount_usd
            add_de_stock_loss += amount_usd
        elif ev_type == "ltcl_stock":
            add_us_ltcl += amount_usd
            add_de_stock_loss += amount_usd
        elif ev_type == "stcl_etf":
            add_us_stcl += amount_usd
            add_de_etf_loss += amount_usd
        elif ev_type == "ltcl_etf":
            add_us_ltcl += amount_usd
            add_de_etf_loss += amount_usd
        elif ev_type == "stcg_bond_fund":
            add_us_stcg += amount_usd
            add_de_bond_fund_cg += amount_usd
        elif ev_type == "ltcg_bond_fund":
            add_us_ltcg += amount_usd
            add_de_bond_fund_cg += amount_usd
        elif ev_type == "stcl_bond_fund":
            add_us_stcl += amount_usd
            add_de_bond_fund_loss += amount_usd
        elif ev_type == "ltcl_bond_fund":
            add_us_ltcl += amount_usd
            add_de_bond_fund_loss += amount_usd
        elif ev_type == "us_etf_dividends":
            add_us_div += amount_usd
            add_de_etf_div += amount_usd
        elif ev_type == "interest":
            add_us_int += amount_usd
            add_de_int += amount_usd
        elif ev_type == "de_self_employment":
            add_de_se += amount_usd

        normalized_events.append(
            {
                "event_type": ev_type,
                "label": SIMULATOR_EVENT_TYPES[ev_type]["label"],
                "amount": _round_currency(-amount if is_loss_event else amount),
                "currency": currency,
                "amount_usd": _round_currency(
                    -amount_usd if is_loss_event else amount_usd
                ),
                "amount_eur": _round_currency(
                    -amount_eur if is_loss_event else amount_eur
                ),
            }
        )

    event_total_usd = _round_currency(event_total_usd)
    event_total_eur = _round_currency(event_total_usd * usd_to_eur_rate)

    baseline = _evaluate_tax_and_gkv_scenario(
        year=year,
        usd_to_eur_rate=usd_to_eur_rate,
        us_dividends_usd=base_us_div,
        us_stcg_usd=base_us_stcg,
        us_ltcg_usd=base_us_ltcg,
        us_interest_usd=base_us_int,
        us_wages_bonus_usd=base_us_wages,
        de_self_employment_usd=0.0,
        de_etf_dividends_usd=base_de_etf_div,
        de_etf_cg_usd=base_de_etf_cg,
        de_non_etf_cg_usd=base_de_stock_cg,
        de_interest_usd=0.0,
        gkv_sonderausgaben_eur=gkv_sonderausgaben_eur,
        de_bond_fund_cg_usd=base_de_bond_fund_cg,
        de_zero_tfs_dividends_usd=base_de_zero_tfs_div,
        de_progression_income_usd=base_de_prog_usd,
        de_wages_bonus_usd=base_de_wages_usd,
        de_wages_gross_eur=base_de_wages_gross_eur,
        de_lohnsteuer_withheld_eur=base_de_lohnsteuer_eur,
        fx_meta=fx_meta,
    )
    projected = _evaluate_tax_and_gkv_scenario(
        year=year,
        usd_to_eur_rate=usd_to_eur_rate,
        us_dividends_usd=base_us_div + add_us_div,
        us_stcg_usd=base_us_stcg + add_us_stcg,
        us_ltcg_usd=base_us_ltcg + add_us_ltcg,
        us_interest_usd=base_us_int + add_us_int,
        us_wages_bonus_usd=base_us_wages,
        de_self_employment_usd=add_de_se,
        de_etf_dividends_usd=base_de_etf_div + add_de_etf_div,
        de_etf_cg_usd=base_de_etf_cg + add_de_etf_cg,
        de_non_etf_cg_usd=base_de_stock_cg + add_de_non_etf_cg,
        de_interest_usd=add_de_int,
        gkv_sonderausgaben_eur=gkv_sonderausgaben_eur,
        us_stcl_usd=add_us_stcl,
        us_ltcl_usd=add_us_ltcl,
        de_stock_loss_usd=add_de_stock_loss,
        de_etf_loss_usd=add_de_etf_loss,
        de_bond_fund_cg_usd=base_de_bond_fund_cg + add_de_bond_fund_cg,
        de_bond_fund_loss_usd=add_de_bond_fund_loss,
        de_zero_tfs_dividends_usd=base_de_zero_tfs_div,
        de_progression_income_usd=base_de_prog_usd,
        de_wages_bonus_usd=base_de_wages_usd,
        de_wages_gross_eur=base_de_wages_gross_eur,
        de_lohnsteuer_withheld_eur=base_de_lohnsteuer_eur,
        fx_meta=fx_meta,
    )

    delta_keys = [
        "us_net_tax_usd",
        "us_net_tax_eur",
        "us_gross_tax_usd",
        "us_ftc_applied_usd",
        "us_niit_usd",
        "us_preferential_tax_usd",
        "de_net_tax_eur",
        "de_net_tax_usd",
        "de_gross_tax_eur",
        "de_us_credit_applied_eur",
        "gkv_total_assessed_eur",
        "gkv_total_assessed_usd",
        "gkv_remaining_owed_eur",
        "total_tax_usd",
        "total_tax_eur",
        "total_statutory_usd",
        "total_statutory_eur",
    ]
    delta = {k: _round_currency(projected[k] - baseline[k]) for k in delta_keys}

    event_abs_usd = abs(event_total_usd)
    is_net_loss = event_total_usd < 0
    if event_abs_usd > 0:
        marginal_us_rate_pct = round(
            (delta["us_net_tax_usd"] / event_abs_usd) * 100.0, 2
        )
        marginal_de_rate_pct = round(
            (delta["de_net_tax_usd"] / event_abs_usd) * 100.0, 2
        )
        marginal_gkv_rate_pct = round(
            (delta["gkv_total_assessed_usd"] / event_abs_usd) * 100.0, 2
        )
        marginal_total_rate_pct = round(
            (delta["total_statutory_usd"] / event_abs_usd) * 100.0, 2
        )
        tax_shield_pct = (
            round((-delta["total_statutory_usd"] / event_abs_usd) * 100.0, 2)
            if is_net_loss
            else 0.0
        )
        net_keep_home_usd = (
            _round_currency(event_total_usd - delta["total_statutory_usd"])
            if not is_net_loss
            else 0.0
        )
        net_keep_home_eur = (
            _round_currency(event_total_eur - delta["total_statutory_eur"])
            if not is_net_loss
            else 0.0
        )
        keep_home_pct = (
            round((net_keep_home_usd / event_abs_usd) * 100.0, 2)
            if not is_net_loss
            else 0.0
        )
    else:
        marginal_us_rate_pct = 0.0
        marginal_de_rate_pct = 0.0
        marginal_gkv_rate_pct = 0.0
        marginal_total_rate_pct = 0.0
        tax_shield_pct = 0.0
        net_keep_home_usd = 0.0
        net_keep_home_eur = 0.0
        keep_home_pct = 0.0

    insights: list[str] = []
    if add_de_stock_loss > 0.0:
        if projected["de_stock_loss_carryforward_usd"] > 0.0:
            insights.append(
                f"Aktienverlusttopf (§ 20 Abs. 6 Satz 4 EStG): ${projected['de_stock_loss_carryforward_usd']:,.2f} "
                f"(€{projected['de_stock_loss_carryforward_eur']:,.2f}) of stock loss exceeded your {year} stock gains "
                "and cannot offset ETF dividends, interest, or self-employment profit in 2026 — it carries forward "
                "(BVerfG Az. 2 BvL 3/21 reform pending through Dec 31, 2027)."
            )
        elif projected["de_stock_loss_used_usd"] > 0.0:
            insights.append(
                f"Aktienverlusttopf (§ 20 Abs. 6 Satz 4 EStG): Full ${projected['de_stock_loss_used_usd']:,.2f} "
                f"individual stock loss offset your {year} stock gains in Germany at 0% Teilfreistellung."
            )
    if add_de_etf_loss > 0.0:
        if projected["de_etf_loss_carryforward_eur"] > 0.0:
            insights.append(
                f"ETF Loss (Sonstiger Verlusttopf, 30% TFS): €{projected['de_etf_loss_used_eur']:,.2f} (70% tax-effective) "
                f"offset your {year} German capital income; €{projected['de_etf_loss_carryforward_eur']:,.2f} carries forward."
            )
        else:
            insights.append(
                f"ETF Loss (Sonstiger Verlusttopf, 30% TFS): €{projected['de_etf_loss_used_eur']:,.2f} (70% tax-effective) "
                "offset your German capital income (including ETF dividends & interest)."
            )
    if add_de_bond_fund_loss > 0.0:
        if projected["de_bond_fund_loss_carryforward_eur"] > 0.0:
            insights.append(
                f"Bond / Non-Equity Fund Loss (Sonstiger Verlusttopf, 0% TFS): €{projected['de_bond_fund_loss_used_eur']:,.2f} "
                f"(100% effective) offset your {year} German capital income including ETF dividends, interest & TK GKV; "
                f"€{projected['de_bond_fund_loss_carryforward_eur']:,.2f} carries forward. Watch monthly DRIP for US wash sales."
            )
        else:
            insights.append(
                f"Bond / Non-Equity Fund Loss (Sonstiger Verlusttopf, 0% TFS): Full €{projected['de_bond_fund_loss_used_eur']:,.2f} "
                "(100% effective) offset your German capital income including ETF dividends, interest & TK GKV. "
                "Watch monthly DRIP payouts for US wash sales."
            )
    if projected["us_cap_loss_deduction_usd"] > 0.0:
        cf_note = (
            f" The remaining ${projected['us_cap_loss_carryforward_usd']:,.2f} carries forward to {year + 1}+."
            if projected["us_cap_loss_carryforward_usd"] > 0.0
            else ""
        )
        insights.append(
            f"US $3,000 Capital Loss Cap (IRC § 1211(b)): ${projected['us_cap_loss_deduction_usd']:,.2f} "
            f"deducts against your US ordinary income this year.{cf_note}"
        )
    if add_us_stcl + add_us_ltcl > 0.0:
        insights.append(
            "US Wash Sale Rule (IRC § 1091): Avoid repurchasing the same or a substantially identical security "
            "within 30 days before or after selling at a loss, or the US loss is disallowed."
        )
    if (
        delta["us_preferential_tax_usd"] > 0.005
        and add_us_ltcg == 0.0
        and add_us_div == 0.0
    ):
        insights.append(
            "US Qualified Dividend Bump Zone: This ordinary income pushed existing Qualified Dividends "
            f"out of the 0% bracket into 15%, adding ${delta['us_preferential_tax_usd']:,.2f} to your US preferential tax."
        )
    if baseline["de_applied_method"] != projected["de_applied_method"]:
        method_labels = {
            "tax_free": "Tax-Free",
            "guenstigerpruefung": "Günstigerprüfung (§ 32a)",
            "abgeltungsteuer": "Abgeltungsteuer (26.375%)",
        }
        b_lbl = method_labels.get(
            baseline["de_applied_method"], baseline["de_applied_method"]
        )
        p_lbl = method_labels.get(
            projected["de_applied_method"], projected["de_applied_method"]
        )
        insights.append(
            f"German Tax Regime Switch: This event moves you from {b_lbl} to {p_lbl}."
        )
    if projected["gkv_is_at_cap"]:
        if delta["gkv_total_assessed_eur"] == 0.0:
            insights.append(
                "TK Health Ins. BBG Cap: Your baseline is already at the €5,812.50/mo cap — marginal GKV + PV is 0%."
            )
        else:
            insights.append(
                "TK Health Ins. BBG Cap Reached: These events push you up to the €5,812.50/mo cap, limiting extra GKV + PV."
            )
    elif projected["gkv_is_at_floor"] and delta["gkv_total_assessed_eur"] == 0.0:
        insights.append(
            "TK Health Ins. Floor: You remain at the €1,318.33/mo minimum contribution base — marginal GKV + PV is 0%."
        )
    if delta["us_niit_usd"] > 0.0:
        insights.append(
            f"NIIT Triggered: 3.8% Net Investment Income Tax adds ${delta['us_niit_usd']:,.2f} (not offsettable by Form 1116 FTC)."
        )
    if add_de_se > 0.0:
        insights.append(
            "German Self-Employment: Taxed strictly under progressive § 32a EStG in Germany (never 25% Abgeltungsteuer), "
            "exempt from US SE tax under the US–Germany Totalization Agreement, and credited on a separate Form 1116 General Category basket."
        )
    if delta["gkv_total_assessed_eur"] > 0.0:
        insights.append(
            f"GKV Deduction Timing: Extra TK GKV/PV assessed (€{delta['gkv_total_assessed_eur']:,.2f}) is deductible as "
            "Sonderausgaben in the year actually paid (§ 11 EStG), not retroactively in this tax year."
        )

    return {
        "tax_year": year,
        "usd_to_eur_rate": round(float(usd_to_eur_rate), 6),
        "fx_start_date": (fx_meta or {}).get("start_date"),
        "fx_end_date": (fx_meta or {}).get("end_date"),
        "fx_days": (fx_meta or {}).get("days_count"),
        "fx_source": (fx_meta or {}).get("source", "frankfurter_annual_avg"),
        "fx_is_fallback": bool((fx_meta or {}).get("is_fallback", False)),
        "events": normalized_events,
        "event_total_usd": event_total_usd,
        "event_total_eur": event_total_eur,
        "baseline": baseline,
        "projected": projected,
        "delta": delta,
        "marginal_us_rate_pct": marginal_us_rate_pct,
        "marginal_de_rate_pct": marginal_de_rate_pct,
        "marginal_gkv_rate_pct": marginal_gkv_rate_pct,
        "marginal_total_rate_pct": marginal_total_rate_pct,
        "is_net_loss": is_net_loss,
        "tax_shield_pct": tax_shield_pct,
        "us_cap_loss_deduction_usd": projected["us_cap_loss_deduction_usd"],
        "us_cap_loss_carryforward_usd": projected["us_cap_loss_carryforward_usd"],
        "de_stock_loss_used_usd": projected["de_stock_loss_used_usd"],
        "de_stock_loss_carryforward_usd": projected["de_stock_loss_carryforward_usd"],
        "de_stock_loss_carryforward_eur": projected["de_stock_loss_carryforward_eur"],
        "de_etf_loss_used_eur": projected["de_etf_loss_used_eur"],
        "de_etf_loss_carryforward_eur": projected["de_etf_loss_carryforward_eur"],
        "de_bond_fund_loss_used_eur": projected["de_bond_fund_loss_used_eur"],
        "de_bond_fund_loss_carryforward_eur": projected[
            "de_bond_fund_loss_carryforward_eur"
        ],
        "net_keep_home_usd": net_keep_home_usd,
        "net_keep_home_eur": net_keep_home_eur,
        "keep_home_pct": keep_home_pct,
        "insights": insights,
    }


def calculate_us_residency_comparison(
    *,
    year: int,
    usd_to_eur_rate: float,
    baseline_us_breakdown: Dict[str, Any],
    baseline_de_breakdown: Optional[Dict[str, Any]] = None,
    de_progression_income_usd: float = 0.0,
    state_code: str = "none",
    custom_state_rate_pct: float = 0.0,
    us_health_insurance_usd: float = 0.0,
    qualified_dividend_ratio: float = US_QUALIFIED_DIVIDEND_RATIO,
    stcg_ratio: float = US_STCG_RATIO,
    include_wages_bonus: bool = True,
    fx_meta: Optional[Dict[str, Any]] = None,
    coupled_baseline: Optional[Dict[str, Any]] = None,
    de_gkv_baseline: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Compare a hypothetical US-resident tax & health insurance burden against the
    actual Germany-resident coupled US/DE/TK GKV burden for years >= 2026.
    Automatically falls back to the latest configured statutory brackets for 2027+.
    """
    if year < US_TAX_ESTIMATE_MIN_YEAR:
        return None
    if usd_to_eur_rate <= 0:
        raise ValueError("usd_to_eur_rate must be positive")
    health_usd_raw = float(us_health_insurance_usd)
    if health_usd_raw < 0.0:
        raise ValueError("us_health_insurance_usd must be non-negative")
    qd_ratio = float(qualified_dividend_ratio)
    if qd_ratio < 0.0 or qd_ratio > 1.0:
        raise ValueError("qualified_dividend_ratio must be between 0 and 1")
    stcg_r = float(stcg_ratio)
    if stcg_r < 0.0 or stcg_r > 1.0:
        raise ValueError("stcg_ratio must be between 0 and 1")

    us_div = max(0.0, float((baseline_us_breakdown or {}).get("dividends", 0.0) or 0.0))
    us_cg = max(0.0, float((baseline_us_breakdown or {}).get("capital_gains", 0.0) or 0.0))
    us_int = max(0.0, float((baseline_us_breakdown or {}).get("interest", 0.0) or 0.0))
    us_wages = max(0.0, float((baseline_us_breakdown or {}).get("wages_bonus", 0.0) or 0.0))
    res_wages_usd = us_wages if include_wages_bonus else 0.0

    # 1. Hypothetical US Resident calculation
    us_pre = calculate_us_pre_ftc_tax(
        year=year,
        dividends_usd=us_div,
        capital_gains_usd=us_cg,
        interest_usd=us_int,
        wages_bonus_usd=res_wages_usd,
        qualified_dividend_ratio=qd_ratio,
        stcg_ratio=stcg_r,
    )
    assert us_pre is not None

    state_res = calculate_us_state_tax(
        gross_income_usd=us_pre["gross_income_usd"],
        total_taxable_income_usd=us_pre["total_taxable_income_usd"],
        year=year,
        state_code=state_code,
        custom_state_rate_pct=custom_state_rate_pct,
    )

    us_tariff_year = us_pre["tariff_year"]
    zero_pct_qd_threshold_usd = float(
        _US_TAX_PARAMS[us_tariff_year]["preferential_brackets"][0][0]
    )
    zero_pct_qd_headroom_usd = _round_currency(
        max(0.0, zero_pct_qd_threshold_usd - us_pre["total_taxable_income_usd"])
    )

    us_gross_usd = us_pre["gross_income_usd"]
    us_fed_tax_usd = us_pre["gross_tax_usd"]
    us_fed_tax_eur = _round_currency(us_fed_tax_usd * usd_to_eur_rate)
    us_state_tax_usd = state_res["state_tax_usd"]
    us_state_tax_eur = _round_currency(us_state_tax_usd * usd_to_eur_rate)
    us_total_tax_usd = _round_currency(us_fed_tax_usd + us_state_tax_usd)
    us_total_tax_eur = _round_currency(us_total_tax_usd * usd_to_eur_rate)
    us_health_usd = _round_currency(health_usd_raw)
    us_health_eur = _round_currency(us_health_usd * usd_to_eur_rate)
    us_total_stat_usd = _round_currency(us_total_tax_usd + us_health_usd)
    us_total_stat_eur = _round_currency(us_total_stat_usd * usd_to_eur_rate)
    us_fed_eff_rate = (
        round((us_fed_tax_usd / us_gross_usd) * 100.0, 2) if us_gross_usd > 0 else 0.0
    )
    us_tax_eff_rate = (
        round((us_total_tax_usd / us_gross_usd) * 100.0, 2) if us_gross_usd > 0 else 0.0
    )
    us_stat_eff_rate = (
        round((us_total_stat_usd / us_gross_usd) * 100.0, 2) if us_gross_usd > 0 else 0.0
    )

    # 2. Germany Resident baseline (apples-to-apples QD & STCG ratios)
    de_bd_dict = baseline_de_breakdown if isinstance(baseline_de_breakdown, dict) else {}
    if de_gkv_baseline is not None:
        gkv_est = de_gkv_baseline
    else:
        gkv_est = calculate_de_gkv_liability(
            None,
            year=year,
            usd_to_eur_rate=usd_to_eur_rate,
            fx_meta=fx_meta,
            de_breakdown=de_bd_dict,
        )

    can_reuse_coupled = (
        coupled_baseline is not None
        and abs(qd_ratio - US_QUALIFIED_DIVIDEND_RATIO) < 1e-9
        and abs(stcg_r - US_STCG_RATIO) < 1e-9
    )
    if can_reuse_coupled:
        coupled = coupled_baseline
    else:
        coupled = calculate_coupled_us_de_taxes(
            year=year,
            usd_to_eur_rate=usd_to_eur_rate,
            us_dividends_usd=us_div,
            us_capital_gains_usd=us_cg,
            us_interest_usd=us_int,
            us_wages_bonus_usd=us_wages,
            gkv_sonderausgaben_eur=(
                gkv_est["already_paid_eur"] if gkv_est else 0.0
            ),
            de_gkv_assessed_eur=(
                gkv_est["total_assessed_eur"] if gkv_est else 0.0
            ),
            de_gkv_remaining_owed_eur=(
                gkv_est["remaining_owed_eur"] if gkv_est else 0.0
            ),
            de_gkv_already_paid_eur=(
                gkv_est["already_paid_eur"] if gkv_est else 0.0
            ),
            fx_meta=fx_meta,
            qualified_dividend_ratio=qd_ratio,
            stcg_ratio=stcg_r,
            de_breakdown=de_bd_dict,
            de_progression_income_usd=de_progression_income_usd,
        )
    assert coupled is not None

    de_us_est = coupled["us_tax_estimate"]
    de_tax_est = coupled["de_tax_estimate"]
    de_comb = coupled["combined_tax_summary"]

    de_gross_usd = de_us_est["gross_income_usd"]
    de_us_net_tax_usd = de_us_est["net_tax_usd"]
    de_us_net_tax_eur = de_us_est["net_tax_eur"]
    de_us_ftc_applied_usd = de_us_est["ftc_applied_usd"]
    de_net_tax_eur = de_tax_est["net_tax_eur"]
    de_net_tax_usd = de_tax_est["net_tax_usd"]
    de_applied_method = de_tax_est["applied_method"]
    de_tariff_year = int(de_tax_est.get("tariff_year") or year)
    de_total_tax_usd = de_comb["total_tax_usd"]
    de_total_tax_eur = de_comb["total_tax_eur"]
    de_tax_eff_rate = de_comb["combined_effective_rate"]
    gkv_assessed_eur = de_comb["de_gkv_assessed_eur"]
    gkv_assessed_usd = de_comb["de_gkv_assessed_usd"]
    gkv_coverage_label = (
        gkv_est["coverage_period_label"] if gkv_est else f"Jan 1 – Dec 31, {year}"
    )
    gkv_is_partial_year = bool(gkv_est["is_partial_year"]) if gkv_est else False
    gkv_config_year = int((gkv_est or {}).get("config_year") or year)
    de_total_stat_usd = de_comb["total_tax_and_gkv_usd"]
    de_total_stat_eur = de_comb["total_tax_and_gkv_eur"]
    de_stat_eff_rate = de_comb["statutory_effective_rate"]
    de_prog_usd = _round_currency(max(0.0, float(de_progression_income_usd or 0.0)))

    # 3. Deltas (positive = US resident pays less)
    income_tax_savings_usd = _round_currency(de_total_tax_usd - us_total_tax_usd)
    income_tax_savings_eur = _round_currency(de_total_tax_eur - us_total_tax_eur)
    income_tax_rate_diff_pp = round(de_tax_eff_rate - us_tax_eff_rate, 2)
    total_burden_savings_usd = _round_currency(de_total_stat_usd - us_total_stat_usd)
    total_burden_savings_eur = _round_currency(de_total_stat_eur - us_total_stat_eur)
    total_burden_rate_diff_pp = round(de_stat_eff_rate - us_stat_eff_rate, 2)

    using_fallback_tariffs = bool(
        us_tariff_year < year
        or de_tariff_year < year
        or gkv_config_year < year
        or state_res["state_tariff_year"] < year
    )

    insights: list[str] = []
    if us_pre["preferential_tax_usd"] == 0.0 and us_pre["taxable_preferential_usd"] > 0.0:
        insights.append(
            f"0% US Qualified Dividend / LTCG Bracket: Your taxable preferential income "
            f"(${us_pre['taxable_preferential_usd']:,.2f}) pays $0 federal tax because total "
            f"taxable income (${us_pre['total_taxable_income_usd']:,.2f}) stays under "
            f"${zero_pct_qd_threshold_usd:,.0f}, leaving ${zero_pct_qd_headroom_usd:,.2f} of 0% headroom."
        )
    elif us_pre["preferential_tax_usd"] > 0.0:
        pref_pct = int(round(us_pre["marginal_preferential_rate"] * 100))
        insights.append(
            f"Preferential Bracket Reached: Qualified dividends / LTCG above "
            f"${zero_pct_qd_threshold_usd:,.0f} reach the {pref_pct}% federal rate, adding "
            f"${us_pre['preferential_tax_usd']:,.2f} in preferential tax."
        )
    if de_prog_usd > 0.0:
        insights.append(
            f"German § 32b Progressionsvorbehalt: ${de_prog_usd:,.2f} of German Unemployment Income "
            "raises your German tax bracket rate (with no US equivalent)."
        )
    gkv_note_prefix = (
        f"Partial-Year TK GKV ({gkv_coverage_label})"
        if gkv_is_partial_year
        else f"Full-Year TK GKV ({gkv_coverage_label})"
    )
    if us_health_usd == 0.0:
        insights.append(
            f"{gkv_note_prefix}: German column includes ${gkv_assessed_usd:,.2f} (€{gkv_assessed_eur:,.2f}) "
            "of TK GKV + PV. Enter an estimated annual US ACA premium above for an apples-to-apples healthcare comparison."
        )
    else:
        insights.append(
            f"Health Insurance Included: Compares ${us_health_usd:,.2f} US ACA premium against "
            f"${gkv_assessed_usd:,.2f} (€{gkv_assessed_eur:,.2f}) {gkv_note_prefix.lower()}."
        )
    if using_fallback_tariffs:
        insights.append(
            f"{year} statutory tables are not yet published — using {us_tariff_year} IRS, "
            f"{de_tariff_year} German § 32a, and {gkv_config_year} TK GKV parameters."
        )

    return {
        "tax_year": year,
        "usd_to_eur_rate": round(float(usd_to_eur_rate), 6),
        "fx_start_date": (fx_meta or {}).get("start_date"),
        "fx_end_date": (fx_meta or {}).get("end_date"),
        "fx_days": (fx_meta or {}).get("days_count"),
        "fx_source": (fx_meta or {}).get("source", "frankfurter_annual_avg"),
        "fx_is_fallback": bool((fx_meta or {}).get("is_fallback", False)),
        "using_fallback_tariffs": using_fallback_tariffs,
        "assumptions": {
            "state_code": state_res["state_code"],
            "state_label": state_res["state_label"],
            "custom_state_rate_pct": _round_currency(float(custom_state_rate_pct)),
            "us_health_insurance_usd": us_health_usd,
            "qualified_dividend_ratio": round(qd_ratio, 4),
            "stcg_ratio": round(stcg_r, 4),
            "include_wages_bonus": bool(include_wages_bonus),
            "has_wages_bonus": us_wages > 0.0,
            "wages_bonus_usd": _round_currency(us_wages),
        },
        "us_resident": {
            "tariff_year": us_tariff_year,
            "state_tariff_year": state_res["state_tariff_year"],
            "state_code": state_res["state_code"],
            "state_label": state_res["state_label"],
            "gross_income_usd": us_gross_usd,
            "standard_deduction_usd": us_pre["standard_deduction_usd"],
            "taxable_ordinary_usd": us_pre["taxable_ordinary_usd"],
            "taxable_preferential_usd": us_pre["taxable_preferential_usd"],
            "total_taxable_income_usd": us_pre["total_taxable_income_usd"],
            "zero_pct_qd_threshold_usd": zero_pct_qd_threshold_usd,
            "zero_pct_qd_headroom_usd": zero_pct_qd_headroom_usd,
            "ordinary_tax_usd": us_pre["ordinary_tax_usd"],
            "preferential_tax_usd": us_pre["preferential_tax_usd"],
            "niit_usd": us_pre["niit_usd"],
            "marginal_ordinary_rate": us_pre["marginal_ordinary_rate"],
            "marginal_preferential_rate": us_pre["marginal_preferential_rate"],
            "federal_tax_usd": us_fed_tax_usd,
            "federal_tax_eur": us_fed_tax_eur,
            "federal_effective_rate_pct": us_fed_eff_rate,
            "state_taxable_income_usd": state_res["taxable_income_usd"],
            "state_tax_usd": us_state_tax_usd,
            "state_tax_eur": us_state_tax_eur,
            "state_effective_rate_pct": state_res["effective_rate_pct"],
            "total_tax_usd": us_total_tax_usd,
            "total_tax_eur": us_total_tax_eur,
            "total_tax_effective_rate_pct": us_tax_eff_rate,
            "health_insurance_usd": us_health_usd,
            "health_insurance_eur": us_health_eur,
            "total_statutory_usd": us_total_stat_usd,
            "total_statutory_eur": us_total_stat_eur,
            "total_statutory_effective_rate_pct": us_stat_eff_rate,
        },
        "de_resident": {
            "de_tariff_year": de_tariff_year,
            "gkv_config_year": gkv_config_year,
            "gross_income_usd": de_gross_usd,
            "us_net_tax_usd": de_us_net_tax_usd,
            "us_net_tax_eur": de_us_net_tax_eur,
            "us_ftc_applied_usd": de_us_ftc_applied_usd,
            "de_net_tax_eur": de_net_tax_eur,
            "de_net_tax_usd": de_net_tax_usd,
            "de_applied_method": de_applied_method,
            "total_tax_usd": de_total_tax_usd,
            "total_tax_eur": de_total_tax_eur,
            "total_tax_effective_rate_pct": de_tax_eff_rate,
            "gkv_assessed_eur": gkv_assessed_eur,
            "gkv_assessed_usd": gkv_assessed_usd,
            "gkv_coverage_label": gkv_coverage_label,
            "gkv_is_partial_year": gkv_is_partial_year,
            "total_statutory_usd": de_total_stat_usd,
            "total_statutory_eur": de_total_stat_eur,
            "total_statutory_effective_rate_pct": de_stat_eff_rate,
            "progression_income_usd": de_prog_usd,
        },
        "comparison": {
            "income_tax_savings_usd": income_tax_savings_usd,
            "income_tax_savings_eur": income_tax_savings_eur,
            "income_tax_rate_diff_pp": income_tax_rate_diff_pp,
            "total_burden_savings_usd": total_burden_savings_usd,
            "total_burden_savings_eur": total_burden_savings_eur,
            "total_burden_rate_diff_pp": total_burden_rate_diff_pp,
        },
        "insights": insights,
    }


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


DEFAULT_TRANSACTION_PAGE_CONCURRENCY = 4


async def _retry_monarch_call(func, *args, max_retries=4, initial_delay=1.5, **kwargs):
    """Execute a Monarch API call with automatic retries on transient errors."""
    delay = initial_delay
    last_err = None
    func_name = getattr(func, "__name__", str(func))
    offset_ctx = f" (offset={kwargs['offset']})" if "offset" in kwargs else ""
    for attempt in range(1, max_retries + 1):
        try:
            return await func(*args, **kwargs)
        except Exception as e:
            last_err = e
            err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            logger.warning(
                f"Monarch call {func_name}{offset_ctx} attempt {attempt}/{max_retries} failed: {err_detail}. Retrying in {delay:.1f}s..."
            )
            if attempt < max_retries:
                await asyncio.sleep(delay)
                delay *= 2
    raise last_err


async def fetch_and_compute_spending_report(
    mm,
    start_date: str,
    end_date: str,
    include_hidden: bool = False,
    page_concurrency: int = DEFAULT_TRANSACTION_PAGE_CONCURRENCY,
) -> Dict[str, Any]:
    """
    Fetch categories, accounts, cash flow aggregates, and paginated transactions
    from Monarch Money with bounded concurrency and retries, then compute the
    spending report payload.
    """
    # 1. Read Categories, Accounts, and Cash Flow Aggregates concurrently (READ-ONLY)
    t_meta = time.monotonic()
    logger.info(
        f"Fetching categories, accounts, and cashflow ({start_date} to {end_date})..."
    )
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
    by_group_list = cashflow_res.get("byCategoryGroup", [])
    logger.info(
        f"Fetched metadata in {time.monotonic() - t_meta:.2f}s "
        f"({len(categories_map)} categories, {len(accounts_map)} accounts, "
        f"{len(by_group_list)} cashflow groups)"
    )

    # Optionally fetch holdings for DE taxable accounts to classify unknown tickers dynamically
    dynamic_ticker_map: Dict[str, str] = {}
    if hasattr(mm, "get_account_holdings") and callable(
        getattr(mm, "get_account_holdings")
    ):
        de_acc_ids_present = [
            aid for aid in DE_TAXABLE_INCOME_ACCOUNT_IDS if aid in accounts_map
        ]
        if de_acc_ids_present:
            holdings_results = await asyncio.gather(
                *(mm.get_account_holdings(aid) for aid in de_acc_ids_present),
                return_exceptions=True,
            )
            for aid, h_res in zip(de_acc_ids_present, holdings_results):
                if isinstance(h_res, Exception) or not isinstance(h_res, dict):
                    logger.warning(
                        f"Could not fetch holdings for DE account {aid}: {h_res}"
                    )
                    continue
                edges = (
                    (h_res.get("portfolio") or {})
                    .get("aggregateHoldings", {})
                    .get("edges", [])
                )
                for edge in edges or []:
                    node = (edge or {}).get("node") or {}
                    sec = node.get("security") or {}
                    h_list = node.get("holdings") or []
                    h0 = h_list[0] if h_list else {}
                    ticker = sec.get("ticker") or h0.get("ticker")
                    name = sec.get("name") or h0.get("name")
                    sec_type = sec.get("type") or h0.get("type")
                    type_disp = sec.get("typeDisplay") or h0.get("typeDisplay")
                    if ticker:
                        asset_cls = classify_holding_security(
                            ticker=ticker,
                            name=name,
                            sec_type=sec_type,
                            type_display=type_disp,
                        )
                        if asset_cls:
                            dynamic_ticker_map[str(ticker).strip().upper()] = asset_cls

    server_group_aggregates = []
    for item in by_group_list:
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

    # 2. Read Itemized Transactions (READ-ONLY)
    limit = 100
    hidden_filter = None if include_hidden else False

    t_tx_start = time.monotonic()
    logger.info(
        f"Fetching transactions page 1 (offset=0, limit={limit}, "
        f"hidden_from_reports={hidden_filter})..."
    )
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
    total_pages = max(1, math.ceil(total_count / limit)) if total_count > 0 else 1
    logger.info(
        f"Fetched page 1/{total_pages} (offset=0): {len(all_txs)} txs "
        f"(totalCount={total_count}) in {time.monotonic() - t_tx_start:.2f}s"
    )

    if total_count > limit:
        remaining_offsets = list(range(limit, total_count, limit))
        effective_concurrency = max(1, page_concurrency)
        page_sem = asyncio.Semaphore(effective_concurrency)
        completed_pages = 1
        logger.info(
            f"Fetching {len(remaining_offsets)} remaining transaction pages "
            f"(offsets {remaining_offsets[0]}..{remaining_offsets[-1]}, "
            f"concurrency={effective_concurrency})..."
        )

        async def _fetch_page(page_num: int, off: int):
            nonlocal completed_pages
            async with page_sem:
                t_page = time.monotonic()
                res = await _retry_monarch_call(
                    mm.get_transactions,
                    start_date=start_date,
                    end_date=end_date,
                    hidden_from_reports=hidden_filter,
                    limit=limit,
                    offset=off,
                )
                page_txs = res.get("allTransactions", {}).get("results", [])
                completed_pages += 1
                logger.info(
                    f"Fetched page {page_num}/{total_pages} (offset={off}): "
                    f"{len(page_txs)} txs in {time.monotonic() - t_page:.2f}s "
                    f"[{completed_pages}/{total_pages} pages done]"
                )
                return res

        tasks = [
            _fetch_page(idx, off)
            for idx, off in enumerate(remaining_offsets, start=2)
        ]
        pages = await asyncio.gather(*tasks)
        for page in pages:
            all_txs.extend(page.get("allTransactions", {}).get("results", []))
        logger.info(
            f"Finished fetching {len(all_txs)} transactions across {total_pages} pages "
            f"in {time.monotonic() - t_tx_start:.2f}s"
        )

    # 3. Aggregate Calculations
    t_agg = time.monotonic()
    itemized_expense_total = 0.0
    itemized_income_total = 0.0
    itemized_transfers_total = 0.0
    itemized_taxable_earnings_total = 0.0
    itemized_de_taxable_income_total = 0.0
    itemized_de_progression_income_total = 0.0
    de_emp_net_usd = 0.0
    de_emp_noted_net_eur = 0.0
    de_emp_all_have_eur_notes = True
    de_emp_fx_rate_usd_per_eur: Optional[float] = None
    de_emp_primary_amt = -1.0
    taxable_earnings_breakdown = {
        "dividends": 0.0,
        "capital_gains": 0.0,
        "interest": 0.0,
        "wages_bonus": 0.0,
    }
    de_taxable_income_breakdown = {
        "dividends": 0.0,
        "capital_gains": 0.0,
        "equity_fund_dividends": 0.0,
        "bond_fund_dividends": 0.0,
        "stock_dividends": 0.0,
        "equity_fund_capital_gains": 0.0,
        "bond_fund_capital_gains": 0.0,
        "stock_capital_gains": 0.0,
        "wages_bonus": 0.0,
        "wages_bonus_gross_eur": 0.0,
        "lohnsteuer_withheld_eur": 0.0,
    }

    categorized_breakdown = {}
    category_group_breakdown = {}
    category_to_group_map = {}
    category_ids_map: Dict[str, str] = {}
    expense_offset_categories: set[str] = set()
    expense_offset_groups: set[str] = set()
    monthly_breakdown = {}
    monthly_income_breakdown: Dict[str, float] = {}
    monthly_category_group_breakdown = {}
    monthly_categorized_breakdown = {}
    daily_breakdown: Dict[str, float] = {}
    daily_category_group_breakdown: Dict[str, Dict[str, float]] = {}
    daily_categorized_breakdown: Dict[str, Dict[str, float]] = {}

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
                if cat_name_clean in ("dividends", "dividend"):
                    taxable_earnings_breakdown["dividends"] += amount
                elif cat_name_clean in ("capital gains", "capital gain"):
                    taxable_earnings_breakdown["capital_gains"] += amount
                elif cat_name_clean == "interest":
                    taxable_earnings_breakdown["interest"] += amount
                elif cat_name_clean in (
                    "paychecks",
                    "paycheck",
                    "bonus",
                    "bonuses",
                ):
                    taxable_earnings_breakdown["wages_bonus"] += amount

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

        # German § 32b Progressionsvorbehalt (Unemployment Income / ALG I):
        # excluded from US tax and DE taxable/GKV base, used only to set § 32a tax rate.
        if (
            (
                cat_id_str == DE_UNEMPLOYMENT_INCOME_CATEGORY_ID
                or cat_name_clean in DE_UNEMPLOYMENT_INCOME_CATEGORIES
            )
            and not is_credit_card_account(full_acc)
            and (group_type == "income" or amount > 0)
        ):
            itemized_de_progression_income_total += amount

        # German § 19 employment income (N26 Paychecks / Bonus):
        # Monarch records the net deposit after Lohnsteuer withholding.
        if (
            acc_id_str in DE_EMPLOYMENT_ACCOUNT_IDS
            and cat_name_clean in DE_EMPLOYMENT_CATEGORIES
            and (group_type == "income" or amount > 0)
        ):
            de_emp_net_usd += amount
            orig_eur, note_fx = _parse_original_eur_from_notes(tx.get("notes"))
            if orig_eur is not None and orig_eur > 0:
                de_emp_noted_net_eur += orig_eur
                inferred_fx = note_fx if note_fx else (amount / orig_eur)
                if amount > de_emp_primary_amt and inferred_fx > 0:
                    de_emp_primary_amt = amount
                    de_emp_fx_rate_usd_per_eur = inferred_fx
            else:
                de_emp_all_have_eur_notes = False

        if (
            acc_id_str in DE_TAXABLE_INCOME_ACCOUNT_IDS
            and cat_id_str in DE_TAXABLE_INCOME_CATEGORY_IDS
        ):
            itemized_de_taxable_income_total += amount
            asset_bucket = classify_de_investment_transaction(
                tx, full_acc, dynamic_ticker_map
            )
            if cat_id_str == DE_DIVIDENDS_CATEGORY_ID:
                de_taxable_income_breakdown["dividends"] += amount
                de_taxable_income_breakdown[f"{asset_bucket}_dividends"] += amount
            elif cat_id_str == DE_CAPITAL_GAINS_CATEGORY_ID:
                de_taxable_income_breakdown["capital_gains"] += amount
                de_taxable_income_breakdown[f"{asset_bucket}_capital_gains"] += amount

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
            day_key = tx_date[:10] if tx_date and len(tx_date) >= 10 else ""
            if day_key:
                daily_breakdown[day_key] = daily_breakdown.get(day_key, 0.0) + expense_val
                if day_key not in daily_category_group_breakdown:
                    daily_category_group_breakdown[day_key] = {}
                daily_category_group_breakdown[day_key][group_name] = (
                    daily_category_group_breakdown[day_key].get(group_name, 0.0)
                    + expense_val
                )
                if day_key not in daily_categorized_breakdown:
                    daily_categorized_breakdown[day_key] = {}
                daily_categorized_breakdown[day_key][cat_name] = (
                    daily_categorized_breakdown[day_key].get(cat_name, 0.0)
                    + expense_val
                )
        elif group_type == "income" or (
            group_type not in ("expense", "transfer") and amount >= 0
        ):
            itemized_income_total += amount
            monthly_income_breakdown[month_key] = (
                monthly_income_breakdown.get(month_key, 0.0) + amount
            )
        elif group_type == "transfer":
            itemized_transfers_total += amount

    sum_expense = abs(server_sum.get("sumExpense") or 0.0)
    sum_income = server_sum.get("sumIncome") or 0.0
    sum_savings = server_sum.get("savings") or 0.0
    sum_savings_rate = server_sum.get("savingsRate") or 0.0
    cc_fees_vs_benefits = compute_cc_fees_vs_benefits(all_txs, accounts_map)
    logger.info(
        f"Aggregated {len(all_txs)} transactions across {len(categorized_breakdown)} "
        f"categories and {len(monthly_breakdown)} months in {time.monotonic() - t_agg:.2f}s"
    )

    if de_emp_net_usd > 0.0:
        try:
            report_year = int(start_date[:4])
        except (TypeError, ValueError):
            report_year = 0
        de_lohnsteuer_withheld_eur = _round_currency(
            float(DE_LOHNSTEUER_WITHHELD_EUR_BY_YEAR.get(report_year, 0.0))
        )
        if de_emp_fx_rate_usd_per_eur and de_emp_fx_rate_usd_per_eur > 0.0:
            fx_usd_per_eur = de_emp_fx_rate_usd_per_eur
        elif de_emp_noted_net_eur > 0.0:
            fx_usd_per_eur = de_emp_net_usd / de_emp_noted_net_eur
        else:
            fx_usd_per_eur = 1.0 / 0.88
        de_lohnsteuer_withheld_usd = _round_currency(
            de_lohnsteuer_withheld_eur * fx_usd_per_eur
        )
        itemized_taxable_earnings_total += de_lohnsteuer_withheld_usd
        taxable_earnings_breakdown["wages_bonus"] += de_lohnsteuer_withheld_usd
        de_wages_bonus_usd = _round_currency(
            de_emp_net_usd + de_lohnsteuer_withheld_usd
        )
        itemized_de_taxable_income_total += de_wages_bonus_usd
        de_taxable_income_breakdown["wages_bonus"] = de_wages_bonus_usd
        de_taxable_income_breakdown["lohnsteuer_withheld_eur"] = (
            de_lohnsteuer_withheld_eur
        )
        if de_emp_all_have_eur_notes and de_emp_noted_net_eur > 0.0:
            de_taxable_income_breakdown["wages_bonus_gross_eur"] = _round_currency(
                de_emp_noted_net_eur + de_lohnsteuer_withheld_eur
            )

    taxable_earnings_breakdown_rounded = {
        k: _round_currency(v) for k, v in taxable_earnings_breakdown.items()
    }
    rounded_de_progression_income = _round_currency(
        itemized_de_progression_income_total
    )
    de_taxable_income_breakdown_rounded = {
        k: _round_currency(v) for k, v in de_taxable_income_breakdown.items()
    }
    de_taxable_income_breakdown_rounded["progression_income_usd"] = (
        rounded_de_progression_income
    )
    sorted_offset_categories = sorted(expense_offset_categories)
    sorted_offset_groups = sorted(expense_offset_groups)
    rounded_taxable_earnings = round(itemized_taxable_earnings_total, 2)
    rounded_de_taxable_income = round(itemized_de_taxable_income_total, 2)
    monthly_income_rounded = {
        k: _round_currency(v) for k, v in sorted(monthly_income_breakdown.items())
    }
    daily_spending_rounded = {
        k: _round_currency(v) for k, v in sorted(daily_breakdown.items())
    }
    daily_category_groups_rounded = {
        day: {g: _round_currency(v) for g, v in sorted(grp_map.items())}
        for day, grp_map in sorted(daily_category_group_breakdown.items())
    }
    daily_categories_rounded = {
        day: {c: _round_currency(v) for c, v in sorted(cat_map.items())}
        for day, cat_map in sorted(daily_categorized_breakdown.items())
    }

    summary = {
        "total_expense": sum_expense,
        "total_income": sum_income,
        "net_savings": sum_savings,
        "savings_rate": sum_savings_rate,
        "taxable_earnings": rounded_taxable_earnings,
        "de_taxable_income": rounded_de_taxable_income,
        "de_progression_income_usd": rounded_de_progression_income,
        "taxable_earnings_breakdown": taxable_earnings_breakdown_rounded,
        "de_taxable_income_breakdown": de_taxable_income_breakdown_rounded,
        "itemized_expense": itemized_expense_total,
        "itemized_income": itemized_income_total,
        "itemized_transfers": itemized_transfers_total,
        "total_transactions": len(all_txs),
        "category_ids": category_ids_map,
        "expense_offset_categories": sorted_offset_categories,
        "expense_offset_groups": sorted_offset_groups,
        "cc_fees_vs_benefits": cc_fees_vs_benefits,
        "monthly_income": monthly_income_rounded,
        "daily_spending": daily_spending_rounded,
        "daily_category_groups": daily_category_groups_rounded,
        "daily_categories": daily_categories_rounded,
    }

    return {
        "period": {"start_date": start_date, "end_date": end_date},
        "include_hidden": include_hidden,
        "total_transactions": len(all_txs),
        "summary": summary,
        "server_summary": {
            "total_expense": sum_expense,
            "total_income": sum_income,
            "net_savings": sum_savings,
            "savings_rate": sum_savings_rate,
            "taxable_earnings": rounded_taxable_earnings,
            "de_taxable_income": rounded_de_taxable_income,
            "de_progression_income_usd": rounded_de_progression_income,
        },
        "itemized_summary": {
            "total_expense": itemized_expense_total,
            "total_income": itemized_income_total,
            "total_transfers": itemized_transfers_total,
            "taxable_earnings": rounded_taxable_earnings,
            "de_taxable_income": rounded_de_taxable_income,
            "de_progression_income_usd": rounded_de_progression_income,
            "taxable_earnings_breakdown": taxable_earnings_breakdown_rounded,
            "de_taxable_income_breakdown": de_taxable_income_breakdown_rounded,
            "category_ids": category_ids_map,
            "expense_offset_categories": sorted_offset_categories,
            "expense_offset_groups": sorted_offset_groups,
            "cc_fees_vs_benefits": cc_fees_vs_benefits,
            "monthly_income": monthly_income_rounded,
            "daily_spending": daily_spending_rounded,
            "daily_category_groups": daily_category_groups_rounded,
            "daily_categories": daily_categories_rounded,
        },
        "server_group_aggregates": server_group_aggregates,
        "category_groups": category_group_breakdown,
        "category_to_group": category_to_group_map,
        "categories": categorized_breakdown,
        "monthly_spending": monthly_breakdown,
        "monthly_category_groups": monthly_category_group_breakdown,
        "monthly_categories": monthly_categorized_breakdown,
        "daily_spending": daily_spending_rounded,
        "daily_category_groups": daily_category_groups_rounded,
        "daily_categories": daily_categories_rounded,
    }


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
            existing_stmt = (
                select(SpendingReport)
                .where(SpendingReport.year == year)
                .order_by(SpendingReport.updated_at.desc())
            )
            existing_res = await db.execute(existing_stmt)
            existing_report = existing_res.scalars().first()
            if existing_report and existing_report.sync_status == "syncing":
                existing_report.sync_status = "error"
                existing_report.error_message = "No valid Monarch credentials found in database."
                await db.commit()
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
            computed = await fetch_and_compute_spending_report(
                mm,
                start_date=start_date,
                end_date=end_date,
                include_hidden=include_hidden,
            )

            # Update and Commit Report Record
            report.summary = computed["summary"]
            report.category_groups = computed["category_groups"]
            report.categories = computed["categories"]
            report.category_to_group = computed["category_to_group"]
            report.monthly_spending = computed["monthly_spending"]
            report.monthly_category_groups = computed["monthly_category_groups"]
            report.monthly_categories = computed["monthly_categories"]
            now_utc = datetime.now(timezone.utc)
            report.sync_status = "ready"
            report.error_message = None
            report.last_synced_at = now_utc

            await db.commit()
            await db.refresh(report)

            return {
                "status": "success",
                "year": year,
                "summary": report.summary,
                "last_synced_at": format_utc_iso(report.last_synced_at),
                "updated_at": format_utc_iso(report.updated_at),
            }

        except Exception as e:
            logger.error(
                f"Error calculating spending report for {year}: {e}", exc_info=True
            )
            report.sync_status = "error"
            report.error_message = str(e) or type(e).__name__
            await db.commit()
            raise e
