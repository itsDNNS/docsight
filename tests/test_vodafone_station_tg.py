import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest
import requests

from app.drivers.formats.vodafone import parse_vodafone_station_tg_embedded_json
from app.drivers.vodafone_station import (
    VodafoneStationDriver,
    _aes_ccm_decrypt_hex,
    _aes_ccm_encrypt_hex,
)
from app.drivers.utils import pbkdf2_sha256

DOCSIS_HTML = Path(__file__).parent / "fixtures/vodafone_tg/status_docsis_data.html"


@pytest.mark.parametrize("channel_type,version,snr,expected", [
    *(
        ("SC-QAM", "docsis30", snr, expected)
        for snr, expected in [
            (40, 40.0), (40.5, 40.5), (-40.5, 40.5),
            ("40.5", 40.5), ("40.5 dB", 40.5), (0, None), (None, None),
        ]
    ),
    # SNR parsing runs identically before OFDM lane selection; retain parsed-string and null checks on OFDM.
    ("OFDM", "docsis31", "40.5 dB", 40.5),
    ("OFDM", "docsis31", None, None),
])
def test_tg_downstream_accepts_numeric_and_string_snr(channel_type, version, snr, expected):
    row = {
        "ChannelID": 7, "ChannelType": channel_type, "Frequency": 591000000,
        "Modulation": "256QAM", "PowerLevel": -1.2, "SNRLevel": snr,
    }
    parsed = parse_vodafone_station_tg_embedded_json(
        f"json_dsData = {json.dumps([row])};"
    )

    assert parsed.diagnostics == ()
    channels = parsed.value["channelDs"][version]
    assert len(channels) == 1
    assert channels[0]["channelID"] == 7
    assert channels[0]["mer"] == expected
    assert channels[0]["mse"] == (-expected if expected is not None else None)


def test_tg_driver_preserves_all_lanes_with_mixed_snr_types():
    html = DOCSIS_HTML.read_text()
    driver = VodafoneStationDriver("http://dummy", "admin", "dummy")
    driver._variant = driver.VARIANT_TG
    driver._tg_nonce = "test-session"
    response = MagicMock(status_code=200, text=html)

    with patch.object(driver._session, "get", return_value=response) as get:
        data = driver.get_docsis_data()

    get.assert_called_once_with("http://dummy/php/status_docsis_data.php", timeout=10)
    assert [ch["channelID"] for ch in data["channelDs"]["docsis30"]] == [7, 8]
    assert [ch["mer"] for ch in data["channelDs"]["docsis30"]] == [40.0, 40.5]
    assert [ch["channelID"] for ch in data["channelDs"]["docsis31"]] == [193]
    assert [ch["channelID"] for ch in data["channelUs"]["docsis30"]] == [6]
    assert [ch["channelID"] for ch in data["channelUs"]["docsis31"]] == [41]

# ===== Embedded fixture HTML =====
# Two pages are fetched per call:
#   status_data  -> /php/status_status_data.php  (js_* markers)
#   status_status -> /?status_status             (_ga.* markers)
FIXTURES = {

"happy_path": {
    "status_data": """
<script>
js_HWTypeVersion = 'HW1';
js_FWVersion = 'SW1';
js_ipv4addr = '192.168.1.2';
js_ipv6addr = 'fe80::1';
js_UptimeSinceReboot = '0,3,25';
</script>
""",
    "status_status": """
<script>
_ga.modemConnectionStatus = 'DOCSIS Online';
_ga.lastRebootReason = 'Power On';
</script>
""",
},

"empty_fields": {
    "status_data": """
<script>
js_HWTypeVersion = '';
js_FWVersion = '';
js_ipv4addr = '';
js_ipv6addr = '';
js_UptimeSinceReboot = '';
</script>
""",
    "status_status": """
<script>
_ga.modemConnectionStatus = '';
_ga.lastRebootReason = '';
</script>
""",
},

"missing_markers": {
    "status_data": """
<script>
</script>
""",
    "status_status": """
<script>
</script>
""",
},

"unknown_input": {
    "status_data": """
<script>
js_HWTypeVersion = 'HW1';
js_FWVersion = 'SW1';
js_ipv4addr = '192.168.1.2';
js_ipv6addr = 'fe80::1';
js_UptimeSinceReboot = '0,3,25';
</script>
""",
    "status_status": """
<script>
_ga.modemConnectionStatus = 'Scanning Frequencies';
_ga.lastRebootReason = 'Firmware Update';
</script>
""",
},

"malformed_input": {
    "status_data": """
<script>
js_HWTypeVersion = 'HW1';
js_FWVersion = 'SW1';
js_ipv4addr = '192.168.1.2';
js_ipv6addr = 'fe80::1';
js_UptimeSinceReboot = 'a-b-c';
</script>
""",
    "status_status": """
<script>
_ga.modemConnectionStatus = 'DOCSIS Online';
_ga.lastRebootReason = 'Power On';
</script>
""",
},
}

