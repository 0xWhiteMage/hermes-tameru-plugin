"""WP-P2-08 coverage for ``hermes_tameru_plugin.v2_bridge``.

Three layers: the default vendored v1.10.x engine must fall back inertly; a
self-contained fake ``tameru.api`` module (always runs) proves the bridge wires
events and adoption reports correctly; and — when ``TAMERU_V2_ENGINE_SRC``
names a v2 engine ``src`` directory — the REAL ``tameru.api`` runs the full
lifecycle end to end.
"""
from __future__ import annotations

import importlib
import os
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_tameru_plugin import v2_bridge


# ------------------------------------------------------------------ v1 fallback


def test_default_vendored_v1_engine_falls_back_inertly():
    bridge = v2_bridge.HermesV2Bridge()
    status = bridge.status()
    assert status.available is False
    assert status.mode == "v1_fallback"
    assert status.generation_id is None
    assert status.pending_proposals == 0
    assert bridge.mode == "v1_fallback"
    # every entry point returns None without raising or touching state
    assert bridge.emit_event("e1", "request_preparation") is None
    assert bridge.emit_event("e2", "model_switch", new_model="m2") is None
    assert bridge.confirm_adoption("deadbeef", candidate_id="c1", applied=True) is None
    assert bridge.status().pending_proposals == 0


def test_detect_v2_api_returns_none_for_the_vendored_v1_package():
    assert v2_bridge.detect_v2_api() is None


def test_detect_v2_api_rejects_a_module_missing_symbols():
    partial = types.ModuleType("partial.api")
    partial.ContextSession = object  # only one of the required symbols
    assert v2_bridge.detect_v2_api(partial) is None


# ------------------------------------------------------------------ fake v2 api


def _ns(**kw):
    return SimpleNamespace(**kw)


class _FakeAdapter:
    """Enough of LifecycleAdapter for the bridge: generation tracking,
    pending proposals, event/report recording."""

    def __init__(self, session, *, generation, capabilities):
        self.session = session
        self.generation = generation
        self.capabilities = capabilities
        self.pending_proposals: set[str] = set()
        self.events: list = []
        self.reports: list = []
        self.closed = False

    def handle_event(self, event):
        self.events.append(event)
        if event.event_type == "model_switch":
            self.generation = _ns(
                generation_id=self.generation.generation_id + 1,
                provider=event.new_provider or self.generation.provider,
                model=event.new_model or self.generation.model,
                chat_template_id=event.new_template_id or self.generation.chat_template_id,
                tokenizer_id=event.new_tokenizer_id or self.generation.tokenizer_id,
            )
            self.pending_proposals.clear()
            return _ns(accepted=True, reason="generation_advanced", proposal_digest=None)
        if event.event_type == "session_end":
            self.pending_proposals.clear()
            self.closed = True
            return _ns(accepted=True, reason="session_closed", proposal_digest=None)
        digest = f"digest-{event.event_id}"
        self.pending_proposals.add(digest)
        return _ns(
            accepted=True,
            reason="ok",
            proposal_digest=digest,
            decision_record=_ns(adoption_status="adoption_unknown"),
        )

    def reconcile_adoption(self, report):
        self.reports.append(report)
        if report.proposal_digest not in self.pending_proposals:
            raise ValueError("unknown or invalidated proposal_digest")
        self.pending_proposals.discard(report.proposal_digest)
        outcome = report.candidate_outcomes[0]
        return _ns(
            reconciliation="applied" if outcome.host_confirmed else "none",
            realised_count=lambda: 1 if outcome.host_confirmed else 0,
        )


class _FakeSession:
    def __init__(self, storage, auth, policy, *, scope=None, session_id, **_kw):
        # same contract as the real engine: session_id must be a
        # non-empty host identity
        if not session_id or not session_id.strip():
            raise ValueError("session_id must be a non-empty host identity")
        self.storage = storage
        self.auth = auth
        self.policy = policy
        self.scope = scope
        self.session_id = session_id
        self.revision = 0

    def state(self):
        return _ns(revision=self.revision)


