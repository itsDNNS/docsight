"""Tests for builtin modem driver behavior used by collectors."""

import logging

import pytest
from requests.cookies import RequestsCookieJar
from unittest.mock import MagicMock, patch

from app.drivers.formats.fritzbox import parse_fritzbox_data_lua
from app.drivers.fritzbox import FritzBoxDriver
from app.drivers.ch7465 import CH7465Driver, Query


class TestFritzBoxDriver:
    @patch("app.drivers.fritzbox.fb")
    def test_login(self, mock_fb):
        mock_fb.login.return_value = "abc123"
        d = FritzBoxDriver("http://fritz.box", "admin", "pass")
        d.login()
        assert d._sid == "abc123"
        mock_fb.login.assert_called_once_with("http://fritz.box", "admin", "pass")

    @patch("app.drivers.fritzbox.fb")
    def test_login_reuses_valid_sid_and_reauthenticates_when_expired(self, mock_fb):
        mock_fb.SID_MAX_IDLE_SECONDS = 1080
        mock_fb.login.side_effect = ["sid1", "sid2", "sid3"]
        mock_fb.is_session_valid.side_effect = [True, False]
        d = FritzBoxDriver("http://fritz.box", "admin", "pass")

        d.login()
        d.login()
        assert d._sid == "sid1"
        assert mock_fb.login.call_count == 1

        d.login()
        assert d._sid == "sid2"
        assert mock_fb.login.call_count == 2

        # Past the idle threshold: re-authenticate directly without probing the expired SID.
        d._sid_last_used -= mock_fb.SID_MAX_IDLE_SECONDS + 1
        d.login()
        assert d._sid == "sid3"
        assert mock_fb.is_session_valid.call_count == 2

    @patch("app.drivers.fritzbox.fb")
    def test_get_docsis_data_reauthenticates_on_expired_html_or_empty_response(self, mock_fb):
        mock_fb.login.side_effect = ["sid1", "sid2", "sid3"]
        mock_fb.get_docsis_data.side_effect = [
            ValueError("login html"),
            {"channelUs": {"docsis31": []}},
            {},
            {"channelDs": {"docsis30": []}},
        ]
        d = FritzBoxDriver("http://fritz.box", "admin", "pass")
        d.login()

        assert d.get_docsis_data() == {"channelUs": {"docsis31": []}}
        assert d._sid == "sid2"
        assert d.get_docsis_data() == {"channelDs": {"docsis30": []}}
        assert d._sid == "sid3"

    @patch("app.drivers.fritzbox.fb")
    def test_get_docsis_data(self, mock_fb):
        mock_fb.login.return_value = "sid1"
        mock_fb.get_docsis_data.return_value = {"channelUs": {"docsis31": []}}
        d = FritzBoxDriver("http://fritz.box", "admin", "pass")
        d.login()
        assert d.get_docsis_data() == {"channelUs": {"docsis31": []}}
        mock_fb.get_docsis_data.assert_called_once_with("http://fritz.box", "sid1")

    @patch("app.drivers.fritzbox.fb")
    def test_us31_power_compensated(self, mock_fb):
        """Fritz!Box DOCSIS 3.1 upstream power is 6 dB too low; driver adds +6."""
        mock_fb.login.return_value = "sid1"
        mock_fb.get_docsis_data.return_value = {
            "channelUs": {
                "docsis30": [{"channelID": 1, "powerLevel": "44.0"}],
                "docsis31": [{"channelID": 2, "powerLevel": "38.0"}],
            },
        }
        d = FritzBoxDriver("http://fritz.box", "admin", "pass")
        d.login()
        result = d.get_docsis_data()
        # 3.0 channel unchanged
        assert result["channelUs"]["docsis30"][0]["powerLevel"] == "44.0"
        # 3.1 channel compensated: 38.0 + 6.0 = 44.0
        assert result["channelUs"]["docsis31"][0]["powerLevel"] == "44.0"
        # The correction stays with the channel, so the UI can explain the difference.
        assert result["channelUs"]["docsis31"][0]["powerDisplayOffset"] == 6.0
        assert "powerDisplayOffset" not in result["channelUs"]["docsis30"][0]

    @pytest.mark.parametrize("data", [{}, {"channelUs": {}}, {"channelUs": {"docsis30": []}}])
    def test_compensate_no_us31(self, data):
        """No crash when channelUs or docsis31 is missing."""
        assert parse_fritzbox_data_lua(data).value == data

    @patch("app.drivers.fritzbox.fb")
    def test_get_device_info(self, mock_fb):
        mock_fb.login.return_value = "sid1"
        mock_fb.get_device_info.return_value = {"model": "6690", "sw_version": "7.57"}
        d = FritzBoxDriver("http://fritz.box", "admin", "pass")
        d.login()
        result = d.get_device_info()
        assert result["model"] == "6690"

    @patch("app.drivers.fritzbox.fb")
    def test_get_connection_info(self, mock_fb):
        mock_fb.login.return_value = "sid1"
        mock_fb.get_connection_info.return_value = {"max_downstream_kbps": 1000000}
        d = FritzBoxDriver("http://fritz.box", "admin", "pass")
        d.login()
        result = d.get_connection_info()
        assert result["max_downstream_kbps"] == 1000000


