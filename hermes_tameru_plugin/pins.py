"""Pinned instructions: a few lines the user wrote, kept word for word through every Hermes summary.

A Hermes summary is written by a model, so a rule such as "never touch production config" can be softened or dropped.
A pin is the user's own text, added only by an explicit ``/tameru pin``; nothing is ever inferred from what the user or
the model said. ``merge_pins`` puts the pins into the summary under a fixed heading (replacing an earlier section, never
duplicating it), the same way the artifact trail is merged, so they are in every summary whatever the summarizer wrote.

Limits: ``MAX_PINS`` pins of at most ``PIN_CHARS`` characters, ``TOTAL_CHARS`` together. Text that holds a probable
credential is refused. The text never contains ``User asked:`` (Hermes' summary validator reads it as a claim), and
the section goes through Hermes' own compaction redactor.
"""
from __future__ import annotations

import re
from typing import Any

from .hermes_compat import redact_compaction_text
from .session_policy import PolicyError
from .tameru.compress_context import contains_secret

HEADING = "## Pinned by you (Tameru, verbatim)"
MAX_PINS = 5
RESTORE_CANDIDATES = 20
PIN_CHARS = 300
TOTAL_CHARS = 1500
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]")   # control characters, line separators and direction overrides, written as escapes
_USER_ASKED = re.compile(r"\bUser\s+asked\s*:", re.IGNORECASE)
_FRAME = re.compile(r"</?\s*tameru", re.IGNORECASE)
_SECTION = re.compile(rf"^{re.escape(HEADING)}[^\n]*(?:\n|\Z).*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)

# Pins are repeated to the model on every request, so the pin surface screens common credential
# shapes more strictly than the engine's general secret scanner. This remains a heuristic: it is
# deliberately narrow enough for ordinary instructions about tokens, passphrases and design tokens.
_EXACT_PASSWORD_ASSIGNMENT = re.compile(
    r"^\s*(?:password|passwd|passphrase)\s*[:=]\s*(\S+(?:\s+\S+)+?)\s*[.!?]?\s*$",
    re.IGNORECASE,
)
_LENGTH_UNIT = r"\d+\s*-?\s*(?:characters|character|chars|char)\b"
_POLICY_PREFIX = r"(?:(?:use|choose|prefer|requires?|required|must|should|be|is)\s+)*"
_POLICY_COMPARATOR = r"(?:at\s+least|at\s+most|a\s+minimum\s+of|a\s+maximum\s+of|minimum\s+of|maximum\s+of|minimum|maximum|no\s+more\s+than|no\s+fewer\s+than)\s+"
_POLICY_SUFFIX = r"(?:\s+(?:minimum|min|maximum|max|or|more|fewer|with|and|plus|requiring|require|including|one|two|three|uppercase|lowercase|letter|letters|number|numbers|digit|digits|symbol|symbols|special|characters?|mixed|case)\b)*"
# Exact length-policy prose only: a comparator/minimum/maximum must constrain the numeric length. A
# bare number plus "characters" can itself be a compact credential-shaped passphrase.
_LENGTH_POLICY_VALUE = re.compile(
    _POLICY_PREFIX
    + "(?:"
    + _POLICY_COMPARATOR + _LENGTH_UNIT
    + "|"
    + r"(?:an?\s+)?" + _LENGTH_UNIT + r"\s+(?:minimum|min|maximum|max|or\s+more|or\s+fewer)\b"
    + ")"
    + _POLICY_SUFFIX
    + r"\s*[.!?]?\s*\Z",
    re.IGNORECASE,
)

_PIN_CREDENTIAL_SHAPES = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"\bssh-(?:rsa|dss|ed25519|ecdsa)\s+AAAA[A-Za-z0-9+/]{20,}",
    r"""(?<![\w-])(?:(?:password|passwd|passphrase|secret|token)\s*[:=]\s*(?!(?:(?:use|choose|prefer|requires?|required|must|should|be|is|at|least|most|minimum|maximum|of|an?|no|more|fewer|than)\s+)*\d+\s*-?\s*(?:characters|character|chars|char)\b(?:\s+(?:minimum|min|maximum|max|or|more|fewer|with|and|plus|requiring|require|including|one|two|three|uppercase|lowercase|letter|letters|number|numbers|digit|digits|symbol|symbols|special|characters?|mixed|case)\b)*\s*[.!?]?\s*$)(?:\"(?:\\.|[^\"\\]){8,}\"|'(?:\\.|[^'\\]){8,}'|(?=[^\s]*[0-9_./+=-])[^\s]{8,}|[^\s]{8,}(?=\s*(?:[.,;!?]?\s*$)))|(?:(?:[a-z0-9]+[_-])(?:password|passwd|passphrase|secret|token|secret[_-]?key)|secret[_-]?key|api[_-]?key|apiToken|access[_-]?token|auth[_-]?token|account[_-]?key)\s*[:=]\s*(?:\"(?:\\.|[^\"\\]){8,}\"|'(?:\\.|[^'\\]){8,}'|(?=[^\s]*[0-9_./+=-])[^\s]{8,}|[^\s]{8,}(?=\s*(?:[.,;!?]?\s*$))))""",
    r"\bauthorization\s*[:=]\s*(?:bearer|basic|token|digest)\s+\S{8,}",
    r"^\s*(?:password|passwd|passphrase)\s*[:=]\s*\S+(?:\s+\S+)+\s*[.!?]?\s*$",
    r"\baccountkey\s*=\s*[A-Za-z0-9+/=]{16,}",
    r"https://hooks\.slack\.com/services/[A-Za-z0-9/]{20,}",
    r"https://(?:discord|discordapp)\.com/api/webhooks/[0-9]{10,}/[A-Za-z0-9_-]{20,}",
    r"\b(?=[0-9a-f]*[0-9])[0-9a-f]{32,}\b",
)) + (
    # Mixed-case detection is meaningful only when this one shape is case-sensitive; the
    # case-insensitive vendor/keyword shapes are compiled above.
    re.compile(r"(?<![\w/+=])(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[0-9])(?![A-Za-z0-9+/]*/[a-z]{2,})(?:[A-Za-z0-9+/]{24,}(?![\w/+=])|[A-Za-z0-9+/]{24,}={1,2}(?![\w+=]))"),
)


