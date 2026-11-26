# SPDX-License-Identifier: MIT
"""The taskml C++ test suite (tasks/tests/test_main.cpp), test for test."""

from __future__ import annotations

from pathlib import Path

import pytest

from taskml import (
    AgentContext,
    Criterion,
    CriterionStatus,
    Dialect,
    Document,
    Error,
    ErrorCode,
    Handoff,
    Include,
    JsonParseError,
    ParseOptions,
    Section,
    SerializeOptions,
    Task,
    TaskStatus,
    ViewConfig,
    dialect_for_path,
    from_json,
    json_dump,
    json_parse,
    library_version,
    parse,
    parse_or_throw,
    spec_version,
    to_json,
    to_markdown,
    to_taskml,
    validate,
)
from taskml.model import StringMap, VERSION_STRING


def ok_parse(src: str, opts: ParseOptions | None = None):
    r = parse(src, opts or ParseOptions())
    assert r.errors == [], "\n".join(e.format(src) for e in r.errors)
    return r


def has_code(ds, code) -> bool:
    return any(d.code == code for d in ds)


def taskml_data_dir() -> Path:
    """The test data: tests/data (the spec example, among others)."""
    return Path(__file__).resolve().parents[1] / "data"


def read_file(path) -> str:
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def spec_example() -> str:
    return read_file(taskml_data_dir() / "spec_example.taskml")


# ---------------------------------------------------------------------------
# Directives
# ---------------------------------------------------------------------------


def test_directives_basic():
    r = ok_parse("@project My Project\n@sprint Sprint 1\n@version 1.1\n@author Alice")
    d = r.document.directives
    assert d.get("project") == "My Project"
    assert d.get("sprint") == "Sprint 1"
    assert d.get("version") == "1.1"
    assert d.get("author") == "Alice"
    assert r.document.version == "1.1"
    assert d.size() == 4
    assert r.warnings == []


def test_directives_custom_and_order():
    r = ok_parse("@x-team backend\n@x-milestone Q1-2026\n")
    assert r.document.directives.get("x-team") == "backend"
    assert r.document.directives.get("x-milestone") == "Q1-2026"
    assert r.document.directives.items()[0][0] == "x-team"


def test_directives_after_comment():
    r = ok_parse("// header\n@project Test\n[ ] Task")
    assert r.document.directives.value_or("project", "") == "Test"
    assert len(r.document.comments) == 1


def test_directives_unknown_warns_when_disallowed():
    o = ParseOptions(allow_unknown_directives=False)
    r = ok_parse("@team core\n@x-ok fine\n@project P", o)
    assert len(r.warnings) == 1
    assert has_code(r.warnings, ErrorCode.UNKNOWN_DIRECTIVE)


def test_directive_without_value_warns():
    r = ok_parse("@project\n")
    assert has_code(r.warnings, ErrorCode.EXPECTED_DIRECTIVE_VALUE)
    assert r.document.directives.get("project") == ""


def test_agent_directives():
    r = ok_parse("@agent claude-3\n@agent-id session-abc123\n")
    assert r.document.agent_context is not None
    assert r.document.agent_context.model == "claude-3"
    assert r.document.agent_context.agent_id == "session-abc123"


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


def test_all_statuses():
    r = ok_parse("[ ] a\n[~] b\n[x] c\n[!] d\n[-] e\n[?] f\n[X] g")
    t = r.document.tasks
    assert len(t) == 7
    assert t[0].status == TaskStatus.PENDING
    assert t[1].status == TaskStatus.IN_PROGRESS
    assert t[2].status == TaskStatus.COMPLETED
    assert t[3].status == TaskStatus.BLOCKED
    assert t[4].status == TaskStatus.CANCELLED
    assert t[5].status == TaskStatus.REVIEW
    assert t[6].status == TaskStatus.COMPLETED
    assert t[0].description == "a"
    assert t[0].line == 1


def test_unknown_status_warns():
    r = ok_parse("[y] nope\n[ ] yes")
    assert len(r.document.tasks) == 1
    assert has_code(r.warnings, ErrorCode.UNKNOWN_STATUS)


