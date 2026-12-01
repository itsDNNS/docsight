"""Module ownership, routing and dialog behavior in the browser."""

import re

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import _new_target
from tests.e2e.support.lifecycle import running_processes
from tests.e2e.support.profiles import ServerProfile
from tests.e2e.support.navigation import open_view


@pytest.fixture
def root_module_servers(tmp_path_factory):
    """Keep the three delivery states in the root journey only."""
    targets, specs = {}, []
    for state in ("configured", "unconfigured", "disabled"):
        profile = ServerProfile(
            "module-views-" + state, configured=True,
            demo_mode=state != "unconfigured",
            disabled_modules="docsight.journal,docsight.bqm,docsight.speedtest" if state == "disabled" else "",
        )
        target, spec = _new_target("module-views-" + state,
                                   tmp_path_factory.mktemp("module-views-" + state), profile)
        targets[state] = target.base_url
        specs.append(spec)
    with running_processes(specs):
        yield targets


@pytest.fixture
def prefixed_module_server(tmp_path_factory):
    profile = ServerProfile(
        "module-views-docsight", configured=True, demo_mode=True,
        mount_path="/docsight",
    )
    target, spec = _new_target(
        "module-views-docsight",
        tmp_path_factory.mktemp("module-views-docsight"), profile,
    )
    with running_processes([spec]):
        yield target.base_url


def test_root_module_views_settings_disabled_actions_and_mobile_setup(page, root_module_servers):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    base = root_module_servers["configured"]
    for view in ("journal", "bqm", "speedtest"):
        page.goto(base + "/#" + view)
        expect(page.locator("#view-" + view)).to_be_visible()
        page.evaluate("view => { switchView('live'); switchView(view); switchView(view); }", view)
        expect(page.locator("#view-" + view)).to_be_visible()
        expect(page.locator(".main-content > .view.active")).to_have_count(1)
    page.goto(base + "/settings")
    page.wait_for_load_state("networkidle")
    for view in ("journal", "bqm", "speedtest"):
        expect(page.locator(f'script[src*="/modules/docsight.{view}/static/main.js?v="]')).to_have_count(1)

    base = root_module_servers["disabled"]
    page.goto(base + "/#journal")
    expect(page.locator("#view-dashboard")).to_be_visible()
    expect(page.locator(".main-content > .view.active")).to_have_count(1)
    expect(page).to_have_url(base + "/")
    for view in ("journal", "bqm", "speedtest", "unknown"):
        expect(page.locator("#view-" + view)).to_have_count(0)
        expect(page.locator(f'.nav-item[data-view="{view}"]')).to_have_count(0)
        expect(page.locator(f'.nav-item[data-action="open{view.title()}SetupModal"]')).to_have_count(0)
        expect(page.locator(f'script[src*="/modules/docsight.{view}/static/main.js"]')).to_have_count(0)
    for view in ("bqm", "speedtest", "unknown"):
        page.evaluate("view => switchView(view)", view)
        expect(page.locator("#view-dashboard")).to_be_visible()
        expect(page.locator(".main-content > .view.active")).to_have_count(1)
        expect(page).to_have_url(base + "/")
    page.evaluate("switchView('evidence')")
    page.evaluate(
        """
        document.getElementById('evidence-results').hidden = false;
        _evidenceRenderItems(['journal', 'bqm', 'speedtest'].map((key) => ({
            key: key,
            status: 'unavailable',
            hint_key: 'missing',
            action: key === 'journal' ? {view: 'journal', action: 'add_note'} : {view: key}
        })))
        """
    )
    expect(page.locator("#evidence-items .evidence-item").first).to_be_visible()
    expect(page.locator('[data-evidence-view="journal"], [data-evidence-view="bqm"], [data-evidence-view="speedtest"]')).to_have_count(0)
    expect(page.locator('[data-evidence-action="add_note"]')).to_have_count(0)

    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(root_module_servers["unconfigured"])
    connection_panel = page.locator("#nav-panel-connection")
    for view, hook in (("bqm", "Bqm"), ("speedtest", "Speedtest")):
        expect(page.locator("#view-" + view)).to_have_count(0)
        page.locator("#nav-toggle-connection").click()
        expect(connection_panel).to_be_visible()
        trigger = page.locator(f'.nav-item[data-action="open{hook}SetupModal"]')
        expect(trigger).to_be_visible()
        trigger.focus()
        expect(trigger).to_be_focused()
        trigger.press("Enter")
        dialog = page.locator(f"#{view}-setup-modal")
        expect(dialog).to_be_visible()
        close_button = dialog.locator(".modal-close")
        close_button.focus()
        expect(close_button).to_be_focused()
        close_button.press("Enter")
        expect(dialog).not_to_be_visible()
        expect(connection_panel).to_be_hidden()
    assert errors == []


