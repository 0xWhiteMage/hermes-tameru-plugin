"""Deterministic, offline replay of a 30-turn simulated Hermes session against a context engine.

``run_session(engine_factory, turns=None, seed=0, scenario="default")`` drives a scripted session (the original
30-turn one, ``scenario.build_scenario``, or another named in ``scenario_registry``) through a loop that
mimics the Hermes conversation loop (``agent/turn_preflight.py``):

    before every model request:
        est = rough token estimate of the transcript (+ fixed tool-schema overhead)
        if engine.should_compress(est):        # not while awaiting real usage after a compaction
            messages = engine.compress(messages, current_tokens=est)
        elif the request follows tool results:  # compress_after_tool_results ONLY; never a turn-start preflight
            new, n = engine.prune_tool_results_only(messages, current_tokens=est)
            if n and new is not messages:       # Hermes only commits a NEW list with a non-zero count
                messages = new
    optionally engine.select_context(...) (request-only), send the request (record metrics),
    then engine.update_from_response(usage); engine.on_turn_complete(...) after each user turn

Hermes runs a check per iteration of its tool loop: before the first request of a user turn
(``run_preflight_compression``: the compress gate only, never a prune) and after every tool round
(``compress_after_tool_results``: the compress gate, else the proactive prune). A turn with R tool rounds
makes R + 1 requests: the first is a preflight, the other R follow tool results.

Two things make the replay faithful to a real host (``realistic=True``, the default of ``run_session``):

* a simulated clock. Hermes' compressor keeps wall-clock guards (structural no-op backoff 300 s, anti-thrash
  recovery 300 s, summary-failure cooldown ladder 60/300/900 s) that a replay finishing in seconds would never see
  lapse. ``time.monotonic`` / ``time.time`` as the compression modules read them run on a virtual clock that
  advances ``seconds_per_request`` per model request (see ``VirtualClock``);
* a context-overflow path. A real provider rejects a request larger than the window; Hermes
  (``agent/turn_overflow.py``) then compresses with ``bypass_cooldown=True, trigger="overflow"`` and retries, up to
  ``max_compression_attempts`` per turn, else the turn fails. A rejected request is never billed or counted as sent
  (see ``_Session._recover_overflow``).

``realistic=False`` is the old harness (real clock, oversized requests simply sent), kept only for comparison.

No network: the summary LLM that ``ContextCompressor`` calls (``agent.context_compressor.call_llm`` via
``_call_summary_llm``) is replaced by a deterministic, lossy fake (first 200 chars of every turn; the
previous summary's entries are cut to 120 chars on each iterative update). Hermes' own deterministic
summary additions (anchor index, verbatim user messages, recovery footer) are still applied.

Metrics (see tests/eval/README.md): input chars per request, cache-priced cost, compaction counts,
invalidated prefix, gold retention per Factory probe category, error-fingerprint retention, re-fetch
opportunities, wall time in the engine, tool-call pairing integrity of every request.

Hermes is imported lazily so this module can be imported (and skipped) without it.
"""
from __future__ import annotations

import copy
import inspect
import json
import re
import subprocess
import sys
import threading
import os
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from scenario import CATEGORIES, Scenario
from scenario_registry import DEFAULT_SCENARIO, get_spec

# --- simulation constants (documented in tests/eval/README.md) -------------------------------------
MODEL = "test-model"
CONTEXT_LENGTH = 64_000  # tiny window so a 30-turn session needs several compactions
TOOLS_OVERHEAD_TOKENS = 3_000  # tool schemas ride every request but are not in ``messages``
TOOLS_OVERHEAD_CHARS = TOOLS_OVERHEAD_TOKENS * 4  # fixed, simulated baseline schema size
PROTOCOL_VERSION = 2
CACHE_READ = 0.10  # cached prefix chars cost 0.10x
CACHE_WRITE = 1.25  # new (uncached) chars cost 1.25x
SUMMARY_FIRST_CHARS = 200  # the fake summarizer keeps this much of every turn
SUMMARY_CARRY_CHARS = 120  # ... and this much of each entry of the previous summary
SUMMARY_MAX_CHARS = 9_000  # ... and never more than this per summary
SECONDS_PER_REQUEST = 20.0  # virtual seconds one model request (plus its tool execution) takes; see VirtualClock
MAX_COMPRESSION_ATTEMPTS = 3  # Hermes' ``compression.max_attempts`` default (agent_init), shared by every gate of a turn
OVERFLOW_RETRY_PAUSE_SECONDS = 2.0  # ``time.sleep(2)`` in agent/turn_overflow.py between an overflow compression and its retry
_CLOCK_MONOTONIC_START = 100_000.0  # fixed bases keep the virtual clock (and so every baseline) deterministic
_CLOCK_WALL_START = 1_900_000_000.0
#: module-name prefixes of Hermes' compression code whose ``time`` the virtual clock replaces
_CLOCKED_MODULE_PREFIXES = ("agent.context_compressor", "agent.conversation_compression", "agent.compression",
                            "agent.compaction")
WIRE_KEYS = ("role", "content", "name", "tool_calls", "tool_call_id")  # what reaches the provider


# =================================================================================================
# Error fingerprints (the contract of the engine's ``error_fingerprints`` helper, reimplemented here
# so the harness never depends on the engine under test)
# =================================================================================================
_LEVEL_RE = re.compile(r"\b(?:ERROR|FATAL|CRITICAL|PANIC|FAIL(?:ED|URE)?)\b")
_EXC_RE = re.compile(r"^\s*(?:\w+\.)*\w*(?:Error|Exception):")
_NOT_AN_ERROR_RE = re.compile(
    r"\b(?:0|no|zero)\s+(?:errors?|failures?|failed|fatals?)\b"
    r"|\b(?:errors?|failures?|failed|fatals?|critical)\s*[=:]\s*0\b",
    re.IGNORECASE,
)
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX_RE = re.compile(r"[0-9a-f]{6,}")
_DIGITS_RE = re.compile(r"\d+")
_COLLAPSE_RE = re.compile(r"^\s*\[\u00d7\d+\]\s*")
_LINE_CAP = 2_000  # the engine looks at no more than this much of a line (``_RX_LINE_CAP``)
_ARCHIVE_POINTER_SUFFIX_RE = re.compile(r" — full result: [^\n]*cache/pruned/[A-Za-z0-9_.-]+")


def _error_fingerprint_source(text: str) -> str:
    """Visible text with host archive-pointer metadata removed for error-retention measurement."""
    return _ARCHIVE_POINTER_SUFFIX_RE.sub("", text)


def _is_error_line(line: str) -> bool:
    line = line[:_LINE_CAP]
    if _NOT_AN_ERROR_RE.search(line):
        return False
    return bool(
        _LEVEL_RE.search(line)
        or _EXC_RE.match(line)
        or "Traceback (most recent call last)" in line
        or re.search(r"\bpanic:", line)
    )


def error_fingerprint(line: str) -> str:
    """Strip a leading ``[×N] ``, lowercase, mask uuids / hex runs of 6+ / digit runs, collapse spaces, cap at 160."""
    line = _COLLAPSE_RE.sub("", line[:_LINE_CAP], count=1).lower()
    line = _UUID_RE.sub("<uuid>", line)
    line = _HEX_RE.sub("<hex>", line)  # before digits, so ids differing only in digit placement collide
    line = _DIGITS_RE.sub("#", line)
    return " ".join(line.split())[:160]


def error_fingerprints(text: str) -> dict[str, str]:
    """``{fingerprint: first exemplar line}`` of the level-tagged error lines of ``text``, in original order."""
    out: dict[str, str] = {}
    # only \n, \r\n and \r end a line (str.splitlines() would also split on \x0c, U+2028, ...), like the engine
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _is_error_line(line):
            fp = error_fingerprint(line)
            if fp:
                out.setdefault(fp, line)
    return out


