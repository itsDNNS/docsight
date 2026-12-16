"""E2E tests for Segment Utilization (FritzBox cable modems).

Tests cover: navigation, tab visibility, KPI display, chart rendering,
range switching, API responses, i18n, correlation
integration, and JS error-free operation.
"""

import re
from datetime import datetime, timedelta

import pytest
from playwright.sync_api import expect
from tests.e2e.support.correlation import wait_for_correlation
from tests.e2e.support.navigation import open_view


# ── Helpers ──


def wait_for_segment_load(page):
    """Wait until the view shows data or a message, and its saturation events have loaded.

    Opening the view or picking a range hides the content and starts a new load
    in the same click, so an earlier load cannot satisfy this.
    """
    page.wait_for_function(
        """() => {
            if (!document.getElementById('fritz-cable-message').hidden) return true;
            if (document.getElementById('fritz-cable-content').hidden) return false;
            // With events, the list is shown and the status hidden (it keeps its loading class).
            const list = document.getElementById('fritz-cable-events-list');
            const status = document.getElementById('fritz-cable-events-status');
            return list.style.display !== 'none' || !status.classList.contains('is-loading');
        }"""
    )


def navigate_to_segment(page):
    """Switch to Segment Utilization view and wait for data to load."""
    open_view(page, "segment-utilization")
    wait_for_segment_load(page)


def select_segment_range(page, value):
    page.locator(f'#fritz-cable-range-tabs .segmented-option[data-range="{value}"]').click()
    wait_for_segment_load(page)


def wait_for_content(page, timeout=5000):
    """Wait for segment utilization content (not skeleton) to appear."""
    page.wait_for_selector("#fritz-cable-content:not([hidden])", timeout=timeout)


def segment_spike_samples():
    """Dense 5-hour 1-minute series with a low reading at idx 150 and a 1-minute spike at idx 151."""
    start = datetime(2026, 10, 7, 10, 0)
    return [
        {
            "timestamp": (start + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ds_total": 18.4 if i == 150 else (97.0 if i == 151 else 24.0),
            "ds_own": 5.0, "us_total": 15.0, "us_own": 3.0,
        }
        for i in range(300)
    ]


def route_segment_samples(page, samples):
    """Serve fixed samples for segment utilization and open the view."""
    page.set_viewport_size({"width": 1440, "height": 900})
    page.route(
        re.compile(r".*/api/fritzbox/segment-utilization\?.*"),
        lambda route: route.fulfill(json={"samples": samples}),
    )
    navigate_to_segment(page)


def hover_segment_point(page, idx, ts, expected_y):
    """Hover a DS sample by real mouse move and assert aligned cursor point and date+time tooltip."""
    over = page.locator("#fritz-cable-ds-chart .u-over")
    over.evaluate("el => el.scrollIntoView({block: 'center'})")
    over_box = over.bounding_box()
    probe = page.evaluate(
        """([idx, ts, yVal]) => {
            const u = charts['fritz-cable-ds-chart'];
            return {
                x: u.valToPos(u.data[0][idx], 'x'),
                y: u.valToPos(yVal, 'y'),
                title: docsightFormatAxisTime(docsightParseTime(ts), 'monthday-time'),
            };
        }""",
        [idx, ts, expected_y],
    )
    page.mouse.move(over_box["x"] + probe["x"], over_box["y"] + over_box["height"] / 2)
    tooltip = page.locator("#fritz-cable-ds-chart .uplot-tooltip")
    expect(tooltip).to_be_visible()
    expect(tooltip.locator(".uplot-tooltip-time")).to_have_text(probe["title"])
    expect(tooltip).to_contain_text(f"{expected_y:.1f}%")
    marker = page.locator("#fritz-cable-ds-chart .u-cursor-pt").first
    expect(marker).to_be_visible()
    marker_box = marker.bounding_box()
    assert abs(marker_box["y"] + marker_box["height"] / 2 - (over_box["y"] + probe["y"])) <= 1


def drag_segment_chart(page, chart_id):
    """Drag across the middle 20% of a segment chart plot to zoom into ~60 minutes around idx 150."""
    over = page.locator(f"#{chart_id} .u-over")
    over.evaluate("el => el.scrollIntoView({block: 'center'})")
    box = over.bounding_box()
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + box["width"] * 0.40, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.60, y, steps=8)
    page.mouse.up()
    return over


