"""``payload``: Hermes' tool-result envelopes, the metadata line and the content hints.

The envelope tests run everywhere. The summarizer round trips (``real_hermes``) run Hermes' own
``_summarize_tool_result`` / ``_json_dict`` / ``_result_failure_suffix`` on rendered rows: the
metadata line is only worth emitting if those readers still get the exit code, the match count and
the failure of the original out of it.
"""
from __future__ import annotations

import dataclasses
import importlib
import json

import pytest
from fixtures import hermes_payloads as hp

from hermes_tameru_plugin.payload import (
    META_KEYS,
    HermesPayload,
    content_hint,
    meta_line,
    parse_payload,
)
from hermes_tameru_plugin.render import RenderStats, build_header, make_ref, render
from hermes_tameru_plugin.tameru.compress_context import compress_context

PYTEST_LOG = "\n".join(
    [f"tests/test_mod_{i}.py::test_case_{i} PASSED" for i in range(30)]
    + ["tests/test_pay.py::test_total FAILED", "E   AssertionError: assert 1 == 2", "1 failed, 30 passed in 1.2s"]
)
NUMBERED = "1|import os\n2|import sys\n3|\n4|def main():\n5|    return 1"


# ---- parse_payload -----------------------------------------------------------------------------
def test_terminal_result_is_unwrapped():
    pl = parse_payload(hp.terminal_result(PYTEST_LOG, exit_code=1))
    assert pl == HermesPayload(inner=PYTEST_LOG, field="output", meta={"exit_code": 1, "error": None}, wrapped=True)


def test_read_file_result_is_unwrapped():
    text = "\n".join(f"line {i} of the file with some words" for i in range(40))
    pl = parse_payload(hp.read_file_result(text))
    assert pl.wrapped and pl.field == "content" and pl.inner.startswith("1|line 0 of")
    assert pl.meta["total_lines"] == 40 and pl.meta["truncated"] is False


def test_dense_search_matches_text_is_the_compressible_payload():
    raw = hp.search_files_result([(f"src/m{i}.py", i, f"def handler_{i}(): pass") for i in range(100)])
    pl = parse_payload(raw)
    assert pl.field == "matches_text" and pl.wrapped
    assert pl.inner.startswith("src/m0.py\n  0: def handler_0(): pass")
    assert pl.meta["total_count"] == 100 and "matches_text" not in pl.meta
    compressed = compress_context(pl.inner, ["handler_42"])
    assert len(compressed.compressed_text) < len(pl.inner) // 2
    assert "src/m42.py  (1 match)" in compressed.compressed_text
    assert "handler_42" in compressed.compressed_text


def test_a_short_dense_search_result_stays_whole():
    raw = hp.search_files_result([(f"src/m{i}.py", i, f"def handler_{i}(): pass") for i in range(5)])
    pl = parse_payload(raw)
    assert (pl.inner, pl.field, pl.wrapped) == (raw, None, False)
    assert pl.meta == {"total_count": 5}


def test_patch_result_keeps_success():
    raw = hp.patch_result("--- a/x\n+++ b/x\n" + "+line\n" * 80, ["x.py"])
    pl = parse_payload(raw)
    assert pl.inner == raw and not pl.wrapped
    assert pl.meta == {"success": True}


def test_a_short_wrapped_result_still_yields_its_meta_keys():
    raw = json.dumps({"output": "short", "exit_code": 3, "error": "boom", "huge": "x" * 500})
    pl = parse_payload(raw)
    assert (pl.inner, pl.wrapped) == (raw, False)
    assert pl.meta == {"exit_code": 3, "error": "boom"}


@pytest.mark.parametrize("content", [
    "plain text " * 100, "", "{not json", "[1, 2, 3]", '"a string"', "42", "null", "{" * 5000,
])
def test_anything_else_is_one_unwrapped_payload(content):
    assert parse_payload(content) == HermesPayload(content, None, {}, False)


def test_oversized_json_integer_is_one_unwrapped_payload():
    content = '{"exit_code":' + "1" * 5000 + "}"
    assert parse_payload(content) == HermesPayload(content, None, {}, False)


def test_non_string_content_does_not_raise():
    assert parse_payload(None).wrapped is False


