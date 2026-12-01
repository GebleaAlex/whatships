"""Text from a repository, made safe to show.

Commit subjects, author names, branch names and paths are written by whoever can push. A report
that prints them as they are lets them clear a terminal, reorder a line with a bidi override, or
hide text in characters nobody sees. Those characters are taken out before anything is written.
"""

from __future__ import annotations

import copy
import re
from dataclasses import fields, is_dataclass
from typing import Any, TypeVar

# C0 and C1 controls (tab and newline are dealt with by the caller), bidi controls, zero-width and
# other invisible characters, and the "tag" block that can smuggle ASCII nobody sees.
_UNSAFE = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff\ufff9-\ufffb"
    "\U000e0000-\U000e007f]"
)

T = TypeVar("T")


def clean(value: str) -> str:
    """``value`` without control, bidi and invisible characters."""
    return _UNSAFE.sub("", value)


def escaped(document: str) -> str:
    """A JSON document with those characters written as ``\\uXXXX``: the same data, and safe to print."""

    def write(found: re.Match[str]) -> str:
        code = ord(found.group(0))
        if code > 0xFFFF:  # outside the basic plane JSON writes a pair
            code -= 0x10000
            return f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}"
        return f"\\u{code:04x}"

    return _UNSAFE.sub(write, document)


def one_line(value: str) -> str:
    """``value`` cleaned and on a single line, for a place where a line break would start a new entry."""
    return " ".join(clean(value).split()) if ("\n" in value or "\t" in value or "\r" in value) else clean(value)


def scrubbed(report: T) -> T:
    """A copy of ``report`` with every piece of text cleaned and on one line."""
    cleaned: T = _scrub(copy.deepcopy(report))
    return cleaned


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return one_line(value)
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub(item) for item in value)
    if isinstance(value, dict):
        return {_scrub(key): _scrub(item) for key, item in value.items()}
    if isinstance(value, set):
        return {_scrub(item) for item in value}
    if is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            setattr(value, item.name, _scrub(getattr(value, item.name)))
    return value
