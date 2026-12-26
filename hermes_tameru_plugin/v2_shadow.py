"""Shadow mode for the unreleased v2 engine: watch real requests, record what v2 would have sent, change nothing.

Off unless ``v2_shadow_log`` names a file. The ``pre_api_request`` hook hands over references to the request's strings
and returns; one daemon thread does all the v2 work, so a slow or broken v2 engine cannot hold up or alter a request.
A full queue drops the observation, never the request. Records hold counts, a hashed session id and the model name,
never message text.

Three transcripts are priced for every request, all with the engine's token estimate (not the provider's count):

* ``sent``: what Hermes really sent, with whatever it and the live 1.10.0 engine had shortened by then;
* ``full``: the same, with every tool result this process saw whole put back;
* ``v2``: ``full``, with each already-read result replaced by v2's version once v2's planner accepts the change.

``*_reused`` is the leading part a transcript shares with the same transcript one request earlier: what a prompt cache
could serve at best. Fewer tokens say nothing about whether the model would still answer as well.
"""
from __future__ import annotations

import hashlib
import queue
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .payload import meta_line, parse_payload
from .query import usable_query
from .render import is_tameru_rendered
from .telemetry import Telemetry, safe_log_path
from .v2_bridge import HermesV2Bridge

SCHEMA = "tameru.hermes-v2-shadow/1"
MIN_CHARS = 400                 # as ``min_tool_chars``: Hermes' own summary stubs are shorter than this
MAX_CHARS = 1_000_000           # one result; longer ones stay whole and are counted
BUDGET_S = 1.0                  # v2 work per request; results past it wait for the next request
MAX_SESSIONS = 4                # each holds its own in-memory v2 store (16 MB at most)
QUERY_CHARS = 1000              # of the user's first and latest message, as v2's question
_QUEUE = 4


