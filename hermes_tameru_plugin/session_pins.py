"""Per-chat persistence of the user's pinned instructions, mirroring ``session_edits``.

The plugin's own chat store (``chat_store``) holds a small versioned record of the pinned lines (at most ``MAX_PINS`` of ``PIN_CHARS``
characters), a rebind or a host-compression rotation carries it over, and a record that does not parse is ignored.
Persisting is best effort: the in-memory pins always apply.
"""
from __future__ import annotations

PART = "pins"


def _owner(engine):
    return getattr(engine, "_chat_store", None), getattr(engine, "_session_id", "") or ""


def write_record(engine, pins: list[str]) -> bool:
    """Write one exact pins payload. The caller owns any lifecycle locking needed for atomic publication."""
    try:
        store, sid = _owner(engine)
        if store is None or not sid:
            return False
        return store.write(sid, PART, {"version": 1, "pins": pins})
    except Exception:
        return False


def save(engine) -> bool:
    """Write the current pins for the bound chat. Never raises: False means 'kept in memory only'."""
    try:
        with engine._activity.lifecycle_lock:
            return write_record(engine, engine._pins.durable_items())
    except Exception:
        return False


def bind_pins(engine, *, rotation: bool = False) -> None:
    """Read this chat's saved pins, or carry the current ones across a host-compression rotation."""
    try:
        if rotation:
            save(engine)
            return
        store, sid = _owner(engine)
        if store is None or not sid:
            return
        record = store.read(sid, PART)
        if isinstance(record, dict) and record.get("version") == 1:
            issue = engine._pins.load(record.get("pins"))
            warnings = getattr(engine, "_warnings", None)
            if issue and isinstance(warnings, list) and issue not in warnings:
                warnings.append(issue)
    except Exception:
        return
