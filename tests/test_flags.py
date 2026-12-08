"""Flag reads over ``POST /v1/choose``: the answer, typed reads, failure handling, ``all_flags``.

A flag SDK is judged on what it returns when the service is unreachable, not on the happy path.
The answer shape (``flags: {key: {value, valueType, variationId, variant}}``) is the one assumed
by ``_flags._parse_flag``; ``reason`` and ``rule`` are still read when a server sends them.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any

import pytest

from intempt import FlagContext, FlagDetail, FlagError, IntemptApiError, IntemptConfigError
from intempt._exposure import ExposureQueue
from intempt._flags import UNANSWERED, FlagMap, classify
from tests.conftest import Reply, wait_until

CTX = FlagContext(user_id="u-1", profile_id="p-1")
KEY = "checkout_v2"
CHOOSE = "/v1/choose"
EXPOSE = "/v1/expose"


def _entry(value: Any = True, **fields: Any) -> dict[str, Any]:
    return {"value": value, **fields}


def _answer(**flags: Any) -> Reply:
    return Reply(body=json.dumps({"choices": [], "flags": flags}))


def _served(value: Any = True, **fields: Any) -> Reply:
    return _answer(**{KEY: _entry(value, **fields)})


def _exposed(server) -> list[dict[str, Any]]:
    return [e for r in server.requests if r.path == EXPOSE for e in r.body["exposures"]]


def _expose_requests(server) -> list[Any]:
    return [r for r in server.requests if r.path == EXPOSE]


class _Hook:
    def __init__(self) -> None:
        self.errors: list[FlagError] = []

    def __call__(self, error: FlagError) -> None:
        self.errors.append(error)

    @property
    def shapes(self) -> list[tuple]:
        return [(e.key, e.kind, e.status) for e in self.errors]


class TestTheAnswer:
    """F6: the server's answer fields reach the caller; nothing is mapped or invented."""

    def test_a_served_flag_carries_every_answer_field(self, client, server):
        server.expect(
            _served(
                True,
                variationId=7,
                valueType="boolean",
                reason="targeted",
                rule=2,
                variant="on",
            )
        )
        detail = client().variation_detail(KEY, CTX, False)

        assert detail.value is True
        assert detail.reason == "targeted"
        assert detail.variation_id == 7
        assert detail.value_type == "boolean"
        assert detail.rule == 2
        assert detail.variant == "on"
        assert detail.error is None
        assert detail.error_code is None

    def test_an_answer_without_a_reason_reads_off(self, client, server):
        server.expect(_served("x"))
        detail = client().variation_detail(KEY, CTX, "d")

        assert (detail.value, detail.reason) == ("x", UNANSWERED)
        assert UNANSWERED == "off"

    def test_an_empty_reason_reads_off(self, client, server):
        server.expect(_served("x", reason=""))
        assert client().variation_detail(KEY, CTX, "d").reason == "off"

    def test_a_reason_this_sdk_has_not_seen_passes_through(self, client, server):
        server.expect(_served("x", reason="brand_new"))
        assert client().variation_detail(KEY, CTX, "d").reason == "brand_new"

    def test_a_field_of_the_wrong_type_is_dropped_not_trusted(self, client, server):
        server.expect(_served("x", variationId="7", valueType=3, reason=5, rule="2", variant=1))
        detail = client().variation_detail(KEY, CTX, "d")

        assert detail.value == "x"
        assert detail.reason == "off"
        assert (detail.variation_id, detail.value_type, detail.rule, detail.variant) == (
            None,
            None,
            None,
            None,
        )

    def test_a_boolean_is_not_a_variation_id_or_a_rule(self, client, server):
        server.expect(_served("x", variationId=True, rule=False))
        detail = client().variation_detail(KEY, CTX, "d")

        assert (detail.variation_id, detail.rule) == (None, None)

    def test_nothing_served_returns_the_default_with_the_server_reason(self, client, server):
        server.expect(_served(None, reason="killed", valueType="boolean"))
        detail = client().variation_detail(KEY, CTX, False)

        assert (detail.value, detail.reason, detail.value_type) == (False, "killed", "boolean")
        assert detail.error_code is None

    def test_an_absent_value_is_nothing_served(self, client, server):
        server.expect(_answer(**{KEY: {"reason": "off"}}))
        assert client().variation(KEY, CTX, "d") == "d"

    def test_a_falsy_value_is_served(self, client, server):
        server.expect(_served(0))
        assert client().variation(KEY, CTX, 5) == 0

    def test_a_lookup_failure_is_general(self, client, server):
        server.expect(Reply(status=500))
        detail = client().variation_detail(KEY, CTX, "d")

        assert (detail.value, detail.reason, detail.error_code) == ("d", "error", "GENERAL")
        assert (detail.error.kind, detail.error.status) == ("server", 500)

    def test_a_404_is_a_bad_request_not_a_missing_flag(self, client, server):
        server.expect(Reply(status=404, body='{"message":"nope"}'))
        detail = client().variation_detail(KEY, CTX, False)

        assert (detail.value, detail.reason, detail.error_code) == (False, "error", "GENERAL")
        assert (detail.error.key, detail.error.kind, detail.error.status) == (
            KEY,
            "bad_request",
            404,
        )

    @pytest.mark.parametrize("body", ["[1, 2]", '"x"', "<html>gateway</html>", ""])
    def test_an_answer_that_is_not_an_object_is_a_parse_error(self, client, server, body):
        server.expect(Reply(body=body))
        detail = client().variation_detail(KEY, CTX, "d")

        assert (detail.value, detail.reason, detail.error_code) == ("d", "error", "GENERAL")
        assert (detail.error.kind, detail.error.status) == ("parse", None)

    @pytest.mark.parametrize("body", ["{}", '{"flags": "nope"}', '{"flags": []}', '{"flags": 3}'])
    def test_an_object_without_a_flags_map_is_flag_not_found(self, client, server, body):
        server.expect(Reply(body=body))
        detail = client().variation_detail(KEY, CTX, "d")

        assert (detail.value, detail.reason, detail.error_code) == ("d", "error", "FLAG_NOT_FOUND")
        assert detail.error is None

    @pytest.mark.parametrize("entry", [None, "x", 3, [1]])
    def test_an_entry_that_is_not_an_object_is_flag_not_found(self, client, server, entry):
        server.expect(_answer(**{KEY: entry}))
        assert client().variation_detail(KEY, CTX, "d").error_code == "FLAG_NOT_FOUND"


