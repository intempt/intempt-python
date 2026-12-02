"""The ``/flags/stream`` connection (F15, contract C2): reconnect policy and SSE framing.

``FlagStream`` is driven with a fake opener and scheduler so the backoff is asserted exactly and
no test sleeps through it; the SSE reader is driven against the loopback server.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from intempt import _transport
from intempt._flag_stream import (
    BACKOFF_MAX_S,
    BACKOFF_START_S,
    FlagStream,
    daemon_timer,
    keys_of,
)
from tests.conftest import ORG, PROJECT, wait_until

STREAM = f"/v1/{ORG}/projects/{PROJECT}/flags/stream"


class FakeHandle:
    def __init__(self, handlers: dict[str, Any]) -> None:
        self.handlers = handlers
        self.closed = False

    def close(self) -> None:
        self.closed = True


class Timer:
    def __init__(self, delay: float, fn: Any) -> None:
        self.delay = delay
        self.fn = fn
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class Harness:
    def __init__(self) -> None:
        self.handles: list[FakeHandle] = []
        self.timers: list[Timer] = []
        self.changes: list[list[str]] = []
        self.states: list[bool] = []
        self.stream = FlagStream(
            open_stream=self._open,
            on_change=self.changes.append,
            on_state=self.states.append,
            schedule=self._schedule,
        )

    def _open(self, on_open: Any, on_message: Any, on_close: Any) -> FakeHandle:
        handle = FakeHandle({"open": on_open, "message": on_message, "close": on_close})
        self.handles.append(handle)
        return handle

    def _schedule(self, delay: float, fn: Any) -> Timer:
        timer = Timer(delay, fn)
        self.timers.append(timer)
        return timer

    @property
    def last(self) -> FakeHandle:
        return self.handles[-1]

    def fire(self) -> None:
        self.timers[-1].fn()


def _stream_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "intempt-flag-stream"]


def test_a_reconnect_timer_is_a_daemon():
    timer = daemon_timer(60, lambda: None)
    assert timer.daemon is True
    timer.cancel()


class TestFlagStream:
    def test_start_opens_one_connection(self):
        h = Harness()
        h.stream.start()
        h.stream.start()

        assert len(h.handles) == 1
        assert not h.stream.connected

    def test_an_open_connects(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["open"]()

        assert h.stream.connected
        assert h.states == [True]

    def test_a_flags_changed_event_names_its_keys(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["message"]("flags_changed", '{"reason": "kill", "keys": ["a", "b"]}')
        h.last.handlers["message"]("other", '{"keys": ["c"]}')

        assert h.changes == [["a", "b"]]

    def test_a_close_reconnects_with_a_doubling_backoff_capped_at_a_minute(self):
        h = Harness()
        h.stream.start()
        delays = []
        for _ in range(9):
            h.last.handlers["close"]()
            delays.append(h.timers[-1].delay)
            h.fire()

        assert delays == [1, 2, 4, 8, 16, 32, 60, 60, 60]
        assert (BACKOFF_START_S, BACKOFF_MAX_S) == (1, 60)
        assert len(h.handles) == 10

    def test_an_open_resets_the_backoff(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["close"]()
        h.fire()
        h.last.handlers["close"]()
        h.fire()
        h.last.handlers["open"]()
        h.last.handlers["close"]()

        assert [t.delay for t in h.timers] == [1, 2, 1]

    def test_a_close_disconnects_and_says_so_once(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["open"]()
        h.last.handlers["open"]()
        h.last.handlers["close"]()

        assert not h.stream.connected
        assert h.states == [True, False]

    def test_start_while_a_reconnect_is_pending_does_not_open_another(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["close"]()
        h.stream.start()

        assert len(h.handles) == 1

    def test_a_superseded_connection_is_ignored(self):
        h = Harness()
        h.stream.start()
        old = h.last
        old.handlers["close"]()
        h.fire()
        old.handlers["open"]()
        old.handlers["message"]("flags_changed", '{"keys": ["a"]}')
        old.handlers["close"]()

        assert not h.stream.connected
        assert h.changes == []
        assert len(h.timers) == 1

    def test_close_is_final(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["open"]()
        first = h.last
        h.stream.close()

        assert first.closed
        assert not h.stream.connected
        assert h.states == [True, False]
        h.stream.start()
        assert len(h.handles) == 1

    def test_close_cancels_a_pending_reconnect(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["close"]()
        h.stream.close()

        assert h.timers[-1].cancelled
        h.fire()
        assert len(h.handles) == 1

    def test_a_timer_that_fires_after_close_opens_nothing(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["close"]()
        timer = h.timers[-1]
        h.stream.close()
        timer.fn()

        assert len(h.handles) == 1

    def test_a_close_after_close_schedules_nothing(self):
        h = Harness()
        h.stream.start()
        handle = h.last
        h.stream.close()
        handle.handlers["close"]()

        assert h.timers == []

    def test_reset_after_fork_forgets_the_parents_connection(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["open"]()
        parent = h.last
        h.stream.reset_after_fork()

        assert not h.stream.connected
        assert not parent.closed
        parent.handlers["message"]("flags_changed", '{"keys": ["a"]}')
        assert h.changes == []
        h.stream.start()
        assert len(h.handles) == 2

    def test_reset_after_fork_resets_the_backoff_and_a_pending_timer(self):
        h = Harness()
        h.stream.start()
        h.last.handlers["close"]()
        h.fire()
        h.last.handlers["close"]()
        h.stream.reset_after_fork()
        h.stream.start()
        h.last.handlers["close"]()

        assert len(h.handles) == 3
        assert h.timers[-1].delay == 1

    def test_a_closed_stream_stays_closed_after_a_fork(self):
        h = Harness()
        h.stream.close()
        h.stream.reset_after_fork()
        h.stream.start()

        assert h.handles == []


class TestKeysOf:
    @pytest.mark.parametrize(
        ("data", "keys"),
        [
            ('{"keys": ["a", "b"]}', ["a", "b"]),
            ('{"keys": []}', []),
            ('{"keys": ["a", 1]}', []),
            ('{"keys": "a"}', []),
            ("{}", []),
            ("[]", []),
            ("null", []),
            ("not json", []),
        ],
    )
    def test_only_a_list_of_strings_names_keys(self, data, keys):
        assert keys_of(data) == keys


class Recorder:
    def __init__(self) -> None:
        self.opened = 0
        self.messages: list[tuple[str, str]] = []
        self.closed = 0

    def on_open(self) -> None:
        self.opened += 1

    def on_message(self, event: str, data: str) -> None:
        self.messages.append((event, data))

    def on_close(self) -> None:
        self.closed += 1


@pytest.fixture
def transport(client):
    return client()._transport


class TestServerSentEvents:
    def _open(self, transport, recorder: Recorder):
        return transport.open_stream(
            STREAM, recorder.on_open, recorder.on_message, recorder.on_close
        )

    def test_events_are_framed_as_the_spec_says(self, transport, server):
        script = server.stream()
        rec = Recorder()
        handle = self._open(transport, rec)
        assert script.opened.wait(3)
        wait_until(lambda: rec.opened == 1)

        script.send("data: first \n\n")
        script.send(": keepalive\n\n")
        script.send('event: flags_changed\ndata: {"keys":\n')
        script.send('data: ["a"]}\n\n')
        script.send("event:tight\r\ndata:no-space\r\n\r\n")
        script.send("data: unnamed\n\n")
        script.send("event: dangling\n\n")
        script.send("id: 7\ndata:  two spaces\n\n")
        wait_until(lambda: len(rec.messages) == 5)

        assert rec.messages == [
            ("message", "first "),
            ("flags_changed", '{"keys":\n["a"]}'),
            ("tight", "no-space"),
            ("message", "unnamed"),
            ("message", " two spaces"),
        ]
        handle.close()

    def test_a_refused_stream_closes_without_opening(self, transport, server, logger):
        server.stream(status=401)
        rec = Recorder()
        self._open(transport, rec)

        wait_until(lambda: rec.closed == 1)
        assert rec.opened == 0
        assert logger.calls["debug"][-1] == "[intempt] flag stream refused with 401"

    def test_it_asks_for_an_uncached_event_stream(self, transport, server):
        server.stream()
        handle = self._open(transport, Recorder())
        wait_until(lambda: server.stream_requests)

        headers = server.stream_requests[0].headers
        assert (headers["accept"], headers["cache-control"]) == ("text/event-stream", "no-cache")
        assert [t.daemon for t in threading.enumerate() if t.name == "intempt-flag-stream"] == [
            True
        ]
        handle.close()

    def test_the_server_ending_the_stream_closes_it(self, transport, server):
        script = server.stream()
        rec = Recorder()
        self._open(transport, rec)
        wait_until(lambda: rec.opened == 1)

        script.end()
        wait_until(lambda: rec.closed == 1)

    def test_close_ends_it_without_a_close_notification(self, transport, server):
        script = server.stream()
        rec = Recorder()
        before = set(_stream_threads())
        handle = self._open(transport, rec)
        wait_until(lambda: rec.opened == 1)
        (reader,) = set(_stream_threads()) - before

        handle.close()
        # close() alone must wake a reader blocked in recv: the server has not ended the stream.
        reader.join(3)
        assert not reader.is_alive()
        handle.close()
        script.end()
        assert script.ended.wait(3)
        assert rec.closed == 0

    def test_an_idle_stream_is_given_up(self, transport, server, monkeypatch):
        monkeypatch.setattr(_transport, "STREAM_IDLE_S", 0.2)
        server.stream()
        rec = Recorder()
        self._open(transport, rec)

        wait_until(lambda: rec.closed == 1)
        assert rec.opened == 1

    def test_an_unreachable_host_closes(self, client):
        rec = Recorder()
        c = client(host="127.0.0.1:1")
        c._transport.open_stream(STREAM, rec.on_open, rec.on_message, rec.on_close)

        wait_until(lambda: rec.closed == 1)
        assert rec.opened == 0

    def test_a_handler_that_raises_does_not_kill_the_reader(self, client, server, logger):
        transport = client()._transport
        script = server.stream()
        seen: list[str] = []

        def on_message(event: str, data: str) -> None:
            seen.append(data)
            if data == "boom":
                raise RuntimeError("handler bug")

        transport.open_stream(STREAM, lambda: None, on_message, lambda: None)
        assert script.opened.wait(3)
        script.send("data: boom\n\ndata: after\n\n")

        wait_until(lambda: seen == ["boom", "after"])
        assert logger.calls["error"] == ["[intempt] flag stream handler raised"]
