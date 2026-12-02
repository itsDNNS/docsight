"""E2E coverage for Connection Monitor workflows."""

import re
import time
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import expect


def test_connection_monitor_uses_shared_page_header_action_layout(demo_page):
    """Connection Monitor range controls should live in the same top header pattern as other views."""
    page = demo_page
    page.evaluate("switchView('connection-monitor')")
    page.wait_for_selector("#view-connection-monitor.active", state="visible")

    header = page.locator("#view-connection-monitor .view-page-header")
    expect(header).to_be_visible()
    expect(header.locator(".view-page-title")).to_have_text("Connection Monitor")
    expect(header.locator(".view-page-actions #cm-range-tabs")).to_be_visible()
    expect(header.locator(".view-page-actions [data-cm-range='3600']")).to_be_visible()
    expect(header.locator(".view-page-actions #cm-capability-info")).to_be_visible()
    expect(page.locator("#view-connection-monitor .cm-control-strip")).to_have_count(0)


def test_connection_monitor_pin_day_action_does_not_shift_range_navigation(demo_page):
    """Showing the 1d-only pin action must not move the time-range navigation."""
    page = demo_page
    page.evaluate("switchView('connection-monitor')")
    page.wait_for_selector("#view-connection-monitor.active", state="visible")

    range_picker = page.locator("#view-connection-monitor .view-page-actions #cm-range-tabs")
    expect(range_picker).to_be_visible()
    before = range_picker.bounding_box()
    assert before is not None

    page.locator("#view-connection-monitor [data-cm-range='86400']").click()
    expect(page.locator("#cm-pin-day-btn")).to_be_visible()

    after = range_picker.bounding_box()
    assert after is not None
    assert abs(before["x"] - after["x"]) <= 1, "1d pin action should not shift the time-range controls horizontally"
    expect(page.locator("#view-connection-monitor #cm-range-tabs #cm-pin-day-btn")).to_have_count(0)


PROBE = {"id": 1, "enabled": True, "label": "Probe", "host": "example.net"}


def _expert(page):
    """Turn on expert mode, which shows the traceroute section."""
    switch = page.locator("#cm-expert-switch")
    if switch.get_attribute("aria-checked") != "true":
        switch.click()
    expect(page.locator("#cm-traceroute-panel")).to_be_visible()


def _open_cm(page, width=1440, range_="7d", query="", expert=False):
    page.set_viewport_size({"width": width, "height": 900 if width > 500 else 844})
    page.goto(page.url.split("#", 1)[0] + f"{query}#connection-monitor?range={range_}", wait_until="networkidle")
    expect(page.locator("#cm-target-numbers .cm-number").first).to_be_visible()
    if expert:
        _expert(page)


def _route_monitor(page, targets, samples, stats, outages):
    """Answer the monitor's data requests; samples and outages are keyed by target id, stats may be a handler."""
    def reply(json):
        return lambda route: route.fulfill(json=json)

    page.route("**/api/connection-monitor/targets", reply(targets))
    for target in targets:
        tid = target["id"]
        page.route(f"**/api/connection-monitor/samples/{tid}?**", reply({"samples": samples.get(tid, []), "meta": {"resolution": "raw"}}))
        page.route(f"**/api/connection-monitor/outages/{tid}?**", reply(outages.get(tid, [])))
    page.route("**/api/connection-monitor/stats?**", stats if callable(stats) else reply(stats))
    page.reload(wait_until="networkidle")
    page.evaluate("switchView('connection-monitor')")


def test_connection_monitor_downloads_live_in_the_more_menu(demo_page):
    """Raw ping logs and outage CSVs per target are one menu away instead of a page panel."""
    page = demo_page
    _open_cm(page)
    expect(page.locator("#cm-raw-log-panel")).to_have_count(0)
    targets = page.locator("#cm-target-numbers .cm-number").count()

    toggle = page.locator("#cm-more > summary")
    expect(toggle).to_have_attribute("aria-label", "More actions")
    menu = page.locator("#cm-more .cm-more-menu")
    expect(menu).to_be_hidden()
    toggle.click()
    expect(menu).to_be_visible()
    expect(menu).to_contain_text("Download raw log")
    expect(menu).to_contain_text("Export outages (CSV)")
    expect(page.locator("#cm-raw-log-links .cm-more-item")).to_have_count(targets)
    expect(page.locator("#cm-export-links .cm-more-item")).to_have_count(targets)

    with page.expect_download() as download:
        page.locator("#cm-raw-log-links .cm-more-item").first.click()
    assert "/api/connection-monitor/export/" in download.value.url
    assert "format=pinglog" in download.value.url
    expect(menu).to_be_hidden()

    toggle.click()
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    expect(toggle).to_be_focused()
    toggle.click()
    page.locator("#cm-outage-heading").click()
    expect(menu).to_be_hidden()


