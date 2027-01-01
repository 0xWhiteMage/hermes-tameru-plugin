"""Shared builders for the engine-level tests (``test_ladder`` and friends).

``make_engine`` builds a ``TameruContextEngine`` whose Hermes gates are open (``proactive_prune_tokens``
1, no minimum reclaim, a 4-row protected tail), ``Chat`` builds a session of tool rounds, and
``in_scope`` / ``demote`` drive seam A directly under a pass scope.
"""
from __future__ import annotations

import contextlib
import json
import random
import re
from typing import Any

from fixtures import hermes_payloads as hp

from hermes_tameru_plugin import engine as engine_module
from hermes_tameru_plugin.config import TameruSettings
from hermes_tameru_plugin.engine import TameruContextEngine
from hermes_tameru_plugin.hermes_compat import tool_calls_by_id, tool_calls_by_result_index

MIN_PRUNE_CHARS = 200
PROTECT_LAST_N = 4


def seam_calls(result: list[dict]) -> dict:
    """The pairing map in the shape the host's prune seam expects: index-keyed ``calls`` on
    current main, ``call_id_to_tool`` on older Hermes."""
    return tool_calls_by_result_index(result) or tool_calls_by_id(result)


def make_engine(settings: TameruSettings | None = None, **kwargs: Any) -> TameruContextEngine:
    """An engine with Hermes' prune gates open; ``kwargs`` go to ``ContextCompressor``.

    The stub's 64K window has a 32K-token compaction threshold, below the small-window reference
    (``small_window_threshold_tokens``): the default here keeps the retained budgets at their fixed sizes, so the
    ladder tests stay about the ladder. ``test_small_window_scaling`` covers the scaling.
    ``protect_first_n`` is 0: current Hermes restores the protected head verbatim after every prune, which
    would leave these small fixtures with nothing eligible; upstream's own suite covers that protection.
    """
    options: dict[str, Any] = {
        "quiet_mode": True, "config_context_length": 64_000, "proactive_prune_tokens": 1,
        "proactive_prune_min_reclaim_tokens": 0, "proactive_prune_min_result_chars": MIN_PRUNE_CHARS,
        "protect_last_n": PROTECT_LAST_N, "protect_first_n": 0,
    }
    engine = TameruContextEngine(
        settings=settings or TameruSettings(small_window_threshold_tokens=0, policy_mode="legacy"),
        **{**options, **kwargs})
    engine.attach_chat_state(FakeState())
    return engine


class Chat:
    """A conversation under construction: ``tool`` adds one assistant call and its result."""

    def __init__(self, task: str = "why did the payment gateway time out?") -> None:
        self.messages: list[dict] = [
            {"role": "system", "content": "You are an engineer."},
            {"role": "user", "content": task},
        ]
        self._calls = 0

    def tool(self, name: str, args: dict, content: Any, call_id: str | None = None) -> int:
        """Append a tool round; returns the index of the tool row."""
        self._calls += 1
        call_id = call_id or f"call_{self._calls:04d}"
        self.messages.append({
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }],
        })
        self.messages.append({"role": "tool", "tool_call_id": call_id, "content": content, "tool_name": name})
        return len(self.messages) - 1

    def user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def finish(self, text: str = "continue") -> list[dict]:
        """Add short filler rounds and a user turn, so every earlier row is outside the count tail.

        The fillers protect the newest ``protect_last_n`` rows only — token-tail
        fixtures need enough suffix bytes after the old result to keep it outside
        the token walk as well."""
        for i in range(PROTECT_LAST_N):
            self.tool("terminal", {"command": f"echo filler {i}"}, hp.terminal_result("ok"))
        self.user(text)
        return self.messages


@contextlib.contextmanager
def observe_prune_archives() -> Any:
    """Record the display paths Hermes' archive writer actually emits during a prune."""
    try:
        import tools.results as host_results
    except ImportError:
        yield []
        return
    original = host_results.archive_pruned_originals
    written: list[str] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        written.extend(host_results._archive_stub_path(path) for path in result[1])
        return result

    host_results.archive_pruned_originals = spy
    try:
        yield written
    finally:
        host_results.archive_pruned_originals = original


def assert_wrapped_before_archive_pointer(body: str, host_archives: list[str] | tuple[str, ...] = ()) -> None:
    """The untrusted-body invariant with current Hermes' trusted archive metadata accounted for.

    Hermes appends `` — full result: <path>`` after the wrapper when it archives a replacement row.
    The strict ``wrapped_intact`` invariant still applies to everything before that host-generated
    pointer; accepting the shape inside ``wrapped_intact`` itself would let forged instruction text
    ride in the path prefix. A suffix is credited only when the host archive writer emitted it.
    """
    from hermes_tameru_plugin.hermes_compat import ARCHIVE_POINTER_RE, wrapped_intact

    if wrapped_intact(body):
        return
    stem, sep, path = body.rpartition(" — full result: ")
    assert sep, "the kept body must be one intact untrusted block"
    pointer = ARCHIVE_POINTER_RE.fullmatch(sep + path)
    assert pointer is not None, "the kept body must be one intact untrusted block"
    assert pointer[1] in host_archives, "the archive pointer was not emitted by the host archive writer"
    assert wrapped_intact(stem.rstrip()), "the kept body before the archive pointer must stay wrapped"


def pytest_failure(seed: int = 1) -> str:
    """A ``terminal`` result of a failing pytest run (compresses to a low-risk extract)."""
    rng = random.Random(seed)
    output = hp.pytest_output(
        rng, failed=["tests/test_orders.py::test_reserve_stock_rollback"], n_passed=120,
    )
    return hp.terminal_result(output, exit_code=1)