def test_all_tokens():
    r = ok_parse("[ ] Implement auth #p0 ~8h @bob #backend !2026-01-20 ^auth-1")
    t = r.document.tasks[0]
    assert t.description == "Implement auth"
    assert t.priority == 0
    assert t.estimate == "8h"
    assert t.assignee == "bob"
    assert len(t.tags) == 1
    assert t.tags[0] == "backend"
    assert t.due == "2026-01-20"
    assert t.id == "auth-1"


def test_priorities_and_estimates():
    r = ok_parse("[ ] a #p0\n[ ] b #p1\n[ ] c #p2\n[ ] d #p3 ~1d\n[ ] e ~5d")
    for i in range(4):
        assert r.document.tasks[i].priority == i
    assert r.document.tasks[3].estimate == "1d"
    assert r.document.tasks[4].estimate == "5d"


def test_tokens_in_middle_of_description():
    r = ok_parse("[!] Deploy to production #p0 - waiting for security review")
    t = r.document.tasks[0]
    assert t.description == "Deploy to production - waiting for security review"
    assert t.priority == 0


def test_tokens_require_word_boundary():
    r = ok_parse("[ ] Email bob@example.com about issue#42 and C# ~ maybe x^2")
    t = r.document.tasks[0]
    assert t.description == "Email bob@example.com about issue#42 and C# ~ maybe x^2"
    assert t.assignee is None
    assert t.tags == []
    assert t.id is None


def test_token_lookalikes_are_text():
    r = ok_parse("[ ] Ship ~1y and #project and !important ~4hours")
    t = r.document.tasks[0]
    assert t.estimate is None
    assert t.priority is None
    assert len(t.tags) == 1
    assert t.tags[0] == "project"
    assert t.description == "Ship ~1y and and !important ~4hours"


def test_week_estimates_accepted():
    r = ok_parse("[ ] Big job ~2w")
    assert r.document.tasks[0].estimate == "2w"
    assert r.warnings == []
    strict = ParseOptions(strict=True)
    assert has_code(parse("[ ] Big job ~2w", strict).warnings, ErrorCode.INVALID_ESTIMATE_FORMAT)


def test_nested_notes_and_continuations():
    r = ok_parse(
        "[ ] Task\n"
        "  - Contract map:\n"
        "    - Buffer API -> ^core (@auditor)\n"
        "    - File I/O\n"
        "      wrapped continuation\n"
        "  - Back at top\n"
        "  [ ] Sub\n"
        "    - sub note\n"
        "      continues here\n"
        "  - parent note again\n")
    assert r.warnings == []
    t = r.document.tasks[0]
    assert len(t.notes) == 5
    assert t.notes[1] == "Buffer API -> ^core (@auditor)"
    assert t.notes[2] == "File I/O wrapped continuation"
    assert t.notes[3] == "Back at top"
    assert t.notes[4] == "parent note again"
    assert t.subtasks[0].notes[0] == "sub note continues here"
    # Without a preceding note, deeper text is still unrecognized.
    r2 = ok_parse("[ ] a\n    stray text")
    assert has_code(r2.warnings, ErrorCode.UNEXPECTED_TOKEN)


def test_invalid_priority_is_tag_with_warning():
    r = ok_parse("[ ] a #p7")
    assert r.document.tasks[0].priority is None
    assert r.document.tasks[0].tags[0] == "p7"
    assert has_code(r.warnings, ErrorCode.INVALID_PRIORITY)


def test_invalid_date_warns():
    r = ok_parse("[ ] a !2026-02-30")
    assert r.document.tasks[0].due == "2026-02-30"
    assert has_code(r.warnings, ErrorCode.INVALID_DATE_FORMAT)
    r2 = ok_parse("[ ] a !2024-02-29")
    assert r2.warnings == []


def test_multiple_assignees_warns():
    r = ok_parse("[ ] a @alice @bob")
    assert r.document.tasks[0].assignee == "bob"
    assert has_code(r.warnings, ErrorCode.MULTIPLE_ASSIGNEES)


def test_escapes():
    r = ok_parse("[ ] Use \\#hashtag and \\@mention, path C:\\temp \\\\#x")
    t = r.document.tasks[0]
    assert t.description == "Use #hashtag and @mention, path C:\\temp \\#x"
    assert t.tags == []
    assert t.assignee is None


