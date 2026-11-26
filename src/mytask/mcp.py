"""The mytask MCP server: task list tools for an AI agent.

  mytask mcp [-f PLAN.md]

It speaks MCP (JSON-RPC 2.0, one message per line) on stdin/stdout. Reading
tools answer from the list as it is; writing tools apply one validated plan
edit at a time: the editor refuses a change that would break the list, and a
write that fails leaves the file untouched.

The same queries and edits as the CLI: what `mytask list` and `mytask show`
print is what plan_list_tasks and plan_get_task answer with.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import IO, Any

import taskml
from taskml import CriterionStatus, TaskStatus, json_dump, json_parse

from mytask import __version__
from mytask.plan import NewTask, Plan, PlanEditor, TaskRef
from mytask.util import MytaskError, first_line, normalize_estimate, normalize_handle, trim
from mytask.views import (
    format_task_detail, matches, one_liner, overview_lines, status_from_word,
)

__all__ = ["McpServer", "serve"]

_MAX_LIST = 150
_WELCOME = ("Tools for a TaskML task list. Query it with plan_overview, plan_list_tasks and "
            "plan_get_task; manage it with plan_add_task, plan_update_task, plan_add_note, "
            "plan_add_dependency, plan_add_criterion and plan_check_criterion. Every write "
            "is validated: an edit that would break the list is refused, and the file never "
            "holds a half-applied change.")


# ---------------------------------------------------------------------------
# Small MCP helpers
# ---------------------------------------------------------------------------


def _str_arg(args: Any, key: str) -> str:
    v = args.get(key) if isinstance(args, dict) else None
    if isinstance(v, str):
        return trim(v)
    if isinstance(v, bool):
        return ""
    if isinstance(v, (int, float)):
        return str(int(v))
    return ""


def _int_arg(args: Any, key: str) -> int | None:
    v = args.get(key) if isinstance(args, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return int(v)


def _list_arg(args: Any, key: str) -> list[str]:
    v = args.get(key) if isinstance(args, dict) else None
    if not isinstance(v, list):
        return []
    return [str(x) for x in v if trim(str(x))]


def _bare(key: str) -> str:
    """^api -> api (a task id without the caret)."""
    key = trim(key)
    return key[1:] if key.startswith("^") else key


def _text_result(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _error_result(text: str) -> dict:
    return _text_result(text, True)


def _prop(type: str, description: str, values: list[str] | None = None) -> dict:
    p: dict = {"type": type, "description": description}
    if values:
        p["enum"] = list(values)
    return p


def _schema(props: list[tuple[str, Any]], required: list[str]) -> dict:
    return {"type": "object", "properties": dict(props), "required": list(required),
            "additionalProperties": False}


_READ_TOOLS = ("plan_overview", "plan_list_tasks", "plan_get_task", "plan_validate")


def _tool(name: str, description: str, input: dict) -> dict:
    return {"name": name, "description": description, "inputSchema": input, "annotations": {
        "readOnlyHint": name in _READ_TOOLS,
        "idempotentHint": name in _READ_TOOLS or name == "plan_remove_criterion",
        "openWorldHint": False,
    }}


def _status_prop() -> Any:
    return _prop("string", "pending, in_progress, completed, blocked, cancelled or review",
                ["pending", "in_progress", "completed", "blocked", "cancelled", "review"])


def _task_prop() -> Any:
    return _prop("string", "A task key: ^id (e.g. ^api), the id alone, or L<line>")


def _list_props() -> list[tuple[str, Any]]:
    return [
        ("assignee", _prop("string", "Only tasks with this assignee (@alice or alice)")),
        ("status", _status_prop()),
        ("tag", _prop("string", "Only tasks with this #tag")),
        ("text", _prop("string", "Words the title contains (any case, all of them)")),
        ("all", _prop("boolean", "Also finished and cancelled tasks (off: open tasks only)")),
    ]


def _status_from_word(word: str) -> TaskStatus | None:
    return status_from_word(word)


def _criterion_from_word(word: str) -> CriterionStatus | None:
    w = trim(word).lower()
    for s in CriterionStatus:
        if taskml.to_string(s).lower() == w:
            return s
    return None


# ---------------------------------------------------------------------------
# The server
# ---------------------------------------------------------------------------


class McpServer:
    """One plan file, served over MCP. Nothing in memory: every call reads the
    file (or edits it and writes it back) as it is now."""

    def __init__(self, plan_path: str | Path):
        self.path = Path(plan_path)

    # -- helpers -----------------------------------------------------------

    def _plan(self) -> Plan:
        return Plan.load(self.path)

    def _ref(self, plan: Plan, key: str) -> TaskRef:
        r = plan.find(key) if key else None
        if r is None:
            raise LookupError("no task %s in the list" % key)
        return r

    def _edit(self, fn) -> dict:
        """Read the plan, edit it, commit; the tool result. `fn(plan, editor,
        message)`; its `message` dict carries what the answer says."""
        plan = self._plan()
        message: dict[str, list[str]] = {"lines": []}
        if plan.errors():
            out = ["The list does not validate; fix it first:"]
            for d in plan.errors()[:8]:
                out.append("  " + d.format(plan.text()).splitlines()[0])
            return _error_result("\n".join(out))
        ed = PlanEditor(plan)
        try:
            fn(plan, ed, message)
        except (LookupError, ValueError, MytaskError, IndexError, OverflowError) as e:
            return _error_result(str(e))
        if not ed.changed():
            return _text_result("Nothing to change.")
        for m in ed.twin_merges():
            message["lines"].append('Not added: "%s" is the same work as open ^%s (a note was '
                                    "added there)." % (first_line(m.title, 80), m.into))
        r = ed.commit()
        if not r.ok:
            out = [r.error or "the edit was refused"]
            for d in r.diagnostics[:8]:
                out.append("  " + d.format(ed.text()).splitlines()[0])
            return _error_result("\n".join(out))
        body = " ".join(message["lines"]) if message["lines"] else "Updated."
        return _text_result(body)

    # -- tools --------------------------------------------------------------

    def tools(self) -> dict:
        """The tools/list result."""
        lst = [
            _tool("plan_overview",
                  "The list in one look: task counts per status, what is ready to work on, what "
                  "waits for what, validation errors.",
                  _schema([], [])),
            _tool("plan_list_tasks",
                  "The tasks, one line each ([status] title ^id @assignee #priority ~estimate), "
                  "to find a key for the other tools: open ones by default.",
                  _schema(_list_props(), [])),
            _tool("plan_get_task",
                  "One task in full: its place in the list, status, assignee, notes, acceptance "
                  "criteria (numbered), dependencies, blockers and who waits for it.",
                  _schema([("task", _task_prop())], ["task"])),
            _tool("plan_validate",
                  "Check the list: parse and semantic errors (duplicate ids, unknown or circular "
                  "dependencies), formatted with the offending lines.",
                  _schema([], [])),
            _tool("plan_add_task",
                  "Add a task at the end of a section (section; created at the end when missing), "
                  "or as a subtask (under: a task key), or right after one (after:). Its "
                  "dependencies are set in the same write. A task with the same title and "
                  "assignee as an open one is not added twice: the open one gets a note.",
                  _schema([("description", _prop("string", "The task, one line")),
                           ("section", _prop("string", "Ending section title; created at the end "
                                                       "when missing (default: end of the list)")),
                           ("under", _prop("string", "Task key: the new task becomes its subtask")),
                           ("after", _prop("string", "Task key: the new task goes right after it")),
                           ("status", _status_prop()),
                           ("assignee", _prop("string", "Who does it (a handle, without @)")),
                           ("priority", _prop("integer", "0 (highest) to 3")),
                           ("estimate", _prop("string", "How long: 4h, 2d, 1w")),
                           ("tags", {"type": "array", "items": {"type": "string"},
                                     "description": "Tags, without #"}),
                           ("notes", {"type": "array", "items": {"type": "string"},
                                      "description": "Notes on the task"}),
                           ("criteria", {"type": "array", "items": {"type": "string"},
                                         "description": "Acceptance criteria (pending), one line each"}),
                           ("depends_on", {"type": "array", "items": {"type": "string"},
                                           "description": "Task ids (^api or api) it waits for"}),
                           ("blocked_by", {"type": "array", "items": {"type": "string"},
                                            "description": "Task ids that block it"})],
                          ["description"])),
            _tool("plan_update_task",
                  "Change one task: status, assignee, priority or estimate. Only what you give "
                  "is changed.",
                  _schema([("task", _task_prop()),
                           ("status", _status_prop()),
                           ("assignee", _prop("string", "Who does it (a handle, without @)")),
                           ("priority", _prop("integer", "0 (highest) to 3")),
                           ("estimate", _prop("string", "How long: 4h, 2d, 1w"))],
                          ["task"])),
            _tool("plan_add_note",
                  "Add a note to a task (a child line, escaped so it stays text).",
                  _schema([("task", _task_prop()),
                           ("text", _prop("string", "The note, one line"))],
                          ["task", "text"])),
            _tool("plan_add_dependency",
                  "Make a task wait for another (kind depends: until it is done or in review; "
                  "kind blocked-by: until it is done). A link that would make a cycle is "
                  "refused; say so in your answer instead.",
                  _schema([("task", _task_prop()),
                           ("on", _prop("string", "The task it waits for (a task key)")),
                           ("kind", _prop("string", "depends or blocked-by",
                                          ["depends", "blocked-by"]))],
                          ["task", "on", "kind"])),
            _tool("plan_remove_dependency",
                  "Remove a depends: or blocked-by: link.",
                  _schema([("task", _task_prop()),
                           ("on", _prop("string", "The task it no longer waits for")),
                           ("kind", _prop("string", "depends or blocked-by",
                                          ["depends", "blocked-by"]))],
                          ["task", "on", "kind"])),
            _tool("plan_add_criterion",
                  "Add a pending acceptance criterion to a task.",
                  _schema([("task", _task_prop()),
                           ("text", _prop("string", "How the task is known to be done, one line"))],
                          ["task", "text"])),
            _tool("plan_check_criterion",
                  "Set the status of one acceptance criterion (numbered as in plan_get_task), "
                  "with the evidence of how it was checked.",
                  _schema([("task", _task_prop()),
                           ("number", _prop("integer", "The criterion's number (1-based)")),
                           ("status", _prop("string", "verified, failed or back to pending",
                                            ["verified", "failed", "pending"])),
                           ("evidence", _prop("string", "How it was checked (a command, a test); "
                                                        "kept with the criterion"))],
                          ["task", "number", "status"])),
            _tool("plan_remove_criterion",
                  "Remove an acceptance criterion: it becomes a note saying what it was.",
                  _schema([("task", _task_prop()),
                           ("number", _prop("integer", "The criterion's number (1-based)")),
                           ("why", _prop("string", "Why it went"))],
                          ["task", "number"])),
        ]
        return {"tools": lst}

    def call(self, name: str, args: Any) -> dict:
        """The tools/call result: {content: [{type: text, text}], isError}."""
        try:
            return self._call(name, args)
        except OSError as e:
            return _error_result("cannot read the list: " + str(e))

    def _call(self, name: str, args: Any) -> dict:
        if name == "plan_overview":
            return _text_result("\n".join(overview_lines(self._plan(), str(self.path))))
        if name == "plan_list_tasks":
            plan = self._plan()
            all_ = bool(args.get("all"))
            lines: list[str] = []
            for r in plan.tasks():
                if not matches(plan, r, assignee=_str_arg(args, "assignee"),
                               status=_str_arg(args, "status"), tag=_str_arg(args, "tag"),
                               text=_str_arg(args, "text"), open_only=not all_):
                    continue
                lines.append(one_liner(r) + "  (key " + r.key() + ")")
                if len(lines) >= _MAX_LIST:
                    lines.append("... and more")
                    break
            if not lines:
                return _text_result("No tasks." if all_ else "No open tasks.")
            return _text_result("\n".join(lines))
        if name == "plan_get_task":
            plan = self._plan()
            return _text_result(format_task_detail(plan, self._ref(plan, _str_arg(args, "task"))))
        if name == "plan_validate":
            plan = self._plan()
            if plan.ok() and not plan.warnings():
                return _text_result("The list validates cleanly.")
            out: list[str] = []
            for d in plan.errors():
                out.append(d.format(plan.text()))
            if plan.warnings():
                out.append("Warnings:")
                for w in plan.warnings():
                    out.append(w.format(plan.text()))
            return _text_result("\n\n".join(out) if out else "The list validates cleanly.")

        if name == "plan_add_task":
            return self._add_task(args)
        if name == "plan_update_task":
            return self._update_task(args)
        if name not in ("plan_add_note", "plan_add_dependency", "plan_remove_dependency",
                        "plan_add_criterion", "plan_check_criterion", "plan_remove_criterion"):
            return _error_result("unknown tool " + name)
        if name == "plan_add_note":
            return self._simple(args, "note")
        if name in ("plan_add_dependency", "plan_remove_dependency"):
            return self._dependency(args, name)
        if name == "plan_add_criterion":
            return self._simple(args, "add_criterion")
        if name == "plan_check_criterion":
            return self._criterion(args, check=True)
        return self._criterion(args, check=False)

    # -- the writes -----------------------------------------------------------

    def _add_task(self, args: Any) -> dict:
        description = _str_arg(args, "description")
        if not description:
            return _error_result("description is empty")
        nt = NewTask(description=description)
        word = _str_arg(args, "status")
        if word:
            st = _status_from_word(word)
            if st is None:
                raise ValueError("unknown status " + word)
            nt.status = st
        who = _str_arg(args, "assignee")
        if who:
            nt.assignee = normalize_handle(who)
        pr = _int_arg(args, "priority")
        if pr is not None and not 0 <= pr <= 3:
            raise ValueError("priority is 0 to 3")
        nt.priority = pr
        est = _str_arg(args, "estimate")
        if est:
            est = normalize_estimate(est)
            if not est:
                raise ValueError("estimate is not an estimate (4h, 2d, 1w)")
            nt.estimate = est
        nt.tags = [t.lstrip("#") for t in _list_arg(args, "tags")]
        nt.notes = _list_arg(args, "notes")
        nt.criteria = _list_arg(args, "criteria")
        deps = [_bare(d) for d in _list_arg(args, "depends_on")]
        blocked = [_bare(b) for b in _list_arg(args, "blocked_by")]
        nt.depends_on = deps
        nt.blocked_by = blocked
        under = _str_arg(args, "under")
        after = _str_arg(args, "after")
        section = _str_arg(args, "section")
        if sum(1 for x in (under, after, section) if x) > 1:
            raise ValueError("give at most one of under, after and section")

        def fn(plan: Plan, ed: PlanEditor, msg: dict) -> None:
            for d in deps + blocked:
                if plan.find("^" + d) is None:
                    raise LookupError("no task ^" + d + " in the list")
            before = {m.into for m in ed.twin_merges()}
            if under:
                nt.id = ed.add_subtask(self._ref(plan, under), nt)
            elif after:
                nt.id = ed.add_sibling(self._ref(plan, after), nt)
            else:
                nt.id = ed.add_to_section(section if section else "Tasks", nt)
            merged = {m.into for m in ed.twin_merges()} - before
            # A new task's links were rendered with it; a twin already stands in
            # the plan, whose ref the editor edits directly.
            if nt.id in merged:
                twin = plan.by_id(nt.id)
                for d in deps:
                    ed.add_depends(twin, d)
                for b in blocked:
                    ed.add_blocked_by(twin, b)
            else:
                msg["lines"].append("Added ^%s (%s)." % (nt.id, nt.description))

        return self._edit(fn)

    def _update_task(self, args: Any) -> dict:
        key = _str_arg(args, "task")
        if not key:
            return _error_result("task is empty")
        word = _str_arg(args, "status")
        if word and _status_from_word(word) is None:
            raise ValueError("unknown status " + word)
        who = _str_arg(args, "assignee")
        pr = _int_arg(args, "priority")
        if pr is not None and not 0 <= pr <= 3:
            raise ValueError("priority is 0 to 3")
        est = _str_arg(args, "estimate")
        if est:
            est = normalize_estimate(est)
            if not est:
                raise ValueError("estimate is not an estimate (4h, 2d, 1w)")

        def fn(plan: Plan, ed: PlanEditor, msg: dict) -> None:
            ref = self._ref(plan, key)
            if word:
                ed.set_status(ref, _status_from_word(word))
                msg["lines"].append("%s is %s." % (ref.key(), word.replace("_", " ")))
            if who:
                handle = normalize_handle(who)
                ed.set_assignee(ref, handle)
                msg["lines"].append("%s is @%s." % (ref.key(), handle))
            if pr is not None:
                ed.set_priority(ref, pr)
                msg["lines"].append("%s is #p%d." % (ref.key(), pr))
            if est:
                ed.set_estimate(ref, est)
                msg["lines"].append("%s is ~%s." % (ref.key(), est))

        return self._edit(fn)

    def _simple(self, args: Any, what: str) -> dict:
        text = _str_arg(args, "text")
        if not text:
            return _error_result("text is empty")

        def fn(plan: Plan, ed: PlanEditor, msg: dict) -> None:
            ref = self._ref(plan, _str_arg(args, "task"))
            if what == "note":
                ed.add_note(ref, text)
                msg["lines"].append("Note added to %s." % ref.key())
            else:
                ed.add_criterion(ref, text)
                msg["lines"].append("Criterion added to %s." % ref.key())

        return self._edit(fn)

    def _dependency(self, args: Any, name: str) -> dict:
        on = _str_arg(args, "on")
        kind = _str_arg(args, "kind")
        if kind not in ("depends", "blocked-by"):
            raise ValueError('kind is "depends" or "blocked-by"')
        id_ = _bare(on)

        def fn(plan: Plan, ed: PlanEditor, msg: dict) -> None:
            ref = self._ref(plan, _str_arg(args, "task"))
            self._ref(plan, on)  # the target must exist
            if name == "plan_add_dependency":
                if kind == "depends":
                    ed.add_depends(ref, id_)
                else:
                    ed.add_blocked_by(ref, id_)
                msg["lines"].append("%s now waits for ^%s (%s)." % (ref.key(), id_, kind))
            else:
                removed = (ed.remove_depends(ref, id_) if kind == "depends"
                           else ed.remove_blocked_by(ref, id_))
                if not removed:
                    raise LookupError("%s did not wait for ^%s" % (ref.key(), id_))
                msg["lines"].append("%s no longer waits for ^%s." % (ref.key(), id_))

        return self._edit(fn)

    def _criterion(self, args: Any, check: bool) -> dict:
        n = _int_arg(args, "number")
        if n is None or n < 1:
            raise ValueError("number is the criterion's number (1-based)")
        word = _str_arg(args, "status")
        st = _criterion_from_word(word) if check else None
        if check and st is None:
            raise ValueError('status is "verified", "failed" or "pending"')
        evidence = _str_arg(args, "evidence") or None

        def fn(plan: Plan, ed: PlanEditor, msg: dict) -> None:
            ref = self._ref(plan, _str_arg(args, "task"))
            if check:
                ed.set_criterion(ref, n - 1, st, evidence)
                msg["lines"].append("Criterion %d of %s is %s." % (n, ref.key(), word))
            else:
                ed.remove_criterion(ref, n - 1, _str_arg(args, "why"))
                msg["lines"].append("Criterion %d of %s removed (a note says what it was)."
                                    % (n, ref.key()))

        return self._edit(fn)

    # -- the protocol ---------------------------------------------------------

    def handle(self, msg: Any) -> dict | None:
        """One JSON-RPC message; the response, or None for a notification."""
        id = msg.get("id") if isinstance(msg, dict) else None
        m = msg.get("method") if isinstance(msg, dict) else None
        method = m if isinstance(m, str) else ""
        if id is None:
            return None  # a notification (initialized, cancelled, ...)
        resp: dict = {"jsonrpc": "2.0", "id": id}
        params = msg["params"] if "params" in msg else {}

        def pfind(k: str) -> Any:
            return params.get(k) if isinstance(params, dict) else None

        if method == "initialize":
            v = pfind("protocolVersion")
            resp["result"] = {
                "protocolVersion": v if isinstance(v, str) else "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "mytask", "version": __version__},
                "instructions": _WELCOME,
            }
        elif method == "ping":
            resp["result"] = {}
        elif method == "tools/list":
            resp["result"] = self.tools()
        elif method == "tools/call":
            name = _str_arg(params, "name")
            call_args = pfind("arguments")
            try:
                resp["result"] = self.call(name, call_args if isinstance(call_args, dict) else {})
            except (LookupError, ValueError, MytaskError) as e:
                resp["result"] = _error_result(str(e))
        elif method in ("resources/list", "prompts/list"):
            resp["result"] = {("resources" if method == "resources/list" else "prompts"): []}
        else:
            resp["error"] = {"code": -32601, "message": "method not found: " + method}
        return resp

    def serve(self, in_: IO, out: IO) -> None:
        """Serve until end of input: one JSON-RPC message per line in, one
        response per line out."""
        in_ = getattr(in_, "buffer", in_)
        out = getattr(out, "buffer", out)
        binary_out = not isinstance(out, io.TextIOBase)
        for line in _lines(in_):
            if isinstance(line, bytes):
                line = line.decode("utf-8", "surrogateescape")
            if not trim(line):
                continue
            try:
                resp = self.handle(json_parse(line))
            except Exception as e:
                resp = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "parse error: " + str(e)}}
            if resp is not None:
                text = json_dump(resp) + "\n"
                out.write(text.encode("utf-8", "surrogateescape") if binary_out else text)
                out.flush()


def _lines(stream: IO):
    """Lines split at \\n only, without it."""
    for line in stream:
        if isinstance(line, bytes):
            yield line[:-1] if line.endswith(b"\n") else line
        else:
            yield line[:-1] if line.endswith("\n") else line


def serve(plan_path: str | Path, stdin: IO | None = None, stdout: IO | None = None) -> int:
    """What `mytask mcp` runs: serve on stdin/stdout until end of input."""
    McpServer(plan_path).serve(stdin if stdin is not None else sys.stdin,
                               stdout if stdout is not None else sys.stdout)
    return 0
