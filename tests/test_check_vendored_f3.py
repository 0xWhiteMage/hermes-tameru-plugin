"""F3/FZ-07 coverage for ``scripts/check_vendored.py``: recursive engine parity
(flat v1 and nested v2 trees, ``.json`` package data) and ``tameru.vendor-manifest/1``
verification, against throwaway git repositories and vendor directories.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("check_vendored_f3", REPO / "scripts" / "check_vendored.py")
check = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check)
pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=env).stdout.strip()


def _engine_repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    """A git repository whose ``src/tameru`` holds ``files``; returns (repo, commit)."""
    repo = tmp_path / "engine"
    for rel, text in files.items():
        path = repo / "src" / "tameru" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "core.autocrlf=false", "commit", "-q", "-m", "x")
    return repo, _git(repo, "rev-parse", "HEAD")


def _vendor_dir(tmp_path: Path, files: dict[str, str | bytes], name: str = "tameru") -> Path:
    vendor = tmp_path / name
    vendor.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        path = vendor / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8", newline="")
    return vendor


FLAT_ENGINE = {
    "__init__.py": "# engine package init\n",
    "__main__.py": "# engine cli\n",
    "foo.py": "def foo():\n    return 1\n",
    "data.json": '{"k": 1}\n',
}

NESTED_ENGINE = {
    "__init__.py": "# engine package init\n",
    "__main__.py": "# engine cli\n",
    "runtime/__init__.py": "# runtime pkg\n",
    "runtime/session.py": "class Session:\n    pass\n",
    "context_planner/v2/__init__.py": "# planner pkg\n",
    "context_planner/v2/observe.py": "def record():\n    return {}\n",
    "model/schemas/tameru.capabilities-1.json": '{"$id": "tameru.capabilities/1"}\n',
}


def _engine_owned(files: dict[str, str]) -> dict[str, str]:
    """Vendor copies of the engine files (root __init__/__main__ excluded)."""
    return {rel: text for rel, text in files.items()
            if rel not in ("__init__.py", "__main__.py")}


# ------------------------------------------------------------------ engine mode


def test_flat_v1_tree_matches(tmp_path):
    repo, commit = _engine_repo(tmp_path, FLAT_ENGINE)
    vendor = _vendor_dir(tmp_path, _engine_owned(FLAT_ENGINE))
    assert check.compare(repo, commit, vendor) == []


def test_nested_v2_tree_matches_including_json_and_nested_init(tmp_path):
    repo, commit = _engine_repo(tmp_path, NESTED_ENGINE)
    vendor = _vendor_dir(tmp_path, _engine_owned(NESTED_ENGINE))
    assert check.compare(repo, commit, vendor) == []


def test_missing_nested_json_is_reported(tmp_path):
    repo, commit = _engine_repo(tmp_path, NESTED_ENGINE)
    files = _engine_owned(NESTED_ENGINE)
    del files["model/schemas/tameru.capabilities-1.json"]
    vendor = _vendor_dir(tmp_path, files)
    assert "missing from the plugin: model/schemas/tameru.capabilities-1.json" \
        in check.compare(repo, commit, vendor)


def test_modified_nested_py_is_reported(tmp_path):
    repo, commit = _engine_repo(tmp_path, NESTED_ENGINE)
    files = dict(_engine_owned(NESTED_ENGINE))
    files["runtime/session.py"] = "class Session:\n    pass  # drift\n"
    vendor = _vendor_dir(tmp_path, files)
    problems = check.compare(repo, commit, vendor)
    assert f"differs from the engine at {commit[:12]}: runtime/session.py" in problems


def test_extra_nested_file_is_reported(tmp_path):
    repo, commit = _engine_repo(tmp_path, NESTED_ENGINE)
    files = dict(_engine_owned(NESTED_ENGINE))
    files["runtime/extra.py"] = "# not upstream\n"
    vendor = _vendor_dir(tmp_path, files)
    problems = check.compare(repo, commit, vendor)
    assert f"not in the engine at {commit[:12]}: runtime/extra.py" in problems


def test_nested_init_is_checked_not_skipped(tmp_path):
    repo, commit = _engine_repo(tmp_path, NESTED_ENGINE)
    files = dict(_engine_owned(NESTED_ENGINE))
    files["runtime/__init__.py"] = "# tampered\n"
    vendor = _vendor_dir(tmp_path, files)
    problems = check.compare(repo, commit, vendor)
    assert f"differs from the engine at {commit[:12]}: runtime/__init__.py" in problems


def test_crlf_vendor_bytes_compare_lf_normalised(tmp_path):
    repo, commit = _engine_repo(tmp_path, NESTED_ENGINE)
    files = {rel: text.replace("\n", "\r\n") for rel, text in _engine_owned(NESTED_ENGINE).items()}
    vendor = _vendor_dir(tmp_path, files)
    assert check.compare(repo, commit, vendor) == []


def test_json_data_files_are_ignored_when_the_engine_ships_none(tmp_path):
    """A ``.py``-only engine tree compares ``.py`` only — the compatibility rule
    that keeps ``tests/test_vendored_engine.py``'s ``.py``-only fixture honest."""
    repo, commit = _engine_repo(tmp_path, {"foo.py": "x = 1\n"})
    vendor = _vendor_dir(tmp_path, {"foo.py": "x = 1\n", "data.json": "{}\n"})
    assert check.compare(repo, commit, vendor) == []


