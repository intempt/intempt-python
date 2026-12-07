"""C-SDK-VISITOR-KEY: per-visitor limiter header on expose, choose, flag reads and feeds."""

from __future__ import annotations

import hashlib

from intempt import ChooseContext, FlagContext
from intempt._exposure import ExposureQueue
from tests.conftest import Reply

HEADER = "x-intempt-session"


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _queue(client) -> ExposureQueue:
    c = client()
    return ExposureQueue(c._transport, lambda: c._config, interval=60.0)


class TestExpose:
    def test_the_header_is_the_sha256_of_the_user_id(self, client, server):
        q = _queue(client)
        q.add({"userId": "u-1"}, "s", {"key": "f", "variationId": 1})
        q.flush()

        assert server.requests[0].headers[HEADER] == _sha("u-1")
        assert "u-1" not in server.requests[0].headers[HEADER]

    def test_a_profile_only_visitor_is_keyed_by_the_profile_id(self, client, server):
        q = _queue(client)
        q.add({"profileId": "p-1"}, "s", {"key": "f", "variationId": 1})
        q.flush()

        assert server.requests[0].headers[HEADER] == _sha("p-1")

    def test_the_user_id_wins_when_both_are_present(self, client, server):
        q = _queue(client)
        q.add({"userId": "u-1", "profileId": "p-1"}, "s", {"key": "f", "variationId": 1})
        q.flush()

        assert server.requests[0].headers[HEADER] == _sha("u-1")

    def test_n_visitors_are_n_requests_with_one_header_each(self, client, server):
        q = _queue(client)
        for who in ("a", "b", "c"):
            q.add({"userId": who}, "s", {"key": "f", "variationId": 1})
        q.flush()

        assert sorted(r.headers[HEADER] for r in server.requests) == sorted(
            _sha(w) for w in ("a", "b", "c")
        )

    def test_no_identity_sends_no_header(self, client, server):
        q = _queue(client)
        q.add({}, "s", {"key": "f", "variationId": 1})
        q.flush()

        assert HEADER not in server.requests[0].headers


class TestOtherRoutes:
    def test_choose_sends_the_visitor_key(self, client, server):
        server.expect(Reply(body='{"choices": []}'))
        client().choose(ChooseContext(user_id="u-1"), names=["hero"])

        assert server.requests[0].headers[HEADER] == _sha("u-1")

    def test_a_flag_read_sends_the_visitor_key(self, client, server):
        server.expect(Reply(body='{"flags": []}'))
        client().variation("beta", FlagContext(user_id="u-1"), "d")

        assert server.requests[0].headers[HEADER] == _sha("u-1")

    def test_recommend_sends_the_key_of_the_entity(self, client, server):
        server.expect(Reply(body='{"products": []}'))
        client().recommend(user_id="u1", feed_id="5", fields=["id"])

        assert server.requests[0].headers[HEADER] == _sha("u1")

    def test_track_sends_no_visitor_key(self, client, server):
        client().track("page_view", user_id="u-1")

        assert HEADER not in server.requests[0].headers