def read_segment_axis(page, chart_id, style):
    """Read rendered x-axis ticks, expected labels for a style, and non-overlap boxes."""
    return page.evaluate(
        """([id, style]) => {
            const u = charts[id], axis = u.axes[0], dpr = window.devicePixelRatio || 1;
            const splits = Array.from(axis._splits || []);
            const values = (axis._values || []).map(String);
            const expected = splits.map(t => docsightFormatAxisTime(docsightParseTime(t), style));
            u.ctx.save();
            let boxes;
            try {
                u.ctx.font = axis.font[0];
                boxes = splits.map((t, i) => {
                    const cx = u.valToPos(t, 'x'), half = u.ctx.measureText(values[i] || '').width / dpr / 2;
                    return [cx - half, cx + half];
                });
            } finally {
                u.ctx.restore();
            }
            return {
                zoom: u._zoomRange || null, min: u.scales.x.min, max: u.scales.x.max,
                first: u.data[0][0], last: u.data[0][u.data[0].length - 1], splits, values, expected, boxes,
            };
        }""",
        [chart_id, style],
    )


# ── Navigation & Visibility ──


class TestSegmentNavigation:
    """Segment utilization tab visibility and navigation."""

    def test_nav_item_hidden_for_demo(self, demo_page):
        """Segment nav item should NOT be present for demo modem type."""
        nav = demo_page.locator('.nav-item[data-view="segment-utilization"]')
        assert nav.count() == 0, "Segment nav item should not exist for demo modem"


# ── Loaded View ──


class TestSegmentLoadedView:
    """With seeded data: loading state, KPI values, charts and view structure are separate contracts."""

    @pytest.fixture(autouse=True)
    def loaded_segment_view(self, fritzbox_page):
        navigate_to_segment(fritzbox_page)
        wait_for_content(fritzbox_page)
        self.page = fritzbox_page

    def test_loading_state_gives_way_to_content(self):
        """Skeleton and message hide and the content shows once data has loaded."""
        display = "el => getComputedStyle(el).display"
        assert self.page.locator("#fritz-cable-skeleton").evaluate(display) == "none"
        assert self.page.locator("#fritz-cable-content").is_visible()
        assert self.page.locator("#fritz-cable-message").evaluate(display) == "none"

    def test_kpis_show_seeded_values(self):
        """Totals and stats are percentages, the status is 'Collecting' and the count names samples."""
        for direction in ("ds", "us"):
            total = self.page.locator(f"#fritz-cable-{direction}-total").text_content().strip()
            assert total.endswith("%"), f"{direction.upper()} total should be a percentage, got: {total}"
            stats = self.page.locator(f"#fritz-cable-{direction}-stats").text_content().strip()
            assert "%" in stats, f"{direction.upper()} stats should contain percentages, got: {stats}"
        # Seeded data means the collector is running (seg_status_polling).
        expect(self.page.locator("#fritz-cable-status")).to_have_text("Collecting")
        count = self.page.locator("#fritz-cable-count").text_content().strip()
        assert "samples" in count.lower(), f"Count should mention samples, got: {count}"

    def test_charts_render_uplot_with_legends(self):
        """DS and US render uPlot canvases with legends; the DS canvas has a usable size."""
        for direction in ("ds", "us"):
            chart = f"#fritz-cable-{direction}-chart"
            self.page.wait_for_selector(f"{chart} .uplot", timeout=5000)
            canvases = self.page.locator(f"{chart} .uplot canvas").count()
            assert canvases >= 1, f"{direction.upper()} chart should have at least one canvas"
            assert self.page.locator(f"{chart} .u-legend").count() > 0, f"{direction.upper()} chart should have a legend"
        box = self.page.locator("#fritz-cable-ds-chart .uplot canvas").first.bounding_box()
        assert box is not None, "Canvas should have a bounding box"
        assert box["width"] > 100, f"Canvas width {box['width']} too small"
        assert box["height"] > 50, f"Canvas height {box['height']} too small"

    def test_view_structure(self):
        """3 KPI cards, 2 chart panels, a note and 4 range tabs."""
        assert self.page.locator("#fritz-cable-content .fritz-cable-kpi").count() == 3
        assert self.page.locator("#fritz-cable-content .fritz-cable-panel").count() == 2
        note = self.page.locator(".fritz-cable-note")
        assert note.count() > 0
        assert len(note.text_content().strip()) > 20, "Note should have meaningful text"
        assert self.page.locator("#fritz-cable-range-tabs .segmented-option").count() == 4


