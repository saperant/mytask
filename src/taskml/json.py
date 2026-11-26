# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Saku Rantamäki
"""JSON values (tasks/include/taskml/json.hpp, tasks/src/json.cpp).

`taskml::Json` becomes plain Python data: None, bool, int, float, str, list
(or tuple) and dict (insertion ordered, like Json::set). json_dump() writes
exactly what Json::dump writes and json_parse() accepts exactly what
Json::parse accepts, with the same error messages.

The C++ stores every number as a double. json_parse() returns an int for an
integral value below 2**53 and a float otherwise, as the pybind11 bindings
did. json_dump() writes an int or float the way Json::dump writes the double.
"""

from __future__ import annotations

import math
import re
from typing import Any, Union

Json = Union[None, bool, int, float, str, list, dict]
"""Type alias for the plain data that stands in for taskml::Json."""

__all__ = ["Json", "JsonParseError", "json_dump", "json_parse"]


class JsonParseError(ValueError):
    """Error raised by json_parse on malformed input."""

    def __init__(self, message: str, offset: int):
        super().__init__(message)
        #: Byte offset (in the UTF-8 input) where the error was detected.
        self.offset = offset


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------

_ESC = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
for _c in range(0x20):
    _ESC.setdefault(chr(_c), "\\u%04x" % _c)
_NEEDS_ESC = re.compile(r'["\\\x00-\x1f]')


def _dump_string(s: str) -> str:
    return '"' + _NEEDS_ESC.sub(lambda m: _ESC[m.group()], s) + '"'


def _shortest(d: float) -> str:
    """std::to_chars(double) with no format: the shortest round-trip digits,
    written as fixed or scientific, whichever is shorter (fixed on a tie)."""
    neg = d < 0 or (d == 0 and math.copysign(1.0, d) < 0)
    r = repr(abs(d))
    if "e" in r:
        mant, e = r.split("e")
        exp = int(e)
    else:
        mant, exp = r, 0
    if "." in mant:
        ip, fp = mant.split(".")
    else:
        ip, fp = mant, ""
    digits = ip + fp
    point = len(ip) + exp  # value = 0.digits * 10**point
    stripped = digits.lstrip("0")
    point -= len(digits) - len(stripped)
    digits = stripped.rstrip("0") or "0"
    if digits == "0":
        point = 1
    n = len(digits)
    if point >= n:
        fixed = digits + "0" * (point - n)
    elif point > 0:
        fixed = digits[:point] + "." + digits[point:]
    else:
        fixed = "0." + "0" * (-point) + digits
    x = point - 1
    sci = digits[0] + ("." + digits[1:] if n > 1 else "") + "e" + ("+" if x >= 0 else "-") + "%02d" % abs(x)
    out = fixed if len(fixed) <= len(sci) else sci
    return "-" + out if neg else out


def _dump_number(v: int | float) -> str:
    if isinstance(v, int):
        if abs(v) < 10**15:
            return str(v)
        try:
            v = float(v)
        except OverflowError:  # the C++ double would be +/-inf
            return "null"
    if not math.isfinite(v):  # JSON has no NaN/Infinity
        return "null"
    if v == math.floor(v) and abs(v) < 1e15:
        return str(int(v))
    return _shortest(v)


def _dump(out: list, v: Any, indent: int, depth: int) -> None:
    if v is None:
        out.append("null")
    elif v is True:
        out.append("true")
    elif v is False:
        out.append("false")
    elif isinstance(v, (int, float)):
        out.append(_dump_number(v))
    elif isinstance(v, str):
        out.append(_dump_string(v))
    elif isinstance(v, (list, tuple)):
        if not v:
            out.append("[]")
            return
        out.append("[")
        for i, item in enumerate(v):
            if i:
                out.append(",")
            if indent >= 0:
                out.append("\n" + " " * (indent * (depth + 1)))
            _dump(out, item, indent, depth + 1)
        if indent >= 0:
            out.append("\n" + " " * (indent * depth))
        out.append("]")
    elif isinstance(v, dict):
        if not v:
            out.append("{}")
            return
        out.append("{")
        sep = ":" if indent < 0 else ": "
        for i, (k, item) in enumerate(v.items()):
            if not isinstance(k, str):
                raise TypeError("JSON object keys must be str")
            if i:
                out.append(",")
            if indent >= 0:
                out.append("\n" + " " * (indent * (depth + 1)))
            out.append(_dump_string(k))
            out.append(sep)
            _dump(out, item, indent, depth + 1)
        if indent >= 0:
            out.append("\n" + " " * (indent * depth))
        out.append("}")
    else:
        raise TypeError("value is not JSON serializable: " + repr(v))