def test_empty_description_warns():
    r = ok_parse("[ ] #p1")
    assert r.document.tasks[0].description == ""
    assert has_code(r.warnings, ErrorCode.EXPECTED_DESCRIPTION)


def test_strict_token_order():
    strict = ParseOptions(strict=True)
    good = ok_parse("[ ] Task description #p0 ~4h @alice #backend !2026-01-15 ^task-1", strict)
    assert good.warnings == []

    bad = ok_parse("[ ] Task ~4h #p0", strict)
    assert len(bad.warnings) == 1
    assert bad.warnings[0].message == "Token order: priority should appear before estimate"
    assert bad.warnings[0].code == ErrorCode.TOKEN_ORDER_VIOLATION

    bad2 = ok_parse("[ ] Task ^task-1 !2026-01-15", strict)
    assert len(bad2.warnings) == 1
    assert "due date" in bad2.warnings[0].message

    lax = ok_parse("[ ] Task ~4h #p0")
    assert lax.warnings == []


# ---------------------------------------------------------------------------
# Hierarchy
# ---------------------------------------------------------------------------


def test_subtasks_and_deep_nesting():
    r = ok_parse("[ ] Level 0\n    [ ] Level 1a\n        [ ] Level 2\n    [ ] Level 1b\n[ ] Root 2")
    assert len(r.document.tasks) == 2
    t = r.document.tasks[0]
    assert len(t.subtasks) == 2
    assert len(t.subtasks[0].subtasks) == 1
    assert t.subtasks[0].subtasks[0].description == "Level 2"
    assert t.subtasks[1].description == "Level 1b"


def test_two_space_and_tab_indentation():
    r = ok_parse("[ ] a\n  [ ] b\n    [ ] c\n[ ] d\n\t[ ] e")
    assert len(r.document.tasks) == 2
    assert r.document.tasks[0].subtasks[0].subtasks[0].description == "c"
    assert r.document.tasks[1].subtasks[0].description == "e"


def test_inconsistent_indentation_is_error():
    r = parse("[ ] a\n    [ ] b\n  [ ] c")
    assert has_code(r.errors, ErrorCode.INCONSISTENT_INDENTATION)
    # Recovery: c is still attached to a.
    assert len(r.document.tasks[0].subtasks) == 2
    with pytest.raises(Error) as exc:
        parse_or_throw("[ ] a\n    [ ] b\n  [ ] c")
    assert "Line 3" in str(exc.value)
    assert len(exc.value.diagnostics) == 1


def test_notes_dependencies_criteria():
    r = ok_parse(
        "[ ] Deploy ^deploy-1\n"
        "    depends: ^setup-ci, ^security-review\n"
        "    blocked-by: ^ops\n"
        "    - Must support full-text search\n"
        "    - Consider \\#hashtags\n"
        "    ✓ Status 200 for valid request\n"
        "      evidence: \"curl output shows 200 OK\"\n"
        "    [✗] Session persists\n"
        "    ○ Pending one\n"
        "    ✔ heavy check\n")
    t = r.document.tasks[0]
    assert len(t.depends_on) == 2
    assert t.depends_on[0] == "setup-ci"
    assert t.depends_on[1] == "security-review"
    assert t.blocked_by[0] == "ops"
    assert len(t.notes) == 2
    assert t.notes[0] == "Must support full-text search"
    assert t.notes[1] == "Consider #hashtags"
    assert len(t.criteria) == 4
    assert t.criteria[0].status == CriterionStatus.VERIFIED
    assert t.criteria[0].description == "Status 200 for valid request"
    assert t.criteria[0].evidence == "curl output shows 200 OK"
    assert t.criteria[1].status == CriterionStatus.FAILED
    assert t.criteria[1].description == "Session persists"
    assert t.criteria[2].status == CriterionStatus.PENDING
    assert t.criteria[3].status == CriterionStatus.VERIFIED
    assert r.warnings == []


def test_depends_on_alias():
    r = ok_parse("[ ] a\n    depends-on: ^x ^y\n    depends: ^z")
    assert len(r.document.tasks[0].depends_on) == 3