# ── Range Tab Switching ──


class TestSegmentRangeTabs:
    """Time range tab switching."""

    def test_all_range_active_by_default(self, fritzbox_page):
        """'All' range tab should be active by default."""
        navigate_to_segment(fritzbox_page)
        wait_for_content(fritzbox_page)
        all_tab = fritzbox_page.locator('#fritz-cable-range-tabs .segmented-option[data-range="all"]')
        assert "active" in all_tab.get_attribute("class")

    def test_switch_to_24h(self, fritzbox_page):
        """Clicking 24h tab should reload charts and activate the tab."""
        navigate_to_segment(fritzbox_page)
        wait_for_content(fritzbox_page)
        tab = fritzbox_page.locator('#fritz-cable-range-tabs .segmented-option[data-range="24h"]')
        select_segment_range(fritzbox_page, "24h")
        assert "active" in tab.get_attribute("class")
        # Charts should still be rendered
        canvases = fritzbox_page.locator("#fritz-cable-ds-chart .uplot canvas").count()
        assert canvases >= 1

    def test_switch_to_7d(self, fritzbox_page):
        """Clicking 7d tab should reload and activate."""
        navigate_to_segment(fritzbox_page)
        wait_for_content(fritzbox_page)
        tab = fritzbox_page.locator('#fritz-cable-range-tabs .segmented-option[data-range="7d"]')
        select_segment_range(fritzbox_page, "7d")
        assert "active" in tab.get_attribute("class")
        # The range stays in the URL and survives a reload.
        expect(fritzbox_page).to_have_url(re.compile(r"#segment-utilization\?range=7d$"))
        fritzbox_page.reload()
        fritzbox_page.wait_for_selector("#view-segment-utilization.active")
        expect(tab).to_have_attribute("aria-pressed", "true")

    def test_hover_marker_and_tooltip_on_dense_spike_series(self, fritzbox_page):
        """Real mouse hover on a dense series next to a spike aligns the cursor point and shows date+time+value."""
        samples = segment_spike_samples()
        route_segment_samples(fritzbox_page, samples)
        select_segment_range(fritzbox_page, "24h")
        hover_segment_point(fritzbox_page, 150, samples[150]["timestamp"], 18.4)

    def test_drag_zoom_isolates_minute_spike_updates_ticks_and_resets_on_range_switch(self, fritzbox_page):
        """Drag-zoom in All and 7d isolates a 1-minute spike, updates ticks to clock times, and resets on dblclick/button/range switch."""
        samples = segment_spike_samples()
        route_segment_samples(fritzbox_page, samples)

        ds_reset = fritzbox_page.locator("#fritz-cable-ds-chart .chart-zoom-reset")
        us_reset = fritzbox_page.locator("#fritz-cable-us-chart .chart-zoom-reset")

        for idx, (unzoomed_style, reset_via_button) in enumerate([("monthday", False), ("monthday-time", True)]):
            if idx:
                for chart_id in ("fritz-cable-ds-chart", "fritz-cable-us-chart"):
                    drag_segment_chart(fritzbox_page, chart_id)
                expect(ds_reset).to_be_visible()
                expect(us_reset).to_be_visible()
                select_segment_range(fritzbox_page, "7d")
                expect(ds_reset).not_to_be_visible()
                expect(us_reset).not_to_be_visible()
                assert read_segment_axis(fritzbox_page, "fritz-cable-us-chart", unzoomed_style)["zoom"] is None

            before = read_segment_axis(fritzbox_page, "fritz-cable-ds-chart", unzoomed_style)
            assert before["zoom"] is None and before["splits"] and before["values"] == before["expected"]

            ds_over = drag_segment_chart(fritzbox_page, "fritz-cable-ds-chart")
            expect(ds_reset).to_be_visible()
            zoomed = read_segment_axis(fritzbox_page, "fritz-cable-ds-chart", "time")
            assert zoomed["zoom"] is not None
            assert 0 < zoomed["max"] - zoomed["min"] < (before["max"] - before["min"]) / 4
            assert len(zoomed["splits"]) >= 2 and all(zoomed["min"] <= t <= zoomed["max"] for t in zoomed["splits"])
            assert zoomed["values"] == zoomed["expected"] and len(set(zoomed["values"])) == len(zoomed["values"])
            assert all(zoomed["boxes"][i - 1][1] < zoomed["boxes"][i][0] for i in range(1, len(zoomed["boxes"])))
            hover_segment_point(fritzbox_page, 151, samples[151]["timestamp"], 97.0)

            ds_reset.click() if reset_via_button else ds_over.dblclick()
            expect(ds_reset).not_to_be_visible()
            after = read_segment_axis(fritzbox_page, "fritz-cable-ds-chart", unzoomed_style)
            assert after["zoom"] is None and after["values"] == after["expected"]
            assert after["min"] <= min(before["min"], after["first"]) and after["max"] >= max(before["max"], after["last"])