def test_connection_monitor_target_numbers_show_and_hide_lines(demo_page):
    """Each target is a number with its line color and loss; pressing it hides the line and it stays hidden."""
    page = demo_page
    _open_cm(page)
    first = page.locator("#cm-target-numbers .cm-number").first
    expect(first).to_have_attribute("aria-pressed", "true")
    expect(first.locator(".cm-number-loss")).to_contain_text("loss")
    expect(page.locator("#cm-combined-chart .u-legend")).to_have_count(0)
    target_id = first.get_attribute("data-target-id")
    series_shown = """id => {
        const chart = window.charts['cm-combined-chart'];
        const label = document.querySelector(`#cm-target-numbers [data-target-id="${id}"] .cm-number-name`).textContent;
        return chart.series.find(s => String(s.label).startsWith(label)).show;
    }"""
    assert page.evaluate(series_shown, target_id) is True

    first.click()
    expect(first).to_have_attribute("aria-pressed", "false")
    assert page.evaluate(series_shown, target_id) is False

    # A new range redraws the chart; the hidden target stays hidden.
    page.evaluate("window.previousCmChart = window.charts['cm-combined-chart']")
    page.locator('#cm-range-tabs [data-cm-range="86400"]').click()
    page.wait_for_function("() => window.charts['cm-combined-chart'] !== window.previousCmChart")
    expect(page.locator(f'#cm-target-numbers [data-target-id="{target_id}"]')).to_have_attribute("aria-pressed", "false")
    assert page.evaluate(series_shown, target_id) is False
    page.locator(f'#cm-target-numbers [data-target-id="{target_id}"]').click()
    assert page.evaluate(series_shown, target_id) is True


def test_connection_monitor_mobile_keeps_numbers_and_menu_above_the_chart(demo_page):
    """On phones the target numbers and the download menu are reachable before the chart."""
    page = demo_page
    _open_cm(page, width=390)
    numbers = page.locator("#cm-target-numbers").bounding_box()
    toggle = page.locator("#cm-more > summary").bounding_box()
    chart = page.locator("#cm-combined-chart").bounding_box()
    assert numbers["y"] + numbers["height"] <= chart["y"]
    assert toggle["y"] + toggle["height"] <= 844
    assert toggle["width"] >= 44 and toggle["height"] >= 44
    for box in page.locator("#cm-target-numbers .cm-number, #cm-expert-switch").evaluate_all("els => els.map(e => e.getBoundingClientRect().height)"):
        assert box >= 44
    page.locator("#cm-more > summary").click()
    menu = page.locator("#cm-more .cm-more-menu").bounding_box()
    assert menu["x"] >= 0 and menu["x"] + menu["width"] <= 390, menu
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")


@pytest.mark.parametrize("width", [1440, 390])
def test_connection_monitor_keeps_observations_per_target_without_fault_inference(demo_page, width):
    page = demo_page
    page.set_viewport_size({"width": width, "height": 900})
    now = time.time()
    _route_monitor(page, [
        {"id": 1, "enabled": True, "label": "Local probe", "host": "10.0.0.10"},
        {"id": 2, "enabled": True, "label": "Public probe", "host": "example.net"},
    ], {2: [
        {"timestamp": now - 10, "latency_ms": 10, "packet_loss_pct": 0, "sample_count": 1},
        {"timestamp": now - 5, "latency_ms": None, "packet_loss_pct": 100, "sample_count": 1},
        {"timestamp": now, "latency_ms": 30, "packet_loss_pct": 0, "sample_count": 1},
    ]}, {
        "1": {"sample_count": 0, "avg_latency_ms": None, "p95_latency_ms": None, "packet_loss_pct": None},
        "2": {"sample_count": 120, "avg_latency_ms": 21.5, "p95_latency_ms": 48, "packet_loss_pct": 5},
    }, {})

    numbers = page.locator('#cm-target-numbers .cm-number')
    expect(numbers).to_have_count(2)
    expect(numbers.nth(0).locator('.cm-number-name')).to_have_text('Local probe')
    expect(numbers.nth(0).locator('.cm-number-value')).to_have_text('\u2013')
    expect(numbers.nth(0).locator('.cm-number-facts')).to_have_text('P95 \u2013 ms \u00b7 \u2013 loss')
    expect(numbers.nth(1).locator('.cm-number-value')).to_have_text('21.5 ms avg')
    expect(numbers.nth(1).locator('.cm-number-facts')).to_have_text('P95 48.0 ms \u00b7 5.00 % loss')
    expect(numbers.nth(1).locator('.cm-number-loss')).to_have_class(re.compile(r'is-loss'))
    expect(page.locator('#cm-combined-chart .uplot')).to_be_visible()
    expect(page.locator('#cm-export-links .cm-more-item')).to_have_count(2)
    expect(page.locator('#cm-raw-log-links .cm-more-item')).to_have_count(2)
    expect(page.locator('.cm-diagnosis, #cm-stats-cards, #cm-availability')).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth + 1')


