"""The flags-only client (F33), after intempt-node's ``IntemptFlagsClient`` (src/flags.ts).

It builds the transport and the flag evaluator only: no event buffer, no exit hook, and importing it
loads none of the tracking modules.
"""

from __future__ import annotations

import atexit
import gc
import json
import os
import subprocess
import sys
import textwrap
import weakref
from pathlib import Path
from typing import Any

import pytest

import intempt
from intempt import IntemptConfigError, IntemptFlags
from tests.conftest import API_KEY, ORG, PROJECT, SOURCE, Reply

CTX = intempt.FlagContext(user_id="u-1")
TRACKING = ("intempt._buffer", "intempt._client", "intempt._delivery", "intempt._choose")


def _served(value: Any = True) -> Reply:
    return Reply(body=json.dumps({"key": "checkout_v2", "value": value, "reason": "targeted"}))


@pytest.fixture
def flags(server, logger):
    server.reset()
    made: list[IntemptFlags] = []

    def build(**overrides: Any) -> IntemptFlags:
        options: dict[str, Any] = {
            "org": ORG,
            "project": PROJECT,
            "api_key": API_KEY,
            "source_id": SOURCE,
            "host": server.host,
            "scheme": "http",
            "logger": logger,
        }
        options.update(overrides)
        instance = IntemptFlags(**options)
        made.append(instance)
        return instance

    yield build
    for instance in made:
        instance.close()


class TestImport:
    def test_importing_the_flags_client_loads_no_tracking_module(self, server):
        # A fresh interpreter, because sys.modules is process-wide; PYTHONPATH names the tree this
        # run imported, so a mutation or 3.10 run checks its own source and not another checkout.
        script = textwrap.dedent(
            f"""
            import sys
            tracking = {TRACKING!r}
            import intempt
            assert not [m for m in tracking if m in sys.modules], sorted(sys.modules)
            from intempt import IntemptFlags, FlagContext
            assert not [m for m in tracking if m in sys.modules], sorted(sys.modules)
            with IntemptFlags(org="acme", project="web", api_key={API_KEY!r},
                              host={server.host!r}, scheme="http") as f:
                f.variation("checkout_v2", FlagContext(user_id="u-1"), False)
            loaded = [m for m in tracking if m in sys.modules]
            assert not loaded, loaded
            """
        )
        env = {**os.environ, "PYTHONPATH": str(Path(intempt.__file__).resolve().parent.parent)}
        server.reset()
        server.expect(_served())
        done = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30
        )
        assert done.returncode == 0, done.stderr

    def test_a_lazy_name_loads_its_module_on_first_use(self):
        # In-process every lazy name was resolved when conftest imported Intempt, so __getattr__
        # never runs again here; only a fresh interpreter exercises it.
        script = textwrap.dedent(
            """
            import importlib, sys
            import intempt
            for name, module in intempt._LAZY.items():
                assert name not in vars(intempt), name
                value = getattr(intempt, name)
                assert value is getattr(importlib.import_module("intempt" + module), name), name
                assert vars(intempt)[name] is value, name
            """
        )
        env = {**os.environ, "PYTHONPATH": str(Path(intempt.__file__).resolve().parent.parent)}
        done = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30
        )
        assert done.returncode == 0, done.stderr

    def test_every_exported_name_resolves(self):
        for name in intempt.__all__:
            assert getattr(intempt, name) is not None

    def test_a_lazy_name_resolves_to_the_same_object_each_time(self):
        from intempt._client import Intempt

        assert intempt.Intempt is Intempt
        assert intempt.Intempt is intempt.Intempt

    def test_an_unknown_name_raises_attribute_error(self):
        with pytest.raises(AttributeError, match="no_such_name"):
            intempt.no_such_name  # noqa: B018

    def test_dir_lists_the_lazy_names(self):
        assert {"Intempt", "Buffer", "IntemptFlags"} <= set(dir(intempt))


class TestSurface:
    def test_the_public_surface_is_the_node_flags_client(self):
        # mutmut adds its trampolines as class attributes named "xǁClassǁmethod__mutmut_N"; they are
        # not part of the surface, and without this the mutation run's clean pass fails here.
        public = {n for n in dir(IntemptFlags) if not n.startswith("_") and "ǁ" not in n}
        assert public == {
            "variation",
            "variation_detail",
            "bool_variation",
            "string_variation",
            "number_variation",
            "json_variation",
            "all_flags",
            "close",
            "postfork",
        }

    def test_reads_a_flag_from_the_flag_route(self, flags, server):
        server.expect(_served("B"))
        assert flags().variation("checkout_v2", CTX, "A") == "B"
        assert server.requests[0].path.endswith("/flags/evaluate")
        assert server.requests[0].headers["authorization"].startswith("Basic ")

    def test_typed_reads_and_detail(self, flags, server):
        server.expect(_served(True), _served("s"), _served(2.5), _served([1]), _served("B"))
        f = flags()
        assert f.bool_variation("checkout_v2", CTX, False) is True
        assert f.string_variation("checkout_v2", CTX, "x") == "s"
        assert f.number_variation("checkout_v2", CTX, 0.0) == 2.5
        assert f.json_variation("checkout_v2", CTX, None) == [1]
        detail = f.variation_detail("checkout_v2", CTX, "A")
        assert (detail.value, detail.reason) == ("B", "targeted")

    def test_disable_exposure_reads_the_all_route(self, flags, server):
        server.expect(Reply(body=json.dumps({"flags": [{"key": "checkout_v2", "value": "B"}]})))
        assert flags().variation("checkout_v2", CTX, "A", disable_exposure=True) == "B"
        assert server.requests[0].path.endswith("/flags/all")

    def test_all_flags_returns_a_flag_map(self, flags, server):
        server.expect(Reply(body=json.dumps({"flags": [{"key": "checkout_v2", "value": "B"}]})))
        result = flags().all_flags(CTX)
        assert isinstance(result, intempt.FlagMap)
        assert list(result) == ["checkout_v2"]