class TestTypedReads:
    """F30: the default's type is the expected type; a wrong type is never coerced."""

    def test_a_string_flag_read_as_bool_returns_the_default(self, client, server):
        server.expect(_served("false"), _served("false"))
        c = client()

        assert c.bool_variation(KEY, CTX, True) is True
        detail = c.variation_detail(KEY, CTX, True)
        assert (detail.value, detail.reason, detail.error_code) == (True, "error", "TYPE_MISMATCH")

    def test_an_integer_too_large_for_a_float_is_a_number(self, client, server):
        server.expect(_served(10**400))
        detail = client().variation_detail(KEY, CTX, 1)

        assert (detail.value, detail.error_code) == (10**400, None)

    def test_an_oversized_integer_read_as_a_string_flag_falls_back(self, client, server):
        server.expect(_served(10**400))
        detail = client().variation_detail(KEY, CTX, "A")

        assert (detail.value, detail.error_code) == ("A", "TYPE_MISMATCH")

    def test_a_type_mismatch_warns_once_per_key(self, client, server, logger):
        server.expect(
            _served("false"),
            _served("false"),
            _answer(other=_entry("x")),
        )
        c = client()
        c.bool_variation(KEY, CTX, True)
        c.bool_variation(KEY, CTX, True)
        c.bool_variation("other", CTX, True)

        lines = [w for w in logger.calls["warning"] if "TYPE_MISMATCH" in w]
        assert len(lines) == 2
        assert f'"{KEY}"' in lines[0] and "boolean" in lines[0]

    def test_a_matching_type_does_not_warn(self, client, server, logger):
        server.expect(_served(True))
        client().bool_variation(KEY, CTX, False)

        assert not logger.has("warning", "TYPE_MISMATCH")

    def test_the_declared_value_type_decides_when_sent(self, client, server):
        server.expect(_served(True, valueType="string", reason="targeted"))
        detail = client().variation_detail(KEY, CTX, False)

        assert (detail.value, detail.error_code, detail.value_type) == (
            False,
            "TYPE_MISMATCH",
            "string",
        )
        assert detail.reason == "error"

    def test_a_matching_declared_type_is_served(self, client, server):
        server.expect(_served("B", valueType="string"))
        assert client().string_variation(KEY, CTX, "A") == "B"

    def test_a_boolean_is_not_a_number(self, client, server):
        server.expect(_served(True))
        assert client().number_variation(KEY, CTX, 3) == 3

    def test_a_number_is_not_a_boolean(self, client, server):
        server.expect(_served(1))
        assert client().bool_variation(KEY, CTX, False) is False

    def test_a_non_finite_number_is_not_a_number(self, client, server):
        server.expect(Reply(body='{"flags": {"checkout_v2": {"value": NaN}}}'))
        detail = client().variation_detail(KEY, CTX, 3)

        assert (detail.value, detail.error_code) == (3, "TYPE_MISMATCH")

    def test_an_integer_default_accepts_a_float(self, client, server):
        server.expect(_served(1.5, valueType="number"))
        assert client().number_variation(KEY, CTX, 3) == 1.5

    @pytest.mark.parametrize("served", [[1, 2], "x", 4, False, {"a": 1}])
    def test_any_json_value_is_a_json_value(self, client, server, served):
        server.expect(_served(served))
        assert client().json_variation(KEY, CTX, {"d": 1}) == served

    def test_a_json_read_of_a_declared_string_flag_returns_the_default(self, client, server):
        server.expect(_served("x", valueType="string"))
        assert client().json_variation(KEY, CTX, ["d"]) == ["d"]

    def test_a_declared_json_flag_is_served_to_a_json_read(self, client, server):
        server.expect(_served([1], valueType="json"))
        assert client().json_variation(KEY, CTX, []) == [1]

    def test_a_none_default_accepts_any_served_value(self, client, server):
        server.expect(_served("x", valueType="string"))
        detail = client().variation_detail(KEY, CTX, None)

        assert (detail.value, detail.error_code) == ("x", None)

    def test_a_string_read_of_a_number_returns_the_default(self, client, server):
        server.expect(_served(5))
        assert client().string_variation(KEY, CTX, "A") == "A"

    def test_a_mismatch_keeps_the_answer_fields(self, client, server):
        server.expect(_served("x", variationId=3, rule=1, variant="b"))
        detail = client().variation_detail(KEY, CTX, 0)

        assert (detail.variation_id, detail.rule, detail.variant) == (3, 1, "b")

    def test_a_mismatched_read_still_queues_its_exposure(self, client, server):
        c = client()
        server.expect(_served("x", variationId=3))
        c.variation(KEY, CTX, 0)
        c.close()

        assert _exposed(server) == [{"key": KEY, "variationId": 3}]


