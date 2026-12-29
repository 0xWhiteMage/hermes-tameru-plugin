"""The ``plan`` policy's pass machinery (adapter side of ``tameru.plan``, compact mode).

At a Hermes cache-broken moment — its compaction, or a prune Hermes itself fires — the pass builds a
``PlanInput`` over the rows Hermes would demote, asks the engine's ``plan()`` for the per-row rung,
and the ladder renders the choice. Only trigger events plan (``H = 0``, hysteresis ``K = 3``); the
adaptive policy's activation/target/runway constants do not apply. Every host number — Hermes'
threshold, the scaled retained budget, the growth-derived ``n_eff`` — is computed here in the
adapter; ranking and vetoes are the engine's.
"""
from __future__ import annotations

import inspect
import time
from dataclasses import replace as dataclass_replace

from .config import TameruSettings
from .hermes_compat import (
    SKILL_PRUNED_MARKER_PREFIX,
    _hermes,
    collect_protected_skill_names,
    is_persisted_block,
    message_budget_tokens,
    refused_summary,
    tool_calls_by_id,
    tool_calls_by_result_index,
)
from .payload import content_hint, parse_payload
from .query import _is_scaffolding, build_query, usable_query
from .render import classify_render, make_ref
from .supersede import build_index, superseded_by
from .tool_pairing import call_id_table
from .tameru.compress_context import _protected_facts, error_fingerprints
from .tameru.decide import EVPolicy, HERMES_POLICY
from .tameru.plan import CacheState, Candidate, PlanInput, PlanItem, plan as engine_plan
from .tameru.transcript import build_selector_query

PLAN_K = 3                  # engine-side hysteresis between non-trigger acts
PLAN_H = 0                  # trigger-path forecast horizon (the trigger itself does not need one)
PLAN_WARM_H = 3             # forecast horizon for a warm-step act (the forecast exception)
PLAN_MARGIN_STEPS = 6       # extra runway steps a warm act must leave beyond H
PLAN_GROWTH_STEPS = 6       # steps the warm-step growth estimate averages over
PLAN_LOSS_PROFILE = "replay-2026-11-21"
PLAN_EV_STRENGTH = {"save_space": "less", "balanced": "normal", "preserve_detail": "more"}
PLAN_DEFAULT_STEP_TOKENS = 4000   # n_eff divisor until per-step growth is observed
RISK_CEILINGS = ("low", "medium", "high")


def ev_strength(settings: TameruSettings) -> str:
    return PLAN_EV_STRENGTH.get(settings.preference, "normal")


def observe_body(engine, body: int) -> None:
    """Per-request body sizes feed the mean step growth behind n_eff."""
    last = getattr(engine, "_plan_last_body", None)
    if last is not None and body > last:
        engine._plan_growth.append(body - last)
    elif last is not None and body < last:
        engine._plan_growth.clear()
    engine._plan_last_body = body


