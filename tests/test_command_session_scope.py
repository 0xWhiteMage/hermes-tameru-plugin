"""``/tameru`` acts only on the chat the host named, never on whichever chat last published its id process-wide."""
from __future__ import annotations

import contextvars
import json
import sys
import threading
import types

import pytest
from engine_support import Chat, demote, make_engine, pytest_failure_with_passes
from test_autotune_engine import _MetaDB

from hermes_tameru_plugin.activity import SessionRegistry
from hermes_tameru_plugin.config import TameruSettings

OTHER = "other-chat"
SECRET_PIN = "never touch the billing table"
NO_CHAT = "No live Tameru context is available for this chat."


def _bound(session_id, registry=None):
    engine = make_engine(TameruSettings(small_window_threshold_tokens=0, policy_mode="adaptive"))
    engine._activity_registry = registry or SessionRegistry()
    engine.bind_session_state(session_db=_MetaDB(), session_id=session_id)
    chat = Chat("why did the gateway time out?")
    idx = chat.tool("terminal", {"command": "pytest -q"}, pytest_failure_with_passes())
    changed, out = demote(engine, chat.finish(), idx)
    assert changed
    engine._observe_activity(out)
    engine.pin_change("pin", SECRET_PIN)
    return engine, engine.activity_snapshot()["items"][0]["ref"]


@pytest.fixture
def other(monkeypatch):
    """A live chat whose id is the ambient one."""
    engine, ref = _bound(OTHER)
    monkeypatch.setattr(SessionRegistry, "_env_session_id", staticmethod(lambda: OTHER))
    return engine, ref


def _state(engine):
    return (list(engine._pins.items), engine._policy.paused, engine._policy.tuner.bias, dict(engine._edits.entries))


HOST_CALLS = [
    {"session_id": "", "session_key": "", "platform": "tui", "source": None},       # Hermes found no such session
    {"session_id": "closed-chat", "session_key": "closed-chat", "platform": "cli", "source": None},
    {"session_id": "closed-chat", "session_key": "route", "platform": "local", "source": object()},
    {"session_id": "", "session_key": "agent:main:route", "platform": "desktop", "source": None},
    {"session_id": ""}, {"session_key": ""}, {"session_id": "closed-chat"}, {"platform": "tui"},
]


@pytest.mark.parametrize("context", HOST_CALLS)
@pytest.mark.parametrize("command", ["", "changes", "stats", "pins", "policy", "view {ref}", "ask {ref}"])
def test_a_read_never_answers_for_another_chat(other, context, command):
    engine, ref = other
    raw = engine._activity_registry.command("--json " + command.format(ref=ref), **context)
    out = json.loads(raw)
    assert out["ok"] is False and out["error"].startswith(NO_CHAT)
    assert OTHER not in raw and SECRET_PIN not in raw and engine._activity.lifecycle_id not in raw


@pytest.mark.parametrize("context", HOST_CALLS)
@pytest.mark.parametrize("command", ["pause", "bias save", "pin injected rule", "unpin 1", "keep {ref}", "restore {ref}",
                                     "reset confirm", "policy preference=save_space"])
def test_a_change_never_reaches_another_chat(other, context, command):
    engine, ref = other
    before = _state(engine)
    out = engine._activity_registry.command(command.format(ref=ref), **context)
    assert out.startswith(NO_CHAT)
    assert _state(engine) == before


def test_a_valid_lifecycle_id_does_not_carry_a_change_across_chats(other):
    engine, _ = other
    before = _state(engine)
    out = json.loads(engine._activity_registry.command(
        f"--json pause --lifecycle {engine._activity.lifecycle_id}", session_id="", session_key="", platform="tui"))
    assert out["ok"] is False and _state(engine) == before


def test_a_handoff_without_a_chat_does_not_export_the_ambient_one(other, hermes_home):
    engine, _ = other
    out = json.loads(engine._activity_registry.command(
        f"--json handoff --db {(hermes_home / 'state.db').as_posix()}", session_id="", session_key="", platform="tui"))
    assert out["ok"] is False and "No session id is available" in out["error"]


def test_the_named_chat_wins_over_the_ambient_one(other):
    engine, _ = other
    mine, _ = _bound("my-chat", engine._activity_registry)
    out = json.loads(engine._activity_registry.command("--json", session_id="my-chat", session_key="my-chat", platform="tui"))
    assert out["ok"] is True and out["session_id"] == "my-chat"
    assert out["lifecycle_id"] == mine._activity.lifecycle_id


def test_a_session_key_alone_still_finds_its_chat(other):
    engine, _ = other
    mine, _ = _bound("my-chat", engine._activity_registry)
    out = json.loads(engine._activity_registry.command("--json", session_id="", session_key="my-chat", platform="tui"))
    assert out["ok"] is True and out["lifecycle_id"] == mine._activity.lifecycle_id


def test_a_host_that_names_no_chat_at_all_still_uses_the_ambient_id(other):
    engine, _ = other
    out = json.loads(engine._activity_registry.command("--json"))
    assert out["ok"] is True and out["session_id"] == OTHER


def test_the_ambient_id_is_read_from_hermes(monkeypatch):
    module = types.ModuleType("gateway.session_context")
    module.get_session_env = lambda name, default="": OTHER if name == "HERMES_SESSION_ID" else default
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.session_context", module)
    engine, _ = _bound(OTHER)
    assert json.loads(engine._activity_registry.command("--json"))["ok"] is True
    assert json.loads(engine._activity_registry.command("--json", session_id="", session_key=""))["ok"] is False


@pytest.mark.real_hermes
def test_hermes_own_dispatch_of_an_unknown_session_does_not_reach_a_live_chat(monkeypatch):
    from gateway.session_context import set_current_session_id
    from tui_gateway.server import _run_plugin_command

    engine, ref = _bound(OTHER)
    registry = engine._activity_registry
    monkeypatch.setenv("HERMES_SESSION_ID", "")                                      # restored after the test
    contextvars.copy_context().run(set_current_session_id, OTHER)                    # what starting an agent does
    seen = []

    def dispatch():
        for command in ("--json", f"--json view {ref}"):
            seen.append(json.loads(contextvars.Context().run(_run_plugin_command, registry.command, command, None, "gone")))

    worker = threading.Thread(target=dispatch)
    worker.start()
    worker.join()
    assert len(seen) == 2 and all(out["ok"] is False and out["error"].startswith(NO_CHAT) for out in seen)
