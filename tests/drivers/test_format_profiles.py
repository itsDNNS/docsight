"""Direct, network-free tests for every explicit pure format profile."""

from __future__ import annotations

import json

import pytest

from app.drivers.formats.boundaries import parse_generic_no_docsis
from app.drivers.formats.contract import ParseResult
from app.drivers.formats.fritzbox import parse_fritzbox_data_lua
from app.drivers.formats.pyur import parse_pyur_api_v1
from app.drivers.formats.hitron import (
    parse_hitron_coda4680_json,
    parse_hitron_coda56_json,
)
from app.drivers.formats.html_columnar import parse_cgm4981_columnar_html
from app.drivers.formats.html_rows import (
    parse_arris_html,
    parse_cm1000_html_table,
    parse_cm3500_html,
    parse_sb6183_html,
    parse_sb6190_html,
    parse_tc4400_html,
)
from app.drivers.formats.html_transposed import parse_sb6141_transposed_html
from app.drivers.formats.javascript import (
    parse_cm1000_javascript,
    parse_cm3000_javascript,
)
from app.drivers.formats.sagemcom import (
    parse_f3896lg_rest_json,
    parse_sagemcom_xmo_json,
)
from app.drivers.formats.sercom import parse_sercom_dm1000_json
from app.drivers.formats.surfboard import parse_surfboard_hnap
from app.drivers.formats.vodafone import (
    parse_ultrahub7_json,
    parse_vodafone_station_cga_json,
    parse_vodafone_station_tg_embedded_json,
)
from app.drivers.formats.xml_payloads import parse_ch7465_xml
from tests.drivers.driver_format_cases import ARRIS_SUCCESS, CM1000_TABLE_SUCCESS, SB6141_SUCCESS
from tests.test_sb6183_driver import SAMPLE_STATUS_HTML as SB6183_HTML
from tests.test_sb6190_driver import SAMPLE_STATUS_HTML as SB6190_HTML


SUCCESS_PROFILES = {
    "cm1000_html_table": lambda: parse_cm1000_html_table(CM1000_TABLE_SUCCESS),
    "cm1000_javascript": lambda: parse_cm1000_javascript(
        open("tests/fixtures/cm1000/DocsisStatus.asp.html", encoding="utf-8").read()
    ),
    "sb6183_html": lambda: parse_sb6183_html(SB6183_HTML),
    "sb6190_html": lambda: parse_sb6190_html(SB6190_HTML),
}


@pytest.mark.parametrize("profile", sorted(SUCCESS_PROFILES))
def test_each_explicit_profile_is_directly_callable_without_transport(profile):
    result = SUCCESS_PROFILES[profile]()
    assert isinstance(result, ParseResult)
    assert result.value is not None


EMPTY_OR_MISSING_PROFILES = {
    "pyur_api_v1": lambda: parse_pyur_api_v1([{"Downstreams": [], "Upstreams": []}]),
    "arris_html": lambda: parse_arris_html(""),
    "cgm4981_columnar_html": lambda: parse_cgm4981_columnar_html(""),
    "ch7465_xml": lambda: parse_ch7465_xml("<root/>", "<root/>"),
    "cm1000_html_table": lambda: parse_cm1000_html_table(""),
    "cm1000_javascript": lambda: parse_cm1000_javascript(""),
    "cm3000_javascript": lambda: parse_cm3000_javascript(""),
    "cm3500_html": lambda: parse_cm3500_html(""),
    "f3896lg_rest_json": lambda: parse_f3896lg_rest_json({}),
    "fritzbox_data_lua": lambda: parse_fritzbox_data_lua({}),
    "generic_no_docsis": parse_generic_no_docsis,
    "hitron_coda4680_json": lambda: parse_hitron_coda4680_json({}),
    "hitron_coda56_json": lambda: parse_hitron_coda56_json({}),
    "sagemcom_xmo_json": lambda: parse_sagemcom_xmo_json({}),
    "sb6141_transposed_html": lambda: parse_sb6141_transposed_html(""),
    "sb6183_html": lambda: parse_sb6183_html(""),
    "sb6190_html": lambda: parse_sb6190_html(""),
    "sercom_dm1000_json": lambda: parse_sercom_dm1000_json({}),
    "surfboard_hnap": lambda: parse_surfboard_hnap("", ""),
    "ultrahub7_json": lambda: parse_ultrahub7_json({}),
    "vodafone_station_cga_json": lambda: parse_vodafone_station_cga_json({}),
    "vodafone_station_tg_embedded_json": lambda: parse_vodafone_station_tg_embedded_json(""),
}