def test_payload_is_frozen():
    pl = parse_payload("text")
    with pytest.raises(dataclasses.FrozenInstanceError):
        pl.inner = "other"


# ---- meta_line ---------------------------------------------------------------------------------
def test_meta_keys_are_the_contract():
    assert META_KEYS == (
        "exit_code", "error", "success", "status", "total_lines", "total_count", "truncated", "path",
    )


def test_meta_line_is_compact_json_in_meta_keys_order():
    meta = {"path": "src/app.py", "total_lines": 220, "error": None, "exit_code": 1}
    line = meta_line(meta)
    assert line == '{"exit_code":1,"error":null,"total_lines":220,"path":"src/app.py"}'
    assert list(json.loads(line)) == ["exit_code", "error", "total_lines", "path"]


def test_meta_line_scalar_types():
    meta = {"success": False, "status": "blocked", "truncated": True, "total_count": 0, "error": "naïve 日本"}
    assert json.loads(meta_line(meta)) == {
        "error": "naïve 日本", "success": False, "status": "blocked", "total_count": 0, "truncated": True,
    }
    assert "naïve 日本" in meta_line(meta), "no ascii escaping"


def test_meta_line_ignores_other_keys_and_non_scalars():
    assert meta_line({"file_size": 10, "is_binary": False, "output": "x"}) == ""
    assert meta_line({"error": {"nested": 1}, "exit_code": 2, "path": ["a"]}) == '{"exit_code":2}'
    assert meta_line({}) == ""


def test_meta_line_cuts_long_strings():
    line = meta_line({"error": "e" * 400, "path": "/" + "p" * 400})
    parsed = json.loads(line)
    assert parsed["error"] == "e" * 119 + "…" and parsed["path"] == "/" + "p" * 118 + "…"
    assert all(len(v) == 120 for v in parsed.values())


def test_meta_line_stays_valid_and_within_max_chars():
    meta = {
        "exit_code": 137, "error": "e" * 2000, "success": False, "status": "s" * 2000,
        "total_lines": 12345, "total_count": 678, "truncated": True, "path": "/" + "p" * 2000,
    }
    line = meta_line(meta)
    assert len(line) <= 300 and "\n" not in line
    parsed = json.loads(line)
    assert parsed["exit_code"] == 137 and parsed["success"] is False and parsed["total_lines"] == 12345
    assert list(parsed) == list(META_KEYS), "long strings shrink before any key is dropped"


def test_meta_line_drops_trailing_keys_when_even_short_strings_do_not_fit():
    meta = {"exit_code": 1, "error": "boom", "total_lines": 220, "path": "src/app.py"}
    assert meta_line(meta, max_chars=34) == '{"exit_code":1,"error":"boom"}'
    assert meta_line(meta, max_chars=15) == '{"exit_code":1}'
    assert meta_line(meta, max_chars=14) == ""
    assert meta_line(meta, max_chars=0) == ""


def test_meta_line_does_not_mutate_its_input():
    meta = {"exit_code": 1, "path": "p" * 500}
    before = dict(meta)
    meta_line(meta, max_chars=20)
    assert meta == before


# ---- content_hint ------------------------------------------------------------------------------
def terminal(command: str, inner: str = "output") -> tuple:
    return "terminal", {"command": command}, inner


