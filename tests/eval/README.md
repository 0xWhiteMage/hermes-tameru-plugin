# Session replay harness (`tests/eval`)

A deterministic, offline, 30-turn simulated Hermes session that measures a context engine. It exists to
answer one question with numbers: *does an engine cost less, compact less, and remember at least as much as
stock Hermes?* Phase 0 recorded the baselines (stock Hermes and Tameru 1.3.0); later phases compare against
them.

Everything is generated from a seed, no network is used, and the same (engine, seed) always produces
byte-identical metrics.

**Current measurement protocol: 2.** Historical tables later in this document
describe protocol 1 and are not new acceptance evidence. Protocol 2 prices
serialized summary inputs and a stable schema prefix, freezes sent requests,
marks unsuccessful closing probes unavailable, records retained identities,
and checks caller-input mutation plus the whole historical message prefix.
New golden captures belong in `baselines/protocol-2/`; the old captures remain
unchanged. Migration and new candidate comparisons are pending.

**Beside protocol 2: `protocol3.py`.** It leaves every protocol-2 baseline untouched and adds, as options that default to today's behaviour:
*effective cost* (every needed fact is kept, recoverable behind a priced `tameru_read_original` call, or lost and priced as a re-run of the tool, for
every arm alike), *structural seeds* (six different sessions per cell instead of one session with different filler), a cache lifetime with *idle
gaps* (profiles `interactive`, `mixed`, `slow`), a selectable tool-block size (`TAMERU_P3_TOOL_CHARS`, 39,993 measured on Hermes 0.23), two further
summarizers (extractive, and one written independently from the interface alone) and *grown* holdouts that really compact. The README's headline
tables come from it; reproduce them with the command in [docs/DEVELOPMENT.md](../../docs/DEVELOPMENT.md#cost-tables). `TAMERU_ORACLE_COLD=1` is a
measurement-only switch for the cache-cold pruning ceiling (see [docs/COST-TUNING-2026-11-10.md](../../docs/COST-TUNING-2026-11-10.md)); it is off in
every saved baseline. The baselines are recorded on the commit in `HERMES_PIN` (Hermes v1.1.2); timing keys change on every run and are not compared.
Everything here is deterministic offline code, so the cost and retention numbers do not depend on the machine it runs on. That invariant rests on one
non-obvious detail: Hermes embeds `display_hermes_home()` paths in archived tool results (` — full result: ~/…/cache/pruned/…`), and those strings are
measured request content. The harness therefore always gives replays a throwaway `HERMES_HOME` under the user home (`~/tameru-eval-home-…` on every OS);
a system-temp or inherited home displays differently per platform and silently shifts every char-count metric.

## Run it

Real Hermes is required (the harness drives the real `ContextCompressor` and its real seams):

```bash
export HERMES_REPO_ROOT=/path/to/hermes-agent
bash "$HERMES_REPO_ROOT/scripts/run_tests.sh" "$PWD/tests/eval" -- \
  -c "$PWD/pyproject.toml" --hermes-repo-root "$HERMES_REPO_ROOT" -q
HERMES_REPO_ROOT=/path/to/hermes-agent python tests/eval/compare.py          # side-by-side table
HERMES_REPO_ROOT=/path/to/hermes-agent python tests/eval/compare.py --json
```

Use the Python version Hermes needs at the commit recorded in `HERMES_PIN` (3.14 for the current pin).
When `HERMES_REPO_ROOT` points at another Hermes revision, exact replay-baseline tests are skipped rather than compared against the wrong host generation; seam-contract and host-integration tests outside `tests/eval` still run. Without `HERMES_REPO_ROOT` the Hermes-dependent tests are skipped; `test_harness_units.py` (fixtures,
scenario, metric machinery) still runs. The stub suite takes under a minute; the real-Hermes suite about 7 minutes (the gate report
records both).

Regenerate the saved baselines after an intended change (Hermes bump, scenario or metric change):

```bash
TAMERU_WRITE_BASELINES=1 bash "$HERMES_REPO_ROOT/scripts/run_tests.sh" \
  "$PWD/tests/eval/test_session_replay.py" -- -c "$PWD/pyproject.toml" \
  --hermes-repo-root "$HERMES_REPO_ROOT" -q
```

`baselines/stock.json` is compared **exactly** by `test_stock_matches_saved_baseline`. `baselines/tameru_1_3.json`
freezes the 1.3.0 plugin and is compared only while the vendored engine is still 1.3.x. The nightly job
against Hermes `main` is allowed to fail: a red `stock` comparison there means Hermes behaviour moved and the
baseline needs a conscious re-record.

## What is simulated

| File | Role |
|---|---|
| `../fixtures/hermes_payloads.py` | seeded generators for Hermes-shaped tool results |
| `scenario.py` | the scripted session: turns, tool calls, gold facts, final question |
| `replay.py` | the Hermes-loop mimic, the fake summarizer and all metrics |
| `engines.py` | engine factories (`stock`, `tameru_1_3`; `register()` adds more) |
| `compare.py` | prints a metrics table |
| `test_session_replay.py` | real-Hermes tests and baseline comparison |
| `test_harness_units.py` | Hermes-free unit tests of the harness |

**The session.** Checkout broke at 02:17; the user and agent trace it to a stock-reservation leak, patch it,
re-run tests, look at CI, logs, a CJK console dump, an oversized journal and a skill, then the user asks a
final question that can only be answered from facts planted in earlier tool output. 29 scripted turns + the
final question = 30 user turns, about 62 model requests. Tool results (about 380 KB of payload in total):

- `read_file` JSON with the `N|` gutter (service module read, **patched, re-read**; a test file read,
  patched, re-read; models, API and client modules), `search_files` path-grouped JSON;
- `terminal` JSON: a 43 KB application log with level-tagged ERROR/FATAL/CRITICAL lines (7 distinct error
  fingerprints, ~21 lines), pytest failure output and green runs, `git diff`, `git log --stat`, `rg -n`
  output, `cat -n` of a YAML config, a `gh api` list of 300 objects, a 24 KB CJK (Chinese/Japanese/Korean)
  log, and an oversized result replaced by Hermes' `<persisted-output>` spill block;
- a `skill_view` result;
- **identical repeated calls** (same `cat -n`, same `read_file` of the patched service) to exercise dedupe.

Shapes were checked against the pinned Hermes source (`tools/file_operations_common.py`,
`tools/terminal_tool.py`, `tools/tool_result_storage.py`); a test asserts the spill block equals Hermes'
own `_build_persisted_message` text.

**The loop** mimics `agent/turn_preflight.py`, before every model request. A turn with R tool rounds makes
R + 1 requests: the first is the turn-start preflight (`run_preflight_compression`: the compress gate only), the
other R follow tool results (`compress_after_tool_results`: the compress gate, else the proactive prune).
Hermes calls `prune_tool_results_only` in that second place and nowhere else, so the harness does too:

```
est = estimate_messages_tokens_rough(messages) + 3000      # 3000 = tool-schema overhead
if the engine awaits real usage after a compaction: nothing runs   # update_from_response clears it
elif engine.should_compress(est):
    messages = engine.compress(messages, current_tokens=est)
elif the request follows tool results:                      # last message is a tool row
    new, n = engine.prune_tool_results_only(messages, current_tokens=est)
    if n and new is not messages: messages = new           # Hermes' no-op contract
[select_context / request / update_from_response / on_turn_complete(usage) as Hermes does, when the engine overrides them]
```

The engine is configured like `agent_init` does: `update_model(model="test-model", context_length=64_000)`,
then `on_session_start`. That gives `threshold_tokens = 54,400`; stock's proactive prune fires from 48,000
estimated tokens. Exceptions from the engine are not swallowed (Hermes swallows prune errors; a harness
should not).

**The summary LLM.** `ContextCompressor._call_summary_llm` calls the module-level `call_llm` of
`agent.context_compressor` (`task="compression"`). The harness swaps that name for `FakeSummarizer` while a
session runs, so Hermes' own prompt building, redaction, anchor index, verbatim-user section and recovery
footer still run. The fake is lossy on purpose: each summary keeps the **first 200 characters of every turn**
(and the newest user ask as the task snapshot); on iterative updates the previous summary's entries are cut to
**120 characters**, and a summary never exceeds 9,000 characters. `test_fake_summarizer_patches_the_name_hermes_calls`
fails loudly if Hermes renames that seam (otherwise the fake would stop intercepting and calls would reach the
network).

## Metrics

All sizes are characters of the **wire form** of each message (`role`, `content`, `name`, `tool_calls`,
`tool_call_id`, serialized as sorted-key JSON; internal underscore keys and sidecars are dropped). They are
input-side only; output tokens are not priced. `metrics` and `series` in the result are deterministic; `timing`
is wall clock and is stored in the baselines for information only.

| Metric | Meaning |
|---|---|
| `requests` | model requests sent (one per tool round plus one final per user turn) |
| `input_chars_total` / `_max` / `_final` | sum / largest / last of the per-request input size |
| `cost_cache_priced` | main-channel simulated prefix-cache price, including the schema proxy |
| `cost_auxiliary_input` | serialized auxiliary messages, priced at an assumed uncached 1x |
| `total_simulated_input_cost` | main plus auxiliary input cost; not provider billing |
| `closing_probe` | whether the closing question was sent, its script slot and one-based sent-request number |
| `cost_uncached`, `cost_ratio_vs_uncached` | everything at 1.0x, and the ratio of the two |
| `cached_chars_total` | characters served from the simulated cache (sum of per-request common prefixes) |
| `compress_calls`, `compactions`, `compactions_shrinking` | calls to `engine.compress`; those that returned a different list (Hermes treats that as a compaction); and those whose list has fewer messages than the input. An engine that calls the summarizer and then returns its pruned input (1.3.0 does when it distrusts the summary) counts under `compactions` but not `compactions_shrinking` |
| `summary_llm_calls`, `summary_prompt_chars`, `summary_unparsed_prompts` | fake summarizer calls, the prompt volume Hermes sent to it, and prompts whose turn records the fake could not read (must be 0: it means Hermes changed its summary prompt format) |
| `prune_calls`, `prune_commits`, `prune_rows_demoted` | `prune_tool_results_only` calls; commits (new list, n > 0); tool rows demoted |
| `prefix_invalidated_chars`, `prefix_break_events` | previous request length minus common prefix, summed; and how many requests broke the prefix |
| `gold` | gold-fact retention overall and per Factory probe category (`recall`, `artifact`, `continuation`, `decision`) with the missing ids |
| `error_fingerprints` | how many of the large log's error fingerprints still have an exemplar line in the final request |
| `refetch` | `needed_facts`: facts the final question depends on; `missing_needed_facts` / `refetch_rate`: those absent from the final request; `refetch_opportunities`: distinct tool calls the agent would have to re-run to recover them |
| `pairing` | tool-call/result integrity violations over every request (unanswered call, orphan or duplicate result, a result that does not directly follow the assistant message that made the call, leading tool message) |
| `byte_stability` | whole-prefix rewrites outside declared replay commits and mutations of caller input even during a commit; both must be 0 |
| `timing.engine_seconds` | wall time inside `should_compress` / `compress` / `prune_tool_results_only` |

**Cache price.** Each request is compared with the previous one as serialized JSON, message by message; the
longest common prefix (in characters) is *cached* and costs **0.10x**; everything after it is a *cache write*
and costs **1.25x**. The first request, which shares nothing, pays 1.25x on everything. There is no TTL and no
breakpoint model; the point is to make prefix-breaking rewrites (every prune or compaction) visible in the
price. `cost_cache_priced` is accumulated in integer centi-characters, so it is exact.
Protocol 2 prepends a stable schema proxy: 12000 characters for the existing
assumed 3000-token baseline overhead, plus serialized engine-declared schemas.
Added schema tokens use an explicit four-character estimate. These are declared
schema shapes and assumptions, not measured provider request bytes. An unchanged
conversation still pays for extra recovery schemas; the no-rewrite checks now
require that any extra cost is exactly that schema term.

**Gold facts** are literal strings (17 in total: 6 recall, 4 artifact, 3 continuation, 4 decision) planted at a
known place: a user message, an assistant message, or deep inside a tool result. Retention is checked against
the text of the **final request** (message contents and tool-call arguments; tool JSON is searched both raw and
with its newline/quote escapes undone). 11 of them are `needed` by the final question. Where a fact lives
matters: facts in user messages survive Hermes' verbatim-user summary section; facts only in tool output survive
only if the engine keeps or can recover that output.

**Error fingerprints** follow the engine helper's contract (level-tagged ERROR/FATAL/CRITICAL/PANIC/FAIL lines;
lowercase, uuids, hex runs of 6+ and digit runs masked; capped at 160 characters) and are reimplemented in
`replay.py` so the harness does not depend on the engine under test. A test compares the two when the vendored
engine has `error_fingerprints`.

