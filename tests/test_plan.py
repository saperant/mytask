"""mytask.plan (ported with myteam's tests/plan_test.cpp)."""

from __future__ import annotations

from taskml import Dialect, TaskStatus

from mytask.plan import (
    CommitResult,
    NewTask,
    Plan,
    PlanEditor,
    duplicate_of,
    follow_duplicates,
    merge_open_twins,
    normalized_title,
    twin_cleanup_entry,
    twin_cleanup_line,
)

K_PLAN = """---
project: Demo
---

# Demo

Some prose that must survive edits.

## Backend

- [x] Design #p0 @systems ^design
- [ ] Build API #p1 @builder ^api
  - depends: ^design
  - A note
  - [ ] Endpoints @builder
- [ ] Write tests @verifier
  - depends: ^api

## Later

- [ ] Docs
  - blocked-by: ^api
"""


def test_plan_indexes_tasks():
    p = Plan.from_text(K_PLAN)
    assert p.ok()
    assert len(p.tasks()) == 5
    api = p.find("^api")
    assert api is not None
    assert api.sections == ["Demo", "Backend"]
    assert p.find("api") is api
    assert p.find(str(api.task.line)) is api
    endpoints = p.find("L15")
    assert endpoints is not None
    assert len(endpoints.parents) == 1
    assert endpoints.key() == "L15"
    assert p.ready(api)
    tests = p.find("L16")
    assert not p.ready(tests)
    assert p.unmet_dependencies(tests) == ["api"]
    assert len(p.dependents(api)) == 2
    assert p.directive("project") == "Demo"


def test_plan_semantic_errors_count():
    p = Plan.from_text("- [ ] a ^x\n  - depends: ^nope\n")
    assert not p.ok()


def test_plan_editor_status_assignee_id_and_notes():
    p = Plan.from_text(K_PLAN)
    ed = PlanEditor(p)
    ed.set_status(p.find("^api"), TaskStatus.IN_PROGRESS)
    ed.set_assignee(p.find("^api"), "@fixer")
    ed.set_assignee(p.find("L21"), "scribe")  # Docs: had none
    id_ = ed.ensure_id(p.find("L21"))
    assert id_ == "docs"
    ed.add_note(p.find("^api"), "Started by fixer")
    assert ed.check().ok
    q = Plan.from_text(ed.text())
    assert q.ok()
    api = q.find("^api")
    assert api.task.status == TaskStatus.IN_PROGRESS
    assert api.task.assignee == "fixer"
    assert api.task.notes == ["A note", "Started by fixer"]
    assert len(api.task.subtasks) == 1
    assert q.find("^docs").task.assignee == "scribe"
    assert "Some prose that must survive edits." in ed.text()


def test_plan_editor_adds_tasks():
    p = Plan.from_text(K_PLAN)
    ed = PlanEditor(p)
    t = NewTask()
    t.description = "Test the #api endpoints"
    t.assignee = "verifier"
    t.priority = 1
    t.depends_on = ["api"]
    t.notes = ["Cover errors", "Handed off by @builder"]
    sib = ed.add_sibling(p.find("^api"), t)
    sub = NewTask()
    sub.description = "Endpoints"  # id collides with nothing; "endpoints"
    child = ed.add_subtask(p.find("^api"), sub)
    sub.assignee = "verifier"  # another assignee: not a twin, and the id is taken
    again = ed.add_subtask(p.find("^api"), sub)
    assert sib == "test-the-api-endpoints"
    assert child == "endpoints"
    assert again == "endpoints-2"
    q = Plan.from_text(ed.text())
    assert q.ok(), ed.text()
    s = q.by_id(sib)
    assert s is not None
    assert s.task.description == "Test the #api endpoints"  # escaped, not a tag
    assert not s.task.tags
    assert s.task.depends_on == ["api"]
    assert len(s.task.notes) == 2
    assert s.depth == 0
    api = q.by_id("api")
    assert len(api.task.subtasks) == 3
    assert (api.task.subtasks[1].id or "") == "endpoints"
    # The sibling comes right after ^api's block, before "Write tests".
    backend = q.doc().sections[1].tasks
    assert len(backend) == 4
    assert (backend[2].id or "") == sib


def test_plan_editor_refuses_breaking_edits():
    p = Plan.from_text(K_PLAN)
    ed = PlanEditor(p)
    t = NewTask()
    t.description = "Waits on nothing real"
    t.depends_on = ["no-such-task"]  # an unknown dependency breaks the plan
    ed.add_sibling(p.find("^api"), t)
    r: CommitResult = ed.check()
    assert not r.ok
    assert r.diagnostics


def test_plan_editor_a_taken_id_gets_the_next_free_number():
    # A duplicate id does not refuse the whole edit.
    p = Plan.from_text(K_PLAN)
    ed = PlanEditor(p)
    t = NewTask()
    t.description = "Dup"
    t.id = "api"
    assert ed.add_sibling(p.find("^api"), t) == "api-2"
    assert ed.check().ok


def test_plan_editor_commit_writes_and_detects_conflicts(tmp_path):
    plan_file = tmp_path / "PLAN.md"
    plan_file.write_text(K_PLAN, encoding="utf-8")
    p = Plan.load(plan_file)
    ed = PlanEditor(p)
    ed.set_status(p.find("^api"), TaskStatus.COMPLETED)
    assert ed.commit().ok
    assert Plan.load(plan_file).find("^api").task.status == TaskStatus.COMPLETED

    stale = Plan.from_text(K_PLAN, Dialect.MARKDOWN, plan_file)
    ed2 = PlanEditor(stale)
    ed2.set_status(stale.find("^api"), TaskStatus.BLOCKED)
    r = ed2.commit()
    assert not r.ok
    assert "changed on disk" in r.error