class TestFailSafe:
    """S11: no flag read throws for a caller mistake; it returns the default and warns once."""

    @pytest.mark.parametrize(
        "key", ["pricing.cta", "checkout v2", "feature:new", "a/b", "", "   ", "k\n", None, 5]
    )
    def test_an_invalid_key_is_flag_not_found_without_a_request(self, client, server, logger, key):
        c = client()
        detail = c.variation_detail(key, CTX, "d")
        c.variation_detail(key, CTX, "d")

        assert (detail.value, detail.reason, detail.error_code) == ("d", "error", "FLAG_NOT_FOUND")
        assert server.requests == []
        warned = [w for w in logger.calls["warning"] if "does not match" in w]
        assert len(warned) == 1
        assert repr(key) in warned[0]

    @pytest.mark.parametrize("key", ["checkout_v2", "pricing-cta", "AB123", "a"])
    def test_a_key_the_service_accepts_is_sent(self, client, server, key):
        server.expect(_answer(**{key: _entry("served")}))
        assert client().variation(key, CTX, "x") == "served"

    @pytest.mark.parametrize(
        "context",
        [
            FlagContext(),
            FlagContext(user_id="   "),
            FlagContext(profile_id="p-1"),
            FlagContext(profile_id="  "),
            FlagContext(session_id="s-1"),
            None,
            {"user_id": "u-1"},
            "u-1",
        ],
    )
    def test_a_context_the_service_cannot_answer_is_targeting_key_missing(
        self, client, server, logger, context
    ):
        c = client()
        detail = c.variation_detail(KEY, context, "d")
        c.variation_detail(KEY, context, "d")

        assert (detail.value, detail.reason, detail.error_code) == (
            "d",
            "error",
            "TARGETING_KEY_MISSING",
        )
        assert server.requests == []
        warned = [w for w in logger.calls["warning"] if "context needs" in w]
        assert len(warned) == 1
        assert f'"{KEY}"' in warned[0]

    def test_only_something_that_is_not_a_flag_context_gets_the_type_hint(self, client, logger):
        c = client()
        c.variation("a", {"user_id": "u-1"}, 0)
        c.variation("b", FlagContext(), 0)

        hinted = [w for w in logger.calls["warning"] if "context must be a FlagContext" in w]
        assert len(hinted) == 1 and '"a"' in hinted[0]

    def test_the_warned_set_starts_over_when_full(self, client, logger, monkeypatch):
        from intempt import _flags

        monkeypatch.setattr(_flags, "_WARNED_MAX", 2)
        c = client()
        for key in ("a.1", "b.1", "c.1", "a.1"):
            c.variation(key, CTX, 0)

        assert len([w for w in logger.calls["warning"] if "does not match" in w]) == 4

    def test_each_key_warns_once(self, client, server, logger):
        c = client()
        for key in ("a", "b", "a", "b"):
            c.variation(key, FlagContext(), 0)

        assert len([w for w in logger.calls["warning"] if "context needs" in w]) == 2

    def test_all_flags_with_no_identity_is_empty_and_names_itself(self, client, server, logger):
        flags = client().all_flags(FlagContext(profile_id="p-1"))

        assert dict(flags) == {}
        assert server.requests == []
        assert logger.has("warning", '"(all_flags)": context needs a user_id')

    def test_the_context_carries_no_account_id(self):
        assert not hasattr(FlagContext(), "account_id")

    def test_a_closed_client_still_refuses(self, client, server):
        c = client()
        c.close()
        with pytest.raises(IntemptConfigError, match="client is closed"):
            c.variation(KEY, CTX, False)
        with pytest.raises(IntemptConfigError, match="client is closed"):
            c.all_flags(CTX)


