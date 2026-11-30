"""F15 for a server SDK: one stream and a 60 s cache per process, and a 24 h last-known fallback.

While ``/flags/stream`` is connected an answer younger than 60 s is served without asking, because
the stream drops a changed key at once; without a stream every read asks. The process boundary is
the trap: a worker forked from a parent that read a flag inherits a "connected" stream whose thread
did not survive the fork, so the child must start over (``postfork()``, as LaunchDarkly Python).
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any

import pytest

from intempt import FlagContext
from intempt._flags import CACHE_TTL_S, FRESH_TTL_S
from tests.conftest import ORG, PROJECT, Reply, wait_until

CTX = FlagContext(user_id="u-1")
BASE = f"/v1/{ORG}/projects/{PROJECT}"
EVALUATE = f"{BASE}/flags/evaluate"
STREAM = f"{BASE}/flags/stream"
ALL = f"{BASE}/flags/all"


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _served(
    value: Any = True, key: str = "checkout_v2", delay_s: float = 0.0, **fields: Any
) -> Reply:
    return Reply(body=json.dumps({"key": key, "value": value, **fields}), delay_s=delay_s)


def _evaluations(server) -> int:
    return len([r for r in server.requests if r.path == EVALUATE])


@pytest.fixture
def streaming(client, server):
    """A client whose stream is connected, with a controllable clock."""

    def build(**overrides: Any):
        script = server.stream()
        c = client(**overrides)
        c._flags._clock = Clock()
        c._flags._stream.start()
        wait_until(lambda: c._flags._stream.connected)
        return c, script

    return build


class TestFreshCache:
    def test_a_read_while_connected_is_served_from_memory(self, streaming, server):
        server.expect(_served("B", reason="targeted"))
        c, _ = streaming()

        assert c.variation("checkout_v2", CTX, "A") == "B"
        detail = c.variation_detail("checkout_v2", CTX, "A")
        assert (detail.value, detail.reason) == ("B", "targeted")
        assert _evaluations(server) == 1

    def test_a_cached_exposing_read_sends_nothing(self, streaming, server):
        server.expect(_served("B", variationId=7))
        c, _ = streaming()

        for _ in range(3):
            assert c.variation("checkout_v2", CTX, "A") == "B"

        assert [r.path for r in server.requests if r.path != STREAM] == [EVALUATE]

    def test_another_session_exposing_read_is_not_served_from_the_first_sessions_entry(
        self, streaming, server
    ):
        server.expect(_served("B", variationId=7), _served("B", variationId=7))
        c, _ = streaming()

        c.variation("checkout_v2", FlagContext(user_id="u-1", session_id="s-1"), "A")
        c.variation("checkout_v2", FlagContext(user_id="u-1", session_id="s-2"), "A")

        sent = [r.body["sessionId"] for r in server.requests if r.path == EVALUATE]
        assert sent == ["s-1", "s-2"]

    @pytest.mark.parametrize(
        ("first", "second"),
        [("s-1", " s-1 "), (None, "  "), ("  ", None), (None, None)],
    )
    def test_the_same_normalized_session_is_a_hit(self, streaming, server, first, second):
        server.expect(_served("B", variationId=7))
        c, _ = streaming()

        c.variation("checkout_v2", FlagContext(user_id="u-1", session_id=first), "A")
        c.variation("checkout_v2", FlagContext(user_id="u-1", session_id=second), "A")

        assert _evaluations(server) == 1

    def test_a_session_and_no_session_do_not_share_an_exposure(self, streaming, server):
        server.expect(_served("B", variationId=7), _served("B", variationId=7))
        c, _ = streaming()

        c.variation("checkout_v2", CTX, "A")
        c.variation("checkout_v2", FlagContext(user_id="u-1", session_id="s-1"), "A")

        assert _evaluations(server) == 2

    def test_a_disable_exposure_read_uses_an_entry_of_another_session(self, streaming, server):
        server.expect(_served("B", variationId=7))
        c, _ = streaming()

        c.variation("checkout_v2", FlagContext(user_id="u-1", session_id="s-1"), "A")
        other = FlagContext(user_id="u-1", session_id="s-2")
        assert c.variation("checkout_v2", other, "A", disable_exposure=True) == "B"

        assert _evaluations(server) == 1

    def test_an_unexposed_answer_never_serves_an_exposing_read(self, streaming, server):
        server.expect(
            Reply(body=json.dumps({"flags": [{"key": "checkout_v2", "value": "B"}]})),
            _served("C", variationId=7),
        )
        c, _ = streaming()

        assert c.variation("checkout_v2", CTX, "A", disable_exposure=True) == "B"
        assert c.variation("checkout_v2", CTX, "A") == "C"
        assert _evaluations(server) == 1

    def test_an_unexposed_read_is_served_from_memory_without_an_exposure(self, streaming, server):
        server.expect(
            Reply(
                body=json.dumps({"flags": [{"key": "checkout_v2", "value": "B", "variationId": 7}]})
            )
        )
        c, _ = streaming()

        for _ in range(2):
            assert c.variation("checkout_v2", CTX, "A", disable_exposure=True) == "B"
        assert [r.path for r in server.requests if r.path != STREAM] == [ALL]

    def test_without_a_stream_every_read_asks(self, client, server):
        server.expect(_served("B"), _served("C"))
        c = client()

        assert c.variation("checkout_v2", CTX, "A") == "B"
        assert c.variation("checkout_v2", CTX, "A") == "C"
        assert _evaluations(server) == 2

    def test_the_stream_is_opened_once_with_the_key_and_lib_headers(self, client, server):
        server.expect(_served(), _served())
        c = client()
        c.variation("checkout_v2", CTX, False)
        c.variation("checkout_v2", CTX, False)

        wait_until(lambda: len(server.stream_requests) >= 1)
        first = server.stream_requests[0]
        assert (first.method, first.path) == ("GET", STREAM)
        assert first.headers["accept"] == "text/event-stream"
        assert first.headers["authorization"].startswith("Basic ")
        assert first.headers["x-intempt-lib"].startswith("intempt-python/")
        assert len(server.stream_requests) == 1

    def test_an_answer_older_than_the_fresh_ttl_is_asked_again(self, streaming, server):
        server.expect(_served("B"), _served("C"))
        c, _ = streaming()
        c.variation("checkout_v2", CTX, "A")

        c._flags._clock.now += FRESH_TTL_S
        assert c.variation("checkout_v2", CTX, "A") == "B"
        c._flags._clock.now += 0.001
        assert c.variation("checkout_v2", CTX, "A") == "C"
        assert FRESH_TTL_S == 60

    def test_another_person_is_not_served_from_this_ones_entry(self, streaming, server):
        server.expect(_served("B"), _served("C"))
        c, _ = streaming()
        c.variation("checkout_v2", CTX, "A")

        assert c.variation("checkout_v2", FlagContext(user_id="u-2"), "A") == "C"

    def test_a_profile_identity_is_its_own_entry(self, streaming, server):
        server.expect(_served("B"), _served("C"), _served("D"))
        c, _ = streaming()
        c.variation("checkout_v2", FlagContext(user_id="u-1", profile_id="p-1"), "A")

        assert c.variation("checkout_v2", FlagContext(user_id="u-1"), "A") == "C"
        # The profile is what buckets when it is present, so a different user with that profile is
        # the same person.
        assert c.variation("checkout_v2", FlagContext(user_id="u-9", profile_id="p-1"), "A") == "B"
        assert c.variation("checkout_v2", FlagContext(profile_id="p-2"), "A") == "D"

    def test_without_a_source_the_profile_does_not_key_the_entry(self, streaming, server):
        server.expect(_served("B"), _served("C"))
        c, _ = streaming(source_id=None)
        c.variation("checkout_v2", FlagContext(user_id="u-1", profile_id="p-1"), "A")

        assert c.variation("checkout_v2", FlagContext(user_id="u-1", profile_id="p-2"), "A") == "B"
        assert c.variation("checkout_v2", FlagContext(user_id="u-2", profile_id="p-1"), "A") == "C"

    def test_a_typed_read_of_a_cached_entry_is_still_type_checked(self, streaming, server):
        server.expect(_served("B"))
        c, _ = streaming()
        c.variation("checkout_v2", CTX, "A")

        detail = c.variation_detail("checkout_v2", CTX, False)
        assert (detail.value, detail.error_code) == (False, "TYPE_MISMATCH")
        assert _evaluations(server) == 1

    def test_nothing_served_is_not_cached(self, streaming, server):
        server.expect(_served(None, reason="killed"), _served("B"))
        c, _ = streaming()
        c.variation("checkout_v2", CTX, "A")

        assert c.variation("checkout_v2", CTX, "A") == "B"

    def test_a_disable_exposure_read_is_answered_from_memory_too(self, streaming, server):
        server.expect(_served("B"))
        c, _ = streaming()
        c.variation("checkout_v2", CTX, "A")

        assert c.variation("checkout_v2", CTX, "A", disable_exposure=True) == "B"
        assert len(server.requests) == 1

    def test_the_oldest_entry_is_dropped_at_the_cap(self, streaming, server):
        server.expect(_served("1", key="a"), _served("2", key="b"), _served("3", key="c"))
        server.expect(_served("4", key="a"))
        c, _ = streaming()
        c._flags._cache_max = 2
        for key in ("a", "b", "c"):
            c.variation(key, CTX, "x")

        assert c.variation("b", CTX, "x") == "2"
        assert c.variation("c", CTX, "x") == "3"
        assert c.variation("a", CTX, "x") == "4"
        assert len(server.requests) == 4

    def test_a_rewrite_moves_an_entry_to_the_young_end(self, streaming, server):
        server.expect(_served("1", key="a"), _served("2", key="b"), _served("1b", key="a"))
        server.expect(_served("3", key="c"), _served("2b", key="b"))
        c, _ = streaming()
        c._flags._cache_max = 2
        c.variation("a", CTX, "x")
        c.variation("b", CTX, "x")
        c._flags._clock.now += FRESH_TTL_S + 1
        c.variation("a", CTX, "x")
        c._flags._clock.now -= FRESH_TTL_S + 1
        c.variation("c", CTX, "x")

        assert c.variation("a", CTX, "x") == "1b"
        assert c.variation("b", CTX, "x") == "2b"


class TestStreamDrops:
    def test_a_changed_key_is_dropped_at_once(self, streaming, server):
        server.expect(_served("B"), _served(None, reason="killed"))
        c, script = streaming()
        c.variation("checkout_v2", CTX, "A")

        script.event("flags_changed", '{"reason": "kill", "keys": ["checkout_v2"]}')
        wait_until(lambda: not c._flags._cache)
        detail = c.variation_detail("checkout_v2", CTX, "A")
        assert (detail.value, detail.reason) == ("A", "killed")

    def test_an_unchanged_key_stays(self, streaming, server):
        server.expect(_served("B"), _served("1", key="other"))
        c, script = streaming()
        c.variation("checkout_v2", CTX, "A")
        c.variation("other", CTX, "x")

        script.event("flags_changed", '{"keys": ["other"]}')
        wait_until(lambda: len(c._flags._cache) == 1)
        assert c.variation("checkout_v2", CTX, "A") == "B"
        assert len(server.requests) == 2

    @pytest.mark.parametrize(
        "data", ['{"keys": []}', "not json", '{"keys": [1]}', '{"keys": "x"}', "[]"]
    )
    def test_an_empty_or_unreadable_event_drops_everything(self, streaming, server, data):
        server.expect(_served("B"), _served("1", key="other"))
        c, script = streaming()
        c.variation("checkout_v2", CTX, "A")
        c.variation("other", CTX, "x")

        script.event("flags_changed", data)
        wait_until(lambda: not c._flags._cache)

    def test_an_event_of_another_name_drops_nothing(self, streaming, server):
        server.expect(_served("B"))
        c, script = streaming()
        c.variation("checkout_v2", CTX, "A")

        script.event("something_else", '{"keys": ["checkout_v2"]}')
        script.send(": keepalive\n\n")
        script.event("flags_changed", '{"keys": ["unrelated"]}')
        wait_until(lambda: c._flags._stream_events >= 1)
        assert c.variation("checkout_v2", CTX, "A") == "B"
        assert len(server.requests) == 1

    def test_a_drop_during_a_read_keeps_its_answer_from_being_trusted(self, streaming, server):
        server.expect(_served("old", delay_s=0.4), _served("new"))
        c, script = streaming()
        reader = threading.Thread(target=c.variation, args=("checkout_v2", CTX, "A"))
        reader.start()
        wait_until(lambda: len(server.requests) == 1)
        script.event("flags_changed", '{"keys": ["checkout_v2"]}')
        wait_until(lambda: c._flags._stream_events >= 1)
        reader.join()

        assert c.variation("checkout_v2", CTX, "A") == "new"

    def test_a_drop_of_another_key_during_a_read_keeps_it_trusted(self, streaming, server):
        server.expect(_served("old", delay_s=0.4))
        c, script = streaming()
        reader = threading.Thread(target=c.variation, args=("checkout_v2", CTX, "A"))
        reader.start()
        wait_until(lambda: len(server.requests) == 1)
        script.event("flags_changed", '{"keys": ["other"]}')
        wait_until(lambda: c._flags._stream_events >= 1)
        reader.join()

        assert c.variation("checkout_v2", CTX, "A") == "old"
        assert len(server.requests) == 1

    def test_a_disconnect_during_a_read_keeps_its_answer_from_being_trusted(
        self, streaming, server
    ):
        server.expect(_served("old", delay_s=0.4), _served("new"))
        c, script = streaming()
        again = server.stream()
        reader = threading.Thread(target=c.variation, args=("checkout_v2", CTX, "A"))
        reader.start()
        wait_until(lambda: len(server.requests) == 1)
        script.end()
        wait_until(lambda: not c._flags._stream.connected)
        reader.join()
        assert again.opened.wait(5)
        wait_until(lambda: c._flags._stream.connected)

        assert c.variation("checkout_v2", CTX, "A") == "new"

    def test_a_lost_stream_makes_every_read_ask(self, streaming, server):
        server.expect(_served("B"), _served("C"))
        c, script = streaming()
        c.variation("checkout_v2", CTX, "A")

        script.end()
        wait_until(lambda: not c._flags._stream.connected)
        assert c.variation("checkout_v2", CTX, "A") == "C"

    def test_an_answer_from_before_a_reconnect_is_not_fresh(self, streaming, server):
        server.expect(_served("B"), _served("C"))
        c, script = streaming()
        c.variation("checkout_v2", CTX, "A")
        c._flags._clock.now += 1
        again = server.stream()

        script.end()
        wait_until(lambda: again.opened.is_set(), timeout=5)
        wait_until(lambda: c._flags._stream.connected)
        assert c.variation("checkout_v2", CTX, "A") == "C"

    def test_a_read_that_began_before_the_stream_connected_is_not_trusted(self, client, server):
        server.expect(_served("B"), _served("C"))
        script = server.stream()
        c = client()
        c._flags._clock = Clock()
        assert c.variation("checkout_v2", CTX, "A") == "B"
        assert script.opened.wait(3)
        wait_until(lambda: c._flags._stream.connected)

        assert c.variation("checkout_v2", CTX, "A") == "C"


class TestLastKnownFallback:
    """Without a fresh answer, a failure that may recover serves the last value, reason cached."""

    @pytest.mark.parametrize(
        "failure", [Reply(status=500), Reply(status=429), Reply(status=408), Reply(body="<html>")]
    )
    def test_a_recoverable_failure_serves_the_last_value(self, client, server, failure):
        server.expect(_served("B", variationId=4), failure)
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")

        detail = c.variation_detail("checkout_v2", CTX, "A")
        assert (detail.value, detail.reason, detail.variation_id) == ("B", "cached", 4)
        assert detail.error is None

    def test_an_unreachable_service_serves_the_last_value(self, client, server):
        server.expect(_served("B"))
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")
        c.set_config(host="127.0.0.1:1")

        assert c.variation_detail("checkout_v2", CTX, "A").reason == "cached"

    @pytest.mark.parametrize("status", [400, 401, 403])
    def test_a_caller_or_key_problem_does_not(self, client, server, status):
        server.expect(_served("B"), Reply(status=status))
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")

        detail = c.variation_detail("checkout_v2", CTX, "A")
        assert (detail.value, detail.reason, detail.error_code) == ("A", "error", "GENERAL")

    def test_a_deleted_flag_is_forgotten(self, client, server):
        server.expect(_served("B"), Reply(status=404), Reply(status=500))
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")

        assert c.variation_detail("checkout_v2", CTX, "A").error_code == "FLAG_NOT_FOUND"
        detail = c.variation_detail("checkout_v2", CTX, "A")
        assert (detail.value, detail.error_code) == ("A", "GENERAL")

    def test_a_key_all_left_out_is_forgotten(self, client, server):
        server.expect(
            _served("B"), Reply(body='{"flags": []}'), Reply(status=500), Reply(status=500)
        )
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")

        assert c.variation_detail("checkout_v2", CTX, "A", disable_exposure=True).error_code == (
            "FLAG_NOT_FOUND"
        )
        assert c.variation_detail("checkout_v2", CTX, "A").reason == "error"

    def test_nothing_served_is_forgotten(self, client, server):
        server.expect(_served("B"), _served(None, reason="killed"), Reply(status=500))
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")
        c.variation("checkout_v2", CTX, "A")

        assert c.variation_detail("checkout_v2", CTX, "A").reason == "error"

    def test_the_last_value_expires_after_a_day(self, client, server):
        server.expect(_served("B"), Reply(status=500), Reply(status=500), Reply(status=500))
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")

        c._flags._clock.now += CACHE_TTL_S
        assert c.variation_detail("checkout_v2", CTX, "A").reason == "cached"
        c._flags._clock.now += 0.001
        assert c.variation_detail("checkout_v2", CTX, "A").reason == "error"
        assert c.variation_detail("checkout_v2", CTX, "A").reason == "error"
        assert CACHE_TTL_S == 24 * 60 * 60

    def test_the_cached_value_is_type_checked(self, client, server):
        server.expect(_served("B"), Reply(status=500))
        c = client()
        c._flags._clock = Clock()
        c.variation("checkout_v2", CTX, "A")

        detail = c.variation_detail("checkout_v2", CTX, 0)
        assert (detail.value, detail.error_code) == (0, "TYPE_MISMATCH")


class TestFork:
    """F15: one stream per process, created after the fork."""

    def test_postfork_starts_the_flag_state_over(self, streaming, server):
        server.expect(_served("B"), _served("C"), _served("D"))
        c, _ = streaming()
        c.variation("checkout_v2", CTX, "A")
        again = server.stream()

        c.postfork()
        assert not c._flags._stream.connected
        c._flags._stream.start()
        assert again.opened.wait(3)
        wait_until(lambda: c._flags._stream.connected)
        # The parent's entries are kept for the outage fallback but never served as fresh, even
        # once this process's own stream is up.
        assert c.variation("checkout_v2", CTX, "A") == "C"
        assert len(server.stream_requests) == 2

    def test_postfork_drops_the_parents_pooled_sockets(self, client, server):
        server.expect(_served(), _served())
        c = client()
        c.variation("checkout_v2", CTX, False)

        c.postfork()
        c.variation("checkout_v2", CTX, False)
        assert server.requests[0].socket_id != server.requests[1].socket_id

    def test_postfork_on_a_client_that_never_read_a_flag_is_harmless(self, client, server):
        c = client()
        c.postfork()
        c.postfork()
        assert server.stream_requests == []

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
    def test_a_forked_child_does_not_trust_the_parents_stream(self, streaming, server):
        server.expect(_served("B"), _served("child"))
        c, _ = streaming()
        c.variation("checkout_v2", CTX, "A")
        server.stream()

        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the child, which coverage does not follow
            ok = (not c._flags._stream.connected) and c.variation(
                "checkout_v2", CTX, "A"
            ) == "child"
            os._exit(0 if ok else 1)
        _, status = os.waitpid(pid, 0)

        assert os.waitstatus_to_exitcode(status) == 0
        assert c._flags._stream.connected
        assert c.variation("checkout_v2", CTX, "A") == "B"
