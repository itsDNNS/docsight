"""E2E tests for the main dashboard page."""

import re

import pytest
from playwright.sync_api import expect
from tests.e2e.support.navigation import open_channel_families, open_view

# The Home traces (Connection Monitor source, latest speedtest) have painted pixels.
HOME_TRACES = ["spark-cm-source", "spark-speed"]
CM_TRACE = HOME_TRACES[:1]
SPARK_DRAWN = """ids => ids.every(id => {
    const c = document.getElementById(id);
    return !!c && c.width > 0 && c.getContext('2d').getImageData(0, 0, c.width, c.height).data.some((v, i) => i % 4 === 3 && v);
})"""


def test_home_traces_follow_a_theme_switched_on_another_view(demo_page):
    """A theme changed while Home is hidden repaints the traces once Home is shown again."""
    demo_page.wait_for_function(SPARK_DRAWN, arg=HOME_TRACES)
    trace = "ids => ids.map(id => document.getElementById(id).toDataURL())"
    before = demo_page.evaluate(trace, HOME_TRACES)
    open_view(demo_page, "events")
    demo_page.evaluate("document.documentElement.setAttribute('data-theme', document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light')")
    open_view(demo_page, "live")
    demo_page.wait_for_function(SPARK_DRAWN, arg=HOME_TRACES)
    # Both traces are repainted in the new accent.
    demo_page.wait_for_function(f"([ids, before]) => ({trace})(ids).every((url, i) => url !== before[i])", arg=[HOME_TRACES, before])


@pytest.mark.parametrize("width", [1280, 390])
def test_home_kpis_stand_centered_in_their_columns(demo_page, width):
    """Label, value and the speedtest trace sit in the middle of each key figure's column."""
    demo_page.set_viewport_size({"width": width, "height": 900})
    demo_page.wait_for_function(SPARK_DRAWN, arg=HOME_TRACES)
    offsets = demo_page.evaluate("""() => [...document.querySelectorAll('.home-kpi')].flatMap(kpi => {
        const mid = el => { const r = el.getBoundingClientRect(); return r.left + r.width / 2; };
        return [...kpi.querySelectorAll('.home-kpi-label, .home-kpi-link > :first-child')].map(el => Math.abs(mid(el) - mid(kpi)));
    })""")
    assert offsets and max(offsets) <= 3, offsets
    assert demo_page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_home_speedtest_trace_shows_the_recent_tests(demo_page):
    """The trace draws the downloads of the recent speedtests without asking the speedtest API (that syncs
    with Speedtest Tracker)."""
    asked = []
    demo_page.on("request", lambda request: asked.append(request.url))
    demo_page.reload(wait_until="networkidle")
    assert not [url for url in asked if "/api/speedtest" in url]
    trace = demo_page.locator("#spark-speed")
    assert len(trace.get_attribute("data-spark-values").split(",")) > 2
    demo_page.wait_for_function(SPARK_DRAWN, arg=["spark-speed"])
    # Download above upload: figures end and units start at the same edge.
    rows = demo_page.evaluate("""() => Array.from(document.querySelectorAll('#home-kpi-speedtest .home-kpi-speeds strong'), node => {
        const figure = node.getBoundingClientRect(), unit = node.nextElementSibling.getBoundingClientRect();
        return [Math.round(figure.top), Math.round(figure.right), Math.round(unit.left)]; })""")
    assert len(rows) == 2 and rows[0][0] < rows[1][0] and rows[0][1:] == rows[1][1:]


class TestDashboardLoad:
    """Basic page load and structure."""

    def test_has_top_navigation(self, demo_page):
        assert demo_page.locator("#topnav").is_visible()
        assert demo_page.locator("#main-nav").is_visible()

    def test_brand_text(self, demo_page):
        title = demo_page.locator(".topnav-brand-name")
        assert title.text_content().strip() == "DOCSight"

    def test_live_view_active_by_default(self, demo_page):
        live_nav = demo_page.locator('.nav-item[data-view="live"]')
        assert "active" in live_nav.get_attribute("class")


class TestNavigation:
    """Top navigation switching."""

    def test_group_panel_opens_with_arrow_down_and_cycles_with_arrows(self, demo_page):
        toggle = demo_page.locator("#nav-toggle-signal")
        toggle.focus()
        toggle.press("ArrowDown")
        expect(demo_page.locator("#nav-panel-signal")).to_be_visible()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        focused = lambda: demo_page.evaluate("document.activeElement.getAttribute('data-view')")
        assert focused() == "trends"
        demo_page.keyboard.press("ArrowDown")
        assert focused() == "channels"
        demo_page.keyboard.press("ArrowUp")
        demo_page.keyboard.press("ArrowUp")
        last = demo_page.locator("#nav-panel-signal .nav-item[data-view]").last.get_attribute("data-view")
        assert focused() == last
        demo_page.keyboard.press("Escape")
        expect(demo_page.locator("#nav-panel-signal")).to_be_hidden()
        assert demo_page.evaluate("document.activeElement.id") == "nav-toggle-signal"

    def test_only_one_group_is_open_and_outside_click_closes_it(self, demo_page):
        demo_page.locator("#nav-toggle-signal").click()
        demo_page.locator("#nav-toggle-cases").click()
        expect(demo_page.locator("#nav-panel-signal")).to_be_hidden()
        expect(demo_page.locator("#nav-panel-cases")).to_be_visible()
        demo_page.mouse.click(700, 600)
        expect(demo_page.locator("#nav-panel-cases")).to_be_hidden()
        expect(demo_page.locator("#nav-toggle-cases")).to_have_attribute("aria-expanded", "false")

    def test_deep_link_marks_view_and_its_group_active(self, demo_page):
        base = demo_page.url.split("#")[0]
        demo_page.goto(base + "#channels")
        demo_page.wait_for_selector("#view-channels.active")
        expect(demo_page.locator("#nav-toggle-signal")).to_have_class(re.compile(r"\bactive\b"))
        expect(demo_page.locator('#topnav .nav-item[data-view="channels"]')).to_have_attribute("aria-current", "page")
        expect(demo_page.locator('#topnav .nav-item[data-view="live"]')).not_to_have_attribute("aria-current", "page")

    # The first selector is the group the click changes; the others must keep their linked value.
    @pytest.mark.parametrize("link,active,option,written", [
        ("trends?range=7d", ["#trend-tabs .active"], '#trend-tabs [data-range="30d"]', "trends?range=30d"),
        ("modulation?dir=ds&days=30", ["#modulation-range-tabs .active", "#modulation-direction-tabs .active"],
         '#modulation-range-tabs [data-days="7"]', "modulation?dir=ds&days=7"),
        ("speedtest?range=30", ["#speedtest-tabs .active"], '#speedtest-tabs [data-value="90"]', "speedtest?range=90"),
        ("correlation?range=7d", ["#correlation-tabs .active"], '#correlation-tabs [data-value="6h"]', "correlation?range=6h"),
        ("events?severity=warning&device=1", ["#events-severity-tabs .active", "#device-filter-pill"],
         '#events-severity-tabs [data-severity="critical"]', "events?severity=critical&device=1"),
        ("connection-monitor?range=7d", ["#cm-range-tabs .active"], '#cm-range-tabs [data-cm-range="86400"]',
         "connection-monitor?range=1d"),
    ], ids=["trends", "modulation", "speedtest", "correlation", "events", "connection-monitor"])
    def test_view_state_lives_in_the_url_and_survives_a_reload(self, demo_page, link, active, option, written):
        base = demo_page.url.split("#")[0]
        view = link.split("?")[0]
        demo_page.goto(f"{base}#{link}")
        demo_page.wait_for_selector(f"#view-{view}.active")
        opened = [demo_page.locator(selector).first for selector in active]
        for control in opened:
            expect(control).to_have_attribute("aria-pressed", "true")
        opened_labels = [control.inner_text().strip() for control in opened]

        demo_page.locator(option).click()
        expect(demo_page).to_have_url(re.compile(re.escape("#" + written) + "$"))

        demo_page.reload()
        demo_page.wait_for_selector(f"#view-{view}.active")
        expect(demo_page.locator(option)).to_have_attribute("aria-pressed", "true")
        # Parameters the click did not touch keep their linked value.
        for selector, label in zip(active[1:], opened_labels[1:]):
            expect(demo_page.locator(selector).first).to_have_text(label)

    def test_top_bar_offers_settings_and_the_more_menu_glossary_and_dark_mode(self, demo_page):
        settings = demo_page.locator('.topnav-actions a.topnav-settings[href$="/settings"]')
        expect(settings).to_be_visible()
        expect(settings).to_have_attribute("aria-label", "Settings")
        demo_page.locator("#nav-toggle-more").click()
        panel = demo_page.locator("#nav-panel-more")
        expect(panel.locator('[data-view="glossary"]')).to_be_visible()
        expect(panel.locator("#theme-toggle-sidebar")).to_be_attached()

    def test_view_changes_update_the_title_and_move_focus_to_the_heading(self, demo_page):
        expect(demo_page).to_have_title("DOCSight")
        expect(demo_page.locator("h1")).to_have_count(1)
        open_view(demo_page, "trends")
        expect(demo_page).to_have_title("Signal Trends · DOCSight")
        expect(demo_page.locator("#view-trends .view-page-title")).to_be_focused()

    def test_skip_link_is_the_first_tab_stop_and_focuses_the_active_view(self, demo_page):
        demo_page.keyboard.press("Tab")
        expect(demo_page.locator("#skip-link")).to_be_focused()
        demo_page.keyboard.press("Enter")
        expect(demo_page.locator("#view-dashboard")).to_be_focused()
        assert demo_page.evaluate("location.hash") == ""

    def test_initial_deep_link_sets_the_title_without_moving_focus(self, page, live_server):
        page.goto(f"{live_server}/#correlation")
        page.wait_for_load_state("networkidle")
        expect(page).to_have_title("Correlation · DOCSight")
        assert page.evaluate("document.activeElement === document.body")

    def test_speed_kpi_opens_speedtest_view_and_uses_rabbit_icon(self, demo_page):
        speed_kpi = demo_page.locator("#home-kpi-speedtest")
        assert speed_kpi.is_visible()
        assert speed_kpi.locator('svg.lucide-rabbit').is_visible()

        speed_kpi.locator(".home-kpi-link").click()

        # The link switches views through the hash router, so wait for it.
        expect(demo_page.locator("#view-speedtest")).to_be_visible()
        expect(demo_page.locator('.nav-item[data-view="speedtest"]')).to_have_class(re.compile(r"\bactive\b"))


