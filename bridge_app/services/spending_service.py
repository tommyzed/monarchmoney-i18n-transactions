import asyncio
import logging
import math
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


def _round_currency(val: float) -> float:
    """Round currency value to 2 decimals and normalize near-zero to avoid -0.0."""
    return 0.0 if abs(val) < 0.005 else round(val, 2)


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


def calculate_de_income_tax_32a(taxable_eur: float, year: int = 2026) -> Dict[str, Any]:
    """Compute statutory German Einkommensteuer (§ 32a EStG Grundtarif, single) and Soli."""
    tariff_year = year if year in _DE_EST_TARIFFS else max(_DE_EST_TARIFFS.keys())
    t = _DE_EST_TARIFFS[tariff_year]
    x = math.floor(max(0.0, float(taxable_eur)))

    if x <= t["grundfreibetrag"]:
        est = 0.0
    elif x <= t["z2_max"]:
        y = (x - t["grundfreibetrag"]) / 10000.0
        est = float(math.floor((t["z2_a"] * y + t["z2_b"]) * y))
    elif x <= t["z3_max"]:
        z = (x - t["z2_max"]) / 10000.0
        est = float(math.floor((t["z3_a"] * z + t["z3_b"]) * z + t["z3_c"]))
    elif x <= t["z4_max"]:
        est = float(math.floor(t["z4_rate"] * x - t["z4_sub"]))
    else:
        est = float(math.floor(t["z5_rate"] * x - t["z5_sub"]))

    soli = calculate_de_soli(est, t["soli_freigrenze"])
    return {
        "tariff_year": tariff_year,
        "taxable_eur_floored": x,
        "est_eur": _round_currency(est),
        "soli_eur": soli,
        "total_eur": _round_currency(est + soli),
        "grundfreibetrag_eur": float(t["grundfreibetrag"]),
        "soli_freigrenze_eur": float(t["soli_freigrenze"]),
    }


