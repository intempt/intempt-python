"""``choose()``: experiments and personalizations over ``POST /v1/choose`` (D13).

One call, as intempt-node's ``choose``: a runtime failure resolves to no choices after one log line
(the caller renders its fallback, which is what an unserved experiment looks like); only a
malformed call raises.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from intempt import Choice, ChooseContext, FlagContext, IntemptConfigError
from tests.conftest import Reply

CHOOSE = "/v1/choose"
CTX = ChooseContext(user_id="u-1")


def _choices(*items: Any) -> Reply:
    return Reply(body=json.dumps({"choices": list(items)}))


class TestTheRequest:
    def test_posts_names_groups_and_the_session(self, client, server):
        server.expect(_choices())
        client().choose(
            ChooseContext(user_id="u-1", profile_id="p-1", session_id="s-1"),
            names=["hero"],
            groups=["home"],
        )

        assert server.requests[-1].path == CHOOSE
        assert server.requests[-1].body == {
            "identification": {"userId": "u-1", "profileId": "p-1"},
            "names": ["hero"],
            "groups": ["home"],
            "device": "all",
            "sessionId": "s-1",
            "exposure": False,
        }

    def test_leaves_out_what_was_not_given(self, client, server):
        server.expect(_choices())
        client().choose(CTX)

        assert server.requests[-1].body == {
            "identification": {"userId": "u-1"},
            "device": "all",
            "exposure": False,
        }

    def test_a_tuple_of_names_is_sent_as_a_list(self, client, server):
        server.expect(_choices())
        client().choose(CTX, names=("a", "b"))

        assert server.requests[-1].body["names"] == ["a", "b"]

    def test_a_flag_context_is_accepted(self, client, server):
        server.expect(_choices())
        client().choose(FlagContext(user_id="u-1", session_id="s-1"), names=["hero"])

        assert server.requests[-1].body["identification"] == {"userId": "u-1"}
        assert server.requests[-1].body["sessionId"] == "s-1"

    def test_any_object_with_a_user_id_is_a_context(self, client, server):
        server.expect(_choices())
        client().choose(SimpleNamespace(user_id="u-1"), names=["hero"])

        assert server.requests[-1].body == {
            "identification": {"userId": "u-1"},
            "names": ["hero"],
            "device": "all",
            "exposure": False,
        }

    def test_bounded_by_the_flag_timeout(self, client, server, logger):
        server.expect(Reply(delay_s=0.6))
        c = client(timeout=10, flag_timeout=0.1)

        started = time.monotonic()
        assert c.choose(CTX, names=["hero"]) == []
        assert time.monotonic() - started < 0.5


class TestTheAnswer:
    def test_every_field_is_read(self, client, server):
        server.expect(
            _choices(
                {
                    "name": "hero",
                    "group": "home",
                    "body": {"title": "Hi"},
                    "experienceId": 12,
                    "variantId": 34,
                    "variantKey": "hero-key-1",
                    "reason": "targeted",
                }
            )
        )
        assert client().choose(CTX, names=["hero"]) == [
            Choice(
                name="hero",
                group="home",
                body={"title": "Hi"},
                experience_id=12,
                variant_id=34,
                variant_key="hero-key-1",
                reason="targeted",
            )
        ]

    def test_a_row_with_only_name_group_and_body(self, client, server):
        server.expect(_choices({"name": "hero", "body": None}))
        choice = client().choose(CTX, names=["hero"])[0]

        assert (choice.name, choice.body, choice.group) == ("hero", None, None)
        assert (choice.experience_id, choice.variant_id, choice.reason) == (None, None, None)

    def test_a_field_of_the_wrong_type_is_dropped(self, client, server):
        server.expect(
            _choices(
                {
                    "name": "hero",
                    "group": 5,
                    "body": 1,
                    "experienceId": "12",
                    "variantId": True,
                    "variantKey": 7,
                    "reason": 3,
                }
            )
        )
        assert client().choose(CTX) == [Choice(name="hero", body=1)]

    def test_a_row_without_a_string_name_is_skipped(self, client, server):
        server.expect(_choices({"body": 1}, {"name": 5, "body": 2}, None, "x", {"name": "ok"}))
        assert client().choose(CTX) == [Choice(name="ok", body=None)]

    def test_a_choice_is_equal_only_to_a_choice_with_the_same_fields(self):
        assert Choice(name="a", body=1) == Choice(name="a", body=1)
        assert Choice(name="a", body=1) != Choice(name="a", body=2)
        assert Choice(name="a", body=1) != "a"


class TestFailure:
    @pytest.mark.parametrize("status", [400, 404, 429, 500, 503])
    def test_a_failure_is_no_choices_and_a_warning(self, client, server, logger, status):
        server.expect(Reply(status=status))

        assert client().choose(CTX, names=["hero"]) == []
        assert logger.has("warning", "choose: request failed, returning no choices")
        assert logger.calls["error"] == []

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_refused_key_is_an_error_line(self, client, server, logger, status):
        server.expect(Reply(status=status))

        assert client().choose(CTX, names=["hero"]) == []
        assert logger.has("error", f"responded {status}")
        assert logger.calls["warning"] == []

    @pytest.mark.parametrize("status", [401, 403])
    def test_a_refused_key_fires_the_flag_error_hook_as_auth(self, client, server, status):
        server.expect(Reply(status=status))
        errors: list[Any] = []

        assert client(on_flag_error=errors.append).choose(CTX, names=["hero"]) == []
        assert [(e.kind, e.status) for e in errors] == [("auth", status)]

    @pytest.mark.parametrize("status", [400, 404, 429, 500])
    def test_other_failures_do_not_fire_the_flag_error_hook(self, client, server, status):
        server.expect(Reply(status=status))
        errors: list[Any] = []

        assert client(on_flag_error=errors.append).choose(CTX, names=["hero"]) == []
        assert errors == []

    def test_a_raising_hook_still_returns_no_choices(self, client, server, logger):
        server.expect(Reply(status=401))

        def boom(error: Any) -> None:
            raise RuntimeError("hook")

        assert client(on_flag_error=boom).choose(CTX, names=["hero"]) == []
        assert logger.has("error", "on_flag_error raised")

    def test_an_unreachable_service_is_no_choices(self, client, logger):
        assert client(host="127.0.0.1:1").choose(CTX, names=["hero"]) == []
        assert logger.has("warning", "choose: request failed")

    @pytest.mark.parametrize("body", ["{}", '{"choices": "x"}', "[]", "<html>", ""])
    def test_a_reply_without_a_choices_list_is_no_choices(self, client, server, logger, body):
        server.expect(Reply(body=body))

        assert client().choose(CTX, names=["hero"]) == []
        assert logger.has("warning", "choose: reply has no choices array")


class TestMalformedCall:
    @pytest.mark.parametrize(
        "context",
        [
            ChooseContext(),
            ChooseContext(user_id="  "),
            ChooseContext(profile_id="p-1"),
            ChooseContext(session_id="s-1"),
            None,
            {"user_id": "u-1"},
        ],
    )
    def test_no_usable_identity_raises(self, client, server, context):
        with pytest.raises(IntemptConfigError, match="choose: context needs a user_id"):
            client().choose(context)
        assert server.requests == []

    @pytest.mark.parametrize("field", ["names", "groups"])
    @pytest.mark.parametrize("value", ["hero", {"hero"}, 5])
    def test_a_list_field_that_is_not_a_list_raises(self, client, server, field, value):
        with pytest.raises(IntemptConfigError, match=f"choose: {field} must be a list of strings"):
            client().choose(CTX, **{field: value})
        assert server.requests == []

    @pytest.mark.parametrize("entry", ["has space", "dot.ted", "", 5, None, "k\n"])
    def test_a_name_the_service_would_refuse_raises(self, client, server, entry):
        with pytest.raises(IntemptConfigError, match="choose: names entries must match"):
            client().choose(CTX, names=["ok", entry])
        assert server.requests == []

    @pytest.mark.parametrize("entry", [5, None, b"x"])
    def test_a_group_that_is_not_a_string_raises(self, client, server, entry):
        with pytest.raises(IntemptConfigError, match="choose: groups entries must be strings"):
            client().choose(CTX, groups=["ok", entry])
        assert server.requests == []

    def test_a_group_is_not_held_to_the_name_pattern(self, client, server):
        server.expect(_choices())
        assert client().choose(CTX, groups=["home page"]) == []
        assert server.requests[-1].body["groups"] == ["home page"]

    def test_the_bad_entry_is_quoted(self, client):
        with pytest.raises(IntemptConfigError, match=r"got 'dot\.ted'"):
            client().choose(CTX, names=["dot.ted"])

    def test_a_closed_client_raises(self, client):
        c = client()
        c.close()
        with pytest.raises(IntemptConfigError, match="client is closed"):
            c.choose(CTX)