## Realism: the simulated clock and the context-overflow path

`run_session(..., realistic=True)` (the default; `compare.py --old-harness` / `realistic=False` is the old harness, kept
only for comparison) fixes two unfaithful spots of the first harness:

* **A virtual clock.** Hermes' compressor keeps wall-clock guards: the structural no-op backoff (300 s), the anti-thrash
  recovery window (300 s), the summary-failure cooldown ladder (60/300/900 s). A replay that ends in seconds never saw one
  lapse, so after a single no-op neither engine compacted again and a 32K session sent requests up to 2.1x the window.
  `time.monotonic` / `time.time` as Hermes' compression and prune-archive modules read them (every loaded module named
  `agent.context_compressor*`, `agent.conversation_compression*`, `agent.compression*` or `tools.tool_result_storage`;
  only their `time` name, restored after the run) follow a `VirtualClock` that advances `seconds_per_request` (default **20 s**) per scripted request slot,
  sent, rejected or skipped, so the clock is a function of the script position, never of the engine. 20 s is one agentic
  round trip (a 5-30 s model call plus its tool run); the human's think time between turns is not added. Pass
  `seconds_per_request=` / `compare.py --seconds-per-request N` to change it. Sensitivity (seed 0, plugin as shipped vs
  Hermes as shipped): 64K and larger windows do not move at 5, 20 or 60 s. At 32K the outcome depends on whether the 300 s
  backoff lapses inside the session: default 32K fails 12 / 6 / 4 turns (both engines) at 5 / 20 / 60 s, refactor 32K
  stock 18 / 5 / 3, oncall 32K stock 6 / 6 / 2. Read the 32K cells as "what a stuck backoff costs", not as a precise number.
  Archive persistence uses the virtual calendar for timestamped filenames because those names are transcript bytes, while
  retention sweeps keep real time (virtual timestamps are far ahead of real file mtimes). Each arm runs in its own
  isolated home (a unique subdirectory of the eval home), so a same-clock comparison cannot inherit `_1` filename suffixes
  from the other arm and the caller's pre-existing archives stay in place, byte for byte; the per-run homes are removed after
  the comparison unless the eval home is explicitly retained.