def _exact_password_length_policy(text: str) -> bool:
    match = _EXACT_PASSWORD_ASSIGNMENT.match(text)
    return match is not None and _LENGTH_POLICY_VALUE.fullmatch(match.group(1)) is not None


def _pin_credential_shaped(text: str) -> bool:
    # Entries 1 and 3 are the keyword-assignment shapes. Exact length-policy prose bypasses only
    # those assignment screens; independent vendor/high-entropy screens still run so a numeric
    # credential cannot hide inside the numeric length.
    independent = contains_secret(text) or any(
        pattern.search(text) for index, pattern in enumerate(_PIN_CREDENTIAL_SHAPES) if index not in (1, 3)
    )
    if independent or _exact_password_length_policy(text):
        return independent
    return any(pattern.search(text) for index, pattern in enumerate(_PIN_CREDENTIAL_SHAPES) if index in (1, 3))


def clean_pin(text: Any) -> str:
    """One safe line of the user's text, or a PolicyError saying why it cannot be pinned."""
    if not isinstance(text, str):
        raise PolicyError("Write the instruction after /tameru pin.")
    line = " ".join(_CONTROL.sub(" ", text).split())
    if not line:
        raise PolicyError("Write the instruction after /tameru pin.")
    if len(line) > PIN_CHARS:
        raise PolicyError(f"Too long to pin ({PIN_CHARS} characters at most).")
    if _pin_credential_shaped(line):
        raise PolicyError("That looks like it holds a secret, so it is not pinned.")
    if _FRAME.search(line):
        raise PolicyError("That cannot be pinned.")
    return _USER_ASKED.sub("User asked -", line)


class PinState:
    """The pins of one chat, oldest first."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def add(self, text: Any) -> str:
        line = clean_pin(text)
        if line in self.items:
            raise PolicyError("Already pinned.")
        if len(self.items) >= MAX_PINS:
            raise PolicyError(f"{MAX_PINS} pins at most. Unpin one first.")
        if sum(len(p) for p in self.items) + len(line) > TOTAL_CHARS:
            raise PolicyError("The pins are too long together. Unpin one first.")
        self.items.append(line)
        return line

    def drop(self, number: int) -> str:
        if not isinstance(number, int) or isinstance(number, bool):
            raise TypeError(f"number must be int, got {type(number).__name__}")
        if not 1 <= number <= len(self.items):
            raise PolicyError("There is no pin with that number. /tameru pins lists them.")
        return self.items.pop(number - 1)

    def load(self, record: Any) -> str | None:
        """Restore saved pins, checking at most ``RESTORE_CANDIDATES`` rows; return the restoration warning, if one applies."""
        self.items = []
        if not isinstance(record, list):
            return None
        examined = 0
        for text in record:
            if len(self.items) >= MAX_PINS:
                return None
            if examined >= RESTORE_CANDIDATES:
                return f"Only the first {RESTORE_CANDIDATES} saved pin entries were checked; later entries were not restored."
            examined += 1
            try:
                self.add(text)
            except PolicyError:
                continue
        return None


def merge_pins(summary: str, state: PinState | None) -> str:
    """``summary`` with the pins as its one pinned section; unchanged when there are no pins."""
    if not isinstance(summary, str):
        raise TypeError(f"summary must be str, got {type(summary).__name__}")
    if state is not None and not isinstance(state, PinState):
        raise TypeError(f"state must be PinState or None, got {type(state).__name__}")
    if state is None or not state.items:
        return summary
    body = "\n".join(f"{i}. {line}" for i, line in enumerate(state.items, 1))
    section = redact_compaction_text(f"{HEADING}\n{body}\n")
    rest = _SECTION.sub("", summary).rstrip("\n")    # an earlier section (and any repeat) is replaced, never duplicated
    return (rest + "\n\n" if rest else "") + section