@pytest.mark.parametrize("duration_format", ["native", "fallback"])
def test_connection_monitor_outage_durations_are_whole_units(demo_page, duration_format):
    """Outage durations arrive with one decimal and must not leak float noise into the log."""
    page = demo_page
    if duration_format == "fallback":
        page.add_init_script("delete Intl.DurationFormat")
    now = time.time()
    _route_monitor(page, [PROBE], {1: [{"timestamp": now, "latency_ms": 12, "packet_loss_pct": 0, "sample_count": 1}]}, {}, {1: [
        {"start": now - 9000, "end": now - 5280, "duration_seconds": 3720.0},
        {"start": now - 3000, "end": now - 2874.7, "duration_seconds": 125.3},
        {"start": now - 600, "end": now - 557.4, "duration_seconds": 42.6},
    ]})

    durations = page.locator("#cm-outage-list .cm-outage-duration")
    expect(durations).to_have_text(["43s", "2m 5s", "1h 2m"])


def test_connection_monitor_tcp_hint_is_keyboard_reachable(demo_page):
    """The TCP mode hint is added after load and must still become a focusable toggletip."""
    page = demo_page
    page.route("**/api/connection-monitor/capability", lambda route: route.fulfill(json={"method": "tcp"}))
    page.reload(wait_until="networkidle")
    page.evaluate("switchView('connection-monitor')")

    hint = page.locator("#cm-capability-info .glossary-hint")
    expect(hint).to_have_attribute("tabindex", "0")
    expect(hint).to_have_attribute("role", "button")


def test_connection_monitor_zoom_has_one_way_back_that_keeps_the_focus(demo_page):
    """After a drag-zoom only "Show whole range" leads back; pressing it hands the focus to the chart."""
    page = demo_page
    page.goto(page.url.split("#", 1)[0] + "#connection-monitor?range=7d", wait_until="networkidle")
    expect(page.locator("#cm-combined-chart .u-over")).to_be_visible()
    _drag(page, 0.3, 0.6)
    expect(page.locator("#cm-combined-chart .chart-zoom-reset")).to_be_hidden()
    clear = page.locator("#cm-view-line .cm-view-clear")
    clear.focus()
    page.keyboard.press("Enter")
    expect(clear).to_have_count(0)
    expect(page.locator("#cm-combined-chart")).to_be_focused()
    expect(page.locator("#cm-combined-chart")).to_have_attribute("role", "region")


@pytest.mark.parametrize("reached,status", [(True, "Ziel erreicht"), (False, "Ziel nicht erreicht")])
def test_connection_monitor_traceroute_result_and_triggers_follow_the_language(demo_page, reached, status):
    """The traceroute banner and the trigger column use the page language instead of English or raw values."""
    page = demo_page
    page.route(re.compile(r".*/api/connection-monitor/traceroute/\d+$"), lambda route: route.fulfill(
        json={"reached_target": reached, "hop_count": 5, "route_fingerprint": "0123456789abcdef"}))
    _open_cm(page, query="?lang=de", expert=True)
    page.locator("#cm-traceroute-target-select").get_by_role("button", name="Cloudflare DNS").click()
    expect(page.locator("#cm-traceroute-tbody td:last-child")).to_have_text(["Manuell", "Paketverlust", "Ausfall"])
    page.locator("#cm-traceroute-btn").click()
    expect(page.locator("#cm-traceroute-result")).to_have_text(f"{status} \u2014 5 Hops, Fingerabdruck: 0123456789ab")


def _fail(route):
    route.fulfill(status=500, body="down")


def _handled(page, matches, action):
    """Run action and return once the page has handled the answer to the request it sends or releases."""
    with page.expect_event("requestfinished", matches):
        action()
    page.evaluate("() => new Promise(resolve => setTimeout(resolve))")


def _answer_late(page, route, **reply):
    """Answer a held request and return once the page has handled the answer."""
    _handled(page, lambda request: request is route.request, lambda: route.fulfill(**reply))


@pytest.mark.parametrize("api", ["samples", "stats", "outages"])
def test_connection_monitor_failed_load_replaces_the_previous_range_with_a_retry(demo_page, api):
    """A failed load after a range change must not leave the previous range on screen as if it were current."""
    page = demo_page
    _open_cm(page)
    pattern = re.compile(rf".*/api/connection-monitor/{api}\b.*")
    page.route(pattern, _fail)
    page.locator('#cm-range-tabs [data-cm-range="86400"]').click()

    empty = page.locator("#cm-no-data")
    expect(empty.locator(".view-empty-title")).to_have_text("Could not load the data")
    for stale in ("#cm-charts-section", "#cm-outage-panel"):
        expect(page.locator(stale)).to_be_hidden()
    page.unroute(pattern)
    empty.locator(".view-empty-action").click()
    expect(empty).to_be_hidden()
    expect(page.locator("#cm-target-numbers .cm-number").first).to_be_visible()


