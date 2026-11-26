"""Small helpers shared by the tool.

Whitespace, letters and digits are ASCII only, as the taskml model treats
them; text that is not valid UTF-8 passes through with surrogateescape, so
files written by other tools round-trip.
"""

from __future__ import annotations

import math
import os
import time
from datetime import datetime
from pathlib import Path

__all__ = [
    "MytaskError",
    "read_file",
    "try_read_file",
    "write_file_atomic",
    "trim",
    "lower",
    "starts_with",
    "contains_ci",
    "split_lines",
    "normalize_handle",
    "slug",
    "first_line",
    "flat_text",
    "normalize_estimate",
    "iso_timestamp",
    "parse_date_days",
    "is_alnum",
]


class MytaskError(RuntimeError):
    """What every helper raises when it cannot do what was asked."""


# ---------------------------------------------------------------------------
# Character classes of the "C" locale
# ---------------------------------------------------------------------------

_SPACE = " \t\n\v\f\r"
_DIGITS = "0123456789"
_ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ALNUM = _ALPHA + _DIGITS
_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

# Files may hold bytes that are not UTF-8: surrogateescape keeps them, so they round-trip.
_ERRORS = "surrogateescape"


def is_alnum(c: str) -> bool:
    """std::isalnum in the C locale (ASCII letters and digits)."""
    return len(c) == 1 and c in _ALNUM


def _b(s: str) -> bytes:
    return s.encode("utf-8", _ERRORS)


def _s(b: bytes) -> str:
    return b.decode("utf-8", _ERRORS)


def _boundary(b: bytes, cut: int) -> int:
    """`cut`, stepped back to the start of a UTF-8 character."""
    cut = min(cut, len(b))
    while 0 < cut < len(b) and (b[cut] & 0xC0) == 0x80:
        cut -= 1
    return cut


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def read_file(path: str | os.PathLike) -> str:
    """Read a whole file; raises MytaskError when it cannot be read."""
    content = try_read_file(path)
    if content is None:
        raise MytaskError("cannot read " + str(path))
    return content


def try_read_file(path: str | os.PathLike) -> str | None:
    """Read a whole file; None when it does not exist or cannot be read."""
    try:
        with open(path, encoding="utf-8", errors=_ERRORS, newline="") as f:
            return f.read()
    except OSError:
        return None


def write_file_atomic(path: str | os.PathLike, content: str) -> None:
    """Write through a temporary file and rename, so readers never see half a file."""
    path = Path(path)
    if str(path.parent) not in ("", "."):
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp-" + str(os.getpid()))
    try:
        f = open(tmp, "w", encoding="utf-8", errors=_ERRORS, newline="")
    except OSError:
        raise MytaskError("cannot write " + str(tmp)) from None
    try:
        with f:
            f.write(content)
    except OSError:
        raise MytaskError("cannot write " + str(tmp)) from None
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Strings
# ---------------------------------------------------------------------------


def trim(s: str) -> str:
    """Strip C-locale whitespace (space, \\t, \\n, \\v, \\f, \\r) from both ends."""
    return s.strip(_SPACE)


def lower(s: str) -> str:
    """ASCII lower case."""
    return s.translate(_LOWER)


def starts_with(s: str, prefix: str) -> bool:
    return s.startswith(prefix)


def contains_ci(haystack: str, needle: str) -> bool:
    return lower(needle) in lower(haystack)


def split_lines(text: str) -> list[str]:
    """Lines split at \\n, a trailing \\r dropped; no last empty line after a final \\n."""
    out: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = text.find("\n", start)
        if end == -1:
            end = n
        line = text[start:end]
        if line.endswith("\r"):
            line = line[:-1]
        out.append(line)
        start = end + 1
    return out


def normalize_handle(handle: str) -> str:
    """ "@Developer" / "developer" -> "developer"."""
    handle = trim(handle)
    if handle.startswith("@"):
        handle = handle[1:]
    return lower(handle)