* **A context-overflow path.** A provider rejects a request larger than the window. When the estimate the pre-request
  gate already uses (`estimate_messages_tokens_rough` of what is sent, after `select_context`, plus the 3,000-token tool
  overhead) exceeds the window, the request is not billed, `overflow_errors` counts it and the harness mirrors
  `agent/turn_overflow.py`: `count_attempt` (the per-turn budget, `max_compression_attempts=3`, is shared with the
  pre-request and post-tool compressions), the same gate `compress_context` applies (summary cooldown ignored, structural
  backoff and the ineffective breaker still block), `engine.compress(bypass_cooldown=True)` with the kwargs its signature
  accepts, progress scored as fewer messages or 5 % fewer rough tokens, then the retry. Exhausted attempts, a compression
  that does not shrink, or a transient block (Hermes' soft defer, attempt refunded) FAIL the turn: `failed_turns` counts it
  once, the model is not called again for the rest of that turn, but the scripted assistant/tool rows are still appended
  (every engine ends with the same conversation content) and the next user turn tries again with a fresh budget. Failed
  requests are never billed, so compare `cost` together with `failed_turns`; where the failed turns differ the fair
  diagnostic is cost per completed scripted turn, `total_simulated_input_cost / (turns - failed_turns)`.
  It does not measure answer correctness or replace the complete-matrix acceptance
  statistic in `docs/GAUNTLET-1.7.0.md`. If the closing question fails, protocol 2
  records gold, error and refetch observations as unavailable. An earlier request
  cannot substitute for it.

New metrics: `overflow_errors`, `overflow_compactions`, `failed_turns` (+ `failed_turn_reasons`), `requests_over_window`
(sent above the window: always 0 in the realistic harness), `max_request_window_ratio` (largest request sent / window) and
`max_attempted_window_ratio` (including rejected ones). `test_small_window_replay.py` holds the 32K window (baselines in
`baselines/w32k/`). `baselines/tameru_1_3.json` is the frozen 1.3.0 plugin recorded with the OLD harness and is not
re-recordable (that engine is no longer vendored).

## Session shapes (`--scenario`)

The default session above is one script, so every default tuned on it rests on one shape. `run_session(factory,
scenario=NAME)`, `compare.py --scenario NAME [--seed N]` and `test_scenario_replay.py` select a named scenario
(`scenario_registry.py`; `default` is unchanged and keeps `baselines/<engine>.json`). Each other scenario has gold facts
in all four probe categories (user, assistant and tool sources), error lines whose fingerprints are followed, its own
baselines in `baselines/<scenario>/<engine>.json` (`stock_defaults`, `stock`, `tameru_1_4`, `tameru_1_4_product`,
compared exactly) and a Hermes-free shape test (`test_scenario_units.py`).

| Scenario | Turns | Shape |
|---|---|---|
| `oncall` | 40 | log heavy: `kubectl` / `journalctl` / `docker logs`, one worker log tailed six times while it grows, Prometheus / orders-API / events JSON dumps; Hermes as shipped compacts 4 times on the 64K window |
| `refactor` | 35 | seven 9-18 KB files read -> patched -> re-read, `rg` / `search_files` and `pytest` re-run as a rename advances (all outputs from one virtual repo, so re-reads show the edits); supersession heavy |
| `smallrows` | 40 | 190 results of 0.8-3 KB (manifests, pins, health JSON, short logs, `git log`, TODO greps), 5-7 parallel calls per round; Hermes' 8,000-char prune floor never fires |
| `i18n` | 32 | CJK / Arabic / Russian logs, ticket JSON, message catalogs (`ensure_ascii=False`), a catalog patched and re-read, user text in Japanese |

Files: `scenario_kit.py` (script builder), `scenarios_extra.py` (`oncall`), `scenarios_refactor.py`,
`scenarios_rows.py` (`smallrows`, `i18n`), `payloads_extra.py` / `payloads_rows.py` (seeded generators, independent of
`PYTHONHASHSEED`), `scenario_baselines.py` (paths, `TAMERU_WRITE_BASELINES=1`). Record the new baselines with
`TAMERU_WRITE_BASELINES=1 ... pytest tests/eval/test_scenario_replay.py` (that file alone: the default session's
baselines are not re-recorded as a side effect).

Acceptance per scenario: the plugin as shipped against Hermes as shipped (`tameru_1_4_product` vs `stock_defaults`: cost
<=, gold >= in every category, error templates >=, no pairing violations, no rewrite between commits) and the equal-gates
plugin against `stock`. A check the plugin loses is a strict `xfail` in `KNOWN_LOSSES` (with the measured numbers),
never a loosened assertion; the day it is won again the test fails and the entry must go.

## Baselines (Hermes pin `1298c8e`, seed 0)

| | stock Hermes | Tameru 1.3.0 |
|---|---|---|
| requests | 62 | 62 |
| input chars (total) | 6,361,016 | 7,306,918 |
| cost, cache-priced (char-eq) | 1,273,007 | 2,215,464 |
| cost / uncached | 0.200 | 0.303 |
| compress calls / changed list / shrank | 1 / 1 / 1 | 6 / 4 / 0 |
| summary LLM calls | 1 | 6 |
| prune commits (rows demoted) | 2 (8) | 13 (20) |
| prefix invalidated (chars) | 469,751 | 1,080,761 |
| gold retained | 10/17 (recall 0/6, artifact 3/4, continuation 3/3, decision 4/4) | 12/17 (recall 2/6, artifact 3/4, continuation 3/3, decision 4/4) |
| error fingerprints retained | 0/7 | 5/7 |
| re-fetch opportunities | 3 calls (4 of 11 needed facts) | 3 calls (4 of 11) |
| pairing violations | 0 | 0 |
| engine seconds | ~0.1 | ~10 |

Reading them: 1.3.0 keeps more facts, but its prune commits a rewrite about every second tool round (13 against
stock's 2), so it breaks the prompt-cache prefix again and again and pays about **1.7x** stock's cache-priced
cost. Its compaction path is worse than stock's: from request 53 on the transcript stays over the threshold and
`compress()` fires on 6 of the last 10 requests. Each call spends a summarizer call and then returns the *pruned
input* because `query_facts_lost` distrusts the summary (G3): the list changes (4 times) but never shrinks.
Stock compacts once, from 198 KB to 42 KB. The session also costs 1.3.0 about 10 s of engine time (stock about
0.1 s).

## Phase 5: the plugin against stock (seed 0, Hermes pin `1298c8e`)

`tameru_1_4` runs the plugin with the same Hermes prune gates as `stock` (48K tokens, 8000-char minimum result);
`tameru_1_4_product` is the plugin as shipped (its own default of a 2000-char minimum result). Both are saved
baselines (`baselines/tameru_1_4*.json`, compared exactly) and both are held to the acceptance below by
`test_acceptance_*` in `test_session_replay.py`. Numbers after tuning, and what they were before it (the
vendored 1.4.0-dev engine, plugin defaults of Phase 2):

| | stock | 1.4 before tuning | 1.4 tuned (equal gates) | 1.4 tuned (product) |
|---|---|---|---|---|
| cost, cache-priced (char-eq) | 1,273,007 | 1,458,023 (+14.5%) | 1,015,225 (-20.3%) | 983,687 (-22.7%) |
| input chars, total | 6,361,016 | 7,183,940 | 5,457,084 | 5,257,665 |
| input chars, final request | 84,080 | 191,730 | 122,789 | 122,042 |
| compress calls / shrank | 1 / 1 | 1 / 1 | 1 / 1 | 1 / 1 |
| prune commits (rows) | 2 (8) | 2 (6) | 1 (7) | 1 (9) |
| prefix invalidated (chars) | 469,751 | 451,426 | 285,486 | 276,150 |
| gold retained (recall/artifact/continuation/decision) | 10/17 (0/3/3/4) | 13/17 (2/4/3/4) | 13/17 (2/4/3/4) | 12/17 (1/4/3/4) |
| error fingerprints retained | 0/7 | 0/7 | 7/7 | 7/7 |
| re-fetch (facts missing / calls to redo) | 4 / 3 | 2 / 2 | 2 / 2 | 2 / 2 |
| rows rewritten between commits | 0 | 0 | 0 | 0 |
| pairing violations | 0 | 0 | 0 | 0 |
| rungs used (before the 1.4.0 engine re-sync; not re-measured) | | brief 11, extract 2, header 1, superseded 1 | brief 5, header 10, superseded 2 | brief 4, extract 1, header 11, superseded 1 |

The ratio to stock does not depend on seed 0: over seeds 0-5 the equal-gates plugin costs -20.2% .. -23.1% (mean
-21.2%) and the shipped plugin -22.7% .. -25.5% (mean -23.8%) against stock, with gold 13 against 10 and
7/7 against 0/7 fingerprints on every seed (`test_the_cost_advantage_is_not_an_artifact_of_seed_zero` checks
two of them on every run).

**Acceptance (release blocks if any fails), all met:** cost after cache pricing <= stock; shrinking
compactions <= stock; gold retention >= stock in every probe category; error-fingerprint retention >= stock;
re-fetch rate and calls <= stock; committed rows byte-stable between commits (metric `byte_stability`: no tool row
changes bytes in a request that committed nothing); tool-call pairs intact.

### Why it was 14.5% dearer, and why its final context was twice stock's

Measured with a per-row trace of the ladder (rung, extract verdict, size) and of Hermes' gates, on the code before
tuning.

1. **Extracts were rare; most rows landed on the brief rung.** The scenario has 26 tool results over 800
   characters. Asked for an extract (`compress_context`, default mode, the turn's user text as query) the engine
   fails open on 11 of them (it cannot keep 30% off source files, diffs, `rg -n` output), rates 8 `risk="high"`
   (any cut past about 80% gets that, which is what a 40 KB log needs), 6 `medium` and 1 `low`. Of the `medium`
   ones the 43 KB log came back at 31.9 KB (over the 6000-char cap) and a pytest run came back as 18 characters
   (`rootdir: /srv/shop`, `content_type` `yaml`, no gap marker, risk `medium`, both failures gone: the plugin's
   fingerprint check rejects it). The rows fall to `brief_context` (head, tail and every error exemplar in about
   1.2 KB): 11 briefs, 2 extracts. That is the design working, not failing.
2. **A brief costs 14x Hermes' one-liner for the rest of the session.** At the first commit (request 25) ours
   wrote two briefs (1.1 and 1.2 KB) where stock wrote two 80-char lines: 2.4 KB more, 5.4 K char-eq over the next
   eleven requests, and it grows with every brief a later commit adds.
3. **The compaction summarized 22 messages instead of 62.** Hermes cuts the tail on the pruned copy by walking
   tokens back from the end, with a 1.5x soft ceiling (12,800 tokens here); a copy that fits under the ceiling
   is re-cut with the raw 10,000-token budget. Stock's pruned copy was 10,283 tokens, so it was re-cut and kept
   7 messages (74 -> 12 messages, 42.7 KB). Ours, with ten briefs in it, was 12,823 tokens, 23 over the ceiling:
   the first walk was taken and kept 48 messages (74 -> 52, 56.1 KB; its summary was also 1 KB bigger, the 85
   characters of Tameru tag in every header it quotes).
4. **That decided the second prune.** With 52 messages left the context crossed the 48K-token trigger at request 51
   (n=82). Hermes' prune protects the newest 20 messages whatever they weigh, and the two biggest results (a 49 KB
   log and a 36 KB CI listing) were inside them, so the commit cut two small rows: 187 KB -> 169 KB, a 142 KB
   rewrite (178 K char-eq on that request against stock's 29 K) for 4.5K tokens, and the rearm gate then moved 48K
   tokens up, so nothing could prune the two big rows again (final request 191.7 KB). Stock, starting from 12
   messages, reached the trigger 5 requests later at n=52 when the same two rows were 27 and 23 messages from
   the end, cut four rows (185.6 KB -> 71.9 KB) and ended at 84 KB. So the final context was 2.3x stock's because
   of where each engine's one prune commit fell relative to a 20-message tail, and that was decided by the 23
   tokens of finding 3.
5. **Error fingerprints 0/7 for both was expected, not a metric artifact.** The metric reads the final request.
   Stock keeps one-liners; 1.3.0 kept extracts. Ours kept the log as a 1.1 KB brief with all seven exemplars until
   the compaction cut it to a header, and nothing carried the lines into the summary.

### What was tuned (all plugin-owned, none scenario-specific)

- **Errors outlive their rows** (`ledger.py`, `ledger` now on by default): the Artifact Trail summary section
  gained an `Errors:` block (own 1,400-char budget, newest win): the first exemplar line of every distinct
  error fingerprint of the summarized tool results, plus the rows anywhere in the transcript that hold no text of
  their original any more (header-only or superseded: `scope.gone` for the rows cut in this pass, the header
  rung for earlier ones, originals from the store). Lines are indented two spaces, not bulleted, so they stay
  exact lines whose fingerprint equals the original's. This is the entire fingerprint result (0/7 -> 7/7) and costs
  about 1 KB once in the summary.
- **`retained_extract_budget_chars` 60,000 -> 6,000.** The old value never bound. At 6,000 the newest rows keep
  their brief or extract (about five), older ones step down to a header (ref kept) in the next pass Hermes
  commits anyway. A sweep of 3,000 / 4,500 / 6,000 / 8,000 / 12,000 chose the knee: 3,000 lost fingerprints on one
  seed, 8,000 and up cost about 1% more and kept no more facts.
- **`prune_tail = "tokens"` (new setting, default).** Hermes' proactive prune protects the newest `protect_last_n`
  messages (20) however large they are; the plugin now protects the shorter of that and the full compaction's own
  tail (`tail_token_budget`, never fewer than Hermes' 8-message floor), and runs Hermes' pass 4 in the prune
  too, so a commit that is already breaking the cache also removes the 50 KB result read 15 messages ago (as a brief
  or extract with a ref, not a one-liner). This removes the dependence on where the commit falls relative to a
  20-message tail (finding 4) and carries most of the cost win: the first prune commit cuts 189 KB to 31 KB where
  stock's cuts it to 116 KB, the context never reaches the 48K trigger again, and the one full compaction comes at
  request 45 instead of 36. `prune_tail = "count"` is Hermes' behaviour. Pass 4 of a prune leaves instruction rows (skills, todo, memory) alone: only a full compaction
  overrides that guard.
- **Hermes `<persisted-output>` rows keep their spill path** (header note `spilled to <path>`): Hermes' one-liner
  for such a row drops the only pointer to the rest of its output, so a row cut by a compaction that came later than
  before lost it (fact A3 in the replay). The same header is used by the lean-tail seam.
- Not changed, with the reason: `brief_chars` (500 .. 1200 moved cost by under 1% and gold not at all, so the more
  informative 1200 stays), `max_extract_chars` (3000 against 6000: under 0.5%), `max_risk` (accepting "high" when
  the fingerprint check passes added extracts of 1-2 rows and cost +0.4%: the engine's `high` is not informative
  enough to trust, see the upstream requests), `ledger` (kept on: 240-1,000 chars per summary).
- Tried and dropped: header-only for every old row in a full compaction. It cost about the same (-21.5%) but kept
  11/17 gold where the budgeted version keeps 13/17; the budget does the same job gradually.

### Not met / open

Nothing in the acceptance list fails. Not an acceptance criterion, but worth saying: the final request is still
larger than stock's (123 KB against 84 KB, 1.46x; it was 2.3x). The two big late rows (49 KB and 36 KB) arrive after
the plugin's last cache-breaking rewrite and its context (about 35K estimated tokens) never reaches the 48K prune
trigger again, so they stay verbatim to the end. Stock reaches 84 KB only because it paid a 72K char-eq rewrite at
request 56. The plugin's total input (5.48 M chars) and cost are lower.

## Adding an engine (Phase 2 and later)

```python
# engines.py, or a conftest
register("tameru_1_4", lambda: hermes_tameru_plugin.ExtractiveContextEngine(quiet_mode=True))
```

Then add the name to `BASELINE_ENGINES`, record `baselines/<name>.json` with `TAMERU_WRITE_BASELINES=1`,
and compare with `compare.py`. The acceptance numbers (cost after cache pricing, `compactions_shrinking`, re-fetch
no worse than `stock`; gold and error retention no worse than `stock` in every category; pairing violations 0; no
rewrite between commits) come from this harness. When the vendored engine is re-synced the `tameru_1_4*` baselines are
stale on purpose (they pin the engine's output): re-record them and read the diff.

## Caveats

- The summarizer is a fake. Absolute retention numbers say how much each *engine* preserves around a lossy
  summary, not how a real model would summarize.
- Token pressure uses Hermes' rough character-based estimator plus a fixed overhead, not provider usage.
- The default scenario is one story at one seed (see the session shapes above for the others). Seeds change the random content (log lines, ids, source filler) but
  not the script; pass `seed=` to `run_session` to check that a result is not an artifact of seed 0.

## Matrices, intervals and the gate's numbers (1.10)

- `matrix.py` runs a replay matrix (`protocol3.measure` rows: effective cost, kept / recoverable / lost facts, requests, prune commits, cache breaks,
  prompt size, first compaction) and writes byte-reproducible rows. Run it through pytest so the isolated `HERMES_HOME` applies:
  `TAMERU_MATRIX_OUT=out.json python -m pytest tests/eval/test_matrix_run.py -k write_the_matrix` (real Hermes). `python tests/eval/matrix.py show out.json`
  prints the comparison with intervals and needs no Hermes.
- `stats.py` holds the statistics: paired relative differences, a bootstrap and a cluster bootstrap over shapes (read the cluster interval; the
  naive one treats every cell-seed as independent), and an A/A check that must give exactly zero.
- `shadow_select.py` evaluates adaptive/fixed posture candidates as shadow branches of the same end-to-end replay and writes a per-cell
  recommendation report. It never mutates the live policy: a candidate wins only when it is at least 1% cheaper on `effective_real` without
  losing held facts, error exemplars or completion reliability. `python tests/eval/shadow_select.py run --rows rows.json --report shadow.json`
  runs the candidate matrix (real Hermes); `select` reuses existing matrix rows and `show` prints the report. `apply_automatically` is always
  false in this stage.
- `results/headline-matrix.json` is the 11-shape matrix behind the README's cost table (`test_headline_rows.py` regenerates the table from it and
  fails on drift). `results/dev-matrix.json` is the six-shape development matrix with four arms.
- Holdouts: five original ones plus the four `blind_*` shapes, written by a separate agent that never saw the product or any result
  (`scenarios_blind.py`, registered only through `register_blind()`). `bursty` is a development shape. Looks are recorded in `holdout_looks.json`.
- `gate.py` stores a reduced matrix with intervals, its scorecard and the `directives` instruction probe in the gate report
  (`test_gate_metrics.py`), so a report holds numbers as well as pass marks.
- What the replay still does not measure: model latency and think time, real answers, real bills, the real idle mix. Cost is in characters;
  a global characters-per-token factor cancels in relative cost, so it is not varied (only a content-dependent ratio would matter).