class TestDashboardSections:
    """Dashboard content sections in demo mode."""

    def test_demo_badge_visible(self, demo_page):
        badge = demo_page.get_by_text("DEMO", exact=True)
        assert badge.is_visible()

    def test_health_status_shown(self, demo_page):
        word = demo_page.locator(".line-status-word")
        expect(word).to_be_visible()
        expect(word).to_contain_text(re.compile(r"Good|Tolerated|Marginal|Critical"))

    def test_downstream_section(self, demo_page):
        open_view(demo_page, "channels")
        ds = demo_page.locator(".dashboard-channel-panel .channel-title", has_text="Downstream")
        assert ds.is_visible()

    def test_upstream_section(self, demo_page):
        open_view(demo_page, "channels")
        us = demo_page.locator(".dashboard-channel-panel .channel-title", has_text="Upstream")
        assert us.is_visible()

    def test_signal_family_cards_show_ofdma_and_stack_modulation_below_status(self, demo_page):
        open_channel_families(demo_page)
        ofdma_card = demo_page.locator("#metric-us-ofdma-card")
        assert ofdma_card.is_visible()
        assert "US POWER (OFDMA)" in ofdma_card.text_content()
        assert ofdma_card.locator(".metric-status-row .metric-sub-label").text_content() == "Family status"

        geometry = demo_page.evaluate(
            """
            () => {
                const card = document.querySelector('#metric-ds-sc-qam-power-card');
                if (!card) throw new Error('DS SC-QAM power card not found');
                const status = card.querySelector('.metric-status-row');
                const modulation = card.querySelector('.metric-modulation-row');
                if (!status || !modulation) throw new Error('status or modulation row not found');
                const statusRect = status.getBoundingClientRect();
                const modulationRect = modulation.getBoundingClientRect();
                return {
                    statusBottom: statusRect.bottom,
                    modulationTop: modulationRect.top,
                    modulationWidth: modulationRect.width,
                    cardWidth: card.getBoundingClientRect().width,
                };
            }
            """
        )
        assert geometry["modulationTop"] >= geometry["statusBottom"] - 1
        assert geometry["modulationWidth"] >= geometry["cardWidth"] * 0.8

    def test_metric_range_bars_align_on_wide_family_grid(self, demo_page):
        demo_page.set_viewport_size({"width": 1280, "height": 720})
        open_channel_families(demo_page)
        errors_card = demo_page.locator("#metric-errors-card")
        us_scqam_card = demo_page.locator("#metric-us-sc-qam-card")
        assert errors_card.is_visible()
        assert us_scqam_card.is_visible()

        geometry = demo_page.evaluate(
            """
            () => {
                const errorsTrack = document.querySelector('#metric-errors-card .metric-range-track');
                const usTrack = document.querySelector('#metric-us-sc-qam-card .metric-range-track');
                if (!errorsTrack || !usTrack) throw new Error('range tracks not found');
                const errorsRect = errorsTrack.getBoundingClientRect();
                const usRect = usTrack.getBoundingClientRect();
                return { errorsTop: errorsRect.top, usTop: usRect.top };
            }
            """
        )
        assert abs(geometry["errorsTop"] - geometry["usTop"]) <= 2

    def test_signal_family_average_hint_uses_single_line_on_wide_layout(self, demo_page):
        demo_page.set_viewport_size({"width": 1280, "height": 720})
        open_channel_families(demo_page)
        hint = demo_page.locator(".channel-families-hint")
        assert hint.is_visible()

        geometry = hint.evaluate(
            """
            el => {
                const rect = el.getBoundingClientRect();
                const lineHeight = Number.parseFloat(window.getComputedStyle(el).lineHeight);
                return { height: rect.height, lineHeight };
            }
            """
        )
        assert geometry["height"] <= geometry["lineHeight"] * 1.5

    def test_long_device_meta_values_keep_icons_visible_when_truncated(self, demo_page):
        demo_page.set_viewport_size({"width": 768, "height": 900})
        cases = [
            ("lucide-router", "Vodafone Station (TG6442VF/TG3442DE) with intentionally long vendor model label"),
            ("lucide-package", "AR01.04.046.25_072922_7244.PC20.10-X1-GA-RDKB-INT intentionally long firmware label"),
        ]

        for viewport_width in (768, 390):
            demo_page.set_viewport_size({"width": viewport_width, "height": 900})
            for icon_class, long_value in cases:
                metrics = demo_page.evaluate(
                    """({ iconClass, longValue }) => {
                        const item = Array.from(document.querySelectorAll('.dashboard-view .insights-meta .hero-meta-item'))
                            .find((el) => el.querySelector('svg.' + iconClass));
                        if (!item) throw new Error(iconClass + ' meta item not found');

                        const icon = item.querySelector('svg.' + iconClass);
                        const label = item.querySelector('.hero-meta-label');
                        if (!label) throw new Error(iconClass + ' label not found');
                        label.textContent = longValue;
                        const popover = item.querySelector('.glossary-popover');
                        if (popover) popover.textContent = longValue;
                        item.setAttribute('title', longValue);
                        item.setAttribute('aria-label', longValue);

                        const itemRect = item.getBoundingClientRect();
                        const iconRect = icon.getBoundingClientRect();
                        return {
                            itemLeft: itemRect.left,
                            itemRight: itemRect.right,
                            itemWidth: itemRect.width,
                            textScrollWidth: label.scrollWidth,
                            textClientWidth: label.clientWidth,
                            iconLeft: iconRect.left,
                            iconRight: iconRect.right,
                            iconWidth: iconRect.width,
                        };
                    }""",
                    {"iconClass": icon_class, "longValue": long_value},
                )

                assert metrics["itemWidth"] > 44
                assert metrics["textScrollWidth"] > metrics["textClientWidth"]
                assert metrics["iconWidth"] > 0
                assert metrics["iconLeft"] >= metrics["itemLeft"]
                assert metrics["iconRight"] <= metrics["itemRight"]

    def test_device_meta_value_reveals_full_value_on_focus_and_click(self, demo_page):
        item = demo_page.locator(".dashboard-view .insights-meta .hero-meta-item", has=demo_page.locator("svg.lucide-router")).first
        assert item.is_visible()
        assert item.get_attribute("role") == "button"
        assert item.get_attribute("tabindex") == "0"
        assert item.get_attribute("aria-expanded") == "false"
        assert item.locator(".hero-meta-label").text_content().strip() == "Demo Router"
        assert "Demo Router" in item.locator(".glossary-popover").text_content()

        item.focus()
        overlay = demo_page.locator("#glossary-popover-overlay")
        assert overlay.is_visible()
        assert item.get_attribute("aria-expanded") == "true"
        assert "Demo Router" in overlay.text_content()

        demo_page.keyboard.press("Escape")
        assert not overlay.is_visible()
        assert item.get_attribute("aria-expanded") == "false"

        item.click()
        assert overlay.is_visible()
        assert item.get_attribute("aria-expanded") == "true"
        assert "Demo Router" in overlay.text_content()

    def test_device_meta_value_popover_stays_near_tapped_mobile_item(self, demo_page):
        demo_page.set_viewport_size({"width": 390, "height": 900})
        item = demo_page.locator(".dashboard-view .insights-meta .hero-meta-item", has=demo_page.locator("svg.lucide-router")).first
        item.click()

        overlay = demo_page.locator("#glossary-popover-overlay")
        assert overlay.is_visible()

        metrics = demo_page.evaluate(
            """() => {
                const item = Array.from(document.querySelectorAll('.dashboard-view .insights-meta .hero-meta-item'))
                    .find((el) => el.querySelector('svg.lucide-router'));
                const overlay = document.querySelector('#glossary-popover-overlay');
                if (!item || !overlay) throw new Error('meta item or overlay missing');
                const itemRect = item.getBoundingClientRect();
                const overlayRect = overlay.getBoundingClientRect();
                const viewportWidth = document.documentElement.clientWidth;
                return {
                    itemTop: itemRect.top,
                    itemBottom: itemRect.bottom,
                    overlayTop: overlayRect.top,
                    overlayBottom: overlayRect.bottom,
                    overlayLeft: overlayRect.left,
                    overlayRight: overlayRect.right,
                    viewportWidth,
                };
            }"""
        )

        below_gap = abs(metrics["overlayTop"] - metrics["itemBottom"])
        above_gap = abs(metrics["itemTop"] - metrics["overlayBottom"])
        assert min(below_gap, above_gap) <= 24
        assert metrics["overlayLeft"] >= 8
        assert metrics["overlayRight"] <= metrics["viewportWidth"] - 8

    def test_dashboard_refresh_control_is_keyboard_focusable(self, demo_page):
        refresh = demo_page.locator(".hero-refresh-button")
        assert refresh.first.is_visible()
        assert refresh.first.evaluate("el => el.tagName === 'BUTTON' && el.tabIndex >= 0 && !el.disabled")
        offline = demo_page.evaluate("document.documentElement.classList.contains('is-offline')")
        assert refresh.first.evaluate("el => getComputedStyle(el).cursor") == ("not-allowed" if offline else "pointer")

    def test_connection_monitor_source_is_a_keyboard_reachable_link(self, demo_page):
        source = demo_page.locator("#cm-source")
        assert source.count() == 1
        assert source.evaluate("el => el.tagName.toLowerCase()") == "a"
        assert source.get_attribute("href") == "#connection-monitor"

    def test_enabled_connection_monitor_source_summarizes_targets_and_latency(self, demo_page):
        demo_page.route(
            "**/api/connection-monitor/summary",
            lambda route: route.fulfill(
                json={
                    "1": {
                        "label": "Cloudflare",
                        "host": "1.1.1.1",
                        "enabled": True,
                        "avg_latency_ms": 39.9,
                        "sample_count": 12,
                        "min_latency_ms": 37.2,
                        "max_latency_ms": 43.6,
                        "packet_loss_pct": 0,
                    },
                    "2": {"label": "Off", "host": "9.9.9.9", "enabled": False},
                }
            ),
        )
        demo_page.reload(wait_until="networkidle")

        source = demo_page.locator("#cm-source")
        expect(demo_page.locator("#cm-source-value")).to_have_text("39.9 ms")
        expect(demo_page.locator("#cm-source-state")).to_have_text("1/1 reachable")
        expect(source).to_have_attribute("data-cm-state", "active")
        expect(source).to_have_attribute("data-cm-health", "good")

        source.click()
        expect(demo_page.locator("#view-connection-monitor")).to_be_visible()

    @pytest.mark.parametrize("width", [768, 900, 1280, 390])
    def test_sources_stand_as_a_centered_group_of_equal_columns(self, demo_page, width):
        """One to three sources share one width, stay centered on one row and only stack on phones."""
        demo_page.set_viewport_size({"width": width, "height": 900})
        measure = """() => {
            const nav = document.querySelector('.home-sources').getBoundingClientRect();
            const cols = [...document.querySelectorAll('.home-sources .home-source')].map(el => el.getBoundingClientRect());
            const left = Math.min(...cols.map(r => r.left)), right = Math.max(...cols.map(r => r.right));
            return {count: cols.length, widths: new Set(cols.map(r => Math.round(r.width))).size,
                    rows: new Set(cols.map(r => Math.round(r.top))).size,
                    offset: Math.abs((left + right) / 2 - (nav.left + nav.right) / 2),
                    overflow: document.documentElement.scrollWidth - innerWidth};
        }"""
        source = "document.getElementById('bnetz-source')"
        for count, change in ((3, f"{source}.after({source}.cloneNode(true))"), (2, f"{source}.nextElementSibling.remove()"), (1, f"{source}.remove()")):
            demo_page.evaluate(change)
            row = demo_page.evaluate(measure)
            rows = count if width <= 640 else 1
            assert (row["count"], row["widths"], row["rows"]) == (count, 1, rows) and row["offset"] <= 1 and row["overflow"] <= 0, row

    def test_sources_show_age_reading_trace_and_state(self, demo_page):
        """Connection Monitor: live, latency, 24 h trace, reachable targets; BNetzA: date, share of the tariff, bar, verdict."""
        expect(demo_page.locator("#cm-source")).to_have_attribute("data-cm-state", "active", timeout=15000)
        expect(demo_page.locator("#cm-source")).to_have_accessible_name(re.compile(r"^Connection Monitor live [\d.]+ ms \d+/\d+ reachable$"))
        demo_page.wait_for_function(SPARK_DRAWN, arg=CM_TRACE)
        bnetz = demo_page.locator("#bnetz-source")
        expect(bnetz).to_have_accessible_name(re.compile(r"^BNetzA \S+ \d+ % of tariff \S"))
        assert "--home-source-fill" in bnetz.locator(".home-source-bar").get_attribute("style")
        expect(demo_page.locator(".home-sources a[href='#speedtest']")).to_have_count(0)

    @pytest.mark.parametrize("answer, meta", [({"json": {}}, "text"), ({"status": 503}, "none")])
    def test_a_quiet_connection_monitor_shows_no_live_age_trace_or_lone_dot(self, demo_page, answer, meta):
        demo_page.route("**/api/connection-monitor/summary", lambda route: route.fulfill(**answer))
        demo_page.reload(wait_until="networkidle")
        source = demo_page.locator("#cm-source")
        expect(source).not_to_have_attribute("data-cm-state", "active")
        for part in (".home-source-age", ".home-source-micro"):
            assert source.locator(part).evaluate("el => getComputedStyle(el).visibility") == "hidden"
        dot = source.locator(".home-source-meta").evaluate("el => el.textContent ? 'text' : getComputedStyle(el, '::before').display")
        assert dot == meta

    def test_the_bnetza_date_keeps_its_day_west_of_utc(self, demo_page):
        context = demo_page.context.browser.new_context(timezone_id="America/Los_Angeles", locale="en-US")
        page = context.new_page()
        try:
            page.goto(demo_page.url.split("#")[0], wait_until="networkidle")
            day = page.locator("#bnetz-source time")
            iso = day.get_attribute("datetime")
            expected = page.evaluate("iso => new Intl.DateTimeFormat('en-US', {year: 'numeric', month: '2-digit', day: '2-digit', timeZone: 'UTC'}).format(new Date(iso + 'T00:00:00Z'))", iso)
            expect(day).to_have_text(expected)
        finally:
            context.close()

    def test_speedtest_row_toggles_are_named_and_expose_their_state(self, demo_page):
        demo_page.evaluate("switchView('speedtest')")
        toggle = demo_page.locator("#speedtest-tbody .st-expand-btn").first
        expect(toggle).to_have_accessible_name("Show signal at this time")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        unnamed = demo_page.evaluate(
            """() => [...document.querySelectorAll('#view-speedtest button')]
                .filter((b) => b.offsetParent && !b.innerText.trim() && !b.getAttribute('aria-label')).length"""
        )
        assert unnamed == 0
        toggle.focus()
        toggle.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(demo_page.locator("#" + toggle.get_attribute("aria-controls"))).to_be_visible()

    def test_demo_connection_monitor_source_shows_seeded_latency(self, demo_page):
        expect(demo_page.locator("#cm-source")).to_have_attribute(
            "data-cm-state", "active", timeout=15000
        )
        expect(demo_page.locator("#cm-source-value")).to_contain_text("ms")
        expect(demo_page.locator("#cm-source-state")).to_contain_text("reachable")

    def test_disabled_connection_monitor_source_explains_state_and_opens_settings(self, demo_page):
        demo_page.route("**/api/connection-monitor/summary", lambda route: route.fulfill(json={}))
        demo_page.reload(wait_until="networkidle")

        source = demo_page.locator("#cm-source")
        expect(source).to_have_attribute("data-cm-state", "off")
        expect(demo_page.locator("#cm-source-value")).to_have_text("–")
        expect(demo_page.locator("#cm-source-state")).to_have_text("Off · Turn on in Settings")

        source.focus()
        source.press("Enter")
        demo_page.wait_for_url("**/settings#mod-docsight_connection_monitor")

    def test_docsis_groups_expose_expanded_state(self, demo_page):
        open_view(demo_page, "channels")
        toggle = demo_page.locator("#view-channels .docsis-group-toggle").first
        assert toggle.evaluate("node => node.tagName") == "BUTTON"
        assert toggle.get_attribute("aria-expanded") == "false"
        assert toggle.get_attribute("aria-controls")
        assert toggle.locator("a, button, input, [tabindex], .glossary-hint").count() == 0
        toggle.press("Enter")
        assert toggle.get_attribute("aria-expanded") == "true"

    def test_docsis_group_glossary_hint_opens_the_glossary_without_toggling_the_group(self, demo_page):
        open_view(demo_page, "channels")
        header = demo_page.locator("#view-channels .docsis-group-header").first
        toggle = header.locator(".docsis-group-toggle")
        header.scroll_into_view_if_needed()
        header.locator(".glossary-hint").click()
        expect(demo_page.locator("#glossary-popover-overlay")).to_be_visible()
        expect(toggle).to_have_attribute("aria-expanded", "false")
        demo_page.keyboard.press("Escape")

        # The rest of the row still opens the group.
        header.locator(".docsis-group-count").click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        expect(header.locator("xpath=..")).to_have_class(re.compile(r"\bopen\b"))