def test_engine_mode_symlink_is_rejected(tmp_path):
    repo, commit = _engine_repo(tmp_path, NESTED_ENGINE)
    vendor = _vendor_dir(tmp_path, _engine_owned(NESTED_ENGINE))
    try:
        os.symlink(vendor / "runtime" / "session.py", vendor / "runtime" / "linked.py")
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlinks unavailable: {error}")
    assert "symlink: runtime/linked.py" in check.compare(repo, commit, vendor)


def test_unknown_commit_is_a_readable_error(tmp_path):
    repo, _commit = _engine_repo(tmp_path, FLAT_ENGINE)
    assert "is not in" in check.compare(repo, "0" * 40, tmp_path / "tameru")[0]


# ------------------------------------------------------------------ manifest mode


def _lf(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _entry(rel: str, data: bytes, owner: str = "engine") -> dict:
    payload = _lf(data)
    out = {"path": rel, "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)}
    if owner != "engine":
        out["owner"] = owner
    return out


def _manifest(files: list[dict], **engine_over: object) -> dict:
    entries = sorted(files, key=lambda e: e["path"].casefold())
    inventory = [{"path": e["path"], "sha256": e["sha256"], "size": e["size"]}
                 for e in entries if e.get("owner", "engine") == "engine"]
    canon = json.dumps(inventory, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    engine = {
        "repository": "example/engine",
        "commit": "a" * 40,
        "version": "2.0.0",
        "protocol_version": "4",
        "export_profile": "full",
        "provenance_label": "",
        "manifest_digest": hashlib.sha256(canon).hexdigest(),
    }
    engine.update(engine_over)
    return {"schema": "tameru.vendor-manifest/1", "engine": engine, "files": entries,
            "exceptions": [], "denylisted": []}


def _manifest_file(tmp_path: Path, manifest: dict) -> Path:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _nested_payloads() -> dict[str, bytes]:
    return {rel: text.encode("utf-8") for rel, text in _engine_owned(NESTED_ENGINE).items()}


def _nested_manifest_entries() -> list[dict]:
    entries = [_entry(rel, data) for rel, data in _nested_payloads().items()]
    entries += [{"path": "__init__.py", "owner": "host"},
                {"path": "VENDORED.json", "owner": "host"}]
    return entries


def test_real_manifest_from_nested_tree_verifies_cleanly(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    (vendor / "__init__.py").write_text("# host init\n", encoding="utf-8")
    (vendor / "VENDORED.json").write_text("{}", encoding="utf-8")
    manifest = _manifest(_nested_manifest_entries())
    assert check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor) == []


def test_tampered_manifest_digest_is_rejected(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    manifest = _manifest(_nested_manifest_entries())
    manifest["engine"]["manifest_digest"] = "0" * 64
    problems = check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor)
    assert any("manifest_digest" in p for p in problems)


def test_denylisted_engine_version_fails_closed(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    manifest = _manifest(_nested_manifest_entries(), version="1.10.0")
    manifest["denylisted"] = [{"kind": "version", "value": "1.10.0", "reason": "recalled build"}]
    problems = check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor)
    assert any(p.startswith("denylisted:") for p in problems)


def test_path_traversal_entry_is_rejected(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    entries = _nested_manifest_entries() + [{"path": "../escape.py", "sha256": "0" * 64, "size": 0}]
    manifest = _manifest(entries)
    problems = check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor)
    assert any("unsafe or missing path" in p for p in problems)


def test_case_colliding_manifest_paths_are_rejected(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    entries = _nested_manifest_entries() + [_entry("Runtime/SESSION.py", b"x")]
    manifest = _manifest(entries)
    problems = check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor)
    assert any("case-colliding" in p for p in problems)


def test_missing_modified_and_extra_files_are_reported(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    manifest = _manifest(_nested_manifest_entries())
    (vendor / "model" / "schemas" / "tameru.capabilities-1.json").unlink()
    (vendor / "runtime" / "session.py").write_text("class Session:\n    pass  # x\n", encoding="utf-8")
    (vendor / "runtime" / "surprise.py").write_text("# extra\n", encoding="utf-8")
    problems = check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor)
    assert "missing: model/schemas/tameru.capabilities-1.json" in problems
    assert "differs: runtime/session.py" in problems
    assert "extra: runtime/surprise.py" in problems


def test_manifest_mode_symlink_is_rejected(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    manifest = _manifest(_nested_manifest_entries())
    try:
        os.symlink(vendor / "runtime" / "session.py", vendor / "runtime" / "linked.py")
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlinks unavailable: {error}")
    problems = check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor)
    assert any(p.startswith("symlink:") for p in problems)


def test_bad_schema_and_short_commit_are_rejected(tmp_path):
    vendor = _vendor_dir(tmp_path, _nested_payloads())
    manifest = _manifest(_nested_manifest_entries())
    manifest["schema"] = "tameru.vendor-manifest/2"
    problems = check.verify_against_manifest(_manifest_file(tmp_path, manifest), vendor)
    assert any("schema" in p for p in problems)
    manifest2 = _manifest(_nested_manifest_entries(), commit="abc123")
    problems2 = check.verify_against_manifest(_manifest_file(tmp_path, manifest2), vendor)
    assert any("commit" in p for p in problems2)