def test_prefixed_module_hash_navigation_and_script_urls(page, prefixed_module_server):
    """Leave other delivery states to the root journey and Python ownership tests."""
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    base = prefixed_module_server
    page.goto(base + "/#journal")
    expect(page.locator("#view-journal")).to_be_visible()
    expect(page.locator(".main-content > .view.active")).to_have_count(1)
    expect(page).to_have_url(base + "/#journal")
    for view in ("journal", "bqm", "speedtest"):
        expect(page.locator(f'script[src^="/docsight/modules/docsight.{view}/static/main.js?v="]')).to_have_count(1)
    for view in ("live", "bqm", "speedtest", "journal"):
        open_view(page, view)
        view_id = "dashboard" if view == "live" else view
        expect(page.locator("#view-" + view_id)).to_be_visible()
        expect(page.locator(".main-content > .view.active")).to_have_count(1)
        expected_hash = "#" if view == "live" else "#" + view
        expect(page).to_have_url(base + "/" + expected_hash)
        assert errors == []
    assert errors == []


def _route_bqm_csv(page, dates, has_png=False):
    """Serve the same two CSV samples for every BQM day and range."""
    from io import BytesIO

    from PIL import Image

    page.route("**/api/bqm/data/dates", lambda route: route.fulfill(json={
        "csv_dates": dates, "png_dates": dates if has_png else [],
    }))
    png = BytesIO()
    Image.new("RGB", (64, 32), "blue").save(png, format="PNG")
    page.route("**/api/bqm/image/2026-*", lambda route: route.fulfill(
        content_type="image/png", body=png.getvalue(),
    ))
    # Both multi-day selections deliberately contain only a single day's samples.
    payload = {"points": 2, "data": {
        "timestamps": ["2026-06-15T12:00:00", "2026-06-15T12:05:00"],
        "latency_avg": [10, 11], "latency_min": [8, 9], "latency_max": [12, 13],
        "lost_polls": [0, 1], "sent_polls": [100, 100],
    }}
    page.route("**/api/bqm/data/range?*", lambda route: route.fulfill(json=payload))
    page.route("**/api/bqm/data/2*", lambda route: route.fulfill(json=payload))


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("light", 390), ("dark", 390)])
@pytest.mark.parametrize("has_png", [False, True], ids=["csv-only", "csv-and-png"])
def test_bqm_quick_selection_and_sparse_range_axes(page, live_server, theme, width, has_png):
    """Real controls and uPlot callbacks retain the selected view with sparse CSV data."""
    from datetime import datetime, timezone

    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.clock.install(time=datetime(2026, 6, 15, 12, tzinfo=timezone.utc))
    page.set_viewport_size({"width": width, "height": 844})
    dates = ["2026-06-15", "2026-06-14", "2026-06-12"]
    _route_bqm_csv(page, dates, has_png)
    page.goto(live_server + "/#bqm")
    page.evaluate("theme => document.documentElement.setAttribute('data-theme', theme)", theme)
    expect(page.locator("#bqm-today-btn")).to_have_attribute("aria-pressed", "true")
    page.evaluate("window.previousBqmChart = charts['bqm-chart-container']")
    page.locator("#bqm-today-btn").click()
    page.wait_for_function("() => charts['bqm-chart-container'] && charts['bqm-chart-container'] !== window.previousBqmChart")

    def selection(name):
        for key in ("today", "yesterday", "7d", "30d"):
            button = page.locator(f"#bqm-{key}-btn")
            expect(button).to_have_attribute("aria-pressed", str(key == name).lower())
            assert button.evaluate("el => el.classList.contains('active')") == (key == name)
        if name:
            active = page.locator(f"#bqm-{name}-btn")
            inactive = page.locator(".bqm-quick:not(.active)").first
            # .segmented-option animates its background; compare the settled colors.
            for button in (active, inactive):
                button.evaluate("el => Promise.all(el.getAnimations().map((animation) => animation.finished))")
            assert active.evaluate("el => getComputedStyle(el).backgroundColor") != inactive.evaluate(
                "el => getComputedStyle(el).backgroundColor")

    def click_chart(selector, modifiers=None):
        page.evaluate("window.previousBqmChart = charts['bqm-chart-container']")
        page.locator(selector).click(modifiers=modifiers or [])
        page.wait_for_function("() => charts['bqm-chart-container'] !== window.previousBqmChart")

    def axis(dates_mode):
        values = page.evaluate("""() => {
            const chart = charts['bqm-chart-container'];
            return chart.axes[0].values(chart, chart.data[0]);
        }""")
        # Axis labels follow the UI language (English here).
        assert values == (["06/15", "06/15"] if dates_mode else ["12:00 PM", "12:05 PM"])
        expect(page.locator("#bqm-chart-container .uplot canvas").first).to_be_visible()

    selection("today")
    for name in ("today", "yesterday", "7d", "30d"):
        if name == "yesterday":
            page.evaluate("startBqmLiveRefresh()")
        click_chart(f"#bqm-{name}-btn")
        selection(name)
        axis(name in ("7d", "30d"))
        if name in ("today", "yesterday"):
            date = dates[0] if name == "today" else dates[1]
            assert page.evaluate("[_bqmRangeStart, _bqmRangeEnd]") == [date, date]
            assert page.evaluate("_bqmLiveTimer === null")
            if has_png:
                expect(page.locator("#bqm-view-toggle")).to_be_visible()
                page.locator("#bqm-toggle-png").click()
                image = page.locator("#bqm-image")
                expect(image).to_be_visible()
                expect(image).to_have_attribute("src", "/api/bqm/image/" + date)
                page.wait_for_function("() => document.getElementById('bqm-image').naturalWidth === 64")
                assert page.evaluate("!charts['bqm-chart-container']")
                click_chart("#bqm-toggle-uplot")
                axis(False)
            else:
                expect(page.locator("#bqm-view-toggle")).not_to_be_visible()
        else:
            expect(page.locator("#bqm-view-toggle")).not_to_be_visible()
    page.locator("#bqm-month-prev").click()
    selection("30d")
    page.locator("#bqm-month-next").click()
    click_chart('.bqm-day[data-date="2026-06-12"]')
    selection(None)
    axis(False)
    click_chart('.bqm-day[data-date="2026-06-14"]', ["Shift"])
    selection(None)
    axis(True)
    click_chart("#bqm-yesterday-btn")
    selection("yesterday")
    axis(False)
    assert errors == []


