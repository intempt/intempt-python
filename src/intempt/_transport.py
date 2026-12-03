"""HTTP transport: one connection pool per client, credentials never logged.

Portions derived from mixpanel-python (Apache License 2.0), as recorded in
NOTICE: connection reuse across requests and the response error mapping follow
its Consumer.send. Changed to add a per-request timeout, to distinguish
retryable from non-retryable statuses, and to keep the credential out of every
error surface.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import base64
import contextlib
import email.utils
import http.client
import json
import socket
import threading
import time
from collections.abc import Callable
from typing import Any, NoReturn

from ._config import ResolvedConfig
from ._errors import IntemptApiError, IntemptConfigError
from ._source_token import SourceTokenCredentials

LIB_NAME = "intempt-python"
LIB_HEADER = "X-Intempt-Lib"

#: The flag stream sends a comment heartbeat every 15 s (FlagStreamHandler), so three missed beats
#: mean a dead peer that never sent a FIN; the same bound as intempt-node's STREAM_IDLE_MS.
STREAM_IDLE_S = 45.0


class ApiKeyCredentials:
    """Holds the key and hands out only the encoded header.

    The secret is stored on a private attribute and the class overrides every
    method that would otherwise print it. Python has no true private state, so
    this is a guardrail rather than a wall — but it stops the credential landing
    in a traceback, a log line or a debugger repr, which is where it actually
    leaks.
    """

    __slots__ = ("_header", "_prefix")

    def __init__(self, api_key: str) -> None:
        if not isinstance(api_key, str) or "." not in api_key:
            raise IntemptConfigError('api_key must be a public API key in "<prefix>.<secret>" form')
        prefix, _, secret = api_key.partition(".")
        if not prefix or not secret:
            raise IntemptConfigError('api_key must be a public API key in "<prefix>.<secret>" form')
        encoded = base64.b64encode(f"{prefix}:{secret}".encode()).decode()
        self._header = f"Basic {encoded}"
        self._prefix = prefix

    def authorization_header(self) -> str:
        return self._header

    @property
    def prefix(self) -> str:
        """The public half, safe to log; it is what tells an operator which key was refused."""
        return self._prefix

    def __repr__(self) -> str:
        return f"ApiKeyCredentials(prefix={self._prefix!r}, secret=<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:  # pragma: no cover - pickling a credential is a mistake
        raise TypeError("ApiKeyCredentials is not serialisable")


def parse_retry_after(value: str | None) -> int | None:
    """Seconds or an HTTP-date, in milliseconds. None when unusable.

    A negative or unparseable value yields None rather than a negative wait,
    which would mean no wait at all.
    """
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            # Raises on an unparseable value rather than returning None, which
            # an earlier version of this assumed. An unusable Retry-After must
            # be ignored, never propagated as a crash from an error path.
            parsed = email.utils.parsedate_to_datetime(value)
        except (ValueError, TypeError):
            return None
        if parsed is None:  # pragma: no cover - older interpreters
            return None
        delta_ms = int(parsed.timestamp() * 1000 - time.time() * 1000)
        return max(0, delta_ms)
    if seconds != seconds or seconds in (float("inf"), float("-inf")) or seconds < 0:
        return None
    return int(seconds * 1000)


class Transport:
    """Owns the connection pool. One instance per client."""

    def __init__(
        self, config: ResolvedConfig, credentials: ApiKeyCredentials | SourceTokenCredentials
    ) -> None:
        self._config = config
        self._credentials = credentials
        self._lock = threading.Lock()
        self._idle: list[http.client.HTTPConnection] = []
        self._semaphore = threading.BoundedSemaphore(max(1, config.max_concurrent_requests))
        self._closed = False

    def set_config(self, config: ResolvedConfig) -> None:
        with self._lock:
            reconnect = (
                config.host != self._config.host
                or config.port != self._config.port
                or config.scheme != self._config.scheme
            )
            resize = config.max_concurrent_requests != self._config.max_concurrent_requests
            self._config = config
            if reconnect:
                self._drop_idle()
            if resize:
                self._semaphore = threading.BoundedSemaphore(max(1, config.max_concurrent_requests))

    def _drop_idle(self) -> None:
        for conn in self._idle:
            _close_quietly(conn)
        self._idle.clear()

    def postfork(self) -> None:
        """Forget the parent's pooled sockets in a forked child, without closing them.

        They are the parent's too: a request on one interleaves with the parent's on the same
        socket. Not closed, because the parent is still using them. The lock is new because a
        thread that held it at the fork does not exist in the child to release it.
        """
        self._lock = threading.Lock()
        self._idle = []
        self._semaphore = threading.BoundedSemaphore(max(1, self._config.max_concurrent_requests))

    def _checkout(self, config: ResolvedConfig, timeout: float) -> http.client.HTTPConnection:
        with self._lock:
            if self._closed:
                raise IntemptApiError("client is closed")
            if config.keep_alive and self._idle:
                conn = self._idle.pop()
                # A pooled socket keeps the timeout of the request that last used it, and a 2 s
                # flag read must not leave tracking's next send with 2 s.
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                return conn
        return self._new_connection(config, timeout)

    @staticmethod
    def _new_connection(config: ResolvedConfig, timeout: float) -> http.client.HTTPConnection:
        cls = (
            http.client.HTTPSConnection if config.scheme == "https" else http.client.HTTPConnection
        )
        return cls(config.host, config.port, timeout=timeout)

    def _checkin(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            if self._closed:
                _close_quietly(conn)
                return
            self._idle.append(conn)

    def _connect(self, conn: http.client.HTTPConnection) -> None:
        """Connect before writing, so a failure here is known to be never-reached."""
        try:
            conn.connect()
        except OSError as exc:
            _close_quietly(conn)
            raise IntemptApiError(
                str(exc) or type(exc).__name__,
                cause=exc,
                reached=False,
                timed_out=isinstance(exc, socket.timeout),
            ) from exc

    @staticmethod
    def _exchange(
        conn: http.client.HTTPConnection, path: str, payload: bytes, headers: dict[str, str]
    ) -> http.client.HTTPResponse:
        conn.request("POST", path, body=payload, headers=headers)
        return conn.getresponse()

    def post(self, path: str, body: Any, *, timeout: float | None = None) -> Any:
        """POST JSON, return the decoded body. Raises IntemptApiError on failure.

        ``timeout`` replaces the configured one for this request and also bounds the wait for a
        free request slot: with ``max_concurrent_requests=1`` a flag read queued behind a slow
        write would otherwise wait out the write's whole timeout.
        """
        payload = json.dumps(body, default=_json_default).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Content-Length": str(len(payload)),
            "Authorization": self._credentials.authorization_header(),
            LIB_HEADER: f"{LIB_NAME}/{_version()}",
            "Connection": "keep-alive" if self._config.keep_alive else "close",
        }

        if self._config.debug:
            self._config.logger.debug("[intempt] POST %s", path)

        semaphore = self._semaphore
        if timeout is None:
            semaphore.acquire()
        elif not semaphore.acquire(timeout=timeout):
            raise IntemptApiError(
                f"no request slot free within {timeout}s", reached=False, timed_out=True
            )
        try:
            with self._lock:
                config = self._config
            effective = config.timeout if timeout is None else timeout
            conn = self._checkout(config, effective)
            reused = conn.sock is not None
            if not reused:
                self._connect(conn)
            try:
                try:
                    response = self._exchange(conn, path, payload, headers)
                except ConnectionError:
                    # R5: on a pooled socket this is the server having reaped it while idle, so
                    # the write never reached a live peer. Reconnect once at once, as urllib3,
                    # undici and Java's HttpClient do. Not on a fresh socket: there the same
                    # error comes after a write a live server may hold, and a resend duplicates.
                    if not reused:
                        raise
                    _close_quietly(conn)
                    conn = self._new_connection(config, effective)
                    self._connect(conn)
                    response = self._exchange(conn, path, payload, headers)
                raw = response.read().decode("utf-8", errors="replace")
                status = response.status
                retry_after = parse_retry_after(response.getheader("Retry-After"))
            except socket.timeout as exc:
                _close_quietly(conn)
                raise IntemptApiError(
                    f"request timed out after {effective}s", cause=exc, timed_out=True
                ) from exc
            except (http.client.HTTPException, OSError) as exc:
                # A pooled connection the server already closed raises here on
                # the next use. Drop it so the retry gets a fresh socket rather
                # than failing again on the same dead one.
                _close_quietly(conn)
                raise IntemptApiError(str(exc) or type(exc).__name__, cause=exc) from exc

            if config.keep_alive:
                self._checkin(conn)
            else:
                _close_quietly(conn)
        finally:
            semaphore.release()

        if status < 200 or status >= 300:
            raise IntemptApiError(
                f"Intempt API responded {status}",
                status=status,
                body=raw,
                retry_after_ms=retry_after,
            )

        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            # A gateway can answer 200 with an HTML error page. That is a
            # successful HTTP exchange carrying a body we cannot parse, not a
            # failure to report.
            return raw

    def open_stream(
        self,
        path: str,
        on_open: Callable[[], None],
        on_message: Callable[[str, str], None],
        on_close: Callable[[], None],
    ) -> StreamHandle:
        """GET a server-sent-event stream on its own connection and daemon thread.

        Outside the pool and the request slots: a stream holds its connection for as long as it is
        open, and with ``max_concurrent_requests=1`` a pooled one would block every other request.
        ``on_close`` fires once when the stream ends on its own (refused, ended, idle past
        STREAM_IDLE_S, or a network error); ``StreamHandle.close()`` ends it without firing it.
        """
        with self._lock:
            config = self._config
        headers = {
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
            "Authorization": self._credentials.authorization_header(),
            LIB_HEADER: f"{LIB_NAME}/{_version()}",
        }
        conn = self._new_connection(config, STREAM_IDLE_S)
        handle = StreamHandle(conn, path, headers, config.logger, on_open, on_message, on_close)
        threading.Thread(target=handle.run, name="intempt-flag-stream", daemon=True).start()
        return handle

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._drop_idle()


class StreamHandle:
    """One open stream. The reader runs on its own thread; ``close()`` may come from any other."""

    def __init__(
        self,
        conn: http.client.HTTPConnection,
        path: str,
        headers: dict[str, str],
        logger: Any,
        on_open: Callable[[], None],
        on_message: Callable[[str, str], None],
        on_close: Callable[[], None],
    ) -> None:
        self._conn = conn
        self._path = path
        self._headers = headers
        self._logger = logger
        self._on_open = on_open
        self._on_message = on_message
        self._on_close = on_close
        self._lock = threading.Lock()
        self._finished = False
        self._sock: socket.socket | None = None

    def close(self) -> None:
        self._finish(notify=False)

    def _finish(self, *, notify: bool) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
        # shutdown() before close(): close() alone does not wake a reader blocked in recv on
        # another thread. The socket kept at connect, not conn.sock: getresponse() drops conn.sock
        # for a response that ends with the connection, which an event stream always does.
        sock = self._sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        _close_quietly(self._conn)
        if notify:
            self._on_close()

    def run(self) -> None:
        try:
            self._conn.connect()
            with self._lock:
                self._sock = self._conn.sock
                closed = self._finished
            if closed:
                _close_quietly(self._conn)
                return
            self._conn.request("GET", self._path, headers=self._headers)
            response = self._conn.getresponse()
            if response.status != 200:
                self._logger.debug("[intempt] flag stream refused with %s", response.status)
                return
            self._on_open()
            self._read(response)
        except Exception:
            # Every way a stream ends is the same to the caller: closed, reconnect later.
            pass
        finally:
            self._finish(notify=True)

    def _read(self, response: http.client.HTTPResponse) -> None:
        event = ""
        data: list[str] = []
        while not self._finished:
            raw = response.readline()
            if not raw:
                return
            line = raw.decode("utf-8", errors="replace").rstrip("\n").rstrip("\r")
            if line == "":
                if data:
                    self._dispatch(event or "message", "\n".join(data))
                event = ""
                data = []
            elif line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                value = line[5:]
                data.append(value[1:] if value.startswith(" ") else value)

    def _dispatch(self, event: str, data: str) -> None:
        try:
            self._on_message(event, data)
        except Exception:
            self._logger.error("[intempt] flag stream handler raised", exc_info=True)


def _close_quietly(conn: http.client.HTTPConnection) -> None:
    # Best effort: a socket the peer already dropped raises here, and there is
    # nothing useful to do about it while tearing down.
    with contextlib.suppress(Exception):
        conn.close()


def _json_default(value: Any) -> Any:
    import datetime as _dt

    # Matches the Swift/JS/Node/RN wire format, so a property reads the same
    # whichever SDK sent it. Naive means UTC, as in ensure_timestamp; a date is
    # midnight UTC. datetime subclasses date, so it must be tested first.
    if isinstance(value, _dt.datetime):
        if value.tzinfo:
            value = value.astimezone(_dt.timezone.utc).replace(tzinfo=None)
        return value.isoformat(timespec="milliseconds") + "Z"
    if isinstance(value, _dt.date):
        return f"{value.isoformat()}T00:00:00.000Z"
    if isinstance(value, (set, frozenset)):
        return list(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serialisable")


def _version() -> str:
    from . import __version__

    return __version__
