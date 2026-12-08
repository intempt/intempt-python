"""Exposures are queued and sent in batches to ``POST /v1/expose`` (C-5.7, plan.md item 24)."""

from __future__ import annotations

import dataclasses
import json
import socket
import threading
import time

from intempt import ChooseContext
from intempt._exposure import ExposureQueue
from tests.conftest import Reply, wait_until


def _queue(client, interval: float = 60.0) -> ExposureQueue:
    c = client()
    return ExposureQueue(c._transport, lambda: c._config, interval=interval)


WHO = {"userId": "u-1"}


class TestBatching:
    def test_items_for_one_visitor_go_in_one_request(self, client, server):
        q = _queue(client)
        q.add(WHO, "s-1", {"experienceId": 1, "variantId": 2})
        q.add(WHO, "s-1", {"key": "f", "variationId": 9})
        q.flush()

        assert [r.path for r in server.requests] == ["/v1/expose"]
        assert server.requests[0].body == {
            "identification": WHO,
            "sessionId": "s-1",
            "exposures": [
                {"experienceId": 1, "variantId": 2},
                {"key": "f", "variationId": 9},
            ],
        }

    def test_visitors_and_sessions_are_not_mixed(self, client, server):
        q = _queue(client)
        q.add({"userId": "a"}, "s", {"key": "f", "variationId": 1})
        q.add({"userId": "b"}, "s", {"key": "f", "variationId": 1})
        q.add({"userId": "a"}, "t", {"key": "f", "variationId": 1})
        q.flush()

        assert len(server.requests) == 3

    def test_a_request_never_carries_more_than_100(self, client, server):
        q = _queue(client)
        for i in range(250):
            q.add(WHO, None, {"key": "f", "variationId": i})
        q.flush()

        sizes = sorted(len(r.body["exposures"]) for r in server.requests)
        assert sizes == [50, 100, 100]
        assert "sessionId" not in server.requests[0].body

    def test_the_hundredth_item_does_not_post_on_the_callers_thread(self, client, server):
        server.expect(Reply(delay_s=0.5))
        q = _queue(client)
        started = time.monotonic()
        for i in range(100):
            q.add(WHO, None, {"key": "f", "variationId": i})
        assert time.monotonic() - started < 0.3
        q.flush()

    def test_the_timer_sends_without_a_flush(self, client, server):
        q = _queue(client, interval=0.05)
        q.add(WHO, None, {"key": "f", "variationId": 1})
        wait_until(lambda: len(server.requests) == 1)


class TestClose:
    def test_close_sends_what_is_queued(self, client, server):
        q = _queue(client)
        q.add(WHO, None, {"key": "f", "variationId": 1})
        q.close()
        assert len(server.requests) == 1

    def test_nothing_is_queued_after_close(self, client, server):
        q = _queue(client)
        q.close()
        q.add(WHO, None, {"key": "f", "variationId": 1})
        q.flush()
        assert server.requests == []

    def test_client_close_flushes_before_the_transport_closes(self, client, server):
        c = client()
        server.expect(
            Reply(
                body=json.dumps(
                    {
                        "choices": [
                            {"selectorName": "hero", "experienceId": 1, "variantId": 2, "body": "x"}
                        ]
                    }
                )
            )
        )
        choice = c.choose(ChooseContext(user_id="u-1"), names=["hero"])[0]
        assert choice.body == "x"
        c.close()
        assert server.requests[-1].path == "/v1/expose"


class TestFailure:
    def test_a_failed_send_never_raises_and_warns_once(self, client, server, logger):
        q = _queue(client)
        server.expect(Reply(status=500), Reply(status=500))
        q.add(WHO, "a", {"key": "f", "variationId": 1})
        q.add(WHO, "b", {"key": "f", "variationId": 1})
        q.flush()
        warnings = [m for m in logger.calls["warning"] if "exposures were not recorded" in m]
        assert len(warnings) == 1


def test_postfork_drops_the_parents_queue(client, server):
    q = _queue(client)
    q.add(WHO, None, {"key": "f", "variationId": 1})
    q.postfork()
    q.flush()
    assert server.requests == []
    q.add(WHO, None, {"key": "f", "variationId": 2})
    q.flush()
    assert len(server.requests) == 1


def test_concurrent_adds_lose_nothing(client, server):
    q = _queue(client)

    def work(n: int) -> None:
        for i in range(50):
            q.add({"userId": f"u{n}"}, None, {"key": "f", "variationId": i})

    threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    q.flush()
    assert sum(len(r.body["exposures"]) for r in server.requests) == 200


def test_a_batch_that_never_left_the_machine_is_kept_and_sent_by_the_next_flush(client, server):
    c = client()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
    probe.close()
    live = c._config
    dead = dataclasses.replace(live, host="127.0.0.1", port=dead_port)
    current = [dead]
    c._transport.set_config(dead)
    q = ExposureQueue(c._transport, lambda: current[0], interval=60.0)
    q.add(WHO, None, {"key": "f", "variationId": 1})

    q.flush()
    assert server.requests == []

    current[0] = live
    c._transport.set_config(live)
    q.flush()
    assert [r.body["exposures"] for r in server.requests] == [[{"key": "f", "variationId": 1}]]


def test_a_requeued_batch_merged_with_new_adds_is_sent_in_posts_of_at_most_100(client, server):
    q = _queue(client)
    for i in range(60):
        q.add(WHO, None, {"key": f"b{i}", "variationId": 1})
    q._requeue((dict(WHO), None, [{"key": f"a{i}", "variationId": 1} for i in range(60)]))

    q.flush()

    sizes = [len(r.body["exposures"]) for r in server.requests]
    assert max(sizes) <= 100
    assert sum(sizes) == 120


def test_a_batch_the_server_answered_with_an_error_is_dropped(client, server):
    server.expect(Reply(500, "{}"))
    q = _queue(client)
    q.add(WHO, None, {"key": "f", "variationId": 1})
    q.flush()
    q.flush()
    assert len(server.requests) == 1
