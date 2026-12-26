#!/usr/bin/env python3
"""
Eclair, the implementation agent.

Writes code with full codebase access. Uses Anthropic's tool-use API to
iteratively read files, search the codebase, edit code, and verify changes.

Usage:
    t implement "add a logout button to the header"
    t implement --auto "fix the failing test in test_auth.py"
    t implement --yes "..."         # skip ALL confirmations (use with care)
    t implement --max 100 "..."     # raise iteration cap
    t implement --plan latest       # build the plan you last saved with `t task`
    t implement --plan add_dark_mode
    t implement --test "make check" "..."   # how to run this project's tests
    t implement --no-tests "..."    # let her finish without running them

What you get:
    1. Steering composition (Eclair persona + engineering principles + code style + your preferences)
    2. Tools: read_file, write_file, edit_file, list_files, glob, grep, run_shell, done,
       and look_up_docs if CONTEXT7_API_KEY is set
    3. Confirmation prompts before any file write or shell command (unless --auto/--yes)
    4. A streaming view of Eclair's reasoning as she works
    5. If she changed files, she can't finish until the project's tests pass
    6. After she finishes, run `git diff` to see what changed.
       Run `git commit` to trigger Cookie's review automatically.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from llm import (
    _client, DEFAULT_MODEL, _log_api_usage, cost_of, describe_failure,
    require_complete, run_cli,
)
from steering import load_steering
import docs_lookup
from plans import PlanNotFound, find_plan, plan_for, task_of
from verify import (
    FAILED, NONE_FOUND, PASSED, UNAVAILABLE, find_test_command, parse_command, run_tests,
)
import memory


MAX_FILE_CHARS    = 30_000
MAX_GREP_RESULTS  = 100
MAX_LIST_RESULTS  = 200
MAX_SHELL_OUTPUT  = 5_000
SHELL_TIMEOUT_SEC = 180
MAX_FAILED_CHECKS = 5       # failing test runs before Eclair has to stop
SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", "target", ".idea", ".next", "coverage",
    ".mypy_cache", ".pytest_cache",
}


# ----- Tool definitions -----

TOOLS = [
    {
        "name": "read_file",
        "description": "Read the contents of a file. Use this to understand existing code before editing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file, relative or absolute."}
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": (
            "Write content to a file. OVERWRITES the file if it exists, creates it otherwise. "
            "Use for new files or when you need to fully rewrite a file. For modifying existing code, prefer edit_file."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": (
            "Make a surgical edit by replacing exact text in a file. "
            "old_string must match EXACTLY, including all whitespace and indentation, "
            "and must be unique in the file (or the call will fail). Prefer this over write_file for modifications."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "old_string": {"type": "string"},
                "new_string": {"type": "string"},
            },
            "required": ["path", "old_string", "new_string"],
        },
    },
    {
        "name": "list_files",
        "description": "List files in a directory. Use to explore codebase structure.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path. Defaults to current working directory."},
                "recursive": {"type": "boolean", "default": False},
            },
            "required": ["path"],
        },
    },
    {
        "name": "glob",
        "description": "Find files matching a glob pattern like '**/*.py' or 'src/**/auth*.ts'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "grep",
        "description": "Search file contents for a regex pattern. Returns 'path:line: matching content'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string"},
                "path": {"type": "string", "description": "Directory to search. Defaults to current dir."},
                "glob": {"type": "string", "description": "Optional file filter, e.g. '*.py'."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "run_shell",
        "description": (
            "Run a shell command. Use for tests, linters, builds. USER WILL CONFIRM unless --yes was passed. "
            "Returns exit code and combined stdout+stderr."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "done",
        "description": (
            "Call this when implementation is complete. Provide a clear summary of what was changed "
            "and why. If you changed files, this runs the project's tests and is refused until they pass."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
            },
            "required": ["summary"],
        },
    },
]


# Offered only when CONTEXT7_API_KEY is set.
DOCS_TOOL = {
    "name": "look_up_docs",
    "description": (
        "Look up a library's current documentation. Use it before you write code against a library "
        "whose API may have changed, or that you don't know well. The text goes to an outside "
        "service (Context7), so ask a short general question. Never include code, file contents, "
        "secrets or names from this project. USER WILL CONFIRM unless --yes was passed."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "library": {"type": "string",
                        "description": "Library name, or a Context7 id like /org/project."},
            "question": {"type": "string",
                         "description": "What you need to know, e.g. 'how to stream a response'."},
        },
        "required": ["library", "question"],
    },
}


def available_tools() -> list[dict]:
    return [*TOOLS, DOCS_TOOL] if docs_lookup.enabled() else TOOLS


# ----- Tool execution -----

class AgentState:
    def __init__(self, auto_writes=False, auto_shell=False,
                 test_command=None, check_tests=True):
        self.auto_writes = auto_writes
        self.auto_shell = auto_shell
        self.test_command = test_command    # None: work it out from the project
        self.check_tests = check_tests
        self.files_changed = set()
        self.done_summary = None
        self.tests = None                   # last test status; None: never run
        self.failed_checks = 0

    def confirm(self, message, default_yes=True):
        prompt = "[Y/n]" if default_yes else "[y/N]"
        try:
            ans = input(f"    {message} {prompt} ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if not ans:
            return default_yes
        return ans == "y"


def _is_skipped(path: Path) -> bool:
    return any(part in SKIP_DIRS for part in path.parts)


def _validate_path(p: Path) -> str | None:
    """Return an error string if path escapes cwd, or None if safe."""
    try:
        resolved = p.resolve()
    except (OSError, ValueError) as e:
        return f"Error: invalid path: {e}"
    if not resolved.is_relative_to(Path.cwd().resolve()):
        return f"Error: path {p} is outside the working directory."
    return None


def execute_tool(name, tool_input, state: AgentState):
    """Execute a tool call. Returns string result for the model."""
    try:
        if name == "read_file":
            p = Path(tool_input["path"])
            if err := _validate_path(p):
                return err
            if not p.exists():
                return f"Error: file not found: {p}"
            text = p.read_text(encoding="utf-8", errors="replace")
            if len(text) > MAX_FILE_CHARS:
                return text[:MAX_FILE_CHARS] + f"\n... [truncated -- file is {len(text)} chars total]"
            return text

        elif name == "write_file":
            p = Path(tool_input["path"])
            if err := _validate_path(p if p.exists() else p.parent if p.parent.exists() else p):
                return err
            content = tool_input["content"]
            is_new = not p.exists()
            label = "create" if is_new else "overwrite"

            print(f"\n  [{label}] {p}  ({len(content)} chars)")
            if not is_new:
                old = p.read_text(encoding="utf-8", errors="replace")
                print(f"           replacing {len(old)} existing chars")
            preview = content[:200].replace("\n", "\n           ")
            print(f"           preview: {preview}{'...' if len(content) > 200 else ''}")

            if not state.auto_writes:
                if not state.confirm("apply?"):
                    return "User declined the write."

            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            state.files_changed.add(str(p))
            return f"Wrote {len(content)} chars to {p}."

        elif name == "edit_file":
            p = Path(tool_input["path"])
            if err := _validate_path(p):
                return err
            old = tool_input["old_string"]
            new = tool_input["new_string"]
            if not p.exists():
                return f"Error: file not found: {p}"
            content = p.read_text(encoding="utf-8", errors="replace")
            if old not in content:
                return f"Error: old_string not found in {p}. Re-read the file and try again with exact whitespace."
            count = content.count(old)
            if count > 1:
                return (
                    f"Error: old_string appears {count} times in {p} -- not unique. "
                    "Include more surrounding context to make it unique."
                )

            print(f"\n  [edit] {p}")
            for line in old.splitlines()[:6]:
                print(f"         - {line}")
            if len(old.splitlines()) > 6:
                print(f"         - ... ({len(old.splitlines()) - 6} more lines)")
            for line in new.splitlines()[:6]:
                print(f"         + {line}")
            if len(new.splitlines()) > 6:
                print(f"         + ... ({len(new.splitlines()) - 6} more lines)")

            if not state.auto_writes:
                if not state.confirm("apply?"):
                    return "User declined the edit."

            p.write_text(content.replace(old, new, 1), encoding="utf-8")
            state.files_changed.add(str(p))
            return f"Edited {p}."

        elif name == "list_files":
            p = Path(tool_input.get("path") or ".")
            if err := _validate_path(p):
                return err
            recursive = tool_input.get("recursive", False)
            if not p.exists():
                return f"Error: path not found: {p}"
            items = []
            if recursive:
                for x in p.rglob("*"):
                    if _is_skipped(x):
                        continue
                    items.append(str(x))
                    if len(items) >= MAX_LIST_RESULTS:
                        break
            else:
                for x in sorted(p.iterdir()):
                    if _is_skipped(x):
                        continue
                    suffix = "/" if x.is_dir() else ""
                    items.append(f"{x}{suffix}")
            return "\n".join(items) if items else "(empty)"

        elif name == "glob":
            pattern = tool_input["pattern"]
            matches = []
            for m in Path(".").glob(pattern):
                if _is_skipped(m):
                    continue
                matches.append(str(m))
                if len(matches) >= MAX_LIST_RESULTS:
                    break
            return "\n".join(matches) if matches else "(no matches)"

        elif name == "grep":
            pattern = tool_input["pattern"]
            search_root = Path(tool_input.get("path") or ".")
            if err := _validate_path(search_root):
                return err
            glob_filter = tool_input.get("glob")
            try:
                regex = re.compile(pattern)
            except re.error as e:
                return f"Error: invalid regex: {e}"

            results = []
            iterator = search_root.rglob(glob_filter) if glob_filter else search_root.rglob("*")
            for f in iterator:
                if not f.is_file() or _is_skipped(f):
                    continue
                try:
                    for i, line in enumerate(
                        f.read_text(encoding="utf-8", errors="replace").splitlines(), 1
                    ):
                        if regex.search(line):
                            results.append(f"{f}:{i}: {line[:300]}")
                            if len(results) >= MAX_GREP_RESULTS:
                                break
                except Exception:
                    pass
                if len(results) >= MAX_GREP_RESULTS:
                    break
            if not results:
                return "(no matches)"
            return "\n".join(results)

        elif name == "run_shell":
            cmd = tool_input["command"]
            print(f"\n  [shell] {cmd}")
            if not state.auto_shell:
                if not state.confirm("run?", default_yes=False):
                    return "User declined to run the command."
            try:
                argv = shlex.split(cmd)
            except ValueError as e:
                return f"Error: could not parse command: {e}"
            try:
                result = subprocess.run(
                    argv, capture_output=True, text=True, timeout=SHELL_TIMEOUT_SEC
                )
            except subprocess.TimeoutExpired:
                return f"Error: command timed out after {SHELL_TIMEOUT_SEC}s."
            except FileNotFoundError:
                return f"Error: command not found: {argv[0]}"
            out = (result.stdout or "") + (result.stderr or "")
            if len(out) > MAX_SHELL_OUTPUT:
                out = out[:MAX_SHELL_OUTPUT] + f"\n... [truncated -- {len(out)} chars total]"
            return f"Exit code: {result.returncode}\n{out}"

        elif name == "look_up_docs":
            return look_up_docs(tool_input["library"], tool_input["question"], state)

        elif name == "done":
            if problem := check_work(state):
                return problem
            state.done_summary = tool_input.get("summary", "")
            return "Acknowledged. Implementation complete."

        else:
            return f"Error: unknown tool '{name}'"

    except Exception as e:
        return f"Tool error: {type(e).__name__}: {e}"


def look_up_docs(library: str, question: str, state: AgentState) -> str:
    """Ask Context7. Shows exactly what leaves the machine before it does."""
    if problem := docs_lookup.problem_with(library, question):
        return f"Error: not sent: {problem}"
    print(f"\n  [docs] ask Context7 about {library!r}: {question!r}")
    if not state.auto_shell and not state.confirm("send?", default_yes=False):
        return "User declined the lookup. Carry on without it."
    try:
        return docs_lookup.look_up(library, question)
    except docs_lookup.LookupFailed as e:
        print(f"  [docs] {e}")
        return f"Error: {e} Carry on, and say in your summary that the docs weren't checked."
# ----- Test gate -----

TESTS_FAILED = """NOT DONE: the project's tests fail.