def test_connection_monitor_trace_requests_report_failures(demo_page):
    """Trace history, trace details and a manual run say that their request failed."""
    page = demo_page
    page.route("**/api/connection-monitor/traces/*", _fail)
    page.reload()
    _open_cm(page, expert=True)
    expect(page.locator("#cm-traceroute-tbody tr")).to_have_text(["Network error"])

    page.unroute("**/api/connection-monitor/traces/*")
    page.locator("#cm-traceroute-target-select .cm-chip-btn", has_text="Cloudflare DNS").click()
    toggle = page.locator("#cm-traceroute-tbody .cm-trace-toggle").first
    page.route("**/api/connection-monitor/trace/*", _fail)
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#cm-traceroute-tbody .trace-detail-row")).to_have_text("Network error")

    page.route("**/api/connection-monitor/traceroute/*", _fail)
    page.locator("#cm-traceroute-btn").click()
    expect(page.locator("#cm-traceroute-result")).to_have_text("Network error")
    expect(page.locator("#cm-traceroute-btn")).to_be_enabled()


def test_connection_monitor_settings_report_failed_target_requests(page, live_server):
    """A failed target load is not shown as an empty list, and a failed removal keeps the row with a message."""
    page.route("**/api/connection-monitor/targets", _fail)
    page.goto(f"{live_server}/settings#mod-docsight_connection_monitor", wait_until="networkidle")
    error = page.locator("#cm-targets-error")
    expect(error).to_contain_text("Network error")
    rows = page.locator("#cm-targets-list [data-target-id]")
    expect(rows).to_have_count(0)

    page.unroute("**/api/connection-monitor/targets")
    error.get_by_role("button", name="Try again").click()
    expect(error).to_be_hidden()
    expect(rows.first).to_be_visible()
    count = rows.count()

    page.route("**/api/connection-monitor/targets/*", _fail)
    rows.first.get_by_role("button", name="Remove").click()
    expect(error).to_contain_text("Network error")
    expect(rows).to_have_count(count)


def test_connection_monitor_settings_set_each_targets_port(page, live_server):
    """Each target keeps its own TCP port; there is no global port field that would not apply."""
    saved = []
    page.route("**/api/connection-monitor/targets", lambda route: route.fulfill(json=[
        {"id": 7, "label": "Gateway", "host": "192.0.2.1", "tcp_port": 8443},
    ]))
    page.route("**/api/connection-monitor/targets/7", lambda route: (
        saved.append(route.request.post_data_json), route.fulfill(json={"ok": True})))
    page.goto(f"{live_server}/settings#mod-docsight_connection_monitor")

    expect(page.locator("#connection_monitor_tcp_port")).to_have_count(0)
    port = page.get_by_label("TCP port")
    expect(port).to_have_value("8443")
    port.fill("0")
    # The list sits inside the settings form; a bad port must not block saving the other settings.
    assert page.locator("#settings-form").evaluate("form => form.checkValidity()")
    port.blur()
    expect(port).to_have_value("8443")
    with page.expect_response("**/api/connection-monitor/targets/7"):
        port.fill("80")
        port.blur()
    assert saved == [{"tcp_port": 80}]


def test_connection_monitor_trace_history_keeps_the_last_chosen_target(demo_page):
    """A late history answer for an earlier target must not replace the target chosen after it."""
    page = demo_page
    _open_cm(page, expert=True)
    held = []
    page.route("**/api/connection-monitor/traces/*", lambda route: route.fallback() if held else held.append(route))
    chips = page.locator("#cm-traceroute-target-select .cm-chip-btn")
    chips.filter(has_text="Cloudflare DNS").click()
    chips.filter(has_text="Google DNS").click()
    rows = page.locator("#cm-traceroute-tbody .cm-trace-row")
    expect(rows.first).to_be_visible()
    count = rows.count()

    _answer_late(page, held[0], json=[])
    expect(rows).to_have_count(count)


def test_connection_monitor_keeps_the_target_error_until_targets_load(demo_page):
    """A range change after a failed target load tries the targets again instead of claiming there are none."""
    page = demo_page
    page.route("**/api/connection-monitor/targets", _fail)
    page.reload()
    page.evaluate("switchView('connection-monitor')")
    title = page.locator("#cm-no-data .view-empty-title")
    expect(title).to_have_text("Could not load the data")

    with page.expect_response("**/api/connection-monitor/targets", timeout=5000):
        page.locator('#cm-range-tabs [data-cm-range="86400"]').click()
    expect(title).to_have_text("Could not load the data")


