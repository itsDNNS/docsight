"""Waitress-specific lifecycle adapter tests."""

import http.client
import select
import socket
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from waitress import create_server, wasyncore

from app.server_lifecycle import ServerLifecycleController
from app.waitress_server import (
    TASK_DISPATCHER_SHUTDOWN_TIMEOUT_SECONDS,
    WaitressServerAdapter,
)

# A Waitress loop thread that dies on an exception must fail the test, not only warn.
pytestmark = pytest.mark.filterwarnings(
    "error::pytest.PytestUnhandledThreadExceptionWarning"
)


class _FakeDispatcher:
    def __init__(self, calls):
        self._calls = calls

    def shutdown(self, *, cancel_pending, timeout):
        self._calls.append(("dispatcher.shutdown", cancel_pending, timeout))


def _fake_server(calls):
    channels = {
        1: SimpleNamespace(close=lambda: calls.append("channel-1.close")),
        2: SimpleNamespace(close=lambda: calls.append("channel-2.close")),
    }
    return SimpleNamespace(
        active_channels=channels,
        task_dispatcher=_FakeDispatcher(calls),
        run=lambda: calls.append("server.run") or "run-result",
        close=lambda: calls.append("server.close"),
    )


def test_run_delegates_to_waitress_server():
    calls = []
    adapter = WaitressServerAdapter(_fake_server(calls))

    assert adapter.run() == "run-result"
    assert calls == ["server.run"]


def test_run_after_close_does_not_start_waitress():
    calls = []
    adapter = WaitressServerAdapter(_fake_server(calls))
    adapter.close()
    calls.clear()

    assert adapter.run() is None
    assert calls == []


def test_sockets_are_released_once_when_the_loop_answers_late():
    calls = []
    server = _fake_server(calls)
    loop_started, in_release, finish_release = threading.Event(), threading.Event(), threading.Event()

    def slow_close():
        in_release.set()
        assert finish_release.wait(5)
        calls.append("server.close")

    def run_one_thunk():
        loop_started.set()
        while True:
            with server.trigger.lock:
                if server.trigger.thunks:
                    thunk = server.trigger.thunks.pop()
                    break
            time.sleep(0.01)
        thunk()

    server.close = slow_close
    server.run = run_one_thunk
    server.trigger = SimpleNamespace(lock=threading.Lock(), thunks=[], pull_trigger=lambda: None)
    adapter = WaitressServerAdapter(server)
    loop = threading.Thread(target=adapter.run)
    closer = threading.Thread(target=adapter.close)

    loop.start()
    assert loop_started.wait(5)
    closer.start()
    assert in_release.wait(5)  # the loop releases, while close() times out waiting for it
    closer.join(TASK_DISPATCHER_SHUTDOWN_TIMEOUT_SECONDS + 0.5)
    assert closer.is_alive()  # waits for the release in progress instead of repeating it
    finish_release.set()
    closer.join(5)
    loop.join(5)

    assert calls.count("server.close") == 1
    assert calls.count("channel-1.close") == calls.count("channel-2.close") == 1


def test_close_closes_stable_active_channel_snapshot_and_dispatcher():
    calls = []
    server = _fake_server(calls)

    def close_first_channel():
        calls.append("channel-1.close")
        server.active_channels.clear()

    server.active_channels[1].close = close_first_channel

    WaitressServerAdapter(server).close()

    # Workers stop before the server closes its trigger, which they use to wake the loop.
    assert calls == [
        (
            "dispatcher.shutdown",
            True,
            TASK_DISPATCHER_SHUTDOWN_TIMEOUT_SECONDS,
        ),
        "server.close",
        "channel-1.close",
        "channel-2.close",
    ]
    assert TASK_DISPATCHER_SHUTDOWN_TIMEOUT_SECONDS == 1.0


def test_close_handles_waitress_multi_socket_servers():
    calls = []
    server = _fake_server(calls)
    del server.active_channels  # several listen addresses: Waitress returns a MultiSocketServer

    WaitressServerAdapter(server).close()

    assert calls == [("dispatcher.shutdown", True, 1.0), "server.close"]


