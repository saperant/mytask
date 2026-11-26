"""The mytask terminal UI: a tree of the tasks you can walk and change.

  mytask tui [-f PLAN.md]

Keys:
  up/down, PgUp/PgDn, Home, End   move
  Enter                             show the task in detail (bottom pane)
  space open · ~ in progress · x done · ! blocked · r review · - cancelled
  a assign · e estimate · p priority        (typed at the bottom)
  h  hide/show finished · g  the Gantt schedule on the screen
  R  reload the file · q  quit
"""

from __future__ import annotations

import curses

from taskml import TaskStatus
from taskml.gantt import ScheduleOptions, schedule

from mytask.plan import Plan, PlanEditor, is_finished
from mytask.util import MytaskError, normalize_estimate, normalize_handle
from mytask.views import counts_by_status, one_liner, status_word

__all__ = ["run"]

_STATUS_OF_KEY = {
    ord(" "): TaskStatus.PENDING, ord("~"): TaskStatus.IN_PROGRESS,
    ord("x"): TaskStatus.COMPLETED, ord("!"): TaskStatus.BLOCKED,
    ord("r"): TaskStatus.REVIEW, ord("-"): TaskStatus.CANCELLED,
}

_FOOTER = ("Enter detail · space/~/x/!/r/- status · a assign · e est · p prio"
           " · h hide done · g gantt · R reload · q quit")
_BAR_W = 40


class _State:
    def __init__(self, path: str):
        self.path = path
        self.plan: Plan | None = None
        self.rows: list[tuple[str, object]] = []  # ("section", title) | ("task", TaskRef)
        self.cursor = 0    # index into the visible rows (tree view)
        self.top = 0
        self.gantt_top = 0
        self.hide_finished = True
        self.message = ""
        self.detail = False
        self.view = "tree"


# ---------------------------------------------------------------------------
# The model on screen
# ---------------------------------------------------------------------------


def _open(state: _State) -> None:
    state.plan = Plan.load(state.path)
    rows: list[tuple[str, object]] = []
    last: tuple[str, ...] = ()
    for r in state.plan.tasks():
        if tuple(r.sections) != last:
            last = tuple(r.sections)
            if last:
                rows.append(("section", " / ".join(last)))
        rows.append(("task", r))
    state.rows = rows


def _visible(state: _State) -> list[int]:
    """Indices into state.rows shown: the section headers of sections that
    still hold a shown task, and the tasks the filter lets through."""
    show: list[int] = []
    headers: list[int] = []
    for i, (kind, item) in enumerate(state.rows):
        if kind == "section":
            headers.append(i)
        elif not state.hide_finished or not is_finished(item.task.status):
            show.extend(headers)
            headers.clear()
            show.append(i)
    return show


def _label(item: tuple[str, object], width: int) -> str:
    kind, r = item
    if kind == "section":
        text = " " + str(r)
    else:
        text = "  " * r.depth + one_liner(r)
        if r.task.id is None:
            text += "  {%s}" % r.key()
    if len(text) > width - 2:
        text = text[: width - 3].rstrip() + "…"
    return text


def _status_attribute(status: TaskStatus) -> int:
    pair = {"pending": 5, "in_progress": 4, "review": 6, "blocked": 3,
            "completed": 2, "cancelled": 7}.get(status_word(status), 0)
    if pair and curses.has_colors():
        return curses.color_pair(pair)
    if status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
        return curses.A_DIM
    return curses.A_NORMAL


def _gantt_lines(plan: Plan) -> list[str]:
    """The schedule drawn with block characters, one task per line."""
    sched = schedule(plan.doc(), ScheduleOptions())
    rows = sched.task_rows
    if not rows:
        return ["Nothing to schedule."]
    span = max(max((sched.position(r.end, True) for r in rows), default=1.0), 1.0)
    out = ["%s → %s   (lattice: the project; ▰ the task's span)" % (sched.start, sched.end)]
    for r in rows:
        x0 = int(sched.position(r.start) / span * _BAR_W)
        w = max(int((sched.position(r.end, True) - sched.position(r.start)) / span * _BAR_W), 1)
        x0 = min(x0, _BAR_W - 1)
        bar = "·" * x0 + "▰" * min(w, _BAR_W - x0)
        out.append("%-28s %s" % (r.title[:28], bar))
    return out


