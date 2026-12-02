from __future__ import annotations

import base64
import json
import pickle

import pytest

from intempt import Intempt, IntemptConfigError, SourceTokenCredentials
from intempt._source_token import parse_token_claims

SOURCE = "1841503112918048768"


def b64(value: object) -> str:
    raw = json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def make_token(claims: object) -> str:
    return f"{b64({'alg': 'ES256'})}.{b64(claims)}.sig"


TOKEN = make_token({"org": "acme", "project": "shop", "source": SOURCE})


def test_claims_are_read_from_the_payload() -> None:
    assert parse_token_claims(TOKEN) == {"org": "acme", "project": "shop", "source": SOURCE}


def test_a_19_digit_numeric_source_claim_stays_exact() -> None:
    token = make_token({"org": "a", "project": "p", "source": int(SOURCE)})
    assert parse_token_claims(token)["source"] == SOURCE


def test_surrounding_whitespace_is_trimmed() -> None:
    assert parse_token_claims(f"  {TOKEN}\n")["org"] == "acme"


@pytest.mark.parametrize(
    "token",
    [
        "",
        "abc",
        "a.b",
        "a.b.c.d",
        f"{b64({})}.{b64({})}.",
        "a.!!!.c",
        f"a.{b64('text')}.c",
        f"a.{b64(None)}.c",
        None,
    ],
)
def test_a_malformed_token_is_rejected(token: object) -> None:
    with pytest.raises(IntemptConfigError):
        parse_token_claims(token)


@pytest.mark.parametrize("claim", ["org", "project", "source"])
def test_a_missing_claim_is_rejected(claim: str) -> None:
    claims = {"org": "acme", "project": "shop", "source": SOURCE}
    del claims[claim]
    with pytest.raises(IntemptConfigError, match=f'"{claim}"'):
        parse_token_claims(make_token(claims))


def test_an_empty_claim_is_rejected() -> None:
    with pytest.raises(IntemptConfigError, match='"org"'):
        parse_token_claims(make_token({"org": " ", "project": "p", "source": "1"}))


def test_the_header_is_source_not_basic() -> None:
    assert SourceTokenCredentials(TOKEN).authorization_header() == f"Source {TOKEN}"


def test_the_token_stays_out_of_repr_str_and_pickle() -> None:
    creds = SourceTokenCredentials(TOKEN)
    assert "sig" not in repr(creds)
    assert "sig" not in str(creds)
    with pytest.raises(TypeError):
        pickle.dumps(creds)


def test_a_client_initializes_from_the_token_alone() -> None:
    client = Intempt(token=TOKEN)
    try:
        assert client._config.org == "acme"
        assert client._config.project == "shop"
        assert client._config.source_id == SOURCE
        assert client._config.credentials.authorization_header() == f"Source {TOKEN}"
    finally:
        client.close()


def test_a_token_together_with_an_api_key_is_rejected() -> None:
    with pytest.raises(IntemptConfigError, match="not both"):
        Intempt(token=TOKEN, api_key="pfx.sec")


def test_without_a_token_org_project_and_key_are_still_required() -> None:
    with pytest.raises(IntemptConfigError, match='"api_key" is required'):
        Intempt(org="o", project="p")


def test_set_config_refuses_the_token() -> None:
    client = Intempt(token=TOKEN)
    try:
        with pytest.raises(IntemptConfigError, match="fixed at construction"):
            client.set_config(token=TOKEN)
    finally:
        client.close()


MALFORMED_SHAPE = "Malformed source token: expected <header>.<payload>.<signature>"


@pytest.mark.parametrize(
    ("token", "message"),
    [
        (123, "Source token must be a string"),
        (b"a.b.c", "Source token must be a string"),
        ("", "Source token cannot be empty"),
        ("  \n", "Source token cannot be empty"),
        ("abc", MALFORMED_SHAPE),
        ("a.b", MALFORMED_SHAPE),
        ("a.b.c.d", MALFORMED_SHAPE),
        (".b.c", MALFORMED_SHAPE),
        ("a..c", MALFORMED_SHAPE),
        ("a.b.", MALFORMED_SHAPE),
        ("a.!!!.c", "Malformed source token: payload is not base64url JSON"),
        (f"a.{b64('text')}.c", "Malformed source token: payload is not an object"),
        (f"a.{b64([1])}.c", "Malformed source token: payload is not an object"),
    ],
)
def test_each_rejection_says_what_is_wrong(token: object, message: str) -> None:
    with pytest.raises(IntemptConfigError) as raised:
        parse_token_claims(token)
    assert str(raised.value) == message


def test_a_payload_that_is_not_utf8_json_is_rejected_with_its_cause() -> None:
    payload = base64.urlsafe_b64encode(b"\xff\xfe").decode().rstrip("=")
    with pytest.raises(IntemptConfigError) as raised:
        parse_token_claims(f"a.{payload}.c")
    assert str(raised.value) == "Malformed source token: payload is not base64url JSON"
    assert isinstance(raised.value.__cause__, ValueError)


@pytest.mark.parametrize("pad", ["", "x", "xy", "xyz"])
def test_payloads_of_every_padding_length_decode(pad: str) -> None:
    claims = {"org": "acme", "project": "shop", "source": SOURCE, "pad": pad}
    assert parse_token_claims(make_token(claims))["org"] == "acme"


@pytest.mark.parametrize("claim", ["org", "project", "source"])
@pytest.mark.parametrize("bad", [None, "", "  ", True, False, 1.5, [], {}])
def test_a_claim_that_is_not_a_usable_string_or_integer_is_named(claim: str, bad: object) -> None:
    claims: dict[str, object] = {"org": "acme", "project": "shop", "source": SOURCE}
    claims[claim] = bad
    with pytest.raises(IntemptConfigError) as raised:
        parse_token_claims(make_token(claims))
    assert str(raised.value) == f'Malformed source token: claim "{claim}" is missing'


@pytest.mark.parametrize("claim", ["org", "project", "source"])
def test_an_integer_claim_is_kept_as_its_decimal_string(claim: str) -> None:
    claims: dict[str, object] = {"org": "acme", "project": "shop", "source": SOURCE}
    claims[claim] = 42
    assert parse_token_claims(make_token(claims))[claim] == "42"


def test_only_the_three_claims_are_returned() -> None:
    token = make_token({"org": "o", "project": "p", "source": "s", "extra": "x"})
    assert parse_token_claims(token) == {"org": "o", "project": "p", "source": "s"}


def test_the_credentials_expose_claims_prefix_and_a_trimmed_header() -> None:
    creds = SourceTokenCredentials(f"  {TOKEN}\n")
    assert creds.claims == {"org": "acme", "project": "shop", "source": SOURCE}
    assert creds.prefix == f"source:{SOURCE}"
    assert creds.authorization_header() == f"Source {TOKEN}"


def test_repr_and_str_name_the_source_and_redact_the_token() -> None:
    creds = SourceTokenCredentials(TOKEN)
    expected = f"SourceTokenCredentials(source='{SOURCE}', token=<redacted>)"
    assert repr(creds) == expected
    assert str(creds) == expected


def test_pickling_the_credentials_says_they_are_not_serialisable() -> None:
    with pytest.raises(TypeError, match="SourceTokenCredentials is not serialisable"):
        pickle.dumps(SourceTokenCredentials(TOKEN))


def test_a_bad_token_fails_at_construction() -> None:
    with pytest.raises(IntemptConfigError, match="cannot be empty"):
        SourceTokenCredentials(" ")
