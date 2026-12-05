"""Explicit JavaScript tag-list profiles for Netgear modem payloads."""

from __future__ import annotations

import re
from types import MappingProxyType
from typing import Literal

from ...types import DocsisDataFritz, RawChannel
from .contract import ParseDiagnostic, ParseResult, diagnostic, docsis_result, docsis_split, number_reader
from .primitives import (
    ANNEX_B_DOWNSTREAM_SYMBOL_RATES,
    hz_to_mhz,
    normalize_modulation,
    parse_first_number,
)


_FUNCTION_START = re.compile(r"function\s+(?P<name>\w+)\s*\(\)\s*\{")
_CM1000_ASSIGNMENT = re.compile(r"\bvar\s+tagValueList\s*=\s*(?P<value>.*?);", re.DOTALL)
_STRING_LITERAL = re.compile(
    r"'(?P<single>(?:\\.|[^'\\])*)'|\"(?P<double>(?:\\.|[^\"\\])*)\"",
    re.DOTALL,
)
_JS_ESCAPE = re.compile(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", re.DOTALL)
_JS_SIMPLE_ESCAPES = MappingProxyType({"n": "\n", "r": "\r", "t": "\t"})
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_CM1000_FIELDS = 7
_CM3000_FIELDS = MappingProxyType({
    "InitDsTableTagValue": 9,
    "InitUsTableTagValue": 7,
    "InitDsOfdmTableTagValue": 11,
    "InitUsOfdmaTableTagValue": 6,
})


def extract_function_body(source: str, function_name: str) -> str | None:
    """Extract one named function body with balanced braces."""
    for match in _FUNCTION_START.finditer(source or ""):
        if match.group("name") != function_name:
            continue
        start = match.end()
        depth = 1
        index = start
        while index < len(source) and depth:
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
            index += 1
        return source[start:index - 1] if depth == 0 else None
    return None


def strip_javascript_comments(source: str) -> str:
    """Remove comments while preserving quoted content for the CM1000 grammar."""
    result: list[str] = []
    index = 0
    quote: str | None = None
    while index < len(source):
        char = source[index]
        if quote is not None:
            result.append(char)
            if char == "\\" and index + 1 < len(source):
                index += 1
                result.append(source[index])
            elif char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            result.append(char)
            index += 1
            continue
        if source.startswith("//", index):
            newline = source.find("\n", index + 2)
            if newline == -1:
                break
            result.append("\n")
            index = newline + 1
            continue
        if source.startswith("/*", index):
            end = source.find("*/", index + 2)
            if end == -1:
                break
            result.append(" ")
            index = end + 2
            continue
        result.append(char)
        index += 1
    return "".join(result)


def split_cm1000_rows(raw: str) -> list[list[str]] | None:
    parts = raw.split("|")
    if not parts[0].strip().isdecimal():
        return None
    row_count = int(parts[0].strip())
    values = parts[1:]
    if values and not values[-1]:
        values.pop()
    if len(values) != row_count * _CM1000_FIELDS:
        return None
    return [values[index:index + _CM1000_FIELDS] for index in range(0, len(values), _CM1000_FIELDS)]


def extract_cm1000_tag_value_list(html: str, function_name: str) -> ParseResult[str | None]:
    body = extract_function_body(html, function_name)
    if body is None:
        return ParseResult(None)
    assignment = _CM1000_ASSIGNMENT.search(strip_javascript_comments(body))
    if assignment is None:
        return ParseResult(None)
    payload = "".join(
        value.replace(r"\'", "'").replace(r'\"', '"').replace(r"\\", "\\")
        for value in _string_literals(assignment.group("value"))
    )
    if not payload:
        return ParseResult(None)
    if split_cm1000_rows(payload) is None:
        return ParseResult(None, (diagnostic(
            "cm1000_javascript", "invalid_framing", family="javascript", field=function_name,
        ),))
    return ParseResult(payload)


def _parse_cm1000_tag_values(
    raw: str,
    direction: Literal["downstream", "upstream"],
) -> ParseResult[list[RawChannel]]:
    rows = split_cm1000_rows(raw)
    if rows is None:
        return ParseResult([], (diagnostic(
            "cm1000_javascript", "invalid_framing", family="javascript",
            direction=direction,
        ),))
    result: list[RawChannel] = []
    diagnostics: list[ParseDiagnostic] = []
    for index, row in enumerate(rows):
        if row[1].strip().lower() != "locked":
            continue
        channel_id = parse_first_number(row[3])
        if channel_id is None:
            diagnostics.append(diagnostic(
                "cm1000_javascript", "invalid_channel", family="javascript", direction=direction, index=index,
            ))
            continue
        modulation = normalize_modulation(row[2])
        if direction == "downstream":
            snr = parse_first_number(row[6])
            channel: RawChannel = {
                "channelID": int(channel_id), "frequency": hz_to_mhz(row[4]),
                "powerLevel": parse_first_number(row[5]), "mer": snr,
                "mse": -snr if snr is not None else None, "modulation": modulation,
                "corrErrors": None, "nonCorrErrors": None,
            }
            symbol_rate = ANNEX_B_DOWNSTREAM_SYMBOL_RATES.get(modulation)
        else:
            channel = {
                "channelID": int(channel_id), "frequency": hz_to_mhz(row[5]),
                "powerLevel": parse_first_number(row[6]), "modulation": modulation,
                "multiplex": modulation,
            }
            number = parse_first_number(row[4])
            symbol_rate = int(number) if number is not None else None
        if symbol_rate is not None:
            channel["symbolRate"] = symbol_rate
        result.append(channel)
    return ParseResult(result, tuple(diagnostics))


def parse_cm1000_downstream_tag_values(raw: str) -> ParseResult[list[RawChannel]]:
    return _parse_cm1000_tag_values(raw, "downstream")


def parse_cm1000_upstream_tag_values(raw: str) -> ParseResult[list[RawChannel]]:
    return _parse_cm1000_tag_values(raw, "upstream")


def parse_cm1000_javascript(html: str) -> ParseResult[DocsisDataFritz]:
    downstream_raw = extract_cm1000_tag_value_list(html, "InitDsTableTagValue")
    upstream_raw = extract_cm1000_tag_value_list(html, "InitUsTableTagValue")
    downstream = parse_cm1000_downstream_tag_values(downstream_raw.value) if downstream_raw.value is not None else ParseResult([], downstream_raw.diagnostics)
    upstream = parse_cm1000_upstream_tag_values(upstream_raw.value) if upstream_raw.value is not None else ParseResult([], upstream_raw.diagnostics)
    return ParseResult(
        docsis_split(downstream.value, [], upstream.value, []),
        downstream.diagnostics + upstream.diagnostics,
    )


def _string_literals(expression: str) -> list[str]:
    """Raw contents of the quoted string literals in ``expression``, in source order."""
    return [
        match.group("single") if match.group("single") is not None else match.group("double")
        for match in _STRING_LITERAL.finditer(expression)
    ]


def _js_unescape_char(match: re.Match[str]) -> str:
    escape = match.group(1)
    if escape[0] in "xu" and len(escape) > 1:
        return chr(int(escape[1:], 16))
    return _JS_SIMPLE_ESCAPES.get(escape, escape)


def _js_unescape(value: str) -> str:
    """Decode JavaScript string escapes without re-encoding non-ASCII text."""
    return _JS_ESCAPE.sub(_js_unescape_char, value)


def extract_cm3000_tag_value_list(html: str, function_name: str) -> str | None:
    body = extract_function_body(html, function_name)
    if not body:
        return None
    body = _BLOCK_COMMENT.sub("", body)
    assignment_index = body.find("var tagValueList")
    if assignment_index == -1:
        return None
    parts = body[assignment_index:].split("=", 1)
    if len(parts) != 2:
        return None
    expression = parts[1]
    return_index = expression.find("return tagValueList.split")
    if return_index != -1:
        expression = expression[:return_index]
    expression = expression.strip().rstrip(";").strip()
    literals = _string_literals(expression)
    if not literals:
        return None
    return "".join(_js_unescape(value) for value in literals)


def split_cm3000_channels(raw: str, fields_per_channel: int) -> list[list[str]]:
    values = raw.split("|")[1:]
    # A trailing delimiter leaves one empty token; an empty last field without one fills the row.
    if values and values[-1] == "" and len(values) % fields_per_channel:
        values = values[:-1]
    return [
        values[index:index + fields_per_channel]
        for index in range(0, len(values), fields_per_channel)
        if len(values[index:index + fields_per_channel]) == fields_per_channel
    ]


def _parse_cm3000_lane(html: str, function_name: str) -> ParseResult[list[RawChannel]]:
    raw = extract_cm3000_tag_value_list(html, function_name)
    if not raw:
        return ParseResult([])
    result: list[RawChannel] = []
    diagnostics: list[ParseDiagnostic] = []
    direction = "downstream" if function_name.startswith("InitDs") else "upstream"
    for index, channel in enumerate(split_cm3000_channels(raw, _CM3000_FIELDS[function_name])):
        if channel[1] != "Locked":
            continue
        num = number_reader(diagnostics, "cm3000_javascript", family="javascript", direction=direction, index=index)
        try:
            if function_name == "InitDsTableTagValue":
                channel_id = int(channel[3])
                mer = num(channel[6], "snr")
                result.append({
                    "channelID": channel_id, "frequency": hz_to_mhz(channel[4]),
                    "powerLevel": num(channel[5], "power"), "mer": mer,
                    "mse": None if mer is None else -mer, "modulation": channel[2].strip(),
                    "corrErrors": num(channel[7], "corrected", int), "nonCorrErrors": num(channel[8], "uncorrected", int),
                })
            elif function_name == "InitUsTableTagValue":
                result.append({
                    "channelID": int(channel[3]), "frequency": hz_to_mhz(channel[5]),
                    "powerLevel": num(channel[6], "power"), "modulation": channel[2].strip(),
                    "multiplex": channel[2].upper() if channel[2] else "",
                })
            elif function_name == "InitDsOfdmTableTagValue":
                # number|lock|profiles|channel ID|frequency|power|SNR/MER|
                # active subcarriers|unerrored|correctable|uncorrectable
                result.append({
                    "channelID": int(channel[3]), "type": "OFDM",
                    "frequency": hz_to_mhz(channel[4]), "powerLevel": num(channel[5], "power"),
                    "mer": num(channel[6], "snr"), "mse": None,
                    "corrErrors": num(channel[9], "corrected", int), "nonCorrErrors": num(channel[10], "uncorrected", int),
                })
            else:
                result.append({
                    "channelID": int(channel[3]), "type": "OFDMA",
                    "frequency": hz_to_mhz(channel[4]), "powerLevel": num(channel[5], "power"),
                    "modulation": "OFDMA", "multiplex": "",
                })
        except (ValueError, IndexError):
            diagnostics.append(diagnostic(
                "cm3000_javascript", "invalid_channel", family="javascript",
                direction=direction, index=index,
            ))
    return ParseResult(result, tuple(diagnostics))


def parse_cm3000_ds_qam(html: str) -> ParseResult[list[RawChannel]]:
    return _parse_cm3000_lane(html, "InitDsTableTagValue")


def parse_cm3000_us_atdma(html: str) -> ParseResult[list[RawChannel]]:
    return _parse_cm3000_lane(html, "InitUsTableTagValue")


def parse_cm3000_ds_ofdm(html: str) -> ParseResult[list[RawChannel]]:
    return _parse_cm3000_lane(html, "InitDsOfdmTableTagValue")


def parse_cm3000_us_ofdma(html: str) -> ParseResult[list[RawChannel]]:
    return _parse_cm3000_lane(html, "InitUsOfdmaTableTagValue")


def parse_cm3000_javascript(html: str) -> ParseResult[DocsisDataFritz]:
    return docsis_result(
        parse_cm3000_ds_qam(html), parse_cm3000_ds_ofdm(html),
        parse_cm3000_us_atdma(html), parse_cm3000_us_ofdma(html),
    )
