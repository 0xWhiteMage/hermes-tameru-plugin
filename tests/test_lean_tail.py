"""Seam B: Hermes' lean-tail stubs of old tail rows keep a Tameru ``ref`` the agent can expand."""
from __future__ import annotations

import json

import pytest
from agent.context_compressor import _is_summary_stub
from engine_support import Chat, demote, make_engine, pytest_failure, server_log, source_file
from fixtures import hermes_payloads as hp

from hermes_tameru_plugin.config import TameruSettings
from hermes_tameru_plugin.hermes_compat import ARCHIVE_POINTER_RE, LEAN_STUB_RE
from hermes_tameru_plugin.recovery import expand
from hermes_tameru_plugin.render import (
    RenderStats, build_header, classify_render, for_summary, header_parent, parse_header,
)

ROUNDS = 9   # Hermes keeps the newest few rounds whole; the older ones are demoted


def _tail(first_content=None, name="terminal", args=None) -> tuple[list[dict], int]:
    """``ROUNDS`` rounds of big results; round 0 holds ``first_content`` (default: a pytest failure)."""
    chat = Chat("why did the payment gateway time out?")
    first = chat.tool(name, args or {"command": "pytest -q"}, first_content or pytest_failure(0))
    for i in range(1, ROUNDS):
        chat.tool("terminal", {"command": f"tail -n {100 + i} app.log"}, server_log(i))
    return chat.messages, first


def _lean(engine):
    engine.tail_mode = "lean"
    return engine


def test_hermes_alone_leaves_a_recovery_stub_without_a_ref():
    """The premise: stock Hermes stubs the oldest tail row, and the stub names no ref."""
    messages, first = _tail()
    from agent.context_compressor import ContextCompressor
    stock = ContextCompressor.__new__(ContextCompressor)
    stock.quiet_mode, stock._session_id = True, "s1"
    out = ContextCompressor._demote_stale_tail_tools(stock, messages, 2)
    assert LEAN_STUB_RE.match(out[first]["content"]) and "ref=" not in out[first]["content"]


def test_a_raw_row_becomes_a_header_with_a_ref_that_expands():
    engine = _lean(make_engine())
    messages, first = _tail()
    out = engine._demote_stale_tail_tools(messages, 2)
    row = out[first]["content"]
    header = parse_header(row)
    assert header and header["rung"] == "header" and "\n" not in row
    assert len(row) <= 380 and _is_summary_stub(row) and not LEAN_STUB_RE.match(row)
    assert messages[first]["content"] != row                  # the input list is untouched
    body = json.loads(expand(engine._store, {"ref": header["ref"]}))
    assert "test_reserve_stock_rollback" in body["content"]


def test_the_header_keeps_hermes_archive_pointer(monkeypatch):
    """Newer Hermes names the saved original after its stub: the header keeps that pointer beside its ref."""
    from agent.context_compressor import ContextCompressor

    stock, pointers = ContextCompressor._demote_stale_tail_tools, {}

    def with_pointer(self, messages, tail_start):   # Hermes at the pin adds none: add one the way newer Hermes does
        out = stock(self, messages, tail_start)
        for i, row in enumerate(out):
            stub = row.get("content")
            if row is not messages[i] and isinstance(stub, str) and LEAN_STUB_RE.match(stub):
                if not ARCHIVE_POINTER_RE.search(stub):
                    out[i] = row = {**row, "content": f"{stub} — full result: ~/.hermes/cache/pruned/s1-call_{i}.txt"}
                pointers[i] = ARCHIVE_POINTER_RE.search(row["content"])[1]
        return out

    monkeypatch.setattr(ContextCompressor, "_demote_stale_tail_tools", with_pointer)
    engine = _lean(make_engine())
    messages, first = _tail()
    row = engine._demote_stale_tail_tools(messages, 2)[first]["content"]
    header = parse_header(row)
    assert header and header["rung"] == "header" and "\n" not in row
    assert len(row) <= 380 and _is_summary_stub(row) and not LEAN_STUB_RE.match(row)
    assert ARCHIVE_POINTER_RE.search(row)[1] == pointers[first]
    body = json.loads(expand(engine._store, {"ref": header["ref"]}))
    assert "test_reserve_stock_rollback" in body["content"]
    try:
        from tools.tool_result_storage import has_archive_pointer
    except ImportError:   # the stub and Hermes at the pin have no pointer reader
        return
    assert has_archive_pointer(row)   # Hermes still treats the row as archived: no re-archive, no re-summary


