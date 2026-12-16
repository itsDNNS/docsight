"""Tests for Speedtest Tracker client and API endpoint."""

import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import requests
from unittest.mock import patch, MagicMock

from app.modules.speedtest.client import SpeedtestClient
from app.modules.speedtest.collector import SpeedtestCollector
from app.modules.speedtest.storage import SpeedtestStorage
from app.config import ConfigManager, PASSWORD_MASK
from app.i18n import get_translations
from app.runtime import current_runtime
from app.storage import SnapshotStorage
from app.storage.sqlite import write_transaction
from tests.test_smart_capture_api import configured_client

pytestmark = pytest.mark.usefixtures("route_app")


# ── Sample API responses ──

SAMPLE_RESULT = {
    "id": 1,
    "ping": 12.5,
    "download_bits": 1_100_000_000,
    "upload_bits": 55_000_000,
    "download_bits_human": "1.10 Gbps",
    "upload_bits_human": "55.00 Mbps",
    "status": "completed",
    "healthy": True,
    "created_at": "2025-01-15T10:30:00Z",
    "data": {
        "ping": {"jitter": 2.3},
        "packetLoss": 0.5,
        "timestamp": "2025-01-15T10:30:00Z",
    },
}

SAMPLE_RESULT_MINIMAL = {
    "id": 2,
    "ping": 8.0,
    "download_bits": 500_000_000,
    "upload_bits": 25_000_000,
    "download_bits_human": "500.00 Mbps",
    "upload_bits_human": "25.00 Mbps",
    "status": "completed",
    "healthy": None,
    "created_at": "2025-01-14T08:00:00Z",
    "data": {},
}

SAMPLE_API_RESPONSE = {
    "data": [SAMPLE_RESULT, SAMPLE_RESULT_MINIMAL],
}

# Speedtest Tracker lists a test as soon as it starts, without measurements
UNFINISHED_STATUSES = ("waiting", "started", "checking", "running", "benchmarking")
STARTED_RESULT = {"id": 3, "created_at": "2025-01-16T10:30:00Z", "data": {}}
UNPARSABLE_RESULT = {"id": 1000, "data": "unparsable"}


_SYNC_FUNCS = (
    ("full-read", lambda client: client.get_results_with_error(500)[0]),
    ("newer-than", lambda client: client.get_newer_than(0, set())),
)
TRACKER_SETTING_CHANGES = pytest.mark.parametrize("changed", [
    {"speedtest_tracker_url": "http://new:8999"}, {"speedtest_tracker_token": "new-token"}, {"speedtest_tls_insecure": True},
], ids=["url", "token", "tls"])
# Replies that do not list results prove nothing about the Tracker's contents
# A data value that is no list takes the same check as a missing one.
REPLIES_WITHOUT_RESULTS = pytest.mark.parametrize(
    "reply", [{}, {"data": [{"status": "completed"}]}, {"data": [{"id": True}]}],
    ids=["missing", "without-id", "boolean-id"],
)


class _TrackerConfig:
    """Speedtest Tracker settings; `pending` is saved right after a read made outside locked()."""

    def __init__(self):
        self.settings = {"speedtest_tracker_url": "http://stt", "speedtest_tracker_token": "tok", "speedtest_tls_insecure": False}
        self.pending, self.held = {}, False

    @contextmanager
    def locked(self):
        self.held = True
        yield
        self.held = False

    def get(self, key, default=None):
        value = self.settings.get(key, default)
        if not self.held:
            self.settings, self.pending = {**self.settings, **self.pending}, {}
        return value


