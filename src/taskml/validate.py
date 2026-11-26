# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Saku Rantamäki
"""Semantic validation (tasks/src/validate.cpp)."""

from __future__ import annotations

from .model import Diagnostic, Dialect, Document, ErrorCode, Severity, Task, _STANDARD_VIEWS, to_dialect
from .parser import ParseOptions, parse


def _make(code: ErrorCode, sev: Severity, line: int, msg: str, suggestion: str = "") -> Diagnostic:
    return Diagnostic(code, sev, line, 1 if line > 0 else 0, msg, suggestion)


_WHITE, _GRAY, _BLACK = range(3)


def validate_document(doc: Document) -> list[Diagnostic]:
    """Semantic validation of a document: duplicate IDs (E209), unknown
    dependencies (E303) and blockers (E306), circular dependencies (E304),
    invalid view type (E301), invalid priority (E106)."""
    out: list[Diagnostic] = []
    tasks = doc.all_tasks()

    # Duplicate IDs (E209) and invalid priorities (E106).
    by_id: dict[str, Task] = {}
    for t in tasks:
        if t.priority is not None and (t.priority < 0 or t.priority > 3):
            out.append(_make(ErrorCode.INVALID_PRIORITY, Severity.ERROR, t.line,
                             "Invalid priority " + str(t.priority) + ": expected #p0, #p1, #p2, or #p3"))
        if t.id is None:
            continue
        first = by_id.setdefault(t.id, t)
        if first is not t:
            out.append(_make(ErrorCode.DUPLICATE_TASK_ID, Severity.ERROR, t.line,
                             'Duplicate task ID "' + t.id + '"'
                             + (" (first defined on line " + str(first.line) + ")" if first.line else ""),
                             "Each ^id must be unique. Rename one of the duplicates."))

    # Unknown references (E303 / E306).
    for t in tasks:
        for dep in t.depends_on:
            if dep not in by_id:
                out.append(_make(ErrorCode.UNKNOWN_DEPENDENCY, Severity.ERROR, t.line,
                                 'Unknown task dependency "' + dep + '"',
                                 "Ensure the referenced task exists with a matching ^id"))
        for dep in t.blocked_by:
            if dep not in by_id:
                out.append(_make(ErrorCode.UNKNOWN_BLOCKER, Severity.ERROR, t.line,
                                 'Unknown blocker task "' + dep + '"',
                                 "Ensure the referenced task exists with a matching ^id"))

    # Circular dependencies (E304). Edges: task -> each task it waits for
    # (depends: and blocked-by:). Iterative DFS with colouring.
    color = {k: _WHITE for k in by_id}

    def edges(id_: str) -> list[str]:
        t = by_id[id_]
        return [d for d in t.depends_on if d in by_id] + [d for d in t.blocked_by if d in by_id]

    # Visit IDs in document order for deterministic output.
    order = [t.id for t in tasks if t.id is not None and by_id[t.id] is t]

    for root in order:
        if color[root] != _WHITE:
            continue
        color[root] = _GRAY
        stack: list[list] = [[root, edges(root), 0]]  # id, next, idx
        while stack:
            f = stack[-1]
            if f[2] >= len(f[1]):
                color[f[0]] = _BLACK
                stack.pop()
                continue
            n = f[1][f[2]]
            f[2] += 1
            if color[n] == _GRAY:
                # Report the cycle path.
                start = next(i for i, fr in enumerate(stack) if fr[0] == n)
                path = "".join("^" + fr[0] + " -> " for fr in stack[start:]) + "^" + n
                out.append(_make(ErrorCode.CIRCULAR_DEPENDENCY, Severity.ERROR, by_id[f[0]].line,
                                 "Circular dependency detected: " + path,
                                 "Remove one of the dependencies to break the cycle"))
            elif color[n] == _WHITE:
                color[n] = _GRAY
                stack.append([n, edges(n), 0])

    # View type (E301).
    if doc.view is not None and doc.view.type not in _STANDARD_VIEWS:
        out.append(_make(ErrorCode.INVALID_VIEW_TYPE, Severity.WARNING, 0,
                         'Invalid view type "' + doc.view.type
                         + '": expected list, kanban, tree, timeline, table, graph, or summary',
                         "Valid views: list, kanban, tree, timeline, table, graph, summary"))
    return out


def validate_text(text: str, dialect: Dialect | str = Dialect.TASKML) -> list[Diagnostic]:
    """Parse in strict mode (unknown directives reported) and run semantic
    validation. Returns all errors and warnings; empty means valid. Unknown
    directives are not reported for Markdown, whose front matter is
    open-ended."""
    d = to_dialect(dialect)
    # Markdown front matter is open-ended (team, goal, ...), so only TaskML
    # reports unknown directives.
    r = parse(text, ParseOptions(dialect=d, strict=True, allow_unknown_directives=d == Dialect.MARKDOWN))
    out = list(r.errors) + list(r.warnings)
    view_reported = any(x.code == ErrorCode.INVALID_VIEW_TYPE for x in out)
    for x in validate_document(r.document):
        if view_reported and x.code == ErrorCode.INVALID_VIEW_TYPE:
            continue
        out.append(x)
    out.sort(key=lambda x: (x.line, x.column))  # stable, like std::stable_sort
    return out


def validate(target: Document | str, dialect: Dialect | str = "taskml") -> list[Diagnostic]:
    """validate(document): semantic validation of a Document.
    validate(text, dialect='taskml'): strict parse + semantic validation; returns
    all diagnostics."""
    if isinstance(target, Document):
        return validate_document(target)
    return validate_text(target, dialect)
