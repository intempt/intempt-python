"""Per-source client token (contracts.md C-7.2).

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import NoReturn

from ._errors import IntemptConfigError

_CLAIMS = ("org", "project", "source")


def parse_token_claims(token: object) -> dict[str, str]:
    """Read org/project/source from the payload of ``<header>.<payload>.<signature>``.

    The signature is not checked: the server verifies it on every request, and an SDK holding no
    key could not.
    """
    if not isinstance(token, str):
        raise IntemptConfigError("Source token must be a string")
    stripped = token.strip()
    if not stripped:
        raise IntemptConfigError("Source token cannot be empty")
    segments = stripped.split(".")
    if len(segments) != 3 or not all(segments):
        raise IntemptConfigError("Malformed source token: expected <header>.<payload>.<signature>")
    payload = segments[1]
    try:
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, ValueError) as exc:
        raise IntemptConfigError("Malformed source token: payload is not base64url JSON") from exc
    if not isinstance(claims, dict):
        raise IntemptConfigError("Malformed source token: payload is not an object")

    parsed: dict[str, str] = {}
    for name in _CLAIMS:
        raw = claims.get(name)
        # str(), never int(): a source id is a 64-bit long that a float round trip would corrupt.
        value = str(raw) if isinstance(raw, int) and not isinstance(raw, bool) else raw
        if not isinstance(value, str) or not value.strip():
            raise IntemptConfigError(f'Malformed source token: claim "{name}" is missing')
        parsed[name] = value
    return parsed


class SourceTokenCredentials:
    """Sends the token as ``Authorization: Source <token>`` and keeps it out of every dump."""

    __slots__ = ("_header", "_prefix", "claims")

    def __init__(self, token: str) -> None:
        self.claims = parse_token_claims(token)
        self._header = f"Source {token.strip()}"
        self._prefix = f"source:{self.claims['source']}"

    def authorization_header(self) -> str:
        return self._header

    @property
    def prefix(self) -> str:
        return self._prefix

    def __repr__(self) -> str:
        return f"SourceTokenCredentials(source={self.claims['source']!r}, token=<redacted>)"

    __str__ = __repr__

    def __reduce__(self) -> NoReturn:  # pragma: no cover - pickling a credential is a mistake
        raise TypeError("SourceTokenCredentials is not serialisable")