@pytest.mark.parametrize("call, expected", [
    # the table of the contract
    (("read_file", {"path": "a.py"}, NUMBERED), "numbered_code"),
    (("search_files", {"pattern": "x", "path": "."}, "{}"), "grep"),
    (("web_extract", {"urls": ["https://example.com"]}, "page text"), "text"),
    (terminal("git diff"), "diff"),
    (terminal("git show HEAD~1"), "diff"),
    (terminal("diff -u a.txt b.txt"), "diff"),
    (terminal("rg handler src"), "grep"),
    (terminal("grep -n handler src/app.py"), "grep"),
    (terminal("grep -r handler ."), "grep"),
    (terminal("pytest -x tests/"), "test"),
    (terminal("jest --ci"), "test"),
    (terminal("vitest run"), "test"),
    (terminal("go test ./..."), "test"),
    (terminal("cargo test --all"), "test"),
    (terminal("npm test"), "test"),
    (terminal("npm install test"), None),
    (terminal("pnpm add test"), None),
    (terminal("npm --prefix test install"), None),
    (terminal("npm run test"), "test"),
    (terminal("git diff --check && npm --silent test"), "test"),
    (terminal("npm run-script test"), "test"),
    (terminal("docker logs web"), "log"),
    (terminal("kubectl logs pod-1"), "log"),
    (terminal("journalctl -u nginx"), "log"),
    (terminal("journalctl -x -u nginx"), "log"),
    (terminal("journalctl -udocker"), "log"),
    (terminal("journalctl --no-hostname -u nginx"), "log"),
    (terminal("journalctl --sys"), "log"),
    (terminal("journalctl --user-un=nginx"), "log"),
    (terminal("journalctl --no-host"), "log"),
    (terminal("journalctl --no-t -u nginx"), "log"),
    (terminal("journalctl --invocation=0 -u nginx"), "log"),
    (terminal("journalctl --invo=0 -u nginx"), "log"),
    (terminal("journalctl -I -u nginx"), "log"),
    (terminal("journalctl -xI -u nginx"), "log"),
    (terminal("journalctl --exclude-identifier=noise -u nginx"), "log"),
    (terminal("journalctl --excl=noise -u nginx"), "log"),
    (terminal("journalctl -Tnoise -u nginx"), "log"),
    (terminal("journalctl --full -u nginx"), "log"),
    (terminal("journalctl -l -u nginx"), "log"),
    (terminal("journalctl --image-policy=root=verity -u nginx"), "log"),
    (terminal("journalctl -i/var/log/journal/system.journal"), "log"),
    (terminal("journalctl -W -u nginx"), "log"),
    (terminal("journalctl --truncate-newline -u nginx"), "log"),
    (terminal("journalctl --output-fields=MESSAGE -u nginx"), "log"),
    (terminal("journalctl --output-f=MESSAGE -u nginx"), "log"),
    (terminal("journalctl --synchronize-on-exit=true -f"), "log"),
    (terminal("journalctl --synchronize=true -f"), "log"),
    (terminal("journalctl -o json -u nginx"), None),
    (terminal("journalctl --output json -u nginx"), None),
    (terminal("journalctl --output=json-pretty -u nginx"), None),
    (terminal("journalctl --out=json -u nginx"), None),
    (terminal("journalctl --outp=json -u nginx"), None),
    (terminal("journalctl --no -u nginx"), None),
    (terminal("journalctl --unknown"), None),
    (terminal("journalctl --xyzzy=1"), None),
    (terminal("journalctl -Z"), None),
    (terminal("journalctl -ojson-seq -u nginx"), None),
    (terminal("journalctl -fo cat -u nginx"), None),
    (terminal("journalctl -qrojson -u nginx"), None),
    (terminal("journalctl --output=export -u nginx"), None),
    (terminal("journalctl -g 'error|warn' -o json"), None),
    (terminal("journalctl --header"), None),
    (terminal("journalctl --hea"), None),
    (terminal("journalctl --list-boots"), None),
    (terminal("journalctl --list-bo"), None),
    (terminal("journalctl --list-catalog"), None),
    (terminal("journalctl --list-invocations"), None),
    (terminal("journalctl --list-invo"), None),
    (terminal("journalctl --disk-usage"), None),
    (terminal("journalctl --field=_SYSTEMD_UNIT"), None),
    (terminal("journalctl --vacuum-size=1G"), None),
    (terminal("journalctl --verify"), None),
    (terminal("journalctl --sync"), None),
    (terminal("journalctl --syn"), None),
    (terminal("journalctl --help"), None),
    (terminal("journalctl -N"), None),
    (terminal("journalctl -F _SYSTEMD_UNIT"), None),
    (terminal("journalctl -xh"), None),
    (terminal("journalctl -uFIELD"), "log"),
    (terminal("journalctl -b -1"), "log"),
    (terminal("journalctl -b -0"), "log"),
    (terminal("journalctl -xb -1"), "log"),
    (terminal("journalctl -b-1"), "log"),
    (terminal("journalctl --boot -1"), "log"),
    (terminal("journalctl --boo -1"), "log"),
    (terminal("journalctl --invocation -1"), "log"),
    (terminal("journalctl --since -1h"), "log"),
    (terminal("journalctl --sin -1h"), "log"),
    (terminal("journalctl --until -5m"), "log"),
    (terminal("journalctl -S -10m"), "log"),
    (terminal("journalctl -U -5m"), "log"),
    (terminal("journalctl -g '-ERR'"), "log"),
    (terminal("journalctl -fu -o"), "log"),
    (terminal("journalctl -u nginx -- --help"), "log"),
    (terminal("journalctl -u nginx -- -o json"), "log"),
    (terminal("journalctl -- -o json"), "log"),
    (terminal("journalctl -b --help"), None),
    (terminal("journalctl -b -o json"), None),
    (terminal("journalctl -b -1 -o json"), None),
    (terminal("journalctl -b -1 --help"), None),
    (terminal("journalctl --boot --help"), None),
    (terminal("journalctl --boot=-1 -o json"), None),
    (terminal("journalctl --invocation --help"), None),
    (terminal("journalctl -n --help"), None),
    (terminal("journalctl -n -o json"), None),
    (terminal("journalctl -n -10"), None),
    (terminal("journalctl --since=-1h --help"), None),
    (terminal("journalctl -g '-ERR' -o json"), None),
    (terminal("journalctl -g -- --help"), None),
    (terminal("journalctl -g -- -o json"), None),
    (terminal("journalctl -o json -- -u nginx"), None),
    (terminal("journalctl --help -- -u nginx"), None),
    (terminal("tail -n 200 /var/log/app.log"), "log"),
    (terminal("cat -n app.py", NUMBERED), "numbered_code"),
    (terminal("nl -ba app.py", NUMBERED), "numbered_code"),
    # variants
    (terminal("git -C /repo diff --stat"), "diff"),
    (terminal("git --no-pager diff HEAD"), "diff"),
    (terminal("diff -ru a b"), "diff"),
    (terminal("diff -U5 a b"), "diff"),
    (terminal("rg -n 'a|b' src"), "grep"),
    (terminal("grep -rn handler ."), "grep"),
    (terminal("egrep -n handler file"), "grep"),
    (terminal("python -m pytest tests/ -q"), "test"),
    (terminal("python3 -m pytest"), "test"),
    (terminal("uv run pytest -x"), "test"),
    (terminal("npx vitest run"), "test"),
    (terminal("npm run test"), "test"),
    (terminal("yarn test"), "test"),
    (terminal("FORCE_COLOR=1 pytest"), "test"),
    (terminal("sudo docker compose logs -f api"), "log"),
    # full-path wrappers and runners
    (terminal("/usr/bin/env pytest"), "test"),
    (terminal("/usr/bin/env FORCE_COLOR=1 pytest -q"), "test"),
    (terminal("/usr/bin/sudo git diff"), "diff"),
    (terminal("/usr/bin/time pytest"), "test"),
    (terminal("/usr/bin/env rg handler src"), "grep"),
    (terminal("/usr/bin/sudo docker logs web"), "log"),
    (terminal("/usr/local/bin/npx vitest run"), "test"),
    (terminal("/usr/local/bin/uv run pytest"), "test"),
    (terminal("/usr/local/bin/poetry run pytest -q"), "test"),
    (terminal("/usr/bin/env /usr/bin/time /usr/local/bin/uv run /usr/bin/python3 -m pytest"), "test"),
    (terminal("/usr/local/bin/uv sync pytest"), None),
    (terminal("/usr/bin/env"), None),
    (terminal("/usr/bin/sudo ls -la"), None),
    (terminal("FOO=/usr/local/bin/uv run pytest"), None),
    (terminal("docker container logs web"), "log"),
    (terminal("docker service logs web"), "log"),
    (terminal("podman pod logs web"), "log"),
    (terminal("docker compose -f compose.yml logs api"), "log"),
    (terminal("docker --context prod logs web"), "log"),
    (terminal("docker -cprod logs web"), "log"),
    (terminal("docker-compose --file compose.yml logs api"), "log"),
    (terminal("docker compose -pproj --progress=plain logs api"), "log"),
    (terminal("kubectl -n prod logs pod-1"), "log"),
    (terminal("kubectl --namespace=prod logs pod-1"), "log"),
    (terminal("docker --unknown=value logs web"), None),
    (terminal("kubectl --unknown=value logs pod-1"), None),
    (terminal("docker compose --unknown=value logs api"), None),
    (terminal("docker-compose --unknown=value logs api"), None),
    (terminal("docker --context=name logs web"), "log"),
    (terminal("docker --host=tcp://host:2375 logs web"), "log"),
    (terminal("docker compose --file=compose.yml logs api"), "log"),
    (terminal("docker-compose --project-name=proj logs api"), "log"),
    (terminal("docker --namespace=prod logs web"), None),
    (terminal("docker --as=admin logs web"), None),
    (terminal("kubectl --host=tcp://host:2375 logs pod-1"), None),
    (terminal("kubectl --log-level=debug logs pod-1"), None),
    (terminal("kubectl get pods logs"), None),
    (terminal("kubectl describe pod logs"), None),
    (terminal("docker inspect logs"), None),
    (terminal("docker compose config logs"), None),
    (terminal("tail -f out.log"), "log"),
    # compound commands: the last command of a pipeline produced the output
    (terminal("cd repo && git diff HEAD | head -50"), "diff"),
    (terminal("pytest -q 2>&1 | tail -20"), "test"),
    (terminal("git diff | grep -n handler"), "grep"),
    (terminal("git diff |\\\n grep -n handler"), "grep"),
    (terminal("tail -n 50 app.log | cat"), "log"),
    (terminal("journalctl -u nginx | tee debug.log"), "log"),
    # Bash |& pipelines merge stderr into the next stage without turning & into a command
    (terminal("pytest -q |& head -n 50"), "test"),
    (terminal("git diff |& tail -n 100"), "diff"),
    (terminal("journalctl -u nginx |& tee debug.log"), "log"),
    (terminal("pytest -q |&head -n 50"), "test"),
    (terminal("pytest -q |& tee out.log |& tail -n 20"), "test"),
    (terminal("git diff |& grep -n handler"), "grep"),
    (terminal("git diff |&\\\n grep -n handler"), "grep"),
    (terminal("pytest -q || git diff"), "diff"),
    # transformers rewrite the output, so the producer's hint cannot pass through them
    (terminal("kubectl logs pod-1 | jq ."), None),
    (terminal("pytest -q |& jq ."), None),
    (terminal("docker logs web | sed s/error/err/"), None),
    (terminal("journalctl -u nginx | head -v"), None),
    (terminal("journalctl -u nginx | tail --zero-terminated"), None),
    (terminal("journalctl -u nginx | head -c 100"), None),
    (terminal("journalctl -u nginx | head -c100"), None),
    (terminal("journalctl -u nginx | tail --bytes=100"), None),
    (terminal("journalctl -u nginx | head --byt=100"), None),
    (terminal("journalctl -u nginx | head --zero"), None),
    (terminal("journalctl -u nginx | tail --verb"), None),
    # no hint
    # control operators inside quotes are text, not shell syntax
    (terminal("echo 'x;git diff --stat'"), None),
    (terminal('echo "x;pytest -q"'), None),
    (terminal("echo 'x|git diff --stat'"), None),
    (terminal("echo 'pytest -q |& head -n 50'"), None),
    (terminal("echo $(x;git diff --stat)"), None),
    (terminal("echo `x;pytest -q`"), None),
    (terminal("echo $(date); git diff --stat"), "diff"),
    (terminal("git status && echo $(pytest -q)"), None),
    (terminal("echo hi # ; pytest -q"), None),
    (terminal("echo hi # don't stop\n tail app.log"), "log"),
    (terminal("pytest -q # because it is fast"), "test"),
    (terminal("pytest <<EOF\ninput\nEOF"), "test"),
    (terminal("cat <<-'EOF'\n\tinput\n\tEOF\npytest -q"), "test"),
    (terminal("cat <<EOF\nx;git diff --stat\nEOF"), None),
    (terminal("cat <<EOF\ndon't\nEOF\n tail app.log"), "log"),
    (terminal("cat <<<x\n tail app.log"), "log"),
    (terminal("cat \\<<<EOF\nx;git diff --stat\nEOF"), None),
    (terminal("cat \\<<<EOF\ninput\nEOF\n tail app.log"), "log"),
    (terminal("echo $((1<<2))\n tail app.log"), "log"),
    (terminal("((x=1<<2))\n tail app.log"), "log"),
    (terminal("echo $(cat <<EOF\ninner\nEOF\n)\n tail app.log"), "log"),
    (terminal("ls -la"), None),
    (terminal("echo hi"), None),
    (terminal("git status"), None),
    (terminal("git commit -m 'fix diff'"), None),
    (terminal("grep handler file"), None),
    (terminal("diff a b"), None),
    (terminal("tail -n 5 notes.txt"), None),
    (terminal("cat app.log"), None),
    (terminal("cat app.py"), None),
    (terminal(""), None),
    (("read_file", {"path": "a.py"}, "no gutter here"), None),
    (("read_file", {"path": "a.py"}, ""), None),
    (terminal("cat -n app.py", "no gutter here"), None),
    (("patch", {"path": "a.py"}, "x"), None),
    (("browser_snapshot", {}, "x"), None),
    (("unknown_tool", {"command": "pytest"}, "x"), None),
])
def test_content_hint(call, expected):
    assert content_hint(*call) == expected


