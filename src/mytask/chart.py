"""A dependency chart of a task list, as a standalone SVG.

The bars are placed by the taskml gantt scheduler (taskml.gantt.schedule): a
leaf task starts as soon as what it waits for is done, a parent task spans its
subtasks, and estimates set the widths. The chart is the schedule with its
dependency arrows drawn in: what waits for what, and when it can run.
"""

from __future__ import annotations

import datetime as _dt
import html
from typing import Optional

from taskml.gantt import Schedule, ScheduleOptions, schedule as _schedule

from mytask.plan import Plan
from mytask.util import iso_timestamp

__all__ = ["generate_svg", "GanttChartOptions"]

_STATUS_COLORS = {
    "pending": "#8d99ae",
    "in_progress": "#2563eb",
    "review": "#d97706",
    "blocked": "#dc2626",
    "completed": "#16a34a",
    "cancelled": "#9ca3af",
}
_MARKER_FILL = {"completed": "#16a34a", "cancelled": "#9ca3af"}

_ROW_H = 26
_BAR_H = 14
_LEFT = 320
_TOP = 92
_RIGHT = 48
_DAY = 24
_MIN_DAY = 4


class GanttChartOptions:
    """How the SVG is drawn (the schedule comes from ScheduleOptions)."""

    def __init__(self, *, start: Optional[_dt.date] = None, hours_per_day: float = 8.0,
                 include_weekends: bool = False, level_resources: bool = True,
                 default_days: float = 1.0):
        self.start = start
        self.hours_per_day = hours_per_day
        self.include_weekends = include_weekends
        self.level_resources = level_resources
        self.default_days = default_days


def generate_svg(plan: Plan, path: str = "", *, options: Optional[GanttChartOptions] = None) -> str:
    """The dependency chart of the plan as a self-contained SVG string."""
    o = options or GanttChartOptions()
    sched = _schedule(plan.doc(), ScheduleOptions(
        start=o.start, hours_per_day=o.hours_per_day, skip_weekends=not o.include_weekends,
        level_resources=o.level_resources, default_days=o.default_days))
    return _draw(sched, plan, path)


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------


def _esc(s) -> str:
    return html.escape(str(s), quote=True)


def _cut(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 1].rstrip(" ") + "…"