# ---------------------------------------------------------------------------
# Edits (through the plan editor, like the CLI)
# ---------------------------------------------------------------------------


def _commit(state: _State, ref, fn) -> str:
    """Apply one edit; the message to show."""
    try:
        plan = Plan.load(state.path)
        if plan.errors():
            return "The list does not validate; fix it first (mytask check)."
        ed = PlanEditor(plan)
        fn(ed, plan.ref_of(ref.task) or ref)
        result = ed.commit()
        if not result.ok:
            return result.error or "the edit was refused"
        return "Updated."
    except MytaskError as e:
        return str(e)


def _prompt(stdscr, question: str) -> str:
    """One line typed at the bottom of the screen."""
    curses.echo()
    height, width = stdscr.getmaxyx()
    try:
        stdscr.addstr(height - 1, 0, question[: width - 1])
        stdscr.refresh()
        raw = stdscr.getstr(height - 1, min(len(question), max(width - 12, 1)), 60)
    except curses.error:
        raw = b""
    curses.noecho()
    return raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else ""


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


def run(path: str) -> int:
    state = _State(path)
    try:
        _open(state)
    except MytaskError as e:
        print("mytask: " + str(e))
        return 2
    try:
        return curses.wrapper(_loop, state)
    except curses.error as e:
        print("mytask: the terminal is not usable (%s)" % e)
        return 2


def _loop(stdscr, state: _State) -> int:
    curses.curs_set(0)
    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        for i, fg in enumerate([curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_MAGENTA,
                                curses.COLOR_CYAN, curses.COLOR_WHITE, curses.COLOR_YELLOW],
                               start=2):
            curses.init_pair(i, fg, -1)
    while True:
        _draw(stdscr, state)
        key = stdscr.getch()
        if key in (ord("q"), ord("Q")):
            if state.view == "gantt":
                state.view, state.message = "tree", ""
                continue
            return 0
        if key == ord("R") or key == curses.KEY_RESIZE:
            try:
                _open(state)
                state.message = "Reloaded."
            except MytaskError as e:
                state.message = str(e)
            continue
        if state.view == "gantt":
            _gantt_keys(state, key)
        else:
            _tree_keys(stdscr, state, key)


def _tree_keys(stdscr, state: _State, key: int) -> None:
    vis = _visible(state)
    if not vis:
        state.message = "No tasks to show (h shows finished ones)."
        return
    state.cursor = max(0, min(state.cursor, len(vis) - 1))
    row = state.rows[vis[state.cursor]]
    if key in (curses.KEY_UP, ord("k")):
        state.cursor = max(0, state.cursor - 1)
    elif key in (curses.KEY_DOWN, ord("j")):
        state.cursor = min(len(vis) - 1, state.cursor + 1)
    elif key in (curses.KEY_PPAGE, ord("K")):
        state.cursor = max(0, state.cursor - 10)
    elif key in (curses.KEY_NPAGE, ord("J")):
        state.cursor = min(len(vis) - 1, state.cursor + 10)
    elif key == curses.KEY_HOME:
        state.cursor = 0
    elif key == curses.KEY_END:
        state.cursor = len(vis) - 1
    elif key in (curses.KEY_ENTER, 10, 13):
        state.detail = not state.detail
    elif key in (ord("h"), ord("H")):
        state.hide_finished = not state.hide_finished
    elif key in (ord("g"), ord("G")):
        state.view, state.gantt_top, state.message = "gantt", 0, "g: back to the tree"
    elif key in _STATUS_OF_KEY and row[0] == "task":
        status = _STATUS_OF_KEY[key]
        state.message = _commit(state, row[1], lambda ed, r: ed.set_status(r, status))
        _reload(state)
    elif key in (ord("a"), ord("e"), ord("p")) and row[0] == "task":
        question = {ord("a"): "assign to (a handle): ", ord("e"): "estimate (4h/2d/1w): ",
                    ord("p"): "priority 0-3: "}[key]
        value = _prompt(stdscr, question)
        state.message = _edit_field(state, row[1], key, value)
        _reload(state)


