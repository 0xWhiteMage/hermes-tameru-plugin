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
import unicodedata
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
# Invisible/default-ignorable ranges that are not reliably classified as format controls. These characters can carry
# text a model reads while rendering no visible glyph; pins are privileged user instructions, so hidden paste-in text
# is not acceptable there.
_HIDDEN_RANGES = (
    (0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x3164, 0x3164),
    (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_HIDDEN_REFUSAL = "That line holds invisible characters that the model could read but you would not see, so it was not pinned."


def _hidden_character(char: str) -> bool:
    codepoint = ord(char)
    return unicodedata.category(char) == "Cf" or any(first <= codepoint <= last for first, last in _HIDDEN_RANGES)


def _without_hidden(text: Any) -> Any:
    """Stored text minus invisible characters; non-strings pass through for the usual type refusal."""
    if not isinstance(text, str):
        return text
    return "".join(char for char in text if not _hidden_character(char))


_USER_ASKED = re.compile(r"\bUser\s+asked\s*:", re.IGNORECASE)
_FRAME = re.compile(r"</?\s*tameru", re.IGNORECASE)
_SECTION = re.compile(rf"^{re.escape(HEADING)}[^\n]*(?:\n|\Z).*?(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def clean_pin(text: Any) -> str:
    """One safe line of the user's text, or a PolicyError saying why it cannot be pinned."""
    if not isinstance(text, str):
        raise PolicyError("Write the instruction after /tameru pin.")
    if any(_hidden_character(char) for char in text):
        raise PolicyError(_HIDDEN_REFUSAL)
    line = " ".join(_CONTROL.sub(" ", text).split())
    if not line:
        raise PolicyError("Write the instruction after /tameru pin.")
    if len(line) > PIN_CHARS:
        raise PolicyError(f"Too long to pin ({PIN_CHARS} characters at most).")
    if contains_secret(line):
        raise PolicyError("That looks like it holds a secret, so it is not pinned.")
    if _FRAME.search(line):
        raise PolicyError("That cannot be pinned.")
    return _USER_ASKED.sub("User asked -", line)


class PinState:
    """The active pins of one chat, oldest first, plus legacy hidden rows held for an explicit migration decision."""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.held: list[str] = []
        self._order: list[tuple[str, object]] = []

    def copy(self) -> "PinState":
        """A mutable snapshot with the same active, held and original-order rows."""
        out = PinState()
        out.items = list(self.items)
        out.held = list(self.held)
        out._order = list(self._order)
        return out

    def adopt(self, other: "PinState") -> None:
        """Replace this state with ``other`` while keeping this object's identity."""
        self.items = list(other.items)
        self.held = list(other.held)
        self._order = list(other._order)

    def add(self, text: Any) -> str:
        line = clean_pin(text)
        if line in self.items:
            raise PolicyError("Already pinned.")
        if len(self.items) + len(self.held) >= MAX_PINS:
            raise PolicyError(f"{MAX_PINS} pins at most. Unpin one first.")
        if sum(len(p) for p in self.items) + sum(len(p) for p in self.held) + len(line) > TOTAL_CHARS:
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
        """Restore saved pins, checking at most ``RESTORE_CANDIDATES`` rows; hidden rows stay inactive in ``held``."""
        self.items = []
        self.held = []
        self._order = []
        if not isinstance(record, list):
            return None
        examined = 0
        for text in record:
            if len(self.items) + len(self.held) >= MAX_PINS:
                return None
            if examined >= RESTORE_CANDIDATES:
                return f"Only the first {RESTORE_CANDIDATES} saved pin entries were checked; later entries were not restored."
            examined += 1
            if isinstance(text, str) and any(_hidden_character(char) for char in text):
                self._order.append(("held", len(self.held)))
                self.held.append(text)
                continue
            try:
                line = self.add(text)
            except PolicyError:
                continue
            self._order.append(("active", line))
        return None

    def durable_items(self) -> list[str]:
        """The rows to persist now: active pins plus held rows in their original text until the user decides."""
        if not self.held:
            return list(self.items)
        result: list[str] = []
        held_done: set[int] = set()
        for kind, key in self._order:
            if kind == "active" and key in self.items and key not in result:
                result.append(key)
            elif kind == "held" and isinstance(key, int) and key not in held_done and key < len(self.held):
                result.append(self.held[key])
                held_done.add(key)
        for index, text in enumerate(self.held):
            if index not in held_done:
                result.append(text)
        for text in self.items:
            if text not in result:
                result.append(text)
        return result

    def migration_plan(self) -> dict[str, Any]:
        """What ``migrate_held`` would keep, without changing anything."""
        trial = PinState()
        migrated = 0
        migrated_items: list[str] = []
        dropped = 0
        active = set(self.items)
        order = self._order or [("active", text) for text in self.items] + [("held", index) for index in range(len(self.held))]
        held_done: set[int] = set()
        for kind, key in order:
            if kind == "active":
                if key in active:
                    try:
                        trial.add(key)
                    except PolicyError:
                        pass
                continue
            if not isinstance(key, int) or key in held_done or key >= len(self.held):
                continue
            held_done.add(key)
            try:
                visible = _without_hidden(self.held[key])
                trial.add(visible)
                migrated += 1
                migrated_items.append(clean_pin(visible))
            except PolicyError:
                dropped += 1
        for index, text in enumerate(self.held):
            if index in held_done:
                continue
            try:
                visible = _without_hidden(text)
                trial.add(visible)
                migrated += 1
                migrated_items.append(clean_pin(visible))
            except PolicyError:
                dropped += 1
        for text in self.items:
            if text not in trial.items:
                try:
                    trial.add(text)
                except PolicyError:
                    pass
        return {"items": list(trial.items), "migrated": migrated, "migrated_items": migrated_items, "dropped": dropped, "held": len(self.held)}

    def migrate_held(self) -> dict[str, Any]:
        """Apply the explicit hidden-text migration chosen by the user and return what changed."""
        plan = self.migration_plan()
        self.items = list(plan["items"])
        self.held = []
        self._order = []
        return plan

    def discard_held(self) -> int:
        """Drop held rows after the user explicitly chooses not to migrate them."""
        count = len(self.held)
        self.held = []
        self._order = []
        return count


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
