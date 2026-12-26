"""
Saved plans: `t task` writes them, `t implement` follows them.

They live in the repo you're in, under shared_workspace/tasks/.
"""
import re
from pathlib import Path

from gitutil import repo_root

LATEST = "latest"
TITLE = "# Task: "


class PlanNotFound(Exception):
    """No saved plan matches. The message lists the ones that exist."""


def tasks_dir() -> Path:
    """Plans belong to the project you're in, not to Tiramisu's own folder."""
    return (repo_root() or Path.cwd()) / "shared_workspace" / "tasks"


def _path_for(task: str) -> Path:
    safe = re.sub(r"[^\w\-]", "_", task[:50]).strip("_")
    return tasks_dir() / f"{safe}.md"


def save_plan(task: str, plan: str) -> Path:
    out = _path_for(task)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Plans can hold private notes, so keep them out of `git add .` by default.
    # Delete this file in a repo where you do want to commit them.
    ignore = out.parent.parent / ".gitignore"
    if not ignore.exists() and not any(out.parent.iterdir()):
        ignore.write_text("*\n", encoding="utf-8")
    out.write_text(f"{TITLE}{task}\n\n{plan}\n", encoding="utf-8")
    return out


def task_of(plan: Path) -> str:
    """The task a plan was written for."""
    first_line = plan.read_text(encoding="utf-8").partition("\n")[0]
    return first_line.removeprefix(TITLE).strip()


def find_plan(name: str) -> Path:
    """A plan by name, by path, or the newest one for "latest"."""
    saved = sorted(tasks_dir().glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
    if name == LATEST and saved:
        return saved[0]
    for plan in saved:
        if name in (plan.stem, plan.name):
            return plan
    if name != LATEST and Path(name).is_file():
        return Path(name)
    if not saved:
        raise PlanNotFound(f"No saved plans in {tasks_dir()}. Make one with `t task`.")
    raise PlanNotFound(f"No plan called '{name}'. Saved plans: {', '.join(p.stem for p in saved)}")


def plan_for(task: str) -> Path | None:
    """The plan saved for exactly this task, if there is one."""
    plan = _path_for(task)
    return plan if plan.is_file() and task_of(plan) == task else None
