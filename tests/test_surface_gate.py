"""Verbs that show raw output or change behaviour run only on Desktop, CLI and TUI, never in a shared chat."""
from __future__ import annotations

import json

import pytest
from engine_support import Chat, demote, make_engine, pytest_failure_with_passes
from test_autotune_engine import _MetaDB

from hermes_tameru_plugin.activity import (
    GATED_VERBS, SURFACE_REFUSAL, is_interactive_surface,
)
from hermes_tameru_plugin.config import TameruSettings


def _engine_and_ref():
    engine = make_engine(TameruSettings(small_window_threshold_tokens=0, policy_mode="adaptive"))
    engine.bind_session_state(session_db=_MetaDB(), session_id="s1")
    chat = Chat("why did the gateway time out?")
    idx = chat.tool("terminal", {"command": "pytest -q"}, pytest_failure_with_passes())
    changed, out = demote(engine, chat.finish(), idx)
    assert changed
    engine._observe_activity(out)
    return engine, engine.activity_snapshot()["items"][0]["ref"]


def _run(engine, text, **context):
    return json.loads(engine._activity_registry.command("--json " + text, session_id="s1", **context))


@pytest.mark.parametrize("platform,source,expected", [
    ("cli", None, True), ("tui", None, True), ("desktop", None, True), ("acp", None, True), ("CLI", None, True),
    ("webui", None, True), ("oneshot", None, True),              # local clients label their sessions in varied ways
    ("telegram", object(), False), ("discord", None, False), ("slack", object(), False),
    ("", None, True), (None, None, True),                       # a bare call (tests, older hosts) with no gateway source
    ("", object(), False), (None, object(), False),             # a gateway source with no client name: fail closed
    ("local", object(), True),                                  # Desktop: the gateway path, platform LOCAL (seen live)
    ("tui", object(), True),
    ("somenewmessenger", object(), False), ("somenewmessenger", None, False),
])
def test_which_callers_count_as_interactive(platform, source, expected):
    assert is_interactive_surface(platform, source) is expected


@pytest.mark.parametrize("verb", sorted(GATED_VERBS))
def test_a_messaging_platform_cannot_run_a_gated_verb(verb):
    engine, ref = _engine_and_ref()
    arg = f"{verb} {ref}" if verb in ("view", "show", "ask") else verb
    out = _run(engine, arg, platform="telegram", source=object())
    assert out["ok"] is False and out["error"] == SURFACE_REFUSAL
    assert "content" not in out


def test_a_messaging_platform_can_still_read_the_summary_only():
    engine, ref = _engine_and_ref()
    assert _run(engine, "", platform="telegram", source=object())["ok"] is True
    assert _run(engine, "changes", platform="telegram", source=object())["ok"] is False
    assert _run(engine, f"ask {ref}", platform="telegram", source=object())["ok"] is False


@pytest.mark.parametrize("arg", ["", "status"])
def test_messaging_json_activity_strips_gated_details(arg):
    engine, ref = _engine_and_ref()
    pin_secret = "never deploy on friday"
    life = engine._activity.lifecycle_id
    pinned = _run(engine, f'pin "{pin_secret}" --lifecycle {life}', platform="desktop", source=None)
    assert pinned["ok"] is True

    raw = engine._activity_registry.command("--json " + arg, session_id="s1", platform="telegram", source=object())
    out = json.loads(raw)
    assert out["ok"] is True
    assert out["kind"] == "activity"
    assert isinstance(out.get("progress"), dict)
    for gated_key in ("items", "pins", "policy", "edits", "capabilities", "lifecycle_id", "session_id"):
        assert gated_key not in out
    for event in out["progress"].get("timeline", []):
        assert "tools" not in event
        assert "refs" not in event
    assert ref not in raw
    assert pin_secret not in raw

    plain = engine._activity_registry.command(arg, session_id="s1", platform="telegram", source=object())
    assert "Tameru" in plain
    assert ref not in plain
    assert pin_secret not in plain

    desktop = _run(engine, "", platform="desktop", source=None)
    assert desktop["ok"] is True
    assert desktop["items"] and desktop["items"][0]["ref"] == ref
    assert desktop["pins"] == [pin_secret]
    assert desktop["lifecycle_id"]


def test_desktop_cli_and_tui_can_view_an_original():
    engine, ref = _engine_and_ref()
    for platform in ("desktop", "cli", "tui"):
        out = _run(engine, f"view {ref}", platform=platform, source=None)
        assert out["ok"] is True and out["content"]


def test_refused_verbs_are_counted_without_content():
    engine, ref = _engine_and_ref()
    registry = engine._activity_registry
    before = getattr(registry, "refused_verbs", 0)
    _run(engine, f"view {ref}", platform="telegram", source=object())
    assert registry.refused_verbs == before + 1


@pytest.mark.parametrize("raw_args", [
    "--json view deadbeef",
    "--json handoff --db /tmp/state.db",
    "--json bogus_subcommand",
])
@pytest.mark.parametrize("platform", ["slack", "telegram", "discord", "unknown-messenger"])
def test_non_interactive_json_errors_omit_session_and_lifecycle_ids(raw_args, platform):
    """Error JSON responses on non-interactive surfaces must not leak internal session_id or lifecycle_id."""
    engine, _ref = _engine_and_ref()
    out = json.loads(engine._activity_registry.command(
        raw_args, session_id="s1", platform=platform, source=object(),
    ))
    assert out["ok"] is False
    assert "session_id" not in out
    assert "lifecycle_id" not in out

    # Also when no live engine is registered for the session.
    from hermes_tameru_plugin.activity import SessionRegistry
    empty_registry = SessionRegistry()
    out_empty = json.loads(empty_registry.command(
        raw_args, session_id="private-session-42", platform=platform, source=object(),
    ))
    assert out_empty["ok"] is False
    assert "session_id" not in out_empty
    assert "lifecycle_id" not in out_empty

