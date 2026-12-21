"""Regression: the provider scan importing the plugin package mid-host-import.

Hermes' provider scan loads enabled ``hermes_agent.plugins`` entry points from inside
``agent.context_compressor``'s own import chain (compressor -> model_metadata ->
providers -> ``ep.load()``). ``ep.load()`` imports only the ``hermes_tameru_plugin``
package and never calls ``register()`` — PluginManager does, after host init. The
package must therefore not import ``engine.py`` eagerly: the engine's compressor
base would bind to a partially initialized module and the class would be built on
``object`` for the life of the process.

The subprocess below reproduces that order: a compressor module shell with no
``ContextCompressor`` attribute, the package import (the ``ep.load()`` equivalent),
the completed host module, then a PluginManager-style ``register(ctx)``.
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

    # ep.load() equivalent: the provider scan imports the package only.
    import hermes_tameru_plugin as pkg
    result["engine_imported_during_scan"] = "hermes_tameru_plugin.engine" in sys.modules

    # Lazy public attributes must refuse during the window, not poison the class.
    try:
        pkg.TameruContextEngine
        result["attr_during_window"] = "resolved"
    except ImportError:
        result["attr_during_window"] = "refused"
    result["engine_still_unimported"] = "hermes_tameru_plugin.engine" not in sys.modules

    # The host finishes importing: the real module replaces the shell.
    del sys.modules["agent.context_compressor"]
    import agent.context_compressor as host

    # PluginManager-style register(ctx) after host init.
    registered = []
    ctx = types.SimpleNamespace(register_context_engine=registered.append)
    pkg.register(ctx)
    result["registered"] = [type(e).__name__ for e in registered]
    result["is_host_engine"] = bool(registered) and isinstance(
        registered[0], host.ContextCompressor
    )
    cls = type(registered[0]) if registered else None
    result["normal_class_bases"] = bool(
        cls is not None and host.ContextCompressor in cls.__bases__
    )

    # The public lazy attributes resolve to the same normally-created class.
    from hermes_tameru_plugin import ExtractiveContextEngine, TameruContextEngine
    result["alias_is_same_class"] = TameruContextEngine is ExtractiveContextEngine
    result["attr_is_registered_class"] = bool(
        registered and TameruContextEngine is cls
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


def test_package_import_during_partial_host_import_stays_clean(tmp_path):
    result = _run(tmp_path)
    # The scan must not pull in engine.py while the compressor is mid-import.
    assert result["engine_imported_during_scan"] is False
    # Lazy attribute access during the window fails loudly instead of
    # building the class on the object placeholder.
    assert result["attr_during_window"] == "refused"
    assert result["engine_still_unimported"] is True
    # After host init, register(ctx) builds and registers a real host-base engine.
    assert result["registered"] == ["TameruContextEngine"]
    assert result["is_host_engine"] is True
    # The class statement itself ran with the real base — no __bases__ repair.
    assert result["normal_class_bases"] is True
    assert result["alias_is_same_class"] is True
    assert result["attr_is_registered_class"] is True
