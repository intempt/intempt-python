"""The flag methods ``Intempt`` and ``IntemptFlags`` share, written once.

Imports only the shared core and the flag evaluator, so the flags-only client reaches none of the
tracking modules through it (F33, ``tests/test_flag_module.py``).

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import os
import weakref
from typing import Any, ClassVar, cast

from ._errors import IntemptConfigError
from ._flags import FlagContext, FlagDetail, FlagMap, Flags
from ._transport import Transport


class FlagSurface:
    _closed_message: ClassVar[str]
    _transport: Transport
    _flags: Flags
    _closed: bool

    def variation(
        self, key: str, context: FlagContext, default_value: Any, *, disable_exposure: bool = False
    ) -> Any:
        """The value of flag ``key`` for this person, or ``default_value``.

        Reads ``/flags/evaluate``, which records the exposure; ``disable_exposure=True`` reads
        ``/flags/all`` for this one key instead, which records nothing (a pre-render or prefetch).
        Never raises except on a closed client (S11).
        """
        return self.variation_detail(
            key, context, default_value, disable_exposure=disable_exposure
        ).value

    def variation_detail(
        self, key: str, context: FlagContext, default_value: Any, *, disable_exposure: bool = False
    ) -> FlagDetail:
        """The value plus why (INT-7454, F6): the server's reason and answer fields, or
        ``reason="error"`` with an ``error_code`` when ``default_value`` came back for a known
        cause, or ``reason="cached"`` when a failed read served the last-known value."""
        self._assert_open()
        return self._flags.detail(key, context, default_value, disable_exposure=disable_exposure)

    def all_flags(self, context: FlagContext) -> FlagMap:
        """Every flag returned for this person, in one call to ``/flags/all``.

        The call records nothing; reading a served key from the map records its exposure once
        (see :class:`FlagMap`), so a page that prefetches twelve flags and shows one exposes one.
        """
        self._assert_open()
        return self._flags.all(context)

    # A typed read is ``variation`` with a typed default: the default's type is the expected type,
    # so a wrong-typed value comes back as the default and is never coerced (bool("false") is
    # True). The casts carry that guarantee to mypy; they convert nothing.

    def bool_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: bool,
        *,
        disable_exposure: bool = False,
    ) -> bool:
        return cast(
            bool, self.variation(key, context, default_value, disable_exposure=disable_exposure)
        )

    def string_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: str,
        *,
        disable_exposure: bool = False,
    ) -> str:
        return cast(
            str, self.variation(key, context, default_value, disable_exposure=disable_exposure)
        )

    def number_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: float,
        *,
        disable_exposure: bool = False,
    ) -> float:
        return cast(
            float, self.variation(key, context, default_value, disable_exposure=disable_exposure)
        )

    def json_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: Any,
        *,
        disable_exposure: bool = False,
    ) -> Any:
        """Any JSON value, arrays and scalars included (F30 #4)."""
        return self.variation(key, context, default_value, disable_exposure=disable_exposure)

    def postfork(self) -> None:
        """Call in each worker after a pre-fork server forks it (gunicorn ``post_fork``, uWSGI
        ``@postfork``), as LaunchDarkly Python 9.11+ asks.

        F15 is one flag stream and cache per process. A forked child inherits the parent's stream
        state but not its reader thread, so it would trust cached answers no stream can drop any
        more, and it shares the parent's pooled sockets. This starts both over; the child's stream
        opens on its next flag read. On POSIX it also runs by itself after ``os.fork()``, so
        calling it again is harmless.
        """
        self._transport.postfork()
        self._flags.postfork()

    def _register_postfork(self) -> None:
        # A weak reference: the hook outlives the client, and must not keep it alive. Call it last
        # in __init__, because postfork() reads every part the constructor builds.
        if hasattr(os, "register_at_fork"):
            ref = weakref.ref(self)
            os.register_at_fork(after_in_child=lambda: _postfork(ref))

    def _assert_open(self) -> None:
        if self._closed:
            raise IntemptConfigError(self._closed_message)


def _postfork(ref: weakref.ReferenceType[FlagSurface]) -> None:
    client = ref()
    if client is not None:
        client.postfork()
