"""E2E coverage for DOCSight modal behavior."""

import re
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect
from tests.e2e.support.navigation import open_view, reveal_in_nav


def _open_journal(demo_page):
    open_view(demo_page, "journal")
    expect(demo_page.locator("#view-journal")).to_be_visible()


def test_modal_focus_trap_escape_and_return_focus(demo_page):
    """Dashboard modals move focus inside, trap Tab, close on Escape, and restore focus."""
    _open_journal(demo_page)
    opener = demo_page.get_by_role("button", name="New Entry")
    opener.click()

    modal = demo_page.locator("#entry-modal")
    expect(modal).to_be_visible()
    # A native dialog opened with showModal() is a modal dialog without extra ARIA.
    assert modal.evaluate("el => el.tagName === 'DIALOG' && el.matches(':modal') && !el.hasAttribute('role')")

    focused_inside = demo_page.evaluate(
        """
        () => {
            const modal = document.querySelector('#entry-modal');
            return modal && modal.contains(document.activeElement);
        }
        """
    )
    assert focused_inside
    # Focus starts on the first field, not on the close button.
    assert demo_page.evaluate("document.activeElement.closest('.modal-body') !== null && document.activeElement.matches('input, select, textarea')")

    for _ in range(12):
        demo_page.keyboard.press("Tab")
        assert demo_page.evaluate(
            """
            () => {
                const modal = document.querySelector('#entry-modal');
                return modal && modal.contains(document.activeElement);
            }
            """
        )

    demo_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()
    expect(opener).to_be_focused()


def test_settings_backup_browser_uses_accessible_modal_contract(settings_page):
    """Backup directory browser follows the shared modal semantics and safety contract."""
    settings_page.locator('button[data-section="data"]').click()
    backup_enabled = settings_page.locator("#backup_enabled")
    if not backup_enabled.is_checked():
        backup_enabled.evaluate("el => { el.checked = true; el.dispatchEvent(new Event('change', { bubbles: true })); }")
    opener = settings_page.get_by_role("button", name="Browse")
    def browse_response(route):
        path = parse_qs(urlparse(route.request.url).query)["path"][0]
        route.fulfill(json={"path": path, "parent": None, "directories": [
            {"name": "tmp", "path": "/tmp"}
        ] if path == "/" else []})
    settings_page.route("**/api/browse?*", browse_response)
    settings_page.locator("#backup_path").evaluate("el => { el.value = '/'; }")
    opener.click()

    modal = settings_page.locator("#browse-modal")
    expect(modal).to_be_visible()
    # A native dialog opened with showModal() is a modal dialog without extra ARIA.
    assert modal.evaluate("el => el.tagName === 'DIALOG' && el.matches(':modal') && !el.hasAttribute('role')")
    expect(modal).to_have_attribute("aria-labelledby", "browse-modal-title")
    expect(modal.locator("#browse-selected-path")).to_be_visible()
    expect(modal.locator("#browse-status")).to_be_visible()

    assert settings_page.evaluate(
        """
        () => {
            const modal = document.querySelector('#browse-modal');
            return modal && modal.contains(document.activeElement);
        }
        """
    )

    first_dir = modal.locator(".browse-item").first
    expect(first_dir).to_be_visible()
    expect(first_dir).to_have_attribute("role", "button")
    expect(first_dir).to_have_attribute("tabindex", "0")
    first_dir.focus()
    assert first_dir.evaluate("el => el === document.activeElement")
    with settings_page.expect_request(lambda request: parse_qs(urlparse(request.url).query).get("path") == ["/tmp"]):
        first_dir.press("Enter")
    expect(modal.locator("#browse-selected-path")).to_have_text("/tmp")
    expect(modal.locator("#browse-status")).not_to_have_text("Loading...")

    settings_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()
    settings_page.wait_for_function("el => el === document.activeElement", arg=opener.element_handle())


def test_styled_confirm_dialog_replaces_native_confirm_for_speedtest_cache(settings_page):
    """Important settings actions use DOCSight confirmation UI instead of native dialogs."""
    native_dialogs = []
    settings_page.on("dialog", lambda dialog: (native_dialogs.append(dialog.message), dialog.dismiss()))
    settings_page.locator('button[data-section="sources"]').click()
    settings_page.locator("#speedtest_clear_cache").click()

    confirm_modal = settings_page.locator("#docsight-confirm-modal")
    expect(confirm_modal).to_be_visible()
    assert confirm_modal.evaluate("el => el.matches(':modal') && !el.hasAttribute('role')")
    expect(confirm_modal).to_contain_text("Clear")
    expect(confirm_modal.get_by_role("button", name="Cancel")).to_be_visible()
    assert native_dialogs == []

    settings_page.keyboard.press("Escape")
    expect(confirm_modal).not_to_be_visible()


