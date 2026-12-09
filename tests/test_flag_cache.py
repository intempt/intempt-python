"""F15 for a server SDK: a 24 h last-known fallback when a flag read fails.

A read always asks the server. Only when that ask fails in a way that may recover does the last
served value come back, with reason ``cached``. The process boundary is the other trap: a worker
forked from a parent that read a flag keeps that fallback but starts its own sockets and queue
(``postfork()``, as LaunchDarkly Python).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from intempt import FlagContext
from intempt._flags import CACHE_TTL_S, Flags
from tests.conftest import Reply

CTX = FlagContext(user_id="u-1")
KEY = "checkout_v2"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _served(value: Any = True, key: str = KEY, **fields: Any) -> Reply:
    return Reply(body=json.dumps({"choices": [], "flags": {key: {"value": value, **fields}}}))


def _flags_none() -> Reply:
    return Reply(body=json.dumps({"choices": [], "flags": {}}))


@pytest.fixture
def clocked(client):
    def build(**overrides: Any):
        c = client(**overrides)
        clock = Clock()
        c._flags = Flags(c._transport, lambda: c._config, c._exposures, clock=clock)
        return c, clock

    return build


class TestLastKnownFallback:
    """A failure that may recover serves the last value, reason cached."""

    @pytest.mark.parametrize(
        "failure", [Reply(status=500), Reply(status=429), Reply(status=408), Reply(body="<html>")]
    )
    def test_a_recoverable_failure_serves_the_last_value(self, clocked, server, failure):
        server.expect(_served("B", variationId=4), failure)
        c, _ = clocked()
        c.variation(KEY, CTX, "A")

        detail = c.variation_detail(KEY, CTX, "A")
        assert (detail.value, detail.reason, detail.variation_id) == ("B", "cached", 4)
        assert detail.error is None

    def test_an_unreachable_service_serves_the_last_value(self, clocked, server):
        server.expect(_served("B"))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")
        c.set_config(host="127.0.0.1:1")

        assert c.variation_detail(KEY, CTX, "A").reason == "cached"

    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    def test_a_caller_or_key_problem_does_not(self, clocked, server, status):
        server.expect(_served("B"), Reply(status=status))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")

        detail = c.variation_detail(KEY, CTX, "A")
        assert (detail.value, detail.reason, detail.error_code) == ("A", "error", "GENERAL")

    def test_a_cached_read_still_reports_the_failure_to_the_hook(self, clocked, server):
        heard: list = []
        server.expect(_served("B"), Reply(status=500))
        c, _ = clocked(on_flag_error=heard.append)
        c.variation(KEY, CTX, "A")

        assert c.variation(KEY, CTX, "A") == "B"
        assert [(e.kind, e.status) for e in heard] == [("server", 500)]

    def test_a_cached_read_queues_no_exposure(self, clocked, server):
        server.expect(_served("B", variationId=4), Reply(status=500))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")
        c.variation(KEY, CTX, "A")
        c.close()

        exposed = [
            e for r in server.requests if r.path == "/v1/expose" for e in r.body["exposures"]
        ]
        assert exposed == [{"key": KEY, "variationId": 4}]

    def test_a_key_the_answer_left_out_is_forgotten(self, clocked, server):
        server.expect(_served("B"), _flags_none(), Reply(status=500))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")

        assert c.variation_detail(KEY, CTX, "A").error_code == "FLAG_NOT_FOUND"
        detail = c.variation_detail(KEY, CTX, "A")
        assert (detail.value, detail.reason, detail.error_code) == ("A", "error", "GENERAL")

    def test_nothing_served_is_forgotten(self, clocked, server):
        server.expect(_served("B"), _served(None, reason="killed"), Reply(status=500))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")
        c.variation(KEY, CTX, "A")

        assert c.variation_detail(KEY, CTX, "A").reason == "error"

    def test_the_last_value_expires_after_a_day(self, clocked, server):
        server.expect(_served("B"), Reply(status=500), Reply(status=500), Reply(status=500))
        c, clock = clocked()
        c.variation(KEY, CTX, "A")

        clock.now += CACHE_TTL_S
        assert c.variation_detail(KEY, CTX, "A").reason == "cached"
        clock.now += 0.001
        assert c.variation_detail(KEY, CTX, "A").reason == "error"
        assert c.variation_detail(KEY, CTX, "A").reason == "error"
        assert CACHE_TTL_S == 24 * 60 * 60

    def test_the_cached_value_is_type_checked(self, clocked, server):
        server.expect(_served("B"), Reply(status=500))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")

        detail = c.variation_detail(KEY, CTX, 0)
        assert (detail.value, detail.error_code) == (0, "TYPE_MISMATCH")

    def test_another_person_is_not_served_from_this_ones_entry(self, clocked, server):
        server.expect(_served("B"), Reply(status=500), Reply(status=500))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")

        assert c.variation(KEY, FlagContext(user_id="u-2"), "A") == "A"
        assert c.variation(KEY, CTX, "A") == "B"

    def test_another_key_is_not_served_from_this_ones_entry(self, clocked, server):
        server.expect(_served("B"), Reply(status=500))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")

        assert c.variation("other", CTX, "x") == "x"


class TestCacheBound:
    def test_the_oldest_entry_is_dropped_at_the_cap(self, clocked, server):
        server.expect(
            _served("1", key="a"), _served("2", key="b"), _served("3", key="c"), Reply(status=500)
        )
        server.expect(Reply(status=500), Reply(status=500))
        c, _ = clocked()
        c._flags._cache_max = 2
        for key in ("a", "b", "c"):
            c.variation(key, CTX, "x")

        assert c.variation("a", CTX, "x") == "x"
        assert c.variation("b", CTX, "x") == "2"
        assert c.variation("c", CTX, "x") == "3"

    def test_a_rewrite_moves_an_entry_to_the_young_end(self, clocked, server):
        server.expect(_served("1", key="a"), _served("2", key="b"), _served("1b", key="a"))
        server.expect(_served("3", key="c"), Reply(status=500), Reply(status=500))
        c, _ = clocked()
        c._flags._cache_max = 2
        c.variation("a", CTX, "x")
        c.variation("b", CTX, "x")
        c.variation("a", CTX, "x")
        c.variation("c", CTX, "x")

        assert c.variation("a", CTX, "x") == "1b"
        assert c.variation("b", CTX, "x") == "x"


class TestFork:
    def test_postfork_keeps_the_fallback_and_stays_usable(self, clocked, server):
        server.expect(_served("B"), Reply(status=500))
        c, _ = clocked()
        c.variation(KEY, CTX, "A")

        c.postfork()
        assert c.variation_detail(KEY, CTX, "A").reason == "cached"

    def test_postfork_drops_the_parents_pooled_sockets(self, client, server):
        server.expect(_served(), _served())
        c = client()
        c.variation(KEY, CTX, False)

        c.postfork()
        c.variation(KEY, CTX, False)
        assert server.requests[0].socket_id != server.requests[1].socket_id

    def test_postfork_on_a_client_that_never_read_a_flag_is_harmless(self, client, server):
        c = client()
        c.postfork()
        c.postfork()
        assert server.requests == []