def test_criteria_after_subtasks_belong_to_parent():
    r = ok_parse("[ ] Parent\n    [ ] Child\n    ○ Parent criterion")
    assert len(r.document.tasks[0].criteria) == 1
    assert r.document.tasks[0].subtasks[0].criteria == []


def test_root_level_note_warns():
    r = ok_parse("- Note: Using Tailwind for styling\n[ ] a")
    assert has_code(r.warnings, ErrorCode.UNEXPECTED_TOKEN)
    assert len(r.document.tasks) == 1


def test_max_depth():
    src = "".join(" " * (i * 2) + "[ ] t\n" for i in range(5))
    r = parse(src, ParseOptions(max_depth=3))
    assert has_code(r.errors, ErrorCode.INVALID_NESTING)


# ---------------------------------------------------------------------------
# Sections, includes, comments
# ---------------------------------------------------------------------------


def test_sections():
    r = ok_parse("[ ] Root task\n\n== Sprint 1 ==\n[ ] In 1\n\n=== Sub\n[ ] In 2\n== Empty ==\n")
    assert len(r.document.tasks) == 1
    assert len(r.document.sections) == 3
    assert r.document.sections[0].title == "Sprint 1"
    assert r.document.sections[0].level == 2
    assert len(r.document.sections[0].tasks) == 1
    assert r.document.sections[1].title == "Sub"
    assert r.document.sections[1].level == 3
    assert r.document.sections[2].tasks == []


def test_includes():
    r = ok_parse("< ./tasks/sprint1.taskml\n[ ] Task\n< ./path/with spaces/file.taskml")
    assert len(r.document.includes) == 2
    assert r.document.includes[0].path == "./tasks/sprint1.taskml"
    assert r.document.includes[0].line == 1
    assert r.document.includes[1].path == "./path/with spaces/file.taskml"
    assert r.document.includes[1].line == 3


def test_comments():
    r = ok_parse("// Header comment\n@project Test\n\n// Before task\n[ ] Do http://x.y // not a comment\n// After task\n")
    assert len(r.document.comments) == 3
    assert r.document.comments[0].text == "Header comment"
    assert r.document.comments[0].line == 1
    assert r.document.comments[2].line == 6
    assert r.document.tasks[0].description == "Do http://x.y // not a comment"


def test_crlf_and_bom():
    r = ok_parse("\ufeff@project P\r\n[ ] a\r\n    [ ] b\r[ ] c")
    assert r.document.directives.get("project") == "P"
    assert len(r.document.tasks) == 2
    assert len(r.document.tasks[0].subtasks) == 1


# ---------------------------------------------------------------------------
# Views and blocks
# ---------------------------------------------------------------------------


def test_views():
    r = ok_parse("[ ] a\n---view:table columns=status,task,priority sort=due")
    assert r.document.view is not None
    assert r.document.view.type == "table"
    assert r.document.view.options.get("columns") == "status,task,priority"
    assert r.document.view.options.get("sort") == "due"

    bad = ok_parse("---view:pie")
    assert has_code(bad.warnings, ErrorCode.INVALID_VIEW_TYPE)


def test_context_block():
    r = ok_parse(
        "@agent claude-3\n"
        "---context\n"
        "{\n"
        "  \"session_id\": \"abc123\",\n"
        "  \"started_at\": \"2026-01-15T10:00:00Z\",\n"
        "  \"tokens\": 42\n"
        "}\n"
        "---\n"
        "[ ] after")
    ctx = r.document.agent_context
    assert ctx is not None
    assert ctx.model == "claude-3"
    assert ctx.session_id == "abc123"
    assert ctx.started_at == "2026-01-15T10:00:00Z"
    assert ctx.metadata is not None
    assert ctx.metadata["tokens"] == 42.0
    assert len(r.document.tasks) == 1


def test_context_block_invalid_json_and_unterminated():
    r = parse("---context\nnot json\n")
    assert has_code(r.errors, ErrorCode.EXPECTED_FENCE_END)
    assert has_code(r.warnings, ErrorCode.INVALID_JSON)
    assert r.document.agent_context.metadata["raw"] == "not json"