def test_journal_entry_modal_guides_evidence_capture(demo_page):
    """Journal entries guide evidence-first capture with clear actions and icon labels."""
    _open_journal(demo_page)
    demo_page.get_by_role("button", name="New Entry").click()

    modal = demo_page.locator("#entry-modal")
    expect(modal).to_be_visible()
    expect(modal).to_contain_text("Capture what happened")
    expect(modal).to_contain_text("outage, packet loss, speed degradation")
    expect(modal).to_contain_text("Evidence")
    expect(modal.get_by_role("button", name="Create entry")).to_be_visible()
    expect(modal.get_by_role("button", name="Outage")).to_be_visible()
    expect(modal.get_by_role("button", name="Measurement")).to_be_visible()
    assert modal.get_by_text("Incident Container").count() == 0


def test_incident_modal_and_summary_offer_report_path(demo_page):
    """Incidents use user-facing copy, show linked evidence counts, and offer report entry points."""
    _open_journal(demo_page)
    demo_page.evaluate("openIncidentModal()")

    modal = demo_page.locator("#incident-container-modal")
    expect(modal).to_be_visible()
    expect(modal).to_contain_text("Group related entries and evidence")
    expect(modal).to_contain_text("Linked evidence")
    expect(modal.get_by_role("button", name="Create incident")).to_be_visible()
    assert modal.get_by_text("Incident Container").count() == 0

    demo_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()

    demo_page.evaluate(
        """
        () => {
            window._incidentsData = [{
                id: 381,
                name: 'Packet loss evening window',
                description: 'Repeated evening packet loss with attached modem evidence.',
                status: 'open',
                start_date: '2026-05-01',
                end_date: null,
                entry_count: 3
            }];
            renderIncidentSummary(381);
        }
        """
    )
    summary = demo_page.locator("#incident-summary")
    expect(summary).to_be_visible()
    expect(summary).to_contain_text("3 Entries")
    expect(summary).to_contain_text("Linked evidence")
    expect(summary.get_by_role("button", name="Build report")).to_be_visible()


def test_incident_report_pdf_download_preserves_customer_details_e2e(demo_page):
    """Incident PDF download keeps customer fields entered in the report builder."""
    demo_page.route(
        "**/api/incidents/381/report?**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/pdf",
            body="%PDF-1.4\n%%EOF",
        ),
    )

    reveal_in_nav(demo_page, "#report-link").click()
    modal = demo_page.locator("#report-modal")
    modal.locator("#report-name").fill("Max Mustermann")
    modal.locator("#report-number").fill("KD-123456")
    modal.locator("#report-address").fill("Musterstraße 1, 12345 Musterstadt")

    with demo_page.expect_request("**/api/incidents/381/report?**") as report_request:
        demo_page.evaluate("downloadIncidentPdf(381, 'Packet loss evening window')")

    params = parse_qs(urlparse(report_request.value.url).query)
    assert params["name"] == ["Max Mustermann"]
    assert params["number"] == ["KD-123456"]
    assert params["address"] == ["Musterstraße 1, 12345 Musterstadt"]


def test_report_modal_frames_isp_ready_evidence_builder(demo_page):
    """The report modal previews evidence contents, privacy expectations, and output actions before generation."""
    reveal_in_nav(demo_page, "#report-link").click()

    modal = demo_page.locator("#report-modal")
    expect(modal).to_be_visible()
    expect(modal.get_by_role("heading", name="ISP-ready evidence package")).to_be_visible()
    expect(modal).to_contain_text("Build a local evidence package for ISP support or complaint escalation.")
    expect(modal).to_contain_text("Signal summary")
    expect(modal).to_contain_text("Incident timeline and journal notes")
    expect(modal).to_contain_text("BQM, SmokePing, and Speedtest evidence when available")
    expect(modal).to_contain_text("Generated locally")
    expect(modal).to_contain_text("does not send it to your ISP automatically")
    # Opened from the navigation the report covers a rolling period, not a fixed problem window.
    expect(modal.locator("#report-days-field")).to_be_visible()
    expect(modal.locator("#report-fixed-scope")).to_be_hidden()
    expect(modal.get_by_role("button", name="Build evidence package")).to_be_visible()


