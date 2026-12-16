"""E2E tests for the Modulation Performance module (v2)."""

import re

import pytest
from playwright.sync_api import expect

from tests.e2e.test_modulation_visual import _switch_distribution
from tests.e2e.support.navigation import open_channel_families, open_view


# ── Navigation ──

class TestModulationNavigation:
    """Top navigation → module tab activation."""

    def test_nav_link_opens_modulation_and_returns_to_live(self, demo_page):
        nav = demo_page.locator('.nav-item[data-view="modulation"]')
        assert nav.count() > 0
        assert "Modulation" in nav.text_content().strip()
        open_view(demo_page, "modulation")
        expect(demo_page.locator("#view-modulation")).to_be_visible()
        assert "active" in nav.get_attribute("class")
        live = demo_page.locator("#view-dashboard")
        expect(live).not_to_be_visible()
        open_view(demo_page, "live")
        expect(live).to_be_visible()

    def test_hash_routing(self, page, live_server):
        page.goto(f"{live_server}#modulation")
        page.wait_for_load_state("networkidle")
        view = page.locator("#view-modulation")
        expect(view).to_be_visible()
        # Late errors after the first load fail the test through the autouse browser_errors collector.
        page.wait_for_timeout(2000)

    def test_home_hides_modulation_context_when_family_kpis_render(self, demo_page):
        expect(demo_page.locator(".hero-modulation-context")).to_have_count(0)
        open_channel_families(demo_page)
        expect(demo_page.locator("#metric-ds-sc-qam-power-card")).to_be_visible()
        expect(demo_page.locator("#metric-ds-ofdm-power-card")).to_be_visible()
        expect(demo_page.locator("#metric-us-sc-qam-card")).to_be_visible()
        expect(demo_page.locator("#metric-us-ofdma-card")).to_be_visible()

        open_view(demo_page, "modulation")

        expect(demo_page.locator("#view-modulation")).to_be_visible()

    def test_family_kpis_include_modulation_context_inline(self, demo_page):
        open_channel_families(demo_page)
        for card_id, label in [
            ("metric-ds-sc-qam-power-card", "DS POWER (SC-QAM)"),
            ("metric-ds-ofdm-power-card", "DS POWER (OFDM)"),
            ("metric-ds-sc-qam-snr-card", "DS SNR (SC-QAM)"),
            ("metric-ds-ofdm-mer-card", "DS MER (OFDM)"),
            ("metric-us-sc-qam-card", "US POWER (SC-QAM)"),
            ("metric-us-ofdma-card", "US POWER (OFDMA)"),
        ]:
            card = demo_page.locator(f"#{card_id}")
            expect(card).to_be_visible()
            expect(card).to_contain_text(label)
            modulation_row = card.locator(".metric-modulation-row")
            expect(modulation_row).to_be_visible()
            expect(modulation_row.locator(".badge")).to_have_count(0)
            expect(modulation_row.locator(".metric-sub-label")).to_have_text("Modulation:")
            value = modulation_row.locator(".range")
            expect(value).to_contain_text("QAM")
            expect(value).not_to_contain_text("Modulation:")

    def test_home_line_status_sits_above_a_full_width_chart(self, page, live_server):
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(live_server)
        page.wait_for_load_state("networkidle")

        expect(page.locator(".line-status")).to_be_visible()
        expect(page.locator(".hero-chart-wrap")).to_be_visible()
        expect(page.locator(".hero-modulation-context")).to_have_count(0)

        layout = page.evaluate(
            """
            () => {
                const rect = (selector) => {
                    const r = document.querySelector(selector).getBoundingClientRect();
                    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
                };
                return {
                    visual: rect('.hero-visual-row'),
                    status: rect('.line-status'),
                    chart: rect('.hero-chart-wrap'),
                    gridColumns: getComputedStyle(document.querySelector('.hero-visual-row')).gridTemplateColumns,
                };
            }
            """
        )

        assert layout["gridColumns"].count("px") == 1
        assert layout["status"]["bottom"] <= layout["chart"]["top"]
        assert layout["chart"]["width"] >= layout["visual"]["width"] * 0.9

    def test_home_hero_stacks_without_modulation_card_overflow(self, page, live_server):
        for width in (393, 760, 1100):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto(live_server)
            page.wait_for_load_state("networkidle")

            layout = page.evaluate(
                """
                () => {
                    const rect = (selector) => {
                        const r = document.querySelector(selector).getBoundingClientRect();
                        return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height};
                    };
                    return {
                        overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                        status: rect('.line-status'),
                        chart: rect('.hero-chart-wrap'),
                        contextCount: document.querySelectorAll('.hero-modulation-context').length,
                        gridColumns: getComputedStyle(document.querySelector('.hero-visual-row')).gridTemplateColumns,
                    };
                }
                """
            )

            assert layout["overflowX"] <= 1
            assert layout["contextCount"] == 0
            assert layout["gridColumns"].count("px") == 1
            assert layout["status"]["bottom"] <= layout["chart"]["top"] + 1


