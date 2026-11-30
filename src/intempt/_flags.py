"""Feature flags over the audience-service flag routes (F32), with intempt-node as the reference.

Imports only the shared core (config, transport, errors, util) and the stream; tracking never
imports this module and this module never imports tracking (F33). ``tests/test_flag_module.py``
pins that.

The cross-SDK rules that shape it (``intempt-swift/docs/SDK-API-CONTRACT.md``, PLAN-ROWS F6, F15,
F30, F32, S11):

1. ``default_value`` is REQUIRED. It is what a caller receives on a network failure, a timeout, an
   unknown key or a malformed answer.
2. No flag read raises for a runtime problem or a caller mistake (S11). A bad key, an unusable
   context or a wrong-typed value returns the default with ``reason="error"`` and an OpenFeature
   ``error_code``, and is logged once per key so a typo stays visible. A closed client still raises.
3. Evaluation is REMOTE only. There is no local rule engine and no flag store to poll.

A flag is never read through ``/optimization/choose-api`` (D20): that route serves experiments and
personalizations, read by ``Intempt.choose()``. Once audience-service stops serving flags there, a
read through it would return only the default.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import contextlib
import json
import math
import queue
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ._config import ResolvedConfig
from ._errors import IntemptApiError
from ._flag_stream import FlagStream, Scheduler, daemon_timer
from ._transport import Transport
from ._util import compact

#: Why a read returned what it did: the server's reason passed through unmapped (F6) --
#: ``targeted``, ``not_targeted``, ``not_in_rollout``, ``off``, ``killed``, ``not_client_side`` --
#: or ``error`` when the read failed, or ``cached`` when a failed read served the last-known value.
#: A plain ``str``, so a reason the server adds later reaches the caller.
FlagReason = str
FlagErrorKind = Literal["auth", "bad_request", "server", "timeout", "network", "parse"]
FlagErrorCode = Literal["FLAG_NOT_FOUND", "TYPE_MISMATCH", "TARGETING_KEY_MISSING", "GENERAL"]

#: An answer without a reason (an older server, F6 #4) reads ``off``, as every answer did before.
UNANSWERED: FlagReason = "off"

#: The platform's own key pattern (``FlagEvaluateRequest.key``), tightened to ``+`` because a blank
#: key is refused first. Applied with ``fullmatch``: ``$`` alone also matches before a trailing
#: newline.
KEY_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")

#: The flag routes take choose-api's ``Identification`` and answer 400 unless it names a visitor.
IDENTITY_REQUIREMENT = (
    "context needs either user_id, or profile_id together with a source_id configured on the client"
)

#: F15: the last-known value is served when a read fails, for up to a day. While the stream is
#: connected an answer younger than FRESH_TTL_S is served without asking, because the stream drops
#: a changed key at once. At most CACHE_MAX entries per client, oldest dropped.
CACHE_TTL_S = 24 * 60 * 60
FRESH_TTL_S = 60
CACHE_MAX = 10_000

_WARNED_MAX = 1_000
#: Exposures waiting for the one sender thread. Past this they are dropped: a lost exposure costs
#: one data point, an unbounded queue behind a dead service costs memory.
_EXPOSE_QUEUE_MAX = 1_000

_EVALUATE = "/flags/evaluate"
_ALL = "/flags/all"
_EXPOSE = "/flags/expose"
_STREAM = "/flags/stream"

#: Failures the service may recover from. Not a 400/404 (the request or the flag is wrong, and a
#: deleted flag must stop serving) and not a 401/403 (a misconfigured key is not an outage).
_FALLBACK_KINDS = frozenset({"timeout", "network", "server", "parse"})


@dataclass(frozen=True)
class FlagContext:
    """Who is being evaluated. One stable identifier the caller holds constant.

    ``profile_id`` is the anonymous/device identifier, paired with the client's ``source_id``.
    When it is present with a source id it is the identifier the platform buckets on and
    ``user_id`` is ignored, so a caller that sometimes passes it re-buckets people: pass ONE
    identifier and hold it constant.

    ``session_id`` is recorded on the flag's exposure (``/flags/evaluate`` and ``/flags/expose``).
    It is never an identifier: a context with only a ``session_id`` returns the default.

    There is no ``account_id``: ``Identification`` carries ``sourceId``/``profileId``/``userId``
    and nothing else, so a value set here would be silently dropped rather than used.
    """

    user_id: str | None = None
    profile_id: str | None = None
    session_id: str | None = None

    def has_identity(self, source_id: str | None) -> bool:
        """A non-blank ``user_id``, or a non-blank ``profile_id`` with a configured source id."""
        if _present(self.user_id):
            return True
        return _present(self.profile_id) and _present(source_id)


def _present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _session(context: FlagContext) -> str | None:
    value = context.session_id
    return value.strip() or None if isinstance(value, str) else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class FlagError:
    """Why a read fell back to the default (INT-7454). ``key`` is None for ``all_flags``."""

    key: str | None
    kind: FlagErrorKind
    status: int | None = None


@dataclass(frozen=True)
class FlagDetail:
    """A value and why it was returned.

    ``variation_id``, ``value_type``, ``rule`` (the matched rule's 1-based position) and
    ``variant`` are the server's answer fields, absent when it did not send them. ``error`` is set
    only when the read itself failed; ``error_code`` whenever ``reason`` is ``error``.
    """

    value: Any
    reason: FlagReason
    error: FlagError | None = None
    error_code: FlagErrorCode | None = None
    variation_id: int | None = None
    value_type: str | None = None
    rule: int | None = None
    variant: str | None = None


def classify(key: str | None, exc: BaseException) -> FlagError:
    """The same kinds in every SDK (CONTRACT-R2 S3).

    408 is the gateway's timeout and 429 the service's capacity: neither is the caller's
    malformed request, and both may recover, so both may fall back to a cached value.
    """
    status = exc.status if isinstance(exc, IntemptApiError) else None
    if status is None:
        timed_out = (isinstance(exc, IntemptApiError) and exc.timed_out) or isinstance(
            exc, (socket.timeout, TimeoutError)
        )
        return FlagError(key=key, kind="timeout" if timed_out else "network")
    if status in (401, 403):
        return FlagError(key=key, kind="auth", status=status)
    if status == 408:
        return FlagError(key=key, kind="timeout", status=status)
    if status == 429 or status >= 500:
        return FlagError(key=key, kind="server", status=status)
    return FlagError(key=key, kind="bad_request", status=status)


def _answer(flag: Mapping[str, Any]) -> dict[str, Any]:
    """The answer fields of a ``FlagValue``; a field of the wrong type is dropped, not trusted."""
    reason = flag.get("reason")
    variation_id = flag.get("variationId")
    value_type = flag.get("valueType")
    rule = flag.get("rule")
    variant = flag.get("variant")
    return {
        "reason": reason if isinstance(reason, str) and reason != "" else UNANSWERED,
        "variation_id": variation_id if _is_int(variation_id) else None,
        "value_type": value_type if isinstance(value_type, str) else None,
        "rule": rule if _is_int(rule) else None,
        "variant": variant if isinstance(variant, str) else None,
    }


def _expected_type(default: Any) -> str | None:
    """The type a read expects, from its default (F30 #2). ``None`` expects nothing in particular.

    ``bool`` is tested before the numbers because ``bool`` is a subclass of ``int``.
    """
    if isinstance(default, bool):
        return "boolean"
    if isinstance(default, str):
        return "string"
    if isinstance(default, (int, float)):
        return "number"
    return None if default is None else "json"


def _matches(expected: str, value: Any, value_type: str | None) -> bool:
    """The declared ``valueType`` decides when sent (F30 #3); the Python type is checked as well,
    so a malformed answer cannot pass as its declared type. Any JSON value is a ``json`` value.
    """
    if value_type is not None and value_type != expected:
        return False
    if expected == "json":
        return True
    if expected == "number":
        # An int is always finite; math.isfinite(int) converts to float and raises OverflowError
        # for a JSON integer past ~1e308, which would let a flag read throw (S11).
        if _is_int(value):
            return True
        return isinstance(value, float) and math.isfinite(value)
    if expected == "boolean":
        return isinstance(value, bool)
    return isinstance(value, str)


def _typed(flag: Mapping[str, Any], default: Any, reason: str | None = None) -> FlagDetail:
    fields = _answer(flag)
    if reason is not None:
        fields["reason"] = reason
    value = flag.get("value")
    if value is None:
        return FlagDetail(default, **fields)
    expected = _expected_type(default)
    if expected is not None and not _matches(expected, value, fields["value_type"]):
        fields["reason"] = "error"
        return FlagDetail(default, error_code="TYPE_MISMATCH", **fields)
    return FlagDetail(value, **fields)


def _cache_key(key: str, context: FlagContext, source_id: str | None) -> str:
    """The identity the server buckets on: source + profile when both are present, else the user.

    JSON-encoded so no key/id pair can collide with another.
    """
    if _present(context.profile_id) and source_id is not None:
        return json.dumps([key, "profile", source_id, context.profile_id])
    return json.dumps([key, "user", context.user_id])


@dataclass
class _Entry:
    key: str
    flag: Mapping[str, Any]
    at: float
    #: When the read that produced it began: an answer older than the current connection is stale.
    started: float
    #: False when the stream was down, or dropped the key, while the read was in flight.
    trusted: bool
    #: False for a /flags/all answer, which recorded no exposure: it may serve an unexposed read
    #: but never one that is owed an exposure (D13).
    exposed: bool = True
    #: The session of the exposing read. The key omits it so the 24 h outage fallback stays
    #: shared, so a hit for another session must be refused or its exposure is never recorded.
    session_id: str | None = None


class _Read:
    """A read in flight, so a drop that lands mid-request keeps its answer from being trusted."""

    __slots__ = ("key", "stale")

    def __init__(self, key: str) -> None:
        self.key = key
        self.stale = False


class FlagMap(Mapping[str, Any]):
    """``all_flags``: every flag returned for this person, and the exposure of what is read.

    ``/flags/all`` records nothing (F32 hybrid exposure), so the map reports it: the first read of
    each served key sends ``/flags/expose`` once for this map, in the background. A read is
    ``m[key]``, ``m.get(key)``, or anything that reads every value (``items()``, ``values()``,
    ``dict(m)``, ``==``). Listing keys, ``len`` and ``in`` read nothing and expose nothing.
    Not a ``dict``: ``json.dumps`` needs ``dict(m)``, which exposes every served key.
    """

    def __init__(
        self,
        values: dict[str, Any],
        served: dict[str, int],
        on_read: Callable[[str, int], None],
    ) -> None:
        self._values = values
        self._served = served
        self._on_read = on_read
        self._lock = threading.Lock()

    def __getitem__(self, key: str) -> Any:
        value = self._values[key]
        with self._lock:
            variation_id = self._served.pop(key, None)
        if variation_id is not None:
            self._on_read(key, variation_id)
        return value

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __contains__(self, key: object) -> bool:
        return key in self._values

    def __repr__(self) -> str:
        return f"FlagMap(keys={list(self._values)!r})"


class _Sender:
    """One daemon thread sending exposures, so a read never waits on one.

    Daemon, and bounded, on purpose: a pool's workers are joined at interpreter exit after they
    drain their queue, which behind a dead service is one flag timeout per queued exposure.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue[Callable[[], None] | None] = queue.Queue(_EXPOSE_QUEUE_MAX)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def submit(self, task: Callable[[], None]) -> bool:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="intempt-flag-expose", daemon=True
                )
                self._thread.start()
        try:
            self._queue.put_nowait(task)
        except queue.Full:
            return False
        return True

    def close(self) -> None:
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)

    def _run(self) -> None:
        while True:
            task = self._queue.get()
            if task is None:
                return
            task()


class Flags:
    """The flag evaluator behind ``Intempt``'s flag methods."""

    def __init__(
        self,
        transport: Transport,
        config: Callable[[], ResolvedConfig],
        *,
        clock: Callable[[], float] = time.monotonic,
        schedule: Scheduler = daemon_timer,
    ) -> None:
        self._transport = transport
        self._config = config
        self._clock = clock
        self._cache_max = CACHE_MAX
        self._lock = threading.Lock()
        self._cache: dict[str, _Entry] = {}
        self._pending: set[_Read] = set()
        self._warned: set[str] = set()
        self._auth_logged = False
        self._connected_at = 0.0
        self._stream_events = 0
        self._closed = False
        self._sender = _Sender()
        self._stream = FlagStream(
            open_stream=lambda on_open, on_message, on_close: transport.open_stream(
                config().project_path(_STREAM), on_open, on_message, on_close
            ),
            on_change=self._drop,
            on_state=self._on_state,
            schedule=schedule,
        )

    def close(self) -> None:
        """Ends the stream and the exposure sender; later reads ask the server every time."""
        self._closed = True
        self._stream.close()
        self._sender.close()

    def postfork(self) -> None:
        """Start the per-process state over in a forked child (F15).

        Entries are kept, untrusted: the stream that would have dropped them is the parent's, so
        they serve only as the outage fallback until this process's stream answers again.
        """
        self._lock = threading.Lock()
        self._pending = set()
        self._stream.reset_after_fork()
        self._sender = _Sender()
        for entry in self._cache.values():
            entry.trusted = False

    # -- reads --------------------------------------------------------------

    def detail(
        self, key: Any, context: Any, default: Any, *, disable_exposure: bool = False
    ) -> FlagDetail:
        if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
            self._warn_once(
                f"key:{key!r}",
                f"[intempt] flag key {key!r} is empty or does not match {KEY_PATTERN.pattern} "
                "(the platform's own pattern); returning the default",
            )
            return FlagDetail(default, "error", error_code="FLAG_NOT_FOUND")
        if not self._answerable(context, key):
            return FlagDetail(default, "error", error_code="TARGETING_KEY_MISSING")

        self._stream.start()
        cache_id = _cache_key(key, context, self._config().source_id)
        session = _session(context)
        fresh = self._fresh(cache_id, not disable_exposure, session)
        if fresh is not None:
            return self._typed_read(key, fresh, default)

        read = _Read(key)
        started = self._clock()
        trusted = self._stream.connected
        with self._lock:
            self._pending.add(read)
        try:
            if disable_exposure:
                flag, error = self._unexposed(context, key)
            else:
                flag, error = self._evaluate(context, key)
        finally:
            with self._lock:
                self._pending.discard(read)

        if error is not None:
            cached = self._recall(cache_id) if error.kind in _FALLBACK_KINDS else None
            if cached is not None:
                return self._typed_read(key, cached, default, "cached")
            if error.status == 404:
                # A deleted flag must not come back from the cache during a later outage.
                self._forget(cache_id)
                return FlagDetail(default, "error", error, error_code="FLAG_NOT_FOUND")
            return FlagDetail(default, "error", error, error_code="GENERAL")
        if flag is None:
            # Only a disable_exposure read gets here: /flags/all leaves an unknown key out of its
            # answer where /flags/evaluate would answer 404.
            self._forget(cache_id)
            return FlagDetail(default, "error", error_code="FLAG_NOT_FOUND")
        if flag.get("value") is None:
            # Off, killed or not targeted: forgotten, so an outage cannot serve the old value.
            self._forget(cache_id)
        else:
            self._remember(
                cache_id,
                key,
                flag,
                started,
                trusted and not read.stale,
                not disable_exposure,
                session,
            )
        return self._typed_read(key, flag, default)

    def _typed_read(
        self, key: str, flag: Mapping[str, Any], default: Any, reason: str | None = None
    ) -> FlagDetail:
        detail = _typed(flag, default, reason)
        if detail.error_code == "TYPE_MISMATCH":
            self._warn_once(
                f"type:{key}",
                f'[intempt] flag "{key}" does not hold a {_expected_type(default)} value '
                "(TYPE_MISMATCH); returning the default",
            )
        return detail

    def all(self, context: Any) -> FlagMap:
        if not self._answerable(context, None):
            return self._map({}, {}, {})
        values: dict[str, Any] = {}
        served: dict[str, int] = {}
        flags, _ = self._all(context, None, None)
        for flag in flags:
            key = flag.get("key")
            if not isinstance(key, str) or key == "":
                continue
            value = flag.get("value")
            values[key] = value
            variation_id = flag.get("variationId")
            # Nothing served, or no variation named: there is no exposure the server could record,
            # and /flags/expose requires a variationId.
            if (
                value is not None
                and isinstance(variation_id, int)
                and not isinstance(variation_id, bool)
            ):
                served[key] = variation_id
        return self._map(
            values, served, {**self._request(context), "sessionId": context.session_id}
        )

    def _map(
        self, values: dict[str, Any], served: dict[str, int], request: dict[str, Any]
    ) -> FlagMap:
        return FlagMap(values, served, lambda key, vid: self._expose(request, key, vid))

    # -- cache --------------------------------------------------------------

    def _fresh(
        self, cache_id: str, exposing: bool, session: str | None
    ) -> Mapping[str, Any] | None:
        if not self._stream.connected:
            return None
        with self._lock:
            entry = self._cache.get(cache_id)
            connected_at = self._connected_at
        if entry is None or not entry.trusted:
            return None
        if exposing and (not entry.exposed or entry.session_id != session):
            return None
        if entry.started < connected_at or self._clock() - entry.at > FRESH_TTL_S:
            return None
        return entry.flag

    def _remember(
        self,
        cache_id: str,
        key: str,
        flag: Mapping[str, Any],
        started: float,
        trusted: bool,
        exposed: bool,
        session: str | None,
    ) -> None:
        """Re-inserted on every write so dict order is age order and the first key the oldest."""
        with self._lock:
            self._cache.pop(cache_id, None)
            self._cache[cache_id] = _Entry(
                key, flag, self._clock(), started, trusted, exposed, session
            )
            if len(self._cache) > self._cache_max:
                del self._cache[next(iter(self._cache))]

    def _recall(self, cache_id: str) -> Mapping[str, Any] | None:
        with self._lock:
            entry = self._cache.get(cache_id)
            if entry is None:
                return None
            if self._clock() - entry.at > CACHE_TTL_S:
                del self._cache[cache_id]
                return None
            return entry.flag

    def _forget(self, cache_id: str) -> None:
        with self._lock:
            self._cache.pop(cache_id, None)

    def _drop(self, keys: list[str]) -> None:
        """A ``flags_changed`` event: drop the named keys at once, or everything on ``[]``."""
        with self._lock:
            for read in self._pending:
                if not keys or read.key in keys:
                    read.stale = True
            if not keys:
                self._cache.clear()
            else:
                for cache_id in [i for i, e in self._cache.items() if e.key in keys]:
                    del self._cache[cache_id]
            self._stream_events += 1

    def _on_state(self, connected: bool) -> None:
        with self._lock:
            if connected:
                self._connected_at = self._clock()
            for read in self._pending:
                read.stale = True

    # -- exposure -----------------------------------------------------------

    def _expose(self, request: dict[str, Any], key: str, variation_id: int) -> None:
        """Fire-and-forget: the read has been answered, so a lost exposure costs one data point and
        must never cost the caller a value, a raise or a wait. After ``close()`` nothing is sent.
        """
        if self._closed:
            return

        def send() -> None:
            if self._closed:
                return
            try:
                self._post(_EXPOSE, {**request, "key": key, "variationId": variation_id})
            except Exception as exc:
                error = classify(key, exc)
                status = "" if error.status is None else f" {error.status}"
                self._warn_once(
                    f"expose:{error.kind}",
                    f'[intempt] flag exposure for "{key}" was not recorded ({error.kind}{status}); '
                    f"further {error.kind} failures are not logged",
                )

        if not self._sender.submit(send):
            self._warn_once(
                "expose:full",
                f"[intempt] flag exposure queue is full; dropping exposures (first: {key!r})",
            )

    # -- requests -----------------------------------------------------------

    def _answerable(self, context: Any, key: str | None) -> bool:
        """Checked here so the caller is told why, once per key, instead of a 400 per call."""
        if isinstance(context, FlagContext) and context.has_identity(self._config().source_id):
            return True
        name = "(all_flags)" if key is None else key
        hint = "" if isinstance(context, FlagContext) else "; context must be a FlagContext"
        self._warn_once(
            f"identity:{key}",
            f'[intempt] flag "{name}": {IDENTITY_REQUIREMENT}; returning the default{hint}',
        )
        return False

    def _warn_once(self, warn_id: str, message: str) -> None:
        """Bounded so a stream of distinct bad keys cannot grow memory: when full it starts over,
        and a key seen long ago may warn once more rather than never."""
        with self._lock:
            if warn_id in self._warned:
                return
            if len(self._warned) >= _WARNED_MAX:
                self._warned.clear()
            self._warned.add(warn_id)
        self._config().logger.warning(message)

    def _evaluate(
        self, context: FlagContext, key: str
    ) -> tuple[Mapping[str, Any] | None, FlagError | None]:
        """``/flags/evaluate``: exactly one key; the server records the exposure."""
        try:
            body = self._post(
                _EVALUATE, {**self._request(context), "sessionId": context.session_id, "key": key}
            )
        except Exception as exc:
            return None, self._failed(classify(key, exc))
        if not isinstance(body, dict):
            return None, self._failed(FlagError(key=key, kind="parse"))
        return body, None

    def _unexposed(
        self, context: FlagContext, key: str
    ) -> tuple[Mapping[str, Any] | None, FlagError | None]:
        """``/flags/all`` with one key: evaluates without publishing, for ``disable_exposure``."""
        flags, error = self._all(context, [key], key)
        if error is not None:
            return None, error
        return next((f for f in flags if f.get("key") == key), None), None

    def _all(
        self, context: FlagContext, keys: list[str] | None, error_key: str | None
    ) -> tuple[list[Mapping[str, Any]], FlagError | None]:
        try:
            body = self._post(_ALL, {**self._request(context), "keys": keys})
        except Exception as exc:
            return [], self._failed(classify(error_key, exc))
        flags = body.get("flags") if isinstance(body, dict) else None
        if not isinstance(flags, list):
            return [], self._failed(FlagError(key=error_key, kind="parse"))
        return [f for f in flags if isinstance(f, dict)], None

    def _failed(self, error: FlagError) -> FlagError:
        """A 401/403 is a misconfigured key that every later read repeats, so it is loud once per
        client and quiet after, instead of one warning per request operators learn to filter."""
        config = self._config()
        logger = config.logger
        if error.kind == "auth" and not self._auth_logged:
            self._auth_logged = True
            logger.error(
                "[intempt] flag evaluation refused with %s: check the API key (prefix %s) and "
                "source_id %s; serving defaults",
                error.status,
                config.credentials.prefix,
                config.source_id,
            )
        elif error.kind == "auth":
            logger.debug("[intempt] flag evaluation refused with %s; using defaults", error.status)
        else:
            logger.warning(
                "[intempt] flag evaluation failed (%s), using defaults",
                error.kind,
                extra={"status": error.status},
            )
        hook = config.on_flag_error
        if hook is not None:
            try:
                hook(error)
            except Exception:
                logger.error("[intempt] on_flag_error raised", exc_info=True)
        return error

    def _request(self, context: FlagContext) -> dict[str, Any]:
        """choose-api's ``Identification`` minus ``masterId`` (Beso, 2026-11-20).

        ``device`` is load-bearing: a null device is the SQL predicate "0" server-side, false for
        every row.
        """
        source_id = self._config().source_id
        return {
            "identification": compact(
                {
                    "userId": context.user_id,
                    "profileId": context.profile_id,
                    "sourceId": str(source_id) if source_id else None,
                }
            ),
            "device": "all",
        }

    def _post(self, route: str, body: dict[str, Any]) -> Any:
        config = self._config()
        return self._transport.post(
            config.project_path(route), compact(body), timeout=config.flag_timeout
        )