def test_report_pdf_download_preserves_customer_details_e2e(demo_page):
    """PDF download keeps the customer fields entered in the report builder."""
    demo_page.route(
        "**/api/complaint?**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"text":"Subject: DOCSIS Signal Quality Issues\\n\\nEvidence summary ready."}',
        ),
    )
    demo_page.route(
        "**/api/report?**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/pdf",
            body="%PDF-1.4\n%%EOF",
        ),
    )

    reveal_in_nav(demo_page, "#report-link").click()
    modal = demo_page.locator("#report-modal")
    modal.locator("#report-name").fill("Max Mustermann")
    modal.locator("#report-number").fill("KD-123456")
    modal.locator("#report-address").fill("Musterstraße 1, 12345 Musterstadt")
    modal.locator("#report-days").select_option("14")
    with demo_page.expect_request("**/api/complaint?**") as complaint_request:
        modal.get_by_role("button", name="Build evidence package").click()
    expect(modal.get_by_role("button", name="Download PDF package")).to_be_visible()

    with demo_page.expect_request("**/api/report?**") as report_request:
        modal.get_by_role("button", name="Download PDF package").click()

    for request in (complaint_request.value, report_request.value):
        params = parse_qs(urlparse(request.url).query, keep_blank_values=True)
        # Both requests cover the same rolling period and no fixed window.
        assert params["days"] == ["14"]
        assert "from" not in params and "to" not in params
        assert params["name"] == ["Max Mustermann"]
        assert params["number"] == ["KD-123456"]
        assert params["address"] == ["Musterstraße 1, 12345 Musterstadt"]


def test_saved_report_defaults_survive_reload_and_modal_edits_are_request_local(
    browser, configured_page, configured_server
):
    """Saved defaults prefill reports while modal-only edits remain temporary."""
    page = configured_page
    saved = {
        "report_customer_name": "Saved Person",
        "report_customer_number": "SAVED-731",
        "report_customer_address": "Saved Street 7\n12345 Saved City",
    }

    page.goto(f"{configured_server}/settings")
    page.locator('button[data-section="evidence"]').click()
    for field_id, value in saved.items():
        page.locator(f"#{field_id}").fill(value)
    with page.expect_response("**/api/config") as save_response:
        page.locator('#settings-form button[type="submit"]').click()
    assert save_response.value.ok

    page.reload(wait_until="networkidle")
    page.locator('button[data-section="evidence"]').click()
    for field_id, value in saved.items():
        expect(page.locator(f"#{field_id}")).to_have_value(value)

    config_writes = []
    page.on("request", lambda request: request.method != "GET" and "/api/config" in request.url and config_writes.append(request.url))
    page.goto(configured_server, wait_until="networkidle")
    reveal_in_nav(page, "#report-link").click()
    modal = page.locator("#report-modal")
    expect(modal.locator("#report-name")).to_have_value(saved["report_customer_name"])
    expect(modal.locator("#report-number")).to_have_value(saved["report_customer_number"])
    report_address = modal.locator("#report-address")
    expect(report_address).to_have_value(saved["report_customer_address"])
    address_box = report_address.bounding_box()
    assert address_box is not None
    assert 60 <= address_box["height"] <= 120

    fresh_context = browser.new_context()
    fresh_page = fresh_context.new_page()
    try:
        fresh_page.goto(configured_server, wait_until="networkidle")
        reveal_in_nav(fresh_page, "#report-link").click()
        fresh_modal = fresh_page.locator("#report-modal")
        expect(fresh_modal.locator("#report-name")).to_have_value(saved["report_customer_name"])
        expect(fresh_modal.locator("#report-number")).to_have_value(saved["report_customer_number"])
        expect(fresh_modal.locator("#report-address")).to_have_value(saved["report_customer_address"])
    finally:
        fresh_page.close()
        fresh_context.close()

    page.route(
        "**/api/complaint?**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"text":"Evidence summary ready."}',
        ),
    )
    modal.locator("#report-name").fill("One-report edit")
    modal.locator("#report-number").fill("")
    modal.locator("#report-address").fill("One-report street")
    with page.expect_request("**/api/complaint?**") as report_request:
        modal.get_by_role("button", name="Build evidence package").click()
    params = parse_qs(urlparse(report_request.value.url).query, keep_blank_values=True)
    assert params["name"] == ["One-report edit"]
    assert params["number"] == [""]
    assert params["address"] == ["One-report street"]

    # Reopening, and loading the page again, shows the saved defaults, not the edits.
    page.evaluate("closeReportModal()")
    for reload in (False, True):
        if reload:
            page.reload(wait_until="networkidle")
        reveal_in_nav(page, "#report-link").click()
        expect(modal.locator("#report-name")).to_have_value(saved["report_customer_name"])
        expect(modal.locator("#report-number")).to_have_value(saved["report_customer_number"])
        expect(modal.locator("#report-address")).to_have_value(saved["report_customer_address"])
    storage = page.evaluate("JSON.stringify([localStorage, sessionStorage])")
    assert not any(value.splitlines()[0] in storage for value in ("One-report", *saved.values()))
    assert config_writes == []


