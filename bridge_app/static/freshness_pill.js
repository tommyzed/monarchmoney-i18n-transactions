(function (globalScope) {
    'use strict';

    function escapeAttr(str) {
        return String(str == null ? '' : str)
            .replace(/&/g, '&amp;')
            .replace(/"/g, '&quot;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;');
    }

    function normalizeIsoTimestamp(isoStr) {
        var rawIso = String(isoStr || '').trim();
        if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?$/.test(rawIso)) {
            return rawIso.replace(' ', 'T') + 'Z';
        }
        return rawIso;
    }

    function checkingHtml() {
        return '<span class="freshness-pill" title="Checking data..."><span class="spinner"></span><span class="freshness-label-desktop">Checking data...</span><span class="freshness-label-mobile">...</span></span>';
    }

    function syncingHtml(progress) {
        var desktop = 'Syncing...';
        var mobile = 'Syncing';
        if (progress && typeof progress.completed === 'number' && typeof progress.total === 'number') {
            desktop = 'Syncing (' + progress.completed + '/' + progress.total + ')...';
            mobile = progress.completed + '/' + progress.total;
        }
        return '<span class="freshness-pill syncing" title="' + escapeAttr(desktop) + '"><span class="spinner"></span><span class="freshness-label-desktop">' + desktop + '</span><span class="freshness-label-mobile">' + mobile + '</span></span>';
    }

    function unknownHtml() {
        return '<span class="freshness-pill" title="Unknown sync time"><span class="freshness-label-desktop">⚪ Unknown sync time</span><span class="freshness-label-mobile">—</span></span>';
    }

    function authRequiredHtml() {
        return '<span class="freshness-pill stale" title="Sign in required"><span class="freshness-label-desktop">🔒 Sign in required</span><span class="freshness-label-mobile">🔒</span></span>';
    }

    function errorHtml() {
        return '<span class="freshness-pill" title="Error loading data"><span class="freshness-label-desktop">⚠️ Error loading data</span><span class="freshness-label-mobile">⚠️</span></span>';
    }

    function getDetails(isoTimestamp, yearOrOptions) {
        if (!isoTimestamp) {
            return {
                cls: '',
                status: 'unknown',
                desktopText: '⚪ Unknown sync time',
                mobileStr: '—',
                pillHtml: unknownHtml()
            };
        }

        var date = new Date(normalizeIsoTimestamp(isoTimestamp));
        var ms = date.getTime();
        if (Number.isNaN(ms)) {
            return {
                cls: '',
                status: 'unknown',
                desktopText: '⚪ Unknown sync time',
                mobileStr: '—',
                pillHtml: unknownHtml()
            };
        }

        var diffMs = Math.max(0, Date.now() - ms);
        var diffMins = Math.floor(diffMs / 60000);
        var diffHours = Math.floor(diffMs / 3600000);
        var diffDays = Math.floor(diffMs / 86400000);

        var desktopText = diffMins < 2
            ? 'Synced just now'
            : (diffMins < 60
                ? 'Synced ' + diffMins + 'm ago'
                : (diffHours < 24
                    ? 'Synced ' + diffHours + 'h ago'
                    : 'Synced ' + diffDays + 'd ago'));

        var mobileStr = diffMins < 1
            ? 'now'
            : (diffMins < 60
                ? diffMins + 'm'
                : (diffHours < 24
                    ? diffHours + 'h'
                    : diffDays + 'd'));

        var dateStr = date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
        var exactTooltip = dateStr + ' at ' + date.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });

        var yearVal = null;
        if (typeof yearOrOptions === 'number') {
            yearVal = yearOrOptions;
        } else if (yearOrOptions && typeof yearOrOptions === 'object' && typeof yearOrOptions.year === 'number') {
            yearVal = yearOrOptions.year;
        }

        var isClosedYear = typeof yearVal === 'number' && !Number.isNaN(yearVal) && yearVal < new Date().getFullYear();
        var cls;
        var title;
        if (isClosedYear) {
            cls = 'closed';
            title = 'Historical ' + yearVal + ' snapshot · Synced ' + exactTooltip;
        } else {
            cls = diffHours < 24 ? 'fresh' : (diffDays <= 7 ? 'moderate' : 'stale');
            title = 'Synced ' + exactTooltip;
        }

        return {
            cls: cls,
            status: cls,
            desktopText: desktopText,
            mobileStr: mobileStr,
            pillHtml: '<span class="freshness-pill ' + cls + '" title="' + escapeAttr(title) + '"><span class="freshness-dot" style="background:currentColor;"></span><span class="freshness-label-desktop">' + desktopText + '</span><span class="freshness-label-mobile">' + mobileStr + '</span></span>'
        };
    }

    var api = {
        getDetails: getDetails,
        checkingHtml: checkingHtml,
        syncingHtml: syncingHtml,
        unknownHtml: unknownHtml,
        authRequiredHtml: authRequiredHtml,
        errorHtml: errorHtml
    };

    globalScope.FreshnessPill = api;
    globalScope.getFreshnessDetails = getDetails;
})(typeof window !== 'undefined' ? window : globalThis);
