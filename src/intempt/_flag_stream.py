"""The one ``/flags/stream`` connection per process (F15, contract C2).

Reconnects with a backoff of 1 s doubling to 60 s, reset by a successful open. Imports nothing
from the SDK: the opener and the scheduler are handed in, so the flag module owns the transport
and a test owns time.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Protocol

BACKOFF_START_S = 1
BACKOFF_MAX_S = 60

EVENT = "flags_changed"


class Handle(Protocol):
    def close(self) -> None: ...


class Cancellable(Protocol):
    def cancel(self) -> None: ...


Opener = Callable[
    [Callable[[], None], Callable[[str, str], None], Callable[[], None]],
    Handle,
]
Scheduler = Callable[[float, Callable[[], None]], Cancellable]


def daemon_timer(delay: float, fn: Callable[[], None]) -> Cancellable:
    """A daemon timer: a pending reconnect never keeps the process alive."""
    timer = threading.Timer(delay, fn)
    timer.daemon = True
    timer.start()
    return timer


def keys_of(data: str) -> list[str]:
    """The keys an event names; ``[]`` means "drop every entry".

    A malformed event cannot be trusted to name its keys, so it reads as "everything changed".
    """
    try:
        keys = json.loads(data).get("keys")
    except (ValueError, AttributeError):
        return []
    if isinstance(keys, list) and all(isinstance(k, str) for k in keys):
        return keys
    return []


class FlagStream:
    """Connection state for the stream. Callbacks into the flag cache run outside this lock."""

    def __init__(
        self,
        *,
        open_stream: Opener,
        on_change: Callable[[list[str]], None],
        on_state: Callable[[bool], None],
        schedule: Scheduler = daemon_timer,
    ) -> None:
        self._open = open_stream
        self._on_change = on_change
        self._on_state = on_state
        self._schedule = schedule
        self._lock = threading.RLock()
        self._token: object | None = None
        self._handle: Handle | None = None
        self._timer: Cancellable | None = None
        self._delay: float = BACKOFF_START_S
        self._connected = False
        self._closed = False

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        with self._lock:
            if self._closed or self._token is not None or self._timer is not None:
                return
            self._connect()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._timer is not None:
                self._timer.cancel()
            self._timer = None
            handle, self._handle, self._token = self._handle, None, None
            changed = self._set_connected(False)
        if handle is not None:
            handle.close()
        self._announce(changed, False)

    def reset_after_fork(self) -> None:
        """Forget the parent's connection in a forked child.

        Its reader thread did not survive the fork, so it would never report the drop, and its
        socket is still the parent's, so it is abandoned rather than closed. The lock is new
        because a thread that held it at the fork does not exist here to release it.
        """
        self._lock = threading.RLock()
        self._token = None
        self._handle = None
        self._timer = None
        self._delay = BACKOFF_START_S
        self._connected = False

    def _connect(self) -> None:
        token = object()
        self._token = token
        handle = self._open(
            lambda: self._opened(token),
            lambda event, data: self._message(token, event, data),
            lambda: self._ended(token),
        )
        if self._token is token:
            self._handle = handle

    def _opened(self, token: object) -> None:
        with self._lock:
            if token is not self._token:
                return
            self._delay = BACKOFF_START_S
            changed = self._set_connected(True)
        self._announce(changed, True)

    def _message(self, token: object, event: str, data: str) -> None:
        if token is not self._token or event != EVENT:
            return
        self._on_change(keys_of(data))

    def _ended(self, token: object) -> None:
        with self._lock:
            if token is not self._token:
                return
            self._token = None
            self._handle = None
            changed = self._set_connected(False)
            if not self._closed:
                self._timer = self._schedule(self._delay, self._reconnect)
                self._delay = min(self._delay * 2, BACKOFF_MAX_S)
        self._announce(changed, False)

    def _reconnect(self) -> None:
        with self._lock:
            self._timer = None
            if self._closed:
                return
            self._connect()

    def _set_connected(self, connected: bool) -> bool:
        if self._connected == connected:
            return False
        self._connected = connected
        return True

    def _announce(self, changed: bool, connected: bool) -> None:
        if changed:
            self._on_state(connected)