# Choosing the shown range or day again reloads the chart. The Connection Monitor leads back
# with "Show whole range" below its chart instead of the chart's own reset button.
@pytest.mark.parametrize("view,chart,reload,reset_button", [
    ("connection-monitor?range=7d", "cm-combined-chart", '[data-cm-range="604800"]', "#cm-view-line .cm-view-clear"),
    ("bqm", "bqm-chart-container", "#bqm-today-btn", "#bqm-chart-container .chart-zoom-reset"),
], ids=["connection-monitor", "bqm"])
def test_drag_zoom_shows_a_reset_button_that_outlives_a_reload(page, live_server, view, chart, reload, reset_button):
    """Both zoomable charts share one drag-zoom: a short drag is a click, a reload keeps zoom and button."""
    from datetime import date, timedelta

    # Today in the configured time zone is one of these days.
    _route_bqm_csv(page, [(date.today() + timedelta(days=n)).isoformat() for n in (-1, 0, 1)])
    page.goto(f"{live_server}/?lang=en#{view}", wait_until="networkidle")

    def reloaded():
        page.evaluate(f"window.__chart = charts['{chart}']")
        page.locator(reload).click()
        page.wait_for_function(f"() => charts['{chart}'] && charts['{chart}'] !== window.__chart")

    # BQM shows today's live graph first; choosing the day opens its samples as a chart.
    reloaded()
    over = page.locator(f"#{chart} .u-over")
    expect(over).to_have_attribute("title", "Drag to zoom, double-click to reset")
    over.scroll_into_view_if_needed()
    box = over.bounding_box()
    y = box["y"] + box["height"] / 2

    def drag(start, end):
        page.mouse.move(box["x"] + start, y)
        page.mouse.down()
        page.mouse.move(box["x"] + end, y, steps=4)
        page.mouse.up()

    def state():
        return page.evaluate("""c => {
            const u = charts[c], full = chartXRange(u);
            return {zoom: u._zoomRange || null, view: [u.scales.x.min, u.scales.x.max], full: [full.min, full.max]};
        }""", chart)

    def assert_full_view():
        now = state()
        assert now["zoom"] is None and now["view"] == now["full"]
        expect(reset).not_to_be_visible()

    reset = page.locator(reset_button)
    drag(box["width"] * 0.5, box["width"] * 0.5 + 4)
    assert_full_view()
    # A drag across the whole plot zooms to the bounds already shown.
    drag(0, box["width"] + 20)
    full = state()
    assert [full["zoom"]["min"], full["zoom"]["max"]] == full["view"] == full["full"]
    expect(reset).to_be_visible()
    over.dblclick()
    assert_full_view()

    drag(box["width"] * 0.3, box["width"] * 0.6)
    expect(reset).to_be_visible()
    zoomed = state()
    assert zoomed["view"] == [zoomed["zoom"]["min"], zoomed["zoom"]["max"]]
    reloaded()
    assert state()["view"] == zoomed["view"]
    expect(reset).to_be_visible()

    reset.focus()
    page.keyboard.press("Enter")
    assert_full_view()


