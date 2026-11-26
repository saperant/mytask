"""Task queries and their text: what the CLI prints, the MCP answers with and
the TUI shows. One place, so the three agree."""

from __future__ import annotations

import taskml
from taskml import TaskStatus

from mytask.plan import Plan, TaskRef, is_finished, is_open
from mytask.util import first_line, flat_text, lower, trim

__all__ = [
    "status_word",
    "status_from_word",
    "counts_by_status",
    "one_liner",
    "ancestors_line",
    "matches",
    "ready_tasks",
    "waiting_tasks",
    "blocked_tasks",
    "overview_lines",
    "format_task_detail",
]

_ORDER = [TaskStatus.PENDING, TaskStatus.IN_PROGRESS, TaskStatus.REVIEW, TaskStatus.BLOCKED,
          TaskStatus.COMPLETED, TaskStatus.CANCELLED]

# What people and agents write: done for completed, doing for in progress...
_ALIASES = {
    "todo": "pending", "open": "pending", "waiting": "pending",
    "doing": "in_progress", "inprogress": "in_progress",
    "reviewing": "review",
    "stuck": "blocked", "held": "blocked",
    "done": "completed", "finished": "completed", "complete": "completed",
    "canceled": "cancelled", "dropped": "cancelled", "merged": "cancelled",
}


def status_word(s: TaskStatus) -> str:
    """ "in_progress" etc., the words the CLI and MCP take."""
    return taskml.to_string(s).lower()


def status_from_word(word: str) -> TaskStatus | None:
    """A status word or its everyday alias ("done" → COMPLETED); None unknown."""
    w = trim(word).lower().replace(" ", "_").replace("-", "_")
    for s in TaskStatus:
        if status_word(s) == w:
            return s
    return _by_word(_ALIASES.get(w, ""))


def _by_word(word: str) -> TaskStatus | None:
    if not word:
        return None
    for s in TaskStatus:
        if status_word(s) == word:
            return s
    return None


def counts_by_status(plan: Plan) -> dict[str, int]:
    """How many tasks each status has (every status named, finished ones too)."""
    out = {status_word(s): 0 for s in _ORDER}
    for r in plan.tasks():
        out[status_word(r.task.status)] += 1
    return out


def one_liner(ref: TaskRef) -> str:
    """ "[~] Build the API ^api @bob #p1 ~8h" — status, title and the tokens set."""
    t = ref.task
    out = "[" + taskml.status_marker(t.status) + "] " + t.description
    if t.id is not None:
        out += " ^" + t.id
    if t.assignee is not None:
        out += " @" + t.assignee
    if t.priority is not None:
        out += " #p" + str(t.priority)
    if t.estimate is not None:
        out += " ~" + t.estimate
    if t.due is not None:
        out += " !" + t.due
    return out


def section_of(ref: TaskRef) -> str:
    """The innermost section title, "" before the first heading."""
    return ref.sections[-1] if ref.sections else ""


def ancestors_line(ref: TaskRef) -> str:
    """ "Backend / Build API" — the section path plus the parent tasks."""
    out = list(ref.sections)
    for p in ref.parents:
        out.append(p.description)
    if out:
        out.append(ref.task.description)
        return " / ".join(out)
    return first_line(ref.task.description, 100)


def matches(plan: Plan, ref: TaskRef, *, status: str = "", assignee: str = "", tag: str = "",
            section: str = "", text: str = "", ready: bool = False,
            open_only: bool = False) -> bool:
    """The filters of `list` (all together): a status word, an assignee, a #tag,
    a section title (of any level of the path), words in the title (any case),
    open tasks only, and ready ones."""
    t = ref.task
    if open_only and is_finished(t.status):
        return False
    if status and status_word(t.status) != lower(trim(status)):
        return False
    if assignee and (t.assignee is None or lower(t.assignee) != lower(trim(assignee).lstrip("@"))):
        return False
    if tag and lower(trim(tag).lstrip("#")) not in [lower(x) for x in t.tags]:
        return False
    if section and lower(trim(section)) not in [lower(s) for s in ref.sections + [t.description]]:
        return False
    if text:
        for w in lower(text).split():
            if w not in lower(t.description):
                return False
    if ready and not plan.ready(ref):
        return False
    return True


def ready_tasks(plan: Plan) -> list[TaskRef]:
    """Open tasks that wait for nothing (their depends: are done or in review,
    their blocked-by: done)."""
    return [r for r in plan.tasks() if is_open(r.task.status) and plan.ready(r)]


def waiting_tasks(plan: Plan) -> list[tuple[TaskRef, list[str], list[str]]]:
    """Open tasks that wait: each with what it waits for (unmet depends:) and
    what blocks it (unfinished blocked-by:)."""
    out: list[tuple[TaskRef, list[str], list[str]]] = []
    for r in plan.tasks():
        if not is_open(r.task.status):
            continue
        deps = plan.unmet_dependencies(r)
        blocks = plan.active_blockers(r)
        if deps or blocks:
            out.append((r, deps, blocks))
    return out