def calculate_de_dividend_tax(
    de_taxable_income_usd: Optional[float],
    year: int,
    usd_to_eur_rate: float,
    fx_meta: Optional[Dict[str, Any]] = None,
    gkv_sonderausgaben_eur: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """
    Estimate German dividend tax liability for years >= 2026 assuming 100% equity-ETF
    dividends, single filing status, no church tax, 30% Teilfreistellung, €1,000
    Sparer-Pauschbetrag, optional paid GKV Sonderausgaben (§ 10 Abs. 1 Nr. 3 EStG),
    automatic Günstigerprüfung, and 15% US treaty credit.
    """
    if year < DE_TAX_ESTIMATE_MIN_YEAR or de_taxable_income_usd is None:
        return None
    if usd_to_eur_rate <= 0:
        raise ValueError("usd_to_eur_rate must be positive")

    gross_usd = max(0.0, float(de_taxable_income_usd))
    gross_eur = _round_currency(gross_usd * usd_to_eur_rate)

    tfs_exempt_eur = _round_currency(gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    after_tfs_eur = _round_currency(gross_eur - tfs_exempt_eur)

    spb_eur = DE_SPARER_PAUSCHBETRAG_SINGLE_EUR
    taxable_base_eur = _round_currency(max(0.0, after_tfs_eur - spb_eur))
    gkv_ded = _round_currency(max(0.0, float(gkv_sonderausgaben_eur or 0.0)))
    prog_taxable_base_eur = _round_currency(max(0.0, taxable_base_eur - gkv_ded))

    # Abgeltungsteuer (25% + 5.5% Soli, no Freigrenze; Sonderausgaben not deductible)
    abg_est = _round_currency(taxable_base_eur * DE_ABGELTUNG_RATE)
    abg_soli = calculate_de_soli(abg_est, None)
    abg_total = _round_currency(abg_est + abg_soli)

    # Progressive Einkommensteuer (§ 32a EStG) with GKV Sonderausgaben deduction
    prog = calculate_de_income_tax_32a(prog_taxable_base_eur, year=year)
    prog_est = prog["est_eur"]
    prog_soli = prog["soli_eur"]
    prog_total = prog["total_eur"]

    # Pro-rated 15% US treaty credit on the 70% taxable portion (§ 20 InvStG / § 34c EStG)
    us_credit_rate = round(
        DE_US_TREATY_WITHHOLDING_RATE * (1.0 - DE_EQUITY_ETF_TEILFREISTELLUNG_RATE), 4
    )
    us_credit_max_eur = _round_currency(gross_eur * us_credit_rate)

    abg_net_est = _round_currency(max(0.0, abg_est - us_credit_max_eur))
    abg_net_soli = calculate_de_soli(abg_net_est, None)
    abg_net_total = _round_currency(abg_net_est + abg_net_soli)

    prog_net_est = _round_currency(max(0.0, prog_est - us_credit_max_eur))
    prog_net_soli = calculate_de_soli(prog_net_est, prog["soli_freigrenze_eur"])
    prog_net_total = _round_currency(prog_net_est + prog_net_soli)

    if taxable_base_eur <= 0:
        applied_method = "tax_free"
        gross_est, gross_soli, gross_total = 0.0, 0.0, 0.0
        net_est, net_soli, net_total = 0.0, 0.0, 0.0
    elif prog_total < abg_total:
        applied_method = "guenstigerpruefung"
        gross_est, gross_soli, gross_total = prog_est, prog_soli, prog_total
        net_est, net_soli, net_total = prog_net_est, prog_net_soli, prog_net_total
    else:
        applied_method = "abgeltungsteuer"
        gross_est, gross_soli, gross_total = abg_est, abg_soli, abg_total
        net_est, net_soli, net_total = abg_net_est, abg_net_soli, abg_net_total

    us_credit_applied_eur = _round_currency(max(0.0, gross_est - net_est))
    gross_tax_usd = _round_currency(gross_total / usd_to_eur_rate)
    net_tax_usd = _round_currency(net_total / usd_to_eur_rate)
    gross_effective_rate = (
        round((gross_total / gross_eur) * 100.0, 2) if gross_eur > 0 else 0.0
    )
    net_effective_rate = (
        round((net_total / gross_eur) * 100.0, 2) if gross_eur > 0 else 0.0
    )

    return {
        "tax_year": year,
        "tariff_year": prog["tariff_year"],
        "filing_status": "single",
        "church_tax": False,
        "gross_usd": _round_currency(gross_usd),
        "gross_eur": gross_eur,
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
        "applied_method": applied_method,
        "abgeltung": {
            "est_eur": abg_est,
            "soli_eur": abg_soli,
            "total_eur": abg_total,
            "net_est_eur": abg_net_est,
            "net_soli_eur": abg_net_soli,
            "net_total_eur": abg_net_total,
        },
        "guenstigerpruefung": {
            "taxable_base_eur": prog_taxable_base_eur,
            "est_eur": prog_est,
            "soli_eur": prog_soli,
            "total_eur": prog_total,
            "net_est_eur": prog_net_est,
            "net_soli_eur": prog_net_soli,
            "net_total_eur": prog_net_total,
            "grundfreibetrag_eur": prog["grundfreibetrag_eur"],
            "soli_freigrenze_eur": prog["soli_freigrenze_eur"],
        },
        "gross_est_eur": gross_est,
        "gross_soli_eur": gross_soli,
        "gross_tax_eur": gross_total,
        "gross_tax_usd": gross_tax_usd,
        "gross_effective_rate": gross_effective_rate,
        "us_treaty_credit_rate": us_credit_rate,
        "us_treaty_credit_max_eur": us_credit_max_eur,
        "us_treaty_credit_applied_eur": us_credit_applied_eur,
        "net_est_eur": net_est,
        "net_soli_eur": net_soli,
        "net_tax_eur": net_total,
        "net_tax_usd": net_tax_usd,
        "net_effective_rate": net_effective_rate,
    }


def calculate_de_gkv_liability(
    de_taxable_income_usd: Optional[float],
    year: int,
    usd_to_eur_rate: float,
    fx_meta: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Estimate voluntary German statutory health + long-term care insurance (TK GKV + PV)
    for years >= 2026 assuming 100% equity-ETF dividends, 30% Teilfreistellung, €51
    Werbungskostenpauschale (no Sparer-Pauschbetrag), childless 23+ PV rate, and
    May 6 – Dec 31, 2026 voluntary coverage (Jan 1 – May 5 exempt on ALG I).
    """
    if year < DE_TAX_ESTIMATE_MIN_YEAR or de_taxable_income_usd is None:
        return None
    if usd_to_eur_rate <= 0:
        raise ValueError("usd_to_eur_rate must be positive")

    config_year = year if year in _DE_GKV_CONFIGS else max(_DE_GKV_CONFIGS.keys())
    cfg = _DE_GKV_CONFIGS[config_year]

    kv_rate = round(float(cfg["kv_reduced_rate"]) + float(cfg["kv_zusatz_rate"]), 6)
    pv_rate = float(cfg["pv_rate"])
    combined_rate = round(kv_rate + pv_rate, 6)

    gross_usd = max(0.0, float(de_taxable_income_usd))
    gross_eur = _round_currency(gross_usd * usd_to_eur_rate)

    tfs_exempt_eur = _round_currency(gross_eur * DE_EQUITY_ETF_TEILFREISTELLUNG_RATE)
    after_tfs_eur = _round_currency(gross_eur - tfs_exempt_eur)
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