def _rendered_with_pointer(engine):
    """``(msg, raw_row, pointer)``: a brief rendered row and Hermes' end-of-row archive pointer."""
    messages, first = _tail(server_log(0), args={"command": "tail -n 450 app.log"})
    _, rendered = demote(engine, messages, first)
    row = rendered[first]["content"]
    assert "\n" in row and parse_header(row)["rung"] == "brief"
    return rendered[first], row, " — full result: ~/.hermes/cache/pruned/s1-call_0.txt"


def test_a_retargeted_header_keeps_the_archive_pointer_at_the_end():
    """A rendered row cut down to its header keeps the pointer after the closing bracket, inside the
    380-char budget, where Hermes' ``has_archive_pointer`` still finds it."""
    engine = _lean(make_engine(TameruSettings(brief_chars=2400)))
    msg, row, pointer = _rendered_with_pointer(engine)
    archived = row + pointer
    result = [{**msg, "content": archived}]
    assert engine._demote_rendered(result, 0, archived, "v1", "terminal", "{}")
    cut = result[0]["content"]
    header = parse_header(cut)
    assert header and header["rung"] == "header" and "\n" not in cut
    assert len(cut) <= 380 and cut.endswith(pointer)
    assert for_summary(cut) == header_parent(archived)
    try:
        from tools.tool_result_storage import has_archive_pointer
    except ImportError:   # the stub and Hermes at the pin have no pointer reader
        return
    assert has_archive_pointer(cut)


def test_a_retargeted_header_rescues_a_pointer_kept_inside_the_brackets():
    """Rows committed while the pointer sat inside the ``[tameru:...]`` note still hand it to the
    end-of-row form when they are cut down."""
    engine = _lean(make_engine(TameruSettings(brief_chars=2400)))
    msg, row, pointer = _rendered_with_pointer(engine)
    ref = parse_header(row)["ref"]
    inner = pointer.strip()   # the old in-bracket note piece: ``— full result: <path>``
    old_row = build_header(
        header_parent(row),
        RenderStats(0, 17, 0, 1645, (), "extract", inner), ref,
    ) + "\nkept body line"
    result = [{**msg, "content": old_row}]
    assert engine._demote_rendered(result, 0, old_row, "v1", "terminal", "{}")
    cut = result[0]["content"]
    assert parse_header(cut)["ref"] == ref and parse_header(cut)["rung"] == "header"
    assert len(cut) <= 380 and cut.endswith(pointer) and pointer not in cut[: -len(pointer)]
    try:
        from tools.tool_result_storage import has_archive_pointer
    except ImportError:   # the stub and Hermes at the pin have no pointer reader
        return
    assert has_archive_pointer(cut)


