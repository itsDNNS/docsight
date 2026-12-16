"""Tests for the generic module downloader."""

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO

import pytest

from app import module_download
from app.module_download import (
    RegistryFetchError, download_github_directory, fetch_registry, is_trusted_url, safe_url_label,
    validate_registry_entry,
)

LISTING_URL = "https://api.github.com/repos/example/modules/contents/mod"


@pytest.mark.parametrize("url,expected", [
    ("https://raw.githubusercontent.com/user/repo/main/file", True),
    ("https://api.github.com/repos/user/repo/contents/dir", True),
    ("https://github.com/user/repo", True),
    ("http://raw.githubusercontent.com/user/repo/main/file", False),
    ("https://evil.com/malicious", False),
    ("https://localhost:8080/steal", False),
    ("file:///etc/passwd", False),
    ("gopher://internal:25/", False),
    ("", False),
    (None, False),
])
def test_is_trusted_url(url, expected):
    assert is_trusted_url(url) is expected


class TestValidateRegistryEntry:
    def test_valid_entry(self):
        entry = {"id": "test", "name": "Test", "version": "1.0.0",
                 "download_url": "https://example.com", "min_app_version": "2026.2"}
        assert validate_registry_entry(entry) is True

    def test_missing_field(self):
        entry = {"id": "test", "name": "Test"}
        assert validate_registry_entry(entry) is False


@pytest.mark.parametrize("host", sorted(module_download.TRUSTED_HOSTS))
def test_safe_url_label_names_trusted_hosts(host):
    assert safe_url_label(f"https://{host}/private/path?token=abc") == host


class TestFetchRegistry:
    REGISTRY_URL = "https://raw.githubusercontent.com/example/modules/main/registry.json"
    ENTRY = {"id": "community.test", "name": "Test", "version": "1.0.0",
             "download_url": LISTING_URL, "min_app_version": "2026.2"}

    def test_raises_on_untrusted_url(self):
        with pytest.raises(RegistryFetchError):
            fetch_registry("https://invalid.example.com/nonexistent", key="modules")

    def test_fetches_through_the_redirect_checked_opener(self, monkeypatch):
        opened = []

        def fake_open(url, timeout):
            opened.append((url, timeout))
            return BytesIO(json.dumps({"modules": [self.ENTRY, "junk"]}).encode())

        monkeypatch.setattr(module_download._OPENER, "open", fake_open)
        assert fetch_registry(self.REGISTRY_URL, key="modules") == [self.ENTRY]
        assert opened == [(self.REGISTRY_URL, 10)]

    @pytest.mark.parametrize("payload", [
        {},
        {"themes": []},
        {"modules": None},
        {"modules": {"id": "x"}},
        ["x"],
        {"modules": ["junk", {"id": "incomplete"}]},
    ])
    def test_malformed_registry_raises(self, monkeypatch, payload):
        monkeypatch.setattr(module_download, "_open_trusted_url",
                            lambda url, timeout: BytesIO(json.dumps(payload).encode()))
        with pytest.raises(RegistryFetchError):
            fetch_registry(self.REGISTRY_URL, key="modules")

    def test_oversized_registry_is_refused(self, monkeypatch):
        body = json.dumps({"modules": [self.ENTRY]}).encode()
        monkeypatch.setattr(module_download, "MAX_REGISTRY_BYTES", len(body) - 1)
        monkeypatch.setattr(module_download, "_open_trusted_url", lambda url, timeout: BytesIO(body))
        with pytest.raises(RegistryFetchError):
            fetch_registry(self.REGISTRY_URL, key="modules")


class TestRedirects:
    def test_opener_only_follows_checked_redirects(self):
        redirect_handlers = [h for h in module_download._OPENER.handlers
                             if isinstance(h, urllib.request.HTTPRedirectHandler)]
        assert [type(h) for h in redirect_handlers] == [module_download._TrustedRedirectHandler]

    def test_open_refuses_untrusted_url(self, monkeypatch):
        monkeypatch.setattr(module_download._OPENER, "open", pytest.fail)
        with pytest.raises(ValueError):
            module_download._open_trusted_url("http://127.0.0.1/", timeout=1)

    @pytest.mark.parametrize("location", ["https://evil.example/x", "http://raw.githubusercontent.com/x",
                                          "file:///etc/passwd"])
    def test_untrusted_redirect_is_blocked(self, location):
        request = urllib.request.Request(LISTING_URL)
        with pytest.raises(urllib.error.HTTPError):
            module_download._TrustedRedirectHandler().redirect_request(
                request, BytesIO(), 302, "Found", {}, location)

    def test_trusted_redirect_is_followed(self):
        request = urllib.request.Request(LISTING_URL)
        target = "https://raw.githubusercontent.com/example/modules/main/file"
        followed = module_download._TrustedRedirectHandler().redirect_request(
            request, BytesIO(), 302, "Found", {}, target)
        assert followed.full_url == target

    def test_redirect_to_internal_host_is_never_requested(self):
        requested = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/internal")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                 module_download._TrustedRedirectHandler)
            with pytest.raises(urllib.error.HTTPError):
                opener.open(f"http://127.0.0.1:{server.server_port}/start", timeout=5)
        finally:
            server.shutdown()
            server.server_close()
        assert requested == ["/start"]