def slug(text: str, max: int = 40) -> str:
    """ "Build the API!" -> "build-the-api" (at most `max` characters)."""
    out: list[str] = []
    for c in text:
        if c in _ALNUM:
            out.append(c.translate(_LOWER))
        elif out and out[-1] != "-":
            out.append("-")
        if len(out) > max:
            # Cut at the last word boundary rather than mid-word.
            s = "".join(out)
            dash = s.rfind("-", 0, max + 1)
            s = s[: dash if dash != -1 and dash >= max // 2 else max]
            out = list(s)
            break
    s = "".join(out).rstrip("-")
    return s if s else "task"


def flat_text(text: str, max: int) -> str:
    """The whole text on one line, its lines joined with spaces, cut at
    `max` with " [...]": for a note, which is one line, when the first line
    is not enough."""
    out = ""
    for line in split_lines(text):
        t = trim(line)
        if t:
            out += ("" if not out else " ") + t
    b = _b(out)
    if len(b) > max:
        out = _s(b[: _boundary(b, max)]) + " [...]"
    return out


def first_line(text: str, max: int = 200) -> str:
    """The first line of `text`, trimmed, cut at a word boundary to `max` characters."""
    text = trim(text)
    nl = text.find("\n")
    out = trim(text if nl == -1 else text[:nl])
    b = _b(out)
    if len(b) > max:
        cut = b.rfind(b" ", 0, max + 1)
        cut = _boundary(b, max) if cut == -1 or cut < max // 2 else cut
        out = _s(b[:cut]) + "..."
    return out


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def _time_t(t: datetime | float | None) -> int:
    if t is None:
        t = time.time()
    elif isinstance(t, datetime):
        t = t.timestamp()
    return math.trunc(t)


def iso_timestamp(t: datetime | float | None = None) -> str:
    """2026-11-06T14:03:22Z (`t`: a datetime or seconds since the epoch; default now)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_time_t(t)))


def _days_from_civil(y: int, m: int, d: int) -> int:
    # Howard Hinnant's days_from_civil.
    y -= 1 if m <= 2 else 0
    era = y // 400 if y >= 0 else -((399 - y) // 400)
    yoe = y - era * 400
    doy = (153 * (m - 3 if m > 2 else m + 9) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def parse_date_days(date: str) -> int | None:
    """Days since 1970-01-01 for "YYYY-MM-DD", None when malformed."""
    if len(date) != 10 or date[4] != "-" or date[7] != "-":
        return None
    for i in (0, 1, 2, 3, 5, 6, 8, 9):
        if date[i] not in _DIGITS:
            return None
    y = int(date[0:4])
    m = int(date[5:7])
    d = int(date[8:10])
    if m < 1 or m > 12 or d < 1 or d > 31:
        return None
    return _days_from_civil(y, m, d)


# ---------------------------------------------------------------------------
# Estimates
# ---------------------------------------------------------------------------


def _atof(num: str) -> float:
    """A longest leading number of a string of digits and dots, 0 when none."""
    i = 0
    n = len(num)
    while i < n and num[i] in _DIGITS:
        i += 1
    int_digits = i
    j = i
    if j < n and num[j] == ".":
        j += 1
        while j < n and num[j] in _DIGITS:
            j += 1
    if int_digits == 0 and j - i <= 1:
        return 0.0
    return float(num[:j])


def normalize_estimate(e: str) -> str:
    """An estimate as TaskML writes it (whole hours, days or weeks): "1h30m" and
    "90m" -> "2h", "1.5h" -> "2h", "3 hours" -> "3h", "2d" -> "2d"; "" when it is
    not an estimate."""
    e = lower(trim(e))
    if e.startswith("~"):
        e = e[1:]
    hours = 0.0
    any_ = False
    i = 0
    n = len(e)
    while i < n:
        while i < n and e[i] == " ":
            i += 1
        j = i
        while j < n and (e[j] in _DIGITS or e[j] == "." or e[j] == ","):
            j += 1
        if j == i:
            break
        v = _atof(e[i:j].replace(",", "."))
        while j < n and e[j] == " ":
            j += 1
        k = j
        while k < n and e[k] in _ALPHA:
            k += 1
        unit = e[j:k]
        if unit in ("d", "day", "days"):
            if not any_ and k >= n and v == int(v):
                return str(int(v)) + "d"
            hours += v * 8
        elif unit in ("w", "wk", "week", "weeks"):
            if not any_ and k >= n and v == int(v):
                return str(int(v)) + "w"
            hours += v * 40
        elif unit in ("m", "min", "mins", "minute", "minutes"):
            hours += v / 60
        elif unit in ("", "h", "hr", "hrs", "hour", "hours"):
            hours += v
        else:
            return ""
        any_ = True
        i = k
    if not any_ or hours <= 0:
        return ""
    h = int(hours)
    if hours > float(h) + 1e-9:
        h += 1
    return str(h) + "h"
