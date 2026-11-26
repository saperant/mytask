# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Saku Rantamäki
"""The TaskML document model, enumerations and diagnostics
(tasks/include/taskml/taskml.hpp, tasks/src/model.cpp).

taskml - Python implementation of the TaskML language (spec v1.1).
https://taskml.dev
"""

from __future__ import annotations

import copy as _copy
import enum
from dataclasses import dataclass, field, fields
from typing import Any, Iterator

VERSION_MAJOR = 0
VERSION_MINOR = 1
VERSION_PATCH = 0
VERSION_STRING = "0.1.0"
SPEC_VERSION = "1.1"


def library_version() -> str:
    """Library version, e.g. "0.1.0"."""
    return VERSION_STRING


def spec_version() -> str:
    """Version of the TaskML specification implemented, e.g. "1.1"."""
    return SPEC_VERSION


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

_TASK_LABELS = ("pending", "in_progress", "completed", "blocked", "cancelled", "review")
_TASK_MARKERS = (" ", "~", "x", "!", "-", "?")


class TaskStatus(enum.Enum):
    """Task status ([ ], [~], [x], [!], [-], [?])"""

    PENDING = 0  #: [ ]
    IN_PROGRESS = 1  #: [~]
    COMPLETED = 2  #: [x]
    BLOCKED = 3  #: [!]
    CANCELLED = 4  #: [-]
    REVIEW = 5  #: [?]

    @property
    def label(self) -> str:
        """Canonical name, e.g. 'in_progress'"""
        return _TASK_LABELS[self.value]

    @property
    def marker(self) -> str:
        """Character between the brackets, e.g. '~'"""
        return _TASK_MARKERS[self.value]

    @staticmethod
    def from_label(s: str) -> "TaskStatus":
        v = task_status_from_string(s)
        if v is None:
            raise ValueError("unknown task status: " + s)
        return v


_CRIT_LABELS = ("pending", "verified", "failed")
_CRIT_MARKERS = ("○", "✓", "✗")
_CRIT_ASCII = ("( )", "(x)", "(!)")


class CriterionStatus(enum.Enum):
    """Verification criterion status (○, ✓, ✗)"""

    PENDING = 0  #: ○
    VERIFIED = 1  #: ✓
    FAILED = 2  #: ✗

    @property
    def label(self) -> str:
        return _CRIT_LABELS[self.value]

    @property
    def marker(self) -> str:
        return _CRIT_MARKERS[self.value]

    @property
    def ascii_marker(self) -> str:
        return _CRIT_ASCII[self.value]

    @staticmethod
    def from_label(s: str) -> "CriterionStatus":
        v = criterion_status_from_string(s)
        if v is None:
            raise ValueError("unknown criterion status: " + s)
        return v


class Severity(enum.Enum):
    ERROR = 0
    WARNING = 1
    INFO = 2


class ErrorCode(enum.Enum):
    """Diagnostic codes (E1xx lexical, E2xx syntax, E3xx semantic, E4xx interchange)"""

    UNEXPECTED_CHARACTER = 100
    INCONSISTENT_INDENTATION = 101
    INVALID_ESCAPE = 103
    INVALID_DATE_FORMAT = 104
    INVALID_ESTIMATE_FORMAT = 105
    INVALID_PRIORITY = 106

    EXPECTED_STATUS = 200
    EXPECTED_DESCRIPTION = 201
    EXPECTED_DIRECTIVE_VALUE = 203
    UNEXPECTED_TOKEN = 204
    INVALID_NESTING = 205
    EXPECTED_FENCE_END = 206
    INVALID_SECTION = 207
    INVALID_CRITERION = 208
    DUPLICATE_TASK_ID = 209

    UNKNOWN_DIRECTIVE = 300
    INVALID_VIEW_TYPE = 301
    UNKNOWN_STATUS = 302
    UNKNOWN_DEPENDENCY = 303
    CIRCULAR_DEPENDENCY = 304
    TOKEN_ORDER_VIOLATION = 305
    UNKNOWN_BLOCKER = 306
    INVALID_VERSION = 307
    MULTIPLE_ASSIGNEES = 308

    INVALID_JSON = 400
    MISSING_REQUIRED_FIELD = 402
    INVALID_FIELD_TYPE = 403

    @property
    def code(self) -> str:
        """e.g. 'E101'"""
        return "E" + str(self.value)