def test_report_modal_shows_generation_success_and_error_states(demo_page):
    """Report generation exposes progress, success, and actionable error states in the modal."""
    demo_page.route(
        "**/api/complaint?**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"text":"Subject: DOCSIS Signal Quality Issues\\n\\nEvidence summary ready."}',
        ),
    )
    reveal_in_nav(demo_page, "#report-link").click()
    modal = demo_page.locator("#report-modal")
    modal.get_by_role("button", name="Build evidence package").click()

    expect(modal.locator("#report-builder-status")).to_contain_text("Evidence package ready")
    expect(modal.locator("#report-complaint-text")).to_have_value("Subject: DOCSIS Signal Quality Issues\n\nEvidence summary ready.")
    expect(modal.get_by_role("button", name="Copy letter text")).to_be_visible()
    expect(modal.get_by_role("button", name="Download PDF package")).to_be_visible()

    demo_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()
    reveal_in_nav(demo_page, "#report-link").click()
    expect(modal.locator("#report-step1")).to_be_visible()
    expect(modal.locator("#report-step2")).not_to_be_visible()
    expect(modal.locator("#report-builder-status")).to_have_text("")
    expect(modal.locator("#report-builder-status")).not_to_have_class(re.compile(r"\bis-"))
    expect(modal.locator("#report-complaint-text")).to_have_value("")
    expect(modal.get_by_role("button", name="Build evidence package")).to_be_visible()
    expect(modal.get_by_role("button", name="Copy letter text")).not_to_be_visible()
    modal.locator(".modal-footer").get_by_role("button", name="Close").click()

    demo_page.unroute("**/api/complaint?**")
    demo_page.route(
        "**/api/complaint?**",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body='{"error":"No report data is available for this period."}',
        ),
    )
    reveal_in_nav(demo_page, "#report-link").click()
    modal.get_by_role("button", name="Build evidence package").click()

    expect(modal.locator("#report-builder-status")).to_contain_text("No report data is available for this period")
    expect(modal.locator("#report-builder-status")).to_have_class(re.compile(r"\bis-error\b"))
    expect(modal.locator("#report-step1")).to_be_visible()



def test_report_modal_preserves_bnetz_source_and_ignores_stale_generation(demo_page):
    """Report modal keeps selected BNetzA source and ignores stale async results after dismissal."""
    demo_page.evaluate("""
        window.__reportTestRequests = [];
        window.__resolveReportTestFetch = null;
        window.__originalReportFetch = window.fetch;
        window.fetch = function(url, options) {
            if (String(url).startsWith('/api/complaint?')) {
                window.__reportTestRequests.push(String(url));
                return new Promise(function(resolve) {
                    window.__resolveReportTestFetch = function() {
                        resolve(new Response(JSON.stringify({ text: 'Stale evidence package should not reopen.' }), {
                            status: 200,
                            headers: { 'Content-Type': 'application/json' }
                        }));
                    };
                });
            }
            return window.__originalReportFetch(url, options);
        };
    """)
    demo_page.evaluate("generateBnetzComplaint('measurement-42')")
    modal = demo_page.locator("#report-modal")
    expect(modal).to_be_visible()
    expect(modal.locator("#report-bnetz-id")).to_have_value("measurement-42")
    modal.get_by_role("button", name="Build evidence package").click()
    expect(modal.locator("#report-builder-status")).to_contain_text("Building evidence package")
    demo_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()

    reveal_in_nav(demo_page, "#report-link").click()
    expect(modal.locator("#report-step1")).to_be_visible()
    expect(modal.locator("#report-step2")).not_to_be_visible()
    expect(modal.locator("#report-builder-status")).to_have_text("")
    demo_page.evaluate("window.__resolveReportTestFetch()")
    demo_page.wait_for_timeout(250)
    expect(modal.locator("#report-step1")).to_be_visible()
    expect(modal.locator("#report-step2")).not_to_be_visible()
    expect(modal.locator("#report-complaint-text")).to_have_value("")
    request_urls = demo_page.evaluate("window.__reportTestRequests")
    assert any("bnetz_id=measurement-42" in url for url in request_urls)

    demo_page.evaluate("window.fetch = window.__originalReportFetch")


def test_integration_setup_modals_are_guided_and_actionable(demo_page):
    """Integration setup modals should use scannable steps, settings links, copy actions, and validation states."""
    cases = [
        ("openSpeedtestSetupModal()", "#speedtest-setup-modal", "Speedtest Tracker setup", "Open Speedtest settings", "/settings#mod-docsight_speedtest", "Copy Docker command", "Review validation path", "Speedtest can be tested"),
        ("openBqmSetupModal()", "#bqm-setup-modal", "ThinkBroadband BQM setup", "Open BQM settings", "/settings#mod-docsight_bqm", "Copy example URL format", "Review validation path", "BQM can be validated"),
        ("openSmokepingSetupModal()", "#smokeping-setup-modal", "SmokePing setup", "Open SmokePing settings", "/settings#mod-docsight_smokeping", "Copy SmokePing target", "Review validation path", "SmokePing validation depends"),
    ]
    for opener, selector, title, settings_label, settings_href, copy_label, validate_label, status_text in cases:
        demo_page.evaluate(opener)
        modal = demo_page.locator(selector)
        expect(modal).to_be_visible()
        expect(modal.get_by_role("heading", name=title)).to_be_visible()
        expect(modal).to_contain_text("Why connect it")
        expect(modal).to_contain_text("Requirements")
        expect(modal).to_contain_text("Configure")
        expect(modal).to_contain_text("Validate")
        expect(modal.get_by_role("link", name=settings_label)).to_have_attribute("href", settings_href)
        expect(modal.get_by_role("button", name=copy_label)).to_be_visible()
        modal.get_by_role("button", name=validate_label).click()
        expect(modal.locator(".setup-validation-status")).to_contain_text(status_text)
        expect(modal.locator(".setup-validation-status")).to_have_class(re.compile(r"\bis-progress\b"))
        demo_page.keyboard.press("Escape")
        expect(modal).not_to_be_visible()


