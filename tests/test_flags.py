"""Feature flags over the audience-service flag routes (F32), as intempt-node reads them.

A flag is read from ``/flags/evaluate`` (one key, the server records the exposure) or from
``/flags/all`` (a prefetch that records nothing). ``/optimization/choose-api`` is never asked for a
flag (D20): once audience-service stops serving flags there, a flag read through it would return
only the default.

The assertions that matter are the failure ones. A flag SDK is judged on what it returns when the
service is unreachable, not on the happy path.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest

from intempt import FlagContext, IntemptConfigError
from intempt._flags import UNANSWERED
from tests.conftest import API_KEY, ORG, PROJECT, SOURCE, Reply, wait_until

CTX = FlagContext(user_id="u-1", profile_id="p-1")
BASE = f"/v1/{ORG}/projects/{PROJECT}"
EVALUATE = f"{BASE}/flags/evaluate"
ALL = f"{BASE}/flags/all"
EXPOSE = f"{BASE}/flags/expose"
STREAM = f"{BASE}/flags/stream"
CHOOSE = f"{BASE}/optimization/choose-api"
IDENTIFICATION = {"userId": "u-1", "profileId": "p-1", "sourceId": SOURCE}


def _flag(key: str = "checkout_v2", value: Any = True, **fields: Any) -> dict[str, Any]:
    return {"key": key, "value": value, **fields}


def _evaluated(**fields: Any) -> Reply:
    return Reply(body=json.dumps(_flag(**fields)))


def _all(*flags: dict[str, Any]) -> Reply:
    return Reply(body=json.dumps({"flags": list(flags)}))


def _paths(server) -> list[str]:
    return [r.path for r in server.requests]


class TestTheRequest:
    """What goes over the wire, asserted whole so a dropped or extra field goes red."""

    def test_variation_posts_one_key_to_evaluate(self, client, server):
        server.expect(_evaluated())
        client().variation("checkout_v2", CTX, False)

        assert server.requests[-1].method == "POST"
        assert server.requests[-1].path == EVALUATE
        assert server.requests[-1].body == {
            "identification": IDENTIFICATION,
            # Load-bearing: a null device is the SQL predicate "0" server-side, false for every row.
            "device": "all",
            "key": "checkout_v2",
        }

    def test_the_session_id_rides_on_evaluate(self, client, server):
        server.expect(_evaluated())
        client().variation("checkout_v2", FlagContext(user_id="u-1", session_id="s-9"), False)

        assert server.requests[-1].body["sessionId"] == "s-9"
        assert server.requests[-1].body["identification"] == {"userId": "u-1", "sourceId": SOURCE}

    def test_the_source_id_stays_a_string(self, client, server):
        server.expect(_evaluated())
        client().variation("checkout_v2", CTX, False)

        assert isinstance(server.requests[-1].body["identification"]["sourceId"], str)

    def test_no_source_id_is_sent_when_none_is_configured(self, client, server):
        server.expect(_evaluated())
        client(source_id=None).variation("checkout_v2", FlagContext(user_id="u-1"), False)

        assert server.requests[-1].body["identification"] == {"userId": "u-1"}

    def test_disable_exposure_asks_all_for_that_one_key(self, client, server):
        server.expect(_all(_flag()))
        client().variation(
            "checkout_v2",
            FlagContext(user_id="u-1", profile_id="p-1", session_id="s-9"),
            False,
            disable_exposure=True,
        )

        assert server.requests[-1].path == ALL
        # /flags/all records nothing, so it gets no sessionId.
        assert server.requests[-1].body == {
            "identification": IDENTIFICATION,
            "device": "all",
            "keys": ["checkout_v2"],
        }

    def test_all_flags_asks_all_with_no_key_filter(self, client, server):
        server.expect(_all())
        client().all_flags(FlagContext(user_id="u-1", profile_id="p-1", session_id="s-9"))

        assert server.requests[-1].path == ALL
        assert server.requests[-1].body == {"identification": IDENTIFICATION, "device": "all"}

    @pytest.mark.parametrize(
        ("method", "default", "options"),
        [
            ("variation", False, {}),
            ("variation_detail", False, {}),
            ("bool_variation", False, {}),
            ("string_variation", "", {}),
            ("number_variation", 0, {}),
            ("json_variation", {}, {}),
            ("variation", False, {"disable_exposure": True}),
            ("json_variation", {}, {"disable_exposure": True}),
        ],
    )
    def test_no_flag_read_goes_to_choose_api(self, client, server, method, default, options):
        server.expect(Reply(status=500), Reply(status=500))
        c = client()
        getattr(c, method)("checkout_v2", CTX, default, **options)
        c.all_flags(CTX)

        assert len(server.requests) == 2
        assert CHOOSE not in _paths(server)


class TestTheAnswer:
    """F6: the server's answer fields reach the caller; nothing is mapped or invented."""

    def test_a_served_flag_carries_every_answer_field(self, client, server):
        server.expect(
            _evaluated(
                value=True,
                variationId=7,
                valueType="boolean",
                reason="targeted",
                rule=2,
                variant="on",
            )
        )
        detail = client().variation_detail("checkout_v2", CTX, False)

        assert detail.value is True
        assert detail.reason == "targeted"
        assert detail.variation_id == 7
        assert detail.value_type == "boolean"
        assert detail.rule == 2
        assert detail.variant == "on"
        assert detail.error is None
        assert detail.error_code is None

    def test_an_answer_without_a_reason_reads_off(self, client, server):
        server.expect(_evaluated(value="x"))
        detail = client().variation_detail("checkout_v2", CTX, "d")

        assert (detail.value, detail.reason) == ("x", UNANSWERED)
        assert UNANSWERED == "off"

    def test_an_empty_reason_reads_off(self, client, server):
        server.expect(_evaluated(value="x", reason=""))
        assert client().variation_detail("checkout_v2", CTX, "d").reason == "off"

    def test_a_reason_this_sdk_has_not_seen_passes_through(self, client, server):
        server.expect(_evaluated(value="x", reason="brand_new"))
        assert client().variation_detail("checkout_v2", CTX, "d").reason == "brand_new"

    def test_a_field_of_the_wrong_type_is_dropped_not_trusted(self, client, server):
        server.expect(
            _evaluated(value="x", variationId="7", valueType=3, reason=5, rule="2", variant=1)
        )
        detail = client().variation_detail("checkout_v2", CTX, "d")

        assert detail.value == "x"
        assert detail.reason == "off"
        assert (detail.variation_id, detail.value_type, detail.rule, detail.variant) == (
            None,
            None,
            None,
            None,
        )

    def test_a_boolean_is_not_a_variation_id_or_a_rule(self, client, server):
        server.expect(_evaluated(value="x", variationId=True, rule=False))
        detail = client().variation_detail("checkout_v2", CTX, "d")

        assert (detail.variation_id, detail.rule) == (None, None)

    def test_nothing_served_returns_the_default_with_the_server_reason(self, client, server):
        server.expect(_evaluated(value=None, reason="killed", valueType="boolean"))
        detail = client().variation_detail("checkout_v2", CTX, False)

        assert (detail.value, detail.reason, detail.value_type) == (False, "killed", "boolean")
        assert detail.error_code is None

    def test_an_absent_value_is_nothing_served(self, client, server):
        server.expect(Reply(body=json.dumps({"key": "checkout_v2", "reason": "off"})))
        assert client().variation("checkout_v2", CTX, "d") == "d"

    def test_a_falsy_value_is_served(self, client, server):
        server.expect(_evaluated(value=0))
        assert client().variation("checkout_v2", CTX, 5) == 0

    def test_an_unknown_flag_is_flag_not_found(self, client, server):
        server.expect(Reply(status=404, body='{"message":"Flag not found"}'))
        detail = client().variation_detail("old_banner", CTX, False)

        assert (detail.value, detail.reason, detail.error_code) == (
            False,
            "error",
            "FLAG_NOT_FOUND",
        )
        assert (detail.error.key, detail.error.kind, detail.error.status) == (
            "old_banner",
            "bad_request",
            404,
        )

    def test_a_lookup_failure_is_general(self, client, server):
        server.expect(Reply(status=500))
        detail = client().variation_detail("checkout_v2", CTX, "d")

        assert (detail.value, detail.reason, detail.error_code) == ("d", "error", "GENERAL")
        assert (detail.error.kind, detail.error.status) == ("server", 500)

    @pytest.mark.parametrize("body", ["[1, 2]", '"x"', "<html>gateway</html>", ""])
    def test_an_answer_that_is_not_an_object_is_a_parse_error(self, client, server, body):
        server.expect(Reply(body=body))
        detail = client().variation_detail("checkout_v2", CTX, "d")

        assert (detail.value, detail.reason, detail.error_code) == ("d", "error", "GENERAL")
        assert (detail.error.kind, detail.error.status) == ("parse", None)

    def test_an_unexposed_read_of_a_served_key(self, client, server):
        server.expect(_all(_flag("other", 1), _flag("checkout_v2", "B", reason="targeted")))
        detail = client().variation_detail("checkout_v2", CTX, "A", disable_exposure=True)

        assert (detail.value, detail.reason) == ("B", "targeted")

    def test_an_unexposed_read_of_a_key_all_left_out_is_flag_not_found(self, client, server):
        # /flags/all leaves an unknown key out of its answer where /flags/evaluate answers 404.
        server.expect(_all(_flag("other", 1)))
        detail = client().variation_detail("checkout_v2", CTX, "A", disable_exposure=True)

        assert (detail.value, detail.reason, detail.error_code, detail.error) == (
            "A",
            "error",
            "FLAG_NOT_FOUND",
            None,
        )

    def test_an_unexposed_read_skips_rows_that_are_not_objects(self, client, server):
        server.expect(Reply(body=json.dumps({"flags": ["checkout_v2", None, _flag(value="B")]})))
        assert client().variation("checkout_v2", CTX, "A", disable_exposure=True) == "B"

    @pytest.mark.parametrize("body", ['{"flags": "nope"}', "{}", "[]"])
    def test_an_all_answer_without_a_flags_list_is_a_parse_error(self, client, server, body):
        heard: list = []
        server.expect(Reply(body=body))
        c = client(on_flag_error=heard.append)
        detail = c.variation_detail("checkout_v2", CTX, "A", disable_exposure=True)

        assert (detail.value, detail.error_code, detail.error.kind) == ("A", "GENERAL", "parse")
        assert [(e.key, e.kind) for e in heard] == [("checkout_v2", "parse")]


