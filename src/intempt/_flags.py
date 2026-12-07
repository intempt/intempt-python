"""Feature flags over ``POST /v1/choose`` (C-7.2b SL-P3; plan.md Decisions 6 Dec 18, 30).

A flag read is one ``/v1/choose`` with ``names: [key]`` and ``exposure: false``; the value is read
from the answer's ``flags`` map by ``_parse_flag``, the ONLY place that knows the answer's shape.
The shape (``flags: {key: {value, valueType, variationId, variant}}``) is UNVERIFIED until
audience-service builds it (NSDK-5-N1). The exposure is queued when the value is read, never on
fetch. There is no stream, no ``/flags/*`` call and no local rule engine.

Imports only the shared core (config, transport, errors, util, exposure); tracking never imports
this module and this module never imports tracking (F33). ``tests/test_flag_module.py`` pins that.

The cross-SDK rules that shape it (``intempt-swift/docs/SDK-API-CONTRACT.md``, PLAN-ROWS F6, F15,
F30, S11):

1. ``default_value`` is REQUIRED. It is what a caller receives on a network failure, a timeout, an
   unknown key or a malformed answer.
2. No flag read raises for a runtime problem or a caller mistake (S11). A bad key, an unusable
   context or a wrong-typed value returns the default with ``reason="error"`` and an OpenFeature
   ``error_code``, and is logged once per key so a typo stays visible. A closed client still raises.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import json
import math
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ._config import ResolvedConfig
from ._errors import IntemptApiError
from ._exposure import ExposureQueue
from ._transport import Transport
from ._util import identification, visitor_headers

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

IDENTITY_REQUIREMENT = "context needs a user_id"

#: F15: the last-known value is served when a read fails, for up to a day; at most CACHE_MAX
#: entries per client, oldest dropped.
CACHE_TTL_S = 24 * 60 * 60
CACHE_MAX = 10_000

_WARNED_MAX = 1_000

#: Failures the service may recover from. Not a 400/404 (the request or the flag is wrong, and a
#: deleted flag must stop serving) and not a 401/403 (a misconfigured token is not an outage).
_FALLBACK_KINDS = frozenset({"timeout", "network", "server", "parse"})


@dataclass(frozen=True)
class FlagContext:
    """Who is being evaluated. One stable identifier the caller holds constant.

    ``profile_id`` is the anonymous/device identifier; a read still needs a ``user_id`` (as
    intempt-node's). ``session_id`` is recorded on the flag's exposure. It is never an identifier:
    a context with only a ``session_id`` returns the default.

    There is no ``account_id``: ``Identification`` carries ``profileId``/``userId`` and nothing
    else, so a value set here would be silently dropped rather than used.
    """

    user_id: str | None = None
    profile_id: str | None = None
    session_id: str | None = None


def _present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _session(context: FlagContext) -> str | None:
    value = context.session_id
    return value.strip() or None if isinstance(value, str) else None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _int_or_none(value: Any) -> int | None:
    return value if _is_int(value) else None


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


def _parse_flag(reply: Any, key: str) -> Mapping[str, Any] | None:
    """The one function that knows where a flag sits in a choose answer."""
    flags = reply.get("flags") if isinstance(reply, dict) else None
    entry = flags.get(key) if isinstance(flags, dict) else None
    return entry if isinstance(entry, dict) else None


@dataclass
class _Entry:
    flag: Mapping[str, Any]
    at: float


def _cache_key(key: str, context: FlagContext) -> str:
    return json.dumps([key, context.user_id])


class FlagMap(Mapping[str, Any]):
    """``all_flags``: every flag returned for this person, and the exposure of what is read.

    The fetch records nothing (``exposure: false``), so the map reports it: the first read of each
    served key queues one exposure for this map, sent in the background. A read is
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


class Flags:
    """The flag evaluator behind ``Intempt``'s flag methods."""

    def __init__(
        self,
        transport: Transport,
        config: Callable[[], ResolvedConfig],
        exposures: ExposureQueue,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._transport = transport
        self._config = config
        self._exposures = exposures
        self._clock = clock
        self._cache_max = CACHE_MAX
        self._lock = threading.Lock()
        self._cache: dict[str, _Entry] = {}
        self._warned: set[str] = set()
        self._auth_logged = False

    def postfork(self) -> None:
        self._lock = threading.Lock()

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

        cache_id = _cache_key(key, context)
        reply, error = self._fetch(context, [key], key)
        if error is not None:
            cached = self._recall(cache_id) if error.kind in _FALLBACK_KINDS else None
            if cached is not None:
                return self._typed_read(key, cached, default, "cached")
            return FlagDetail(default, "error", error, error_code="GENERAL")
        flag = _parse_flag(reply, key)
        if flag is None:
            self._forget(cache_id)
            return FlagDetail(default, "error", error_code="FLAG_NOT_FOUND")
        if flag.get("value") is None:
            # Off, killed or not targeted: forgotten, so an outage cannot serve the old value.
            self._forget(cache_id)
        else:
            self._remember(cache_id, flag)
            variation_id = flag.get("variationId")
            if not disable_exposure and (vid := _int_or_none(variation_id)) is not None:
                self._expose(context, key, vid)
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
            return FlagMap({}, {}, lambda key, vid: None)
        reply, _ = self._fetch(context, None, None)
        flags = reply.get("flags") if isinstance(reply, dict) else None
        values: dict[str, Any] = {}
        served: dict[str, int] = {}
        for key in flags if isinstance(flags, dict) else ():
            flag = _parse_flag(reply, key)
            if flag is None or not key:
                continue
            value = flag.get("value")
            values[key] = value
            variation_id = flag.get("variationId")
            # Nothing served, or no variation named: there is no exposure the server could record.
            if value is not None and (vid := _int_or_none(variation_id)) is not None:
                served[key] = vid
        return FlagMap(values, served, lambda key, vid: self._expose(context, key, vid))

    # -- cache --------------------------------------------------------------

    def _remember(self, cache_id: str, flag: Mapping[str, Any]) -> None:
        """Re-inserted on every write so dict order is age order and the first key the oldest."""
        with self._lock:
            self._cache.pop(cache_id, None)
            self._cache[cache_id] = _Entry(flag, self._clock())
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

    # -- exposure -----------------------------------------------------------

    def _expose(self, context: FlagContext, key: str, variation_id: int) -> None:
        self._exposures.add(
            identification(context), _session(context), {"key": key, "variationId": variation_id}
        )

    # -- requests -----------------------------------------------------------

    def _answerable(self, context: Any, key: str | None) -> bool:
        """Checked here so the caller is told why, once per key, instead of a 400 per call."""
        if isinstance(context, FlagContext) and _present(context.user_id):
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

    def _fetch(
        self, context: FlagContext, names: list[str] | None, error_key: str | None
    ) -> tuple[Any, FlagError | None]:
        """One ``/v1/choose``. ``device`` is load-bearing: a null device is the SQL predicate "0"
        server-side, false for every row. Without ``names`` the answer holds every flag."""
        config = self._config()
        body = {
            "identification": identification(context),
            "names": names,
            "device": "all",
            "sessionId": _session(context),
            "exposure": False,
        }
        body = {k: v for k, v in body.items() if v is not None}
        try:
            reply = self._transport.post(
                config.gateway_path("choose"),
                body,
                timeout=config.flag_timeout,
                headers=visitor_headers(body["identification"]),
            )
        except Exception as exc:
            return None, self._failed(classify(error_key, exc))
        if not isinstance(reply, dict):
            return None, self._failed(FlagError(key=error_key, kind="parse"))
        return reply, None

    def _failed(self, error: FlagError) -> FlagError:
        """A 401/403 is a misconfigured token that every later read repeats, so it is loud once
        per client and quiet after, instead of one warning per request operators learn to
        filter."""
        config = self._config()
        logger = config.logger
        if error.kind == "auth" and not self._auth_logged:
            self._auth_logged = True
            logger.error(
                "[intempt] flag evaluation refused with %s: check the source token; "
                "serving defaults",
                error.status,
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