NULL_PROFILES = {
    "arris_html": lambda: parse_arris_html(None),
    "cgm4981_columnar_html": lambda: parse_cgm4981_columnar_html(None),
    "ch7465_xml": lambda: parse_ch7465_xml(None, None),
    "cm1000_html_table": lambda: parse_cm1000_html_table(None),
    "cm1000_javascript": lambda: parse_cm1000_javascript(None),
    "cm3000_javascript": lambda: parse_cm3000_javascript(None),
    "cm3500_html": lambda: parse_cm3500_html(None),
    "f3896lg_rest_json": lambda: parse_f3896lg_rest_json(None),
    "fritzbox_data_lua": lambda: parse_fritzbox_data_lua(None),
    "hitron_coda4680_json": lambda: parse_hitron_coda4680_json(None),
    "hitron_coda56_json": lambda: parse_hitron_coda56_json(None),
    "sagemcom_xmo_json": lambda: parse_sagemcom_xmo_json(None),
    "sb6141_transposed_html": lambda: parse_sb6141_transposed_html(None),
    "sb6183_html": lambda: parse_sb6183_html(None),
    "sb6190_html": lambda: parse_sb6190_html(None),
    "sercom_dm1000_json": lambda: parse_sercom_dm1000_json(None),
    "surfboard_hnap": lambda: parse_surfboard_hnap(None, None),
    "tc4400_html": lambda: parse_tc4400_html(None, None),
    "ultrahub7_json": lambda: parse_ultrahub7_json(None),
    "vodafone_station_cga_json": lambda: parse_vodafone_station_cga_json(None),
    "vodafone_station_tg_embedded_json": lambda: parse_vodafone_station_tg_embedded_json(None),
}


def _assert_payload_safe_result(result):
    assert isinstance(result, ParseResult)
    for issue in result.diagnostics:
        assert issue.family and issue.profile and issue.code
        # The malformed payloads carry the value "bad"; a diagnostic must never echo payload content.
        assert "bad" not in repr(issue)


@pytest.mark.parametrize("profile", sorted(EMPTY_OR_MISSING_PROFILES))
def test_each_profile_handles_empty_or_missing_payload(profile):
    _assert_payload_safe_result(EMPTY_OR_MISSING_PROFILES[profile]())


@pytest.mark.parametrize("profile", sorted(NULL_PROFILES))
def test_each_payload_profile_handles_null_payload(profile):
    _assert_payload_safe_result(NULL_PROFILES[profile]())


MALFORMED_PROFILES = {
    "arris_html": lambda: parse_arris_html("<table><tr><td>bad</td></tr></table>"),
    "cgm4981_columnar_html": lambda: parse_cgm4981_columnar_html(">Downstream<<tr><th>Channel ID</th><td><div class=\"netWidth\">bad</div></td></tr>"),
    "ch7465_xml": lambda: parse_ch7465_xml("<root>", "<root/>"),
    "cm1000_html_table": lambda: parse_cm1000_html_table("<table id=dsTable><tr><td>bad</td></tr></table>"),
    "cm1000_javascript": lambda: parse_cm1000_javascript("function InitDsTableTagValue(){var tagValueList='1|short';}"),
    "cm3000_javascript": lambda: parse_cm3000_javascript("function InitDsTableTagValue(){var tagValueList='1|1|Locked|QAM|bad|bad|bad|bad|bad|';}"),
    "cm3500_html": lambda: parse_cm3500_html("<h4>Downstream QAM</h4><table><tr><td>bad</td></tr></table>"),
    "f3896lg_rest_json": lambda: parse_f3896lg_rest_json({"downstream": [], "upstream": [{"lockStatus": True, "channelType": "ofdma", "power": "bad"}]}),
    "fritzbox_data_lua": lambda: parse_fritzbox_data_lua({"channelUs": {"docsis31": [{"powerLevel": None}]}}),
    "sagemcom_xmo_json": lambda: parse_sagemcom_xmo_json({"downstream": [], "upstream": [{"LockStatus": True, "Modulation": None}]}),
    "sb6141_transposed_html": lambda: parse_sb6141_transposed_html(SB6141_SUCCESS.replace("<td>7</td>", "<td>bad</td>", 1)),
    "sb6183_html": lambda: parse_sb6183_html("<table><tr><th>Downstream Bonded</th></tr><tr><td>bad</td></tr></table>"),
    "sb6190_html": lambda: parse_sb6190_html("<table><tr><th>Downstream Bonded</th></tr><tr><td>bad</td></tr></table>"),
    "sercom_dm1000_json": lambda: parse_sercom_dm1000_json({"downstream": [{"qamD": "256QAM"}]}),
    "vodafone_station_cga_json": lambda: parse_vodafone_station_cga_json({"downstream": [None]}),
    "vodafone_station_tg_embedded_json": lambda: parse_vodafone_station_tg_embedded_json("json_dsData=[{bad}];"),
}