class TestFlagErrors:
    """INT-7454: a failed read returns the default and says why, the same kinds as Node."""

    @pytest.mark.parametrize(
        ("reply", "kind", "status"),
        [
            (Reply(status=401), "auth", 401),
            (Reply(status=403), "auth", 403),
            (Reply(status=400), "bad_request", 400),
            (Reply(status=404), "bad_request", 404),
            # 408 is the gateway's timeout and 429 the service's capacity: not the caller's fault,
            # and both may recover, so both may fall back to a cached value.
            (Reply(status=408), "timeout", 408),
            (Reply(status=429), "server", 429),
            (Reply(status=500), "server", 500),
            (Reply(status=503), "server", 503),
            (Reply(body="<html>gateway</html>"), "parse", None),
        ],
    )
    def test_the_hook_hears_each_failure_once_with_its_kind(
        self, client, server, reply, kind, status
    ):
        hook = _Hook()
        server.expect(reply)
        c = client(on_flag_error=hook)

        assert c.variation(KEY, CTX, "dflt") == "dflt"
        assert hook.shapes == [(KEY, kind, status)]

    def test_an_unreachable_service_is_classified_as_network(self, client):
        hook = _Hook()
        c = client(on_flag_error=hook, host="127.0.0.1:1")

        assert c.variation(KEY, CTX, 1) == 1
        assert hook.shapes == [(KEY, "network", None)]

    def test_all_flags_reports_with_no_key(self, client, server):
        hook = _Hook()
        server.expect(Reply(status=500))
        c = client(on_flag_error=hook)

        assert dict(c.all_flags(CTX)) == {}
        assert hook.shapes == [(None, "server", 500)]

    def test_all_flags_reports_a_parse_error_with_no_key(self, client, server):
        hook = _Hook()
        server.expect(Reply(body="[1]"))
        c = client(on_flag_error=hook)

        assert dict(c.all_flags(CTX)) == {}
        assert hook.shapes == [(None, "parse", None)]

    def test_a_hook_that_raises_is_swallowed_and_logged(self, client, server, logger):
        def boom(_error):
            raise RuntimeError("hook bug")

        server.expect(Reply(status=500))
        c = client(on_flag_error=boom)

        assert c.variation(KEY, CTX, 7) == 7
        assert logger.has("error", "on_flag_error raised")

    def test_a_refused_key_is_logged_at_error_once_with_what_to_check(self, client, server, logger):
        server.expect(Reply(status=401), Reply(status=401))
        c = client()
        c.variation(KEY, CTX, 0)
        c.variation(KEY, CTX, 0)

        auth = [line for line in logger.calls["error"] if "401" in line]
        assert len(auth) == 1
        assert "refused with 401" in auth[0]
        assert "check the source token" in auth[0]
        assert "serving defaults" in auth[0]
        assert any("refused with 401; using defaults" in d for d in logger.calls["debug"])

    def test_a_server_failure_is_a_warning_with_the_kind_and_status(self, client, server, logger):
        server.expect(Reply(status=500))
        client().variation(KEY, CTX, 0)

        assert any("failed (server), using defaults" in w for w in logger.calls["warning"])
        assert logger.context["warning"][-1] == {"status": 500}

    def test_a_hook_that_raises_is_logged_with_its_traceback(self, client, server, caplog):
        import logging

        def hook(_error):
            raise RuntimeError("hook broke")

        caplog.set_level(logging.ERROR, logger="intempt.flaghook")
        server.expect(Reply(status=500))
        c = client(on_flag_error=hook, logger=logging.getLogger("intempt.flaghook"))

        assert c.variation(KEY, CTX, "safe") == "safe"
        raised = [r for r in caplog.records if "on_flag_error raised" in r.getMessage()]
        assert len(raised) == 1 and raised[0].exc_info[0] is RuntimeError

    def test_an_error_that_is_not_an_api_error_is_network(self):
        assert classify("k", ValueError("x")) == classify("k", OSError("y"))
        assert (classify("k", ValueError("x")).kind, classify("k", ValueError("x")).status) == (
            "network",
            None,
        )

    def test_a_socket_timeout_is_a_timeout(self):
        assert classify(None, TimeoutError()).kind == "timeout"

    def test_an_api_error_that_timed_out_is_a_timeout(self):
        error = IntemptApiError("slow", reached=True, timed_out=True)
        assert classify("k", error).kind == "timeout"