def test_guided_setup_modal_footers_do_not_cover_mobile_content(demo_page):
    """Mobile setup modals should scroll their final content fully above footer actions."""
    demo_page.set_viewport_size({"width": 393, "height": 852})
    cases = [
        ("openSpeedtestSetupModal()", "#speedtest-setup-modal"),
        ("openBqmSetupModal()", "#bqm-setup-modal"),
        ("openSmokepingSetupModal()", "#smokeping-setup-modal"),
    ]

    for opener, selector in cases:
        demo_page.evaluate(opener)
        modal = demo_page.locator(selector)
        expect(modal).to_be_visible()
        modal.locator(".modal-body").evaluate("el => { el.scrollTop = el.scrollHeight; }")
        geometry = modal.evaluate(
            """
            (el) => {
                const footer = el.querySelector('.modal-footer');
                const body = el.querySelector('.modal-body');
                const lastCard = body.querySelector('.setup-guide-card:last-child');
                const footerRect = footer.getBoundingClientRect();
                const bodyRect = body.getBoundingClientRect();
                const lastRect = lastCard.getBoundingClientRect();
                const footerStyle = getComputedStyle(footer);
                const overflowingCards = Array.from(body.querySelectorAll('.setup-guide-card')).filter((card) => {
                    const rect = card.getBoundingClientRect();
                    return rect.left < -1 || rect.right > window.innerWidth + 1;
                }).map((card) => card.querySelector('h3')?.textContent?.trim() || card.textContent.trim().slice(0, 40));
                return {
                    lastCardBottom: lastRect.bottom,
                    footerTop: footerRect.top,
                    bodyBottom: bodyRect.bottom,
                    bodyHeight: bodyRect.height,
                    bodyOverflow: body.scrollWidth - body.clientWidth,
                    overflowingCards,
                    footerBottom: footerRect.bottom,
                    footerWraps: footerRect.height >= 44,
                    footerFlexWrap: footerStyle.flexWrap,
                    viewportHeight: window.innerHeight,
                };
            }
            """
        )

        assert geometry["bodyHeight"] >= 96
        assert geometry["bodyOverflow"] <= 1
        assert geometry["overflowingCards"] == []
        assert geometry["lastCardBottom"] <= geometry["footerTop"] - 8
        assert geometry["bodyBottom"] <= geometry["footerTop"] - 8
        assert geometry["footerBottom"] <= geometry["viewportHeight"]
        assert geometry["footerWraps"] is True
        assert geometry["footerFlexWrap"] == "wrap"

        demo_page.keyboard.press("Escape")
        expect(modal).not_to_be_visible()


def test_integration_setup_copy_actions_provide_feedback(demo_page):
    """Copy actions in guided setup modals provide accessible feedback without native dialogs."""
    demo_page.evaluate("""
        window.__copiedSetupText = '';
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: {
                writeText: async function(text) {
                    window.__copiedSetupText = text;
                }
            }
        });
    """)

    demo_page.evaluate("openSpeedtestSetupModal()")
    modal = demo_page.locator("#speedtest-setup-modal")
    expect(modal).to_be_visible()
    modal.get_by_role("button", name="Copy Docker command").click()
    expect(modal.locator(".setup-validation-status")).to_contain_text("Copied")
    copied = demo_page.evaluate("window.__copiedSetupText")
    assert "speedtest" in copied.lower()

    demo_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()


