"""Regression: the engine module imported while ``agent.context_compressor`` is still mid-import.

Hermes' provider scan loads enabled ``hermes_agent.plugins`` entry points from inside the
compressor's own import chain (compressor -> model_metadata -> providers -> ``ep.load()``).
Before the base was resolved lazily, that import saw a partially initialized compressor module,
``_Base`` stayed ``None`` for the life of the process and the first ``TameruContextEngine(...)``
raised ``ImportError``. The subprocess below reproduces the hostile order: a compressor module
shell with no ``ContextCompressor`` attribute, the plugin import, then the completed host module.
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

from conftest import HERMES_REPO_ROOT, REAL_HERMES, STUB_ROOT

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

_SCRIPT = textwrap.dedent(
    """
    import json, os, sys, types

    plugin_root, agent_root, hermes_home = sys.argv[1:4]
    os.environ["HERMES_HOME"] = hermes_home
    sys.path.insert(0, agent_root)
    sys.path.insert(0, plugin_root)
    result = {}

    # The host module mid-import: present in sys.modules, ContextCompressor not yet defined.
    sys.modules["agent.context_compressor"] = types.ModuleType("agent.context_compressor")

    import hermes_tameru_plugin as pkg
    import hermes_tameru_plugin.engine as eng

    cls = eng.TameruContextEngine
    result["poisoned"] = "ContextCompressor" not in [c.__name__ for c in cls.__mro__]
    result["base_at_import"] = eng._Base is None

    # The host finishes importing: the real module replaces the shell.
    del sys.modules["agent.context_compressor"]
    import agent.context_compressor as host

    result["host_loaded"] = hasattr(host, "ContextCompressor")

    # First use resolves the base and repairs the class before any instance exists.
    from hermes_tameru_plugin.config import TameruSettings
    inst = cls(settings=TameruSettings(), config_context_length=128_000, _placeholder_context=True)
    result["constructed"] = True
    result["inherits_host"] = host.ContextCompressor in cls.__mro__
    result["is_host_engine"] = isinstance(inst, host.ContextCompressor)
    result["host_state"] = hasattr(inst, "threshold_tokens")

    # The production path: register(ctx) builds and registers the same repaired engine.
    registered = []
    ctx = types.SimpleNamespace(register_context_engine=registered.append)
    pkg.register(ctx)
    result["registered"] = [type(e).__name__ for e in registered]
    result["registered_is_host_engine"] = bool(registered) and isinstance(
        registered[0], host.ContextCompressor
    )
    print("RESULT " + json.dumps(result))
    """
)


def _run(tmp_path) -> dict:
    home = tmp_path / "home"
    home.mkdir()
    agent_root = HERMES_REPO_ROOT if REAL_HERMES else STUB_ROOT
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(PLUGIN_ROOT), str(agent_root), str(home)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith("RESULT ")]
    assert lines, f"no result\n{proc.stdout}\n{proc.stderr}"
    return json.loads(lines[-1][len("RESULT "):])


def test_engine_imported_during_partial_host_import_recovers(tmp_path):
    result = _run(tmp_path)
    assert result["poisoned"] is True, "the class must really have been created on the placeholder base"
    assert result["base_at_import"] is True
    assert result["host_loaded"] is True
    assert result["constructed"] is True
    assert result["inherits_host"] is True
    assert result["is_host_engine"] is True
    assert result["host_state"] is True
    assert result["registered"] == ["TameruContextEngine"]
    assert result["registered_is_host_engine"] is True
