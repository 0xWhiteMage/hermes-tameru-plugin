"""Recovery of pruned tool output: the original store, the ``tameru_expand`` tool, the archive lookup.

Every row Tameru renders names its original by ``ref=<16 hex>`` (``render.make_ref``; rows from
before 1.4.1 carry its first 8 hex, which still resolve). Two places can hand the original back:

* ``OriginalStore``: a per-agent, locked LRU of the originals this process pruned. Probable
  credentials are never kept (``contains_secret``).
* the Hermes session archive: compaction archives the original rows (``compacted=1``), so
  ``session_lookup_factory`` finds a ref again after gateway eviction, a restart or ``--resume``.

``expand`` is the body of the ``tameru_expand`` tool: exact original lines by range or regex, as
JSON, never raising. A miss says how to search the session instead. The answer for the original of a web,
browser or MCP result comes inside Hermes' untrusted-data block, as that result did.

Import-safe: stdlib and the vendored engine only, nothing happens at import time. ``render`` is
imported when a lookup first runs, so a plugin dir without it still loads.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from .hermes_compat import has_untrusted_wrapper, is_untrusted_tool, wrap_untrusted
from .tameru.compress_context import contains_secret

EXPAND_TOOL_NAME = "tameru_expand"
DEFAULT_MAX_CHARS = 12_000
MAX_MAX_CHARS = 50_000
MAX_GREP_CHARS = 200
MAX_SCAN_ROWS = 20_000    # newest session rows a lookup considers
ARCHIVE_PAGE_ROWS = 500   # rows per archive page, so a recovery deadline is checked between database reads
GREP_CLEANUP_ALLOWANCE = 0.1  # documented seconds reserved for killing/reaping a grep child and joining its pump threads
DEFAULT_GREP_TIMEOUT = 2.0        # seconds a grep that may backtrack can run (in a child process) before it is killed
DEFAULT_GREP_LINE_CHARS = 20_000  # chars of each line a grep scans (defence in depth; the rest of the line is not searched)

# The child that runs a grep which may backtrack: ``re`` cannot be interrupted in-process, a process can be killed.
# Stdlib only, isolated (-I) and without site (-S), so it starts in tens of milliseconds and imports nothing of the
# host. Input: one JSON header line {"p": pattern, "m": hit limit}, then one JSON string per line to scan
# (ASCII: surrogates and line breaks escaped); output: JSON hit indexes.
_GREP_CHILD = (
    "import json,re,sys\n"
    "h=json.loads(sys.stdin.buffer.readline().decode('ascii'))\n"
    "p=re.compile(h['p'],re.IGNORECASE)\n"
    "limit=h['m']\n"
    "hits=[]\n"
    "for i,line in enumerate(sys.stdin.buffer):\n"
    "    t=json.loads(line)\n"
    "    if p.search(t) and len(hits)<limit: hits.append(i)\n"
    "sys.stdout.write(json.dumps(hits))\n"
)

EXPAND_SCHEMA: dict[str, Any] = {
    "name": EXPAND_TOOL_NAME,
    "description": (
        "Call this whenever you need a detail that is not visible in a tool result marked [tameru:...], and before you "
        "quote it, rely on it, or say it is missing: exact values, paths, error text, line numbers. Prefer grep or a "
        "line range over a full read. Pass the hex ref from the result's header [tameru:... ref=xxxxxxxxxxxxxxxx] "
        "(16 characters, 8 on older rows). Returns the original lines (start_line..end_line, 1-based), or only those "
        "matching the case-insensitive regex grep. If truncated is true, continue after returned_lines. "
        "Originals that looked like they held credentials are never stored, so a miss there is expected. "
        "If a ref is not found, try session_search(role_filter='tool')."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "ref": {
                "type": "string",
                "description": "Hex after ref= in the result's header (16 chars, 8 on older rows).",
            },
            "start_line": {
                "type": "integer",
                "description": "First line, 1-based (default 1).",
            },
            "end_line": {
                "type": "integer",
                "description": "Last line, inclusive (default: the last).",
            },
            "grep": {
                "type": "string",
                "description": f"Case-insensitive regex (max {MAX_GREP_CHARS} chars); only matching lines.",
            },
            "max_chars": {
                "type": "integer",
                "description": f"Character cap (default {DEFAULT_MAX_CHARS:,}, max {MAX_MAX_CHARS:,}).",
            },
        },
        "required": ["ref"],
    },
}

READ_ORIGINAL_TOOL_NAME = "tameru_read_original"
READ_ORIGINAL_SCHEMA = {**EXPAND_SCHEMA, "name": READ_ORIGINAL_TOOL_NAME}

_REF_RE = re.compile(r"[0-9a-f]{16}|[0-9a-f]{8}")
_NESTED_QUANTIFIER_RE = re.compile(r"[)][*+]|[)][{]\d*,?\d*[}]")   # fallback when ``re``'s parser is unreachable
_TERMINATOR_RE = re.compile(r"(\r\n|\r|\n)")   # the same line breaks ``render`` counts lines by


class _RecoveryTimeout(Exception):
    """The end-to-end recovery budget ran out."""


class _ArchiveUnavailable(Exception):
    """The host cannot bound archive reads enough to offer deadline-aware recovery."""


class _Deadline:
    """Shared wall-clock budget for one recovery call."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self.at = time.monotonic() + timeout

    def remaining(self) -> float:
        return self.at - time.monotonic()

    def expired(self) -> bool:
        return self.remaining() <= 0

    def check(self) -> None:
        if self.expired():
            raise _RecoveryTimeout