# =================================================================================================
# Message helpers
# =================================================================================================
def _wire(msg: dict) -> str:
    """Simulation JSON projection, excluding internal keys; not an actual provider payload."""
    return json.dumps({k: msg[k] for k in WIRE_KEYS if k in msg}, ensure_ascii=False, sort_keys=True)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p if isinstance(p, str) else str(p.get("text", "")) for p in content if isinstance(p, (str, dict))
        )
    return "" if content is None else str(content)


def visible_text(messages: Iterable[dict]) -> str:
    """Everything the model could read in a request: contents and tool-call arguments.

    Tool results are JSON strings; the text is searched both raw and with JSON newline/quote escapes
    undone, so a fact survives whether an engine kept the envelope or unwrapped it.
    """
    parts: list[str] = []
    for m in messages:
        c = _content_text(m.get("content"))
        parts.append(c)
        if "\\n" in c or '\\"' in c:
            parts.append(c.replace("\\n", "\n").replace('\\"', '"'))
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {}) if isinstance(tc, dict) else {}
            args = str(fn.get("arguments", ""))
            parts.append(f"{fn.get('name', '')} {args}")
            if "\\n" in args:
                parts.append(args.replace("\\n", "\n"))
    return "\n".join(parts)


def pairing_violations(messages: list[dict]) -> list[str]:
    """Tool-call/result pairing problems in one request (empty list = intact)."""
    problems: list[str] = []
    declared: dict[str, int] = {}
    answered: dict[str, int] = {}
    block: set[str] = set()  # the calls of the assistant message that opened the current run of tool rows
    seen_non_system = False
    for i, m in enumerate(messages):
        role = m.get("role")
        if role != "system":
            if not seen_non_system and role == "tool":
                problems.append(f"leading tool message at {i}")
            seen_non_system = True
        if role != "tool":
            block = set()  # providers want the results immediately after the assistant message
        for tc in m.get("tool_calls") or []:
            tid = tc.get("id") if isinstance(tc, dict) else None
            if not tid:
                problems.append(f"tool_call without id in message {i}")
                continue
            if tid in declared:
                problems.append(f"duplicate tool_call id {tid}")
            declared[tid] = i
            block.add(tid)
        if role == "tool":
            tid = m.get("tool_call_id")
            if tid not in declared:
                problems.append(f"orphan tool result {tid} at {i}")
            elif tid not in block:
                problems.append(f"tool result {tid} at {i} does not directly follow its call")
            if tid in answered:
                problems.append(f"duplicate tool result {tid}")
            answered[tid] = i
    for tid in declared:
        if tid not in answered:
            problems.append(f"unanswered tool_call {tid}")
    return problems


def _common_prefix_len(a: str, b: str) -> int:
    """Length of the longest common prefix (binary search over C-speed slice compares)."""
    n = min(len(a), len(b))
    if a[:n] == b[:n]:
        return n
    lo, hi = 0, n  # invariant: a[:lo] == b[:lo], a[:hi] != b[:hi]
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if a[:mid] == b[:mid]:
            lo = mid
        else:
            hi = mid
    return lo


# =================================================================================================
# Fake summary LLM
# =================================================================================================
_RECORD_SPLIT_RE = re.compile(r"\n\n(?=\[(?:USER|ASSISTANT|SYSTEM|TOOL RESULT [^\]\n]*)\]: )")
_RECORD_START_RE = re.compile(r"\[(?:USER|ASSISTANT|SYSTEM|TOOL RESULT [^\]\n]*)\]: ")
_NO_USER_TASK = "None. This session contains no user-authored turns."


class FakeSummarizer:
    """Stands in for ``agent.context_compressor.call_llm`` (the aux summary call). Deterministic, lossy."""

    def __init__(self) -> None:
        self.calls = 0
        self.prompt_chars = 0
        self.input_chars = 0  # all serialized auxiliary messages, including envelope characters
        self.output_chars = 0
        self.unparsed = 0  # prompts whose turn records the fake could not recognise (Hermes changed the format)

    @staticmethod
    def _parse(prompt: str) -> tuple[list[str], list[str], str | None]:
        """(new records, previous 'Completed Actions' entries, previous task snapshot)."""
        prev_actions: list[str] = []
        prev_task: str | None = None
        m = re.search(r"PREVIOUS SUMMARY:\n(.*?)\n\nNEW TURNS TO INCORPORATE:\n", prompt, re.DOTALL)
        if m:
            prev = m.group(1)
            sec = re.search(r"(?ms)^## Completed Actions\n(.*?)(?=^## |\Z)", prev)
            if sec:
                prev_actions = [re.sub(r"^\d+\.\s*", "", ln) for ln in sec.group(1).splitlines() if ln.strip()]
            task = re.search(r"(?ms)^## Historical Task Snapshot\n(.*?)(?=^## |\Z)", prev)
            if task:
                prev_task = task.group(1).strip() or None
        start = re.search(r"(?:NEW TURNS TO INCORPORATE|TURNS TO SUMMARIZE):\n", prompt)
        body = prompt[start.end():] if start else ""
        end = re.search(r"\n\n(?:Update the summary using|Use this exact structure)", body)
        body = body[: end.start()] if end else body
        return _RECORD_SPLIT_RE.split(body), prev_actions, prev_task

    @staticmethod
    def _typed_record(message: dict) -> str | None:
        """One typed host message in the flattened record shape the deterministic summaries consume."""
        content = message.get("content") or ""
        if not isinstance(content, str):
            content = "\n".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content if isinstance(part, (dict, str))
            )
        if content in {
            "[Start of the recorded conversation to summarize.]",
            "[End of the recorded conversation to summarize.]",
        }:
            return None
        role = message.get("role", "unknown")
        if role == "assistant" and message.get("tool_calls"):
            calls = []
            for index, call in enumerate(message["tool_calls"]):
                if isinstance(call, dict):
                    function = call.get("function") or {}
                    name = function.get("name") or "?"
                    arguments = function.get("arguments") or ""
                else:
                    function = getattr(call, "function", None)
                    name = getattr(function, "name", "?") if function else "?"
                    arguments = getattr(function, "arguments", "") if function else ""
                calls.append(f"  {name}({arguments})")
            content += "\n[Tool calls:\n" + "\n".join(calls) + "\n]"
        if role == "tool":
            return f"[TOOL RESULT {message.get('tool_call_id', '')}]: {content}"
        return f"[{str(role).upper()}]: {content}"

    @classmethod
    def _source_prompt(cls, messages: list[dict]) -> str:
        """Flatten current Hermes' role-typed summary input; pass flattened legacy input through.

        Current Hermes sends the turns as real OpenAI messages and puts only the previous-summary /
        typed-input envelope in the final user message. The deterministic summarizers still consume
        the older record format, so the harness performs that serialization explicitly for both host
        generations.
        """
        typed_pointer = "[The turns to summarize are the messages above this one, in their original roles."
        control_index = next(
            (index for index in range(len(messages) - 1, -1, -1)
             if messages[index].get("role") == "user" and typed_pointer in (messages[index].get("content") or "")),
            None,
        )
        if control_index is None:
            user_parts = [message["content"] for message in messages if message.get("role") == "user"]
            return "\n\n".join(user_parts) if user_parts else messages[0]["content"]

        records = [record for message in messages[1:control_index] if (record := cls._typed_record(message)) is not None]
        control = messages[control_index].get("content") or ""
        body = "\n\n".join(records)
        previous = re.search(r"PREVIOUS SUMMARY:\n(.*?)\n\nNEW TURNS TO INCORPORATE:\n", control, re.DOTALL)
        if previous:
            return f"PREVIOUS SUMMARY:\n{previous.group(1)}\n\nNEW TURNS TO INCORPORATE:\n{body}"
        return f"TURNS TO SUMMARIZE:\n{body}"

    def __call__(self, **kwargs: Any) -> dict:
        messages = kwargs["messages"]
        prompt = self._source_prompt(messages)
        self.calls += 1
        self.prompt_chars += len(prompt)
        self.input_chars += sum(len(_wire(message)) + 1 for message in kwargs["messages"])
        records, prev_actions, prev_task = self._parse(prompt)
        if not records or not _RECORD_START_RE.match(records[0]):
            self.unparsed += 1  # would silently summarise the wrong text; the replay tests assert this stays 0
        users = [r for r in records if r.startswith("[USER]:")]
        if users:
            task = users[-1][len("[USER]:"):].strip()[:SUMMARY_FIRST_CHARS]
        else:
            task = prev_task or _NO_USER_TASK
        entries = [a[:SUMMARY_CARRY_CHARS] for a in prev_actions]
        entries += [" ".join(r.split())[:SUMMARY_FIRST_CHARS] for r in records if r.strip()]
        kept: list[str] = []
        total = 0
        for e in reversed(entries):  # keep the newest entries within the cap
            if total + len(e) > SUMMARY_MAX_CHARS:
                break
            kept.append(e)
            total += len(e) + 4
        kept.reverse()
        text = (
            "## Historical Task Snapshot\n" + task + "\n\n## Goal\nContinue the work described above.\n\n"
            "## Completed Actions\n" + "\n".join(f"{i}. {e}" for i, e in enumerate(kept, 1)) + "\n"
        )
        self.output_chars += len(text)
        route = kwargs.get("route_info")
        if isinstance(route, dict):
            route.update({"provider": "fake", "model": "fake-summarizer"})
        return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


