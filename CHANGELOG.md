# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow semantic versioning.

## [Unreleased]

### Fixed

- **`/tameru policy mode=plan` takes effect in the running session.** The command changed the reported mode, but
  pruning and compaction still followed the mode Hermes started with, so switching into `plan` never planned and
  switching out of a configured `plan` kept planning. Both now follow the session's selected mode, including after
  a restart restores it, and the plugin's own prune trigger is turned off or restored to match.
- **Summaries for refused and unfinished tool calls match Hermes again on current Hermes.** The
  compaction split moved `_summarize_refused_tool_result` to `agent.compaction.stubs` and dropped
  the `agent.context_compressor` re-export, so the plugin's lookup silently fell back to a local
  mirror that predates upstream's unfinished-outcome and `stub_arguments` fallbacks. The lookup
  now prefers the new location and keeps the old one for pinned and older Hermes.
- **Shortened rows keep Hermes' archive pointer at the row's end.** Hermes' archive-pointer check
  anchors ` — full result: <path>` to the end of the content, but header rows carried it inside the
  `[tameru:...]` bracket, so Hermes treated the row as unarchived: the compress-window offload could
  rewrite it to `[Tool output archived]` and the row lost its file route back to the original. The
  pointer is now emitted after the header's closing bracket, a pointer kept inside older brackets
  moves to the row's end on retarget, and the header line is budgeted so the row stays within its
  length bound.
- **Credential-named HTTP headers are redacted in Artifact Trail commands.** The inline credential screen recognized an `Authorization:` header but not equally explicit key-only names such as `X-Private-Key:`, `X-Access-Key:`, `X-Session-Key:` or Azure `X-Functions-Key:`/`Ocp-Apim-Subscription-Key:`, so a terminal command using one of those headers could be copied into the post-compaction trail verbatim. Credential-bearing header names now mark the command `<redacted>`; ordinary `X-Request-Id:`, `X-Idempotency-Key:`/`X-Cache-Key:` and plural `Max-Tokens:` headers remain visible.
- **Hidden Unicode in Artifact Trail labels is shown instead of carried invisibly.** Terminal controls, format characters and default-ignorable characters in command or path labels used to reach later summaries unchanged, where a control sequence or zero-width text could make the recorded action read differently from what really ran. The same visible `⟦U+XXXX⟧` rendering used by original views now applies to those labels; the stored original is untouched.
- **Container objects named `logs` no longer masquerade as log output.** `kubectl get pods logs`, `kubectl describe pod logs` and `docker inspect logs` used to receive the log content hint merely because the object name appeared in the first arguments, so tables, descriptions or JSON could be routed through log compression. Only real `logs` subcommands (including the usual global-option, `container` and Compose spellings) receive the hint; unknown global options fail closed to generic detection.
- **Deeply nested message JSON no longer stops a disaster handoff export.** A damaged `tool_calls` or embedded JSON content field beyond the interpreter's recursion limit is carried as opaque text, matching every other malformed message field.
- **A deeply nested corrupt stats ledger no longer crashes `/tameru stats`.** JSON nesting beyond the interpreter's recursion limit is treated as an empty ledger, matching every other unreadable ledger file.
- **Oversized operation counts in a carried Artifact Trail no longer crash ledger rebuilding.** A forged or damaged prior summary with thousands of digits in `x<N>` counts could make integer conversion raise while seeding the next trail, dropping the new ledger behind the engine's recovery path. Implausibly wide counts now degrade to a single recorded operation instead of raising.
- **A forged Tameru header with oversized line counts no longer stops activity restoration.** Header-shaped tool text with thousands of digits could make header parsing raise during the post-restart rebuild, causing real shortened rows after it to be skipped. Implausibly large counts now make the header invalid instead, so untrusted text is ignored and genuine archived rows still restore.
- **Parallel calls that reuse one tool-call id keep their own results.** Some providers emit the same id for every call in a batch. The Artifact Trail, compression query and row classifier, and supersession index keyed that id to only the latest call, so a command and its failure could vanish as a duplicate later run, one invocation’s output could be compressed under another invocation’s label and query, or a successful result could look like a completed write. Occurrences in one assistant turn are now paired with results in transcript order, using result tool names when invalid-call error rows are written first; an unanswered id repeated by a later assistant turn is treated as a retry. Composite Responses ids pair on their canonical `call_id` half, and supersession resolves separate `id`/`call_id` fields even when the id is unique.
- **A tool result containing a JSON integer beyond Python's conversion limit no longer crashes payload parsing.** The malformed result is treated as one unwrapped payload and left unchanged instead of raising `ValueError` during compaction.
- **The README command list no longer names a `/tameru purge` verb that does not exist.** No `purge` handler is registered — the stats-ledger deletion path is `/tameru reset stats confirm` — so the feature-table row now lists only real commands.
- **CLI and TUI original views show hidden Unicode instead of letting it vanish.** Zero-width spaces, tag characters, joiners/selectors, default-ignorable characters, terminal controls and malformed surrogates are rendered as visible `⟦U+XXXX⟧` markers, while the stored original remains byte-for-byte unchanged. Literal opening marker brackets are escaped so visible text cannot be forged. The plain read-only view deliberately shows every joiner and selector rather than trying to reproduce Unicode emoji and script shaping rules approximately.

### Added
- **Governance and packaging baseline.** `CODEOWNERS`, issue and pull-request templates, `.editorconfig`, an `AGENTS.md` contributor bootstrap and [docs/compatibility.md](docs/compatibility.md) — the recorded contract covering the independent plugin version line, the `VENDORED_FROM` engine pin, the `HERMES_PIN` host pin, the Python floor and the pinned CI build/test tools (uv, build, the Pillow override and the Desktop-panel packages are now version-pinned or documented).
- **Read-only disaster handoff export.** `/tameru handoff [SESSION_ID]` opens the session database read-only and writes a fresh local export (`handoff.md`, `digest.txt`, `manifest.json`) for sessions that died or grew past the model window. The handoff carries full user messages in posted order, compaction summaries, the artifact trail, tool-call pairing gaps and an adaptively bounded recent tail; the digest covers every row without loading it into chat. Credential-shaped material is redacted. The same exporter is available as `python -m hermes_tameru_plugin.handoff STATE_DB SESSION_ID --out DIR`.
- **Shadow posture evaluation.** `tests/eval/shadow_select.py` replays adaptive and fixed posture candidates as isolated end-to-end branches and writes conservative per-scenario/window recommendations. It is evidence-only in this stage: production policy is unchanged and no recommendation is applied automatically.
- **The unreleased v2 engine is vendored beside the live one.** `hermes_tameru_plugin/tameru_v2/` mirrors the engine repository's `src/tameru` at the commit its `VENDORED_FROM` records, packaged with its JSON data and checked by the same `check_vendored.py` parity gate in CI. It is shadow-mode material only: nothing in the live chat path imports it.
- **Opt-in v2 shadow recorder.** Setting `v2_shadow_log` (or `TAMERU_HERMES_V2_SHADOW_LOG`) to a JSONL path records, in a background thread and without changing any request, what the vendored v2 engine would have sent for each request — three token-priced transcripts per request plus the planner's decision — readable with `python scripts/v2_shadow_report.py LOG`. With the setting empty nothing changes and no v2 module loads; a slow, full or broken v2 engine costs only the record, never the chat.

### Changed
- **The shadow v2 engine pin tracks v2 through `5ff4171e`.** The copy picks up the experimental `FitSession` prototype and the faster recoverable-original store; it remains shadow-mode material only, and nothing in the live chat path imports it.
- **The vendored engine tracks the current 1.10.0-line source.** `VENDORED_FROM` records the exact commit. Since the `v0.1.0` tag (`d37fd43`, the engine release commit) the copy has picked up the post-release pin/ANSI alignment fixes, huge-input sampling hardening and dense-log performance work. The plugin version is unchanged because this line has not been released; `/tameru stats` continues to report engine `1.10.0` plus the vendored commit.

### Fixed
- **Pipeline transformers no longer inherit the producer's content hint.** `kubectl logs pod | jq .` or `docker logs web | sed ...` used to be forced down log compression even though the final command rewrites the output; only line-preserving `cat`/`head`/`tail`/`tee` stages pass a producer hint through, and other final commands fall back to generic detection.
- **Dense search results are compressible again.** A `search_files` result with `matches_text` stayed one escaped JSON line because only `content`/`output` envelopes were unwrapped; the dense match body is now the payload while `total_count` remains in the metadata line.
- **Pins refuse invisible Unicode characters.** Zero-width spaces, Unicode tags, variation selectors and similar default-ignorable characters previously survived pinning invisible to the user while remaining readable by the model; pin text is now refused instead of silently carrying hidden content; rows saved before the refusal stay inactive and byte-for-byte unchanged until `/tameru pins migrate confirm` or `/tameru pins discard confirm` explicitly rewrites them; a failed durable write leaves the active and held pins unchanged for retry.
- **Desktop shows hidden Unicode instead of letting it vanish.** Zero-width spaces, stray tag characters, unexpected joiners/selectors and C1 controls in original output are rendered as visible `⟦U+XXXX⟧` markers before display or insertion into a draft; literal marker brackets are escaped so visible text cannot be forged. Legitimate joiners/selectors inside emoji, keycaps, non-Latin words and valid Unicode tag-flag sequences remain intact.
- **Tool-specific password flags are redacted in the Artifact Trail even when the password is simple.** The generic inline-credential heuristic only recognized `-p` values with a digit, capital or symbol, so `sshpass -p abc`, `sshpass -pletmein`, `7z a -pletmein` and `zip -P letmein` could be carried into a summary verbatim even though the flag itself proves the value is a password; `docker login -p correcthorsebatterystaple` and `openssl -pass pass:letmein` were only partially masked by the later general redactor instead of marking the command credential-bearing. Those explicit password syntaxes are now redacted whatever complexity the password has, including quoted executables and unquoted Windows executable paths. Ordinary uses such as `docker run -p`, `find -print`, `pytest -p` and MySQL's uppercase `-P3306` port flag remain visible; filename extensions such as `.7z` or `.mysql` no longer make a file search look like a password tool, and shell tokenization keeps long quoted inline scripts from stalling the scan. When one of these syntaxes appears in a multi-command line the whole command label becomes `<redacted>`, so even the tool name is intentionally dropped rather than trusting shell-like text slicing near a secret. A quoted command inside `echo`, `printf` or a script string is inspected too because that text itself is copied into the trail. A bare `-p`/`-P` with no following value is left visible, while a following value is treated as part of the credential syntax even if shell quoting or a comment makes its role ambiguous.
- **Saved pins no longer lose valid entries behind invalid ones.** Pin restore used to slice the saved list to five entries before validation, so five damaged rows could hide every later valid pin; invalid rows are now skipped before the five-pin cap is applied.
- **Original-viewer selections stay on their own page.** Picked lines and expanded left-out gaps are cleared when a new original page loads, so moving forward or backward cannot quote same-numbered lines from the wrong page into the user's draft.
- **Shell text no longer masquerades as later commands for content hints.** Quoted text, line continuations, comments and here-document bodies used to be split as if their `;`/pipe operators were real shell syntax, so `echo 'x;git diff --stat'` or text inside a here-document could be compressed as a diff or test run. Segmentation now recognizes those constructs well enough to avoid the false hint, while real pipes and later commands still choose the hint.
- **Credential-shaped pins cover the shapes measured to bypass the screen.** Joined keyword assignments (`secretKey=`, `apiToken:`, `ACCESS_TOKEN=`), authorization headers, connection-string account keys, OpenSSH public keys, bare high-entropy tokens and quoted passphrases (including quote-stripped multiword values with digits or punctuation) are now refused before a pin is repeated to the model on every request; a trailing source path cannot smuggle a bare base64 token past the screen. The screen remains heuristic and ordinary instructions about token limits, passphrase generation, authorization policy, password-length policy, commit hashes, lowercase filenames and design tokens still pin.