def _operation_timeout_message(timeout: float) -> str:
    return (
        f"recovery timed out after {timeout:g} s before the original could be returned; "
        "narrow the line range or simplify grep"
    )


def _line_count(text: str, deadline: _Deadline | None = None) -> int:
    """Lines in ``text`` under ``_TERMINATOR_RE`` without materializing them."""
    deadline = deadline or _Deadline(float("inf"))
    deadline.check()
    lines = text.count("\n")
    deadline.check()
    carriage_returns = text.count("\r")
    deadline.check()
    joined = text.count("\r\n")
    deadline.check()
    return lines + carriage_returns - joined + 1


def _iter_lines(text: str, deadline: _Deadline | None = None):
    """Yield ``(1-based number, line text, original line break)`` lazily."""
    pos = 0
    number = 1
    for match in _TERMINATOR_RE.finditer(text):
        if deadline is not None and number % 64 == 0:
            deadline.check()
        yield number, text[pos:match.start()], match.group(0)
        pos = match.end()
        number += 1
    if deadline is not None:
        deadline.check()
    yield number, text[pos:], ""


_MISS_HINT = "session_search(query=..., role_filter='tool', session_id='{session_id}')"


def _linear_pattern(pattern: str) -> bool:
    """True for a pattern with no repeat and no alternation (literals, classes, ``.``, anchors, groups of those):
    it cannot backtrack beyond its own length, so it runs in-process. Anything else runs in the timed child."""
    try:
        from re import _constants as const
        from re import _parser as parser

        plain = {
            getattr(const, name) for name in (
                "LITERAL", "NOT_LITERAL", "ANY", "IN", "AT", "CATEGORY", "NEGATE", "RANGE", "CHARSET", "BIGCHARSET",
            ) if hasattr(const, name)
        }

        def flat(sub: Any) -> bool:
            for op, av in sub:
                if op == const.SUBPATTERN:
                    if not flat(av[3]):
                        return False
                elif op not in plain:
                    return False
            return True

        return flat(parser.parse(pattern))
    except Exception:
        return False


def _grep_timeout_message(timeout: float) -> str:
    return (
        f"grep timed out after {timeout:g} s and was stopped: the pattern backtracks too much on this output; "
        "simplify it (a literal word, or fewer .* / \\w* repeats)"
    )


