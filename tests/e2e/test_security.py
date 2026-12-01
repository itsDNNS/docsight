"""E2E tests for security hardening: SSRF URL validation and DOM XSS escaping."""

import json

import pytest
from playwright.sync_api import expect
from tests.e2e.support.correlation import wait_for_correlation
from tests.e2e.support.navigation import open_view


# ── Fix 1: SSRF URL Validation ──


class TestSSRFUrlValidation:
    """Config API rejects URLs with forbidden schemes (file://, gopher://, etc.)."""

    def test_rejected_url_includes_error_message(self, live_server, page):
        resp = page.request.post(
            f"{live_server}/api/config",
            headers={"Content-Type": "application/json", "X-DOCSight-Request": "1"},
            data=json.dumps({"modem_url": "file:///etc/passwd"}),
        )
        assert resp.status == 400
        body = resp.json()
        assert body["success"] is False
        assert "http" in body["error"].lower() and "https" in body["error"].lower()

    def test_empty_url_accepted(self, live_server, page):
        resp = page.request.post(
            f"{live_server}/api/config",
            headers={"Content-Type": "application/json", "X-DOCSight-Request": "1"},
            data=json.dumps({"modem_url": ""}),
        )
        assert resp.status == 200

    def test_bad_url_does_not_persist(self, settings_page):
        """A rejected URL should not change any config state."""
        # Set a known good value via JS fetch
        status = settings_page.evaluate("""
            async () => {
                await fetch('/api/config', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({modem_url: 'http://safe.local'})
                });
                // Try to overwrite with a bad URL
                var resp = await fetch('/api/config', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({modem_url: 'file:///etc/passwd'})
                });
                return resp.status;
            }
        """)
        assert status == 400
        # Reload settings page and check the modem_url field still has safe value
        settings_page.reload()
        settings_page.wait_for_load_state("networkidle")
        modem_url_val = settings_page.evaluate("""
            (() => {
                var el = document.getElementById('modem_url') || document.getElementById('modem-url');
                return el ? el.value : null;
            })()
        """)
        assert modem_url_val == "http://safe.local"


# ── Fix 2: DOM XSS — escapeHtml() Applied ──


class TestEscapeHtmlPresence:
    """Verify escapeHtml() is used on server-sourced data in innerHTML assignments."""

    def test_escapehtml_function_available(self, demo_page):
        """escapeHtml() should be defined globally."""
        result = demo_page.evaluate("typeof escapeHtml")
        assert result == "function"


@pytest.mark.allow_browser_errors("the test writes raw HTML to see the browser block it")
def test_the_browser_blocks_html_that_skips_the_docsight_policy(demo_page):
    blocked, written = demo_page.evaluate("""() => {
        const el = document.createElement('div');
        let blocked = false;
        try { el.innerHTML = '<b>raw</b>'; } catch (error) { blocked = error instanceof TypeError; }
        el.innerHTML = docsightHTML('<b>policy</b>');
        return [blocked, el.innerHTML];
    }""")
    assert (blocked, written) == (True, "<b>policy</b>")


class TestSpeedtestTableEscaping:
    """Speedtest table rows should escape ping/jitter values."""

    def test_speedtest_values_not_html(self, demo_page):
        """Server names and ping values from the API render as text, not markup."""
        marker = '<img src=x onerror="window.__speedtestDomXss = true">'

        def poison(route):
            rows = route.fetch().json()
            for row in rows:
                row.update(server_name=marker, ping_ms=marker)
            route.fulfill(content_type="application/json", body=json.dumps(rows))

        demo_page.route("**/api/speedtest?count=2000", poison)
        demo_page.evaluate("window.__speedtestDomXss = false")
        open_view(demo_page, "speedtest")
        row = demo_page.locator("#speedtest-tbody tr").first
        expect(row).to_be_visible()
        assert row.locator("td.st-col-server").inner_text() == marker
        assert row.locator("td.st-col-ping").inner_text() == marker + " ms"
        assert demo_page.locator("#speedtest-tbody [onerror]").count() == 0
        assert demo_page.evaluate("window.__speedtestDomXss") is False

    def test_speedtest_signal_detail_hides_unsupported_error_counters(self, demo_page):
        """Unsupported signal counters must not be rendered as fake zeroes."""
        detail_text = demo_page.evaluate("""
            () => {
                const div = document.createElement('div');
                _renderSpeedtestDetail({
                    found: true,
                    health: 'good',
                    ds_power_min: 1.0,
                    ds_power_avg: 1.5,
                    ds_power_max: 2.0,
                    ds_snr_min: 37.0,
                    ds_snr_avg: 38.0,
                    us_power_min: 41.0,
                    us_power_avg: 42.0,
                    us_power_max: 43.0,
                    ds_correctable_errors: null,
                    ds_uncorrectable_errors: null,
                    ds_total: 32,
                    us_total: 4,
                    snapshot_timestamp: '2026-05-01T12:00:00Z'
                }, {}, div);
                return div.textContent;
            }
        """)

        assert "0 corr" not in detail_text
        assert "0 uncorr" not in detail_text
        assert "Errors" not in detail_text