@pytest.mark.parametrize("profile", sorted(MALFORMED_PROFILES))
def test_each_profile_handles_empty_missing_or_malformed_input_without_payload_diagnostics(profile):
    _assert_payload_safe_result(MALFORMED_PROFILES[profile]())


def test_locked_active_and_docsis31_status_rules_are_profile_specific():
    unlocked = ARRIS_SUCCESS.replace("<td>Locked</td>", "<td>Not Locked</td>")
    assert parse_arris_html(unlocked).value["channelDs"]["docsis30"] == []

    inactive = parse_hitron_coda56_json({
        "downstream_ofdm": [{"plclock": "NO"}],
        "upstream_ofdma": [{"state": "DISABLED"}],
    }).value
    assert inactive["channelDs"]["docsis31"] == []
    assert inactive["channelUs"]["docsis31"] == []

    success = parse_arris_html(ARRIS_SUCCESS).value
    assert success["channelDs"]["docsis31"][0]["type"] == "OFDM"
    assert success["channelUs"]["docsis31"][0]["type"] == "OFDMA"


@pytest.mark.parametrize("parse", [
    lambda: parse_hitron_coda56_json({"upstream_ofdma": [{"state": "OPERATE"}]}),
    lambda: parse_hitron_coda4680_json({"upstream_ofdma": {"OFDMAs_List": [{"state": "OPERATE"}]}}),
])
def test_hitron_ofdma_row_dropped_as_invalid_reports_only_the_invalid_row(parse):
    assert [issue.code for issue in parse().diagnostics] == ["invalid_row"]


def _lanes(value: dict) -> list[dict]:
    if "downstream" in value:
        return value["downstream"] + value["upstream"]
    return [channel for side in ("channelDs", "channelUs") for lane in value[side].values() for channel in lane]


_ABSENT = object()


def _present(**fields):
    return {key: value for key, value in fields.items() if value is not _ABSENT}


def _rows(reading, ids, frequencies):
    return list(zip(ids, frequencies or (reading,) * len(ids)))


def _cga(reading, ids=("7",), frequencies=None):
    lanes = {
        "downstream": lambda cid, freq: _present(channelid=cid, CentralFrequency=freq, power=reading, SNR=reading),
        "ofdm_downstream": lambda cid, freq: _present(
            channelid_ofdm=cid, CentralFrequency_ofdm=freq, power_ofdm=reading, SNR_ofdm=reading,
        ),
        "upstream": lambda cid, freq: _present(channelidup=cid, CentralFrequency=freq, power=reading),
        "ofdma_upstream": lambda cid, freq: _present(channelidup=cid, CentralFrequency=freq, power=reading),
    }
    rows = _rows(reading, ids, frequencies)
    return parse_vodafone_station_cga_json({lane: [row(*r) for r in rows] for lane, row in lanes.items()})