@contextmanager
def patched_summary_llm(summarizer: FakeSummarizer):
    """Replace the summary LLM call with ``summarizer`` for the duration of the block."""
    import agent.context_compressor as cc

    original = cc.call_llm
    cc.call_llm = summarizer
    try:
        yield summarizer
    finally:
        cc.call_llm = original


# =================================================================================================
# Simulated clock
# =================================================================================================
class VirtualClock:
    """A deterministic stand-in for ``time.monotonic`` / ``time.time`` that only moves when ``advance`` is called.

    The harness advances it by ``seconds_per_request`` after every scripted request slot (``_Session.request``), and by
    ``OVERFLOW_RETRY_PAUSE_SECONDS`` after an overflow compression (Hermes sleeps 2 s there). The default of 20 s is
    the wall time of one agentic round trip: a model call is typically 5-30 s and the tool run after it a few more;
    the human's think time between user turns is deliberately NOT added (it would only make Hermes' backoffs lapse
    sooner, so leaving it out keeps the replay on the conservative side for the engines). ``tests/eval/README.md``
    reports how the matrix moves at 5, 20 and 60 s.
    """

    def __init__(self, seconds_per_request: float = SECONDS_PER_REQUEST) -> None:
        self.seconds_per_request = float(seconds_per_request)
        self.elapsed = 0.0

    def advance(self, seconds: float) -> None:
        self.elapsed += float(seconds)

    def monotonic(self) -> float:
        return _CLOCK_MONOTONIC_START + self.elapsed

    def time(self) -> float:
        return _CLOCK_WALL_START + self.elapsed


