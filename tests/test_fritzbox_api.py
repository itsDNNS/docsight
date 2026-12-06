"""Tests for the direct FritzBox API helpers in app.fritzbox."""

from unittest.mock import MagicMock, patch

import pytest

from app import fritzbox as fb


TR064_DESC_XML = """<?xml version="1.0"?>
<root xmlns="urn:dslforum-org:device-1-0">
  <systemVersion>
    <Display>267.08.21</Display>
  </systemVersion>
  <device>
    <modelName>FRITZ!Box 6690 Cable</modelName>
    <modelDescription>FRITZ!Box 6690 Cable</modelDescription>
    <friendlyName>FRITZ!Box 6690 Cable</friendlyName>
  </device>
</root>
"""


class TestGetDeviceInfo:
    @patch("app.fritzbox.requests.post")
    def test_uses_home_json_when_available(self, mock_post):
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {
            "data": {
                "fritzos": {
                    "Productname": "FRITZ!Box 6660 Cable",
                    "nspver": "8.02",
                    "Uptime": "1234",
                }
            }
        }
        mock_post.return_value = response

        info = fb.get_device_info("http://fritz.box", "sid123")

        assert info == {
            "model": "FRITZ!Box 6660 Cable",
            "sw_version": "8.02",
            "uptime_seconds": 1234,
        }
        assert mock_post.call_args.kwargs["data"]["page"] == "home"

    @patch("app.fritzbox.requests.post")
    def test_falls_back_to_boxinfo_when_home_is_not_json(self, mock_post):
        home_response = MagicMock()
        home_response.raise_for_status = MagicMock()
        home_response.json.side_effect = ValueError("not json")

        boxinfo_response = MagicMock()
        boxinfo_response.raise_for_status = MagicMock()
        boxinfo_response.json.return_value = {
            "data": {
                "fritzos": {
                    "Productname": "FRITZ!Box 6690 Cable",
                    "nspver": "8.21",
                }
            }
        }

        mock_post.side_effect = [home_response, boxinfo_response]

        info = fb.get_device_info("http://fritz.box", "sid123")

        assert info == {
            "model": "FRITZ!Box 6690 Cable",
            "sw_version": "8.21",
        }
        assert [call.kwargs["data"]["page"] for call in mock_post.call_args_list] == [
            "home",
            "boxinfo",
        ]

    @patch("app.fritzbox.requests.get")
    @patch("app.fritzbox.requests.post")
    def test_falls_back_to_tr064_when_data_pages_return_html(self, mock_post, mock_get):
        html_response = MagicMock()
        html_response.raise_for_status = MagicMock()
        html_response.json.side_effect = ValueError("not json")
        html_response.text = "<html>login</html>"
        mock_post.side_effect = [html_response, html_response, html_response]

        tr064_response = MagicMock()
        tr064_response.raise_for_status = MagicMock()
        tr064_response.text = TR064_DESC_XML
        mock_get.return_value = tr064_response

        info = fb.get_device_info("http://fritz.box", "sid123")

        assert info == {
            "model": "FRITZ!Box 6690 Cable",
            "sw_version": "267.08.21",
        }
        assert [call.kwargs["data"]["page"] for call in mock_post.call_args_list] == [
            "home",
            "boxinfo",
            "overview",
        ]

    @patch("app.fritzbox.requests.get")
    @patch("app.fritzbox.requests.post")
    def test_returns_generic_fallback_when_all_sources_fail(self, mock_post, mock_get):
        post_response = MagicMock()
        post_response.raise_for_status = MagicMock()
        post_response.json.side_effect = ValueError("not json")
        mock_post.side_effect = [post_response, post_response, post_response]

        mock_get.side_effect = RuntimeError("network down")

        info = fb.get_device_info("http://fritz.box", "sid123")

        assert info == {"model": "FRITZ!Box", "sw_version": ""}


def _xml_response(body):
    response = MagicMock()
    response.text = f"<SessionInfo>{body}</SessionInfo>"
    return response


class TestLogin:
    @patch("app.fritzbox.requests.get")
    def test_username_and_response_are_sent_as_encoded_params(self, mock_get):
        mock_get.side_effect = [
            _xml_response("<Challenge>2$10$5a1711$20$0b2e8e</Challenge>"),
            _xml_response("<SID>abcdef0123456789</SID>"),
        ]

        sid = fb.login("http://fritz.box", "a&b=c", "secret")

        assert sid == "abcdef0123456789"
        first, second = mock_get.call_args_list
        assert first.args == ("http://fritz.box/login_sid.lua",)
        assert first.kwargs["params"] == {"version": 2, "username": "a&b=c"}
        assert second.args == ("http://fritz.box/login_sid.lua",)
        assert second.kwargs["params"]["username"] == "a&b=c"
        assert second.kwargs["params"]["response"].startswith("0b2e8e$")

    @pytest.mark.parametrize("body", [
        "",
        "<Challenge></Challenge>",
        "<Challenge>2$10$5a1711</Challenge>",
        "<Challenge>2$10$zz$20$0b2e8e</Challenge>",
        "<Challenge>2$1000001$5a1711$20$0b2e8e</Challenge>",
        "<Challenge>2$10$5a1711$99999999$0b2e8e</Challenge>",
    ], ids=["no-challenge", "empty-challenge", "short", "bad-salt", "iter1-too-high", "iter2-too-high"])
    @patch("app.fritzbox.requests.get")
    @patch("app.fritzbox.hashlib.pbkdf2_hmac")
    def test_malformed_challenge_raises_runtime_error(self, mock_pbkdf2, mock_get, body):
        mock_get.return_value = _xml_response(body)

        with pytest.raises(RuntimeError):
            fb.login("http://fritz.box", "admin", "secret")

        mock_pbkdf2.assert_not_called()
        assert mock_get.call_count == 1

    @patch("app.fritzbox.requests.get")
    def test_missing_sid_raises_runtime_error(self, mock_get):
        mock_get.side_effect = [
            _xml_response("<Challenge>abc123</Challenge>"),
            _xml_response(""),
        ]

        with pytest.raises(RuntimeError, match="authentication failed"):
            fb.login("http://fritz.box", "admin", "secret")

    @patch("app.fritzbox.requests.get")
    def test_is_session_valid_accepts_matching_sid_and_rejects_expired(self, mock_get):
        mock_get.side_effect = [
            _xml_response("<SID>abcdef0123456789</SID>"),
            _xml_response("<SID>0000000000000000</SID>"),
        ]

        assert fb.is_session_valid("http://fritz.box", "abcdef0123456789") is True
        assert fb.is_session_valid("http://fritz.box", "abcdef0123456789") is False
        assert fb.is_session_valid("http://fritz.box", None) is False
        assert mock_get.call_args_list[0].kwargs["params"] == {"version": 2, "sid": "abcdef0123456789"}