def test_handoff_block():
    r = ok_parse(
        "---handoff\n"
        "from: claude-agent-1\n"
        "to: claude-agent-2\n"
        "reason: \"Specialized knowledge needed\"\n"
        "context: {\"files\": [\"a.cpp\"]}\n"
        "---\n")
    assert r.document.handoff is not None
    assert r.document.handoff.from_ == "claude-agent-1"
    assert r.document.handoff.to == "claude-agent-2"
    assert r.document.handoff.reason == "Specialized knowledge needed"
    assert r.document.handoff.context["files"][0] == "a.cpp"

    r2 = ok_parse("---handoff\nfrom: a\nto: b\ncontext: {...}\n---")
    assert r2.document.handoff.context["raw"] == "{...}"


# ---------------------------------------------------------------------------
# Complete spec example
# ---------------------------------------------------------------------------


def test_spec_complete_example():
    src = spec_example()
    assert src
    r = ok_parse(src)
    assert r.warnings == []
    d = r.document
    assert d.directives.get("sprint") == "Sprint 1: Foundation"
    assert len(d.tasks) == 4
    assert len(d.tasks[0].subtasks) == 3
    assert d.tasks[1].depends_on[0] == "setup"
    assert len(d.tasks[1].subtasks[1].notes) == 2
    assert len(d.tasks[2].criteria) == 2
    assert len(d.tasks[2].subtasks) == 4
    assert d.tasks[3].blocked_by[0] == "parser"
    assert d.tasks[3].status == TaskStatus.BLOCKED
    assert d.view.type == "kanban"
    assert d.view.options.get("columns") == "pending,in_progress,blocked,completed"
    assert d.comments[0].text == "Core Parser Implementation"
    assert validate(src) == []
    assert d.find_task("lexer").description == "Implement lexer"
    assert len(d.all_tasks()) == 4 + 3 + 3 + 4


# ---------------------------------------------------------------------------
# Semantic validation
# ---------------------------------------------------------------------------


def test_validate_semantics():
    diags = validate(
        "[ ] a ^a\n    depends: ^b, ^missing\n"
        "[ ] b ^b\n    blocked-by: ^a\n"
        "[ ] c ^a\n    blocked-by: ^nobody\n")
    assert has_code(diags, ErrorCode.DUPLICATE_TASK_ID)
    assert has_code(diags, ErrorCode.UNKNOWN_DEPENDENCY)
    assert has_code(diags, ErrorCode.UNKNOWN_BLOCKER)
    assert has_code(diags, ErrorCode.CIRCULAR_DEPENDENCY)
    for d in diags:
        if d.code == ErrorCode.CIRCULAR_DEPENDENCY:
            assert d.message == "Circular dependency detected: ^a -> ^b -> ^a"


def test_validate_self_cycle_and_clean():
    assert has_code(validate("[ ] a ^a\n    depends: ^a"), ErrorCode.CIRCULAR_DEPENDENCY)
    assert validate("@project P\n[ ] a ^a\n[ ] b ^b\n    depends: ^a") == []


# ---------------------------------------------------------------------------
# Serialization round trips
# ---------------------------------------------------------------------------


def test_to_taskml_canonical():
    r = ok_parse("@project P\n[ ] Ship  it ^s1 !2026-01-15 #be @bob ~4h #p1\n  - note\n  ✓ done\n")
    out = to_taskml(r.document)
    assert out == (
        "@project P\n"
        "\n"
        "[ ] Ship it #p1 ~4h @bob #be !2026-01-15 ^s1\n"
        "    - note\n"
        "    \u2713 done\n")


def test_round_trip_spec_example():
    d = parse_or_throw(spec_example())
    d.comments.clear()
    text = to_taskml(d)
    d2 = parse_or_throw(text)
    assert d == d2
    assert to_taskml(d2) == text  # idempotent


