"""The seam-A ladder: which rung a demoted tool result lands on, and what takes Hermes' own line."""
from __future__ import annotations

import copy
import json
import random

import pytest
from types import SimpleNamespace
from conftest import REAL_HERMES
from engine_support import (
    Chat, demote, in_scope, make_engine, pytest_failure, pytest_failure_with_passes, seam_calls,
    server_log, source_file,
)
from fixtures import hermes_payloads as hp

from hermes_tameru_plugin.config import TameruSettings
from hermes_tameru_plugin.hermes_compat import summarize_tool_result
from hermes_tameru_plugin.payload import parse_payload
from hermes_tameru_plugin.render import classify_render, parse_header
from hermes_tameru_plugin.tameru.compress_context import error_fingerprints

TASK_NAMING_THE_TEST = "tests/test_orders.py::test_reserve_stock_rollback failed"


def _rung(content: str) -> str | None:
    header = parse_header(content)
    return header["rung"] if header else None


def _one(task: str, name: str, args: dict, content, **engine_kw):
    """A chat holding one tool result of ``content``; ``(engine, messages, idx)``."""
    chat = Chat(task)
    idx = chat.tool(name, args, content)
    return make_engine(**engine_kw), chat.finish(), idx


@pytest.mark.parametrize("policy_mode", ["legacy", "plan"])
def test_parallel_reused_call_ids_keep_the_demoted_rows_own_tool_and_command(policy_mode):
    chat = Chat(TASK_NAMING_THE_TEST)
    chat.messages.append({"role": "assistant", "content": "", "tool_calls": [
        {"id": "same", "type": "function", "function": {
            "name": "terminal", "arguments": json.dumps({"command": "tail -n 450 app.log"}),
        }},
        {"id": "same", "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": "orders/service.py"}),
        }},
    ]})
    chat.messages.append({
        "role": "tool", "tool_call_id": "same", "tool_name": "terminal", "content": server_log(),
    })
    idx = len(chat.messages) - 1
    chat.messages.append({
        "role": "tool", "tool_call_id": "same", "tool_name": "read_file", "content": source_file(),
    })
    engine = make_engine(settings=TameruSettings(small_window_threshold_tokens=0, policy_mode=policy_mode))
    changed, out = demote(engine, chat.finish(), idx)
    row = out[idx]["content"]
    assert changed
    assert row.startswith("[terminal]")
    assert "tail -n 450 app.log" in row
    assert "orders/service.py" not in row.splitlines()[0]


def test_extract_rung_keeps_the_lines_the_query_names():
    engine, msgs, idx = _one(
        TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -v"}, pytest_failure_with_passes(),
    )
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and _rung(row) == "extract"
    assert len(row) < 0.7 * len(msgs[idx]["content"])
    assert "test_reserve_stock_rollback" in row
    assert json.loads(row.split("\n")[1]) == {"exit_code": 1, "error": None}   # meta line
    assert classify_render(row) == "v1"