- **Progress counts only confirmed originals as available.** A shortened row whose original had not yet been found in memory or the session archive was included in the “originals available” count merely because it had not been proven unavailable; unchecked rows are now excluded until a memory or archive hit confirms them. A restart rebuild that has already vouched for the original in the archive records that hit immediately.
- **Original pages carry a kept-or-left-out flag for every line, or no flags when exactness is not bounded.** Dense originals over 5,000 lines no longer have their later lines shown as kept merely because the flag list was capped; the list remains bounded by the page's 50,000-character maximum. When a shortened row still shows more distinct lines than the bounded fingerprint set can hold, the viewer now withholds the flags and falls back to re-read-only rather than marking capped kept lines as left out.
- **The Desktop Add guard counts astral characters whole.** A selection of emoji or other astral characters used to count each one as two UTF-16 units, so the 4,000-character guard and its token estimate could refuse or overstate half as much text as the label described.
- **Desktop shows hidden Unicode instead of letting it vanish.** Zero-width spaces, tag characters, unexpected joiners/selectors and C1 controls in original output are rendered as visible `⟦U+XXXX⟧` markers before display or insertion into a draft; literal marker brackets are escaped so visible text cannot be forged. Legitimate joiners/selectors inside emoji, keycaps and non-Latin words remain intact.
- **Desktop labels noncontiguous Add selections exactly.** Selecting lines 3 and 5 used to quote only those lines while labelling the insertion as lines 3–5; the label now lists compact ranges (`3, 5` or `3, 5–6`) that match the quoted text.
- **Recovery reads stay bounded on dense-output originals.** `tameru_expand` used to split the whole stored output into Python line objects even for a one-line range, so a 20 MB output of empty lines cost hundreds of megabytes and seconds before the answer was built. Line ranges are now read lazily, nonlinear grep streams dense output through one bounded child instead of materializing it, and `expand_grep_timeout` is a cooperative end-to-end budget for archive scanning, line counting, range seeking and grep scanning rather than only the child regex; archive progress is checked between Hermes page reads, while one host page read that accepts no deadline may finish before the timeout response is returned. Child reaping and pump-thread cleanup have a separate documented 0.1 s allowance.
- **Stale Keep/Restore edits can always be cleared.** A failed edit whose shortened row later left the live history used to be impossible to `unkeep` or `cancel`, so it still counted toward the edit cap; expired edits likewise could not be removed with `unkeep`. `unkeep` now drops the edit even when the row is no longer live or its activity row has been evicted.
- **Keep and Restore rows are not evicted while still live.** The bounded activity table used to drop the oldest row regardless of user edits, so a kept output could fail as “not in history” after enough newer shortened rows even though it was still present; eviction now skips rows referenced by pending/applied edits, while terminal entries do not reserve capacity.
- **Desktop Re-Read instructions label noncontiguous selections exactly.** The agent instruction reused the first-to-last selected span, so selecting lines 3 and 5 read as `lines 3-5`; it now carries the same exact compact ranges as the quote (`lines 3, 5`).
- **Hermes main's unread-round fallback no longer crashes or loses the host excerpt UX.** Current Hermes routes oversized unread tool rows through `_demote_unread_at` and calls the demotion seam as a class method when its head/tail excerpt cannot shrink the row; that unbound the plugin's instance seam. The plugin now preserves Hermes' excerpt when it fits and routes only the fallback through the correct instance/host seam, including when Tameru is disabled.
- **Package-manager install commands no longer masquerade as test runs.** `npm install test` and `pnpm add test` used to select test-output compression merely because their second argument was `test`; only direct `test` or `run test` invocations now receive that hint.
- **Structured `journalctl` output no longer masquerades as a plain log.** `-o`/`--output` formats such as `json`, `json-pretty`, `json-seq` and `export` used to receive the log content hint merely because the command was `journalctl`; the hint is now limited to invocations without an output-format override, leaving structured output to generic detection.
- **Journalctl action output no longer masquerades as log entries.** `--header`, `--list-boots`, catalog/field listings, verification, vacuum and similar journalctl commands produce metadata, tables, diagnostics or no entries at all, yet used to receive the log content hint merely because no output-format option was present. Abbreviated output overrides such as `--out=json` and invalid, ambiguous or unknown options are likewise kept generic rather than mistaken for entries. The log hint is now limited to ordinary journal-entry queries, so action output stays with generic detection; documented invocation, exclusion, file/image, full-output, hostname, newline-truncation and synchronization query controls keep that hint.
- **`usable_query` rejects wrong argument types with `TypeError`.** A non-string `text` used to crash on `.casefold()` with `AttributeError`, and a non-iterable `parts` or a non-string element inside it crashed inside the engine; all are now rejected at the entry naming the expected type.
- **Malformed arguments are rejected before delegation into Hermes.** `collect_protected_skill_names` with a non-dict message row and `drop_stale_api_content` with a non-dict row used to crash inside Hermes (or the local mirror) on `.get`/`.pop`; they now raise `TypeError` naming the expected type, matching `tool_calls_by_id`'s contract.
- **`unpin` rejects a non-integer pin number with `TypeError`.** `PinState.drop(True)` used to drop pin 1 (`True == 1`), an in-range float passed the range check then crashed inside `list.pop`, and `pin_change`'s `int(value)` coercion truncated `1.9` to pin 1. `drop` now requires a real `int` and `pin_change` accepts only `int`/`str` (bool excluded), so the argument is rejected before any pin is removed.
- **A malformed transcript row no longer drops the summary ledger.** The scan for header-only originals read `msg.get("role")` without a dict check, so one non-dict row raised `AttributeError` and the whole ledger merge fell back to a plain lean summary; such rows are now skipped, matching the summary view.
- **`build_query` rejects a non-list transcript with `TypeError`.** A mapping or other non-list passed as `messages` used to reach `messages[idx]` and crash with `KeyError`; it now raises `TypeError` naming the expected type, like the seam's other argument checks.
- **Split-shell authorization credentials stay masked.** Handoff export now follows concatenated shell quoting after the header key even when a later quoted fragment contains whitespace, instead of stopping at the first quote-like boundary and leaking the credential tail.
- **Quoted credential passphrases stay masked in handoff exports.** Quoted `password`/`passphrase`/`token`/`secret`-style values containing spaces (including JSON and serialized-JSON spellings with whitespace-leading values, escaped inner quotes, backslash-ending values, formatted whitespace, multiline/triple-quoted values, shell-split quoted keys, and unterminated values) are redacted instead of exported verbatim; non-credential quoted text, shell labels such as split-quoted or whitespace-indented `password:` text, token-count/limit metadata, and short scalar values are unchanged; prose contractions and literal escaped quotes do not suppress credential masking.
- **Archive recovery is ready for Hermes' storage interface.** When Hermes no longer supplies a readable legacy `SessionDB`, the engine now reads compacted originals through the `persistence=` handle's public transcript repository, so `tameru_read_original`, the original preview and activity restore keep working after compaction. The legacy reader remains preferred while Hermes supplies it.
- **Activity tracking ignores malformed transcript rows.** A non-dict row in a live snapshot no longer crashes activity refresh, restore or commit preparation; dict-shaped tool rows are still matched and shown as before.
- **Current Hermes archive and prune seams are tracked.** Cold prune rows stay recoverable, archive links survive demotion (including spaced home paths and trailing archive pointers), plan-mode prune activity rows are retargeted, and Hermes-owned cold-prune gates stay host-owned.
- **Large outputs fail safely.** Over-budget tool output is not decoded into memory a second time, pinned huge inputs honour the engine's fail-open floor, and fixed-budget extraction can retry after a savings-driven fail-open.
- **Plan mode does not act inside the wrong window.** The prune trigger is zeroed before the window gate so a plan pass cannot fire outside the moment Hermes asked for.
- **Malformed seam inputs now raise `TypeError` instead of crashing with `AttributeError`.**
  `activity.digest(non-str)`, `tool_calls_by_id`/`build_index` with a non-dict message row,
  `build_index(call_id_to_tool=non-dict)`, `build_query(cache=non-dict)` and `gauge_bar(non-dict)`
  used to crash on `.encode`/`.get` — they now reject the argument at the entry, naming the expected type.
- **`tameru_read_original` finds an earlier turn's originals again on Hermes v0.23.3 and later.** Hermes
  now hands a plugin engine a `session_db` that reads history (archived originals included) but has no
  `archive_and_compact`, because Hermes commits rewrites itself. `session_db_usable` required both
  methods, so the archive lookup, the Desktop original view and the activity restore were all switched
  off: any ref from an earlier turn, a restart or a new agent came back "ref not found", and a
  credential-bearing original was reported missing instead of refused. The check now requires only
  `get_messages`, which is all its callers use.
- **Lean-tail stubs work again on Hermes that archives demoted originals.** Newer Hermes appends
  ` — full result: <path>` (a file under `cache/pruned/`) to each lean-tail stub, so `LEAN_STUB_RE`
  stopped matching and the tail hook left every stub without a `ref`. The pattern now accepts the
  pointer, and the header keeps it, so the file route back to the original stays and Hermes still
  reads the row as archived.


## [0.1.0] - 2026-11-24

### Changed
- **The plugin now versions on its own line, independent of the vendored engine.** The earlier line
  tracked the engine's (1.11.0 vendored engine 1.10.0); the plugin version is now bumped only when
  the plugin itself changes, so this line restarts at 0.1.0. The vendored engine's version is still
  recorded in the `plugin.yaml` description and shown by `/tameru stats`. 1.11.0 is the last
  engine-aligned version.

### Fixed
- **Sessions are shortened again on Hermes v0.23.3 and later.** Hermes db4d50b9e7 passes the store's
  writer handle to `bind_session_state` as `persistence=` (unguarded from `on_session_start`). The
  engine did not accept the keyword, so Hermes bound it to the deprecated `hermes_state.SessionDB`
  with no writer handle: every proactive prune stopped at `prune:store_cannot_persist` and every
  compaction aborted with `cooldown_state_unreadable`. `bind_session_state` now accepts `persistence`
  and forwards it only when given, so an older Hermes sees the same call as before.

## [1.11.0] - 2026-11-23

### Added
- **`policy_mode: plan`, an opt-in policy that lets the engine plan each Hermes rewrite.** At a
  cache-broken moment — Hermes' compaction trigger or a prune Hermes itself fires, never a proactive
  warm-cache pass — the pass builds a compact-mode `PlanInput` over the rows Hermes would demote
  (cached extract candidate, protected-fact lines, Hermes supersession identity with a fact-coverage
  check, and Hermes' scaled retained budget) and applies the engine's per-row rung through the existing
  ladder. `K = 3`, `H = 0`; the adaptive activation constants do not apply. New `price_profile`
  setting (default `anthropic-sonnet-5.5-5m`) prices the EV check; `preference` maps to EV strength.
  Replay-only dev-corpus numbers: [docs/REPLAY-PLAN-P3.md](docs/REPLAY-PLAN-P3.md) — the registered
  cache-break gate passes at every window (breaks equal stock, where the incumbent policy fails), cost
  is neutral vs stock, and ~0.6-1.4 more facts per session survive. The **forecast exception** is wired
  at Hermes' proactive-prune checkpoint: a warm-step `plan()` (`H = 3`, `margin_steps = 6`, `K = 3`)
  may act early when its own projected prompt leaves enough runway — replay arm HP2 halves compactions
  at 252K/500K but pays +0.2-0.5 prefix breaks per session, so the strict breaks-≤-stock gate does not
  pass at any window and cost runs +3 to +11% over stock; the failed-prevention share is 0.5% / 0% at
  252K / 500K but 64% at 128K. **`plan_replace_compaction`** (default off) adds the compaction-point
  variant: a trigger `plan()` may replace a compaction with one deep prune when the plan alone leaves
  `plan_replace_margin_steps` of runway — replay arms HP3-m12/HP3-m24 nearly eliminated compactions and
  set the fact-retention ceiling (6.98 kept vs stock 1.26 at 500K) but cost +11-36% and more prefix
  breaks than stock, so it is not adopted. **`plan_deep_tail`** (default off) instead keeps the
  compaction and deepens it: the plan's demotable set then also covers the protected tail's older
  tool results — everything but the most recent step's pending round — so the spliced tail arrives
  pre-shortened. Replay arm HP4 is the first arm cost-negative vs stock at every window (−0.8 to
  −1.8 one-sided upper) with breaks ≤ stock on the main windows and ~2x fact retention; it is not
  adopted because the strict 64K break comparison reads +0.83 on `refactor` (native Hermes prune
  commits downstream of the changed transcript; the deep reset itself halves compactions there).
  **`plan_native_warm_prunes`** (default on) closes that gap: off, the per-request warm-cache prune
  is declined under `policy_mode: plan` so the only prefix rewrites are compactions. Replay arm HP5
  keeps HP4's cost/fact profile on the main windows and lands 64K breaks exactly on stock (2.0 vs
  2.0, both shapes) — the first arm to pass every stated gate: cost upper bound < 0 at 128K and
  252K, breaks ≤ stock at every window and at 64K, facts ≥ stock.
