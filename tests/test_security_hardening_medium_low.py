"""Adversarial and regression tests for Medium/Low security hardening (Tier R3)."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from engine_support import Chat, demote, make_engine, pytest_failure_with_passes
from test_autotune_engine import _MetaDB
from test_handoff import make_db

from hermes_tameru_plugin.activity import (
    GATED_VERBS,
    LOCAL_PLATFORMS,
    SURFACE_REFUSAL,
    SessionRegistry,
    is_interactive_surface,
)
from hermes_tameru_plugin.config import (
    MAX_PROTECT_PATTERN_CHARS,
    MAX_PROTECT_PATTERNS,
    TameruSettings,
    load_settings,
)
from hermes_tameru_plugin.handoff import export_handoff, render_handoff


def _live_engine(session_id: str = "s1"):
    engine = make_engine(TameruSettings(small_window_threshold_tokens=0, policy_mode="adaptive"))
    engine.bind_session_state(session_db=_MetaDB(), session_id=session_id)
    chat = Chat("why did the gateway time out?")
    idx = chat.tool("terminal", {"command": "pytest -q"}, pytest_failure_with_passes())
    changed, out = demote(engine, chat.finish(), idx)
    assert changed
    engine._observe_activity(out)
    return engine, engine.activity_snapshot()["items"][0]["ref"]


# ---- Finding #4: handoff --db / --out path confinement & 0o600 permissions -----------------------


@pytest.mark.parametrize("bad_path", [
    "/etc/passwd",
    "/etc/tameru-outside/state.db",
    "\\\\server\\share\\state.db",
    "//server/share/state.db",
    "bad\x00path",
    "/tmp/../../etc/passwd",
])
def test_handoff_refuses_unconfined_db_paths_in_unattached_chat(bad_path, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    out = json.loads(SessionRegistry().command(
        f"--json handoff old-session --db {bad_path} --out {tmp_path / 'out'}",
        session_id="new-session", platform="desktop", source=None,
    ))
    assert out["ok"] is False
    assert "--db" in out["error"]


@pytest.mark.parametrize("bad_out", [
    "/etc/tameru-handoff-out",
    "\\\\server\\share\\handoffs",
    "//server/share/handoffs",
    "bad\x00out",
    "/tmp/../../etc/tameru-handoff-out",
])
def test_handoff_refuses_unconfined_out_paths(bad_out, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    db = make_db(tmp_path / "state.db")
    engine, _ = _live_engine()
    engine._session_db = SimpleNamespace(db_path=db)
    out = json.loads(engine._activity_registry.command(
        f"--json handoff old-session --out {bad_out}",
        session_id="s1", platform="desktop", source=None,
    ))
    assert out["ok"] is False
    assert "--out" in out["error"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks and permissions")
def test_handoff_refuses_symlink_escaping_hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Point a symlink inside HERMES_HOME at /etc/hosts (outside HERMES_HOME and temp).
    link_db = home / "escape.db"
    link_db.symlink_to(Path("/etc/hosts"))
    out_db = json.loads(SessionRegistry().command(
        f"--json handoff old-session --db {link_db} --out {home / 'exports'}",
        session_id="new-session", platform="desktop", source=None,
    ))
    assert out_db["ok"] is False
    assert "--db" in out_db["error"]

    db = make_db(home / "state.db")
    link_out = home / "escape-out"
    link_out.symlink_to(Path("/etc"))
    out_dir = json.loads(SessionRegistry().command(
        f"--json handoff old-session --db {db} --out {link_out}",
        session_id="new-session", platform="desktop", source=None,
    ))
    assert out_dir["ok"] is False
    assert "--out" in out_dir["error"]


def test_handoff_allows_paths_under_hermes_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = make_db(home / "state.db")
    out = json.loads(SessionRegistry().command(
        f"--json handoff old-session --db {db} --out {home / 'handoffs'}",
        session_id="new-session", platform="desktop", source=None,
    ))
    assert out["ok"] is True
    assert Path(out["handoff_path"]).is_file()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_handoff_export_writes_files_with_0600_and_dir_with_0700(tmp_path):
    db = make_db(tmp_path / "state.db")
    old_umask = os.umask(0o022)
    try:
        result = export_handoff(db, "old-session", tmp_path / "exports", now=1_700_000_000)
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(result.handoff_path.parent.stat().st_mode) == 0o700
    for path in (result.handoff_path, result.digest_path, result.manifest_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path


# ---- Finding #5: handoff.md metadata redaction ---------------------------------------------------


def test_handoff_md_redacts_all_session_metadata_fields(tmp_path):
    db = make_db(tmp_path / "state.db")
    secrets = (
        "sk-cwdsecret1234567890",
        "sk-reposecret1234567890",
        "sk-branchsecret12345678",
        "sk-modelsecret123456789",
        "sk-endsecret12345678901",
        "sk-idsecret123456789012",
    )
    session_id = f"sess-API_KEY={secrets[5]}"
    conn = sqlite3.connect(db)
    for col in ("cwd", "git_repo_root", "git_branch"):
        try:
            conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass
    conn.execute(
        "UPDATE sessions SET id=?, model=?, end_reason=?, cwd=?, git_repo_root=?, git_branch=? WHERE id='old-session'",
        (
            session_id,
            f"claude-token={secrets[3]}",
            f"error password={secrets[4]}",
            f"/work/API_KEY={secrets[0]}/shop",
            f"/repos/token={secrets[1]}/shop",
            f"fix/secret={secrets[2]}",
        ),
    )
    conn.execute("UPDATE messages SET session_id=? WHERE session_id='old-session'", (session_id,))
    conn.commit()
    conn.close()

    result = export_handoff(db, session_id, tmp_path / "exports", now=1_700_000_000)
    handoff_text = result.handoff_path.read_text(encoding="utf-8")
    manifest_text = result.manifest_path.read_text(encoding="utf-8")
    for secret in secrets:
        assert secret not in handoff_text, f"{secret} leaked into handoff.md"
        assert secret not in manifest_text, f"{secret} leaked into manifest.json"


def test_render_handoff_preserves_benign_session_metadata():
    session = {
        "id": "sess-123",
        "title": "Fix checkout",
        "model": "claude-sonnet",
        "started_at": 1_700_000_000,
        "ended_at": 1_700_000_100,
        "end_reason": "completed",
        "input_tokens": 100,
        "output_tokens": 50,
        "cwd": "/work/shop",
        "git_repo_root": "/work/shop",
        "git_branch": "main",
    }
    text = render_handoff(session, [], [], 0, SimpleNamespace(tail_rows=20, tail_chars=1000, tail_excerpt_chars=500), "digest.txt")
    assert "- id: `sess-123`" in text
    assert "- cwd: `/work/shop`" in text
    assert "- repo: `/work/shop` branch `main`" in text


# ---- Finding #6: surface gate fail-closed & changes/ask gating -----------------------------------


@pytest.mark.parametrize("platform", ["somenewmessenger", "FutureChat", "  unknown-adapter  ", "bridge"])
def test_surface_gate_fails_closed_for_unrecognized_platforms(platform):
    assert is_interactive_surface(platform, None) is False
    assert is_interactive_surface(platform, object()) is False


@pytest.mark.parametrize("platform", sorted(LOCAL_PLATFORMS))
def test_surface_gate_allows_known_local_platforms(platform):
    assert is_interactive_surface(platform, None) is True
    assert is_interactive_surface(platform.upper(), object()) is True


@pytest.mark.parametrize("verb", ["changes", "ask"])
@pytest.mark.parametrize("platform,source", [
    ("telegram", object()),
    ("slack", None),
    ("somenewmessenger", None),
])
def test_changes_and_ask_are_refused_in_shared_or_unknown_chats(verb, platform, source):
    engine, ref = _live_engine()
    assert verb in GATED_VERBS
    before = getattr(engine._activity_registry, "refused_verbs", 0)
    arg = f"ask {ref}" if verb == "ask" else "changes"
    out = json.loads(engine._activity_registry.command(
        "--json " + arg, session_id="s1", platform=platform, source=source,
    ))
    assert out["ok"] is False
    assert out["error"] == SURFACE_REFUSAL
    assert "items" not in out and "text" not in out
    assert engine._activity_registry.refused_verbs == before + 1


def test_changes_and_ask_still_work_on_local_surfaces():
    engine, ref = _live_engine()
    for platform in ("cli", "desktop", "tui", "oneshot"):
        changes = json.loads(engine._activity_registry.command(
            "--json changes", session_id="s1", platform=platform, source=None,
        ))
        ask = json.loads(engine._activity_registry.command(
            f"--json ask {ref}", session_id="s1", platform=platform, source=None,
        ))
        assert changes["ok"] is True and changes["items"]
        assert ask["ok"] is True and ref in ask["text"]


# ---- Finding #7: protect_patterns ReDoS & length/count bounds ------------------------------------


@pytest.mark.parametrize("evil_pattern", [
    "(a+)+",
    "(a*)*",
    "(x|x)*",
    "(a|aa)+",
    "([a-z]+)*$",
    "(.+)+",
])
def test_protect_patterns_rejects_backtracking_regexes(evil_pattern):
    settings, warnings = load_settings(env={"TAMERU_HERMES_PROTECT_PATTERNS": evil_pattern})
    assert settings.protect_patterns == ()
    assert any("protect_patterns" in w.lower() and "unsafe backtracking" in w for w in warnings)


def test_protect_patterns_enforces_length_and_count_caps():
    too_long = "a" * (MAX_PROTECT_PATTERN_CHARS + 1)
    settings, warnings = load_settings(env={"TAMERU_HERMES_PROTECT_PATTERNS": too_long})
    assert settings.protect_patterns == ()
    assert any("protect_patterns" in w.lower() and "exceeds" in w for w in warnings)

    exact_max = "a" * MAX_PROTECT_PATTERN_CHARS
    settings_ok, warnings_ok = load_settings(env={"TAMERU_HERMES_PROTECT_PATTERNS": exact_max})
    assert settings_ok.protect_patterns == (exact_max,)
    assert warnings_ok == []

    too_many = ",".join(f"PAT_{i}" for i in range(MAX_PROTECT_PATTERNS + 1))
    settings_many, warnings_many = load_settings(env={"TAMERU_HERMES_PROTECT_PATTERNS": too_many})
    assert settings_many.protect_patterns == ()
    assert any("protect_patterns" in w.lower() and "at most" in w for w in warnings_many)

    exact_count = ",".join(f"PAT_{i}" for i in range(MAX_PROTECT_PATTERNS))
    settings_count_ok, warnings_count_ok = load_settings(env={"TAMERU_HERMES_PROTECT_PATTERNS": exact_count})
    assert len(settings_count_ok.protect_patterns) == MAX_PROTECT_PATTERNS
    assert warnings_count_ok == []


def test_protect_patterns_still_accepts_safe_regexes():
    settings, warnings = load_settings(env={"TAMERU_HERMES_PROTECT_PATTERNS": r"\bID-\d+\b,ORD-[0-9]+,ERROR|FATAL"})
    assert settings.protect_patterns == (r"\bID-\d+\b", r"ORD-[0-9]+", r"ERROR|FATAL")
    assert warnings == []
