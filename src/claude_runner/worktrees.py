"""Worktrees: where a session makes changes. Each session that changes something gets its own git worktree,
on its own branch, claude/job-<n>, made from what's committed in the project's main folder, so nothing it
does is in your checkout or on your branches until you merge it.

Which session has which worktree is kept in sessions.json beside them, so a later turn goes back to it. A
worktree stays until you remove it (git worktree remove), and a session whose worktree has gone is back to
only reading."""

import json, logging, os, re
from dataclasses import asdict, dataclass
from typing import Any

from claude_runner.commits import git

log = logging.getLogger("claude_runner")

PREFIX = "claude/"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")


class WorktreeError(Exception):
    """A worktree couldn't be made; the message is safe to log and to tell Claude."""


@dataclass(frozen=True)
class Worktree:
    project: str
    repo: str  # the top of your checkout
    path: str  # the top of the worktree
    cwd: str  # where the session works: in the worktree, what the project's folder is in the repo
    branch: str
    base: str  # the commit it was made from


class Worktrees:
    def __init__(self, folder: str):
        self.folder = folder
        self.path = os.path.join(folder, "sessions.json")
        self.by_session: dict[str, Worktree] = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.by_session = {str(k): Worktree(**v) for k, v in json.load(f).items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as err:
            log.warning("couldn't read which sessions have worktrees: %s", type(err).__name__,
                        extra={"event": "worktrees_unreadable", "reason": type(err).__name__})

    def get(self, session: str | None) -> Worktree | None:
        """The session's worktree, if it has one that's still there."""
        found = self.by_session.get(session or "")
        return found if found is not None and os.path.isdir(found.cwd) else None

    def project_of(self, cwd: str | None) -> str | None:
        """The project of the worktree a folder is in, if it's in one."""
        path = os.path.normpath(cwd or os.sep)
        return next((w.project for w in self.by_session.values() if path == w.path or path.startswith(w.path + os.sep)), None)

    def keep(self, session: str, worktree: Worktree) -> None:
        """Remember that the session works in `worktree`."""
        if self.by_session.get(session) == worktree:
            return
        self.by_session[session] = worktree
        os.makedirs(self.folder, exist_ok=True)
        part = self.path + ".part"
        with open(part, "w", encoding="utf-8") as f:
            json.dump({k: asdict(v) for k, v in self.by_session.items()}, f, indent=1)
        os.replace(part, self.path)

    async def make(self, project: str, folder: str, name: str) -> Worktree:
        """A new worktree of the repo `folder` is in, on the branch claude/<name>, or claude/<name>-2 and so
        on if that's taken. Raises WorktreeError."""
        if not NAME.fullmatch(name):
            raise WorktreeError("the branch's name isn't one the runner makes")
        top = ((await git(folder, "rev-parse", "--show-toplevel")) or "").strip()
        if not top:
            raise WorktreeError("the project's folder isn't in a git repo, so nothing can be changed there")
        base = ((await git(top, "rev-parse", "--verify", "HEAD")) or "").strip()
        if not base:
            raise WorktreeError("the project's repo has no commits yet")
        parent = os.path.join(self.folder, os.path.basename(top))
        for n in range(1, 100):
            tried = name if n == 1 else f"{name}-{n}"
            path = os.path.join(parent, tried)
            if os.path.exists(path) or await git(top, "rev-parse", "--verify", "--quiet", f"refs/heads/{PREFIX}{tried}"):
                continue
            os.makedirs(parent, exist_ok=True)
            if await git(top, "worktree", "add", "-b", PREFIX + tried, path, base) is None:
                raise WorktreeError("git couldn't make the worktree")
            cwd = os.path.normpath(os.path.join(path, os.path.relpath(os.path.realpath(folder), os.path.realpath(top))))
            log.info("made a worktree in %s", project, extra={"event": "worktree_made", "project": project})
            return Worktree(project, top, path, cwd if os.path.isdir(cwd) else path, PREFIX + tried, base)
        raise WorktreeError("there are too many branches of that name")

    async def dirty(self, worktree: Worktree) -> bool:
        """Whether your own checkout has changes that aren't committed, so aren't in the worktree."""
        return bool((await git(worktree.repo, "status", "--porcelain") or "").strip())

    async def changes(self, worktree: Worktree) -> dict[str, Any] | None:
        """What the worktree has that its base doesn't, for saying where to review it: the repo, path,
        branch and base, its commits' subjects, how many files differ, and whether any of it isn't
        committed. None if nothing has changed."""
        subjects = (await git(worktree.path, "log", "--format=%s", f"{worktree.base}..HEAD") or "").splitlines()
        loose = (await git(worktree.path, "status", "--porcelain") or "").splitlines()
        if not subjects and not loose:
            return None
        committed = (await git(worktree.path, "diff", "--name-only", f"{worktree.base}...HEAD") or "").splitlines()
        files = {*committed, *(line[3:] for line in loose)}
        return {"repo": worktree.repo, "path": worktree.path, "branch": worktree.branch, "base": worktree.base[:12],
                "commits": subjects, "files": len(files), "uncommitted": bool(loose)}