# ===== Helper to mock router responses =====
def mock_router_responses(driver, section_id):
    fixture = FIXTURES[section_id]

    with patch.object(driver._session, "get") as mock_get:
        mock_resp1 = MagicMock()
        mock_resp1.text = fixture["status_data"]
        mock_resp1.raise_for_status = MagicMock()

        mock_resp2 = MagicMock()
        mock_resp2.text = fixture["status_status"]
        mock_resp2.raise_for_status = MagicMock()

        mock_get.side_effect = [mock_resp1, mock_resp2]
        return driver._get_device_info_tg()

# ===== Global driver =====
driver = VodafoneStationDriver(url="http://dummy", user="admin", password="admin")

# ===== Tests =====
def test_tg_aes_ccm_helpers_match_retained_contract():
    """Vodafone TG AES-CCM keeps ciphertext+tag hex and authenticated data semantics."""
    key = bytes.fromhex("00112233445566778899aabbccddeeff")
    nonce = bytes.fromhex("0102030405060708")
    plaintext = b"docsight-vodafone-tg-login-payload"

    encrypted_hex = _aes_ccm_encrypt_hex(
        key,
        nonce,
        plaintext,
        b"loginPassword",
    )

    assert encrypted_hex == (
        "bbba77827b9992510b03321a8444dfe82d50c9b32c2f029dacf968c084c4e76d"
        "ab0f0ce154fb9276354a741f45afcfbaa085"
    )
    assert _aes_ccm_decrypt_hex(key, nonce, encrypted_hex, b"loginPassword") == plaintext


def test_vodafone_pbkdf2_helper_matches_sha256_contract():
    # Reference vector generated with hashlib.pbkdf2_hmac("sha256", ...).
    derived = pbkdf2_sha256(b"admin", bytes.fromhex("0011223344556677"))

    assert derived.hex() == "924bdba9893e9331ea0545b8ac2a3099"


def test_tg_login_posts_decryptable_aes_ccm_payload_from_cryptography():
    driver = VodafoneStationDriver(url="http://dummy", user="admin", password="admin")
    html = """
    <script>
    var currentSessionId = '0123456789abcdef0123456789abcdef';
    var myIv = '0102030405060708';
    var mySalt = '0011223344556677';
    </script>
    """

    page_response = MagicMock(status_code=200, text=html)
    page_response.raise_for_status = MagicMock()
    credential_response = MagicMock(
        status_code=200,
        text='createCookie("credential", "credential-cookie-value", 1);',
    )

    key = pbkdf2_sha256(driver._password.encode("utf-8"), bytes.fromhex("0011223344556677"))
    iv = bytes.fromhex("0102030405060708")
    encrypted_nonce = _aes_ccm_encrypt_hex(
        key,
        iv,
        b"0123456789abcdef0123456789abcdef-extra",
        b"nonce",
    )

    login_response = MagicMock()
    login_response.raise_for_status = MagicMock()
    login_response.json.return_value = {"p_status": "OK", "encryptData": encrypted_nonce}
    session_response = MagicMock(status_code=200)

    with patch.object(driver._session, "get", side_effect=[page_response, credential_response]), \
         patch.object(driver._session, "post", side_effect=[login_response, session_response]) as mock_post:
        driver._login_tg()

    login_payload = json.loads(mock_post.call_args_list[0].kwargs["data"])
    assert login_payload["Name"] == "admin"
    assert login_payload["AuthData"] == "loginPassword"
    assert "EncryptData" in login_payload

    decrypted = _aes_ccm_decrypt_hex(
        key,
        iv,
        login_payload["EncryptData"],
        b"loginPassword",
    )
    assert json.loads(decrypted.decode("utf-8")) == {
        "Password": driver._password,
        "Nonce": "0123456789abcdef0123456789abcdef",
    }
    assert driver._tg_nonce == "0123456789abcdef0123456789abcdef"
    assert driver._session.cookies.get("credential") == "credential-cookie-value"


