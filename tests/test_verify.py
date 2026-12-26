"""
The test gate in `t implement`: Eclair can't say "done" while tests fail.

Pinned here:
  - tests never run without a yes (they execute code she just wrote)
  - a failing run sends her back; a passing run lets her finish
  - she stops after a few failures instead of looping
  - the report never claims more checking than was done
"""
import os
import sys
import time
from types import SimpleNamespace

import pytest

import implement
import verify
from fake_anthropic import ToolUse
from implement import AgentState, changed_tests, check_work
from verify import FAILED, NONE_FOUND, PASSED, UNAVAILABLE, find_test_command, run_tests

BAD, GOOD = "def add(a, b):\n    return a - b\n", "def add(a, b):\n    return a + b\n"


def write(path, text):
    return ToolUse("write_file", {"path": path, "content": text})


DONE = ToolUse("done", {"summary": "Added add()."})


@pytest.fixture
def tested_project(project):
    """Has a test for calc.add, which leaves a file behind to prove it ran."""
    project.write("test_calc.py",
                  "from calc import add\n\n"
                  "def test_add():\n    open('ran', 'w').close()\n    assert add(2, 3) == 5\n")
    return project


# ----- safety -----

@pytest.mark.integration
@pytest.mark.parametrize("flags", [[], ["--auto"]])
def test_tests_do_not_run_without_a_yes(tested_project, fake_api, flags):
    fake_api.reply(write("calc.py", GOOD), DONE)
    answers = "\n" if flags else "y\n\n"    # Enter means no
    r = tested_project.run("implement", "add", *flags, stdin=answers)

    assert (tested_project.root / "calc.py").exists(), r.output
    assert not (tested_project.root / "ran").exists()
    assert "Tests: not run" in r.stdout


# ----- the gate -----

@pytest.mark.integration
def test_failing_tests_send_her_back_until_they_pass(tested_project, fake_api):
    fake_api.reply(write("calc.py", BAD), DONE, write("calc.py", GOOD), DONE)
    r = tested_project.run("implement", "add", "--yes")

    assert r.returncode == 0, r.output
    sent_back = fake_api.requests[2]["messages"][-1]["content"][0]["content"]
    assert sent_back.startswith("NOT DONE")
    assert "assert -1 == 5" in sent_back
    assert "Eclair finished" in r.stdout and "Tests: passed." in r.stdout


@pytest.mark.integration
def test_she_stops_when_the_tests_never_pass(tested_project, fake_api):
    fake_api.reply(write("calc.py", BAD))
    fake_api.default = DONE
    r = tested_project.run("implement", "add", "--yes")

    assert r.returncode == 1
    assert len(fake_api.requests) == 1 + implement.MAX_FAILED_CHECKS
    assert "Eclair stopped early" in r.stdout and "STILL FAILING" in r.stdout


@pytest.mark.integration
def test_your_own_test_command_is_used(project, fake_api):
    project.write("check.py", "import sys; sys.exit('calc.py is wrong')\n")
    fake_api.reply(write("calc.py", BAD), DONE, "I'm stuck.")
    r = project.run("implement", "add", "--yes", "--test", f'"{sys.executable}" check.py')

    assert r.returncode == 1
    assert "calc.py is wrong" in fake_api.requests[2]["messages"][-1]["content"][0]["content"]


@pytest.mark.integration
def test_no_tests_flag_skips_them(tested_project, fake_api):
    fake_api.reply(write("calc.py", BAD), DONE)
    r = tested_project.run("implement", "add", "--yes", "--no-tests")

    assert r.returncode == 0, r.output
    assert not (tested_project.root / "ran").exists()
    assert "Tests: not run" in r.stdout


@pytest.mark.integration
def test_the_report_says_when_there_are_no_tests(project, fake_api):
    fake_api.reply(write("calc.py", GOOD), DONE)
    r = project.run("implement", "add", "--yes")

    assert r.returncode == 0, r.output
    assert "Tests: none found" in r.stdout


def test_nothing_runs_when_no_files_changed(monkeypatch):
    monkeypatch.setattr(implement, "run_tests", lambda *a: pytest.fail("ran the tests"))
    assert check_work(AgentState(auto_shell=True, test_command=["x"])) is None