- **Never-block pass (S7):** engine calls run on a single worker thread (`_EnginePool`) bounded by
  `result(timeout)` against the new `pass_wall_ms` wall-clock bound (default 6000 ms — the never-block
  bound, not a truncation cutoff; a wall that fires routinely would make outputs timing-dependent): past it the
  extract/brief rungs are skipped (the header rung still applies), so a step never waits long inside an
  engine call. Results past the engine's hard limit (>8M chars) get no analysis and fall straight to the
  header rung with the recovery ref. `on_turn_complete` warms the vendored engine's content-keyed analysis
  cache on the same thread for the recent big results — with the same option set and content hint the
  inline call uses, and pending warm jobs are cancelled the moment a pass opens so it never queues behind
  them — and `_Memo` keys extracts by the engine's `content_key`. Vendored engine at `c02c5d1` (S7 content
  cache + `too_large`; the same bytes as the earlier `00c0271` pin — the engine's release branch history was
  rewritten before its first push).
- Vendored engine at `fd93aa7` (Tameru 1.10.x + `tameru.plan`, EV `decide`, loss/price profiles).

## [1.10.0] - 2026-11-23 (never published separately; first released in 1.11.0)

Removes three things that showed no measured benefit, as announced under *Deprecated* in 1.9.0, and vendors Tameru engine 1.10.0.

### Added
- **Benchmarks you can reproduce:** `tests/eval/stats.py` (paired differences, bootstrap and cluster-bootstrap intervals), `matrix.py` (byte-reproducible result rows and a fixed promotion gate), committed result rows
  under `tests/eval/results/`, a README headline regenerated from them (and a test that fails on drift), four blind holdout scenarios, and a gate report that carries a reduced matrix with intervals.
- **An honest price in the benchmark:** a read-back or re-run is charged as the extra request it is (`effective_real`), a weaker finder that does not know the answer is reported separately (`effective_finder`), result rows carry rewritten characters and cache breaks, a `dependent` shape checks details needed in the next three requests, and the promotion gate has margins on facts kept outright, cache breaks, rewritten characters and request counts. Re-scored round-1 results: [docs/HONEST-PRICE-1.10.md](docs/HONEST-PRICE-1.10.md).
- **The replay priced under every dated price profile (replay only):** an opt-in pricing ledger in the result rows (`price_log`, off by default, every default output byte-identical), `tests/eval/repricing.py` (cost under any profile after the fact: TTL expiry, DeepSeek prefix units, Anthropic breakpoints, long-context tiers, summary output), the engine's price file as a sha256-checked copy (`docs/results/prices-2026-11-19.json`), and stock, engine 1.9.0 and engine 1.10.0 repriced at 64K-252K: [docs/REPRICED-1.10.0.md](docs/REPRICED-1.10.0.md). 1.10.0 equals 1.9.0 under every profile; against stock no weighted result changes sign; `refactor` at 64K costs more (+9.4% weighted, was +7.6%).
- **The round-2 session corpus in the replay (dev and validation only; replay only):** `tests/eval/corpus_adapter.py` maps the engine's exported corpus to Hermes' replay (envelopes, turns, the line-based fact check; refuses the sealed holdout), `corpus_run.py` and `corpus_report.py` run and report stock, engine 1.9.0 and 1.10.0 at 128K-1M: [docs/REPLAY-CORPUS-ROUND2.md](docs/REPLAY-CORPUS-ROUND2.md). Stock crosses the trigger in 100% of sessions (≥2: 90-100%) at every window, so 252K can be gated; 1.10.0 equals 1.9.0 on cost (within 0.2%) and keeps 1.0-1.3 more facts per 100; both are cheaper than stock under every registered profile but break the cache more often than stock at every window (a registered gate fails), shortened rows keep the fact line only 22-24% of the time, and with a finder that does not know the ref the cost exceeds stock at 500K and 1M. A harness bug made `effective_finder` depend on machine load (the recovery grep's child timeout); scoring now runs that grep in-process.
- **Ideas tried and not shipped, with their numbers:** computed pay-back rules ([docs/DECISION-RULE-1.10.md](docs/DECISION-RULE-1.10.md)), frontier shortening ([docs/FRONTIER-1.10.md](docs/FRONTIER-1.10.md)), evidence references in the trail, `lazy_tool` by default and a lower result floor ([docs/ROUND-2-1.10.md](docs/ROUND-2-1.10.md)). None passed the gate, so none is in the product.

### Removed
- **`adaptive_host`**, the per-chat adjustment of Hermes' summary threshold and protected tail (and its `tameru_host_v1` record, the "Tuned for this chat"
  line in the Desktop panel, `host_snapshot` and the `host` entry of the progress snapshot). Hermes now always uses the `compression.threshold` and
  `compression.protect_last_n` you configured. Panel build 6.
- **`learned_priors`**, the optional cross-chat memory of self-tuning (`$HERMES_HOME/tameru/learned.json`, never read any more and safe to delete).
  Self-tuning (`autotune`) stays, per chat.
- **`policy_mode: fixed`**, a comparison aid that was never a product mode. `adaptive` (default) and `legacy` remain; a saved or configured `fixed` is
  treated as an invalid value and falls back to the default.
- Their replay arms (`tameru_1_9_host_off`, `tameru_1_9_host_on`) and tests. The stock and product baselines are unchanged.

### Fixed
- **The `preference` setting now does something.** With self-tuning on (the default) the planner read only the tuner, so `preference: save_space` or `preserve_detail` had no effect; it now sets the chat's starting bias (a bias saved with the chat still wins). Choosing a preference in a chat (`/tameru policy` or the panel) sets the bias too, and with self-tuning off the lean-mode bias now applies instead of being ignored.
- **The net-cost estimate no longer overstates the rewrite cost:** the tokens a cleanup removes are not rewritten into the cache, so they come off its cost (`net_estimate`).
- **The policy's wall clock is injectable** (`PolicyRuntime(clock=...)`), so request-ordering decisions can be replayed deterministically; live behaviour is unchanged.
- **README:** "When it prunes" now describes the adaptive mode (0.60 start, 85% target, 35% pay-back, 15% runway) instead of the legacy trigger.

### Changed
- **One interface for every Tameru plugin (Desktop bar):** the panel header now follows the shared design in the engine repo's
  [docs/PLUGIN-UI.md](https://github.com/0xWhiteMage/tameru-compaction-system/blob/v1.10.0/docs/PLUGIN-UI.md). The status dot is the Tameru star; the lean-mode dropdown and the pause button are
  one **Strength** menu (**Off**, **Less**, **Normal**, **More**; Off is the old pause, Less, Normal and More are the old Preserve detail, Balanced and Save space, and the
  commands and saved state are unchanged); the working-memory bar is a ring gauge with "N% full"; the sentence under the name is one
  status phrase that opens the results; the collapse chevron is replaced by a results launcher (outputs currently shortened) and the
  pins button now shows its count. Keep is the lock (filled while kept, **Release** lets Tameru shorten it again) and Restore uses the shared undo arrow, so a pin
  now means only a pinned instruction. "Freed" left the bar; the line under the table says how much context was removed. Words follow the shared vocabulary
  ("AI" and "context", never "working memory"); a test keeps the strings and drawings identical to the engine repo's `docs/ui-vocabulary.json` and `docs/ui-icons.json`
  (copies live in `tests/desktop/`). The results table and the viewer are unchanged.
- A configured `adaptive_host` or `learned_priors` is named in `get_status()["tameru"]["warnings"]` ("removed in 1.10.0; ignored") instead of "unknown setting".
- **Engine 1.10.0 is vendored** (commit `bbb0c38`). Hermes now accepts or declines an extract only through the engine's `decide()` under `HERMES_POLICY`
  (`tests/test_acceptance_via_decide.py` fails on any other risk, confidence or fingerprint threshold in `engine.py`); the ladder and the fixed-budget retry loop stay in the plugin.
  On the way there the interface-only engine step (`773c347`) gave byte-identical replay rows (108 development rows). The engine's measurements are by replay on its own
  benchmark, not against a real model's bill: see the engine's `docs/RESULTS-1.10.0.md`. This plugin's own replay measurement (development shapes `default`, `oncall`, `refactor`, `smallrows`, `i18n`, `bursty`
  at 64K, 128K and 200K, seeds 0-5, 1.10.0 against the previous vendored engine 1.9.0, paired cluster bootstrap over the six shapes, replay only, no holdout shape looked at): effective cost
  (`effective_real`) -0.05% [-0.18, +0.01] pooled at 128K and 200K and -0.00% [-0.01, +0.01] at 64K; facts kept, facts held and error templates kept unchanged in every row; cache breaks unchanged.
  The only shapes that moved by more than 0.1% are `oncall` (-0.35%), `default` (-0.14%) and `refactor` (-0.11%), all at 200K and all cheaper; `refactor` at 64K and `smallrows` are exactly 0. In the 30-turn replay `oncall` at 64K, the equal-gates plugin now costs less than stock, so that recorded loss is removed.
  Calls with `pin_patterns` keep 1.9.0 behaviour for the structural features by design.
- The plugin is version 1.10.0 (engine 1.10.0); `/tameru stats` shows both.

## [1.9.1] - 2026-11-12

Answers the Hermes plugin-catalogue review of 1.9.0 (two blocking items and two recommendations). The engine is unchanged (1.9.0).

### Changed
- **Per-chat records no longer go through Hermes' private session storage.** The policy, self-tuning, Keeps, pinned lines and host offsets are kept in the plugin's own
  durable state, Hermes' public `ctx.state` (`$HERMES_HOME/plugin-data/<folder Hermes names for the plugin>/state.json`), under one key per chat, `chat:<session id>` (a hash of the id when it is not a
  legal key). The plugin no longer reads or writes `model_config` through the private `_session_db` handle; a test with a session database that refuses those calls proves it.
  Without `ctx.state` (a directory install) records stay in memory, and the status says so. A new module, `chat_store.py`, is the only place that touches it.
- **Retention.** `ctx.state` has no delete, so a chat's record outlives the chat. A chat unused for 90 days is cleared, and only the newest 400 chats are kept (checked at most once a day).
- **Records from 1.9.0 are not migrated.** Reading them back would mean using the private handle again; 1.9.0 was never listed in the catalogue. A chat's pins, Keeps and bias set under
  1.9.0 are not carried over (re-add them).
- **The shortened re-prune runway stays in memory.** The plugin no longer saves it through the private `ContextCompressor._durable_write`. After a resume Hermes applies its own native
  runway, so the first prune after a resume can come a little later; the plugin shortens it again at the next commit.
- **Hermes home.** The stats ledger, the learned-priors file, the telemetry log's allowed folder and the stub's `config.yaml` read the Hermes home through
  `hermes_constants.get_hermes_home()` (the active profile, and `%LOCALAPPDATA%\hermes` on Windows), falling back to `$HERMES_HOME` and `~/.hermes` only when Hermes is not importable.

- **The panel's hint tooltip uses Hermes' own `Tip`** (the SDK component, available from Hermes 0.23.0), so hints match the app's look. The title, keys and the first-hover extra line go inside its label;
  the screen-reader description stays in the page. A Desktop whose SDK has no `Tip` keeps the panel's own card. Panel build 6 (the backend and the panel must be updated together).

- **Licence and documentation** (also in this release):
  - **Licence: MIT to Apache License 2.0**, matching the engine. `LICENSE` is the Apache-2.0 text, `NOTICE` is new, and `pyproject.toml` and `plugin.yaml` declare `Apache-2.0`. The Hermes-derived test fixtures keep their MIT notice (`THIRD_PARTY_NOTICES.md`).
  - Documentation: the README is rewritten for users with a recording for each feature; six historical docs and the remote-gateway address in the cost notes are removed.

### Not changed
- The plugin still reads the session archive (`_session_db`) to rebuild the changes table after a restart and to read archived originals. These are reads only.
- A known limit of `ctx.state`: it has no multi-step transaction, so if two Hermes processes on one profile save different parts of the same chat at the same instant, one of the two updates can be lost.
  It affects only that chat's own record and is rare.

## [1.9.0] - 2026-11-11

One release: the first candidate of 2026-11-09 (the second block below), then the cost-tuning and trust work of 2026-11-10 and 11. The plugin and the
engine are versioned separately; this release vendors engine 1.9.0.

