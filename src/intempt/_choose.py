"""Experiments and personalizations over ``POST /v1/choose`` (C-7.2b SL-P3, plan.md Decisions 6
Dec 18, 22, 26, 30), as intempt-node's ``choose``. Flags ride on the same route and are read by
``_flags``.

The server is always asked with ``exposure: false``; the exposure is queued here, once, when the
caller reads a choice's ``body``. Every runtime failure resolves to ``[]`` after one log line: the
caller renders its fallback, which is what an unserved experiment looks like anyway. Only a
malformed call raises.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ._config import ResolvedConfig
from ._errors import FlagError, IntemptApiError, IntemptConfigError
from ._exposure import ExposureQueue
from ._transport import Transport
from ._util import compact, identification, visitor_headers

_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


@dataclass(frozen=True)
class ChooseContext:
    """Who is being served. A ``FlagContext`` is accepted too: the fields are the same.

    ``session_id`` scopes the exposure and gates a ``once`` / ``once_per_visit`` display; without
    one the service stores and compares a single shared placeholder session, so the second read of
    a display-limited experience returns nothing.
    """

    user_id: str | None = None
    profile_id: str | None = None
    session_id: str | None = None


class Choice:
    """One served experience or personalization.

    ``body`` is always present (``""`` and ``{}`` included) and reading it queues the exposure,
    once. ``repr`` and ``==`` read the body without exposing it. ``experience_id``, ``variant_id``
    and ``reason`` are set only when the service sends them; a choice without both ids exposes
    nothing, because there is nothing the server could record.
    """

    __slots__ = (
        "name",
        "group",
        "experience_id",
        "variant_id",
        "variant_key",
        "reason",
        "_body",
        "_on_read",
        "_lock",
    )

    def __init__(
        self,
        name: str,
        body: Any,
        group: str | None = None,
        experience_id: int | None = None,
        variant_id: int | None = None,
        reason: str | None = None,
        *,
        variant_key: str | None = None,
        on_read: Callable[[], None] | None = None,
    ) -> None:
        self.name = name
        self.group = group
        self.experience_id = experience_id
        self.variant_id = variant_id
        self.variant_key = variant_key
        self.reason = reason
        self._body = body
        self._on_read = on_read
        self._lock = threading.Lock()

    @property
    def body(self) -> Any:
        with self._lock:
            on_read, self._on_read = self._on_read, None
        if on_read is not None:
            on_read()
        return self._body

    def _fields(self) -> tuple[Any, ...]:
        return (
            self.name,
            self.group,
            self.experience_id,
            self.variant_id,
            self.variant_key,
            self.reason,
            self._body,
        )

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Choice) and self._fields() == other._fields()

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return (
            f"Choice(name={self.name!r}, group={self.group!r}, "
            f"experience_id={self.experience_id!r}, variant_id={self.variant_id!r})"
        )


def _present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


class Choose:
    def __init__(
        self,
        transport: Transport,
        config: Callable[[], ResolvedConfig],
        exposures: ExposureQueue,
    ) -> None:
        self._transport = transport
        self._config = config
        self._exposures = exposures

    def choose(
        self,
        context: Any,
        *,
        names: Sequence[str] | None = None,
        groups: Sequence[str] | None = None,
        disable_exposure: bool = False,
    ) -> list[Choice]:
        config = self._config()
        self._validate(context, names, groups)
        try:
            reply = self._request(context, names, groups, config)
        except Exception as exc:
            message = f"[intempt] choose: request failed, returning no choices ({exc})"
            status = exc.status if isinstance(exc, IntemptApiError) else None
            if status in (401, 403):
                config.logger.error(message)
                self._notify_auth(config, status)
            else:
                config.logger.warning(message)
            return []

        choices = reply.get("choices") if isinstance(reply, dict) else None
        if not isinstance(choices, list):
            config.logger.warning(
                "[intempt] choose: reply has no choices array, returning no choices"
            )
            return []
        parsed = (self._parse_one(row, context, disable_exposure) for row in choices)
        return [choice for choice in parsed if choice is not None]

    @staticmethod
    def _notify_auth(config: ResolvedConfig, status: int) -> None:
        """C-SDK-CHOOSE-AUTH: a refused token reaches the flag-error hook as kind ``auth``, as a
        flag read does; the return value stays ``[]``."""
        hook = config.on_flag_error
        if hook is None:
            return
        try:
            hook(FlagError(key=None, kind="auth", status=status))
        except Exception:
            config.logger.error("[intempt] on_flag_error raised", exc_info=True)

    def _parse_one(self, row: Any, context: Any, disable_exposure: bool) -> Choice | None:
        if not isinstance(row, Mapping):
            return None
        name = row.get("selectorName")
        if not isinstance(name, str):
            name = row.get("name")
        if not isinstance(name, str):
            return None
        experience_id = _int_or_none(row.get("experienceId"))
        variant_id = _int_or_none(row.get("variantId"))
        variant_key = _str_or_none(row.get("variantKey"))
        on_read = None
        if not disable_exposure and experience_id is not None and variant_id is not None:
            who = identification(context)
            session = getattr(context, "session_id", None)

            def on_read() -> None:
                item: dict[str, Any] = {
                    "experienceId": experience_id,
                    "variantId": variant_id,
                }
                if variant_key is not None:
                    item["variantKey"] = variant_key
                self._exposures.add(who, session, item)

        return Choice(
            name=name,
            body=row.get("body"),
            group=_str_or_none(row.get("group")),
            experience_id=experience_id,
            variant_id=variant_id,
            variant_key=variant_key,
            reason=_str_or_none(row.get("reason")),
            on_read=on_read,
        )

    @staticmethod
    def _validate(context: Any, names: Sequence[str] | None, groups: Sequence[str] | None) -> None:
        """A name the service refuses is a 400 absorbed into ``[]``, indistinguishable from an
        experiment that is not running, so it raises here."""
        if not _present(getattr(context, "user_id", None)):
            raise IntemptConfigError("choose: context needs a user_id")
        for field, values in (("names", names), ("groups", groups)):
            if values is None:
                continue
            if not isinstance(values, (list, tuple)):
                raise IntemptConfigError(f"choose: {field} must be a list of strings")
            for value in values:
                if not isinstance(value, str) or not (
                    field == "groups" or _NAME_PATTERN.fullmatch(value)
                ):
                    raise IntemptConfigError(
                        f"choose: {field} entries must match {_NAME_PATTERN.pattern}, got {value!r}"
                        if field == "names"
                        else f"choose: {field} entries must be strings, got {value!r}"
                    )

    def _request(
        self,
        context: Any,
        names: Sequence[str] | None,
        groups: Sequence[str] | None,
        config: ResolvedConfig,
    ) -> Any:
        """Leaving out ``names`` AND ``groups`` evaluates every API-channel experience the person
        is eligible for; with ``exposure: false`` that records nothing and only the bodies the
        caller reads are exposed. Bounded by ``flag_timeout``: a render-path read falls back as
        fast as a flag read does (D19).
        """
        body = compact(
            {
                "identification": identification(context),
                "names": None if names is None else list(names),
                "groups": None if groups is None else list(groups),
                "device": "all",
                "sessionId": getattr(context, "session_id", None),
                "exposure": False,
            }
        )
        return self._transport.post(
            config.gateway_path("choose"),
            body,
            timeout=config.flag_timeout,
            headers=visitor_headers(body.get("identification")),
        )