def _grep_hits(
    pattern: re.Pattern[str], texts, timeout: float, deadline: _Deadline | None = None,
) -> tuple[list[int] | None, str]:
    """Indexes of ``texts`` that ``pattern`` matches: ``(hits, "")``, or ``(None, error)`` when the search ran past
    ``timeout`` seconds (the child is killed) or the child could not run. ``texts`` may be a lazy iterable. A nonlinear
    search streams the iterable through one isolated child, so neither side materializes dense output line-object by
    line-object and one slow pattern cannot hang the host.
    """
    hit_limit = MAX_MAX_CHARS + 2
    if _linear_pattern(pattern.pattern):
        hits = []
        for i, text in enumerate(texts):
            if deadline is not None and i % 64 == 0:
                deadline.check()
            if pattern.search(text) and len(hits) < hit_limit:
                hits.append(i)
        return hits, ""
    if not sys.executable:   # an embedded interpreter has no program to start
        return None, "grep could not run in a child process (no Python executable); use a literal pattern"

    iterator = iter(texts)
    try:
        first = next(iterator)
    except StopIteration:
        return [], ""
    # Pulling the first searchable line happens before the child starts. Its cost still comes out of the shared deadline.
    if deadline is not None:
        deadline.check()
    child_timeout = timeout if deadline is None else min(timeout, max(0.0, deadline.remaining()))
    if child_timeout <= 0:
        return None, _operation_timeout_message(timeout)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _GREP_CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, ValueError, TypeError) as exc:
        return None, f"grep could not run in a child process ({type(exc).__name__}); use a literal pattern"

    output: list[bytes] = []
    write_errors: list[str] = []
    read_errors: list[str] = []

    def write_input() -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(json.dumps({"p": pattern.pattern, "m": hit_limit}, separators=(",", ":")).encode("ascii") + b"\n")
            proc.stdin.write(json.dumps(first).encode("ascii") + b"\n")
            for text in iterator:
                proc.stdin.write(json.dumps(text).encode("ascii") + b"\n")
        except Exception as exc:
            write_errors.append(type(exc).__name__)
        finally:
            try:
                assert proc.stdin is not None
                proc.stdin.close()
            except Exception:
                pass

    def read_output() -> None:
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(65_536)
                if not chunk:
                    break
                output.append(chunk)
        except Exception as exc:
            read_errors.append(type(exc).__name__)

    writer = threading.Thread(target=write_input, daemon=True)
    reader = threading.Thread(target=read_output, daemon=True)
    writer.start()
    reader.start()
    timed_out = False
    if deadline is not None:
        child_timeout = min(timeout, max(0.0, deadline.remaining()))
    try:
        proc.wait(timeout=child_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        try:
            proc.wait(timeout=GREP_CLEANUP_ALLOWANCE / 2)
        except subprocess.TimeoutExpired:
            pass
    writer.join(GREP_CLEANUP_ALLOWANCE / 5)
    reader.join(GREP_CLEANUP_ALLOWANCE / 5)
    if deadline is not None and deadline.expired():
        return None, _operation_timeout_message(timeout)
    if timed_out:
        return None, _grep_timeout_message(timeout)
    if write_errors or read_errors or proc.returncode != 0:
        return None, "grep could not run in a child process (no result); use a literal pattern"
    try:
        hits = json.loads(b"".join(output).decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        return None, "grep could not run in a child process (no result); use a literal pattern"
    return [int(i) for i in hits], ""


def _backtracking_risk(pattern: str) -> bool:
    """True for a regex that can backtrack exponentially: a repeat (more than once) whose body holds
    another repeat or an alternation (``(a+)+``, ``(x|x)*``). ``re`` cannot be interrupted, so such a
    ``grep`` from the model (or from text it read) would hang the agent: 26 characters cost 13 seconds.
    """
    try:
        from re import _constants as const
        from re import _parser as parser

        repeats = tuple(
            getattr(const, name) for name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT")
            if hasattr(const, name)
        )
        looks = tuple(getattr(const, name) for name in ("ASSERT", "ASSERT_NOT") if hasattr(const, name))
        atomic = getattr(const, "ATOMIC_GROUP", None)

        def risky(sub: Any, repeating: bool) -> bool:
            for op, av in sub:
                if op in repeats:
                    multi = av[1] > 1
                    if (repeating and multi) or risky(av[2], repeating or multi):
                        return True
                elif op == const.BRANCH:
                    if repeating or any(risky(alt, repeating) for alt in av[1]):
                        return True
                elif op == const.SUBPATTERN:
                    if risky(av[3], repeating):
                        return True
                elif op in looks:
                    if risky(av[1], repeating):
                        return True
                elif atomic is not None and op == atomic:
                    if risky(av, repeating):
                        return True
            return False

        return risky(parser.parse(pattern), False)
    except Exception:
        return _NESTED_QUANTIFIER_RE.search(pattern) is not None


# ---- the store -------------------------------------------------------------------------------
@dataclass(frozen=True)
class StoredOriginal:
    """A kept tool result: its text, the tool that produced it and its envelope fields."""

    text: str
    tool: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)
    _accounted_chars: int = field(default=0, repr=False, compare=False)
    external: bool = False


def _stored_meta(meta: dict | None, max_chars: int) -> tuple[Mapping[str, Any], int] | None:
    """Validate envelope metadata for storage; return (immutable copy, compact-JSON length).

    None for anything outside the documented scalar shape, an unserializable value, a probable
    credential, or metadata over the budget left after the body. The early ``lower_bound`` check
    refuses obviously over-budget strings without serializing them.
    """
    if meta is not None and not isinstance(meta, dict):
        return None
    copied = {}
    lower_bound = 0
    for key, value in (meta or {}).items():
        if type(key) is not str or type(value) not in (str, int, float, bool, type(None)):
            return None
        lower_bound += len(key) + (len(value) if isinstance(value, str) else 0)
        if lower_bound > max_chars:
            return None
        copied[key] = value
    try:
        encoded = json.dumps(copied, ensure_ascii=False, allow_nan=False, separators=(',', ':')) if copied else ''
    except ValueError:  # non-finite values or Python's integer-string conversion limit
        return None
    if len(encoded) > max_chars or contains_secret(encoded):
        return None
    return MappingProxyType(copied), len(encoded)


class OriginalStore:
    """Thread-safe LRU of original tool results, bounded by entry count and total characters.

    ``total_chars`` counts each entry's original text plus its tool name plus the compact JSON of
    its scalar envelope metadata retained for later rebriefing, not just the body.
    Entries whose metadata is malformed, credential-bearing or oversized are refused whole, with
    no changes and no evictions.

    ``copy.copy`` / ``copy.deepcopy`` give a fresh empty store with the same caps: a cloned agent
    must not share (or try to copy the lock of) its parent's originals.
    """

    def __init__(self, max_entries: int, max_chars: int) -> None:
        self._max_entries = max_entries
        self._max_chars = max_chars
        self._entries: OrderedDict[str, StoredOriginal] = OrderedDict()
        self._chars = 0
        self._lock = threading.RLock()

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def max_chars(self) -> int:
        return self._max_chars

    @property
    def total_chars(self) -> int:
        with self._lock:
            return self._chars

    def put(self, ref: str, original: str, *, tool: str = "", meta: dict | None = None, external: bool = False) -> bool:
        """Keep ``original`` under ``ref``, evicting the least recently used entries to fit.

        False (nothing stored, nothing evicted) when ``original`` holds a probable credential, is
        larger than ``max_chars``, is not text, or its tool name/metadata fail the same screen.
        """
        if (
            not isinstance(original, str) or not isinstance(tool, str) or self._max_entries < 1
            or len(original) > self._max_chars or len(tool) > self._max_chars
            or contains_secret(original) or contains_secret(tool)
        ):
            return False
        prepared = _stored_meta(meta, self._max_chars - len(original))
        if prepared is None:
            return False
        stored_meta, meta_chars = prepared
        with self._lock:
            old = self._entries.get(ref)
            if old is not None:
                if is_untrusted_tool(old.tool):
                    tool = old.tool
                external = bool(external or old.external)
            external = bool(external or is_untrusted_tool(tool) or has_untrusted_wrapper(original))
            size = len(original) + len(tool) + meta_chars
            if size > self._max_chars:
                return False
            if old is not None:
                self._entries.pop(ref)
                self._chars -= old._accounted_chars
            while self._entries and (
                len(self._entries) >= self._max_entries or self._chars + size > self._max_chars
            ):
                self._chars -= self._entries.popitem(last=False)[1]._accounted_chars
            self._entries[ref] = StoredOriginal(original, tool, stored_meta, size, external=external)
            self._chars += size
        return True

    def entry(self, ref: str) -> StoredOriginal | None:
        """The entry for ``ref`` (now the most recently used), else None."""
        with self._lock:
            key = _resolve_ref(self._entries, ref)
            if key is None:
                return None
            self._entries.move_to_end(key)
            return self._entries[key]

    def matches(self, ref: str) -> dict[str, "StoredOriginal"]:
        """Snapshot candidate identities without changing eviction order."""
        with self._lock:
            return {key: self._entries[key] for key in _matching_refs(self._entries, ref)}

    def peek(self, ref: str) -> StoredOriginal | None:
        """Read without changing the recovery cache's eviction order."""
        with self._lock:
            key = _resolve_ref(self._entries, ref)
            return self._entries.get(key) if key is not None else None

    def get(self, ref: str) -> str | None:
        """The original text for ``ref``, else None."""
        found = self.entry(ref)
        return None if found is None else found.text

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._chars = 0

    def fork(self) -> "OriginalStore":
        """A same-cap copy of the bounded entries; a prune pass may publish it or drop it."""
        out = type(self)(self._max_entries, self._max_chars)
        with self._lock:
            out._entries = self._entries.copy()
            out._chars = self._chars
        return out

    def adopt(self, prepared: "OriginalStore") -> None:
        """Replace this store's entries with ``prepared``'s, keeping this identity and caps."""
        with prepared._lock:
            entries = prepared._entries.copy()
            chars = prepared._chars
        with self._lock:
            self._entries = entries
            self._chars = chars

    def __contains__(self, ref: object) -> bool:
        with self._lock:
            return isinstance(ref, str) and _resolve_ref(self._entries, ref) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __copy__(self) -> OriginalStore:
        return OriginalStore(self._max_entries, self._max_chars)

    def __deepcopy__(self, memo: dict) -> OriginalStore:
        return OriginalStore(self._max_entries, self._max_chars)


# ---- the tool --------------------------------------------------------------------------------
def _error(message: str, **extra: Any) -> str:
    return json.dumps({"error": message, **extra}, ensure_ascii=False)


def _positive_int(args: dict, key: str) -> int | None:
    """``args[key]`` as an int >= 1 (None when absent); ValueError for anything else."""
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{key} must be an integer >= 1")
    return value


def expand(
    store: OriginalStore,
    args: Any,
    *,
    session_lookup: Callable[[str], str | None] | None = None,
    session_id: str = "",
    grep_timeout: float = DEFAULT_GREP_TIMEOUT,
    grep_line_chars: int = DEFAULT_GREP_LINE_CHARS,
) -> str:
    """The ``tameru_expand`` tool: exact original lines for ``args["ref"]``, as a JSON string.

    Success: ``{"ref", "total_lines", "returned_lines": [first, last], "content", "truncated"}``,
    plus ``matched_lines`` (the line numbers of ``content``'s lines) when ``grep`` is given. Lines
    are numbered like the ``kept K/N lines`` of the row header and ``content`` is the original
    text, line breaks included. Output stops at ``max_chars`` (``truncated``); a single line
    longer than that is cut. The original comes from ``store``, else from ``session_lookup``
    (a hit is cached in the store). A miss or bad arguments yield ``{"error": ...}``; this never
    raises. The answer for a web, browser or MCP result (the store knows the tool; an archived one is
    told by Hermes' wrapper at the start of its text) is wrapped whole as untrusted data, like the result was.

    The whole read is bounded by ``grep_timeout`` seconds end to end. A ``grep`` with any repeat or alternation runs in
    a child process killed inside that budget (an error asks the model to simplify the pattern); process reaping and pump-thread
    cleanup have a separate measured allowance of at most ``GREP_CLEANUP_ALLOWANCE`` seconds because a kill cannot itself be
    interrupted. Archive hosts that accept a ``timeout``/``deadline`` fetch argument receive the remaining budget; current Hermes
    exposes neither, so one database read cannot be interrupted and the deadline is enforced cooperatively immediately after it returns.
    Older whole-read hosts without such an argument return an explicit unavailable result rather than blocking past the deadline. Each line is searched in its first ``grep_line_chars`` chars
    (``lines_capped`` counts the lines that were longer).
    """
    try:
        deadline = _Deadline(grep_timeout)
        return _expand(store, args, session_lookup, session_id, grep_timeout, grep_line_chars, deadline)
    except _RecoveryTimeout:
        return _error(_operation_timeout_message(grep_timeout))
    except Exception as exc:  # a tool call must always answer with JSON
        return _error(f"tameru_read_original failed: {type(exc).__name__}: {exc}")


SECRET_SOURCE = "secret"      # ``lookup_original`` source when the original held a credential and was refused
SCREEN_REFUSALS = {"count": 0}   # integer counter only (never content); surfaced by the status line


def screen_original(text: str | None) -> str | None:
    """The one gate every original passes before anything shows it, restores it or hands it on.

    ``OriginalStore.put`` already refuses credentials, but the session archive is Hermes' own transcript
    and holds whatever the tool printed. Fails closed: a credential, or any error while checking, yields
    ``None`` (as if no original existed) and bumps ``SCREEN_REFUSALS``.
    """
    if text is None:
        return None
    try:
        if contains_secret(text):
            SCREEN_REFUSALS["count"] += 1
            return None
        return text
    except Exception:
        SCREEN_REFUSALS["count"] += 1
        return None


def lookup_original(
    store: OriginalStore, ref: str,
    session_lookup: Callable[[str], str | None] | None, *, cache: bool,
    deadline: _Deadline | None = None,
) -> tuple[StoredOriginal | None, str]:
    """Resolve ``ref`` to one ``(StoredOriginal | None, 'memory'|'archive')``.

    An 8-hex ref with a native ``_SessionLookup`` merges memory and archive
    candidates by canonical key: more than one distinct candidate, or an
    unreadable archive (``candidates`` None), refuses rather than returning a
    wrong original. ``cache=True`` records the archive hit under the selected
    canonical key; ``cache=False`` never touches the store.
    """
    if isinstance(session_lookup, _SessionLookup):
        session_lookup.deadline = deadline
    if len(ref) == 8 and isinstance(session_lookup, _SessionLookup):
        memory = store.matches(ref)
        if len(memory) > 1:
            return None, "memory"
        if (type(session_lookup).candidates is not _SessionLookup.candidates
                and type(session_lookup).candidate_entries is _SessionLookup.candidate_entries):
            raw_candidates = session_lookup.candidates(ref)
            archived = (
                {key: (text, "", has_untrusted_wrapper(text)) for key, text in raw_candidates.items()}
                if raw_candidates is not None else None
            )
        else:
            archived = session_lookup.candidate_entries(ref)
        if archived is None:
            return None, "archive"
        merged: dict[str, tuple[str, StoredOriginal | None, str, bool]] = {}
        for key, entry in memory.items():
            merged[key] = (entry.text, entry, entry.tool, entry.external)
        for key, (text, tool, external) in archived.items():
            if key in merged:
                if merged[key][0] != text:
                    return None, "archive"
                mem_text, mem_entry, mem_tool, mem_ext = merged[key]
                best_tool = mem_tool if is_untrusted_tool(mem_tool) else (tool if is_untrusted_tool(tool) else (mem_tool or tool))
                merged[key] = (mem_text, mem_entry, best_tool, bool(mem_ext or external))
            else:
                merged[key] = (text, None, tool, external)
        if len(merged) != 1:
            return None, "archive"
        key = next(iter(merged))
        text, entry, tool, external = merged[key]
        if entry is not None:
            if external and not (entry.external or is_untrusted_tool(entry.tool)):
                entry = StoredOriginal(entry.text, tool or entry.tool, entry.meta, entry._accounted_chars, external=True)
                if cache:
                    store.put(key, entry.text, tool=entry.tool, meta=dict(entry.meta), external=True)
            elif cache:
                store.entry(key)
            return entry, "memory"
        if screen_original(text) is None:
            return None, SECRET_SOURCE
        if cache:
            store.put(key, text, tool=tool, external=external)
        return StoredOriginal(text, tool=tool, external=external), "archive"
    entry = store.entry(ref) if cache else store.peek(ref)
    if len(ref) == 8 and len(store.matches(ref)) > 1:
        return None, "memory"
    if entry is not None:
        return entry, "memory"
    if session_lookup is not None:
        tool = ""
        external = False
        try:
            if (isinstance(session_lookup, _SessionLookup)
                    and (type(session_lookup).__call__ is _SessionLookup.__call__
                         or type(session_lookup).resolve_entry is not _SessionLookup.resolve_entry)):
                resolved = session_lookup.resolve_entry(ref)
                text, tool, external = resolved if resolved is not None else (None, "", False)
            else:
                text = session_lookup(ref)
                external = has_untrusted_wrapper(text) if isinstance(text, str) else False
        except (_RecoveryTimeout, _ArchiveUnavailable):
            raise
        except Exception:
            text = None
        if text is not None:
            if screen_original(text) is None:
                return None, SECRET_SOURCE
            if cache and len(ref) == 16:
                store.put(ref, text, tool=tool, external=external)
            return StoredOriginal(text, tool=tool, external=external), "archive"
    return None, "archive"


def _expand(
    store: OriginalStore, args: Any, session_lookup: Callable[[str], str | None] | None,
    session_id: str, grep_timeout: float = DEFAULT_GREP_TIMEOUT, grep_line_chars: int = DEFAULT_GREP_LINE_CHARS,
    deadline: _Deadline | None = None,
) -> str:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = None
    if not isinstance(args, dict):
        return _error("arguments must be a JSON object with a ref")
    raw_ref = args.get("ref")
    ref = raw_ref.strip().lower().removeprefix("ref=") if isinstance(raw_ref, str) else ""
    if not _REF_RE.fullmatch(ref):
        return _error("ref must be the 16 (or, on older rows, 8) hex characters after ref= in a [tameru:...] header")
    try:
        first, last, limit = (_positive_int(args, key) for key in ("start_line", "end_line", "max_chars"))
    except ValueError as exc:
        return _error(str(exc))
    limit = min(limit or DEFAULT_MAX_CHARS, MAX_MAX_CHARS)
    pattern = None
    grep = args.get("grep")
    if grep not in (None, ""):
        if not isinstance(grep, str) or len(grep) > MAX_GREP_CHARS:
            return _error(f"grep must be a regex string of at most {MAX_GREP_CHARS} characters")
        try:
            pattern = re.compile(grep, re.IGNORECASE)
        except re.error as exc:
            return _error(f"grep is not a valid regex: {exc}")
        if _backtracking_risk(grep):
            return _error(
                "grep is rejected: a repeated group that holds a repeat or an alternation, such as "
                "(a+)+ or (x|y)*, can run for minutes. Use a flat pattern (a|b alternation outside a "
                "repeat, \\s+, .*)."
            )

    try:
        entry, _source = lookup_original(store, ref, session_lookup, cache=True, deadline=deadline)
    except _ArchiveUnavailable as exc:
        return _error(str(exc))
    if _source == SECRET_SOURCE:
        return _error("That output held a credential, so Tameru does not keep or show it. "
                      "Re-run the command if you need it again.")
    if deadline is not None:
        deadline.check()
    original = entry.text if entry is not None else None
    tool = entry.tool if entry is not None else ""
    if original is None:
        return _error(
            f"ref not found: {ref} (it is not in this process's recovery store or the session archive)",
            hint=_MISS_HINT.format(session_id=session_id or "<id>"),
        )

    total = _line_count(original, deadline)
    first = first or 1
    last = min(last or total, total)
    if first > total:
        return _error(f"start_line {first} is past the end of the output", total_lines=total)
    if last < first:
        return _error("end_line must not be before start_line", total_lines=total)

    capped = 0
    if pattern is not None:
        cap = max(1, grep_line_chars)

        def scan_lines():
            nonlocal capped
            for n, line, _break in _iter_lines(original, deadline):
                if n > last:
                    break
                if n < first:
                    continue
                capped += int(len(line) > cap)
                yield line[:cap]

        hits, failure = _grep_hits(pattern, scan_lines(), grep_timeout, deadline)
        if hits is None:
            return _error(failure)
    else:
        hits = []

    content: list[str] = []
    returned: list[int] = []
    used = 0
    truncated = False
    if pattern is None or hits:
        stop = last if pattern is None else first + hits[-1]
        hit_index = 0
        for n, text, line_break in _iter_lines(original, deadline):
            if n > stop:
                break
            if pattern is None:
                if n < first:
                    continue
            else:
                if n != first + hits[hit_index]:
                    continue
                hit_index += 1
            line = text + line_break
            overhead = len(str(n)) + 2 if pattern is not None else 0
            if used + len(line) + overhead > limit:
                truncated = True
                if not content:   # one oversized line: its head, so the call still makes progress
                    content.append(line[:max(1, limit - overhead)])
                    returned.append(n)
                break
            content.append(line)
            returned.append(n)
            used += len(line) + overhead
    result: dict[str, Any] = {
        "ref": ref,
        "total_lines": total,
        "returned_lines": [returned[0], returned[-1]] if returned else [0, 0],
        "content": "".join(content),
        "truncated": truncated,
    }
    if pattern is not None:
        result["matched_lines"] = returned
        if capped:
            result["lines_capped"] = capped
    answer = json.dumps(result, ensure_ascii=False)
    if (entry is not None and entry.external) or is_untrusted_tool(tool) or has_untrusted_wrapper(original):
        return wrap_untrusted(tool if is_untrusted_tool(tool) else EXPAND_TOOL_NAME, answer)
    return answer


# ---- the session-archive lookup --------------------------------------------------------------
def _identity_views(row: dict) -> list[dict]:
    """The identity dicts ``make_ref`` may have seen for a session-db ``row``, likeliest first.

    SessionDB names the per-occurrence tool uid column ``tool_call_uid``; the live message that
    was ref'd carried it as ``_tool_call_uid``. A ref minted before the row's first flush used
    the uid that existed then, so each lower-precedence identity alone is a fallback view.
    """
    ids = {
        "_tool_call_uid": row.get("_tool_call_uid") or row.get("tool_call_uid"),
        "message_uid": row.get("message_uid"),
        "tool_call_id": row.get("tool_call_id"),
    }
    ids = {key: value for key, value in ids.items() if value}
    return [ids, *({key: value} for key, value in list(ids.items())[1:])]


def _matching_refs(keys: Any, ref: str) -> list[str]:
    """The keys ``ref`` can name: a full-length ref matches itself only; an 8-hex
    ref matches an identical 8 key plus every 16-hex key it prefixes."""
    if len(ref) != 8:
        return [ref] if ref in keys else []
    return [key for key in keys if key == ref or (len(key) == 16 and key.startswith(ref))]


def _resolve_ref(keys: Any, ref: str) -> str | None:
    """The sole key of ``keys`` that ``ref`` names: itself, or (a legacy 8-hex
    ref) the one matching key it identifies. Two keys sharing the 8 chars make
    an old ref ambiguous: no key, rather than a wrong original."""
    hits = _matching_refs(keys, ref)
    return hits[0] if len(hits) == 1 else None


def _row_tool(row: dict) -> str:
    tool = row.get("tool_name") or row.get("name") or ""
    return tool if isinstance(tool, str) else ""


def _safe_archive_tool(tool: str) -> str:
    if not isinstance(tool, str) or not tool:
        return ""
    try:
        return "" if contains_secret(tool) else tool
    except Exception:
        return ""


def _ref_entry_index(
    rows: list[tuple[dict, str]], make_ref: Callable[[dict, str], str], *, fallback: bool,
    deadline: _Deadline | None = None,
) -> dict[str, tuple[str, str]]:
    """``ref -> (original, tool_name)`` over ``rows``, from each row's likeliest identity (or its fallbacks)."""
    index: dict[str, tuple[str, str]] = {}
    for position, (row, content) in enumerate(rows):
        if deadline is not None and position % 64 == 0:
            deadline.check()
        tool = _row_tool(row)
        views = _identity_views(row)
        for view in views[1:] if fallback else views[:1]:
            key = make_ref(view, content)
            existing = index.get(key)
            if existing is None:
                index[key] = (content, tool)
            elif existing[0] == content and is_untrusted_tool(tool) and not is_untrusted_tool(existing[1]):
                index[key] = (content, tool)
    if deadline is not None:
        deadline.check()
    return index


def _ref_index(
    rows: list[tuple[dict, str]], make_ref: Callable[[dict, str], str], *, fallback: bool,
    deadline: _Deadline | None = None,
) -> dict[str, str]:
    """``ref -> original`` over ``rows``, from each row's likeliest identity (or its fallbacks)."""
    return {key: content for key, (content, _) in _ref_entry_index(rows, make_ref, fallback=fallback, deadline=deadline).items()}


def _archive_deadline_parameters(session_db: Any) -> set[str]:
    """Explicit archive-read budget parameters the host exposes, if any."""
    try:
        parameters = inspect.signature(session_db.get_messages).parameters
    except (TypeError, ValueError):
        return set()
    return {"timeout", "deadline"} & set(parameters)


def _archive_call(session_db: Any, session_id: str, deadline: _Deadline | None, **kwargs):
    """One archive read, forwarding the remaining budget to hosts with an explicit timeout/deadline parameter."""
    if deadline is not None:
        supported = _archive_deadline_parameters(session_db)
        if "timeout" in supported:
            kwargs["timeout"] = max(0.0, deadline.remaining())
        elif "deadline" in supported:
            kwargs["deadline"] = deadline.at
    return session_db.get_messages(session_id, **kwargs)


def _iter_archive_pages(session_db: Any, session_id: str, deadline: _Deadline | None = None):
    """Yield archive pages newest-first, checking the recovery deadline between database reads.

    Each page is chronological within itself. With a deadline, hosts that cannot page (or otherwise bound)
    the read are unavailable rather than allowed to block the tool; without one, older Hermes keeps the
    former whole-read compatibility fallback.
    """
    variants = (dict(include_inactive=True, include_compacted=True, include_ancestors=True),
                dict(include_compacted=True, include_ancestors=True),
                dict(include_compacted=True))
    for kwargs in variants:
        try:
            offset = 0
            while offset < MAX_SCAN_ROWS:
                if deadline is not None:
                    deadline.check()
                limit = min(ARCHIVE_PAGE_ROWS, MAX_SCAN_ROWS - offset)
                page = _archive_call(session_db, session_id, deadline, **kwargs, limit=limit, offset=offset, latest=True)
                if deadline is not None:
                    deadline.check()
                if not page:
                    break
                yield list(page)
                if len(page) < limit:
                    break
                offset += len(page)
            return
        except TypeError:
            if deadline is not None:
                continue
            try:
                yield list(_archive_call(session_db, session_id, None, **kwargs))
                return
            except TypeError:
                continue
    if deadline is not None:
        if not _archive_deadline_parameters(session_db):
            raise _ArchiveUnavailable(
                "session archive recovery is unavailable on this Hermes host: it has no bounded archive read, "
                "so the recovery deadline cannot be honored"
            )
    yield list(_archive_call(session_db, session_id, deadline))


def _archived_messages(session_db: Any, session_id: str, deadline: _Deadline | None = None) -> list:
    """The bounded newest archive rows in chronological order, compaction-archived ones included."""
    pages = []
    for page in _iter_archive_pages(session_db, session_id, deadline):
        pages.insert(0, page)
    return [row for page in pages for row in page]


class _SessionLookup:
    """Archive lookup with structured short-ref candidate resolution.

    ``candidates`` inspects both identity indexes and gathers every matching
    canonical key mapped to its raw archived content; a key seen under differing
    raw content makes the read uncertain (None). ``__call__`` keeps the plain
    ``ref -> text | None`` contract: an 8-hex ref resolves only a sole
    candidate, a 16-hex ref its exact key lazily.
    """

    def __init__(self, session_db: Any, session_id: str,
                 make_ref: Callable[[dict, str], str],
                 project: Callable[[str], str] | None = None) -> None:
        self.db = session_db
        self.deadline: _Deadline | None = None
        self.sid = session_id
        self.maker = make_ref
        self.project = project
        self.rows: list[tuple[dict, str]] | None = None
        self._pages: list[list] = []
        self._page_iterator = None
        self._pages_complete = False
        self.indexes: list[dict[str, str]] = []
        self._entry_indexes: list[dict[str, tuple[str, str]]] = []
        self._digests: dict[str, str] | None = None

    def _page_iter(self):
        """Yield cached archive pages, then resume the underlying paged read without duplicating pages."""
        position = 0
        while True:
            if position < len(self._pages):
                yield self._pages[position]
            elif self._pages_complete:
                return
            else:
                if self._page_iterator is None:
                    self._page_iterator = iter(_iter_archive_pages(self.db, self.sid, self.deadline))
                try:
                    page = next(self._page_iterator)
                except StopIteration:
                    self._pages_complete = True
                    return
                except Exception:
                    self._page_iterator = None
                    self._pages = []
                    raise
                if len(page) > ARCHIVE_PAGE_ROWS:
                    page = page[-MAX_SCAN_ROWS:]
                self._pages.append(page)
                yield page
            position += 1

    @staticmethod
    def _tool_rows(page: list, deadline: _Deadline | None) -> list[tuple[dict, str]]:
        rows = []
        for row_position, row in enumerate(page):
            if deadline is not None and row_position % 64 == 0:
                deadline.check()
            if isinstance(row, dict) and row.get("role") == "tool" and isinstance(row.get("content"), str):
                rows.append((row, row["content"]))
        return rows

    def _project_entry(self, raw: str, tool: str) -> tuple[str, str, bool]:
        projected = self.project(raw) if self.project is not None else raw
        external = bool(is_untrusted_tool(tool) or has_untrusted_wrapper(raw) or has_untrusted_wrapper(projected))
        return projected, _safe_archive_tool(tool), external

    def _exact_archive_row(self, ref: str) -> tuple[str, str] | None:
        """An exact 16-hex hit ``(raw_content, tool_name)``, scanning newest pages first."""
        for fallback in (False, True):
            for page in self._page_iter():
                rows = self._tool_rows(page, self.deadline)
                index = _ref_entry_index(rows, self.maker, fallback=fallback, deadline=self.deadline)
                hit = index.get(ref)
                if hit is not None:
                    return hit
        return None

    def _exact_archive_text(self, ref: str) -> str | None:
        """An exact 16-hex hit, scanning newest pages first and stopping as soon as it is proved."""
        hit = self._exact_archive_row(ref)
        return hit[0] if hit is not None else None

    def _entry_index(self, position: int) -> dict[str, tuple[str, str]] | None:
        try:
            if self.rows is None:
                pages = list(self._page_iter())
                messages = [row for page in reversed(pages) for row in page]
                self.rows = []
                for row_position, row in enumerate(messages[-MAX_SCAN_ROWS:]):
                    if self.deadline is not None and row_position % 64 == 0:
                        self.deadline.check()
                    if isinstance(row, dict) and row.get("role") == "tool" and isinstance(row.get("content"), str):
                        self.rows.append((row, row["content"]))
            while len(self._entry_indexes) <= position and len(self._entry_indexes) < 2:
                entry_idx = _ref_entry_index(
                    self.rows, self.maker, fallback=bool(self._entry_indexes), deadline=self.deadline)
                self._entry_indexes.append(entry_idx)
                self.indexes.append({key: content for key, (content, _) in entry_idx.items()})
            return self._entry_indexes[position] if position < len(self._entry_indexes) else None
        except (_RecoveryTimeout, _ArchiveUnavailable):
            raise
        except Exception:
            return None

    def _index(self, position: int) -> dict[str, str] | None:
        if self._entry_index(position) is None:
            return None
        return self.indexes[position] if position < len(self.indexes) else None

    def vouch(self, ref: str, live_row: dict, from_digest: Callable[[dict, str], str]) -> str | None:
        """The projected original that an archived row proves for ``live_row``, else None.

        ``from_digest(row, sha256_hex)`` is ``make_ref`` for a known digest. The ref in a header names the
        message id *and* the original's hash, so it is reproduced here from the live row's own id and each
        archived row's raw content: a header copied onto another message, or one printed by a tool, matches
        nothing. More than one distinct archived original for the ref is refused.
        """
        try:
            if self._index(0) is None or not self.rows:
                return None
            if self._digests is None:
                self._digests = {}
                for position, (_, raw) in enumerate(self.rows):
                    if self.deadline is not None and position % 64 == 0:
                        self.deadline.check()
                    digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
                    self._digests.setdefault(digest, raw)
            # A ref was made from one id the message carried at the time (render._UID_KEYS order); the stored copy
            # can carry more ids than the in-memory one did, so each of the row's own ids is tried on its own.
            variants = [{key: live_row[key]} for key in ("_tool_call_uid", "message_uid", "tool_call_id")
                        if live_row.get(key)]
            if not variants:
                return None
            found = {raw for digest, raw in self._digests.items()
                     if any(from_digest(variant, digest).startswith(ref) for variant in variants)}
            if len(found) != 1:
                return None
            raw = next(iter(found))
            return self.project(raw) if self.project is not None else raw
        except (_RecoveryTimeout, _ArchiveUnavailable):
            raise
        except Exception:
            return None

    def candidate_entries(self, ref: str) -> dict[str, tuple[str, str, bool]] | None:
        found: dict[str, tuple[str, str]] = {}
        for position in (0, 1):
            index = self._entry_index(position)
            if index is None:
                return None
            for key in _matching_refs(index, ref):
                value, tool = index[key]
                if key in found:
                    if found[key][0] != value:
                        return None
                    if is_untrusted_tool(tool) and not is_untrusted_tool(found[key][1]):
                        found[key] = (value, tool)
                else:
                    found[key] = (value, tool)
        try:
            return {key: self._project_entry(value, tool) for key, (value, tool) in found.items()}
        except Exception:
            return None

    def candidates(self, ref: str) -> dict[str, str] | None:
        entries = self.candidate_entries(ref)
        if entries is None:
            return None
        return {key: text for key, (text, _, _) in entries.items()}

    def resolve_entry(self, ref: str) -> tuple[str, str, bool] | None:
        try:
            if len(ref) != 16:
                found = self.candidate_entries(ref)
                if not found or len(found) != 1:
                    return None
                return next(iter(found.values()))
            hit = self._exact_archive_row(ref)
            if hit is None:
                return None
            return self._project_entry(*hit)
        except (_RecoveryTimeout, _ArchiveUnavailable):
            raise
        except Exception:
            return None

    def __call__(self, ref: str) -> str | None:
        entry = self.resolve_entry(ref)
        return entry[0] if entry is not None else None


def session_lookup_factory(
    session_db: Any, session_id: str, make_ref: Callable[[dict, str], str],
    *, project: Callable[[str], str] | None = None,
) -> Callable[[str], str | None]:
    """A ``ref -> original text | None`` lookup over the archived tool rows of ``session_id``.

    The first call reads ``session_db.get_messages(session_id, include_compacted=True)`` (the
    compaction-archived originals included, and after a session rotation those of the parent sessions)
    and keeps the last ``MAX_SCAN_ROWS`` rows. Each tool
    row is indexed by the ref ``make_ref`` derives from its actual content, including raw content
    that resembles a Tameru marker; embedded references are never followed. A match returns that
    content. The scan is cached for the life of the returned callable, which
    never raises: any failure is a miss.
    """
    return _SessionLookup(session_db, session_id, make_ref, project)