class _ArchiveClockedTime:
    """``time`` for prune-archive writes: deterministic name stamps, real retention time.

    Hermes builds archive filenames with ``strftime(..., gmtime())`` but sweeps retention with ``time()``.
    The replay clock is far ahead of real file mtimes, so virtualizing ``time()`` would make the sweep delete
    each archive immediately. Only the filename calendar is virtual here.
    """

    def __init__(self, clock: VirtualClock) -> None:
        self._clock = clock

    def gmtime(self, seconds: float | None = None) -> time.struct_time:
        return time.gmtime(self._clock.time() if seconds is None else seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


class _ClockedTime:
    """The ``time`` module with ``monotonic`` and ``time`` replaced; everything else (sleep, perf_counter...) is real."""

    def __init__(self, clock: VirtualClock) -> None:
        self._clock = clock

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def time(self) -> float:
        return self._clock.time()

    def gmtime(self, seconds: float | None = None) -> time.struct_time:
        """UTC fields of the virtual wall clock when the caller does not supply an epoch."""
        return time.gmtime(self.time() if seconds is None else seconds)

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _clocked_modules() -> list[Any]:
    """Hermes' compression modules that did ``import time`` (found by name prefix, so a new helper module is covered)."""
    import importlib

    # ``agent.compaction.*`` is the same compression code after upstream's package move (8da85669);
    # the legacy ``agent.*`` names still cover older pins — each fails silently on the other layout.
    for name in ("agent.context_compressor", "agent.context_compressor_prellm", "agent.context_compressor_summary",
                 "agent.conversation_compression", "agent.conversation_compression_telemetry",
                 "agent.compaction.summary_input", "agent.compaction.conversation_compression_telemetry",
                 "agent.compaction.compression_facade", "agent.compaction.replay_cleanup",
                 "agent.compaction.turn_context_compaction"):
        try:
            importlib.import_module(name)
        except ImportError:
            pass
    return [
        mod for name, mod in sorted(sys.modules.items())
        if name.startswith(_CLOCKED_MODULE_PREFIXES) and getattr(mod, "time", None) is time
    ]


# Clocked runs patch process-global module state, so they can never be correct concurrently:
# two arms each need their own VirtualClock and one arm's exit restore would silently return the
# other to the wall clock. The lock makes concurrent clocked replays serial instead of wrong.
_CLOCK_LOCK = threading.Lock()


@contextmanager
def simulated_clock(clock: VirtualClock):
    """Run the block with the compression modules reading ``clock`` instead of the wall clock.

    Narrow on purpose: compression modules read the virtual clock through their ``time`` name; archive persistence
    keeps real ``time()`` for retention but reads the virtual calendar for archive filenames, because those filenames
    are transcript bytes and two arms of one comparison must see the same names. Everything is restored on exit, even
    when the run raises.
    """
    # Lock context, and setup inside the cleanup scope: a setup error (module scan or archive import)
    # restores whatever clock overrides were already applied and releases the lock, so a later arm never waits forever.
    with _CLOCK_LOCK:
        mods: list[Any] = []
        archive_mod = None
        archive_time = time
        archive_patched = False
        try:
            mods = _clocked_modules()
            fake = _ClockedTime(clock)
            for mod in mods:
                mod.time = fake
            import importlib
            try:
                archive_mod = importlib.import_module("tools.tool_result_storage")
            except ImportError:
                archive_mod = None
            if archive_mod is not None and getattr(archive_mod, "time", None) is time:
                archive_time = archive_mod.time
                archive_mod.time = _ArchiveClockedTime(clock)
                archive_patched = True
            yield clock
        finally:
            for mod in mods:
                mod.time = time
            if archive_patched and getattr(archive_mod, "time", None) is not time:
                archive_mod.time = archive_time


# =================================================================================================
# The session loop
# =================================================================================================
def prepare_engine(engine: Any, context_length: int = CONTEXT_LENGTH) -> None:
    """Configure the engine the way Hermes' ``agent_init`` does: tiny window, then session start."""
    engine.update_model(model=MODEL, context_length=context_length)
    engine.on_session_start("replay-session")


class _Session:
    """One replayed conversation. ``realistic`` adds the simulated clock's ticks, the per-turn compression budget and
    the context-overflow path (all off by default here so the unit tests can drive a bare session; ``run_session``
    turns them on)."""

    def __init__(
        self, engine: Any, scenario: Scenario | None, estimate: Callable[[list[dict]], int] | None = None, *,
        realistic: bool = False, clock: VirtualClock | None = None, context_length: int = CONTEXT_LENGTH,
        max_compression_attempts: int = MAX_COMPRESSION_ATTEMPTS,
        cache_ttl_s: float | None = None, idle_seconds: Callable[[int], float] | None = None,
        request_log: list | None = None, price_log: dict | None = None,
    ) -> None:
        if estimate is None:  # Hermes' own rough estimator, as the host uses before a request
            from agent.model_metadata import estimate_messages_tokens_rough as estimate
        self._estimate = estimate
        self.engine = engine
        self.scenario = scenario
        self.realistic = realistic
        self.clock = clock
        self.window = int(context_length)
        self.max_attempts = int(max_compression_attempts)
        # Optional cache lifetime (needs the virtual clock): a request sent more than ``cache_ttl_s`` seconds after the
        # previous one finds the prefix cache expired and pays the write price for all of it. ``idle_seconds(n)`` is the
        # pause before user turn ``n`` (the human's think time, which the default replay leaves out). Both default to
        # None: the replay then behaves, and its saved baselines compare, exactly as before.
        self.cache_ttl_s = None if cache_ttl_s is None else float(cache_ttl_s)
        self.idle_seconds = idle_seconds
        # Optional recorder (``run_session(request_log=[])``): every request that is sent is appended as
        # ``{"n", "messages", "tool_block_chars"}``, so a live runner can send the exact same requests to a real provider.
        self.request_log = request_log
        # Optional pricing ledger (``run_session(price_log=True)``): per sent request
        # ``[chars, common-prefix chars before any TTL expiry, virtual send time, rough prompt tokens, user turn,
        # breakpoint positions]`` and per summary call ``[input chars, output chars]``, so the cost under any price
        # profile is a pure function of the run (``repricing.py``). Off by default: no saved output changes.
        self.price_log = price_log
        self.cache_expiries = 0
        self._last_sent_at: float | None = None
        schemas = getattr(engine, "get_tool_schemas", None)
        extra_schemas = schemas() if callable(schemas) else []
        extra_wire = json.dumps(extra_schemas, ensure_ascii=False, sort_keys=True) if extra_schemas else ""
        # Freeze schemas once, as a real conversation does. The baseline schema size is
        # assumed; engine-added schemas are serialized, with a four-char token estimate.
        self._schema_wire = " " * TOOLS_OVERHEAD_CHARS + extra_wire
        self._base_wire, self._extra_wire = " " * TOOLS_OVERHEAD_CHARS, extra_wire     # for engines that hide their tool until needed
        self.schema_chars = len(self._schema_wire)
        self._overhead_tokens = TOOLS_OVERHEAD_TOKENS + (len(extra_wire) + 3) // 4
        # overflow path / budget state
        self.turn_attempts = 0  # Hermes' per-turn ``compression_attempts`` (every gate shares it)
        self.turn_failed = False
        self.overflow_errors = 0  # requests the provider would have rejected (estimate > window); never billed
        self.overflow_compactions = 0
        self.failed_turns = 0
        self.failure_reasons: list[str] = []
        self.requests_over_window = 0  # requests SENT with an estimate above the window (only the old harness has any)
        self.max_sent_tokens = 0
        self.max_attempted_tokens = 0
        # metrics
        self.request_chars: list[int] = []
        self.cached_chars: list[int] = []
        self.invalidated_chars: list[int] = []
        self.prefix_breaks = 0
        self.cost_x100 = 0  # integer "centi-chars" so sums are exact
        self.cost_uncached = 0
        self.violations: list[str] = []
        self.events: list[dict] = []
        self.compress_calls = 0
        self.compactions = 0
        self.compactions_shrinking = 0
        self.prune_calls = 0
        self.prune_commits = 0
        self.prune_rows = 0
        self.engine_seconds = 0.0
        self.engine_seconds_by_op = {"should_compress": 0.0, "compress": 0.0, "prune": 0.0}
        self._prev_wire: list[str] | None = None
        self._prev_total = 0
        self.last_request: list[dict] = []
        self.last_usage: dict | None = None
        self._prev_history: list[dict] | None = None
        self.rewrites: list[str] = []
        self.input_mutations: list[str] = []
        self.request_slots = 0
        self.closing_request_slot: int | None = None
        self.closing_request_number: int | None = None

    def _invoke(self, operation: str, messages: list[dict], call: Callable[[], Any]) -> Any:
        """Time engine work separately from fixture snapshots; a commit never permits
        mutation of the caller's input values or replacement of its message objects."""
        before = copy.deepcopy(messages)
        identities = tuple(map(id, messages))
        started = time.perf_counter()
        try:
            return call()
        finally:
            elapsed = time.perf_counter() - started
            self.engine_seconds += elapsed
            self.engine_seconds_by_op[operation] = self.engine_seconds_by_op.get(operation, 0) + elapsed
            if messages != before or tuple(map(id, messages)) != identities:
                self.input_mutations.append(f"slot {self.request_slots}: {operation}")

    # -- Hermes' pre-request check --------------------------------------------------------------
    def preflight(self, messages: list[dict], *, after_tools: bool = False) -> list[dict]:
        """Hermes' pre-request gate. ``after_tools``: the request follows tool results (the post-tool path,
        the only one that may prune); otherwise it is the turn-start preflight (compress gate only)."""
        eng = self.engine
        est = self._estimate(messages) + self._overhead_tokens
        if getattr(eng, "awaiting_real_usage_after_compression", False):
            return messages  # a fresh checkpoint must reach the provider before any gate acts on it
        t0 = time.perf_counter()
        should = bool(eng.should_compress(est))
        dt = time.perf_counter() - t0
        self.engine_seconds_by_op["should_compress"] += dt
        self.engine_seconds += dt
        budget_left = not self.realistic or self.turn_attempts < self.max_attempts
        if should and budget_left:
            if self.realistic:
                self.turn_attempts += 1
            before = sum(len(_wire(m)) for m in messages)
            out = self._invoke("compress", messages, lambda: eng.compress(messages, current_tokens=est))
            self.compress_calls += 1
            replaced_rows = int(getattr(eng, "_plan_replace_rows", 0) or 0)
            eng._plan_replace_rows = 0
            if out is not messages and replaced_rows:
                # plan_replace_compaction: compress() returned one deep prune, not a compaction.
                self.prune_commits += 1
                self.prune_rows += replaced_rows
                self.events.append(
                    {"request": len(self.request_chars), "kind": "prune", "rows": replaced_rows,
                     "chars_before": before, "chars_after": sum(len(_wire(m)) for m in out)}
                )
                messages = out
            elif out is not messages:
                self.compactions += 1
                self.compactions_shrinking += len(out) < len(messages)
                self.events.append(
                    {"request": len(self.request_chars), "kind": "compress", "messages_before": len(messages),
                     "messages_after": len(out), "chars_before": before, "chars_after": sum(len(_wire(m)) for m in out)}
                )
                messages = out
            else:
                self.events.append({"request": len(self.request_chars), "kind": "compress_noop"})
            return messages
        prune = getattr(eng, "prune_tool_results_only", None)
        if (after_tools or self._oracle_cold_start()) and callable(prune):
            before = sum(len(_wire(m)) for m in messages)
            new, n = self._invoke("prune", messages, lambda: prune(messages, current_tokens=est))
            self.prune_calls += 1
            if n and new is not messages:  # Hermes' no-op contract: only a NEW list with n > 0 commits
                self.prune_commits += 1
                self.prune_rows += int(n)
                self.events.append(
                    {"request": len(self.request_chars), "kind": "prune", "rows": int(n),
                     "chars_before": before, "chars_after": sum(len(_wire(m)) for m in new)}
                )
                messages = new
        return messages

    def _oracle_cold_start(self) -> bool:
        """MEASUREMENT ONLY (``TAMERU_ORACLE_COLD=1``): offer the proactive prune at a turn start that finds the prefix cache
        expired, as an upstream turn-start hook would. Off by default, so no saved baseline moves."""
        return (os.environ.get("TAMERU_ORACLE_COLD") == "1" and self.cache_ttl_s is not None and self.clock is not None
                and self._last_sent_at is not None and self.clock.elapsed - self._last_sent_at > self.cache_ttl_s)

    # -- optional ContextEngine hooks (Hermes: agent/conversation_loop.py) ---------------------------
    def _overrides(self, name: str) -> bool:
        """True when the engine implements hook ``name`` itself (the ABC's no-op default costs nothing)."""
        hook = getattr(self.engine, name, None)
        if not callable(hook):
            return False
        from agent.context_engine import ContextEngine

        return getattr(hook, "__func__", None) is not getattr(ContextEngine, name)

    def _select(self, messages: list[dict]) -> list[dict]:
        """``select_context``: a request-only replacement of the context, fail-open like Hermes."""
        if not self._overrides("select_context"):
            return messages
        selected = self._invoke("select_context", messages, lambda: self.engine.select_context(
            list(messages),
            conversation_messages=list(messages),
            incoming_message=None,
            budget_tokens=int(getattr(self.engine, "context_length", 0) or 0),
        ))
        if isinstance(selected, list) and selected and all(isinstance(m, dict) for m in selected):
            return selected
        return messages

    def turn_complete(self, messages: list[dict]) -> None:
        if self._overrides("on_turn_complete"):
            self._invoke("on_turn_complete", messages,
                         lambda: self.engine.on_turn_complete(list(messages), usage=self.last_usage))

    def _check_stability(self, messages: list[dict], *, committed: bool) -> None:
        """Between declared replay commits, the entire existing fixture history
        must remain an unchanged prefix. This is not proof of a durable host commit."""
        if self._prev_history is not None and not committed:
            for index, previous in enumerate(self._prev_history):
                if index >= len(messages) or messages[index] != previous:
                    identity = previous.get("tool_call_id") or previous.get("role", "unknown")
                    self.rewrites.append(f"slot {self.request_slots}: row {index} ({identity})")
                    break
        self._prev_history = copy.deepcopy(messages)

    # -- context overflow (the provider rejects a request larger than the window) -----------------
    def begin_turn(self) -> None:
        """A new user turn: Hermes' per-turn compression budget and failure flag start over."""
        self.turn_attempts = 0
        self.turn_failed = False
        self.user_turns = getattr(self, "user_turns", 0) + 1
        if self.idle_seconds is not None and self.clock is not None and self.user_turns > 1:
            self.clock.advance(float(self.idle_seconds(self.user_turns)))

    def _overflow_gate_reason(self) -> str | None:
        """Why Hermes' ``compress_context`` would no-op an overflow attempt, or None.

        ``_automatic_compression_gate_blocks(agent, bypass_cooldown=True)``: the summary-failure cooldown is ignored
        (the provider proved the request does not fit) but the structural no-op backoff and the ineffective-
        compaction breaker still apply. Engines without Hermes' gate (``_automatic_compression_blocked``) have none.
        """
        eng = self.engine
        blocked = getattr(type(eng), "_automatic_compression_blocked", None)
        if not callable(blocked):
            return None
        try:
            ignore = "ignore_cooldown" in inspect.signature(blocked).parameters
        except (TypeError, ValueError):
            ignore = False
        if not (blocked(eng, ignore_cooldown=True) if ignore else blocked(eng)):
            return None
        reason_fn = getattr(eng, "_compression_block_reason", None)
        reason = None
        if callable(reason_fn):
            try:
                reason = reason_fn(ignore_cooldown=True)
            except TypeError:
                reason = reason_fn()
        return reason if isinstance(reason, str) and reason else "unknown"

    def _compress_kwargs(self, current_tokens: int) -> dict[str, Any]:
        """What ``agent.conversation_compression._supported_compression_kwargs`` passes an overflow attempt: the
        engine's own ``compress`` signature decides whether ``bypass_cooldown`` reaches it."""
        candidates = {"current_tokens": current_tokens, "bypass_cooldown": True}
        try:
            params = inspect.signature(self.engine.compress).parameters
        except (TypeError, ValueError):
            return {"current_tokens": current_tokens}
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return candidates
        return {k: v for k, v in candidates.items() if k in params}

    def _fail_turn(self, reason: str) -> None:
        self.turn_failed = True
        self.failed_turns += 1
        self.failure_reasons.append(reason)
        self.events.append({"request": len(self.request_chars), "kind": "turn_failed", "reason": reason})

    def _recover_overflow(self, messages: list[dict], sent: list[dict]) -> tuple[list[dict], list[dict]]:
        """Mirror ``agent/turn_overflow.py::_recover_context_length``, one provider rejection at a time.

        "Does the request overflow" uses the estimate the pre-request gate already uses: rough tokens of what is sent
        (after ``select_context``) plus ``TOOLS_OVERHEAD_TOKENS``, against the window. Each rejection counts an overflow
        error, then ``count_attempt`` (the budget is the turn's: pre-request and post-tool compressions spent some of it
        already; more than ``max_compression_attempts`` ends the turn, ``compression_exhausted``), then ONE
        ``engine.compress(bypass_cooldown=True)`` (the kwargs the engine accepts; ``trigger="overflow"`` is host
        telemetry and never reaches ``ContextCompressor.compress``), scored by ``compress_scored_by_tokens`` (fewer
        messages or 5 % fewer rough tokens = shrank). A compression that did not shrink the request ends the turn
        (``cannot be shrunk further``). A transient block (structural no-op backoff, summary cooldown) is Hermes'
        soft defer: the attempt is refunded and the turn ends WITHOUT ``compression_exhausted``. A failed turn is
        recorded once (``failed_turns``) and the rest of its requests are skipped by ``request``.
        """
        eng = self.engine
        while True:
            est = self._estimate(sent) + self._overhead_tokens
            self.max_attempted_tokens = max(self.max_attempted_tokens, est)
            if est <= self.window:
                return messages, sent
            self.overflow_errors += 1
            self.turn_attempts += 1
            if self.turn_attempts > self.max_attempts:
                self._fail_turn("compression_exhausted")
                return messages, sent
            reason = self._overflow_gate_reason()
            original_len = len(messages)
            original_tokens = self._estimate(messages)
            if reason is not None:
                self.events.append({"request": len(self.request_chars), "kind": "overflow_blocked", "reason": reason})
                if reason.startswith(("cooldown", "structural_backoff")):
                    self.turn_attempts -= 1  # refunded: a defer is not evidence the session is incompressible
                    self._fail_turn("deferred:" + reason.split(":")[0])
                else:
                    self._fail_turn("compression_exhausted")
                return messages, sent
            before = sum(len(_wire(m)) for m in messages)
            out = self._invoke("compress", messages,
                               lambda: eng.compress(messages, **self._compress_kwargs(est)))
            self.compress_calls += 1
            replaced_rows = int(getattr(eng, "_plan_replace_rows", 0) or 0)
            eng._plan_replace_rows = 0
            if out is not messages and replaced_rows:
                self.prune_commits += 1
                self.prune_rows += replaced_rows
                self.events.append(
                    {"request": len(self.request_chars), "kind": "prune", "rows": replaced_rows,
                     "chars_before": before, "chars_after": sum(len(_wire(m)) for m in out)}
                )
            elif out is not messages:
                self.compactions += 1
                self.overflow_compactions += 1
                self.compactions_shrinking += len(out) < len(messages)
                self.events.append(
                    {"request": len(self.request_chars), "kind": "overflow_compress", "messages_before": len(messages),
                     "messages_after": len(out), "chars_before": before, "chars_after": sum(len(_wire(m)) for m in out)}
                )
            else:
                self.events.append({"request": len(self.request_chars), "kind": "overflow_compress_noop"})
            messages = out
            new_tokens = self._estimate(messages)
            shrank = len(messages) < original_len or (new_tokens > 0 and new_tokens < original_tokens * 0.95)
            if not shrank:
                self._fail_turn("compression_exhausted")
                return messages, sent
            if self.clock is not None:
                self.clock.advance(OVERFLOW_RETRY_PAUSE_SECONDS)
            sent = self._select(messages)

    # -- one model request ----------------------------------------------------------------------
    def request(self, messages: list[dict]) -> list[dict]:
        """One scripted request slot: preflight (may compact the persisted transcript), then send. Returns the
        persisted transcript.

        Realistic mode: a request over the window is rejected (not billed) and recovered as Hermes does; when the
        turn fails, this and the turn's remaining requests are not sent at all. The virtual clock advances by
        ``seconds_per_request`` for EVERY slot, sent, rejected or skipped, so it is a function of the script's
        position and never of the engine: a failed turn still takes the time of the requests it would have made
        (and the user's retry), otherwise a session stuck behind a 300 s backoff would never see it lapse.
        """
        self.request_slots += 1
        before = copy.deepcopy(messages)
        identities = tuple(map(id, messages))
        recorded_mutations = len(self.input_mutations)
        try:
            return self._request(messages)
        finally:
            # Gates and usage callbacks can retain references to earlier inputs
            # without receiving them as an explicit argument.
            if (messages != before or tuple(map(id, messages)) != identities) and (
                len(self.input_mutations) == recorded_mutations
            ):
                self.input_mutations.append(f"slot {self.request_slots}: request callback")
            if self.clock is not None:
                self.clock.advance(self.clock.seconds_per_request)

    def _request(self, messages: list[dict]) -> list[dict]:
        if self.turn_failed:
            return messages  # the failed turn already ended; Hermes would not call the model again
        before = messages
        messages = self.preflight(messages, after_tools=bool(messages) and messages[-1].get("role") == "tool")
        sent = self._select(messages)
        if self.realistic:
            messages, sent = self._recover_overflow(messages, sent)
        self._check_stability(messages, committed=messages is not before)
        if self.turn_failed:
            return messages
        sent_tokens = self._estimate(sent) + self._overhead_tokens
        self.max_sent_tokens = max(self.max_sent_tokens, sent_tokens)
        self.max_attempted_tokens = max(self.max_attempted_tokens, sent_tokens)
        if sent_tokens > self.window:
            self.requests_over_window += 1
        schema_wire = self._schema_wire
        if getattr(self.engine, "replay_lazy_tool", False):     # the engine's tool is in the request only once it is needed
            from hermes_tameru_plugin.lazy_tool import reveal_needed
            schema_wire = self._base_wire + (self._extra_wire if reveal_needed(self.engine) else "")
        wire = [schema_wire, *(_wire(m) for m in sent)]
        total = sum(len(w) + 1 for w in wire)
        if self.price_log is not None:
            self.last_sent_roles = [m.get("role") for m in sent]
        if self._prev_wire is None:
            lcp = 0
        else:
            lcp = 0
            for a, b in zip(self._prev_wire, wire):
                if a == b:
                    lcp += len(a) + 1
                else:
                    lcp += _common_prefix_len(a, b)
                    break
            lcp = min(lcp, self._prev_total, total)
        if self.price_log is not None:
            self.price_log["requests"].append(_price_entry(wire, total, lcp, self, sent_tokens))
        expired = (self.cache_ttl_s is not None and self.clock is not None and self._last_sent_at is not None
                   and self.clock.elapsed - self._last_sent_at > self.cache_ttl_s)
        if expired:         # the provider dropped the prefix while nobody was asking: everything is written again
            lcp = 0
            self.cache_expiries += 1
        if self.clock is not None:
            self._last_sent_at = self.clock.elapsed
        new_chars = total - lcp
        self.cost_x100 += round(CACHE_READ * 100) * lcp + round(CACHE_WRITE * 100) * new_chars
        self.cost_uncached += 100 * total
        invalidated = (self._prev_total - lcp) if (self._prev_wire is not None and not expired) else 0
        if invalidated > 0:
            self.prefix_breaks += 1
        self.request_chars.append(total)
        self.cached_chars.append(lcp)
        self.invalidated_chars.append(invalidated)
        for v in pairing_violations(sent):
            self.violations.append(f"request {len(self.request_chars)}: {v}")
        self._prev_wire, self._prev_total = wire, total
        self.last_request = copy.deepcopy(sent)
        if self.request_log is not None:
            self.request_log.append({"n": len(self.request_chars), "messages": self.last_request, "tool_block_chars": len(schema_wire)})
        # provider usage for this request (rough tokens + overhead), fed back like Hermes does
        prompt_tokens = sent_tokens
        self.last_usage = {"prompt_tokens": prompt_tokens, "completion_tokens": 120, "total_tokens": prompt_tokens + 120}
        # Hermes (turn_usage): a provider-confirmed recovery re-arms the turn's compression budget
        compaction_pending = bool(getattr(self.engine, "_verify_compaction_cleared_threshold", False))
        self.engine.update_from_response(dict(self.last_usage))
        threshold = int(getattr(self.engine, "threshold_tokens", 0) or 0)
        if self.realistic and self.turn_attempts and compaction_pending and 0 < prompt_tokens < threshold:
            self.turn_attempts = 0
        return messages


def _price_entry(wire: list[str], total: int, lcp: int, sess: "_Session", sent_tokens: int) -> list:
    """One request of the pricing ledger. Breakpoints follow Hermes' legacy Anthropic layout (``agent/prompt_caching.py``,
    system-and-3): the end of the system message and the ends of the last three non-system messages, as character positions
    in the replay's wire (tool block first, one separator character after every part)."""
    ends, at = [], 0
    for part in wire:
        at += len(part) + 1
        ends.append(at)
    sent = sess.last_sent_roles
    system_end = [ends[1]] if len(ends) > 1 and sent and sent[0] == "system" else []
    others = [ends[i + 1] for i, role in enumerate(sent) if role != "system"][-3:]
    when = round(sess.clock.elapsed, 3) if sess.clock is not None else None
    return [total, lcp, when, int(sent_tokens), getattr(sess, "user_turns", 0), system_end + others]


def _assistant_with_calls(say: str, steps, ids: list[str]) -> dict:
    return {
        "role": "assistant",
        "content": say,
        "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": s.name, "arguments": json.dumps(s.args, ensure_ascii=False)}}
            for cid, s in zip(ids, steps)
        ],
    }


