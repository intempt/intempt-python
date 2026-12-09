"""Every call rides a short gateway path with ``Authorization: Source <token>`` (C-7.2b SL-P3).

No org/project in a path, no ``sourceId`` in a body, no ``/flags/*``, no handshake or stream.
"""

from __future__ import annotations

import json
from typing import Any

from intempt import ChooseContext, FlagContext
from tests.conftest import TOKEN, Reply

AUTH = f"Source {TOKEN}"


def _no_source_id(value: Any) -> bool:
    if isinstance(value, dict):
        return "sourceId" not in value and all(_no_source_id(v) for v in value.values())
    if isinstance(value, list):
        return all(_no_source_id(v) for v in value)
    return True


def _choose_reply() -> Reply:
    return Reply(body=json.dumps({"choices": [], "flags": {}}))


class TestTrack:
    def test_posts_to_v1_track(self, client, server):
        client().track("Viewed", user_id="u-1")
        request = server.requests[-1]
        assert request.path == "/v1/track"
        assert request.headers["authorization"] == AUTH
        assert set(request.body) == {"track"}
        assert request.body["track"][0]["name"] == "Viewed"

    def test_a_path_prefix_goes_before_v1(self, client, server):
        client(path="/gw").track("Viewed", user_id="u-1")
        assert server.requests[-1].path == "/gw/v1/track"

    def test_a_batch_posts_to_v1_track(self, client, server):
        client().track_batch([{"event": "A", "user_id": "u"}, {"event": "B", "user_id": "u"}])
        assert [r.path for r in server.requests] == ["/v1/track"]

    def test_a_401_is_reported_not_raised(self, client, server):
        failures = []
        c = client(on_delivery_failure=failures.append)
        server.expect(Reply(status=401, body="{}"))
        assert c.track("Viewed", user_id="u-1") is False
        assert failures[0].status == 401


class TestRecommend:
    def test_posts_to_the_feed_path(self, client, server):
        client().recommend(feed_id="home", fields=["name"], user_id="u-1")
        request = server.requests[-1]
        assert request.path == "/v1/feeds/home/data"
        assert request.headers["authorization"] == AUTH
        assert request.body == {"id": "u-1", "type": "user", "fields": ["name"]}

    def test_the_feed_id_is_url_encoded(self, client, server):
        client().recommend(feed_id="a/b c?", fields=["n"], user_id="u-1")
        assert server.requests[-1].path == "/v1/feeds/a%2Fb%20c%3F/data"


class TestConsent:
    def test_grant_posts_to_v1_consents_data(self, client, server):
        assert client().consent.grant(
            user_id="u-1", category="marketing", timestamp=1_700_000_000_000
        )
        request = server.requests[-1]
        assert request.path == "/v1/consents/data"
        assert request.headers["authorization"] == AUTH
        assert request.body["timestamp"] == 1_700_000_000
        assert request.body["action"] == "accept"

    def test_a_profile_id_needs_no_source_id(self, client, server):
        assert client().consent.revoke(profile_id="p-1")
        assert server.requests[-1].body["profileId"] == "p-1"


class TestChoose:
    def test_posts_to_v1_choose_with_exposure_false(self, client, server):
        server.expect(_choose_reply())
        client().choose(ChooseContext(user_id="u-1", session_id="s"), names=["hero"])
        request = server.requests[-1]
        assert request.path == "/v1/choose"
        assert request.headers["authorization"] == AUTH
        assert request.body == {
            "identification": {"userId": "u-1"},
            "names": ["hero"],
            "device": "all",
            "sessionId": "s",
            "exposure": False,
        }


def test_no_request_uses_an_old_route(client, server):
    c = client()
    server.expect(_choose_reply(), _choose_reply(), _choose_reply())
    c.track("E", user_id="u")
    c.recommend(feed_id="f", fields=["n"], user_id="u")
    c.consent.grant(user_id="u")
    c.choose(ChooseContext(user_id="u"), names=["x"])
    c.variation("flag", FlagContext(user_id="u"), False)
    c.all_flags(FlagContext(user_id="u"))
    c.close()

    for request in server.requests:
        assert request.path.startswith("/v1/")
        assert "/projects/" not in request.path
        assert "/flags/" not in request.path
        assert request.headers["authorization"] == AUTH
        assert _no_source_id(request.body)
    assert server.stream_requests == []