class Dialect(enum.StrEnum):
    """Surface syntax of a plan file.

    TASKML is the syntax of the TaskML 1.1 specification. MARKDOWN is the same
    model written as a CommonMark/GFM document, so that ordinary Markdown
    tooling (highlighting, previews, linters) works on plans:

        ---
        project: Website Redesign
        sprint: Sprint 1
        ---

        ## Backend

        - [~] Build API #p1 ~8h @bob ^api
          - depends: ^design
          - A note about the task
          - [x] Setup database
          - (x) Returns JSON

    - YAML-style front matter (`key: value`) gives the directives; `@name value`
      lines are accepted too.
    - `#`..`######` headings are sections (level = number of `#`).
    - List items (`-`, `*`, `+`, `1.`, `1)`) carry tasks (`[ ]`), criteria
      (`( )` `(x)` `(!)`, or `○ ✓ ✗`), `depends:`, `blocked-by:`, `evidence:`; other list items under
      a task are notes. Nesting follows the list indentation.
    - Everything else (paragraphs, code blocks, tables, quotes, HTML comments,
      rules) is prose and is ignored without diagnostics.
    - `---context`, `---handoff`, `---view` blocks and `<` includes are TaskML
      only.

    The members are also the strings 'taskml' and 'markdown' that the
    bindings' `dialect=` arguments take.
    """

    TASKML = "taskml"
    MARKDOWN = "markdown"


def to_dialect(value: "Dialect | str") -> Dialect:
    if isinstance(value, Dialect):
        return value
    if value == "markdown":
        return Dialect.MARKDOWN
    if value == "taskml":
        return Dialect.TASKML
    raise ValueError("dialect must be 'taskml' or 'markdown', not '" + str(value) + "'")


def to_string(value: "TaskStatus | CriterionStatus | ErrorCode | Severity") -> str:
    """The C++ to_string overloads: "in_progress", "verified", "E101", "error"."""
    if isinstance(value, (TaskStatus, CriterionStatus)):
        return value.label
    if isinstance(value, ErrorCode):
        return value.code
    if isinstance(value, Severity):
        return ("error", "warning", "info")[value.value]
    raise TypeError("to_string: unsupported value " + repr(value))


def status_marker(status: TaskStatus) -> str:
    """The character inside the status brackets: ' ', '~', 'x', '!', '-', '?'."""
    return status.marker


def criterion_marker(status: CriterionStatus) -> str:
    """The UTF-8 marker: "○", "✓", "✗"."""
    return status.marker


def criterion_marker_ascii(status: CriterionStatus) -> str:
    """The ASCII marker: "( )", "(x)", "(!)". Both forms parse in both dialects;
    the Markdown writer uses this one."""
    return status.ascii_marker


def task_status_from_string(name: str) -> TaskStatus | None:
    try:
        return TaskStatus(_TASK_LABELS.index(name))
    except ValueError:
        return None


def criterion_status_from_string(name: str) -> CriterionStatus | None:
    try:
        return CriterionStatus(_CRIT_LABELS.index(name))
    except ValueError:
        return None


_STANDARD_VIEWS = ("list", "kanban", "tree", "timeline", "table", "graph", "summary")
_STANDARD_DIRECTIVES = ("project", "sprint", "version", "author", "created", "updated", "agent", "agent-id")


def standard_views() -> list[str]:
    """The view types defined by the spec (section 6.2)."""
    return list(_STANDARD_VIEWS)


def standard_directives() -> list[str]:
    """The directives defined by the spec (sections 3.1 and 7.1)."""
    return list(_STANDARD_DIRECTIVES)


# ---------------------------------------------------------------------------
# Ordered string map (used for directives and view options)
# ---------------------------------------------------------------------------


