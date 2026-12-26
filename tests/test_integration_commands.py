"""
Integration tests for the `t` commands.

Each test runs a real script as its own process against the fake API, so it
covers what unit tests skip: imports, arguments, the request the SDK really
sends, and what lands on disk.
"""
import json
import os
import sys

import pytest

from fake_anthropic import ToolUse

pytestmark = pytest.mark.integration


def _prompt(request):
    return json.dumps(request["messages"], ensure_ascii=False)


def _system(request):
    return "".join(block["text"] for block in request["system"])


def test_scan_sends_the_code_and_prints_the_review(project, fake_api):
    project.write("app.py", "def divide(a, b):\n    return a / b\n")
    fake_api.reply("app.py:2 divides by zero when b is 0.")

    r = project.run("scan")

    assert r.returncode == 0, r.output
    assert "divides by zero" in r.stdout
    assert "return a / b" in _prompt(fake_api.requests[0])


def test_learned_preference_reaches_the_next_review(project, fake_api):
    """The learning loop end to end: teach in one process, apply in another."""
    fake_api.reply("style")
    learned = project.run("learn", "prefer guard clauses")
    assert learned.returncode == 0, learned.output
    assert project.rows("SELECT text, category FROM preferences") == [
        ("prefer guard clauses", "style")]

    project.write("app.py", "x = 1\n")
    project.run("scan")
    assert "prefer guard clauses" in _system(fake_api.requests[-1])


def test_every_call_is_logged_for_cost_tracking(project, fake_api):
    project.write("app.py", "x = 1\n")
    project.run("scan")
    assert project.rows("SELECT script, input_tokens, output_tokens FROM token_usage") == [
        ("scan", 10, 5)]


def test_task_saves_the_plan(fake_api, monkeypatch, tmp_path, tmp_tiramisu_home):
    """In-process, so the plan lands in tmp_path and not in this checkout."""
    import start_task
    monkeypatch.setattr(start_task, "WORKSPACE", tmp_path / "tasks")
    monkeypatch.setattr(sys, "argv", ["start_task.py", "add", "dark", "mode"])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", fake_api.url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    answers = iter(["y", "n"])      # save the plan; no scope check
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    fake_api.reply("IN SCOPE: a toggle in settings.")

    start_task.main()

    assert "add dark mode" in _prompt(fake_api.requests[0])
    saved = list((tmp_path / "tasks").glob("*.md"))
    assert len(saved) == 1
    assert "a toggle in settings" in saved[0].read_text(encoding="utf-8")


def test_implement_runs_tools_and_writes_the_file(project, fake_api):
    fake_api.reply(
        ToolUse("write_file", {"path": "greet.py", "content": "print('hi')\n"}),
        ToolUse("done", {"summary": "Added greet.py"}),
    )
    r = project.run("implement", "add a greeting", "--yes")

    assert r.returncode == 0, r.output
    assert (project.root / "greet.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert "Added greet.py" in r.stdout
    # The tool's result went back to the model, tied to the right call.
    result = fake_api.requests[1]["messages"][-1]["content"][0]
    assert result["type"] == "tool_result"
    assert result["tool_use_id"] == "toolu_fake"


# ----- t pr -----

@pytest.fixture
def branch(project):
    """A `feature` branch, one commit ahead of main, with non-ASCII in the diff."""
    project.write("app.py", "x = 1\n")
    project.git("add", ".")
    project.git("commit", "-qm", "start")
    project.git("checkout", "-qb", "feature")
    project.write("app.py", "x = 1\nname = 'Éclair 🍰'\n")
    project.git("commit", "-qam", "add name")
    return project


def test_pr_reviews_the_branch_diff(branch, fake_api):
    fake_api.reply("Looks correct.")
    r = branch.run("pr_review", "main")

    assert r.returncode == 0, r.output
    assert "Looks correct." in r.stdout
    prompt = _prompt(fake_api.requests[0])
    assert "add name" in prompt
    assert "Éclair 🍰" in prompt


@pytest.mark.skipif(sys.platform == "win32", reason="sets a POSIX locale")
def test_pr_reads_git_output_as_utf8_whatever_the_locale(branch, fake_api):
    """Windows decodes subprocess output as cp1252 by default, which broke on
    emoji. The C locale reproduces that on Linux and macOS."""
    branch.env.update(LC_ALL="C", PYTHONCOERCECLOCALE="0", PYTHONUTF8="0")
    r = branch.run("pr_review", "main")
    assert r.returncode == 0, r.output
    assert "Éclair 🍰" in _prompt(fake_api.requests[0])


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for gh is a shell script")
def test_pr_post_sends_inline_comments_to_github(branch, fake_api, tmp_path):
    bin_dir, posted = tmp_path / "bin", tmp_path / "posted.json"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        """pr) echo '{"number": 7, "headRefOid": "abc123", "url": "u"}' ;;\n"""
        """repo) echo '{"owner": {"login": "me"}, "name": "demo"}' ;;\n"""
        f"""api) cat > "{posted}"; echo '{{"html_url": "https://example.com/review"}}' ;;\n"""
        "esac\n", encoding="utf-8")
    gh.chmod(0o755)
    branch.env["PATH"] = f"{bin_dir}{os.pathsep}{branch.env['PATH']}"
    comments = [
        {"path": "app.py", "line": 2, "severity": "BLOCKER", "body": "Unused name."},
        {"path": "not_in_the_pr.py", "line": 1, "severity": "NIT", "body": "Made up."},
    ]
    fake_api.reply(f"One problem.\n\n```json\n{json.dumps(comments)}\n```")

    r = branch.run("pr_review", "main", "--post")

    assert r.returncode == 0, r.output
    review = json.loads(posted.read_text(encoding="utf-8"))
    assert review["event"] == "REQUEST_CHANGES"
    assert review["commit_id"] == "abc123"
    assert [(c["path"], c["line"]) for c in review["comments"]] == [("app.py", 2)]
