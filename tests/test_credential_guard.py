"""The token never appears in a dump of anything the SDK hands back.

The same defect appeared independently in two SDKs (PHP exposed the raw key as a public readonly
property, Python on the resolved config). The equivalent of this file exists in all three repos.
"""

from __future__ import annotations

import pickle
import pprint

import pytest

from intempt import Intempt, IntemptConfigError
from intempt._source_token import SourceTokenCredentials
from tests.conftest import TOKEN


def views_of(value: object) -> list[str]:
    """Every ordinary way a value ends up in a log or a traceback."""
    return [repr(value), str(value), pprint.pformat(value), f"{value}", f"{value!r}"]


class TestSurfaces:
    def test_no_view_of_the_config_contains_the_token(self):
        for view in views_of(Intempt(token=TOKEN).config):
            assert TOKEN not in view

    def test_no_view_of_the_client_contains_the_token(self):
        for view in views_of(Intempt(token=TOKEN)):
            assert TOKEN not in view

    def test_no_view_of_the_credentials_contains_the_token(self):
        for view in views_of(SourceTokenCredentials(TOKEN)):
            assert TOKEN not in view

    def test_the_config_has_no_raw_token_attribute(self):
        assert not hasattr(Intempt(token=TOKEN).config, "token")

    def test_the_config_still_carries_a_usable_credential(self):
        header = Intempt(token=TOKEN).config.credentials.authorization_header()
        assert header == f"Source {TOKEN}"

    def test_it_says_redacted_rather_than_looking_empty(self):
        assert "redacted" in repr(SourceTokenCredentials(TOKEN))

    def test_it_refuses_to_pickle(self):
        with pytest.raises(TypeError, match="not serialisable"):
            pickle.dumps(SourceTokenCredentials(TOKEN))


class TestErrorSurfaces:
    def test_a_config_error_never_echoes_the_value(self):
        bad = "not-a-token-" + TOKEN
        with pytest.raises(IntemptConfigError) as caught:
            Intempt(token=bad)
        assert bad not in str(caught.value)
        assert "24-character" in str(caught.value)
