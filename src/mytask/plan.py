"""The project plan: a Markdown (or TaskML) file parsed by taskml.

Plan is a read-only snapshot. PlanEditor changes the source text line by
line, so the prose and layout around tasks survive, and commits only when
the result parses and validates no worse than before and nobody changed
the file meanwhile.

Edits are line by line, and every position the editor looks at is found
by an ASCII test (a space, '[', '@', '^', '#', '~', a digit), so valid
TaskML text and its content moved into files agree byte for byte.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from pathlib import Path

import taskml
from taskml import CriterionStatus, Diagnostic, Dialect, Document, Severity, Task, TaskStatus
from taskml.model import to_dialect

from mytask.util import (
    MytaskError,
    first_line,
    iso_timestamp,
    is_alnum,
    lower,
    normalize_estimate,
    normalize_handle,
    read_file,
    slug,
    split_lines,
    starts_with,
    trim,
    try_read_file,
    write_file_atomic,
)

__all__ = [
    "TaskRef",
    "is_open",
    "is_finished",
    "status_label",
    "duplicate_of",
    "follow_duplicates",
    "inherited_tags",
    "task_one_liner",
    "normalized_title",
    "Plan",
    "NewTask",
    "TwinMerge",
    "CommitResult",
    "PlanEditor",
    "TwinCleanup",
    "merge_open_twins",
    "twin_cleanup_line",
    "twin_cleanup_entry",
]

_DIGITS = "0123456789"


# ---------------------------------------------------------------------------
# TaskRef and helpers
# ---------------------------------------------------------------------------


@dataclass(eq=False)
class TaskRef:
    """A task in its place in the plan. Compared by identity, as the C++ compares pointers."""

    task: Task | None = None
    parents: list[Task] = field(default_factory=list)  # outermost first
    sections: list[str] = field(default_factory=list)  # heading path, outermost first
    depth: int = 0

    def key(self) -> str:
        """ "^id" when the task has an id, otherwise "L<line>"."""
        return "^" + self.task.id if self.task.id is not None else "L" + str(self.task.line)


def is_open(s: TaskStatus) -> bool:
    """Pending or in progress."""
    return s == TaskStatus.PENDING or s == TaskStatus.IN_PROGRESS


def is_finished(s: TaskStatus) -> bool:
    """Completed or cancelled."""
    return s == TaskStatus.COMPLETED or s == TaskStatus.CANCELLED


def status_label(s: TaskStatus) -> str:
    """ "[ ] pending" etc. for prompts and logs."""
    return "[" + taskml.status_marker(s) + "] " + taskml.to_string(s).replace("_", " ")


def duplicate_of(t: Task) -> str:
    """The task a cancelled task was closed as a duplicate of, or merged into (its note
    "Duplicate of ^x" or "Merged into ^x"): "x"; "" when none. Such a task was not dropped."""
    if t.status != TaskStatus.CANCELLED:
        return ""
    for n in reversed(t.notes):
        for p in ("Duplicate of ^", "Merged into ^"):
            if n.startswith(p):
                id_ = ""
                for c in n[len(p):]:
                    if not (is_alnum(c) or c == "-" or c == "_"):
                        break
                    id_ += c
                return id_
    return ""


def task_one_liner(t: Task) -> str:
    """One line: "Build API (^api, @bob, in progress)"."""
    out = t.description + " ("
    if t.id is not None:
        out += "^" + t.id + ", "
    if t.assignee is not None:
        out += "@" + t.assignee + ", "
    return out + taskml.to_string(t.status).replace("_", " ") + ")"


def normalized_title(title: str) -> str:
    """A title as the twin check compares it: lower case, every run of characters that are
    not letters or digits one space, trimmed ("Fix: the .pyc  commit!" -> "fix the pyc commit")."""
    out: list[str] = []
    gap = False
    for c in title:
        # Every byte of a non-ASCII character is >= 0x80, so the C++ keeps it whole.
        if is_alnum(c) or ord(c) >= 0x80:
            if gap and out:
                out.append(" ")
            gap = False
            out.append(lower(c))
        else:
            gap = True
    return "".join(out)


def _twin_key(title: str, assignee: str) -> str:
    return normalized_title(title) + "\n" + normalize_handle(assignee)


def inherited_tags(t: Task) -> list[str]:
    """Tags a task made from `t` (a handoff, a blocker task) carries over:
    its sprint (#sprint-N), so the work stays in the sprint."""
    return [tag for tag in t.tags if tag.startswith("sprint-")]


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------


class Plan:
    """A parsed plan: its tasks in document order, with their parents and sections."""

    def __init__(self) -> None:
        self._path: Path = Path()
        self._has_path = False
        self._text = ""
        self._dialect: Dialect = Dialect.MARKDOWN
        self._result = taskml.ParseResult()
        self._errors: list[Diagnostic] = []
        self._tasks: list[TaskRef] = []

    @staticmethod
    def load(path: str | os.PathLike) -> "Plan":
        """Read and parse a plan file (the dialect follows its name); raises MytaskError when it
        cannot be read."""
        return Plan.from_text(read_file(path), taskml.dialect_for_path(str(path)), path)

    @staticmethod
    def from_text(text: str, dialect: Dialect | str = Dialect.MARKDOWN,
                  path: str | os.PathLike | None = None) -> "Plan":
        p = Plan()
        p._has_path = path is not None and str(path) != ""
        p._path = Path(path) if p._has_path else Path()
        p._text = text
        p._dialect = to_dialect(dialect)
        p._result = taskml.parse(p._text, taskml.ParseOptions(dialect=p._dialect))
        p._errors = list(p._result.errors)
        for d in taskml.validate(p._result.document):
            if d.severity == Severity.ERROR:
                p._errors.append(d)
        p._index()
        return p

    def path(self) -> Path | None:
        """The plan file; None for a plan made from text without one (the C++ empty path)."""
        return self._path if self._has_path else None

    def text(self) -> str:
        return self._text

    def dialect(self) -> Dialect:
        return self._dialect

    def doc(self) -> Document:
        return self._result.document

    def errors(self) -> list[Diagnostic]:
        """Parse errors plus semantic validation errors (duplicate ids, unknown or
        circular dependencies)."""
        return self._errors

    def warnings(self) -> list[Diagnostic]:
        return self._result.warnings

    def ok(self) -> bool:
        return not self._errors

    def tasks(self) -> list[TaskRef]:
        """All tasks in document order."""
        return self._tasks

    def _index(self) -> None:
        self._tasks = []
        parents: list[Task] = []
        sections: list[str] = []

        def walk(lst: list[Task]) -> None:
            for t in lst:
                self._tasks.append(TaskRef(t, list(parents), list(sections), len(parents)))
                parents.append(t)
                walk(t.subtasks)
                parents.pop()

        walk(self.doc().tasks)
        # Sections are flat in the model; rebuild the heading path from levels.
        stack: list[tuple[int, str]] = []
        for s in self.doc().sections:
            while stack and stack[-1][0] >= s.level:
                stack.pop()
            stack.append((s.level, s.title))
            sections[:] = [e[1] for e in stack]
            walk(s.tasks)

    def find(self, key: str) -> TaskRef | None:
        """By "^id", "id", "L12" or "12" (a line number)."""
        key = trim(key)
        if not key:
            return None
        if key[0] == "^":
            return self.by_id(key[1:])
        num = key
        if num[0] == "L" or num[0] == "l":
            num = num[1:]
        if num and all(c in _DIGITS for c in num):
            line = int(num)
            if line > 2147483647:
                # PORT: std::stoi throws std::out_of_range for a number beyond int.
                raise OverflowError("stoi")
            for r in self._tasks:
                if r.task.line == line:
                    return r
            if len(num) == len(key) or key[0] == "L" or key[0] == "l":
                return None
        return self.by_id(key)

    def by_id(self, id: str) -> TaskRef | None:
        for r in self._tasks:
            if r.task.id is not None and r.task.id == id:
                return r
        return None

    def ref_of(self, t: Task) -> TaskRef | None:
        for r in self._tasks:
            if r.task is t:
                return r
        return None

    def dependents(self, t: TaskRef) -> list[TaskRef]:
        """Tasks that name `t` in depends: or blocked-by:."""
        if t.task.id is None:
            return []
        id_ = t.task.id
        return [r for r in self._tasks if id_ in r.task.depends_on or id_ in r.task.blocked_by]

    def unmet_dependencies(self, t: TaskRef) -> list[str]:
        """The depends: / blocked-by: entries of `t` that are not finished yet
        (unknown ids count as not finished; a task closed as a duplicate counts as its
        live twin, and as not finished when its chain runs in a circle)."""
        # A dependency in review is met: its work is done, and the work that
        # depends on it (tests, docs) is often what reviews it. A blocker is not:
        # a question waiting for the customer is [?] too.
        return _unfinished(self, t.task.depends_on, True)

    def active_blockers(self, t: TaskRef) -> list[str]:
        return _unfinished(self, t.task.blocked_by, False)

    def ready(self, t: TaskRef) -> bool:
        return not self.unmet_dependencies(t) and not self.active_blockers(t)

    def directive(self, name: str, fallback: str = "") -> str:
        return self.doc().directives.value_or(name, fallback)

    def open_twin(self, title: str, assignee: str, except_: Task | None = None) -> TaskRef | None:
        """The first task that is not finished (completed or cancelled), has the same normalized
        title and the same assignee (both none counts as the same): the twin a new task would be."""
        key = _twin_key(title, assignee)
        if not normalized_title(title):
            return None
        for r in self._tasks:
            if (r.task is not except_ and not is_finished(r.task.status)
                    and _twin_key(r.task.description, r.task.assignee or "") == key):
                return r
        return None


def follow_duplicates(plan: Plan, id: str) -> str:
    """Where a task closed as a duplicate leads: along the chain of duplicates to a task that is
    not one; "" when `id` is no duplicate, or the chain runs in a circle or out of the plan."""
    seen = {id}
    at = id
    for _ in range(16):
        r = plan.by_id(at)
        if r is None:
            return ""
        nxt = duplicate_of(r.task)
        if not nxt:
            return "" if at == id else at
        if nxt in seen or plan.by_id(nxt) is None:
            return ""
        seen.add(nxt)
        at = nxt
    return ""


def _unfinished(p: Plan, ids: list[str], review_counts: bool) -> list[str]:
    out: list[str] = []
    for id_ in ids:
        r = p.by_id(id_)
        # Closed as a duplicate: the work goes on in its twin (none: a circle of copies).
        if r is not None and duplicate_of(r.task):
            twin = follow_duplicates(p, id_)
            r = p.by_id(twin) if twin else None
        met = r is not None and (is_finished(r.task.status)
                                 or (review_counts and r.task.status == TaskStatus.REVIEW))
        if not met:
            out.append(id_)
    return out


# ---------------------------------------------------------------------------
# PlanEditor
# ---------------------------------------------------------------------------


def _indent_of(l: str) -> int:
    n = 0
    for c in l:
        if c == " ":
            n += 1
        elif c == "\t":
            n += 4
        else:
            break
    return n


def _blank(l: str) -> bool:
    return not trim(l)


def _item_start(l: str, d: Dialect) -> int:
    """Offset of the content after indentation and (Markdown) list marker."""
    i = 0
    n = len(l)
    while i < n and (l[i] == " " or l[i] == "\t"):
        i += 1
    if d == Dialect.MARKDOWN and i < n:
        j = i
        if l[j] in "-*+":
            j += 1
        else:
            while j < n and l[j] in _DIGITS:
                j += 1
            if j > i and j < n and (l[j] == "." or l[j] == ")"):
                j += 1
            else:
                j = i
        if j > i:
            while j < n and l[j] == " ":
                j += 1
            i = j
    return i


def _escape_text(s: str) -> str:
    """Escape inline-token sigils at word starts, so text stays text."""
    out: list[str] = []
    word_start = True
    for c in s:
        if c == "\n" or c == "\r":
            c = " "
        if word_start and c in "#@~!^[":
            out.append("\\")
        out.append(c)
        word_start = c == " "
    return trim("".join(out))


def _escape_note(s: str) -> str:
    """Notes are plain text: only a start that would read as something else
    (a task, a criterion, a dependency) needs an escape."""
    r = trim("".join(" " if c in "\n\r" else c for c in s))
    crit_like = len(r) >= 3 and r[0] == "(" and r[2] == ")" and r[1] in " xX!"
    if r and (r[0] == "[" or crit_like or r.startswith("✓") or r.startswith("✗")
              or r.startswith("○") or r.startswith("✔") or r.startswith("✘")):
        r = "\\" + r
    elif (r.startswith("depends:") or r.startswith("depends-on:") or r.startswith("blocked-by:")
          or r.startswith("evidence:")):
        r = "Note: " + r
    return r


@dataclass
class NewTask:
    """A task to add to the plan."""

    description: str = ""
    status: TaskStatus = TaskStatus.PENDING
    assignee: str = ""  # member handle, without '@'
    priority: int | None = None
    id: str = ""  # generated from the description when empty
    depends_on: list[str] = field(default_factory=list)
    blocked_by: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    criteria: list[str] = field(default_factory=list)  # acceptance criteria (pending)
    tags: list[str] = field(default_factory=list)  # without '#'
    estimate: str | None = None  # "4h", without '~'


@dataclass
class TwinMerge:
    """A task the twin check did not add, because an open task was the same job."""

    title: str = ""  # the new task's title
    into: str = ""  # the id of the open task it went to


@dataclass
class CommitResult:
    ok: bool = False
    error: str = ""
    diagnostics: list[Diagnostic] = field(default_factory=list)  # what made the commit fail


class PlanEditor:
    """Line-by-line edits of a plan's source text.

    The twin check (every add_*, so every path that makes a task: planning, the org planner,
    findings, blockers, escalations, handoffs, the steward): a new open task whose normalized
    title and assignee are an open task's (in the plan, or added through this editor) is not
    added; the open task gets a note, and its id is returned.
    """

    def __init__(self, plan: Plan):
        self._plan = plan
        self._lines: list[str] = split_lines(plan.text())
        self._trailing_newline = not plan.text() or plan.text()[-1] == "\n"
        # source line (1-based) -> current index
        self._index: list[int] = [i - 1 for i in range(len(self._lines) + 2)]
        self._new_ids: list[str] = []
        self._after: dict[int, int] = {}  # source line of an anchor -> lines already added after it
        self._added_keys: dict[str, str] = {}  # normalized title + assignee of an added task -> its id
        self._twin_merges: list[TwinMerge] = []
        self._changed = False

    # -- helpers ------------------------------------------------------------

    def _md(self) -> bool:
        return self._plan.dialect() == Dialect.MARKDOWN

    def _current_index(self, line: int) -> int:
        """1-based source line -> index into the lines."""
        if line < 1 or line >= len(self._index):
            # std::out_of_range in the C++.
            raise IndexError("no line " + str(line))
        return self._index[line]

    def _line_indent(self, index: int) -> int:
        return _indent_of(self._lines[index])

    def _subtree_end(self, index: int) -> int:
        """Last index of the task's block."""
        base = self._line_indent(index)
        last = index
        for i in range(index + 1, len(self._lines)):
            l = self._lines[i]
            if _blank(l):
                continue
            if _indent_of(l) <= base:
                break
            last = i
        return last

    def _marker_of(self, index: int) -> str:
        if not self._md():
            return ""
        l = self._lines[index]
        i = 0
        while i < len(l) and (l[i] == " " or l[i] == "\t"):
            i += 1
        if i < len(l) and l[i] in "-*+":
            return l[i] + " "
        return "- "

    def _insert(self, at: int, new_lines: list[str]) -> None:
        self._lines[at:at] = new_lines
        n = len(new_lines)
        self._index = [idx + n if idx >= at else idx for idx in self._index]
        self._changed = True

    # -- edits --------------------------------------------------------------

    def set_status(self, t: TaskRef, status: TaskStatus) -> None:
        idx = self._current_index(t.task.line)
        l = self._lines[idx]
        i = _item_start(l, self._plan.dialect())
        if i + 2 >= len(l) or l[i] != "[" or l[i + 2] != "]":
            raise MytaskError("line " + str(t.task.line) + " is not a task line")
        m = taskml.status_marker(status)
        if l[i + 1] != m:
            self._lines[idx] = l[: i + 1] + m + l[i + 2:]
            self._changed = True

    def set_assignee(self, t: TaskRef, handle: str) -> None:
        idx = self._current_index(t.task.line)
        l = self._lines[idx]
        token = "@" + normalize_handle(handle)
        start = _item_start(l, self._plan.dialect()) + 3
        # Replace the first "@name" token that starts a word.
        for i in range(start, len(l)):
            if l[i] == "@" and l[i - 1] == " ":
                end = i + 1
                while end < len(l) and l[end] != " ":
                    end += 1
                if l[i:end] != token:
                    self._lines[idx] = l[:i] + token + l[end:]
                    self._changed = True
                return
        # None: put it before a trailing ^id, or at the end.
        caret = l.rfind(" ^")
        if caret != -1 and caret >= start and l.find(" ", caret + 1) == -1:
            l = l[:caret] + " " + token + l[caret:]
        else:
            l += " " + token
        self._lines[idx] = l
        self._changed = True

    def ensure_id(self, t: TaskRef) -> str:
        """Give a task without an id one (from its description); returns the id
        (the existing one when it has one)."""
        if t.task.id is not None:
            return t.task.id
        id_ = self._unique_id(t.task.description)
        idx = self._current_index(t.task.line)
        self._lines[idx] = self._lines[idx].rstrip(" \t") + " ^" + id_
        self._changed = True
        return id_

    def add_note(self, t: TaskRef, text: str) -> None:
        idx = self._current_index(t.task.line)
        end = self._subtree_end(idx)
        indent = (self._line_indent(idx + 1) if end > idx
                  else self._line_indent(idx) + (2 if self._md() else 4))
        note = " " * indent + "- " + _escape_note(text)
        # Notes go before the subtasks, right after the task line and its other notes.
        at = idx + 1
        while at <= end:
            l = self._lines[at]
            if _blank(l):
                at += 1
                continue
            s = _item_start(l, self._plan.dialect())
            child_task = s + 2 < len(l) and l[s] == "[" and l[s + 2] == "]"
            if child_task or _indent_of(l) < indent:
                break
            at += 1
        self._insert(at, [note])

    def _add_link(self, t: TaskRef, key: str, id: str) -> None:
        # A link that closes a cycle (^id already waits, through its links, for this task) is not
        # made; a note says so (rather than refusing the whole edit for one such link).
        if t.task.id is not None and id:
            now = Plan.from_text(self.text(), self._plan.dialect())
            self_id = t.task.id
            todo = [id]
            seen: set[str] = set()
            cycle = False
            # A direct reversal (^id waits for this task itself) its caller undoes right after (a
            # blocker on one's own handoff); only a longer cycle is refused here.
            r = now.by_id(id)
            if r is not None and (self_id in r.task.depends_on or self_id in r.task.blocked_by):
                todo.clear()
            while todo and not cycle:
                at = todo.pop()
                if at == self_id:
                    cycle = True
                    break
                if at in seen:
                    continue
                seen.add(at)
                r = now.by_id(at)
                if r is not None:
                    todo.extend(r.task.depends_on)
                    todo.extend(r.task.blocked_by)
            if cycle:
                self.add_note(t, "Not made to wait for ^" + id + ": ^" + id
                              + " already waits for this task, so the link would make a cycle")
                return
        idx = self._current_index(t.task.line)
        end = self._subtree_end(idx)
        ref = "^" + id
        # An existing key: line (blocked-by:, depends:) among the task's own children.
        head = key + ":"
        child_indent = -1
        for i in range(idx + 1, end + 1):
            l = self._lines[i]
            if _blank(l):
                continue
            if child_indent < 0:
                child_indent = _indent_of(l)
            if _indent_of(l) != child_indent:
                continue
            c = l[_item_start(l, self._plan.dialect()):]
            if c.startswith(head):
                if ref not in l:
                    self._lines[i] = l.rstrip(" ") + ", " + ref
                    self._changed = True
                return
        md = self._md()
        if child_indent < 0:
            child_indent = self._line_indent(idx) + (len(self._marker_of(idx)) if md else 4)
        self._insert(idx + 1, [" " * child_indent + ("- " if md else "") + head + " " + ref])

    def add_blocked_by(self, t: TaskRef, id: str) -> None:
        """Add `id` to the task's blocked-by: (creating the line when missing)."""
        self._add_link(t, "blocked-by", id)

    def add_depends(self, t: TaskRef, id: str) -> None:
        """A depends: entry (its order: it waits until ^id is done or in review)."""
        self._add_link(t, "depends", id)

    def remove_blocked_by(self, t: TaskRef, id: str) -> bool:
        """Remove `id` from the task's blocked-by:. When none is left the line
        becomes the note "No longer blocked by ^id" (lines are never deleted).
        Returns False when the task was not blocked by it."""
        return self._remove_link(t, "blocked-by", id, "No longer blocked by ^")

    def remove_depends(self, t: TaskRef, id: str) -> bool:
        return self._remove_link(t, "depends", id, "No longer waits for ^")

    def _remove_link(self, t: TaskRef, key: str, id: str, gone: str) -> bool:
        head_key = key + ":"
        idx = self._current_index(t.task.line)
        end = self._subtree_end(idx)
        child_indent = -1
        for i in range(idx + 1, end + 1):
            l = self._lines[i]
            if _blank(l):
                continue
            if child_indent < 0:
                child_indent = _indent_of(l)
            if _indent_of(l) != child_indent:
                continue
            start = _item_start(l, self._plan.dialect())
            c = l[start:]
            if not c.startswith(head_key):
                continue
            keep: list[str] = []
            found = False
            lst = c[len(head_key):].replace(",", " ")
            for ref in lst.split(" "):
                if not ref:
                    continue
                bare = ref[1:] if ref[0] == "^" else ref
                if bare == id:
                    found = True
                else:
                    keep.append("^" + bare)
            if not found:
                return False
            head = l[:start]
            if not keep:
                self._lines[i] = head + gone + id
            else:
                self._lines[i] = head + head_key + " " + ", ".join(keep)
            self._changed = True
            return True
        return False

    def reword_criterion(self, t: TaskRef, index: int, text: str) -> None:
        """The text of criterion `index` (its status stays)."""
        if index >= len(t.task.criteria):
            raise MytaskError("no criterion " + str(index + 1))
        idx = self._current_index(t.task.criteria[index].line)
        l = self._lines[idx]
        s = _item_start(l, self._plan.dialect())
        if l[s:s + 3] == "( )":
            e = s + 3
        else:
            e = l.find(" ", s)
            if e == -1:
                e = len(l)
        one = trim(text).replace("\n", " ")
        now = l[:e] + " " + one
        if now != l:
            self._lines[idx] = now
            self._changed = True

    def remove_criterion(self, t: TaskRef, index: int, why: str) -> None:
        """Criterion `index` becomes a note saying what it was, and why it went (its evidence
        kept as a note)."""
        if index >= len(t.task.criteria):
            raise MytaskError("no criterion " + str(index + 1))
        c = t.task.criteria[index]
        idx = self._current_index(c.line)
        l = self._lines[idx]
        pad = l[:_item_start(l, self._plan.dialect())]
        note = "Removed criterion: " + c.description
        if trim(why):
            note += " (" + trim(why) + ")"
        note = note.replace("\n", " ")
        l = pad + note
        self._lines[idx] = l
        self._changed = True
        # Its evidence, a line below it, becomes a note beside it.
        if idx + 1 < len(self._lines):
            nxt = self._lines[idx + 1]
            ns = _item_start(nxt, self._plan.dialect())
            if not _blank(nxt) and _indent_of(nxt) > _indent_of(l) and nxt[ns:].startswith("evidence:"):
                self._lines[idx + 1] = pad + "Its evidence: " + trim(nxt[ns + 9:])

    def set_criterion(self, t: TaskRef, index: int, status: CriterionStatus,
                      evidence: str | None = None) -> None:
        """Set the status of the task's `index`th (0-based) acceptance criterion,
        and its evidence when given (replacing an existing evidence: line)."""
        if index >= len(t.task.criteria):
            raise MytaskError("no criterion " + str(index + 1))
        c = t.task.criteria[index]
        md = self._md()
        idx = self._current_index(c.line)
        l = self._lines[idx]
        s = _item_start(l, self._plan.dialect())
        e = l.find(" ", s)
        if e == -1:
            e = len(l)
        # "( )" has a space inside.
        if l[s:s + 3] == "( )":
            e = s + 3
        marker = taskml.criterion_marker_ascii(status) if md else taskml.criterion_marker(status)
        if l[s:e] != marker:
            l = l[:s] + marker + l[e:]
            self._lines[idx] = l
            self._changed = True
        if evidence is None:
            return
        ev = evidence.replace('"', "'").replace("\n", " ")
        pad = " " * (_indent_of(l) + (len(self._marker_of(idx)) if md else 4))
        text = pad + ("- " if md else "") + 'evidence: "' + ev + '"'
        if idx + 1 < len(self._lines):
            nxt = self._lines[idx + 1]
            if (not _blank(nxt) and _indent_of(nxt) > _indent_of(l)
                    and nxt[_item_start(nxt, self._plan.dialect()):].startswith("evidence:")):
                if nxt != text:
                    self._lines[idx + 1] = text
                    self._changed = True
                return
        self._insert(idx + 1, [text])

    def add_criterion(self, t: TaskRef, text: str) -> None:
        """Add a pending acceptance criterion after the task's existing children."""
        idx = self._current_index(t.task.line)
        end = self._subtree_end(idx)
        md = self._md()
        indent = self._line_indent(idx) + (len(self._marker_of(idx)) if md else 4)
        line = " " * indent + ("- ( ) " if md else "○ ") + _escape_note(text)
        self._insert(end + 1, [line])

    def _token_spot(self, l: str, start: int) -> int:
        """Before the first @assignee or ^id that starts a word; -1 when none."""
        for i in range(start, len(l)):
            if (l[i] == "@" or l[i] == "^") and l[i - 1] == " ":
                return i - 1
        return -1

    def set_estimate(self, t: TaskRef, estimate: str) -> None:
        """Set the ~estimate ("3h"; replacing an existing one)."""
        e = normalize_estimate(estimate)
        if not e:
            return
        idx = self._current_index(t.task.line)
        l = self._lines[idx]
        token = "~" + e
        start = _item_start(l, self._plan.dialect()) + 3
        i = start
        while i + 1 < len(l):
            if l[i] == "~" and l[i - 1] == " " and l[i + 1] in _DIGITS:
                end = l.find(" ", i)
                if end == -1:
                    end = len(l)
                if l[i:end] != token:
                    self._lines[idx] = l[:i] + token + l[end:]
                    self._changed = True
                return
            i += 1
        at = self._token_spot(l, start)
        self._lines[idx] = l + " " + token if at == -1 else l[:at] + " " + token + l[at:]
        self._changed = True

    def add_tag(self, t: TaskRef, tag: str) -> None:
        """Add a #tag to the task line (no-op when it has it)."""
        if tag in t.task.tags:
            return
        idx = self._current_index(t.task.line)
        l = self._lines[idx]
        token = "#" + tag
        start = _item_start(l, self._plan.dialect()) + 3
        p = l.find(token, start) if start <= len(l) else -1
        while p != -1:
            if l[p - 1] == " " and (p + len(token) == len(l) or l[p + len(token)] == " "):
                return  # added in this edit
            p = l.find(token, p + 1)
        at = self._token_spot(l, start)
        self._lines[idx] = l + " " + token if at == -1 else l[:at] + " " + token + l[at:]
        self._changed = True

    def set_directive(self, key: str, value: str) -> None:
        """Set a front matter directive (`key: value`), creating the front
        matter when the plan has none."""
        line = key + ": " + value
        if self._lines and trim(self._lines[0]) == "---":
            for i in range(1, len(self._lines)):
                l = self._lines[i]
                if trim(l) == "---":
                    self._insert(i, [line])
                    return
                if l.startswith(key + ":"):
                    if l != line:
                        self._lines[i] = line
                        self._changed = True
                    return
        self._insert(0, ["---", line, "---", ""])

    def set_priority(self, t: TaskRef, priority: int) -> None:
        """Set the #pN priority (replacing an existing one)."""
        idx = self._current_index(t.task.line)
        l = self._lines[idx]
        token = "#p" + str(priority)
        start = _item_start(l, self._plan.dialect()) + 3
        i = start
        while i + 2 < len(l):
            if l[i] == "#" and l[i - 1] == " " and l[i + 1] == "p" and l[i + 2] in _DIGITS:
                end = i + 2
                while end < len(l) and l[end] in _DIGITS:
                    end += 1
                if end == len(l) or l[end] == " ":
                    if l[i:end] != token:
                        self._lines[idx] = l[:i] + token + l[end:]
                        self._changed = True
                    return
            i += 1
        # None: before the first @assignee or a trailing ^id, else at the end.
        at = self._token_spot(l, start)
        self._lines[idx] = l + " " + token if at == -1 else l[:at] + " " + token + l[at:]
        self._changed = True

    # -- new tasks ----------------------------------------------------------

    def _taken(self, x: str) -> bool:
        return self._plan.by_id(x) is not None or x in self._new_ids

    def _unique_id(self, base: str) -> str:
        root = slug(base, 24)
        id_ = root
        n = 2
        while self._taken(id_):
            id_ = root + "-" + str(n)
            n += 1
        self._new_ids.append(id_)
        return id_

    def _free_id(self, id: str) -> str:
        """A given id that is taken: the next free "<id>-N" (rather than refusing the whole edit;
        this is the one place every new task passes)."""
        out = id
        n = 2
        while self._taken(out):
            out = id + "-" + str(n)
            n += 1
        self._new_ids.append(out)
        return out

    def _render(self, t: NewTask, indent: int, marker: str) -> list[str]:
        pad = " " * indent
        line = pad + marker + "[" + taskml.status_marker(t.status) + "] " + _escape_text(t.description)
        if t.priority is not None:
            line += " #p" + str(t.priority)
        if t.estimate is not None and normalize_estimate(t.estimate):
            line += " ~" + normalize_estimate(t.estimate)
        if t.assignee:
            line += " @" + normalize_handle(t.assignee)
        for tag in t.tags:
            line += " #" + tag
        line += " ^" + t.id
        out = [line]
        md = self._md()
        child = pad + " " * (len(marker) if md else 4)
        item = "- " if md else ""
        if t.depends_on:
            out.append(child + item + "depends: " + ", ".join("^" + d for d in t.depends_on))
        if t.blocked_by:
            out.append(child + item + "blocked-by: " + ", ".join("^" + d for d in t.blocked_by))
        for n in t.notes:
            out.append(child + "- " + _escape_note(n))
        for c in t.criteria:
            out.append(child + item + "( ) " + trim(c))
        return out

    def _merge_into_twin(self, task: NewTask) -> str | None:
        if is_finished(task.status) or not normalized_title(task.description):
            return None
        key = _twin_key(task.description, task.assignee)
        if key in self._added_keys:
            into = self._added_keys[key]
        else:
            twin = self._plan.open_twin(task.description, task.assignee)
            if twin is not None:
                into = self.ensure_id(twin)
                # Where the second filing came from (its last note says who and from where).
                frm = first_line(task.notes[-1], 200) if task.notes else ""
                self.add_note(twin, "Filed again " + iso_timestamp()[:10]
                              + " (the twin check: same title and assignee)" + (": " + frm if frm else ""))
            else:
                if not task.id:
                    task.id = self._unique_id(task.description)
                else:
                    task.id = self._free_id(task.id)
                self._added_keys[key] = task.id
                return None
        self._twin_merges.append(TwinMerge(task.description, into))
        return into

    def _add_at(self, anchor: TaskRef, task: NewTask, as_child: bool) -> str:
        task = dataclasses.replace(task)  # the C++ takes it by value
        twin = self._merge_into_twin(task)
        if twin is not None:
            return twin
        if not task.id:
            task.id = self._unique_id(task.description)
        elif task.id not in self._new_ids:
            task.id = self._free_id(task.id)
        idx = self._current_index(anchor.task.line)
        end = self._subtree_end(idx)
        indent = self._line_indent(idx)
        if as_child:
            # Children line up with the anchor's existing child items.
            child_indent = -1
            for i in range(idx + 1, end + 1):
                if not _blank(self._lines[i]):
                    child_indent = self._line_indent(i)
                    break
            indent = child_indent if child_indent >= 0 else indent + (
                len(self._marker_of(idx)) if self._md() else 4)
        lines = self._render(task, indent, self._marker_of(idx))
        if as_child:
            self._insert(end + 1, lines)
        else:
            # Siblings added after the same task keep the order they were added in.
            added = self._after.get(anchor.task.line, 0)
            self._insert(end + 1 + added, lines)
            self._after[anchor.task.line] = added + len(lines)
        return task.id

    def add_subtask(self, parent: TaskRef, task: NewTask) -> str:
        """Add a subtask of `parent`, after its existing children. Returns the id."""
        return self._add_at(parent, task, True)

    def add_sibling(self, sibling: TaskRef, task: NewTask) -> str:
        """Add a task right after `sibling` (and its children). Returns the id."""
        return self._add_at(sibling, task, False)

    def add_to_section(self, title: str, task: NewTask, level: int = 2) -> str:
        """Add a top-level task at the end of the section with this heading,
        creating the section (at `level`) at the end of the plan when missing."""
        task = dataclasses.replace(task)  # the C++ takes it by value
        twin = self._merge_into_twin(task)
        if twin is not None:
            return twin
        if not task.id:
            task.id = self._unique_id(task.description)
        elif task.id not in self._new_ids:
            task.id = self._free_id(task.id)
        md = self._md()

        def heading_title(l: str) -> tuple[int, str] | None:
            """(level, title) of a heading line."""
            c = "#" if md else "="
            n = 0
            while n < len(l) and l[n] == c:
                n += 1
            if n == 0 or (md and n > 6) or (not md and n < 2) or (n < len(l) and l[n] != " "):
                return None
            t = trim(l[n:]).rstrip(c)
            return n, trim(t)

        # Skip front matter when looking for headings.
        start = 0
        if md and self._lines and trim(self._lines[0]) == "---":
            for i in range(1, len(self._lines)):
                if trim(self._lines[i]) == "---":
                    start = i + 1
                    break
        # The heading with this title, at `level` if there is one.
        heading = -1
        for i in range(start, len(self._lines)):
            t = heading_title(self._lines[i])
            if t is None or lower(t[1]) != lower(trim(title)):
                continue
            if t[0] == level or heading < 0:
                heading = i
            if t[0] == level:
                break
        rendered = self._render(task, 0, "- " if md else "")
        if heading < 0:
            add: list[str] = []
            if self._lines and not _blank(self._lines[-1]):
                add.append("")
            add.append("#" * max(1, min(level, 6)) + " " + title if md else "== " + title + " ==")
            add.append("")
            add.extend(rendered)
            self._insert(len(self._lines), add)
            return task.id
        end = len(self._lines)
        for i in range(heading + 1, len(self._lines)):
            if heading_title(self._lines[i]) is not None:
                end = i
                break
        # After the last list item of the section; keep any prose after it.
        last_item = -1
        for i in range(heading + 1, end):
            l = self._lines[i]
            if not _blank(l) and (_indent_of(l) > 0 or _item_start(l, self._plan.dialect()) > 0
                                  or l.startswith("[")):
                last_item = i
        if last_item < 0:
            add = [""] + rendered
            if heading + 1 < len(self._lines) and not _blank(self._lines[heading + 1]):
                add.append("")
            self._insert(heading + 1, add)
        else:
            self._insert(last_item + 1, rendered)
        return task.id

    def twin_merges(self) -> list[TwinMerge]:
        """The adds that went to an open twin."""
        return self._twin_merges

    # -- result -------------------------------------------------------------

    def text(self) -> str:
        """The edited text."""
        if not self._lines:
            return ""
        return "\n".join(self._lines) + ("\n" if self._trailing_newline else "")

    def changed(self) -> bool:
        return self._changed

    def check(self) -> CommitResult:
        """Validation only (no write)."""
        r = CommitResult()
        edited = Plan.from_text(self.text(), self._plan.dialect())
        if len(edited.errors()) > len(self._plan.errors()):
            r.error = "the edit would break the plan"
            r.diagnostics = list(edited.errors())
            return r
        r.ok = True
        return r

    def commit(self) -> CommitResult:
        """Validate and write the plan file. Nothing is written on failure."""
        r = self.check()
        path = self._plan.path()
        if not r.ok or not self._changed or path is None:
            return r
        on_disk = try_read_file(path)
        if on_disk is None or on_disk != self._plan.text():
            r.ok = False
            r.error = "the plan changed on disk since it was read"
            return r
        write_file_atomic(path, self.text())
        return r


# ---------------------------------------------------------------------------
# The twin cleanup
# ---------------------------------------------------------------------------


@dataclass
class TwinCleanup:
    """One merge of the twin cleanup: {old id, kept id, title}."""

    from_: str = ""
    into: str = ""
    title: str = ""


def merge_open_twins(plan: Plan, ed: PlanEditor) -> list[TwinCleanup]:
    """The cleanup of twins already in a plan: for each group of open tasks with the same
    normalized title and assignee, the first (in progress before pending, then plan order)
    stays; each other one is cancelled with the note "Duplicate of ^kept", so what waits
    for it waits for the kept one (follow_duplicates, unblock_resolved). Tasks without
    an id are given one. Returns one entry per merge: {old id, kept id, title}."""
    groups: dict[str, list[TaskRef]] = {}
    for r in plan.tasks():
        if is_finished(r.task.status) or not normalized_title(r.task.description):
            continue
        groups.setdefault(_twin_key(r.task.description, r.task.assignee or ""), []).append(r)
    out: list[TwinCleanup] = []
    date = iso_timestamp()[:10]
    for g in groups.values():
        if len(g) < 2:
            continue

        # The one with work in it stays: in progress or in review first, then plan order.
        def rank(r: TaskRef) -> int:
            s = r.task.status
            return 0 if s == TaskStatus.IN_PROGRESS or s == TaskStatus.REVIEW else 1

        g = sorted(g, key=rank)  # stable, as std::stable_sort
        keep = ed.ensure_id(g[0])
        for other in g[1:]:
            old = ed.ensure_id(other)
            # The kept one waiting for its twin would wait for itself.
            k = g[0].task
            if old in k.depends_on:
                ed.remove_depends(g[0], old)
            if old in k.blocked_by:
                ed.remove_blocked_by(g[0], old)
            ed.set_status(other, TaskStatus.CANCELLED)
            ed.add_note(other, "Duplicate of ^" + keep + " (the twin cleanup, " + date + ")")
            ed.add_note(g[0], "Twin ^" + old + " merged in (the twin cleanup, " + date + ")")
            out.append(TwinCleanup(old, keep, other.task.description))
    return out


def twin_cleanup_line(m: TwinCleanup) -> str:
    """ "^old -> ^kept  title": one line per merge."""
    return "^" + m.from_ + " -> ^" + m.into + "  " + m.title


def twin_cleanup_entry(merges: list[TwinCleanup]) -> str:
    """A changelog entry listing the merges ("" when none)."""
    if not merges:
        return ""
    e = "## " + iso_timestamp() + " · Twin tasks merged (same title and assignee)\n\n"
    for m in merges:
        e += "- " + twin_cleanup_line(m) + "\n"
    return e