def test_duplicate_lifecycle_close_runs_adapter_shutdown_once():
    calls = []
    lifecycle = ServerLifecycleController()
    adapter = WaitressServerAdapter(_fake_server(calls))
    lifecycle.attach(adapter)

    lifecycle.close()
    lifecycle.close()
    adapter.close()

    assert calls == [
        ("dispatcher.shutdown", True, 1.0),
        "server.close",
        "channel-1.close",
        "channel-2.close",
    ]


def test_close_before_attach_runs_full_adapter_shutdown_once():
    calls = []
    lifecycle = ServerLifecycleController()
    lifecycle.close()

    lifecycle.attach(WaitressServerAdapter(_fake_server(calls)))
    lifecycle.close()

    assert calls == [
        ("dispatcher.shutdown", True, 1.0),
        "server.close",
        "channel-1.close",
        "channel-2.close",
    ]


@contextmanager
def _keep_alive_server(monkeypatch, loop_timeout, **listen):
    """Serve one request on a kept-alive connection, then hand over the server.

    ``loop_idle`` is set while the server loop waits in select() with nothing to
    do. Clearing ``resume`` parks the loop before that select() for up to 0.5 s.
    """
    try:
        socket_probe = socket.socket()
    except PermissionError:
        pytest.skip("the execution sandbox denies socket creation")
    else:
        socket_probe.close()

    def application(_environ, start_response):
        body = b"ok"
        start_response(
            "200 OK",
            [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))],
        )
        return [body]

    server = create_server(
        application,
        threads=1,
        asyncore_loop_timeout=loop_timeout,
        **(listen or {"host": "127.0.0.1", "port": 0}),
    )
    loop_idle, resume = threading.Event(), threading.Event()
    resume.set()
    real_select = select.select

    def watched_select(r, w, e, timeout):
        if not any(real_select(r, w, e, 0)):
            loop_idle.set()
            resume.wait(0.5)
        try:
            return real_select(r, w, e, timeout)
        finally:
            loop_idle.clear()

    monkeypatch.setattr(wasyncore.select, "select", watched_select)
    lifecycle = ServerLifecycleController()
    adapter = WaitressServerAdapter(server)
    lifecycle.attach(adapter)
    server_thread = threading.Thread(target=adapter.run, daemon=True)
    port = getattr(server, "effective_port", None) or server.effective_listen[0][1]
    connection = http.client.HTTPConnection("127.0.0.1", int(port), timeout=2)

    server_thread.start()
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        assert response.read() == b"ok"
        assert response.getheader("Connection") != "close"
        yield SimpleNamespace(
            server=server,
            lifecycle=lifecycle,
            thread=server_thread,
            loop_idle=loop_idle,
            resume=resume,
        )
    finally:
        lifecycle.close()
        connection.close()
        server_thread.join(timeout=2)


# A loop timeout longer than the join timeout proves that close() wakes the loop.
@pytest.mark.parametrize("loop_timeout", [0.05, 30], ids=["busy-loop", "idle-loop"])
def test_persistent_http_connection_does_not_pin_waitress_run(
    monkeypatch, loop_timeout
):
    with _keep_alive_server(monkeypatch, loop_timeout) as served:
        server = served.server
        deadline = time.monotonic() + 2
        # The worker wakes the loop once more after the response; wait it out.
        while (
            not server.active_channels or server.task_dispatcher.active_count
        ) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.active_channels
        assert served.loop_idle.wait(2)

        served.lifecycle.close()
        served.thread.join(timeout=2)

        assert not served.thread.is_alive()
        with socket.socket() as replacement_listener:
            replacement_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            replacement_listener.bind(("127.0.0.1", int(server.effective_port)))


# Several listen addresses give a server without a trigger; close() then
# releases its sockets from the calling thread.
@pytest.mark.parametrize(
    "listen", [{}, {"listen": "127.0.0.1:0 127.0.0.1:0"}], ids=["one", "several"]
)
def test_close_from_another_thread_never_hands_select_a_closed_socket(
    monkeypatch, listen
):
    with _keep_alive_server(monkeypatch, 0.05, **listen) as served:
        served.resume.clear()
        served.loop_idle.clear()
        assert served.loop_idle.wait(2)  # parked between its fd lists and select()
        served.lifecycle.close()
        served.resume.set()
        served.thread.join(timeout=2)

        assert not served.thread.is_alive()