@pytest.mark.parametrize("args", [{}, None, "pytest", ["pytest"], {"command": None}, {"command": 5}])
def test_content_hint_survives_odd_terminal_args(args):
    assert content_hint("terminal", args, "x") is None


def test_content_hint_survives_unbalanced_quotes():
    assert content_hint("terminal", {"command": "pytest -k 'unterminated"}, "") == "test"


def test_gutter_sniffing_needs_every_leading_line_numbered():
    assert content_hint("read_file", {}, "     1\tfirst\n     2\t\n     3\tthird") == "numbered_code"
    assert content_hint("read_file", {}, "\n\n1|first\n2|second") == "numbered_code"
    assert content_hint("read_file", {}, "1|first\nplain second line\n3|third") is None
    assert content_hint("read_file", {}, "12 apples were bought") is None


def test_gutter_sniffing_ignores_a_line_cut_by_the_sample():
    body = "\n".join(f"{i}|" + "x" * 90 for i in range(1, 60))
    assert content_hint("read_file", {}, body) == "numbered_code"


# ---- Hermes' summarizers read a rendered row ---------------------------------------------------
@pytest.fixture(scope="module")
def cc():
    return importlib.import_module("agent.context_compressor")


def rendered_row(cc, tool, args, original, *, with_meta=True, body="⟪extract⟫\nkept line"):
    """The row the engine commits: Hermes' summary of the original as the parent line, then the
    envelope as the metadata line, then the extract."""
    parent = cc._summarize_tool_result(tool, json.dumps(args), original)
    stats = RenderStats(2, 40, 120, len(original), (("log", 38),), "extract")
    ref = make_ref({"tool_call_id": "call_1"}, original)
    return render(
        parent, stats, ref, meta_line=meta_line(parse_payload(original).meta) if with_meta else "", body=body,
    )