class TestTypedReads:
    """F30: the default's type is the expected type; a wrong type is never coerced."""

    def test_a_string_flag_read_as_bool_returns_the_default(self, client, server):
        server.expect(_evaluated(value="false"), _evaluated(value="false"))
        c = client()

        assert c.bool_variation("checkout_v2", CTX, True) is True
        detail = c.variation_detail("checkout_v2", CTX, True)
        assert (detail.value, detail.reason, detail.error_code) == (True, "error", "TYPE_MISMATCH")

    def test_an_integer_too_large_for_a_float_is_a_number(self, client, server):
        server.expect(_evaluated(value=10**400))
        c = client()

        detail = c.variation_detail("checkout_v2", CTX, 1)

        assert (detail.value, detail.error_code) == (10**400, None)

    def test_an_oversized_integer_read_as_a_string_flag_falls_back(self, client, server):
        server.expect(_evaluated(value=10**400))
        c = client()

        detail = c.variation_detail("checkout_v2", CTX, "A")

        assert (detail.value, detail.error_code) == ("A", "TYPE_MISMATCH")

    def test_a_type_mismatch_warns_once_per_key(self, client, server, logger):
        server.expect(_evaluated(value="false"), _evaluated(value="false"), _evaluated(value="x"))
        c = client()
        c.bool_variation("checkout_v2", CTX, True)
        c.bool_variation("checkout_v2", CTX, True)
        c.bool_variation("other", CTX, True)

        lines = [w for w in logger.calls["warning"] if "TYPE_MISMATCH" in w]
        assert len(lines) == 2
        assert '"checkout_v2"' in lines[0] and "boolean" in lines[0]

    def test_a_matching_type_does_not_warn(self, client, server, logger):
        server.expect(_evaluated(value=True))
        client().bool_variation("checkout_v2", CTX, False)

        assert not logger.has("warning", "TYPE_MISMATCH")

    def test_the_declared_value_type_decides_when_sent(self, client, server):
        server.expect(_evaluated(value=True, valueType="string", reason="targeted"))
        detail = client().variation_detail("checkout_v2", CTX, False)

        assert (detail.value, detail.error_code, detail.value_type) == (
            False,
            "TYPE_MISMATCH",
            "string",
        )
        assert detail.reason == "error"

    def test_a_matching_declared_type_is_served(self, client, server):
        server.expect(_evaluated(value="B", valueType="string"))
        assert client().string_variation("checkout_v2", CTX, "A") == "B"

    def test_a_boolean_is_not_a_number(self, client, server):
        server.expect(_evaluated(value=True))
        assert client().number_variation("checkout_v2", CTX, 3) == 3

    def test_a_number_is_not_a_boolean(self, client, server):
        server.expect(_evaluated(value=1))
        assert client().bool_variation("checkout_v2", CTX, False) is False

    def test_a_non_finite_number_is_not_a_number(self, client, server):
        server.expect(Reply(body='{"key": "checkout_v2", "value": NaN}'))
        detail = client().variation_detail("checkout_v2", CTX, 3)

        assert (detail.value, detail.error_code) == (3, "TYPE_MISMATCH")

    def test_an_integer_default_accepts_a_float(self, client, server):
        server.expect(_evaluated(value=1.5, valueType="number"))
        assert client().number_variation("checkout_v2", CTX, 3) == 1.5

    @pytest.mark.parametrize("served", [[1, 2], "x", 4, False, {"a": 1}])
    def test_any_json_value_is_a_json_value(self, client, server, served):
        server.expect(_evaluated(value=served))
        assert client().json_variation("checkout_v2", CTX, {"d": 1}) == served

    def test_a_json_read_of_a_declared_string_flag_returns_the_default(self, client, server):
        server.expect(_evaluated(value="x", valueType="string"))
        assert client().json_variation("checkout_v2", CTX, ["d"]) == ["d"]

    def test_a_declared_json_flag_is_served_to_a_json_read(self, client, server):
        server.expect(_evaluated(value=[1], valueType="json"))
        assert client().json_variation("checkout_v2", CTX, []) == [1]

    def test_a_none_default_accepts_any_served_value(self, client, server):
        server.expect(_evaluated(value="x", valueType="string"))
        detail = client().variation_detail("checkout_v2", CTX, None)

        assert (detail.value, detail.error_code) == ("x", None)

    def test_a_string_read_of_a_number_returns_the_default(self, client, server):
        server.expect(_evaluated(value=5))
        assert client().string_variation("checkout_v2", CTX, "A") == "A"

    def test_a_mismatch_keeps_the_answer_fields(self, client, server):
        server.expect(_evaluated(value="x", variationId=3, rule=1, variant="b"))
        detail = client().variation_detail("checkout_v2", CTX, 0)

        assert (detail.variation_id, detail.rule, detail.variant) == (3, 1, "b")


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
        server.expect(_evaluated(key=key, value="served"))
        assert client().variation(key, CTX, "x") == "served"

    @pytest.mark.parametrize(
        ("context", "source_id"),
        [
            (FlagContext(), SOURCE),
            (FlagContext(user_id="   "), SOURCE),
            (FlagContext(profile_id="p-1"), None),
            (FlagContext(profile_id="  "), SOURCE),
            (FlagContext(session_id="s-1"), SOURCE),
            (None, SOURCE),
            ({"user_id": "u-1"}, SOURCE),
            ("u-1", SOURCE),
        ],
    )
    def test_a_context_the_service_cannot_answer_is_targeting_key_missing(
        self, client, server, logger, context, source_id
    ):
        c = client(source_id=source_id)
        detail = c.variation_detail("checkout_v2", context, "d")
        c.variation_detail("checkout_v2", context, "d")

        assert (detail.value, detail.reason, detail.error_code) == (
            "d",
            "error",
            "TARGETING_KEY_MISSING",
        )
        assert server.requests == []
        warned = [w for w in logger.calls["warning"] if "context needs" in w]
        assert len(warned) == 1
        assert '"checkout_v2"' in warned[0]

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

    def test_a_profile_with_a_configured_source_is_answered(self, client, server):
        server.expect(_evaluated(value="served"))
        assert client().variation("checkout_v2", FlagContext(profile_id="p-1"), "x") == "served"

    def test_each_key_warns_once(self, client, server, logger):
        c = client(source_id=None)
        for key in ("a", "b", "a", "b"):
            c.variation(key, FlagContext(), 0)

        assert len([w for w in logger.calls["warning"] if "context needs" in w]) == 2

    def test_all_flags_with_no_identity_is_empty_and_names_itself(self, client, server, logger):
        flags = client(source_id=None).all_flags(FlagContext(profile_id="p-1"))

        assert dict(flags) == {}
        assert server.requests == []
        assert logger.has("warning", '"(all_flags)": context needs either user_id')

    def test_the_context_carries_no_account_id(self):
        assert not hasattr(FlagContext(), "account_id")

    def test_a_closed_client_still_refuses(self, client, server):
        c = client()
        c.close()
        with pytest.raises(IntemptConfigError, match="client is closed"):
            c.variation("checkout_v2", CTX, False)
        with pytest.raises(IntemptConfigError, match="client is closed"):
            c.all_flags(CTX)


