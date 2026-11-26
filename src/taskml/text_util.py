# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Saku Rantamäki
"""Internal text helpers shared by the parser and serializer (tasks/src/text_util.hpp).

The C++ works on UTF-8 bytes; these work on Python str. Every helper here only
splits at ASCII characters, so the results are the same string. A verification
marker is three bytes in C++ and one character here.
"""

from __future__ import annotations

# The verification markers.
CHECK = "✓"  # ✓
HEAVY_CHECK = "✔"  # ✔
BALLOT_X = "✗"  # ✗
HEAVY_BALLOT_X = "✘"  # ✘
CIRCLE = "○"  # ○

_IDENT = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_DIGITS = frozenset("0123456789")
_ESCAPABLE = frozenset("#@~!^[(\\" + CHECK + BALLOT_X + CIRCLE)


def is_space(c: str) -> bool:
    return c == " " or c == "\t"


def is_ident_char(c: str) -> bool:
    """Identifier characters used by tags, assignees, ids, directive and view
    names: [A-Za-z0-9_-]."""
    return c in _IDENT


def is_digit(c: str) -> bool:
    return c in _DIGITS


def trim(s: str) -> str:
    return s.strip(" \t")


def escapable_len(s: str, i: int = 0) -> int:
    """Length of the escapable sequence starting at s[i], or 0 if s[i] is not a
    character that may follow a backslash.
    Escapable: # @ ~ ! ^ [ ( \\ ✓ ✗ ○"""
    return 1 if i < len(s) and s[i] in _ESCAPABLE else 0


def unescape(s: str) -> str:
    """Remove backslash escapes: "\\#" -> "#". A backslash not followed by an
    escapable character is kept literally."""
    if "\\" not in s:
        return s
    out = []
    i = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n and s[i + 1] in _ESCAPABLE:
            out.append(s[i + 1])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def escape(s: str, tokens: bool) -> str:
    """Escape backslashes that would otherwise be read as escape sequences.
    When `tokens` is true, also escape inline-token sigils (# @ ~ ! ^) that
    start a word, so they are not parsed as metadata tokens."""
    out = []
    n = len(s)
    for i, c in enumerate(s):
        if c == "\\" and i + 1 < n and s[i + 1] in _ESCAPABLE:
            out.append("\\\\")
            continue
        if tokens and c in "#@~!^" and (i == 0 or is_space(s[i - 1])):
            out.append("\\")
        out.append(c)
    return "".join(out)


def unquote(s: str) -> str:
    """Strip one pair of matching surrounding quotes ("..." or '...')."""
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    return s


def byte_len(s: str) -> int:
    """Length of s in UTF-8 bytes (the C++ columns are byte columns)."""
    return len(s) if s.isascii() else len(s.encode("utf-8", "surrogatepass"))
