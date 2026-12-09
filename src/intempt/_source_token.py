"""The per-source short token (contracts.md C-7.2b).

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import re
from typing import NoReturn

from ._errors import IntemptConfigError

# 24 chars of lowercase Crockford base32 (no i, l, o, u), no prefix, no dots. fullmatch, not
# match: "$" also matches before a trailing newline.
_SHORT_TOKEN = re.compile(r"[0-9a-hjkmnp-tv-z]{24}")


class SourceTokenCredentials:
    """Sends the token as ``Authorization: Source <token>`` and keeps it out of every dump."""

    __slots__ = ("_header",)

    def __init__(self, token: object) -> None:
        if not isinstance(token, str):
            raise IntemptConfigError('Intempt: "token" (the source token) is required')
        trimmed = token.strip()
        if _SHORT_TOKEN.fullmatch(trimmed) is None:
            raise IntemptConfigError(
                'Intempt: "token" must be the 24-character source token created with the source'
            )
        self._header = f"Source {trimmed}"

    def authorization_header(self) -> str:
        return self._header

    def __repr__(self) -> str:
        return "SourceTokenCredentials(token=<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:  # pragma: no cover - pickling a credential is a mistake
        raise TypeError("SourceTokenCredentials is not serialisable")