def pytest_failure_with_passes(seed: int = 1) -> str:
    """A failing ``pytest -v`` run: 150 PASSED lines, then one failure block (reaches the extract rung).

    Since engine 1.4.0 a test run is reduced to its failure blocks *whole*, so ``pytest_failure`` (one
    block carrying a 60-line captured log, saving ~4%) is below ``min_savings`` and lands on the brief.
    The verbose passes are what the extract elides.
    """
    rng = random.Random(seed)
    passes = hp.pytest_verbose_output(rng, 150).split("\n")[:-2]      # without the "N passed" footer
    run = hp.pytest_output(
        rng, failed=["tests/test_orders.py::test_reserve_stock_rollback"], n_passed=120, extra_log_lines=8,
    )
    output = "\n".join(passes) + "\n" + run[run.index("=" * 35 + " FAILURES"):]
    return hp.terminal_result(output, exit_code=1)


def server_log(seed: int = 1) -> str:
    """A ``terminal`` result holding a 450-line application log with a burst of errors."""
    return hp.terminal_result(hp.server_log(random.Random(seed), n_lines=450)[0])


def source_file(seed: int = 1, *, patched: bool = False) -> str:
    """A ``read_file`` result of the orders service module."""
    return hp.read_file_result(hp.orders_service_source(random.Random(seed), patched=patched))


@contextlib.contextmanager
def in_scope(engine: TameruContextEngine, messages: list[dict] | None = None, **fields: Any):
    """Run the block under a pass scope of ``engine`` (what its public overrides set up)."""
    scope = engine._new_scope(messages, **fields)
    token = engine_module._SCOPE.set(scope)
    try:
        yield scope
        engine._publish_pass_state(scope)
    finally:
        engine._close_pass(scope)
        engine_module._SCOPE.reset(token)


def demote(
    engine: TameruContextEngine, messages: list[dict], idx: int, *, rest: tuple = (set(),),
    scope: dict | None = None,
) -> tuple[bool, list[dict]]:
    """Call seam A on a copy of ``messages``; ``(changed, result)``. ``rest=()`` is the pass-4 shape."""
    result = [dict(m) for m in messages]
    with in_scope(engine, messages, **(scope or {})) as pass_scope:
        changed = engine._demote_tool_result_at(
            result, idx, seam_calls(result), MIN_PRUNE_CHARS, *rest,
        )
    if changed:
        engine._activity.confirm(pass_scope.changes.values(), result)
    return changed, result


def prune_pass(engine: TameruContextEngine, messages: list[dict], **fields: Any) -> tuple[list[dict], int]:
    """Hermes' ``_prune_old_tool_results`` (passes 1 to 4) under a pass scope, bypassing the gates."""
    with in_scope(engine, messages, **fields) as pass_scope:
        out, count = engine._prune_old_tool_results(
            messages, protect_tail_count=PROTECT_LAST_N, min_prune_chars=MIN_PRUNE_CHARS,
        )
    if count:
        engine._activity.confirm(pass_scope.changes.values(), out)
    return out, count


def fake_summary_llm(monkeypatch) -> None:
    """Replace Hermes' summary LLM call (real Hermes only; the stub has none) with a fixed reply."""
    import agent.context_compressor as cc

    if not hasattr(cc, "call_llm"):
        return

    def reply(*args: Any, **kwargs: Any) -> dict:
        route = kwargs.get("route_info")
        if isinstance(route, dict):
            route.update({"provider": "fake", "model": "fake-summarizer"})
        text = "## Goal\nFind why the payment gateway timed out.\n## Progress\nRead the logs."
        return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}

    monkeypatch.setattr(cc, "call_llm", reply)


def use_archive_commit(monkeypatch, engine) -> None:
    """Make a prune persist through ``SessionDB.archive_and_compact``, the one commit path a test can count or fail.

    Current Hermes first tries an in-place rewrite of the pruned rows and falls back to ``archive_and_compact`` only
    when that returns None. Tests that count or reject ``archive_and_compact`` need the fallback path; older Hermes
    has no in-place rewrite, so there is nothing to switch off."""
    if hasattr(engine, "_rewrite_pruned_rows_in_place"):
        monkeypatch.setattr(engine, "_rewrite_pruned_rows_in_place", lambda *args, **kwargs: None)


class FakeState:
    """A stand-in for Hermes' ``ctx.state`` (``PluginState``): JSON values by key, atomic ``set``, the same key rules, ``None`` kept as null."""

    _KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

    def __init__(self):
        self.data: dict[str, Any] = {}
        self.writes = 0

    def _check(self, key):
        if not isinstance(key, str) or not self._KEY.fullmatch(key) or ".." in key:
            raise ValueError(f"bad plugin state key {key!r}")

    def get(self, key, default=None):
        self._check(key)
        return json.loads(json.dumps(self.data[key])) if key in self.data else default

    def set(self, key, value):
        self._check(key)
        self.data[key] = json.loads(json.dumps(value))
        self.writes += 1


# Keys ``persistence.conversation.messages.stamp_live`` writes onto live message dicts when a
# transcript write commits; they name where a row lives, not what it says.
_ROW_STATE_KEYS = frozenset({
    "_row_id", "_db_row_snapshot", "_canonical_row",
    "message_uid", "_tool_call_uids", "_tool_call_uid", "timestamp",
})


def without_row_state(messages):
    """Copies of live message dicts minus the durable row-state keys a commit stamps on them."""
    return [
        {key: value for key, value in row.items() if key not in _ROW_STATE_KEYS}
        if isinstance(row, dict) else row
        for row in messages
    ]