@pytest.fixture
def navigator_online(context):
    """Opt-in for the refresh tests: they need navigator.onLine === true, which a network-isolated local run reports
    as false. Simulates the property before any page script, also before demo_page navigates; it does not test real
    online detection, and the offline tests do not use it."""
    context.add_init_script("Object.defineProperty(navigator, 'onLine', {configurable: true, get: () => true});")


@pytest.mark.usefixtures("navigator_online")
class TestSignalRefresh:
    def test_refresh_keeps_real_hero_and_cached_sparse_sparks_then_updates(self, page, live_server):
        from tests.e2e.support.signal_trends import start, painted, rows, wait_count, click_refresh, toggle_theme
        requests = start(page, live_server)
        painted(page)
        page.wait_for_load_state('networkidle')
        page.evaluate("window.savedHero = document.querySelector('#hero-trend-chart'); window.savedCanvas = savedHero.querySelector('canvas'); window.savedBitmap = savedCanvas.toDataURL();")
        held = []
        page.route('**/api/trends/signal?*', lambda route: held.append(route))
        click_refresh(page)
        wait_count(page, held, 1)
        assert page.evaluate("savedHero === document.querySelector('#hero-trend-chart') && savedCanvas.isConnected && savedCanvas.toDataURL() === savedBitmap")
        toggle_theme(page)
        assert len(held) == 1
        held[0].fulfill(json=rows(8))
        painted(page, 8)
        wait_count(page, requests['legacy'], 2)
        assert page.evaluate('!savedCanvas.isConnected')
        assert page.locator('body > .uplot-tooltip').count() == 1

    def test_refresh_replaces_family_cards_and_redraws_cached_sparks_when_shown(self, page, live_server):
        from tests.e2e.support.signal_trends import start, painted, wait_count, click_refresh, spark_pixels, show_family_sparks
        requests = start(page, live_server)
        painted(page)
        page.wait_for_load_state('networkidle')
        page.evaluate("window.savedSpark = document.querySelector('#spark-errors')")
        held = []
        page.route('**/api/trends/signal?*', lambda route: held.append(route))
        click_refresh(page)
        wait_count(page, held, 1)
        # The refreshed snapshot replaced the Channels page values; the cache paints them once visible.
        assert page.evaluate("!savedSpark.isConnected && !!document.querySelector('#spark-errors')")
        assert len(requests['legacy']) == 1
        show_family_sparks(page)
        assert spark_pixels(page, '#spark-errors')

    def test_stale_signal_and_theme_during_fetch_cannot_overwrite_newer_data(self, page, live_server):
        from tests.e2e.support.signal_trends import start, painted, rows, wait_count, click_refresh, toggle_theme
        held = []
        requests = start(page, live_server, signal=lambda route: held.append(route))
        wait_count(page, held, 1)
        toggle_theme(page)
        assert len(held) == 1
        click_refresh(page)
        wait_count(page, held, 2)
        toggle_theme(page)
        held[1].fulfill(json=rows(20))
        painted(page, 20)
        held[0].fulfill(json=rows(1))
        page.wait_for_load_state('networkidle')
        assert page.evaluate('dashboardTrendsProbe.charts.at(-1).data[1][0]') == 20
        assert len(held) == 2
        assert len(requests['legacy']) == 1

    def test_html_refresh_race_uses_latest_response(self, page, live_server):
        from tests.e2e.support.signal_trends import start, painted, wait_count, click_refresh, wait_js
        start(page, live_server)
        painted(page)
        page.wait_for_load_state('networkidle')
        # The refresh asks only for the dashboard fragment, never the whole page.
        html = page.request.get(live_server + '/?fragment=dashboard').text()
        assert '<html' not in html and '<script' not in html and 'id="view-dashboard"' in html
        held = []
        page.route(live_server + '/?fragment=dashboard', lambda route: held.append(route))
        page.clock.install()
        click_refresh(page)
        wait_count(page, held, 1)
        page.clock.run_for(10001)  # Existing user refresh cooldown.
        click_refresh(page)
        wait_count(page, held, 2)
        newer = html.replace('24h signal trend', 'Newest trend marker')
        held[1].fulfill(content_type='text/html', body=newer)
        wait_js(page, "() => document.querySelector('#view-dashboard').textContent.includes('Newest trend marker')")
        held[0].fulfill(content_type='text/html', body=html.replace('24h signal trend', 'Stale trend marker'))
        page.wait_for_timeout(100)
        assert 'Newest trend marker' in page.locator('#view-dashboard').text_content()
        assert 'Stale trend marker' not in page.locator('#view-dashboard').text_content()

    @pytest.mark.allow_browser_errors("the signal API answers 503 on purpose; the hero chart logs the handled failure")
    def test_refresh_failure_retains_chart_and_modules_still_update(self, page, live_server):
        from tests.e2e.support.signal_trends import start, painted, wait_count, click_refresh, spark_pixels, show_family_sparks
        requests = start(page, live_server)
        painted(page)
        page.wait_for_load_state('networkidle')
        page.evaluate("window.savedCanvas = document.querySelector('#hero-trend-chart canvas')")
        page.route('**/api/trends/signal?*', lambda route: route.fulfill(status=503, json={}))
        click_refresh(page)
        wait_count(page, requests['legacy'], 2)
        page.wait_for_load_state('networkidle')
        assert page.evaluate('savedCanvas.isConnected')
        show_family_sparks(page)
        assert spark_pixels(page, '#spark-errors')


