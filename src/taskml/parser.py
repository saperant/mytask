# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Saku Rantamäki
"""TaskML parser (tasks/src/parser.cpp).

TaskML is line oriented, so the parser classifies each physical line and
uses an indentation stack to build the task hierarchy. Inline task
metadata (#p0 ~4h @alice #tag !2026-01-01 ^id) is scanned per line.

The C++ scans UTF-8 bytes; this scans characters. Every test the C++ makes
is on an ASCII byte, so the results are the same; where a C++ check relies on
byte positions (a status marker "[x]" must be three bytes) the character
checks below say so. Diagnostic columns are byte columns, as in the C++.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .json import JsonParseError, json_parse
from .model import (
    AgentContext,
    Comment,
    CriterionStatus,
    Criterion,
    Diagnostic,
    Dialect,
    Document,
    ErrorCode,
    Handoff,
    Include,
    Section,
    Severity,
    Task,
    TaskMLError,
    TaskStatus,
    ViewConfig,
    _STANDARD_DIRECTIVES,
    _STANDARD_VIEWS,
    to_dialect,
)
from .text_util import (
    BALLOT_X,
    CHECK,
    CIRCLE,
    HEAVY_BALLOT_X,
    HEAVY_CHECK,
    byte_len,
    escapable_len,
    is_digit,
    is_ident_char,
    is_space,
    trim,
    unescape,
    unquote,
)

TAB_WIDTH = 4


@dataclass
class ParseOptions:
    #: Surface syntax; see Dialect.
    dialect: Dialect = Dialect.TASKML
    #: Strict mode reports token-order violations (E305) as warnings.
    strict: bool = False
    #: When false, directives that are neither standard nor "x-" prefixed
    #: are reported as warnings (E300).
    allow_unknown_directives: bool = True
    #: Maximum task nesting depth (top-level tasks are depth 1). Deeper
    #: tasks are reported as errors (E205) and dropped.
    max_depth: int = 64


@dataclass
class ParseResult:
    document: Document = field(default_factory=Document)
    errors: list[Diagnostic] = field(default_factory=list)
    warnings: list[Diagnostic] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def __bool__(self) -> bool:
        return not self.errors

    def __repr__(self) -> str:
        return ("ParseResult(ok=" + ("True" if self.ok else "False") + ", errors=" + str(len(self.errors))
                + ", warnings=" + str(len(self.warnings)) + ")")


class _Line:
    __slots__ = ("number", "indent", "content_column", "raw", "content")

    def __init__(self, number: int, indent: int, content_column: int, raw: str, content: str):
        self.number = number  # 1-based
        self.indent = indent  # indentation width (tab = 4 columns)
        self.content_column = content_column  # 1-based byte column of the first content char
        self.raw = raw  # the full line without terminator
        self.content = content  # the line without indentation / trailing ws

    def with_content(self, content: str, content_column: int) -> "_Line":
        return _Line(self.number, self.indent, content_column, self.raw, content)


def _split_lines(text: str) -> list[_Line]:
    """Split into lines, accepting \\n, \\r\\n and \\r terminators."""
    if text.startswith("﻿"):  # UTF-8 BOM
        text = text[1:]
    lines: list[_Line] = []
    number = 1
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        i = 0
        indent = 0
        n = len(raw)
        while i < n and (raw[i] == " " or raw[i] == "\t"):
            indent += TAB_WIDTH if raw[i] == "\t" else 1
            i += 1
        lines.append(_Line(number, indent, i + 1, raw, raw[i:].rstrip(" \t")))
        number += 1
    # The text after the last terminator is a line only when it is not empty.
    if lines and lines[-1].raw == "":
        lines.pop()
    return lines


_STATUS_MARKERS = {
    " ": TaskStatus.PENDING, "~": TaskStatus.IN_PROGRESS, "x": TaskStatus.COMPLETED,
    "X": TaskStatus.COMPLETED, "!": TaskStatus.BLOCKED, "-": TaskStatus.CANCELLED, "?": TaskStatus.REVIEW,
}
_BARE = {
    CHECK: CriterionStatus.VERIFIED, HEAVY_CHECK: CriterionStatus.VERIFIED,
    BALLOT_X: CriterionStatus.FAILED, HEAVY_BALLOT_X: CriterionStatus.FAILED,
    CIRCLE: CriterionStatus.PENDING,
}
_ASCII_CRIT = {" ": CriterionStatus.PENDING, "x": CriterionStatus.VERIFIED, "X": CriterionStatus.VERIFIED,
               "!": CriterionStatus.FAILED}


def _status_from_marker(c: str) -> TaskStatus | None:
    return _STATUS_MARKERS.get(c)


def _bracketed(c: str) -> bool:
    """c[0] == '[' and c[2] == ']' in bytes: the character between is one byte."""
    return len(c) >= 3 and c[0] == "[" and c[2] == "]" and c[1] < "\x80"


def _match_criterion(s: str) -> tuple[CriterionStatus, int] | None:
    """The criterion status and the length of the marker (bare or bracketed)
    if `s` starts with a verification marker."""
    if not s:
        return None
    st = _BARE.get(s[0])
    if st is not None:
        return st, 1
    # ASCII forms, easy to type: ( ) pending, (x) verified, (!) failed.
    if len(s) >= 3 and s[0] == "(" and s[2] == ")" and (len(s) == 3 or is_space(s[3])):
        st = _ASCII_CRIT.get(s[1])
        if st is not None:
            return st, 3
    if len(s) >= 3 and s[0] == "[" and s[2] == "]":
        st = _BARE.get(s[1])
        if st is not None:
            return st, 3
    return None


_DAYS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


def _is_valid_date(d: str) -> bool:
    # d has the shape DDDD-DD-DD
    y = int(d[0:4])
    m = int(d[5:7])
    day = int(d[8:10])
    if m < 1 or m > 12 or day < 1:
        return False
    mx = _DAYS[m - 1]
    if m == 2 and ((y % 4 == 0 and y % 100 != 0) or y % 400 == 0):
        mx = 29
    return day <= mx


# Canonical token order for strict mode (E305).
_DESCRIPTION, _PRIORITY, _ESTIMATE, _ASSIGNEE, _TAG, _DUE, _ID = range(7)
_TOKEN_NAMES = ("description", "priority", "estimate", "assignee", "tag", "due date", "task ID")

_UNKNOWN_DIRECTIVE_HINT = ("Standard directives: @project, @sprint, @version, @author, @created, "
                           "@updated, @agent, @agent-id; custom directives use the @x- prefix")
_VIEW_HINT = "Valid views: list, kanban, tree, timeline, table, graph, summary"
_ESTIMATE_HINT = "Use ~Nh for hours or ~Nd for days (e.g., ~4h, ~2d)"
_DATE_HINT = "Use ISO 8601 format: !YYYY-MM-DD (e.g., !2026-01-15)"

_NONE, _CONTEXT, _HANDOFF = range(3)
_FM_UNSEEN, _FM_OPEN, _FM_DONE = range(3)


class _Frame:
    __slots__ = ("indent", "task", "child_indent")

    def __init__(self, indent: int, task: Task):
        self.indent = indent
        self.task = task
        self.child_indent = -1  # indentation established by the first child


class _NoteRef:
    __slots__ = ("task", "indent")

    def __init__(self, task: Task | None = None, indent: int = 0):
        self.task = task
        self.indent = indent


_NO_NOTE = _NoteRef()


def _list_marker(c: str) -> int:
    """Length of the list marker at the start of `c` ("-", "*", "+", "1.", "1)"),
    or 0 when `c` is not a list item. The marker must be followed by
    whitespace or end the line."""
    n = 0
    if c and c[0] in "-*+":
        n = 1
    else:
        while n < len(c) and n < 9 and "0" <= c[n] <= "9":
            n += 1
        if n == 0 or n >= len(c) or (c[n] != "." and c[n] != ")"):
            return 0
        n += 1
    if n < len(c) and not is_space(c[n]):
        return 0
    return n


def _is_thematic_break(c: str) -> bool:
    """"---", "***", "___", "- - -" ..."""
    if not c or c[0] not in "-*_":
        return False
    count = 0
    for ch in c:
        if ch == c[0]:
            count += 1
        elif not is_space(ch):
            return False
    return count >= 3


class _Parser:
    def __init__(self, text: str, options: ParseOptions):
        self.text = text
        self.opts = options
        self.result = ParseResult()
        self.doc = self.result.document
        self.stack: list[_Frame] = []
        self.current_section = False
        # The most recent note line (for nested notes / continuation lines).
        # Cleared by every other kind of line.
        self.last_note = _NO_NOTE
        self.block = _NONE
        self.block_start_line = 0
        self.block_lines: list[_Line] = []
        # Markdown state
        self.front_matter = _FM_UNSEEN
        self.fence_char = ""  # ` or ~ while inside a fenced code block
        self.fence_len = 0
        self.in_html_comment = False

    def run(self) -> ParseResult:
        lines = _split_lines(self.text)
        doc = self.doc
        if to_dialect(self.opts.dialect) == Dialect.MARKDOWN:
            for line in lines:
                self.handle_markdown_line(line)
            if self.front_matter == _FM_OPEN:
                self.error(ErrorCode.EXPECTED_FENCE_END, 1, 1, "Unterminated front matter: expected ---",
                           "Close the front matter with --- on its own line")
            v = doc.directives.get("version")
            if v is not None:
                doc.version = v
            return self.result
        for line in lines:
            if self.block != _NONE:
                self.handle_block_line(line)
                continue
            self.handle_line(line)
        if self.block != _NONE:
            self.error(ErrorCode.EXPECTED_FENCE_END, self.block_start_line, 1,
                       "Unterminated ---" + ("context" if self.block == _CONTEXT else "handoff")
                       + " block: expected fence end ---",
                       "Close the block with --- on its own line")
            self.finish_block()
        v = doc.directives.get("version")
        if v is not None:
            doc.version = v
        return self.result

    # ----- diagnostics -----

    def report(self, sev: Severity, code: ErrorCode, line: int, column: int, msg: str, suggestion: str = "") -> None:
        d = Diagnostic(code, sev, line, column, msg, suggestion)
        (self.result.errors if sev == Severity.ERROR else self.result.warnings).append(d)

    def error(self, code, line, column, msg, suggestion=""):
        self.report(Severity.ERROR, code, line, column, msg, suggestion)

    def warn(self, code, line, column, msg, suggestion=""):
        self.report(Severity.WARNING, code, line, column, msg, suggestion)

    # ----- structure -----

    def root_tasks(self) -> list[Task]:
        return self.doc.sections[-1].tasks if self.current_section else self.doc.tasks

    def owner_for(self, line: _Line, check_consistency: bool = True) -> _Frame | None:
        """Pops the indentation stack down to the frame that owns a line with the
        given indentation; returns it (or None for top level). When
        `check_consistency` is set, a sibling with a different indentation than
        its earlier siblings is reported (E101)."""
        stack = self.stack
        while stack and stack[-1].indent >= line.indent:
            stack.pop()
        if not stack:
            return None
        parent = stack[-1]
        if check_consistency:
            if parent.child_indent < 0:
                parent.child_indent = line.indent
            elif parent.child_indent != line.indent:
                self.error(ErrorCode.INCONSISTENT_INDENTATION, line.number, line.content_column,
                           "Inconsistent indentation: expected " + str(parent.child_indent)
                           + " spaces, got " + str(line.indent),
                           "Use consistent indentation (4 spaces per level recommended)")
        return parent

    def reset_structure(self) -> None:
        self.stack.clear()

    # ----- line dispatch -----

    def handle_line(self, line: _Line) -> None:
        c = line.content
        if not c:
            return

        if c.startswith("//"):
            self.doc.comments.append(Comment(line.number, trim(c[2:])))
            return

        # Lines indented below a note: nested notes ("- ...") and wrapped
        # continuation text. Not covered by the spec, but common in practice.
        prev_note = self.last_note
        self.last_note = _NO_NOTE
        if prev_note.task is not None and line.indent > prev_note.indent and c[0] == "-" and not c.startswith("---"):
            self.owner_for(line, check_consistency=False)
            prev_note.task.notes.append(unescape(trim(c[1:])))
            self.last_note = prev_note
            return

        if c.startswith("---"):
            self.reset_structure()
            self.handle_fence(line)
            return
        if c[0] == "@" and line.indent == 0:
            self.reset_structure()
            self.handle_directive(line)
            return
        if c.startswith("=="):
            self.reset_structure()
            self.handle_section(line)
            return
        if c[0] == "<":
            self.reset_structure()
            path = trim(c[1:])
            if not path:
                self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column, "Include line without a path")
                return
            self.doc.includes.append(Include(path, line.number))
            return
        crit = _match_criterion(c)
        if crit is not None:
            self.handle_criterion(line, crit[0], crit[1])
            return
        if _bracketed(c):
            st = _status_from_marker(c[1])
            if st is not None:
                self.handle_task(line, st)
                return
            self.warn(ErrorCode.UNKNOWN_STATUS, line.number, line.content_column,
                      'Unknown task status "[' + c[1] + ']"; line ignored',
                      "Start task lines with [ ], [x], [~], [!], [-], or [?]")
            return
        if c[0] == "-":
            self.handle_note(line)
            return
        if c.startswith("depends:") or c.startswith("depends-on:"):
            self.handle_dependencies(line, c[c.find(":") + 1:], blocked=False)
            return
        if c.startswith("blocked-by:"):
            self.handle_dependencies(line, c[c.find(":") + 1:], blocked=True)
            return
        if c.startswith("evidence:"):
            self.handle_evidence(line, c[9:])
            return
        if prev_note.task is not None and line.indent > prev_note.indent and prev_note.task.notes:
            notes = prev_note.task.notes
            notes[-1] = notes[-1] + ("" if not notes[-1] else " ") + unescape(c)
            self.last_note = prev_note
            return
        # The C++ quotes the first 40 bytes of the line.
        b = c.encode("utf-8", "surrogatepass")
        # PORT: the C++ cuts at byte 40, which can split a character; a str cannot hold
        # the partial bytes, so they are left out (the C++ text decoded with errors="ignore").
        head = b[:40].decode("utf-8", "ignore")
        self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                  'Unrecognized line ignored: "' + head + ("..." if len(b) > 40 else "") + '"')

    # ----- directives -----

    def handle_directive(self, line: _Line) -> None:
        c = line.content[1:]
        n = 0
        while n < len(c) and is_ident_char(c[n]):
            n += 1
        self.set_directive(line, c[:n], trim(c[n:]), line.content_column + 1 + n)

    def set_directive(self, line: _Line, name: str, value: str, value_column: int) -> None:
        if not name:
            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column, "Directive without a name ignored")
            return
        if not value:
            self.warn(ErrorCode.EXPECTED_DIRECTIVE_VALUE, line.number, value_column,
                      "Expected value after directive @" + name)
        if not self.opts.allow_unknown_directives and not name.startswith("x-"):
            if name not in _STANDARD_DIRECTIVES:
                self.warn(ErrorCode.UNKNOWN_DIRECTIVE, line.number, line.content_column,
                          "Unknown directive @" + name, _UNKNOWN_DIRECTIVE_HINT)
        if name == "version" and value and value != "1.1" and value != "1.0" and not value.startswith("1."):
            self.warn(ErrorCode.INVALID_VERSION, line.number, line.content_column,
                      'Unsupported TaskML version "' + value + '"; this parser implements 1.1')
        doc = self.doc
        if name == "agent":
            if doc.agent_context is None:
                doc.agent_context = AgentContext()
            doc.agent_context.model = value
        elif name == "agent-id":
            if doc.agent_context is None:
                doc.agent_context = AgentContext()
            doc.agent_context.agent_id = value
        doc.directives.set(name, value)

    # ----- sections -----

    def handle_section(self, line: _Line) -> None:
        c = line.content
        level = 0
        while level < len(c) and c[level] == "=":
            level += 1
        rest = c[level:]
        # Trailing '=' run is optional.
        title = trim(rest.rstrip("="))
        if not title:
            self.warn(ErrorCode.INVALID_SECTION, line.number, line.content_column,
                      "Invalid section header: expected == title ==")
            return
        self.doc.sections.append(Section(title, level, [], line.number))
        self.current_section = True

    # ----- fences and blocks -----

    def handle_fence(self, line: _Line) -> None:
        rest = line.content[3:]
        if not rest:
            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                      "Fence end --- without an open block")
            return
        if rest.startswith("view:"):
            self.handle_view(line, rest[5:])
            return
        n = 0
        while n < len(rest) and is_ident_char(rest[n]):
            n += 1
        word = rest[:n]
        if word == "context" or word == "handoff":
            self.block = _CONTEXT if word == "context" else _HANDOFF
            self.block_start_line = line.number
            self.block_lines = []
            return
        self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                  'Unknown fence "---' + rest + '" ignored')

    def handle_view(self, line: _Line, spec: str) -> None:
        n = 0
        while n < len(spec) and is_ident_char(spec[n]):
            n += 1
        view = ViewConfig(spec[:n])
        if not view.type:
            self.warn(ErrorCode.INVALID_VIEW_TYPE, line.number, line.content_column,
                      "Missing view type after ---view:", _VIEW_HINT)
        elif view.type not in _STANDARD_VIEWS:
            self.warn(ErrorCode.INVALID_VIEW_TYPE, line.number, line.content_column + 8,
                      'Invalid view type "' + view.type
                      + '": expected list, kanban, tree, timeline, table, graph, or summary', _VIEW_HINT)
        opts = spec[n:]
        i = 0
        size = len(opts)
        while i < size:
            while i < size and is_space(opts[i]):
                i += 1
            start = i
            while i < size and not is_space(opts[i]):
                i += 1
            item = opts[start:i]
            if not item:
                continue
            eq = item.find("=")
            if eq <= 0:
                self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number,
                          line.content_column + 8 + n + byte_len(opts[:start]),
                          'View option "' + item + '" is not key=value; ignored')
                continue
            view.options.set(item[:eq], item[eq + 1:])
        if self.doc.view is not None:
            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                      "Multiple view fences; the last one is used")
        self.doc.view = view

    def handle_block_line(self, line: _Line) -> None:
        if line.content == "---":
            self.finish_block()
            return
        self.block_lines.append(line)

    def finish_block(self) -> None:
        doc = self.doc
        if self.block == _CONTEXT:
            body = "".join(l.raw + "\n" for l in self.block_lines)
            if doc.agent_context is None:
                doc.agent_context = AgentContext()
            ctx = doc.agent_context
            try:
                j = json_parse(body)
                if isinstance(j, dict):
                    for key in ("session_id", "model", "started_at", "agent_id"):
                        v = j.get(key)
                        if isinstance(v, str) and v:
                            setattr(ctx, key, v)
                ctx.metadata = j
            except JsonParseError as e:
                raw = body.strip(" \t\n")
                ctx.metadata = {"raw": raw}
                if raw:
                    self.warn(ErrorCode.INVALID_JSON, self.block_start_line, 1,
                              "---context block is not valid JSON (" + str(e) + "); stored as raw text")
        elif self.block == _HANDOFF:
            h = Handoff()
            for l in self.block_lines:
                c = l.content
                if not c:
                    continue
                colon = c.find(":")
                if colon < 0:
                    self.warn(ErrorCode.UNEXPECTED_TOKEN, l.number, l.content_column,
                              "Expected key: value in ---handoff block")
                    continue
                key = trim(c[:colon])
                value = trim(c[colon + 1:])
                if key == "from":
                    h.from_ = unquote(value)
                elif key == "to":
                    h.to = unquote(value)
                elif key == "reason":
                    h.reason = unquote(value)
                elif key == "context":
                    try:
                        h.context = json_parse(value)
                    except JsonParseError:
                        h.context = {"raw": value}
                else:
                    self.warn(ErrorCode.UNEXPECTED_TOKEN, l.number, l.content_column,
                              'Unknown handoff field "' + key + '" ignored')
            if not h.from_ or not h.to:
                self.warn(ErrorCode.MISSING_REQUIRED_FIELD, self.block_start_line, 1,
                          "---handoff block should declare both from: and to:")
            doc.handoff = h
        self.block = _NONE
        self.block_lines = []

    # ----- tasks -----

    def handle_task(self, line: _Line, status: TaskStatus) -> None:
        parent = self.owner_for(line)
        depth = len(self.stack) + 1
        max_depth = self.opts.max_depth
        if max_depth > 0 and depth > max_depth:
            self.error(ErrorCode.INVALID_NESTING, line.number, line.content_column,
                       "Invalid nesting: maximum depth of " + str(max_depth) + " exceeded; task dropped",
                       "Consider restructuring tasks.")
            return
        task = Task(status=status, line=line.number)
        self.scan_task_content(line, task)
        if parent is not None:
            parent.task.subtasks.append(task)
        else:
            self.root_tasks().append(task)
        self.stack.append(_Frame(line.indent, task))

    def scan_task_content(self, line: _Line, task: Task) -> None:
        """Scan "description #p0 ~4h @alice #tag !2026-01-01 ^id" (text after the
        status marker)."""
        s = line.content[3:]
        base_col = line.content_column + 3
        size = len(s)
        ascii_s = s.isascii()
        strict = self.opts.strict
        desc: list[str] = []
        prev_token = False  # previous item was a token
        last_order = -1  # strict mode ordering
        last_name = ""
        desc_after_token_reported = False

        def col_of(pos: int) -> int:
            return base_col + (pos if ascii_s else byte_len(s[:pos]))

        def note_order(kind: int, pos: int) -> None:
            nonlocal last_order, last_name, desc_after_token_reported
            if not strict:
                return
            if kind < last_order:
                if kind != _DESCRIPTION or not desc_after_token_reported:
                    self.warn(ErrorCode.TOKEN_ORDER_VIOLATION, line.number, col_of(pos),
                              "Token order: " + _TOKEN_NAMES[kind] + " should appear before " + last_name,
                              "Recommended order: description #priority ~estimate @assignee #tags !due ^id")
                if kind == _DESCRIPTION:
                    desc_after_token_reported = True
            if kind >= last_order:
                last_order = kind
                last_name = _TOKEN_NAMES[kind]

        def ident_len(start: int) -> int:
            j = start
            while j < size and is_ident_char(s[j]):
                j += 1
            return j - start

        def boundary(j: int) -> bool:
            return j >= size or not is_ident_char(s[j])

        i = 0
        while i < size:
            c = s[i]
            if c == "\\":
                n = escapable_len(s, i + 1)
                if n:
                    note_order(_DESCRIPTION, i)
                    desc.append(s[i + 1:i + 1 + n])
                    i += 1 + n
                    prev_token = False
                    continue
            word_start = i == 0 or is_space(s[i - 1]) or prev_token
            if word_start and c in "#~!^@":
                consumed = 0
                if c == "#" and i + 2 < size and s[i + 1] == "p" and is_digit(s[i + 2]) and boundary(i + 3):
                    p = ord(s[i + 2]) - 48
                    if p <= 3:
                        note_order(_PRIORITY, i)
                        if task.priority is not None and task.priority != p:
                            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, col_of(i),
                                      "Multiple priorities on one task; the last one is used")
                        task.priority = p
                        consumed = 3
                    else:
                        self.warn(ErrorCode.INVALID_PRIORITY, line.number, col_of(i),
                                  "Invalid priority: expected #p0, #p1, #p2, or #p3; treated as tag",
                                  "Use #p0 (critical), #p1 (high), #p2 (medium), or #p3 (low)")
                if not consumed and c == "#":
                    n = ident_len(i + 1)
                    if n:
                        note_order(_TAG, i)
                        tag = s[i + 1:i + 1 + n]
                        if tag not in task.tags:
                            task.tags.append(tag)
                        consumed = 1 + n
                elif c == "~":
                    j = i + 1
                    while j < size and is_digit(s[j]):
                        j += 1
                    if j > i + 1 and j < size and s[j] in "hdw" and boundary(j + 1):
                        note_order(_ESTIMATE, i)
                        if s[j] == "w" and strict:
                            self.warn(ErrorCode.INVALID_ESTIMATE_FORMAT, line.number, col_of(i),
                                      "Week estimates (~Nw) are not part of TaskML 1.1; use ~Nd", _ESTIMATE_HINT)
                        task.estimate = s[i + 1:j + 1]
                        consumed = j + 1 - i
                    elif j > i + 1 and j < size and is_ident_char(s[j]):
                        self.warn(ErrorCode.INVALID_ESTIMATE_FORMAT, line.number, col_of(i),
                                  "Invalid estimate format: expected Nh or Nd (e.g., 4h, 2d); treated as text",
                                  _ESTIMATE_HINT)
                elif c == "!":
                    d = s[i + 1:i + 11]
                    shape = (len(d) == 10 and is_digit(d[0]) and is_digit(d[1]) and is_digit(d[2])
                             and is_digit(d[3]) and d[4] == "-" and is_digit(d[5]) and is_digit(d[6])
                             and d[7] == "-" and is_digit(d[8]) and is_digit(d[9]) and boundary(i + 11))
                    if shape:
                        note_order(_DUE, i)
                        if not _is_valid_date(d):
                            self.warn(ErrorCode.INVALID_DATE_FORMAT, line.number, col_of(i),
                                      'Invalid date "' + d + '": no such calendar day', _DATE_HINT)
                        task.due = d
                        consumed = 11
                    elif i + 1 < size and is_digit(s[i + 1]) and ident_len(i + 1) >= 4 and 0 <= s.find("-", i + 1) - (i + 1) < 5:
                        self.warn(ErrorCode.INVALID_DATE_FORMAT, line.number, col_of(i),
                                  "Invalid date format: expected YYYY-MM-DD; treated as text", _DATE_HINT)
                elif c == "^":
                    n = ident_len(i + 1)
                    if n:
                        note_order(_ID, i)
                        if task.id is not None:
                            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, col_of(i),
                                      "Multiple IDs on one task; the last one is used")
                        task.id = s[i + 1:i + 1 + n]
                        consumed = 1 + n
                elif c == "@":
                    n = ident_len(i + 1)
                    if n:
                        note_order(_ASSIGNEE, i)
                        if task.assignee is not None:
                            self.warn(ErrorCode.MULTIPLE_ASSIGNEES, line.number, col_of(i),
                                      "Multiple assignees not allowed on a single task; the last one is used")
                        task.assignee = s[i + 1:i + 1 + n]
                        consumed = 1 + n
                if consumed:
                    i += consumed
                    prev_token = True
                    desc.append(" ")  # keep words separated; whitespace is normalized below
                    continue
            if not is_space(c):
                note_order(_DESCRIPTION, i)
            desc.append(c)
            prev_token = False
            i += 1

        # Normalize whitespace: collapse runs and trim.
        task.description = " ".join(w for w in "".join(desc).replace("\t", " ").split(" ") if w)
        if not task.description:
            self.warn(ErrorCode.EXPECTED_DESCRIPTION, line.number, base_col, "Expected task description after status")

    # ----- task children -----

    def child_owner(self, line: _Line, what: str, check_consistency: bool = True) -> Task | None:
        f = self.owner_for(line, check_consistency)
        if f is None:
            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                      what + " outside of a task ignored", "Indent the line under the task it belongs to")
            return None
        return f.task

    def handle_note(self, line: _Line) -> None:
        self.add_note(line, line.content[1:])

    def add_note(self, line: _Line, text: str) -> None:
        t = self.child_owner(line, "Note")
        if t is None:
            return
        t.notes.append(unescape(trim(text)))
        self.last_note = _NoteRef(t, line.indent)

    def handle_criterion(self, line: _Line, status: CriterionStatus, marker_len: int) -> None:
        t = self.child_owner(line, "Verification criterion")
        if t is None:
            return
        t.criteria.append(Criterion(unescape(trim(line.content[marker_len:])), status, None, line.number))

    def handle_dependencies(self, line: _Line, lst: str, blocked: bool) -> None:
        t = self.child_owner(line, "blocked-by:" if blocked else "depends:")
        if t is None:
            return
        out = t.blocked_by if blocked else t.depends_on
        i = 0
        size = len(lst)
        while i < size:
            while i < size and (is_space(lst[i]) or lst[i] == ","):
                i += 1
            start = i
            while i < size and not is_space(lst[i]) and lst[i] != ",":
                i += 1
            item = lst[start:i]
            if item.startswith("^"):
                item = item[1:]
            if not item:
                continue
            if item not in out:
                out.append(item)
        if not out:
            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                      ("blocked-by:" if blocked else "depends:") + " without any task IDs")

    def handle_evidence(self, line: _Line, value: str) -> None:
        # Evidence is usually indented below its criterion, so it does not
        # take part in the sibling indentation check.
        t = self.child_owner(line, "evidence:", check_consistency=False)
        if t is None:
            return
        if not t.criteria:
            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                      "evidence: without a preceding verification criterion ignored")
            return
        t.criteria[-1].evidence = unescape(unquote(trim(value)))

    # ----- Markdown dialect -----

    def markdown_prose(self) -> None:
        """Markdown sees prose here: it ends any open list structure."""
        self.reset_structure()
        self.last_note = _NO_NOTE

    def handle_markdown_line(self, line: _Line) -> None:
        c = line.content

        # Front matter: "---" on the very first line opens it.
        if self.front_matter == _FM_UNSEEN:
            if line.number == 1 and line.indent == 0 and c == "---":
                self.front_matter = _FM_OPEN
                return
            self.front_matter = _FM_DONE
        if self.front_matter == _FM_OPEN:
            if line.indent == 0 and (c == "---" or c == "..."):
                self.front_matter = _FM_DONE
                return
            self.handle_front_matter_line(line)
            return

        # Fenced code blocks and HTML comments are skipped whole.
        if self.fence_char:
            n = 0
            while n < len(c) and c[n] == self.fence_char:
                n += 1
            if n >= self.fence_len and not trim(c[n:]):
                self.fence_char = ""
            return
        if self.in_html_comment:
            if "-->" in c:
                self.in_html_comment = False
            return
        if not c:
            return
        if c.startswith("```") or c.startswith("~~~"):
            n = 0
            while n < len(c) and c[n] == c[0]:
                n += 1
            self.fence_char = c[0]
            self.fence_len = n
            return
        if c.startswith("<!--"):
            if c.find("-->", 4) < 0:
                self.in_html_comment = True
            return

        prev_note = self.last_note
        self.last_note = _NO_NOTE

        if line.indent == 0 and c[0] == "#":
            level = 0
            while level < len(c) and c[level] == "#":
                level += 1
            if level <= 6 and (level == len(c) or is_space(c[level])):
                self.handle_heading(line, level, c[level:])
                return
        if line.indent == 0 and c[0] == "@":
            self.reset_structure()
            self.handle_directive(line)
            return
        if _is_thematic_break(c):
            self.markdown_prose()
            return

        marker = _list_marker(c)
        if marker == 0:
            # A lazy continuation of the previous note, or prose.
            if prev_note.task is not None and line.indent > prev_note.indent and prev_note.task.notes:
                notes = prev_note.task.notes
                notes[-1] = notes[-1] + ("" if not notes[-1] else " ") + unescape(c)
                self.last_note = prev_note
            elif line.indent == 0:
                self.markdown_prose()
            return

        # The list item's content, with columns pointing into the source.
        skip = marker
        while skip < len(c) and is_space(c[skip]):
            skip += 1
        item = line.with_content(c[skip:], line.content_column + skip)
        ic = item.content

        crit = _match_criterion(ic)
        if crit is not None:
            self.handle_criterion(item, crit[0], crit[1])
            return
        if _bracketed(ic) and (len(ic) == 3 or is_space(ic[3])):
            st = _status_from_marker(ic[1])
            if st is not None:
                self.handle_task(item, st)
                return
            self.warn(ErrorCode.UNKNOWN_STATUS, line.number, item.content_column,
                      'Unknown task status "[' + ic[1] + ']"; line ignored',
                      "Start task items with - [ ], - [x], - [~], - [!], - [-], or - [?]")
            return
        if ic.startswith("depends:") or ic.startswith("depends-on:"):
            self.handle_dependencies(item, ic[ic.find(":") + 1:], blocked=False)
            return
        if ic.startswith("blocked-by:"):
            self.handle_dependencies(item, ic[ic.find(":") + 1:], blocked=True)
            return
        if ic.startswith("evidence:"):
            self.handle_evidence(item, ic[9:])
            return

        # A plain list item: a note when it is nested under a task (or under a
        # note, which flattens into the same task), otherwise an ordinary
        # Markdown list.
        if prev_note.task is not None and line.indent > prev_note.indent:
            self.owner_for(line, check_consistency=False)
            prev_note.task.notes.append(unescape(trim(ic)))
            self.last_note = prev_note
            return
        stack = self.stack
        while stack and stack[-1].indent >= line.indent:
            stack.pop()
        if not stack:
            return
        self.add_note(item, ic)

    def handle_heading(self, line: _Line, level: int, rest: str) -> None:
        title = trim(rest)
        # Optional closing sequence: "## Title ##".
        end = len(title)
        while end > 0 and title[end - 1] == "#":
            end -= 1
        if end < len(title) and (end == 0 or is_space(title[end - 1])):
            title = trim(title[:end])
        self.reset_structure()
        if not title:
            return
        self.doc.sections.append(Section(unescape(title), level, [], line.number))
        self.current_section = True

    def handle_front_matter_line(self, line: _Line) -> None:
        c = line.content
        # Blank lines, comments, nested values and sequence items are not
        # directives.
        if not c or c[0] == "#" or line.indent > 0 or c[0] == "-":
            return
        colon = c.find(":")
        if colon <= 0:
            self.warn(ErrorCode.UNEXPECTED_TOKEN, line.number, line.content_column,
                      "Front matter line ignored: expected key: value")
            return
        key = trim(c[:colon])
        raw = trim(c[colon + 1:])
        # "key:" alone opens a nested map or sequence, which has no directive form.
        if not raw:
            return
        value = raw
        if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
            out = []
            i = 1
            while i + 1 < len(raw):
                if raw[i] == "\\" and i + 2 < len(raw):
                    i += 1
                out.append(raw[i])
                i += 1
            value = "".join(out)
        elif len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
            out = []
            i = 1
            while i + 1 < len(raw):
                if raw[i] == "'" and i + 2 < len(raw) and raw[i + 1] == "'":
                    i += 1
                out.append(raw[i])
                i += 1
            value = "".join(out)
        self.set_directive(line, key, value, line.content_column + byte_len(c[:colon]) + 1)


def dialect_for_path(path) -> Dialect:
    """Markdown for ".md" / ".markdown" paths, TaskML otherwise."""
    p = str(path)
    low = "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in p[-9:])
    return Dialect.MARKDOWN if low.endswith(".md") or low.endswith(".markdown") else Dialect.TASKML


def _make_options(options, strict, allow_unknown_directives, max_depth, dialect) -> ParseOptions:
    if options is not None:
        return options
    return ParseOptions(dialect=to_dialect(dialect), strict=strict,
                        allow_unknown_directives=allow_unknown_directives, max_depth=max_depth)


def parse(text: str, options: ParseOptions | None = None, *, strict: bool = False,
          allow_unknown_directives: bool = True, max_depth: int = 64,
          dialect: Dialect | str = "taskml") -> ParseResult:
    """Parse a plan ('taskml' or 'markdown' dialect). Never raises on malformed
    input: problems are reported in ParseResult.errors / warnings and parsing
    recovers. Pass either a ParseOptions or the keyword arguments."""
    return _Parser(text, _make_options(options, strict, allow_unknown_directives, max_depth, dialect)).run()


def parse_or_raise(text: str, options: ParseOptions | None = None, *, strict: bool = False,
                   allow_unknown_directives: bool = True, max_depth: int = 64,
                   dialect: Dialect | str = "taskml") -> Document:
    """Parse TaskML text; raises TaskMLError if there are any errors."""
    r = parse(text, options, strict=strict, allow_unknown_directives=allow_unknown_directives,
              max_depth=max_depth, dialect=dialect)
    if r.errors:
        msg = "TaskML parse errors:"
        for e in r.errors:
            msg += "\nLine " + str(e.line) + ": " + e.message
        raise TaskMLError(msg, r.errors)
    return r.document


#: The C++ name.
parse_or_throw = parse_or_raise