class TestFlagTimeout:
    """S11/D19: a flag read is bounded by its own 2 s timeout, not by tracking's 10 s."""

    def test_the_defaults(self, client):
        c = client()
        assert c.config.flag_timeout == 2.0
        assert c.config.timeout == 10.0

    def test_a_flag_read_gives_up_at_the_flag_timeout(self, client, server):
        hook = _Hook()
        server.expect(Reply(delay_s=0.6))
        c = client(on_flag_error=hook, timeout=10, flag_timeout=0.1)

        started = time.monotonic()
        assert c.variation(KEY, CTX, 1) == 1
        assert time.monotonic() - started < 0.5
        assert hook.shapes == [(KEY, "timeout", None)]

    def test_tracking_keeps_its_own_timeout_on_a_connection_a_flag_read_used(self, client, server):
        server.expect(_served(False), Reply(delay_s=0.3))
        c = client(timeout=5, flag_timeout=0.1)
        c.variation(KEY, CTX, False)

        assert c.track("signup", user_id="u-1") is True
        assert server.requests[0].socket_id == server.requests[1].socket_id

    def test_a_flag_read_does_not_wait_past_its_timeout_for_a_busy_slot(self, client, server):
        # max_concurrent_requests=1: a slow write holds the only slot, and a flag read queued behind
        # it would otherwise wait the write's 10 s.
        hook = _Hook()
        server.expect(Reply(delay_s=0.8))
        c = client(on_flag_error=hook, max_concurrent_requests=1, flag_timeout=0.1)
        writer = threading.Thread(target=c.track, args=("signup",), kwargs={"user_id": "u-1"})
        writer.start()
        wait_until(lambda: len(server.requests) == 1)

        started = time.monotonic()
        assert c.variation(KEY, CTX, "d") == "d"
        assert time.monotonic() - started < 0.5
        writer.join()
        assert hook.shapes == [(KEY, "timeout", None)]
        assert len(server.requests) == 1

    def test_a_slot_wait_that_runs_out_never_reached_the_server(self, client, server):
        transport = client(max_concurrent_requests=1)._transport
        transport._semaphore.acquire()
        with pytest.raises(IntemptApiError, match=r"^no request slot free within 0.05s$") as caught:
            transport.post(CHOOSE, {}, timeout=0.05)
        transport._semaphore.release()

        assert (caught.value.reached, caught.value.timed_out, caught.value.status) == (
            False,
            True,
            None,
        )
        assert server.requests == []

    def test_set_config_changes_it(self, client, server):
        c = client()
        c.set_config(flag_timeout=0.5)
        assert c.config.flag_timeout == 0.5


