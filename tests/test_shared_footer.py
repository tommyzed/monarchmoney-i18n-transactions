import pathlib

import pytest

from bridge_app.main import APP_FOOTER_PLACEHOLDER, _get_shared_footer, _inject_shared_footer

STATIC = pathlib.Path("bridge_app/static")
DASHBOARD_PAGES = ["spending.html", "net_worth.html", "investments.html", "fire.html"]


def test_canonical_footer_is_extracted_from_index():
    footer = _get_shared_footer()
    assert footer.startswith('<footer class="app-footer">')
    assert footer.endswith("</footer>")
    assert "footer-brand" in footer
    assert "v2.13 · " in footer
    assert footer in (STATIC / "index.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("page", DASHBOARD_PAGES)
def test_dashboard_pages_use_placeholder_not_duplicate_footer(page):
    html = (STATIC / page).read_text(encoding="utf-8")
    assert html.count(APP_FOOTER_PLACEHOLDER) == 1
    assert '<footer class="app-footer">' not in html


@pytest.mark.parametrize("page", DASHBOARD_PAGES)
def test_injected_page_contains_index_footer(page):
    html = _inject_shared_footer((STATIC / page).read_text(encoding="utf-8"))
    assert APP_FOOTER_PLACEHOLDER not in html
    assert _get_shared_footer() in html


def test_freshness_pill_shared_module_exists():
    js = (STATIC / "freshness_pill.js").read_text(encoding="utf-8")
    assert "FreshnessPill" in js
    assert "getFreshnessDetails" in js


@pytest.mark.parametrize("page", ["spending.html", "net_worth.html", "investments.html"])
def test_pages_share_freshness_pill_module_without_duplicate_definitions(page):
    html = (STATIC / page).read_text(encoding="utf-8")
    assert '<script src="/freshness_pill.js"></script>' in html
    assert "function getFreshnessDetails(" not in html


def test_investments_page_persists_scope_and_view_preferences():
    html = (STATIC / "investments.html").read_text(encoding="utf-8")
    for key in [
        "STORAGE_KEY_SCOPE",
        "STORAGE_KEY_PERIOD",
        "STORAGE_KEY_BENCHMARK",
        "STORAGE_KEY_COMP_MODE",
        "STORAGE_KEY_DETAIL_MODE",
        "STORAGE_KEY_DETAIL_ACCOUNT",
        "STORAGE_KEY_YIELD_MODE",
        "STORAGE_KEY_YIELD_ACCOUNT",
        "STORAGE_KEY_SORT_COL",
        "STORAGE_KEY_SORT_DIR",
    ]:
        assert f"readSavedPref({key})" in html
        assert f"writeSavedPref({key}" in html
    assert "restoreSavedPreferences();" in html
    assert "ttm_months_count}M history" not in html
    assert 'class="method-pill" title="${escapeHtml(methodTooltip)}"' in html
    assert 'id="refreshModal"' in html
    assert "openRefreshModal();" in html
    assert "startSelectedYearsRefresh()" in html


def test_investments_page_has_refresh_progress_widget():
    html = (STATIC / "investments.html").read_text(encoding="utf-8")
    assert 'id="mainRefreshBanner"' in html
    assert 'class="main-refresh-track"' in html
    assert 'role="progressbar"' in html
    assert 'id="mainRefreshFill"' in html
    assert 'id="mainRefreshCounter"' in html
    assert 'id="mainRefreshYearsChips"' in html
    assert "dismissMainRefreshBanner()" in html
    assert "classifySyncError(" in html
    assert "progress-bar-indeterminate" not in html
    assert "removeAttribute('value')" not in html


def test_investments_multi_account_annual_chart_uses_horizontal_dashed_benchmark_line():
    html = (STATIC / "investments.html").read_text(encoding="utf-8")
    start = html.index("function renderComparisonChart(")
    end = html.index("function renderAccountDetailChart(")
    fn_src = html[start:end]

    assert "benchmarkHorizontalLinesPlugin" in fn_src
    assert "afterDatasetsDraw(chart)" in fn_src
    assert "plugins: [benchmarkHorizontalLinesPlugin]" in fn_src
    assert "showLine: false" in fn_src
    assert "borderDash: [6, 4]" in fn_src
    assert "isBenchmark: true" in fn_src
    assert "type: 'line'" in fn_src
    assert "interaction: { mode: 'index', intersect: false }" in fn_src


def test_net_worth_page_has_refresh_modal_and_progress_widget():
    html = (STATIC / "net_worth.html").read_text(encoding="utf-8")
    assert 'id="refreshModal"' in html
    assert "openRefreshModal()" in html
    assert "startSelectedYearsRefresh()" in html
    assert 'id="mainRefreshBanner"' in html
    assert 'class="main-refresh-track"' in html
    assert 'role="progressbar"' in html
    assert 'id="mainRefreshFill"' in html
    assert 'id="mainRefreshCounter"' in html
    assert 'id="mainRefreshYearsChips"' in html
    assert "dismissMainRefreshBanner()" in html
    assert "classifySyncError(" in html
    assert "progress-bar-indeterminate" not in html
    assert "removeAttribute('value')" not in html


def test_net_worth_page_has_last_year_period_option():
    html = (STATIC / "net_worth.html").read_text(encoding="utf-8")
    assert '<option value="last_year">Last Year</option>' in html
    assert "getLastYearFromMonths" in html
    assert "startPeriod === 'last_year'" in html
    assert "sp === 'last_year'" in html


def test_investments_page_uses_period_ending_balance():
    html = (STATIC / "investments.html").read_text(encoding="utf-8")
    assert "const periodEndRow = sliced.length > 0 ? sliced[sliced.length - 1] : null;" in html
    assert "period_balance: periodBalance" in html
    assert "processedAccounts.reduce((s, a) => s + Number(a.period_balance || 0), 0)" in html
    assert "a.tax_bucket === 'taxable').reduce((s, a) => s + Number(a.period_balance || 0), 0)" in html
    assert "a.tax_bucket === 'retirement').reduce((s, a) => s + Number(a.period_balance || 0), 0)" in html
    assert "((a.period_balance / totalBal) * 100)" in html


def test_investments_page_has_pure_return_real_return_and_mix_kpis():
    html = (STATIC / "investments.html").read_text(encoding="utf-8")
    for token in [
        'id="kpiPureInvReturn"',
        'id="kpiPureInvReturnSub"',
        'id="kpiRealReturn"',
        'id="kpiRealReturnPill"',
        'id="kpiRealReturnCpiSub"',
        'id="kpiTaxMix"',
        'id="kpiTaxMixSub"',
        "const US_CPI_INDEX =",
        "function getUsCpiForMonth(",
        "pure_inv_return:",
        "real_period_return:",
        "tax_ret_mix:",
        "since ${humanFirst}",
    ]:
        assert token in html


def test_investments_page_reclassified_exclusions():
    html = (STATIC / "investments.html").read_text(encoding="utf-8")
    assert "'schwab brokerage'" in html
    assert "'hsa savings (manual)'" in html
    assert "'hsa investment (manual)'" not in html