# ── API Endpoints ──


class TestSegmentAPI:
    """API endpoint responses."""

    def test_api_range_requires_params(self, fritzbox_server, page):
        """The /range endpoint should return 400 without start/end."""
        resp = page.request.get(f"{fritzbox_server}/api/fritzbox/segment-utilization/range")
        assert resp.status == 400

    def test_api_rejects_non_fritzbox(self, live_server, page):
        """Segment API should return 400 for non-FritzBox modem types."""
        resp = page.request.get(f"{live_server}/api/fritzbox/segment-utilization?range=all")
        assert resp.status == 400


# ── i18n ──


class TestSegmentI18n:
    """Internationalization for segment utilization."""

    def test_german_nav_title_and_kpi_labels(self, page, fritzbox_server):
        """German nav label, title and KPI labels come from app/i18n/de.json, not the English fallback."""
        page.goto(f"{fritzbox_server}/?lang=de")
        page.wait_for_load_state("networkidle")
        expect(page.locator('.nav-item[data-view="segment-utilization"]')).to_have_text("Segment-Auslastung")
        navigate_to_segment(page)
        wait_for_content(page)
        expect(page.locator(".fritz-cable-title")).to_have_text("Segment-Auslastung")
        expect(page.locator(".fritz-cable-kpi-label")).to_have_text(["Downstream Gesamt", "Upstream Gesamt", "Status"])


# ── Correlation Integration ──