class TestAllFlags:
    """The fetch records nothing; the first read of a served key does."""

    def test_maps_every_returned_key_to_its_value(self, client, server):
        server.expect(_answer(a=_entry(1), b=_entry(None, reason="off"), c=_entry(False)))
        flags = client().all_flags(CTX)

        assert sorted(flags) == ["a", "b", "c"]
        assert len(flags) == 3
        assert flags["a"] == 1
        assert flags["b"] is None
        assert flags["c"] is False

    def test_an_entry_without_a_usable_key_or_object_is_skipped(self, client, server):
        server.expect(_answer(**{"": _entry(2), "bad": "x", "worse": None, "ok": _entry(4)}))
        assert list(client().all_flags(CTX)) == ["ok"]

    def test_the_fetch_itself_exposes_nothing(self, client, server):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11)))
        c.all_flags(CTX)
        c.close()

        assert [r.path for r in server.requests] == [CHOOSE]

    def test_the_first_read_of_a_served_key_exposes_it_once(self, client, server):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11)))
        flags = c.all_flags(FlagContext(user_id="u-1", profile_id="p-1", session_id="s-1"))

        assert flags["a"] == 1
        assert flags["a"] == 1
        c.close()
        exposes = _expose_requests(server)
        assert len(exposes) == 1
        assert exposes[0].body == {
            "identification": {"userId": "u-1", "profileId": "p-1"},
            "sessionId": "s-1",
            "exposures": [{"key": "a", "variationId": 11}],
        }

    def test_an_expose_without_a_session_sends_none(self, client, server):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11)))
        c.all_flags(FlagContext(user_id="u-1"))["a"]
        c.close()

        assert "sessionId" not in _expose_requests(server)[0].body

    def test_listing_counting_and_membership_expose_nothing(self, client, server):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11), b=_entry(2, variationId=22)))
        flags = c.all_flags(CTX)

        assert "a" in flags and "z" not in flags
        assert len(flags) == 2
        assert list(flags) == ["a", "b"]
        assert list(flags.keys()) == ["a", "b"]
        assert "a" in repr(flags)
        assert "1" not in repr(flags)
        c.close()
        assert _exposed(server) == []

    def test_get_exposes_the_key_it_reads(self, client, server):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11)))
        flags = c.all_flags(CTX)

        assert flags.get("a") == 1
        assert flags.get("missing", "d") == "d"
        c.close()
        assert _exposed(server) == [{"key": "a", "variationId": 11}]

    @pytest.mark.parametrize(
        "read",
        [
            lambda f: dict(f.items()),
            lambda f: list(f.values()),
            lambda f: dict(f),
            lambda f: f == {"a": 1, "b": 2},
        ],
        ids=["items", "values", "dict", "eq"],
    )
    def test_reading_every_value_exposes_every_served_key(self, client, server, read):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11), b=_entry(2, variationId=22)))
        read(c.all_flags(CTX))
        c.close()

        assert sorted(e["key"] for e in _exposed(server)) == ["a", "b"]

    def test_a_key_with_nothing_served_or_no_variation_is_not_exposed(self, client, server):
        c = client()
        server.expect(
            _answer(
                off=_entry(None, variationId=1),
                unnamed=_entry(2),
                odd=_entry(3, variationId="4"),
                served=_entry(5, variationId=55),
            )
        )
        flags = c.all_flags(CTX)
        assert (flags["off"], flags["unnamed"], flags["odd"]) == (None, 2, 3)
        flags["served"]
        c.close()

        assert _exposed(server) == [{"key": "served", "variationId": 55}]

    def test_each_map_exposes_once(self, client, server):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11)), _answer(a=_entry(1, variationId=11)))
        first, second = c.all_flags(CTX), c.all_flags(CTX)
        first["a"]
        second["a"]
        c.close()

        assert _exposed(server) == [{"key": "a", "variationId": 11}] * 2

    def test_a_failed_exposure_warns_once_and_never_throws(self, client, server, logger):
        c = client()
        server.expect(
            _answer(a=_entry(1, variationId=11), b=_entry(2, variationId=22)),
            _answer(a=_entry(1, variationId=11)),
            Reply(status=500),
            Reply(status=500),
        )
        first = c.all_flags(FlagContext(user_id="u-1"))
        second = c.all_flags(FlagContext(user_id="u-2"))
        assert (first["a"], first["b"], second["a"]) == (1, 2, 1)
        c._exposures.flush()

        assert len(_expose_requests(server)) == 2
        lines = [w for w in logger.calls["warning"] if "exposures were not recorded" in w]
        assert len(lines) == 1
        assert "(500)" in lines[0]

    def test_a_refused_exposure_is_kept_then_warned_when_close_drops_it(self, client, logger):
        c = client(host="127.0.0.1:1")
        flags = FlagMap(
            {"a": 1},
            {"a": 11},
            lambda key, vid: c._flags._expose(FlagContext(user_id="u"), key, vid),
        )
        flags["a"]
        c._exposures.flush()
        assert not logger.has("warning", "exposures were not recorded")

        c._exposures.close()
        assert logger.has("warning", "exposures were not recorded (network)")

    def test_nothing_is_exposed_after_close(self, client, server, logger):
        server.expect(_answer(a=_entry(1, variationId=11)))
        c = client()
        flags = c.all_flags(CTX)
        c.close()

        assert flags["a"] == 1
        c._exposures.flush()
        assert [r.path for r in server.requests] == [CHOOSE]
        assert not logger.has("warning", "exposures were not recorded")

    def test_a_full_exposure_queue_drops_and_warns_once(self, client, server, logger):
        c = client()
        q = ExposureQueue(c._transport, lambda: c._config)
        # A parked "worker" and a one-slot queue: nothing drains, so the second submit overflows.
        q._thread = threading.current_thread()
        q._pending = queue.Queue(1)
        group = ({"userId": "u"}, None, [{"key": "f", "variationId": 1}])
        for _ in range(3):
            q._submit(group)

        lines = [w for w in logger.calls["warning"] if "exposure queue is full" in w]
        assert len(lines) == 1
        assert server.requests == []

    def test_the_exposure_thread_is_a_daemon(self, client, server):
        c = client()
        server.expect(_answer(a=_entry(1, variationId=11)))
        c.all_flags(CTX)["a"]
        c._exposures.flush()

        threads = {t.name: t.daemon for t in threading.enumerate() if t.name == "intempt-expose"}
        assert threads == {"intempt-expose": True}