def test_connection_monitor_settings_list_shows_only_the_latest_load(page, live_server):
    """Adding a target reloads the list, and a late answer of an older list load cannot replace a newer one."""
    held = []

    def targets(route):
        if route.request.method == "POST":
            route.fulfill(status=201, json={"id": 999})
        elif held:
            _fail(route)
        else:
            held.append(route)

    page.route("**/api/connection-monitor/targets", targets)
    page.goto(f"{live_server}/settings#mod-docsight_connection_monitor")
    page.locator("#cm-add-target-btn").click()
    retry = page.locator("#cm-targets-error").get_by_role("button", name="Try again")
    expect(retry).to_be_visible()

    _answer_late(page, held[0], json=[{"id": 1, "label": "Old", "host": "old.example"}])
    expect(retry).to_be_visible()
    expect(page.locator("#cm-targets-list [data-target-id]")).to_have_count(0)


def test_connection_monitor_manual_run_reports_http_errors_and_keeps_them_visible(demo_page):
    """A JSON error answer is a failed run, server refusals keep their text, and an older result timer hides nothing."""
    page = demo_page
    page.clock.install()
    page.reload()
    _open_cm(page, expert=True)
    runs = [
        {"json": {"reached_target": True, "hop_count": 3, "route_fingerprint": "0123456789ab"}},
        {"status": 503, "json": {"message": "busy"}},
        {"status": 404, "json": {"error": "Target not found"}},
    ]
    page.route("**/api/connection-monitor/traceroute/*", lambda route: route.fulfill(**runs.pop(0)))
    history = []
    page.on("request", lambda request: history.append(request) if "/traces/" in request.url else None)
    result = page.locator("#cm-traceroute-result")
    button = page.locator("#cm-traceroute-btn")

    with page.expect_request("**/api/connection-monitor/traces/*"):
        button.click()
    expect(result).to_contain_text("Target reached")
    loads = len(history)
    page.clock.run_for(5000)
    button.click()
    expect(result).to_have_text("Network error")
    page.clock.run_for(5000)
    expect(result).to_be_visible()
    assert len(history) == loads

    button.click()
    expect(result).to_have_text("Target not found")


def test_connection_monitor_late_target_answer_keeps_the_chosen_trace_target(demo_page):
    """An older target list answer must not rebuild the traceroute targets after a newer one."""
    page = demo_page
    held = []
    page.route("**/api/connection-monitor/targets", lambda route: route.fallback() if held else held.append(route))
    page.reload()
    page.evaluate("switchView('connection-monitor')")
    _expert(page)
    page.locator('#cm-range-tabs [data-cm-range="86400"]').click()
    chosen = page.locator("#cm-traceroute-target-select .cm-chip-btn", has_text="Cloudflare DNS")
    chosen.click()

    _answer_late(page, held[0], json=[{"id": 99, "enabled": True, "label": "Late", "host": "late.example"}])
    expect(chosen).to_have_class(re.compile(r"\bactive\b"))


def test_connection_monitor_settings_keep_the_list_retry_only_while_the_list_is_stale(page, live_server):
    """A failed add keeps "Try again" while the list may be stale; a list load that succeeds removes it."""
    gets = []

    def targets(route):
        if route.request.method == "GET":
            gets.append(route)
        if route.request.method == "POST" or len(gets) == 1:
            _fail(route)

    page.route("**/api/connection-monitor/targets", targets)
    page.goto(f"{live_server}/settings#mod-docsight_connection_monitor")
    error = page.locator("#cm-targets-error")
    retry = error.get_by_role("button", name="Try again")
    retry.click()

    _handled(page, lambda request: request.method == "POST", page.locator("#cm-add-target-btn").click)
    expect(retry).to_be_visible()
    _answer_late(page, gets[1], json=[])
    expect(retry).to_have_count(0)
    expect(error).to_have_text("Network error")


def _drag(page, start, end, release=True):
    """Drag across the chart between two fractions of its width."""
    box = page.locator("#cm-combined-chart .u-over").bounding_box()
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + box["width"] * start, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * end, y, steps=8)
    if release:
        page.mouse.up()


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_connection_monitor_shows_the_range_while_dragging(demo_page, theme):
    """The range being dragged is shaded so the zoom is not picked blind."""
    page = demo_page
    _route_monitor(page, [PROBE], {1: _samples(time.time())}, {"1": {"avg_latency_ms": 12}}, {})
    page.evaluate(f"document.documentElement.setAttribute('data-theme', '{theme}')")
    _drag(page, 0.3, 0.6, release=False)
    try:
        # A tint of the accent: wide, clearly opaque and not a dark veil (channels normalized to 0..1).
        shade = page.evaluate("""() => {
            const el = document.querySelector('#cm-combined-chart .u-select');
            const color = getComputedStyle(el).backgroundColor;
            const [r, g, b, a = 1] = (color.match(/[\\d.]+/g) || []).map(Number);
            const scale = color.startsWith('color(') ? 1 : 255;
            return {color, width: el.getBoundingClientRect().width, alpha: a, brightest: Math.max(r, g, b) / scale};
        }""")
    finally:
        page.mouse.up()
    assert shade["width"] > 50 and shade["alpha"] >= 0.15 and shade["brightest"] > 0.3, shade