def test_done_waits_for_edits_made_in_the_same_turn(monkeypatch, tmp_workspace):
    """She can call done() and write_file together, in either order."""
    calls = [SimpleNamespace(type="tool_use", id=i, name=n, input={"summary": ""})
             for i, n in (("1", "done"), ("2", "write_file"))]
    usage = SimpleNamespace(input_tokens=1, output_tokens=1,
                            cache_creation_input_tokens=0, cache_read_input_tokens=0)
    message = SimpleNamespace(content=calls, usage=usage, stop_reason="tool_use")
    from test_implement_budget import FakeStream
    client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: FakeStream(message)))
    ran = []
    monkeypatch.setattr(implement, "_client", lambda: client)
    monkeypatch.setattr(implement, "_log_api_usage", lambda *a: None)
    monkeypatch.setattr(implement, "execute_tool", lambda name, *a: ran.append(name) or "ok")

    implement.run_agent([], "system", AgentState(), max_iterations=1)
    assert ran == ["write_file", "done"]


@pytest.mark.parametrize("path, is_test", [
    ("tests/helpers.py", True), ("test_calc.py", True), ("src\\calc_test.go", True),
    ("web/app.spec.ts", True), ("src/CalcTest.java", True),
    ("contest.py", False), ("src/latest/app.py", False), ("inspect.py", False),
])
def test_edited_tests_are_pointed_out(path, is_test):
    assert changed_tests([path]) == ([path] if is_test else [])


# ----- finding the tests -----

@pytest.mark.parametrize("name, text, command", [
    ("package.json", '{"scripts": {"test": "jest"}}', ["npm", "test"]),
    ("package.json", '{"scripts": {"test": "echo \\"Error: no test specified\\" && exit 1"}}', None),
    ("package.json", "not json", None),
    ("go.mod", "", ["go", "test", "./..."]),
    ("Cargo.toml", "", ["cargo", "test"]),
    ("pom.xml", "", ["mvn", "-q", "test"]),
    ("README.md", "", None),
])
def test_command_for_each_kind_of_project(tmp_path, name, text, command):
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert find_test_command(tmp_path) == command


def test_python_tests_use_the_projects_own_environment(tmp_path):
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_a.py").touch()
    assert find_test_command(tmp_path)[0] == sys.executable

    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    assert find_test_command(tmp_path)[0] == str(python)


# ----- running them -----

@pytest.mark.parametrize("code, status", [("", PASSED), ("raise SystemExit(3)", FAILED)])
def test_exit_code_decides(tmp_path, code, status):
    assert run_tests([sys.executable, "-c", code], tmp_path).status == status


def test_pytest_that_finds_nothing_is_not_a_pass(tmp_path):
    assert run_tests([sys.executable, "-m", "pytest", "-q"], tmp_path).status == NONE_FOUND


def test_a_missing_tool_is_not_a_failure_or_a_pass(tmp_path):
    assert run_tests(["no-such-tool-xyz"], tmp_path).status == UNAVAILABLE
    no_pytest = "import sys; sys.exit('python: No module named pytest')"
    assert run_tests([sys.executable, "-c", no_pytest, "pytest"], tmp_path).status == UNAVAILABLE


def test_a_stuck_test_is_stopped(tmp_path):
    """Even when it leaves a child process holding the output open."""
    stuck = ("import subprocess, sys, time; "
             "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); time.sleep(8)")
    start = time.monotonic()
    outcome = run_tests([sys.executable, "-c", stuck], tmp_path, timeout=1)
    assert outcome.status == FAILED and "did not finish" in outcome.output
    assert time.monotonic() - start < 6


def test_long_output_keeps_the_end(tmp_path):
    code = "print('x' * 20000); print('1 failed'); raise SystemExit(1)"
    output = run_tests([sys.executable, "-c", code], tmp_path).output
    assert output.endswith("1 failed") and len(output) < verify.MAX_TEST_OUTPUT + 50


@pytest.mark.skipif(os.name != "nt", reason="Windows paths")
def test_windows_paths_survive():
    assert verify.parse_command(r'"C:\my tools\run.exe" -q') == [r"C:\my tools\run.exe", "-q"]
