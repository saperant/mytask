# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Saku Rantamäki
"""Writers: TaskML text, Markdown and the JSON interchange format; JSON reader
(tasks/src/serialize.cpp)."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from .json import JsonParseError, json_dump, json_parse
from .model import (
    AgentContext,
    Comment,
    Criterion,
    CriterionStatus,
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
    ViewConfig,
    criterion_status_from_string,
    task_status_from_string,
    to_dialect,
)
from .text_util import BALLOT_X, CHECK, CIRCLE, HEAVY_BALLOT_X, HEAVY_CHECK, escape


@dataclass
class SerializeOptions:
    #: Surface syntax. Markdown output always uses two-space list nesting and
    #: writes directives as front matter; view, context and handoff blocks and
    #: includes are not written.
    dialect: Dialect = Dialect.TASKML
    #: Spaces per nesting level (ignored when use_tabs is true).
    indent_size: int = 4
    use_tabs: bool = False
    #: Emit comments, grouped at the top of the document (their original
    #: positions are not preserved).
    include_comments: bool = False


# ---------------------------------------------------------------------------
# TaskML writer
# ---------------------------------------------------------------------------

_YAML_SPECIAL = "\"'[]{}&*!|>%@`#,?-"


def _yaml_scalar(v: str) -> str:
    """Quote a front matter value when YAML would read it as something else."""
    plain = (bool(v) and ": " not in v and " #" not in v and v[0] not in _YAML_SPECIAL
             and v[-1] != " " and v[-1] != ":")
    if plain:
        return v
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _raw_value(j: Any) -> str | None:
    """The text of the {"raw": "..."} placeholder produced for non-JSON content."""
    if isinstance(j, dict) and len(j) == 1:
        r = j.get("raw")
        if isinstance(r, str):
            return r
    return None


def _id_list(ids: list[str]) -> str:
    return ", ".join("^" + i for i in ids)


class _Writer:
    def __init__(self, o: SerializeOptions):
        self.opts = replace(o)
        self.out: list[str] = []
        self.tail = ""  # the last two characters written
        self.md = False

    def write(self, doc: Document) -> str:
        if to_dialect(self.opts.dialect) == Dialect.MARKDOWN:
            return self.write_markdown(doc)
        line = self.line
        if self.opts.include_comments:
            for c in doc.comments:
                line(0, "// " + c.text)
            if doc.comments:
                self.blank()

        for name, value in doc.directives.items():
            line(0, "@" + name if not value else "@" + name + " " + value)
        if not doc.directives.empty():
            self.blank()

        for inc in doc.includes:
            line(0, "< " + inc.path)
        if doc.includes:
            self.blank()

        self.write_tasks(doc.tasks, 0)
        for s in doc.sections:
            self.blank()
            eq = "=" * (s.level if s.level > 0 else 2)
            line(0, eq + " " + s.title + " " + eq)
            self.write_tasks(s.tasks, 0)

        if doc.view is not None:
            self.blank()
            v = "---view:" + doc.view.type
            for k, val in doc.view.options.items():
                v += " " + k + "=" + val
            line(0, v)

        if doc.agent_context is not None:
            self.write_context(doc)

        if doc.handoff is not None:
            h = doc.handoff
            self.blank()
            line(0, "---handoff")
            line(0, "from: " + h.from_)
            line(0, "to: " + h.to)
            if h.reason is not None:
                line(0, 'reason: "' + h.reason + '"')
            if h.context is not None:
                raw = _raw_value(h.context)
                line(0, "context: " + (raw if raw is not None else json_dump(h.context)))
            line(0, "---")

        # Exactly one trailing newline, no leading blank lines.
        return self.finish()

    # ----- Markdown -----

    def write_markdown(self, doc: Document) -> str:
        self.md = True
        self.opts.use_tabs = False
        self.opts.indent_size = 2
        line = self.line
        if not doc.directives.empty():
            line(0, "---")
            # PORT: as in the C++, a directive name is written as it is; one the front matter
            # does not read back (a name that starts with '-' or '#') is lost on a round trip.
            for name, value in doc.directives.items():
                line(0, name + ": " + _yaml_scalar(value))
            line(0, "---")
            self.blank()
        if self.opts.include_comments and doc.comments:
            for c in doc.comments:
                line(0, "<!-- " + c.text + " -->")
            self.blank()
        self.write_tasks(doc.tasks, 0)
        for s in doc.sections:
            self.blank()
            level = 2 if s.level < 1 else (6 if s.level > 6 else s.level)
            # PORT: as in the C++, a title that ends in " #" (or is all '#') is not escaped, so
            # it reads back as a closing sequence: "## a #" parses as the section "a".
            line(0, "#" * level + " " + escape(s.title, False))
            self.blank()
            self.write_tasks(s.tasks, 0)
        return self.finish()

    def finish(self) -> str:
        out = "".join(self.out).strip("\n")
        return out + "\n" if out else ""

    def note_text(self, n: str) -> str:
        """A note's text. In Markdown a note is a list item like any other, so a
        start that would read as a task or a criterion is escaped."""
        e = escape(n, False)
        if not self.md:
            return e
        # e[0] == '[' && e[2] == ']' in bytes: e[1] is a single byte.
        task_like = len(e) >= 3 and e[0] == "[" and e[2] == "]" and e[1] < "\x80"
        crit_like = len(e) >= 3 and e[0] == "(" and e[2] == ")" and e[1] in " xX!"
        unicode_crit = bool(e) and e[0] in (CHECK, BALLOT_X, CIRCLE, HEAVY_CHECK, HEAVY_BALLOT_X)
        return "\\" + e if task_like or crit_like or unicode_crit else e

    def item(self, text: str) -> str:
        """List items in Markdown, bare lines in TaskML."""
        return "- " + text if self.md else text

    def write_context(self, doc: Document) -> None:
        ctx = doc.agent_context
        if ctx.metadata is not None:
            body = ctx.metadata
        else:
            # Built programmatically: emit fields that the directives don't cover.
            o: dict = {}
            agent = doc.directives.get("agent")
            agent_id = doc.directives.get("agent-id")
            if ctx.session_id is not None:
                o["session_id"] = ctx.session_id
            if ctx.model is not None and not (agent is not None and agent == ctx.model):
                o["model"] = ctx.model
            if ctx.started_at is not None:
                o["started_at"] = ctx.started_at
            if ctx.agent_id is not None and not (agent_id is not None and agent_id == ctx.agent_id):
                o["agent_id"] = ctx.agent_id
            if not o:
                return
            body = o
        self.blank()
        self.line(0, "---context")
        raw = _raw_value(body)
        if raw is not None:
            if raw:
                self.line(0, raw)
        else:
            self.line(0, json_dump(body, 2))
        self.line(0, "---")

    def write_tasks(self, tasks: list[Task], depth: int) -> None:
        for t in tasks:
            self.write_task(t, depth)

    def write_task(self, t: Task, depth: int) -> None:
        s = "[" + t.status.marker + "]"
        desc = escape(t.description, True)
        if desc:
            s += " " + desc
        if t.priority is not None:
            s += " #p" + str(t.priority)
        if t.estimate is not None:
            s += " ~" + t.estimate
        if t.assignee is not None:
            s += " @" + t.assignee
        for tag in t.tags:
            s += " #" + tag
        if t.due is not None:
            s += " !" + t.due
        if t.id is not None:
            s += " ^" + t.id
        line = self.line
        item = self.item
        line(depth, item(s))

        child = depth + 1
        if t.depends_on:
            line(child, item("depends: " + _id_list(t.depends_on)))
        if t.blocked_by:
            line(child, item("blocked-by: " + _id_list(t.blocked_by)))
        for n in t.notes:
            line(child, "-" if not n else "- " + self.note_text(n))
        self.write_tasks(t.subtasks, child)
        for c in t.criteria:
            cs = c.status.ascii_marker if self.md else c.status.marker
            if c.description:
                cs += " " + escape(c.description, False)
            line(child, item(cs))
            if c.evidence is not None:
                line(child + 1, item('evidence: "' + escape(c.evidence, False) + '"'))

    def line(self, depth: int, text: str) -> None:
        if self.opts.use_tabs:
            ind = "\t" * depth
        else:
            ind = " " * (depth * (self.opts.indent_size if self.opts.indent_size > 0 else 4))
        # Multi-line payloads (e.g. pretty JSON) are emitted as-is.
        chunk = ind + text + "\n"
        self.out.append(chunk)
        self.tail = (self.tail + chunk)[-2:]

    def blank(self) -> None:
        if self.out and not (len(self.tail) >= 2 and self.tail[0] == "\n"):
            self.out.append("\n")
            self.tail = self.tail[-1:] + "\n"


def to_taskml(document: Document, options: SerializeOptions | None = None, *, indent_size: int = 4,
              use_tabs: bool = False, include_comments: bool = False) -> str:
    """Write a document back as TaskML text in canonical form (or in
    options.dialect). Tokens are emitted in the recommended order:
      description #priority ~estimate @assignee #tags !due ^id
    For any document d: parse(to_taskml(d)).document == d (ignoring line
    numbers, comments and whitespace normalization of descriptions).
    Pass either a SerializeOptions or the keyword arguments."""
    if options is None:
        options = SerializeOptions(indent_size=indent_size, use_tabs=use_tabs, include_comments=include_comments)
    return _Writer(options).write(document)


def to_markdown(document: Document, options: SerializeOptions | None = None, *,
                include_comments: bool = False) -> str:
    """to_taskml() with options.dialect = Dialect.MARKDOWN."""
    o = replace(options) if options is not None else SerializeOptions(include_comments=include_comments)
    o.dialect = Dialect.MARKDOWN
    return _Writer(o).write(document)


# ---------------------------------------------------------------------------
# JSON interchange
# ---------------------------------------------------------------------------


def _task_to_json(t: Task) -> dict:
    o: dict = {"status": t.status.label, "description": t.description}
    if t.id is not None:
        o["id"] = t.id
    if t.priority is not None:
        o["priority"] = t.priority
    if t.estimate is not None:
        o["estimate"] = t.estimate
    if t.assignee is not None:
        o["assignee"] = t.assignee
    if t.tags:
        o["tags"] = list(t.tags)
    if t.due is not None:
        o["due"] = t.due
    if t.depends_on:
        o["dependsOn"] = list(t.depends_on)
    if t.blocked_by:
        o["blockedBy"] = list(t.blocked_by)
    if t.subtasks:
        o["subtasks"] = [_task_to_json(s) for s in t.subtasks]
    if t.criteria:
        a = []
        for c in t.criteria:
            co: dict = {"description": c.description, "status": c.status.label}
            if c.evidence is not None:
                co["evidence"] = c.evidence
            a.append(co)
        o["criteria"] = a
    if t.notes:
        o["notes"] = list(t.notes)
    return o


def to_json_value(document: Document) -> dict:
    """The JSON interchange format as Python data."""
    doc = document
    o: dict = {"version": doc.version}
    if not doc.directives.empty():
        o["directives"] = doc.directives.to_dict()
    o["tasks"] = [_task_to_json(t) for t in doc.tasks]
    if doc.sections:
        o["sections"] = [{"title": s.title, "level": s.level, "tasks": [_task_to_json(t) for t in s.tasks]}
                         for s in doc.sections]
    if doc.includes:
        o["includes"] = [{"path": i.path, "line": i.line} for i in doc.includes]
    if doc.view is not None:
        v: dict = {"type": doc.view.type}
        if not doc.view.options.empty():
            v["options"] = doc.view.options.to_dict()
        o["view"] = v
    if doc.agent_context is not None:
        c = doc.agent_context
        a: dict = {}
        if c.agent_id is not None:
            a["agentId"] = c.agent_id
        if c.model is not None:
            a["model"] = c.model
        if c.session_id is not None:
            a["sessionId"] = c.session_id
        if c.started_at is not None:
            a["startedAt"] = c.started_at
        if c.metadata is not None:
            a["metadata"] = c.metadata
        o["agentContext"] = a
    if doc.handoff is not None:
        h = doc.handoff
        a = {"from": h.from_, "to": h.to}
        if h.reason is not None:
            a["reason"] = h.reason
        if h.context is not None:
            a["context"] = h.context
        o["handoff"] = a
    if doc.comments:
        o["comments"] = [{"line": c.line, "text": c.text} for c in doc.comments]
    return o


def to_json(document: Document, indent: int | None = 2) -> str:
    """Convert to the JSON interchange format used by the reference
    implementation (camelCase keys; empty fields omitted). `indent` < 0 or
    None produces compact output."""
    return json_dump(to_json_value(document), -1 if indent is None else indent)


# --- reading ---

_NULL, _BOOL, _NUMBER, _STRING, _ARRAY, _OBJECT = range(6)
_TYPE_NAMES = ("null", "boolean", "number", "string", "array", "object")


def _type_of(v: Any) -> int:
    if v is None:
        return _NULL
    if isinstance(v, bool):
        return _BOOL
    if isinstance(v, (int, float)):
        return _NUMBER
    if isinstance(v, str):
        return _STRING
    if isinstance(v, (list, tuple)):
        return _ARRAY
    if isinstance(v, dict):
        return _OBJECT
    raise TypeError("value is not JSON serializable: " + repr(v))


def _fail(code: ErrorCode, msg: str):
    raise TaskMLError(msg, [Diagnostic(code, Severity.ERROR, 0, 0, msg, "")])


def _field(obj: dict, key: str, type_: int, where: str, required: bool = False) -> Any:
    v = obj.get(key)
    if v is None:
        if required:
            _fail(ErrorCode.MISSING_REQUIRED_FIELD, 'Missing required field "' + where + key + '"')
        return None
    if _type_of(v) != type_:
        _fail(ErrorCode.INVALID_FIELD_TYPE,
              'Invalid type for field "' + where + key + '": expected ' + _TYPE_NAMES[type_])
    return v


def _opt_string(obj: dict, key: str, where: str) -> str | None:
    v = _field(obj, key, _STRING, where)
    return v if v else None


def _string_list(obj: dict, key: str, where: str) -> list[str]:
    v = _field(obj, key, _ARRAY, where)
    if v is None:
        return []
    out = []
    for item in v:
        if not isinstance(item, str):
            _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid type for field "' + where + key + '[]": expected string')
        out.append(item)
    return out


def _to_int(d: int | float) -> int:
    # static_cast<int>(double): truncation.
    return int(d) if math.isfinite(d) else 0


def _task_from_json(j: Any, where: str, depth: int) -> Task:
    if depth > 1000:
        _fail(ErrorCode.INVALID_JSON, "Task nesting too deep")
    if not isinstance(j, dict):
        _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid type for field "' + where + '": expected object')
    w = where + "."
    t = Task()
    status = _field(j, "status", _STRING, w, True)
    st = task_status_from_string(status)
    if st is None:
        _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid value for field "' + w + 'status": "' + status + '"')
    t.status = st
    t.description = _field(j, "description", _STRING, w, True)
    t.id = _opt_string(j, "id", w)
    p = _field(j, "priority", _NUMBER, w)
    if p is not None:
        if not (math.isfinite(p) and p == math.floor(p) and 0 <= p <= 3):
            _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid value for field "' + w + 'priority": expected 0-3')
        t.priority = int(p)
    t.estimate = _opt_string(j, "estimate", w)
    t.assignee = _opt_string(j, "assignee", w)
    t.tags = _string_list(j, "tags", w)
    t.due = _opt_string(j, "due", w)
    t.depends_on = _string_list(j, "dependsOn", w)
    t.blocked_by = _string_list(j, "blockedBy", w)
    subs = _field(j, "subtasks", _ARRAY, w)
    if subs is not None:
        for i, s in enumerate(subs):
            t.subtasks.append(_task_from_json(s, w + "subtasks[" + str(i) + "]", depth + 1))
    crits = _field(j, "criteria", _ARRAY, w)
    if crits is not None:
        for i, c in enumerate(crits):
            cw = w + "criteria[" + str(i) + "]"
            if not isinstance(c, dict):
                _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid type for field "' + cw + '": expected object')
            cr = Criterion()
            cr.description = _field(c, "description", _STRING, cw + ".", True)
            cs = _field(c, "status", _STRING, cw + ".", True)
            cst = criterion_status_from_string(cs)
            if cst is None:
                _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid value for field "' + cw + '.status": "' + cs + '"')
            cr.status = cst
            cr.evidence = _opt_string(c, "evidence", cw + ".")
            t.criteria.append(cr)
    t.notes = _string_list(j, "notes", w)
    return t


def _tasks_from_json(arr: Any, where: str) -> list[Task]:
    if arr is None:
        return []
    return [_task_from_json(t, where + "[" + str(i) + "]", 0) for i, t in enumerate(arr)]


def from_json_value(data: Any) -> Document:
    """Read the JSON interchange format from Python data. Raises TaskMLError
    (E400/E402/E403)."""
    j = data
    if not isinstance(j, dict):
        _fail(ErrorCode.INVALID_FIELD_TYPE, "Invalid type for document: expected object")
    doc = Document()
    v = _field(j, "version", _STRING, "")
    if v:
        doc.version = v
    d = _field(j, "directives", _OBJECT, "")
    if d is not None:
        for k, val in d.items():
            if not isinstance(val, str):
                _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid type for field "directives.' + k + '": expected string')
            doc.directives.set(k, val)
    doc.tasks = _tasks_from_json(_field(j, "tasks", _ARRAY, ""), "tasks")
    secs = _field(j, "sections", _ARRAY, "")
    if secs is not None:
        for i, s in enumerate(secs):
            w = "sections[" + str(i) + "]"
            if not isinstance(s, dict):
                _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid type for field "' + w + '": expected object')
            sec = Section()
            sec.title = _field(s, "title", _STRING, w + ".", True)
            lv = _field(s, "level", _NUMBER, w + ".")
            if lv is not None:
                sec.level = _to_int(lv)
            sec.tasks = _tasks_from_json(_field(s, "tasks", _ARRAY, w + "."), w + ".tasks")
            doc.sections.append(sec)
    incs = _field(j, "includes", _ARRAY, "")
    if incs is not None:
        for i, inc in enumerate(incs):
            w = "includes[" + str(i) + "]"
            if not isinstance(inc, dict):
                _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid type for field "' + w + '": expected object')
            in_ = Include()
            in_.path = _field(inc, "path", _STRING, w + ".", True)
            ln = _field(inc, "line", _NUMBER, w + ".")
            if ln is not None:
                in_.line = _to_int(ln)
            doc.includes.append(in_)
    v = _field(j, "view", _OBJECT, "")
    if v is not None:
        vc = ViewConfig(_field(v, "type", _STRING, "view.", True))
        opts = _field(v, "options", _OBJECT, "view.")
        if opts is not None:
            for k, val in opts.items():
                if not isinstance(val, str):
                    _fail(ErrorCode.INVALID_FIELD_TYPE,
                          'Invalid type for field "view.options.' + k + '": expected string')
                vc.options.set(k, val)
        doc.view = vc
    a = _field(j, "agentContext", _OBJECT, "")
    if a is not None:
        c = AgentContext()
        c.agent_id = _opt_string(a, "agentId", "agentContext.")
        c.model = _opt_string(a, "model", "agentContext.")
        c.session_id = _opt_string(a, "sessionId", "agentContext.")
        c.started_at = _opt_string(a, "startedAt", "agentContext.")
        m = a.get("metadata")
        if m is not None:
            c.metadata = m
        doc.agent_context = c
    h = _field(j, "handoff", _OBJECT, "")
    if h is not None:
        ho = Handoff()
        f = _field(h, "from", _STRING, "handoff.")
        if f is not None:
            ho.from_ = f
        t = _field(h, "to", _STRING, "handoff.")
        if t is not None:
            ho.to = t
        ho.reason = _opt_string(h, "reason", "handoff.")
        ctx = h.get("context")
        if ctx is not None:
            ho.context = ctx
        doc.handoff = ho
    cs = _field(j, "comments", _ARRAY, "")
    if cs is not None:
        for i, c in enumerate(cs):
            w = "comments[" + str(i) + "]"
            if not isinstance(c, dict):
                _fail(ErrorCode.INVALID_FIELD_TYPE, 'Invalid type for field "' + w + '": expected object')
            cm = Comment()
            ln = _field(c, "line", _NUMBER, w + ".")
            if ln is not None:
                cm.line = _to_int(ln)
            cm.text = _field(c, "text", _STRING, w + ".", True)
            doc.comments.append(cm)
    return doc


def from_json(json: str) -> Document:
    """Parse the JSON interchange format. Raises TaskMLError (E400/E402/E403)."""
    try:
        j = json_parse(json)
    except JsonParseError as e:
        _fail(ErrorCode.INVALID_JSON, "Invalid JSON: " + str(e))
    return from_json_value(j)