def _samples(now):
    return [{"timestamp": now - 3500 + i * 60, "latency_ms": 12, "sample_count": 1} for i in range(58)]


def test_connection_monitor_numbers_follow_the_zoomed_period(demo_page):
    """A zoom narrows the numbers and survives a refresh; Escape and "Show whole range" bring the whole range back."""
    page = demo_page
    page.clock.install()
    now = time.time()
    zoom_fails = []

    def stats(route):
        query = parse_qs(urlparse(route.request.url).query)
        whole = float(query["end"][0]) - float(query["start"][0]) > 3000
        if zoom_fails and not whole:
            return _fail(route)
        route.fulfill(json={"1": {"avg_latency_ms": 12 if whole else 48, "p95_latency_ms": 20, "packet_loss_pct": 0}})

    _route_monitor(page, [PROBE], {1: _samples(now)}, stats, {})
    value = page.locator("#cm-target-numbers .cm-number-value")
    line = page.locator("#cm-view-line")
    expect(value).to_have_text("12.0 ms avg")

    _drag(page, 0.3, 0.6)
    expect(value).to_have_text("48.0 ms avg")
    expect(page.locator("#cm-combined-chart")).to_be_focused()
    page.evaluate("window.__chartBefore = charts['cm-combined-chart']")
    page.clock.run_for(11000)
    page.wait_for_function("() => charts['cm-combined-chart'] !== window.__chartBefore")
    expect(value).to_have_text("48.0 ms avg")
    assert page.evaluate("!!charts['cm-combined-chart']._zoomRange")
    page.evaluate("document.activeElement.blur()")  # Escape also works with the focus nowhere
    page.keyboard.press("Escape")
    expect(value).to_have_text("12.0 ms avg")
    expect(line.locator(".cm-zoom-hint")).to_have_text("Drag across the chart to look at a period more closely.")

    zoom_fails.append(True)
    _drag(page, 0.3, 0.6)
    expect(line.locator(".cm-view-error")).to_have_text("Network error")
    expect(value).to_have_text("12.0 ms avg")
    line.get_by_role("button", name="Show whole range").click()
    expect(line.locator(".cm-view-error")).to_have_count(0)


def test_connection_monitor_outage_band_opens_the_outage_with_its_traceroute(demo_page):
    """A band in the chart opens its outage with the traceroute per target; a failed load can be retried and a refresh keeps it open."""
    page = demo_page
    page.clock.install()
    now = time.time()
    outage = {"start": now - 2000, "end": now - 1700, "duration_seconds": 300.0}
    page.route("**/api/connection-monitor/traces/1?**", lambda route: route.fulfill(json=[
        {"id": 7, "trigger_reason": "outage", "timestamp": "2026-01-01T00:00:00Z", "hop_count": 2, "reached_target": False},
    ]))
    page.route("**/api/connection-monitor/traces/2?**", lambda route: route.fulfill(json=[]))
    answers = [None]
    page.route("**/api/connection-monitor/trace/7", lambda route: _fail(route) if answers.pop() is None else route.fulfill(json={"hops": [
        {"hop_index": 1, "hop_ip": "192.0.2.1", "hop_host": "gateway.example", "latency_ms": 1.2, "probes_responded": 3},
        {"hop_index": 2, "hop_ip": None, "hop_host": None, "latency_ms": None, "probes_responded": 0},
    ]}))
    second = {"id": 2, "enabled": True, "label": "Second", "host": "example.org"}
    _route_monitor(page, [PROBE, second], {1: _samples(now), 2: _samples(now)},
                   {"1": {"avg_latency_ms": 12}, "2": {"avg_latency_ms": 12}}, {1: [outage], 2: [outage]})

    row = page.locator("#cm-outage-list .cm-outage-row")
    expect(row).to_have_count(1)
    expect(row.locator(".cm-outage-targets")).to_have_text("Probe, Second")
    # Place the click from the scale and the current box, not from valToPos: the plot can still be resizing.
    share = page.evaluate(f"(() => {{ const s = charts['cm-combined-chart'].scales.x; return ({now - 1850} - s.min) / (s.max - s.min); }})()")
    box = page.locator("#cm-combined-chart .u-over").bounding_box()
    page.mouse.click(box["x"] + box["width"] * share, box["y"] + box["height"] / 2)
    expect(row).to_have_attribute("aria-expanded", "true")
    expect(row).to_be_focused()
    detail = page.locator("#cm-outage-detail-0")
    expect(detail).to_have_text("Network error")

    answers.append("hops")
    row.click()
    row.click()
    expect(detail.locator(".cm-outage-trace-target")).to_have_text(["Probe"])
    expect(detail.locator("tbody tr")).to_have_count(2)
    page.clock.run_for(11000)
    page.wait_for_load_state("networkidle")
    expect(row).to_have_attribute("aria-expanded", "true")
    expect(row).to_be_focused()
    expect(detail).to_contain_text("gateway.example")