def _fake_api() -> types.ModuleType:
    api = types.ModuleType("fake_tameru.api")
    api.__package__ = "fake_tameru"
    api.MemoryStore = lambda: _ns()
    api.PolicySnapshot = lambda **kw: _ns(**kw)
    api.ScopeKey = lambda **kw: _ns(**kw)
    api.AuthContext = lambda **kw: _ns(**kw)
    api.LifecycleGeneration = lambda **kw: _ns(**kw)
    api.HostCapabilities = lambda **kw: _ns(**kw)
    api.LifecycleEvent = lambda **kw: _ns(**kw)
    api.HostAdoptionReport = lambda **kw: _ns(**kw)
    api.CandidateOutcome = lambda **kw: _ns(**kw)
    api.ContextSession = _FakeSession
    api.LifecycleAdapter = _FakeAdapter
    return api


def test_bridge_wires_the_v2_surface_when_present():
    api = _fake_api()
    bridge = v2_bridge.HermesV2Bridge(
        api_module=api, budget_tokens=4096, tenant="t1", branch="b1",
        session_id="chat-17")
    status = bridge.status()
    assert status.available is True and status.mode == "v2_native"
    assert status.generation_id == 1 and status.pending_proposals == 0
    # the session identity binds scope and session to the same id
    assert (bridge._session.session_id
            == bridge._session.scope.session == "chat-17")

    outcome = bridge.emit_event(
        "evt-1", "request_preparation",
        provenance="observed", cache_state="warm",
        budget_current=100, budget_target=200,
    )
    assert outcome is not None and outcome.proposal_digest == "digest-evt-1"
    (event,) = bridge._adapter.events
    assert event.event_type == "request_preparation"
    assert event.generation_id == 1
    assert event.provenance == "observed" and event.cache_state == "warm"
    assert event.committed_revision == 0
    assert event.budget_current == 100 and event.budget_target == 200
    assert bridge.status().pending_proposals == 1

    receipt = bridge.confirm_adoption(
        "digest-evt-1", candidate_id="cand-1", applied=True, reason_code="ok")
    assert receipt.reconciliation == "applied" and receipt.realised_count() == 1
    (report,) = bridge._adapter.reports
    assert report.proposal_digest == "digest-evt-1"
    assert report.generation_id == 1
    (candidate,) = report.candidate_outcomes
    assert candidate.candidate_id == "cand-1"
    assert candidate.furthest_stage == "host_applied" and candidate.host_confirmed is True
    assert bridge.status().pending_proposals == 0


def test_confirm_adoption_rejected_maps_to_rejected_stage():
    api = _fake_api()
    bridge = v2_bridge.HermesV2Bridge(api_module=api)
    bridge.emit_event("evt-1", "request_preparation")
    receipt = bridge.confirm_adoption("digest-evt-1", candidate_id="cand-1", applied=False)
    assert receipt.reconciliation == "none" and receipt.realised_count() == 0
    (report,) = bridge._adapter.reports
    (candidate,) = report.candidate_outcomes
    assert candidate.furthest_stage == "rejected" and candidate.host_confirmed is False


def test_model_switch_advances_generation_and_clears_pending():
    api = _fake_api()
    bridge = v2_bridge.HermesV2Bridge(api_module=api, provider="p", model="m")
    bridge.emit_event("evt-1", "request_preparation")
    assert bridge.status().pending_proposals == 1
    outcome = bridge.emit_event("evt-2", "model_switch", new_provider="p2", new_model="m2")
    assert outcome.reason == "generation_advanced"
    status = bridge.status()
    assert status.generation_id == 2 and status.pending_proposals == 0
    # the next event is stamped with the NEW generation
    bridge.emit_event("evt-3", "request_preparation")
    assert bridge._adapter.events[-1].generation_id == 2
    # a stale-generation report fails open to None
    assert bridge.confirm_adoption("digest-evt-1", candidate_id="c", applied=True) is None