class TestWaitForInitialization:
    def test_returns_immediately_and_ignores_the_timeout(self, client, server):
        c = client()
        started = time.monotonic()
        with pytest.warns(DeprecationWarning):
            assert c.wait_for_initialization(60_000) is None
            assert c.wait_for_initialization() is None
        assert time.monotonic() - started < 1.0
        assert server.requests == []

    def test_it_still_refuses_a_closed_client(self, client, server):
        c = client()
        c.close()
        with (
            pytest.warns(DeprecationWarning),
            pytest.raises(IntemptConfigError, match="client is closed"),
        ):
            c.wait_for_initialization(1)

    def test_it_is_deprecated(self, client):
        with pytest.warns(DeprecationWarning, match="wait_for_initialization is deprecated"):
            client().wait_for_initialization()


def test_the_flag_surface_is_public():
    import intempt

    for name in ("FlagDetail", "FlagReason", "FlagError", "FlagErrorCode", "FlagMap"):
        assert name in intempt.__all__
        assert getattr(intempt, name) is not None
    assert callable(intempt.Intempt.variation_detail)
    assert callable(intempt.Intempt.postfork)


def test_a_detail_built_positionally_keeps_its_old_order():
    error = FlagError(key="k", kind="server", status=500)
    detail = FlagDetail("v", "error", error)
    assert (detail.value, detail.reason, detail.error) == ("v", "error", error)