def blocked_tasks(plan: Plan) -> list[tuple[TaskRef, list[str]]]:
    """Open tasks stopped by an open [!] task among their dependencies and
    blockers: each with what holds it."""
    out: list[tuple[TaskRef, list[str]]] = []
    for r in plan.tasks():
        if not is_open(r.task.status):
            continue
        reasons: list[str] = []
        for id_ in list(plan.unmet_dependencies(r)) + list(plan.active_blockers(r)):
            b = plan.by_id(id_)
            if b is not None and b.task.status == TaskStatus.BLOCKED:
                reasons.append("^" + id_ + " " + first_line(b.task.description, 60))
        if reasons:
            out.append((r, reasons))
    return out


def overview_lines(plan: Plan, path: str = "") -> list[str]:
    """The `status` report: counts, validation errors, ready work, what waits
    and what is blocked."""
    c = counts_by_status(plan)
    open_ = c["pending"] + c["in_progress"]
    out: list[str] = []
    title = plan.directive("project", "")
    head = title if title else (path if path else "Plan")
    total = open_ + c["review"] + c["blocked"] + c["completed"] + c["cancelled"]
    out.append(head)
    out.append("")
    out.append("%d open, %d done, %d cancelled — %d tasks"
               % (open_, c["completed"], c["cancelled"], total))
    out.append("pending %d, in progress %d, review %d, blocked %d"
               % (c["pending"], c["in_progress"], c["review"], c["blocked"]))
    if plan.errors():
        out.append("")
        out.append("The plan does not validate:")
        for d in plan.errors():
            out.append("  " + d.format(plan.text()))
    rd = ready_tasks(plan)
    out.append("")
    out.append("Ready: %d" % len(rd))
    for r in rd[:12]:
        out.append("  " + one_liner(r))
    if len(rd) > 12:
        out.append("  ... and %d more" % (len(rd) - 12))
    wait = waiting_tasks(plan)
    out.append("")
    out.append("Waiting: %d" % len(wait))
    for r, deps, blocks in wait[:12]:
        why = ["^" + d for d in deps] + ["blocked by ^" + b for b in blocks]
        out.append("  " + one_liner(r) + "  (on " + ", ".join(why) + ")")
    if len(wait) > 12:
        out.append("  ... and %d more" % (len(wait) - 12))
    blk = blocked_tasks(plan)
    if blk:
        out.append("")
        out.append("Held by an open [!] task: %d" % len(blk))
        for r, reasons in blk[:12]:
            out.append("  " + one_liner(r) + "  (" + "; ".join(reasons) + ")")
    return out


def format_task_detail(plan: Plan, ref: TaskRef) -> str:
    """One task in full: its place, its tokens, notes, criteria, dependencies,
    blockers and dependents."""
    t = ref.task
    out: list[str] = []
    out.append("Task: " + t.description)
    out.append("  at: " + ancestors_line(ref) + "  (line " + str(t.line) + ", " + ref.key() + ")")
    out.append("  status: [" + taskml.status_marker(t.status) + "] "
               + status_word(t.status).replace("_", " "))
    bits: list[str] = []
    if t.assignee is not None:
        bits.append("@" + t.assignee)
    if t.priority is not None:
        bits.append("#p" + str(t.priority))
    if t.estimate is not None:
        bits.append("~" + t.estimate)
    if t.due is not None:
        bits.append("!" + t.due)
    for tag in t.tags:
        bits.append("#" + tag)
    out.append("  " + (" ".join(bits) if bits else "(no assignee, priority, estimate, due or tags)"))
    for n in t.notes:
        out.append("  note: " + flat_text(n, 200))
    if t.depends_on or t.blocked_by:
        unmet = plan.unmet_dependencies(ref)
        holds = plan.active_blockers(ref)
        for d in t.depends_on:
            src = plan.find("^" + d)
            one = one_liner(src) if src is not None else "^" + d + " (unknown id)"
            out.append("  depends on: " + one + ("  [waiting]" if d in unmet else ""))
        for b in t.blocked_by:
            src = plan.find("^" + b)
            one = one_liner(src) if src is not None else "^" + b + " (unknown id)"
            out.append("  blocked by: " + one + ("  [waiting]" if b in holds else ""))
    for i, c in enumerate(t.criteria, 1):
        line = "  criterion %d: [%s] %s" % (i, taskml.criterion_marker_ascii(c.status), c.description)
        if c.evidence:
            line += "  evidence: " + c.evidence
        out.append(line)
    for sub in t.subtasks:
        out.append("  subtask: " + one_liner(TaskRef(sub)))
    dependents = plan.dependents(ref)
    if dependents:
        out.append("  who waits for this: " + ", ".join(r.key() for r in dependents))
    if is_open(t.status) and plan.ok():
        if plan.ready(ref):
            out.append("  ready: waits for nothing")
    return "\n".join(out)