# ── Tab Structure ──

class TestModulationTabStructure:
    """Template elements present after tab activation."""

    @pytest.fixture(autouse=True)
    def navigate_to_modulation(self, demo_page):
        open_view(demo_page, "modulation")
        demo_page.wait_for_timeout(500)
        self.page = demo_page

    def test_default_state(self):
        title = self.page.locator("#view-modulation h2")
        assert title.count() > 0
        assert "Modulation" in title.text_content()
        direction = "#modulation-direction-tabs .segmented-option"
        assert self.page.locator(direction).count() == 2
        assert "active" in self.page.locator(f'{direction}[data-dir="us"]').get_attribute("class")
        assert "active" not in self.page.locator(f'{direction}[data-dir="ds"]').get_attribute("class")
        assert self.page.locator("#modulation-range-tabs .segmented-option").count() == 3
        tab7 = self.page.locator('#modulation-range-tabs .segmented-option[data-days="7"]')
        assert "active" in tab7.get_attribute("class")
        assert self.page.locator(".mod-kpi-item").count() == 3
        expect(self.page.locator("#modulation-overview")).to_be_visible()
        expect(self.page.locator("#modulation-intraday")).not_to_be_visible()


# ── Controls ──

class TestModulationControls:
    """Direction and range toggle interaction."""

    @pytest.fixture(autouse=True)
    def navigate_to_modulation(self, demo_page):
        open_view(demo_page, "modulation")
        demo_page.wait_for_function(
            "() => (window._modCharts || []).length > 0",
            timeout=150_000,
        )
        self.page = demo_page

    def test_switch_to_today(self):
        today = self.page.locator('#modulation-range-tabs .segmented-option[data-days="1"]')
        today.click()
        expect(self.page.locator("#mod-intraday-title")).to_contain_text("Channel Detail")
        assert "active" in today.get_attribute("class")

    def test_30_day_charts_bound_x_axis_labels(self):
        d30 = self.page.locator('#modulation-range-tabs .segmented-option[data-days="30"]')
        d30.click()
        self.page.wait_for_function(
            """
            () => (window._modCharts || []).some((chart) => {
                const samples = chart.data && chart.data[0] ? chart.data[0].length : 0;
                return samples >= 30;
            })
            """,
            timeout=150_000,
        )

        chart_tick_counts = self.page.evaluate(
            """
            () => (window._modCharts || []).map((chart) => {
                const samples = chart.data && chart.data[0] ? chart.data[0].length : 0;
                const axis = chart.axes && chart.axes[0];
                const ticks = axis && axis.splits ? axis.splits(chart).length : 0;
                return {samples, ticks};
            })
            """
        )

        dense_charts = [item for item in chart_tick_counts if item["samples"] >= 30]
        assert dense_charts, f"Expected 30-day charts, got {chart_tick_counts}"
        for item in dense_charts:
            assert item["ticks"] < item["samples"], item
            assert item["ticks"] <= 8, item

        # Y axes are wide enough for their widest label ("100%"), so nothing is clipped.
        y_axes = self.page.evaluate(
            """
            () => (window._modCharts || []).flatMap((chart) => chart.axes.slice(1).map((axis) => {
                const ctx = chart.ctx;
                ctx.font = axis.font[0];
                const widths = (axis._values || []).map((v) => ctx.measureText(String(v)).width / devicePixelRatio);
                return {
                    size: axis._size,
                    need: Math.ceil(Math.max(0, ...widths) + axis.ticks.size + axis.gap),
                    labels: (axis._values || []).map(String),
                };
            }))
            """
        )
        assert y_axes
        for axis in y_axes:
            assert axis["size"] >= axis["need"], axis

    def test_switch_direction_then_back(self):
        ds = self.page.locator('#modulation-direction-tabs .segmented-option[data-dir="ds"]')
        us = self.page.locator('#modulation-direction-tabs .segmented-option[data-dir="us"]')
        _switch_distribution(self.page, '#modulation-direction-tabs [data-dir="ds"]',
                             direction="ds", min_samples=7)
        _switch_distribution(self.page, '#modulation-direction-tabs [data-dir="us"]',
                             direction="us", min_samples=7)
        assert "active" in us.get_attribute("class")
        assert "active" not in ds.get_attribute("class")

    def test_distribution_day_click_and_pointer(self):
        chart = self.page.locator("[id^='mod-dist-chart-']").first
        expect(chart).to_have_css("cursor", "pointer")
        chart.scroll_into_view_if_needed()
        position = self.page.evaluate("""() => {
            const chart = window._modCharts[0];
            const rect = chart.over.getBoundingClientRect();
            return {x: rect.left + chart.valToPos(1, 'x'), y: rect.top + rect.height / 2};
        }""")
        with self.page.expect_response(lambda response: "/api/modulation/intraday?" in response.url) as response:
            self.page.mouse.click(position["x"], position["y"])
        data = response.value.json()
        expect(self.page.locator("#mod-intraday-title")).to_contain_text(data["date"])
        expect(self.page.locator("#modulation-intraday")).to_be_visible()
        expect(self.page.locator("#modulation-overview")).not_to_be_visible()

    def test_keyboard_day_drilldown_and_focus_return(self):
        day_select = self.page.locator("#view-modulation").get_by_label("Day", exact=True)
        open_btn = self.page.locator("#mod-day-open-btn")
        expect(day_select).to_be_visible()
        options = day_select.locator("option").evaluate_all("nodes => nodes.map(n => n.value)")
        assert len(options) >= 2 and options == sorted(set(options))
        target = options[1]

        open_btn.focus()
        self.page.keyboard.press("Shift+Tab")
        expect(day_select).to_be_focused()
        self.page.keyboard.press("ArrowDown")
        expect(day_select).to_have_value(target)

        self.page.keyboard.press("Tab")
        expect(open_btn).to_be_focused()
        self.page.keyboard.press("Enter")
        expect(self.page.locator("#mod-intraday-title")).to_contain_text(target)
        expect(self.page.locator("#mod-back-btn")).to_be_focused()

        self.page.keyboard.press("Enter")
        expect(day_select).to_be_visible()
        expect(day_select).to_be_focused()

    def test_capacity_panel_updates_for_selected_range_and_today(self):
        panel = self.page.locator("#modulation-capacity-panel")
        expect(panel).to_be_visible()
        expect(panel).to_contain_text("Calculated SC-QAM gross capacity")
        expect(panel).to_contain_text("Not speedtest throughput")
        expect(panel).to_contain_text("not tariff speed")
        expect(panel).to_have_css("border-top-width", "1px")
        expect(self.page.locator(".mod-capacity-note")).to_be_visible()
        expect(self.page.locator("#mod-capacity-range-label")).to_contain_text("7d")
        expect(self.page.locator("#mod-cap-ds-min")).to_contain_text("Mbps")
        expect(self.page.locator("#mod-cap-us-tariff")).to_have_count(0)

        def partial_capacity(route):
            response = route.fetch()
            data = response.json()
            data["capacity_history"]["downstream"].update(
                status="observed", unsupported_channel_samples=1,
                unsupported_channel_families={"ofdm": 1},
            )
            route.fulfill(response=response, json=data)

        self.page.route("**/api/modulation/distribution?*", partial_capacity)
        _switch_distribution(self.page, '#modulation-range-tabs [data-days="30"]',
                             direction="us", min_samples=30)
        caveat = self.page.locator("#mod-cap-ds-caveat")
        expect(caveat).to_be_visible()
        expect(caveat).to_contain_text("OFDM")
        expect(caveat).to_have_css("border-top-width", "1px")
        today = self.page.locator('#modulation-range-tabs .segmented-option[data-days="1"]')
        today.click()
        expect(self.page.locator("#mod-capacity-range-label")).to_contain_text("Selected day")
        expect(panel).to_be_visible()