class TestCorrelationTooltipEscaping:
    """Correlation chart tooltip should escape event messages."""

    def test_correlation_view_renders(self, demo_page):
        """Correlation view renders; API text reaches the DOM in its timeline table, as text (the tooltip only shows labels)."""
        marker = '<img src=x onerror="window.__correlationDomXss = true">'

        def poison(route):
            rows = route.fetch().json()
            rows.append({"source": "capture", "timestamp": rows[-1]["timestamp"], "status": "failed", "last_error": marker})
            route.fulfill(content_type="application/json", body=json.dumps(rows))

        demo_page.route("**/api/correlation?*", poison)
        demo_page.evaluate("window.__correlationDomXss = false")
        open_view(demo_page, "correlation")
        wait_for_correlation(demo_page)
        # The correlation chart IS a canvas element with id="correlation-chart"
        assert demo_page.locator("canvas#correlation-chart").count() > 0, "Correlation chart canvas should exist"
        expect(demo_page.locator("#correlation-chart-container")).to_be_visible()
        capture = demo_page.locator('#correlation-tbody tr[data-src="capture"]')
        expect(capture).to_have_count(1)
        assert capture.locator(".correlation-cell-details").inner_text() == marker
        assert demo_page.locator("#correlation-tbody [onerror]").count() == 0
        assert demo_page.evaluate("window.__correlationDomXss") is False


class TestChannelCompareChipEscaping:
    """Compare chips should escape channel labels."""

    def test_compare_add_channel(self, demo_page):
        """A channel frequency from the API stays text in the compare option and chip."""
        marker = '<img src=x onerror="window.__compareDomXss = true">'

        def poison(route):
            data = route.fetch().json()
            data["ds_channels"][0]["frequency"] = marker
            route.fulfill(content_type="application/json", body=json.dumps(data))

        demo_page.route("**/api/channels", poison)
        demo_page.evaluate("window.__compareDomXss = false")
        open_view(demo_page, "channels")
        demo_page.locator('#channel-mode-tabs .segmented-option[data-value="compare"]').click()
        demo_page.wait_for_function("() => document.getElementById('compare-channel-select').options.length > 1")
        demo_page.locator("#compare-channel-select").select_option(index=1)
        demo_page.locator("#compare-add-btn").click()
        chips = demo_page.locator("#compare-chips .compare-chip")
        expect(chips).to_have_count(1)
        assert marker in chips.first.inner_text()
        assert demo_page.locator("#view-channels [onerror]").count() == 0
        assert demo_page.evaluate("window.__compareDomXss") is False


class TestBnetzTableEscaping:
    """BNetzA table should escape provider names and dates."""

    def test_bnetz_api_markup_is_rendered_only_as_text(self, demo_page):
        marker = '<img src=x onerror="window.__bnetzDomXss = true">'
        payload = [
            {
                "id": "measurement-42",
                "date": marker,
                "provider": marker,
                "source": "csv_import",
                "verdict_download": "deviation",
                "verdict_upload": "ok",
                "verdict": "deviation",
                "download_max_tariff": 100,
                "download_measured_avg": 50,
                "upload_max_tariff": 20,
                "upload_measured_avg": 20,
                "measurements": {
                    "download": [
                        {"date": marker, "time": marker, "mbps": marker}
                    ],
                    "upload": [],
                },
            }
        ]
        demo_page.route(
            "**/api/bnetz/measurements",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(payload),
            ),
        )
        demo_page.evaluate("window.__bnetzDomXss = false")

        open_view(demo_page, "bnetz")
        row = demo_page.locator("#bnetz-tbody tr[data-bnetz-idx]").first
        row.wait_for(state="visible")

        assert row.locator("td").nth(0).inner_text().strip() == marker
        assert row.locator("td").nth(1).inner_text() == marker
        row.click()
        assert demo_page.locator("#bnetz-tbody [onerror]").count() == 0
        assert demo_page.locator('a[href^="javascript:"]').count() == 0
        assert demo_page.evaluate("window.__bnetzDomXss") is False


class TestSmokepingEscaping:
    def test_target_markup_is_text_and_error_fallback_has_no_html_sink(
        self, demo_page
    ):
        target = '<img src=x onerror="window.__smokepingDomXss = true">'
        demo_page.route(
            "**/api/smokeping/targets",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps([target]),
            ),
        )
        demo_page.evaluate("window.__smokepingDomXss = false")

        open_view(demo_page, "smokeping")
        label = demo_page.locator("#smokeping-content .graph-frame-title").first
        label.wait_for(state="visible")

        assert label.inner_text() == "SmokePing \u00b7 " + target
        assert label.locator("img").count() == 0
        assert demo_page.evaluate("window.__smokepingDomXss") is False