def _check_for_new_data(page):
    """Coming back to the tab checks the fragment at once; waits until the page has handled the answer."""
    with page.expect_response(lambda r: "fragment=dashboard" in r.url) as response:
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_load_state("networkidle")
    return response.value


def _open_channel_day(page, index=1):
    seg = page.locator(".line-status .ls-seg[data-selector]").nth(index)
    seg.click()
    expect(seg).to_have_attribute("aria-expanded", "true")
    return seg


def _serve_fragment(page, etag, change=lambda body: body, status=200, headers=None):
    """Answers the next fragment requests from the real fragment, changed, under a new ETag; returns the
    If-None-Match headers the page sent."""
    sent = []

    def serve(route):
        sent.append(route.request.headers.get("if-none-match"))
        real = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
        body = change(route.fetch(headers=real).text())
        route.fulfill(status=status, body=body, headers=headers or {"ETag": etag, "Content-Type": "text/html"})

    page.route("**/?fragment=dashboard*", serve)
    return sent


class TestCalmRefresh:
    """The minute check leaves Home alone until what it shows changes; then the user's place survives."""

    def test_unchanged_reading_leaves_open_details_and_sources_alone(self, demo_page):
        seg = _open_channel_day(demo_page)
        demo_page.evaluate("window.before = document.getElementById('cm-source')")
        assert _check_for_new_data(demo_page).status == 304
        expect(seg).to_have_attribute("aria-expanded", "true")
        assert demo_page.evaluate("window.before === document.getElementById('cm-source')")

    @pytest.mark.parametrize("focus", [".ls-seg[aria-expanded='true']", ".ls-detail-step[data-step='1']"])
    def test_new_reading_reopens_the_detail_and_keeps_focus_scroll_and_sources(self, demo_page, focus):
        _open_channel_day(demo_page)
        demo_page.locator(".line-status " + focus).focus()
        demo_page.wait_for_function("() => document.getElementById('cm-source').dataset.cmState !== 'unknown'")
        demo_page.evaluate("window.before = document.getElementById('cm-source'); window.beforeValue = before.textContent;"
                           "window.oldStrip = document.querySelector('.line-status-strip'); window.scrollTo(0, 240);"
                           "window.speedBefore = document.getElementById('spark-speed').toDataURL()")
        ago = demo_page.evaluate("Math.floor(Date.now() / 1000) - 300")
        _serve_fragment(demo_page, '"newer"', lambda body: re.sub(r'data-spark-values="[^"]*"', 'data-spark-values="100,200,300"',
                                                                re.sub(r'data-snapshot-at="\d+"', f'data-snapshot-at="{ago}"', body)))
        assert _check_for_new_data(demo_page).status == 200
        demo_page.wait_for_function("() => !oldStrip.isConnected")  # Home was rebuilt from the new reading
        demo_page.wait_for_function(SPARK_DRAWN, arg=HOME_TRACES)
        demo_page.wait_for_function("() => document.getElementById('spark-speed').toDataURL() !== speedBefore")  # the new speedtests
        day = demo_page.locator("#bnetz-source time")
        expect(day).to_have_text(demo_page.evaluate("iso => formatDocsightTime(iso, 'date')", day.get_attribute("datetime")))
        expect(demo_page.locator(".line-status .ls-seg[aria-expanded='true']")).to_have_count(1)
        expect(demo_page.locator(".ls-detail:not([hidden])")).to_have_count(1)
        demo_page.wait_for_function("focus => document.activeElement.matches(focus)", arg=focus)
        assert demo_page.evaluate("Math.abs(window.scrollY - 240) <= 2")
        assert demo_page.evaluate("window.before === document.getElementById('cm-source') && before.textContent === beforeValue")
        assert demo_page.locator("#view-dashboard svg.lucide").count() > 0
        expect(demo_page.locator("#snapshot-age .snapshot-age-text")).to_have_text("Last reading 5 min ago")
        expect(demo_page.locator("#snapshot-age .snapshot-age-time")).to_have_text("5m")

    @pytest.mark.parametrize("answer", ["redirect", "no-home"])
    def test_an_answer_without_home_changes_nothing(self, demo_page, answer):
        seg = _open_channel_day(demo_page)
        etag = demo_page.evaluate("document.getElementById('view-dashboard').dataset.etag")
        if answer == "redirect":
            sent = _serve_fragment(demo_page, None, status=302, headers={"Location": "/static/manifest.json"})
        else:
            sent = _serve_fragment(demo_page, '"other"', lambda body: "<p>Signed out</p>")
        _check_for_new_data(demo_page)
        expect(seg).to_have_attribute("aria-expanded", "true")
        _check_for_new_data(demo_page)
        assert sent[-1] == etag  # The page still holds the tag of what it shows.

    def test_overlapping_checks_end_on_the_newest_reading(self, demo_page):
        held, sent = [], []

        def serve(route):
            sent.append(route.request.headers.get("if-none-match"))
            if not held:
                held.append(route)
                return
            real = {k: v for k, v in route.request.headers.items() if k.lower() != "if-none-match"}
            body = route.fetch(headers=real).text().replace("</section>", "<p id='newest-reading'></p></section>", 1)
            route.fulfill(status=200, body=body, headers={"ETag": '"two"', "Content-Type": "text/html"})

        demo_page.route("**/?fragment=dashboard*", serve)
        demo_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        demo_page.wait_for_function("() => true")
        while not held:
            demo_page.wait_for_timeout(20)
        _check_for_new_data(demo_page)
        expect(demo_page.locator("#newest-reading")).to_have_count(1)
        held[0].fulfill(status=200, body="<div id='view-dashboard'>stale</div>", headers={"ETag": '"one"', "Content-Type": "text/html"})
        demo_page.wait_for_timeout(200)
        expect(demo_page.locator("#newest-reading")).to_have_count(1)
        demo_page.unroute("**/?fragment=dashboard*")
        sent_next = _serve_fragment(demo_page, '"three"')
        _check_for_new_data(demo_page)
        assert sent_next == ['"two"']

    def test_a_channel_that_is_gone_stays_closed(self, demo_page):
        seg = _open_channel_day(demo_page)
        selector = seg.get_attribute("data-selector")
        _serve_fragment(demo_page, '"gone"', lambda body: body.replace(f'data-selector="{selector}"', 'data-selector="gone"'))
        assert _check_for_new_data(demo_page).status == 200
        expect(demo_page.locator(".line-status .ls-seg[aria-expanded='true']")).to_have_count(0)

    def test_phones_show_the_reading_time(self, demo_page):
        demo_page.set_viewport_size({"width": 390, "height": 844})
        expect(demo_page.locator("#snapshot-age .snapshot-age-time")).to_be_in_viewport()

    @pytest.mark.usefixtures("navigator_online")
    def test_a_routine_check_waits_for_a_refresh_the_user_asked_for(self, demo_page):
        demo_page.route("**/api/poll", lambda route: route.fulfill(json={"success": True}))
        held = []
        demo_page.route("**/?fragment=dashboard*", lambda route: held.append(route))
        try:
            with demo_page.expect_request("**/?fragment=dashboard*"):
                demo_page.locator(".hero-refresh-button").click()
            demo_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            demo_page.wait_for_timeout(300)
            assert len(held) == 1 and "if-none-match" not in held[0].request.headers
        finally:
            for route in held:
                route.continue_()

    @pytest.mark.usefixtures("navigator_online")
    @pytest.mark.parametrize("trigger", ["redirect", "401", "poll"])
    def test_expired_session_redirects_to_login(self, page, path_prefix_servers, trigger):
        login_url = f"{path_prefix_servers['app_url']}/login"
        page.goto(login_url)
        page.fill('input[name="password"]', path_prefix_servers["password"])
        page.click('button[type="submit"]')
        expect(page.locator("#view-dashboard")).to_be_visible()
        page.wait_for_load_state("networkidle")

        if trigger == "401":
            page.route(re.compile(r"[?&]fragment=dashboard\b"), lambda route: route.fulfill(status=401, body=""))
        else:
            page.context.clear_cookies()

        if trigger == "poll":
            page.locator(".hero-refresh-button").click()
        else:
            assert _check_for_new_data(page).status == (401 if trigger == "401" else 302)

        page.wait_for_url(login_url, timeout=10000)
        expect(page.locator('input[name="password"]')).to_be_visible()

    def test_network_error_stays_on_dashboard(self, demo_page):
        seg = _open_channel_day(demo_page)
        url_before = demo_page.url
        demo_page.route("**/?fragment=dashboard*", lambda route: route.abort("failed"))
        with demo_page.expect_console_message(lambda m: m.type == "warning" and "Auto-refresh failed:" in m.text):
            demo_page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        assert demo_page.url == url_before
        expect(demo_page.locator("#view-dashboard")).to_be_visible()
        expect(seg).to_have_attribute("aria-expanded", "true")


