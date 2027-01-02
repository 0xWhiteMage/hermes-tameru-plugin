"""Hermes tool-result envelopes: payload text, the metadata line and content hints.

Hermes tools answer with a JSON object (``{"output": ..., "exit_code": 1, "error": null}``,
``{"content": ..., "total_lines": 220, ...}``, ``{"total_count": 12, "matches_text": ...}``).
Compressing the text inside would drop the envelope, yet Hermes' own summarizers read it back from a
row: ``"exit_code"\\s*:\\s*(-?\\d+)``, ``"total_count"\\s*:`` and a JSON parse for ``error`` /
``success``. ``meta_line`` therefore re-emits the envelope as one line of compact JSON that those
readers still understand; ``content_hint`` tells the engine what kind of text the payload is.

Import-safe: stdlib and the vendored engine only, nothing happens at import time.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from dataclasses import dataclass
from typing import Any

from .tameru.compress_context import unwrap_tool_payload

META_KEYS = (
    "exit_code", "error", "success", "status", "total_lines", "total_count", "truncated", "path",
)

_STR_LIMITS = (120, 60, 30)   # string values are cut to the first limit that fits ``max_chars``
_SNIFF_CHARS = 2000
_GUTTER_RE = re.compile(r"^\s*\d+(?:\t|\|)")   # `cat -n` ("   12\t...") or `N|`
_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_]\w*=")
_PYTHON_RE = re.compile(r"python[\d.]*|py")
_WRAPPERS = frozenset({"sudo", "time", "nohup", "env", "command", "exec", "npx", "bunx"})
_RUNNERS = frozenset({"uv", "poetry", "pdm", "pipenv", "hatch"})   # "<runner> run <program> ..."
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_UNIFIED_FLAG_RE = re.compile(r"-[A-Za-z]*[uU]\d*[A-Za-z]*")
_GREP_FLAG_RE = re.compile(r"-[A-Za-z]*[nrR][A-Za-z]*|--(?:line-number|recursive|dereference-recursive)")
_NUMBER_FLAG_RE = re.compile(r"-[A-Za-z]*n[A-Za-z]*|--number")
_TEST_PROGRAMS = frozenset({"pytest", "py.test", "jest", "vitest"})
_CONTAINER_PROGRAMS = frozenset({"docker", "docker-compose", "podman", "kubectl", "oc"})
_PIPE_LINE_FILTERS = frozenset({"cat", "head", "tail", "tee"})
_BYTE_COUNT_SHORT_RE = re.compile(r"-[A-Za-z]*c[A-Za-z0-9+_-]*")


def _long_prefix(arg: str, option: str) -> bool:
    """Whether ``arg`` names ``option`` exactly or by GNU long-option abbreviation."""
    name = arg.split("=", 1)[0]
    return len(name) > 2 and option.startswith(name)


@dataclass(frozen=True)
class HermesPayload:
    """A tool result split into payload text and envelope.

    ``inner``    the payload text (the whole result when there is no envelope text to split off)
    ``field``    ``"content"`` or ``"output"`` when ``inner`` was unwrapped, else None
    ``meta``     the scalar top-level fields of the result other than ``field`` (for a result that
                 was not unwrapped: its ``META_KEYS`` fields)
    ``wrapped``  True when ``inner`` was unwrapped from a JSON object
    """

    inner: str
    field: str | None
    meta: dict
    wrapped: bool


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _meta_fields(content: str) -> dict:
    """The ``META_KEYS`` scalars of a JSON object result ({} for anything else)."""
    text = content.strip() if isinstance(content, str) else ""
    if not text.startswith("{"):
        return {}
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {key: parsed[key] for key in META_KEYS if key in parsed and _is_scalar(parsed[key])}


def _search_matches_payload(content: str) -> HermesPayload | None:
    """A dense ``search_files`` result split around its Hermes-specific ``matches_text`` body."""
    text = content.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    matches = parsed.get("matches_text")
    if not isinstance(matches, str) or len(matches) <= 200:
        return None
    meta = {key: value for key, value in parsed.items() if key != "matches_text" and _is_scalar(value)}
    return HermesPayload(matches, "matches_text", meta, True)


def parse_payload(content: str) -> HermesPayload:
    """Split ``content`` with the engine's ``unwrap_tool_payload``, plus Hermes' dense search body.

    A JSON object without a ``content`` / ``output``/``matches_text`` text longer than 200 chars
    (``patch``, a short result) stays whole in ``inner``, but its ``META_KEYS`` fields
    (``total_count``, ``success``, ``exit_code``, ...) still land in ``meta``.
    """
    if content is not None and not isinstance(content, str):
        raise TypeError(f"content must be str, got {type(content).__name__}")
    if content is None:
        # The vendored engine validates str strictly; the None contract (an absent
        # result is one unwrapped payload) is the plugin's own.
        return HermesPayload(None, None, {}, False)
    payload = unwrap_tool_payload(content)
    if payload.wrapped:
        return HermesPayload(payload.inner, payload.field, dict(payload.meta), True)
    search = _search_matches_payload(content)
    if search is not None:
        return search
    return HermesPayload(payload.inner, payload.field, _meta_fields(content), False)


# ---- metadata line ---------------------------------------------------------------------------
def _clip(value: Any, limit: int) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit - 1] + "…"
    return value


def _dump(items: dict, str_limit: int) -> str:
    clipped = {key: _clip(value, str_limit) for key, value in items.items()}
    return json.dumps(clipped, separators=(",", ":"), ensure_ascii=False)


def meta_line(meta: dict, *, max_chars: int = 300) -> str:
    """The ``META_KEYS`` present in ``meta`` as one line of compact JSON, in ``META_KEYS`` order.

    Hermes' ``"exit_code"`` regex and its JSON parsers read the line as they read the original
    envelope. Long strings are cut (120 chars, then shorter while the line exceeds ``max_chars``);
    when that is not enough the trailing keys are dropped. "" when no key applies.
    """
    if not isinstance(meta, dict):
        raise TypeError(f"meta must be dict, got {type(meta).__name__}")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool):
        raise TypeError(f"max_chars must be int, got {type(max_chars).__name__}")
    items = {key: meta[key] for key in META_KEYS if key in meta and _is_scalar(meta[key])}
    while items:
        for limit in _STR_LIMITS:
            line = _dump(items, limit)
            if len(line) <= max_chars:
                return line
        items.popitem()
    return ""


# ---- content hints ---------------------------------------------------------------------------
def _has_gutter(text: str) -> bool:
    """True when the first non-blank lines all start with a line-number gutter."""
    head = text[:_SNIFF_CHARS].split("\n")
    if len(text) > _SNIFF_CHARS:
        head = head[:-1]   # the last line may be cut
    lines = [line for line in head if line.strip()][:5]
    return bool(lines) and all(_GUTTER_RE.match(line) for line in lines)


def _strip_launchers(tokens: list[str]) -> list[str]:
    """``tokens`` without leading ``VAR=x``, ``sudo``, ``uv run``, ``python -m`` and the like."""
    while tokens:
        head = tokens[0]
        base = os.path.basename(head)
        if _ENV_ASSIGN_RE.match(head) or base in _WRAPPERS:
            tokens = tokens[1:]
        elif base in _RUNNERS and tokens[1:2] == ["run"]:
            tokens = tokens[2:]
        elif _PYTHON_RE.fullmatch(base) and tokens[1:2] == ["-m"]:
            tokens = tokens[2:]
        else:
            break
    return tokens


def _heredoc_marker(command: str, index: int) -> tuple[str | None, bool] | None:
    """``(delimiter, strip_tabs)`` for a ``<<`` at ``index``, or None for a here-string/other text."""
    if command[index:index + 2] != "<<" or command[index + 2:index + 3] == "<":
        return None
    j = index + 2
    strip = False
    if command[j:j + 1] == "-":
        strip = True
        j += 1
    while command[j:j + 1] in (" ", "\t"):
        j += 1
    start = j
    quote = None
    escaped = False
    while j < len(command):
        ch = command[j]
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote is not None:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch.isspace() or ch in ";|&<>()":
            break
        j += 1
    if j == start or quote is not None:
        return None, strip
    try:
        words = shlex.split(command[start:j])
    except ValueError:
        return None, strip
    return (words[0] if len(words) == 1 else None), strip


def _backslash_escaped(command: str, index: int) -> bool:
    """True when the character at ``index`` is escaped by an odd run of preceding backslashes."""
    count = 0
    pos = index - 1
    while pos >= 0 and command[pos] == "\\":
        count += 1
        pos -= 1
    return count % 2 == 1


def _segments(command: str) -> list[str]:
    """Shell-simple-command text split at unquoted ``;``, newline, ``|``, ``|&``, ``||`` and ``&&``.

    This is not a shell parser; it only keeps quoted text from being mistaken for syntax. Unknown
    or malformed text stays in the segment and falls back to whitespace splitting below.
    """
    parts = []
    buf = []
    quote = None
    escaped = False
    comment = False
    heredocs = []
    skipping = None
    body = []
    parens = []
    index = 0
    while index < len(command):
        ch = command[index]
        if skipping is not None:
            if ch == "\n":
                line = "".join(body)
                delimiter, strip = skipping
                if line == delimiter or (strip and line.lstrip("\t") == delimiter):
                    skipping = heredocs.pop(0) if heredocs else None
                body = []
            else:
                body.append(ch)
            index += 1
            continue
        if comment and ch != "\n":
            pass
        elif escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\" and quote != "'" and command[index + 1:index + 2] == "\n":
            index += 1   # shell line continuation: removed before the next command is read
        elif ch == "\\" and quote != "'":
            buf.append(ch)
            escaped = True
        elif quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
        elif ch == "#" and (not buf or buf[-1].isspace() or buf[-1] in "<>()&"):
            comment = True
        elif (ch == "<" and command[index + 1:index + 2] == "<" and command[index + 2:index + 3] != "<"
              and (command[index - 1:index] != "<" or _backslash_escaped(command, index - 1))
              and "arith" not in parens):
            marker = _heredoc_marker(command, index)
            heredocs.append(marker if marker is not None else (None, False))
            buf.append(ch)
        elif parens:
            buf.append(ch)
            if ch == "\n":
                comment = False
                if heredocs and skipping is None:
                    skipping = heredocs.pop(0)
                    body = []
            if ch == "(":
                kind = "arith" if (command[index + 1:index + 2] == "(") else "plain"
                parens.append(kind)
            elif ch == ")":
                parens.pop()
        elif ch == "(":
            kind = "arith" if (command[index + 1:index + 2] == "(") else "plain"
            parens.append(kind)
            buf.append(ch)
        elif ch in ";\n" or ch == "|" or (ch == "&" and command[index + 1:index + 2] == "&"):
            comment = False
            text = "".join(buf).strip()
            if text:
                parts.append(text)
            buf.clear()
            if ch == "&" or (ch == "|" and command[index + 1:index + 2] in ("|", "&")):
                index += 1
            if ch == "\n" and heredocs and skipping is None:
                skipping = heredocs.pop(0)
                body = []
        else:
            buf.append(ch)
        index += 1
    text = "".join(buf).strip()
    if text:
        parts.append(text)
    return parts


def _programs(command: str) -> list[tuple[str, list[str]]]:
    """``(program, args)`` of each simple command of a shell line, the last one first (the last
    command of a pipeline is the one whose output the result holds)."""
    found = []
    for segment in _segments(command):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        tokens = _strip_launchers(tokens)
        if tokens:
            found.append((os.path.basename(tokens[0]), tokens[1:]))
    return found[::-1]


_PACKAGE_BOOLEAN_FLAGS = frozenset({"--silent", "-s", "--quiet", "-q", "--yes", "-y", "--force", "-f"})


def _after_package_flags(args: list[str], index: int) -> int | None:
    """First non-option position, or None when an option may consume the next word as its value."""
    while index < len(args) and args[index].startswith("-"):
        if args[index] not in _PACKAGE_BOOLEAN_FLAGS and "=" not in args[index]:
            return None
        index += 1
    return index


def _package_test_invocation(args: list[str]) -> bool:
    """Whether npm/yarn/pnpm/bun arguments invoke the ``test`` script, ignoring simple boolean flags."""
    index = _after_package_flags(args, 0)
    if index is None or index >= len(args):
        return False
    if args[index] == "test":
        return True
    if args[index] not in ("run", "run-script"):
        return False
    index = _after_package_flags(args, index + 1)
    return index is not None and index < len(args) and args[index] == "test"


_JOURNAL_VALUE_SHORT_OPTIONS = frozenset("MSUcutTpgDFi")
_JOURNAL_OPTIONAL_VALUE_SHORT_OPTIONS = frozenset("bn")
_JOURNAL_VALID_SHORT_OPTIONS = frozenset("hMSUcbkuItTpgefnroxWlamDiqFN")
_JOURNAL_ACTION_OPTIONS = frozenset({
    "--help", "--version", "--fields", "--field", "--disk-usage", "--vacuum-size",
    "--vacuum-files", "--vacuum-time", "--verify", "--sync", "--relinquish-var",
    "--smart-relinquish-var", "--flush", "--rotate", "--header", "--list-boots",
    "--list-catalog", "--list-invocations", "--dump-catalog", "--update-catalog", "--setup-keys",
})
_JOURNAL_QUERY_OPTIONS = frozenset({
    "--system", "--user", "--machine", "--since", "--until", "--cursor", "--after-cursor",
    "--show-cursor", "--cursor-file", "--boot", "--dmesg", "--unit", "--user-unit",
    "--invocation", "--identifier", "--exclude-identifier", "--priority", "--facility",
    "--grep", "--case-sensitive", "--pager-end", "--follow", "--lines", "--no-tail",
    "--reverse", "--utc", "--catalog", "--no-full", "--full", "--all", "--quiet",
    "--synchronize-on-exit", "--no-pager", "--no-hostname", "--merge", "--directory",
    "--file", "--root", "--image", "--image-policy", "--namespace", "--truncate-newline",
    "--output-fields", "--interval", "--verify-key", "--force",
})
_JOURNAL_VALUE_LONG_OPTIONS = frozenset({
    "--machine", "--since", "--until", "--cursor", "--after-cursor", "--cursor-file",
    "--unit", "--user-unit", "--identifier", "--exclude-identifier", "--priority", "--facility",
    "--grep", "--synchronize-on-exit", "--directory", "--file", "--root", "--image",
    "--image-policy", "--namespace", "--output-fields", "--interval", "--verify-key",
})
_JOURNAL_OPTIONAL_OFFSET_LONG_OPTIONS = frozenset({"--boot", "--invocation"})
_JOURNAL_LONG_OPTIONS = _JOURNAL_ACTION_OPTIONS | _JOURNAL_QUERY_OPTIONS | {"--output"}


def _is_negative_int(token: str) -> bool:
    return len(token) > 1 and token[0] == "-" and token[1:].isascii() and token[1:].isdigit()


def _parse_journalctl_short_cluster(cluster: str) -> str:
    """Classify a clustered short-option token: ``reject``, ``value``, ``offset``, or ``ok``."""
    for index, option in enumerate(cluster):
        if option == "o" or option in "hNF" or option not in _JOURNAL_VALID_SHORT_OPTIONS:
            return "reject"
        if option in _JOURNAL_VALUE_SHORT_OPTIONS:
            return "ok" if index + 1 < len(cluster) else "value"
        if option in _JOURNAL_OPTIONAL_VALUE_SHORT_OPTIONS:
            if index + 1 < len(cluster):
                return "ok"
            if option == "b":
                return "offset"
    return "ok"


def _journalctl_log_invocation(args: list[str]) -> bool:
    """Whether journalctl was asked for ordinary log entries, not structured output or a command."""
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            break
        if arg.startswith("--"):
            option_name, has_inline_value, _ = arg.partition("=")
            if option_name in _JOURNAL_QUERY_OPTIONS:
                resolved = option_name
            else:
                # journalctl accepts unambiguous long-option abbreviations (``--hea`` is ``--header``).
                # Judge a prefix against the whole inventory: ``--no`` is not a query just because several
                # query options start with it, and a prefix that can resolve to an action is not a log query.
                matches = [option for option in _JOURNAL_LONG_OPTIONS if option.startswith(option_name)]
                if len(matches) != 1 or matches[0] not in _JOURNAL_QUERY_OPTIONS:
                    return False
                resolved = matches[0]
            if not has_inline_value:
                if resolved in _JOURNAL_VALUE_LONG_OPTIONS:
                    index += 1
                elif (
                    resolved in _JOURNAL_OPTIONAL_OFFSET_LONG_OPTIONS
                    and index < len(args)
                    and _is_negative_int(args[index])
                ):
                    index += 1
        elif arg.startswith("-") and len(arg) > 1:
            # Short options can be clustered (``-fo cat`` is ``-f -o cat``), but a letter after a
            # value-taking option is that option's value (``-udocker`` is unit ``docker``).
            outcome = _parse_journalctl_short_cluster(arg[1:])
            if outcome == "reject":
                return False
            if outcome == "value":
                index += 1
            elif outcome == "offset" and index < len(args) and _is_negative_int(args[index]):
                index += 1
    return True


def _git_subcommand(args: list[str]) -> str:
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in _GIT_VALUE_OPTIONS:
            skip = True
        elif not arg.startswith("-"):
            return arg
    return ""


_DOCKER_VALUE_OPTIONS = frozenset({
    "-c", "-H", "-l", "--host", "--config", "--context", "--log-level",
    "--tlscacert", "--tlscert", "--tlskey",
})
_DOCKER_BOOLEAN_OPTIONS = frozenset({"-D", "--debug", "--tls", "--tlsverify"})
_KUBE_VALUE_OPTIONS = frozenset({
    "-n", "--namespace", "--kubeconfig", "--context", "--server", "--user", "--cluster", "--token",
    "--as", "--as-group", "--certificate-authority", "--client-certificate", "--client-key",
    "--proxy-url",
})
_KUBE_BOOLEAN_OPTIONS = frozenset({"--insecure-skip-tls-verify", "--disable-compression"})
_COMPOSE_VALUE_OPTIONS = frozenset({
    "-f", "-p", "--file", "--project-name", "--profile", "--env-file", "--project-directory",
    "--parallel", "--ansi", "--progress",
})
_COMPOSE_BOOLEAN_OPTIONS = frozenset({"--all-resources", "--compatibility", "--dry-run", "--no-ansi", "--verbose"})


def _first_command(args: list[str], value_options: frozenset[str], boolean_options: frozenset[str]) -> tuple[str, int] | None:
    """The first command word after known global options, or None when an unknown option makes the command uncertain."""
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
        elif arg == "--":
            return (args[index + 1], index + 1) if index + 1 < len(args) else None
        elif arg in value_options:
            skip = True
        elif any(len(option) == 2 and arg.startswith(option) and len(arg) > 2 for option in value_options):
            continue
        elif arg in boolean_options:
            continue
        elif arg.startswith("--") and "=" in arg:
            if arg.split("=", 1)[0] not in value_options | boolean_options:
                return None
        elif arg.startswith("-"):
            return None
        else:
            return arg, index
    return None


def _compose_logs_invocation(args: list[str]) -> bool:
    command = _first_command(args, _COMPOSE_VALUE_OPTIONS, _COMPOSE_BOOLEAN_OPTIONS)
    return command is not None and command[0] == "logs"


def _container_logs_invocation(program: str, args: list[str]) -> bool:
    """Whether a container command really invokes its ``logs`` subcommand.

    ``logs`` can also be the name of the object another subcommand prints (``kubectl get pods logs``
    or ``docker inspect logs``); only the subcommand position may route the result as log text.
    Unknown global options fail closed to no hint rather than guessing.
    """
    if program == "docker-compose":
        return _compose_logs_invocation(args)
    if program in ("kubectl", "oc"):
        command = _first_command(args, _KUBE_VALUE_OPTIONS, _KUBE_BOOLEAN_OPTIONS)
    else:
        command = _first_command(args, _DOCKER_VALUE_OPTIONS, _DOCKER_BOOLEAN_OPTIONS)
    if command is None:
        return False
    word, index = command
    if word == "logs":
        return True
    if program in ("kubectl", "oc"):
        return False
    rest = args[index + 1:]
    if word in ("container", "service") or (word == "pod" and program == "podman"):
        return rest[:1] == ["logs"]
    if word == "compose":
        return _compose_logs_invocation(rest)
    return False


def _program_hint(program: str, args: list[str], inner: str) -> str | None:
    flags = [arg for arg in args if arg.startswith("-")]
    if program == "git":
        return "diff" if _git_subcommand(args) in ("diff", "show") else None
    if program == "diff":
        return "diff" if any(_UNIFIED_FLAG_RE.fullmatch(f) or f.startswith("--unified") for f in flags) else None
    if program == "rg" or (
        program in ("grep", "egrep", "fgrep") and any(_GREP_FLAG_RE.fullmatch(f) for f in flags)
    ):
        return "grep"
    if (
        program in _TEST_PROGRAMS
        or (program in ("go", "cargo") and args[:1] == ["test"])
        or (program in ("npm", "yarn", "pnpm", "bun") and _package_test_invocation(args))
    ):
        return "test"
    if (
        (program == "journalctl" and _journalctl_log_invocation(args))
        or (program in _CONTAINER_PROGRAMS and _container_logs_invocation(program, args))
        or (program == "tail" and any(arg.endswith(".log") for arg in args))
    ):
        return "log"
    if program == "nl" or (program == "cat" and any(_NUMBER_FLAG_RE.fullmatch(f) for f in flags)):
        return "numbered_code" if _has_gutter(inner) else None
    return None


def _line_filter_reads_stdin(program: str, args: list[str]) -> bool:
    """Whether a final pipeline stage passes stdin through without rewriting its lines."""
    if program not in _PIPE_LINE_FILTERS:
        return False
    if program == "cat":
        return not args or args == ["-"]
    if program == "tee":
        return True
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
        elif (re.fullmatch(r"-[A-Za-z]*[vz][A-Za-z]*", arg)
              or any(_long_prefix(arg, option) for option in ("--verbose", "--zero-terminated"))):
            return False
        elif _BYTE_COUNT_SHORT_RE.fullmatch(arg) or _long_prefix(arg, "--bytes"):
            return False
        elif arg in ("-n", "--lines"):
            skip_value = True
        elif arg == "-" or arg.startswith("-"):
            continue
        else:
            return False
    return not skip_value


def content_hint(tool_name: str, args: dict, inner: str) -> str | None:
    """The engine's ``content_hint`` for a tool result: what kind of text ``inner`` is, else None.

    ``read_file`` / ``cat -n`` / ``nl`` give ``numbered_code`` when ``inner`` really starts with a
    line-number gutter; ``search_files`` and ``rg`` / ``grep -n|-r`` give ``grep``; ``git diff|show``
    and ``diff -u`` give ``diff``; test runners give ``test``; ``docker|kubectl logs``,
    ``journalctl`` and ``tail`` of a ``*.log`` give ``log``; ``web_extract`` gives ``text``.
    In a pipeline, a producer hint passes only through line-preserving ``cat``/``head``/``tail``/
    ``tee`` stages; a final transformer leaves content detection generic.
    """
    if tool_name == "read_file":
        return "numbered_code" if _has_gutter(inner) else None
    if tool_name == "search_files":
        return "grep"
    if tool_name == "web_extract":
        return "text"
    if tool_name != "terminal" or not isinstance(args, dict):
        return None
    command = args.get("command")
    if not isinstance(command, str):
        return None
    for program, program_args in _programs(command):
        hint = _program_hint(program, program_args, inner)
        if hint:
            return hint
        if not _line_filter_reads_stdin(program, program_args):
            return None
    return None