def test_round_trip_tricky_text():
    d = Document()
    d.directives.set("project", "Tricky")
    t = Task()
    t.description = "Use #hash @at ~1h !2026-01-01 ^id and back\\#slash"
    t.notes = ["note with \\@ and #tag", "- dashed"]
    c = Criterion()
    c.description = "\u2713 looks checked"
    c.status = CriterionStatus.FAILED
    c.evidence = '"quoted"'
    t.criteria.append(c)
    t.tags = ["x"]
    sub = Task()
    sub.status = TaskStatus.REVIEW
    sub.description = "sub"
    t.subtasks.append(sub)
    d.tasks.append(t)
    s = Section()
    s.title = "Later"
    s.level = 3
    s.tasks.append(Task("sub", TaskStatus.REVIEW))
    d.sections.append(s)
    d.includes.append(Include("other.taskml", 0))
    d.view = ViewConfig("timeline", StringMap({"start": "2026-01-01"}))
    ctx = AgentContext()
    ctx.session_id = "abc"
    ctx.metadata = {"session_id": "abc"}
    d.agent_context = ctx
    h = Handoff()
    h.from_ = "a1"
    h.to = "a2"
    h.reason = "because"
    h.context = {"k": [1, "two", None, True]}
    d.handoff = h

    text = to_taskml(d)
    r = parse(text)
    assert r.errors == [], "\n".join(e.format(text) for e in r.errors)
    assert r.document == d, "--- serialized:\n" + text + "--- reparsed json:\n" + to_json(r.document)

    # Tab indentation also round trips.
    tabs = SerializeOptions(use_tabs=True)
    assert parse_or_throw(to_taskml(d, tabs)) == d


def test_json_round_trip():
    d = parse_or_throw(spec_example())
    j = to_json(d)
    d2 = from_json(j)
    assert d == d2
    assert to_json(d2) == j
    v = json_parse(j)
    assert v["tasks"][0]["status"] == "completed"
    assert v["tasks"][1]["dependsOn"][0] == "setup"


def test_json_reference_shape():
    r = ok_parse("[~] Build API #p1 ~8h @bob")
    assert to_json(r.document, -1) == (
        '{"version":"1.1","tasks":[{"status":"in_progress","description":"Build API",'
        '"priority":1,"estimate":"8h","assignee":"bob"}]}')


def test_from_json_errors():
    def expect_code(json: str, code: ErrorCode) -> None:
        with pytest.raises(Error) as exc:
            from_json(json)
        assert len(exc.value.diagnostics) == 1
        assert exc.value.diagnostics[0].code == code, str(exc.value)

    expect_code("{", ErrorCode.INVALID_JSON)
    expect_code('{"tasks":[{"status":"pending"}]}', ErrorCode.MISSING_REQUIRED_FIELD)
    expect_code('{"tasks":[{"status":"done","description":"x"}]}', ErrorCode.INVALID_FIELD_TYPE)
    expect_code('{"tasks":{}}', ErrorCode.INVALID_FIELD_TYPE)
    expect_code('{"tasks":[{"status":"pending","description":"x","priority":9}]}', ErrorCode.INVALID_FIELD_TYPE)
    # Minimal valid document.
    d = from_json('{"tasks":[]}')
    assert d.version == "1.1"


# ---------------------------------------------------------------------------
# JSON value
# ---------------------------------------------------------------------------


def test_json_value():
    j = json_parse(r'{"a":[1,2.5,-3e2,true,false,null],"s":"\u00e9\ud83d\ude00\n\"","o":{}}')
    assert len(j["a"]) == 6
    assert j["a"][2] == -300.0
    assert j["s"] == "\u00e9\U0001F600\n\""
    assert json_dump(j) == '{"a":[1,2.5,-300,true,false,null],"s":"é😀\\n\\"","o":{}}'
    assert json_parse(json_dump(j, 2)) == j
    for bad in ["", "[1,]", '{"a" 1}', "tru", '"abc', "01", "[1] x", '"\\ud800"']:
        with pytest.raises(JsonParseError):
            json_parse(bad)
    with pytest.raises(JsonParseError):
        json_parse("[" * 1000)


# ---------------------------------------------------------------------------
# Robustness: parse must never throw or crash on arbitrary input.
# ---------------------------------------------------------------------------