def test_a_demoted_legacy_row_keeps_its_archive_pointer_inside_the_budget():
    """A legacy (1.3.0) row cut down to a header keeps the end-of-row pointer within 380 chars."""
    engine = _lean(make_engine())
    legacy = "\n[…]\n".join(
        "\n".join(f"line {j} of block {i} " * 5 for j in range(8)) for i in range(3)
    )
    pointer = " — full result: ~/.hermes/cache/pruned/s1-call_0.txt"
    content = legacy + pointer
    assert classify_render(content) == "legacy"
    msg = {"role": "tool", "tool_call_id": "call_0", "content": content}
    result = [dict(msg)]
    # A long read_file path makes the parent line fill the header, so the appended pointer
    # would push the row past 380 chars without the budget.
    args = json.dumps({"path": "/very/long/" + "x" * 300 + "/app.log"})
    assert engine._demote_rendered(result, 0, content, "legacy", "read_file", args)
    cut = result[0]["content"]
    assert parse_header(cut)["rung"] == "header" and "\n" not in cut
    assert len(cut) <= 380 and cut.endswith(pointer)
    try:
        from tools.tool_result_storage import has_archive_pointer
    except ImportError:   # the stub and Hermes at the pin have no pointer reader
        return
    assert has_archive_pointer(cut)


def test_a_rendered_row_keeps_its_ref():
    """A row big enough for Hermes to stub (>= 1,500 chars) is cut to a header with the same ref."""
    engine = _lean(make_engine(TameruSettings(brief_chars=2400)))
    messages, first = _tail(server_log(0), args={"command": "tail -n 450 app.log"})
    _, rendered = demote(engine, messages, first)
    row = rendered[first]["content"]
    assert parse_header(row)["rung"] == "brief" and len(row) >= 1500
    ref = parse_header(row)["ref"]
    messages[first] = rendered[first]
    out = engine._demote_stale_tail_tools(messages, 2)
    cut = out[first]["content"]
    assert parse_header(cut)["ref"] == ref and parse_header(cut)["rung"] == "header"
    assert "\n" not in cut and not LEAN_STUB_RE.match(cut) and _is_summary_stub(cut)
    assert engine._store.get(ref)


def test_rows_inside_the_kept_rounds_are_untouched():
    engine = _lean(make_engine())
    messages, first = _tail()
    out = engine._demote_stale_tail_tools(messages, 2)
    assert out[-1] is messages[-1]
    assert classify_render(out[-1]["content"]) is None


def test_exempt_tools_keep_hermes_stub():
    engine = _lean(make_engine())
    content = hp.skill_view_result("deploy", "d", "body line\n" * 400)
    messages, first = _tail(content, "skill_view", {"name": "deploy"})
    out = engine._demote_stale_tail_tools(messages, 2)
    assert LEAN_STUB_RE.match(out[first]["content"])


def test_legacy_rows_keep_hermes_stub():
    legacy = "\n[…]\n".join("\n".join(f"line {j} of block {i} " * 5 for j in range(8)) for i in range(3))
    engine = _lean(make_engine())
    messages, first = _tail(legacy)
    out = engine._demote_stale_tail_tools(messages, 2)
    assert LEAN_STUB_RE.match(out[first]["content"])


def test_kill_switch_and_missing_seam_leave_hermes_output():
    messages, first = _tail()
    off = _lean(make_engine(TameruSettings(enabled=False)))
    assert LEAN_STUB_RE.match(off._demote_stale_tail_tools(messages, 2)[first]["content"])
    engine = _lean(make_engine())
    engine._seams = type(engine._seams)()
    assert LEAN_STUB_RE.match(engine._demote_stale_tail_tools(messages, 2)[first]["content"])


def test_a_failure_in_the_hook_returns_hermes_output(monkeypatch):
    from hermes_tameru_plugin import engine as engine_module

    def boom(*a, **kw):
        raise RuntimeError("render failed")

    monkeypatch.setattr(engine_module, "header_only", boom)
    engine = _lean(make_engine())
    messages, first = _tail(source_file())
    out = engine._demote_stale_tail_tools(messages, 2)
    assert LEAN_STUB_RE.match(out[first]["content"])
    assert engine._telemetry.snapshot()["events"]["error"]["count"] == 1


@pytest.mark.parametrize("tail_start", [0, 2])
def test_rows_before_tail_start_are_never_touched(tail_start):
    engine = _lean(make_engine())
    messages, first = _tail()
    out = engine._demote_stale_tail_tools(messages, tail_start + 4)
    assert out[first] is messages[first]
