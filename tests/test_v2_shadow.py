"""``v2_shadow``: the opt-in recorder that watches real requests for the vendored v2 engine.

Off unless ``v2_shadow_log`` names a file; when on, ``observe_request`` hands each main request
to a background thread that prices three transcripts (``sent``/``full``/``v2``) and writes
content-free JSONL. These tests run the REAL vendored ``tameru_v2`` engine — the same tree the
shadow would use — so every number asserted here is what a live shadow run would record.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from engine_support import make_engine
from hermes_tameru_plugin import v2_shadow as v2_shadow_module
from hermes_tameru_plugin.activity import SessionRegistry
from hermes_tameru_plugin.render import RenderStats, build_header, is_tameru_rendered, make_ref
from hermes_tameru_plugin.tameru_v2 import api as v2_api
from hermes_tameru_plugin.v2_bridge import HermesV2Bridge
from hermes_tameru_plugin.v2_shadow import V2Shadow, shadow_for

REPO = Path(__file__).resolve().parents[1]
SCHEMA = "tameru.hermes-v2-shadow/1"


@pytest.fixture
def tmp_path(log_root):
    """Logs may only live under HERMES_HOME or the temp folder, and real Hermes moves the latter away from pytest's own."""
    return log_root


def _log(tmp_path: Path, name: str = "shadow.jsonl") -> Path:
    return tmp_path / name


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _shadow(path: Path, **kwargs) -> V2Shadow:
    return V2Shadow(str(path), api_module=v2_api, **kwargs)


def _engine(session_id: str = "s1"):
    engine = make_engine()
    engine.bind_session_state(session_db=None, session_id=session_id)
    return engine


def _observe(engine, messages, *, session_id: str = "s1", model: str = "m", provider: str = "p",
             retry_count: int = 0):
    engine._activity_registry.observe_request(
        session_id=session_id, request_messages=messages, model=model, provider=provider,
        started_at=1.0, retry_count=retry_count)


def _big(n: int = 300, tag: str = "worker") -> str:
    """Log-shaped tool output the v2 compressor folds to a fraction of its size."""
    return "\n".join(
        f"2024-01-01T00:{i // 60:02d}:{i % 60:02d}Z INFO {tag} req-{i} handled in {i % 89}ms cache=hit retry=0"
        for i in range(n))


