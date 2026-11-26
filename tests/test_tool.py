"""The mytask tool on top of taskml: the views, the CLI writes, the MCP
server, the charts and the exports."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

import mytask.chart as chart
import mytask.export as export
import mytask.views as views
from mytask import mcp
from mytask.cli import main
from mytask.plan import Plan

K_PLAN = """---
project: Demo
---

## Backend

- [x] Design #p0 @ann ^design
- [~] Build API #p1 ~3d @bob ^api
  - depends: ^design
  - A note
  - ( ) Returns JSON

## Frontend

- [ ] Build UI #p1 @cid ^ui
  - depends: ^api
- [ ] Deploy ~1d ^deploy
  - blocked-by: ^api, ^ui
"""


@pytest.fixture()
def plan_file(tmp_path: Path) -> Path:
    p = tmp_path / "PLAN.md"
    p.write_text(K_PLAN, encoding="utf-8", newline="\n")
    return p


def plan(ref: Path | str = K_PLAN) -> Plan:
    return Plan.load(ref) if isinstance(ref, Path) else Plan.from_text(ref)


# ---------------------------------------------------------------------------
# views: queries
# ---------------------------------------------------------------------------


def test_views_ready_waiting_blocked():
    p, r = plan(), views.ready_tasks(plan())
    assert len(r) == 1 and r[0].task.id == "api"  # design is done; api's dep is met
    wait = views.waiting_tasks(p)
    keys = sorted(x[0].task.id for x in wait)
    assert keys == ["deploy", "ui"]
    assert views.blocked_tasks(p) == []  # no open [!] task holds anyone


def test_views_detail_and_filters():
    p = plan()
    text = views.format_task_detail(p, p.find("^api"))
    assert "who waits for this: ^ui, ^deploy" in text
    assert views.matches(p, p.find("^api"), assignee="bob")
    assert not views.matches(p, p.find("^api"), open_only=True, status="completed")
    assert views.matches(p, p.find("^deploy"), text="deploy")
    assert not views.matches(p, p.find("^ui"), section="Backend")


def test_views_overview_counts():
    joined = "\n".join(views.overview_lines(plan(), "x.md"))
    assert "pending 2, in progress 1, review 0, blocked 0" in joined
    assert "Ready: 1" in joined
    assert "Waiting: 2" in joined


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def test_export_json_round_trips():
    p = plan()
    text = export.to_json_text(p)
    data = json.loads(text)
    assert data["directives"]["project"] == "Demo"
    from taskml import from_json
    assert from_json(text) == p.doc()


def test_export_csv_rows():
    rows = export.to_csv_text(plan()).splitlines()
    assert rows[0].startswith("section,id,line,depth,description,status")
    assert len(rows) == 5
    assert ",api,8,0,Build API,in_progress,bob,1,3d,,,^design,,1,0" in rows[2]


def test_export_markdown_report():
    text = export.to_markdown_report(plan(), "PLAN.md")
    assert text.startswith("# Demo")
    assert "- 1 of 4 tasks done" in text
    assert "### Backend" in text and "### Frontend" in text
    assert "waits for ^api" in text or "blocked by ^api" in text


# ---------------------------------------------------------------------------
# chart
# ---------------------------------------------------------------------------


def test_chart_svg_is_valid_xml():
    import xml.dom.minidom as minidom
    svg = chart.generate_svg(plan(), "PLAN.md")
    assert svg.startswith("<?xml")
    minidom.parseString(svg[svg.index("<svg"):].encode("utf-8"))
    assert 'class="arrow"' in svg           # dependency arrows drawn
    assert "pending" in svg                 # the legend


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def run(*argv: str) -> int:
    return main(list(argv))


def test_cli_query_commands(plan_file: Path, capsys):
    assert run("-f", str(plan_file), "check") == 0
    assert run("-f", str(plan_file), "list", "--assignee", "bob") == 0
    out = capsys.readouterr().out
    assert "^api" in out and "^design" not in out  # open only by default
    assert run("-f", str(plan_file), "show", "^api") == 0
    assert "depends on:" in capsys.readouterr().out


def test_cli_write_commands(plan_file: Path, capsys):
    assert run("-f", str(plan_file), "add", "Write tests", "--section", "Backend",
               "--assignee", "ann", "--estimate", "2d", "--depends", "^api") == 0
    assert run("-f", str(plan_file), "done", "^api", "--note", "All green") == 0
    assert run("-f", str(plan_file), "blocker", "^deploy", "remove", "^api") == 0
    text = plan_file.read_text(encoding="utf-8")
    assert "[x] Build API #p1 ~3d @bob ^api" in text
    assert "- All green" in text
    after = Plan.load(plan_file)
    deploy = [r for r in after.tasks() if r.task.id == "deploy"][0]
    assert deploy.task.blocked_by == ["ui"]


def test_cli_criterion_and_filters(plan_file: Path, capsys):
    assert run("-f", str(plan_file), "criterion", "^api", "set", "1", "verified",
               "--evidence", "pytest -q") == 0
    assert run("-f", str(plan_file), "list", "--ready") == 0
    out = capsys.readouterr().out
    assert "^api" in out
    assert run("-f", str(plan_file), "list", "--json") == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 3 and rows[0]["status"] == "in_progress"


def test_cli_refuses_editing_broken_list(tmp_path: Path, capsys):
    broken = tmp_path / "broken.md"
    broken.write_text("- [ ] One ^x\n- [ ] Two ^x\n", encoding="utf-8")
    assert run("-f", str(broken), "check") == 1
    assert run("-f", str(broken), "add", "Three") == 2
    assert "refusing to edit an invalid list" in capsys.readouterr().err
    assert broken.read_text(encoding="utf-8").count("[ ]") == 2  # untouched


def test_cli_exports_and_chart_from_cli(plan_file: Path, tmp_path: Path, capsys):
    out = tmp_path / "chart.svg"
    assert run("-f", str(plan_file), "chart", "-o", str(out)) == 0
    assert out.read_text(encoding="utf-8").startswith("<?xml")
    html = tmp_path / "chart.html"
    assert run("-f", str(plan_file), "gantt", "-o", str(html)) == 0
    assert "<svg" in html.read_text(encoding="utf-8")
    assert run("-f", str(plan_file), "export", "md", "-o", "-") == 0
    assert "# Demo" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


def test_mcp_round_trip(plan_file: Path):
    srv = mcp.McpServer(plan_file)

    def call(name, **args):
        result = srv.call(name, args)
        return result["isError"], result["content"][0]["text"]

    err, text = call("plan_list_tasks")
    assert not err and "^design" not in text and "^api" in text
    err, text = call("plan_get_task", task="^api")
    assert not err and "criterion 1: [( )] Returns JSON" in text

    err, text = call("plan_add_task", description="Write docs", section="Backend",
                     assignee="ann", estimate="2h", depends_on=["api"])
    assert not err and "Added ^write-docs" in text
    err, text = call("plan_update_task", task="^write-docs", status="in_progress")
    assert not err

    # writes land in the file, and the file still validates
    after = Plan.load(plan_file)
    docs = after.by_id("write-docs")
    assert docs is not None
    assert docs.task.status.value == 1
    assert docs.task.depends_on == ["api"]
    assert after.ok()

    # unknown keys and junk are errors, nothing written
    before = plan_file.read_text(encoding="utf-8")
    assert call("plan_update_task", task="^nope", status="done")[0]
    assert call("plan_bogus")[0]
    assert plan_file.read_text(encoding="utf-8") == before


def test_mcp_jsonrpc_serve(plan_file: Path):
    srv = mcp.McpServer(plan_file)
    feed = io.StringIO("".join(json.dumps(m) + "\n" for m in [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "no/such/method"},
    ]))
    out = io.StringIO()
    srv.serve(feed, out)
    lines = out.getvalue().strip().splitlines()
    assert len(lines) == 3  # the notification has no response
    init = json.loads(lines[0])["result"]
    assert init["serverInfo"]["name"] == "mytask"
    assert init["capabilities"] == {"tools": {}}
    names = [t["name"] for t in json.loads(lines[1])["result"]["tools"]]
    assert "plan_overview" in names and "plan_add_task" in names
    assert json.loads(lines[2])["error"]["code"] == -32601


def test_mcp_twin_merge(plan_file: Path):
    srv = mcp.McpServer(plan_file)
    result = srv.call("plan_add_task", {"description": "Build API", "assignee": "bob"})
    assert not result["isError"]
    text = result["content"][0]["text"]
    assert "same work" in text and "^api" in text
    after = Plan.load(plan_file)
    assert len(after.tasks()) == 4  # nothing added; a note on the open twin
    assert after.ok()