def test_session_end_closes_the_adapter():
    api = _fake_api()
    bridge = v2_bridge.HermesV2Bridge(api_module=api)
    outcome = bridge.emit_event("evt-1", "session_end")
    assert outcome.reason == "session_closed"
    assert bridge._adapter.closed is True


def test_a_broken_v2_surface_falls_back_instead_of_raising():
    api = _fake_api()
    api.ContextSession = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    bridge = v2_bridge.HermesV2Bridge(api_module=api)
    assert bridge.status().mode == "v1_fallback"
    assert bridge.emit_event("e", "request_preparation") is None


def test_blank_session_id_falls_back_without_raising():
    # the engine rejects a blank session identity; the bridge must fail
    # open to v1_fallback rather than change what the host would send
    api = _fake_api()
    bridge = v2_bridge.HermesV2Bridge(api_module=api, session_id=" ")
    assert bridge.status().mode == "v1_fallback"
    assert bridge.emit_event("e", "request_preparation") is None


# ------------------------------------------------------------------ real v2 engine


def test_real_v2_engine_end_to_end(monkeypatch):
    where = os.environ.get("TAMERU_V2_ENGINE_SRC", "").strip()
    if not where:
        pytest.skip("set TAMERU_V2_ENGINE_SRC to a v2 engine src directory")
    src = Path(where).resolve()
    assert (src / "tameru" / "api.py").is_file()
    monkeypatch.syspath_prepend(str(src))
    api = importlib.import_module("tameru.api")
    assert Path(api.__file__).resolve() == src / "tameru" / "api.py"

    bridge = v2_bridge.HermesV2Bridge(api_module=api)
    status = bridge.status()
    assert status.available is True and status.mode == "v2_native"
    assert status.generation_id == 1

    outcome = bridge.emit_event(
        "evt-1", "request_preparation",
        provenance="observed", cache_state="warm",
        budget_current=100, budget_target=200,
    )
    assert outcome is not None
    assert outcome.decision_record.adoption_status == "adoption_unknown"
    digest = outcome.proposal_digest
    assert digest

    receipt = bridge.confirm_adoption(digest, candidate_id="cand-1", applied=True)
    assert receipt is not None
    assert receipt.reconciliation == "applied"
    assert receipt.realised_count() == 1
    assert bridge.status().pending_proposals == 0

    outcome2 = bridge.emit_event("evt-2", "request_preparation", provenance="observed")
    assert outcome2 is not None and outcome2.proposal_digest
    receipt2 = bridge.confirm_adoption(outcome2.proposal_digest, candidate_id="cand-2", applied=False)
    assert receipt2 is not None
    assert receipt2.reconciliation == "none"
    assert receipt2.realised_count() == 0

    switch = bridge.emit_event(
        "evt-3", "model_switch", new_provider="other", new_model="model-2")
    assert switch is not None and switch.reason == "generation_advanced"
    assert bridge.status().generation_id == 2

    # a proposal minted before the switch was invalidated: fails open to None
    outcome4 = bridge.emit_event("evt-4", "request_preparation", provenance="observed")
    assert outcome4 is not None and outcome4.proposal_digest
    switch2 = bridge.emit_event("evt-5", "model_switch", new_model="model-3")
    assert switch2 is not None
    assert bridge.confirm_adoption(outcome4.proposal_digest, candidate_id="cand-4", applied=True) is None

    end = bridge.emit_event("evt-6", "session_end")
    assert end is not None and end.reason == "session_closed"
    assert bridge._adapter.closed is True

    # invalid session identity fails open against the real engine too
    assert (v2_bridge.HermesV2Bridge(api_module=api, session_id=" ").mode
            == "v1_fallback")
