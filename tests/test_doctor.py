"""Regression tests for the self-hosted doctor command."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest


SENTINELS = (
    "TEST_PASSWORD_SENTINEL_593",
    "TEST_TOKEN_SENTINEL_593",
    "AA:BB:CC:DD:EE:FF",
    "203.0.113.42",
    "SERIAL-SENTINEL-1234",
    "CUSTOMER-SENTINEL-593",
)


def _write_config(data_dir: Path, payload: dict) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "config.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_doctor_json_and_human_output_redact_sensitive_sentinels(tmp_path, monkeypatch):
    from app.doctor import build_report, format_human

    data_dir = tmp_path / "data"
    _write_config(
        data_dir,
        {
            "modem_type": "fritzbox",
            "modem_url": "http://user:TEST_PASSWORD_SENTINEL_593@203.0.113.42/router",
            "modem_user": "CUSTOMER-SENTINEL-593",
            "modem_password": "TEST_PASSWORD_SENTINEL_593",
            "notify_webhook_url": "https://hooks.example.test/TEST_TOKEN_SENTINEL_593",
            "notify_apprise_enabled": True,
            "notify_apprise_url": "http://apprise.internal:notaport/TEST_TOKEN_SENTINEL_593",
            "notify_webhook_token": "TEST_TOKEN_SENTINEL_593",
            "isp_name": "SERIAL-SENTINEL-1234",
            "bqm_url": "https://bqm.example.test/AA:BB:CC:DD:EE:FF",
        },
    )
    monkeypatch.setenv("MODEM_PASSWORD", "TEST_PASSWORD_SENTINEL_593")
    monkeypatch.setenv("MQTT_HOST", "router.internal.example")
    monkeypatch.setenv("SPEEDTEST_TRACKER_TOKEN", "TEST_TOKEN_SENTINEL_593")
    # Environment overrides whose names say nothing secret still carry personal values.
    personal = {"MODEM_USER": "plainuser593", "WEATHER_LATITUDE": "52.5175", "WEATHER_LONGITUDE": "13.3761",
                "NOTIFY_PWA_PUSH_VAPID_SUBJECT": "mailto:person593@example.org"}
    for name, value in personal.items():
        monkeypatch.setenv(name, value)

    report = build_report(data_dir=str(data_dir))
    serialized = json.dumps(report, sort_keys=True)
    human = format_human(report, color=False)

    for sentinel in (*SENTINELS, *personal.values()):
        assert sentinel not in serialized
        assert sentinel not in human
    assert "router.internal.example" not in serialized
    assert "router.internal.example" not in human
    assert "notaport" not in serialized
    assert "notaport" not in human
    assert "<redacted>" in serialized
    assert "<host:redacted>" in serialized
    assert "<redacted>" in human


def test_doctor_reports_base_path_state_without_ingress_token(tmp_path):
    from app.doctor import build_report, format_human

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    sentinel = "BASE_PATH_SENSITIVE_MOUNT_VALUE"
    base_path = f"/api/hassio_ingress/{sentinel}"

    report = build_report(
        data_dir=str(data_dir),
        environ={
            "BASE_PATH": base_path,
            "REVERSE_PROXY_PREFIX": "2",
        },
    )
    serialized = json.dumps(report, sort_keys=True)
    human = format_human(report, color=False)
    setup = next(check for check in report["checks"] if check["id"] == "config.setup")

    assert setup["details"]["env_overrides"]["BASE_PATH"] == {"configured": True}
    assert setup["details"]["env_overrides"]["REVERSE_PROXY_PREFIX"] == "2"
    assert sentinel not in serialized
    assert sentinel not in human
    assert base_path not in serialized
    assert base_path not in human


def test_doctor_marks_optional_integrations_as_skipped_or_warn_not_core_fail(tmp_path):
    from app.doctor import build_report

    data_dir = tmp_path / "data"
    _write_config(
        data_dir,
        {
            "modem_type": "fritzbox",
            "notify_apprise_enabled": True,
            # Missing URL: configured flag without usable destination should warn,
            # but optional integrations must not make the core install fail.
            "notify_apprise_url": "",
        },
    )

    report = build_report(data_dir=str(data_dir))
    apprise = next(check for check in report["checks"] if check["id"] == "integration.apprise")

    assert apprise["status"] == "warn"
    assert apprise["core"] is False
    assert report["summary"]["core_fail"] is False


@pytest.mark.parametrize("running_app_version", ["v2026-07-01.1", "192.0.2.1"], indirect=True)
def test_doctor_reports_running_app_version(tmp_path, running_app_version):
    from app.doctor import build_report

    report = build_report(data_dir=str(tmp_path / "data"))
    runtime = next(check for check in report["checks"] if check["id"] == "runtime.version")

    expected = {"v2026-07-01.1": "v2026-07-01.1", "192.0.2.1": "<ip:redacted>"}[running_app_version]
    assert report["app_version"] == runtime["details"]["app_version"] == expected


def test_doctor_reports_sqlite_integrity_failures_as_core_fail(tmp_path):
    from app.doctor import build_report

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "docsis_history.db").write_bytes(b"not a sqlite database")

    report = build_report(data_dir=str(data_dir))
    db_check = next(check for check in report["checks"] if check["id"] == "storage.database")

    assert db_check["status"] == "fail"
    assert db_check["core"] is True
    assert report["summary"]["core_fail"] is True


def test_doctor_cli_json_is_parseable_and_exits_successfully_for_fresh_install(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    result = subprocess.run(
        [sys.executable, "-m", "app.doctor", "--json", "--data-dir", str(data_dir)],
        cwd=Path(__file__).resolve().parents[1],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["doctor_version"] == 1
    assert payload["summary"]["core_fail"] is False
    assert any(check["status"] == "warn" for check in payload["checks"])


def test_doctor_uses_only_offline_checks_by_default(tmp_path, monkeypatch):
    from app.doctor import build_report

    data_dir = tmp_path / "data"
    _write_config(
        data_dir,
        {
            "modem_type": "fritzbox",
            "modem_url": "http://192.0.2.1",
            "mqtt_host": "192.0.2.2",
            "notify_webhook_url": "https://hooks.example.test/TEST_TOKEN_SENTINEL_593",
        },
    )

    def fail_if_called(*args, **kwargs):  # pragma: no cover - assertion helper
        raise AssertionError("doctor must not perform active network probes by default")

    monkeypatch.setattr("socket.create_connection", fail_if_called)
    monkeypatch.setattr("socket.getaddrinfo", fail_if_called)
    monkeypatch.setattr("urllib.request.urlopen", fail_if_called)
    monkeypatch.setattr("requests.sessions.Session.request", fail_if_called)
    monkeypatch.setattr("tempfile.NamedTemporaryFile", fail_if_called)
    build_report(data_dir=str(data_dir))


def test_doctor_reports_all_auth_state_files_present(tmp_path):
    from app.doctor import build_report

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for filename in (".config_key", ".session_key", ".auth_state"):
        path = data_dir / filename
        path.write_bytes(f"{filename}-value".encode())
        path.chmod(0o600)

    report = build_report(data_dir=str(data_dir))
    secret_state = next(check for check in report["checks"] if check["id"] == "auth.secret_state")

    assert secret_state["status"] == "pass"
    for filename in (".config_key", ".session_key", ".auth_state"):
        path = data_dir / filename
        actual_mode = stat.S_IMODE(path.stat().st_mode)
        assert secret_state["details"][filename] == {
            "present": True,
            "mode": oct(actual_mode),
            "size_bytes": len(f"{filename}-value"),
        }
        if os.name != "nt":
            assert actual_mode == 0o600


def test_doctor_reports_missing_auth_state_file(tmp_path):
    from app.doctor import build_report

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / ".config_key").write_bytes(b"config-key")
    (data_dir / ".session_key").write_bytes(b"session-key")

    report = build_report(data_dir=str(data_dir))
    secret_state = next(check for check in report["checks"] if check["id"] == "auth.secret_state")

    assert secret_state["status"] == "warn"
    assert secret_state["details"][".auth_state"] == "missing"


@pytest.mark.parametrize("home, text, expected", [
    ("/home/bob", str(PermissionError(13, "Permission denied", "/home/bob/data/config.json")),
     "[Errno 13] Permission denied: '~/data/config.json'"),
    ("/home/bob", "failed at /home/bob, retry (/home/bob)", "failed at ~, retry (~)"),
    ("/home/bob", "/home/bobby/x and /home/bob.smith/x", "/home/bobby/x and /home/bob.smith/x"),
    ("/root", "/var/root/x and /rootfs/x and /root/x", "/var/root/x and /rootfs/x and ~/x"),
    ("C:\\Users\\bob", str(PermissionError(13, "Permission denied", "C:\\Users\\bob\\data")),
     "[Errno 13] Permission denied: '~\\\\data'"),
])
def test_doctor_hides_the_home_directory_inside_texts(monkeypatch, home, text, expected):
    from app import doctor

    monkeypatch.setattr(doctor.Path, "home", lambda: PureWindowsPath(home) if ":" in home else PurePosixPath(home))
    assert doctor.redact_value(text, "error") == expected


def test_doctor_report_survives_an_unknown_home(monkeypatch):
    from app import doctor

    def no_home():
        raise RuntimeError("Could not determine home directory.")
    monkeypatch.setattr(doctor.Path, "home", no_home)
    assert doctor.redact_value("/data/config.json", "error") == "/data/config.json"


def test_doctor_masks_numeric_coordinates_and_secrets_but_keeps_flags():
    from app.config import DEFAULTS
    from app.doctor import redact_value

    redacted = redact_value({
        "weather_latitude": 52.52,
        "weather_longitude": 13,
        "notify_webhook_token": 123456,
        "metrics_require_token": True,
        "mqtt_port": 1883,
    })

    assert redacted == {
        "weather_latitude": "<redacted>",
        "weather_longitude": "<redacted>",
        "notify_webhook_token": "<redacted>",
        "metrics_require_token": True,
        "mqtt_port": 1883,
    }
    bool_defaults = {key: value for key, value in DEFAULTS.items() if isinstance(value, bool)}
    assert redact_value(bool_defaults) == bool_defaults


@pytest.mark.parametrize("address", [
    "2001:db8::1",
    "fe80::1",
    "::1",
    "2001:0db8:85a3:0000:0000:8a2e:0370:7334",
    "::ffff:192.0.2.1",
])
def test_doctor_scrubs_ipv6_addresses(address):
    from app.doctor import redact_value

    assert redact_value(f"connect to {address} failed", "error") == "connect to <ip:redacted> failed"
    assert redact_value(f"[{address}]:443", "error") == "[<ip:redacted>]:443"
    assert redact_value(f"peer:{address}: refused", "error") == "peer:<ip:redacted>: refused"


@pytest.mark.parametrize(("text", "expected"), [
    ("ipv6:2001:0db8:85a3:0000:0000:8a2e:0370:7334 down", "ipv6:<ip:redacted> down"),
    ("bind:::1 failed", "bind:<ip:redacted> failed"),
    ("source:fe80::1 refused", "source:<ip:redacted> refused"),
    ("to 2001:0db8:85a3:0000:0000:8a2e:0370:7334:443 failed", "to <ip:redacted>:443 failed"),
    ("peer:2001:0db8:85a3:0000:0000:8a2e:0370:7334:443 failed", "peer:<ip:redacted>:443 failed"),
])
def test_doctor_scrubs_ipv6_addresses_after_a_word_and_before_a_port(text, expected):
    from app.doctor import redact_value

    assert redact_value(text, "error") == expected


@pytest.mark.parametrize("text", [
    "poll at 12:34:56 took 3s",
    "2026-12-05T12:34:56+01:00",
    "ratio 1:2:3",
    "Class::method raised",
])
def test_doctor_ipv6_scrubbing_leaves_times_and_text_alone(text):
    from app.doctor import redact_value

    assert redact_value(text, "error") == text


@pytest.mark.parametrize(("enabled", "folder", "status"), [(False, "missing", "skipped"), (True, "missing", "warn"), (True, "", "warn")])
def test_doctor_judges_the_backup_folder_only_when_automatic_backups_are_on(tmp_path, enabled, folder, status):
    """The backup module stores its default folder; with backups off it must not warn about it."""
    from app.doctor import build_report

    _write_config(tmp_path, {"backup_enabled": enabled, "backup_path": str(tmp_path / folder) if folder else ""})

    checks = {check["id"]: check for check in build_report(data_dir=str(tmp_path), environ={})["checks"]}

    assert checks["storage.backup_path"]["status"] == status
