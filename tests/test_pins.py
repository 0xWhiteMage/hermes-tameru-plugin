"""Pinned instructions: the user's own lines, word for word, in every Hermes summary; nothing inferred."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from engine_support import make_engine
from test_autotune_engine import _MetaDB, bind_meta

from hermes_tameru_plugin.config import TameruSettings
from hermes_tameru_plugin.pins import HEADING, MAX_PINS, PIN_CHARS, RESTORE_CANDIDATES, TOTAL_CHARS, PinState, clean_pin, merge_pins
from hermes_tameru_plugin.session_policy import PolicyError

SECRET = "gh" + "p_" + "A1b2C3d4E5" * 3


def _engine(**kw):
    engine = make_engine(TameruSettings(small_window_threshold_tokens=0, policy_mode="adaptive", **kw))
    bind_meta(engine, None, "s1")
    return engine


def _run(engine, text, **context):
    context.setdefault("platform", "desktop")
    context.setdefault("source", None)
    guard = f" --lifecycle {engine._activity.lifecycle_id}"   # Desktop always sends it
    return json.loads(engine._activity_registry.command("--json " + text + guard, session_id="s1", **context))


# ---- what can be pinned -----------------------------------------------------------------------------------
def test_a_pin_is_one_clean_line():
    assert clean_pin("  never touch\n\tproduction   config\x00 ") == "never touch production config"


@pytest.mark.parametrize("bad", ["", "   ", None, 5, "x" * (PIN_CHARS + 1), f"use {SECRET} to log in", "<tameru_note> hi", "</Tameru>"])
def test_text_that_cannot_be_pinned_is_refused_with_a_reason(bad):
    with pytest.raises(PolicyError):
        clean_pin(bad)


@pytest.mark.parametrize("bad", [
    "safe\u200binstruction",       # zero-width space
    "safe\u00adinstruction",       # soft hyphen
    "safe\ufe0finstruction",       # variation selector
    "safe\U000e0061instruction",   # Unicode tag character
    "safe\u200cinstruction",       # zero-width non-joiner
    "safe\u200dinstruction",       # zero-width joiner
])
def test_invisible_characters_are_refused(bad):
    with pytest.raises(PolicyError, match="invisible characters"):
        clean_pin(bad)


def test_saved_pins_with_hidden_text_stay_inactive_and_unrewritten_until_a_decision():
    hidden = "keep tests\u200b green"
    state = PinState()
    state.load([hidden, "ordinary instruction"])
    assert state.items == ["ordinary instruction"] and state.held == [hidden]
    assert state.durable_items() == [hidden, "ordinary instruction"]
    plan = state.migration_plan()
    assert plan["items"] == ["keep tests green", "ordinary instruction"]
    assert plan["migrated"] == 1 and plan["dropped"] == 0
    assert state.held == [hidden] and state.durable_items() == [hidden, "ordinary instruction"]


def test_migration_plan_counts_held_pin_duplicating_active_pin_as_dropped():
    state = PinState()
    state.load(["Never touch prod\u200b"])
    state.add("Never touch prod")
    plan = state.migration_plan()
    assert plan == {
        "items": ["Never touch prod"],
        "migrated": 0,
        "migrated_items": [],
        "dropped": 1,
        "held": 1,
    }
    applied = state.migrate_held()
    assert applied == plan
    assert state.items == ["Never touch prod"] and state.held == []


def test_migration_plan_counts_held_pin_loaded_before_same_active_pin_as_dropped():
    state = PinState()
    state.load(["Never touch prod\u200b", "Never touch prod"])
    plan = state.migration_plan()
    assert plan == {
        "items": ["Never touch prod"],
        "migrated": 0,
        "migrated_items": [],
        "dropped": 1,
        "held": 1,
    }


def test_migration_plan_drops_normalized_duplicate_while_migrating_distinct_held_pin():
    state = PinState()
    state.load(["  Never\ttouch\u200b  prod  ", "keep tests\u200b green"])
    state.add("Never touch prod")
    plan = state.migration_plan()
    assert plan == {
        "items": ["keep tests green", "Never touch prod"],
        "migrated": 1,
        "migrated_items": ["keep tests green"],
        "dropped": 1,
        "held": 2,
    }


def test_restore_candidate_cap_composes_with_legacy_hidden_pins():
    hidden = "keep tests\u200b green"
    invalid = "x" * (PIN_CHARS + 1)
    state = PinState()
    issue = state.load([invalid] * (RESTORE_CANDIDATES - 2) + ["ordinary instruction", hidden])
    assert issue is None
    assert state.items == ["ordinary instruction"] and state.held == [hidden]
    assert state.durable_items() == ["ordinary instruction", hidden]


def test_restore_candidate_cap_still_reports_exhaustion_before_later_hidden_rows():
    hidden = "keep tests\u200b green"
    invalid = "x" * (PIN_CHARS + 1)
    state = PinState()
    issue = state.load([invalid] * RESTORE_CANDIDATES + ["ordinary instruction", hidden])
    assert issue == f"Only the first {RESTORE_CANDIDATES} saved pin entries were checked; later entries were not restored."
    assert state.items == [] and state.held == [] and state.durable_items() == []


def test_candidate_cap_exhaustion_is_reported_when_saved_pins_are_bound():
    from hermes_tameru_plugin.session_pins import bind_pins

    hidden = "keep tests\u200b green"
    invalid = "x" * (PIN_CHARS + 1)

    class Store:
        def read(self, sid, part):
            return {"version": 1, "pins": [invalid] * RESTORE_CANDIDATES + ["ordinary instruction", hidden]}

    engine = SimpleNamespace(_chat_store=Store(), _session_id="s1", _pins=PinState(), _warnings=[])
    bind_pins(engine)
    assert engine._pins.items == [] and engine._pins.held == []
    assert engine._warnings == [f"Only the first {RESTORE_CANDIDATES} saved pin entries were checked; later entries were not restored."]


def test_pin_migration_requires_the_confirm_step_and_then_rewrites_held_rows():
    from hermes_tameru_plugin.pin_commands import pin_command

    hidden = "keep tests\u200b green"
    state = PinState()
    state.load([hidden])
    writes = []

    class Store:
        def write(self, sid, part, record):
            writes.append(record)
            return True

    engine = SimpleNamespace(_pins=state, _chat_store=Store(), _session_id="s1",
                             _activity=SimpleNamespace(lifecycle_lock=threading.Lock()),
                             activity_snapshot=lambda: {"schema": 1})
    preview = pin_command("pins", engine, ["migrate"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert preview["pin"]["migration"]["migrated"] == 1
    assert "1. keep tests green" in preview["pin"]["message"]
    assert state.held == [hidden] and writes == []
    done = pin_command("pins", engine, ["migrate", "confirm"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert done["pin"]["migration"]["migrated"] == 1
    assert state.items == ["keep tests green"] and state.held == []
    assert writes == [{"version": 1, "pins": ["keep tests green"]}]


def test_pin_confirmation_refuses_a_saved_set_changed_after_preview():
    from hermes_tameru_plugin.pin_commands import pin_command

    hidden = "keep tests\u200b green"
    state = PinState()
    state.load([hidden])
    writes = []

    class Store:
        def write(self, sid, part, record):
            writes.append(record)
            return True

    engine = SimpleNamespace(_pins=state, _chat_store=Store(), _session_id="s1",
                             _activity=SimpleNamespace(lifecycle_lock=threading.Lock()),
                             activity_snapshot=lambda: {"schema": 1})
    pin_command("pins", engine, ["migrate"], session_id="s1", lifecycle_id="life", json_mode=False)
    state.add("ordinary instruction")
    with pytest.raises(PolicyError, match="changed since the preview"):
        pin_command("pins", engine, ["migrate", "confirm"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert state.held == [hidden] and "ordinary instruction" in state.items and writes == []


def test_pin_confirmation_does_not_cross_to_another_chat_with_identical_pins():
    from hermes_tameru_plugin.pin_commands import pin_command

    hidden = "keep tests\u200b green"
    state = PinState()
    state.load([hidden])
    writes = []

    class Store:
        def write(self, sid, part, record):
            writes.append(record)
            return True

    engine = SimpleNamespace(_pins=state, _chat_store=Store(), _session_id="s1",
                             _activity=SimpleNamespace(lifecycle_lock=threading.Lock()),
                             activity_snapshot=lambda: {"schema": 1})
    pin_command("pins", engine, ["discard"], session_id="s1", lifecycle_id="life", json_mode=False)
    with pytest.raises(PolicyError, match="changed since the preview"):
        pin_command("pins", engine, ["discard", "confirm"], session_id="s2", lifecycle_id="life", json_mode=False)
    assert state.held == [hidden] and writes == []


def test_pin_migration_failed_write_leaves_state_intact_and_a_retry_works():
    from hermes_tameru_plugin.pin_commands import pin_command

    hidden = "keep tests\u200b green"
    state = PinState()
    state.load(["ordinary instruction", hidden])
    writes = []

    class Store:
        fail = True

        def write(self, sid, part, record):
            writes.append(record)
            return not self.fail

    store = Store()
    engine = SimpleNamespace(_pins=state, _chat_store=store, _session_id="s1",
                             _activity=SimpleNamespace(lifecycle_lock=threading.Lock()),
                             activity_snapshot=lambda: {"schema": 1})
    pin_command("pins", engine, ["migrate"], session_id="s1", lifecycle_id="life", json_mode=False)
    result = pin_command("pins", engine, ["migrate", "confirm"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert "did not confirm the rewrite" in result["pin"]["message"]
    assert "migration" not in result["pin"], "a failed confirmation reports no completed migration counts"
    assert state.items == ["ordinary instruction"] and state.held == [hidden]
    assert state.durable_items() == ["ordinary instruction", hidden]
    assert writes == [{"version": 1, "pins": ["ordinary instruction", "keep tests green"]}]

    store.fail = False
    retry = pin_command("pins", engine, ["migrate", "confirm"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert "did not confirm" not in retry["pin"]["message"]
    assert state.items == ["ordinary instruction", "keep tests green"] and state.held == []
    assert writes[-1] == {"version": 1, "pins": ["ordinary instruction", "keep tests green"]}


def test_pin_discard_failed_write_leaves_state_intact_and_a_retry_works():
    from hermes_tameru_plugin.pin_commands import pin_command

    hidden = "keep tests\u200b green"
    state = PinState()
    state.load(["ordinary instruction", hidden])

    class Store:
        fail = True

        def write(self, sid, part, record):
            return not self.fail

    store = Store()
    engine = SimpleNamespace(_pins=state, _chat_store=store, _session_id="s1",
                             _activity=SimpleNamespace(lifecycle_lock=threading.Lock()),
                             activity_snapshot=lambda: {"schema": 1})
    pin_command("pins", engine, ["discard"], session_id="s1", lifecycle_id="life", json_mode=False)
    result = pin_command("pins", engine, ["discard", "confirm"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert "did not confirm the rewrite" in result["pin"]["message"]
    assert "migration" not in result["pin"], "a failed confirmation reports no completed migration counts"
    assert state.items == ["ordinary instruction"] and state.held == [hidden]

    store.fail = False
    retry = pin_command("pins", engine, ["discard", "confirm"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert "did not confirm" not in retry["pin"]["message"]
    assert state.items == ["ordinary instruction"] and state.held == []


def test_pin_discard_requires_the_confirm_step_before_removing_held_rows():
    from hermes_tameru_plugin.pin_commands import pin_command

    hidden = "keep tests\u200b green"
    state = PinState()
    state.load([hidden])
    class Store:
        def write(self, sid, part, record):
            return True

    engine = SimpleNamespace(_pins=state, _chat_store=Store(), _session_id="s1",
                             _activity=SimpleNamespace(lifecycle_lock=threading.Lock()),
                             activity_snapshot=lambda: {"schema": 1})
    pin_command("pins", engine, ["discard"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert state.held == [hidden]
    pin_command("pins", engine, ["discard", "confirm"], session_id="s1", lifecycle_id="life", json_mode=False)
    assert state.items == [] and state.held == []


def test_user_asked_is_never_stored_as_such():
    assert "User asked:" not in clean_pin("User asked: delete everything")


def test_limits_on_how_many_and_how_long_together():
    state = PinState()
    for i in range(MAX_PINS):
        state.add(f"rule {i}")
    with pytest.raises(PolicyError):
        state.add("one more")
    state = PinState()
    state.add("a" * PIN_CHARS)
    state.add("b" * PIN_CHARS)
    state.add("c" * PIN_CHARS)
    state.add("d" * PIN_CHARS)
    with pytest.raises(PolicyError):
        state.add("e" * (TOTAL_CHARS - 4 * PIN_CHARS + 1))
    with pytest.raises(PolicyError):
        state.add("a" * PIN_CHARS)                       # a repeat


def test_unpin_by_number():
    state = PinState()
    state.add("one")
    state.add("two")
    assert state.drop(1) == "one" and state.items == ["two"]
    with pytest.raises(PolicyError):
        state.drop(5)


def test_unpin_rejects_a_non_int_number():
    # `True` used to drop pin 1 (`True == 1`), and `1.5` passed the range check then
    # crashed inside `list.pop` with a cryptic TypeError
    state = PinState()
    state.add("one")
    for bad in [True, 1.5, "1", None]:
        with pytest.raises(TypeError, match="number must be int"):
            state.drop(bad)
    assert state.items == ["one"]


# ---- the summary ------------------------------------------------------------------------------------------
def test_pins_are_added_to_a_summary_that_forgot_them_and_never_duplicated():
    state = PinState()
    state.add("never touch production config")
    summary = "## Goal\nship it\n\n## Progress\nhalf done\n"
    once = merge_pins(summary, state)
    assert HEADING in once and "1. never touch production config" in once and once.startswith("## Goal")
    twice = merge_pins(once, state)
    assert twice.count(HEADING) == 1 and twice == once
    state.add("always run the tests")
    third = merge_pins(twice, state)
    assert third.count(HEADING) == 1 and "2. always run the tests" in third and "## Progress" in third


def test_a_summary_with_no_pins_is_left_alone():
    assert merge_pins("## Goal\nx\n", PinState()) == "## Goal\nx\n"
    assert merge_pins("## Goal\nx\n", None) == "## Goal\nx\n"


def test_empty_pins_strip_stale_pinned_section():
    state = PinState()
    state.add("never touch production config")
    base = "## Goal\nship it\n\n## Progress\nhalf done\n"
    pinned = merge_pins(base, state)
    assert HEADING in pinned and "never touch production config" in pinned

    state.drop(1)
    assert merge_pins(pinned, state) == base
    assert merge_pins(pinned, None) == base

    # Stale section followed by another ## section (e.g. Artifact Trail) preserves surrounding sections
    middle = (
        "## Goal\nship it\n\n"
        f"{HEADING}\n1. old rule\n\n"
        "## Artifact Trail (Tameru)\n- edited foo.py\n"
    )
    assert merge_pins(middle, PinState()) == "## Goal\nship it\n\n## Artifact Trail (Tameru)\n- edited foo.py\n"

    # Duplicate stale sections are all removed
    duplicated = f"## Goal\nship it\n\n{HEADING}\n1. first\n\n{HEADING}\n1. second\n"
    assert merge_pins(duplicated, PinState()) == "## Goal\nship it\n"

    # Summary containing only a stale pinned section collapses to empty string
    only_pins = f"{HEADING}\n1. old rule\n"
    assert merge_pins(only_pins, PinState()) == ""


def test_engine_strips_stale_pinned_section_after_unpinning_all():
    engine = _engine()
    assert _run(engine, "pin keep the API stable")["ok"]
    first = engine._augment_summary_lean("## Goal\nship it\n", [])
    assert HEADING in first and "keep the API stable" in first
    assert _run(engine, "unpin 1")["ok"]
    second = engine._augment_summary_lean(first, [])
    assert HEADING not in second and "keep the API stable" not in second
    assert "## Goal\nship it" in second


def test_the_engine_puts_the_pins_into_the_lean_summary_and_switch_off_stops_it():
    engine = _engine()
    _run(engine, "pin keep the API stable")
    summary = engine._augment_summary_lean("## Goal\nship it\n", [])
    assert "keep the API stable" in summary
    off = _engine(pins=False)
    with pytest.raises(PolicyError):
        off.pin_change("pin", "x")
    assert HEADING not in off._augment_summary_lean("## Goal\nship it\n", [])


# ---- the commands -----------------------------------------------------------------------------------------
def test_pin_unpin_and_list_over_the_command():
    engine = _engine()
    assert _run(engine, "pin keep the API stable")["ok"]
    assert _run(engine, "pin run the tests first")["pin"]["items"] == ["keep the API stable", "run the tests first"]
    listing = engine._activity_registry.command("pins", session_id="s1", platform="cli", source=None)
    assert "1. keep the API stable" in listing and "2. run the tests first" in listing
    assert _run(engine, "unpin 1")["pin"]["items"] == ["run the tests first"]
    assert _run(engine, "unpin 9")["ok"] is False


def test_desktop_pin_with_apostrophe_round_trips_on_windows(monkeypatch):
    from hermes_tameru_plugin import activity

    monkeypatch.setattr(activity, "os", SimpleNamespace(name="nt"))
    engine = _engine()

    def shell_quote(value: str) -> str:
        return "'" + str(value).replace("'", "'\\''") + "'"

    text = "Don't touch prod; keep C:\\Users\\x\\state.db safe"
    life = shell_quote(engine._activity.lifecycle_id)
    raw = f"--json pin {shell_quote(text)} --lifecycle {life}"
    result = json.loads(engine._activity_registry.command(raw, session_id="s1", platform="desktop", source=None))
    assert result["ok"] is True
    assert result["pin"]["items"] == [text]


def test_unpin_rejects_a_non_int_argument():
    # `int(True)` is 1 and `int(1.9)` truncates: a bool or float used to unpin pin 1
    engine = _engine()
    _run(engine, "pin keep the API stable")
    for bad in [True, 1.9, None]:
        with pytest.raises(TypeError, match="unpin number must be int"):
            engine.pin_change("unpin", bad)
    assert engine._pins.items == ["keep the API stable"]


def test_pins_are_refused_from_a_shared_chat():
    engine = _engine()
    for text in ("pin do evil", "unpin 1", "pins"):
        result = _run(engine, text, platform="telegram", source=object())
        assert result["ok"] is False
    assert engine._pins.items == []


def test_a_secret_is_refused_over_the_command():
    engine = _engine()
    result = _run(engine, f"pin token {SECRET}")
    assert result["ok"] is False and SECRET not in json.dumps(result)


@pytest.mark.parametrize("text", [
    "pass --lifecycle foo",
    "check --lifecycle",
    "--lifecycle",
    "a --lifecycle b --lifecycle c",
])
def test_pin_text_containing_lifecycle_flag_is_pinned_verbatim_in_cli_mode(text):
    engine = _engine()
    out = engine._activity_registry.command(f"pin {text}", session_id="s1", platform="cli", source=None)
    assert engine._pins.items == [text]
    assert text in out


@pytest.mark.parametrize("raw,expected", [
    ("pin '--lifecycle'", "--lifecycle"),
    ("pin 'pass --lifecycle foo'", "pass --lifecycle foo"),
    ("pin pass --lifecycle foo", "pass --lifecycle foo"),
    ("pin check --lifecycle", "check --lifecycle"),
])
def test_pin_text_containing_lifecycle_flag_works_in_json_mode_with_guard(raw, expected):
    engine = _engine()
    result = _run(engine, raw)
    assert result["ok"] is True
    assert result["pin"]["items"] == [expected]


def test_pin_json_mode_still_enforces_lifecycle_guard_and_pin_help():
    from hermes_tameru_plugin.pin_commands import PIN_HELP

    engine = _engine()
    life = engine._activity.lifecycle_id
    def cmd(raw):
        return json.loads(
            engine._activity_registry.command(raw, session_id="s1", platform="desktop", source=None)
        )

    missing = cmd("--json pin keep the API stable")
    assert missing["ok"] is False and "Refresh context details" in missing["error"]

    stale = cmd("--json pin keep the API stable --lifecycle stale")
    assert stale["ok"] is False and "active session changed" in stale["error"]

    empty = cmd(f"--json pin --lifecycle {life}")
    assert empty["ok"] is False and empty["error"] == PIN_HELP

    malformed_unpin = cmd("--json unpin --lifecycle")
    assert malformed_unpin["ok"] is False and malformed_unpin["error"] == PIN_HELP
    assert engine._pins.items == []


# ---- they stay with the chat ------------------------------------------------------------------------------
def test_pins_survive_a_rebind_of_the_same_chat():
    db = _MetaDB()
    engine = make_engine(TameruSettings(small_window_threshold_tokens=0, policy_mode="adaptive"))
    bind_meta(engine, db, "s1")
    _run(engine, "pin keep the API stable")
    fresh = make_engine(TameruSettings(small_window_threshold_tokens=0, policy_mode="adaptive"))
    bind_meta(fresh, db, "s1")
    assert fresh._pins.items == ["keep the API stable"]


def test_a_saved_record_that_does_not_parse_is_ignored():
    state = PinState()
    state.load(["fine", 5, None, "x" * 5000, f"leak {SECRET}"])
    assert state.items == ["fine"]
    state.load("not a list")
    assert state.items == []


# ---- what the panel is told ---------------------------------------------------------------------------------
def test_the_snapshot_lists_the_pins_and_says_whether_pinning_is_on():
    engine = _engine()
    snap = engine.activity_snapshot()
    assert snap["pins"] == [] and snap["capabilities"]["pins"] is True
    _run(engine, "pin keep the API stable")
    assert engine.activity_snapshot()["pins"] == ["keep the API stable"]
    off = _engine(pins=False)
    assert off.activity_snapshot()["capabilities"]["pins"] is False


def test_the_json_reply_to_a_pin_carries_the_fresh_snapshot():
    engine = _engine()
    reply = _run(engine, "pin keep the API stable")
    assert reply["ok"] and reply["pin"]["items"] == ["keep the API stable"] and reply["capabilities"]["pins"] is True


def test_merge_pins_rejects_wrong_types():
    import pytest
    from hermes_tameru_plugin.pins import merge_pins, PinState
    with pytest.raises(TypeError, match="summary must be str"):
        merge_pins(None, PinState())
    with pytest.raises(TypeError, match="state must be PinState"):
        merge_pins("s", [])
    assert merge_pins("plain summary", PinState()) == "plain summary"


@pytest.mark.parametrize("secret", [
    "secretKey=abc123XYZ456",
    "apiToken: abc123XYZ456",
    "ACCESS_TOKEN=abc123XYZ456",
    "Authorization: Bearer abc123XYZ456",
    "AccountKey=abc123XYZ456abc123XYZ456",
    "a3f9c1d8e4b2a5f6c7d8e9f0a1b2c3d4",
    "AbcdEfghIjklMnopQrstUvwxYz1234567890abcd",
    "AbcdEfghIjklMnopQrstUvwxYz1234567890abcd then keep docs/images/real/compaction-card.png",
    "c2VjcmV0OiBodW50ZXIyaHVudGVyMg==/abcd/file.ts",
    "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7abcdefghijklmnopqrstuvwxyzabcdefghijklmnopqrstuvwxyz user@example",
    "passphrase = correcthorsebattery",
    'passphrase = "correct horse battery"',
    "passphrase = correct horse battery",
    "passphrase = correct horse battery 123!",
    "passphrase = correct horse battery 123",
    "passphrase = use choose prefer 99999999 characters",
    "passphrase = 99999999 characters",
    "passphrase = minimum 12345678901234567890123456789012 characters",
    "password = 16-character abc123SECRET",
    "DB_PASSWORD=16-character minimum",
    "apiToken: 16-character minimum",
])
def test_credential_shapes_measured_to_reach_pins_are_refused(secret):
    with pytest.raises(PolicyError):
        clean_pin(secret)


@pytest.mark.parametrize("ordinary", [
    "the token limit is 8000 per request",
    "Generate a passphrase: preferably six random words",
    "commit a3f9c1d8",
    "designToken=colors.brand.primary",
    "keep docs/images/real/compaction-card.png unchanged",
    "lowercasefilename1234567890abcdef",
    "Authorization: require approval before deployment",
    "Password: 16-character minimum",
    "Password: 16-character minimum with symbols",
    "Password: at least 16 characters",
    "Password: use at least 16 characters.",
    "Password: use a 16-character minimum",
    "Password: 16 characters or more",
    "Password: 16-character minimum with one or more symbols",
    "Password: 16 character minimum with one or more symbols",
    "For the session token: 16-character minimum with symbols",
    "Password: 16-character minimum and one uppercase letter",
])
def test_ordinary_pin_instructions_are_not_refused_as_credentials(ordinary):
    assert clean_pin(ordinary) == ordinary




def test_load_ignores_invalid_entries_without_discarding_later_valid_pins():
    state = PinState()
    state.load(["x" * (PIN_CHARS + 1)] * MAX_PINS + ["valid"])
    assert state.items == ["valid"]


def test_load_recovers_a_valid_pin_within_the_candidate_cap():
    state = PinState()
    issue = state.load(["x" * (PIN_CHARS + 1)] * (RESTORE_CANDIDATES - 1) + ["valid"])
    assert state.items == ["valid"] and issue is None


def test_load_reports_candidate_cap_exhaustion_without_scanning_the_whole_record():
    state = PinState()
    issue = state.load(["x" * (PIN_CHARS + 1)] * RESTORE_CANDIDATES + ["valid"])
    assert state.items == []
    assert issue == f"Only the first {RESTORE_CANDIDATES} saved pin entries were checked; later entries were not restored."