class TestHomeOverview:
    """Calm Home: key figures, findings, recent events, and the source row."""

    def test_recent_events_show_the_three_newest_with_type_labels(self, demo_page):
        items = demo_page.locator("#home-events-list > li > a.home-event")
        expect(items).to_have_count(3)
        api = demo_page.request.get(demo_page.url.split("#")[0] + "api/events?limit=3&exclude_operational=true").json()
        labels = demo_page.evaluate("[...document.querySelectorAll('#home-events-list .home-event-text b')].map(b => b.textContent)")
        expected = demo_page.evaluate("types => types.map(type => T['event_type_' + type])", [ev["event_type"] for ev in api["events"]])
        assert labels == expected
        items.first.click()
        expect(demo_page.locator("#view-events")).to_be_visible()

    def test_recent_events_explain_an_empty_log(self, demo_page):
        demo_page.route("**/api/events?limit=3*", lambda route: route.fulfill(json={"events": [], "unacknowledged_count": 0}))
        demo_page.evaluate("loadHomeEvents()")
        expect(demo_page.locator("#home-events-list .home-events-empty")).to_have_text("No events yet.")

    def test_key_figures_open_their_detail_views(self, demo_page):
        demo_page.locator("#home-kpi-downstream .home-kpi-link").click()
        expect(demo_page.locator("#channel-panel-status")).to_be_visible()
        open_view(demo_page, "live")
        demo_page.locator("#home-kpi-errors .home-kpi-link").click()
        expect(demo_page.locator("#view-trends")).to_be_visible()

    def test_the_finding_and_its_advice_show_without_a_click(self, demo_page):
        finding = demo_page.locator(".home-findings .insight-card").first
        expect(finding.locator(".home-findings-lead")).to_be_visible()
        expect(finding.locator(".insight-action")).to_be_visible()

    @pytest.mark.parametrize("width", [320, 360, 390])
    def test_the_status_card_fits_narrow_phones(self, demo_page, width):
        demo_page.set_viewport_size({"width": width, "height": 800})
        outside = demo_page.evaluate(
            """() => {
                const right = document.querySelector('.dashboard-hero').getBoundingClientRect().right;
                return [...document.querySelectorAll('.line-status *')]
                    .filter(el => el.getClientRects().length && el.getBoundingClientRect().right > right + 1)
                    .map(el => el.className);
            }"""
        )
        assert outside == []

    def test_four_key_figures_wrap_in_pairs(self, demo_page):
        expect(demo_page.locator(".home-kpi")).to_have_count(4)
        for width, rows in ((1280, 1), (820, 2), (390, 2)):
            demo_page.set_viewport_size({"width": width, "height": 900})
            tops = demo_page.evaluate("[...document.querySelectorAll('.home-kpi')].map(el => Math.round(el.getBoundingClientRect().top))")
            assert len(set(tops)) == rows and tops.count(tops[0]) == 4 // rows, (width, tops)

    def test_recent_event_texts_line_up(self, demo_page):
        expect(demo_page.locator("#home-events-list .home-event-text")).to_have_count(3)
        demo_page.evaluate("document.querySelector('.home-event-time').textContent = '12/08, 08:00 PM'")
        lefts = demo_page.evaluate("[...document.querySelectorAll('.home-event-text')].map(el => el.getBoundingClientRect().left)")
        assert len(set(lefts)) == 1, lefts

    def test_recent_events_show_their_whole_text_on_phones(self, demo_page):
        expect(demo_page.locator("#home-events-list .home-event-text")).to_have_count(3)
        demo_page.set_viewport_size({"width": 390, "height": 844})
        cut = demo_page.evaluate("[...document.querySelectorAll('.home-event-text')].filter(el => el.scrollWidth > el.clientWidth + 1).length")
        assert cut == 0

    def test_home_has_no_metric_cards_and_stacks_without_overflow(self, demo_page):
        expect(demo_page.locator("#view-dashboard .metric-card")).to_have_count(0)
        for width in (393, 760, 1100):
            demo_page.set_viewport_size({"width": width, "height": 900})
            overflow = demo_page.evaluate(
                "() => [...document.querySelectorAll('.home-kpis, .home-split, .home-sources')]"
                ".some(el => el.scrollWidth > el.clientWidth + 1)"
            )
            assert overflow is False, width

    @pytest.mark.usefixtures("navigator_online")
    def test_refresh_keeps_the_family_section_open(self, demo_page):
        open_channel_families(demo_page)
        open_view(demo_page, "live")
        # The E2E server has no collector, so a real poll fails and the page would not refresh.
        demo_page.route("**/api/poll", lambda route: route.fulfill(json={"success": True}))
        # The refresh replaces the section with the new snapshot's markup; wait for the new node.
        demo_page.evaluate("document.getElementById('channel-families').dataset.beforeRefresh = 'true'")
        demo_page.locator(".hero-refresh-button").click()
        demo_page.wait_for_function("() => !document.getElementById('channel-families').dataset.beforeRefresh")
        expect(demo_page.locator("#channel-families")).to_have_attribute("open", "")
        expect(demo_page.locator("#channel-families #metric-us-ofdma-card")).to_have_count(1)

    @pytest.mark.usefixtures("navigator_online")
    @pytest.mark.parametrize("status", [429, 503])
    def test_refused_refresh_shows_the_server_error(self, demo_page, status):
        demo_page.route("**/api/poll", lambda route: route.fulfill(status=status, json={"success": False, "error": "Poll refused"}))
        demo_page.locator(".hero-refresh-button").click()
        expect(demo_page.locator("#toast .toast-text")).to_have_text("Poll refused")
        expect(demo_page.locator("#toast")).to_have_class(re.compile(r"\btoast-error\b"))

    def test_recent_events_stay_on_one_line_each(self, demo_page):
        heights = demo_page.evaluate(
            "() => [...document.querySelectorAll('#home-events-list .home-event-text')].map(el => el.getBoundingClientRect().height)"
        )
        line = demo_page.evaluate("parseFloat(getComputedStyle(document.querySelector('.home-event-text')).lineHeight) || 24")
        assert heights and all(h <= line * 1.5 for h in heights), heights