def _chat(tool_text: str | None, tail: list[dict] | None = None,
          call_id: str = "call_1") -> list[dict]:
    """A chat-completions transcript; ``tail=None`` ends on the unread tool result."""
    msgs = [
        {"role": "system", "content": "You are an engineer."},
        {"role": "user", "content": "run the test suite"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": "terminal", "arguments": json.dumps({"command": "pytest -q"})}}]},
    ]
    if tool_text is not None:
        msgs.append({"role": "tool", "tool_call_id": call_id, "content": tool_text,
                     "tool_name": "terminal"})
    if tail is not None:
        msgs += tail
    return msgs


def _tokens(text: str) -> int:
    return v2_api.DEFAULT_TOKENIZER.count(text).value


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _priced(messages: list[dict]) -> list[tuple[str, str, str]]:
    return [p for p in v2_shadow_module.request_parts(messages) if p[2] is not None]


def _expected_reuse(current: list[str], previous: list[str]) -> int:
    """Tokens of the leading priced parts identical to ``previous``'s — the spec ``_price`` prices."""
    same = 0
    while same < min(len(current), len(previous)) and _sha(current[same]) == _sha(previous[same]):
        same += 1
    return sum(_tokens(t) for t in current[:same])


def _rendered_row(msg: dict, original: str, kept: str) -> str:
    """A row in the live engine's own rendered format (real ``make_ref``/``build_header``)."""
    ref = make_ref(msg, original)
    total_lines = original.count("\n") + 1
    kept_lines = kept.count("\n") + 1
    stats = RenderStats(
        kept_lines=kept_lines, total_lines=total_lines,
        kept_chars=len(kept), total_chars=len(original),
        omitted=(("repeated", total_lines - kept_lines),), rung="extract")
    return build_header("[terminal] ran pytest -q -> exit 1, 120 passed, 1 failed", stats, ref) + "\n" + kept


# ---------------------------------------------------------------- default: fully off


def test_default_registration_loads_no_v2_and_records_nothing(tmp_path):
    """Subprocess: with ``v2_shadow_log`` empty nothing v2 is imported and no thread or file appears."""
    home = tmp_path / "home"
    home.mkdir()
    # the ``agent`` package: the real checkout under real Hermes, else tests/hermes_stub
    agent_root = os.environ.get("HERMES_REPO_ROOT") or str(Path(__file__).parent / "hermes_stub")
    script = r'''
import json, sys, threading, time
sys.path.insert(0, __REPO__)
sys.path.insert(0, __AGENT__)
import hermes_tameru_plugin as plugin
captured = {}
class Ctx:
    plugin_id = "tameru"
    def get_config(self, name): raise LookupError(name)
    def register_context_engine(self, engine): captured["engine"] = engine
    def register_command(self, *a, **k): pass
    def post_message(self, text): pass
plugin.register(Ctx())
engine = captured["engine"]
engine.bind_session_state(session_db=None, session_id="s1")
registry = engine._activity_registry
msgs = [{"role": "user", "content": "hi"}]
registry.observe_request(session_id="s1", request_messages=msgs, model="m", provider="p", started_at=1.0)
time.sleep(0.3)
v2_mods = sorted(m for m in sys.modules
                 if m.startswith("hermes_tameru_plugin.tameru_v2")
                 or m in ("hermes_tameru_plugin.v2_shadow", "hermes_tameru_plugin.v2_bridge"))
threads = [t.name for t in threading.enumerate() if "tameru" in t.name]
print(json.dumps({"v2_mods": v2_mods, "threads": threads,
                  "shadow": registry.v2_shadow is not None}))
'''.replace("__REPO__", json.dumps(str(REPO))).replace("__AGENT__", json.dumps(agent_root))
    env = {k: v for k, v in os.environ.items() if not k.startswith("TAMERU_")}
    env["HERMES_HOME"] = str(home)
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                         env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    verdict = json.loads(out.stdout.strip().splitlines()[-1])
    assert verdict == {"v2_mods": [], "threads": [], "shadow": False}
    assert not list(home.rglob("*.jsonl"))


# ---------------------------------------------------------------- the growing session


def test_growing_session_records_each_request_and_adopts_a_read_result(tmp_path):
    engine = _engine()
    log = _log(tmp_path)
    engine._activity_registry.v2_shadow = _shadow(log)
    big = _big()

    # request 1: the tool result is unread — no assistant answer follows it yet
    m1 = _chat(big, tail=None)
    before = copy.deepcopy(m1)
    _observe(engine, m1)
    assert m1 == before, "submit must never mutate the request"
    engine._activity_registry.v2_shadow.flush()
    (r1,) = _records(log)
    assert r1["event"] == "request" and r1["request"] == 0
    assert r1["tool_results"] == 1 and r1["pending"] == 0 and r1["decision"] == "nothing_new"
    assert r1["adopted"] == 0
    assert r1["sent_tokens"] == r1["full_tokens"] == r1["v2_tokens"]
    assert r1["sent_reused"] == 0

    # request 2: an assistant answer follows the result — it may now be offered to v2
    m2 = _chat(big, tail=[{"role": "assistant", "content": "done"}])
    before = copy.deepcopy(m2)
    _observe(engine, m2)
    assert m2 == before
    engine._activity_registry.v2_shadow.flush()
    records = _records(log)
    assert len(records) == 2, "one record per request"
    r2 = records[1]
    assert r2["tool_results"] == 1 and r2["pending"] == 1
    assert r2["decision"] == "compact" and r2["adopted"] == 1
    assert r2["full_tokens"] >= r2["v2_tokens"]
    assert r2["v2_tokens"] < r2["full_tokens"]
    # the transcript grew by one assistant part: everything before it is reusable
    priced1 = [p[2] for p in _priced(m1)]
    priced2 = [p[2] for p in _priced(m2)]
    assert r2["sent_reused"] == _expected_reuse(priced2, priced1)
    assert r2["sent_tokens"] == sum(_tokens(t) for t in priced2)

    # request 3: identical resend — v2's adopted version is what it would send now
    _observe(engine, m2)
    engine._activity_registry.v2_shadow.flush()
    r3 = _records(log)[2]
    assert r3["request"] == 2 and r3["decision"] == "nothing_new"
    assert r3["adopted"] == 1 and r3["v2_tokens"] == r2["v2_tokens"]
    assert r3["full_tokens"] == r2["full_tokens"]
    assert r3["sent_reused"] == r3["sent_tokens"], "an identical resend reuses its whole transcript"


@pytest.mark.parametrize("kind", ["cleared", "rendered"])
def test_a_row_replaced_by_a_stub_still_counts_its_original_as_full(tmp_path, kind):
    engine = _engine()
    log = _log(tmp_path)
    engine._activity_registry.v2_shadow = _shadow(log)
    big = _big()
    _observe(engine, _chat(big, tail=None))
    _observe(engine, _chat(big, tail=[{"role": "assistant", "content": "done"}]))
    engine._activity_registry.v2_shadow.flush()
    r_adopted = _records(log)[1]
    assert r_adopted["adopted"] == 1

    if kind == "cleared":
        stub = "[Old tool output cleared to save context space]"
        assert not is_tameru_rendered(stub)
    else:
        stub = _rendered_row({"role": "tool", "tool_call_id": "call_1"}, big, big.splitlines()[0])
        assert is_tameru_rendered(stub)

    _observe(engine, _chat(stub, tail=[{"role": "assistant", "content": "done"}]))
    engine._activity_registry.v2_shadow.flush()
    r = _records(log)[-1]
    assert r["sent_tokens"] < r_adopted["sent_tokens"], "the sent transcript really shrank"
    assert r["full_tokens"] == r_adopted["full_tokens"], "full still counts the original"
    assert r["v2_tokens"] == r_adopted["v2_tokens"], "v2 keeps its adopted version"


def test_a_row_first_seen_rendered_is_unseen_whole_and_priced_as_sent(tmp_path):
    engine = _engine("s-rendered")
    log = _log(tmp_path)
    engine._activity_registry.v2_shadow = _shadow(log)
    original = _big(50)
    stub = _rendered_row({"role": "tool", "tool_call_id": "call_9"}, original, original.splitlines()[0])
    assert is_tameru_rendered(stub)
    msgs = [
        {"role": "user", "content": "run the suite"},
        {"role": "assistant", "content": "calling"},
        {"role": "tool", "tool_call_id": "call_9", "content": stub, "tool_name": "terminal"},
        {"role": "assistant", "content": "done"},
    ]
    _observe(engine, msgs, session_id="s-rendered")
    engine._activity_registry.v2_shadow.flush()
    (r,) = _records(log)
    assert r["unseen_whole"] == 1 and r["tool_results"] == 1
    assert r["sent_tokens"] == r["full_tokens"] == r["v2_tokens"]
    priced = [p[2] for p in _priced(msgs)]
    assert r["sent_tokens"] == sum(_tokens(t) for t in priced)
    session = engine._activity_registry.v2_shadow._sessions["s-rendered"]
    assert "call_9" not in session.rows, "a rendered row is never registered as a whole original"


# ---------------------------------------------------------------- request shapes


def _anthropic(tool_text: str, call_id: str = "toolu_1") -> list[dict]:
    return [
        {"role": "user", "content": [{"type": "text", "text": "run the suite"}]},
        {"role": "assistant", "content": [
            {"type": "text", "text": "calling"},
            {"type": "tool_use", "id": call_id, "name": "terminal", "input": {"command": "pytest"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id, "content": tool_text}]},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]


def _responses(tool_text: str, call_id: str = "fc_1") -> list[dict]:
    return [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "run the suite"}]},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "calling"}]},
        {"type": "function_call_output", "call_id": call_id, "output": tool_text},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
    ]


