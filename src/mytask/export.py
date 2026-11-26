"""Exports of a task list for reporting: the reference JSON, CSV rows for
spreadsheets, and a Markdown status report."""

from __future__ import annotations

import csv
import io
import taskml

from mytask.plan import Plan, TaskRef, is_finished
from mytask.util import iso_timestamp
from mytask.views import status_word

__all__ = ["to_json_text", "to_csv_text", "to_markdown_report"]


def to_json_text(plan: Plan, indent: int = 2) -> str:
    """The plan as the TaskML reference JSON (taskml serialize.py)."""
    return taskml.to_json(plan.doc(), indent) + "\n"


_CSV_COLUMNS = [
    "section", "id", "line", "depth", "description", "status", "assignee",
    "priority", "estimate", "due", "tags", "depends_on", "blocked_by",
    "criteria", "criteria_verified",
]


def to_csv_text(plan: Plan) -> str:
    """One row per task (flat, subtasks included): what a spreadsheet opens."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(_CSV_COLUMNS)
    for r in plan.tasks():
        t = r.task
        w.writerow([
            " / ".join(r.sections),
            t.id or "",
            t.line,
            r.depth,
            t.description,
            status_word(t.status),
            t.assignee or "",
            t.priority if t.priority is not None else "",
            t.estimate or "",
            t.due or "",
            " ".join(t.tags),
            " ".join("^" + d for d in t.depends_on),
            " ".join("^" + d for d in t.blocked_by),
            len(t.criteria),
            sum(1 for c in t.criteria if c.status == taskml.CriterionStatus.VERIFIED),
        ])
    return out.getvalue()


def to_markdown_report(plan: Plan, path: str = "") -> str:
    """A Markdown status report: progress counts, the open tree section by
    section, what waits for what, and what is finished."""
    from mytask.views import counts_by_status, one_liner, waiting_tasks

    t = plan.directive("project", "")
    title = t if t else (path if path else "Task list")
    c = counts_by_status(plan)
    open_ = c["pending"] + c["in_progress"]
    total = sum(c.values())

    out: list[str] = []
    out.append("# %s" % title)
    out.append("")
    out.append("_Status report, %s_" % iso_timestamp())
    out.append("")
    out.append("- %d of %d tasks done" % (c["completed"], total))
    out.append("- %d open (pending %d, in progress %d, review %d, blocked %d)"
               % (open_, c["pending"], c["in_progress"], c["review"], c["blocked"]))
    out.append("- %d cancelled" % c["cancelled"])
    if total:
        out.append("- %.0f%% complete" % (100.0 * (c["completed"] + c["cancelled"]) / total))
    out.append("")

    out.append("## Open work")
    out.append("")
    current: tuple[str, ...] = ()
    any_open = False
    for r in plan.tasks():
        task = r.task
        if section_changed(r, current):
            current = tuple(r.sections)
            if current:
                out.append("")
                out.append("### " + " / ".join(current))
                out.append("")
        if is_finished(task.status):
            continue
        any_open = True
        line = "- [%s] %s" % (taskml.status_marker(task.status), task.description)
        bits = []
        if task.id is not None:
            bits.append("^" + task.id)
        if task.assignee is not None:
            bits.append("@" + task.assignee)
        if task.priority is not None:
            bits.append("#p" + str(task.priority))
        if task.estimate is not None:
            bits.append("~" + task.estimate)
        if task.due is not None:
            bits.append("!due " + task.due)
        for tag in task.tags:
            bits.append("#" + tag)
        out.append("  " * r.depth + line + ("  (%s)" % " ".join(bits) if bits else ""))
        unmet = plan.unmet_dependencies(r)
        holds = plan.active_blockers(r)
        if unmet or holds:
            why = ["waits for ^" + d for d in unmet] + ["blocked by ^" + b for b in holds]
            out.append("  " * r.depth + "  - *" + "; ".join(why) + "*")
    if not any_open:
        out.append("_Nothing open._")
    out.append("")

    wait = waiting_tasks(plan)
    if wait:
        out.append("## Dependencies in the way")
        out.append("")
        for r, deps, blocks in wait:
            why = ["^" + d for d in deps] + ["blocked by ^" + b for b in blocks]
            out.append("- %s — waits for %s" % (one_liner(r), ", ".join(why)))
        out.append("")

    if plan.errors():
        out.append("## The list does not validate")
        out.append("")
        for d in plan.errors():
            out.append("- `%s`" % d.format(plan.text()).splitlines()[0])
        out.append("")

    out.append("## Finished")
    out.append("")
    if c["completed"] + c["cancelled"] == 0:
        out.append("_None yet._")
    else:
        last: tuple[str, ...] = ()
        for r in plan.tasks():
            if not is_finished(r.task.status):
                continue
            if tuple(r.sections) != last:
                last = tuple(r.sections)
                if last:
                    out.append("")
                    out.append("**%s**" % " / ".join(last))
                    out.append("")
            out.append("- [%s] %s%s" % (taskml.status_marker(r.task.status), r.task.description,
                                        (" ^" + r.task.id) if r.task.id is not None else ""))
        out.append("")
    return "\n".join(out) + "\n"


def section_changed(ref: TaskRef, current: tuple[str, ...]) -> bool:
    return tuple(ref.sections) != current
