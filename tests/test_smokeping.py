"""Smokeping graph proxy."""

from unittest.mock import MagicMock, patch

import pytest

from tests.test_bqm import _response

PNG = b"\x89PNG\r\n\x1a\n" + bytes(64)


@pytest.fixture
def smokeping(make_config, make_app, builtin_module_loader_factory):
    """Return a factory for a client with Smokeping set to ``url`` and its targets."""
    def factory(url="https://smokeping.example/smokeping", targets="Net.DNS"):
        manager = make_config({"smokeping_url": url, "smokeping_targets": targets})
        app = make_app(config_manager=manager, module_loader_factory=builtin_module_loader_factory(manager))
        return app.test_client()

    return factory


def test_graph_is_fetched_without_redirects_and_cached_privately(smokeping):
    trigger = MagicMock()
    with patch("app.modules.smokeping.routes._requests.get", side_effect=[trigger, _response(200, PNG)]) as get:
        resp = smokeping().get("/api/smokeping/graph/Net.DNS/3h")

    assert (resp.status_code, resp.data, resp.headers["Cache-Control"]) == (200, PNG, "private, max-age=60")
    (trigger_args, trigger_kwargs), (graph_args, graph_kwargs) = get.call_args_list
    assert trigger_args == ("https://smokeping.example/smokeping/",)
    assert trigger_kwargs["params"] == {"target": "Net.DNS"}
    assert graph_args == ("https://smokeping.example/smokeping/cache/Net/DNS_last_10800.png",)
    assert all(kwargs["allow_redirects"] is False and kwargs["stream"] is True
               for kwargs in (trigger_kwargs, graph_kwargs))
    trigger.close.assert_called_once()


@pytest.mark.parametrize(("graph", "error"), [
    (_response(200, PNG + bytes(5 * 1024 * 1024)), "Smokeping graph too large"),
    (_response(200, b"<html></html>"), "Invalid image response from Smokeping"),
    (_response(302, b""), "Invalid image response from Smokeping"),
    (_response(404, PNG), "Failed to fetch graph"),
], ids=["too-large", "not-png", "redirect", "http-404"])
def test_bad_graph_responses_are_refused(smokeping, graph, error):
    with patch("app.modules.smokeping.routes._requests.get", side_effect=[MagicMock(), graph]):
        resp = smokeping().get("/api/smokeping/graph/Net.DNS/3h")

    assert (resp.status_code, resp.get_json()) == (502, {"error": error})


@pytest.mark.parametrize(("url", "targets", "target", "error"), [
    ("file:///etc/passwd", "Net.DNS", "Net.DNS", "Invalid Smokeping URL"),
    ("smokeping.example", "Net.DNS", "Net.DNS", "Invalid Smokeping URL"),
    ("https://smokeping.example", "a..b", "a..b", "Invalid target"),
], ids=["file-url", "no-scheme", "dotdot-target"])
def test_invalid_url_or_target_is_not_fetched(smokeping, url, targets, target, error):
    with patch("app.modules.smokeping.routes._requests.get") as get:
        resp = smokeping(url, targets).get(f"/api/smokeping/graph/{target}/3h")

    assert (resp.status_code, resp.get_json()) == (400, {"error": error})
    get.assert_not_called()
