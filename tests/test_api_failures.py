"""
What happens when the Anthropic API misbehaves.

Two rules are pinned here:
  - an expected failure prints one plain sentence and exits 1, no traceback
  - a review that did not finish never counts as approval
"""
import pytest

from fake_anthropic import CutOff, Dropped, ErrorMidReply, Fail, Stopped, ToolUse

pytestmark = pytest.mark.integration

OVERLOADED = "overloaded or down"


def _assert_clean_failure(r, message):
    assert r.returncode == 1, r.output
    assert "Traceback" not in r.output
    assert message in r.output


# ----- every kind of failure, through one command -----

@pytest.mark.parametrize("failure, message", [
    (Fail(529), OVERLOADED),
    (Fail(500), OVERLOADED),
    (Fail(401), "rejected your key"),
    (Fail(429), "rate limit"),
    (Fail(400, "Your credit balance is too low"), "Your credit balance is too low"),
    (ErrorMidReply("app.py is"), OVERLOADED),
    (Dropped("app.py is"), "Lost the connection"),
    (CutOff("app.py is"), "cut off"),
    (Stopped("", "refusal"), "declined"),
], ids=["overloaded", "server-error", "bad-key", "rate-limit", "refused",
        "error-mid-reply", "dropped", "cut-off", "refusal"])
def test_each_failure_gets_a_plain_message(project, fake_api, failure, message):
    project.write("app.py", "x = 1\n")
    fake_api.reply(failure)
    _assert_clean_failure(project.run("scan"), message)


def test_offline(project, fake_api):
    project.write("app.py", "x = 1\n")
    fake_api.close()
    _assert_clean_failure(project.run("scan"), "Lost the connection")


def test_missing_api_key(project, fake_api):
    project.write("app.py", "x = 1\n")
    del project.env["ANTHROPIC_API_KEY"]
    _assert_clean_failure(project.run("scan"), "ANTHROPIC_API_KEY not set")
    assert fake_api.requests == []


def test_a_long_scan_is_still_shown(project, fake_api):
    """Unlike a commit review, a scan that hits its length limit is still useful."""
    project.write("app.py", "x = 1\n")
    fake_api.reply(Stopped("app.py:1 unused variable", "max_tokens"))
    r = project.run("scan")
    assert r.returncode == 0, r.output
    assert "unused variable" in r.stdout


def test_a_brief_blip_is_retried(project, fake_api):
    project.write("app.py", "x = 1\n")
    fake_api.reply(Fail(529, retry=True), "All clean.")
    r = project.run("scan")
    assert r.returncode == 0, r.output
    assert "All clean." in r.stdout


def test_a_real_bug_keeps_its_traceback():
    """run_cli must not swallow our own mistakes."""
    from llm import run_cli

    def buggy():
        raise KeyError("oops")

    with pytest.raises(KeyError):
        run_cli(buggy)


# ----- every command, through one kind of failure -----

@pytest.mark.parametrize("command", [
    ("start_task", "add dark mode"),
    ("brainstorm", "a cache"),
    ("onboard", "someone who reviews infra"),
    ("implement", "add a greeting"),
], ids=lambda c: c[0])
def test_each_command_fails_cleanly(project, fake_api, command):
    fake_api.reply(Fail(529))
    _assert_clean_failure(project.run(*command), OVERLOADED)


def test_pr_fails_cleanly(project, fake_api):
    project.write("app.py", "x = 1\n")
    project.git("add", ".")
    project.git("commit", "-qm", "start")
    project.git("checkout", "-qb", "feature")
    project.write("app.py", "x = 2\n")
    project.git("commit", "-qam", "change")
    fake_api.reply(Fail(529))
    _assert_clean_failure(project.run("pr_review", "main"), OVERLOADED)


def test_learn_still_saves_the_preference(project, fake_api):
    """The category is nice to have; losing what you taught it is not."""
    fake_api.reply(Fail(529))
    r = project.run("learn", "prefer guard clauses")
    assert r.returncode == 0, r.output
    assert project.rows("SELECT text, category FROM preferences") == [
        ("prefer guard clauses", "general")]


def test_implement_reports_edits_made_before_the_outage(project, fake_api):
    """You need to know the working tree changed, even if the run died."""
    fake_api.reply(ToolUse("write_file", {"path": "half.py", "content": "x = 1\n"}),
                   Fail(529))
    r = project.run("implement", "add two files", "--yes")
    _assert_clean_failure(r, OVERLOADED)
    assert "stopped early" in r.stdout
    assert "half.py" in r.stdout.split("Files changed")[1]


def test_chat_survives_an_outage(fake_api, monkeypatch, tmp_tiramisu_home):
    """One failed turn must not end the conversation or lose its history.

    Runs in-process: chat's prompt needs a real terminal, a turn does not.
    """
    import anthropic
    import chat
    client = anthropic.Anthropic(api_key="test-key", base_url=fake_api.url)
    messages = [{"role": "user", "content": "hello"}]

    fake_api.reply(Fail(529))
    chat.chat_turn(messages, "system", client)
    assert messages == [{"role": "user", "content": "hello"}]

    messages.append({"role": "user", "content": "still there?"})
    fake_api.reply("Yes.")
    chat.chat_turn(messages, "system", client)
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"][0].text == "Yes."


# ----- commits -----

@pytest.fixture
def staged(project):
    project.run("install_hooks", str(project.root))
    project.write("app.py", "x = 1\n")
    project.git("add", "app.py")
    return project


@pytest.mark.parametrize("failure", [
    Fail(529), CutOff("The logic looks fine so far, but"), Dropped("The logic"),
    Stopped("The logic looks fine so far, but", "max_tokens"), Stopped("", "refusal"),
], ids=["overloaded", "cut-off", "dropped", "too-long", "refusal"])
def test_an_unfinished_review_never_approves_a_commit(staged, fake_api, failure):
    fake_api.reply(failure)
    r = staged.git("commit", "-m", "change", check=False)
    assert r.returncode != 0
    assert "Traceback" not in r.output
    assert "Cookie approves" not in r.output
    assert "git commit --no-verify" in r.output
    assert staged.commit_count() == 0


def test_commit_works_when_only_the_draft_fails(staged, fake_api, tmp_path):
    """Eclair is a convenience: without a draft you just write your own."""
    editor = tmp_path / "editor.sh"
    editor.write_text('#!/bin/sh\necho "written by hand" > "$1"\n',
                      encoding="utf-8", newline="\n")
    staged.env["GIT_EDITOR"] = f'sh "{editor.as_posix()}"'
    fake_api.reply("LGTM.", Fail(529))
    r = staged.git("commit", check=False)
    assert r.returncode == 0, r.output
    assert "Could not draft" in r.output
    assert staged.last_message() == "written by hand"
