"""Generic module downloader for fetching community modules from GitHub."""

import json
import logging
import os
import shutil
import urllib.error
import urllib.request
from urllib.parse import urlparse

log = logging.getLogger("docsis.module_download")

REQUIRED_ENTRY_FIELDS = {"id", "name", "version", "download_url", "min_app_version"}

TRUSTED_HOSTS = {
    "raw.githubusercontent.com",
    "api.github.com",
    "github.com",
}

MAX_REGISTRY_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 20 * 1024 * 1024
MAX_ENTRIES = 200
MAX_DEPTH = 8


def safe_url_label(url: str | None) -> str:
    """Return a log-safe source label without user-controlled URL detail."""
    if not url:
        return "<empty-url>"
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.hostname:
            return "<invalid-url>"
        _ = parsed.port  # validate malformed/out-of-range ports without logging them
        # Unknown hosts may be private instance data, so keep them out of shareable logs.
        if parsed.hostname in TRUSTED_HOSTS:
            return parsed.hostname
    except (AttributeError, TypeError, ValueError):
        return "<invalid-url>"
    return "<custom-endpoint>"


def is_trusted_url(url: str) -> bool:
    """Check that a URL uses HTTPS and points to a trusted GitHub host."""
    try:
        parsed = urlparse(url)
        return parsed.scheme == "https" and parsed.hostname in TRUSTED_HOSTS
    except Exception:
        return False


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to trusted hosts, so a redirect cannot bypass is_trusted_url."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_trusted_url(newurl):
            raise urllib.error.HTTPError(req.full_url, code, "Untrusted redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_TrustedRedirectHandler)


def _open_trusted_url(url: str, timeout: int):
    if not is_trusted_url(url):
        raise ValueError("Untrusted URL")
    return _OPENER.open(url, timeout=timeout)


def _read_limited(resp, limit: int) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Response too large")
    return data


def validate_registry_entry(entry: dict[str, str]) -> bool:
    """Check if a registry entry has all required fields."""
    return REQUIRED_ENTRY_FIELDS.issubset(entry.keys())


class RegistryFetchError(RuntimeError):
    """Raised when a remote registry cannot be fetched or parsed."""


def fetch_registry(registry_url: str, key: str = "modules", timeout: int = 10) -> list[dict[str, str]]:
    """Fetch a registry index and return list of valid entries.

    Args:
        registry_url: URL to the registry JSON file
        key: top-level key in the JSON (e.g., "modules" or "themes")
        timeout: request timeout in seconds
    """
    if not is_trusted_url(registry_url):
        log.error("Refusing registry fetch: untrusted endpoint %s", safe_url_label(registry_url))
        raise RegistryFetchError("Failed to fetch registry")
    try:
        with _open_trusted_url(registry_url, timeout=timeout) as resp:
            entries = json.loads(_read_limited(resp, MAX_REGISTRY_BYTES))[key]
        if not isinstance(entries, list):
            raise ValueError("Invalid registry")
        valid = [e for e in entries if isinstance(e, dict) and validate_registry_entry(e)]
        if entries and not valid:
            raise ValueError("Invalid registry")
        return valid
    except Exception as e:
        log.warning("Failed to fetch registry from %s: %s", safe_url_label(registry_url), type(e).__name__)
        raise RegistryFetchError("Failed to fetch registry") from e


def download_github_directory(download_url: str, target_dir: str, timeout: int = 30) -> bool:
    """Download a directory recursively from the GitHub Contents API.

    All URLs, including redirects, are validated against TRUSTED_HOSTS to
    prevent SSRF. Depth, entry count and sizes are capped.

    Args:
        download_url: GitHub Contents API URL for the directory
        target_dir: local directory to download into
        timeout: request timeout in seconds

    Returns:
        True on success, False on failure (target_dir is cleaned up on failure)
    """
    if not is_trusted_url(download_url):
        log.error("Refusing download: untrusted endpoint %s", safe_url_label(download_url))
        return False

    downloaded = {"entries": 0, "bytes": 0}

    def fetch_directory(url, directory, depth):
        if depth > MAX_DEPTH:
            raise ValueError("Directory nesting too deep")
        os.makedirs(directory, exist_ok=True)

        with _open_trusted_url(url, timeout=timeout) as resp:
            entries = json.loads(_read_limited(resp, MAX_REGISTRY_BYTES))
        if not isinstance(entries, list):
            raise ValueError("Invalid directory listing")
        downloaded["entries"] += len(entries)
        if downloaded["entries"] > MAX_ENTRIES:
            raise ValueError("Too many entries")

        for entry in entries:
            name = os.path.basename(entry.get("name", ""))
            entry_type = entry.get("type", "")

            if not name or name in (".", ".."):
                log.warning("Skipping suspicious entry name: %r", entry.get("name"))
                continue

            candidate = os.path.realpath(os.path.join(directory, name))
            if not candidate.startswith(os.path.realpath(directory) + os.sep):
                log.warning("Path traversal blocked: %r", entry.get("name"))
                continue

            if entry_type == "file":
                file_url = entry.get("download_url")
                if not file_url or not is_trusted_url(file_url):
                    log.warning("Skipping untrusted file endpoint: %s", safe_url_label(file_url))
                    continue
                with _open_trusted_url(file_url, timeout=timeout) as resp:
                    content = _read_limited(resp, min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - downloaded["bytes"]))
                downloaded["bytes"] += len(content)
                with open(candidate, "wb") as f:
                    f.write(content)

            elif entry_type == "dir":
                subdir_url = entry.get("url", "")
                if not is_trusted_url(subdir_url):
                    log.warning("Skipping untrusted dir endpoint: %s", safe_url_label(subdir_url))
                    continue
                fetch_directory(subdir_url, candidate, depth + 1)

    try:
        fetch_directory(download_url, target_dir, 0)
        return True
    except Exception as e:
        log.error("Failed to download from %s: %s", safe_url_label(download_url), type(e).__name__)
        shutil.rmtree(target_dir, ignore_errors=True)
        return False
