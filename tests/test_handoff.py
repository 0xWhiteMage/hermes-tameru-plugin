"""Read-only session handoff export."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from engine_support import pytest_failure_with_passes
from test_info_commands import _cmd, _live

from hermes_tameru_plugin.activity import SURFACE_REFUSAL, SessionRegistry
import hermes_tameru_plugin.handoff as handoff_module
from hermes_tameru_plugin.handoff import HandoffOptions, choose_tail, export_handoff, is_compaction_summary, pairing_open_ends, render_handoff

SCHEMA = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, title TEXT, model TEXT, started_at REAL, ended_at REAL, end_reason TEXT,
    message_count INTEGER, input_tokens INTEGER, output_tokens INTEGER, cwd TEXT
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, tool_call_id TEXT,
    tool_calls TEXT, tool_name TEXT, timestamp REAL, _compressed_summary INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0
);
"""


def make_db(path: Path, session_id: str = "old-session") -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, "Checkout rescue API_KEY=sk-testabcdef1234567890", "test-model", 100.0, None, None, 5, 600_000, 20_000, "/repo/checkout"),
    )
    long_user = "Fix the checkout regression without losing the stock reservation behavior.\n" + "detail\n" * 500
    secret = "API_KEY=sk-testabcdef1234567890\nAuthorization: Basic dXNlcjpwYXNzd29yZA=="
    rows = [
        (session_id, "user", long_user + secret, None, None, None, 101.0, 0, 1, 0),
        (session_id, "assistant", "thinking " + "x" * 4_000, None, json.dumps([{
            "id": "call-1", "type": "function",
            "function": {"name": "terminal", "arguments": json.dumps({"command": "pytest -q"})},
        }]), None, 102.0, 0, 1, 0),
        (session_id, "tool", pytest_failure_with_passes(), "call-1", None, "terminal", 103.0, 0, 1, 0),
        (session_id, "user", "[CONTEXT COMPACTION — REFERENCE ONLY] earlier state\ngoal: finish checkout patch", None, None, None, 104.0, 1, 1, 0),
        (session_id, "assistant", "I will inspect the current diff before editing.", None, None, None, 105.0, 0, 1, 0),
    ]
    conn.executemany(
        "INSERT INTO messages (session_id, role, content, tool_call_id, tool_calls, tool_name, timestamp,"
        " _compressed_summary, active, compacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return path


def test_export_writes_a_layered_read_only_handoff(tmp_path):
    db = make_db(tmp_path / "state.db")
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    result = export_handoff(db, "old-session", tmp_path / "exports", now=1_700_000_000)

    assert result.handoff_path.is_file() and result.digest_path.is_file() and result.manifest_path.is_file()
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    handoff = result.handoff_path.read_text(encoding="utf-8")
    digest = result.digest_path.read_text(encoding="utf-8")
    manifest = json.loads(result.manifest_path.read_text(encoding="utf-8"))

    assert "Fix the checkout regression" in handoff
    assert "| detail\n" * 100 in digest          # user messages are not truncated
    assert "thinking " + "x" * 3_000 not in digest
    assert "[truncated" in digest              # assistant/tool rows are bounded
    assert "API_KEY=***" in handoff and "Authorization: ***" in handoff
    assert "sk-testabcdef1234567890" not in handoff + digest and "dXNlcjpwYXNzd29yZA==" not in handoff + digest
    assert "## Compaction Summaries" in handoff and "reference-only" in handoff
    assert "## Artifact Trail" in handoff and "pytest -q" in handoff
    assert "no tool result" not in handoff
    assert manifest["counts"] == {"rows": 5, "users": 1, "summaries": 1, "tail_rows": 5}
    assert manifest["open_ends"] == {"unanswered_tool_calls": [], "orphan_tool_results": []}
    assert manifest["session"]["title"] == "Checkout rescue API_KEY=***"
    assert "sk-testabcdef1234567890" not in result.manifest_path.read_text(encoding="utf-8")


def test_export_never_overwrites_an_existing_export(tmp_path):
    db = make_db(tmp_path / "state.db")
    export_handoff(db, "old-session", tmp_path / "exports", now=1_700_000_000)
    with pytest.raises(FileExistsError):
        export_handoff(db, "old-session", tmp_path / "exports", now=1_700_000_000)


def test_deeply_nested_message_json_does_not_stop_the_export(tmp_path):
    db = make_db(tmp_path / "state.db")
    deep = "[" * 100_000 + "]" * 100_000
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET tool_calls = ? WHERE id = 2", (deep,))
    conn.execute("UPDATE messages SET content = ? WHERE id = 3", ("\x00json:" + deep,))
    conn.commit()
    conn.close()

    result = export_handoff(db, "old-session", tmp_path / "exports", now=1_700_000_000)
    assert result.handoff_path.is_file() and result.digest_path.is_file()


def test_deep_json_that_parses_but_cannot_be_encoded_is_opaque(tmp_path, monkeypatch):
    db = make_db(tmp_path / "state.db")
    nested = []
    cursor = nested
    for _ in range(1_000):
        inner = []
        cursor.append(inner)
        cursor = inner
    real_loads = json.loads
    real_dumps = json.dumps

    def loads(value, *args, **kwargs):
        if isinstance(value, str) and value.startswith("["):
            return nested
        return real_loads(value, *args, **kwargs)

    def dumps(value, *args, **kwargs):
        if value is nested:
            raise RecursionError("encoding depth exceeded")
        return real_dumps(value, *args, **kwargs)

    monkeypatch.setattr(handoff_module, "json", SimpleNamespace(loads=loads, dumps=dumps))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET tool_calls = ? WHERE id = 2", ("[]",))
    conn.execute("UPDATE messages SET content = ? WHERE id = 3", ("\x00json:[]",))
    conn.commit()
    conn.close()

    result = export_handoff(db, "old-session", tmp_path / "exports", now=1_700_000_000)
    assert result.handoff_path.is_file() and result.digest_path.is_file()


def test_missing_session_is_a_clean_error(tmp_path):
    db = make_db(tmp_path / "state.db")
    with pytest.raises(KeyError, match="session not found"):
        export_handoff(db, "other", tmp_path / "exports")


def test_tail_selection_preserves_the_final_mandate_and_tool_call_boundary():
    rows = [{"i": i, "role": "assistant", "content": "filler"} for i in range(60)]
    rows[35] = {"i": 35, "role": "user", "content": "final mandate"}
    tail, start = choose_tail(rows, HandoffOptions(tail_rows=20, tail_chars=100_000))
    assert tail[0] is rows[35] and start == 35

    bounded = [{"i": 0, "role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
               {"i": 1, "role": "tool", "content": "result", "tool_call_id": "c1"}]
    bounded += [{"i": i, "role": "assistant", "content": "x"} for i in range(2, 12)]
    tail, start = choose_tail(bounded, HandoffOptions(tail_rows=11, tail_chars=100_000))
    assert start == 0 and tail[0]["role"] == "assistant"

    oversized = [{"i": 0, "role": "user", "content": "old mandate"}]
    oversized += [{"i": i, "role": "assistant", "content": "x" * 100} for i in range(1, 40)]
    tail, start = choose_tail(oversized, HandoffOptions(tail_rows=35, tail_chars=1_000))
    assert sum(min(len(row["content"]), 1_500) + 80 for row in tail) <= 1_000 and start > 5


def test_a_user_mentioning_a_summary_is_not_mislabeled_as_one():
    assert not is_compaction_summary({"role": "user", "content": "Please compare this Conversation Summary with the diff"})
    assert is_compaction_summary({"role": "user", "content": "[CONTEXT COMPACTION — REFERENCE ONLY] handoff"})
    assert is_compaction_summary({"role": "user", "content": "", "compressed_summary": True})
    merged = "keep this user text\n[END OF PRIOR CONTEXT — COMPACTION SUMMARY BELOW]\n[CONTEXT COMPACTION — REFERENCE ONLY] host handoff"
    assert is_compaction_summary({"role": "user", "content": merged})


def test_rewound_user_rows_are_not_current_mandates_but_compacted_history_is():
    rows = [
        {"i": 0, "id": 1, "role": "user", "content": "withdrawn request", "active": False, "compacted": False},
        {"i": 1, "id": 2, "role": "user", "content": "archived mandate", "active": False, "compacted": True},
        {"i": 2, "id": 3, "role": "assistant", "content": "done", "active": True, "compacted": False},
    ]
    text = render_handoff({"id": "s"}, rows, rows, 0, HandoffOptions(), "digest.txt")
    mandates = text.split("## User Mandate History", 1)[1].split("## Compaction Summaries", 1)[0]
    assert "archived mandate" in mandates and "withdrawn request" not in mandates
    assert "rewound or withdrawn" in text


def test_tail_budget_counts_rendered_excerpts_not_raw_tool_results():
    rows = [{"i": i, "role": "tool", "content": "x" * 10_000} for i in range(3)]
    rows.append({"i": 3, "role": "user", "content": "finish the migration"})
    tail, start = choose_tail(rows, HandoffOptions(tail_rows=10, tail_chars=6_500, tail_excerpt_chars=1_500))
    assert start == 0 and len(tail) == 4


def test_pairing_reports_interrupted_tool_work():
    rows = [
        {"role": "assistant", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
        {"role": "tool", "tool_call_id": "c1"},
        {"role": "tool", "tool_call_id": "orphan"},
    ]
    assert pairing_open_ends(rows) == (["c2"], ["orphan"])


def test_malformed_command_in_a_fresh_chat_returns_a_command_error():
    out = SessionRegistry().command("handoff 'unterminated", session_id="new", platform="desktop", source=None)
    assert "Use /tameru handoff" in out or "No live Tameru context" in out


def test_authorization_redaction_preserves_the_rest_of_a_curl_command(tmp_path):
    db = make_db(tmp_path / "state.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET content=? WHERE id=1", ("run curl -H 'Authorization: Basic abc123XYZ' https://api.example.test/v1",))
    conn.commit()
    conn.close()
    result = export_handoff(db, "old-session", tmp_path / "auth-export")
    text = result.handoff_path.read_text()
    assert "Authorization: ***' https://api.example.test/v1" in text and "abc123XYZ" not in text


def test_digest_proofs_are_redacted_and_the_next_instruction_survives():
    from hermes_tameru_plugin.handoff import _redact

    digest = "curl -H 'Authorization: Digest username=\"u\", response=\"deadbeef\", nonce=\"n\"' https://api.example.test"
    redacted = _redact(digest)
    assert "deadbeef" not in redacted and "https://api.example.test" in redacted
    plain = _redact("Authorization: token123\nNever delete the backups")
    assert "token123" not in plain and "Never delete the backups" in plain
    custom = _redact("Authorization: Custom opaquecredential123\nNever delete the backups")
    assert "opaquecredential123" not in custom and "Never delete the backups" in custom
    inline = _redact('`Authorization: Digest username="u", response="deadbeef"` then Never delete the backups')
    assert "deadbeef" not in inline and "then Never delete the backups" in inline
    serialized = _redact('{"headers":{"Authorization":"Digest username=\\"u\\", response=\\"deadbeef\\""},"method":"GET"}')
    assert "deadbeef" not in serialized and '"method":"GET"' in serialized
    bare_digest = _redact('Authorization: Digest username="u", response="deadbeef", nonce="n"\nNever delete')
    assert "deadbeef" not in bare_digest and "Never delete" in bare_digest
    inline_bearer = _redact("use Authorization: Bearer abc123XYZ then call the endpoint")
    assert "abc123XYZ" not in inline_bearer and "then call the endpoint" in inline_bearer
    null_json = _redact('{"headers":{"Authorization":null,"method":"GET"}}')
    assert null_json == '{"headers":{"Authorization":null,"method":"GET"}}'
    prose = _redact("For reauthorization: ask first")
    assert prose == "For reauthorization: ask first"
    alias = _redact("HTTP_AUTHORIZATION=Bearer abcdef123456\nNever delete")
    assert "abcdef123456" not in alias and "Never delete" in alias
    proxy = _redact("curl -H 'Proxy-Authorization: Basic abc123XYZ' https://api.example.test")
    assert proxy == "curl -H 'Proxy-Authorization: ***' https://api.example.test"
    nested = _redact('Authorization: "Bearer abc Authorization: token123"')
    assert "token123" not in nested and "abc" not in nested
    many_words = " ".join(["reauthorization"] * 11) + ": ask first"
    assert _redact(many_words) == many_words
    digest_with_prose = _redact('Authorization: Digest username="u", response="deadbeef" then Never delete')
    assert "deadbeef" not in digest_with_prose and "then Never delete" in digest_with_prose
    aws = _redact("Authorization: AWS4-HMAC-SHA256 Credential=abc, Signature=deadbeef then use endpoint")
    assert "deadbeef" not in aws and "then use endpoint" in aws
    padded_digest = _redact('Authorization: Digest username="u", response = "deadbeef" then Never delete')
    assert "deadbeef" not in padded_digest and "then Never delete" in padded_digest
    setting = _redact("require_authorization: true\nkeep this setting")
    assert setting == "require_authorization: true\nkeep this setting"
    boolean_prefixed = _redact("Authorization: off]abc123XYZ\nNever delete")
    assert "abc123XYZ" not in boolean_prefixed and "Never delete" in boolean_prefixed
    padded_commas = _redact('Authorization: Digest username = "u" , response = "deadbeef" then Never delete')
    assert "deadbeef" not in padded_commas and "then Never delete" in padded_commas
    compact_curl = _redact('curl -H"Proxy-Authorization: Bearer abc123XYZ" https://api.example.test')
    assert compact_curl == 'curl -H"Proxy-Authorization: ***" https://api.example.test'
    inline_yaml = _redact("{require_authorization: true, timeout: 30}")
    assert inline_yaml == "{require_authorization: true, timeout: 30}"
    split_header = _redact('curl -H"Authorization:""Basic abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in split_header and "https://api.example.test" in split_header
    split_proxy = _redact('curl -H"Proxy-Authorization:""Basic abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in split_proxy and "https://api.example.test" in split_proxy
    split_scheme = _redact('curl -H"Authorization: Basic"" abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in split_scheme and "https://api.example.test" in split_scheme
    markdown_command = _redact("`curl -H 'Authorization: Bearer abc123XYZ'` then Never delete")
    assert "abc123XYZ" not in markdown_command and "then Never delete" in markdown_command
    markdown_header = _redact("`Authorization: Bearer abc123XYZ`then Never delete")
    assert "abc123XYZ" not in markdown_header and "then Never delete" in markdown_header
    leading_split = _redact('curl -H"Authorization:"" Basic abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in leading_split and "https://api.example.test" in leading_split
    opaque_split = _redact('curl -H"Authorization:""+abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in opaque_split and "https://api.example.test" in opaque_split
    slash_split = _redact('curl -H"Authorization:""/abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in slash_split and "https://api.example.test" in slash_split
    empty_header = _redact('Authorization: "". Never delete the backups "quoted" instructions')
    assert empty_header == 'Authorization: "". Never delete the backups "quoted" instructions'
    empty_assignment = _redact('Authorization="" /usr/bin/curl "arg" Never delete')
    assert empty_assignment == 'Authorization="" /usr/bin/curl "arg" Never delete'
    unquoted_fragment = _redact('Authorization=""abc123XYZ /usr/bin/curl')
    assert "abc123XYZ" not in unquoted_fragment and "/usr/bin/curl" in unquoted_fragment

    quoted_space_fragment = _redact('curl -H"Authorization:"Basic" abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in quoted_space_fragment and "https://api.example.test" in quoted_space_fragment
    late_quote_fragment = _redact('curl -H"Authorization: "Basic" abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in late_quote_fragment and "https://api.example.test" in late_quote_fragment
    completed_fragment = _redact('curl -H"Authorization: "Bearer abc123XYZ" https://api.example.test')
    assert "abc123XYZ" not in completed_fragment and "https://api.example.test" in completed_fragment
    yaml_neighbor = _redact('- "Authorization: Bearer abc123XYZ", "X-Test: keep"')
    assert "abc123XYZ" not in yaml_neighbor and '"X-Test: keep"' in yaml_neighbor
    markdown_boundary = _redact("`curl -H 'Authorization: Bearer abc123XYZ'` then Never delete")
    assert markdown_boundary == "`curl -H 'Authorization: ***'` then Never delete"
    split_digest = _redact('curl -H\'Authorization: Digest username="u"\',response="deadbeef" https://x')
    assert "deadbeef" not in split_digest and "https://x" in split_digest
    split_digest_quoted = _redact('curl -H\'Authorization: Digest username="u"\',"response=deadbeef" https://x')
    assert "deadbeef" not in split_digest_quoted and "https://x" in split_digest_quoted


def test_quoted_credential_passphrases_are_redacted():
    from hermes_tameru_plugin.handoff import _redact

    cases = (
        'password = "correct horse battery"',
        'passphrase = "correct horse battery"',
        "db_password: 'correct horse battery'",
        '{"password": "correct horse battery"}',
        r'{\"password\":\"correct horse battery\",\"next\":\"keep\"}',
    )
    for raw in cases:
        redacted = _redact(raw)
        assert "correct horse battery" not in redacted
        assert "***" in redacted
    assert r'\"next\":\"keep\"' in _redact(cases[-1])
    assert _redact('note = "correct horse battery"') == 'note = "correct horse battery"'
    # Hermes at the pin leaves a short quoted assignment to the plugin's own length gate; current Hermes
    # masks every quoted value after a credential key before the plugin layer runs. Both host generations
    # are supported, so pin the host shape and require the export to follow it exactly.
    from hermes_tameru_plugin.hermes_compat import _hermes, redact_compaction_text
    short = 'password = "short"'
    host_short = redact_compaction_text(short)
    derived_generation = callable(_hermes("agent.context_compressor", "redact_derived_text"))
    if derived_generation:
        assert host_short == 'password = "***"', f"derived-redaction host generation returned {host_short!r}"
        assert _redact(short) == host_short
    else:
        assert host_short == short, f"pin-era host generation returned {host_short!r}"
        assert _redact(short) == short
    unterminated = _redact('password = "correct horse battery')
    assert "correct horse battery" not in unterminated and unterminated == 'password = "***"'
    assert _redact("passphrase = correcthorsebattery") == "passphrase = ***"
    continued = _redact('password = "correct horse\\\nbattery"\nnext visible')
    assert continued == 'password = "***"\nnext visible'
    multiline = _redact('password = "correct horse\nbattery"\nnext visible')
    assert multiline == 'password = "***"\nnext visible'
    triple = _redact('password = """correct horse battery"""\nnext visible')
    assert triple == 'password = """***"""\nnext visible'
    serialized_escaped = _redact(r'{\"password\":\"correct \\\"horse\\\" battery\",\"next\":\"keep\"}')
    assert 'horse' not in serialized_escaped and r'\"next\":\"keep\"' in serialized_escaped
    whitespace_value = _redact('{"password": " correct horse battery","next":"keep"}')
    assert 'correct horse battery' not in whitespace_value and '"next":"keep"' in whitespace_value
    inner = json.dumps({'password': 'correct horse battery\\', 'next': 'keep'}, separators=(',', ':'))
    serialized_backslash = _redact(json.dumps(inner))
    assert 'correct horse battery' not in serialized_backslash and r'\"next\":\"keep\"' in serialized_backslash
    inner = json.dumps({'password': 'correct "horse" battery}', 'next': 'keep'}, separators=(',', ':'))
    serialized_inner_quote = _redact(json.dumps(inner))
    assert 'horse' not in serialized_inner_quote and r'\"next\":\"keep\"' in serialized_inner_quote
    inner = json.dumps({'password': 'correct horse battery', 'next': 'keep'}, indent=2)
    serialized_pretty = _redact(json.dumps(inner) + '\nunrelated instruction')
    assert 'correct horse battery' not in serialized_pretty
    assert r'\"next\": \"keep\"' in serialized_pretty and 'unrelated instruction' in serialized_pretty
    split_cases = (
        'password""="correct horse battery"',
        'pass"word"="correct horse battery"',
        '"pass"word="correct horse battery"',
        'echo "arg" pass"word"="correct horse battery"',
    )
    for raw in split_cases:
        assert 'correct horse battery' not in _redact(raw)
    assert 'correct horse battery' not in _redact("I don't know password = 'correct horse battery'")
    assert 'correct horse battery' not in _redact('api_tokens = "correct horse battery"')
    assert _redact('api_tokens = correcthorsebattery') == 'api_tokens = ***'
    shell_text = 'printf "password:"; ./restore-backups'
    assert _redact(shell_text) == shell_text
    usage_json = '{"token_count": 123456, "prompt_tokens": 123, "max_tokens": 456, "text":"keep"}'
    assert _redact(usage_json) == usage_json
    usage_yaml = 'cache_read_tokens: 123456\noutput_tokens: 789012'
    assert _redact(usage_yaml) == usage_yaml
    assert _redact('prompt_tokens = correcthorsebattery') == 'prompt_tokens = ***'
    assert _redact('token_limit: 128000') == 'token_limit: 128000'
    assert _redact('token_limits: 128000') == 'token_limits: 128000'
    assert _redact('{"prompt_tokens": 1.2e+06}') == '{"prompt_tokens": 1.2e+06}'
    assert _redact('token_count: 128_000') == 'token_count: 128_000'
    collision_text = 'ordinary TameruUsage0 TameruShield0 text\ntoken_count=123456'
    assert _redact(collision_text) == collision_text
    collision_secret = 'ordinary TameruUsage0 text\npassword="correct horse battery"'
    assert 'correct horse battery' not in _redact(collision_secret)
    assert 'ordinary TameruUsage0 text' in _redact(collision_secret)

    huge = "TameruUsage" + "9" * 5000
    literal = f"token_count=123456\n{huge}"
    literal_out = _redact(literal)
    assert "token_count=123456" in literal_out and huge in literal_out

    padded_literal = "TameruUsage0011 TameruUsage9\n" + "\n".join("token_count=1" for _ in range(10))
    padded_out = _redact(padded_literal)
    assert "TameruUsage0011" in padded_out and padded_out.count("token_count=1") == 10

    long_collision = "_" * 65_000 + "TameruUsage0\ntoken_count=123456"
    assert _redact(long_collision) == long_collision

    compact_serialized = r'{\"token_count\":123456,\"password\":\"correcthorse\"}'
    assert 'correcthorse' not in _redact(compact_serialized) and r'\"token_count\":123456' in _redact(compact_serialized)
    long_compact = ','.join('token_count=123456' for _ in range(200)) + ',password=correcthorse'
    redacted_long = _redact(long_compact)
    assert redacted_long.count('token_count=123456') == 200
    assert 'correcthorse' not in redacted_long and 'password=***' in redacted_long
    assert _redact('aws_secret_usage = correcthorsebattery') == 'aws_secret_usage = ***'
    assert 'correct horse battery' not in _redact('aws_secret_usage = "correct horse battery"')
    assert 'correct horse battery' not in _redact('api_token_count = "correct horse battery"')
    numeric_json = _redact('{"password": 123456, "text":"keep"}')
    # The placeholder shape follows the generation: where the host redactor masks the numeric value
    # first it emits a quoted "***" (current main); on the pin the plugin's own assignment masker
    # leaves a bare ***. Either way the secret is gone and the sibling key survives verbatim.
    host_masks_numeric = "123456" not in redact_compaction_text('{"password": 123456, "text":"keep"}')
    assert numeric_json == ('{"password": "***", "text":"keep"}' if host_masks_numeric
                            else '{"password": ***, "text":"keep"}')
    shell_labels = (
        'printf "pass"word": "; ./restore',
        'printf pass"word"": "\n./restore "backup"',
        'printf pa"ss"word": "; ./restore',
        '  printf "  password:"; ./restore',
        'printf " password:"; ./restore',
        'printf \' password:\'; ./restore',
        'echo \\"done\\"\nprintf "password:"; ./restore',
    )
    for raw in shell_labels:
        assert _redact(raw) == raw
    oversized = _redact('password = "' + ('correct horse battery\n' * 700) + 'tail')
    assert 'correct horse battery' not in oversized and 'tail' not in oversized


def test_exported_handoff_redacts_quoted_credential_passphrases(tmp_path):
    db = make_db(tmp_path / "state.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET content=? WHERE id=1", ('use password = "correct horse battery" exactly once',))
    conn.commit()
    conn.close()
    result = export_handoff(db, "old-session", tmp_path / "quoted-secret-export")
    exported = result.handoff_path.read_text() + result.digest_path.read_text()
    assert "correct horse battery" not in exported
    assert 'password = "***"' in exported


def test_exported_handoff_preserves_numeric_usage_metadata_and_redacts_lookalike_credentials(tmp_path):
    db = make_db(tmp_path / "state.db")
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE messages SET content=? WHERE id=1",
        ('ordinary TameruUsage0 marker-like text {"token_count": 123456, "prompt_tokens": 123, "max_tokens": 456, "text":"keep"} '
         'aws_secret_usage = "correct horse battery"',),
    )
    conn.commit()
    conn.close()
    result = export_handoff(db, "old-session", tmp_path / "metadata-export")
    for exported in (result.handoff_path.read_text(), result.digest_path.read_text()):
        assert 'ordinary TameruUsage0 marker-like text' in exported
        assert '"token_count": 123456' in exported and '"prompt_tokens": 123' in exported and '"max_tokens": 456' in exported
        assert '"text":"keep"' in exported
        assert "correct horse battery" not in exported
        assert 'aws_secret_usage = "***"' in exported


def test_exported_handoff_redacts_curl_inline_user_passwords(tmp_path):
    db = make_db(tmp_path / "state.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET content=? WHERE id=1", ("curl -u user:secretpass123 https://api.example.test",))
    conn.commit()
    conn.close()
    result = export_handoff(db, "old-session", tmp_path / "curl-auth-export")
    text = result.handoff_path.read_text()
    assert "user:***" in text and "secretpass123" not in text


def test_curl_inline_user_passwords_are_redacted_without_touching_other_units():
    from hermes_tameru_plugin.handoff import _redact

    cases = (
        "curl -u user:secretpass123 https://x",
        "curl --user user:secretpass123 https://x",
        "curl --user=user:secretpass123 https://x",
        "curl -uuser:secretpass123 https://x",
        "curl -u 'user:secretpass123' https://x",
    )
    for command in cases:
        redacted = _redact(command)
        assert "secretpass123" not in redacted
        assert "https://x" in redacted

    spaced = _redact('curl -u user:"secret pass123" https://x')
    assert "secret pass123" not in spaced and spaced == 'curl -u user:"***" https://x'
    assert _redact("journalctl -u shop-worker@* --since today") == "journalctl -u shop-worker@* --since today"
    assert _redact("curl -u user https://x") == "curl -u user https://x"


def test_handoff_command_exports_paths_without_putting_the_ledger_in_chat(hermes_home):
    db = make_db(hermes_home / "state.db")
    engine = _live()
    engine._session_db = SimpleNamespace(db_path=db)
    out = _cmd(engine, f"handoff old-session --out {hermes_home / 'exports'}")
    assert "Tameru handoff exported" in out and "handoff.md" in out and "digest.txt" in out
    assert "Fix the checkout regression" not in out and "thinking" not in out

    payload = json.loads(_cmd(engine, f"--json handoff old-session --out {hermes_home / 'json-exports'}"))
    assert payload["ok"] and payload["rows"] == 5 and Path(payload["handoff_path"]).is_file()


def test_handoff_with_explicit_database_does_not_require_a_live_chat(hermes_home):
    db = make_db(hermes_home / "state.db")
    out = SessionRegistry().command(
        f"handoff old-session --db {db} --out {hermes_home / 'restart-exports'}",
        session_id="new-session", platform="desktop", source=None,
    )
    assert "Tameru handoff exported" in out


def test_handoff_command_is_local_only_and_validates_usage(tmp_path):
    engine = _live()
    assert _cmd(engine, "handoff old-session", platform="telegram") == SURFACE_REFUSAL
    assert "Use /tameru handoff" in _cmd(engine, "handoff --wat")
    assert "positive integer" in _cmd(engine, "handoff old-session --tail-rows no")


def test_help_lists_the_handoff_verb():
    assert "/tameru handoff" in _cmd(_live(), "help")


def test_cli_exports_without_python_api(tmp_path, capsys):
    from hermes_tameru_plugin.handoff import main

    db = make_db(tmp_path / "state.db")
    assert main([str(db), "old-session", "--out", str(tmp_path / "cli")]) == 0
    out = capsys.readouterr().out
    assert "handoff:" in out and "digest:" in out and "rows: 5" in out


def test_curl_grouped_flags_are_redacted():
    from hermes_tameru_plugin.handoff import _redact
    out = _redact("curl -su user:pass12345 https://x")
    assert "pass12345" not in out and "user:***" in out


def test_curl_path_invocation_is_redacted():
    from hermes_tameru_plugin.handoff import _redact
    out = _redact("/usr/bin/curl -u user:pass12345 https://x")
    assert "pass12345" not in out


def test_curl_unquoted_comma_password_is_redacted_whole():
    from hermes_tameru_plugin.handoff import _redact
    out = _redact("curl -u user:pa,ss12345 https://x")
    assert "ss12345" not in out and "pa,ss12345" not in out


def test_json_array_neighbour_survives_authorization_redaction():
    from hermes_tameru_plugin.handoff import _redact
    out = _redact('data: ["Authorization: Bearer abcdef123456", "unrelated-value"]')
    assert "abcdef123456" not in out and '"unrelated-value"]' in out


def test_trailing_backslash_curl_command_does_not_crash_redaction():
    from hermes_tameru_plugin.handoff import _redact
    out = _redact("curl -u user:pass12345\\")
    assert "pass12345" not in out


def test_empty_username_curl_credential_is_redacted():
    from hermes_tameru_plugin.handoff import _redact
    out = _redact("curl -u :pass12345 https://x")
    assert "pass12345" not in out and ":***" in out


def test_handoff_artifact_trail_redacts_error_line_credentials():
    from hermes_tameru_plugin.handoff import HandoffOptions, render_handoff

    output = (
        "starting deploy...\n"
        + "checking step...\n" * 10
        + "ERROR: failed auth header Authorization: Digest username=admin, response=deadbeef0123456789abcdef\n"
        + 'ERROR: failed login password: "my secret passphrase" rejected\n'
    )
    rows = [
        {"i": 0, "id": 1, "role": "user", "content": "run deploy", "timestamp": 1700000000, "active": True},
        {"i": 1, "id": 2, "role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "function": {"name": "terminal", "arguments": '{"command": "./deploy.sh"}'}}],
         "timestamp": 1700000001, "active": True},
        {"i": 2, "id": 3, "role": "tool", "tool_call_id": "c1", "tool_name": "terminal",
         "content": json.dumps({"output": output, "exit_code": 1}),
         "timestamp": 1700000002, "active": True},
    ]
    handoff = render_handoff({"id": "s1"}, rows, rows, 0, HandoffOptions(), "digest.txt")
    trail = handoff.split("## Artifact Trail")[1].split("## Recent Tail")[0]
    assert "deadbeef0123456789abcdef" not in trail
    assert "my secret passphrase" not in trail
    assert "Authorization: ***" in trail
    assert 'password: "***"' in trail