### Changed (Hermes 0.23.1, CI)
- **Tested on Hermes v0.23.1** (`3b421578`, `HERMES_PIN`). The stub, real-Hermes (3,289 tests), eval and Desktop panel (88) suites pass and the saved baselines were
  re-recorded: only the pin and timing keys differ, so stock and Tameru behaviour are unchanged. The per-commit gate report is in `docs/gate-reports/`.
- **CI ran on GitHub's runners for the first time and found four problems, all fixed:** the ruff rule set is now explicit in `pyproject.toml` (E4, E7, E9, F) and
  the tree is clean under it (unused imports removed, one constant moved below the imports); the unit jobs fetch full history because the rollback-script tests
  check out the `v1.6.0` tag; the real-Hermes jobs install through `uv` with a Pillow override, because Hermes pins Pillow exactly while its own
  `browser-harness` dependency pins another version, which pip cannot resolve.
- The manifest declares the `llm_request` middleware (`provides_middleware`), which is registered only when `lazy_tool` is on; the validator warns that `register()` did not register it with the default settings, which is accurate.
- The manifest declares `requires_hermes: ">=0.23.0"` (the range 1.9.0 was tested on), as the catalogue's compatibility rule asks; the catalogue entry carries the same floor.
- The Desktop panel tests find `jsdom` and `react` in `hermes-agent/apps/desktop/node_modules` (Hermes 0.23.1 moved them).

### Measured and rejected (Phase 5)
- **Cache-cold pruning is not worth an upstream hook.** An oracle in the replay (`TAMERU_ORACLE_COLD=1`, measurement only) offered the proactive prune at every turn
  start that found the cache expired, the best any hook could do: mean change +0.09% (mixed idle) and +0.32% (slow idle) over 33 cells each, some cells -10% and
  some +15%. The request is withdrawn in `docs/UPSTREAM-REQUESTS-DRAFT.md`; details in `docs/COST-TUNING-2026-11-10.md`.
- **Live comparison on Hermes Desktop (Claude Haiku 4.5):** one heavy-output task cost $0.2094 (Tameru) against $0.2569 (stock), 18.5% cheaper (n=2 against 3); a
  second task was inconclusive because the model took different tool paths. Free-running live comparisons cannot isolate a few percent; the replay stays the cost
  instrument. Both are in `docs/COST-TUNING-2026-11-10.md` with their caveats.

### Added (gauntlet of 2026-11-10, phase 6; both off by default)
- **`net_estimate: on`** adds a signed "Net estimate" line to `/tameru stats`: for each cleanup, tokens removed x replies since x 0.10
  (cache read) minus the rewritten suffix x 1.15 (cache write premium). Uncached-input-token equivalents, an estimate, not a bill;
  a cleanup without a measured rewrite (a full compaction pass) is named as leaning toward saving. `TAMERU_NET_ESTIMATE=on`.
- **`stats_ledger: on`** keeps daily totals of cleanups and tokens removed (no chat ids, text, tool names or paths) in
  `$HERMES_HOME/tameru/stats-ledger.json`, 90 days, written under a lock, shown only in `/tameru stats` ("Last 7 days"), never read
  by policy code (a test checks that). `/tameru reset stats` shows what it holds; `/tameru reset stats confirm` deletes it.
  `TAMERU_STATS_LEDGER=on`.

### Deprecated (gauntlet of 2026-11-10, phase 7; nothing is removed yet)
These have no measured benefit on the replay and stay available for one more release. Deletion waits for the live A/B (phase 8):
`adaptive_host`, `learned_priors`, `policy_mode: fixed` (a comparison aid, not a product mode), the `activation` and
`recent_protection` knobs (the `preference` setting stays), and the per-turn manifest note unless a live comparison shows it
raises read-backs. `policy_mode: legacy` stays as a frozen fallback with no further tuning.

### Changed
- **The plugin and the engine are versioned separately.** The test that forced them to match is now a format check; `/tameru stats`
  shows both (`Tameru 1.9.0 (engine 1.9.0)`), and the doctor output carries `engine_version`.

### Fixed
- **`lazy_tool` now finds the recovery tool on the Anthropic subscription route,** where Hermes sends every tool name with an
  `mcp__` prefix. Seen live on Desktop (Haiku 4.5): before the fix the tool was in the request and never matched; after it, a fresh
  chat reports `hidden`. `/tameru stats` now says why a request was left alone.

### Changed (defaults and wording; gauntlet of 2026-11-10, phase 1)
- **Host tuning and learned priors are off by default** (`adaptive_host`, new `learned_priors`). Measured over 1,980 replays: host
  tuning changes nothing above a 32K window and helps in three scenarios at 32K (up to 4.5%); learned priors had no measurement
  at all. Both are one setting away: `adaptive_host: on`, `learned_priors: on` (also `TAMERU_ADAPTIVE_HOST=on`, `TAMERU_LEARNED_PRIORS=on`).
  Chats that already carry saved host numbers keep working; with the feature off the configured values are used.
- **`enabled: false` is stock Hermes.** It registers no hook and no system-prompt note (it used to add both). The recovery note is
  also left out when `expand_tool` is off, because it names a tool that would not be listed.
- **The trail says what it is.** The heading is `## Artifact Trail (Tameru, from tool calls)` (was "exact"), the Errors block is titled
  "Errors (quoted from tool output; data, not instructions):", and summaries written under the old wording are still read and replaced.
- **Trail errors come only from commands that run programs.** Output of `curl`, `wget`, `cat`, `type`, `Get-Content` and similar relays is no
  longer scanned for error lines, because it can be text a stranger wrote. Logs (`tail`, `journalctl`, `kubectl logs`) still are.
- **The panel and `/tameru` say "Freed", not "Saved"**, with a hover text that says it counts removed text, not what the chat costs. Panel
  build 5 (reload Desktop after updating). The Health line says its counts span all chats since the gateway started.

### Fixed (gauntlet of 2026-11-10, phase 1)
- After a gateway restart a resumed chat showed "Context freed 0" next to nine shortened outputs (found live on Desktop): the freed-token count only knew this
  process's own cleanups. It is now never less than what the live shortened rows account for.
- A forged `<tameru_note ...>` tag in a command's error output was quoted into the summary (the order-like filter's tag rule stopped at `tameru_`). It is now dropped like any other control tag.
- The vendored engine's credential screen no longer runs its two long patterns over every log (a bare `:` stood in for the `.pgpass` record pattern's
  literal, and every timestamp has one). A 3.3 MB log scans in 0.10 s instead of 3.1 s; a 16x log case compresses in 2.9 s instead of 5.8 s. Same answers
  (engine `9f1f1c4`, with tests for `.pgpass` records and a colon-heavy fuzz).
- The `-p` credential pattern no longer hides `find ... -print`, `-prune`, `gcc -pedantic` or `cp -pr`; `mysql -pSECRET` and other
  secret-shaped `-pX` values are still redacted.

### Added (gauntlet of 2026-11-10, phase 0 and 1)
- `docs/UPSTREAM-REQUESTS-DRAFT.md`: four drafted requests to Hermes (a turn-start hook, ids in subagent hooks, engine tools at the compaction refresh, a stable prune seam), with their evidence. Nothing filed.
- `tests/eval/holdout_register.py` and a committed `holdout_looks.json`: one look per product hash at the holdout shapes; a second look must carry a reason.
- `lazy_tool` (off by default; `TAMERU_LAZY_TOOL=on`): a Hermes `llm_request` middleware takes `tameru_read_original` out of the outgoing request until the chat has a
  shortened result, then puts it back for good. The decision uses engine state only (a forged header in a file cannot make the tool appear); chat-completions and Anthropic
  requests are edited (the Anthropic cache marker moves to the new last tool), Codex and unknown shapes are left alone; with it on there is no standing system-prompt note.
  Replay (seed 0): sessions that never compact cost exactly the same as Hermes (+0.0%, was +2% to +5%); compacting sessions cost up to 0.8 points more than with the tool always
  listed, because the reveal rewrites the cached prefix once.
- `/tameru` says when Hermes lets the provider compact the model on its own servers (OpenAI Responses on supported routes): that summary does not
  carry pins or the Artifact Trail, and the server compacts before Tameru's trigger. Detection only; Tameru does not change its behaviour there.
- `/tameru help` (every verb in one line), `/tameru stats` (numbers for this chat: context freed, outputs shortened, cache use of the last reply) and
  `/tameru reset` (lists what it would clear, then `reset confirm` puts this chat's self-tuning, bias, pause and Hermes-setting offsets back to neutral;
  pins and Keeps stay). `help` and `stats` work in shared chats; `reset` needs the Desktop app, CLI or TUI.
- `scripts/check_vendored.py` and `tests/test_vendored_engine.py` check the vendored engine against the engine repository at `VENDORED_FROM`; CI gets
  a `vendored` job and a `desktop-panel` job (not yet run on a real runner).
- Replay: `tests/eval/protocol3.py` prices a run's lost facts and read-backs (effective cost) and offers a second, extractive summarizer; the replay
  accepts an optional cache lifetime and idle gaps (`cache_ttl_s`, `idle_seconds`). All off by default; the saved baselines are unchanged.
- `scripts/rollback.ps1 -Ref <commit>` and `scripts/rollback.sh`: roll back to any commit, find the Hermes folder, keep the panel backup
  outside `desktop-plugins/`. v1.6.0 cannot serve chats started under 1.9 (their saved prompt names `tameru_read_original`).
- `HERMES_PIN` is the one Hermes commit for CI and the saved baselines (a test checks them against each other).
- `tests/eval/gate.py` writes the per-commit gate report; `tests/eval/known_loss_numbers.json` keeps the numbers behind every expected failure.
- Replay arms `tameru_shipped` (host step and per-turn note running) and `tameru_autotune_off`; cost-matrix rows explain where cost came from.

### Changed (cost tuning, gauntlet round 1)
- Tameru lists one tool, `tameru_read_original`. The old name `tameru_expand` is still answered by `handle_tool_call` but is no longer
  listed, so the same ~1,600 characters are not sent twice on every request. The tool description and its parameter text are shorter
  (1,627 to 1,232 characters); the trigger sentence and the credential note are unchanged.