_CHAT_TOOL_TEXT = _big(300)


def _chat_shape() -> list[dict]:
    """The chat shape yielding the same priced parts as ``_anthropic``/``_responses``."""
    return [
        {"role": "user", "content": "run the suite"},
        {"role": "assistant", "content": "calling"},
        {"role": "tool", "tool_call_id": "toolu_1", "content": _CHAT_TOOL_TEXT, "tool_name": "terminal"},
        {"role": "assistant", "content": "done"},
    ]


def test_anthropic_and_responses_shapes_price_the_same_tool_text(tmp_path):
    log = _log(tmp_path)
    shadow = _shadow(log)
    shapes = [("chat", _chat_shape()), ("anthropic", _anthropic(_CHAT_TOOL_TEXT)),
              ("responses", _responses(_CHAT_TOOL_TEXT))]
    texts = {name: [p[2] for p in v2_shadow_module.request_parts(msgs) if p[2] is not None]
             for name, msgs in shapes}
    assert texts["chat"] == texts["anthropic"] == texts["responses"]
    for _name, msgs in shapes:
        shadow.submit(session_id=f"s-{_name}", messages=msgs, model="m", provider="p")
    shadow.flush()
    chat_r, anthropic_r, responses_r = _records(log)
    for field in ("tool_results", "sent_tokens", "full_tokens", "v2_tokens",
                  "sent_reused", "full_reused", "v2_reused", "decision", "adopted"):
        assert anthropic_r[field] == chat_r[field], f"anthropic.{field}"
        assert responses_r[field] == chat_r[field], f"responses.{field}"
    # the unpriceable anthropic tool_use block is counted, not priced
    assert chat_r["unpriced_parts"] == 0
    assert anthropic_r["unpriced_parts"] == 1
    assert responses_r["unpriced_parts"] == 0


