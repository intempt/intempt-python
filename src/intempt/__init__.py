"""Intempt Python SDK — server-side. Data in, decisions out.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.

Contains code derived from mixpanel-python (Apache License 2.0); see NOTICE.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from ._config import BatchOptions, ResolvedConfig
from ._errors import IntemptApiError, IntemptConfigError, IntemptError
from ._flags import FlagContext, FlagDetail, FlagError, FlagErrorCode, FlagMap, FlagReason
from ._flags_client import IntemptFlags
from ._source_token import SourceTokenCredentials
from ._transport import ApiKeyCredentials, Transport

if TYPE_CHECKING:
    from ._buffer import Buffer
    from ._choose import Choice, ChooseContext
    from ._client import COMMERCE_EVENTS, IDENTIFY_EVENT, Consent, Ecommerce, Intempt
    from ._delivery import DeliveryFailure, FlushResult

# Loaded on first use (PEP 562), so `from intempt import IntemptFlags` never imports the event
# buffer, delivery or the full client (F33). tests/test_flags_client.py checks sys.modules.
_LAZY = {
    "Buffer": "._buffer",
    "Choice": "._choose",
    "ChooseContext": "._choose",
    "COMMERCE_EVENTS": "._client",
    "IDENTIFY_EVENT": "._client",
    "Consent": "._client",
    "Ecommerce": "._client",
    "Intempt": "._client",
    "DeliveryFailure": "._delivery",
    "FlushResult": "._delivery",
}


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY))


__version__ = "3.1.0"

__all__ = [
    "Intempt",
    "IntemptFlags",
    "IntemptError",
    "IntemptApiError",
    "IntemptConfigError",
    "BatchOptions",
    "DeliveryFailure",
    "FlushResult",
    "ResolvedConfig",
    "ApiKeyCredentials",
    "SourceTokenCredentials",
    "Transport",
    "Buffer",
    "Consent",
    "Ecommerce",
    "COMMERCE_EVENTS",
    "IDENTIFY_EVENT",
    "FlagContext",
    "FlagDetail",
    "FlagError",
    "FlagReason",
    "FlagErrorCode",
    "FlagMap",
    "Choice",
    "ChooseContext",
    "__version__",
]