def _texts(content: Any) -> str | None:
    """A string, or a list of plain text blocks joined; None for anything else (images, documents)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(b, dict) and isinstance(b.get("text"), str) for b in content):
        return "\n".join(b["text"] for b in content)
    return None


def request_parts(messages: Any) -> list[tuple[str, str, str | None]]:
    """``(kind, id, text)`` in request order for Chat Completions, Anthropic Messages and Responses rows.

    ``kind`` is ``tool`` (a result, ``id`` is its call id), ``assistant``, ``user`` or ``other``; ``text`` is None when unpriceable.
    """
    parts: list[tuple[str, str, str | None]] = []
    for msg in messages if isinstance(messages, list) else ():
        if not isinstance(msg, dict):
            continue
        role, content = msg.get("role"), msg.get("content")
        if role == "tool":
            parts.append(("tool", str(msg.get("tool_call_id") or ""), _texts(content)))
            continue
        if msg.get("type") == "function_call_output":
            parts.append(("tool", str(msg.get("call_id") or ""), _texts(msg.get("output"))))
            continue
        kind = "assistant" if role == "assistant" or msg.get("type") == "function_call" else "user" if role == "user" else "other"
        if isinstance(msg.get("arguments"), str):
            parts.append((kind, "", msg["arguments"]))
        for block in content if isinstance(content, list) else [content]:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                parts.append(("tool", str(block.get("tool_use_id") or ""), _texts(block.get("content"))))
            elif isinstance(block, dict):
                parts.append((kind, "", block["text"] if isinstance(block.get("text"), str) else None))
            elif isinstance(block, str):
                parts.append((kind, "", block))
        for call in msg.get("tool_calls") or ():
            fn = call.get("function") if isinstance(call, dict) else None
            args = fn.get("arguments") if isinstance(fn, dict) else None
            parts.append((kind, "", args if isinstance(args, str) else None))
    return parts


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass
class _Row:
    """One tool result first seen whole."""

    original: str
    short: str | None = None     # v2's version, once made
    tried: bool = False
    adopted: bool = False


@dataclass
class _Session:
    bridge: HermesV2Bridge
    route: tuple[str, str]
    rows: dict[str, _Row] = field(default_factory=dict)
    before: dict[str, list[str]] = field(default_factory=dict)    # transcript name -> its previous part digests
    requests: int = 0


@dataclass(frozen=True)
class _Item:
    session_id: str
    parts: list[tuple[str, str, str | None]]
    route: tuple[str, str]
    cache_hit_rate: int | None


class V2Shadow:
    def __init__(self, log_path: str, *, api_module: Any | None = None) -> None:
        self.log_path = log_path
        self._log = Telemetry(log_path)
        self._api = api_module
        self._queue: queue.Queue[_Item] = queue.Queue(_QUEUE)
        self._start = threading.Lock()
        self._thread: threading.Thread | None = None
        self._sessions: OrderedDict[str, _Session] = OrderedDict()
        self._tokens: dict[str, int] = {}
        self._dropped = self._errors = 0
        self._off = False

    def __deepcopy__(self, memo: dict) -> V2Shadow:
        return self

    def submit(self, *, session_id: str, messages: Any, model: Any = None, provider: Any = None,
               cache_hit_rate: int | None = None) -> None:
        """Called on Hermes' request path: copies references, never waits, never raises."""
        try:
            if self._off or not session_id:
                return
            item = _Item(str(session_id), request_parts(messages),
                         (str(provider or "unknown")[:64], str(model or "unknown")[:64]), cache_hit_rate)
            if self._thread is None:
                with self._start:
                    if self._thread is None:
                        self._thread = threading.Thread(target=self._run, name="tameru-v2-shadow", daemon=True)
                        self._thread.start()
            self._queue.put_nowait(item)
        except queue.Full:
            self._dropped += 1
        except Exception:
            self._errors += 1

    def flush(self) -> None:
        """Wait until everything submitted so far is recorded (tests and scripts; never the request path)."""
        self._queue.join()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if not self._off:
                    self._observe(item)
            except Exception:
                self._errors += 1
                self._sessions.pop(item.session_id, None)
            finally:
                self._queue.task_done()

    def _load_api(self) -> Any | None:
        if self._api is None:
            from .tameru_v2 import api
            self._api = api
        return self._api

    def _session(self, item: _Item) -> _Session | None:
        session = self._sessions.get(item.session_id)
        if session is None:
            provider, model = item.route
            try:
                bridge = HermesV2Bridge(api_module=self._load_api(), provider=provider, model=model,
                                        session_id=item.session_id, budget_tokens=1 << 30)
            except Exception:
                bridge = None
            if bridge is None or bridge.mode != "v2_native":
                self._off = True
                self._log.emit({"schema": SCHEMA, "event": "unavailable"})
                return None
            session = self._sessions[item.session_id] = _Session(bridge, item.route)
            while len(self._sessions) > MAX_SESSIONS:
                self._sessions.popitem(last=False)
        elif session.route != item.route:
            session.bridge.emit_event(f"route-{session.requests}", "model_switch",
                                      new_provider=item.route[0], new_model=item.route[1])
            session.route = item.route
        self._sessions.move_to_end(item.session_id)
        return session

    def _count(self, text: str, digest: str) -> int:
        tokens = self._tokens.get(digest)
        if tokens is None:
            if len(self._tokens) > 20_000:
                self._tokens.clear()
            tokens = self._tokens[digest] = self._api.DEFAULT_TOKENIZER.count(text).value
        return tokens

    def _price(self, texts: list[str], before: list[str]) -> tuple[int, int, list[str]]:
        """``(tokens, reused, digests)``: ``reused`` counts the leading parts equal to ``before``'s."""
        digests = [_sha(t) for t in texts]
        same = 0
        while same < min(len(digests), len(before)) and digests[same] == before[same]:
            same += 1
        counts = [self._count(t, d) for t, d in zip(texts, digests)]
        return sum(counts), sum(counts[:same]), digests

    @staticmethod
    def _shorten(session: _Session, original: str, asked: list[str]) -> str | None:
        """v2's version of one result, given what the live engine gets: the text inside its JSON envelope and the user's
        latest and first words. The envelope's status fields stay, on a line of their own."""
        payload = parse_payload(original)
        words = usable_query([text for text in dict.fromkeys([*asked[-1:], *asked[:1]]) if text], payload.inner)
        short = session.bridge.shorten(payload.inner, "\n".join(words))
        if short is None:
            return None
        meta = meta_line(payload.meta) if payload.wrapped else ""
        short = f"{short}\n{meta}" if meta else short
        return short if len(short) < len(original) else None

    def _observe(self, item: _Item) -> None:
        started = time.perf_counter()
        session = self._session(item)
        if session is None:
            return
        priced = [p for p in item.parts if p[2] is not None]
        asked = [p[2][:QUERY_CHARS] for p in priced if p[0] == "user"]
        present = {p[1] for p in priced if p[0] == "tool"}
        session.rows = {k: row for k, row in session.rows.items() if k in present}      # Hermes dropped the rest
        last_answer = max((i for i, p in enumerate(priced) if p[0] == "assistant"), default=-1)
        tally = dict.fromkeys(("tool_results", "unseen_whole", "too_long", "refused", "waiting"), 0)
        rows: list[_Row | None] = []
        pending: list[_Row] = []
        for i, (kind, call_id, text) in enumerate(priced):
            row = None
            if kind == "tool":
                tally["tool_results"] += 1
                row = session.rows.get(call_id) if call_id else None
                if row is None and call_id and is_tameru_rendered(text):
                    tally["unseen_whole"] += 1
                elif row is None and call_id and len(text) >= MIN_CHARS:
                    row = session.rows[call_id] = _Row(text)
            rows.append(row)
            if row is None or row.adopted or i > last_answer:      # an unread result is never shortened
                continue
            if not row.tried and len(row.original) <= MAX_CHARS:
                if time.perf_counter() - started > BUDGET_S:
                    tally["waiting"] += 1
                    continue
                row.tried = True
                row.short = self._shorten(session, row.original, asked)
            if row.short is not None:
                pending.append(row)
            else:
                tally["too_long" if len(row.original) > MAX_CHARS else "refused"] += 1

        fresh = {id(row) for row in pending}
        now = [row.short if row and row.adopted else row.original if row else part[2] for row, part in zip(rows, priced)]
        after = [row.short if row and id(row) in fresh else text for row, text in zip(rows, now)]
        before = session.before.get("v2", [])
        tokens, reused, digests = self._price(now, before)
        rate = item.cache_hit_rate
        cache = "unknown" if rate is None else "warm" if rate > 0 else "cold"
        decision, proposed = "nothing_new", None
        if pending:
            proposed, kept, changed = self._price(after, before)
            # shortcut: no future turns are credited, so v2 acts only when the change pays on this very request;
            # pass a real remaining-turns distribution once these logs provide one.
            decision = session.bridge.plan_request(
                f"request-{session.requests}", cache_state=cache,
                keep=(_sha("".join(digests)), tokens, reused), compact=(_sha("".join(changed)), proposed, kept)) or "failed"
            if decision == "compact":
                tokens, reused, digests = proposed, kept, changed
                for row in pending:
                    row.adopted = True
        record: dict[str, Any] = {
            "schema": SCHEMA, "event": "request", "session": _sha(item.session_id)[:16], "request": session.requests,
            "provider": session.route[0], "model": session.route[1], "cache": cache, "cache_hit_rate": rate,
            "decision": decision, "proposed_tokens": proposed, "pending": len(pending),
            "adopted": sum(1 for row in rows if row and row.adopted), "unpriced_parts": len(item.parts) - len(priced),
            **tally, "v2_tokens": tokens, "v2_reused": reused}
        session.before["v2"] = digests
        for name, texts in (("sent", [part[2] for part in priced]),
                            ("full", [row.original if row else part[2] for row, part in zip(rows, priced)])):
            record[f"{name}_tokens"], record[f"{name}_reused"], session.before[name] = self._price(
                texts, session.before.get(name, []))
        session.requests += 1
        record.update(dropped=self._dropped, errors=self._errors,
                      v2_ms=round((time.perf_counter() - started) * 1000))
        self._log.emit(record)


def shadow_for(path: str) -> V2Shadow | None:
    """The recorder for ``v2_shadow_log``, or None when it is empty or outside the folders logs may live in."""
    return V2Shadow(path) if path and safe_log_path(path) is not None else None