def test_an_image_block_is_counted_unpriced(tmp_path):
    log = _log(tmp_path)
    shadow = _shadow(log)
    msgs = [
        {"role": "user", "content": [
            {"type": "text", "text": "what is in this picture?"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGk="}}]},
        {"role": "assistant", "content": "a cat"},
    ]
    shadow.submit(session_id="s-img", messages=msgs, model="m", provider="p")
    shadow.flush()
    (r,) = _records(log)
    assert r["unpriced_parts"] == 1 and r["tool_results"] == 0


# ---------------------------------------------------------------- warm cache: keep_now and re-offer


def test_a_json_envelope_is_unwrapped_and_the_users_question_reaches_v2(tmp_path):
    """Hermes tools answer in JSON; v2 leaves a raw JSON row whole, so the text inside is what it must get."""
    rows = [f"{i}|2026-12-27T00:00:{i % 60:02d}Z INFO shard-0 worker-{i % 7} heartbeat ok seq={i:05d}" for i in range(220)]
    rows[90] = "91|2026-12-27T00:01:30Z ERROR shard-0 worker-3 connection refused by db-7 seq=00090"
    original = json.dumps({"content": chr(10).join(rows), "total_lines": 220, "truncated": False})
    msgs = _chat(original, [{"role": "assistant", "content": "read it"}])
    msgs[1]["content"] = "report any ERROR lines"
    shadow = _shadow(_log(tmp_path))
    shadow.submit(session_id="s1", messages=msgs, model="m", provider="p")
    shadow.flush()
    (record,) = _records(_log(tmp_path))
    assert (record["decision"], record["adopted"], record["refused"]) == ("compact", 1, 0)
    assert record["v2_tokens"] < record["full_tokens"] // 2
    short = shadow._sessions["s1"].rows["call_1"].short
    assert rows[90] in short and short.endswith('{"total_lines":220,"truncated":false}')


def test_warm_cache_small_gain_long_suffix_keeps_now_and_reoffers(tmp_path):
    """v2's planner declines a marginal change on a warm cache; the row is offered again next request."""
    log = _log(tmp_path)
    shadow = _shadow(log)
    # ~2 KB of mildly repetitive output: v2 shortens it, but the verified-prefix loss on a warm
    # cache outweighs the gain, and the long tail after the row is unshared either way.
    tool_text = "\n".join(
        f"2024-01-01 INFO batch item {i}: wrote {i * 7} rows to shard-{i % 4} elapsed={i % 31}ms ok"
        for i in range(30))
    tail = [{"role": "assistant", "content": "done"},
            {"role": "user", "content": "tail " + "z" * 6000}]
    unread = _chat(tool_text, tail=None)
    read = _chat(tool_text, tail=tail)
    kw = {"model": "m", "provider": "p", "cache_hit_rate": 95}
    shadow.submit(session_id="s-warm", messages=unread, **kw)
    shadow.submit(session_id="s-warm", messages=read, **kw)
    shadow.submit(session_id="s-warm", messages=read, **kw)
    shadow.flush()
    r0, r1, r2 = _records(log)
    assert (r0["decision"], r0["pending"], r0["adopted"]) == ("nothing_new", 0, 0)
    assert (r1["decision"], r1["pending"], r1["adopted"]) == ("keep_now", 1, 0)
    assert (r2["decision"], r2["pending"], r2["adopted"]) == ("keep_now", 1, 0), \
        "a declined row is offered again on the next request"
    assert r1["sent_tokens"] == r1["full_tokens"] == r1["v2_tokens"]
    assert r1["proposed_tokens"] is not None and r1["proposed_tokens"] < r1["v2_tokens"]
    assert r2["cache"] == "warm" and r2["cache_hit_rate"] == 95


def test_reused_and_token_numbers_match_a_hand_count(tmp_path):
    """One record's ``*_tokens``/``*_reused`` recomputed from the public tokenizer, not ``_price``."""
    log = _log(tmp_path)
    shadow = _shadow(log)
    big = _big()
    m1 = _chat(big, tail=None)
    m2 = _chat(big, tail=[{"role": "assistant", "content": "done"}])
    m3 = _chat(big, tail=[{"role": "assistant", "content": "done"},
                          {"role": "user", "content": "one more thing"},
                          {"role": "assistant", "content": "ok"}])
    for m in (m1, m2, m3):
        shadow.submit(session_id="s-hand", messages=m, model="m", provider="p")
    shadow.flush()
    r2 = _records(log)[1]
    priced2 = [p[2] for p in _priced(m2)]
    priced1 = [p[2] for p in _priced(m1)]
    # sent: what Hermes really sent
    assert r2["sent_tokens"] == sum(_tokens(t) for t in priced2)
    assert r2["sent_reused"] == _expected_reuse(priced2, priced1)
    # full: every whole original restored — identical texts here, so identical numbers
    assert r2["full_tokens"] == r2["sent_tokens"]
    # v2 after compact: the adopted short replaces the tool row; recompute by hand
    session = shadow._sessions["s-hand"]
    row = session.rows["call_1"]
    assert row.adopted and row.short is not None
    v2_texts = [row.short if p[0] == "tool" and p[1] == "call_1" else p[2] for p in _priced(m2)]
    assert r2["v2_tokens"] == sum(_tokens(t) for t in v2_texts)


# ---------------------------------------------------------------- content-free log


def test_the_log_carries_counts_and_hashes_never_message_text(tmp_path):
    cred = "sk-" + "Q7z9" * 6                     # assembled at runtime: matches the engine's secret pattern
    sid = "sess-canary-δ-12345"
    engine = _engine(sid)
    log = _log(tmp_path)
    engine._activity_registry.v2_shadow = _shadow(log)
    msgs = [
        {"role": "system", "content": "SYS-CANARY-alpha-1"},
        {"role": "user", "content": "USER-CANARY-beta-2"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call_c", "type": "function",
            "function": {"name": "terminal",
                         "arguments": json.dumps({"command": "echo ARGS-CANARY-gamma-3 " + cred})}}]},
        {"role": "tool", "tool_call_id": "call_c",
         "content": "TOOL-CANARY-delta-4 " + cred + "\n" + "x" * 600, "tool_name": "terminal"},
        {"role": "assistant", "content": "done"},
    ]
    _observe(engine, msgs, session_id=sid)
    engine._activity_registry.v2_shadow.flush()
    text = log.read_text(encoding="utf-8")
    for canary in ("SYS-CANARY-alpha-1", "USER-CANARY-beta-2", "ARGS-CANARY-gamma-3",
                   "TOOL-CANARY-delta-4", cred, sid):
        assert canary not in text
    (r,) = _records(log)
    assert r["session"] == _sha(sid)[:16] and r["session"] != sid


# ---------------------------------------------------------------- bridge.shorten


def _bridge(**kwargs) -> HermesV2Bridge:
    return HermesV2Bridge(api_module=v2_api, provider="p", model="m",
                          session_id="s-shorten", budget_tokens=1 << 30, **kwargs)


def test_shorten_returns_none_when_the_stored_original_was_redacted():
    cred = "sk-" + "A1b2" * 6
    text = "\n".join(f"2024-01-01 INFO worker heartbeat ok api_key={cred}" for _ in range(200))
    assert _bridge().shorten(text) is None, "the store redacts the credential; restore cannot match"


def test_shorten_returns_none_when_the_result_is_not_smaller():
    text = "\n".join(f"unique-{i}-" + "q" * 30 for i in range(20))
    assert _bridge().shorten(text) is None


def test_shorten_returns_none_on_a_raising_session():
    bridge = _bridge()
    bridge._session = types.SimpleNamespace(step=lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert bridge.shorten(_big(50)) is None
    fallback = HermesV2Bridge(api_module=types.ModuleType("empty.api"))
    assert fallback.mode == "v1_fallback" and fallback.shorten(_big(50)) is None


def test_plan_request_leaves_no_pending_proposals():
    bridge = _bridge()
    out = bridge.plan_request(
        "evt-1", cache_state="cold",
        keep=(_sha("keep"), 1000, 500), compact=(_sha("compact"), 400, 100))
    assert out in ("keep_now", "compact")
    assert bridge.status().pending_proposals == 0


# ---------------------------------------------------------------- broken v2


def _chat_msgs() -> list[dict]:
    return _chat(_big(50), tail=[{"role": "assistant", "content": "done"}])


def test_missing_v2_symbols_emit_one_unavailable_record_then_off(tmp_path):
    broken = types.ModuleType("broken.api")
    broken.ContextSession = object                     # only one of the required symbols
    log = _log(tmp_path)
    shadow = V2Shadow(str(log), api_module=broken)
    for _ in range(3):
        shadow.submit(session_id="s1", messages=_chat_msgs(), model="m", provider="p")
    shadow.flush()
    records = _records(log)
    assert [r["event"] for r in records] == ["unavailable"]
    assert shadow._off is True


def test_v2_import_failure_emits_one_unavailable_record_then_off(tmp_path, monkeypatch):
    import hermes_tameru_plugin.tameru_v2 as tameru_v2_pkg

    log = _log(tmp_path)
    shadow = V2Shadow(str(log))                        # api_module=None: imports .tameru_v2.api lazily
    monkeypatch.delattr(tameru_v2_pkg, "api", raising=False)
    monkeypatch.setitem(sys.modules, "hermes_tameru_plugin.tameru_v2.api", None)
    shadow.submit(session_id="s1", messages=_chat_msgs(), model="m", provider="p")
    shadow.submit(session_id="s1", messages=_chat_msgs(), model="m", provider="p")
    shadow.flush()
    records = _records(log)
    assert [r["event"] for r in records] == ["unavailable"]
    assert shadow._off is True


def test_a_raising_v2_step_never_reaches_the_request_and_is_counted_refused(tmp_path):
    api2 = types.ModuleType("raising.api")
    api2.__dict__.update(vars(v2_api))

    class _RaisingSession(v2_api.ContextSession):
        def step(self, **kwargs):
            raise RuntimeError("v2 exploded")

    api2.ContextSession = _RaisingSession
    log = _log(tmp_path)
    shadow = V2Shadow(str(log), api_module=api2)
    msgs = _chat_msgs()
    before = copy.deepcopy(msgs)
    for _ in range(2):
        shadow.submit(session_id="s1", messages=msgs, model="m", provider="p")
    shadow.flush()
    assert msgs == before
    records = _records(log)
    assert len(records) == 2, "records keep flowing; the failure is per-observation"
    assert all(r["event"] == "request" and r["refused"] >= 1 for r in records)
    assert all(r["errors"] == 0 for r in records)


# ---------------------------------------------------------------- slow v2: never blocks submit


def test_slow_v2_never_blocks_submit_and_queue_overflow_is_counted(tmp_path):
    entered = threading.Event()
    gate = threading.Event()
    api2 = types.ModuleType("slow.api")
    api2.__dict__.update(vars(v2_api))

    class _SlowSession(v2_api.ContextSession):
        def step(self, **kwargs):
            entered.set()
            assert gate.wait(30)
            return super().step(**kwargs)

    api2.ContextSession = _SlowSession
    log = _log(tmp_path)
    shadow = V2Shadow(str(log), api_module=api2)
    msgs = _chat(_big(60), tail=[{"role": "assistant", "content": "done"}])
    latencies = []
    shadow.submit(session_id="s-slow", messages=msgs, model="m", provider="p")
    assert entered.wait(10), "the worker reached the blocked step"
    for _ in range(19):
        start = time.perf_counter()
        shadow.submit(session_id="s-slow", messages=msgs, model="m", provider="p")
        latencies.append(time.perf_counter() - start)
    assert max(latencies) < 0.05, f"submit blocked: {max(latencies):.3f}s"
    gate.set()
    shadow.flush()
    records = _records(log)
    # queue holds 4 while the first observation is in flight: 19 - 4 = 15 drops, counted on the records
    assert records and records[-1]["dropped"] == 15
    # the deepcopy contract: registries and shadows share the live instance
    registry = SessionRegistry()
    registry.v2_shadow = shadow
    assert copy.deepcopy(shadow) is shadow
    assert copy.deepcopy(registry) is registry
    assert copy.deepcopy(registry).v2_shadow is shadow


# ---------------------------------------------------------------- session bookkeeping


def test_model_switch_keeps_recording(tmp_path):
    log = _log(tmp_path)
    shadow = _shadow(log)
    msgs = _chat(_big(60), tail=[{"role": "assistant", "content": "done"}])
    shadow.submit(session_id="s-sw", messages=msgs, model="m1", provider="p")
    shadow.submit(session_id="s-sw", messages=msgs, model="m2", provider="p")
    shadow.flush()
    r0, r1 = _records(log)
    assert r0["model"] == "m1" and r1["model"] == "m2"
    assert r0["request"] == 0 and r1["request"] == 1


def test_more_than_max_sessions_evicts_the_oldest(tmp_path):
    log = _log(tmp_path)
    shadow = _shadow(log)
    msgs = _chat(_big(30), tail=[{"role": "assistant", "content": "done"}])
    for i in range(v2_shadow_module.MAX_SESSIONS + 1):
        shadow.submit(session_id=f"s-{i}", messages=msgs, model="m", provider="p")
        shadow.flush()                     # drain between submits so the bounded queue never drops one
    assert len(shadow._sessions) == v2_shadow_module.MAX_SESSIONS
    assert "s-0" not in shadow._sessions and f"s-{v2_shadow_module.MAX_SESSIONS}" in shadow._sessions


def test_rows_hermes_dropped_are_forgotten(tmp_path):
    log = _log(tmp_path)
    shadow = _shadow(log)
    with_row = _chat(_big(60), tail=[{"role": "assistant", "content": "done"}])
    without = [m for m in with_row if m.get("tool_call_id") != "call_1"]
    shadow.submit(session_id="s-drop", messages=with_row, model="m", provider="p")
    shadow.submit(session_id="s-drop", messages=without, model="m", provider="p")
    shadow.flush()
    session = shadow._sessions["s-drop"]
    assert "call_1" not in session.rows
    # and if the row comes back it is a fresh whole original again
    shadow.submit(session_id="s-drop", messages=with_row, model="m", provider="p")
    shadow.flush()
    assert "call_1" in shadow._sessions["s-drop"].rows


# ---------------------------------------------------------------- configuration


def test_shadow_for_refuses_paths_outside_the_allowed_roots(tmp_path):
    assert shadow_for("") is None
    assert shadow_for(str(REPO / "shadow.jsonl")) is None          # the checkout is not a log root
    assert shadow_for("\\\\server\\share\\shadow.jsonl") is None    # UNC
    assert shadow_for("C:\\Windows\\Temp\\shadow.jsonl") is None
    ok = shadow_for(str(tmp_path / "shadow.jsonl"))
    assert isinstance(ok, V2Shadow) and ok.log_path == str(tmp_path / "shadow.jsonl")


def test_retry_count_requests_are_not_observed(tmp_path):
    engine = _engine()
    spy = types.SimpleNamespace(calls=[], submit=lambda **kw: spy.calls.append(kw))
    engine._activity_registry.v2_shadow = spy
    msgs = _chat(_big(30), tail=[{"role": "assistant", "content": "done"}])
    _observe(engine, msgs, retry_count=1)
    assert spy.calls == []
    _observe(engine, msgs, retry_count=0)
    assert len(spy.calls) == 1
    call = spy.calls[0]
    assert call["session_id"] == "s1" and call["messages"] is msgs
    assert call["model"] == "m" and call["provider"] == "p"
    assert "cache_hit_rate" in call
    # an unresolved session submits nothing either
    _observe(engine, msgs, session_id="nobody", retry_count=0)
    assert len(spy.calls) == 1


def _register_ctx(captured):
    class Ctx:
        plugin_id = "tameru"

        def get_config(self, name):
            raise LookupError(name)

        def register_context_engine(self, engine):
            captured["engine"] = engine

        def register_command(self, *a, **k):
            pass

        def post_message(self, text):
            pass

    return Ctx()


def test_register_wires_the_shadow_once_per_log_path(tmp_path, monkeypatch):
    """``register`` puts a ``V2Shadow`` on the shared registry; a second register keeps it."""
    import hermes_tameru_plugin as plugin

    registry = SessionRegistry()
    monkeypatch.setattr(plugin, "registry_for_registration", lambda: registry)
    monkeypatch.setenv("TAMERU_HERMES_V2_SHADOW_LOG", str(tmp_path / "shadow.jsonl"))
    captured = {}
    plugin.register(_register_ctx(captured))
    first = registry.v2_shadow
    assert isinstance(first, V2Shadow)
    assert first.log_path == str(tmp_path / "shadow.jsonl")
    plugin.register(_register_ctx(captured))
    assert registry.v2_shadow is first, "register can run twice; the live shadow is kept"

    monkeypatch.setenv("TAMERU_HERMES_V2_SHADOW_LOG", "")
    plugin.register(_register_ctx(captured))
    assert registry.v2_shadow is None


def test_register_with_a_refused_shadow_path_warns_and_stays_off(tmp_path, monkeypatch, caplog):
    import logging

    import hermes_tameru_plugin as plugin

    bad = str(REPO / "nowhere" / "shadow.jsonl")
    monkeypatch.setenv("TAMERU_HERMES_V2_SHADOW_LOG", bad)
    registry = SessionRegistry()
    monkeypatch.setattr(plugin, "registry_for_registration", lambda: registry)
    with caplog.at_level(logging.WARNING, logger="hermes_tameru_plugin"):
        plugin.register(_register_ctx({}))
    warnings = [r.getMessage() for r in caplog.records if "v2_shadow_log" in r.getMessage()]
    assert warnings and bad not in warnings[0], "the warning names the setting, never the path"
    assert registry.v2_shadow is None


# ---------------------------------------------------------------- the report script


def _report_row(session: str, request: int, decision: str, sent: int, sent_re: int,
                full: int, full_re: int, v2: int, v2_re: int, **extra) -> dict:
    row = {
        "schema": SCHEMA, "event": "request", "session": session, "request": request,
        "decision": decision, "provider": "p", "model": "m", "cache": "unknown",
        "cache_hit_rate": None, "proposed_tokens": None, "pending": 0, "adopted": 0,
        "tool_results": 1, "unseen_whole": 0, "too_long": 0, "refused": 0, "waiting": 0,
        "unpriced_parts": 0, "dropped": 0, "errors": 0, "v2_ms": 1,
        "sent_tokens": sent, "sent_reused": sent_re,
        "full_tokens": full, "full_reused": full_re,
        "v2_tokens": v2, "v2_reused": v2_re,
    }
    row.update(extra)
    return row


def test_v2_shadow_report_summarises_exactly(tmp_path, capsys):
    from scripts import v2_shadow_report

    rows = [
        _report_row("aaa", 0, "nothing_new", 100, 0, 100, 0, 100, 0),
        _report_row("aaa", 1, "compact", 200, 150, 200, 150, 80, 20, adopted=1, pending=1),
        _report_row("bbb", 0, "keep_now", 50, 0, 50, 0, 50, 0, pending=1),
        {"schema": "other.schema", "event": "request"},
    ]
    log = tmp_path / "report.jsonl"
    lines = [json.dumps(r) for r in rows[:3]] + ["{ this line is not json"] + [json.dumps(rows[3])]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert v2_shadow_report.main([str(log)]) == 0
    out = capsys.readouterr().out
    # cost = tokens - 0.9 * reused:
    #   aaa: full/sent 300/150 -> 165, v2 180/20 -> 162; bbb: 50/0 -> 50
    #   all: full/sent 350/150 -> 215, v2 230/20 -> 212
    expected_rows = {
        "aaa": (2, 165, 165, 162),
        "bbb": (1, 50, 50, 50),
        "all": (3, 215, 215, 212),
    }
    for name, (requests, full_cost, sent_cost, v2_cost) in expected_rows.items():
        line = next(l for l in out.splitlines() if l.startswith(name))
        assert f"{requests:>9}" in line
        for cost in (full_cost, sent_cost, v2_cost):
            assert f"{cost:>14,}" in line
    assert "decisions: {'compact': 1, 'keep_now': 1, 'nothing_new': 1}" in out
    assert "unreadable lines: 2" in out
    assert "unavailable: 0" in out
