from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from app import web
from app.app_factory import create_app
from app.config import ConfigManager
from app.module_registry import ModuleInfo
from app.runtime import current_runtime
from tests.test_bqm import single_module_loader


def test_desktop_preview_mode_requires_explicit_env_flag(monkeypatch):
    monkeypatch.delenv("DOCSIGHT_DESKTOP_MODE", raising=False)
    assert web.is_desktop_preview_mode() is False

    monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "0")
    assert web.is_desktop_preview_mode() is False

    monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "1")
    assert web.is_desktop_preview_mode() is True


@pytest.mark.parametrize(("desktop", "dismissed"), [(False, False), (True, False), (True, True)])
def test_desktop_preview_badge_and_notice_follow_env_flag_and_dismissal(
    tmp_path, monkeypatch, route_app, desktop, dismissed
):
    monkeypatch.delenv("DEMO_MODE", raising=False)
    monkeypatch.delenv("DOCSIGHT_DESKTOP_MODE", raising=False)
    if desktop:
        monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "1")
    manager = ConfigManager(str(tmp_path / "data"))
    manager.save({"demo_mode": True, "dismissed_notice_ids": [web.DESKTOP_PREVIEW_NOTICE_ID] if dismissed else []})
    current_runtime().config_manager = manager
    current_runtime().storage = None

    shown = desktop and not dismissed
    notice_id, doc_url = web.DESKTOP_PREVIEW_NOTICE_ID, web.DESKTOP_PREVIEW_DOC_URL
    dismiss = f"[data-action=\"dismissMaintainerNotice\"][data-action-args='[\"{notice_id}\"]']"
    # Each page's own notice: a line that opens the notice center, or a card with its link and dismiss button.
    page_actions = {"/": ['[data-action="openNoticeCenter"]'], "/settings": [dismiss, f'a[href="{doc_url}"]']}
    with route_app.test_client() as client:
        for path, actions in page_actions.items():
            soup = BeautifulSoup(client.get(path).get_data(as_text=True), "html.parser")
            assert (soup.select_one(f'a.desktop-preview-badge-sidebar[href="{doc_url}"]') is not None) is desktop, path
            center = soup.select_one(f'[data-notice-center-item="{notice_id}"]')
            assert (center is not None and center.select_one(f'a[href="{doc_url}"]') is not None) is desktop, path
            assert (center is not None and center.select_one(dismiss) is not None) is shown, path
            # Top bar and sidebar badges, plus the badge on the Settings card while it shows.
            labels = [badge.get_text(strip=True) for badge in soup.select(".desktop-preview-badge, .desktop-preview-notice .badge")]
            assert labels == ["Desktop Preview"] * (2 * desktop + (path == "/settings" and shown)), path
            notice = soup.select_one(f'[data-notice-id="{notice_id}"]')
            assert (notice is not None) is shown, path
            assert notice is None or all(notice.select_one(action) for action in actions), path


@pytest.mark.parametrize("desktop", [False, True])
def test_only_the_desktop_app_lets_users_type_the_backup_path(tmp_path, monkeypatch, route_app, desktop):
    monkeypatch.setenv("DOCSIGHT_DESKTOP_MODE", "1" if desktop else "0")
    manager = ConfigManager(str(tmp_path / "data"))
    manager.save({"demo_mode": True})
    current_runtime().config_manager = manager
    current_runtime().storage = None
    current_runtime().module_loader = single_module_loader(ModuleInfo(
        id="docsight.backup", name="Backup", description="", version="1.0.0", author="DOCSight",
        min_app_version="2026.2", type="integration", contributes={}, path="",
        template_paths={"settings": "backup_settings.html"},
    ))

    with route_app.test_client() as client:
        soup = BeautifulSoup(client.get("/settings").get_data(as_text=True), "html.parser")

    assert soup.select_one("#backup_path").has_attr("readonly") is not desktop


@pytest.mark.parametrize("desktop", [False, True])
def test_only_this_computer_names_reach_the_desktop_app(tmp_path, desktop):
    environ = {"DOCSIGHT_DESKTOP_MODE": "1"} if desktop else {"AUTH_DISABLED": "true"}
    app = create_app(config_manager=ConfigManager(str(tmp_path / "data")), environ=environ, testing=True)
    client = app.test_client()

    # A page whose own name points to 127.0.0.1 (DNS rebinding) still sends that name.
    foreign = ("attacker.example:8765", "evil.localhost:8765", "0.0.0.0:8765", "localhost.:8765")
    statuses = {host: client.get("/health", headers={"Host": host, "X-Forwarded-Host": "127.0.0.1"}).status_code
                for host in ("127.0.0.1:8765", "localhost:8766", *foreign)}

    assert statuses == {"127.0.0.1:8765": 200, "localhost:8766": 200, **dict.fromkeys(foreign, 400 if desktop else 200)}