def test_journal_import_modal_shows_preview_and_validation_states(demo_page):
    """Journal import exposes accepted formats, inline validation, preview counts, and selection state."""
    _open_journal(demo_page)
    demo_page.evaluate("openImportModal()")
    modal = demo_page.locator("#import-modal")

    expect(modal).to_be_visible()
    expect(modal.get_by_role("button", name="Browse CSV or Excel file")).to_be_visible()
    expect(modal.locator("#import-validation-state")).to_contain_text("Choose a CSV or Excel file")

    demo_page.evaluate(
        """
        () => {
            const file = new File(['not supported'], 'notes.txt', { type: 'text/plain' });
            handleImportFile({ files: [file] });
        }
        """
    )
    expect(modal.locator("#import-validation-state")).to_contain_text("Unsupported file type")

    demo_page.evaluate(
        """
        () => renderImportPreview({
            total: 3,
            skipped: 1,
            duplicates: 1,
            rows: [
                { date: '2026-05-01', title: 'Outage window', description: 'Cable modem offline', skipped: false, duplicate: false },
                { date: '2026-05-02', title: 'Existing packet loss', description: 'Already imported earlier', skipped: false, duplicate: true },
                { date: '', raw_date: 'May 3', title: 'Needs date review', description: 'No parseable date', skipped: true, duplicate: false }
            ]
        })
        """
    )
    expect(modal.locator("#import-validation-state")).to_contain_text("1 ready")
    expect(modal.locator("#import-validation-state")).to_contain_text("1 duplicate")
    expect(modal.locator("#import-validation-state")).to_contain_text("1 needs a date")
    expect(modal.locator("#import-confirm-btn")).to_contain_text("Import 1 selected entry")
    expect(modal.locator("#import-confirm-btn")).to_be_enabled()

    modal.locator(".import-row-cb").first.uncheck()
    expect(modal.locator("#import-validation-state")).to_contain_text("No valid rows selected")
    expect(modal.locator("#import-confirm-btn")).to_be_disabled()

    modal.locator(".import-row-skipped .import-row-cb").check()
    expect(modal.locator("#import-validation-state")).to_contain_text("No valid rows selected")
    expect(modal.locator("#import-confirm-btn")).to_be_disabled()


def test_bqm_import_modal_shows_preview_and_validation_states(demo_page):
    """BQM image import explains accepted files, validates dates, and summarizes readiness in the modal."""
    demo_page.evaluate("openBqmImportModal()")
    modal = demo_page.locator("#bqm-import-modal")

    expect(modal).to_be_visible()
    expect(modal.get_by_role("button", name="Browse BQM images")).to_be_visible()
    expect(modal.locator("#bqm-import-validation-state")).to_contain_text("Choose PNG or JPEG BQM graph images")

    demo_page.evaluate(
        """
        () => {
            const bad = new File(['bad'], 'notes.txt', { type: 'text/plain' });
            handleBqmImportFiles([bad]);
        }
        """
    )
    expect(modal.locator("#bqm-import-validation-state")).to_contain_text("Unsupported file type")

    demo_page.evaluate(
        """
        () => {
            window._bqmImportFiles = [
                { file: new File(['png'], 'bqm-2026-05-01.png', { type: 'image/png' }), date: '2026-05-01', originalDate: '2026-05-01', thumbUrl: '' },
                { file: new File(['png'], 'bqm-no-date.png', { type: 'image/png' }), date: '', originalDate: '', thumbUrl: '' }
            ];
            renderBqmImportPreview();
        }
        """
    )
    expect(modal.locator("#bqm-import-validation-state")).to_contain_text("1 ready")
    expect(modal.locator("#bqm-import-validation-state")).to_contain_text("1 needs a date")
    expect(modal.locator("#bqm-import-confirm-btn")).to_be_disabled()

    modal.locator(".bqm-import-date-missing").fill("2026-05-02")
    expect(modal.locator("#bqm-import-validation-state")).to_contain_text("2 ready")
    expect(modal.locator("#bqm-import-confirm-btn")).to_be_enabled()

    # After an import the footer offers Close; opening the dialog again restores Import.
    demo_page.evaluate("showBqmImportResult({imported: 2, replaced: 0, skipped: 0, errors: []})")
    expect(modal.locator("#bqm-import-done-btn")).to_be_visible()
    expect(modal.locator("#bqm-import-confirm-btn")).to_be_hidden()
    modal.locator("#bqm-import-done-btn").click()
    expect(modal).not_to_be_visible()
    demo_page.evaluate(
        """
        () => {
            openBqmImportModal();
            window._bqmImportFiles = [
                { file: new File(['png'], 'bqm-2026-05-03.png', { type: 'image/png' }), date: '2026-05-03', originalDate: '2026-05-03', thumbUrl: '' }
            ];
            renderBqmImportPreview();
        }
        """
    )
    expect(modal.locator("#bqm-import-confirm-btn")).to_be_enabled()
    expect(modal.locator("#bqm-import-done-btn")).to_be_hidden()


def test_ai_export_modal_previews_privacy_scope_and_size(demo_page):
    """AI export modal explains local scope, included/excluded data, and output size before copying."""
    demo_page.route(
        "**/api/export?**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"text":"# DOCSight Export\\nISP: Vodafone\\nPublic IP: 203.0.113.45\\nRouter hostname: fritzbox.local\\nCustomer ref: K-123456\\nDOCSIS health: warning"}',
        ),
    )

    reveal_in_nav(demo_page, "#export-link").click()
    modal = demo_page.locator("#export-modal")

    expect(modal).to_be_visible()
    expect(modal.get_by_role("heading", name="Export for AI Analysis")).to_be_visible()
    expect(modal).to_contain_text("Generated locally")
    expect(modal).to_contain_text("You decide where to paste or upload it")
    expect(modal).to_contain_text("Included in this export")
    expect(modal).to_contain_text("Excluded by default")
    expect(modal).to_contain_text("DOCSIS signal summary")
    expect(modal).to_contain_text("Remote upload to AI services")
    expect(modal.locator("#export-size-indicator")).to_contain_text("characters")
    expect(modal.get_by_role("button", name="Download Markdown")).to_be_visible()