class StringMap:
    """A small insertion-ordered string-to-string map. Keys are unique; setting
    an existing key replaces its value but keeps its original position.

    Has both the C++ methods (get, value_or, contains, set, erase, size, empty,
    items) and the Python mapping protocol of the bindings."""

    __slots__ = ("_d",)

    def __init__(self, items: Any = None):
        self._d: dict[str, str] = {}
        if items is None:
            return
        if isinstance(items, StringMap):
            self._d = dict(items._d)
            return
        pairs = items.items() if hasattr(items, "items") else items
        for k, v in pairs:
            self._d[str(k)] = str(v)

    # C++ API
    def get(self, key: str, default: Any = None) -> Any:
        return self._d.get(key, default)

    def value_or(self, key: str, fallback: str) -> str:
        return self._d.get(key, fallback)

    def contains(self, key: str) -> bool:
        return key in self._d

    def set(self, key: str, value: str) -> None:
        self._d[key] = value

    def erase(self, key: str) -> bool:
        return self._d.pop(key, None) is not None

    def clear(self) -> None:
        self._d.clear()

    def size(self) -> int:
        return len(self._d)

    def empty(self) -> bool:
        return not self._d

    def items(self) -> list[tuple[str, str]]:
        return list(self._d.items())

    def keys(self) -> list[str]:
        return list(self._d)

    def values(self) -> list[str]:
        return list(self._d.values())

    def to_dict(self) -> dict[str, str]:
        return dict(self._d)

    # Python mapping protocol
    def __getitem__(self, key: str) -> str:
        return self._d[key]

    def __setitem__(self, key: str, value: str) -> None:
        self._d[key] = value

    def __delitem__(self, key: str) -> None:
        del self._d[key]

    def __contains__(self, key: object) -> bool:
        return key in self._d

    def __len__(self) -> int:
        return len(self._d)

    def __iter__(self) -> Iterator[str]:
        return iter(list(self._d))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, StringMap):
            return list(self._d.items()) == list(other._d.items())
        if isinstance(other, dict):
            return list(self._d.items()) == list(StringMap(other)._d.items())
        return NotImplemented

    __hash__ = None  # type: ignore[assignment]

    def __getstate__(self):
        return list(self._d.items())

    def __setstate__(self, state):
        self._d = dict(state)

    def __repr__(self) -> str:
        return "StringMap({" + ", ".join(repr(k) + ": " + repr(v) for k, v in self._d.items()) + "})"


def _stringmap(o: Any) -> StringMap:
    return o if isinstance(o, StringMap) else StringMap(o)


# ---------------------------------------------------------------------------
# Document model
# ---------------------------------------------------------------------------


def _repr_opt(name: str, v: Any) -> str:
    if v is None:
        return ""
    return ", " + name + "=" + (repr(v) if isinstance(v, str) else str(v))


@dataclass
class Criterion:
    """A verification criterion (spec section 8)."""

    description: str = ""
    status: CriterionStatus = CriterionStatus.PENDING
    evidence: str | None = None
    #: Source line (1-based), 0 when not parsed from text. Not compared.
    line: int = field(default=0, compare=False)

    def __repr__(self) -> str:
        return "Criterion(" + repr(self.description) + ", " + self.status.label + _repr_opt("evidence", self.evidence) + ")"


@dataclass
class Task:
    """A task (spec sections 4, 5, 8, 9). The constructor takes the bindings'
    argument order (description first)."""

    description: str = ""
    status: TaskStatus = TaskStatus.PENDING
    id: str | None = None  #: ^id
    priority: int | None = None  #: #p0 .. #p3
    estimate: str | None = None  #: ~4h / ~2d  (stored without '~')
    assignee: str | None = None  #: @name      (stored without '@')
    tags: list[str] = field(default_factory=list)  #: #tag (stored without '#')
    due: str | None = None  #: !YYYY-MM-DD (stored without '!')
    depends_on: list[str] = field(default_factory=list)  #: depends: ^a, ^b (stored without '^')
    blocked_by: list[str] = field(default_factory=list)  #: blocked-by: ^a  (stored without '^')
    subtasks: list["Task"] = field(default_factory=list)
    criteria: list[Criterion] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  #: "- note" lines
    #: Source line (1-based), 0 when not parsed from text. Not compared.
    line: int = field(default=0, compare=False)

    def __repr__(self) -> str:
        return (
            "Task(" + repr(self.description) + ", " + self.status.label
            + _repr_opt("id", self.id) + _repr_opt("priority", self.priority)
            + _repr_opt("estimate", self.estimate) + _repr_opt("assignee", self.assignee)
            + _repr_opt("due", self.due)
            + ("" if not self.subtasks else ", subtasks=" + str(len(self.subtasks))) + ")"
        )


