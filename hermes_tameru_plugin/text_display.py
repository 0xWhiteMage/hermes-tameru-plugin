"""Visible rendering for hidden Unicode and terminal-control characters."""
from __future__ import annotations

import unicodedata

_SHOWN_OPEN = "\u27e6"
_DEFAULT_IGNORABLE = (
    (0x00ad, 0x00ad), (0x034f, 0x034f), (0x061c, 0x061c),
    (0x115f, 0x1160), (0x17b4, 0x17b5), (0x180b, 0x180e),
    (0x200b, 0x200f), (0x202a, 0x202e), (0x2060, 0x206f),
    (0x3164, 0x3164), (0xfe00, 0xfe0f), (0xfeff, 0xfeff),
    (0xffa0, 0xffa0), (0xfff0, 0xfff8), (0x1bca0, 0x1bca3),
    (0x1d173, 0x1d17a), (0xe0100, 0xe01ef), (0xe0000, 0xe0fff),
)


def _in_ranges(point: int, ranges) -> bool:
    return any(start <= point <= end for start, end in ranges)


def _shown_marker(char: str) -> str:
    return f"{_SHOWN_OPEN}U+{ord(char):04X}\u27e7"


def _hidden_display_char(char: str) -> bool:
    point = ord(char)
    return ((point < 32 and char not in "\n\t") or 0x7f <= point < 0xa0
            or point in (0x2028, 0x2029)
            or 0xd800 <= point <= 0xdfff or unicodedata.category(char) == "Cf"
            or _in_ranges(point, _DEFAULT_IGNORABLE))


def display_text(value: str) -> str:
    """Make terminal/control formatting visible; the stored original remains untouched."""
    if not isinstance(value, str):
        raise TypeError(f"value must be str, got {type(value).__name__}")
    return "".join(_shown_marker(ch) if ch == _SHOWN_OPEN or _hidden_display_char(ch) else ch for ch in value)
