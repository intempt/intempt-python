"""The flags-only client, after intempt-node's ``IntemptFlagsClient`` (its ``/flags`` entry).

Builds the transport and the flag evaluator only: no event buffer, no exit hook, and no import of
the tracking modules, so a backend that only checks flags starts none of that machinery.
``tests/test_flags_client.py`` runs the import in a fresh interpreter and checks ``sys.modules``.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

from typing import Any

from ._config import resolve_config
from ._errors import IntemptConfigError
from ._exposure import ExposureQueue
from ._flag_surface import FlagSurface
from ._flags import Flags
from ._transport import Transport

# Node leaves exactly these out of IntemptFlagsConfig (Beso 2026-11-27: align with Node, which also
# drops max_concurrent_requests; flag reads then use the default slot count). Python refuses them
# rather than ignoring them, so a caller who expects events to be batched finds out at construction.
_TRACKING_OPTIONS = (
    "batch",
    "max_request_events",
    "max_concurrent_requests",
    "on_delivery_failure",
)


class IntemptFlags(FlagSurface):
    """Flag reads on their own transport, with no event buffer, queue or exit hook.

    Takes the same options and credential as :class:`Intempt` minus the tracking ones. Safe to share
    across threads; ``close()`` sends the queued exposures and releases the pooled connections.
    """

    _closed_message = (
        "Intempt flags client is closed. Calls after close() are not sent; create a new client."
    )

    def __init__(self, token: Any = None, /, **options: Any) -> None:
        refused = [name for name in _TRACKING_OPTIONS if name in options]
        if refused:
            raise IntemptConfigError(
                "IntemptFlags does not send events; remove: " + ", ".join(refused)
            )
        self._config = resolve_config(token, **options)
        self._transport = Transport(self._config, self._config.credentials)
        self._closed = False
        self._exposures = ExposureQueue(self._transport, lambda: self._config)
        self._flags = Flags(self._transport, lambda: self._config, self._exposures)
        self._register_postfork()

    def close(self) -> None:
        """Send the queued exposures, then release the connections. Unusable after; repeat calls do
        nothing."""
        if self._closed:
            return
        self._closed = True
        self._exposures.close()
        self._transport.close()

    def __enter__(self) -> IntemptFlags:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
