"""Choose answers: shape, bodies kept, exposure queued when ``body`` is read."""

from __future__ import annotations

import json

import pytest

from intempt import ChooseContext, IntemptConfigError
from tests.conftest import Reply

CTX = ChooseContext(user_id="u-1", session_id="s-1")


def _row(name="hero", body="<b>", experience=1, variant=2, **extra):
    return {
        "selectorName": name,
        "experienceId": experience,
        "variantId": variant,
        "body": body,
        **extra,
    }


def _reply(*rows) -> Reply:
    return Reply(body=json.dumps({"choices": list(rows), "flags": {}}))


def _exposed(server):
    return [e for r in server.requests if r.path == "/v1/expose" for e in r.body["exposures"]]


def test_the_name_comes_from_selector_name_then_name(client, server):
    server.expect(_reply(_row("a"), {"name": "b", "body": "x"}))
    names = [c.name for c in client().choose(CTX, names=["a", "b"])]
    assert names == ["a", "b"]


@pytest.mark.parametrize("body", ["", {}, None, "text"])
def test_every_body_is_kept_including_empty(client, server, body):
    server.expect(_reply(_row(body=body)))
    assert client().choose(CTX, names=["hero"])[0].body == body


def test_ids_are_kept(client, server):
    server.expect(_reply(_row(experience=5, variant=6)))
    choice = client().choose(CTX, names=["hero"])[0]
    assert (choice.experience_id, choice.variant_id) == (5, 6)


def test_reading_the_body_queues_one_exposure_once(client, server):
    c = client()
    server.expect(_reply(_row(experience=5, variant=6)))
    choice = c.choose(CTX, names=["hero"])[0]
    c.close()
    assert _exposed(server) == []

    c = client()
    server.reset()
    server.expect(_reply(_row(experience=5, variant=6)))
    choice = c.choose(CTX, names=["hero"])[0]
    assert choice.body == "<b>"
    assert choice.body == "<b>"
    c.close()
    assert _exposed(server) == [{"experienceId": 5, "variantId": 6}]
    expose = [r for r in server.requests if r.path == "/v1/expose"][0]
    assert expose.body["sessionId"] == "s-1"


def test_reading_the_body_forwards_the_variant_key(client, server):
    c = client()
    server.expect(_reply(_row(experience=5, variant=6, variantKey="hero-key-1")))
    choice = c.choose(CTX, names=["hero"])[0]
    assert choice.variant_key == "hero-key-1"
    assert choice.body == "<b>"
    c.close()
    assert _exposed(server) == [
        {"experienceId": 5, "variantId": 6, "variantKey": "hero-key-1"}
    ]


def test_a_row_without_a_variant_key_keeps_the_exposure_shape(client, server):
    c = client()
    server.expect(_reply(_row(experience=5, variant=6)))
    choice = c.choose(CTX, names=["hero"])[0]
    assert choice.variant_key is None
    assert choice.body == "<b>"
    c.close()
    assert _exposed(server) == [{"experienceId": 5, "variantId": 6}]


def test_repr_and_equality_do_not_expose(client, server):
    c = client()
    server.expect(_reply(_row()))
    choice = c.choose(CTX, names=["hero"])[0]
    repr(choice)
    assert choice == c._chooser._parse_one(_row(), CTX, False)
    c.close()
    assert _exposed(server) == []


def test_disable_exposure_never_exposes(client, server):
    c = client()
    server.expect(_reply(_row()))
    _ = c.choose(CTX, names=["hero"], disable_exposure=True)[0].body
    c.close()
    assert _exposed(server) == []


def test_a_reply_without_ids_exposes_nothing(client, server):
    c = client()
    server.expect(_reply({"selectorName": "hero", "body": "x"}))
    _ = c.choose(CTX, names=["hero"])[0].body
    c.close()
    assert _exposed(server) == []


def test_a_failure_is_no_choices(client, server):
    server.expect(Reply(status=500))
    assert client().choose(CTX, names=["hero"]) == []


def test_a_context_without_a_user_id_raises(client):
    with pytest.raises(IntemptConfigError, match="user_id"):
        client().choose(ChooseContext(profile_id="p"), names=["hero"])