# ── KPI Card Behavior ──

class TestModulationKPIs:
    """KPI cards replace the template placeholder "\u2014" once data has loaded (updateOverviewKPIs in main.js)."""

    def test_overview_kpis_show_loaded_values(self, demo_page):
        open_view(demo_page, "modulation")
        demo_page.locator(".mod-protocol-group").first.wait_for(state="visible", timeout=150_000)
        health = demo_page.locator("#mod-kpi-health")
        expect(health).to_be_visible()
        expect(health).to_have_text(re.compile(r"^\d+\.\d$"))
        expect(health).to_have_class(re.compile(r"\b(good|warning|critical)\b"))
        expect(demo_page.locator("#mod-kpi-lowqam")).to_have_text(re.compile(r"^\d+\.\d%$"))
        expect(demo_page.locator("#mod-kpi-samples")).to_have_text(re.compile(r"^[1-9]\d*$"))


# ── Protocol Groups ──

class TestProtocolGroups:
    """Protocol group sections rendered after data load."""

    @pytest.fixture(autouse=True)
    def navigate_to_modulation(self, demo_page):
        open_view(demo_page, "modulation")
        demo_page.locator(".mod-protocol-group").first.wait_for(
            state="visible",
            timeout=150_000,
        )
        self.page = demo_page

    def test_group_has_header(self):
        headers = self.page.locator(".mod-protocol-group-header")
        assert headers.count() >= 1

    def test_group_has_kpi_row(self):
        rows = self.page.locator(".mod-group-kpi-row")
        assert rows.count() >= 1

    def test_disclaimer_visible(self):
        disclaimer = self.page.locator("#mod-disclaimer")
        expect(disclaimer).to_be_visible()

    def test_upstream_protocol_groups_have_context_specific_legend_hints(self, live_server):
        resp = self.page.request.get(f"{live_server}/api/modulation/distribution?direction=us&days=7")
        groups = resp.json().get("protocol_groups", [])
        has_us_docsis31 = any(str(group.get("docsis_version")) == "3.1" for group in groups)
        has_us_docsis30 = any(str(group.get("docsis_version")) == "3.0" for group in groups)
        if not (has_us_docsis31 or has_us_docsis30):
            pytest.skip("Demo data has no US DOCSIS 3.0 or 3.1 protocol group")

        if has_us_docsis31:
            us_d31_group = self.page.locator(
                '.mod-protocol-group[data-direction="us"][data-docsis-version="3.1"]'
            ).first
            expect(
                us_d31_group.locator(".modulation-custom-legend-hint").filter(
                    has_text="US DOCSIS 3.1 upstream"
                )
            ).to_be_visible()

        if has_us_docsis30:
            us_d30_group = self.page.locator(
                '.mod-protocol-group[data-direction="us"][data-docsis-version="3.0"]'
            ).first
            expect(
                us_d30_group.locator(".modulation-custom-legend-hint").filter(
                    has_text="US DOCSIS 3.0 upstream"
                )
            ).to_be_visible()

        _switch_distribution(self.page, '#modulation-direction-tabs [data-dir="ds"]',
                             direction="ds", min_samples=7)
        expect(self.page.locator(".modulation-custom-legend-hint")).to_have_count(0)


