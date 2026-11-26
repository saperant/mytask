# SPDX-License-Identifier: MIT
"""TaskML (https://taskml.dev) for Python.

Parse, validate, modify and serialize TaskML documents. A pure-Python port of
the taskml C++ library, with the API of its pybind11 bindings plus the C++
names myteam uses (ParseOptions, SerializeOptions, Dialect, to_string, ...).
taskml::Json is plain Python data: see json_dump / json_parse.

    >>> import taskml
    >>> doc = taskml.parse_or_raise("[ ] Write docs #p1 @alice ~2h")
    >>> doc.tasks[0].assignee
    'alice'
    >>> doc.tasks[0].status = taskml.TaskStatus.COMPLETED
    >>> print(doc.to_taskml(), end="")
    [x] Write docs #p1 ~2h @alice
"""

from .json import Json, JsonParseError, json_dump, json_parse
from .model import (
    SPEC_VERSION,
    VERSION_STRING,
    AgentContext,
    Comment,
    Criterion,
    CriterionStatus,
    Diagnostic,
    Dialect,
    Document,
    Error,
    ErrorCode,
    Handoff,
    Include,
    Section,
    Severity,
    StringMap,
    Task,
    TaskMLError,
    TaskStatus,
    ViewConfig,
    criterion_marker,
    criterion_marker_ascii,
    criterion_status_from_string,
    library_version,
    spec_version,
    standard_directives,
    standard_views,
    status_marker,
    task_status_from_string,
    to_string,
)
from .parser import ParseOptions, ParseResult, dialect_for_path, parse, parse_or_raise, parse_or_throw
from .serialize import SerializeOptions, from_json, from_json_value, to_json, to_json_value, to_markdown, to_taskml
from .validate import validate

__version__ = VERSION_STRING


def load(path, *, encoding="utf-8", **options):
    """Read and parse a plan file; raises TaskMLError on errors.

    The dialect follows the file name (see dialect_for_path) unless given.
    """
    options.setdefault("dialect", dialect_for_path(path))
    with open(path, encoding=encoding) as f:
        return parse_or_raise(f.read(), **options)


def dump(document, path, *, encoding="utf-8", dialect=None, **options):
    """Write a document to a plan file in canonical form, in the dialect of its name."""
    dialect = dialect or dialect_for_path(path)
    text = to_markdown(document, **options) if dialect == "markdown" else to_taskml(document, **options)
    with open(path, "w", encoding=encoding, newline="\n") as f:
        f.write(text)


__all__ = [
    "SPEC_VERSION",
    "AgentContext",
    "Comment",
    "Criterion",
    "CriterionStatus",
    "Diagnostic",
    "Dialect",
    "Document",
    "Error",
    "ErrorCode",
    "Handoff",
    "Include",
    "Json",
    "JsonParseError",
    "ParseOptions",
    "ParseResult",
    "Section",
    "SerializeOptions",
    "Severity",
    "StringMap",
    "Task",
    "TaskMLError",
    "TaskStatus",
    "ViewConfig",
    "__version__",
    "criterion_marker",
    "criterion_marker_ascii",
    "criterion_status_from_string",
    "dialect_for_path",
    "dump",
    "from_json",
    "from_json_value",
    "json_dump",
    "json_parse",
    "library_version",
    "load",
    "parse",
    "parse_or_raise",
    "parse_or_throw",
    "spec_version",
    "standard_directives",
    "standard_views",
    "status_marker",
    "task_status_from_string",
    "to_json",
    "to_json_value",
    "to_markdown",
    "to_string",
    "to_taskml",
    "validate",
]
