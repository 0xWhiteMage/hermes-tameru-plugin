"""Vendored Tameru v2 engine (harness-owned package marker).

The sibling ``*.py`` files are synced byte-for-byte from ``src/tameru``
in https://github.com/0xWhiteMage/tameru-compaction-system at the
unreleased v2 commit below, via ``scripts/sync_to_harness.py``. This
package is used only by shadow mode and is never imported by the live
chat path; upstream's own ``__init__.py`` uses absolute ``tameru.*``
imports that would resolve to the live 1.10.0 package, so it stays
harness-owned like ``tameru``'s.
"""

# Upstream commit this directory was synced from (scripts/sync_to_harness.py).
VENDORED_FROM = "a3ff653b7c13072b5986939c09bd74dac576b419"