def _draw(sched: Schedule, plan: Plan, path: str) -> str:
    rows = sched.rows
    span_days = (sched.end - sched.start).days + 1
    day = max(_DAY if span_days <= 140 else max(140 * _DAY / span_days, _MIN_DAY), _MIN_DAY)
    width = _LEFT + span_days * day + _RIGHT
    height = _TOP + len(rows) * _ROW_H + 76
    parts: list[str] = []
    add = parts.append

    add('<?xml version="1.0" encoding="UTF-8"?>')
    add('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
        'viewBox="0 0 %d %d" font-family="system-ui, sans-serif">' % (width, height, width, height))
    add("  <title>%s</title>" % _esc(plan.directive("project", path or "Task list")))
    add('  <style>')
    add("    text { fill: #1f2937; font-size: 12px; }")
    add("    .hdr { font-size: 16px; font-weight: 600; }")
    add("    .axis { font-size: 10px; fill: #6b7280; }")
    add("    .dim { fill: #6b7280; }")
    add("    .arrow { stroke: #475569; stroke-width: 1.2; fill: none; marker-end: url(#head); }")
    add("    .depend { stroke: #475569; stroke-width: 1.2; fill: none; marker-end: url(#head); }")
    add("  </style>")
    add('  <defs>')
    add('    <marker id="head" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
        'markerHeight="7" orient="auto-start-reverse">')
    add('      <path d="M 0 0 L 10 5 L 0 10 z" fill="#475569"/>')
    add('    </marker>')
    add('  </defs>')
    add('  <rect width="100%%" height="100%%" fill="white"/>')

    # Header
    title = plan.directive("project", path or "Task list")
    add('  <text x="16" y="28" class="hdr">%s</text>' % _esc(title))
    add('  <text x="16" y="46" class="dim">Dependency chart, %s to %s · drawn %s</text>'
        % (sched.start.isoformat(), sched.end.isoformat(), iso_timestamp()[:10]))

    # Calendar: weekend shading and date ticks
    for k in range(span_days):
        d = sched.start + _dt.timedelta(days=k)
        x = _LEFT + k * day
        if d.weekday() >= 5 and sched.options.skip_weekends:
            add('  <rect x="%.1f" y="%d" width="%.1f" height="%d" fill="#f1f5f9"/>'
                % (x, _TOP - 14, day, _TOP - 14 + len(rows) * _ROW_H + 14))
        if d.weekday() == 0 or (span_days <= 21 and True) or k == 0:
            add('  <text x="%.1f" y="%d" class="axis">%s</text>'
                % (x + 2, _TOP - 20, (d.strftime("%b %d") if span_days > 21 else d.strftime("%d"))))
        if k:
            add('  <line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="#e5e7eb"/>'
                % (x, _TOP - 12, x, _TOP + len(rows) * _ROW_H))
    add('  <line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#9ca3af"/>'
        % (_LEFT, _TOP - 12, _LEFT, _TOP + len(rows) * _ROW_H))

    # Rows
    def row_y(i: int) -> int:
        return _TOP + i * _ROW_H + _ROW_H // 2

    for i, r in enumerate(rows):
        y = row_y(i)
        if r.kind == "section":
            add('  <text x="%d" y="%.0f" style="font-weight:600" fill="#111827">%s</text>'
                % (16, y + 4, _esc(_cut(r.title, 44))))
            add('  <line x1="0" y1="%.0f" x2="%d" y2="%.0f" stroke="#e5e7eb"/>'
                % (y + _ROW_H / 2, width, y + _ROW_H / 2))
            continue
        # Label
        indent = 24 + r.depth * 14
        label = _cut(r.title, (_LEFT - indent - 40) // 7)
        meta = ""
        if r.task.id is not None:
            meta += "^" + r.task.id
        if r.assignee:
            meta += (" " if meta else "") + "@" + r.assignee
        add('  <text x="%d" y="%.0f" fill="%s">%s</text>'
            % (indent, y + 4, "#374151" if r.status != "cancelled" else "#9ca3af", _esc(label)))
        add('  <text x="%d" y="%.0f" class="dim" style="font-size:10px">%s</text>'
            % (indent, y + 15, _esc(meta)))
        # Bar
        color = _STATUS_COLORS.get(r.status or "pending", "#8d99ae")
        x = _LEFT + sched.position(r.start) * day
        end_x = _LEFT + sched.position(r.end, is_end=True) * day
        w = max(end_x - x, 5.0)
        top = y - _BAR_H / 2
        finished = r.status in ("completed", "cancelled")
        bar_fill = "none" if not r.estimated else (_MARKER_FILL.get(r.status, color))
        add('  <rect x="%.1f" y="%.1f" width="%.1f" height="%d" rx="2" fill="%s" stroke="%s"%s/>'
            % (x, top, w, _BAR_H,
               "white" if r.is_summary else (bar_fill if not finished else color),
               color,
               ' stroke-dasharray="3,2" fill-opacity="0"' if r.is_summary else
               (' fill-opacity="0.35"' if not r.estimated else "")))
        # Due marker
        if r.due and not finished:
            dx = _LEFT + (r.due - sched.start).days * day
            add('  <path d="M %.1f %.1f l 0 %d l -3 3 l 6 0 z" fill="#dc2626"/>'
                % (dx, top - 3, _BAR_H + 6))
        # Dates text after the bar
        if r.estimated and r.duration_days >= 1:
            add('  <text x="%.1f" y="%.0f" class="axis" text-anchor="start">%.1fd</text>'
                % (end_x + 4, y + 4, r.duration_days))

    # Dependency arrows
    for i, r in enumerate(rows):
        if r.kind != "task":
            continue
        for p in r.predecessors:
            if p >= len(rows) or rows[p].kind != "task":
                continue
            src = rows[p]
            x1 = _LEFT + sched.position(src.end, is_end=True) * day
            y1 = row_y(p)
            x2 = _LEFT + sched.position(r.start) * day
            y2 = row_y(i)
            mid = x1 + min(12 + abs(y2 - y1) // 4, max(x2 - x1, 8) - 4)
            if x2 - x1 > 16:
                add('  <path class="arrow" d="M %.1f %.1f H %.1f V %.1f H %.1f"/>'
                    % (x1, y1, mid, y2, x2 - 2))
            else:
                straight = "M %.1f %.1f H %.1f" % (x1, y1, x2 - 2)
                add('  <path class="arrow" d="%s"/>'
                    % (straight if abs(y1 - y2) < 2
                       else "M %.1f %.1f H %.1f V %.1f H %.1f" % (x1, y1, mid, y2, x2 - 2)))

    # Legend
    ly = _TOP + len(rows) * _ROW_H + 14
    lx = 16
    for word, color in _STATUS_COLORS.items():
        add('  <rect x="%d" y="%d" width="10" height="10" rx="2" fill="%s"/>' % (lx, ly, color))
        add('  <text x="%d" y="%d">%s</text>' % (lx + 14, ly + 9, word.replace("_", " ")))
        lx += 24 + 7.2 * len(word)
    add('  <line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#475569" stroke-width="1.2" '
        'marker-end="url(#head)"/>' % (lx + 12, ly + 5, lx + 36, ly + 5))
    add('  <text x="%d" y="%d">depends / blocked by</text>' % (lx + 42, ly + 9))
    add('</svg>')
    return "\n".join(parts) + "\n"