class TestDownloadLimits:
    @staticmethod
    def _serve(monkeypatch, responses):
        """Answer each URL with its JSON listing or raw file bytes."""
        def fake_open(url, timeout):
            body = responses[url]
            return BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
        monkeypatch.setattr(module_download, "_open_trusted_url", fake_open)

    @staticmethod
    def _files(count, size=1):
        listing = [{"type": "file", "name": f"f{i}.txt",
                    "download_url": f"https://raw.githubusercontent.com/example/f{i}"} for i in range(count)]
        return {LISTING_URL: listing, **{e["download_url"]: b"x" * size for e in listing}}

    def test_downloads_within_limits(self, monkeypatch, tmp_path):
        self._serve(monkeypatch, self._files(2, size=3))
        assert download_github_directory(LISTING_URL, str(tmp_path / "mod")) is True
        assert sorted(p.name for p in (tmp_path / "mod").iterdir()) == ["f0.txt", "f1.txt"]

    @pytest.mark.parametrize("listing", [{"name": "x"}, "x", None])
    def test_non_list_listing_fails_and_cleans_up(self, monkeypatch, tmp_path, listing):
        self._serve(monkeypatch, {LISTING_URL: listing})
        assert download_github_directory(LISTING_URL, str(tmp_path / "mod")) is False
        assert not (tmp_path / "mod").exists()

    def test_oversized_file_fails_and_cleans_up(self, monkeypatch, tmp_path):
        monkeypatch.setattr(module_download, "MAX_FILE_BYTES", 4)
        self._serve(monkeypatch, self._files(1, size=5))
        assert download_github_directory(LISTING_URL, str(tmp_path / "mod")) is False
        assert not (tmp_path / "mod").exists()

    def test_total_size_is_capped(self, monkeypatch, tmp_path):
        monkeypatch.setattr(module_download, "MAX_TOTAL_BYTES", 5)
        self._serve(monkeypatch, self._files(2, size=3))
        assert download_github_directory(LISTING_URL, str(tmp_path / "mod")) is False
        assert not (tmp_path / "mod").exists()

    def test_entry_count_is_capped(self, monkeypatch, tmp_path):
        monkeypatch.setattr(module_download, "MAX_ENTRIES", 2)
        self._serve(monkeypatch, self._files(3))
        assert download_github_directory(LISTING_URL, str(tmp_path / "mod")) is False
        assert not (tmp_path / "mod").exists()

    def test_directories_count_across_levels(self, monkeypatch, tmp_path):
        monkeypatch.setattr(module_download, "MAX_ENTRIES", 2)
        nested_url = f"{LISTING_URL}/nested"
        empty_dirs = [{"type": "dir", "name": f"e{i}", "url": f"{nested_url}/e{i}"} for i in range(2)]
        self._serve(monkeypatch, {LISTING_URL: [{"type": "dir", "name": "nested", "url": nested_url}],
                                  nested_url: empty_dirs, **{e["url"]: [] for e in empty_dirs}})
        assert download_github_directory(LISTING_URL, str(tmp_path / "mod")) is False
        assert not (tmp_path / "mod").exists()

    @pytest.mark.parametrize("extra_levels,ok", [(0, True), (1, False)])
    def test_nesting_depth_is_capped(self, monkeypatch, tmp_path, extra_levels, ok):
        depth = module_download.MAX_DEPTH + extra_levels
        responses = {}
        for level in range(depth + 1):
            url = f"{LISTING_URL}/{'d/' * level}"
            responses[url] = [{"type": "dir", "name": "d", "url": f"{url}d/"}] if level < depth else []
        self._serve(monkeypatch, responses)
        assert download_github_directory(f"{LISTING_URL}/", str(tmp_path / "mod")) is ok
        assert (tmp_path / "mod").exists() is ok