class _Hook:
    def __init__(self) -> None:
        self.errors: list = []

    def __call__(self, error) -> None:
        self.errors.append(error)

    @property
    def shapes(self) -> list[tuple]:
        return [(e.key, e.kind, e.status) for e in self.errors]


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

        assert c.variation("checkout_v2", CTX, "dflt") == "dflt"
        assert hook.shapes == [("checkout_v2", kind, status)]

    def test_an_unreachable_service_is_classified_as_network(self, client):
        hook = _Hook()
        c = client(on_flag_error=hook, host="127.0.0.1:1")

        assert c.variation("checkout_v2", CTX, 1) == 1
        assert hook.shapes == [("checkout_v2", "network", None)]

    def test_an_unexposed_read_reports_its_key(self, client, server):
        hook = _Hook()
        server.expect(Reply(status=500))
        c = client(on_flag_error=hook)

        assert c.variation("checkout_v2", CTX, 1, disable_exposure=True) == 1
        assert hook.shapes == [("checkout_v2", "server", 500)]

    def test_all_flags_reports_with_no_key(self, client, server):
        hook = _Hook()
        server.expect(Reply(status=500))
        c = client(on_flag_error=hook)

        assert dict(c.all_flags(CTX)) == {}
        assert hook.shapes == [(None, "server", 500)]

    def test_all_flags_reports_a_parse_error_with_no_key(self, client, server):
        hook = _Hook()
        server.expect(Reply(body='{"flags": 3}'))
        c = client(on_flag_error=hook)

        assert dict(c.all_flags(CTX)) == {}
        assert hook.shapes == [(None, "parse", None)]

    def test_a_hook_that_raises_is_swallowed_and_logged(self, client, server, logger):
        def boom(_error):
            raise RuntimeError("hook bug")

        server.expect(Reply(status=500))
        c = client(on_flag_error=boom)

        assert c.variation("checkout_v2", CTX, 7) == 7
        assert logger.has("error", "on_flag_error raised")

    def test_a_refused_key_is_logged_at_error_once_with_what_to_check(self, client, server, logger):
        server.expect(Reply(status=401), Reply(status=401))
        c = client()
        c.variation("checkout_v2", CTX, 0)
        c.variation("checkout_v2", CTX, 0)

        auth = [line for line in logger.calls["error"] if "401" in line]
        assert len(auth) == 1
        assert "refused with 401" in auth[0]
        assert f"(prefix {API_KEY.split('.')[0]})" in auth[0]
        assert API_KEY.split(".")[1] not in auth[0]
        assert f"source_id {SOURCE};" in auth[0]
        assert "serving defaults" in auth[0]
        assert any("refused with 401; using defaults" in d for d in logger.calls["debug"])

    def test_a_server_failure_is_a_warning_with_the_kind_and_status(self, client, server, logger):
        server.expect(Reply(status=500))
        client().variation("checkout_v2", CTX, 0)

        assert any("failed (server), using defaults" in w for w in logger.calls["warning"])
        assert logger.context["warning"][-1] == {"status": 500}

    def test_a_hook_that_raises_is_logged_with_its_traceback(self, client, server, caplog):
        import logging

        def hook(_error):
            raise RuntimeError("hook broke")

        caplog.set_level(logging.ERROR, logger="intempt.flaghook")
        server.expect(Reply(status=500))
        c = client(on_flag_error=hook, logger=logging.getLogger("intempt.flaghook"))

        assert c.variation("checkout_v2", CTX, "safe") == "safe"
        raised = [r for r in caplog.records if "on_flag_error raised" in r.getMessage()]
        assert len(raised) == 1 and raised[0].exc_info[0] is RuntimeError

    def test_an_error_that_is_not_an_api_error_is_network(self):
        from intempt._flags import classify

        assert classify("k", ValueError("x")) == classify("k", OSError("y"))
        assert (classify("k", ValueError("x")).kind, classify("k", ValueError("x")).status) == (
            "network",
            None,
        )

    def test_a_socket_timeout_is_a_timeout(self):
        from intempt._flags import classify

        assert classify(None, TimeoutError()).kind == "timeout"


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
        assert c.variation("checkout_v2", CTX, 1) == 1
        assert time.monotonic() - started < 0.5
        assert hook.shapes == [("checkout_v2", "timeout", None)]

    def test_tracking_keeps_its_own_timeout_on_a_connection_a_flag_read_used(self, client, server):
        server.expect(_evaluated(), Reply(delay_s=0.3))
        c = client(timeout=5, flag_timeout=0.1)
        c.variation("checkout_v2", CTX, False)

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
        assert c.variation("checkout_v2", CTX, "d") == "d"
        assert time.monotonic() - started < 0.5
        writer.join()
        assert hook.shapes == [("checkout_v2", "timeout", None)]
        assert len(server.requests) == 1

    def test_a_slot_wait_that_runs_out_never_reached_the_server(self, client, server):
        from intempt import IntemptApiError

        transport = client(max_concurrent_requests=1)._transport
        transport._semaphore.acquire()
        with pytest.raises(IntemptApiError, match=r"^no request slot free within 0.05s$") as caught:
            transport.post(EVALUATE, {}, timeout=0.05)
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
    """F32 hybrid exposure: the prefetch records nothing; the first read of a served key does."""

    def test_maps_every_returned_key_to_its_value(self, client, server):
        server.expect(_all(_flag("a", 1), _flag("b", None, reason="off"), _flag("c", False)))
        flags = client().all_flags(CTX)

        assert sorted(flags) == ["a", "b", "c"]
        assert len(flags) == 3
        assert flags["a"] == 1
        assert flags["b"] is None
        assert flags["c"] is False

    def test_a_row_without_a_usable_key_is_skipped(self, client, server):
        server.expect(_all({"value": 1}, _flag("", 2), _flag(None, 3), _flag("ok", 4)))
        assert list(client().all_flags(CTX)) == ["ok"]

    def test_the_prefetch_itself_exposes_nothing(self, client, server):
        server.expect(_all(_flag("a", 1, variationId=11)))
        client().all_flags(CTX)

        assert _paths(server) == [ALL]

    def test_the_first_read_of_a_served_key_exposes_it_once(self, client, server):
        server.expect(_all(_flag("a", 1, variationId=11)))
        flags = client().all_flags(FlagContext(user_id="u-1", profile_id="p-1", session_id="s-1"))

        assert flags["a"] == 1
        assert flags["a"] == 1
        wait_until(lambda: EXPOSE in _paths(server))
        time.sleep(0.05)
        exposes = [r for r in server.requests if r.path == EXPOSE]
        assert len(exposes) == 1
        assert exposes[0].body == {
            "identification": IDENTIFICATION,
            "device": "all",
            "sessionId": "s-1",
            "key": "a",
            "variationId": 11,
        }

    def test_an_expose_without_a_session_sends_none(self, client, server):
        server.expect(_all(_flag("a", 1, variationId=11)))
        client().all_flags(FlagContext(user_id="u-1"))["a"]

        wait_until(lambda: EXPOSE in _paths(server))
        assert "sessionId" not in server.requests[-1].body

    def test_listing_counting_and_membership_expose_nothing(self, client, server):
        server.expect(_all(_flag("a", 1, variationId=11), _flag("b", 2, variationId=22)))
        flags = client().all_flags(CTX)

        assert "a" in flags and "z" not in flags
        assert len(flags) == 2
        assert list(flags) == ["a", "b"]
        assert list(flags.keys()) == ["a", "b"]
        assert "a" in repr(flags)
        assert "1" not in repr(flags)
        # The sync point: one deliberate read, so every exposure the lines above caused has landed.
        flags["b"]
        wait_until(lambda: EXPOSE in _paths(server))
        time.sleep(0.05)
        assert [r.body["key"] for r in server.requests if r.path == EXPOSE] == ["b"]

    def test_get_exposes_the_key_it_reads(self, client, server):
        server.expect(_all(_flag("a", 1, variationId=11)))
        flags = client().all_flags(CTX)

        assert flags.get("a") == 1
        assert flags.get("missing", "d") == "d"
        wait_until(lambda: EXPOSE in _paths(server))
        assert server.requests[-1].body["key"] == "a"

    def test_reading_every_value_exposes_every_served_key(self, client, server):
        server.expect(_all(_flag("a", 1, variationId=11), _flag("b", 2, variationId=22)))
        flags = client().all_flags(CTX)

        assert dict(flags.items()) == {"a": 1, "b": 2}
        wait_until(lambda: len([r for r in server.requests if r.path == EXPOSE]) == 2)
        assert sorted(r.body["key"] for r in server.requests if r.path == EXPOSE) == ["a", "b"]

    def test_a_key_with_nothing_served_or_no_variation_is_not_exposed(self, client, server):
        server.expect(
            _all(
                _flag("off", None, variationId=1),
                _flag("unnamed", 2),
                _flag("odd", 3, variationId="4"),
                _flag("served", 5, variationId=55),
            )
        )
        flags = client().all_flags(CTX)
        assert (flags["off"], flags["unnamed"], flags["odd"]) == (None, 2, 3)
        flags["served"]

        wait_until(lambda: EXPOSE in _paths(server))
        time.sleep(0.05)
        assert [r.body["key"] for r in server.requests if r.path == EXPOSE] == ["served"]

    def test_each_map_exposes_once(self, client, server):
        server.expect(_all(_flag("a", 1, variationId=11)), _all(_flag("a", 1, variationId=11)))
        c = client()
        first, second = c.all_flags(CTX), c.all_flags(CTX)
        first["a"]
        second["a"]

        wait_until(lambda: len([r for r in server.requests if r.path == EXPOSE]) == 2)

    def test_a_failed_exposure_warns_once_per_kind_and_never_throws(self, client, server, logger):
        server.expect(
            _all(_flag("a", 1, variationId=11), _flag("b", 2, variationId=22)),
            Reply(status=500),
            Reply(status=500),
        )
        flags = client().all_flags(CTX)
        assert (flags["a"], flags["b"]) == (1, 2)

        wait_until(lambda: len([r for r in server.requests if r.path == EXPOSE]) == 2)
        wait_until(lambda: logger.has("warning", "was not recorded"))
        time.sleep(0.05)
        lines = [w for w in logger.calls["warning"] if "was not recorded" in w]
        assert len(lines) == 1
        assert '"a"' in lines[0] or '"b"' in lines[0]
        assert "(server 500)" in lines[0]

    def test_a_network_failed_exposure_names_the_kind_without_a_status(self, client, logger):
        c = client(host="127.0.0.1:1")
        flags = c._flags._map({"a": 1}, {"a": 11}, {"identification": {"userId": "u-1"}})
        flags["a"]

        wait_until(lambda: logger.has("warning", "was not recorded"))
        assert logger.has("warning", "(network); further network failures are not logged")

    def test_nothing_is_exposed_after_close(self, client, server, logger):
        server.expect(_all(_flag("a", 1, variationId=11)))
        c = client()
        flags = c.all_flags(CTX)
        c.close()

        assert flags["a"] == 1
        time.sleep(0.1)
        assert _paths(server) == [ALL]
        assert not logger.has("warning", "was not recorded")

    def test_a_full_exposure_queue_drops_and_warns_once(self, client, server, logger):
        class Full:
            def submit(self, task):
                return False

        server.expect(_all(_flag("a", 1, variationId=11), _flag("b", 2, variationId=22)))
        c = client()
        c._flags._sender = Full()
        flags = c.all_flags(CTX)
        flags["a"]
        flags["b"]

        lines = [w for w in logger.calls["warning"] if "exposure queue is full" in w]
        assert lines == ["[intempt] flag exposure queue is full; dropping exposures (first: 'a')"]

    def test_an_accepted_exposure_does_not_warn(self, client, server, logger):
        server.expect(_all(_flag("a", 1, variationId=11)))
        client().all_flags(CTX)["a"]

        wait_until(lambda: EXPOSE in _paths(server))
        assert not logger.has("warning", "queue is full")

    def test_the_sender_refuses_past_its_bound(self):
        import queue

        from intempt._flags import _Sender

        sender = _Sender()
        sender._queue = queue.Queue(1)
        sender._thread = threading.current_thread()
        assert sender.submit(lambda: None) is True
        assert sender.submit(lambda: None) is False
        sender.close()

    def test_background_threads_are_daemons(self, streaming_threads):
        assert streaming_threads == {"intempt-flag-expose": True, "intempt-flag-stream": True}


@pytest.fixture
def streaming_threads(client, server):
    script = server.stream()
    server.expect(_evaluated(), _all(_flag("a", 1, variationId=11)))
    c = client()
    c.variation("checkout_v2", CTX, False)
    c.all_flags(CTX)["a"]
    assert script.opened.wait(3)
    wait_until(lambda: EXPOSE in _paths(server))
    names = ("intempt-flag-expose", "intempt-flag-stream")
    return {t.name: t.daemon for t in threading.enumerate() if t.name in names}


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
    from intempt import FlagDetail, FlagError

    error = FlagError(key="k", kind="server", status=500)
    detail = FlagDetail("v", "error", error)
    assert (detail.value, detail.reason, detail.error) == ("v", "error", error)