class TestLineStatusSegments:
    """Tapping a channel segment on Home shows that channel's last 24 hours."""

    def _segment(self, page, direction, index=0):
        return page.locator(f'.line-status-row[data-direction="{direction}"] .ls-seg[data-selector]').nth(index)

    def test_tap_shows_the_channel_track_and_a_second_tap_closes_it(self, demo_page):
        seg = self._segment(demo_page, "us")
        panel = demo_page.locator("#ls-detail-us")
        expect(panel).to_be_hidden()

        seg.click()
        expect(seg).to_have_attribute("aria-expanded", "true")
        expect(panel.locator(".cs-row .cs-cell")).to_have_count(48)
        expect(panel.locator(".cs-row")).to_have_attribute("data-channel-id", seg.get_attribute("data-channel-id"))
        expect(panel.locator(".ls-detail-title")).to_contain_text("Last 24 hours")

        seg.click()
        expect(panel).to_be_hidden()
        expect(seg).to_have_attribute("aria-expanded", "false")

    def test_arrow_keys_move_between_channels_and_escape_closes(self, demo_page):
        first, second = self._segment(demo_page, "ds", 0), self._segment(demo_page, "ds", 1)
        first.focus()
        demo_page.keyboard.press("ArrowRight")
        expect(second).to_be_focused()
        expect(second).to_have_attribute("tabindex", "0")
        expect(first).to_have_attribute("tabindex", "-1")

        demo_page.keyboard.press("Enter")
        panel = demo_page.locator("#ls-detail-ds")
        expect(panel.locator(".cs-row")).to_be_visible()
        demo_page.keyboard.press("Escape")
        expect(panel).to_be_hidden()
        expect(second).to_be_focused()

    def test_segments_share_one_request_and_the_row_opens_the_charts(self, demo_page):
        requests = []
        demo_page.on("request", lambda req: "/api/channel-status" in req.url and requests.append(req.url))
        self._segment(demo_page, "ds", 2).click()
        expect(demo_page.locator("#ls-detail-ds .cs-row")).to_be_visible()
        self._segment(demo_page, "us", 0).click()
        expect(demo_page.locator("#ls-detail-us .cs-row")).to_be_visible()
        assert len(requests) == 1 and "range=1d" in requests[0]

        row = demo_page.locator("#ls-detail-us .cs-row")
        direction, channel = row.get_attribute("data-direction"), row.get_attribute("data-channel-id")
        row.click()
        expect(demo_page.locator("#channel-panel-timeline")).to_be_visible()
        expect(demo_page.locator("#channel-select")).to_have_value(re.compile(rf"^{direction}-(selector-c1_\S+|{channel})$"))
        expect(demo_page.locator('#channel-time-tabs .segmented-option.active')).to_have_attribute("data-value", "1d")

    def test_previous_and_next_step_through_the_strip_on_a_phone(self, demo_page):
        demo_page.set_viewport_size({"width": 393, "height": 900})
        first = self._segment(demo_page, "ds", 0)
        first.click()
        panel = demo_page.locator("#ls-detail-ds")
        previous, following = panel.locator('.ls-detail-step[data-step="-1"]'), panel.locator('.ls-detail-step[data-step="1"]')
        expect(previous).to_be_disabled()

        following.click()
        second = self._segment(demo_page, "ds", 1)
        expect(second).to_have_attribute("aria-expanded", "true")
        expect(first).to_have_attribute("aria-expanded", "false")
        expect(panel.locator(".cs-row")).to_have_attribute("data-channel-id", second.get_attribute("data-channel-id"))
        expect(panel.locator('.ls-detail-step[data-step="1"]')).to_be_focused()
        box = panel.locator('.ls-detail-step[data-step="1"]').bounding_box()
        assert box["width"] >= 24 and box["height"] >= 24