@pytest.mark.real_hermes
@pytest.mark.parametrize("exit_code", [0, 1, 2, 127, -9])
def test_hermes_reads_the_exit_code_of_a_rendered_terminal_row(cc, exit_code):
    args = {"command": "pytest -x tests/"}
    row = rendered_row(cc, "terminal", args, hp.terminal_result(PYTEST_LOG, exit_code=exit_code))
    assert f"-> exit {exit_code}," in cc._summarize_tool_result("terminal", json.dumps(args), row)


@pytest.mark.real_hermes
def test_the_metadata_line_is_what_carries_the_exit_code(cc):
    args = {"command": "pytest -x tests/"}
    row = rendered_row(cc, "terminal", args, hp.terminal_result(PYTEST_LOG, exit_code=1), with_meta=False)
    assert "-> exit ?," in cc._summarize_tool_result("terminal", json.dumps(args), row)


@pytest.mark.real_hermes
def test_the_exit_code_is_read_from_the_metadata_line_not_the_extract(cc):
    args = {"command": "cat results.json"}
    body = '{"exit_code": 0}\n"exit_code": 5'
    row = rendered_row(cc, "terminal", args, hp.terminal_result(PYTEST_LOG, exit_code=1), body=body)
    assert "-> exit 1," in cc._summarize_tool_result("terminal", json.dumps(args), row)


