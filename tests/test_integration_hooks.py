"""
Integration tests for the git hooks: install them in a real repo, make real
commits, and check what git ends up with.

One commit makes two API calls, in git's hook order: Cookie's review
(pre-commit), then Eclair's message (prepare-commit-msg).
"""
import sys

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def hooked(project):
    """A repo with Tiramisu's hooks installed and one file staged."""
    r = project.run("install_hooks", str(project.root))
    assert r.returncode == 0, r.output
    project.write("app.py", "def greet(name):\n    return f'Hello, {name}'\n")
    project.git("add", "app.py")
    return project


def test_commit_is_reviewed_and_gets_a_drafted_message(hooked, fake_api):
    fake_api.reply("LGTM.", "feat: add greet")

    r = hooked.git("commit", check=False)

    assert r.returncode == 0, r.output
    assert hooked.last_message() == "feat: add greet"
    review, draft = fake_api.requests
    assert "Hello, {name}" in str(review["messages"])
    assert "Hello, {name}" in str(draft["messages"])


def test_commit_outcome_is_recorded_for_the_learning_loop(hooked, fake_api):
    fake_api.reply("LGTM.", "feat: add greet")
    hooked.git("commit")
    assert hooked.rows("SELECT outcome FROM reviews") == [("passed",)]
    assert hooked.rows("SELECT draft, final FROM commit_drafts") == [
        ("feat: add greet", "feat: add greet")]


def test_blocker_stops_the_commit(hooked, fake_api):
    fake_api.reply("[BLOCKER] name can be None.")

    r = hooked.git("commit", check=False)

    assert r.returncode != 0
    assert hooked.commit_count() == 0
    assert hooked.rows("SELECT outcome FROM reviews") == [("blocked_aborted",)]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX pseudo-terminal")
@pytest.mark.parametrize("answer, commits, outcome", [
    ("y", 1, "blocked_overridden"),
    ("n", 0, "blocked_aborted"),
])
def test_blocker_can_be_overridden_at_a_terminal(hooked, fake_api, answer, commits, outcome):
    fake_api.reply("[BLOCKER] name can be None.", "feat: add greet")

    r = hooked.commit_at_a_terminal(answer)

    assert "Commit anyway?" in r.output
    assert hooked.commit_count() == commits, r.output
    assert hooked.rows("SELECT outcome FROM reviews") == [(outcome,)]


def test_your_own_message_is_kept(hooked, fake_api):
    """With -m there is nothing to draft, so only the review calls the API."""
    hooked.git("commit", "-m", "my words")
    assert hooked.last_message() == "my words"
    assert len(fake_api.requests) == 1


def test_no_verify_skips_the_review(hooked, fake_api):
    hooked.git("commit", "--no-verify", "-m", "in a hurry")
    assert hooked.commit_count() == 1
    assert fake_api.requests == []


def test_installer_leaves_someone_elses_hook_alone(project):
    hook = project.root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")

    r = project.run("install_hooks", str(project.root))    # no answer = no

    assert r.returncode == 0, r.output
    assert "echo mine" in hook.read_text(encoding="utf-8")


def test_installing_twice_is_safe(hooked, fake_api):
    r = hooked.run("install_hooks", str(hooked.root))
    assert r.returncode == 0, r.output
    fake_api.reply("LGTM.", "feat: add greet")
    assert hooked.git("commit", check=False).returncode == 0