Fix your change, then call done again. Do not delete, skip or weaken a test to
get a pass. If a failure has nothing to do with your change, don't call done:
stop and tell the user what you found.

{output}"""


def check_work(state: AgentState) -> str | None:
    """Run the project's tests. Returns what to tell Eclair if they fail.

    This runs code Eclair just wrote, so it asks first unless --yes, like any
    other shell command. `--auto` covers file writes only.
    """
    if not state.files_changed or not state.check_tests:
        return None
    command = state.test_command or find_test_command(Path.cwd())
    if command is None:
        state.tests = NONE_FOUND
        return None

    print(f"\n  [tests] {subprocess.list2cmdline(command)}")
    if not state.auto_shell and not state.confirm("run the tests to check her work?",
                                                  default_yes=False):
        state.tests = None
        return None

    outcome = run_tests(command, Path.cwd())
    state.tests = outcome.status
    print(f"  [tests] {outcome.status}")
    if outcome.status != FAILED:
        return None
    state.failed_checks += 1
    return TESTS_FAILED.format(output=outcome.output)


def report_tests(state: AgentState) -> str:
    """One honest line about how well the work was checked."""
    return {
        PASSED:      "Tests: passed.",
        FAILED:      "Tests: STILL FAILING. This work is not finished.",
        NONE_FOUND:  "Tests: none found, so nothing has checked this work. "
                     "If there are some, name the command with --test.",
        UNAVAILABLE: "Tests: could not run, so nothing has checked this work. "
                     "Is the test tool installed? You can name a command with --test.",
    }.get(state.tests, "Tests: not run, so nothing has checked this work.")


def changed_tests(files) -> list[str]:
    """Test files among `files`. A pass means less if she edited the tests."""
    return sorted(f for f in files if re.search(r"(^|[/\\_.])(test|spec)s?([/\\_.]|$)|Tests?\.\w+$", f))


# ----- Codebase overview -----

def build_codebase_overview(cwd: Path) -> str:
    parts = [f"Working directory: {cwd}"]

    # Top-level files
    try:
        top = sorted(
            x.name + ("/" if x.is_dir() else "")
            for x in cwd.iterdir()
            if not x.name.startswith(".") and x.name not in SKIP_DIRS
        )[:50]
        if top:
            parts.append("Top level: " + ", ".join(top))
    except Exception:
        pass

    # README excerpt if present
    for name in ("README.md", "README.rst", "readme.md", "README"):
        readme = cwd / name
        if readme.exists():
            try:
                text = readme.read_text(encoding="utf-8", errors="replace")
                excerpt = text[:1500].rstrip()
                if len(text) > 1500:
                    excerpt += "\n... [truncated]"
                parts.append(f"\n## {name}\n{excerpt}")
            except Exception:
                pass
            break

    return "\n".join(parts)


# ----- Agent loop -----

WORKING_MODE = """
# WORKING MODE -- ACTING WITH TOOLS