def _stt_api(stt):
    """Fake results endpoint paging through stt["data"] (newest first) like Speedtest Tracker."""
    def get(url, params, **kwargs):
        size, page = params["page[size]"], params.get("page[number]", 1)
        data = stt.get("data", [])
        body = {"meta": {"last_page": max(1, -(-len(data) // size))}}
        if "data" in stt:
            body["data"] = data[(page - 1) * size:page * size] if isinstance(data, list) else data
        return MagicMock(**{"json.return_value": body})
    return get


# ── Client Tests ──


class TestSpeedtestClient:
    def _make_client(self):
        return SpeedtestClient("http://speedtest.local:8999", "test-token")

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_get_latest_success(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": [SAMPLE_RESULT]}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        client = self._make_client()
        results, error = client.get_latest_with_error(1)

        assert (len(results), error) == (1, None)
        r = results[0]
        assert r["download_mbps"] == 1100.0
        assert r["upload_mbps"] == 55.0
        assert r["ping_ms"] == 12.5
        assert r["jitter_ms"] == 2.3
        assert r["packet_loss_pct"] == 0.5
        assert r["download_human"] == "1.10 Gbps"
        assert r["timestamp"] == "2025-01-15T10:30:00Z"

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_get_latest_empty(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": []}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        client = self._make_client()
        assert client.get_latest_with_error(1) == ([], None)

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_get_results_pagination(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {**SAMPLE_API_RESPONSE, "meta": {"last_page": 1}}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        client = self._make_client()
        results, _ = client.get_results_with_error(per_page=100)

        assert len(results) == 2
        call_kwargs = mock_get.call_args
        params = call_kwargs.kwargs.get("params") or call_kwargs[1].get("params")
        assert params["page[size]"] == 100
        assert params["page[number]"] == 1

    @REPLIES_WITHOUT_RESULTS
    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_full_read_reports_a_reply_without_results(self, mock_get, reply):
        """A full read that would mark the cache as reread must not take such a reply for an empty page."""
        mock_get.side_effect = _stt_api(reply)
        assert self._make_client().get_results_with_error(per_page=500) == ([], "Unexpected error, see the DOCSight log")

    @pytest.mark.parametrize("page", [
        {"data": [SAMPLE_RESULT]}, {"data": [SAMPLE_RESULT], "meta": {"last_page": 1}}, {"data": [], "meta": {"last_page": 2}},
    ], ids=["no-last-page", "last-page", "empty"])
    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_full_read_ending_on_a_page_that_links_to_more_is_incomplete(self, mock_get, page):
        mock_get.return_value.json.return_value = {**page, "links": {"next": "?page[number]=2"}}
        results, error = self._make_client().get_results_with_error(per_page=500)
        assert ([r["id"] for r in results], error) == ([1] if page["data"] else [], "Unexpected error, see the DOCSight log")

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_get_results_connection_error(self, mock_get):
        mock_get.side_effect = Exception("Timeout")

        client = self._make_client()
        assert client.get_results_with_error() == ([], "Unexpected error, see the DOCSight log")

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_parse_minimal_result(self, mock_get):
        """Result with empty data dict should not crash."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": [SAMPLE_RESULT_MINIMAL]}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        client = self._make_client()
        results, _ = client.get_latest_with_error(1)

        assert len(results) == 1
        r = results[0]
        assert r["ping_ms"] == 8.0
        assert r["jitter_ms"] is None
        assert r["packet_loss_pct"] is None

    @pytest.mark.parametrize("status, kept, sync", [
        *(pytest.param(s, False, _SYNC_FUNCS[0][1], id=f"{s}-False-full-read") for s in UNFINISHED_STATUSES),
        pytest.param("completed", True, _SYNC_FUNCS[0][1], id="completed-True-full-read"),
        pytest.param(None, True, _SYNC_FUNCS[0][1], id="None-True-full-read"),
        pytest.param("running", False, _SYNC_FUNCS[1][1], id="running-False-newer-than"),
        pytest.param("completed", True, _SYNC_FUNCS[1][1], id="completed-True-newer-than"),
    ])
    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_sync_skips_unfinished_results(self, mock_get, status, kept, sync):
        item = {**STARTED_RESULT, "status": status}
        if status is None:
            del item["status"]  # older Speedtest Tracker versions send none
        mock_get.side_effect = _stt_api({"data": [item, SAMPLE_RESULT]})

        ids = [r["id"] for r in sync(self._make_client())]
        assert sorted(ids) == ([1, 3] if kept else [1])

    @pytest.mark.parametrize("sync, newest, broken, expected", [
        (_SYNC_FUNCS[0][1], 500, [], list(range(500, 0, -1))),
        (_SYNC_FUNCS[0][1], 501, [UNPARSABLE_RESULT], list(range(501, 1, -1))),
        (_SYNC_FUNCS[1][1], 501, [], list(range(1, 502))),
        (_SYNC_FUNCS[1][1], 501, [UNPARSABLE_RESULT], []),
    ], ids=["full-read-complete", "full-read-parse-error", "newer-than-over-500", "newer-than-parse-error"])
    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_sync_returns_distinct_results_across_pages(self, mock_get, sync, newest, broken, expected):
        """Full reads keep their cap and partial results on error. Delta reads fetch all pages or nothing."""
        running = {**STARTED_RESULT, "id": newest + 1, "status": "running"}
        items = [running, *({**SAMPLE_RESULT, "id": i} for i in range(newest, 0, -1)), *broken]
        mock_get.side_effect = _stt_api({"data": items})

        assert [r["id"] for r in sync(self._make_client())] == expected
        assert [c.kwargs["params"]["page[size]"] for c in mock_get.call_args_list] == [500, 500]

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_newer_than_deduplicates_overlap_and_stops_at_old_page(self, mock_get):
        """Overlapping ids across a 500-item page boundary are returned once, and a fully old page ends the scan."""
        items = [
            *({**SAMPLE_RESULT, "id": i} for i in range(1506, 1007, -1)),
            {**STARTED_RESULT, "id": 1007, "status": "failed"},
            {**SAMPLE_RESULT, "id": 1007},
            *({**SAMPLE_RESULT, "id": i} for i in range(1006, 0, -1)),
        ]
        mock_get.side_effect = _stt_api({"data": items})
        known = {1008}

        results = self._make_client().get_newer_than(1005, known)
        assert [r["id"] for r in results] == [1006, 1007, *range(1009, 1507)]
        assert results[1]["download_mbps"] == 1100.0
        assert known == {1008}
        assert mock_get.call_count == 3

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_newer_than_scans_past_a_lower_id(self, mock_get):
        """Tracker sorts by creation time, which can tie, so a lower id can come first."""
        mock_get.side_effect = _stt_api({"data": [{**SAMPLE_RESULT, "id": i} for i in (7, 4, 6)]})

        assert [r["id"] for r in self._make_client().get_newer_than(5, {5})] == [6, 7]

    def test_auth_headers(self):
        client = self._make_client()
        assert client.session.headers["Authorization"] == "Bearer test-token"
        assert client.session.headers["Accept"] == "application/json"

    def test_explicit_null_measurements_stay_unknown(self):
        result = self._make_client()._parse_result({
            "ping": None, "data": {"ping": {"jitter": None}, "packetLoss": None},
        })
        assert result["ping_ms"] is None
        assert result["jitter_ms"] is None
        assert result["packet_loss_pct"] is None

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_insecure_tls_disables_certificate_verification(self, mock_get):
        """Self-hosted HTTPS instances with self-signed certs can opt out of cert verification."""
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": [SAMPLE_RESULT]}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        client = SpeedtestClient("https://speedtest.local:8443", "[REDACTED]", tls_insecure=True)
        results, _ = client.get_latest_with_error(1)

        assert len(results) == 1
        assert mock_get.call_args.kwargs["verify"] is False

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_string_false_keeps_certificate_verification_enabled(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": [SAMPLE_RESULT]}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        client = SpeedtestClient("https://speedtest.local:8443", "[REDACTED]", tls_insecure="false")
        results, _ = client.get_latest_with_error(1)

        assert len(results) == 1
        assert mock_get.call_args.kwargs["verify"] is True

    @TRACKER_SETTING_CHANGES
    def test_from_config_keeps_the_client_until_a_setting_changes(self, changed):
        config = _TrackerConfig()
        client = SpeedtestClient.from_config(config)
        assert SpeedtestClient.from_config(config, client) is client
        config.settings.update(changed)
        assert SpeedtestClient.from_config(config, client) is not client

    def test_from_config_reads_the_settings_of_one_save(self):
        """A save during the reads must not pair the previous URL with the new token."""
        config = _TrackerConfig()
        config.pending = {"speedtest_tracker_url": "http://new", "speedtest_tracker_token": "new-token"}
        assert SpeedtestClient.from_config(config).settings == ["http://stt", "tok", False]

    def test_url_trailing_slash(self):
        client = SpeedtestClient("http://example.com:8999/", "tok")
        assert client.base_url == "http://example.com:8999"

    def test_context_manager_closes_the_session(self):
        with patch("app.modules.speedtest.client.requests.Session.close") as close:
            with SpeedtestClient("http://example.com:8999", "tok") as client:
                assert isinstance(client, SpeedtestClient)
                close.assert_not_called()
            close.assert_called_once_with()

    @pytest.mark.parametrize(("raised", "expected"), [
        (requests.ConnectionError("Connection refused"), "Cannot reach Speedtest Tracker"),
        (requests.Timeout("timed out"), "Speedtest Tracker timeout"),
        (requests.ConnectTimeout("connect timed out"), "Speedtest Tracker timeout"),
        (requests.exceptions.InvalidHeader("Invalid header value b'Bearer leaked-token'"),
         "Unexpected error, see the DOCSight log"),
    ])
    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_get_latest_with_error_reports_fixed_messages(self, mock_get, raised, expected):
        mock_get.side_effect = raised

        client = self._make_client()
        results, error = client.get_latest_with_error(1)
        assert results == []
        assert error == expected

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_get_latest_with_error_http_error(self, mock_get):
        import requests as req
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.raise_for_status.side_effect = req.HTTPError(response=mock_resp)
        mock_get.return_value = mock_resp

        client = self._make_client()
        results, error = client.get_latest_with_error(1)
        assert results == []
        assert "401" in error


# ── Config Tests ──


class TestSpeedtestConfig:
    def test_is_speedtest_configured_false(self, tmp_path):
        mgr = ConfigManager(str(tmp_path / "data"))
        mgr.save({"modem_password": "test", "modem_type": "fritzbox"})
        assert not mgr.is_speedtest_configured()

    def test_is_speedtest_configured_url_only(self, tmp_path):
        mgr = ConfigManager(str(tmp_path / "data"))
        mgr.save({"modem_password": "test", "modem_type": "fritzbox", "speedtest_tracker_url": "http://x"})
        assert not mgr.is_speedtest_configured()

    def test_is_speedtest_configured_true(self, tmp_path):
        mgr = ConfigManager(str(tmp_path / "data"))
        mgr.save({
            "modem_password": "test",
            "modem_type": "fritzbox",
            "speedtest_tracker_url": "http://x",
            "speedtest_tracker_token": "tok",
        })
        assert mgr.is_speedtest_configured()

    def test_token_is_encrypted(self, tmp_path):
        mgr = ConfigManager(str(tmp_path / "data"))
        mgr.save({
            "modem_password": "test",
            "modem_type": "fritzbox",
            "speedtest_tracker_token": "my-secret-token",
        })
        # Raw value in file should not be the plaintext
        import json
        with open(mgr.config_path) as f:
            raw = json.load(f)
        assert raw["speedtest_tracker_token"] != "my-secret-token"
        # But get() returns decrypted
        assert mgr.get("speedtest_tracker_token") == "my-secret-token"

    def test_speedtest_tls_insecure_is_boolean_config(self, tmp_path):
        mgr = ConfigManager(str(tmp_path / "data"))
        mgr.save({"speedtest_tls_insecure": "true"})
        assert mgr.get("speedtest_tls_insecure") is True


# ── API Tests ──



STT_CONFIG = {"speedtest_tracker_url": "http://speedtest.local:8999", "speedtest_tracker_token": "test-token"}


@pytest.fixture
def speedtest_client(tmp_path):
    with configured_client(tmp_path / "data", **STT_CONFIG) as client:
        yield client


@pytest.fixture(params=["route", "collector"])
def stt_sync(request, tmp_path):
    """One of the two sync callers over a cache of 50 results, the fake Tracker data, the cache and on_import."""
    storage = SnapshotStorage(str(tmp_path / "core.db"), max_days=7)
    cache = SpeedtestStorage(storage.db_path)
    cache.save_speedtest_results([
        {"id": i, "timestamp": "2025-01-01T00:00:00Z", "download_mbps": 100.0, "upload_mbps": 10.0,
         "download_human": "", "upload_human": "", "ping_ms": 5.0, "jitter_ms": 1.0, "packet_loss_pct": 0.0}
        for i in range(1, 51)
    ])
    stt = {}
    with patch("app.modules.speedtest.client.requests.Session.get", side_effect=_stt_api(stt)), \
            configured_client(tmp_path / "data", storage, **STT_CONFIG) as client:
        collector = SpeedtestCollector(current_runtime().config_manager, storage, current_runtime())
        collector.on_import = MagicMock()  # Smart Capture
        current_runtime().collectors = [collector]
        page = client.application.test_client  # a new client per request, so requests can overlap
        sync = collector.collect if request.param == "collector" else lambda: page().get("/api/speedtest")
        yield sync, stt, cache, collector.on_import


@pytest.mark.parametrize("stt_sync", ["collector"], indirect=True)
@pytest.mark.parametrize("newer", [[], [{**SAMPLE_RESULT, "id": 52}]], ids=["newest", "out-of-order"])
def test_running_result_is_cached_once_finished(stt_sync, newer):
    """A test still running is neither cached as failed nor taken for a wiped server."""
    sync, stt, cache, _ = stt_sync
    stt["data"] = [*newer, {**STARTED_RESULT, "id": 51, "status": "running"}, {**SAMPLE_RESULT, "id": 50}]
    sync()
    assert cache.get_speedtest_by_id(51) is None
    assert cache.get_speedtest_count() == 50 + len(newer)

    stt["data"][len(newer)] = {**SAMPLE_RESULT, "id": 51}
    sync()
    finished = cache.get_speedtest_by_id(51)
    assert (finished["download_mbps"], finished["ping_ms"]) == (1100.0, 12.5)


@pytest.mark.parametrize("stt_sync", ["collector"], indirect=True)
def test_reply_without_a_result_list_keeps_the_cache(stt_sync):
    """The collector only reacts to the client's error; the kind of reply is the client's concern."""
    sync, _, cache, _ = stt_sync
    sync()
    assert cache.get_speedtest_count() == 50


def _fail_writes(cache, when):
    """Make the writes `when` describes fail, like a full disk."""
    with write_transaction(cache.db_path) as conn:
        conn.execute(f"CREATE TRIGGER fail BEFORE {when} BEGIN SELECT RAISE(ABORT, 'full'); END")


def _reported_ids(on_import):
    return [[r["id"] for r in call.args[0]] for call in on_import.call_args_list]


def _cache_as_running(cache, result_id):
    """Cache a row the way older versions cached a running test: 0 Mbps and no ping."""
    cache.save_speedtest_results([SpeedtestClient("http://stt", "t")._parse_result({**STARTED_RESULT, "id": result_id})])


@pytest.mark.parametrize("empty", [False, True], ids=["filled-cache", "empty-cache"])
def test_a_new_result_is_reported_once(stt_sync, empty):
    """Both sync paths report each new result once, including on the first import."""
    sync, stt, cache, on_import = stt_sync
    if empty:
        cache.clear_cache()
    stt["data"] = [{**SAMPLE_RESULT, "id": 50}]
    sync()
    stt["data"].insert(0, {**SAMPLE_RESULT, "id": 51})
    _fail_writes(cache, "INSERT ON speedtest_results")
    sync()  # the save fails, so the next sync fetches the result again
    with write_transaction(cache.db_path) as conn:
        conn.execute("DROP TRIGGER fail")
    sync()
    sync()
    assert _reported_ids(on_import) == ([[50], [51]] if empty else [[51]])


def test_a_sync_during_a_scheduled_one(stt_sync):
    """While a scheduled sync runs, another one is skipped and the page shows the cache at once.

    So an older Tracker answer is never taken for a reset after the other sync cached a newer result.
    """
    sync, stt, cache, on_import = stt_sync
    stt["data"] = [{**SAMPLE_RESULT, "id": 50}]
    fake, probed, resume = requests.Session.get.side_effect, threading.Event(), threading.Event()

    def first_request_waits(*args, **kwargs):
        reply = fake(*args, **kwargs)
        if not probed.is_set():
            probed.set()
            resume.wait(5)
        return reply

    requests.Session.get.side_effect = first_request_waits
    scheduled = threading.Thread(target=current_runtime().collectors[0].collect)
    scheduled.start()
    probed.wait(5)
    stt["data"].insert(0, {**SAMPLE_RESULT, "id": 51})
    reply = sync()
    resume.set()
    scheduled.join(5)
    assert reply is None or len(reply.get_json()) == 50
    assert cache.get_speedtest_count() == 51
    assert _reported_ids(on_import) == [[51]]


@pytest.mark.parametrize("stt_sync", ["collector"], indirect=True)
@pytest.mark.parametrize("still_running, newer", [(False, 0), (True, 0), (True, 5)],
                         ids=["finished", "still-running", "still-running-below-measured-rows"])
def test_a_row_cached_while_running_is_corrected(stt_sync, still_running, newer):
    """Older versions cached a running test like a failed one, also one that is still running after the update."""
    sync, stt, cache, _ = stt_sync
    if newer:  # only the newer results have measurements
        with write_transaction(cache.db_path) as conn:
            conn.execute("UPDATE speedtest_results SET download_mbps = 0, upload_mbps = 0, ping_ms = NULL")
    _cache_as_running(cache, 51)
    finished = {**SAMPLE_RESULT, "id": 51}
    stt["data"] = [*({**SAMPLE_RESULT, "id": i} for i in range(51 + newer, 51, -1)),
                   {**finished, "status": "running"} if still_running else finished]
    sync()
    stt["data"][-1] = finished
    sync()
    row = cache.get_speedtest_by_id(51)
    assert (row["download_mbps"], row["ping_ms"]) == (1100.0, 12.5)


@pytest.mark.parametrize("stt_sync", ["collector"], indirect=True)
@pytest.mark.parametrize("broken, failing, reread_again", [
    ([], None, False),
    ([UNPARSABLE_RESULT], None, True),
    ([], "INSERT ON speedtest_meta WHEN NEW.key = 'running_rows_reread'", True),
], ids=["complete", "parse-error", "marker-write-fails"])
def test_a_filled_cache_is_reread_until_once_complete(stt_sync, broken, failing, reread_again):
    """A complete reread runs once; after an error or a lost marker the next sync rereads again."""
    sync, stt, cache, on_import = stt_sync
    stt["data"] = [*({**SAMPLE_RESULT, "id": i} for i in range(51, 0, -1)), *broken]
    if failing:
        _fail_writes(cache, failing)
    sync()
    _cache_as_running(cache, 0)  # below the range a delta sync rechecks
    stt["data"].insert(51, {**SAMPLE_RESULT, "id": 0})
    sync()
    assert (cache.get_speedtest_by_id(0)["ping_ms"] is not None) == reread_again
    assert _reported_ids(on_import) == [[51]]


@pytest.mark.parametrize("stt_sync", ["collector"], indirect=True)
def test_delta_sync_imports_over_500_results_and_retries_page_errors(stt_sync):
    """Delta sync paginates past 500 results without losing older ids, and discards partial reads on error."""
    sync, stt, cache, on_import = stt_sync
    stt["data"] = [{**SAMPLE_RESULT, "id": i} for i in range(50, 0, -1)]
    sync()  # complete the initial reread so the next sync uses get_newer_than
    assert cache.get_meta("running_rows_reread") == "1"

    stt["data"] = [*({**SAMPLE_RESULT, "id": i} for i in range(551, 0, -1)), UNPARSABLE_RESULT]
    sync()  # page 2 fails, so page 1 must not be cached and advance the floor past id 51
    assert cache.get_speedtest_count() == 50
    assert _reported_ids(on_import) == []

    stt["data"].pop()
    sync()
    assert cache.get_speedtest_count() == 551
    assert cache.get_speedtest_by_id(51) is not None
    reported = _reported_ids(on_import)
    assert len(reported) == 1 and sorted(reported[0]) == list(range(51, 552))

    sync()
    assert len(_reported_ids(on_import)) == 1


def test_the_dashboard_follows_the_cache(stt_sync):
    """The dashboard shows the newest cached result, also after a new Tracker URL cleared the cache."""
    sync, stt, cache, _ = stt_sync
    stt["data"] = [{**SAMPLE_RESULT, "id": 50}]
    sync()
    assert current_runtime().get_state()["speedtest_latest"]["id"] == 50

    current_runtime().config_manager.save({"speedtest_tracker_url": "http://other.local:8999"})
    stt["data"] = {}  # the new server does not answer with results yet
    sync()
    assert cache.get_speedtest_count() == 0
    assert current_runtime().get_state()["speedtest_latest"] is None


@pytest.mark.parametrize("stt_sync", ["route"], indirect=True)
@pytest.mark.parametrize("setup", [
    lambda cache: current_runtime().collectors.clear(),
    lambda cache: _fail_writes(cache, "INSERT ON speedtest_meta"),
    lambda cache: current_runtime().config_manager.save({"demo_mode": True, "speedtest_tracker_url": None}),
], ids=["before-polling-starts", "url-check-fails", "demo-mode-before-polling-restarts"])
def test_the_speedtest_page_falls_back_to_the_cache(stt_sync, setup):
    """The page shows the cache when it cannot sync, and does not import what Smart Capture would miss before polling."""
    sync, stt, cache, _ = stt_sync
    stt["data"] = [{**SAMPLE_RESULT, "id": 51}]
    setup(cache)
    resp = sync()
    assert resp.status_code == 200
    assert len(resp.get_json()) == 50
    assert cache.get_speedtest_by_id(51) is None


class TestSpeedtestAPI:
    @pytest.mark.parametrize("result, expected", [
        (SAMPLE_RESULT, (1100.0, 55.0, 12.5, "good", "good", "good")),
        ({**STARTED_RESULT, "status": "failed"}, (None, None, None, None, None, None)),
        ({**STARTED_RESULT, "status": "completed", "download_bits": 0, "upload_bits": 0, "ping": 0},
         (0.0, 0.0, 0.0, "poor", "poor", "poor")),
        ({**STARTED_RESULT, "status": "failed", "download_bits": 1_100_000_000, "upload_bits": None},
         (1100.0, None, None, "good", None, None)),
        ({**STARTED_RESULT, "status": "failed", "download_bits": None, "upload_bits": 55_000_000},
         (None, 55.0, None, None, "good", None)),
    ], ids=["measured", "failed", "measured-zero", "download-only", "upload-only"])
    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_api_speedtest(self, mock_get, speedtest_client, result, expected):
        current_runtime().config_manager.save({"booked_download": 1000, "booked_upload": 50})
        mock_get.side_effect = _stt_api({"data": [result]})

        resp = speedtest_client.get("/api/speedtest?days=7")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data) == 1
        r = data[0]
        assert (
            r["download_mbps"], r["upload_mbps"], r["ping_ms"],
            r["download_class"], r["upload_class"], r["speed_health"],
        ) == expected

    @pytest.mark.parametrize("newest, results", [(SAMPLE_RESULT, 1), ({**STARTED_RESULT, "status": "running"}, 0)])
    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_api_test_speedtest_success(self, mock_get, speedtest_client, newest, results):
        mock_get.side_effect = _stt_api({"data": [newest, SAMPLE_RESULT]})

        resp = speedtest_client.post("/api/test-speedtest", json={
            "speedtest_tracker_url": "http://speedtest.local:8999",
            "speedtest_tracker_token": PASSWORD_MASK,
        })
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["results"] == results
        assert ("latest" in data) is bool(results)
        assert mock_get.call_args.args[0] == "http://speedtest.local:8999/api/v1/results"
        assert mock_get.call_args.kwargs["verify"] is True

    @patch("app.blueprints.polling_bp.SpeedtestClient")
    def test_api_test_speedtest_rejects_unsaved_destination_without_requesting_it(
        self, mock_client, speedtest_client
    ):
        resp = speedtest_client.post("/api/test-speedtest", json={
            "speedtest_tracker_url": "http://attacker.example",
            "speedtest_tracker_token": PASSWORD_MASK,
        })

        assert resp.status_code == 200
        assert resp.get_json() == {
            "success": False,
            "error": "Save Speedtest Tracker settings before testing.",
        }
        mock_client.assert_not_called()

    @patch("app.blueprints.polling_bp.SpeedtestClient")
    def test_api_test_speedtest_uses_saved_credentials(self, mock_client, speedtest_client):
        mock_client.return_value.__enter__.return_value.get_latest_with_error.return_value = ([], None)

        resp = speedtest_client.post("/api/test-speedtest", json={
            "speedtest_tracker_url": "http://speedtest.local:8999",
            "speedtest_tracker_token": "attacker-controlled-token",
        })

        assert resp.status_code == 200
        assert resp.get_json() == {"success": True, "results": 0}
        mock_client.assert_called_once_with(
            "http://speedtest.local:8999", "test-token", tls_insecure=False
        )
        mock_client.return_value.__exit__.assert_called_once()

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_api_test_speedtest_allows_saved_destination_trailing_slash(
        self, mock_get, speedtest_client
    ):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": []}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        resp = speedtest_client.post("/api/test-speedtest", json={
            "speedtest_tracker_url": "http://speedtest.local:8999/",
            "speedtest_tracker_token": PASSWORD_MASK,
        })

        assert resp.status_code == 200
        assert resp.get_json() == {"success": True, "results": 0}
        assert mock_get.call_args.args[0] == "http://speedtest.local:8999/api/v1/results"

    @pytest.mark.parametrize("body", ["[]", "null", '{"speedtest_tracker_url": ["http://speedtest.local:8999"]}',
                                      '{"speedtest_tracker_url": 5}'])
    @patch("app.blueprints.polling_bp.SpeedtestClient")
    def test_api_test_speedtest_needs_a_url_string(self, mock_client, speedtest_client, body):
        resp = speedtest_client.post("/api/test-speedtest", data=body, content_type="application/json")
        assert resp.get_json() == {"success": False, "error": "URL and token are required"}
        mock_client.assert_not_called()

    @patch("app.blueprints.polling_bp.SpeedtestClient")
    def test_api_test_speedtest_keeps_the_saved_tls_policy(self, mock_client, speedtest_client):
        resp = speedtest_client.post("/api/test-speedtest", json={
            "speedtest_tracker_url": "http://speedtest.local:8999",
            "speedtest_tracker_token": PASSWORD_MASK,
            "speedtest_tls_insecure": "true",
        })

        assert resp.get_json() == {"success": False, "error": "Save Speedtest Tracker settings before testing."}
        mock_client.assert_not_called()

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_api_test_speedtest_passes_insecure_tls_flag(self, mock_get, speedtest_client):

        current_runtime().config_manager.save({
            "speedtest_tracker_url": "https://speedtest.local:8443", "speedtest_tls_insecure": True,
        })

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": [SAMPLE_RESULT]}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        resp = speedtest_client.post("/api/test-speedtest", json={
            "speedtest_tracker_url": "https://speedtest.local:8443",
            "speedtest_tracker_token": "[REDACTED]",
            "speedtest_tls_insecure": "true",
        })

        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert mock_get.call_args.args[0] == "https://speedtest.local:8443/api/v1/results"
        assert mock_get.call_args.kwargs["verify"] is False

    def test_api_test_speedtest_missing_fields(self, speedtest_client):
        resp = speedtest_client.post("/api/test-speedtest", json={})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is False
        assert "required" in data["error"].lower()

    @patch("app.modules.speedtest.client.requests.Session.get")
    def test_api_test_speedtest_connection_error(self, mock_get, speedtest_client):
        import requests as req
        mock_get.side_effect = req.ConnectionError("Connection refused")

        resp = speedtest_client.post("/api/test-speedtest", json={
            "speedtest_tracker_url": "http://speedtest.local:8999",
            "speedtest_tracker_token": "[REDACTED]",
        })
        assert resp.status_code == 200
        data = resp.get_json()
        assert data == {"success": False, "error": "Cannot reach Speedtest Tracker"}

    @pytest.mark.parametrize("errors_supported, counters", [(False, None), (True, 0)],
                             ids=["legacy-unsupported-zero-is-unavailable", "supported-zero-is-preserved"])
    def test_signal_api_error_counters(self, speedtest_client, monkeypatch, errors_supported, counters):
        import app.modules.speedtest.routes as speedtest_routes

        class SpeedtestStorage:
            def get_speedtest_by_id(self, result_id):
                return {"id": result_id, "timestamp": "2025-01-15T10:30:00Z"}

        class CoreStorage:
            def get_closest_snapshot(self, timestamp):
                return {
                    "timestamp": timestamp,
                    "summary": {
                        "errors_supported": errors_supported,
                        "health": "good",
                        "health_issues": ["ds_power_tolerated"],
                        "ds_correctable_errors": 0,
                        "ds_uncorrectable_errors": 0,
                    },
                    "us_channels": [],
                }

        monkeypatch.setattr(speedtest_routes, "_get_speedtest_storage", lambda: SpeedtestStorage())
        monkeypatch.setattr(speedtest_routes.current_runtime(), "storage", CoreStorage())

        resp = speedtest_client.get("/api/speedtest/1/signal")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["found"] is True
        assert data["ds_correctable_errors"] == counters
        assert data["ds_uncorrectable_errors"] == counters
        assert data["health_issues"] == ["ds_power_tolerated"]  # the reasons the detail row names

    @pytest.mark.parametrize("config", [{}, {"demo_mode": True, "speedtest_tracker_url": None}],
                             ids=["not-configured", "demo-mode-without-storage"])
    def test_api_speedtest_without_a_tracker_to_ask(self, tmp_path, config):
        with configured_client(tmp_path / "data2", **config) as client:
            resp = client.get("/api/speedtest?days=7")
            assert resp.status_code == 200
            assert resp.get_json() == []


@pytest.mark.parametrize("path, field, key, config, query, lang", [
    ("/api/speedtest/1/signal", "message", "signal_no_snapshot", {"language": "de"}, "", "de"),
    ("/api/speedtest/1/signal", "message", "signal_no_snapshot", {}, "?lang=de", "de"),
    ("/api/speedtest/1/signal", "message", "signal_no_snapshot", {"language": "de-DE"}, "", "de-DE"),
    ("/api/speedtest/1/signal", "message", "signal_no_snapshot", {"language": []}, "", "en"),
    ("/api/speedtest/1/signal", "message", "signal_no_snapshot", {"language": {}}, "", "en"),
    ("/api/fritzbox/segment-utilization", "error", "seg_disabled", {"language": "de"}, "", "de"),
    ("/api/fritzbox/segment-utilization/events", "error", "seg_disabled", {"language": "de"}, "", "de"),
], ids=["signal-configured", "signal-query", "signal-stored-region", "signal-stored-list", "signal-stored-object", "seg-configured", "seg-events-configured"])
def test_api_messages_use_the_selected_language(tmp_path, monkeypatch, config, query, lang, path, field, key):
    monkeypatch.setattr("app.modules.speedtest.routes._get_speedtest_storage",
                        lambda: SimpleNamespace(get_speedtest_by_id=lambda result_id: {"timestamp": "2025-01-15T10:30:00Z"}))
    snapshots = SimpleNamespace(get_closest_snapshot=lambda timestamp: None)
    with configured_client(tmp_path / "data", snapshots, segment_utilization_enabled=False, **config) as client:
        assert client.get(path + query).get_json()[field] == get_translations(lang)[key]


class TestSpeedtestRun:
    """Tests for POST /api/speedtest/run."""

    def _reset_rate_limit(self):
        current_runtime().derived_storage.set_value("speedtest_last_trigger", 0.0)

    @pytest.mark.parametrize("status, reply, result_id", [
        (200, {"data": {"id": 102}, "message": "Speedtest added to the queue."}, 102),
        (200, {}, None),
        (200, {"data": {"id": True}}, None),
        (201, {"data": {"id": 102}, "message": "Speedtest added to the queue."}, 102),
        (202, {"data": {"id": 102}, "message": "Speedtest added to the queue."}, 102),
        (204, {}, None),
    ], ids=["200-queued-test", "200-without-result", "200-boolean-id", "201-queued-test", "202-queued-test", "204-without-result"])
    @patch("app.modules.speedtest.client.requests.Session.post")
    def test_run_success(self, mock_post, speedtest_client, reply, result_id, status):
        """The queued test's id lets the page wait for exactly that result."""
        self._reset_rate_limit()
        mock_resp = MagicMock()
        mock_resp.status_code = status
        mock_resp.json.return_value = reply
        mock_post.return_value = mock_resp

        resp = speedtest_client.post("/api/speedtest/run")
        assert resp.status_code == 200
        assert resp.get_json() == {"success": True, "result_id": result_id}
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["verify"] is True

    @patch("app.modules.speedtest.client.requests.Session.post")
    def test_run_uses_insecure_tls_config(self, mock_post, speedtest_client):
        self._reset_rate_limit()
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_post.return_value = mock_resp

        current_runtime().config_manager.save({"speedtest_tls_insecure": True})

        resp = speedtest_client.post("/api/speedtest/run")

        assert resp.status_code == 200
        assert mock_post.call_args.kwargs["verify"] is False

    @patch("app.modules.speedtest.client.requests.Session.post")
    def test_run_rate_limited(self, mock_post, speedtest_client):
        self._reset_rate_limit()
        mock_resp = MagicMock()
        mock_resp.status_code = 201
        mock_post.return_value = mock_resp

        resp1 = speedtest_client.post("/api/speedtest/run")
        assert resp1.status_code == 200

        resp2 = speedtest_client.post("/api/speedtest/run")
        assert resp2.status_code == 429
        assert "Rate limited" in resp2.get_json()["error"]

    @patch("app.modules.speedtest.client.requests.Session.post")
    def test_run_stt_error(self, mock_post, speedtest_client):
        self._reset_rate_limit()
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_post.return_value = mock_resp

        resp = speedtest_client.post("/api/speedtest/run")
        assert resp.status_code == 502
        assert resp.get_json()["success"] is False
        # A refused start frees the cooldown again.
        assert current_runtime().derived_storage.value("speedtest_last_trigger", None) == 0.0

    @patch("app.modules.speedtest.client.requests.Session.post")
    def test_run_reserves_the_cooldown_before_the_request(self, mock_post, speedtest_client):
        self._reset_rate_limit()
        reserved = []

        def post(*args, **kwargs):  # a second click now would see the cooldown
            reserved.append(current_runtime().derived_storage.value("speedtest_last_trigger", 0.0))
            return MagicMock(status_code=201)

        mock_post.side_effect = post
        assert speedtest_client.post("/api/speedtest/run").status_code == 200
        assert len(reserved) == 1 and reserved[0] > 0.0

    @patch("app.modules.speedtest.client.requests.Session.post")
    def test_run_keeps_the_cooldown_when_the_reply_timed_out(self, mock_post, speedtest_client):
        self._reset_rate_limit()
        mock_post.side_effect = requests.ReadTimeout("read timed out")
        assert speedtest_client.post("/api/speedtest/run").status_code == 504
        assert current_runtime().derived_storage.value("speedtest_last_trigger", 0.0) > 0.0

    @pytest.mark.parametrize(("raised", "status", "error"), [
        (requests.ConnectionError("refused"), 502, "Cannot reach Speedtest Tracker"),
        (requests.ConnectTimeout("connect timed out"), 504, "Speedtest Tracker timeout"),
        (requests.exceptions.InvalidHeader("Invalid header value b'Bearer leaked-token'"), 500,
         "Speedtest start failed. See the DOCSight log for details."),
    ], ids=["connection", "connect-timeout", "invalid-header"])
    @patch("app.modules.speedtest.client.requests.Session.post")
    def test_run_request_failures(self, mock_post, speedtest_client, caplog, raised, status, error):
        self._reset_rate_limit()
        mock_post.side_effect = raised

        resp = speedtest_client.post("/api/speedtest/run")
        assert (resp.status_code, resp.get_json()) == (status, {"success": False, "error": error})
        assert "leaked-token" not in caplog.text

    def test_run_not_configured(self, tmp_path):
        with configured_client(tmp_path / "data3") as client:
            resp = client.post("/api/speedtest/run")
            assert resp.status_code == 400
            assert "not configured" in resp.get_json()["error"]

    def test_run_blocked_in_demo_mode(self, tmp_path):
        with configured_client(
            tmp_path / "data4",
            **{"demo_mode": True, "speedtest_tracker_url": "http://speedtest.local:8999", "speedtest_tracker_token": "[REDACTED]"},
        ) as client:
            resp = client.post("/api/speedtest/run")
            assert resp.status_code == 400
            assert "demo" in resp.get_json()["error"].lower()