def test_plan_editor_task_ml_dialect():
    p = Plan.from_text("[ ] Top @builder ^top\n    [ ] Child\n", Dialect.TASKML)
    ed = PlanEditor(p)
    t = NewTask()
    t.description = "Next"
    t.depends_on = ["top"]
    ed.add_sibling(p.find("^top"), t)
    ed.set_status(p.find("^top"), TaskStatus.COMPLETED)
    q = Plan.from_text(ed.text(), Dialect.TASKML)
    assert q.ok(), ed.text()
    assert len(q.tasks()) == 3
    assert len(q.by_id("next").task.depends_on) == 1


# --- The twin check: every add_* (so every path that makes a task) ---------------------


def test_twins_normalized_title():
    assert normalized_title("  Fix: the .pyc  commit! ") == "fix the pyc commit"
    assert normalized_title("Fix the PYC commit") == "fix the pyc commit"
    assert normalized_title("---") == ""


def test_twins_an_open_task_with_the_same_title_and_assignee_takes_the_new_one():
    p = Plan.from_text(K_PLAN)
    ed = PlanEditor(p)
    t = NewTask()
    t.description = "build api!"  # ^api's title, other case and punctuation
    t.assignee = "@builder"
    t.notes = ["Handed off by @fixer"]
    assert ed.add_to_section("Later", t) == "api"
    assert ed.add_sibling(p.find("^design"), t) == "api"
    assert ed.add_subtask(p.find("^design"), t) == "api"
    assert len(ed.twin_merges()) == 3
    assert ed.twin_merges()[0].into == "api"
    q = Plan.from_text(ed.text())
    assert q.ok(), ed.text()
    assert len(q.tasks()) == len(p.tasks()), ed.text()
    assert "Filed again" in q.by_id("api").task.notes[-1]
    assert "Handed off by @fixer" in q.by_id("api").task.notes[-1]

    # Another assignee, a finished task, a finished new one: not twins.
    ed2 = PlanEditor(p)
    t.assignee = "fixer"
    assert ed2.add_to_section("Later", t) != "api"
    d = NewTask()
    d.description = "Design"  # ^design is done
    d.assignee = "systems"
    assert ed2.add_to_section("Later", d) != "design"
    done = NewTask(**vars(t))
    done.assignee = "builder"
    done.status = TaskStatus.COMPLETED
    assert ed2.add_to_section("Later", done) != "api"
    assert not ed2.twin_merges()


def test_twins_the_same_task_twice_in_one_edit_is_added_once():
    p = Plan.from_text(K_PLAN)
    ed = PlanEditor(p)
    t = NewTask()
    t.description = "Write the release notes"
    t.assignee = "fixer"
    a = ed.add_to_section("Later", t)
    assert ed.add_to_section("Backend", t) == a
    q = Plan.from_text(ed.text())
    assert q.ok()
    assert len(q.tasks()) == len(p.tasks()) + 1


def test_twins_an_org_dispatch_of_a_task_the_unit_has_open_goes_to_it():
    # The org planner's dispatch and carry: a task without an assignee, with an id of its own,
    # into the unit's backlog. The unit has it open already (carried earlier as ^from-org-schema).
    p = Plan.from_text("# U\n\n## Backlog\n\n- [ ] Design the schema #org ^from-org-schema\n")
    ed = PlanEditor(p)
    nt = NewTask()
    nt.description = "Design the schema"
    nt.id = "org-schema"
    nt.tags = ["org"]
    nt.notes = ["From the org, org sprint 2 (^schema in the org plan): the org needs it this sprint"]
    assert ed.add_to_section("Backlog", nt) == "from-org-schema"
    q = Plan.from_text(ed.text())
    assert q.by_id("org-schema") is None, ed.text()


def test_twins_the_cleanup_merges_old_twins_one_line_each():
    p = Plan.from_text("# P\n\n## Sprint 4\n\n"
                       "- [ ] Dedup on title @maint ^dedup\n"
                       "- [~] dedup on title. @maint ^dedup-2\n"
                       "  - depends: ^dedup\n"
                       "- [ ] Dedup on title @helmi ^other\n"
                       "- [x] Dedup on title @maint ^old\n"
                       "- [ ] Use it @dev ^use\n"
                       "  - blocked-by: ^dedup\n"
                       "- [ ] Dedup on title @maint\n")
    assert p.ok()
    ed = PlanEditor(p)
    m = merge_open_twins(p, ed)
    assert len(m) == 2
    # The one in progress stays.
    assert twin_cleanup_line(m[0]) == "^dedup -> ^dedup-2  Dedup on title"
    assert m[1].into == "dedup-2"
    assert ed.check().ok, ed.text()
    q = Plan.from_text(ed.text())
    assert q.by_id("dedup").task.status == TaskStatus.CANCELLED
    assert duplicate_of(q.by_id("dedup").task) == "dedup-2"
    assert q.by_id("other").task.status == TaskStatus.PENDING  # another assignee
    assert q.by_id("old").task.status == TaskStatus.COMPLETED
    # The kept one no longer waits for its twin; what waited for the twin waits for the kept one.
    assert not q.by_id("dedup-2").task.depends_on, ed.text()
    assert q.active_blockers(q.by_id("use")) == ["dedup"]
    assert follow_duplicates(q, "dedup") == "dedup-2"
    assert "- ^dedup -> ^dedup-2  Dedup on title" in twin_cleanup_entry(m)
    # Nothing left to merge.
    again = PlanEditor(q)
    assert not merge_open_twins(q, again)