def step_tokens(engine) -> int:
    samples = engine._plan_growth
    if samples:
        ordered = sorted(samples)
        return max(1, ordered[len(ordered) // 2])
    return PLAN_DEFAULT_STEP_TOKENS


def mean_step_tokens(engine, steps: int = PLAN_GROWTH_STEPS) -> float:
    """Mean tokens the prompt added per step over the last ``steps`` growth samples; 0 when unseen."""
    samples = list(engine._plan_growth)[-steps:]
    return sum(samples) / len(samples) if samples else 0.0


def _steps_since_last_act(engine) -> int | None:
    last = getattr(engine, "_plan_last_act", None)
    if last is None:
        return None
    return max(0, getattr(engine, "_responses", 0) - last)


def _spill_note(content: str) -> str:
    from .engine import _spill_note as note   # late: sibling module (engine delegates here)
    return note(content)


def _shadow_calls(engine, result: list) -> dict:
    """The pass's pairing map in the host's own shape: index-keyed ``calls`` on current main."""
    return tool_calls_by_result_index(result) or tool_calls_by_id(result)


def _dedupe(engine, result: list, calls: dict) -> int:
    """``_dedupe_tool_results`` takes ``calls`` only on current main; older hosts take ``result`` alone."""
    fn = engine._dedupe_tool_results
    try:
        if len(inspect.signature(fn).parameters) > 1:
            return fn(result, calls)
    except (TypeError, ValueError):
        pass
    return fn(result)


def _digest(text: str) -> str:
    from .engine import _digest as d          # late: same reason
    return d(text)


def _view(scope, result):
    from .engine import _view as v            # late: module helper
    return v(scope, result)


def _json_args(raw):
    from .engine import _json_args as j       # late: module helper
    return j(raw)


def _prune_shadow_boundary(engine, result, scope) -> int:
    """The native ``prune_tool_results_only`` boundary for the shadow pass: the count tail, the
    host's own boundary realignment where it has one, then the spared pending round."""
    boundary = engine._prune_boundary(result, getattr(engine, "protect_last_n", 0), None)
    align = getattr(engine, "_align_boundary_backward", None)
    if callable(align) and 0 < boundary < len(result) and result[boundary].get("role") == "tool":
        boundary = align(result, boundary)
    try:
        spared = engine._spared_pending_tool_round(result)
    except Exception:
        spared = range(0)
    if spared:
        boundary = min(boundary, spared.start)
    scope.boundary = boundary
    return boundary


def _restored_rows(engine, messages, scope) -> frozenset:
    """Rows the incumbent pass puts back whole after the demote seam — savings the shadow must not
    claim. Mirrors ``prune_tool_results_only`` on hosts that restore the protected head, the
    running turn (``turn_start``) and the signed-replay span; a compress window restores only its
    head. ``messages`` is the transcript the incumbent reads (``_view``), not the deduped working
    copy: dedupe can shrink a head under the window that the original rows exceed. Anything
    unreadable yields no exclusions: the candidate's runway check is the backstop."""
    restored: set = set()
    try:
        head_fn = getattr(engine, "_protect_head_size", None)
        if callable(head_fn) and callable(getattr(engine, "_prune_outside_protected_head", None)):
            head = head_fn(messages)
            if scope.full:
                exceeds = getattr(engine, "_head_exceeds_window", None)
                if callable(exceeds) and exceeds(messages, range(head)):
                    head = 0
            restored.update(range(head))
    except Exception:
        pass
    if not scope.full:
        try:
            span = _hermes("agent.compaction.stubs", "signed_replay_span") or _hermes(
                "agent.context_compressor", "signed_replay_span")
            if callable(span):
                restored.update(span(messages))
        except Exception:
            pass
        turn_start = getattr(scope, "turn_start", None)
        if (isinstance(turn_start, int) and 0 <= turn_start < len(messages)
                and isinstance(messages[turn_start], dict)
                and messages[turn_start].get("role") == "user"):
            restored.update(range(turn_start, len(messages)))
    return frozenset(restored)


def plan_rows(engine, result, call_id_to_tool, min_prune_chars, rest, kw, scope) -> None:
    """Build the compact-mode ``PlanInput`` for this pass and store the engine's per-row actions."""
    settings = scope.settings or engine._settings
    scope.plan_entries, scope.plan_actions, scope.plan_rendered = {}, {}, {}
    scope.plan_blocked = 0
    scope.plan_room = engine._retained_budget()
    scope.err_room = engine._retained_error_budget()   # the errors rung still gets its own budget
    view = _view(scope, result)
    boundary = scope.boundary if scope.boundary is not None else len(result)
    demote_end = boundary
    scope.deep_tail_end = None
    if settings.plan_deep_tail and scope.full:
        # ``plan_deep_tail``: the protected tail's older tool results join the demotable set at a
        # compaction; the pending round — the most recent step's results — stays out (Hermes spares
        # it from its own passes for the same reason). Pass 2 never visits these rows, so their
        # rungs are committed by ``apply_deep_tail`` after the native pass returns.
        spared = engine._spared_pending_tool_round(result)
        tail_end = spared.start if spared else len(result)
        demote_end = max(boundary, tail_end)
        scope.deep_tail_end = demote_end
    parent = super(type(engine), engine)._demote_tool_result_at
    supersede = build_index(view, call_id_table(result, call_id_to_tool)) if settings.supersession else None
    fact_cache: dict[int, frozenset] = {}

    def facts_of(i: int) -> frozenset:
        found = fact_cache.get(i)
        if found is None:
            row_content = result[i].get("content")
            inner = parse_payload(row_content).inner if isinstance(row_content, str) else ""
            found = frozenset((k, v) for _x, k, v, _ln in _protected_facts(inner))
            fact_cache[i] = found
        return found

    items: list[PlanItem] = []
    demote_chars = 0
    restored = _restored_rows(engine, view, scope)
    for idx, msg in enumerate(result):
        content = msg.get("content")
        chars = len(content) if isinstance(content, str) else 0
        tokens = max(1, message_budget_tokens([msg])) if chars else 0
        base = dict(id=str(idx), position=idx, tokens=tokens, chars=chars,
                    age_steps=max(0, len(result) - 1 - idx), stratum="hermes")
        keep = PlanItem(stock_action="keep", stock_kept_chars=chars, protected=True, **base)
        if (msg.get("role") != "tool" or not isinstance(content, str)
                or idx >= demote_end or idx in restored):
            items.append(keep)
            continue
        tool, raw_args = engine._paired_call(result, idx, call_id_to_tool)
        if (
            (not rest and not scope.full and tool in engine._exempt)
            or engine._known_render(msg) is not None
            or classify_render(content) is not None
        ):
            items.append(keep)
            continue
        shadow = [dict(msg)]
        shadow_table = engine._call_table_for(call_id_to_tool, msg, tool, raw_args, row_index=0)
        if not parent(shadow, 0, shadow_table, min_prune_chars, *rest, **kw):
            items.append(keep)
            continue
        shadow_row = shadow[0]
        line = shadow_row.get("content")
        args = _json_args(raw_args)
        spill = _spill_note(content)
        if (
            not isinstance(line, str) or tool in engine._exempt
            or refused_summary(tool, args, content) is not None
            or SKILL_PRUNED_MARKER_PREFIX in content
            or len(content) < settings.min_tool_chars
            or (not spill and is_persisted_block(content))
        ):
            items.append(keep)
            continue
        if scope.budget < len(content):
            engine._telemetry.count("budget_skip", tool=tool)
            items.append(keep)
            continue
        scope.budget -= len(content)

        pl = parse_payload(content)
        line = engine._terminal_line(line, pl)
        ref = make_ref(msg, content)
        if scope.wall_fired or scope.wall_left_ms() <= 0:
            # The pass's wall budget is spent: the remaining rows take the header rung — no
            # selector/query build, no fingerprints, no fact coverage, no engine call.
            engine._note_wall_fired()
            scope.plan_entries[idx] = {
                "shadow_row": shadow_row, "line": line, "pl": pl, "ref": ref,
                "query": [], "tool": tool, "spill": "",
                "succ_idx": None, "succ_kind": None,
            }
            demote_chars += chars
            items.append(PlanItem(stock_action="demote", stock_kept_chars=len(line) + 1, **base))
            continue
        sel_query = build_selector_query(view, idx, focus=scope.focus, skip_user=_is_scaffolding)
        focus = " ".join(scope.focus.split()) if isinstance(scope.focus, str) else ""
        query = [
            part for part in usable_query(
                build_query(view, idx, focus=scope.focus, cache=scope.query_cache), pl.inner,
            )
            if part != tool or part == focus
        ]
        candidate = rendered = None
        if not spill:
            hint = content_hint(tool, args, pl.inner)
            out = engine._compress(pl.inner, query, hint, None, selector_query=sel_query)
            res = scope.compress_results.get(_digest(pl.inner))
            if out is not None and res is not None:
                rendered = engine._body_row(line, pl, ref, "extract", out.text)
                fp_before = error_fingerprints(pl.inner, status_rows=False)
                fp_after = error_fingerprints(out.text, status_rows=False)
                candidate = Candidate(
                    compressed_chars=len(rendered),
                    tokens_saved=max(1, (len(pl.inner) - len(out.text)) // 4),
                    confidence=getattr(res, "confidence", None),
                    fail_open=out.fail_open,
                    risk=out.risk or "high",
                    fingerprints_ok=set(fp_before) <= set(fp_after),
                    fact_lines_dropped=getattr(res, "fact_lines_dropped", 0),
                )
        superseded_by_id, succ_idx, succ_kind, covered = None, None, None, False
        if supersede is not None:
            hit = superseded_by(supersede, idx)
            if hit is not None:
                superseded_by_id, succ_idx, succ_kind = str(hit[0]), hit[0], hit[1]
                covered = facts_of(idx) <= facts_of(hit[0])
                if not covered:
                    scope.plan_blocked += 1
        scope.plan_entries[idx] = {
            "shadow_row": shadow_row, "line": line, "pl": pl, "ref": ref,
            "query": query, "tool": tool, "spill": spill,
            "succ_idx": succ_idx, "succ_kind": succ_kind,
        }
        if rendered is not None:
            scope.plan_rendered[idx] = rendered
        demote_chars += chars
        items.append(PlanItem(
            stock_action="demote",
            stock_kept_chars=len(line) + 1,
            candidate=candidate,
            fact_lines=len(facts_of(idx)),
            superseded_by=superseded_by_id,
            facts_covered_by_successor=covered,
            **base,
        ))

    ceiling = settings.max_risk if settings.max_risk in RISK_CEILINGS else "medium"
    trigger = engine._policy_threshold_tokens()
    body_tokens = message_budget_tokens(result)
    step = step_tokens(engine)
    projected = max(0, body_tokens - max(0, demote_chars - scope.plan_room) // 4)
    n_eff = min(200.0, max(0.0, (trigger - projected) / step)) if trigger else 0.0
    steps_since = _steps_since_last_act(engine)
    try:
        policy = dataclass_replace(HERMES_POLICY, max_risk=ceiling, ev=EVPolicy(
            price_profile=settings.price_profile,
            loss_profile=PLAN_LOSS_PROFILE,
            strength=ev_strength(settings),
        ))
        scope.plan_input = PlanInput(
            event="trigger", host_mode="compact",
            prompt_tokens=body_tokens, trigger_tokens=trigger,
            items=tuple(items),
            cache=CacheState(warm=False, n_eff=n_eff),
            policy=policy,
            steps_since_last_act=steps_since,
            K=PLAN_K, H=PLAN_H,
            steps_to_trigger=(max(0, int((trigger - body_tokens) / step)) if trigger else None),
            retained_budget_chars=scope.plan_room,
        )
        scope.plan_obj = engine_plan(scope.plan_input)
        scope.plan_actions = {int(a.id): a for a in scope.plan_obj.actions}
        engine._telemetry.count(
            "plan", acted=scope.plan_obj.acted, gate=scope.plan_obj.gate,
            blocked=scope.plan_blocked, items=len(items),
        )
        engine._telemetry.count("plan_supersession_blocked", scope.plan_blocked)
    except Exception:
        engine._telemetry.count("error", where="plan")
        scope.plan_entries = {}          # the plan failed: every row below keeps its parent line


def apply_plan_row(engine, result, idx, entry, scope, settings) -> bool:
    """Render the rung ``plan`` chose for ``idx`` through the existing ladder mechanics."""
    msg = result[idx]
    content = msg.get("content")
    tool = entry["tool"]
    action = scope.plan_actions.get(idx)
    rung = getattr(action, "action", None) or "header"
    if rung == "keep":
        return engine._keep_parent(result, idx, entry["shadow_row"], tool)
    line, pl, ref, query = entry["line"], entry["pl"], entry["ref"], entry["query"]
    if scope.wall_fired or scope.wall_left_ms() <= 0:
        # Spent wall: whatever the plan chose, the row is a header — no brief, no errors rung.
        engine._note_wall_fired()
        return engine._commit(
            result, idx, content, tool, ref, pl, scope, "header",
            engine._header_row(line, pl, ref, "header"),
        )
    if entry["spill"]:
        return engine._commit(
            result, idx, content, tool, ref, pl, scope, "header",
            engine._header_row(line, pl, ref, "header", entry["spill"]),
        )
    if scope.degrade:
        return engine._commit_header_or_errors(result, idx, content, tool, ref, pl, scope, line)
    if rung == "extract" and idx in scope.plan_rendered:
        return engine._commit(
            result, idx, content, tool, ref, pl, scope, "extract", scope.plan_rendered[idx])
    if rung == "brief":
        brief = engine._brief_row(
            line, pl, ref, query, min(settings.max_extract_chars, scope.plan_room))
        if brief is not None:
            scope.plan_room = max(0, scope.plan_room - len(brief))
            return engine._commit(result, idx, content, tool, ref, pl, scope, "brief", brief)
        return engine._commit_header_or_errors(result, idx, content, tool, ref, pl, scope, line)
    if rung == "superseded":
        return engine._commit(
            result, idx, content, tool, ref, pl, scope, "superseded",
            engine._header_row(line, pl, ref, "superseded",
                               f"superseded by msg {entry['succ_idx']} ({entry['succ_kind']})"),
        )
    return engine._commit_header_or_errors(result, idx, content, tool, ref, pl, scope, line)


def apply_deep_tail(engine, result, pruned, scope):
    """Commit the plan's rungs to demotable tail rows (``plan_deep_tail``).

    Hermes' pass 2 only calls the demote seam below the prune boundary, so tail rows the plan
    marked ``demote`` never met the ladder. Their actions are applied here, on the pruned copy the
    compaction splices verbatim as its tail — same rungs, same refs, same ``scope.changes``.
    Returns ``(result, pruned + changed)``; a pass that never planned (``plan_entries`` None) is
    returned untouched.
    """
    boundary = scope.boundary
    end = scope.deep_tail_end
    if scope.plan_entries is None or boundary is None or end is None or end <= boundary:
        return result, pruned
    settings = scope.settings or engine._settings
    changed = 0
    for idx in range(boundary, min(end, len(result))):
        action = scope.plan_actions.get(idx)
        entry = scope.plan_entries.get(idx)
        if action is None or action.action == "keep" or entry is None:
            continue
        if apply_plan_row(engine, result, idx, entry, scope, settings):
            changed += 1
    return result, pruned + changed


# ---- the forecast exception: a warm-step act at Hermes' proactive-prune checkpoint ---------------
#
# Hermes calls ``prune_tool_results_only`` before every post-tool request. Under ``plan`` the engine's
# ``plan()`` decides whether this call commits: inside the forecast horizon the adapter shadows the
# pass Hermes would run (same boundary, spared round, dedupe and skill protection, same demote-call
# arguments), builds the compact-mode ``PlanInput`` over the rows the prune would demote, and the
# engine's runway gate decides. Only an acted plan reaches the native pass, where Hermes' own commit
# gates (min reclaim, regrowth rearm) still apply; a declined plan never rewrites the prompt.

def warm_prune(engine, parent, messages, current_tokens, *args, **kwargs):
    """``prune_tool_results_only`` under the ``plan`` policy: a warm-step ``plan()`` gates the act."""
    from .engine import _SCOPE                      # late: engine delegates here
    scope = engine._new_scope(messages, turn_start=kwargs.get("turn_start"))
    token = _SCOPE.set(scope)
    started = time.perf_counter()
    try:
        with engine._activity.lifecycle_lock:
            if not engine._pass_is_current(scope):
                return messages, 0
        body = message_budget_tokens(messages)
        trigger = engine._policy_threshold_tokens()
        growth = mean_step_tokens(engine)
        steps_to_trigger = int(max(0, trigger - body) / growth) if growth > 0 else None
        steps_since = _steps_since_last_act(engine)
        gate = None
        if growth <= 0:
            gate = "no_runway"
        elif steps_to_trigger is None or steps_to_trigger > PLAN_WARM_H:
            gate = "no_forecast"
        elif steps_since is not None and steps_since < PLAN_K:
            gate = "hysteresis"
        if gate is not None:
            engine._telemetry.count("plan_warm", acted=False, gate=gate)
            return messages, 0
        # The shadow mirrors the real pass's inputs exactly: boundary (count tail, the host's
        # realignment, spared pending round), deduped working copy, protected skills and the
        # pass-2 demote-call arguments.
        result = [m.copy() for m in messages]
        calls = _shadow_calls(engine, result)
        boundary = _prune_shadow_boundary(engine, result, scope)
        _dedupe(engine, result, calls)
        protected = collect_protected_skill_names(result, boundary)
        min_prune = engine._raw_native("proactive_prune_min_result_chars", 8000)
        plan_rows(engine, result, calls, min_prune, (protected,), {}, scope)
        if scope.plan_input is None:
            engine._telemetry.count("plan_warm", acted=False, gate="error")
            return messages, 0
        try:
            scope.plan_input = dataclass_replace(
                scope.plan_input, event="step",
                steps_to_trigger=steps_to_trigger,
                growth_tokens_per_step=growth,
                margin_steps=PLAN_MARGIN_STEPS, H=PLAN_WARM_H,
                cache=CacheState(warm=True, n_eff=scope.plan_input.cache.n_eff))
            scope.plan_obj = engine_plan(scope.plan_input)
            scope.plan_actions = {int(a.id): a for a in scope.plan_obj.actions}
        except Exception:
            engine._telemetry.count("error", where="plan")
            scope.plan_entries = {}
            return messages, 0
        engine._telemetry.count(
            "plan_warm", acted=scope.plan_obj.acted, gate=scope.plan_obj.gate,
            blocked=scope.plan_blocked, items=len(scope.plan_input.items))
        if not scope.plan_obj.acted:
            return messages, 0
        # An acted plan opens Hermes' pre-gate only; its reclaim and rearm gates still decide, and
        # the ladder renders each row's rung through the same commit machinery as the trigger pass.
        scope.native_options["proactive_prune_tokens"] = 1
        with engine._telemetry.hold() as held:
            res = parent(messages, current_tokens, *args, **kwargs)
        final_scope = _SCOPE.get()
        if res[0] is messages or res[1] <= 0:
            engine._telemetry.count("plan_warm_no_commit")
            return messages, 0
        count = 0
        if final_scope is not None:
            engine._retarget_activity_changes(final_scope, res[0])
            with engine._activity.lifecycle_lock:
                if engine._publish_pass_state(final_scope):
                    held.apply()
                    count = engine._activity.confirm(final_scope.changes.values(), res[0], protected_refs=engine._edits.live_refs())
                    engine._activity.refresh(res[0])
            engine._activity_registry.notify(engine, count)
        engine._plan_warm_pending.append(getattr(engine, "_responses", 0))
        engine._telemetry.count("plan_warm_commit")
        return res
    finally:
        engine._close_pass(scope)
        _SCOPE.reset(token)
        engine._telemetry.time(time.perf_counter() - started)


# ---- HP3: replace the compaction with one deep prune ---------------------------------------------
#
# Stock spends one cache break per trigger on a compaction. With ``plan_replace_compaction`` the
# adapter spends the same break on a deep prune — at the moment ``compress`` runs, a trigger
# ``plan()`` with ``replace_compaction`` derives the prune depth from the runway target
# (``trigger − growth × margin_steps``) over the rows the native proactive prune would demote. When
# the plan reports ``reaches_target`` the prune commits through the incumbent's native pass and the
# compaction is skipped; otherwise Hermes compacts as HP1 does.


def replace_compaction(engine, prune_parent, messages, current_tokens, *args, **kwargs):
    """The compaction-point half of ``plan_replace_compaction``: the pruned transcript, or ``None``."""
    from .engine import _SCOPE                      # late: engine delegates here
    settings = engine._settings
    scope = engine._new_scope(messages)
    token = _SCOPE.set(scope)
    started = time.perf_counter()
    try:
        with engine._activity.lifecycle_lock:
            if not engine._pass_is_current(scope):
                return None
        # The shadow mirrors the native proactive pass: same boundary, spared round, dedupe and
        # skill protection; ``plan_rows`` builds the trigger-event input over the demote set.
        result = [m.copy() for m in messages]
        calls = _shadow_calls(engine, result)
        boundary = _prune_shadow_boundary(engine, result, scope)
        _dedupe(engine, result, calls)
        protected = collect_protected_skill_names(result, boundary)
        min_prune = engine._raw_native("proactive_prune_min_result_chars", 8000)
        plan_rows(engine, result, calls, min_prune, (protected,), {}, scope)
        if scope.plan_input is None:
            engine._telemetry.count("plan_replace", acted=False, gate="error")
            return None
        try:
            scope.plan_input = dataclass_replace(
                scope.plan_input, event="trigger",
                growth_tokens_per_step=mean_step_tokens(engine),
                margin_steps=getattr(settings, "plan_replace_margin_steps", 12),
                replace_compaction=True)
            scope.plan_obj = engine_plan(scope.plan_input)
            scope.plan_actions = {int(a.id): a for a in scope.plan_obj.actions}
        except Exception:
            engine._telemetry.count("error", where="plan")
            scope.plan_entries = {}
            return None
        engine._telemetry.count(
            "plan_replace", acted=scope.plan_obj.acted, gate=scope.plan_obj.gate,
            reaches_target=scope.plan_obj.reaches_target, items=len(scope.plan_input.items))
        if not (scope.plan_obj.acted and scope.plan_obj.reaches_target):
            return None
        # The plan's savings are an estimate: rows the incumbent restores before commit — the
        # protected head, the running turn, signed-replay rows, whatever upstream adds next —
        # never reach the candidate body. Validate the real candidate against the runway target
        # through the native ``accept`` hook; a miss declines the replacement and compress()
        # proceeds to the stock compaction.
        call_kw = dict(kwargs)
        runway_miss: list = []
        params = inspect.signature(prune_parent).parameters
        if "accept" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            pi = scope.plan_input
            target = pi.trigger_tokens - pi.growth_tokens_per_step * pi.margin_steps

            def _runway_ok(candidate):
                try:
                    ok = message_budget_tokens(candidate) <= target
                except Exception:
                    ok = False
                if not ok:
                    runway_miss.append(candidate)
                return ok

            call_kw.setdefault("accept", _runway_ok)
        # The plan says this prune alone leaves the runway: open Hermes' pre-gate and commit through
        # the native pass (its reclaim/rearm gates still apply), rungs rendered by the same ladder.
        scope.native_options["proactive_prune_tokens"] = 1
        with engine._telemetry.hold() as held:
            res = prune_parent(messages, current_tokens, *args, **call_kw)
        final_scope = _SCOPE.get()
        if res[0] is messages or res[1] <= 0:
            if runway_miss:
                engine._telemetry.count("plan_replace_target_miss")
            engine._telemetry.count("plan_replace_no_commit")
            return None
        count = 0
        if final_scope is not None:
            engine._retarget_activity_changes(final_scope, res[0])
            with engine._activity.lifecycle_lock:
                if engine._publish_pass_state(final_scope):
                    held.apply()
                    count = engine._activity.confirm(final_scope.changes.values(), res[0], protected_refs=engine._edits.live_refs())
                    engine._activity.refresh(res[0])
            engine._activity_registry.notify(engine, count)
        engine._telemetry.count("plan_replace_commit")
        # The caller asked compress() for a compaction; this commit is a prune through the prune
        # machinery. Tag it so the replay ledger counts a prune, not a compaction.
        engine._plan_replace_rows = int(res[1])
        return res[0]
    finally:
        engine._close_pass(scope)
        _SCOPE.reset(token)
        engine._telemetry.time(time.perf_counter() - started)


def note_compaction(engine) -> None:
    """A committed compaction marks warm acts within ``H + margin_steps`` as failed prevention."""
    pending = getattr(engine, "_plan_warm_pending", None) or []
    if not pending:
        return
    now = getattr(engine, "_responses", 0)
    failed = sum(1 for step in pending if now - step <= PLAN_WARM_H + PLAN_MARGIN_STEPS)
    if failed:
        engine._telemetry.count("plan_warm_act_failed", failed)
    engine._plan_warm_pending = []