class TestStatusFirst:
    """The line status and the first key figures come before notices and the chart."""

    def test_phone_shows_status_and_two_key_figures_in_the_first_screen(self, page, live_server):
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(live_server)
        page.wait_for_load_state("networkidle")
        expect(page.locator("#demo-banner")).to_be_visible()

        layout = page.evaluate(
            """() => {
                const bar = document.querySelector('#main-nav');
                const barTop = bar ? bar.getBoundingClientRect().top : innerHeight;
                const bottom = sel => document.querySelector(sel).getBoundingClientRect().bottom;
                const meta = document.querySelector('.insights-meta .hero-meta');
                const tops = [...meta.querySelectorAll('.hero-meta-item')].filter(el => el.offsetParent).map(el => Math.round(el.getBoundingClientRect().top));
                return {
                    visibleBottom: Math.min(innerHeight, barTop),
                    status: bottom('.line-status-word'),
                    first: bottom('#home-kpi-downstream .home-kpi-value'),
                    second: bottom('#home-kpi-upstream .home-kpi-value'),
                    metaRows: Math.max(...tops) - Math.min(...tops),
                    overflow: document.documentElement.scrollWidth > innerWidth,
                };
            }"""
        )
        assert layout["status"] < layout["visibleBottom"]
        assert layout["first"] <= layout["visibleBottom"] and layout["second"] <= layout["visibleBottom"], layout
        assert layout["metaRows"] <= 4, layout
        assert layout["overflow"] is False

    def test_touch_controls_are_large_enough(self, live_server, browser):
        """On touch screens every control outside the channel strips is at least 44px tall."""
        for width, height in ((390, 844), (820, 1180)):
            context = browser.new_context(viewport={"width": width, "height": height}, has_touch=True, is_mobile=True)
            page = context.new_page()
            page.goto(live_server)
            page.wait_for_load_state("networkidle")
            small = page.evaluate(
                """() => [...document.querySelectorAll('#view-dashboard :is(button, a[href], summary, [tabindex="0"]):not(.ls-seg)')]
                    .map(el => [el.className, el.getBoundingClientRect()])
                    .filter(([, r]) => r.width > 0 && (r.height < 43.5 || r.width < 24))
                    .map(([name, r]) => `${name} ${Math.round(r.width)}x${Math.round(r.height)}`)"""
            )
            context.close()
            assert small == [], (width, small)

    def test_order_is_status_figures_notices_chart(self, demo_page):
        order = demo_page.evaluate(
            """() => ['.dashboard-hero:not(.dashboard-trend)', '.home-kpis', '.notice-line', '.dashboard-trend']
                .map(sel => document.querySelector('#view-dashboard ' + sel).getBoundingClientRect().top)"""
        )
        assert order == sorted(order), order

    def test_meta_row_keeps_refresh_on_one_line_at_1280(self, demo_page):
        demo_page.set_viewport_size({"width": 1280, "height": 800})
        refresh = demo_page.locator(".hero-refresh-button")
        expect(refresh).to_have_accessible_name("Refresh")
        # The demo uptime follows the clock. Measure with its widest value so the
        # result does not depend on the time of day.
        replaced = demo_page.evaluate(
            """() => {
                // The visible text node; the hidden explanation sits in the same item.
                const text = [...document.querySelectorAll('.insights-meta .hero-meta-item')]
                    .flatMap(el => [...el.childNodes])
                    .find(n => n.nodeType === Node.TEXT_NODE && /^\\d+d \\d+h \\d+m$/.test(n.textContent.trim()));
                if (!text) return false;
                text.textContent = ' 99d 23h 59m';
                return true;
            }"""
        )
        assert replaced
        tops = demo_page.evaluate(
            "() => [...document.querySelectorAll('.insights-meta .hero-meta-item')].filter(el => el.offsetParent).map(el => el.getBoundingClientRect().top)"
        )
        assert max(tops) - min(tops) < 8, tops

    def test_meta_row_never_wraps_refresh_alone(self, demo_page):
        # Longer real-world values push the row past one line. Grow an earlier item step by
        # step: whenever the row wraps, the refresh button stays next to the reading age.
        demo_page.set_viewport_size({"width": 1280, "height": 800})
        expect(demo_page.locator(".hero-refresh-button")).to_be_visible()
        orphaned = demo_page.evaluate(
            """() => {
                const items = [...document.querySelectorAll('.insights-meta .hero-meta-item')].filter(el => el.offsetParent);
                const grow = items[1];
                const age = document.getElementById('snapshot-age');
                const refresh = document.querySelector('.insights-meta .hero-refresh-button');
                const top = el => el.getBoundingClientRect().top;
                const bad = [];
                let wrapped = false;
                for (let px = 0; px <= 240; px += 2) {
                    grow.style.paddingLeft = px + 'px';
                    grow.style.maxWidth = 'none';
                    if (top(refresh) - top(items[0]) > 8) wrapped = true;
                    if (Math.abs(top(age) - top(refresh)) >= 8) bad.push(px);
                }
                grow.style.paddingLeft = '';
                grow.style.maxWidth = '';
                return {wrapped, bad};
            }"""
        )
        assert orphaned["wrapped"], orphaned
        assert orphaned["bad"] == [], orphaned


