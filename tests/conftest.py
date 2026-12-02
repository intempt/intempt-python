"""Test harness: a real HTTP server on loopback.

Deliberately not a mocking library. Mocking the transport would prove what the
SDK *intends* to send; a real socket proves what actually goes over the wire —
header framing, connection reuse, timeouts and JSON round-tripping. It also
keeps the package at zero test dependencies beyond pytest.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import signal
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from intempt import BatchOptions, Intempt

ORG = "acme"
PROJECT = "web"
# A real 19-digit snowflake, past 2**53. Used to prove no numeric coercion.
SOURCE = "1841503112918048768"
API_KEY = "pfx0123456789abcdef.sec0123456789abcdef"


@dataclass
class Captured:
    method: str
    path: str
    headers: dict[str, str]
    body: Any
    #: Client-side port: the ground truth for connection reuse.
    socket_id: int


@dataclass
class Reply:
    status: int = 200
    body: str = "{}"
    headers: dict[str, str] = field(default_factory=dict)
    delay_s: float = 0.0
    #: Answer, then close the socket without a ``Connection: close`` header, the way a server
    #: reaps an idle keep-alive socket. The client still holds it as pooled.
    close_after: bool = False
    #: Read the request, then close the socket without answering.
    abort: bool = False
    #: Bytes to answer with instead of ``body``, for a body that is not valid UTF-8.
    raw: bytes | None = None


class Stream:
    """One scripted ``GET .../flags/stream`` answer: a status, then whatever the test sends."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.opened = threading.Event()
        self.ended = threading.Event()
        self._chunks: queue.Queue[bytes | None] = queue.Queue()

    def send(self, text: str) -> None:
        self._chunks.put(text.encode("utf-8"))

    def event(self, name: str, data: str) -> None:
        self.send(f"event: {name}\ndata: {data}\n\n")

    def end(self) -> None:
        self._chunks.put(None)

    def next_chunk(self) -> bytes | None:
        return self._chunks.get()


class RecordingServer:
    """Records requests and answers from a scripted queue.

    POSTs land in ``requests``; stream GETs land in ``stream_requests``, so a background
    reconnect never shifts ``requests[-1]`` under a test.
    """

    def __init__(self) -> None:
        self.requests: list[Captured] = []
        self.stream_requests: list[Captured] = []
        self.streams: list[Stream] = []
        self._live_streams: list[Stream] = []
        self.replies: list[Reply] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._epoch = 0
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 - required name
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8")
                try:
                    parsed: Any = json.loads(raw)
                except ValueError:
                    parsed = raw

                with outer._lock:
                    outer.requests.append(
                        Captured(
                            method=self.command,
                            path=self.path,
                            headers={k.lower(): v for k, v in self.headers.items()},
                            body=parsed,
                            socket_id=self.connection.getpeername()[1],
                        )
                    )
                    reply = outer.replies.pop(0) if outer.replies else Reply()
                    epoch = outer._epoch
                    outer.in_flight += 1
                    outer.max_in_flight = max(outer.max_in_flight, outer.in_flight)

                try:
                    if reply.delay_s:
                        import time as _t

                        _t.sleep(reply.delay_s)
                finally:
                    with outer._lock:
                        # A handler that outlived a reset (a client that timed
                        # out and walked away) must not decrement the next
                        # test's gauge below zero.
                        if epoch == outer._epoch:
                            outer.in_flight -= 1

                if reply.abort:
                    self._hang_up()
                    return

                payload = reply.raw if reply.raw is not None else reply.body.encode("utf-8")
                self.send_response(reply.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for key, value in reply.headers.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(payload)
                if reply.close_after:
                    self.wfile.flush()
                    self._hang_up()

            def do_GET(self) -> None:  # noqa: N802 - required name
                with outer._lock:
                    outer.stream_requests.append(
                        Captured(
                            method=self.command,
                            path=self.path,
                            headers={k.lower(): v for k, v in self.headers.items()},
                            body=None,
                            socket_id=self.connection.getpeername()[1],
                        )
                    )
                    script = outer.streams.pop(0) if outer.streams else Stream(status=404)
                    outer._live_streams.append(script)

                self.close_connection = True
                self.send_response(script.status)
                if script.status != 200:
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    script.ended.set()
                    return
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.flush()
                script.opened.set()
                try:
                    while True:
                        chunk = script.next_chunk()
                        if chunk is None:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    script.ended.set()

            def _hang_up(self) -> None:
                # Shut down here rather than leaving it to the server loop, so the FIN is on
                # the wire before the test's next request and the race is not left to timing.
                self.close_connection = True
                with contextlib.suppress(OSError):
                    self.connection.shutdown(socket.SHUT_RDWR)

            def log_message(self, *_: Any) -> None:
                """Silence the default stderr access log."""

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._end_streams()
        self._server.shutdown()
        self._server.server_close()

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self._server.server_address[1]}"

    def _end_streams(self) -> None:
        with self._lock:
            live, self._live_streams = self._live_streams, []
            self.streams.clear()
        for script in live:
            script.end()

    def stream(self, status: int = 200) -> Stream:
        """Queue the answer to the next stream GET; unscripted GETs are refused with 404."""
        script = Stream(status)
        with self._lock:
            self.streams.append(script)
        return script

    def reset(self) -> None:
        self._end_streams()
        with self._lock:
            self.stream_requests.clear()
            self.requests.clear()
            self.replies.clear()
            self.in_flight = 0
            self.max_in_flight = 0
            self._epoch += 1

    def expect(self, *replies: Reply) -> None:
        with self._lock:
            self.replies.extend(replies)

    @property
    def bodies(self) -> list[Any]:
        return [r.body for r in self.requests]