HOPS = {
    "target_id": 1, "started": "2026-12-01T20:00:00Z", "rounds": 12, "failed": 0, "expired": False, "reached_target": True,
    "hops": [
        {"hop_index": 1, "addresses": [{"ip": "192.0.2.1", "host": "gateway.example"}], "sent": 12, "loss_pct": 0.0,
         "avg_ms": 1.9, "min_ms": 1.2, "max_ms": 3.1, "jitter_ms": 0.4},
        {"hop_index": 2, "addresses": [], "sent": 12, "loss_pct": 100.0,
         "avg_ms": None, "min_ms": None, "max_ms": None, "jitter_ms": None},
        {"hop_index": 3, "addresses": [{"ip": "198.51.100.7", "host": None}, {"ip": "198.51.100.8", "host": None}],
         "sent": 12, "loss_pct": 8.33, "avg_ms": 14.2, "min_ms": 9.8, "max_ms": 41.0, "jitter_ms": 3.1},
    ],
}


def _route_hops(page, answer=lambda request: {"json": HOPS}):
    """Answer the live hop requests; returns the (method, url) list of requests seen."""
    calls = []

    def handle(route):
        calls.append((route.request.method, route.request.url))
        if route.request.method == "DELETE":
            route.fulfill(status=204, body="")
        else:
            route.fulfill(**answer(route.request))

    page.route("**/api/connection-monitor/hops/*", handle)
    return calls


@pytest.mark.parametrize("width", [1440, 390])
def test_connection_monitor_expert_mode_measures_every_hop_live(demo_page, width):
    """Expert mode lists every hop of the selected target with what was measured, and no verdict."""
    page = demo_page
    _route_hops(page)
    _open_cm(page, width=width, expert=True)
    rows = page.locator("#cm-hops-tbody tr")
    expect(rows).to_have_count(3)
    expect(page.locator("#cm-hops-title")).to_have_text(re.compile(r"Hops to "))
    expect(page.locator("#cm-hops-status")).to_contain_text("12")
    expect(rows.nth(0).locator(".cm-hop-host")).to_have_text("gateway.example 192.0.2.1")
    # A hop that never answers is shown as such, not as a red loss.
    expect(rows.nth(1).locator("td").nth(3)).to_have_text("No answer")
    expect(rows.nth(1).locator(".cm-hop-loss")).to_have_count(0)
    expect(rows.nth(1).locator(".cm-hop-range")).to_have_text("\u2013")
    expect(rows.nth(2)).to_contain_text("198.51.100.8")
    expect(rows.nth(2).locator(".cm-hop-loss")).to_have_text("8.33 %")
    expect(rows.nth(2).locator(".cm-hop-range-text")).to_have_text("9.8\u201341.0")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")


def _hop_request(method):
    return lambda request: "/api/connection-monitor/hops/" in request.url and request.method == method


def test_connection_monitor_hop_measurement_follows_target_view_and_switch(demo_page):
    """Another target takes over without a stop request; leaving the view or the switch stops the measurement."""
    page = demo_page
    calls = _route_hops(page)
    _open_cm(page, expert=True)
    expect(page.locator("#cm-hops-tbody tr")).to_have_count(3)
    with page.expect_request(_hop_request("POST")) as switched:
        page.locator("#cm-traceroute-target-select button").nth(1).click()
    assert switched.value.url.endswith("/hops/2")
    assert [m for m, _ in calls].count("DELETE") == 0
    with page.expect_request(_hop_request("DELETE")):
        page.evaluate("switchView('dashboard')")
    with page.expect_request(_hop_request("POST")):
        page.evaluate("switchView('connection-monitor')")
    with page.expect_request(_hop_request("DELETE")):
        page.locator("#cm-expert-switch").click()


def test_connection_monitor_hop_measurement_pauses_in_a_hidden_tab_and_stops_without_data(demo_page):
    """A hidden tab only pauses the questions; a failed load hides expert mode and ends the measurement."""
    page = demo_page
    page.clock.install()
    calls = _route_hops(page)
    _open_cm(page, expert=True)
    expect(page.locator("#cm-hops-tbody tr")).to_have_count(3)
    hide = "hidden => { Object.defineProperty(document, 'hidden', {value: hidden, configurable: true}); document.dispatchEvent(new Event('visibilitychange')); }"
    page.evaluate(hide, True)
    asked = len(calls)
    page.clock.run_for(20000)
    assert len(calls) == asked
    with page.expect_request(_hop_request("POST")):
        page.evaluate(hide, False)
    page.route(re.compile(r".*/api/connection-monitor/samples/.*"), _fail)
    with page.expect_request(_hop_request("DELETE")):
        page.locator('#cm-range-tabs [data-cm-range="86400"]').click()
    expect(page.locator("#cm-traceroute-panel")).to_be_hidden()


