"""WP-P2-08: thin fail-open bridge onto the engine's v2 API surface.

The vendored engine today is v1.10.x — ``hermes_tameru_plugin.tameru`` has no
``api`` module — so the bridge detects the absence and stays inert
(``mode="v1_fallback"``): every method returns ``None`` and nothing is
constructed. When a v2 engine is vendored (or an api module is injected via
``api_module`` for tests), it wires ``MemoryStore`` + ``PolicySnapshot`` +
``ScopeKey`` + ``ContextSession`` + ``LifecycleGeneration`` +
``HostCapabilities`` + ``LifecycleAdapter`` and forwards lifecycle events and
host adoption reports. Every public method fails open — ``None`` on fallback,
on engine errors, or on malformed input — so a broken bridge can never change
the chat Hermes would send without it.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass
from typing import Any

# The v2 symbols the bridge needs; ``tameru.api`` exports all of them.
_REQUIRED_V2_SYMBOLS = (
    "ContextSession",
    "LifecycleAdapter",
    "HostCapabilities",
    "LifecycleEvent",
    "LifecycleGeneration",
    "HostAdoptionReport",
    "MemoryStore",
    "PolicySnapshot",
    "ScopeKey",
    "AuthContext",
)

# Least-privilege storage rights required by the Hermes v2 lifecycle bridge
# (read/write/commit/journal for lifecycle events & adoption reconciliation,
# plus restore matching HostCapabilities.supported_operations). Privileged
# administration and destructive/transfer rights (admin, delete, gc, export,
# import, retention_apply, journal_compact, blob_write, lease) are withheld.
_BRIDGE_RIGHTS = frozenset({"read", "write", "commit", "restore", "journal"})


@dataclass(frozen=True)
class V2BridgeStatus:
    """What the bridge found and holds — content-free counts only."""

    available: bool
    mode: str  # "v2_native" | "v1_fallback"
    generation_id: int | None = None
    pending_proposals: int = 0


def detect_v2_api(api_module: Any | None = None) -> Any | None:
    """The v2 ``tameru.api`` surface, or ``None`` when it is not there.

    With ``api_module=None`` the plugin's own vendored ``.tameru.api`` is
    tried — absent on the v1.10.x engine, present once a v2 engine is
    vendored. An explicit module is checked the same way, which is how tests
    inject a real v2 engine without touching the vendored tree.
    """
    if api_module is None:
        try:
            from .tameru import api as api_module
        except Exception:
            return None
    for name in _REQUIRED_V2_SYMBOLS:
        if not hasattr(api_module, name):
            return None
    return api_module


def _candidate_outcome_cls(api: Any) -> Any | None:
    """``CandidateOutcome`` is not re-exported by ``tameru.api``; resolve it from
    the api module's own package (``<pkg>.context_planner.v2``), then the bare
    ``tameru`` tree. ``None`` when unresolvable — ``confirm_adoption`` then
    fails open."""
    cls = getattr(api, "CandidateOutcome", None)
    if cls is not None:
        return cls
    package = getattr(api, "__package__", "") or ""
    candidates = [f"{package}.context_planner.v2" if package else "", "tameru.context_planner.v2"]
    for modname in candidates:
        if not modname:
            continue
        try:
            module = importlib.import_module(modname)
        except Exception:
            continue
        cls = getattr(module, "CandidateOutcome", None)
        if cls is not None:
            return cls
    return None


class HermesV2Bridge:
    """The host's seat at the v2 lifecycle table: events in, adoption reports
    back. Inert on a v1 engine; fully wired on a v2 one."""

    def __init__(
        self,
        *,
        provider: str = "hermes",
        model: str = "unknown",
        chat_template_id: str = "default",
        tokenizer_id: str = "default",
        budget_tokens: int = 8192,
        tenant: str = "hermes",
        branch: str = "main",
        session_id: str = "default",
        capabilities: tuple[str, ...] = ("cache_state",),
        api_module: Any | None = None,
    ) -> None:
        self._api: Any | None = None
        self._session: Any | None = None
        self._adapter: Any | None = None
        self._auth: Any | None = None
        self._candidate_outcome: Any | None = None
        api = detect_v2_api(api_module)
        if api is not None:
            try:
                self._open(
                    api,
                    provider=provider,
                    model=model,
                    chat_template_id=chat_template_id,
                    tokenizer_id=tokenizer_id,
                    budget_tokens=budget_tokens,
                    tenant=tenant,
                    branch=branch,
                    session_id=session_id,
                    capabilities=capabilities,
                )
            except Exception:
                # fail-open: a v2 surface that cannot be wired is the same as none
                self._api = self._session = self._adapter = None
                self._candidate_outcome = None
        if self._adapter is None:
            self._mode = "v1_fallback"
        else:
            self._mode = "v2_native"

    def _open(
        self,
        api: Any,
        *,
        provider: str,
        model: str,
        chat_template_id: str,
        tokenizer_id: str,
        budget_tokens: int,
        tenant: str,
        branch: str,
        session_id: str,
        capabilities: tuple[str, ...],
    ) -> None:
        store = api.MemoryStore()
        policy = api.PolicySnapshot(strategy="extract", budget_tokens=budget_tokens, pin_count=0)
        scope = api.ScopeKey(tenant=tenant, branch=branch, session=session_id)
        engine_rights = getattr(api, "STORAGE_RIGHTS", None)
        rights = (_BRIDGE_RIGHTS & frozenset(engine_rights)) if engine_rights else _BRIDGE_RIGHTS
        auth = api.AuthContext(
            principal="hermes-v2-bridge",
            rights=rights,
            branch=branch,
            epoch=1,
            tenant=tenant,
        )
        session = api.ContextSession(
            store, auth, policy, scope=scope, session_id=session_id)
        generation = api.LifecycleGeneration(
            generation_id=1,
            provider=provider,
            model=model,
            chat_template_id=chat_template_id,
            tokenizer_id=tokenizer_id,
        )
        host_capabilities = api.HostCapabilities(
            supported_observations=frozenset(capabilities),
            supported_operations=frozenset({"compact", "restore"}),
        )
        adapter = api.LifecycleAdapter(session, generation=generation, capabilities=host_capabilities)
        self._api = api
        self._session = session
        self._adapter = adapter
        self._auth = auth
        self._candidate_outcome = _candidate_outcome_cls(api)

    @property
    def mode(self) -> str:
        return self._mode

    def status(self) -> V2BridgeStatus:
        """``v1_fallback`` with ``available=False`` on a v1 engine; live counts on v2."""
        if self._adapter is None:
            return V2BridgeStatus(available=False, mode="v1_fallback")
        return V2BridgeStatus(
            available=True,
            mode="v2_native",
            generation_id=self._adapter.generation.generation_id,
            pending_proposals=len(self._adapter.pending_proposals),
        )

    def emit_event(
        self,
        event_id: str,
        event_type: str,
        *,
        provenance: str = "unknown",
        cache_state: str = "unknown",
        budget_current: int | None = None,
        budget_target: int | None = None,
        new_provider: str | None = None,
        new_model: str | None = None,
        new_template_id: str | None = None,
        new_tokenizer_id: str | None = None,
    ) -> Any | None:
        """One lifecycle event through ``LifecycleAdapter.handle_event`` — the
        ``LifecycleOutcome``, or ``None`` on fallback or any engine error."""
        if self._api is None or self._session is None or self._adapter is None:
            return None
        try:
            api = self._api
            event = api.LifecycleEvent(
                event_id=event_id,
                event_type=event_type,
                generation_id=self._adapter.generation.generation_id,
                provenance=provenance,
                committed_revision=self._session.state().revision,
                cache_state=cache_state,
                budget_current=budget_current,
                budget_target=budget_target,
                new_provider=new_provider,
                new_model=new_model,
                new_template_id=new_template_id,
                new_tokenizer_id=new_tokenizer_id,
            )
            return self._adapter.handle_event(event)
        except Exception:
            return None

    def shorten(self, text: str, query: str = "") -> str | None:
        """``text`` as v2 would show it for ``query``, led by a line naming the stored original; None when v2 declines, when the
        result is not smaller, or when the exact original cannot be read back."""
        if self._session is None:
            return None
        try:
            decision = self._session.step(lossy_compress=True, original_input=text, query=query)
            if decision.projection is None or decision.blob_ref is None:
                return None
            stored = self._session.restore(decision.blob_ref)
            if not isinstance(stored, tuple) or stored[0] != text.encode("utf-8", "surrogatepass"):
                return None
            body = "".join(m.text for m in decision.projection.messages
                           if any(p.meta("tameru.step_result") == "1" for p in m.parts))
            short = f"[tameru:v2 ref={decision.blob_ref}]\n{body}"
            return short if body and len(short) < len(text) else None
        except Exception:
            return None

    def plan_request(self, event_id: str, *, cache_state: str, keep: tuple[str, int, int],
                     compact: tuple[str, int, int]) -> str | None:
        """``keep_now`` or ``compact``: v2's planner choosing between two whole transcripts, each given as
        ``(digest, tokens, leading tokens shared with the previous request)``. None on any failure. The proposal is
        reported back as not applied: nothing here ever changes the chat."""
        if self._api is None or self._session is None or self._adapter is None:
            return None
        try:
            api = self._api
            keep_now, shorter = (
                api.HostTransaction(action=action, content_digest=digest, rendered_tokens=tokens,
                                    verified_prefix_tokens=shared)
                for action, (digest, tokens, shared) in (("keep_now", keep), ("compact", compact)))
            outcome = self._adapter.handle_event(api.LifecycleEvent(
                event_id=event_id,
                event_type="request_preparation",
                generation_id=self._adapter.generation.generation_id,
                provenance="unknown" if cache_state == "unknown" else "observed",
                committed_revision=self._session.state().revision,
                cache_state=cache_state,
            ), auth_context=self._auth, transactions=(keep_now, shorter))
            if not outcome.accepted or outcome.transaction is None:
                return None
            if outcome.proposal_digest is not None:
                self.confirm_adoption(outcome.proposal_digest, candidate_id=outcome.transaction.action,
                                      applied=False, reason_code="shadow_only")
            return outcome.transaction.action
        except Exception:
            return None

    def confirm_adoption(
        self,
        proposal_digest: str,
        *,
        candidate_id: str,
        applied: bool,
        reason_code: str = "ok",
        cache_state_at_apply: str = "unknown",
    ) -> Any | None:
        """The host's post-hoc account of one pending proposal — an
        ``AdoptionReceipt`` from ``reconcile_adoption``, or ``None`` on
        fallback, an unresolvable ``CandidateOutcome``, or any engine error
        (unknown/stale digests included — AD-10 stays the funnel's call)."""
        if (
            self._api is None
            or self._session is None
            or self._adapter is None
            or self._candidate_outcome is None
        ):
            return None
        try:
            api = self._api
            outcome = self._candidate_outcome(
                candidate_id=candidate_id,
                furthest_stage=("host_applied" if applied else "rejected"),
                reason_code=reason_code,
                host_confirmed=applied,
            )
            report = api.HostAdoptionReport(
                proposal_digest=proposal_digest,
                committed_revision=self._session.state().revision,
                generation_id=self._adapter.generation.generation_id,
                candidate_outcomes=(outcome,),
                cache_state_at_apply=cache_state_at_apply,
            )
            return self._adapter.reconcile_adoption(report)
        except Exception:
            return None


__all__ = ["HermesV2Bridge", "V2BridgeStatus", "detect_v2_api"]