def test_ai_export_redaction_copy_and_download_states(demo_page):
    """AI export redaction controls update the preview and expose copy/download status states."""
    demo_page.route(
        "**/api/export?**",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body='{"text":"# DOCSight Export\\nPublic IP: 203.0.113.45\\nIPv6 prefix: 2001:db8::42\\nRouter hostname: fritzbox.local\\nCustomer ref: K-123456\\nContact: dennis@example.net\\nDOCSIS health: warning"}',
        ),
    )
    demo_page.evaluate("""
        window.__copiedExportText = '';
        Object.defineProperty(navigator, 'clipboard', {
            configurable: true,
            value: {
                writeText: async function(text) {
                    window.__copiedExportText = text;
                }
            }
        });
    """)

    reveal_in_nav(demo_page, "#export-link").click()
    modal = demo_page.locator("#export-modal")
    expect(modal).to_be_visible()

    preview = modal.locator("#export-text")
    expect(preview).to_have_value("# DOCSight Export\nPublic IP: 203.0.113.45\nIPv6 prefix: 2001:db8::42\nRouter hostname: fritzbox.local\nCustomer ref: K-123456\nContact: dennis@example.net\nDOCSIS health: warning")

    modal.get_by_label("Redact IP addresses").check()
    modal.get_by_label("Redact hostnames").check()
    modal.get_by_label("Redact account or customer details").check()

    redacted_text = preview.input_value()
    assert "203.0.113.45" not in redacted_text
    assert "2001:db8::42" not in redacted_text
    assert "fritzbox.local" not in redacted_text
    assert "K-123456" not in redacted_text
    assert "dennis@example.net" not in redacted_text
    assert "[redacted-ip]" in redacted_text
    assert "[redacted-hostname]" in redacted_text
    assert "[redacted-customer]" in redacted_text

    modal.get_by_role("button", name="Copy export").click()
    expect(modal.locator("#export-status")).to_contain_text("Export copied")
    expect(modal.locator("#export-status")).to_have_class(re.compile(r"\bis-success\b"))
    copied = demo_page.evaluate("window.__copiedExportText")
    assert "203.0.113.45" not in copied
    assert "2001:db8::42" not in copied
    assert "[redacted-ip]" in copied

    with demo_page.expect_download() as download_info:
        modal.get_by_role("button", name="Download Markdown").click()
    download = download_info.value
    assert download.suggested_filename == "docsight-ai-export.md"
    expect(modal.locator("#export-status")).to_contain_text("Download ready")


def test_ai_export_ignores_pending_response_after_keyboard_dismissal(demo_page):
    """Dismissed export modals must not keep sensitive pending export text in hidden DOM."""
    demo_page.evaluate("""
        window.__resolveExportResponse = null;
        window.__originalExportFetch = window.fetch;
        window.fetch = function(url, options) {
            if (String(url || '').includes('/api/export')) {
                return new Promise(function(resolve) {
                    window.__resolveExportResponse = function() {
                        resolve(new Response(JSON.stringify({
                            text: '# DOCSight Export\\nPublic IP: 203.0.113.45\\nRouter hostname: fritzbox.local'
                        }), {status: 200, headers: {'Content-Type': 'application/json'}}));
                    };
                });
            }
            return window.__originalExportFetch(url, options);
        };
    """)

    reveal_in_nav(demo_page, "#export-link").click()
    modal = demo_page.locator("#export-modal")
    expect(modal).to_be_visible()
    demo_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()

    demo_page.evaluate("window.__resolveExportResponse()")
    demo_page.wait_for_timeout(100)

    expect(modal.locator("#export-text")).to_have_value("")
    expect(modal.locator("#export-status")).to_have_text("")
    demo_page.evaluate("window.fetch = window.__originalExportFetch")


def test_journal_delete_all_sits_in_the_overflow_menu_and_cancel_is_quiet(demo_page):
    _open_journal(demo_page)
    toggle = demo_page.locator("#journal-more-toggle")
    delete_all = demo_page.locator("#btn-delete-all-entries")
    expect(toggle).to_be_visible()
    expect(toggle).to_have_accessible_name("More actions")
    expect(delete_all).to_be_hidden()

    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    demo_page.keyboard.press("Escape")
    expect(delete_all).to_be_hidden()
    expect(toggle).to_be_focused()

    toggle.click()
    delete_all.click()
    expect(demo_page.locator("#docsight-confirm-cancel")).to_be_visible()
    demo_page.locator("#docsight-confirm-cancel").click()
    expect(demo_page.locator("#toast.toast-error")).to_have_count(0)
    expect(demo_page.locator("#journal-tbody tr[data-id]").first).to_be_visible()


