"""Occurrence-aware pairing of tool results with the calls that produced them."""
from __future__ import annotations

from typing import Any

from .hermes_compat import _tc_get


def call_key(raw: Any) -> str:
    """The canonical pairing half of a tool-call id (``call_x`` out of ``call_x|fc_y``)."""
    value = raw.strip() if isinstance(raw, str) else ""
    return value.split("|", 1)[0].strip() or value


def lookup_call(table: dict[str, tuple[str, Any]], call_id: Any) -> tuple[str, Any]:
    """``(tool, raw args)`` of a call id; an id may be ``call_id|item_id``."""
    if isinstance(call_id, str):
        for key in (call_id, *call_id.split("|")):
            found = table.get(key.strip()) if key.strip() else None
            if found is not None and isinstance(found[0], str):
                return found
    return "", None


def has_reused_call_ids(messages: list[dict]) -> bool:
    """Whether more than one assistant call in ``messages`` uses one canonical id."""
    seen = set()
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        for tc in msg.get("tool_calls") or []:
            key = call_key(_tc_get(tc, "call_id")) or call_key(_tc_get(tc, "id"))
            if key in seen:
                return True
            seen.add(key)
    return False


def pair_tool_results(
    messages: list[dict], fallback: dict[str, tuple[str, Any]] | None = None,
) -> dict[int, tuple[str, Any]]:
    """``(tool, raw args)`` for each tool-result row index, paired by invocation occurrence.

    Providers may reuse one id for every call in a parallel batch, so a mapping keyed by id cannot
    represent the transcript. Results consume invocations in order; a result's own tool name breaks
    the tie first because an invalid call's error row can be written before earlier valid calls finish.
    """
    calls: dict[str, list[tuple[str, Any]]] = {}
    answered: dict[str, set[int]] = {}
    paired: dict[int, tuple[str, Any]] = {}
    for row_index, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = _tc_get(tc, "function", {})
                key = call_key(_tc_get(tc, "call_id")) or call_key(_tc_get(tc, "id"))
                if key:
                    calls.setdefault(key, []).append((_tc_get(fn, "name", "unknown"), _tc_get(fn, "arguments")))
        elif msg.get("role") == "tool" and msg.get("tool_call_id"):
            key = call_key(msg["tool_call_id"])
            entries = calls.get(key, [])
            used = answered.setdefault(key, set())
            open_indexes = [index for index in range(len(entries)) if index not in used]
            result_tool = msg.get("tool_name") or msg.get("name")
            index = next(
                (i for i in open_indexes if result_tool and entries[i][0] == result_tool),
                open_indexes[0] if open_indexes else None,
            )
            if index is not None:
                paired[row_index] = entries[index]
                used.add(index)
            elif entries:
                paired[row_index] = entries[-1]
            elif fallback is not None:
                tool, raw_args = lookup_call(fallback, msg["tool_call_id"])
                if tool:
                    paired[row_index] = (tool, raw_args)
    return paired
