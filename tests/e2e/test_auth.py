"""E2E tests for authentication flows."""

from playwright.sync_api import expect
from tests.e2e.support.navigation import reveal_in_nav


class TestLoginPage:
    """Login page rendering."""

    def test_login_page_renders(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/login")
        assert "DOCSight" in auth_page.title()
        assert auth_page.locator('input[name="password"]').is_visible()
        assert auth_page.locator('button[type="submit"]').is_visible()

    def test_brand_name_stays_visible_on_phones(self, auth_page, auth_server):
        auth_page.set_viewport_size({"width": 320, "height": 568})
        auth_page.goto(f"{auth_server}/login")
        assert auth_page.locator(".topnav-brand-name").bounding_box()["width"] > 40


class TestLoginFlow:
    """Actual login/logout behavior."""

    def test_wrong_password_shows_error(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/login")
        auth_page.fill('input[name="password"]', "wrong-password")
        auth_page.click('button[type="submit"]')
        # The form posts and the login page comes back with the error; wait for it.
        expect(auth_page.get_by_role("alert")).to_be_visible()

    def test_wrong_password_marks_the_field_and_moves_nothing(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/login")
        field = auth_page.get_by_label("Admin Password")
        submit = auth_page.get_by_role("button", name="Login")
        before = submit.bounding_box()
        field.fill("wrong-password")
        submit.click()
        expect(auth_page.get_by_role("alert")).to_have_text("Invalid password")
        expect(field).to_have_attribute("aria-invalid", "true")
        expect(field).to_have_accessible_description("Invalid password")
        expect(field).to_be_focused()
        assert submit.bounding_box() == before

    def test_correct_password_redirects_to_dashboard(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/login")
        auth_page.fill('input[name="password"]', "e2e-test-password")
        auth_page.click('button[type="submit"]')
        auth_page.wait_for_load_state("networkidle")
        # Should land on dashboard (not /login)
        assert "/login" not in auth_page.url

    def test_authenticated_can_access_settings(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/login")
        auth_page.fill('input[name="password"]', "e2e-test-password")
        auth_page.click('button[type="submit"]')
        auth_page.wait_for_load_state("networkidle")
        auth_page.goto(f"{auth_server}/settings")
        assert "settings" in auth_page.url.lower() or "Settings" in auth_page.title()

    def test_logout_in_more_menu_logs_out_and_protects_dashboard(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/login")
        auth_page.fill('input[name="password"]', "e2e-test-password")
        auth_page.click('button[type="submit"]')
        auth_page.wait_for_load_state("networkidle")

        logout_button = reveal_in_nav(auth_page, 'form[action="/logout"] button[type="submit"]')
        expect(logout_button).to_be_visible()
        logout_button.click()
        auth_page.wait_for_url("**/login")

        auth_page.goto(auth_server)
        assert "/login" in auth_page.url

    def test_storage_state_restores_dashboard_session(self, auth_page, auth_server, browser):
        auth_page.goto(f"{auth_server}/login")
        auth_page.fill('input[name="password"]', "e2e-test-password")
        auth_page.click('button[type="submit"]')
        auth_page.wait_for_load_state("networkidle")
        storage_state = auth_page.context.storage_state()

        restored_context = browser.new_context(storage_state=storage_state)
        try:
            restored_page = restored_context.new_page()
            restored_page.goto(auth_server)
            restored_page.wait_for_load_state("networkidle")
            assert "/login" not in restored_page.url
        finally:
            restored_context.close()


class TestProtectedRoutes:
    """Unauthenticated access is blocked."""

    def test_dashboard_redirects_to_login(self, auth_page, auth_server):
        auth_page.goto(auth_server)
        assert "/login" in auth_page.url

    def test_settings_redirects_to_login(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/settings")
        assert "/login" in auth_page.url

    def test_health_always_accessible(self, auth_page, auth_server):
        auth_page.goto(f"{auth_server}/health")
        content = auth_page.text_content("body")
        assert "ok" in content
