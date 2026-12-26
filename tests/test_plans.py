"""
`t task` plans from the real code, and `t implement` follows that plan.

Pinned here:
  - files that hold secrets, or sit outside the repo, are never sent
  - the model can only pick files git listed
  - the plan you name is the plan that gets used, never a different one
"""
import os
import sys

import pytest

import plans
import repo_context
from fake_anthropic import Fail, Stopped, ToolUse
from plans import PlanNotFound, find_plan, plan_for, save_plan
from repo_context import PRIVATE

DONE = ToolUse("done", {"summary": "ok"})


def prompt(request):
    content = request["messages"][0]["content"]
    return content if isinstance(content, str) else content[0]["text"]


# ----- t task: what it reads -----

@pytest.mark.integration
def test_the_plan_is_based_on_the_code(project, fake_api):
    project.write("settings.py", "THEME = 'light'\n")
    project.write("billing.py", "RATE = 7\n")
    fake_api.reply("settings.py", "Add a dark THEME.")
    r = project.run("start_task", "add dark mode", stdin="y\nn\n")

    assert r.returncode == 0, r.output
    pick, plan = fake_api.requests
    assert "billing.py" in prompt(pick)
    assert "THEME = 'light'" in prompt(plan) and "RATE = 7" not in prompt(plan)
    assert "Read 1 file: settings.py" in r.stdout
    assert "t implement --plan add_dark_mode" in r.stdout


@pytest.mark.integration
def test_secrets_and_ignored_files_are_never_sent(project, fake_api):
    project.write(".env", "KEY=hunter2\n")
    project.write("local.txt", "hunter2\n")
    project.write(".gitignore", "local.txt\n")
    project.write("app.py", "x = 1\n")
    fake_api.reply(".env\nlocal.txt\n../outside.txt\napp.py")
    r = project.run("start_task", "add dark mode", stdin="n\nn\n")

    assert r.returncode == 0, r.output
    assert "Read 1 file: app.py" in r.stdout
    assert not any("hunter2" in prompt(q) for q in fake_api.requests)
    assert "local.txt" not in prompt(fake_api.requests[0])


@pytest.mark.parametrize("name, private", [
    (".env", True), ("web/.env.local", True), ("certs/server.pem", True), ("id_rsa", True),
    ("aws_credentials.json", True), ("client_secret.json", True), (".npmrc", True),
    ("env.py", False), ("keyboard.py", False), ("src/monkey.py", False), ("README.md", False),
])
def test_which_names_count_as_private(name, private):
    assert bool(PRIVATE.search(name)) == private


@pytest.mark.skipif(sys.platform == "win32", reason="links need admin rights on Windows")
def test_a_link_out_of_the_repo_is_not_read(tmp_path):
    (tmp_path / "outside.txt").write_text("private", encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    os.symlink(tmp_path / "outside.txt", root / "notes.txt")
    assert repo_context.read_text(root, "notes.txt") is None


def test_binary_files_are_not_sent(tmp_path):
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\0\0")
    assert repo_context.read_text(tmp_path, "logo.png") is None


def test_the_total_sent_is_capped(monkeypatch, tmp_path):
    for name in ("a.py", "b.py", "c.py", "d.py"):
        (tmp_path / name).write_text("x" * 50_000, encoding="utf-8")
    monkeypatch.setattr(repo_context, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(repo_context, "list_files", lambda root: ["a.py", "b.py", "c.py", "d.py"])
    monkeypatch.setattr(repo_context, "invoke", lambda *a, **kw: "a.py\nb.py\nc.py\nd.py")
    sent = repo_context.relevant_code("task")
    assert sent and sum(map(len, sent.values())) <= repo_context.MAX_TOTAL_CHARS


@pytest.mark.parametrize("reply, picked", [
    ("- `a.py`\nb.py", ["a.py", "b.py"]), ("NONE", []), ("I would read a.py first.", []),
    ("a.py\na.py", ["a.py"]),
])
def test_messy_replies(mock_invoke, reply, picked):
    mock_invoke.set(reply)
    assert repo_context.pick_files("task", ["a.py", "b.py"]) == picked


@pytest.mark.integration
def test_half_a_plan_is_not_saved(project, fake_api):
    fake_api.reply(Stopped("1. Acceptance", "max_tokens"))
    r = project.run("start_task", "add dark mode", stdin="y\nn\n")
    assert r.returncode == 1
    assert not (project.root / "shared_workspace").exists()


@pytest.mark.integration
def test_it_still_plans_when_picking_files_fails(project, fake_api):
    project.write("settings.py", "THEME = 'light'\n")
    fake_api.reply(Fail(529), "Add a dark THEME.")
    r = project.run("start_task", "add dark mode", stdin="y\nn\n")

    assert r.returncode == 0, r.output
    assert "Planning without reading your code" in r.stderr
    assert (project.root / "shared_workspace" / "tasks" / "add_dark_mode.md").exists()


# ----- t implement: which plan it follows -----

@pytest.mark.integration
def test_implement_follows_a_saved_plan(project, fake_api):
    fake_api.reply("OUT OF SCOPE: fonts.")
    project.run("start_task", "add dark mode", stdin="y\nn\n")
    fake_api.reply(DONE)
    r = project.run("implement", "--plan", "add_dark_mode")

    assert r.returncode == 0, r.output
    sent = prompt(fake_api.requests[-1])
    assert "Task: add dark mode" in sent and "OUT OF SCOPE: fonts." in sent
    assert "Plan:" in r.stdout


@pytest.mark.integration
def test_a_missing_plan_stops_before_any_call(project, fake_api):
    r = project.run("implement", "--plan", "nope", "add dark mode")
    assert r.returncode == 1
    assert "No saved plans" in r.output
    assert fake_api.requests == []


@pytest.mark.integration
def test_a_saved_plan_is_suggested_but_not_used_unasked(project, fake_api):
    """You may have forgotten an old plan, and it can rule things out."""
    fake_api.reply("OUT OF SCOPE: fonts.")
    project.run("start_task", "add dark mode", stdin="y\nn\n")
    fake_api.reply(DONE)
    r = project.run("implement", "add dark mode")

    assert "OUT OF SCOPE" not in prompt(fake_api.requests[-1])
    assert "add --plan add_dark_mode" in r.stdout


@pytest.mark.integration
def test_without_a_plan_nothing_changes(project, fake_api):
    fake_api.reply(DONE)
    r = project.run("implement", "add dark mode")
    assert "<plan>" not in prompt(fake_api.requests[0]) and "Plan:" not in r.stdout


@pytest.fixture
def saved(tmp_workspace, monkeypatch):
    monkeypatch.setattr(plans, "repo_root", lambda: tmp_workspace)
    older, newer = save_plan("add dark mode", "A"), save_plan("fix login", "B")
    os.utime(older, (1, 1))
    return older, newer


def test_find_plan(saved):
    older, newer = saved
    assert find_plan("latest") == newer
    assert find_plan("add_dark_mode") == older
    assert find_plan(str(older)) == older


def test_an_unknown_name_lists_what_exists(saved):
    with pytest.raises(PlanNotFound, match="fix_login, add_dark_mode"):
        find_plan("add_dark")


def test_only_the_exact_task_finds_its_plan(saved):
    assert plan_for("add dark mode") == saved[0]
    assert plan_for("add dark-mode") is None

    # Long tasks share a file name after 50 characters, but not a plan.
    save_plan("x" * 60, "C")
    assert plan_for("x" * 60) and plan_for("x" * 61) is None