def json_dump(value: Any, indent: int | None = -1) -> str:
    """Serialize like Json::dump(indent). indent < 0 (or None) produces compact
    output; otherwise `indent` spaces per level and ": " after keys."""
    if indent is None:
        indent = -1
    out: list = []
    _dump(out, value, indent, 0)
    return "".join(out)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_MAX_DEPTH = 256
_PLAIN = re.compile(rb'[^"\\\x00-\x1f]+')
_WS = re.compile(rb"[ \t\n\r]*")
_ESCAPES = {
    ord('"'): b'"', ord("\\"): b"\\", ord("/"): b"/", ord("b"): b"\b",
    ord("f"): b"\f", ord("n"): b"\n", ord("r"): b"\r", ord("t"): b"\t",
}
_HEX = frozenset(b"0123456789abcdefABCDEF")


class _Parser:
    # The C++ parser works on bytes and reports byte offsets, so this one does too.

    def __init__(self, text: str | bytes):
        self.s = text if isinstance(text, bytes) else text.encode("utf-8", "surrogatepass")
        self.pos = 0

    def fail(self, msg: str):
        raise JsonParseError(msg + " at offset " + str(self.pos), self.pos)

    def skip_ws(self) -> None:
        self.pos = _WS.match(self.s, self.pos).end()

    def document(self) -> Any:
        self.skip_ws()
        v = self.value(0)
        self.skip_ws()
        if self.pos != len(self.s):
            self.fail("unexpected trailing characters")
        return v

    def value(self, depth: int) -> Any:
        if depth > _MAX_DEPTH:
            self.fail("maximum nesting depth exceeded")
        s = self.s
        if self.pos >= len(s):
            self.fail("unexpected end of input")
        c = s[self.pos]
        if c == 0x7B:  # {
            return self.obj(depth)
        if c == 0x5B:  # [
            return self.arr(depth)
        if c == 0x22:  # "
            return self.string()
        if c == 0x74 and s.startswith(b"true", self.pos):
            self.pos += 4
            return True
        if c == 0x66 and s.startswith(b"false", self.pos):
            self.pos += 5
            return False
        if c == 0x6E and s.startswith(b"null", self.pos):
            self.pos += 4
            return None
        if c == 0x2D or 0x30 <= c <= 0x39:
            return self.number()
        # PORT: the C++ quotes the single byte, which is half a character when it is not
        # ASCII; a str cannot hold that, so the byte is left out (the C++ text decoded
        # with errors="ignore").
        self.fail("unexpected character '" + (chr(c) if c < 0x80 else "") + "'")

    def obj(self, depth: int) -> dict:
        s = self.s
        self.pos += 1
        out: dict = {}
        self.skip_ws()
        if self.pos < len(s) and s[self.pos] == 0x7D:
            self.pos += 1
            return out
        while True:
            self.skip_ws()
            if self.pos >= len(s) or s[self.pos] != 0x22:
                self.fail("expected string key")
            key = self.string()
            self.skip_ws()
            if self.pos >= len(s) or s[self.pos] != 0x3A:
                self.fail("expected ':'")
            self.pos += 1
            self.skip_ws()
            # Duplicate keys: last one wins (like JSON.parse), in the first one's place.
            out[key] = self.value(depth + 1)
            self.skip_ws()
            if self.pos >= len(s):
                self.fail("unterminated object")
            if s[self.pos] == 0x2C:
                self.pos += 1
                continue
            if s[self.pos] == 0x7D:
                self.pos += 1
                return out
            self.fail("expected ',' or '}'")

    def arr(self, depth: int) -> list:
        s = self.s
        self.pos += 1
        out: list = []
        self.skip_ws()
        if self.pos < len(s) and s[self.pos] == 0x5D:
            self.pos += 1
            return out
        while True:
            self.skip_ws()
            out.append(self.value(depth + 1))
            self.skip_ws()
            if self.pos >= len(s):
                self.fail("unterminated array")
            if s[self.pos] == 0x2C:
                self.pos += 1
                continue
            if s[self.pos] == 0x5D:
                self.pos += 1
                return out
            self.fail("expected ',' or ']'")

    def hex4(self) -> int:
        s = self.s
        if self.pos + 4 > len(s):
            self.fail("truncated \\u escape")
        v = 0
        for _ in range(4):
            c = s[self.pos]
            self.pos += 1
            if c not in _HEX:
                self.fail("invalid \\u escape")
            v = (v << 4) | int(chr(c), 16)
        return v

    def string(self) -> str:
        s = self.s
        self.pos += 1
        out = bytearray()
        while True:
            m = _PLAIN.match(s, self.pos)
            if m:
                out += m.group()
                self.pos = m.end()
            if self.pos >= len(s):
                self.fail("unterminated string")
            c = s[self.pos]
            self.pos += 1
            if c == 0x22:
                return out.decode("utf-8", "surrogatepass")
            if c < 0x20:
                self.fail("control character in string")
            # c is a backslash
            if self.pos >= len(s):
                self.fail("unterminated string")
            e = s[self.pos]
            self.pos += 1
            if e in _ESCAPES:
                out += _ESCAPES[e]
            elif e == 0x75:  # u
                cp = self.hex4()
                if 0xD800 <= cp <= 0xDBFF:
                    if s[self.pos:self.pos + 2] != b"\\u":
                        self.fail("unpaired surrogate")
                    self.pos += 2
                    lo = self.hex4()
                    if lo < 0xDC00 or lo > 0xDFFF:
                        self.fail("invalid surrogate pair")
                    cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00)
                elif 0xDC00 <= cp <= 0xDFFF:
                    self.fail("unpaired surrogate")
                out += chr(cp).encode("utf-8")
            else:
                # PORT: as in value(), a non-ASCII byte is left out of the message.
                self.fail("invalid escape '\\" + (chr(e) if e < 0x80 else "") + "'")

    def number(self) -> int | float:
        s = self.s
        n = len(s)
        start = self.pos
        if s[self.pos] == 0x2D:
            self.pos += 1
        if self.pos >= n:
            self.fail("invalid number")
        if s[self.pos] == 0x30:
            self.pos += 1
        elif 0x31 <= s[self.pos] <= 0x39:
            while self.pos < n and 0x30 <= s[self.pos] <= 0x39:
                self.pos += 1
        else:
            self.fail("invalid number")
        if self.pos < n and s[self.pos] == 0x2E:
            self.pos += 1
            if self.pos >= n or not 0x30 <= s[self.pos] <= 0x39:
                self.fail("invalid number")
            while self.pos < n and 0x30 <= s[self.pos] <= 0x39:
                self.pos += 1
        if self.pos < n and s[self.pos] in (0x65, 0x45):
            self.pos += 1
            if self.pos < n and s[self.pos] in (0x2B, 0x2D):
                self.pos += 1
            if self.pos >= n or not 0x30 <= s[self.pos] <= 0x39:
                self.fail("invalid number")
            while self.pos < n and 0x30 <= s[self.pos] <= 0x39:
                self.pos += 1
        # Overflow -> +/-inf, underflow -> 0 (strtod semantics), as float() does.
        d = float(s[start:self.pos])
        if math.isfinite(d) and d == math.floor(d) and abs(d) < 9007199254740992.0:
            return int(d)
        return d


def json_parse(text: str | bytes) -> Any:
    """Parse a JSON text like Json::parse. Raises JsonParseError (a ValueError)."""
    return _Parser(text).document()