@pytest.mark.parametrize("direction, days", [("us", 7), ("ds", 30)])
def test_modulation_curves_without_points_keep_tooltip_and_drilldown(demo_page, direction, days):
    from tests.e2e.test_charts import _assert_curve_points_hidden

    open_view(demo_page, "modulation")
    demo_page.wait_for_function("() => window._modCharts.length >= 2", timeout=150_000)
    if direction == "ds":
        _switch_distribution(demo_page, '#modulation-direction-tabs [data-dir="ds"]',
                             direction=direction, min_samples=7)
    if days == 30:
        _switch_distribution(demo_page, '#modulation-range-tabs [data-days="30"]',
                             direction=direction, min_samples=30)
    _assert_curve_points_hidden(demo_page, "window._modCharts")
    demo_page.locator('[id^="mod-trend-chart-"] .u-over').first.hover()
    expect(demo_page.locator('[id^="mod-trend-chart-"] .uplot-tooltip').first).to_be_visible()

    with demo_page.expect_response(lambda response: "/api/modulation/intraday?" in response.url) as response:
        demo_page.locator('#modulation-range-tabs [data-days="1"]').click()
    expect(demo_page.locator('#mod-intraday-title')).to_contain_text(response.value.json()["date"])
    expect(demo_page.locator('#modulation-intraday')).to_be_visible()
    expect(demo_page.locator('#modulation-overview')).not_to_be_visible()
