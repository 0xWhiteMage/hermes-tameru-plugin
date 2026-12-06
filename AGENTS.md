# Working on the Hermes plugin

Read [CONTRIBUTING.md](CONTRIBUTING.md), the [public Tameru documentation](https://thewhitemage.gitbook.io/tameru-documentation/) and [docs/compatibility.md](docs/compatibility.md) before changing the plugin. Work from `main` in a dedicated branch and open a focused pull request.

Use the commands in CONTRIBUTING.md to run the test suite, lint and the packaging checks. For vendoring changes run `python scripts/check_vendored.py <engine-clone>`; never hand-edit files under `hermes_tameru_plugin/tameru/` — fix the engine in its repository and re-vendor. Add regression coverage for behaviour changes and report the commands you ran and any checks still outstanding.

Preserve deterministic, local operation and fail-open behaviour: a slow or failing plugin must never change the chat Hermes would send without it. Route security reports through [SECURITY.md](SECURITY.md) and keep credentials, session data and unsanitised logs out of patches, tests and fixtures.