@pytest.mark.parametrize("answer,shown", [
    (lambda request: {"status": 409, "json": {"error": "unavailable"}}, "#cm-hops-note"),
    (lambda request: {"json": {**HOPS, "expired": True}}, "#cm-hops-ended"),
])
def test_connection_monitor_hop_measurement_stops_asking_when_it_cannot_go_on(demo_page, answer, shown):
    """Without the helper, or after the measurement ended, the page says so and stops asking."""
    page = demo_page
    page.clock.install()
    calls = _route_hops(page, answer)
    _open_cm(page, expert=True)
    expect(page.locator(shown)).to_be_visible()
    asked = len(calls)
    page.clock.run_for(20000)
    assert len(calls) == asked
    if shown == "#cm-hops-ended":
        with page.expect_request(_hop_request("POST")) as restarted:
            page.locator("#cm-hops-continue").click()
        assert restarted.value.url.endswith("?restart=1")


@pytest.mark.parametrize("recording", [True, False])
def test_connection_monitor_hops_of_the_shown_period(demo_page, recording):
    """The shown period reads the recorded hops for the chart's range, then for its zoom, and measures nothing live."""
    page = demo_page
    page.clock.install()  # no refresh redraws the chart during the drag
    period = {"target_id": 1, "recording": recording, "hops": HOPS["hops"] if recording else []}
    calls = _route_hops(page, lambda request: {"json": period if request.method == "GET" else HOPS})
    _open_cm(page, expert=True)
    expect(page.locator("#cm-hops-tbody tr")).to_have_count(3)
    # The page handles the answers on timers; three seconds of the paused clock let the load finish.
    range_change = lambda value: (len(calls), page.locator(f'#cm-range-tabs [data-cm-range="{value}"]').click(),
                                  page.wait_for_load_state("networkidle"), page.clock.run_for(3000),
                                  page.wait_for_load_state("networkidle"))[0]
    # A new range neither restarts nor asks the live measurement again.
    asked = range_change(86400)
    page.wait_for_timeout(500)
    assert calls[asked:] == []
    with page.expect_request(_hop_request("DELETE")), page.expect_request(_hop_request("GET")) as whole:
        page.locator('#cm-hops-mode [data-hops-mode="period"]').click()
    expect(page.locator('#cm-hops-mode [data-hops-mode="period"]')).to_have_attribute("aria-pressed", "true")
    assert "start=" in whole.value.url
    unrecorded = page.locator("#cm-hops-unrecorded")
    if not recording:
        expect(unrecorded).to_be_visible()
        expect(page.locator("#cm-hops-table")).to_be_hidden()
        return
    expect(unrecorded).to_be_hidden()
    expect(page.locator("#cm-hops-status")).to_have_text("")
    expect(page.locator("#cm-hops-tbody tr")).to_have_count(3)
    # One question per new range, for that range.
    with page.expect_request(_hop_request("GET")) as ranged:
        asked = range_change(604800)
    page.wait_for_timeout(500)
    assert [m for m, _ in calls[asked:]] == ["GET"]
    with page.expect_request(_hop_request("GET")) as zoomed:
        _drag(page, 0.4, 0.6)
    span = lambda url: float(re.search(r"end=([\d.]+)", url)[1]) - float(re.search(r"start=([\d.]+)", url)[1])
    assert span(zoomed.value.url) < span(ranged.value.url) / 2 and span(ranged.value.url) > span(whole.value.url)
    assert [m for m, _ in calls].count("POST") == 1


def test_connection_monitor_hop_recording_offers_the_enabled_targets(demo_page):
    """Settings list the enabled targets to record, after "Off"."""
    page = demo_page
    page.goto(page.url.split("#", 1)[0] + "settings#mod-docsight_connection_monitor", wait_until="networkidle")
    choice = page.locator("#connection_monitor_hop_record_target")
    expect(choice.locator("option")).to_have_text(["Off", "Gateway", "Cloudflare DNS", "Google DNS"])
    expect(choice).to_have_value("0")


def test_connection_monitor_expert_mode_shows_traceroutes_and_is_remembered(demo_page):
    """Traceroutes belong to expert mode: hidden by default, shown by the switch, kept after a reload."""
    page = demo_page
    _open_cm(page)
    switch = page.locator("#cm-expert-switch")
    panel = page.locator("#cm-traceroute-panel")
    expect(switch).to_have_attribute("aria-checked", "false")
    expect(panel).to_be_hidden()
    switch.click()
    expect(switch).to_have_attribute("aria-checked", "true")
    expect(panel.locator("#cm-traceroute-btn")).to_be_visible()
    page.reload(wait_until="networkidle")
    page.evaluate("switchView('connection-monitor')")
    expect(page.locator("#cm-expert-switch")).to_have_attribute("aria-checked", "true")
    expect(panel).to_be_visible()
    page.locator("#cm-expert-switch").click()
    expect(panel).to_be_hidden()
