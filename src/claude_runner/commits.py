"""Commits: what has been committed in the projects' git repos, for the household's memory, so "why does
the router do this?" can find the commit and the decision behind it.

Every commit on every branch is read (merges left out), from each repo a project's folders are in, and
each repo found under the config's `repos` folders, apart from those under `repos_exclude`. A repo goes
with the project whose folders it's in, the main folder first, and a shared repo with the first to list
it; any other repo's commits are in no project. A repo is named by its folder's name only, so no path
on this machine leaves it. A commit may name the
decision it carries out in a trailer, as many as it likes:

    Decision: homelab/decisions/0003-move-backups

The text is as committed, with real names: the dispatcher's plugin redacts it before it's kept."""

import asyncio, logging, os
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from claude_runner.config import Config

log = logging.getLogger("claude_runner")

# git log's fields and records are split by ASCII's unit and record separators, which commit text
# doesn't hold; a commit's decisions are split by the group separator
FIELD, RECORD, GROUP = "\x1f", "\x1e", "\x1d"
FORMAT = "%H%x1f%cI%x1f%s%x1f%b%x1f%(trailers:key=Decision,valueonly,separator=%x1d)%x1e"
# A commit's body is cut at this many characters
BODY_CHARS = 4000
# One repo's log has this long
GIT_SECONDS = 60
# How far below a `repos` folder repos are looked for, and folders never looked in
DEPTH = 5
SKIPPED = {"node_modules", ".venv", "venv", "__pycache__", "site-packages"}


@dataclass(frozen=True)
class Commit:
    project: str | None
    repo: str
    hash: str
    date: str  # when it was committed, ISO with its offset
    subject: str
    body: str
    decisions: list[str]


async def git(folder: str, *args: str) -> str | None:
    """git's output in `folder`, or None if it failed (not a repo, say) or took too long."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    try:
        proc = await asyncio.create_subprocess_exec("git", "-C", folder, *args, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL, env=env)
    except OSError as err:
        log.warning("cannot run git: %s", err, extra={"event": "git_failed", "reason": str(err)})
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), GIT_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        log.warning("git took longer than %d s in a project folder", GIT_SECONDS, extra={"event": "git_failed", "reason": "timeout"})
        return None
    return out.decode("utf-8", "replace") if proc.returncode == 0 else None


def under(path: str, folders: list[str]) -> bool:
    return any(path == f or path.startswith(f.rstrip(os.sep) + os.sep) for f in folders)


def discover(roots: list[str], exclude: list[str]) -> list[str]:
    """The git repos under `roots`, by their top folder, not looking inside one once found, nor in
    hidden folders, SKIPPED ones, `exclude` or deeper than DEPTH."""
    found: list[str] = []
    for root in roots:
        base = root.rstrip(os.sep).count(os.sep)
        for folder, dirs, files in os.walk(root):
            if under(folder, exclude):
                dirs[:] = []
                continue
            if ".git" in dirs or ".git" in files:
                found.append(os.path.normpath(folder))
                dirs[:] = []
                continue
            if folder.count(os.sep) - base >= DEPTH:
                dirs[:] = []
                continue
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIPPED)
    return found


async def repos(config: Config) -> dict[str, tuple[str | None, str]]:
    """Each repo whose commits go in the memory, by its top folder: (project or None, name)."""
    owners: dict[str, str] = {}
    # Main folders first, so a shared repo goes with the project it's the main folder of
    order = [(project, folders[0]) for project, folders in config.projects.items()]
    order += [(project, f) for project, folders in config.projects.items() for f in folders[1:]]
    tops: list[str] = []
    for project, folder in order:
        top = await git(folder, "rev-parse", "--show-toplevel")
        if top and os.path.normpath(top.strip()) not in owners:
            owners[os.path.normpath(top.strip())] = project
            tops.append(os.path.normpath(top.strip()))
    tops += [top for top in discover(config.repos, config.repos_exclude) if top not in owners and top not in tops]
    found: dict[str, tuple[str | None, str]] = {}
    names: set[str] = set()
    for top in tops:
        base = os.path.basename(top) or "repo"
        name = next(n for n in (base, *(f"{base}-{i}" for i in range(2, 100))) if n not in names)
        names.add(name)
        found[top] = (owners.get(top), name)
    return found


def parse(text: str, project: str | None, repo: str) -> list[Commit]:
    commits: list[Commit] = []
    for record in text.split(RECORD):
        parts = record.strip("\n").split(FIELD)
        if len(parts) != 5 or not parts[0]:
            continue
        hash, date, subject, body, decisions = parts
        commits.append(Commit(project, repo, hash, date, subject.strip(), body.strip()[:BODY_CHARS],
                              [d.strip() for d in decisions.split(GROUP) if d.strip()]))
    return commits


async def commits(config: Config, since: datetime | None = None) -> list[dict[str, Any]]:
    """Every commit in the projects' repos (committed since `since`, if given), newest first in each
    repo, as dicts for JSON."""
    found: list[Commit] = []
    for top, (project, name) in (await repos(config)).items():
        args = ["log", "--all", "--no-merges", f"--format={FORMAT}"]
        if since is not None:
            args.append(f"--since={since.isoformat()}")
        out = await git(top, *args)
        if out is not None:
            found += parse(out, project, name)
    log.info("read %d commit(s)", len(found), extra={"event": "commits_read", "commits": len(found)})
    return [asdict(c) for c in found]