def test_bnetz_rows_show_unassessed_verdicts_and_pdf_links_only_where_stored(demo_page):
    """A measurement without a verdict is not shown as "No deviation", and only stored protocols get a PDF link."""
    page = demo_page
    rows = [
        {"id": 1, "date": "2026-11-02", "provider": "Example", "verdict": "unknown", "has_pdf": False,
         "verdict_download": "unknown", "verdict_upload": "unknown", "source": "upload", "measurements": None},
        {"id": 2, "date": "2026-11-01", "provider": "Example", "verdict": "deviation", "has_pdf": True,
         "verdict_download": "deviation", "verdict_upload": "ok", "source": "upload", "measurements": None},
        {"id": 3, "date": "2026-10-31", "provider": "Example", "verdict": "ok", "has_pdf": True,
         "verdict_download": "ok", "verdict_upload": "ok", "source": "upload", "measurements": None},
    ]
    page.route("**/api/bnetz/measurements", lambda route: route.fulfill(json=rows))
    open_view(page, "bnetz")

    verdicts = page.locator("#bnetz-tbody .bnetz-verdict-text")
    expect(verdicts).to_have_text(["Not assessed", "Deviation found", "No deviation"])
    links = page.locator('#bnetz-tbody a[href*="/api/bnetz/pdf/"]')
    expect(links).to_have_count(2)
    expect(links.first).to_have_attribute("href", re.compile(r"/api/bnetz/pdf/2$"))
