"""Flags ride on `POST /v1/choose`; the answer's `flags` map is read by key (plan.md 18, 30).

The answer shape is UNVERIFIED (audience-service change NSDK-5-N1 is not built): these tests pin
this SDK's assumption, ``flags: {key: {value, valueType, variationId, variant}}``.
"""

from __future__ import annotations

import json

from intempt import FlagContext
from tests.conftest import Reply

CTX = FlagContext(user_id="u-1", session_id="s-1")


def _flags(**flags) -> Reply:
    return Reply(body=json.dumps({"choices": [], "flags": flags}))


def _flag(value, variation_id=7, value_type="boolean", variant="on"):
    return {
        "value": value,
        "valueType": value_type,
        "variationId": variation_id,
        "variant": variant,
    }


def _exposed(server):
    return [e for r in server.requests if r.path == "/v1/expose" for e in r.body["exposures"]]


class TestOneRead:
    def test_is_one_choose_for_that_key(self, client, server):
        server.expect(_flags(beta=_flag(True)))
        assert client().variation("beta", CTX, False) is True
        assert len(server.requests) == 1
        assert server.requests[0].path == "/v1/choose"
        assert server.requests[0].body == {
            "identification": {"userId": "u-1"},
            "names": ["beta"],
            "device": "all",
            "sessionId": "s-1",
            "exposure": False,
        }

    def test_detail_carries_the_answer_fields(self, client, server):
        server.expect(_flags(beta=_flag("blue", 9, "string", "blue")))
        detail = client().variation_detail("beta", CTX, "red")
        assert (detail.value, detail.variation_id, detail.value_type, detail.variant) == (
            "blue",
            9,
            "string",
            "blue",
        )

    def test_a_missing_key_is_flag_not_found(self, client, server):
        server.expect(_flags(other=_flag(True)))
        detail = client().variation_detail("beta", CTX, False)
        assert (detail.value, detail.reason, detail.error_code) == (
            False,
            "error",
            "FLAG_NOT_FOUND",
        )

    def test_a_wrong_type_is_the_default(self, client, server):
        server.expect(_flags(beta=_flag("yes", value_type="string")))
        detail = client().variation_detail("beta", CTX, False)
        assert (detail.value, detail.error_code) == (False, "TYPE_MISMATCH")

    def test_a_failed_read_returns_the_default_and_calls_the_hook(self, client, server):
        errors = []
        server.expect(Reply(status=500))
        assert client(on_flag_error=errors.append).variation("beta", CTX, "d") == "d"
        assert errors[0].kind == "server"

    def test_a_context_without_a_user_id_is_the_default(self, client, server):
        detail = client().variation_detail("beta", FlagContext(profile_id="p"), False)
        assert (detail.reason, detail.error_code) == ("error", "TARGETING_KEY_MISSING")
        assert server.requests == []


class TestExposureOnRead:
    def test_a_read_queues_one_exposure(self, client, server):
        c = client()
        server.expect(_flags(beta=_flag(True, 7)))
        c.variation("beta", CTX, False)
        c.close()
        assert _exposed(server) == [{"key": "beta", "variationId": 7}]
        expose = [r for r in server.requests if r.path == "/v1/expose"][0]
        assert expose.body["identification"] == {"userId": "u-1"}
        assert expose.body["sessionId"] == "s-1"

    def test_disable_exposure_queues_none(self, client, server):
        c = client()
        server.expect(_flags(beta=_flag(True)))
        c.variation("beta", CTX, False, disable_exposure=True)
        c.close()
        assert _exposed(server) == []

    def test_a_switched_off_flag_exposes_nothing(self, client, server):
        c = client()
        server.expect(_flags(beta=_flag(None)))
        c.variation("beta", CTX, False)
        c.close()
        assert _exposed(server) == []


class TestAllFlags:
    def test_sends_no_names_and_exposes_per_key_read(self, client, server):
        c = client()
        server.expect(_flags(a=_flag(True, 1), b=_flag("x", 2, "string")))
        flags = c.all_flags(CTX)
        assert "names" not in server.requests[0].body
        assert len(flags) == 2 and "a" in flags
        c.close()
        assert _exposed(server) == []

        c2 = client()
        server.reset()
        server.expect(_flags(a=_flag(True, 1), b=_flag("x", 2, "string")))
        flags = c2.all_flags(CTX)
        assert flags["a"] is True
        assert flags["a"] is True
        c2.close()
        assert _exposed(server) == [{"key": "a", "variationId": 1}]


class TestFallbackCache:
    def test_a_failed_read_serves_the_last_known_value(self, client, server):
        c = client()
        server.expect(_flags(beta=_flag(True)), Reply(status=503))
        c.variation("beta", CTX, False)
        detail = c.variation_detail("beta", CTX, False)
        assert (detail.value, detail.reason) == (True, "cached")

    def test_a_missing_key_forgets_the_cache(self, client, server):
        c = client()
        server.expect(_flags(beta=_flag(True)), _flags(), Reply(status=503))
        c.variation("beta", CTX, False)
        c.variation("beta", CTX, False)
        assert c.variation_detail("beta", CTX, False).value is False


class TestCallerMistakes:
    def test_a_bad_key_is_the_default_and_warns_once(self, client, server, logger):
        c = client()
        for _ in range(2):
            detail = c.variation_detail("bad key!", CTX, False)
        assert (detail.reason, detail.error_code) == ("error", "FLAG_NOT_FOUND")
        assert server.requests == []
        assert len([m for m in logger.calls["warning"] if "bad key" in m]) == 1

    def test_a_401_is_loud_once_then_quiet(self, client, server, logger):
        c = client()
        server.expect(Reply(status=401), Reply(status=401))
        assert c.variation("beta", CTX, "d") == "d"
        assert c.variation("beta", CTX, "d") == "d"
        assert len(logger.calls["error"]) == 1
        assert "source token" in logger.calls["error"][0]

    def test_a_non_flag_context_is_the_default(self, client, server):
        detail = client().variation_detail("beta", object(), False)
        assert detail.error_code == "TARGETING_KEY_MISSING"
        assert server.requests == []