You have file read/write/search tools. Your job: implement the user's request
with surgical changes.

Loop:
  1. EXPLORE first -- use glob/grep/list_files/read_file to understand the
     codebase before editing. Don't guess at file paths.
  2. PLAN briefly -- say what you'll change and why before editing.
  3. EDIT surgically -- prefer edit_file over write_file when modifying
     existing code. Match indentation exactly.
  4. VERIFY when sensible -- if there are tests or a linter, run them via
     run_shell.
  5. When complete, call the `done` tool with a clear summary of what changed.
     It runs the project's tests and is refused until they pass.

Rules:
  - Touch ONLY code that the request requires. No "while I'm here" cleanup.
  - If the request is ambiguous, ask the user before guessing.
  - Don't repeat tool calls -- you've seen what you've already read.
  - Don't call done() until the work is actually finished.
"""


PLAN_SECTION = """\
The user agreed this plan before you started. Follow it:
  - Meet every acceptance criterion.
  - Do nothing it calls out of scope, even if it looks useful. Mention the idea
    in your done() summary instead.
  - If the code shows part of the plan is wrong, stop and say so. Don't guess.
  - In your done() summary, go through the acceptance criteria one by one and
    say how each is met, or that it isn't.

<plan>
{plan}
</plan>

"""


# ----- context management -----

# A long run accumulates tool results (file reads up to 30K chars each).
# Past this total budget the oldest results get elided in one batch.
# Batching matters: eliding one round per iteration would move the first
# changed byte forward every call and invalidate the prompt cache each
# time, while a batch elision invalidates it once per overflow.
MAX_TOOL_RESULT_CHARS   = 120_000
KEEP_RECENT_TOOL_ROUNDS = 4
ELIDED_NOTE = ("[tool result elided to save context -- "
               "call the tool again if you still need it]")


def trim_tool_history(messages) -> int:
    """Elide old tool_result contents once their total exceeds the budget.

    Only the `content` string of tool_result blocks is replaced; message
    structure and tool_use ids are untouched, so the API's tool pairing
    rules still hold. The most recent KEEP_RECENT_TOOL_ROUNDS rounds are
    never elided. Returns the number of results elided.
    """
    rounds = [m for m in messages
              if m["role"] == "user" and isinstance(m["content"], list)]
    total = sum(
        len(block.get("content") or "")
        for m in rounds for block in m["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    )
    if total <= MAX_TOOL_RESULT_CHARS:
        return 0

    elided = 0
    for m in rounds[:-KEEP_RECENT_TOOL_ROUNDS]:
        for block in m["content"]:
            if (isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("content") != ELIDED_NOTE):
                block["content"] = ELIDED_NOTE
                elided += 1
    return elided


# ----- run budget -----

# Estimated USD cap for one `t implement` run. Eclair is the only agent
# that runs autonomously for up to 50 iterations, so iteration count alone
# is a weak guardrail -- a run that keeps re-reading big files can cost a
# lot in few iterations. When the running estimate crosses the budget the
# loop stops cleanly instead of letting the surprise land on the invoice.
DEFAULT_BUDGET_USD = 5.00


def run_agent(initial_messages, system, state: AgentState, max_iterations=50,
              budget_usd: float = DEFAULT_BUDGET_USD):
    client = _client()
    messages = list(initial_messages)
    tools = available_tools()
    spent_usd = 0.0

    # Cache the composed system prompt (same pattern as llm.py). Every
    # iteration re-sends tools + system, so the breakpoint makes each
    # iteration after the first a cheap cache read instead of a full-price
    # re-process of the whole steering doc.
    system_blocks = [
        {"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}
    ]

    for iteration in range(1, max_iterations + 1):
        print(f"\n{'-' * 60}")
        print(f"  Iteration {iteration}  (~${spent_usd:.2f} spent)")
        print('-' * 60)

        with client.messages.stream(
            model=DEFAULT_MODEL,
            max_tokens=8192,
            thinking={"type": "adaptive"},
            system=system_blocks,
            tools=tools,
            messages=messages,
        ) as stream:
            for text in stream.text_stream:
                print(text, end="", flush=True)
            print()
            final = stream.get_final_message()
        _log_api_usage(final.usage, DEFAULT_MODEL)
        spent_usd += cost_of(final.usage, DEFAULT_MODEL)
        require_complete(final)

        # Collect tool calls
        tool_uses = [b for b in final.content if b.type == "tool_use"]

        # If no tool calls, model has finished (without calling done)
        if not tool_uses:
            print("\n  [Eclair stopped without calling done()]")
            break

        # Execute each tool call
        tool_results = []
        # done() last, so the tests see every edit made in the same turn.
        for tu in sorted(tool_uses, key=lambda t: t.name == "done"):
            print(f"\n  ↳ tool: {tu.name}")
            result = execute_tool(tu.name, tu.input, state)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tu.id,
                "content": result,
            })

        # Append to message history
        messages.append({"role": "assistant", "content": final.content})
        messages.append({"role": "user", "content": tool_results})

        elided = trim_tool_history(messages)
        if elided:
            print(f"\n  [context: elided {elided} old tool results to stay under budget]")

        # If Eclair called done, exit cleanly
        if state.done_summary is not None:
            break

        if state.failed_checks >= MAX_FAILED_CHECKS:
            print(f"\n  [tests] still failing after {MAX_FAILED_CHECKS} tries. Stopping.")
            break

        # Budget gate: checked AFTER appending results so the transcript
        # stays consistent if the user re-runs with a higher budget.
        if budget_usd and spent_usd >= budget_usd:
            print(f"\n  [budget] ~${spent_usd:.2f} spent >= ${budget_usd:.2f} cap. "
                  f"Stopping before the next iteration.")
            print(f"  Re-run with --budget {budget_usd * 2:.0f} to continue, "
                  f"or review the partial work with `git diff`.")
            break

    return state.done_summary


# ----- CLI entry -----

def parse_args():
    p = argparse.ArgumentParser(
        description="Eclair the implementation agent. Writes code with full codebase access."
    )
    p.add_argument("description", nargs="*",
                   help="What to implement. Optional with --plan.")
    p.add_argument("--plan", metavar="NAME",
                   help="Follow a plan saved by `t task`: its name, a path, or 'latest'.")
    p.add_argument("--auto", action="store_true",
                   help="Skip confirmation on file writes (still confirms shell).")
    p.add_argument("--yes", action="store_true",
                   help="Skip ALL confirmations including shell. Use with care.")
    p.add_argument("--max", type=int, default=50,
                   help="Max iterations (default 50).")
    p.add_argument("--budget", type=float, default=DEFAULT_BUDGET_USD,
                   help=f"Estimated USD cap for this run (default "
                        f"{DEFAULT_BUDGET_USD:.2f}; 0 disables).")
    p.add_argument("--test", metavar="CMD",
                   help="Command that runs this project's tests (default: worked out).")
    p.add_argument("--no-tests", action="store_true",
                   help="Let her finish without running the tests.")
    return p.parse_args()


def main():
    args = parse_args()
    description = " ".join(args.description).strip()

    try:
        plan = find_plan(args.plan) if args.plan else None
    except PlanNotFound as e:
        print(f"[implement] {e}")
        sys.exit(1)
    if plan and not description:
        description = task_of(plan)

    if not description:
        print("[implement] No task description given.")
        sys.exit(1)

    cwd = Path.cwd()

    # Build steering: Eclair persona + engineering + universal style + preferences.
    # Language-specific style is omitted up front -- Eclair will see relevant
    # files via tool use and the steering doc is already long.
    system = load_steering(
        agent="eclair",
        languages=None,
        include_engineering=True,
        include_communication=False,
        include_universal_style=True,
        include_preferences=True,
    )
    system += WORKING_MODE

    overview = build_codebase_overview(cwd)

    initial_prompt = (
        f"Task: {description}\n\n"
        f"{PLAN_SECTION.format(plan=plan.read_text(encoding='utf-8')) if plan else ''}"
        f"{overview}\n\n"
        "Begin by exploring the codebase as needed, then plan, then edit. "
        "Call done() with a summary when finished."
    )

    print(f"\n{'=' * 60}")
    print(f"  Eclair the implementer")
    print(f"  Task:  {description}")
    print(f"  Cwd:   {cwd}")
    if plan:
        print(f"  Plan:  {plan}")
    elif saved := plan_for(description):
        print(f"  Plan:  not used. To follow the saved one, add --plan {saved.stem}")
    if args.auto:
        print(f"  Mode:  --auto (no confirm on writes)")
    if args.yes:
        print(f"  Mode:  --yes (no confirm on anything)")
    print('=' * 60)

    state = AgentState(
        auto_writes=args.auto or args.yes,
        auto_shell=args.yes,
        test_command=parse_command(args.test) if args.test else None,
        check_tests=not args.no_tests,
    )

    summary = failure = None
    try:
        summary = run_agent(
            initial_messages=[{"role": "user", "content": initial_prompt}],
            system=system,
            state=state,
            max_iterations=args.max,
            budget_usd=args.budget,
        )
    except Exception as e:
        # Files may already be edited, so still print the report below.
        failure = describe_failure(e)
        if failure is None:
            raise

    # Final report
    print(f"\n{'=' * 60}")
    print("  Eclair finished" if summary is not None else "  Eclair stopped early")
    print('=' * 60)
    if summary:
        print(f"\n{summary}\n")
    if state.files_changed:
        print(f"Files changed ({len(state.files_changed)}):")
        for f in sorted(state.files_changed):
            print(f"  - {f}")
        print(f"\n{report_tests(state)}")
        if edited := changed_tests(state.files_changed):
            print(f"She edited tests, so check those changes yourself: {', '.join(edited)}")
        print("\nReview the diff: git diff")
        print("Commit (Cookie will review): git commit")
    else:
        print("No files were changed.")
    print()

    if failure:
        print(f"[tiramisu] {failure}", file=sys.stderr)
    if failure or state.tests == FAILED:
        sys.exit(1)


if __name__ == "__main__":
    run_cli(main)
