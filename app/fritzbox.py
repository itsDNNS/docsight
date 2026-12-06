"""FritzBox authentication and DOCSIS data retrieval."""

from __future__ import annotations

import hashlib
import logging
import xml.etree.ElementTree as ET

import requests

from .types import ConnectionInfo, DeviceInfo, DocsisData

log = logging.getLogger("docsis.fritzbox")
_TR064_NS = {"tr64": "urn:dslforum-org:device-1-0"}
_MAX_PBKDF2_ITERATIONS = 1_000_000
_INVALID_SID = "0000000000000000"
# FRITZ!OS expires idle sessions after 20 minutes; probing an expired SID logs
# event 503 and terminates every session for the client IP, so re-login before that.
SID_MAX_IDLE_SECONDS = 1080


def is_session_valid(url: str, sid: str | None) -> bool:
    """Return True if the FritzBox still accepts ``sid`` (also extends its idle timeout)."""
    if not sid or sid == _INVALID_SID:
        return False
    try:
        r = requests.get(
            f"{url}/login_sid.lua",
            params={"version": 2, "sid": sid},
            timeout=10,
        )
        r.raise_for_status()
        sid_el = ET.fromstring(r.text).find("SID")
    except (requests.RequestException, ET.ParseError):
        return False
    return sid_el is not None and sid_el.text == sid


def _get_data_page(url: str, sid: str, page: str) -> dict[str, object]:
    """Fetch a FritzBox data.lua page and return its data payload."""
    r = requests.post(
        f"{url}/data.lua",
        data={
            "xhr": 1,
            "sid": sid,
            "lang": "de",
            "page": page,
            "xhrId": "all",
            "no_sidrenew": "",
        },
        timeout=10,
    )
    r.raise_for_status()
    return r.json().get("data", {})


def _parse_fritzos_device_info(data: dict[str, object]) -> DeviceInfo:
    """Extract model/version/uptime from a FritzBox fritzos object."""
    fritzos = data.get("fritzos", {})
    if not fritzos:
        return {}

    result = {
        "model": fritzos.get("Productname", "FRITZ!Box"),
        "sw_version": fritzos.get("nspver", ""),
    }
    uptime = fritzos.get("Uptime")
    if uptime is not None:
        try:
            result["uptime_seconds"] = int(uptime)
        except (ValueError, TypeError):
            pass
    return result


def login(url: str, user: str, password: str) -> str:
    """Authenticate to FritzBox and return session ID."""
    r = requests.get(
        f"{url}/login_sid.lua",
        params={"version": 2, "username": user},
        timeout=10,
    )
    r.raise_for_status()
    challenge_el = ET.fromstring(r.text).find("Challenge")
    if challenge_el is None or not challenge_el.text:
        raise RuntimeError("FritzBox login response has no challenge")
    challenge = challenge_el.text

    if challenge.startswith("2$"):
        # PBKDF2 (modern FritzOS)
        parts = challenge.split("$")
        if len(parts) < 5:
            raise RuntimeError("Malformed FritzBox PBKDF2 challenge")
        try:
            iter1, salt1 = int(parts[1]), bytes.fromhex(parts[2])
            iter2, salt2 = int(parts[3]), bytes.fromhex(parts[4])
        except ValueError as exc:
            raise RuntimeError("Malformed FritzBox PBKDF2 challenge") from exc
        if not (0 < iter1 <= _MAX_PBKDF2_ITERATIONS and 0 < iter2 <= _MAX_PBKDF2_ITERATIONS):
            raise RuntimeError("FritzBox PBKDF2 iteration count out of range")
        hash1 = hashlib.pbkdf2_hmac("sha256", password.encode(), salt1, iter1)
        hash2 = hashlib.pbkdf2_hmac("sha256", hash1, salt2, iter2)
        response = f"{parts[4]}${hash2.hex()}"
    else:
        # MD5 (legacy fallback)
        md5_input = f"{challenge}-{password}".encode("utf-16-le")
        md5_hash = hashlib.md5(md5_input).hexdigest()
        response = f"{challenge}-{md5_hash}"

    r2 = requests.get(
        f"{url}/login_sid.lua",
        params={"version": 2, "username": user, "response": response},
        timeout=10,
    )
    r2.raise_for_status()
    sid_el = ET.fromstring(r2.text).find("SID")
    sid = sid_el.text if sid_el is not None else None

    if not sid or sid == _INVALID_SID:
        raise RuntimeError("FritzBox authentication failed")

    log.info("Auth OK")
    return sid


def get_docsis_data(url: str, sid: str) -> DocsisData:
    """Query DOCSIS channel data from FritzBox."""
    return _get_data_page(url, sid, "docInfo")


def get_device_info(url: str, sid: str) -> DeviceInfo:
    """Try to get FritzBox model info."""
    for page in ("home", "boxinfo", "overview"):
        try:
            result = _parse_fritzos_device_info(_get_data_page(url, sid, page))
            if result:
                return result
        except Exception as e:
            log.debug("FritzBox %s device info unavailable: %s", page, e)

    try:
        r = requests.get(f"{url}/tr064/tr64desc.xml", timeout=10)
        r.raise_for_status()
        root = ET.fromstring(r.text)
        model = (
            root.findtext(".//tr64:modelName", namespaces=_TR064_NS)
            or root.findtext(".//tr64:modelDescription", namespaces=_TR064_NS)
            or root.findtext(".//tr64:friendlyName", namespaces=_TR064_NS)
            or "FRITZ!Box"
        )
        sw_version = root.findtext(".//tr64:systemVersion/tr64:Display", namespaces=_TR064_NS) or ""
        return {"model": model, "sw_version": sw_version}
    except Exception as e:
        log.debug("FritzBox TR-064 device info fallback unavailable: %s", e)
        return {"model": "FRITZ!Box", "sw_version": ""}


def get_connection_info(url: str, sid: str) -> ConnectionInfo:
    """Get internet connection info (speeds, type) from netMoni page."""
    try:
        data = _get_data_page(url, sid, "netMoni")
        conns = data.get("connections", [])
        if not conns:
            return {}
        conn = conns[0]
        return {
            "max_downstream_kbps": conn.get("downstream", 0),
            "max_upstream_kbps": conn.get("upstream", 0),
            "connection_type": conn.get("medium", ""),
        }
    except Exception as e:
        log.warning("Failed to get connection info: %s", e)
        return {}