class TestSegmentCorrelation:
    """Segment utilization overlay on the correlation timeline."""

    def test_correlation_legend_has_segment_entries(self, fritzbox_page):
        """Correlation legend should include Segment DS/US entries."""
        open_view(fritzbox_page, "correlation")
        wait_for_correlation(fritzbox_page)
        expect(fritzbox_page.locator("#correlation-legend")).to_contain_text("Segment")

    def test_correlation_shows_the_signal_state_lane_and_line_metrics_have_no_area_fill(self, fritzbox_page):
        """The signal state lane starts enabled and isolated line metrics render without area fills."""
        open_view(fritzbox_page, "correlation")
        wait_for_correlation(fritzbox_page)

        signal_state = fritzbox_page.locator('#correlation-legend span[data-metric="signalState"]')
        assert signal_state.count() == 1
        assert not re.search(r"\bdisabled\b", signal_state.get_attribute("class") or "")
        assert signal_state.get_attribute("aria-pressed") == "true"

        gradient_calls = fritzbox_page.evaluate("""
            () => {
                var originalGradient = CanvasRenderingContext2D.prototype.createLinearGradient;
                var gradientCalls = 0;
                CanvasRenderingContext2D.prototype.createLinearGradient = function() {
                    gradientCalls += 1;
                    return originalGradient.apply(this, arguments);
                };
                try {
                    window._corrVisible = {
                        snr: true,
                        txPower: false,
                        dsPower: false,
                        download: false,
                        upload: false,
                        events: false,
                        errors: false,
                        signalState: false,
                        temperature: false,
                        segmentDs: false,
                        segmentUs: false
                    };
                    window.renderCorrelationChart(window._correlationData);
                    window._corrVisible = {
                        snr: false,
                        txPower: false,
                        dsPower: false,
                        download: true,
                        upload: false,
                        events: false,
                        errors: false,
                        signalState: false,
                        temperature: false,
                        segmentDs: false,
                        segmentUs: false
                    };
                    window.renderCorrelationChart(window._correlationData);
                    return gradientCalls;
                } finally {
                    CanvasRenderingContext2D.prototype.createLinearGradient = originalGradient;
                }
            }
        """)

        assert gradient_calls == 0

    def test_correlation_hover_shows_tooltip_and_highlights_timeline(self, fritzbox_page):
        """Hovering the correlation chart should keep tooltip and timeline sync working with segment data."""
        errors = []
        fritzbox_page.on("pageerror", lambda err: errors.append(str(err)))
        open_view(fritzbox_page, "correlation")
        wait_for_correlation(fritzbox_page)

        overlay = fritzbox_page.locator("canvas#correlation-overlay")
        box = overlay.bounding_box()
        assert box, "Correlation overlay should be present for hover interactions"

        modem_point = fritzbox_page.evaluate(
            """
            () => {
                const st = window._corrChartState;
                const timelineTimestamps = new Set(
                    Array.from(
                        document.querySelectorAll(
                            '#correlation-tbody tr[data-src="modem"]'
                        )
                    ).map((row) => row.getAttribute('data-ts'))
                );
                const point = st.modem.find((item) => {
                    const timestamp = new Date(item.timestamp).getTime();
                    return timestamp >= st.tMin && timestamp <= st.tMax
                        && timelineTimestamps.has(item.timestamp);
                });
                if (!point) return null;
                const timestamp = new Date(point.timestamp).getTime();
                return {
                    timestamp: point.timestamp,
                    x: Math.max(
                        st.pad.left + 1,
                        Math.min(st.pad.left + st.plotW - 1, st.xScale(timestamp))
                    ),
                };
            }
            """,
        )
        assert modem_point, "Correlation chart should include an in-range modem point"

        modem_row = fritzbox_page.locator(
            f'#correlation-tbody tr[data-src="modem"][data-ts="{modem_point["timestamp"]}"]'
        )
        assert modem_row.count() > 0, (
            "Correlation timeline should include a modem row matching the selected "
            f'chart point timestamp {modem_point["timestamp"]}'
        )
        modem_row = modem_row.first

        fritzbox_page.mouse.move(
            box["x"] + modem_point["x"], box["y"] + box["height"] * 0.45
        )

        expect(fritzbox_page.locator("#correlation-tooltip")).to_be_visible()
        # The unified timeline highlights the hovered modem transition row.
        expect(modem_row).to_have_class(re.compile(r"\bcorr-highlight\b"))

        hover_errors = [e for e in errors if "hoverT" in e or "undefined" in e.lower()]
        assert len(hover_errors) == 0, f"Correlation hover should not raise JS errors: {hover_errors}"


# ── Hash Navigation ──


class TestSegmentHashNavigation:
    """Direct navigation via URL hash."""

    def test_direct_hash_loads_data(self, page, fritzbox_server):
        """Direct hash navigation should load and display chart data."""
        page.goto(f"{fritzbox_server}/#segment-utilization")
        page.wait_for_load_state("networkidle")
        wait_for_content(page)
        canvases = page.locator("#fritz-cable-ds-chart .uplot canvas").count()
        assert canvases >= 1, "Charts should render on direct hash navigation"


# ── No JS Errors ──


class TestSegmentNoJSErrors:
    """No JavaScript errors during segment utilization interactions."""

    def test_no_errors_on_range_switch(self, fritzbox_page):
        """Switching ranges should not produce JS errors."""
        navigate_to_segment(fritzbox_page)
        wait_for_content(fritzbox_page)
        errors = []
        fritzbox_page.on("pageerror", lambda err: errors.append(str(err)))
        for rng in ["24h", "7d", "30d", "all"]:
            select_segment_range(fritzbox_page, rng)
        assert len(errors) == 0, f"JS errors on range switch: {errors}"

    def test_no_errors_on_view_switching(self, fritzbox_page):
        """Switching between views should not produce JS errors."""
        errors = []
        fritzbox_page.on("pageerror", lambda err: errors.append(str(err)))
        navigate_to_segment(fritzbox_page)
        open_view(fritzbox_page, "live")
        expect(fritzbox_page.locator("#view-segment-utilization")).to_be_hidden()
        navigate_to_segment(fritzbox_page)
        assert len(errors) == 0, f"JS errors on view switching: {errors}"


# ── CSS Static File ──


class TestSegmentStaticFiles:
    """Static files are served correctly."""

    def test_css_file_loads(self, fritzbox_server, page):
        """segment-utilization.css should be accessible."""
        resp = page.request.get(f"{fritzbox_server}/static/css/segment-utilization.css")
        assert resp.status == 200
        assert "fritz-cable" in resp.text()
