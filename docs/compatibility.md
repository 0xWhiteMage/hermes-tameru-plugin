# Compatibility and version contract

The authoritative, current record of what this repository works with: the plugin's own version line,
the exact engine it vendors, the host revision it is verified against, the Python floor, and the
pinned build and test tools. Update this file in the same PR that changes any of them.

## Plugin version

The plugin versions on its own semantic-versioning line, independent of the vendored engine. The
engine-aligned line ended at `1.11.0` (the last release that tracked the engine's numbering); the
plugin line restarted at `0.1.0` on 2026-11-24. `1.11.0`, `v1.9.1`, `v1.6.0` and `v0.1.0` are
published tags and are never relabelled or moved.

- Single version source: `project.version` in [pyproject.toml](../pyproject.toml). The same value
  appears in `hermes_tameru_plugin/plugin.yaml` (`version:`) and the README badge;
  `tests/test_packaging.py` fails if `pyproject.toml` and `plugin.yaml` disagree.
- Release tags are `v<semver>` (e.g. `v0.1.0`). Python pre-releases use PEP 440 (`0.2.0a1`,
  `0.2.0rc1`); pre-release installs are explicit opt-in and exact-pinned, never a silent upgrade.
- The plugin version bumps only when the plugin itself changes. Re-vendoring the engine does not
  bump it; the engine version is recorded separately (below) and shown by `/tameru stats`.

## Engine contract

- The engine lives vendored in `hermes_tameru_plugin/tameru/` — a byte-copy of
  [`tameru-compaction-system`](https://github.com/0xWhiteMage/tameru-compaction-system) `src/tameru/`
  at the commit recorded as `VENDORED_FROM` in `hermes_tameru_plugin/tameru/__init__.py`.
- Never hand-edit vendored files: fix the engine upstream, then re-vendor at a reviewed commit.
  `scripts/check_vendored.py` compares the copy against that commit and runs in the `vendored` CI
  leg; a drifted, missing or extra module fails the leg.
- The vendored engine keeps its own version (`tameru 1.10.0` line, reported by `/tameru stats` and
  the README badge). The vendored commit may sit ahead of the last engine tag — `VENDORED_FROM`,
  not the tag name, is the provenance record.

## Host contract

- `requires_hermes: ">=0.23.0"` in `plugin.yaml`; the README documents the tested host (`0.23.1`).
- `HERMES_PIN` at the repository root is the exact Hermes Agent commit the `real-hermes` CI leg
  checks out and the saved replay baselines were recorded on (`tests/test_hermes_pin.py` checks
  it). Bump it deliberately, together with the baselines and `tests/test_seam_contract.py` when a
  host seam moved.
- The nightly `hermes-main-nightly` leg runs the same suite against host `main` as an early warning
  that a seam moved; it is advisory and never blocks a merge.
- The catalogue entry currently lists Linux only; Windows and macOS installs use the directory-copy
  or pip routes in the README.

## Python floor

- `requires-python = ">=3.11"`; the unit matrix tests 3.11, 3.12, 3.13 and 3.14.
- The pinned host's own dependencies only resolve on Python 3.14, so the `real-hermes` and nightly
  legs run on 3.14. The plugin declares ≥3.11 because it also installs standalone (directory copy,
  pip) on hosts that run older interpreters.

## Build and test tool pins

Versions are pinned so a new upstream release cannot turn a green tree red; bump them deliberately.

| Tool | Pinned version | Where | Rationale |
|---|---|---|---|
| ruff | `==0.15.10` | `lint` leg | Newer ruff releases add rules that change results. The rule set is also explicit in `pyproject.toml` (`E4`, `E7`, `E9`, `F`). |
| uv | `==0.13.13` | `real-hermes`, `hermes-main-nightly` legs | Resolves the host's dependency set deterministically (see Pillow below). |
| build | `==1.6.1` | `build` leg | Reproducible wheel/sdist builds. |
| Pillow | `==13.0.0` (uv `--override`) | `real-hermes`, `hermes-main-nightly` legs | Hermes pins Pillow exactly while its browser-harness dependency pins a different version, which pip cannot resolve; the override installs the version Hermes itself pins. |
| jsdom / react / react-dom | `@29.1.1` / `@19.3.0` / `@19.3.0` | `desktop-panel` leg | Exact versions the Desktop panel tests were written against, installed next to the job via `TAMERU_UI_TEST_DEPS`. |
| GitHub Actions | pinned by commit SHA | `ci.yml` | `actions/checkout`, `actions/setup-python` resolve to fixed revisions. |
| dev extras | `pytest>=7`, `ruff>=0.5`, `pyyaml>=6`, `setuptools>=61`, `hypothesis>=6` | `pyproject.toml` `[dev]` | Floors, not locks: these install the host's test surface, not the runtime (the plugin has zero runtime dependencies). The CI lint pin above is the enforced ruff version. |

## Packaging contract

- `python -m build` produces the wheel and sdist. The `build` CI leg asserts the wheel contains
  every `hermes_tameru_plugin` module, `plugin.yaml`, the `desktop/*.js` assets, the vendored
  engine `tameru/*.json` data files and the `hermes_agent.plugins` entry point — and that neither
  artefact ships `tests/` or `docs/` (see `MANIFEST.in`).
- Install routes: Hermes plugin catalogue (Linux only today), a directory copy into
  `~/.hermes/plugins/tameru`, or `pip install` of this repository — all documented in the README.

## Repository scripts

| Script | Contract |
|---|---|
| `scripts/check_vendored.py <engine-clone>` | Compares `hermes_tameru_plugin/tameru/` against the engine repository at `VENDORED_FROM` (line endings ignored). Exit 0 on parity, 1 on any difference or missing/extra module, 2 on a usage error. Reads git objects only; changes nothing. |
| `scripts/rollback.sh` / `scripts/rollback.ps1` | Roll an installed plugin back to a release tag or any commit. Plan-only without `--apply` / `-Apply`; no network; replaced folders are kept as timestamped backups; Hermes' own files and `config.yaml` are never touched. |
| `scripts/use_display_name.ps1` | Renames the installed plugin folder and the saved `context.engine` value together so Desktop shows the localised label. Backs up `config.yaml` first; plan-only without `-Apply`. |