# ── CH7465Driver Tests ──


class TestCH7465Driver:
    @patch("app.drivers.ch7465.requests.Session")
    def test_login_sends_username_when_provided(self, mock_session_cls):
        """Login payload includes Username when user is non-empty."""
        d = CH7465Driver("http://192.168.100.1", "admin", "pass")
        d._session.get.return_value = MagicMock(status_code=200)
        d._is_play = False  # pre-set to skip detection
        d._set_data = MagicMock(return_value="successSID=abc123")

        d.login()

        payload = d._set_data.call_args[0][1]
        assert "Username" in payload
        assert payload["Username"] == "admin"
        assert "Password" in payload

    @patch("app.drivers.ch7465.requests.Session")
    def test_login_omits_username_when_empty(self, mock_session_cls):
        """Login payload omits Username for non-Play firmware with empty user."""
        d = CH7465Driver("http://192.168.100.1", "", "pass")
        d._session.get.return_value = MagicMock(status_code=200)
        d._is_play = False  # pre-set to skip detection
        d._set_data = MagicMock(return_value="successSID=abc123")

        d.login()

        payload = d._set_data.call_args[0][1]
        assert "Username" not in payload
        assert "Password" in payload

    @patch("app.drivers.ch7465.requests.Session")
    def test_session_values_stay_out_of_the_log(self, mock_session_cls, caplog):
        d = CH7465Driver("http://192.168.0.1", "", "pass")
        d._is_play = True
        d._session.cookies = RequestsCookieJar()
        d._session.cookies.set("sessionToken", "secret-token")
        d._session.post.return_value = MagicMock(text="successSID=secret-sid")
        caplog.set_level(logging.DEBUG, logger="docsis.driver.ch7465")

        d.login()
        d._get_data(Query.GLOBAL_SETTINGS)

        assert caplog.messages
        assert not [message for message in caplog.messages if "secret" in message]

    @patch("app.drivers.ch7465.requests.Session")
    def test_device_and_connection_info_from_xml(self, mock_session_cls):
        """Absent model and title fall back to CH7465; text values are kept as sent."""
        d = CH7465Driver("http://192.168.0.1", "", "pass")
        d._get_data = MagicMock(side_effect={
            Query.GLOBAL_SETTINGS: "<root><model_name>Connect Box</model_name><SwVersion> 6.15 </SwVersion></root>",
            Query.SYSTEM_INFO: "<root><cm_system_uptime>2day(s)3h:4m:5s</cm_system_uptime></root>",
            Query.CONNECTION_STATUS: "<root><cm_docsis_mode>DOCSIS 3.0</cm_docsis_mode>"
            "<serviceflow><direction>1</direction><pMaxTrafficRate>500000000</pMaxTrafficRate></serviceflow>"
            "<serviceflow><direction>2</direction><pMaxTrafficRate>50000000</pMaxTrafficRate></serviceflow>"
            "<serviceflow><direction>1</direction><pMaxTrafficRate></pMaxTrafficRate></serviceflow></root>",
        }.__getitem__)

        assert d.get_device_info() == {
            "manufacturer": "Compal", "model": "Connect Box (CH7465)", "sw_version": " 6.15 ",
            "uptime_seconds": 2 * 86400 + 3 * 3600 + 4 * 60 + 5,
        }
        assert d.get_connection_info() == {
            "max_downstream_kbps": 500000, "max_upstream_kbps": 50000, "connection_type": "DOCSIS 3.0",
        }

    @patch("app.drivers.ch7465.requests.Session")
    def test_detect_play_firmware(self, mock_session_cls):
        """Play firmware detected via ConfigVenderModel containing 'PLAY'."""
        d = CH7465Driver("http://192.168.0.1", "", "pass")
        d._get_data = MagicMock(return_value="<root><ConfigVenderModel>CH7465PLAY</ConfigVenderModel></root>")

        assert d._detect_play_firmware() is True

    @patch("app.drivers.ch7465.requests.Session")
    def test_detect_non_play_firmware(self, mock_session_cls):
        """Standard firmware (e.g. CH7465LG) is not detected as Play."""
        d = CH7465Driver("http://192.168.100.1", "admin", "pass")
        d._get_data = MagicMock(return_value="<root><ConfigVenderModel>CH7465LG</ConfigVenderModel></root>")

        assert d._detect_play_firmware() is False

    @patch("app.drivers.ch7465.requests.Session")
    def test_detect_play_firmware_on_error(self, mock_session_cls):
        """Detection defaults to False on network errors."""
        d = CH7465Driver("http://192.168.0.1", "", "pass")
        d._get_data = MagicMock(side_effect=Exception("timeout"))

        assert d._detect_play_firmware() is False

    @patch("app.drivers.ch7465.requests.Session")
    def test_play_login_sends_plaintext_password(self, mock_session_cls):
        """Play firmware login: Username='NULL', plaintext password (no SHA256)."""
        d = CH7465Driver("http://192.168.0.1", "", "mypassword")
        d._session.get.return_value = MagicMock(status_code=200)
        d._detect_play_firmware = MagicMock(return_value=True)
        d._set_data = MagicMock(return_value="successfulSID=xyz789")

        d.login()

        payload = d._set_data.call_args[0][1]
        assert payload["Username"] == "NULL"
        assert payload["Password"] == "mypassword"  # plaintext, not SHA256

    @patch("app.drivers.ch7465.requests.Session")
    def test_standard_login_sends_sha256_password(self, mock_session_cls):
        """Standard firmware login: SHA256 hashed password."""
        import hashlib
        d = CH7465Driver("http://192.168.100.1", "admin", "mypassword")
        d._session.get.return_value = MagicMock(status_code=200)
        d._is_play = False
        d._set_data = MagicMock(return_value="successSID=abc123")

        d.login()

        payload = d._set_data.call_args[0][1]
        expected_hash = hashlib.sha256(b"mypassword").hexdigest()
        assert payload["Password"] == expected_hash
        assert payload["Username"] == "admin"

    @patch("app.drivers.ch7465.requests.Session")
    def test_play_detection_cached(self, mock_session_cls):
        """Firmware detection only runs once, then cached."""
        d = CH7465Driver("http://192.168.0.1", "", "pass")
        d._session.get.return_value = MagicMock(status_code=200)
        d._detect_play_firmware = MagicMock(return_value=True)
        d._set_data = MagicMock(return_value="successfulSID=xyz789")

        d.login()
        d.login()

        assert d._detect_play_firmware.call_count == 1

    @patch("app.drivers.ch7465.requests.Session")
    def test_token_included_in_get_data(self, mock_session_cls):
        """sessionToken cookie is echoed back as POST param in _get_data."""
        d = CH7465Driver("http://192.168.100.1", "admin", "pass")
        d._session.cookies.get = MagicMock(side_effect=lambda k, default="": "tok123" if k == "sessionToken" else default)
        d._session.post.return_value = MagicMock(status_code=200, text="<root/>")

        from app.drivers.ch7465 import Query
        d._get_data(Query.GLOBAL_SETTINGS)

        post_data = d._session.post.call_args[1]["data"]
        assert post_data["token"] == "tok123"
        d._is_play = False  # non-Play firmware (#149) must not receive the token
        d._get_data(Query.GLOBAL_SETTINGS)
        assert "token" not in d._session.post.call_args[1]["data"]

    @patch("app.drivers.ch7465.requests.Session")
    def test_token_included_in_set_data(self, mock_session_cls):
        """sessionToken cookie is echoed back as POST param in _set_data."""
        d = CH7465Driver("http://192.168.100.1", "admin", "pass")
        d._session.cookies.get = MagicMock(side_effect=lambda k, default="": "tok456" if k == "sessionToken" else default)
        d._session.post.return_value = MagicMock(status_code=200, text="ok")

        from app.drivers.ch7465 import Action
        d._set_data(Action.LOGIN, {"Password": "hash"})

        post_data = d._session.post.call_args[1]["data"]
        assert post_data["token"] == "tok456"
        d._is_play = False  # non-Play firmware (#149) must not receive the token
        d._set_data(Action.LOGIN, {"Password": "hash"})
        assert "token" not in d._session.post.call_args[1]["data"]