class TestConfig:
    def test_credentials_are_checked_as_for_intempt(self):
        with pytest.raises(IntemptConfigError, match="api_key"):
            IntemptFlags(org=ORG, project=PROJECT)

    @pytest.mark.parametrize(
        "option",
        ["batch", "max_request_events", "max_concurrent_requests", "on_delivery_failure"],
    )
    def test_a_tracking_only_option_is_refused(self, option):
        # A valid value, so the refusal is what raises and not the option's own validation.
        valid = {
            "batch": None,
            "max_request_events": 5,
            "max_concurrent_requests": 3,
            "on_delivery_failure": None,
        }
        with pytest.raises(IntemptConfigError, match=f"does not send events; remove: {option}$"):
            IntemptFlags(org=ORG, project=PROJECT, api_key=API_KEY, **{option: valid[option]})

    def test_the_refusal_names_every_tracking_option_passed(self):
        with pytest.raises(IntemptConfigError) as raised:
            IntemptFlags(
                org=ORG, project=PROJECT, api_key=API_KEY, batch=None, max_request_events=5
            )
        assert str(raised.value) == (
            "IntemptFlags does not send events; remove: batch, max_request_events"
        )

    def test_the_refusal_lists_options_in_node_order(self):
        with pytest.raises(IntemptConfigError) as raised:
            IntemptFlags(
                org=ORG,
                project=PROJECT,
                api_key=API_KEY,
                on_delivery_failure=None,
                max_concurrent_requests=3,
            )
        assert str(raised.value) == (
            "IntemptFlags does not send events; "
            "remove: max_concurrent_requests, on_delivery_failure"
        )


class TestLifecycle:
    def test_construction_sends_nothing_and_registers_no_exit_hook(
        self, flags, server, monkeypatch
    ):
        registered: list[Any] = []
        monkeypatch.setattr(atexit, "register", registered.append)
        flags()
        assert registered == []
        assert server.requests == []
        assert server.stream_requests == []

    def test_calls_after_close_raise(self, flags):
        f = flags()
        f.close()
        with pytest.raises(IntemptConfigError, match="flags client is closed"):
            f.variation("checkout_v2", CTX, False)
        with pytest.raises(IntemptConfigError, match="flags client is closed"):
            f.all_flags(CTX)

    def test_close_is_idempotent_and_returns_none(self, flags):
        f = flags()
        assert f.close() is None
        assert f.close() is None

    def test_close_releases_the_flag_state_and_transport(self, flags, monkeypatch):
        f = flags()
        calls: list[str] = []
        monkeypatch.setattr(f._flags, "close", lambda: calls.append("flags"))
        monkeypatch.setattr(f._transport, "close", lambda: calls.append("transport"))
        f.close()
        f.close()
        assert calls == ["flags", "transport"]

    def test_the_context_manager_closes(self, flags):
        with flags() as f:
            assert isinstance(f, IntemptFlags)
        with pytest.raises(IntemptConfigError):
            f.variation("checkout_v2", CTX, False)


class TestFork:
    def test_a_fork_hook_is_registered_and_does_not_keep_the_client_alive(self, monkeypatch):
        hooks: list[Any] = []
        monkeypatch.setattr(
            os, "register_at_fork", lambda **kw: hooks.append(kw["after_in_child"]), raising=False
        )
        f = IntemptFlags(org=ORG, project=PROJECT, api_key=API_KEY)
        calls: list[Any] = []
        # Patched on the class: monkeypatch keeps what it patches alive, and the instance must die.
        monkeypatch.setattr(IntemptFlags, "postfork", lambda self: calls.append(self))
        assert len(hooks) == 1
        hooks[0]()
        assert calls == [f]
        calls.clear()

        ref = weakref.ref(f)
        f.close()
        del f
        gc.collect()
        assert ref() is None
        hooks[0]()
        assert calls == []

    def test_postfork_starts_the_flag_state_and_pool_over(self, flags, server):
        server.expect(_served(), _served())
        f = flags()
        f.variation("checkout_v2", CTX, False)
        f.postfork()
        f.variation("checkout_v2", CTX, False)
        assert server.requests[0].socket_id != server.requests[1].socket_id

    @pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
    def test_a_forked_child_reads_on_its_own_connection(self, flags, server):
        server.expect(_served("B"), _served("child"))
        f = flags()
        assert f.variation("checkout_v2", CTX, "A") == "B"

        pid = os.fork()
        if pid == 0:  # pragma: no cover - runs in the child, which coverage does not follow
            ok = f.variation("checkout_v2", CTX, "A") == "child"
            os._exit(0 if ok else 1)
        _, status = os.waitpid(pid, 0)

        assert os.waitstatus_to_exitcode(status) == 0
        assert server.requests[0].socket_id != server.requests[1].socket_id
