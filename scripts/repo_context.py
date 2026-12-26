"""
Pick out the code that matters for a task, so a plan can name real files.

Two steps: a cheap model chooses from the list of file names, then we read
those files. It can only choose names git gave us, so a bad reply can't
reach anything outside the repo.
"""
import re
from pathlib import Path

from gitutil import repo_root, run_git
from llm import FAST_MODEL, invoke

MAX_LISTED_FILES = 1_000
MAX_PICKED_FILES = 8
MAX_FILE_CHARS   = 20_000
MAX_TOTAL_CHARS  = 60_000

# Names that often hold secrets. A committed .env is still a secret.
PRIVATE = re.compile(
    r"(^|/)(\.env(\..*)?|\.netrc|\.npmrc|\.pypirc|id_[a-z0-9]+|[^/]*(secret|credential)[^/]*"
    r"|[^/]*\.(pem|key|p12|pfx|jks|keystore))$", re.IGNORECASE)

PICK_PROMPT = """\
Someone is about to plan this task: {task}

These are the files in their repository:

{files}

Which files would you need to read to plan it well? Answer with up to {limit}
paths copied exactly from the list, one per line, most useful first. No other
text. If none matter, answer NONE.
"""


def list_files(root: Path) -> list[str]:
    """Files git knows or would add, so ignored ones never show up."""
    result = run_git("-C", str(root), "ls-files", "-z", "--cached", "--others",
                     "--exclude-standard")
    names = sorted({n for n in result.stdout.split("\0") if n and not PRIVATE.search(n)})
    return names[:MAX_LISTED_FILES]


def pick_files(task: str, files: list[str]) -> list[str]:
    reply = invoke(
        PICK_PROMPT.format(task=task, files="\n".join(files), limit=MAX_PICKED_FILES),
        model=FAST_MODEL,
    )
    known = set(files)
    wanted = (line.strip().removeprefix("- ").strip("`") for line in reply.splitlines())
    return [name for name in dict.fromkeys(wanted) if name in known][:MAX_PICKED_FILES]


def read_text(root: Path, name: str) -> str | None:
    """A file's text, or None if it is missing, binary, or a link out of the repo."""
    path = root / name
    try:
        if not path.resolve().is_relative_to(root.resolve()):
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if "\0" in text:
        return None
    if len(text) > MAX_FILE_CHARS:
        return text[:MAX_FILE_CHARS] + f"\n... [cut -- {len(text)} chars total]"
    return text


def relevant_code(task: str) -> dict[str, str]:
    """{file name: text} for the files that matter. Empty outside a git repo."""
    root = repo_root()
    files = list_files(root) if root else []
    if not files:
        return {}

    chosen, total = {}, 0
    for name in pick_files(task, files):
        text = read_text(root, name)
        if text is None or total + len(text) > MAX_TOTAL_CHARS:
            continue
        chosen[name] = text
        total += len(text)
    return chosen