def _tg(reading, ids=(7,), frequencies=None):
    rows = json.dumps([
        _present(ChannelID=cid, Frequency=freq, PowerLevel=reading, SNRLevel=reading)
        for cid, freq in _rows(reading, ids, frequencies)
    ])
    return parse_vodafone_station_tg_embedded_json(f"<script>json_dsData={rows};json_usData={rows};</script>")


def _ultrahub7(reading, ids=("7",), frequencies=None):
    rows = [
        _present(ChannelID=cid, Frequency=freq, PowerLevel=reading, SNRLevel=reading)
        for cid, freq in _rows(reading, ids, frequencies)
    ]
    return parse_ultrahub7_json({"downstream": rows, "upstream": rows})


# Each profile keeps its established form of a missing frequency so channel history continues.
_VODAFONE_READINGS = (
    (0, "0.0", 0), ("-0.0 dBmV", "-0.0", "-0.0 dBmV"),
    (_ABSENT, "None", _ABSENT), (None, "None", None), ("", "None", ""),
    ("N/A", "None", "N/A"), (False, "None", False),
    # A non-finite frequency drops the row (see below), so this reading goes with a missing frequency.
    ("NaN", "None", _ABSENT),
)


@pytest.mark.parametrize(("parse", "missing_frequency", "lanes", "reading", "power", "frequency"), [
    *((_cga, "", 4, *row) for row in _VODAFONE_READINGS),
    *((parse, missing_frequency, lanes, *row)
      for parse, missing_frequency, lanes in ((_ultrahub7, "0 MHz", 2), (_tg, "", 2))
      for row in (_VODAFONE_READINGS[0], _VODAFONE_READINGS[1], _VODAFONE_READINGS[2],
                  _VODAFONE_READINGS[5], _VODAFONE_READINGS[7])),
    (_tg, "", 2, *_VODAFONE_READINGS[6]),
])
def test_vodafone_keeps_zero_power_and_reports_unreadable_readings_as_none(
    parse, missing_frequency, lanes, reading, power, frequency,
):
    channels = _lanes(parse(reading, frequencies=(frequency,)).value)
    assert [
        (channel["frequency"], repr(channel["powerLevel"]), channel.get("mer"), channel.get("mse"))
        for channel in channels
    ] == [(missing_frequency, power, None, None)] * lanes


@pytest.mark.parametrize(("parse", "ids", "frequencies", "kept", "lanes"), [
    (_cga, (7, 193.0), None, [7, 193], 4),
    (_cga, (None, "7"), None, [0, 7], 4),
    *[(_cga, (bad, "7"), None, [7], 4) for bad in (True, [7], "Infinity")],
    (_ultrahub7, (float("inf"), "7"), None, ["7"], 2),
    (_tg, ("Infinity", 7), None, [7], 2),
    # A non-empty list or object as frequency is malformed on the CGA variant; elsewhere it reads as missing.
    (_cga, ("7",), ([591],), [], 4), (_cga, ("7",), ({"MHz": 591},), [], 4), (_cga, ("7",), ([],), [7], 4),
    (_tg, (7,), ([591],), [7], 2), (_ultrahub7, ("7",), ([591],), ["7"], 2),
    # A non-finite frequency is invalid, so it cannot shadow a row with the same ID and a missing frequency.
    *[(parse, (cid, cid), ("NaN", _ABSENT), [kept], lanes)
      for parse, cid, kept, lanes in ((_cga, "7", 7, 4), (_tg, 7, 7, 2), (_ultrahub7, "7", "7", 2))],
    (_ultrahub7, ("7", "7"), ("Infinity", _ABSENT), ["7"], 2),
])
def test_vodafone_drops_only_rows_with_invalid_ids_or_malformed_frequency(parse, ids, frequencies, kept, lanes):
    result = parse("1.5", ids, frequencies)
    assert [channel["channelID"] for channel in _lanes(result.value)] == kept * lanes
    assert [issue.code for issue in result.diagnostics] == ["invalid_channel"] * (len(ids) - len(kept)) * lanes