def test_happy_path():
    result = mock_router_responses(driver, "happy_path")
    assert result["hw_version"] == "HW1"
    assert result["sw_version"] == "SW1"
    assert result["docsis_status"].lower() == "online"
    assert result["uptime_seconds"] == 3*3600 + 25*60
    assert result["wan_ipv4"] == "192.168.1.2"
    assert result["wan_ipv6"] == "fe80::1"
    assert result["reboot_reason"].lower() == "power on"

def test_empty_fields():
    result = mock_router_responses(driver, "empty_fields")
    assert result.get("sw_version", "") == ""
    assert result.get("hw_version", "") == ""
    assert result.get("reboot_reason", "") == ""
    assert result.get("docsis_status", "") == ""
    assert result.get("uptime_seconds", "") == 0
    assert result.get("wan_ipv4", "") == ""
    assert result.get("wan_ipv6", "") == ""

def test_missing_marker():
    result = mock_router_responses(driver, "missing_markers")
    assert result.get("sw_version", "") == ""
    assert result.get("hw_version", "") == ""
    assert result.get("reboot_reason", "") == ""
    assert result.get("docsis_status", "") == ""
    assert result.get("uptime_seconds", "") == 0
    assert result.get("wan_ipv4", "") == ""
    assert result.get("wan_ipv6", "") == ""

def test_unknown_input():
    result = mock_router_responses(driver, "unknown_input")
    assert result["docsis_status"] == "scanning frequencies"
    assert result["reboot_reason"] == "firmware update"

def test_malformed_input():
    result = mock_router_responses(driver, "malformed_input")
    assert result["uptime_seconds"] == 0

def test_auth_error_triggers_reauth_and_retry():
    """On a 401/403 the session is invalidated, re-login is attempted,
    and the pair of status requests is retried once."""
    fixture = FIXTURES["happy_path"]

    ok_resp1 = MagicMock()
    ok_resp1.text = fixture["status_data"]
    ok_resp1.raise_for_status = MagicMock()

    ok_resp2 = MagicMock()
    ok_resp2.text = fixture["status_status"]
    ok_resp2.raise_for_status = MagicMock()

    auth_err = requests.HTTPError(response=MagicMock(status_code=401))

    # Record every interaction the code under test makes so the full
    # sequence (first GET, invalidate, login, retry GETs) can be asserted.
    call_log = []
    responses = iter([auth_err, ok_resp1, ok_resp2])

    def fake_get(url, *args, **kwargs):
        call_log.append(f"get:{url}")
        nxt = next(responses)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    with patch.object(driver._session, "get", side_effect=fake_get) as mock_get, \
         patch.object(driver, "_login_tg",
                      side_effect=lambda: call_log.append("login")) as mock_login, \
         patch.object(driver, "_invalidate_tg_session",
                      side_effect=lambda: call_log.append("invalidate")) as mock_invalidate:
        result = driver._get_device_info_tg()

    mock_invalidate.assert_called_once()
    mock_login.assert_called_once()
    assert mock_get.call_count == 3
    # Full ordered sequence: failing GET, session invalidate, re-login,
    # then both retry GETs.
    assert [entry.split(":", 1)[0] for entry in call_log] == [
        "get", "invalidate", "login", "get", "get",
    ]
    assert result["hw_version"] == "HW1"
    assert result["docsis_status"] == "online"
    assert result["reboot_reason"] == "power on"


