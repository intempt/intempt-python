"""Experiments and personalizations over ``POST /optimization/choose-api`` (D13), as intempt-node's
``choose``. Imports nothing from the flag evaluator, which never reads this route (D20).

Every runtime failure resolves to ``[]`` after one log line: the caller renders its fallback,
which is what an unserved experiment looks like anyway. Only a malformed call raises.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ._config import ResolvedConfig
from ._errors import IntemptApiError, IntemptConfigError
from ._transport import Transport
from ._util import compact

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


@dataclass(frozen=True)
class Choice:
    """One served experience or personalization.

    Production choose-api sends only ``name``, ``group`` and ``body``; ``experience_id``,
    ``variant_id`` and ``reason`` are present only on audience-service builds that send them.
    """

    name: str
    body: Any
    group: str | None = None
    experience_id: int | None = None
    variant_id: int | None = None
    reason: str | None = None


def _present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


class Choose:
    def __init__(self, transport: Transport, config: Callable[[], ResolvedConfig]) -> None:
        self._transport = transport
        self._config = config

    def choose(
        self,
        context: Any,
        *,
        names: Sequence[str] | None = None,
        groups: Sequence[str] | None = None,
        disable_exposure: bool = False,
    ) -> list[Choice]:
        config = self._config()
        self._validate(context, names, groups, config.source_id)
        try:
            reply = self._request(context, names, groups, disable_exposure, config)
        except Exception as exc:
            message = f"[intempt] choose: request failed, returning no choices ({exc})"
            status = exc.status if isinstance(exc, IntemptApiError) else None
            if status in (401, 403):
                config.logger.error(message)
            else:
                config.logger.warning(message)
            return []

        choices = reply.get("choices") if isinstance(reply, dict) else None
        if not isinstance(choices, list):
            config.logger.warning(
                "[intempt] choose: reply has no choices array, returning no choices"
            )
            return []
        return [
            Choice(
                name=row["name"],
                body=row.get("body"),
                group=_str_or_none(row.get("group")),
                experience_id=_int_or_none(row.get("experienceId")),
                variant_id=_int_or_none(row.get("variantId")),
                reason=_str_or_none(row.get("reason")),
            )
            for row in choices
            if isinstance(row, dict) and isinstance(row.get("name"), str)
        ]

    @staticmethod
    def _validate(
        context: Any,
        names: Sequence[str] | None,
        groups: Sequence[str] | None,
        source_id: str | None,
    ) -> None:
        """Same identity rule as the flag routes. A name the service refuses is a 400 absorbed into
        ``[]``, indistinguishable from an experiment that is not running, so it raises here."""
        user_id = getattr(context, "user_id", None)
        profile_id = getattr(context, "profile_id", None)
        if not _present(user_id) and not (_present(profile_id) and _present(source_id)):
            raise IntemptConfigError(
                "choose: context needs either user_id, or profile_id together with a source_id "
                "configured on the client"
            )
        for field, values in (("names", names), ("groups", groups)):
            if values is None:
                continue
            if not isinstance(values, (list, tuple)):
                raise IntemptConfigError(f"choose: {field} must be a list of strings")
            for value in values:
                if not isinstance(value, str) or not _NAME_PATTERN.fullmatch(value):
                    raise IntemptConfigError(
                        f"choose: {field} entries must match {_NAME_PATTERN.pattern}, got {value!r}"
                    )

    def _request(
        self,
        context: Any,
        names: Sequence[str] | None,
        groups: Sequence[str] | None,
        disable_exposure: bool,
        config: ResolvedConfig,
    ) -> Any:
        """Leaving out ``names`` AND ``groups`` evaluates, and so EXPOSES, every API-channel
        experience the person is eligible for, on every call: every running experiment's
        denominator fills with people who never saw it, and each ``once`` experience is spent for
        keys nobody rendered. Pass ``names`` or ``groups`` on anything that runs per request.

        ``exposure: false`` evaluates without spending a ONCE gate or publishing (CONTRACT-R2 S4);
        a backend that predates the field ignores it and records anyway. Bounded by
        ``flag_timeout``: this is a render-path read (D19).
        """
        body = compact(
            {
                "identification": compact(
                    {
                        "userId": getattr(context, "user_id", None),
                        "profileId": getattr(context, "profile_id", None),
                        "sourceId": str(config.source_id) if config.source_id else None,
                    }
                ),
                "names": None if names is None else list(names),
                "groups": None if groups is None else list(groups),
                "device": "all",
                "sessionId": getattr(context, "session_id", None),
                "exposure": False if disable_exposure else None,
            }
        )
        return self._transport.post(
            config.project_path("/optimization/choose-api"), body, timeout=config.flag_timeout
        )