def wait_until(predicate: Callable[[], Any], timeout: float = 3.0) -> None:
    """Polls a condition a background thread will make true; fails the test on timeout."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        time.sleep(0.005)


def run_in_fork(child: Callable[[], bool], timeout: float = 10.0) -> int:
    """Runs ``child`` in a forked process and returns its exit code: 0 when it returned True.

    Both sides are bounded. A mutant that breaks postfork leaves the child blocked on its parent's
    socket; an unbounded child outlives the test process mutmut kills on timeout and keeps CI's
    mutation step open (run 46841654510, 2 h 52 m). The alarm is the child's own limit, the SIGKILL
    the parent's fallback.
    """
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child, which coverage does not follow
        code = 1
        # An exception must not carry the child on into the rest of the suite.
        try:
            signal.alarm(max(1, int(timeout)))
            code = 0 if child() else 1
        finally:
            os._exit(code)
    deadline = time.monotonic() + timeout + 5
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.01)


@pytest.fixture(scope="session")
def server() -> Any:
    srv = RecordingServer()
    srv.start()
    yield srv
    srv.stop()


class RecordingLogger:
    """Captures log calls so tests can assert on what an operator would see."""

    def __init__(self) -> None:
        self.calls: dict[str, list[str]] = {
            "debug": [],
            "info": [],
            "warning": [],
            "error": [],
        }
        #: The `extra` mapping passed alongside each message, positionally
        #: matched to `calls`. It used to be swallowed, which meant a test could
        #: not tell "event dropped" from "event dropped, and here is which one" —
        #: and the structured half is the half an operator greps.
        self.context: dict[str, list[dict[str, Any]]] = {
            "debug": [],
            "info": [],
            "warning": [],
            "error": [],
        }

    def _record(self, level: str):
        def log(message: Any, *args: Any, **kwargs: Any) -> None:
            text = str(message)
            if args:
                try:
                    text = text % args
                except Exception:
                    text = f"{text} {args}"
            self.calls[level].append(text)
            extra = kwargs.get("extra")
            self.context[level].append(dict(extra) if isinstance(extra, dict) else {})

        return log

    def __getattr__(self, name: str):
        if name in ("debug", "info", "warning", "error"):
            return self._record(name)
        raise AttributeError(name)

    def has(self, level: str, needle: str) -> bool:
        return any(needle in line for line in self.calls[level])


@pytest.fixture
def logger() -> RecordingLogger:
    return RecordingLogger()


@pytest.fixture
def client(server: RecordingServer, logger: RecordingLogger):
    """Unbatched client pointed at the loopback server."""
    server.reset()
    made: list[Intempt] = []

    def build(**overrides: Any) -> Intempt:
        options: dict[str, Any] = {
            "org": ORG,
            "project": PROJECT,
            "api_key": API_KEY,
            "source_id": SOURCE,
            "host": server.host,
            "scheme": "http",
            "logger": logger,
        }
        options.update(overrides)
        instance = Intempt(**options)
        made.append(instance)
        return instance

    yield build

    for instance in made:
        # Teardown is best effort: a test that already closed the client, or one
        # that left it wedged on purpose, must not fail here instead of where it
        # actually asserted.
        with contextlib.suppress(Exception):
            instance.close()


@pytest.fixture
def batched(client):
    """Client with batching on and the timer effectively disabled."""

    def build(**overrides: Any) -> Intempt:
        batch = overrides.pop(
            "batch",
            BatchOptions(size=10, flush_ms=60_000, max_queue=1_000, flush_on_exit=False),
        )
        return client(batch=batch, **overrides)

    return build


@pytest.fixture(autouse=True)
def _quiet_logging():
    logging.getLogger("intempt").addHandler(logging.NullHandler())