def test_dashboard_toast_shows_below_the_top_bar_and_hides_again(demo_page):
    """Dashboard confirmations and errors appear as a styled toast, not as text at the page end."""
    demo_page.evaluate("showToast('Entry saved', 'ok')")
    toast = demo_page.locator("#toast")
    expect(toast).to_be_visible()
    expect(toast).to_have_class(re.compile(r"\btoast-success\b"))
    expect(toast).to_have_attribute("role", "status")
    assert toast.evaluate("node => getComputedStyle(node).position") == "fixed"
    top_bar = demo_page.locator("#topnav").bounding_box()
    assert toast.bounding_box()["y"] >= top_bar["y"] + top_bar["height"]
    # Scrolled, the offline banner (shown only offline) must not cover the sticky top bar.
    demo_page.mouse.wheel(0, 400)
    banner = demo_page.locator("#offline-status-banner")
    if banner.is_visible():
        assert demo_page.locator("#topnav").bounding_box()["y"] >= banner.bounding_box()["y"] + banner.bounding_box()["height"] - 0.5

    demo_page.evaluate("showToast('Network error', 'error')")
    expect(toast).to_have_class(re.compile(r"\btoast-error\b"))
    # The settings page's boolean form reads the same, as notices.js uses it here.
    demo_page.evaluate("showToast('Could not dismiss notice', false)")
    expect(toast).to_have_class(re.compile(r"\btoast-error\b"))
    expect(toast).to_be_hidden(timeout=5000)


def test_report_modal_closes_on_escape_and_backdrop_but_not_from_inside(demo_page):
    """The report dialog closes on Escape and on a backdrop click; clicks inside keep it open."""
    modal = demo_page.locator("#report-modal")

    reveal_in_nav(demo_page, "#report-link").click()
    expect(modal).to_be_visible()
    demo_page.keyboard.press("Escape")
    expect(modal).not_to_be_visible()

    reveal_in_nav(demo_page, "#report-link").click()
    expect(modal).to_be_visible()
    modal.locator("#report-modal-title").click()
    expect(modal).to_be_visible()
    box = modal.locator(".modal").bounding_box()
    # A text selection that starts in the panel and ends on the backdrop keeps it open.
    title = modal.locator("#report-modal-title").bounding_box()
    demo_page.mouse.move(title["x"] + 4, title["y"] + title["height"] / 2)
    demo_page.mouse.down()
    demo_page.mouse.move(box["x"] / 2, box["y"] + box["height"] / 2, steps=5)
    demo_page.mouse.up()
    expect(modal).to_be_visible()
    demo_page.mouse.click(box["x"] / 2, box["y"] + box["height"] / 2)
    expect(modal).not_to_be_visible()


def test_page_behind_an_open_modal_does_not_scroll(demo_page):
    demo_page.set_viewport_size({"width": 1280, "height": 700})
    _open_journal(demo_page)
    demo_page.get_by_role("button", name="New Entry").click()
    expect(demo_page.locator("#entry-modal")).to_be_visible()
    before = demo_page.evaluate("scrollY")
    # Wheel over the backdrop, outside the dialog box.
    demo_page.mouse.move(20, 350)
    demo_page.mouse.wheel(0, 800)
    demo_page.wait_for_timeout(300)
    assert demo_page.evaluate("scrollY") == before
    assert demo_page.evaluate("getComputedStyle(document.documentElement).overflow") == "hidden"
    demo_page.keyboard.press("Escape")
    expect(demo_page.locator("#entry-modal")).to_be_hidden()
    assert demo_page.evaluate("getComputedStyle(document.documentElement).overflow") != "hidden"


def test_journal_entry_asks_before_discarding_a_typed_description(demo_page):
    _open_journal(demo_page)
    demo_page.get_by_role("button", name="New Entry").click()
    modal = demo_page.locator("#entry-modal")
    expect(modal).to_be_visible()
    demo_page.locator("#entry-desc").fill("Outage since 8 pm, modem blinking")

    demo_page.keyboard.press("Escape")
    confirm = demo_page.locator("#docsight-confirm-modal")
    expect(confirm).to_be_visible()
    confirm.get_by_role("button", name="Keep editing").click()
    expect(confirm).to_be_hidden()
    expect(modal).to_be_visible()
    expect(demo_page.locator("#entry-desc")).to_have_value("Outage since 8 pm, modem blinking")

    # A press and release on the backdrop asks too.
    demo_page.mouse.click(5, 5)
    expect(confirm).to_be_visible()
    confirm.get_by_role("button", name="Discard").click()
    expect(modal).to_be_hidden()
