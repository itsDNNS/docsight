"""FritzBox driver — wraps the existing fritzbox module."""

from __future__ import annotations

import logging

import requests

from .base import ModemDriver
from .format_compat import unwrap
from .formats.fritzbox import parse_fritzbox_data_lua
from ..types import DocsisData, DeviceInfo, ConnectionInfo
from .. import fritzbox as fb

log = logging.getLogger("docsis.driver.fritzbox")


class FritzBoxDriver(ModemDriver):
    """Driver for AVM FritzBox cable modems.

    Reuses an active SID across polling cycles and only re-authenticates
    once the FritzBox reports it as expired.
    """

    FORMAT_FAMILIES = ("fritzbox_data_lua",)

    def __init__(self, url: str, user: str, password: str):
        super().__init__(url, user, password)
        self._sid: str | None = None

    def login(self) -> None:
        if self._sid and fb.is_session_valid(self._url, self._sid):
            return
        self._sid = fb.login(self._url, self._user, self._password)

    def get_docsis_data(self) -> DocsisData:
        try:
            raw = fb.get_docsis_data(self._url, self._sid)
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code not in (401, 403):
                raise
            self._sid = None
            self._sid = fb.login(self._url, self._user, self._password)
            raw = fb.get_docsis_data(self._url, self._sid)
        return unwrap(parse_fritzbox_data_lua(raw), log)

    def get_device_info(self) -> DeviceInfo:
        info = fb.get_device_info(self._url, self._sid)
        info.setdefault("manufacturer", "AVM")
        return info

    def get_connection_info(self) -> ConnectionInfo:
        return fb.get_connection_info(self._url, self._sid)
