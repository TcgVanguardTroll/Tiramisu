"""
Find and run a project's own tests.

`t implement` uses this to decide whether Eclair is really finished. It only
finds and runs. Asking the user first is the caller's job.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

TEST_TIMEOUT_SEC = 600
MAX_TEST_OUTPUT  = 5_000

PASSED      = "passed"
FAILED      = "failed"
NONE_FOUND  = "none found"
UNAVAILABLE = "unavailable"     # the test tool itself is missing

PYTEST_NO_TESTS = 5     # pytest's exit code when it collects nothing


@dataclass
class Outcome:
    status: str
    output: str = ""


def parse_command(text: str) -> list[str]:
    """Split a command typed by the user, keeping Windows backslashes."""
    if os.name != "nt":
        return shlex.split(text)
    return [part.strip('"\'') for part in shlex.split(text, posix=False)]


def find_test_command(root: Path) -> list[str] | None:
    """The command that runs this project's tests, or None if it has none."""
    if _has_python_tests(root):
        return [_python_for(root), "-m", "pytest", "-q"]
    if _has_npm_tests(root):
        return ["npm", "test"]
    gradle = root / ("gradlew.bat" if os.name == "nt" else "gradlew")
    for marker, command in (
        (root / "go.mod",     ["go", "test", "./..."]),
        (root / "Cargo.toml", ["cargo", "test"]),
        (gradle,              [str(gradle), "test"]),
        (root / "pom.xml",    ["mvn", "-q", "test"]),
    ):
        if marker.exists():
            return command
    return None


def _has_python_tests(root: Path) -> bool:
    if any(root.glob("test_*.py")):
        return True
    return any(
        next((root / folder).rglob(pattern), None)
        for folder in ("tests", "test")
        for pattern in ("test_*.py", "*_test.py")
    )


def _python_for(root: Path) -> str:
    """The project's virtual environment if it has one, else this Python."""
    for venv in (".venv", "venv"):
        for exe in ("Scripts/python.exe", "bin/python"):
            if (root / venv / exe).exists():
                return str(root / venv / exe)
    return sys.executable


def _has_npm_tests(root: Path) -> bool:
    try:
        package = json.loads((root / "package.json").read_text(encoding="utf-8"))
        script = package["scripts"]["test"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return "no test specified" not in script    # what `npm init` puts there


def run_tests(command: list[str], root: Path, timeout: float = TEST_TIMEOUT_SEC) -> Outcome:
    # On Windows `npm` is npm.cmd, which subprocess only finds by its full name.
    argv = [shutil.which(command[0]) or command[0], *command[1:]]
    # A file, not a pipe: a leftover grandchild can hold a pipe open forever.
    with tempfile.TemporaryFile() as log:
        try:
            code = subprocess.run(
                argv, cwd=root, stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, timeout=timeout,
                env=_test_env(),
            ).returncode
        except subprocess.TimeoutExpired:
            return Outcome(FAILED, f"The tests did not finish within {timeout:g}s.")
        except OSError as e:
            return Outcome(UNAVAILABLE, f"{command[0]}: {e.strerror or e}")
        log.seek(0)
        output = log.read().decode("utf-8", errors="replace").strip()

    return Outcome(_status(command, code, output), _tail(output))


def _test_env() -> dict[str, str]:
    return {
        **os.environ,
        "CI": "true",       # stops watch modes
        # Python spots a changed file by its size and its time in seconds, so
        # a quick fix of the same length would be tested as the old code.
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _status(command: list[str], code: int, output: str) -> str:
    if code == 0:
        return PASSED
    if "pytest" in command:
        if code == PYTEST_NO_TESTS:
            return NONE_FOUND
        if output.endswith("No module named pytest"):
            return UNAVAILABLE
    return FAILED


def _tail(output: str) -> str:
    """Keep the end: that is where test runners put the summary."""
    if len(output) <= MAX_TEST_OUTPUT:
        return output
    return "... [earlier output cut]\n" + output[-MAX_TEST_OUTPUT:]
