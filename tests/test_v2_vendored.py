"""The vendored v2 engine stays shadow-only: importable as
``hermes_tameru_plugin.tameru_v2`` with top-level ``tameru`` imports
blocked, and never pulled in by plugin registration.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _v2_modules() -> set[str]:
    return {name for name in sys.modules
            if name == "hermes_tameru_plugin.tameru_v2"
            or name.startswith("hermes_tameru_plugin.tameru_v2.")}


def test_tameru_v2_api_imports_with_tameru_blocked() -> None:
    """Fresh interpreter with a meta-path blocker on ``tameru``/``tameru.*``:
    the shadow package must import ``api`` without touching the live
    engine — any absolute ``tameru`` import inside it would raise."""
    code = (
        "import importlib, sys\n"
        "class _Blocker:\n"
        "    def find_spec(self, fullname, path=None, target=None):\n"
        "        if fullname == 'tameru' or fullname.startswith('tameru.'):\n"
        "            raise ImportError('blocked for test: ' + fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _Blocker())\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "import hermes_tameru_plugin\n"
        "before = set(sys.modules)\n"
        "try:\n"
        "    import tameru\n"
        "    raise SystemExit('top-level tameru import was not blocked')\n"
        "except ImportError:\n"
        "    pass\n"
        "importlib.import_module('hermes_tameru_plugin.tameru_v2.api')\n"
        "new = set(sys.modules) - before\n"
        "bad = sorted(m for m in new\n"
        "           if m == 'tameru' or m.startswith('tameru.')\n"
        "           or m == 'hermes_tameru_plugin.tameru'\n"
        "           or m.startswith('hermes_tameru_plugin.tameru.'))\n"
        "assert not bad, f'live engine modules loaded: {bad}'\n"
        "print('OK')\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    run = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True, text=True, env=env, cwd=os.environ.get("TEMP", "."))
    assert run.returncode == 0, run.stderr
    assert "OK" in run.stdout


def test_plugin_registration_loads_no_tameru_v2() -> None:
    """``register`` with default settings builds the live engine only —
    no ``tameru_v2`` module may appear in ``sys.modules``."""
    import hermes_tameru_plugin

    class Ctx:
        def register_context_engine(self, engine):
            self.engine = engine

    before = _v2_modules()
    hermes_tameru_plugin.register(Ctx())
    assert not (_v2_modules() - before), "registration pulled in shadow modules"
