"""pytest setup for ``tests/eval`` (owned by the session-replay harness).

Self-contained on purpose: it does not depend on ``tests/conftest.py``.

* When ``HERMES_REPO_ROOT`` is set, that checkout is put on ``sys.path`` (first) so ``agent.*`` resolves
  to real Hermes. ``HERMES_HOME`` is always a throwaway directory under the user home so nothing touches
  ``~/.hermes`` and replayed path strings stay machine-independent (opt-outs: ``TAMERU_EVAL_HERMES_HOME``,
  ``TAMERU_EVAL_KEEP_HERMES_HOME=1``).
* Tests carrying the ``real_hermes`` marker are skipped when ``HERMES_REPO_ROOT`` is not set (stub mode). When
  it IS set, a checkout that cannot be imported, or that lacks the module's own ``call_llm`` seam, FAILS those
  tests: a required real-Hermes CI job must never go green by skipping everything.
* ``tests/`` is put on ``sys.path`` so ``from fixtures import ...`` works whatever the rootdir.
"""
from __future__ import annotations

import atexit
import importlib
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_EVAL_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _EVAL_DIR.parent
_REPO_ROOT = _TESTS_DIR.parent

for _p in (_EVAL_DIR, _TESTS_DIR, _REPO_ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

_hermes_root = os.environ.get("HERMES_REPO_ROOT", "").strip()
if _hermes_root:
    _root = str(Path(_hermes_root).expanduser().resolve())
    if _root not in sys.path:
        sys.path.insert(0, _root)

# Always a throwaway HERMES_HOME under the user home, even when one is set in the environment: replays
# write state (memory, sessions, plugin store), and a developer's shell often exports their real home.
# ``display_hermes_home()`` renders it as ``~/tameru-eval-home-...`` on every OS; a temp-dir or inherited
# home displays differently (``~/AppData/...`` on Windows, an absolute ``/tmp/...`` path on Linux CI), and
# those path strings are measured request content, so baselines would drift. Opt-outs mirror
# tests/eval/compare.py: TAMERU_EVAL_HERMES_HOME=<dir> picks the directory,
# TAMERU_EVAL_KEEP_HERMES_HOME=1 keeps $HERMES_HOME.
_chosen_home = os.environ.get("TAMERU_EVAL_HERMES_HOME", "").strip()
if _chosen_home:
    os.environ["HERMES_HOME"] = _chosen_home
elif os.environ.get("TAMERU_EVAL_KEEP_HERMES_HOME", "").strip() == "1" and os.environ.get("HERMES_HOME"):
    pass
else:
    try:
        _home = tempfile.mkdtemp(prefix="tameru-eval-home-", dir=Path.home())
    except (OSError, RuntimeError):
        _home = tempfile.mkdtemp(prefix="tameru-eval-home-")
    os.environ["HERMES_HOME"] = _home
    atexit.register(shutil.rmtree, _home, ignore_errors=True)


def _real_hermes_problem() -> str | None:
    """Why the real-Hermes tests cannot run here, or None when they can."""
    if not os.environ.get('HERMES_REPO_ROOT', '').strip():
        return "HERMES_REPO_ROOT is not set (the session replay needs real Hermes)"
    try:
        mod = importlib.import_module("agent.context_compressor")
    except Exception as exc:  # noqa: BLE001 - ImportError, or any Hermes import-time failure
        return f"agent.context_compressor cannot be imported: {type(exc).__name__}: {exc}"
    if not hasattr(mod, "call_llm"):
        return "agent.context_compressor has no call_llm seam (stub or incompatible Hermes)"
    return None


@pytest.fixture(autouse=True)
def _skip_without_real_hermes(request):
    if request.node.get_closest_marker("real_hermes") is None:
        return
    problem = _real_hermes_problem()
    if problem:
        if os.environ.get('HERMES_REPO_ROOT', '').strip():
            pytest.fail(problem, pytrace=False)  # the caller asked for real Hermes and did not get it
        pytest.skip(problem)
