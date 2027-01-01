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


def call_id_table(result: list[dict], table: dict) -> dict:
    """``table`` re-keyed by ``tool_call_id`` for the plugin's pairing helpers.

    Current upstream hands the prune seam an index-keyed ``calls`` map (``result index -> (tool,
    raw args)``); older Hermes and the plugin's own builders hand the call-id keyed form. Int keys
    are re-keyed through each row's ``tool_call_id``; anything else passes through unchanged.
    """
    if not table or not all(isinstance(k, int) for k in table):
        return table
    view: dict[str, tuple[str, Any]] = {}
    for i, pair in table.items():
        if 0 <= i < len(result):
            call_id = result[i].get("tool_call_id")
            if isinstance(call_id, str) and call_id:
                view[call_id] = pair
    return view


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
    represent the transcript. Results consume occurrences of one assistant turn in order; a result's
    own tool name breaks the tie first because an invalid call's error row can be written before
    earlier valid calls finish. An unanswered id repeated by a later assistant turn is treated as an
    abandoned intent plus a retry, so the retry owns the next result.
    """
    calls: dict[str, list[tuple[str, Any, int]]] = {}
    open_calls: dict[str, list[int]] = {}
    paired: dict[int, tuple[str, Any]] = {}
    for row_index, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = _tc_get(tc, "function", {})
                key = call_key(_tc_get(tc, "call_id")) or call_key(_tc_get(tc, "id"))
                if key:
                    entries = calls.setdefault(key, [])
                    open_indexes = open_calls.setdefault(key, [])
                    if open_indexes and entries[open_indexes[0]][2] != row_index:
                        open_indexes.clear()
                    open_indexes.append(len(entries))
                    entries.append((_tc_get(fn, "name", "unknown"), _tc_get(fn, "arguments"), row_index))
        elif msg.get("role") == "tool" and msg.get("tool_call_id"):
            key = call_key(msg["tool_call_id"])
            entries = calls.get(key, [])
            open_indexes = open_calls.get(key, [])
            result_tool = msg.get("tool_name") or msg.get("name")
            position = next(
                (pos for pos, i in enumerate(open_indexes) if result_tool and entries[i][0] == result_tool),
                0 if open_indexes else None,
            )
            if position is not None:
                paired[row_index] = entries[open_indexes.pop(position)][:2]
            elif entries:
                paired[row_index] = entries[-1][:2]
            elif fallback is not None:
                tool, raw_args = lookup_call(fallback, msg["tool_call_id"])
                if tool:
                    paired[row_index] = (tool, raw_args)
    return paired
