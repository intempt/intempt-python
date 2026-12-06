"""Configuration resolution.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from ._errors import IntemptConfigError
from ._source_token import SourceTokenCredentials
from ._util import assert_logger

DEFAULT_HOST = "api.intempt.com"
DEFAULT_TIMEOUT = 10.0
#: S11/D19: a flag or choose read is on a render path, so it falls back as fast as every SDK does;
#: tracking keeps DEFAULT_TIMEOUT.
DEFAULT_FLAG_TIMEOUT = 2.0
DEFAULT_MAX_REQUEST_EVENTS = 50
DEFAULT_MAX_CONCURRENT_REQUESTS = 1

#: Options fixed at construction because the connection pool is built once.
_FIXED = ("token", "batch", "keep_alive")

#: Credentials and identifiers the short-token SDK no longer takes: the gateway resolves org,
#: project and source from the token (plan.md Decisions 6 Dec 7, 19). Refused, never ignored.
REMOVED_OPTIONS = ("org", "project", "api_key", "source_id")


def reject_removed(options: Mapping[str, Any], where: str) -> None:
    removed = [name for name in REMOVED_OPTIONS if name in options]
    if removed:
        raise IntemptConfigError(
            f"{where}: {', '.join(removed)} no longer exist. Pass only the source token: "
            "Intempt(token)"
        )


@dataclass(frozen=True)
class BatchOptions:
    """Buffering behaviour. ``None`` for ``batch`` disables buffering entirely."""

    size: int = 50
    flush_ms: int = 5_000
    max_queue: int = 10_000
    flush_on_exit: bool = True

    def __post_init__(self) -> None:
        if self.size < 1:
            raise IntemptConfigError("batch.size must be at least 1")
        if self.flush_ms < 1:
            raise IntemptConfigError("batch.flush_ms must be at least 1")
        if self.max_queue < self.size:
            raise IntemptConfigError("batch.max_queue must be at least batch.size")


@dataclass(frozen=True)
class ResolvedConfig:
    #: The credential, never the raw token: ``repr(client.config)`` and anything that logs a
    #: config, including most exception reporters, would otherwise print the secret in full.
    credentials: Any
    host: str = DEFAULT_HOST
    port: int | None = None
    scheme: str = "https"
    path: str = ""
    timeout: float = DEFAULT_TIMEOUT
    flag_timeout: float = DEFAULT_FLAG_TIMEOUT
    keep_alive: bool = True
    debug: bool = False
    batch: BatchOptions | None = None
    max_request_events: int = DEFAULT_MAX_REQUEST_EVENTS
    max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS
    logger: Any = field(default_factory=lambda: logging.getLogger("intempt"))
    #: Hears each batch's final delivery failure once (INT-7444). Exceptions it
    #: raises are caught and logged.
    on_delivery_failure: Any = None
    #: Hears each failed flag evaluation (INT-7454). Exceptions it raises are
    #: swallowed and logged; the caller still gets its default.
    on_flag_error: Any = None

    def gateway_path(self, route: str) -> str:
        """``<path>/v1/<route>``: the short gateway routes, no org or project (C-7.2b)."""
        return f"{self.path}/v1/{route}"


def _split_host(host: str) -> tuple[str, int | None]:
    """Accept ``host`` or ``host:port``.

    The port is validated rather than assumed: an unparseable or zero port would
    otherwise reach the socket layer and fail with something unrecognisable.
    """
    if not isinstance(host, str) or not host.strip():
        raise IntemptConfigError("host must not be empty")
    hostname, _, raw_port = host.strip().partition(":")
    if not hostname:
        raise IntemptConfigError("host must not be empty")
    if not raw_port:
        return hostname, None
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise IntemptConfigError(f"invalid port in host: {host}") from exc
    if port <= 0 or port > 65535:
        raise IntemptConfigError(f"invalid port in host: {host}")
    return hostname, port


_HOOKS = ("on_delivery_failure", "on_flag_error")


def _seconds(value: Any, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        raise IntemptConfigError(f"{name} must be a positive number of seconds")
    return float(value)


def _callable_or_none(value: Any, name: str) -> Any:
    if value is not None and not callable(value):
        raise IntemptConfigError(f"{name} must be callable")
    return value


def resolve_config(token: Any = None, /, **options: Any) -> ResolvedConfig:
    """Validate and normalise constructor options. ``token`` is the bare-string form."""
    reject_removed(options, "Intempt")
    if token is not None and options.get("token") is not None:
        raise IntemptConfigError(
            'Intempt: pass the token once, as an argument or "token", not both'
        )
    credentials = SourceTokenCredentials(token if token is not None else options.get("token"))

    # None means "not supplied, use the default". An explicit empty string is a
    # mistake and is refused rather than quietly becoming the default.
    raw_host = options.get("host")
    host, port = _split_host(DEFAULT_HOST if raw_host is None else raw_host)

    scheme = options.get("scheme", "https")
    if scheme not in ("http", "https"):
        raise IntemptConfigError(f'unsupported scheme "{scheme}"')

    timeout = _seconds(options.get("timeout", DEFAULT_TIMEOUT), "timeout")
    flag_timeout = _seconds(options.get("flag_timeout", DEFAULT_FLAG_TIMEOUT), "flag_timeout")

    max_request_events = options.get("max_request_events", DEFAULT_MAX_REQUEST_EVENTS)
    if not isinstance(max_request_events, int) or max_request_events < 1:
        raise IntemptConfigError("max_request_events must be a positive integer")

    max_concurrent = options.get("max_concurrent_requests", DEFAULT_MAX_CONCURRENT_REQUESTS)
    if not isinstance(max_concurrent, int) or max_concurrent < 1:
        raise IntemptConfigError("max_concurrent_requests must be a positive integer")

    batch = options.get("batch")
    if batch is not None and not isinstance(batch, BatchOptions):
        if not isinstance(batch, Mapping):
            raise IntemptConfigError("batch must be a BatchOptions or a mapping")
        batch = BatchOptions(**dict(batch))

    logger = options.get("logger") or logging.getLogger("intempt")
    assert_logger(logger)

    hooks = {name: _callable_or_none(options.get(name), name) for name in _HOOKS}

    return ResolvedConfig(
        credentials=credentials,
        host=host,
        port=port,
        scheme=scheme,
        path=options.get("path", ""),
        timeout=timeout,
        flag_timeout=flag_timeout,
        keep_alive=bool(options.get("keep_alive", True)),
        debug=bool(options.get("debug", False)),
        batch=batch,
        max_request_events=max_request_events,
        max_concurrent_requests=max_concurrent,
        logger=logger,
        **hooks,
    )


def merge_config(current: ResolvedConfig, patch: Mapping[str, Any]) -> ResolvedConfig:
    """Apply a patch to a live client's config.

    The fixed options are refused rather than ignored. Accepting them silently
    left a caller believing they had changed something that never moved.
    """
    reject_removed(patch, "set_config")
    known = {f.name for f in ResolvedConfig.__dataclass_fields__.values()}
    unknown = set(patch) - known - {"host"} - set(_FIXED)
    if unknown:
        raise IntemptConfigError("set_config: unknown option(s): " + ", ".join(sorted(unknown)))

    for name in _FIXED:
        if name in patch:
            raise IntemptConfigError(
                f'set_config: "{name}" is fixed at construction because the connection '
                "pool is built once. Pass it to Intempt() instead."
            )

    changes: dict[str, Any] = {}
    if "host" in patch:
        host, port = _split_host(patch["host"])
        changes["host"] = host
        # A new host with no port must clear the old one, or the next request
        # goes to new-host:old-port, a pair the caller never asked for.
        changes["port"] = port
    if "scheme" in patch:
        if patch["scheme"] not in ("http", "https"):
            raise IntemptConfigError(f'unsupported scheme "{patch["scheme"]}"')
        changes["scheme"] = patch["scheme"]
    for name in ("timeout", "flag_timeout"):
        if name in patch:
            changes[name] = _seconds(patch[name], name)
    if "logger" in patch:
        assert_logger(patch["logger"])
        changes["logger"] = patch["logger"]
    for name in _HOOKS:
        if name in patch:
            changes[name] = _callable_or_none(patch[name], name)
    for name in ("path", "debug", "max_request_events", "max_concurrent_requests"):
        if name in patch:
            changes[name] = patch[name]

    return replace(current, **changes)
