"""Exposures recorded when code reads a variant or flag value, sent in batches to
``POST /v1/expose`` (C-5.7; plan.md Decisions 6 Dec 18, 24).

Fire-and-forget: a lost exposure costs one data point and never a value, a raise or a wait for the
reader. Every post runs on one daemon thread, so a read never waits on the network, not even the
read that fills a batch. Imports only the shared core, so the flags-only client reaches no tracking
module through it (F33).

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import contextlib
import json
import queue
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from ._config import ResolvedConfig
from ._errors import IntemptApiError
from ._transport import Transport
from ._util import compact, visitor_headers

#: C-5.7: one ``POST /v1/expose`` carries 1..100 items.
MAX_BATCH = 100
DEFAULT_INTERVAL_S = 1.0
#: Batches waiting for the sender thread. Past this they are dropped: a lost exposure costs one
#: data point, an unbounded queue behind a dead gateway costs memory.
_PENDING_MAX = 1_000

Group = tuple[dict[str, Any], "str | None", list[dict[str, Any]]]


class ExposureQueue:
    def __init__(
        self,
        transport: Transport,
        config: Callable[[], ResolvedConfig],
        *,
        interval: float = DEFAULT_INTERVAL_S,
    ) -> None:
        self._transport = transport
        self._config = config
        self._interval = interval
        self._lock = threading.Lock()
        self._groups: dict[str, Group] = {}
        self._timer: threading.Timer | None = None
        self._pending: queue.Queue[Group | None] = queue.Queue(_PENDING_MAX)
        self._thread: threading.Thread | None = None
        self._closed = False
        self._closing = False
        self._warned = False

    def add(
        self, identification: Mapping[str, Any], session_id: str | None, item: Mapping[str, Any]
    ) -> None:
        full: Group | None = None
        with self._lock:
            if self._closed:
                return
            group_id = json.dumps([identification, session_id], sort_keys=True)
            group = self._groups.get(group_id)
            if group is None:
                group = (dict(identification), session_id, [])
                self._groups[group_id] = group
            group[2].append(dict(item))
            if len(group[2]) >= MAX_BATCH:
                del self._groups[group_id]
                full = group
            self._arm()
        if full is not None:
            self._submit(full)

    def flush(self) -> None:
        """Send everything queued and wait for it, bounded by one flag timeout."""
        with self._lock:
            groups = list(self._groups.values())
            self._groups.clear()
            self._cancel_timer()
        for group in groups:
            self._submit(group)
        self._drain()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closing = True
        self.flush()
        with self._lock:
            self._closed = True
        with contextlib.suppress(queue.Full):
            self._pending.put_nowait(None)

    def postfork(self) -> None:
        """Queued items belong to the parent, which sends them; a child that kept them would send
        them twice. The lock and the thread are new because neither survives a fork."""
        self._lock = threading.Lock()
        self._groups = {}
        self._timer = None
        self._pending = queue.Queue(_PENDING_MAX)
        self._thread = None

    def _arm(self) -> None:
        if self._timer is not None:
            return
        timer = threading.Timer(self._interval, self._on_timer)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _on_timer(self) -> None:
        with self._lock:
            self._timer = None
            groups = list(self._groups.values())
            self._groups.clear()
        for group in groups:
            self._submit(group)

    def _submit(self, group: Group) -> None:
        identification, session_id, items = group
        if len(items) > MAX_BATCH:
            # A requeued batch merged with newer adds can pass the C-5.7 cap.
            for start in range(0, len(items), MAX_BATCH):
                self._submit((identification, session_id, items[start : start + MAX_BATCH]))
            return
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, args=(self._pending,), name="intempt-expose", daemon=True
                )
                self._thread.start()
            pending = self._pending
        try:
            pending.put_nowait(group)
        except queue.Full:
            self._warn("the exposure queue is full; dropping exposures")

    def _drain(self) -> None:
        pending = self._pending
        deadline = time.monotonic() + self._config().flag_timeout + 1.0
        with pending.all_tasks_done:
            while pending.unfinished_tasks:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                pending.all_tasks_done.wait(remaining)

    def _run(self, pending: queue.Queue[Group | None]) -> None:
        while True:
            group = pending.get()
            try:
                if group is None:
                    return
                self._send(group)
            finally:
                pending.task_done()

    def _send(self, group: Group) -> None:
        identification, session_id, items = group
        body = compact(
            {"identification": identification, "sessionId": session_id, "exposures": items}
        )
        config = self._config()
        try:
            self._transport.post(
                config.gateway_path("expose"),
                body,
                timeout=config.flag_timeout,
                headers=visitor_headers(identification),
            )
        except Exception as exc:
            # No byte of the request left the machine, so a resend cannot duplicate; a reached or
            # ambiguous failure stays dropped (Beso, 2026-12-08).
            if isinstance(exc, IntemptApiError) and not exc.reached and self._requeue(group):
                return
            status = exc.status if isinstance(exc, IntemptApiError) else None
            self._warn(f"exposures were not recorded ({status or 'network'})")

    def _requeue(self, group: Group) -> bool:
        identification, session_id, items = group
        with self._lock:
            if self._closing or self._closed:
                return False
            group_id = json.dumps([identification, session_id], sort_keys=True)
            queued = self._groups.get(group_id)
            if queued is None:
                self._groups[group_id] = group
            else:
                queued[2][:0] = items
            self._arm()
        return True

    def _warn(self, message: str) -> None:
        if self._warned:
            return
        self._warned = True
        self._config().logger.warning("[intempt] %s; further failures are not logged", message)
