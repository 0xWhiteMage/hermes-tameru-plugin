"""Real-Hermes session storage harness.

Pinned Hermes only has ``SessionDB``; current Hermes writes through the public persistence handle while
still supplying the restricted legacy reader for compatibility. This harness keeps that distinction
explicit: setup writes and commit interception use ``persistence`` when available, with the legacy DB only
as the compatibility reader/host object and as the pinned-host fallback.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


class _RepositoryProxy:
    """Attribute-forwarding test seam: monkeypatching a verb here intercepts the engine, not setup writes."""

    def __init__(self, repo: Any) -> None:
        self._repo = repo

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repo, name)


class _PersistenceProxy:
    def __init__(self, store: Any) -> None:
        self._store = store
        self.messages = _RepositoryProxy(store.messages)
        self.sessions = _RepositoryProxy(store.sessions)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)




class _NativeSessionReader:
    """The legacy reader shape backed only by this harness's native persistence repositories."""

    def __init__(self, session: "RealSession") -> None:
        self._session = session

    def get_messages(self, session_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self._session.wire_rows(session_id, **kwargs)

    def get_messages_as_conversation(self, session_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self._session.conversation(session_id, **kwargs)


class RealSession:
    """One test session database, backed by native persistence on current Hermes."""

    def __init__(self, path: Path | str) -> None:
        from hermes_state import SessionDB

        self.path = Path(path)
        self.db = SessionDB(self.path)
        self.store = None
        self.persistence = None
        self.native_reader = _NativeSessionReader(self)
        try:
            from persistence_assembly import open_persistence, profile_scope
        except ImportError:
            return
        self.store = open_persistence(profile_scope(home=self.path.parent))
        self.persistence = _PersistenceProxy(self.store)

    @property
    def native(self) -> bool:
        return self.store is not None

    @property
    def reader(self) -> Any:
        """The only history reader a test binds: native on current Hermes, legacy on the pinned host."""
        return self.native_reader if self.native else self.db

    def bind(self, engine: Any, session_id: str, *, native_only: bool = False) -> None:
        session_db = self.reader if native_only else self.db
        engine.bind_session_state(session_db=session_db, session_id=session_id, persistence=self.persistence)

    def create_session(self, session_id: str, source: str, **kwargs: Any) -> str:
        if not self.native:
            return self.db.create_session(session_id, source, **kwargs)
        from persistence.conversation.sessions import NewSession

        return str(self.store.sessions.create(NewSession(session_id=session_id, source=source, **kwargs)))

    def end_session(self, session_id: str, reason: str) -> None:
        if not self.native:
            return self.db.end_session(session_id, reason)
        return self.store.sessions.end(session_id, reason)

    def append_rows(self, session_id: str, rows: list[dict[str, Any]]) -> int:
        if not self.native:
            return self.db.append_messages_batch(session_id, rows)
        from persistence.conversation.messages import NewMessage, stamp_live

        result = self.store.messages.append_batch(session_id, [NewMessage.from_live(row) for row in rows])
        stamp_live(rows, result)
        return result.inserted

    def append_message(self, session_id: str, role: str, content: Any = None, **kwargs: Any) -> int:
        if not self.native:
            return self.db.append_message(session_id, role, content, **kwargs)
        row = {"role": role, "content": content, **kwargs}
        row.pop("compression_lock_holder", None)  # the storage interface fences appends by turn lease only
        turn_lease_ttl_seconds = row.pop("turn_lease_ttl_seconds", 300.0)
        turn_lease_holder = row.pop("turn_lease_holder", None)
        from persistence.conversation.messages import NewMessage

        return int(self.store.messages.append(session_id, NewMessage.from_live(row),
                                              turn_lease_holder=turn_lease_holder, turn_lease_ttl_seconds=turn_lease_ttl_seconds))

    def conversation(self, session_id: str, include_ancestors: bool = False, include_inactive: bool = False,
                     repair_alternation: bool = False, include_row_ids: bool = False,
                     include_compacted: bool = False) -> list[dict[str, Any]]:
        if not self.native:
            return self.db.get_messages_as_conversation(
                session_id, include_ancestors=include_ancestors, include_inactive=include_inactive,
                repair_alternation=repair_alternation, include_row_ids=include_row_ids,
                include_compacted=include_compacted)
        from persistence.conversation.messages import ConversationRequest, TranscriptView

        view = TranscriptView.ALL if include_inactive else (
            TranscriptView.DISPLAY if include_compacted else TranscriptView.ACTIVE)
        rows = self.store.messages.read_conversation(session_id, ConversationRequest(
            view=view, include_lineage=include_ancestors, repair_alternation=repair_alternation,
            include_row_ids=include_row_ids))
        return [row.as_openai_message() for row in rows]

    def wire_rows(self, session_id: str, include_inactive: bool = False, include_compacted: bool = False,
                  **kwargs: Any) -> list[dict[str, Any]]:
        if not self.native:
            return self.db.get_messages(session_id, include_inactive=include_inactive,
                                        include_compacted=include_compacted, **kwargs)
        from persistence.conversation.messages import TranscriptRead, TranscriptView

        view = TranscriptView.ALL if include_inactive else (
            TranscriptView.DISPLAY if include_compacted else TranscriptView.ACTIVE)
        rows = self.store.messages.read_transcript(session_id, TranscriptRead(
            view=view, limit=kwargs.get("limit"), offset=kwargs.get("offset", 0),
            latest=kwargs.get("latest", False), after_id=kwargs.get("after_id"),
            include_lineage=kwargs.get("include_ancestors", False)))
        return [row.as_wire_row() for row in rows]

    def active_watermark(self, session_id: str) -> int:
        if not self.native:
            return self.db.get_active_message_watermark(session_id)
        watermark = self.store.messages.active_watermark(session_id)
        return int(watermark.last_active) if watermark.last_active is not None else 0

    def compact(self, session_id: str, rows: list[dict[str, Any]], **kwargs: Any) -> int:
        """Commit a full compaction through the native handle; pinned Hermes uses its legacy equivalent."""
        if not self.native:
            return self.db.archive_and_compact(session_id, rows, **kwargs)
        from agent.conversation_compression_archive import held_message
        from persistence.conversation.messages import (
            HeldCoverage, NewMessage, Watermark, stamp_live,
        )
        from persistence.core.identity import MessageId

        def held(key: str):
            messages = kwargs.get(key)
            return None if messages is None else tuple(held_message(m) for m in messages if isinstance(m, dict))

        watermark, covered_ids = kwargs.get("watermark"), kwargs.get("covered_ids")
        result = self.store.messages.compact(
            session_id, [NewMessage.from_live(row) for row in rows],
            watermark=None if watermark is None else Watermark(MessageId(int(watermark)) if watermark else None),
            carried_tail_count=kwargs.get("tail_count", 0), lock_holder=kwargs.get("lock_holder"),
            model_config_patch=kwargs.get("model_config_patch"), carried=held("carried_messages") or (),
            coverage=None if covered_ids is None else HeldCoverage(
                covered_ids=tuple(MessageId(int(i)) for i in covered_ids),
                unresolved=held("unresolved_held") or ()),
            held_for_cas=held("held_for_cas"))
        stamp_live(rows, result)
        return result.active_count

    def commit_implementation(self) -> Any:
        """The exact commit callable the host-generation interception should forward to."""
        return self.store.messages.compact if self.native else self.db.archive_and_compact

    def intercept_compact(self, fn: Any) -> None:
        """Intercept the engine's full compaction commit on either host generation."""
        if self.native:
            self.persistence.messages.compact = fn
        else:
            self.db.archive_and_compact = fn

    def get_model_config_value(self, session_id: str, key: str, default: Any = None) -> Any:
        if not self.native:
            return self.db.get_session_model_config_value(session_id, key, default)
        return self.store.sessions.get_model_config_value(session_id, key, default)

    def patch_model_config(self, session_id: str, patch: dict[str, Any]) -> None:
        if not self.native:
            return self.db.patch_session_model_config(session_id, patch)
        self.store.sessions.patch_model_config(session_id, patch)

    def close(self) -> None:
        if self.store is not None:
            self.store.close()
        self.db.close()