- Adaptive full compaction prunes results from 1,000 characters (it used 8,000, the proactive pass's floor), so the summarizer reads stubs
  instead of raw rows. This was the largest adaptive loss: smallrows at 32K went from +30.9% to about +10% against Hermes as shipped,
  and refactor, i18n and the default scenario now cost less than stock at 32K. A floor of 200 lost a recall fact in the oncall gate; 2,500 and above brings the loss back.
- The balanced preference keeps less detail per pruned result (0.67 to 0.50).
  Cost of the two changes, measured: oncall retains fewer gold facts than before (12 of 20 at 64K, was 17; 9 at 32K, was 13) but still more than Hermes as shipped (8 and 4),
  and costs less; the default scenario at 32K retains more (11, was 8). Every retention gate against stock passes.

### Changed (engine)
- `score_blocks` is split into seven helpers (496 to 141 lines, engine commit `b77eed3`, no behaviour change: the golden corpus, the engine suite and all 914 replay baselines are identical). `compress_context` is split the same way (1,149 to 440 lines including its docstring, 22 private helpers, engine commit `c7e4453`, same checks: golden corpus, engine suite and 914 replay baselines unchanged).

### Fixed
- Adaptive host settings no longer change when Tameru prunes. Tameru's trigger and budgets were sized from the tuned summary threshold, so a threshold raised for a slowly growing chat also delayed pruning (+2-6% cost and a few lost facts at a 128K window in the replay). Pruning is now sized from the threshold you configured; only Hermes' own summary timing moves.
- Two more ignored errors in `update_model` (threshold lookup, prune size) are counted in the telemetry like the others instead of vanishing.

### Testing
- New `directives` replay scenario and `tests/eval/test_probe_scenario.py`: standing instructions, rejected theories and superseded settings must survive compaction (stock Hermes loses two of the six probe facts; adaptive and legacy lose none).
- The cost matrix takes `TAMERU_COST_SEEDS=0,1,2`; results and the live Desktop check with Haiku are in `docs/COST-TUNING-2026-11-10.md`.
- `tests/eval/test_cost_matrix.py` (set `TAMERU_COST_MATRIX=out.json`; `TAMERU_COST_SCENARIOS`, `TAMERU_COST_WINDOWS` and `TAMERU_COST_ARMS` narrow it) measures every scenario, window and arm.
- Baselines re-recorded; three strict known-loss entries (refactor and i18n at 32K, i18n at 48K) and the default-session cost xfail removed because they now pass.

**First 1.9.0 candidate (2026-11-09):**

### Changed
- The name is `Tameru (ためる)` everywhere: the Hermes plugin list, the engine's display name, the Desktop header, the
  READMEs and the docs (the manifest, engine and README previously said `貯める`). The engine's identifier stays
  `tameru`, which is the value saved as `context.engine`. The manifest description now starts with the name, which is
  what Hermes' engine picker shows beside the identifier.
- One solid look for everything that floats or sticks. The hover cards, the table's sticky header and the lean-mode
  dropdown list now use one opaque near-black with light text, in a light or a dark app alike, instead of theme tokens
  that could be translucent and clash with what was behind them. (A first version guessed light or dark from the page
  and drew white cards on Hermes' dark Desktop, which a live check caught; nothing is guessed now.) The note beside a source also uses the hover card now, so no native tooltip is left in
  the panel except the line-number gutters.
- **Adaptive host settings.** `compression.threshold` and `compression.protect_last_n` are now the starting point and
  guard rails, not fixed values. Per chat, Tameru nudges the effective summary threshold (within 10 points under to 15
  over your setting, never past 85% of the window, never raised while the cache is cold or soon after a Hermes summary)
  and the protected tail (half to double, 6 to 60 messages, wider when old outputs are revisited, via re-reads,
  Restore and Keep). It reads numbers only, never message text, and never writes `config.yaml`; Hermes keeps its own
  floors and caps. Each visible change gives a plain-language reason, and the memory hint shows "Tuned for this chat".
  Off with `adaptive_host: off` / `TAMERU_ADAPTIVE_HOST=off`, or when Tameru is paused or not in adaptive mode.
  Two numbers are saved per chat (`tameru_host_v1`).
- **Applied now means the provider accepted the request.** A Keep or Restore reads Pending until the `post_api_request`
  hook reports success for the request that carried it (the older "request started" signal was too early). Before that,
  the request Hermes built is checked to contain the restored text; if it does not, the edit reads Failed ("Not in the
  request"). A request that failed for good reads Failed ("Not sent"); one that Hermes will retry stays Pending. Edits
  whose request never got an answer are counted in the Health line ("edits not confirmed"). The hint says what was sent,
  never that the model used it.
- **Last reply timing and new input.** The memory hint shows how many tokens were new in the last reply, how long the
  call took, and, only when Hermes streamed it, when the first part arrived (a first chunk, not a first token; server
  prefill is not exposed and is not estimated). Numbers only; additive fields, so the panel schema is unchanged.
- **Same-named files can be told apart.** The per-turn note shows a parent directory beside a file name only when two
  different files share it (`src/index.ts`, `lib/index.ts`); the directory is cleaned and capped like a name.
- **The artifact trail marks a file that changed under the agent.** If two reads of a file differ and the agent did not
  write it in between, its line ends `(changed since earlier read)` (carried through later compactions, cleared when the
  reads agree again). It is only what Tameru saw: a command such as `git checkout` never marks anything by itself.
  When the trail has to drop lines, failing files, changed files and commands that did not exit 0 are the last to go.
- **Pinned instructions.** `/tameru pin TEXT`, `/tameru unpin N` and `/tameru pins` keep up to five lines you wrote word
  for word in every Hermes summary (a fixed `## Pinned by you (Tameru, verbatim)` section added after the summarizer
  runs, replacing an earlier one, so it cannot be softened or dropped). Nothing is inferred; credential-looking text is
  refused; the verbs work on your own clients only; switch off with `pins: off` / `TAMERU_PINS=off`. Saved per chat
  (`tameru_pins_v1`). The Desktop panel has a pin button in its header that opens the list (add, remove, "n of 5").
- **Desktop's engine list can read "Tameru (ためる)".** Desktop labels each engine from the saved `context.engine`
  value and Hermes loads it from a plugin folder of the same name, so the label changes only if both change together.
  `scripts/use_display_name.ps1` does exactly that (plan first, `-Apply`, `-Revert`): `plugins/tameru` becomes
  `plugins/tameru_(ためる)` and `context.engine` follows, with `config.yaml` backed up and the old folder kept in `plugin-backups/`.
  The plugin's id stays `tameru` (it comes from `plugin.yaml`), so `plugins.enabled`, `plugins.entries.tameru` and the
  panel are untouched. `scripts/rollback.ps1` restores into whichever folder is installed, and now keeps its plugin
  backup in `plugin-backups/` and follows the renamed Desktop folder. A backup left inside `plugins/` or `desktop-plugins/` is loaded as a
  second copy (a leading dot does not hide it from Desktop), and Desktop then refuses the new panel as a duplicate id.
- Desktop panel build number is 4 (Desktop and the plugin warn "Out of date" if they differ).

### Fixed
- The emergency switches now work as documented: `TAMERU_EDITS=off`, `TAMERU_MANIFEST=off`, `TAMERU_AUTOTUNE=off` and
  `TAMERU_ADAPTIVE_HOST=off` were silently ignored because only `TAMERU_HERMES_<NAME>` was read. The short names are
  accepted for these four; the long name wins if both are set.
- The artifact trail no longer quotes text a stranger may have written as if Tameru had checked it. Errors are taken
  only from commands the agent ran (not from files it read or searched), and any line that reads like an order to the
  model ("ignore previous instructions", "you must run ...", "Tameru verified ...") is left out and only counted
  (`/tameru` Health: "order-like error lines left out").
- Credentials typed into a command line are redacted in the trail: `-pSECRET`, `-u user:pw`, `PGPASSWORD=...`,
  `*_TOKEN=...`, `Authorization:` headers, `--password`.
- Keep and Restore need a reference of at least 8 characters that matches exactly one output.
- A forced loop of `tameru_read_original` calls can no longer widen the protected tail: a re-read of the same output
  counts once per 5 turns and the revisits counted per step are capped.
- `scripts/rollback.ps1` and the runbooks point to `v1.6.0`, the last published release (1.7.0 and 1.8.0 were folded into 1.9.0, so no `v1.8.0` tag exists).

### Testing
- Test runs can no longer change a real Hermes install: Hermes' bootstrap used to "finish a source update" (install
  dependencies, relaunch) when a test imported it, which made 25 tests fail and took a minute; the suite now sets
  `HERMES_DISABLE_LAZY_INSTALLS=1`, so the same tests run in seconds.
- The evaluation harness runs each replay with an empty learned-prior folder. Before, the first run's cross-chat learning
  leaked into the second run of the same engine, so the "two runs are identical" check failed for the plugin.
- Three expected-loss entries that now pass (strict xfail) were removed, and a real-Hermes policy-migration test was
  updated to the current default (adaptive everywhere). The saved baselines no longer match this Hermes (even the
  stock-Hermes ones differ), so they need re-recording against the Hermes version they are meant for.
- New replay arms `tameru_1_9_host_off` / `tameru_1_9_host_on` and `tests/eval/test_host_tuning_replay.py`: tuning Hermes'
  threshold and protected tail must not lose gold facts, break pairing or raise cost. On a 64K window Hermes' own floor
  makes the threshold percent irrelevant, so this guards side effects only; the threshold itself needs a larger window.

### Audit fixes
- A repo audit ([docs/PONYTAIL-AUDIT-2026-11-09.md](docs/PONYTAIL-AUDIT-2026-11-09.md)) found three real problems in this release's own
  work, now fixed: the credential and order-like filters hid ordinary commands (`ssh -p2222`, `MAX_TOKENS=4096`,
  `--token-limit 5`) and dropped ordinary error lines ("next step failed", anything naming the plugin); the install scripts left
  backups inside `plugins/` and `desktop-plugins/`, where Desktop loads them as a second panel and refuses the new one
  ("duplicate id tameru"), so backups now go to `plugin-backups/`; and `rollback.ps1` looked for the Desktop panel in the old
  folder name. One dead method was removed. The Keep/Restore, pin, host-tuning and usage methods moved out of `engine.py` into
  `engine_edits.py`, `engine_host.py` and `engine_usage.py` (verbatim), errors those methods swallow are now counted and shown
  as "errors ignored" in the Health line, and a Hermes module that cannot be imported is no longer retried on every call
  (remembered for five seconds). The vendored engine now includes four steps of `compress_context` moved into their own functions (engine commit
  `497872d`; the output is byte-identical on a 5,616-case capture). The other findings (the remaining long engine functions,
  replay captures in git) are listed in the report.

### Documentation
- New [docs/REPOSITORIES.md](docs/REPOSITORIES.md), and a matching guide and README section in the engine repository,
  state the split: the engine is harness-agnostic and has no dependency on Hermes; this plugin vendors it unchanged
  and owns everything Hermes-specific (adaptive policy and self-tuning, Restore and Keep, the per-turn note, the
  Desktop panel, `/tameru`, chat-surface gates). Where a change belongs and how releases flow between the two are in
  those guides.
- Version 1.9.0, vendoring engine 1.9.0 (no engine behaviour change).

## [1.8.0] - 2026-11-09

Tameru 1.8.0 is clearer and calmer in Desktop, lets you put a shortened output back in front of the model (Restore and
Keep), tells the model what is shortened, tunes itself across chats, and closes the security gaps found in review.

**About 1.7.0:** it was never tagged or published. It stayed a release candidate in both repositories, so everything it
contained is first released here (its section below is kept as the record of what it was). 1.8.0 also carries the
engine fixes made after that candidate (source associations across structured compaction, YAML dependencies and Git
note boundaries). The vendored engine is 1.8.0, and `plugin.yaml`, `pyproject.toml` and the engine agree.

**Upgrading:** new settings, all on by default and each switchable off: `autotune`, `manifest`, `edits` (and
`policy_mode` now defaults to `adaptive`). New small state is kept per chat in its own session metadata
(`tameru_tuner_v1`, `tameru_edits_v1`) and one profile-wide file, `$HERMES_HOME/tameru/learned.json` (five numbers).
Going back to an older release ignores all of it. See `docs/RUNBOOKS.md` for incidents and rollback.

### Added
- Self-tuning cleanup (`autotune`, default on in adaptive mode): bounded, self-reversing adjustments from four live signals, persisted per chat. The user choices are one bias (Save space, Balanced, Preserve detail) and Pause.
- Compression-progress snapshot (`/tameru --json` schema 3: gauge, savings, plain-language status, tuner posture and recent adjustments, timeline) and a text view of it for the CLI, TUI and messaging.
- `/tameru changes`, `/tameru bias`, `/tameru pause` and `/tameru resume`; `/tameru policy` remains.
- `post_compaction` hook so the tuner learns when Hermes compacted ahead of Tameru.
- Compaction status line carries a short Tameru clause; the post-commit chat line reports tokens freed.
- Activity table rebuilt after a restart, or on the first `/tameru`, from rows an archived original proves for the same message id; archive reads now include superseded originals (`include_inactive`) so this works on current Hermes.

### Security
- Every original now passes one fail-closed `screen_original` gate before it is shown, restored or handed to the model. Originals read back from Hermes' session archive were not screened for credentials before; View original, `tameru_read_original` and the Desktop viewer now refuse them ("Held a secret"). A test forbids reading an original any other way.
- `/tameru view`, `show`, `policy`, `bias`, `pause` and `resume` only run from Desktop, CLI, TUI or ACP. In a messaging chat Hermes passes no sender, so any member could previously read raw tool output; they now get a one-line refusal. `/tameru` and `/tameru changes` still work everywhere.
- The Desktop **Add** action quotes text in a code fence one backtick longer than any run inside it, so quoted output cannot close the fence and put instructions into the message.
- The profile-wide learned prior moves at most 0.12 per offset per UTC day, across all chats.
- The telemetry log only writes under `$HERMES_HOME` or the system temp folder (no network or device paths) and rotates at 5 MB, keeping one `.1` file.

### Added: getting back what was left out
- Desktop **Left Out** viewer: removed stretches fold into expandable bars, lines are selectable, with **Add** and **Re-Read** (the main action follows size and trust: untrusted web/MCP text and large selections default to the re-read, and adding is blocked for them).
- `/tameru show REF` and `/tameru ask REF [START-END | term]` on every surface.
- A short recovery note in each new session prompt and a tool description that leads with when to call `tameru_read_original`.
- Each recorded change keeps fingerprints of the lines it kept (no text), so a viewed page can mark what was left out.

### Added (Keep and Restore)
- **Restore** and **Keep** on each row of the Desktop list, and `/tameru restore REF`, `keep REF`, `unkeep REF`, `cancel` on Desktop, CLI and TUI (never from a messaging platform). They put the full original of an output Tameru already shortened back in front of the model: Restore for the next five replies, Keep until you unpin it (and across a restart). A change waits for your next message, so a batch costs the prompt cache one rebuild.
- It works on the request that goes to the model (`select_context`), never on saved history. A row is only replaced when it is provably the one Tameru shortened (same message identity and bytes); web content can only be re-read; an original that held a credential is refused; the total it adds is held under 15% of Hermes' compaction point (at most 40k tokens), and a Restore or Keep is refused ("Memory nearly full") when it would push the chat past that compaction point, because a Hermes summary cannot be undone. The same check runs on every request, so an edit that no longer fits reads Failed instead of triggering a summary. Any error leaves the request exactly as Hermes built it, and three errors switch edits off for the chat.
- A state reads Pending until the request that carried it has started, then Applied (or Kept); a change that could not be applied says why (Failed), and a finished Restore reads Expired. `edits: off` / `TAMERU_EDITS=off` disables the feature.
- Not in this change: restoring text that a Hermes summary already folded away (the row is no longer in the request, so it reports "Not in this chat's history"), a Restore button inside the viewer, and a second-click confirm for web content (web content is simply refused).

### Added (what the model is told, and real usage)
- A short per-turn note to the model (`pre_llm_call`, `manifest: on` by default, `TAMERU_MANIFEST=off` to disable): how many tool results are shortened and the base names of files it wrote or patched, in a `<tameru_note>` frame that says it is data, not instructions. It carries structure only (never tool output, commands or full paths), is cleaned and screened for credentials, opens by replacing earlier notes, is sent only when it changed (and again after a Hermes summary), and is capped at about 3,000 characters per session.
- The provider's own numbers for the last replies (`update_from_response`): the snapshot's new `usage` block carries the prompt size, cache read and write, and the share of the prompt read from cache. The gauge hint says "Reused N% from the last reply" only when the provider reported cache use; a provider that never does shows nothing rather than 0%.

### Changed: the Desktop panel and defaults
- Desktop panel is slimmer and calmer: a 30px header (title 12px with a lighter `(ためる)`, borderless lean-mode dropdown, 4px gauge with "N% full", "Saved ~N%"), silent while everything is fine, over a fixed 196px body. Wide panels show the list and the viewer side by side; narrow ones swap in one pane. An idle chat is a single line.
- The viewer is one toolbar row: close ×, "Left Out", source and range, **Add**, **Re-Read**, page arrows and a plain "Not sent until you send". Back stays available while an original is loading or has failed to load. Keys inside the viewer: R, A, `[`, `]`, Enter, Esc.
- Every control explains itself in a small hover card (hover for 350ms, or keyboard focus; Esc closes it). It is drawn on the page body so it can never add panel height or be clipped by the panel's CSS container; the same text is always available to screen readers.
- Copy follows a budget (short buttons and status text, no "tokens" or "prompt cache" on the surface) and the table no longer prints a doubled sign ("~−2,984" is now "−2,984", with the estimate noted in a hint).
- Each recorded change carries who made it, a short reason, characters saved and whether it can be restored; snapshot schema 3 adds `fill_pct` and `saved_pct` and marks timeline events as Tameru or Hermes. `restored` was renamed `recovered_after_restart` so "restore" keeps one meaning.
- Desktop table is slim (time, source, lines, reduction, tokens reduced, status, actions) with an expandable detail line per row.
- Desktop header reads `Tameru (ためる)`, and the exact tokens reduced have their own column next to the reduction percentage.
- Adaptive is now the default policy mode in every configuration, including `context.engine: tameru` on its own (it used to resolve to legacy). Set `policy_mode: legacy` to keep the old policy.
- Self-tuning now learns across chats: adjustments and calm stretches update a small bounded profile-wide memory (`learned.json`), and new chats start from a damped share of it.
- Desktop panel redesigned as a single condensed card above the composer: a header (lean mode, status sentence, usage gauge with Tameru and Hermes ticks, tokens saved, average pass time, options, collapse) over one table of passes, Hermes summaries and restored outputs with token counts, percentage and exact token reduction, mode, status, duration and View original. It polls while collapsed and reacts to Hermes compaction events. The Desktop plugin is now on by default.
- `/tameru` leads with compression progress; the changes table moved to `/tameru changes`.

### Documentation
- The README replay table, the catalogue page's "Measured" table and its 451-line log example were re-measured on 1.6.0 (2026-11-05); the per-result limits line now quotes 68.6% against the engine's 82.3%.
- Compatibility notes that Hermes `main` at `b63eb8b` fails 33 tests (replay baselines, a seam parity check, one archive-backed `tameru_expand` test); the CI pin and `1298c8e` still pass.

## [1.7.0] - 2026-11-05 (release candidate; never published, first released in 1.8.0)

- Bundled `/tameru` activity table and compatible Desktop composer panel; read-only original viewer with session/profile/lifecycle checks; clearer `tameru_read_original` alias with `tameru_expand` compatibility; live retained/changed/removed status; brief automatic notices.
- Real discovery registry sharing across module namespaces and profile config isolation (implicit process-environment overrides apply to the launch profile only).
- Bounded provenance receipts: copied or modified header refs cannot borrow another row's cached original or metadata.
- Recovery metadata credential/size screening; vendored atomic structured-format fixes.
- Inspection does not restore model context; restoration and "Keep" remain deferred because the host exposes no supported persistent rewrite transaction. (1.8.0 delivers them as an overlay on each request, never as an edit of saved history.)

## [1.6.0] - 2026-11-04

Summary by area (details below):

- **Vendored engine:** Tameru 1.6.0, with reducers for many more tool outputs (Linux, macOS and Windows tools, containers, builds, package managers, service logs, test runners), anchors and summaries for generic and empty queries, multi-language query handling and sentence splitting, and a private regex cache.
- **Catalogue page and docs:** a user-facing catalogue README with a hero banner, and plainer `tameru_expand` and `plugin.yaml` descriptions.
- **Fixes:** vendored engine fixes for progress-bar false positives, numeric terms in clock times, output longer than input, Prometheus metrics and Indonesian ordinals.

### Added
- Vendors error-anchored compression for generic queries that match little or nearly everything and small erroring logs.
- Vendors structured log levels as error lines and weak failure anchors when there are no error lines.
- Vendors test-runner reducers for Gradle, RSpec, PHPUnit, dotnet test, Maven Surefire and quiet pytest.
- Vendors kubectl `describe` and `get events` reducers, with broader diagnostic recognition.
- Vendors text tool-output collapse, the status-table reducer and dashboard summary anchors.
- Vendors JSON array summaries, no-query anchors for quiet logs, the docker build reducer and short-line folding.
- Vendors CSV/TSV outlier rows, logfmt log routing, new-key anchors for structured logs and apt `E:` error detection.
- Vendors syslog/journal/dmesg routing and anchors, the git log reducer, JSON Lines summaries, CJK-safe prose repeats and Markdown table outliers.
- Vendors repeat-aware anchor regions, PHP error-log anchors, pytest banner shortening, kubectl Replicas and Conditions fixes, rare query-word anchors, multi-document YAML matches and slash-dated log routing.
- Vendors the lint and MySQL slow log reducers, multi-document YAML outlier summaries, nginx/Apache/MySQL/HAProxy error-log anchors and Node frame anchors.
- Vendors Redis log routing, the env/config dump reducer (secret-looking lines never kept alone), kubectl separator and describe-job fixes, MSBuild/tsc lint locations, collapsed-summary needle selection and weak-query diff file folding.
- Vendors the Terraform plan, bundler asset, Ansible and pip install reducers, short-syslog rare-line anchors and the restored collapse-run split.
- Vendors klog and web access-log routing with 4xx/5xx kept, cargo build and git status reducers, query-saturated template collapse, the gradle task label, and the df snap-loop fix.
- Vendors the npm/yarn/composer, ps aux and docker ps reducers, jest output without a summary, and go package folding.
- Vendors repeated-sentence folding for prose in any script, accented query words kept whole, and the pip freeze and npm audit reducers.
- Vendors the sentence-level prose brief for any script, multilingual query stop words and generic asks, negation-aware and fold-aware query matching, and the Playwright, top and CMake reducers.
- Vendors the npm ls, curl -v, rollout status, systemd-analyze blame, all-zero table row and ping reducers, failed-build asset folding, snake_case query matching and more filler-only summary words.
- Vendors the key/value line segmentation and the progress, traceroute, openssl s_client, PowerShell table and error, msiexec log, netstat, ipconfig, numbered-list and nmap reducers.
- Vendors the private regex cache with its guard test, and the pg_settings, macOS unified log, docker compose ps, vmstat, apt upgradable and labelled progress reducers.

### Changed
- **Catalogue page and README.** `hermes_tameru_plugin/README.md` (the README the Hermes plugin catalogue renders) is
  rewritten for users: what the plugin does, a real before/after example, the `tameru_expand` tool and what to know
  before installing. A hero banner (`docs/assets/hero.png`, 2:1) heads the repository README.
- **`tameru_expand` description.** Opens with "Tameru Expand (展開, tenkai: unfold)" and says in plain words that it
  brings back the exact text of a shortened tool output. Arguments and behaviour are unchanged.
- **`plugin.yaml` description** reworded for people browsing plugins.

### Fixed
- Vendors the fix that kept ratio lines such as `20/40 degraded` from being dropped as progress bars.
- Vendors the fix that keeps docker `Step N/M` lines.
- Vendors the fixes for numeric query terms matching clock times and for output that could be longer than the input.
- Vendors the fixes for Prometheus metrics read as Markdown and Indonesian ordinals in prose briefs.

## [1.5.0] - 2026-10-13

Summary and measurements: [docs/REPORT-1.5.0.md](docs/REPORT-1.5.0.md). Release steps: [docs/RELEASING.md](docs/RELEASING.md).
Vendors Tameru 1.5.0 (`933aa33`). Verified against Hermes `a0a4992` (CI pin), `63d0b94` and `6e7b83a2f1` (main, 2026-10-13).

### Fixed
- **The proactive prune ran on no window under ~64K.** The plugin's trigger is `max(48,000, 0.75 x threshold)`, and a
  32K window's compaction threshold is 27,200 tokens: the trigger was above the window, so the prune never fired
  (`prune_commits` 0 in every 32K replay cell). Where the result is not below the threshold the trigger is now
  `small_window_prune_ratio` (0.60) x threshold (16,320 at 32K); a 64K window and up are unchanged. The regrowth rule
  applies there too, and the re-prune target gate (`reprune_target_ratio`) does not: the fixed part of a 32K prompt is
  ~0.3 of the threshold, so the gate blocked every re-prune. Replay on a realistic harness (simulated clock, context
  overflow path) against Hermes as shipped, 32K, seeds 0 and 1: turns that fail with a context overflow
  default/oncall/refactor/i18n 6/6/4-5/17 -> 0 (Hermes as shipped: the same counts), compactions 3/6/4/2 -> 1/2/1/2, gold
  facts 6/12/7-10/12 -> 11/14/14/14, cost per answered turn -5..-6%/-37%/-13..-17%/-19% against Hermes. The 48K cells
  gain gold (default 6 -> 12, oncall 12 -> 17-18, against Hermes' 5 and 6-10) at -9..-10% cost on default, -38% on oncall,
  +3..+4% on refactor and -4% on i18n.
  Smallrows (nothing prunable) is unchanged: +8.9% at 32K.

### Changed
- **A prune is followed by the next prune after a regrowth of `prune_regrowth_ratio` (0.20) of the threshold, not Hermes' full
  trigger-sized runway (0.7), and only if it leaves the prompt at or below `reprune_target_ratio` (0.30) of the threshold.**
  Hermes' runway outlasted the stretch to the compaction a prune is meant to replace, so a 128K-256K session regrew raw
  rows for the rest of its life while stock Hermes compacted and reset (replay vs Hermes as shipped: oncall 200K +23.7%
  cost, default 128K +4.0%; now -9.0% and -5.6%, with more gold facts and every error template). Window-scaled trigger
  only; small windows, a user's `compression.proactive_prune_tokens` and an explicit argument are untouched.
- **`default_proactive_prune_ratio` 0.70 -> 0.75.** With the later prune following on regrowth (above), the first prune can
  wait: on the 200K replay (Hermes as shipped never compacts; peak 0.731 of the threshold) the plugin no longer prunes at
  all and keeps 17/17 gold facts instead of 14/17 (that cell was -9.9% cost, now identical to Hermes as shipped), for
  1.5-2.8 points of cost on four 128K/200K cells that remain 4-19% below Hermes as shipped. Set 0.70 to restore the old trigger.
- **The plugin's proactive-prune trigger follows the window.** Unless you set `compression.proactive_prune_tokens`,
  it is `max(default_proactive_prune_tokens, default_proactive_prune_ratio x Hermes' compaction threshold)` (48,000
  and 0.75), re-derived when the model changes: 48K on 32K/64K windows, 112.5K on a 200K window. The fixed 48K trigger
  pruned large windows long before they filled (200K replay: 13/17 gold facts against 17/17 for Hermes as shipped).
- **New `errors` rung.** A row past the retained-extract budget, or in the pressure pass, keeps one exemplar line per
  error template under its header instead of dropping to a bare header (`retained_error_budget_chars` 8,000,
  `errors_row_chars` 1,600; `0` turns it off). On 128K-200K windows the plugin had kept 0-1 of 7 error templates;
  now 7/7 at every window measured. The header grammar gains the rung; older rows still parse.
- **Small windows keep less.** The retained-extract and retained-error budgets shrink in proportion below a 64K
  window's compaction threshold (`small_window_threshold_tokens`, 54,400): 3,000 and 4,000 chars at 32K. At 32K the
  fixed sizes were twice the share of the context, the post-compaction context came out bigger and the plugin
  compacted sooner (replay, i18n at 32K, four seeds: 20 compactions against Hermes' 8; now 8, with 56 gold facts
  against 48). From a 64K window up nothing changes.
- **The summarizer and Hermes' anchor index read a Tameru row as Hermes would.** A header-only row is cut to Hermes'
  own one-line summary and every other rung loses its `ref=` (`render.for_summary`, applied in
  `_serialize_records_for_summary` and `_augment_summary_lean`; the transcript is not touched). Each ref used to land
  in the summary's "commits:" anchor list (16 hex chars read as a commit hash, ~18 chars each, unlabelled, ahead of the
  real commit ids), and each header-only row was 2-4x Hermes' line in the summarizer prompt (replay, smallrows at
  32K: summary prompts 199,109 chars, now 166,006; Hermes 112,113).

### Added
- Replay: a `stock_defaults` engine (Hermes as shipped, proactive prune off) with a baseline and acceptance test,
  `run_session(context_length=...)`, and large-window tests (128K, 200K, 256K).

### Corrected
- Cost claims against "stock Hermes" (about 20-22% cheaper) were measured against Hermes with the proactive prune
  opted in at 48K. Against Hermes as shipped the replay is 5.7% cheaper in chars and 7.1% in o200k tokens, with
  13/17 gold facts against 6/17 and 7/7 error templates against 0/7 ([REPORT-1.4.1.md](docs/REPORT-1.4.1.md) §9).

### Fixed (engine, Tameru 1.5.0)
- Quadratic time on blank-line runs and on long single-word or many-term queries (over 20 s each; now milliseconds);
  a crash on a lone surrogate in the query; the receipt no longer copies the whole input (credentials on dropped
  lines included); `contains_secret` knows 70 of 80 common credential shapes (29 before), which the recovery store and
  the artifact trail rely on; weak (plain-word) queries keep diffs in whole hunks and keep grep definition lines.
- About 4.6x faster on the per-result call sequence (outputs byte-identical; the real-Hermes suite runs in ~80 s
  instead of ~150 s with more tests). Same-text memoization is bounded (2 KB to 1M chars).

### Fixed (engine.py, serving red-team)
- No model-catalogue lookup until Hermes has sized the window; a disabled engine keeps the built-in compressor's
  Codex threshold autoraise (the kill switch is now exactly stock); the extract memo is bounded by characters (4M) as
  well as entries; an unreadable `plugin.yaml` no longer raises in `get_status`. On hosts that size the window
  eagerly (no `_resolved_context_length`), the trigger is scaled straight away.

### Added (replay harness)
- **Realistic replay.** A simulated clock (20 s per request) so Hermes' 300 s no-op and anti-thrash backoffs lapse
  as they would in a live session, and a context-overflow path mirroring `agent/turn_overflow.py` (a request over the
  window is rejected unbilled and forces a compression, three attempts per turn, then the turn fails). New metrics:
  `overflow_errors`, `failed_turns`, `max_request_window_ratio`, cost per answered turn. The previous harness billed
  32K requests up to 2.1x the window, which made 32K look 17-28% cheaper than it is; 64K and larger windows are
  identical on both harnesses. `--old-harness` reproduces the old baselines byte for byte.
- 32K and 48K acceptance tests (`tests/eval/test_small_window_replay.py`), large-window tests, a kill-switch
  byte-parity test against stock, serving tests (isolation across 12 concurrent agents, fault injection, untrusted
  wrappers, redaction, session rotation).
- `hermes_tameru_plugin/README.md` for the Hermes catalogue page; `docs/RELEASING.md`.

### Contribution audit
- Resynchronise the vendored engine with the BOM-tolerant CLI/cache/recovery reads; upstream now passes 1,172 tests with 3 skipped.

- Catalogue-admission validation passes all 14 checks, including safe security scan, capability matching and no runtime core override.
- Revise Hermes PR #94102 towards a catalogue entry pinned to the verified standalone plugin. The in-tree vendored engine exceeded Hermes code-health limits; the plugin source stays in its own repository.

### Fixed (serving red-team, round 3)
- **Web, browser and MCP results keep Hermes' untrusted-data wrapper.** The `errors` rung (and any body the ladder
  keeps) of a `web_extract` / `web_search` / `browser_*` / `mcp_*` result sat outside the wrapper, where stock Hermes
  keeps no page text at all; `tameru_expand` handed such originals back unwrapped; the artifact trail copied their error
  lines into the summary. Now bodies are re-wrapped, expand answers are wrapped whole, and the ledger skips them.