def _edit_field(state: _State, ref, key: int, value: str) -> str:
    if not value:
        return "Nothing to change."
    if key == ord("a"):
        return _commit(state, ref, lambda ed, r: ed.set_assignee(r, normalize_handle(value)))
    if key == ord("e"):
        est = normalize_estimate(value)
        if not est:
            return "An estimate is 4h, 2d or 1w."
        return _commit(state, ref, lambda ed, r: ed.set_estimate(r, est))
    try:
        p = int(value)
    except ValueError:
        return "A priority is 0, 1, 2 or 3."
    if not 0 <= p <= 3:
        return "A priority is 0, 1, 2 or 3."
    return _commit(state, ref, lambda ed, r: ed.set_priority(r, p))


def _reload(state: _State) -> None:
    try:
        _open(state)
    except MytaskError as e:
        state.message = str(e)


def _gantt_keys(state: _State, key: int) -> None:
    assert state.plan is not None
    n = len(_gantt_lines(state.plan))
    if key in (curses.KEY_UP, ord("k")):
        state.gantt_top = max(0, state.gantt_top - 1)
    elif key in (curses.KEY_DOWN, ord("j")):
        state.gantt_top = min(max(n - 1, 0), state.gantt_top + 1)
    else:
        state.view, state.message = "tree", ""


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------


def _draw(stdscr, state: _State) -> None:
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    plan = state.plan
    assert plan is not None
    c = counts_by_status(plan)
    head = "%s — %d open, %d done  [%s]" % (plan.directive("project", state.path),
                                           c["pending"] + c["in_progress"], c["completed"],
                                           state.path)
    _put(stdscr, 0, 0, head, width, curses.A_BOLD)
    if state.view == "gantt":
        for n, line in enumerate(_gantt_lines(plan)[state.gantt_top: height - 3]):
            _put(stdscr, 2 + n, 0, line, width)
    else:
        _draw_tree(stdscr, state, height, width)
    _put(stdscr, height - 2, 0, _FOOTER, width, curses.A_DIM)
    _put(stdscr, height - 1, 0, state.message, width,
         curses.A_REVERSE if state.message else curses.A_NORMAL)
    stdscr.refresh()


def _draw_tree(stdscr, state: _State, height: int, width: int) -> None:
    plan = state.plan
    assert plan is not None
    vis = _visible(state)
    state.cursor = max(0, min(state.cursor, len(vis) - 1)) if vis else 0
    body_top = 2
    detail_h = 0
    if state.detail and vis:
        kind, ref = state.rows[vis[state.cursor]]
        if kind == "task":
            from mytask.views import format_task_detail
            detail = format_task_detail(plan, ref).splitlines()
            detail_h = min(len(detail), max(height - body_top - 6, 3))
            box_top = height - detail_h - 3
            _put(stdscr, box_top, 0, "-" * min(width, 60), width, curses.A_DIM)
            for i, line in enumerate(detail[:detail_h]):
                _put(stdscr, box_top + 1 + i, 0, "  " + line, width)
    rows_h = max(height - body_top - detail_h - 3, 1)
    if state.cursor < state.top:
        state.top = state.cursor
    if state.cursor >= state.top + rows_h:
        state.top = state.cursor - rows_h + 1
    for n, row_i in enumerate(vis[state.top: state.top + rows_h]):
        kind, item = state.rows[row_i]
        text = _label((kind, item), width)
        attr = curses.A_BOLD if kind == "section" else _status_attribute(item.task.status)
        if vis and row_i == vis[min(state.cursor, len(vis) - 1)]:
            attr |= curses.A_REVERSE
        _put(stdscr, body_top + n, 0, text, width, attr)


def _put(stdscr, y: int, x: int, text: str, width: int, attr: int = curses.A_NORMAL) -> None:
    if y < 0 or x >= width:
        return
    try:
        stdscr.addstr(y, x, text[: width - 1], attr)
    except curses.error:
        pass