def _tool_row(cid: str, step) -> dict:
    return {"role": "tool", "name": step.name, "tool_name": step.name, "content": step.result, "tool_call_id": cid}


@contextmanager
def _isolated_replay_pruned_archives():
    """Run one replay in its own throwaway Hermes home so prune archives cannot collide.

    A sequential or concurrent replay must never rename, delete, or otherwise depend on files in the caller's
    canonical ``cache/pruned`` directory. Hermes' context-local home override gives this run a unique fixed-width
    home while keeping archive paths semantically canonical (``cache/pruned/<name>`` inside that home). The base
    home's configuration is copied, never mutated; setup failure happens before anything is moved or deleted, and
    cleanup removes only this run's unique directory.
    """
    try:
        import shutil

        import hermes_constants
    except ImportError:
        yield
        return
    base_home = hermes_constants.get_hermes_home()
    run_home = base_home / ".replay-runs" / uuid.uuid4().hex
    preserve_run = bool(os.environ.get("TAMERU_EVAL_HERMES_HOME", "").strip()) or (
        os.environ.get("TAMERU_EVAL_KEEP_HERMES_HOME", "").strip() == "1"
    )
    token = None
    try:
        # Setup lives inside the cleanup scope: a copy or activation failure still removes the partial run directory.
        run_home.mkdir(parents=True, exist_ok=False)
        config = base_home / "config.yaml"
        if config.is_file():
            shutil.copy2(config, run_home / "config.yaml")
        token = hermes_constants.set_hermes_home_override(run_home)
        yield run_home
    finally:
        if token is not None:
            hermes_constants.reset_hermes_home_override(token)
        if not preserve_run:
            shutil.rmtree(run_home, ignore_errors=True)
            try:
                run_home.parent.rmdir()
            except OSError:
                pass