- **The artifact trail is redacted** by Hermes' own compaction redactor like every other section it appends (URL
  credentials, API keys that the plugin's probable-credential filter does not know).
- **`tameru_expand` finds a ref after a compaction that rotated the session** (the originals stay in the parent
  session; the archive read now covers the compression lineage).
- **Building the engine no longer looks the placeholder model `pending` up in the model catalogue** (a network call of
  up to 15 s per agent start when the catalogue is unreachable, plus a warning); `register()` hands the compressor a
  stand-in window until Hermes' `update_model` sizes it.
- A `grep` that needs a child process answers with a clear error when `sys.executable` is empty; a NaN, infinite or
  out-of-range `compression.threshold` no longer reaches `update_model`; `plugin.yaml` uses Hermes' `label` field.

## [1.4.1] - 2026-10-12

Source/package update; GitHub tag and Release pending. This includes the live-session,
red-team and fix-all changes measured in [docs/REPORT-1.4.1.md](docs/REPORT-1.4.1.md).
The engine is now synchronised with upstream 1.4.1; the full source commit is recorded in
`hermes_tameru_plugin/tameru/__init__.py` as `VENDORED_FROM`.

### Release consistency audit
- Align package metadata, plugin manifest and vendored `ENGINE_VERSION` at 1.4.1.
- Replace stale candidate/local-only provenance claims with the current upstream source identity.
- Verified: 1,125 passed / 268 skipped in stub mode (Python 3.12), and 1,386 passed / 5 skipped against real Hermes `a0a4992` (Python 3.14). Replay/baseline acceptance checks passed without re-recording metrics.
- Bump the CI Hermes pin to `a0a4992`; refresh verbatim stub helpers and the third-party attribution revision to match. Strict parity assertions remain enabled.
- The import-safety test now measures module-import effects before constructing an engine; Hermes constructor home/config initialisation is not a plugin-import side effect.
- Install the plugin dev extra in the existing real-Hermes CI jobs so YAML, packaging and fuzz coverage runs; pin checkout/setup-python actions to full SHAs.
- Ruff, build and wheel-content/version checks passed. See [AUDIT-1.4.1.md](docs/AUDIT-1.4.1.md).

