"""The mytask command line: query and manage one task list.

  mytask list -f PLAN.md --ready
  mytask add "Ship the release" --section Release --priority 0 --estimate 1d
  mytask done ^ship --note "Tagged v1.0"

Every write goes through the plan editor: validated before it is written,
and atomically — a broken list is never on disk.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import sys
from pathlib import Path

import taskml
from taskml import CriterionStatus, TaskStatus

import mytask
from mytask.chart import GanttChartOptions, generate_svg
from mytask.export import to_csv_text, to_json_text, to_markdown_report
from mytask.plan import (
    NewTask, Plan, PlanEditor, TaskRef, merge_open_twins, twin_cleanup_line,
)
from mytask.util import MytaskError, normalize_estimate, normalize_handle, trim
from mytask.views import (
    format_task_detail, matches, one_liner, overview_lines, status_from_word, status_word,
)

__all__ = ["main"]

K_DEFAULT_NAMES = ("PLAN.md", "plan.md", "TASKS.md", "tasks.md", "plan.taskml", "tasks.taskml")

_STATUS_HELP = "pending, in_progress, completed, blocked, cancelled, review"

_TEMPLATE = """---
project: {name}
created: {today}
---

## To do

- [ ] First task #p1 ~1d
"""


# ---------------------------------------------------------------------------
# Loading and editing
# ---------------------------------------------------------------------------


def _find_default_plan() -> str | None:
    for name in K_DEFAULT_NAMES:
        if Path(name).is_file():
            return name
    return None


def _plan_path(args: argparse.Namespace) -> str:
    if args.file:
        return args.file
    found = _find_default_plan()
    if found is None:
        raise MytaskError("no task list found (looked for %s); point at one with -f, or "
                          "create one with mytask init" % ", ".join(K_DEFAULT_NAMES))
    return found


def _load(path: str) -> Plan:
    try:
        return Plan.load(path)
    except MytaskError as e:
        raise MytaskError(str(e)) from None


def _print_diags(plan: Plan, with_source: bool = True) -> None:
    for d in plan.errors():
        print(d.format(plan.text()) if with_source else d.format(), file=sys.stderr)
    for d in plan.warnings():
        print(d.format(plan.text()) if with_source else d.format(), file=sys.stderr)


def _edit(path: str, fn) -> None:
    """Read, edit, validate, commit — one plan edit, like the MCP writes."""
    plan = _load(path)
    if plan.errors():
        print("The list does not validate; fix it first (mytask check):", file=sys.stderr)
        _print_diags(plan)
        raise MytaskError("refusing to edit an invalid list")
    ed = PlanEditor(plan)
    fn(plan, ed)
    if not ed.changed():
        print("Nothing to change.")
        return
    for m in ed.twin_merges():
        print('Not added: "%s" is the same work as open ^%s (a note was added there).'
              % (m.title, m.into))
    result = ed.commit()
    if not result.ok:
        print(result.error or "the edit was refused", file=sys.stderr)
        for d in result.diagnostics[:8]:
            print("  " + d.format(ed.text()).splitlines()[0], file=sys.stderr)
        raise MytaskError("nothing written")
    print("Updated %s." % path)


def _ref(plan: Plan, key: str) -> TaskRef:
    r = plan.find(key) if key else None
    if r is None:
        raise MytaskError("no task %s in the list" % key)
    return r


def _status_from_word(word: str) -> TaskStatus:
    s = status_from_word(word)
    if s is None:
        raise MytaskError("status is one of: " + _STATUS_HELP)
    return s


def _criterion_status_from_word(word: str) -> CriterionStatus:
    w = trim(word).lower()
    for s in CriterionStatus:
        if taskml.to_string(s).lower() == w:
            return s
    raise MytaskError("criterion status is one of: pending, verified, failed")


def _date(word: str) -> _dt.date:
    try:
        return _dt.date.fromisoformat(trim(word))
    except ValueError:
        raise MytaskError("a date is YYYY-MM-DD (got %s)" % word) from None


def _write(dest: str, out: str, what: str) -> None:
    if dest == "-":
        sys.stdout.write(out)
        return
    with open(dest, "w", encoding="utf-8", newline="\n") as f:
        f.write(out)
    print("Wrote %s (%s)." % (dest, what))


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    path = args.path or args.file or "PLAN.md"
    if Path(path).exists():
        raise MytaskError("%s already exists" % path)
    name = trim(path.rsplit("/", 1)[-1])
    for suffix in (".md", ".taskml", ".markdown"):
        name = name.removesuffix(suffix)
    out = _TEMPLATE.format(name=name.replace("_", " ").replace("-", " ").strip().capitalize(),
                           today=_dt.date.today().isoformat())
    print(out, end="", file=open(path, "w", encoding="utf-8", newline="\n"))
    print("Created %s. `mytask add \"...\"` adds work to it." % path)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    plan = _load(_plan_path(args))
    if plan.ok() and not plan.warnings():
        print("%s validates cleanly." % _plan_path(args))
        return 0
    _print_diags(plan)
    return 1 if plan.errors() else 0


def _list_line(ref: TaskRef) -> str:
    return one_liner(ref) + ("  {%s}" % ref.key() if ref.task.id is None else "")


def cmd_list(args: argparse.Namespace) -> int:
    plan = _load(_plan_path(args))
    refs = [r for r in plan.tasks()
            if matches(plan, r, status=args.status, assignee=args.assignee, tag=args.tag,
                       section=args.section, text=args.text, ready=args.ready,
                       open_only=not args.all)]
    if args.json:
        import json as _json
        rows = []
        for r in refs:
            t = r.task
            rows.append({
                "key": r.key(), "title": t.description, "status": status_word(t.status),
                "assignee": t.assignee, "priority": t.priority, "estimate": t.estimate,
                "due": t.due, "tags": list(t.tags), "dependsOn": list(t.depends_on),
                "blockedBy": list(t.blocked_by), "sections": list(r.sections), "depth": r.depth,
                "line": t.line,
            })
        _json.dump(rows, sys.stdout, indent=2)
        print()
        return 0
    if not refs:
        print("No tasks." if args.all else "No open tasks.")
        return 0
    last: tuple[str, ...] = ()
    for r in refs:
        if args.sections and tuple(r.sections) != last:
            last = tuple(r.sections)
            if last:
                print("## " + " / ".join(last))
        print(_list_line(r))
    if not plan.ok():
        print("(the list does not validate; mytask check shows why)", file=sys.stderr)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    plan = _load(_plan_path(args))
    ref = _ref(plan, args.task)
    print(format_task_detail(plan, ref))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    plan = _load(path)
    print("\n".join(overview_lines(plan, path)))
    return 0 if plan.ok() else 1


def _new_task_from_args(args: argparse.Namespace) -> NewTask:
    nt = NewTask(description=args.description)
    if args.status:
        nt.status = _status_from_word(args.status)
    if args.assignee:
        nt.assignee = normalize_handle(args.assignee)
    nt.priority = args.priority
    if args.estimate:
        nt.estimate = normalize_estimate(args.estimate) or ""
        if not nt.estimate:
            raise MytaskError("estimate is not an estimate (4h, 2d, 1w)")
    nt.tags = [t.lstrip("#") for t in args.tag]
    nt.notes = list(args.note)
    nt.criteria = list(args.criterion)
    for d in args.depends:
        nt.depends_on.append(d[1:] if d.startswith("^") else d)
    for b in args.blocked_by:
        nt.blocked_by.append(b[1:] if b.startswith("^") else b)
    if args.id:
        nt.id = args.id
    return nt


def cmd_add(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    nt = _new_task_from_args(args)
    anchors = sum(1 for x in (args.under, args.after, args.section) if x)
    if anchors > 1:
        raise MytaskError("give at most one of --under, --after, --section")
    added: list[str] = []

    def fn(plan: Plan, ed: PlanEditor) -> None:
        for d in nt.depends_on + nt.blocked_by:
            if plan.find("^" + d) is None:
                raise MytaskError("no task ^%s in the list" % d)
        before = {m.into for m in ed.twin_merges()}
        if args.under:
            nt.id = ed.add_subtask(_ref(plan, args.under), nt)
        elif args.after:
            nt.id = ed.add_sibling(_ref(plan, args.after), nt)
        else:
            nt.id = ed.add_to_section(args.section if args.section else "Tasks", nt)
        merged = {m.into for m in ed.twin_merges()} - before
        if nt.id not in merged:
            added.append(nt.id)

    _edit(path, fn)
    for id_ in added:
        print("Added ^%s (%s)." % (id_, nt.description))
    return 0


def cmd_set_status(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    status = _status_from_word(args.status)
    key = args.task

    def fn(plan: Plan, ed: PlanEditor) -> None:
        ref = _ref(plan, key)
        ed.set_status(ref, status)
        if args.note:
            ed.add_note(ref, " ".join(args.note))

    _edit(path, fn)
    print("%s is %s." % (key, status_word(status).replace("_", " ")))
    return 0


def cmd_assign(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    key = args.task
    handle = normalize_handle(args.assignee)

    def fn(plan: Plan, ed: PlanEditor) -> None:
        ref = _ref(plan, key)
        ed.set_assignee(ref, handle)

    _edit(path, fn)
    print("%s is @%s." % (key, handle))
    return 0


def cmd_field(args: argparse.Namespace) -> int:
    """One scalar field: priority, estimate or a tag."""
    path = _plan_path(args)
    key = args.task
    if args.field == "priority":
        if not 0 <= args.value <= 3:
            raise MytaskError("priority is 0 (highest) to 3")

        def fn(plan: Plan, ed: PlanEditor) -> None:
            ed.set_priority(_ref(plan, key), args.value)
    elif args.field == "estimate":
        est = normalize_estimate(args.value)
        if not est:
            raise MytaskError("estimate is not an estimate (4h, 2d, 1w)")

        def fn(plan: Plan, ed: PlanEditor) -> None:
            ed.set_estimate(_ref(plan, key), est)
    else:  # tag
        tag = args.value.lstrip("#")

        def fn(plan: Plan, ed: PlanEditor) -> None:
            ed.add_tag(_ref(plan, key), tag)

    _edit(path, fn)
    return 0


def cmd_note(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    key = args.task

    def fn(plan: Plan, ed: PlanEditor) -> None:
        ed.add_note(_ref(plan, key), args.text)

    _edit(path, fn)
    return 0


def cmd_dep(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    key = args.task
    target = args.on[1:] if args.on.startswith("^") else args.on
    add = args.action == "add"

    def fn(plan: Plan, ed: PlanEditor) -> None:
        ref = _ref(plan, key)
        _ref(plan, args.on)  # the target must exist
        if add:
            if args.kind == "depends":
                ed.add_depends(ref, target)
            else:
                ed.add_blocked_by(ref, target)
        else:
            ok = (ed.remove_depends(ref, target) if args.kind == "depends"
                  else ed.remove_blocked_by(ref, target))
            if not ok:
                raise MytaskError("%s did not wait for ^%s" % (ref.key(), target))

    _edit(path, fn)
    return 0


def cmd_criterion(args: argparse.Namespace) -> int:
    """criterion KEY add TEXT | set N STATUS [--evidence] | remove N [--why]"""
    path = _plan_path(args)
    key = args.task

    def number(word: str) -> int:
        try:
            n = int(word)
        except ValueError:
            raise MytaskError("a criterion number (got %s)" % word[:40]) from None
        if n < 1:
            raise MytaskError("a criterion number is 1-based")
        return n

    if args.action == "add":
        if not args.arg2:
            ed_action: tuple[str, int, str] = ("add", 0, args.arg1)
            if not args.arg1:
                raise MytaskError("add: give the criterion text")
        else:
            raise MytaskError("add: the criterion's text only (one argument)")
    elif args.action == "set":
        if not args.arg1 or not args.arg2:
            raise MytaskError("set: number then status (%s)" % "pending, verified, failed")
        ed_action = ("set", number(args.arg1), args.arg2)
    else:  # remove
        if not args.arg1 or args.arg2:
            raise MytaskError("remove: the criterion's number")
        ed_action = ("remove", number(args.arg1), "")

    def fn(plan: Plan, ed: PlanEditor) -> None:
        ref = _ref(plan, key)
        what, n, text = ed_action
        if what == "add":
            ed.add_criterion(ref, text)
        elif what == "set":
            ed.set_criterion(ref, n - 1, _criterion_status_from_word(text), args.evidence)
        else:
            ed.remove_criterion(ref, n - 1, args.why)

    _edit(path, fn)
    return 0


def cmd_dedup(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    plan = _load(path)
    if plan.errors():
        print("The list does not validate; fix it first (mytask check).", file=sys.stderr)
        return 1
    ed = PlanEditor(plan)
    merges = merge_open_twins(plan, ed)
    if not merges:
        print("No twins (no open tasks with the same title and assignee).")
        return 0
    for m in merges:
        print(twin_cleanup_line(m) + ("  [dry run]" if args.dry_run else ""))
    if args.dry_run:
        return 0
    result = ed.commit()
    if not result.ok:
        print(result.error or "the edit was refused", file=sys.stderr)
        return 1
    print("Updated %s." % path)
    return 0


def cmd_gantt(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    plan = _load(path)
    start = _date(args.start) if args.start else None
    options = taskml.gantt.ScheduleOptions(
        start=start, hours_per_day=args.hours_per_day,
        skip_weekends=not args.include_weekends, level_resources=not args.no_leveling,
        default_days=args.default_days)
    text = taskml.gantt.render_html(taskml.gantt.schedule(plan.doc(), options),
                                    title=plan.directive("project", path))
    out = args.output or (path.rsplit(".", 1)[0] + ".html")
    _write(out, text, "interactive Gantt chart")
    return 0


def cmd_chart(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    plan = _load(path)
    options = GanttChartOptions(
        start=_date(args.start) if args.start else None,
        hours_per_day=args.hours_per_day, include_weekends=args.include_weekends,
        level_resources=not args.no_leveling, default_days=args.default_days)
    svg = generate_svg(plan, path, options=options)
    out = args.output or (path.rsplit(".", 1)[0] + ".svg")
    _write(out, svg, "dependency chart")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    plan = _load(path)
    if args.format == "json":
        out, suffix = to_json_text(plan), ".json"
    elif args.format == "csv":
        out, suffix = to_csv_text(plan), ".csv"
    else:
        out, suffix = to_markdown_report(plan, path), "-report.md"
    dest = args.output or (path.rsplit(".", 1)[0] + suffix)
    _write(dest, out, args.format)
    return 0


def cmd_convert(args: argparse.Namespace) -> int:
    path = _plan_path(args)
    plan = _load(path)
    to_md = not args.to or args.to in ("md", "markdown")
    out = taskml.to_markdown(plan.doc()) if to_md else taskml.to_taskml(plan.doc())
    suffix = ".md" if to_md else ".taskml"
    dest = args.output or (path.rsplit(".", 1)[0] + suffix)
    _write(dest, out, "markdown" if to_md else "taskml")
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    from mytask.tui import run
    return run(_plan_path(args))


def cmd_mcp(args: argparse.Namespace) -> int:
    from mytask.mcp import serve
    return serve(_plan_path(args))


# ---------------------------------------------------------------------------
# The parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mytask", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-f", "--file", metavar="PLAN", help="the task list (default: PLAN.md, then "
                        "plan.md, TASKS.md, tasks.md, plan.taskml, tasks.taskml)")
    p.add_argument("--version", action="version", version="mytask " + mytask.__version__)
    sub = p.add_subparsers(dest="command", metavar="COMMAND", required=True)

    sp = sub.add_parser("init", help="create a starter task list")
    sp.add_argument("path", nargs="?", help="file to create (default: PLAN.md)")
    sp.set_defaults(fn=cmd_init)

    sp = sub.add_parser("check", help="validate the list; exit 1 when it has errors")
    sp.set_defaults(fn=cmd_check)

    sp = sub.add_parser("list", help="the tasks, one line each")
    _filters(sp)
    sp.add_argument("--json", action="store_true", help="JSON (a list of task objects)")
    sp.add_argument("--sections", action="store_true", default=True,
                    help="print section headings when they change")
    sp.add_argument("--no-sections", dest="sections", action="store_false")
    sp.set_defaults(fn=cmd_list, all=False, ready=False, status="", assignee="", tag="",
                    section="", text="")

    sp = sub.add_parser("show", help="one task in full")
    sp.add_argument("task", metavar="TASK", help="a key: ^id, id, or L<line>")
    sp.set_defaults(fn=cmd_show)

    sp = sub.add_parser("status", help="counts, ready work, what waits, what is blocked")
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("add", help="add a task (to a section, under another, or after one)")
    sp.add_argument("description", metavar="DESCRIPTION")
    sp.add_argument("--section", help="ending section; created when missing (default: Tasks)")
    sp.add_argument("--under", metavar="TASK", help="as a subtask of this task")
    sp.add_argument("--after", metavar="TASK", help="right after this task")
    _new_task_args(sp)
    sp.set_defaults(fn=cmd_add)

    for name, word in (("open", "pending"), ("start", "in_progress"), ("block", "blocked"),
                      ("review", "review"), ("cancel", "cancelled"), ("done", "completed")):
        sp = sub.add_parser(name, help="mark a task %s" % word.replace("_", " "))
        sp.add_argument("task", metavar="TASK")
        sp.add_argument("--note", action="append", default=[], help="a note to add with it")
        sp.set_defaults(fn=cmd_set_status, status=word)

    sp = sub.add_parser("set-status", help="set a task's status")
    sp.add_argument("task", metavar="TASK")
    sp.add_argument("status", help=_STATUS_HELP)
    sp.add_argument("--note", action="append", default=[], help="a note to add with it")
    sp.set_defaults(fn=cmd_set_status)

    sp = sub.add_parser("assign", help="set who does a task")
    sp.add_argument("task", metavar="TASK")
    sp.add_argument("assignee", metavar="HANDLE", help="a handle (@bob or bob)")
    sp.set_defaults(fn=cmd_assign)

    sp = sub.add_parser("priority", help="set the #pN priority (0 highest, 3 low)")
    sp.add_argument("task", metavar="TASK")
    sp.add_argument("value", type=int, metavar="0-3")
    sp.set_defaults(fn=cmd_field, field="priority", value_int=0, value="")

    sp = sub.add_parser("estimate", help="set the ~estimate (4h, 2d, 1w)")
    sp.add_argument("task", metavar="TASK")
    sp.add_argument("value", metavar="EST")
    sp.set_defaults(fn=cmd_field, field="estimate", value="")

    sp = sub.add_parser("tag", help="add a #tag")
    sp.add_argument("task", metavar="TASK")
    sp.add_argument("value", metavar="TAG")
    sp.set_defaults(fn=cmd_field, field="tag", value="")

    sp = sub.add_parser("note", help="add a note to a task")
    sp.add_argument("task", metavar="TASK")
    sp.add_argument("text", metavar="TEXT")
    sp.set_defaults(fn=cmd_note)

    for cmd, kind, word in (("dep", "depends", "depends:"), ("blocker", "blocked", "blocked-by:")):
        sp = sub.add_parser(cmd, help="manage a task's %s links" % word)
        sp.add_argument("task", metavar="TASK")
        sp.add_argument("action", choices=["add", "remove"])
        sp.add_argument("on", metavar="OTHER", help="the task it (no longer) waits for")
        sp.set_defaults(fn=cmd_dep, kind="depends" if cmd == "dep" else "blocked-by")

    sp = sub.add_parser("criterion", help="manage a task's acceptance criteria")
    sp.add_argument("task", metavar="TASK")
    sp.add_argument("action", choices=["add", "set", "remove"])
    sp.add_argument("arg1", nargs="?", default="", metavar="N|TEXT",
                    help="add: the criterion; set/remove: its number")
    sp.add_argument("arg2", nargs="?", default="", metavar="STATUS",
                    help="set: pending, verified, failed")
    sp.add_argument("--evidence", default=None, help="set: how it was checked")
    sp.add_argument("--why", default="", help="remove: why it went")
    sp.set_defaults(fn=cmd_criterion)

    sp = sub.add_parser("dedup", help="merge open twin tasks (same title and assignee)")
    sp.add_argument("--dry-run", action="store_true", help="only list the merges")
    sp.set_defaults(fn=cmd_dedup)

    sp = sub.add_parser("gantt", help="interactive HTML Gantt chart of the schedule")
    _chart_args(sp, html=True)
    sp.set_defaults(fn=cmd_gantt)

    sp = sub.add_parser("chart", help="dependency chart as an SVG image")
    _chart_args(sp, html=False)
    sp.set_defaults(fn=cmd_chart)

    sp = sub.add_parser("tui", help="terminal UI: browse, change, see the detail")
    sp.set_defaults(fn=cmd_tui)

    sp = sub.add_parser("export", help="export for reports and spreadsheets")
    sp.add_argument("format", choices=["json", "csv", "md"], help="json: the TaskML reference "
                   "format; csv: one row per task; md: a Markdown status report")
    sp.add_argument("-o", "--output", help="file to write (default: next to the list); - writes "
                   "to stdout")
    sp.set_defaults(fn=cmd_export)

    sp = sub.add_parser("convert", help="convert between the Markdown and TaskML dialects")
    sp.add_argument("--to", choices=["md", "markdown", "taskml"], help="default: the other one")
    sp.add_argument("-o", "--output", help="file to write; - writes to stdout")
    sp.set_defaults(fn=cmd_convert)

    sp = sub.add_parser("mcp", help="MCP server for AI agents on stdio (JSON-RPC)")
    sp.set_defaults(fn=cmd_mcp)

    return p


def _filters(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("-s", "--status", default="", help="pending, in_progress, completed, "
                    "blocked, cancelled, review")
    sp.add_argument("-a", "--assignee", default="", metavar="HANDLE")
    sp.add_argument("-t", "--tag", default="", metavar="TAG")
    sp.add_argument("--section", default="", metavar="TITLE")
    sp.add_argument("--text", default="", metavar="WORDS", help="words in the title (all of them)")
    sp.add_argument("--ready", action="store_true", help="open tasks that wait for nothing")
    sp.add_argument("--all", action="store_true", help="not only open tasks")


def _new_task_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--status", default="", help=_STATUS_HELP)
    sp.add_argument("--assignee", default="", metavar="HANDLE")
    sp.add_argument("--priority", type=int, default=None, metavar="0-3")
    sp.add_argument("--estimate", default="", metavar="EST")
    sp.add_argument("--id", default="", help="an explicit ^id (default: from the description)")
    sp.add_argument("--tag", action="append", default=[], metavar="TAG")
    sp.add_argument("--note", action="append", default=[], metavar="TEXT")
    sp.add_argument("--criterion", action="append", default=[], metavar="TEXT")
    sp.add_argument("--depends", action="append", default=[], metavar="^ID")
    sp.add_argument("--blocked-by", action="append", default=[], metavar="^ID")


def _chart_args(sp: argparse.ArgumentParser, html: bool) -> None:
    sp.add_argument("-o", "--output", help="file to write (%s); - writes to stdout"
                    % ("an .html page" if html else "an .svg image"))
    sp.add_argument("--start", default="", metavar="YYYY-MM-DD", help="first day of the project "
                    "(default: the plan's view, @created, or today)")
    sp.add_argument("--hours-per-day", type=float, default=8.0)
    sp.add_argument("--include-weekends", action="store_true",
                    help="Saturdays and Sundays are working days")
    sp.add_argument("--no-leveling", action="store_true", help="an assignee's tasks overlap")
    sp.add_argument("--default-days", type=float, default=1.0,
                    help="duration of leaf tasks without an estimate")


def _pull_file(argv: list) -> tuple[list, str]:
    """Take -f/--file out of argv wherever it stands (before or after the
    subcommand), so both `mytask -f P list` and `mytask list -f P` work."""
    file = ""
    out: list = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-f", "--file"):
            if i + 1 >= len(argv):
                raise MytaskError("--file needs the task list's path")
            file = argv[i + 1]
            i += 2
            continue
        if a.startswith("--file="):
            file = a[len("--file="):]
            i += 1
            continue
        out.append(a)
        i += 1
    return out, file


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        argv, file = _pull_file(argv)
    except MytaskError as e:
        print("mytask: " + str(e), file=sys.stderr)
        return 2
    parser = build_parser()
    args = parser.parse_args(argv)
    if file and not args.file:
        args.file = file
    try:
        return args.fn(args)
    except MytaskError as e:
        print("mytask: " + str(e), file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130