def test_fuzz_smoke():
    # The C++ picks random bytes of this UTF-8 alphabet, so it also makes broken
    # multi-byte sequences; Python strings hold whole characters, so the
    # alphabet's characters are picked instead.
    alphabet = "[]x~!?- #p0123@^:=,\\/\n\t abc\u2713\u25cb-<view:context"
    state = 12345

    def rnd() -> int:
        nonlocal state
        state = (state * 1103515245 + 12345) & 0xFFFFFFFF
        return (state >> 16) & 0x7FFF

    for _ in range(3000):
        n = rnd() % 200
        s = "".join(alphabet[rnd() % len(alphabet)] for _ in range(n))
        r = parse(s)
        validate(r.document)
        text = to_taskml(r.document)
        r2 = parse(text)
        to_json(r2.document)


def test_diagnostic_format():
    r = parse("[ ] a\n    [ ] b\n  [ ] c")
    assert r.errors
    f = r.errors[0].format("[ ] a\n    [ ] b\n  [ ] c")
    assert f == (
        "error[E101]: Inconsistent indentation: expected 4 spaces, got 2 (3:3)\n"
        "  suggestion: Use consistent indentation (4 spaces per level recommended)\n"
        "  3 |   [ ] c\n"
        "    |   ^")


def test_versions():
    assert library_version() == VERSION_STRING
    assert spec_version() == "1.1"
    r = ok_parse("@version 1.0\n")
    assert r.document.version == "1.0"


# ---------------------------------------------------------------------------
# Markdown dialect
# ---------------------------------------------------------------------------


def md_opts() -> ParseOptions:
    return ParseOptions(dialect=Dialect.MARKDOWN)


def test_markdown_basic():
    src = (
        "---\n"
        "project: Website Redesign\n"
        "sprint: \"Sprint #1\"\n"
        "goal: 'It''s live'\n"
        "tags:\n"
        "  - ignored\n"
        "---\n"
        "\n"
        "# Website Redesign\n"
        "\n"
        "Some prose about the project, with #hashtags and @mentions.\n"
        "\n"
        "- a plain list\n"
        "- outside of any task\n"
        "\n"
        "## Backend\n"
        "\n"
        "- [x] Design homepage #p0 ~2d @alice ^design\n"
        "- [~] Build API #p1 ~8h @bob ^api\n"
        "  - depends: ^design\n"
        "  - A note about **the** task\n"
        "    continued on the next line\n"
        "    - nested note\n"
        "  - [x] Setup database\n"
        "  * [ ] Create endpoints\n"
        "  1. ✓ Returns JSON\n"
        "     - evidence: \"curl output\"\n"
        "  - ○ Handles errors\n"
        "\n"
        "```\n"
        "- [ ] not a task, code\n"
        "```\n"
        "<!-- - [ ] not a task, comment\n"
        "-->\n"
        "| table | - [ ] cell |\n"
        "\n"
        "## Later ##\n"
        "\n"
        "- [ ] Write tests #p2 #qa\n"
        "  - blocked-by: ^api\n")
    r = ok_parse(src, md_opts())
    assert r.warnings == [], "\n".join(w.format(src) for w in r.warnings)
    d = r.document
    assert d.directives.value_or("project", "") == "Website Redesign"
    assert d.directives.value_or("sprint", "") == "Sprint #1"
    assert d.directives.value_or("goal", "") == "It's live"
    assert not d.directives.contains("tags")
    assert len(d.sections) == 3
    assert d.sections[0].title == "Website Redesign"
    assert d.sections[0].level == 1
    assert d.sections[0].tasks == []
    assert d.sections[1].title == "Backend"
    assert d.sections[2].title == "Later"
    assert len(d.sections[1].tasks) == 2
    api = d.sections[1].tasks[1]
    assert api.status == TaskStatus.IN_PROGRESS
    assert api.description == "Build API"
    assert api.assignee == "bob"
    assert api.id == "api"
    assert api.line == 19
    assert len(api.depends_on) == 1
    assert len(api.notes) == 2
    assert api.notes[0] == "A note about **the** task continued on the next line"
    assert api.notes[1] == "nested note"
    assert len(api.subtasks) == 2
    assert api.subtasks[0].status == TaskStatus.COMPLETED
    assert len(api.criteria) == 2
    assert api.criteria[0].evidence == "curl output"
    assert len(d.sections[2].tasks) == 1
    assert d.sections[2].tasks[0].blocked_by[0] == "api"
    assert len(d.all_tasks()) == 5