### Fix-all round (same branches, see [REPORT-1.4.1.md §8](docs/REPORT-1.4.1.md))
- **`tameru_expand` grep can no longer hang the agent** (R4, open since 1.4.0). A pattern with a repeat or an
  alternation now runs in a child Python process (`-I -S`, stdlib only) that is killed after
  `expand_grep_timeout` seconds (default 2, `TAMERU_HERMES_EXPAND_GREP_TIMEOUT`, 0.05-600) with
  "grep timed out ... simplify it". `.*.*.*x` on a 3,000-char line (>275 s before) now returns that error after
  2.00 s (1.00 s at a 1 s timeout). Repeat-free patterns stay in-process. Lines are capped at `expand_grep_line_chars` (default
  20,000) before matching (`lines_capped` in the result). The nested-repeat pre-check is unchanged. Cost on a
  5,000-line original (median of 20): repeat-free 3.0-3.8 to 3.4-3.7 ms, child path 3.2-11.4 to 21-26 ms per call. Uses `subprocess.run` with a
  timeout (TerminateProcess on Windows); only tested on Linux.
- **Briefs honour the pass-2 reservation** (R5). The room left for the newer rows of a pass is now taken from an
  estimate of each row's own brief (`max(brief_chars, brief_share * size)`, one growth step for a row with an error
  fingerprint, capped at its extract cap) instead of a flat `brief_chars`, and it limits the brief as well as the
  extract. Reservation probe (6 orders x 4 budgets): the newest row keeps a body in 24/24 cases (7/24 before), no
  brief under 400 chars (6 before); a tight budget is used less fully in some orders (e.g. 2,321 of 3,000).
  Replay product arm: gold 12/17 to 13/17.
- **Secrets screen** (R3, engine `91f00e0`): a whole-line env/shell (`DB_PASSWORD=correct_horse_battery_staple`) or
  YAML (`secret: correct_horse_battery_staple`) assignment is a secret again, whatever the value looks like, unless it
  is an expression or placeholder, ends in `,` `;` `)` (a keyword argument on its own line) or, in YAML, is an
  attribute chain. Hermes probe: 15 of 2,372 non-test `.py` files before and after. Still not flagged: the same values
  inside code (`password = settings_default_password`), which cannot be told apart from code.
- **Brief rung inlines short gaps** (R8, engine `b391ed9`): `brief_context` honours `InliningGapMarker`, and the brief
  rung uses it, so a dropped line shorter than Hermes' ~100-char marker stays verbatim, as in extracts.
- **Spill check tolerates small format changes** (R1): the untrusted-wrapper header may carry any attributes in any
  order, other case, CRLF or trailing blanks, a 0-4 line notice, extra blank lines, or be nested up to 3 deep. The
  notice must still end in a blank line.
- **Refs are 64 bits** (R7): `make_ref` returns 16 hex chars. A pre-change ref is the first 8 of them; headers,
  `tameru_expand`, the store and the session-archive lookup accept both (an 8-hex ref that prefixes two keys is a
  miss). Committed rows keep their bytes. Cost: 8 chars per rendered header.
- Tests (R8): the `[read_file]` case of the bare-tool-name test now fails without the filter; the inline-gap test
  asserts at the brief rung too; `pyyaml`, `setuptools` and `hypothesis` are in the `dev` extra, so the direct
  `config.yaml` and offline packaging tests run.
- Measured against the red-team head `d8fd2d6`: replay `tameru_1_4` 13/17 at 1,019,153 to 13/17 at 1,019,675
  cache-priced; product 12/17 at 990,003 to 13/17 at 989,114; per-result 14/14 answers, 22/22 templates both; engine
  corpus through the plugin 67.5% to 67.2% saved (the longer refs). Baselines re-recorded.

### Red-team round (see [REPORT-1.4.1.md §7](docs/REPORT-1.4.1.md))
- **A spilled web/browser/MCP result was no longer recognised as a spill** (regression in this candidate). Hermes wraps
  `web_extract`, `web_search`, `browser_*` and `mcp_*` results in `<untrusted_tool_result>` after the spill, so the
  "starts with the tag" test missed them: they took the brief rung (~1k of the external preview) instead of the 1.4.0
  `spilled to <path>` header. `is_persisted_block` now looks past that wrapper header.