def run_session(
    engine_factory: Callable[[], Any], *, turns: int | None = None, seed: int = 0, keep_final_request: bool = False,
    context_length: int = CONTEXT_LENGTH, scenario: str = DEFAULT_SCENARIO, realistic: bool = True,
    seconds_per_request: float = SECONDS_PER_REQUEST, max_compression_attempts: int = MAX_COMPRESSION_ATTEMPTS,
    cache_ttl_s: float | None = None, idle_seconds: Callable[[int], float] | None = None,
    request_log: list | None = None,
    summarizer_factory: Callable[[], FakeSummarizer] | None = None,
    script_transform: Callable[[Scenario, int], Scenario] | None = None,
    price_log: bool = False,
) -> dict:
    """Replay the scripted session against ``engine_factory()`` and return the metrics.

    ``scenario`` names the script (``scenario_registry``; ``default`` is the original 30-turn session) and
    ``turns`` cuts it short (``None``: its natural length).

    ``realistic`` (default) runs the session on a simulated clock (``seconds_per_request`` virtual seconds per model
    request, so Hermes' wall-clock backoffs lapse as they would live) with the context-overflow path: a request whose
    estimate exceeds ``context_length`` is rejected, never billed, and recovered like ``agent/turn_overflow.py`` does
    (up to ``max_compression_attempts`` compressions per turn). A turn that cannot be recovered FAILS: the model is
    not called again for the rest of that turn, but the script's own rows (the assistant's tool calls, the tool
    results, its final reply) are still appended, so every engine ends with the same conversation content and the
    next user turn tries again against the grown transcript. If the closing question fails, its retention
    measurements are unavailable; an earlier request cannot stand in for it. ``realistic=False`` uses a real
    clock and sends and bills any request size.

    Returns ``{"meta", "metrics", "series", "timing"[, "final_request"]}``. ``metrics`` and ``series`` are
    fully deterministic for a given (engine, turns, seed); ``timing`` is wall-clock and is not.
    ``price_log=True`` adds ``"price_log"`` (the pricing ledger, see ``_Session``); nothing else changes.
    """
    with _isolated_replay_pruned_archives():
        spec = get_spec(scenario)
        turns = spec.turns if turns is None else turns
        script = spec.build(seed, turns)
        if script_transform is not None:        # e.g. protocol3.structural_variant: a different session with the same facts
            script = script_transform(script, seed)
        clock = VirtualClock(seconds_per_request) if realistic else None
        with simulated_clock(clock) if clock is not None else nullcontext():  # the engine is built on the clock it runs on
            engine = engine_factory()
            prepare_engine(engine, context_length)
            sess = _Session(
                engine, script, realistic=realistic, clock=clock, context_length=context_length,
                max_compression_attempts=max_compression_attempts, cache_ttl_s=cache_ttl_s, idle_seconds=idle_seconds,
                request_log=request_log, price_log={"requests": [], "summaries": []} if price_log else None,
            )
            summarizer, final = _play(sess, script, seed, summarizer_factory)
        result = _result(sess, summarizer, final, script, engine, turns, seed, context_length, scenario, realistic,
                         seconds_per_request, keep_final_request)
        if price_log:
            result["price_log"] = sess.price_log
        return result