def test_gaming_component_rows_expand_by_click_enter_and_space(demo_page):
    """Component rows act as disclosure buttons for pointer and keyboard users."""
    open_view(demo_page, "gaming")
    row = demo_page.locator("#view-gaming .gaming-comp-row").first
    expect(row).to_have_attribute("aria-expanded", "false")

    row.click()
    expect(row).to_have_attribute("aria-expanded", "true")
    expect(row).to_have_class(re.compile(r"\bopen\b"))

    row.press("Enter")
    expect(row).to_have_attribute("aria-expanded", "false")

    scroll_before = demo_page.evaluate("window.scrollY")
    row.press(" ")
    expect(row).to_have_attribute("aria-expanded", "true")
    assert demo_page.evaluate("window.scrollY") == scroll_before


def test_speedtest_setup_tile_matches_the_other_figures(page, vodafone_tg_server):
    """Without a configured Speedtest Tracker the tile offers the setup, styled like its neighbours."""
    page.goto(vodafone_tg_server.base_url + "/?lang=en", wait_until="networkidle")

    tile = page.locator("#home-kpi-speedtest")
    expect(tile).to_be_visible()
    assert tile.evaluate("node => node.tagName") == "DIV"
    setup = tile.locator("button.home-kpi-link")
    expect(setup).to_contain_text("Speedtest Setup")
    assert setup.evaluate("node => getComputedStyle(node).backgroundColor") == "rgba(0, 0, 0, 0)"
    # The glossary hint is its own control, not nested inside the setup button.
    expect(tile.locator("button .glossary-hint")).to_have_count(0)

    setup.click()
    expect(page.locator("#speedtest-setup-modal")).to_be_visible()