@pytest.mark.parametrize(("chid", "freq", "power", "mer", "expected"), [
    ("7", "602000000", None, None, [(None, None)] * 2),
    ("7", "591 MHz", "N/A", None, [(None, None)] * 2),
    ("7", "591 MHz", "1.5", "N/A", [(1.5, None)] * 2),
    ("7", None, None, None, []),
    ("7", "Unlocked", "N/A", None, []),
    ("7", "591MHz", None, None, [(None, None)] * 2),
    ("7", "+591 MHz", None, None, [(None, None)] * 2),
    ("7", "591 MHz Unlocked", "N/A", None, []),
    ("7", "1" + "0" * 400 + " MHz", None, None, []),
    pytest.param("7", "9" * 1_000_001 + " MHz", None, None, [], id="frequency-beyond-decimal-range"),
    pytest.param("7", "9" * 1_000_001 + " MHz", "1.5", None, [(1.5, None)] * 2, id="same-frequency-with-power"),
    ("0", "591 MHz", "N/A", None, []),
])
def test_ch7465_unreadable_readings_are_none_and_only_plausible_rows_are_kept(chid, freq, power, mer, expected):
    def row(id_tag, power_tag):
        fields = ((id_tag, chid), ("freq", freq), (power_tag, power), ("RxMER", mer))
        return "".join(f"<{tag}>{text}</{tag}>" for tag, text in fields if text is not None)

    result = parse_ch7465_xml(
        f"<root><downstream>{row('chid', 'pow')}</downstream></root>",
        f"<root><upstream>{row('usid', 'power')}</upstream></root>",
    )
    channels = result.value["downstream"] + result.value["upstream"]
    assert [(channel["powerLevel"], channel.get("mer")) for channel in channels] == expected
    assert [issue.code for issue in result.diagnostics] == ([] if expected else ["invalid_channel"] * 2)


def test_result_and_diagnostics_are_immutable_contract_objects():
    result = parse_ch7465_xml("<root>", "<root/>")
    with pytest.raises(AttributeError):
        result.value = {}
    with pytest.raises(AttributeError):
        result.diagnostics[0].code = "changed"


_HITRON_DS = {"channelId": "1", "frequency": "591000000", "signalStrength": "3.2", "snr": "40.1",
              "modulation": "2", "correcteds": "0", "uncorrect": "0"}


@pytest.mark.parametrize("parse,payload", [
    (parse_hitron_coda56_json, {"downstream": [{**_HITRON_DS, "snr": "NaN"}]}),
    (parse_hitron_coda56_json, {"downstream": [{**_HITRON_DS, "signalStrength": "inf"}]}),
    (parse_hitron_coda56_json, {"upstream_ofdma": ["not-a-row"]}),
    (parse_hitron_coda4680_json, {"upstream_ofdma": {"OFDMAs_List": [None]}}),
])
def test_hitron_non_finite_values_and_non_dict_rows_are_invalid_rows(parse, payload):
    result = parse(payload)
    assert _lanes(result.value) == []
    assert [issue.code for issue in result.diagnostics] == ["invalid_row"]


@pytest.mark.parametrize("payload", [
    {"downstream": [None]},
    {"downstream_ofdm": ["row"]},
    {"upstream": [7]},
    {"downstream": [{"qamD": "256QAM", "SNRD": "nan", "PowerD": "1", "DCIDD": "1",
                     "correctedsD": "0", "uncorrectedsD": "0"}]},
])
def test_sercom_non_finite_values_and_non_dict_rows_are_invalid_rows(payload):
    result = parse_sercom_dm1000_json(payload)
    assert _lanes(result.value) == []
    assert [issue.code for issue in result.diagnostics] == ["invalid_row"]


def test_sercom_ofdma_pivot_ignores_non_dict_rows():
    assert parse_sercom_dm1000_json({"upstream_ofdma": [None, "row"]}).diagnostics == ()


def test_surfboard_non_finite_readings_are_invalid_channels():
    result = parse_surfboard_hnap(
        "1^Locked^QAM256^1^591000000^NaN^40.1^0^0",
        "1^Locked^SC-QAM^1^5120000^36000000^inf",
    )
    assert _lanes(result.value) == []
    assert [issue.code for issue in result.diagnostics] == ["invalid_channel"] * 2


def test_surfboard_non_string_payload_yields_no_channels():
    result = parse_surfboard_hnap({"bad": 1}, ["bad"])
    assert _lanes(result.value) == [] and result.diagnostics == ()