@pytest.mark.parametrize("screened,expected", [(True, "extract"), (False, "brief")])
def test_host_entrypoint_distinguishes_screened_and_ordinary_fail_open(monkeypatch, screened, expected):
    from hermes_tameru_plugin import engine as engine_module

    def fake_compress(*args, **kwargs):
        return SimpleNamespace(
            compressed_text="[§] (flagged block withheld)", fail_open=True,
            compression_risk="high", screened=screened,
        )

    monkeypatch.setattr(engine_module, "compress_context", fake_compress)
    engine, msgs, idx = _one(TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -q"}, pytest_failure())
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and _rung(row) == expected
    assert ("[§] (flagged block withheld)" in row) is screened




def test_host_entrypoint_bounds_a_screened_replacement_to_the_host_limit(monkeypatch):
    from hermes_tameru_plugin import engine as engine_module

    def fake_compress(*args, **kwargs):
        return SimpleNamespace(
            compressed_text="x" * 1000, fail_open=True,
            compression_risk="high", screened=True,
        )

    monkeypatch.setattr(engine_module, "compress_context", fake_compress)
    settings = TameruSettings(small_window_threshold_tokens=0, policy_mode="legacy", max_extract_chars=240)
    engine, msgs, idx = _one(TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -q"}, pytest_failure(),
                             settings=settings)
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and _rung(row) == "extract"
    assert len(row) <= 240
    assert "[§] (flagged block withheld)" in row
    assert "x" * 100 not in row


def test_host_entrypoint_screened_withholding_boundary_is_exact(monkeypatch):
    """The smallest fitting host budget commits; one character below it declines safely."""
    from hermes_tameru_plugin import engine as engine_module

    def fake_compress(*args, **kwargs):
        return SimpleNamespace(
            compressed_text="x" * 1000, fail_open=True,
            compression_risk="high", screened=True,
        )

    monkeypatch.setattr(engine_module, "compress_context", fake_compress)

    def attempt(limit: int):
        settings = TameruSettings(
            small_window_threshold_tokens=0, policy_mode="legacy", max_extract_chars=limit,
        )
        engine, msgs, idx = _one(
            TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -q"}, pytest_failure(),
            settings=settings,
        )
        changed, out = demote(engine, msgs, idx)
        return changed, out[idx]["content"], msgs[idx]["content"]

    changed, probe, _original = attempt(240)
    assert changed and _rung(probe) == "extract"
    low, high = 1, 240
    while low < high:
        middle = (low + high) // 2
        if attempt(middle)[0]:
            high = middle
        else:
            low = middle + 1
    smallest = low

    changed, row, _original = attempt(smallest)
    assert changed and len(row) <= smallest
    assert "[§] (flagged block withheld)" in row
    assert "x" * 100 not in row

    changed, row, original = attempt(smallest - 1)
    assert not changed and row == original


def test_host_entrypoint_declines_when_even_screened_withholding_cannot_fit(monkeypatch):
    from hermes_tameru_plugin import engine as engine_module

    def fake_compress(*args, **kwargs):
        return SimpleNamespace(
            compressed_text="x" * 1000, fail_open=True,
            compression_risk="high", screened=True,
        )

    monkeypatch.setattr(engine_module, "compress_context", fake_compress)
    settings = TameruSettings(small_window_threshold_tokens=0, policy_mode="legacy", max_extract_chars=100)
    engine, msgs, idx = _one(TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -q"}, pytest_failure(),
                             settings=settings)
    changed, out = demote(engine, msgs, idx)
    assert not changed and out[idx]["content"] == msgs[idx]["content"]


def test_brief_rung_when_the_extract_is_not_acceptable():
    engine, msgs, idx = _one("why did the payment gateway time out?", "terminal",
                             {"command": "tail -n 450 app.log"}, server_log())
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and _rung(row) == "brief"
    assert len(row) <= engine._settings.max_extract_chars
    # Every error template of the original survives the brief, however many there are.
    assert error_fingerprints(parse_payload(msgs[idx]["content"]).inner).keys() <= error_fingerprints(row).keys()


def test_a_failure_block_with_a_long_captured_log_now_takes_the_extract():
    """Engine 1.4.0 kept a failure block whole (captured log included): a lone ~7k failure saved ~4%, under
    ``min_savings``, so the brief took the row. The 1.4.1 engine collapses a long captured section (first and
    last lines, error and WARNING+ lines), so the query-aware extract keeps the failure itself."""
    engine, msgs, idx = _one(TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -q"}, pytest_failure())
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and _rung(row) == "extract"
    assert len(row) < 0.3 * len(msgs[idx]["content"])
    assert "test_reserve_stock_rollback" in row and "AssertionError" in row


def test_header_rung_in_the_pressure_pass_and_when_degraded():
    engine, msgs, idx = _one(TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -q"}, pytest_failure(),
                             settings=TameruSettings(errors_row_chars=0))
    for scope in ({"pressure": True}, {"degrade": True}):
        changed, out = demote(engine, msgs, idx, scope=scope)
        row = out[idx]["content"]
        assert changed and _rung(row) == "header" and "\n" not in row and len(row) <= 380


def test_errors_rung_keeps_one_line_per_error_template_when_no_body_fits():
    """Pressure, a degraded pass or a spent retained budget used to leave a bare header, taking the
    result's error lines with it; now each error template keeps one exemplar line under the header."""
    engine, msgs, idx = _one("why are payments failing?", "terminal", {"command": "tail -n 450 app.log"},
                             server_log())
    original = parse_payload(msgs[idx]["content"]).inner
    for scope in ({"pressure": True}, {"degrade": True}):
        changed, out = demote(engine, msgs, idx, scope=scope)
        row = out[idx]["content"]
        assert changed and _rung(row) == "errors"
        assert error_fingerprints(original).keys() <= error_fingerprints(row).keys()
        assert len(row.split("\n", 1)[1]) <= engine._settings.errors_row_chars + 60   # meta line + exemplars
    plain = _one("q", "terminal", {"command": "seq 5000"}, hp.terminal_result("\n".join(map(str, range(5000)))))
    changed, out = demote(plain[0], plain[1], plain[2], scope={"pressure": True})
    assert changed and _rung(out[plain[2]]["content"]) == "header"   # no error templates: a bare header


def test_superseded_rung_names_the_later_call():
    chat = Chat("fix the rollback")
    first = chat.tool("read_file", {"path": "orders/service.py"}, source_file())
    chat.tool("patch", {"path": "orders/service.py", "old_string": "a", "new_string": "b"},
              hp.patch_result("--- a\n+++ b\n", ["orders/service.py"]))
    chat.tool("read_file", {"path": "orders/service.py"}, source_file(patched=True))
    msgs = chat.finish()
    changed, out = demote(make_engine(), msgs, first)
    row = out[first]["content"]
    assert changed and _rung(row) == "superseded" and "\n" not in row
    assert "superseded by msg" in row and "stale-after-write" in row


def test_supersession_can_be_switched_off():
    chat = Chat("x")
    first = chat.tool("read_file", {"path": "orders/service.py"}, source_file())
    chat.tool("read_file", {"path": "orders/service.py"}, source_file())
    msgs = chat.finish()
    engine = make_engine(TameruSettings(supersession=False))
    _, out = demote(engine, msgs, first)
    assert _rung(out[first]["content"]) != "superseded"


@pytest.mark.parametrize("name,args,content", [
    ("skill_view", {"name": "deploy"}, hp.skill_view_result("deploy", "d", hp.skill_body(random.Random(1)))),
    ("memory", {"action": "read"}, "m" * 3000),
    ("todo", {}, "t" * 3000),
    ("tameru_expand", {"ref": "deadbeef"}, "e" * 3000),
    ("tameru_read_original", {"ref": "deadbeef"}, "e" * 3000),
])
def test_exempt_tools_take_hermes_line(name, args, content):
    engine, msgs, idx = _one("q", name, args, content)
    changed, out = demote(engine, msgs, idx)
    assert changed and classify_render(out[idx]["content"]) is None
    assert out[idx]["content"] == summarize_tool_result(name, json.dumps(args), content)
    assert len(engine._store) == 0


def test_settings_extend_the_exempt_set():
    engine, msgs, idx = _one("q", "terminal", {"command": "tail app.log"}, server_log(),
                             settings=TameruSettings(exempt_tools=("terminal",)))
    changed, out = demote(engine, msgs, idx)
    assert changed and classify_render(out[idx]["content"]) is None


def test_refused_call_keeps_the_refusal_line():
    content = json.dumps({"status": "blocked", "error": "BLOCKED: rm -rf was NOT consented",
                          "details": "x" * 2000})
    engine, msgs, idx = _one("q", "terminal", {"command": "rm -rf build"}, content)
    changed, out = demote(engine, msgs, idx)
    assert changed and classify_render(out[idx]["content"]) is None
    assert len(engine._store) == 0
    if REAL_HERMES:   # the stub's summarizer has no refusal wording; compare with whatever this host generation renders
        assert out[idx]["content"] == summarize_tool_result("terminal", json.dumps({"command": "rm -rf build"}), content)


def test_persisted_output_becomes_a_header_that_keeps_the_spill_path():
    """Hermes already bounded the row; the pointer to the rest is what the agent needs later."""
    persisted = hp.persisted_output("p" * 1500, 90_000, "/tmp/spill.txt")
    engine, msgs, idx = _one("q", "terminal", {"command": "make"}, persisted)
    _, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert classify_render(row) == "v1" and parse_header(row)["rung"] == "header"
    assert "spilled to /tmp/spill.txt" in row and "\n" not in row and len(row) < 400
    assert engine._store.get(parse_header(row)["ref"]) == persisted


def test_persisted_output_main_wording_is_recognised():
    from hermes_tameru_plugin.hermes_compat import is_persisted_block

    persisted = hp.persisted_output("p" * 1500, 90_000, "/tmp/spill.txt", wording="main")
    assert is_persisted_block(persisted)
    engine, msgs, idx = _one("q", "terminal", {"command": "make"}, persisted)
    _, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert "spilled to /tmp/spill.txt" in row


def test_a_persisted_block_without_a_path_takes_hermes_line():
    persisted = hp.persisted_output("p" * 1500, 90_000, "/tmp/spill.txt").replace("Full output saved to:", "Saved:")
    engine, msgs, idx = _one("q", "terminal", {"command": "make"}, persisted)
    _, out = demote(engine, msgs, idx)
    assert classify_render(out[idx]["content"]) is None and len(out[idx]["content"]) < 400


def test_short_results_take_hermes_line():
    body = "x" * 300
    engine, msgs, idx = _one("q", "terminal", {"command": "echo"}, hp.terminal_result(body))
    _, out = demote(engine, msgs, idx)
    assert classify_render(out[idx]["content"]) is None and len(engine._store) == 0


def test_multimodal_results_take_the_parent_path():
    content = [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": "data:x"}}]
    engine, msgs, idx = _one("q", "browser_snapshot", {}, content)
    result = [dict(m) for m in msgs]
    with in_scope(engine, msgs):
        engine._demote_tool_result_at(result, idx, seam_calls(result), 200, set())
    assert not isinstance(result[idx]["content"], str) or classify_render(result[idx]["content"]) is None
    assert len(engine._store) == 0


def test_pass_budget_sends_the_rest_to_hermes_line():
    settings = TameruSettings(pass_char_budget=10_000)
    chat = Chat(TASK_NAMING_THE_TEST)
    a = chat.tool("terminal", {"command": "pytest a"}, pytest_failure(1))   # ~7k: fits
    b = chat.tool("terminal", {"command": "pytest b"}, pytest_failure(2))   # does not fit any more
    msgs = chat.finish()
    engine = make_engine(settings)
    result = [dict(m) for m in msgs]
    with in_scope(engine, msgs) as scope:
        scope.budget = settings.pass_char_budget
        for i in (a, b):
            engine._demote_tool_result_at(result, i, seam_calls(result), 200, set())
    assert classify_render(result[a]["content"]) == "v1"
    assert classify_render(result[b]["content"]) is None
    assert engine._telemetry.snapshot()["events"]["budget_skip"]["count"] == 1


def _plain_log() -> str:
    """A terminal result with no error line at all."""
    return hp.terminal_result("\n".join(f"step {i:03d} processed batch {i * 7} without incident" for i in range(120)))


def test_no_acceptable_rung_falls_back_to_hermes_line():
    """Nothing small enough and no error template to keep: Hermes' own line, and nothing stored."""
    engine, msgs, idx = _one("q", "terminal", {"command": "ls"}, _plain_log(),
                             settings=TameruSettings(brief_chars=10, max_risk="low", max_extract_chars=150))
    _, out = demote(engine, msgs, idx)
    assert classify_render(out[idx]["content"]) is None
    assert out[idx]["content"].startswith("[terminal]")
    assert len(engine._store) == 0


def test_no_acceptable_body_with_error_templates_uses_the_errors_rung_not_hermes_line():
    """Hermes' one-liner drops every error line: a result that has some never falls back to it."""
    original = server_log()
    engine, msgs, idx = _one("q", "terminal", {"command": "ls"}, original,
                             settings=TameruSettings(brief_chars=10, max_risk="low", max_extract_chars=150))
    _, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert _rung(row) == "errors"
    assert error_fingerprints(parse_payload(original).inner).keys() <= error_fingerprints(row).keys()


def test_a_brief_that_misses_error_templates_is_refused_and_the_errors_rung_keeps_them():
    """A tight allotment (here ``max_extract_chars``) squeezes the brief below what the original's error
    templates need. It used to be accepted anyway, so the ``errors`` rung never ran and templates were lost."""
    original = server_log()
    want = error_fingerprints(parse_payload(original).inner)
    assert len(want) >= 5
    engine, msgs, idx = _one("why did the payment gateway time out?", "terminal",
                             {"command": "tail -n 450 app.log"}, original,
                             settings=TameruSettings(max_extract_chars=700))
    _, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert _rung(row) == "errors"
    assert want.keys() <= error_fingerprints(row).keys()


def test_brief_row_returns_none_when_it_cannot_hold_every_template():
    original = server_log()
    pl = parse_payload(original)
    engine = make_engine()
    assert engine._brief_row("[terminal] ran `x` -> exit 0, 1 lines output", pl, "0" * 16, [], 600) is None
    assert engine._brief_row("[terminal] ran `x` -> exit 0, 1 lines output", pl, "0" * 16, [], 6000) is not None


def test_originals_are_kept_for_expand():
    engine, msgs, idx = _one(TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -q"}, pytest_failure())
    _, out = demote(engine, msgs, idx)
    ref = parse_header(out[idx]["content"])["ref"]
    assert ref in engine._store and "test_reserve_stock_rollback" in engine._store.get(ref)


def test_the_kill_switch_gives_stock_behaviour():
    engine, msgs, idx = _one("q", "terminal", {"command": "tail app.log"}, server_log(),
                             settings=TameruSettings(enabled=False))
    _, out = demote(engine, msgs, idx)
    assert classify_render(out[idx]["content"]) is None and out[idx]["content"].startswith("[terminal]")
    assert len(engine._store) == 0


@pytest.mark.parametrize("scope", [{"pressure": True}, {"degrade": True}])
def test_header_row_keeps_the_tail_of_a_multi_line_parent_line(scope):
    """A heredoc command makes Hermes' line span lines; the header must keep its ``-> exit N`` tail."""
    command = "python - <<'EOF'\nprint(1)\nEOF"
    engine, msgs, idx = _one(
        "q", "terminal", {"command": command}, hp.terminal_result("x" * 3000, exit_code=2),
    )
    parent = summarize_tool_result("terminal", json.dumps({"command": command}), msgs[idx]["content"])
    _, out = demote(engine, msgs, idx, scope=scope)
    row = out[idx]["content"]
    assert _rung(row) == "header" and "\n" not in row and len(row) < 400
    assert " ".join(parent.splitlines()) in row


def test_the_brief_is_not_computed_when_the_extract_is_accepted(monkeypatch):
    from hermes_tameru_plugin import engine as engine_module

    calls: list[int] = []
    real = engine_module.brief_context
    monkeypatch.setattr(engine_module, "brief_context", lambda *a, **k: calls.append(1) or real(*a, **k))
    engine, msgs, idx = _one(
        TASK_NAMING_THE_TEST, "terminal", {"command": "pytest -v"}, pytest_failure_with_passes(),
    )
    _, out = demote(engine, msgs, idx)
    assert _rung(out[idx]["content"]) == "extract" and calls == []


# ---- QA round 2: results whose unforced extract is over the cap -------------------------------
def test_an_oversized_extract_is_retried_until_it_fits():
    """A 10 KB source read: the extract is over the cap, one fixed budget overshoots; a tighter
    retry fits and keeps the function the question is about (before: the brief, without it)."""
    source = hp.orders_service_source(random.Random(7), patched=True)
    engine, msgs, idx = _one(
        "what does reserve_stock do when the ledger write fails?", "read_file",
        {"path": "src/orders/service.py"}, hp.read_file_result(source),
        # The engine's estimator now counts lone joiners (``,``, ``.``, ``-``) in
        # the extract's marker/gutter-dense output, so this fixture's estimated
        # savings lands at ~8.7% — just under the default 10% bar. Lowering it
        # keeps the test on the retry path it exists to cover.
        settings=TameruSettings(min_savings=0.05),
    )
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and _rung(row) == "extract"
    assert len(row) <= engine._settings.max_extract_chars
    assert "release_holds(inventory, holds)" in row
    assert "except (StockReservationConflict, LedgerWriteError):" in row


def test_a_forced_budget_may_not_drop_the_lines_the_query_asks_about():
    """``git log --stat`` asked about one change: a fixed-budget cut that loses every line naming it
    is refused, and the brief (query lines first) keeps one."""
    engine, msgs, idx = _one(
        "which commit bumped the client timeout?", "terminal", {"command": "run"},
        hp.terminal_result(hp.git_log_stat(random.Random(11), 40)),
    )
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and _rung(row) in ("extract", "brief")
    assert "bump client timeout" in row


def test_a_zero_brief_size_terminates():
    """``brief_chars=0`` is a legal setting; the brief's growth steps must still reach the limit."""
    engine, msgs, idx = _one("why did the payment gateway time out?", "terminal",
                             {"command": "tail -n 450 app.log"}, server_log(),
                             settings=TameruSettings(brief_chars=0, max_risk="low", max_extract_chars=2000))
    changed, out = demote(engine, msgs, idx)
    assert changed and len(out[idx]["content"]) <= 2000


@pytest.mark.parametrize("tool, args", [("terminal", {"command": "pytest -v"}), ("read_file", {"path": "tests/test_orders.py"})])
def test_the_query_leaves_out_the_bare_tool_name(monkeypatch, tool, args):
    """1.4.1: the engine's task query includes the call's function name. Every row of one tool shares that word
    ("terminal"), so it only selects incidental lines (measured: engine-alone git_log 93.9% -> 81.0% saved with
    it). The call's argument values stay in the query."""
    from hermes_tameru_plugin import engine as engine_module

    seen: list[list[str]] = []
    real = engine_module.TameruContextEngine._extract_row
    monkeypatch.setattr(
        engine_module.TameruContextEngine, "_extract_row",
        lambda self, line, pl, ref, query, *a: seen.append(list(query)) or real(self, line, pl, ref, query, *a),
    )
    # The output names the tool too, so ``usable_query`` (which drops parts absent from the text) keeps the
    # tool-name part and only the plugin's filter can take it out (fix-all R8: without this line the
    # ``read_file`` case passed even with the filter removed).
    output = pytest_failure_with_passes() + f"\nconftest.py:12: fixture uses {tool}() to load the orders\n"
    engine, msgs, idx = _one(TASK_NAMING_THE_TEST, tool, args, output)
    demote(engine, msgs, idx)
    assert seen and all(tool not in q for q in seen)
    assert any(any(str(v) in part for part in q) for q in seen for v in args.values())


# ---- Hermes' "N lines output" -------------------------------------------------------------------
def _lines_of(original: str) -> int:
    return len(parse_payload(original).inner.split("\n"))


@pytest.mark.real_hermes   # the stub's summarizer has another shape; only Hermes' own `_sum_terminal` counts "1 lines output"
@pytest.mark.parametrize("settings", [
    TameruSettings(),                                                    # extract or brief
    TameruSettings(max_extract_chars=700),                               # errors
    TameruSettings(retained_extract_budget_chars=0, retained_extract_budget_ratio=0, errors_row_chars=0),   # header
], ids=["body", "errors", "header"])
def test_a_rendered_terminal_row_carries_the_real_line_count(settings):
    original = server_log()
    engine, msgs, idx = _one("why did the payment gateway time out?", "terminal",
                             {"command": "tail -n 450 app.log"}, original, settings=settings)
    _, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    first = row.split("\n")[0]
    assert classify_render(row) == "v1"
    assert f"-> exit 0, {_lines_of(original)} lines output [tameru:" in first
    assert " 1 lines output" not in first
    assert len(first) < 400 and first.startswith("[")


@pytest.mark.real_hermes
def test_a_superseded_terminal_row_carries_the_real_line_count():
    chat = Chat("why did the payment gateway time out?")
    first = chat.tool("terminal", {"command": "tail -n 450 app.log"}, server_log(1))
    chat.tool("terminal", {"command": "tail -n 450 app.log"}, server_log(1))
    msgs = chat.finish()
    _, out = demote(make_engine(), msgs, first)
    head = out[first]["content"].split("\n")[0]
    assert _rung(head) == "superseded"
    assert f"-> exit 0, {_lines_of(server_log(1))} lines output [tameru:superseded" in head


def test_the_parent_line_is_left_alone_for_other_tools_and_shapes():
    from hermes_tameru_plugin.render import true_line_count

    other = "[read_file] read src/a.py from line 1 (9,000 chars)"
    assert true_line_count(other, 42) == other
    assert true_line_count("[terminal] ran `ls` -> exit 2, 1 lines output", 42) == "[terminal] ran `ls` -> exit 2, 42 lines output"
    assert true_line_count("[terminal] ran `a -> exit 0, 5 lines output` -> exit ?, 1 lines output", 9).endswith("exit ?, 9 lines output")
    odd = "[terminal] ran `ls` -> exit 0, 1 lines output and more"
    assert true_line_count(odd, 42) == odd


@pytest.mark.real_hermes
def test_a_row_hermes_renders_keeps_its_own_line():
    """The ``_keep_parent`` path is Hermes' row, byte for byte (its count is its own)."""
    engine, msgs, idx = _one("q", "terminal", {"command": "ls"}, _plain_log(),
                             settings=TameruSettings(brief_chars=10, max_risk="low", max_extract_chars=150))
    _, out = demote(engine, msgs, idx)
    expected = summarize_tool_result("terminal", json.dumps({"command": "ls"}), _plain_log())
    assert out[idx]["content"] == expected, "the kept parent line is the installed Hermes renderer's output for the same input, byte for byte"


def test_the_line_count_is_only_replaced_for_an_unwrapped_payload():
    engine = make_engine()
    line = "[terminal] ran `cat x` -> exit 0, 1 lines output"
    wrapped = parse_payload(hp.terminal_result("a\nb\nc\n" + "x" * 400))
    plain = parse_payload("a\nb\nc\n" + "x" * 400)
    assert wrapped.wrapped and not plain.wrapped
    assert engine._terminal_line(line, wrapped) == "[terminal] ran `cat x` -> exit 0, 4 lines output"
    assert engine._terminal_line(line, plain) == line


def test_a_committed_row_is_not_rewritten():
    original = server_log()
    engine, msgs, idx = _one("why did the payment gateway time out?", "terminal",
                             {"command": "tail -n 450 app.log"}, original)
    _, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    again_changed, again = demote(engine, out, idx)
    assert not again_changed and again[idx]["content"] == row


# ---- min_tool_chars 400 ---------------------------------------------------------------------------
def test_a_short_result_with_a_needle_keeps_its_answer():
    """561 chars (the benchmark's ``zh_needle``) used to get Hermes' one-liner and lose the answer."""
    import json as _json
    from pathlib import Path

    cases = _json.loads((Path(__file__).parent / "fixtures" / "engine_benchmark_cases.json").read_text("utf-8"))
    case = next(c for c in cases if c["name"] == "zh_needle")
    assert 400 <= len(case["ctx"]) < 800
    engine, msgs, idx = _one(case["q"], "terminal", {"command": "cat report.txt"}, case["ctx"])
    changed, out = demote(engine, msgs, idx)
    row = out[idx]["content"]
    assert changed and classify_render(row) == "v1" and _rung(row) in ("extract", "brief")
    assert all(gold in row for gold in case["gold"])
    assert len(row) < len(case["ctx"])


@pytest.mark.real_hermes
def test_the_unbound_unread_fallback_takes_the_stock_demotion_without_crashing():
    """Hermes' ``_demote_unread_at`` classmethod falls back to ``cls._demote_tool_result_at(result, ...)`` —
    unbound, with the result list in the self position — when an unread row cannot shrink (a multimodal
    payload). The plugin's override must forward that call to the host's staticmethod exactly as received
    rather than crash the compression pass on the rows that most need it."""
    cc = pytest.importorskip("agent.context_compressor")
    if not hasattr(cc.ContextCompressor, "_demote_unread_at"):
        pytest.skip("this host generation has no unread-excerpt fallback")
    big = "x" * 5000
    content = [{"type": "text", "text": big}]

    def scenario_msgs():
        return [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "tc1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "tc1", "content": copy.deepcopy(content)},
        ]

    calls = {"tc1": ("terminal", "{}")}
    stock_msgs = scenario_msgs()
    stock_out = cc.ContextCompressor._demote_unread_at(stock_msgs, 1, calls, 100, None)

    engine = make_engine()
    plugin_msgs = scenario_msgs()
    plugin_out = type(engine)._demote_unread_at(plugin_msgs, 1, calls, 100, None)

    assert plugin_out == stock_out
    assert plugin_msgs == stock_msgs


def test_paired_call_converts_the_host_map_once_per_pass(monkeypatch):
    """The index-keyed host map is re-keyed to call ids once per pass, not once per row — the
    per-call ``call_id_table`` walk made pairing O(rows^2) inside one prune."""
    from hermes_tameru_plugin import engine as engine_module

    engine = make_engine()
    chat = Chat()
    for i in range(8):
        chat.tool("terminal", {"command": f"tail {i}"}, server_log(seed=i))
    messages = chat.finish()
    result = [dict(m) for m in messages]
    index_map = seam_calls(result)                     # index-keyed, like current main
    conversions = []
    real = engine_module.call_id_table

    def spy(rows, table):
        conversions.append(1)
        return real(rows, table)

    monkeypatch.setattr(engine_module, "call_id_table", spy)
    with in_scope(engine, messages):
        for i, m in enumerate(result):
            if m.get("role") == "tool":
                assert engine._paired_call(result, i, index_map)[0] == "terminal"
    assert len(conversions) == 1, "one conversion per pass scope, however many rows pair"
