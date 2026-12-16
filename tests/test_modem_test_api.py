"""Modem connection tests must not expose driver exception details."""

import logging
import secrets
from unittest.mock import MagicMock, patch

import pytest
import requests

from app import modem_diagnosis
from app.config import PASSWORD_MASK
from app.drivers.generic import GenericDriver
from app.runtime import get_runtime
from tests.analyzer.factories import make_data, make_ds30, make_us30


MODEM_URL = "http://redaction-modem.invalid"
MODEM_USER = "redaction-user-sentinel"
MODEM_PASSWORD = secrets.token_urlsafe(24)
PRIVATE_PATH = "/private/redaction-sentinel/config.json"
ROUTES = ["/api/test-modem", "/api/test-fritz"]


@pytest.fixture
def modem_app(make_app, make_config, mock_storage):
    config = make_config({
        "modem_type": "fritzbox", "modem_url": MODEM_URL, "modem_user": MODEM_USER, "modem_password": MODEM_PASSWORD,
    })
    application = make_app(config_manager=config, storage=mock_storage)
    runtime = get_runtime(application)
    assert runtime.driver_registry.is_builtin("fritzbox")
    runtime.modem_collector = MagicMock()
    with patch("app.event_detector.EventDetector.check") as event_check:
        yield application
    assert mock_storage.method_calls == []
    runtime.modem_collector.collect.assert_not_called()
    event_check.assert_not_called()
    assert runtime.get_state()["analysis"] is None
    assert runtime.get_state()["device_info"] is None


# Both routes share one view; the success test below covers password resolution.
@pytest.mark.parametrize("phase, outcome", [
    *[(p, exc) for p in ("constructor", "login", "get_device_info", "get_docsis_data") for exc in (ValueError, Exception)],
    ("get_docsis_data", TimeoutError),
    ("get_docsis_data", requests.Timeout),
    ("get_docsis_data", make_data()),
    ("get_docsis_data", {"docsis": "3.1", "downstream": [], "upstream": []}),
])
def test_builtin_modem_errors_are_redacted(modem_app, caplog, phase, outcome):
    sentinels = (MODEM_USER, MODEM_PASSWORD, MODEM_URL, PRIVATE_PATH)
    with patch("app.drivers.fritzbox.FritzBoxDriver", autospec=True) as constructor, \
            patch("app.modem_diagnosis.host_reachable", return_value=False):
        driver = constructor.return_value
        driver.get_device_info.return_value = {"model": "Test Modem"}
        target = constructor if phase == "constructor" else getattr(driver, phase)
        if isinstance(outcome, type):
            target.side_effect = outcome(" ".join(sentinels) + "\nprivate exception details")
        else:
            target.return_value = outcome
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            response = modem_app.test_client().post("/api/test-modem", json={
                "modem_type": "fritzbox", "modem_url": MODEM_URL,
                "modem_user": MODEM_USER, "modem_password": MODEM_PASSWORD,
            })
        constructor.assert_called_once_with(MODEM_URL, MODEM_USER, MODEM_PASSWORD)
        assert driver.login.call_count == (phase != "constructor")
        assert driver.get_device_info.call_count == (phase in ("get_device_info", "get_docsis_data"))
        assert driver.get_docsis_data.call_count == (phase == "get_docsis_data")

    assert response.status_code == 200
    for output in (response.text, caplog.text):
        for sentinel in sentinels:
            assert sentinel not in output
    # The reason is derived, never copied from the exception.
    reason = "unreachable" if phase == "login" or outcome in (TimeoutError, requests.Timeout) else "unexpected"
    if not isinstance(outcome, type):
        expected = {"success": False, "error": modem_diagnosis.NO_CHANNELS_MESSAGE,
                    "help_url": modem_diagnosis.HELP_URLS[modem_diagnosis.UNEXPECTED]}
    else:
        expected = {"success": False, "error": "Modem connection failed", "reason": reason,
                    "help_url": modem_diagnosis.HELP_URLS[reason]}
    assert response.json == expected
    assert [r for r in caplog.record_tuples if r[0] == "docsis.web"] == [
        ("docsis.web", logging.WARNING, f"Modem test failed ({reason})"),
    ]
    assert all(record.exc_info is None and record.stack_info is None for record in caplog.records)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("password", [MODEM_PASSWORD, PASSWORD_MASK], ids=["plain", "masked"])