@dataclass
class Section:
    """"== Title ==" section header with the tasks that follow it."""

    title: str = ""
    level: int = 2  #: Number of '=' characters.
    tasks: list[Task] = field(default_factory=list)
    line: int = field(default=0, compare=False)

    def __repr__(self) -> str:
        return "Section(" + repr(self.title) + ", level=" + str(self.level) + ", tasks=" + str(len(self.tasks)) + ")"


@dataclass
class Include:
    """"< path/to/file.taskml" include line. Includes are recorded, not resolved."""

    path: str = ""
    line: int = field(default=0, compare=False)

    def __repr__(self) -> str:
        return "Include(" + repr(self.path) + ")"


@dataclass
class ViewConfig:
    """"---view:type key=value ..." rendering hint (spec section 6)."""

    type: str = "list"
    options: StringMap = field(default_factory=StringMap)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "options":
            value = StringMap() if value is None else _stringmap(value)
        object.__setattr__(self, name, value)

    def __repr__(self) -> str:
        return "ViewConfig(" + repr(self.type) + ", options=" + repr(self.options) + ")"


@dataclass
class AgentContext:
    """Agent metadata from @agent / @agent-id directives and the ---context block."""

    agent_id: str | None = None
    model: str | None = None
    session_id: str | None = None
    started_at: str | None = None
    #: The full ---context block as JSON data. If the block is not valid JSON
    #: this is {"raw": "<block text>"}.
    metadata: Any = None

    def __repr__(self) -> str:
        r = (_repr_opt("agent_id", self.agent_id) + _repr_opt("model", self.model)
             + _repr_opt("session_id", self.session_id) + _repr_opt("started_at", self.started_at))
        return "AgentContext(" + r[2:] + ")"


@dataclass
class Handoff:
    """---handoff block (spec section 7.3). `from_` is the 'from:' field ('from'
    is a Python keyword)."""

    from_: str = ""
    to: str = ""
    reason: str | None = None
    #: The `context:` value as JSON data. If it is not valid JSON this is {"raw": "<text>"}.
    context: Any = None

    def __repr__(self) -> str:
        return "Handoff(from_=" + repr(self.from_) + ", to=" + repr(self.to) + _repr_opt("reason", self.reason) + ")"


@dataclass
class Comment:
    """A "// comment" line."""

    line: int = 0
    text: str = ""

    def __repr__(self) -> str:
        return "Comment(line=" + str(self.line) + ", text=" + repr(self.text) + ")"


def _visit_tasks(tasks: list[Task]) -> Iterator[Task]:
    # Iterative pre-order traversal (no recursion: documents may be deep).
    stack = [iter(tasks)]
    while stack:
        t = next(stack[-1], None)
        if t is None:
            stack.pop()
            continue
        yield t
        if t.subtasks:
            stack.append(iter(t.subtasks))


