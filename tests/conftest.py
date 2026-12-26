"""
Shared pytest fixtures for the Tiramisu test suite.

Phase 1 priorities (see CLAUDE.md §8 and Phase plan in commit history):
  - Mock the Anthropic API so we never burn tokens during tests
  - Provide an isolated TIRAMISU_HOME so we never touch the user's real DB
  - Provide an isolated cwd so path-sandbox tests have a known root
"""
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

# Make scripts/ and hooks/ importable from anywhere in the test suite.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "tests"))


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "integration: runs real scripts against a fake API (about a minute; "
        "skip with -m 'not integration')")


@pytest.fixture
def tmp_tiramisu_home(monkeypatch, tmp_path):
    """
    Isolate ~/.tiramisu for a test. Sets TIRAMISU_HOME to a fresh tmp dir
    so `memory.py` writes to a throwaway SQLite file, not the user's real
    learnings.db.

    Sets BOTH the env var AND patches already-imported modules' module-level
    constants. The env var alone is not enough: `memory.py` does
        TIRAMISU_HOME = Path(os.environ.get("TIRAMISU_HOME", ...))
        DB_PATH = TIRAMISU_HOME / "learnings.db"
    at import time, so if memory was already imported by a previous test (or
    by another test file via the import cache), the env var change has no
    effect on its DB_PATH. Same story for research.py.
    """
    home = tmp_path / "tiramisu_home"
    home.mkdir()
    monkeypatch.setenv("TIRAMISU_HOME", str(home))

    # Patch already-imported modules' captured paths.
    for mod_name, attrs in (
        ("memory",            ("TIRAMISU_HOME", "DB_PATH")),
        ("research",          ("TIRAMISU_HOME",)),
        ("research_common",   ("TIRAMISU_HOME",)),
        ("research_discovery", ("TIRAMISU_HOME",)),
    ):
        try:
            mod = __import__(mod_name)
        except ImportError:
            continue
        if hasattr(mod, "TIRAMISU_HOME"):
            monkeypatch.setattr(mod, "TIRAMISU_HOME", home)
        if "DB_PATH" in attrs and hasattr(mod, "DB_PATH"):
            monkeypatch.setattr(mod, "DB_PATH", home / "learnings.db")

    yield home


@pytest.fixture
def clear_steering_cache():
    """
    Steering's `_read` is `@lru_cache`d so tests that mutate files between
    calls need to invalidate the cache, otherwise the second call returns the
    cached pre-mutation content.
    """
    try:
        import steering
        steering._read.cache_clear()
    except ImportError:
        pass
    yield
    try:
        import steering
        steering._read.cache_clear()
    except ImportError:
        pass


@pytest.fixture
def tmp_workspace(monkeypatch, tmp_path):
    """
    Isolate the working directory for a test. Used by path-sandbox tests
    that need a known cwd to assert that escapes (../, absolute paths) are
    rejected.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    yield workspace


@pytest.fixture
def mock_invoke(monkeypatch):
    """
    Replace llm.invoke with a controllable fake. Returns a controller object
    with .set("response text") that subsequent calls will return.

    Important: this also patches every *consumer* module's local `invoke`
    reference, because Python's `from llm import invoke` captures the function
    object at import time. Patching only `llm.invoke` would not redirect
    callers that already did `from llm import invoke` at module load. The
    consumer list below is the audit set of every module that imports
    invoke from llm; if you add a new one, add it here too.

    Use case: testing dispatch.route() without burning real Haiku tokens.

        def test_something(mock_invoke):
            mock_invoke.set("implement")
            from dispatch import route
            assert route("...") == "implement"
    """
    state = {"response": "implement"}

    def fake_invoke(prompt, system=None, model=None,
                    max_tokens=None):
        return state["response"]

    # Patch llm.invoke first
    import llm
    monkeypatch.setattr(llm, "invoke", fake_invoke)

    # Then patch each consumer's local reference. Importing the module first
    # ensures the bound name exists before we replace it.
    for mod_name in ("dispatch", "learn", "research",
                     "research_discovery", "research_library", "repo_context"):
        try:
            mod = __import__(mod_name)
            if hasattr(mod, "invoke"):
                monkeypatch.setattr(mod, "invoke", fake_invoke)
        except ImportError:
            pass

    class Controller:
        def set(self, response: str) -> None:
            state["response"] = response

        @property
        def response(self) -> str:
            return state["response"]

    return Controller()


# ----- integration: real scripts, real SDK, fake API -----

@pytest.fixture
def fake_api():
    """A local stand-in for the Anthropic API. See tests/fake_anthropic.py."""
    from fake_anthropic import FakeAnthropic
    api = FakeAnthropic()
    yield api
    api.close()


@pytest.fixture
def cli_env(tmp_path, fake_api):
    """
    Environment for running Tiramisu as a separate process.

    Everything that could reach the developer's machine is replaced: the API
    key and URL, TIRAMISU_HOME, the git config, and any proxy.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("ANTHROPIC_", "TIRAMISU_", "GIT_"))
           and not k.upper().endswith("_PROXY")}
    empty_git_config = tmp_path / "gitconfig"
    empty_git_config.write_text("", encoding="utf-8")
    env.update(
        ANTHROPIC_API_KEY="test-key",
        ANTHROPIC_BASE_URL=fake_api.url,
        TIRAMISU_HOME=str(tmp_path / "tiramisu_home"),
        TIRAMISU_RENDER="stream",
        NO_PROXY="127.0.0.1",
        GIT_CONFIG_GLOBAL=str(empty_git_config),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_EDITOR="true",      # accept the drafted commit message as-is
        GIT_TERMINAL_PROMPT="0",    # never wait for an answer on your terminal
        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com",
    )
    return env


@pytest.fixture
def project(tmp_path, cli_env):
    """An empty git repo to work in. The space in its path is deliberate."""
    root = tmp_path / "my project"
    root.mkdir()
    p = Project(root, cli_env)
    p.git("init", "-q", "-b", "main")
    return p


class Project:
    def __init__(self, root, env):
        self.root, self.env = root, env

    def _run(self, cmd, stdin, cwd="."):
        r = subprocess.run([str(c) for c in cmd], cwd=self.root / cwd, env=self.env, input=stdin,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
        r.output = r.stdout + r.stderr
        return r

    def run(self, script, *args, stdin="", cwd="."):
        """Run scripts/<script>.py the way the `t` dispatcher does."""
        return self._run([sys.executable, ROOT / "scripts" / f"{script}.py", *args], stdin, cwd)

    def git(self, *args, check=True):
        r = self._run(["git", *args], "")
        assert not check or r.returncode == 0, r.output
        return r

    def commit_at_a_terminal(self, answer):
        """Run `git commit` with a real (pseudo) terminal and type `answer`."""
        self.env.pop("GIT_TERMINAL_PROMPT")
        in_a_terminal = ("import os, pty, sys; "
                         "sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))")
        return self._run([sys.executable, "-c", in_a_terminal, "git", "commit"], f"{answer}\n")

    def write(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def commit_count(self):
        r = self.git("rev-list", "--count", "HEAD", check=False)
        return int(r.stdout) if r.returncode == 0 else 0

    def last_message(self):
        return self.git("log", "-1", "--format=%B").stdout.strip()

    def rows(self, query):
        """Read back what the run stored in its (isolated) learnings.db."""
        with closing(sqlite3.connect(Path(self.env["TIRAMISU_HOME"]) / "learnings.db")) as db:
            return db.execute(query).fetchall()