def _attach_note(engine: Any, messages: list[dict]) -> None:
    """Append the per-turn note of the plugin's ``pre_llm_call`` hook to the new user message, the way Hermes does
    (``content + "\\n\\n" + context``; the message is stored, so every later request replays it).

    Only engines built for the as-shipped comparison (``replay_runs_note``) get it, so the older arms and their saved
    baselines measure exactly what they always did."""
    note_for = getattr(engine, "manifest_for_turn", None)
    if not callable(note_for) or not getattr(engine, "replay_runs_note", False):
        return
    note = note_for(messages)
    if note:
        messages[-1] = dict(messages[-1], content=f"{messages[-1]['content']}\n\n{note}")


def _play(sess: _Session, script: Scenario, seed: int,
          summarizer_factory: Callable[[], FakeSummarizer] | None = None) -> tuple[FakeSummarizer, list[dict] | None]:
    """Drive the script through ``sess``; returns the summarizer and the final request.

    ``summarizer_factory`` swaps the stand-in for the summary call (default: the crude ``FakeSummarizer``)."""
    summarizer = summarizer_factory() if summarizer_factory is not None else FakeSummarizer()
    call_counter = 0

    def new_call_id() -> str:
        nonlocal call_counter
        call_counter += 1
        return f"call_{seed:02d}{call_counter:06d}"

    messages: list[dict] = [{"role": "system", "content": script.system_prompt}]
    call_llm: Any = summarizer
    if sess.price_log is not None:          # the pricing ledger records each summary call's input and output size
        def call_llm(**kwargs: Any) -> dict:
            before = (summarizer.input_chars, summarizer.output_chars)
            try:
                return summarizer(**kwargs)
            finally:
                sess.price_log["summaries"].append([summarizer.input_chars - before[0], summarizer.output_chars - before[1]])
    with patched_summary_llm(call_llm):
        for turn in script.turns:
            messages.append({"role": "user", "content": turn.user})
            sess.begin_turn()
            _attach_note(sess.engine, messages)
            for rnd in turn.rounds:
                messages = sess.request(messages)
                ids = [new_call_id() for _ in rnd.steps]
                messages.append(_assistant_with_calls(rnd.say, rnd.steps, ids))
                for cid, st in zip(ids, rnd.steps):
                    messages.append(_tool_row(cid, st))
            messages = sess.request(messages)
            messages.append({"role": "assistant", "content": turn.final})
            if not sess.turn_failed:
                sess.turn_complete(messages)
        messages.append({"role": "user", "content": script.final_question})
        sess.begin_turn()
        _attach_note(sess.engine, messages)
        sent_before = len(sess.request_chars)
        messages = sess.request(messages)
        sess.closing_request_slot = sess.request_slots
        if len(sess.request_chars) > sent_before:
            sess.closing_request_number = len(sess.request_chars)  # one-based
    return summarizer, sess.last_request if sess.closing_request_number is not None else None


