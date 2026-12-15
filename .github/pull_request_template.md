## Problem

<!-- What this fixes or adds, and why this is the right approach. One paragraph. Link the issue. -->



## Scope

- Target branch: `main` <!-- or the branch agreed with the maintainer -->
- Non-goals: <!-- what this PR deliberately does not do -->
- Risk tier: <!-- low / medium / high — the maintainer confirms -->
- Acceptance criteria: <!-- the observable outcomes that show this is done -->
- Outstanding decisions: <!-- anything still needing a maintainer decision, or N/A -->

## Changes made

<!-- File paths and what changed in each. -->

-

## Validation

- Commands and environment: <!-- exact commands run, OS / Python / Hermes revisions, and their results -->
- Regression and security evidence: <!-- new tests, suite result, vendored-parity result if engine files moved -->
- Benchmarks or measurements: <!-- or N/A -->
- Missing tests or known limits: <!-- or N/A -->

## Compatibility and rollback

- Host / interface / package-content changes: <!-- none, or what changes for existing users and supported Hermes versions -->
- Migration and rollback: <!-- how to undo this, or N/A -->
- Evidence links: <!-- runs, reports or docs that back the claims -->

Keep credentials, private host artefacts and unsanitised session logs out of the pull request.
For vendoring changes include the exact engine commit and the `check_vendored.py` result; for
packaging changes describe the installed artefact you exercised.
