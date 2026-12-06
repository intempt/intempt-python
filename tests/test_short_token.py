"""Init takes only the 24-char short source token (contracts.md C-7.2b, Decisions 6 Dec 7)."""

from __future__ import annotations

import pickle

import pytest

from intempt import Intempt, IntemptConfigError, IntemptFlags
from intempt._source_token import SourceTokenCredentials
from tests.conftest import TOKEN


class TestAccepted:
    def test_the_token_option(self):
        assert Intempt(token=TOKEN).config.credentials.authorization_header() == f"Source {TOKEN}"

    def test_a_bare_string(self):
        assert Intempt(TOKEN).config.credentials.authorization_header() == f"Source {TOKEN}"

    def test_surrounding_whitespace_is_trimmed(self):
        client = Intempt(token=f"  {TOKEN}\n")
        assert client.config.credentials.authorization_header() == f"Source {TOKEN}"

    def test_the_flags_client_takes_it_too(self):
        assert IntemptFlags(TOKEN)._config.credentials.authorization_header() == f"Source {TOKEN}"


@pytest.mark.parametrize(
    "bad",
    [
        TOKEN[:23],
        TOKEN + "q",
        TOKEN.upper(),
        "i" + TOKEN[1:],
        "l" + TOKEN[1:],
        "o" + TOKEN[1:],
        "u" + TOKEN[1:],
        TOKEN[:11] + "." + TOKEN[12:],
        "aaaaaaaa.bbbbbbbbbbbb.cccccccc",
        "pfx0123456789abcdef.sec0123456789abcdef",
        "",
        "   ",
    ],
)
def test_a_malformed_token_is_refused(bad):
    with pytest.raises(IntemptConfigError, match="24-character"):
        Intempt(token=bad)


def test_a_non_string_token_is_refused():
    with pytest.raises(IntemptConfigError):
        Intempt(token=123)


def test_no_token_is_refused():
    with pytest.raises(IntemptConfigError, match="token"):
        Intempt()


def test_a_bare_string_and_the_option_together_are_refused():
    with pytest.raises(IntemptConfigError, match="not both"):
        Intempt(TOKEN, token=TOKEN)


@pytest.mark.parametrize("name", ["org", "project", "api_key", "source_id"])
def test_the_removed_options_are_refused_loudly(name):
    with pytest.raises(IntemptConfigError, match=name):
        Intempt(token=TOKEN, **{name: "x"})


@pytest.mark.parametrize("name", ["org", "project", "api_key", "source_id"])
def test_set_config_refuses_the_removed_options_too(name):
    with pytest.raises(IntemptConfigError, match=name):
        Intempt(token=TOKEN).set_config(**{name: "x"})


def test_the_token_is_fixed_at_construction():
    with pytest.raises(IntemptConfigError, match="fixed at construction"):
        Intempt(token=TOKEN).set_config(token=TOKEN)


class TestMasking:
    def test_no_view_shows_the_token(self):
        client = Intempt(token=TOKEN)
        for value in (client.config, client.config.credentials):
            assert TOKEN not in repr(value)
            assert TOKEN not in str(value)

    def test_it_says_redacted(self):
        assert "redacted" in repr(SourceTokenCredentials(TOKEN))

    def test_it_cannot_be_pickled(self):
        with pytest.raises(TypeError):
            pickle.dumps(SourceTokenCredentials(TOKEN))

    def test_the_resolved_config_has_no_removed_field(self):
        config = Intempt(token=TOKEN).config
        for name in ("org", "project", "api_key", "source_id"):
            assert not hasattr(config, name)