def _hermes_source() -> dict:
    """Report the imported checkout, never a historical constant or an enclosing repo."""
    module = sys.modules.get("agent.context_compressor")
    filename = getattr(module, "__file__", None)
    unknown = {"hermes_pin": None, "hermes_source_dirty": None}
    if filename is None:
        return unknown
    root = Path(filename).resolve().parents[1]
    if not (root / ".git").exists():
        return unknown
    try:
        revision = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return unknown
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        return unknown
    return {"hermes_pin": revision, "hermes_source_dirty": bool(status.strip())}


_PIN_GENERATION: bool | None = None


def hermes_is_pin() -> bool:
    """True when the imported Hermes checkout is exactly ``HERMES_PIN``, the recorded baseline generation.

    The ``KNOWN_LOSSES`` tables are measured on the pin; current main drifts, so the replay tests resolve
    strict ``xfail`` marks per generation through this.
    """
    global _PIN_GENERATION
    if _PIN_GENERATION is None:
        revision = _hermes_source().get("hermes_pin")
        marker = Path(__file__).resolve().parents[2] / "HERMES_PIN"
        try:
            _PIN_GENERATION = bool(revision) and marker.read_text(encoding="utf-8").strip() == revision
        except OSError:
            _PIN_GENERATION = False
    return _PIN_GENERATION


def _result(
    sess: _Session, summarizer: FakeSummarizer, final: list[dict] | None, script: Scenario, engine: Any, turns: int, seed: int,
    context_length: int, scenario: str, realistic: bool, seconds_per_request: float, keep_final_request: bool,
) -> dict:
    observed = final is not None
    final_text = visible_text(final or [])

    # ---- gold retention -----------------------------------------------------------------------
    by_cat: dict[str, dict] = {}
    for cat in CATEGORIES:
        facts = [g for g in script.gold if g.category == cat]
        kept = [g.id for g in facts if g.needle in final_text]
        by_cat[cat] = {
            "total": len(facts),
            "retained": len(kept) if observed else None,
            "retained_ids": kept if observed else None,
            "retention": round(len(kept) / len(facts), 4) if observed and facts else None,
            "missing": [g.id for g in facts if g.needle not in final_text] if observed else None,
        }
    n_total = len(script.gold)
    n_kept = sum(1 for g in script.gold if g.needle in final_text)
    needed = [g for g in script.gold if g.needed]
    missing_needed = [g for g in needed if g.needle not in final_text]

    # ---- error fingerprints from the large incident log ---------------------------------------
    log_fps = set(error_fingerprints("\n".join(script.error_lines)))
    final_fps = set(error_fingerprints(_error_fingerprint_source(final_text)))
    kept_fps = log_fps & final_fps

    metrics = {
        "turns": turns,
        "requests": len(sess.request_chars),
        "request_slots": sess.request_slots,
        "closing_probe": {
            "sent": observed,
            "slot": sess.closing_request_slot,
            "sent_request_number": sess.closing_request_number,
            "failure_reason": sess.failure_reasons[-1] if not observed and sess.failure_reasons else None,
        },
        "context_length": context_length,
        "threshold_tokens": int(getattr(engine, "threshold_tokens", 0) or 0),
        "input_chars_total": sum(sess.request_chars),
        "input_chars_max": max(sess.request_chars, default=0),
        "input_chars_final": sess.request_chars[-1] if observed and sess.request_chars else None,
        "schema_chars_per_request": sess.schema_chars,
        "cost_cache_priced": sess.cost_x100 / 100,
        "cost_uncached": sess.cost_uncached / 100,
        "cost_ratio_vs_uncached": round(sess.cost_x100 / sess.cost_uncached, 6) if sess.cost_uncached else None,
        "cost_auxiliary_input": summarizer.input_chars,  # cold 1x; no auxiliary cache claim
        "total_simulated_input_cost": sess.cost_x100 / 100 + summarizer.input_chars,
        "cached_chars_total": sum(sess.cached_chars),
        "compress_calls": sess.compress_calls,
        "compactions": sess.compactions,
        "compactions_shrinking": sess.compactions_shrinking,
        "summary_llm_calls": summarizer.calls,
        "summary_unparsed_prompts": summarizer.unparsed,
        "summary_prompt_chars": summarizer.prompt_chars,
        "prune_calls": sess.prune_calls,
        "prune_commits": sess.prune_commits,
        "prune_rows_demoted": sess.prune_rows,
        "prefix_invalidated_chars": sum(sess.invalidated_chars),
        "prefix_break_events": sess.prefix_breaks,
        "messages_final": len(final) if observed else None,
        "overflow_errors": sess.overflow_errors,
        "overflow_compactions": sess.overflow_compactions,
        "failed_turns": sess.failed_turns,
        "failed_turn_reasons": list(sess.failure_reasons),
        "requests_over_window": sess.requests_over_window,
        "max_request_window_ratio": round(sess.max_sent_tokens / context_length, 4),
        "max_attempted_window_ratio": round(sess.max_attempted_tokens / context_length, 4),
        "gold": {
            "observed": observed,
            "total": n_total,
            "retained": n_kept if observed else None,
            "retained_ids": [g.id for g in script.gold if g.needle in final_text] if observed else None,
            "retention": round(n_kept / n_total, 4) if observed and n_total else None,
            "by_category": by_cat,
        },
        "error_fingerprints": {
            "observed": observed,
            "total": len(log_fps),
            "retained": len(kept_fps) if observed else None,
            "retained_ids": sorted(kept_fps) if observed else None,
            "retention": round(len(kept_fps) / len(log_fps), 4) if observed and log_fps else None,
        },
        "refetch": {
            "observed": observed,
            "needed_facts": len(needed),
            "missing_needed_facts": len(missing_needed) if observed else None,
            "refetch_rate": round(len(missing_needed) / len(needed), 4) if observed and needed else None,
            "missing_ids": [g.id for g in missing_needed] if observed else None,
            "refetch_opportunities": len({g.call_key for g in missing_needed if g.call_key}) if observed else None,
        },
        "pairing": {"requests_checked": len(sess.request_chars), "violations": len(sess.violations),
                    "details": sess.violations[:10]},
        "byte_stability": {"requests_checked": len(sess.request_chars), "rewrites_outside_commits": len(sess.rewrites),
                           "details": sess.rewrites[:10],
                           "input_mutations": len(sess.input_mutations),
                           "input_mutation_details": sess.input_mutations[:10]},
    }
    if sess.cache_ttl_s is not None:     # only when asked for, so the saved baselines (compared whole) keep their shape
        metrics["cache_ttl_s"] = sess.cache_ttl_s
        metrics["cache_expiries"] = sess.cache_expiries
    series = {
        "request_chars": sess.request_chars,
        "cached_chars": sess.cached_chars,
        "invalidated_chars": sess.invalidated_chars,
        "events": sess.events,
    }
    meta = {"protocol_version": PROTOCOL_VERSION,
            "accounting_source": "simulated usage from rough message and schema estimates",
            "engine": type(engine).__name__, "engine_name": getattr(engine, "name", None), "seed": seed,
            "turns": turns, **_hermes_source()}
    meta["realistic"] = realistic
    if realistic:
        meta["seconds_per_request"] = seconds_per_request
    if scenario != DEFAULT_SCENARIO:
        meta["scenario"] = scenario
    result = {
        "meta": meta,
        "metrics": metrics,
        "series": series,
        "timing": {
            "engine_seconds": round(sess.engine_seconds, 3),
            "by_op": {k: round(v, 3) for k, v in sess.engine_seconds_by_op.items()},
        },
    }
    if keep_final_request:
        result["final_request"] = final
    return result


def deterministic_part(result: dict) -> dict:
    """The comparable (non-timing) part of a ``run_session`` result."""
    return {"metrics": result["metrics"], "series": result["series"]}


