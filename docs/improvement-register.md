# Improvement register

R-0001 | activity-malformed-rows | Activity tracking ignores malformed non-dict transcript rows instead of crashing [PR #60]
R-0002 | query-messages-type | build_query raises TypeError for a non-list transcript [PR #61]
R-0003 | gauge-type | gauge_bar raises TypeError for a non-dict gauge instead of crashing on .get [PR #64]
R-0004 | pin-drop-type | PinState.drop/pin_change reject non-integer unpin numbers with TypeError [PR #66]
R-0005 | bodyless-non-dict-row | _bodyless_originals skips non-dict transcript rows instead of dropping the summary ledger [PR #67]
R-0006 | usable-query-type | usable_query raises TypeError for non-str text or non-list-of-str parts instead of crashing on .casefold [PR #69]
R-0007 | compat-delegate-guards | collect_protected_skill_names/drop_stale_api_content raise TypeError for malformed rows instead of crashing inside Hermes [PR #70]