@pytest.mark.parametrize("raw_data", [
    make_data(ds30=[make_ds30()]),
    make_data(us30=[make_us30()]),
], ids=["ds-only", "us-only"])
def test_builtin_modem_success_preserves_password_resolution(modem_app, route, password, raw_data):
    with patch("app.drivers.fritzbox.FritzBoxDriver", autospec=True) as constructor:
        driver = constructor.return_value
        driver.get_device_info.return_value = {"model": "Test Modem"}
        driver.get_docsis_data.return_value = raw_data
        response = modem_app.test_client().post(route, json={
            "modem_type": "fritzbox", "modem_url": MODEM_URL,
            "modem_user": MODEM_USER, "modem_password": password,
        })
        constructor.assert_called_once_with(MODEM_URL, MODEM_USER, MODEM_PASSWORD)
        driver.login.assert_called_once_with()
        driver.get_device_info.assert_called_once_with()
        driver.get_docsis_data.assert_called_once_with()
    assert response.status_code == 200
    assert response.json == {"success": True, "model": "Test Modem"}


def test_generic_driver_skips_docsis_channel_check(modem_app):
    with patch.object(GenericDriver, "get_docsis_data") as get_docsis_data:
        response = modem_app.test_client().post("/api/test-modem", json={"modem_type": "generic"})
    get_docsis_data.assert_not_called()
    assert response.status_code == 200
    assert response.json == {"success": True, "model": "Generic Router"}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("body", ["{not json", "[]", "null", '"fritzbox"'])
def test_modem_test_without_a_json_object_is_a_bad_request(modem_app, route, body):
    with patch("app.drivers.fritzbox.FritzBoxDriver", autospec=True) as constructor:
        response = modem_app.test_client().post(route, data=body, content_type="application/json")
        constructor.assert_not_called()
    assert (response.status_code, response.json) == (400, {"success": False, "error": "No data"})


@pytest.mark.parametrize("route", ROUTES)
def test_modem_aliases_require_authentication(modem_app, route):
    get_runtime(modem_app).config_manager.save({"admin_password": "test-admin-password"})
    with patch("app.drivers.fritzbox.FritzBoxDriver", autospec=True) as constructor:
        response = modem_app.test_client().post(route, json={"modem_type": "fritzbox"})
        constructor.assert_not_called()
    assert response.status_code == 401
    assert response.json == {"error": "Authentication required"}


@pytest.mark.parametrize("changed", [{"modem_url": "http://attacker.invalid"}, {"modem_user": "other"}, {"modem_type": "cm3500"}])
def test_saved_modem_password_only_goes_to_the_saved_modem(modem_app, changed):
    with patch("app.drivers.fritzbox.FritzBoxDriver", autospec=True) as constructor:
        response = modem_app.test_client().post("/api/test-modem", json={
            "modem_type": "fritzbox", "modem_url": MODEM_URL, "modem_user": MODEM_USER,
            "modem_password": PASSWORD_MASK, **changed,
        })

    assert response.json == {"success": False, "error": "Enter the password to test changed connection settings."}
    constructor.assert_not_called()


def test_empty_saved_modem_url_never_receives_the_saved_password(make_app, make_config):
    app = make_app(config_manager=make_config({"modem_type": "fritzbox", "modem_url": "", "modem_password": MODEM_PASSWORD}))
    with patch("app.drivers.fritzbox.FritzBoxDriver", autospec=True) as constructor:
        response = app.test_client().post("/api/test-modem", json={
            "modem_type": "fritzbox", "modem_url": "", "modem_password": PASSWORD_MASK,
        })

    assert response.json == {"success": False, "error": "Enter the password to test changed connection settings."}
    constructor.assert_not_called()