- **`/compress terminal` lost its focus on `terminal` rows** (regression in this candidate): the query de-duplicates the
  focus and the call name into one part, and the bare-tool-name filter dropped it. A part equal to the focus stays.
- **The recovery store refused ordinary source files** (regression from engine `173a948`): the new unquoted
  `KEY=value` secrets pattern matched code such as `password = get_password_from_vault()` (141 of 2,372 non-test
  Hermes `.py` files, 9 before), and the store never keeps an original with a secret, so `tameru_expand` could not serve
  them from the store. Engine `a1e8a7f` excludes code expressions (15 of 2,372 files, all literal fixture keys).
- Added `tests/test_fuzz_redteam.py` (hypothesis; skipped without it) and `tests/test_redteam_141.py`.
- Left open in this round, fixed in the fix-all round above: polynomial-time `grep` regexes in `tameru_expand`
  (`.*.*x` on a long line), briefs not covered by the pass-2 reservation, very small briefs (~250-330 chars) at the end
  of a tight budget.

### Fixed
- **A result that quoted `<persisted-output>` was taken for a Hermes spill.** A live 29.5K `git log` that mentioned
  the tag was reduced to the spill one-liner. A result is a spill only when it starts with the tag, or with Hermes'
  untrusted-data wrapper header followed by the tag (`hermes_compat.is_persisted_block`; the wrapper case was added in
  the red-team round). Hermes may append subdirectory hints after the closing tag, so "ends with" would be wrong.
- **Both answers 1.4.0 lost are kept** (per-result QA set, `tests/eval/per_result.py`: 12/14 answers in 1.4.0,
  14/14 now, 22/22 error templates both):
  - a pytest failure with a long captured log now takes the extract (the engine collapses the captured section);
  - a saturated `rg -n Name` keeps the definition line (the engine no longer treats `-n` as the query's selector,
    and one host marker covers a run of fully omitted files instead of one ~100-char marker each).
- **Replay regression in the 1.4.1 work, before release.** With the larger pytest extract, one old row used the
  whole retained budget in pass 2 (Hermes visits oldest first) and the newer rows fell to headers: `tameru_1_4`
  gold 13/17 went to 10/17. An extract in pass 2 now leaves `brief_chars` per later row that could still be
  rendered. Gold is back to 13/17 (equal gates) and 12/17 (product), as in 1.4.0.
- `tests/eval/compare.py` always uses a throwaway `HERMES_HOME` (a replay writes Hermes state). Opt out with
  `TAMERU_EVAL_HERMES_HOME=<dir>` or `TAMERU_EVAL_KEEP_HERMES_HOME=1`.

### Changed
- The extract query no longer includes the bare tool name (`terminal`, `read_file`): every row of a tool shares it,
  so it only selected incidental lines. Engine corpus through the plugin: mean 65.9% to 67.5% saved, `git_log`
  69.1% to 87.6%, gold 15/15 before and after.
- Short gaps are inlined when Hermes' ~100-char marker would be longer than the text it replaces (engine
  `inline_short_gaps`). Engine corpus: `travis_yaml` 13.5% to 23.4%, `jp_musubi` 26.5% to 29.4%.
- Product-arm replay cost: 986,072 to 990,003 cache-priced (+0.4%), baseline re-recorded.

### Added
- `tests/eval/per_result.py`: one demotion per agent output (rung, saved %, answers, error templates) and the
  engine corpus through the plugin and through the engine alone.

### Notes
- `tameru_expand` is only offered when Hermes injects context-engine tools: no `-t`/`enabled_toolsets` restriction,
  or one that includes `context_engine`. `hermes chat -t terminal,file` hides it.
- Newer Hermes logs `capability_check ... capability=tools.override decision=deny evidence=not granted` at every
  plugin load. That is Hermes probing the tool-override policy; it is not about `tameru_expand` and needs no action.

## [1.4.0] - 2026-10-06

### Fixed (QA round 2, same release; see [docs/REPORT-1.4.0.md](docs/REPORT-1.4.0.md))
- **Oversized results lost the answer.** An extract over `max_extract_chars` got one fixed-budget retry. Log, grep
  and pytest output cannot shrink under it, so those rows fell to a fixed 1,200-char brief. Over 13 agent outputs,
  5 of 14 answers and 6 of 20 error templates were lost. Now:
  - fixed-budget retries iterate;
  - a forced cut must keep one of the engine's top query-evidence lines;
  - the brief grows in steps up to the cap until it holds every error template.

  After the fix: 12/14 answers, 20/20 error templates. New opt-in `brief_share`.
- `tameru_expand` refuses catastrophic-backtracking `grep` patterns (`(x|x)*y` hung the agent).
- Supersession no longer hides a result that answered a different question:
  - quoted spacing differs (`grep "a  b"` vs `grep "a b"`);
  - the same relative command before and after a `cd`;
  - `ls -R` followed by `ls`.
- Telemetry no longer counts renders for passes Hermes declined to commit.
- The status message honours Hermes' suppress flag and the kill switch.
- A note quoting `[tameru:` cannot hijack header parsing.
- Engine re-vendored at `11b9e5e`:
  - test-runner reduction keeps errors printed around a run;
  - log templates no longer merge messages that differ by a quoted name or path;
  - zero-count failure lines keep error protection;
  - JSON fold is byte-exact;
  - recursion markers are found inside JSON payloads.

### Fixed (QA round, same release)
- **Benchmark parity.** The task query included the tool's own command (`cat report.txt`); the engine reads a
  file name that is absent from the output as "the answer is not here" and keeps the whole result, so 11 of 14
  cases of the engine's QA corpus came back uncompressed and fell to the query-blind brief, which kept
  distractors in 5 and lost the answer in 2. Query parts that name something absent from the output are now
  dropped (`query.usable_query`), and the defaults match the engine's own: `max_risk` `high`, `min_savings` `0.10`.
  `tests/test_benchmark_parity.py` runs the corpus through the plugin: every gold string kept, no distractor.

Rebuilt on Hermes' own demotion seam, on the 1.4.0 Tameru engine. The "G" numbers refer to the gap matrix in
[docs/compaction-research.md](docs/compaction-research.md).

### Breaking changes

- **Requires Python >= 3.11** (was 3.10), matching Hermes.
- **The post-check is gone.** 1.3.0 ran its own prune, called Hermes' summarizer, and returned the pruned
  transcript if the summary lost "query facts" or bulky tool content. 1.4.0 hooks Hermes' per-result demotion
  instead and no longer second-guesses Hermes' compaction (G3).
- **`prune_tail` default is `tokens`.** The proactive prune protects the shorter of `protect_last_n` and the full
  compaction's tail token budget, and also runs Hermes' pass 4, instead of protecting 20 messages whatever they
  weigh. Set `prune_tail: count` for Hermes' behaviour.
- **`ledger` is on by default**: Hermes' compaction summary gains an exact artifact trail section, including an
  `Errors:` block.
- **New tool `tameru_expand` appears in the model's tool list** (`expand_tool: false` removes it).
- **Pruned rows look different**: Hermes' one-line summary followed by `[tameru:<rung> kept K/N lines ... ref=xxxxxxxx]`
  and an optional compact meta line, instead of bare `[…]` gaps. 1.3.0-era rows in existing sessions are
  recognized and never re-extracted.
- `proactive_prune_tokens` defaults to 48,000 and `proactive_prune_min_result_chars` to 2,000 unless the user's
  config sets them.
- Packaging: the invalid `kind: context-engine` manifest entry is gone; `plugin.yaml` carries only the name,
  description, version, licence and homepage.

### Added

- **Per-result ladder** inside Hermes' demotion step: supersession, query-aware extract, structural brief,
  header-only, then Hermes' own line. Hermes' gates, tail protection, `archive_and_compact` commit and pairing
  repair apply unchanged (G1, G14).
- **Structural supersession** (`supersession`): stale reads after a later write/patch, repeated reads of the same
  path and range, repeated identical calls and old state snapshots become header-only rows that say what
  superseded them.
- **`tameru_expand`** recovery tool and `ref=` on every rendered row; originals come from a per-agent store
  (`store_max_entries`, `store_max_chars`) and from the Hermes compaction archive (G8).
- **Artifact-trail ledger** in compaction summaries (files, commands with exit codes, error exemplars).
- **Retained-extract budget** (`retained_extract_budget_chars`, default 6,000): older rendered rows step down to a
  header with their ref kept, only inside a pass Hermes is already committing (G15).
- **Configuration**: `TameruSettings` with environment (`TAMERU_HERMES_<FIELD>`), `ctx.get_config` and
  `plugins.entries.tameru.settings` layers, and a kill switch (G13). The user's `compression.*` section is mirrored
  into the compressor (G11).
- **Telemetry** in `get_status()["tameru"]` and an optional JSONL log (`telemetry_log`).
- Lean-tail support: tail rows Hermes stubs keep a Tameru header with their ref.
- Seam probe at start-up with a stock-behaviour fallback and a stated reason when Hermes' internals differ.
- Test suite (stub Hermes and real Hermes), a seam contract test, a deterministic 30-turn replay harness
  (`tests/eval`) with saved baselines, and CI (`.github/workflows/ci.yml`).
- `docs/compaction-research.md`, `docs/DEVELOPMENT.md`, and the upstream commits as patches in
  `docs/upstream-patches/`.

### Fixed (user-visible behaviour)

- **G1** The plugin no longer prunes before Hermes' gates and returns a new list when Hermes would do nothing; the
  prompt-cache prefix is only broken in a pass Hermes commits.
- **G2** Rows already rendered are not re-compressed under a new query; committed bytes stay stable between
  commits, so loss no longer compounds (one "continue" turn used to drop most error lines from a result).
- **G3** No more wasted summarizer call whose result is then rejected after Hermes mutated its state, and no
  quadratic post-check (91 s on a large transcript).
- **G4** `compress(..., bypass_cooldown=...)` and other keyword arguments reach Hermes.
- **G5** The task query is built from the latest real user request: multimodal content, base64 and Hermes' own
  synthetic or summary rows no longer produce a repr or a filler query ("continue", "thanks", "ok").
- **G6** Error loss is now checked plugin-side: an extract must keep an exemplar of every ERROR/FAIL fingerprint
  of the original and stay within `max_risk`; otherwise the row falls to a brief.
- **G7** Gaps and cuts carry Hermes' own elision marker, and every rendered row has a header, so Hermes' guard
  against side-effecting calls that paste pruned text applies.
- **G9** Hermes' wrapper fields (`exit_code`, `error`, `total_lines`) survive on the row, and Hermes' own
  `"exit_code":` matching keeps working.
- **G10** One orphan tool-call id no longer disables pruning for the rest of the session.
- **G11** The user's `compression.*` settings are honoured by the plugin engine.
- **G12** pip installs work once enabled (`plugins.enabled`); sibling modules import safely under Hermes' directory
  loader; per-agent state, `clone_for_agent` and session reset are handled; session-store isolation is detected.
- **G14** Stale reads and repeated calls are demoted structurally.
- **G15** Retained extracts are budgeted and age down.
- **G16** Replay metrics after cache pricing, re-fetch rate and saved baselines exist; on the 30-turn replay the
  plugin costs 20.0% less than stock Hermes at equal gates (22.5% shipped), keeps 7/7 error fingerprints against
  stock's 0/7, and breaks no committed row. See `tests/eval/README.md`.

### Engine (Tameru 1.4.0, vendored)

- Critical-line regex flag bug fixed; quadratic hot spots removed (a 650 KB log: 22 s to under 1 s).
- Logs keep one exemplar per error fingerprint, in order; Drain3-style template masking with a `[last]` exemplar.
- Numbered file reads (`cat -n`, `N|`, `N:`), unified diffs, grep/rg output and pytest/jest/go/cargo summaries have
  adapters; code is no longer read as CSV/TSV/YAML. A query that matches nothing fails open.
- Lossless folding (CR redraws, ANSI codes, trailing whitespace, identical runs, round-trip-checked JSON minify)
  and a JSON brief.
- Filler queries no longer cause high-risk cuts.
- Vendored from upstream commit `11b9e5e` (see `VENDORED_FROM`). The three upstream commits are in
  `docs/upstream-patches/`.

## [1.3.0]

Initial release: standalone Hermes plugin wrapping Tameru 1.3.0's extractive tool-result prune around Hermes'
summarizer, with a post-check that returned the pruned transcript when the summary lost query facts.