def test_docsis_fetch_logs_in_again_after_device_info_dropped_session():
    """A failed device info fetch drops the TG session; the DOCSIS fetch in
    the same poll must log in again instead of failing (#1123)."""
    html = DOCSIS_HTML.read_text()
    tg = VodafoneStationDriver("http://dummy", "admin", "dummy")
    tg._variant = tg.VARIANT_TG
    tg._tg_nonce = "test-session"
    responses = iter([
        requests.HTTPError(response=MagicMock(status_code=500)),
        MagicMock(status_code=200, text=html),
    ])

    def fake_get(url, *args, **kwargs):
        nxt = next(responses)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    def fake_login():
        tg._tg_nonce = "fresh-session"

    with patch.object(tg._session, "get", side_effect=fake_get), \
         patch.object(tg._session, "post"), \
         patch.object(tg, "_login_tg", side_effect=fake_login) as login:
        assert tg.get_device_info()["model"] == "Vodafone Station (TG6442VF/TG3442DE)"
        data = tg.get_docsis_data()

    login.assert_called_once()
    assert [ch["channelID"] for ch in data["channelDs"]["docsis30"]] == [7, 8]


@pytest.mark.parametrize("status", [401, 500])
def test_tg_docsis_fetch_logs_in_again_only_after_an_auth_error(status):
    tg = VodafoneStationDriver("http://dummy", "admin", "dummy")
    tg._variant, tg._tg_nonce = tg.VARIANT_TG, "stale-session"
    outcomes = [requests.HTTPError(response=MagicMock(status_code=status)),
                MagicMock(status_code=200, text=DOCSIS_HTML.read_text())]

    with patch.object(tg, "_tg_docsis_request", side_effect=outcomes) as request, \
         patch.object(tg, "_invalidate_tg_session") as invalidate, \
         patch.object(tg, "_login_tg") as login:
        if status == 500:
            with pytest.raises(RuntimeError, match="^TG DOCSIS data retrieval failed: "):
                tg.get_docsis_data()
        else:
            assert [ch["channelID"] for ch in tg.get_docsis_data()["channelDs"]["docsis30"]] == [7, 8]

    assert (request.call_count, login.call_count, invalidate.call_count) == ((2, 1, 1) if status == 401 else (1, 0, 1))


def test_device_info_requires_login():
    unauthenticated = VodafoneStationDriver("http://dummy", "admin", "dummy")

    with patch.object(unauthenticated, "_get_device_info_tg") as tg_info, \
         pytest.raises(RuntimeError, match="Not authenticated"):
        unauthenticated.get_device_info()

    tg_info.assert_not_called()


@pytest.mark.parametrize("value", ["", "abc", "zz", "a1b2c3g4"], ids=["empty", "odd", "non-hex", "mixed"])
def test_validate_hex_rejects_invalid_values_without_echoing_them(value):
    with pytest.raises(RuntimeError, match="^TG: mySalt is not a valid hex string$") as exc_info:
        VodafoneStationDriver._validate_hex(value, "mySalt")

    assert not value or value not in str(exc_info.value)


def test_validate_hex_accepts_even_length_hex():
    VodafoneStationDriver._validate_hex("0aFf", "myIv")


def test_tg_empty_downstream_array_does_not_swallow_upstream_script():
    html = (
        "<script>var json_dsData = [];</script>"
        '<script>var json_usData = [{"ChannelID":"6","ChannelType":"SC-QAM","Frequency":"25900000",'
        '"Modulation":"64QAM","PowerLevel":"35 dBmV"}];</script>'
    )

    result = parse_vodafone_station_tg_embedded_json(html)

    assert result.value is not None
    assert result.value["channelDs"]["docsis30"] == []
    assert [ch["channelID"] for ch in result.value["channelUs"]["docsis30"]] == [6]