@pytest.mark.real_hermes
def test_hermes_reads_the_match_count_of_a_rendered_search_row(cc):
    args = {"pattern": "handler", "path": "src"}
    original = hp.search_files_result([(f"src/m{i}.py", i, f"def handler_{i}(): pass") for i in range(12)])
    row = rendered_row(cc, "search_files", args, original, body="src/m3.py\n  3: def handler_3(): pass")
    bare = rendered_row(cc, "search_files", args, original, with_meta=False)
    assert "-> ? matches" in cc._summarize_tool_result("search_files", json.dumps(args), bare)
    # The pin's ``_sum_search_files`` regex-scans the whole row and finds the meta line's
    # ``"total_count"``. Current main's ``search_stub``/``_search_fields`` parses only a
    # whole-body JSON document or a ``<tool-result-metadata>``/``<persisted-output>`` envelope at
    # the start of the content, so the rendered row's second-line meta is invisible there and the
    # count degrades to ``?``. No render arrangement feeds it: the row contract is header-first,
    # and ``_json_dict`` needs the whole body to be one JSON object. Whether main should regain a
    # text fallback — or the row format should carry the count in a structured envelope — is a
    # maintainer-scoped product decision, so the desired outcome stays asserted and the gap is an
    # expected failure on that generation rather than codified compatibility.
    if hasattr(importlib.import_module("agent.context_compressor_prune"), "_search_fields"):
        pytest.xfail("main search_stub cannot read the rendered meta line (product decision pending)")
    assert "-> 12 matches" in cc._summarize_tool_result("search_files", json.dumps(args), row)