@dataclass
class Document:
    """A parsed TaskML document."""

    #: Value of @version, or "1.1" when absent.
    version: str = SPEC_VERSION
    directives: StringMap = field(default_factory=StringMap)
    #: Tasks that appear before the first section header.
    tasks: list[Task] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)
    includes: list[Include] = field(default_factory=list)
    view: ViewConfig | None = None
    agent_context: AgentContext | None = None
    handoff: Handoff | None = None
    comments: list[Comment] = field(default_factory=list)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "directives":
            value = StringMap() if value is None else _stringmap(value)
        object.__setattr__(self, name, value)

    def find_task(self, id: str) -> Task | None:
        """Find a task (anywhere in the tree, including sections) by its ^id; None if absent."""
        for t in self._iter_tasks():
            if t.id is not None and t.id == id:
                return t
        return None

    def _iter_tasks(self) -> Iterator[Task]:
        yield from _visit_tasks(self.tasks)
        for s in self.sections:
            yield from _visit_tasks(s.tasks)

    def all_tasks(self) -> list[Task]:
        """All tasks in document order (depth-first, pre-order), including
        subtasks and section tasks."""
        return list(self._iter_tasks())

    def validate(self) -> list["Diagnostic"]:
        """Semantic validation: duplicate IDs, unknown/circular dependencies, ..."""
        from .validate import validate_document

        return validate_document(self)

    def to_taskml(self, indent_size: int = 4, use_tabs: bool = False, include_comments: bool = False) -> str:
        from .serialize import SerializeOptions, to_taskml

        return to_taskml(self, SerializeOptions(indent_size=indent_size, use_tabs=use_tabs,
                                                include_comments=include_comments))

    def to_markdown(self, include_comments: bool = False) -> str:
        from .serialize import to_markdown

        return to_markdown(self, include_comments=include_comments)

    def to_json(self, indent: int | None = 2) -> str:
        """JSON interchange format; indent=None for compact output"""
        from .serialize import to_json

        return to_json(self, indent)

    def to_dict(self) -> dict:
        """JSON interchange format as Python data"""
        from .serialize import to_json_value

        return to_json_value(self)

    @staticmethod
    def from_json(json: str) -> "Document":
        from .serialize import from_json

        return from_json(json)

    @staticmethod
    def from_dict(data: Any) -> "Document":
        from .serialize import from_json_value

        return from_json_value(data)

    # The C++ Document is a value: a copy is always deep.
    def __copy__(self) -> "Document":
        return self.__deepcopy__({})

    def __deepcopy__(self, memo: dict) -> "Document":
        new = Document.__new__(Document)
        for f in fields(self):
            object.__setattr__(new, f.name, _copy.deepcopy(getattr(self, f.name), memo))
        return new

    def __repr__(self) -> str:
        project = self.directives.get("project")
        return ("Document(" + ("project=" + repr(project) + ", " if project is not None else "")
                + "tasks=" + str(len(self.all_tasks())) + ", sections=" + str(len(self.sections)) + ")")


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


@dataclass
class Diagnostic:
    """A parse/validation error or warning."""

    code: ErrorCode = ErrorCode.UNEXPECTED_TOKEN
    severity: Severity = Severity.ERROR
    line: int = 0  #: 1-based; 0 when not applicable.
    column: int = 0  #: 1-based byte column; 0 when not applicable.
    message: str = ""
    suggestion: str = ""

    def format(self, source: str = "") -> str:
        """Human readable form, e.g.
          error[E101]: Inconsistent indentation: expected 4 spaces, got 2 (3:3)
        When `source` is given, the offending line is quoted with a caret."""
        out = to_string(self.severity) + "[" + self.code.code + "]: " + self.message
        line = self.line
        if line > 0:
            out += " (" + str(line) + ":" + str(self.column) + ")"
        if self.suggestion:
            out += "\n  suggestion: " + self.suggestion
        if source and line > 0:
            # Locate the line (accepting \n, \r\n and \r line endings).
            current = 1
            start = 0
            i = 0
            n = len(source)
            while i < n and current < line:
                ch = source[i]
                if ch == "\n" or ch == "\r":
                    if ch == "\r" and i + 1 < n and source[i + 1] == "\n":
                        i += 1
                    current += 1
                    start = i + 1
                i += 1
            if current == line and start <= n:
                end = start
                while end < n and source[end] not in "\r\n":
                    end += 1
                ln = str(line)
                out += "\n  " + ln + " | " + source[start:end]
                out += "\n  " + " " * len(ln) + " | " + " " * (self.column - 1 if self.column > 1 else 0) + "^"
        return out

    def __str__(self) -> str:
        return self.format()

    def __repr__(self) -> str:
        return ("Diagnostic(" + self.code.code + ", " + to_string(self.severity) + ", line=" + str(self.line)
                + ", column=" + str(self.column) + ", " + repr(self.message) + ")")


class TaskMLError(ValueError):
    """Raised by parse_or_raise() and from_json(); `.diagnostics` lists the problems."""

    def __init__(self, message: str, diagnostics: list[Diagnostic] | None = None):
        super().__init__(message)
        self.diagnostics: list[Diagnostic] = list(diagnostics or [])


#: The C++ name of the exception.
Error = TaskMLError