# ── CH7465 Play alias tests ──


class TestCH7465PlayAlias:
    @patch("weakref.finalize")
    @patch("app.drivers.ch7465.requests.Session")
    def test_init_registers_only_base_finalizer(self, mock_session_cls, mock_finalize):
        """Play driver keeps the base cleanup finalizer instead of adding a second one."""
        mock_finalizer = MagicMock()
        mock_finalize.return_value = mock_finalizer

        d = CH7465Driver("http://192.168.0.1", "", "mypassword", play_firmware=True)

        assert d._is_play is True
        assert mock_finalize.call_count == 1
        assert d._finalizer is mock_finalizer
        assert d._finalizer.atexit is True


    @patch("app.drivers.ch7465.requests.Session")
    def test_ch7465_play_registry_alias_forces_play_mode(self, mock_session_cls):
        """Configured ch7465_play modems keep the Play/UPC protocol path."""
        from app.drivers import get_driver_registry

        d = get_driver_registry().load_driver("ch7465_play", "http://192.168.0.1", "", "mypassword")

        assert isinstance(d, CH7465Driver)
        assert d._is_play is True

    @patch("app.drivers.ch7465.requests.Session")
    def test_forced_play_login_does_not_probe_firmware(self, mock_session_cls):
        """Selected Play/UPC modems do not depend on runtime detection succeeding."""
        d = CH7465Driver("http://192.168.0.1", "", "mypassword", play_firmware=True)
        d._session.get.return_value = MagicMock(status_code=200)
        d._detect_play_firmware = MagicMock(side_effect=AssertionError("must not detect"))
        d._set_data = MagicMock(return_value="successfulSID=xyz789")

        d.login()

        d._detect_play_firmware.assert_not_called()

    @patch("app.drivers.ch7465.requests.Session")
    def test_login_sends_plaintext_password(self, mock_session_cls):
        """Play firmware login sends plaintext password (not SHA256)."""
        d = CH7465Driver("http://192.168.0.1", "", "mypassword", play_firmware=True)
        d._session.get.return_value = MagicMock(status_code=200)
        d._set_data = MagicMock(return_value="successfulSID=xyz789")

        d.login()

        payload = d._set_data.call_args[0][1]
        assert payload["Password"] == "mypassword"  # plaintext, not SHA256

    @patch("app.drivers.ch7465.requests.Session")
    def test_login_always_sends_username_null(self, mock_session_cls):
        """Play firmware login always sends Username='NULL'."""
        d = CH7465Driver("http://192.168.0.1", "anything", "pass", play_firmware=True)
        d._session.get.return_value = MagicMock(status_code=200)
        d._set_data = MagicMock(return_value="successSID=abc123")

        d.login()

        payload = d._set_data.call_args[0][1]
        assert payload["Username"] == "NULL"

    @patch("app.drivers.ch7465.requests.Session")
    def test_token_included_in_get_data(self, mock_session_cls):
        """sessionToken cookie is always included in _get_data POST params."""
        d = CH7465Driver("http://192.168.0.1", "", "pass", play_firmware=True)
        d._session.cookies.get = MagicMock(side_effect=lambda k, default="": "tok123" if k == "sessionToken" else default)
        d._session.post.return_value = MagicMock(status_code=200, text="<root/>")

        from app.drivers.ch7465 import Query
        d._get_data(Query.GLOBAL_SETTINGS)

        post_data = d._session.post.call_args[1]["data"]
        assert post_data["token"] == "tok123"

    @patch("app.drivers.ch7465.requests.Session")
    def test_token_included_in_set_data(self, mock_session_cls):
        """sessionToken cookie is always included in _set_data POST params."""
        d = CH7465Driver("http://192.168.0.1", "", "pass", play_firmware=True)
        d._session.cookies.get = MagicMock(side_effect=lambda k, default="": "tok456" if k == "sessionToken" else default)
        d._session.post.return_value = MagicMock(status_code=200, text="ok")

        from app.drivers.ch7465 import Action
        d._set_data(Action.LOGIN, {"Password": "pw"})

        post_data = d._session.post.call_args[1]["data"]
        assert post_data["token"] == "tok456"

    @patch("app.drivers.ch7465.requests.Session")
    def test_login_failure_raises(self, mock_session_cls):
        """Login raises RuntimeError on auth failure."""
        d = CH7465Driver("http://192.168.0.1", "", "wrongpass", play_firmware=True)
        d._session.get.return_value = MagicMock(status_code=200)
        d._set_data = MagicMock(return_value="KDGloginincorrect")
        d._get_login_fail_count = MagicMock(return_value=30)

        with pytest.raises(RuntimeError, match="password incorrect"):
            d.login()


# ── ModemCollector Tests ──


class TestLoadDriver:
    @pytest.mark.parametrize("bad_type", [
        "../../etc/passwd",
        "",
    ])
    def test_malicious_modem_type_rejected(self, bad_type):
        from app.drivers import get_driver_registry
        with pytest.raises(ValueError, match="Unknown modem_type"):
            get_driver_registry().load_driver(bad_type, "http://x", "u", "p")
