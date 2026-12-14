#!/usr/bin/env python3
"""Check that the vendored engine is the engine repository's source at the commit ``VENDORED_FROM`` records.

    python scripts/check_vendored.py PATH_TO_ENGINE_CLONE        # or set TAMERU_ENGINE_REPO
    python scripts/check_vendored.py --manifest MANIFEST.json [--vendor-dir DIR]

Engine mode compares every ``.py`` and ``.json`` file under ``src/tameru`` of the engine repository, as it was
at that commit, with the copy in ``hermes_tameru_plugin/tameru`` — recursively, so both the flat v1.10.x tree
and the nested v2 package tree (``runtime/``, ``context_planner/``, schema ``.json`` files, nested
``__init__.py``) verify identically. Only the ROOT ``__init__.py``/``__main__.py`` of ``src/tameru`` and the
root host-owned ``__init__.py``/``VENDORED.json`` of the vendored folder are harness-owned and skipped;
nested package ``__init__.py`` files are upstream-owned and must match. ``__pycache__``/``*.pyc`` are never
compared. Symlinks, path-traversal entries and case-colliding relative paths are rejected, and bytes compare
LF-normalised. ``.json`` data files take part in the comparison exactly when the engine tree at that commit
ships ``.json`` files under ``src/tameru`` (a ``.py``-only engine tree compares ``.py`` only).

``--manifest`` verifies a ``tameru.vendor-manifest/1`` document instead: schema, engine commit/digest shape,
a recomputed canonical file-inventory digest (the same formula as the engine's ``scripts/vendor_manifest.py``),
the manifest's own ``denylisted`` entries against its engine fields, per-file SHA-256/size parity on
LF-normalised bytes, and unexpected extra files. ``compare`` and ``verify_against_manifest`` are importable
pure helpers returning problem strings (empty means clean). Exit status 0 when clean, 1 on any difference,
2 on a usage error. Reads git objects only; it changes nothing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "hermes_tameru_plugin" / "tameru"
OWN = {"__init__.py", "VENDORED.json"}  # host-owned files at the vendored root
_DATA_SUFFIXES = {".py", ".json"}
_SKIP_DIRS = {"__pycache__"}

SCHEMA_ID = "tameru.vendor-manifest/1"
_PATH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_DENYLIST_KINDS = ("version", "provenance_label", "commit")
EXPORT_PROFILES = ("host-embedded", "full")
_ENGINE_FIELDS = (
    "repository", "commit", "version", "protocol_version",
    "export_profile", "provenance_label", "manifest_digest",
)
_REPO_FILES = ("LICENSE", "NOTICE")


def vendored_from(vendor_dir: Path = PLUGIN) -> str:
    init = Path(vendor_dir) / "__init__.py"
    match = re.search(r'^VENDORED_FROM\s*=\s*"([0-9a-f]{40})"', init.read_text(encoding="utf-8"), re.MULTILINE)
    if not match:
        raise SystemExit(f"{init} has no VENDORED_FROM commit")
    return match.group(1)


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout


def _lf(data: bytes) -> bytes:
    """LF-normalised bytes: vendored copies compare equal across platforms."""
    return data.replace(b"\r\n", b"\n")


def _under_tameru(engine_path: str) -> str | None:
    """``src/tameru/<rel>`` -> ``<rel>``; None outside the package."""
    prefix = "src/tameru/"
    return engine_path[len(prefix):] if engine_path.startswith(prefix) else None


def _engine_inventory(engine: Path, commit: str) -> tuple[dict[str, str], list[str]]:
    """Every upstream-owned ``.py``/``.json`` under ``src/tameru`` at ``commit``:
    ``<rel>`` -> repo path, plus structural problems (case-colliding paths).
    Recursive; only the ROOT ``__init__.py`` and ``__main__.py`` are
    harness-owned and skipped — nested package ``__init__.py`` files are
    upstream-owned."""
    out: dict[str, str] = {}
    problems: list[str] = []
    folded: dict[str, str] = {}
    # ``-z``: NUL-terminated records with NO quoting, so non-ASCII paths
    # (``schemas/café.json``) arrive as raw UTF-8 bytes instead of being
    # silently dropped or octal-escaped. Each record is
    # ``<mode> <type> <oid>\t<path>``.
    raw = git(engine, "ls-tree", "-rz", commit, "src/tameru")
    for record in raw.split(b"\x00"):
        if not record:
            continue
        meta, _, path_bytes = record.partition(b"\t")
        mode = meta.split(b" ", 1)[0]
        path = path_bytes.decode("utf-8", "surrogateescape")
        rel = _under_tameru(path)
        if rel is None:
            continue
        if mode == b"120000":
            # an upstream git symlink: its blob holds the target text, not
            # package data — refuse rather than compare the placeholder.
            problems.append(f"symlink: {rel}")
            continue
        parts = rel.split("/")
        if any(part.startswith(".") or part in _SKIP_DIRS for part in parts):
            continue
        if Path(rel).suffix not in _DATA_SUFFIXES:
            continue
        if "/" not in rel and rel in ("__init__.py", "__main__.py"):
            continue
        key = rel.casefold()
        if key in folded and folded[key] != rel:
            problems.append(f"case-collision: {rel}")
            continue
        folded[key] = rel
        out[rel] = path
    return dict(sorted(out.items())), problems


def _iter_vendor_files(vendor_dir: Path) -> tuple[dict[str, Path], list[str]]:
    """Walk ``vendor_dir`` for regular files: rel -> path, plus structural
    problems (symlinks, case-colliding relative paths). Ignores
    ``__pycache__``/``*.pyc``, dot-directories and the host-owned root
    ``__init__.py``/``VENDORED.json`` — nested ``__init__.py`` files ARE
    vendored content."""
    files: dict[str, Path] = {}
    problems: list[str] = []
    folded: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(vendor_dir, followlinks=False):
        base = Path(dirpath)
        rel_base = base.relative_to(vendor_dir).as_posix()
        kept_dirs: list[str] = []
        for name in dirnames:
            child = base / name
            rel = name if rel_base == "." else f"{rel_base}/{name}"
            if child.is_symlink():
                problems.append(f"symlink: {rel}")
                continue
            if name in _SKIP_DIRS or name.startswith("."):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in filenames:
            child = base / name
            rel = name if rel_base == "." else f"{rel_base}/{name}"
            if child.is_symlink():
                problems.append(f"symlink: {rel}")
                continue
            if not child.is_file():
                continue
            if "__pycache__" in child.relative_to(vendor_dir).parts or child.suffix == ".pyc":
                continue
            if rel_base == "." and rel in OWN:
                continue
            key = rel.casefold()
            if key in folded and folded[key] != rel:
                problems.append(f"case-collision: {rel}")
                continue
            folded[key] = rel
            files[rel] = child
    return dict(sorted(files.items())), problems


def compare(engine_repo: Path, commit: str, vendor_dir: Path = PLUGIN) -> list[str]:
    """Differences between the engine at ``commit`` and ``vendor_dir``, as readable
    lines (empty when they agree). Recursive and LF-normalised; ``.json`` data files
    are compared when the engine tree ships any."""
    engine_repo = Path(engine_repo)
    vendor_dir = Path(vendor_dir)
    try:
        git(engine_repo, "cat-file", "-e", f"{commit}^{{commit}}")
    except subprocess.CalledProcessError:
        return [f"commit {commit} is not in {engine_repo} (push the engine repository first, or fetch it)"]
    upstream, problems = _engine_inventory(engine_repo, commit)
    ours, vendor_problems = _iter_vendor_files(vendor_dir)
    problems += vendor_problems
    # ``LICENSE``/``NOTICE`` live at the engine repo ROOT, outside
    # ``src/tameru``: manifest-backed exports carry them, so a vendored copy is
    # compared byte-for-byte against ``git show <commit>:LICENSE``/``NOTICE``.
    # Only checked when the vendor tree has one — legacy source-only vendor
    # trees without them keep passing.
    repo_files = {name: ours.pop(name) for name in _REPO_FILES if name in ours}
    # ``.json`` data files take part exactly when the engine tree ships them: a
    # ``.py``-only engine tree (or a test fixture of one) compares ``.py`` only.
    has_data = any(rel.endswith(".json") for rel in upstream)
    ours_cmp = {rel: path for rel, path in ours.items() if has_data or not rel.endswith(".json")}
    upstream_names = set(upstream)
    ours_names = set(ours_cmp)
    problems += [f"missing from the plugin: {rel}" for rel in sorted(upstream_names - ours_names)]
    for rel in sorted(upstream_names & ours_names):
        expected = _lf(git(engine_repo, "show", f"{commit}:{upstream[rel]}"))
        if expected != _lf(ours_cmp[rel].read_bytes()):
            problems.append(f"differs from the engine at {commit[:12]}: {rel}")
    problems += [f"not in the engine at {commit[:12]}: {rel}" for rel in sorted(ours_names - upstream_names)]
    for name, path in repo_files.items():
        try:
            expected = _lf(git(engine_repo, "show", f"{commit}:{name}"))
        except subprocess.CalledProcessError:
            problems.append(f"not in the engine at {commit[:12]}: {name}")
            continue
        if expected != _lf(path.read_bytes()):
            problems.append(f"differs from the engine at {commit[:12]}: {name}")
    return problems


# ------------------------------------------------------------- manifest mode


def _path_ok(rel: object) -> bool:
    """A safe relative POSIX path: no traversal, no leading slash, manifest grammar."""
    if not isinstance(rel, str) or not rel:
        return False
    if rel.startswith(("/", "\\")) or "\\" in rel:
        return False
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return bool(_PATH_RE.match(rel))


def _canonical_digest(entries: list[dict]) -> str:
    """SHA-256 of the canonical JSON file inventory — engine-owned entries only.
    Identical formula to the engine's ``scripts/vendor_manifest.py``: the
    ``manifest_digest`` field itself is not a file entry, so it is excluded by
    construction."""
    inventory = [
        {"path": e["path"], "sha256": e["sha256"], "size": e["size"]}
        for e in entries
        if e.get("owner", "engine") == "engine"
    ]
    canon = json.dumps(inventory, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canon).hexdigest()


def _denylist_hit(engine: dict, denylist: list) -> str | None:
    """Reason string when the manifest's own engine fields match a ``denylisted``
    entry (``version``/``provenance_label``/``commit``)."""
    fields = {
        "version": str(engine.get("version", "")),
        "provenance_label": str(engine.get("provenance_label", "")),
        "commit": str(engine.get("commit", "")),
    }
    for entry in denylist:
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind", "version")
        value = entry.get("value", "")
        if kind in fields and fields[kind] == value:
            return str(entry.get("reason") or f"{kind} {value!r} is denylisted")
    return None


def _validate_manifest(manifest: object) -> list[str]:
    """Structural problems with an untrusted ``tameru.vendor-manifest/1``
    document. Empty means structurally sound (parity is checked separately)."""
    problems: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest: not a JSON object"]
    if manifest.get("schema") != SCHEMA_ID:
        problems.append(f"manifest: schema is {manifest.get('schema')!r}, expected {SCHEMA_ID!r}")
    engine = manifest.get("engine")
    if not isinstance(engine, dict):
        problems.append("manifest: missing engine object")
        engine = {}
    # every engine field the upstream schema requires must be a non-empty
    # string; ``provenance_label`` may legitimately be "" (the upstream
    # default for an unlabeled export), so it only has to be a string.
    for key in _ENGINE_FIELDS:
        value = engine.get(key)
        if not isinstance(value, str):
            problems.append(f"manifest: engine.{key} missing or not a string")
        elif key != "provenance_label" and not value.strip():
            problems.append(f"manifest: engine.{key} is empty")
    commit = engine.get("commit")
    if not isinstance(commit, str) or not _COMMIT_RE.match(commit):
        problems.append("manifest: engine.commit is not a 40-char hex sha")
    digest = engine.get("manifest_digest")
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        problems.append("manifest: engine.manifest_digest is not a sha256")
    profile = engine.get("export_profile")
    if isinstance(profile, str) and profile not in EXPORT_PROFILES:
        problems.append(f"manifest: unknown export_profile {profile!r}")
    files = manifest.get("files")
    if not isinstance(files, list):
        problems.append("manifest: missing files array")
        files = []
    seen: set[str] = set()
    folded: dict[str, str] = {}
    for i, entry in enumerate(files):
        if not isinstance(entry, dict):
            problems.append(f"manifest: files[{i}] is not an object")
            continue
        rel = entry.get("path")
        if not _path_ok(rel):
            problems.append(f"manifest: files[{i}] has an unsafe or missing path: {rel!r}")
            continue
        assert isinstance(rel, str)
        if rel in seen:
            problems.append(f"manifest: duplicate path {rel!r}")
        seen.add(rel)
        key = rel.casefold()
        if key in folded and folded[key] != rel:
            problems.append(f"manifest: case-colliding paths {folded[key]!r} and {rel!r}")
        folded[key] = rel
        owner = entry.get("owner", "engine")
        if owner not in ("engine", "host"):
            problems.append(f"manifest: files[{i}] bad owner {owner!r}")
        if owner == "engine":
            if not _SHA256_RE.match(str(entry.get("sha256", ""))):
                problems.append(f"manifest: {rel}: missing/invalid sha256")
            if not (isinstance(entry.get("size"), int)
                    and not isinstance(entry.get("size"), bool)
                    and entry["size"] >= 0):
                problems.append(f"manifest: {rel}: missing/invalid size")
    exceptions = manifest.get("exceptions")
    if exceptions is not None and not isinstance(exceptions, list):
        problems.append("manifest: exceptions is not an array")
        exceptions = []
    for i, exc in enumerate(exceptions or []):
        if not isinstance(exc, dict) or not _path_ok(exc.get("path")):
            problems.append(f"manifest: exceptions[{i}] has an unsafe or missing path")
            continue
        for field in ("reason", "approved_by"):
            if not (isinstance(exc.get(field), str) and exc[field].strip()):
                problems.append(f"manifest: exceptions[{i}] missing non-empty {field!r}")
    denylisted = manifest.get("denylisted")
    if denylisted is not None:
        if not isinstance(denylisted, list):
            problems.append("manifest: denylisted is not an array")
        else:
            for i, ent in enumerate(denylisted):
                if not isinstance(ent, dict) or ent.get("kind") not in _DENYLIST_KINDS \
                        or not isinstance(ent.get("value"), str):
                    problems.append(f"manifest: denylisted[{i}] is malformed")
    if "module_map" in manifest:
        module_map = manifest["module_map"]
        if not isinstance(module_map, dict) or any(
                not isinstance(key, str) or not isinstance(val, str)
                for key, val in module_map.items()):
            problems.append("manifest: module_map is not a string-to-string object")
    return problems


def verify_against_manifest(manifest_path: Path, vendor_dir: Path = PLUGIN) -> list[str]:
    """Verify ``vendor_dir`` against a ``tameru.vendor-manifest/1`` document:
    schema and engine identity, the recomputed canonical inventory digest,
    the manifest's own denylist, per-file LF-normalised SHA-256/size parity,
    and unexpected extra files. Returns problem strings; empty means clean."""
    manifest_path = Path(manifest_path)
    vendor_dir = Path(vendor_dir)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return [f"manifest: unreadable: {error}"]
    problems = _validate_manifest(manifest)
    if problems:
        return problems
    assert isinstance(manifest, dict)
    engine = manifest["engine"]
    assert isinstance(engine, dict)
    files = manifest["files"]
    assert isinstance(files, list)

    actual_digest = _canonical_digest([e for e in files if isinstance(e, dict)])
    if actual_digest != engine["manifest_digest"]:
        problems.append("manifest: manifest_digest does not match the file inventory "
                        "(manifest was doctored or generated inconsistently)")
    hit = _denylist_hit(engine, manifest.get("denylisted") or [])
    if hit:
        problems.append(f"denylisted: {hit}")
    if problems:
        return problems

    listed_paths: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            continue
        rel = entry["path"]
        listed_paths.add(rel)
        if entry.get("owner", "engine") != "engine":
            continue
        target = vendor_dir / rel
        if target.is_symlink():
            problems.append(f"symlink: {rel}")
            continue
        if not target.is_file():
            problems.append(f"missing: {rel}")
            continue
        payload = _lf(target.read_bytes())
        if len(payload) != entry["size"] or hashlib.sha256(payload).hexdigest() != entry["sha256"]:
            problems.append(f"differs: {rel}")

    exception_paths = {
        exc["path"] for exc in (manifest.get("exceptions") or [])
        if isinstance(exc, dict) and _path_ok(exc.get("path"))
    }
    allowed = listed_paths | set(OWN) | exception_paths
    seen: set[str] = set()
    if vendor_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(vendor_dir, followlinks=False):
            base = Path(dirpath)
            rel_base = base.relative_to(vendor_dir).as_posix()
            kept: list[str] = []
            for name in dirnames:
                child = base / name
                rel = name if rel_base == "." else f"{rel_base}/{name}"
                if child.is_symlink():
                    problems.append(f"symlink: {rel}")
                    continue
                if name in _SKIP_DIRS or name.startswith("."):
                    continue
                kept.append(name)
            dirnames[:] = kept
            for name in filenames:
                child = base / name
                rel = name if rel_base == "." else f"{rel_base}/{name}"
                if child.is_symlink():
                    problems.append(f"symlink: {rel}")
                    continue
                if not child.is_file():
                    continue
                if "__pycache__" in child.relative_to(vendor_dir).parts or child.suffix == ".pyc":
                    continue
                key = rel.casefold()
                if key in seen:
                    problems.append(f"case-collision: {rel}")
                    continue
                seen.add(key)
                if rel not in allowed:
                    problems.append(f"extra: {rel}")
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("engine", nargs="?", help="path to a tameru engine clone (or set TAMERU_ENGINE_REPO)")
    parser.add_argument("--manifest", help="path to a tameru.vendor-manifest/1 JSON document")
    parser.add_argument("--vendor-dir", default=str(PLUGIN), help="vendored directory to verify")
    args = parser.parse_args(argv)
    vendor_dir = Path(args.vendor_dir)
    if args.manifest:
        problems = verify_against_manifest(Path(args.manifest), vendor_dir)
        label = f"manifest {args.manifest}"
    else:
        where = args.engine or os.environ.get("TAMERU_ENGINE_REPO", "")
        if not where or not (Path(where) / ".git").exists():
            print("usage: check_vendored.py PATH_TO_ENGINE_CLONE (or set TAMERU_ENGINE_REPO)", file=sys.stderr)
            return 2
        commit = vendored_from(vendor_dir)
        problems = compare(Path(where), commit, vendor_dir)
        label = f"the engine repository at {commit}"
    if problems:
        print(f"The vendored engine does not match {label}:")
        print("\n".join("  " + p for p in problems))
        return 1
    print(f"The vendored engine matches {label}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