def test_markdown_prose_ends_lists():
    r = ok_parse("- [ ] A\n\nParagraph.\n\n  - not a note of A\n", md_opts())
    assert len(r.document.tasks) == 1
    assert r.document.tasks[0].notes == []


def test_markdown_diagnostics():
    r = parse("- [ ] a\n    - [ ] b\n  - [ ] c\n- [y] what\n", md_opts())
    assert has_code(r.errors, ErrorCode.INCONSISTENT_INDENTATION)
    assert has_code(r.warnings, ErrorCode.UNKNOWN_STATUS)
    u = parse("---\nproject: x\n", md_opts())
    assert has_code(u.errors, ErrorCode.EXPECTED_FENCE_END)
    v = validate("- [ ] a ^x\n- [ ] b ^x\n", Dialect.MARKDOWN)
    assert has_code(v, ErrorCode.DUPLICATE_TASK_ID)
    assert validate("---\nteam: alpha\n---\n- [ ] a\n", Dialect.MARKDOWN) == []


def test_markdown_round_trip():
    src = (
        "@project Demo\n@sprint Sprint: \"one\"\n\n"
        "[ ] Top #p1 @ann ^top\n"
        "    depends: ^b\n"
        "    - a note with \\#hash\n"
        "    [x] Sub\n"
        "    ✓ Works\n"
        "        evidence: \"log\"\n"
        "== Section ==\n"
        "[!] Blocked thing ^b\n")
    d = ok_parse(src).document
    md = to_markdown(d)
    assert md == (
        "---\n"
        "project: Demo\n"
        "sprint: \"Sprint: \\\"one\\\"\"\n"
        "---\n"
        "\n"
        "- [ ] Top #p1 @ann ^top\n"
        "  - depends: ^b\n"
        "  - a note with #hash\n"
        "  - [x] Sub\n"
        "  - (x) Works\n"
        "    - evidence: \"log\"\n"
        "\n"
        "## Section\n"
        "\n"
        "- [!] Blocked thing ^b\n")
    back = ok_parse(md, md_opts()).document
    # Line numbers differ; compare through the canonical TaskML form.
    assert to_taskml(back) == to_taskml(d)


def test_markdown_ascii_criteria():
    r = ok_parse("- [ ] T\n  - ( ) pending one\n  - (x) verified\n  - (X) also\n  - (!) failed\n"
                 "  - (y) a note\n  - (x)no space is a note\n  - \\(x) escaped note\n", md_opts())
    assert r.warnings == []
    assert len(r.document.tasks) == 1
    t = r.document.tasks[0]
    assert len(t.criteria) == 4
    assert t.criteria[0].status == CriterionStatus.PENDING
    assert t.criteria[0].description == "pending one"
    assert t.criteria[1].status == CriterionStatus.VERIFIED
    assert t.criteria[2].status == CriterionStatus.VERIFIED
    assert t.criteria[3].status == CriterionStatus.FAILED
    assert len(t.notes) == 3
    assert t.notes[2] == "(x) escaped note"
    # TaskML accepts the ASCII forms too, and writes the spec's markers.
    tm = ok_parse("[ ] T\n    (x) done\n")
    assert len(tm.document.tasks[0].criteria) == 1
    assert "\u2713 done" in to_taskml(tm.document)
    # Notes that look like items survive a Markdown round trip.
    d = Document()
    n = Task()
    n.description = "N"
    n.notes = ["(x) not a criterion", "[x] not a task"]
    d.tasks.append(n)
    md = to_markdown(d)
    back = ok_parse(md, md_opts())
    assert len(back.document.tasks) == 1
    assert len(back.document.tasks[0].notes) == 2
    assert back.document.tasks[0].criteria == []
    assert back.document.tasks[0].subtasks == []


def test_dialect_for_path():
    assert dialect_for_path("PLAN.md") == Dialect.MARKDOWN
    assert dialect_for_path("x/Notes.MARKDOWN") == Dialect.MARKDOWN
    assert dialect_for_path("plan.taskml") == Dialect.TASKML
    assert dialect_for_path("md") == Dialect.TASKML