@pytest.mark.real_hermes
def test_hermes_json_parsers_read_the_metadata_line(cc):
    original = json.dumps({"output": PYTEST_LOG, "exit_code": 2, "error": "command failed: pytest"})
    line = meta_line(parse_payload(original).meta)
    assert cc._json_dict(line) == {"exit_code": 2, "error": "command failed: pytest"}
    assert cc._result_failure_suffix(line) == " FAILED: command failed: pytest"
    assert cc._result_failure_suffix(meta_line({"success": False, "status": "blocked"})) == " FAILED"
    assert cc._result_failure_suffix(meta_line({"exit_code": 0, "error": None, "total_lines": 3})) == ""


@pytest.mark.real_hermes
def test_the_failure_of_the_original_survives_in_the_header_and_the_metadata_line(cc):
    """Hermes parses a whole row as one JSON object (``_result_failure_suffix``), which no
    multi-line row is; so the outcome is carried twice, in the parent line Hermes wrote from the
    original (``FAILED: ...``) and in the metadata line."""
    args = {"path": "/repo/missing.py"}
    original = json.dumps({"content": "", "error": "File not found: /repo/missing.py", "success": False})
    row = rendered_row(cc, "read_file", args, original)
    header, meta, _ = row.split("\n", 2)
    assert " FAILED: File not found: /repo/missing.py [tameru:" in header
    assert cc._result_failure_suffix(meta) == " FAILED: File not found: /repo/missing.py"
    assert cc._is_summary_stub(header)


@pytest.mark.real_hermes
def test_a_long_failed_header_keeps_hermes_failure_suffix(cc):
    path = "/" + "/".join(["very-long-directory-name"] * 80)
    original = json.dumps({"content": "", "error": "File not found", "success": False})
    parent = cc._summarize_tool_result("read_file", json.dumps({"path": path}), original)
    assert parent.endswith(" FAILED: File not found") and len(parent) > 2000
    stats = RenderStats(0, 0, 0, 80, (), "header")
    header = build_header(parent, stats, "ab12cd34")
    assert len(header) <= 380 and cc._is_summary_stub(header)
    assert " chars) FAILED: File not found [tameru:header " in header
