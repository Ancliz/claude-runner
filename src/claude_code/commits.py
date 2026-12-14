"""The commits in the household's code, for its memory: read from the runner (claude_runner.commits),
redacted fully, as notes are, and kept in the plugin's data folder, then given to the dispatcher's
index as notes of their own (Index.add_source). A commit links to each decision named in its
`Decision:` trailers: a decision's id, or its number alone for one in the commit's project.

Nothing is kept unredacted: if the gateway can't run, a sync keeps nothing new."""

import json, logging, os, re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, cast

from dispatcher.notes.memory import Item, commit_id
from dispatcher.privacy.gateway import PrivacyGateway

# A sync asks for what was committed since the last one, less this much, for commits made with an
# older date (rebased, amended)
OVERLAP = timedelta(days=1)


def local(date: str) -> datetime:
    """A commit's date, with its offset, as the notes keep times: local, without an offset."""
    return datetime.fromisoformat(date).astimezone().replace(tzinfo=None)


def strings(value: Any) -> list[str]:
    """The strings in a list from JSON; none if it isn't one."""
    return [v for v in cast(list[Any], value) if isinstance(v, str)] if isinstance(value, list) else []


def decision_ids(decisions: list[str], project: str | None) -> tuple[str, ...]:
    out: list[str] = []
    for d in decisions:
        d = d.strip().removesuffix(".md")
        if re.fullmatch(r"\d{1,4}", d) and project:
            out.append(f"{project}/decisions/{d.zfill(4)}")
        elif re.fullmatch(r"[a-z0-9][a-z0-9_-]*/decisions/\d{4}(?:-[a-z0-9-]+)?", d):
            out.append(d)
    return tuple(out)


class CommitStore:
    """Kept at `path`, as JSON: when it last synced, a version that changes with what's kept, and the
    commits, redacted, by repo/hash. `projects()` gives the notes projects, so a commit in a project the
    notes don't have is in none."""

    def __init__(self, path: str, projects: Callable[[], list[str]], log: logging.Logger):
        self.path = path
        self.projects = projects
        self.log = log
        self.synced: str | None = None
        self.version = 0
        self.commits: dict[str, dict[str, Any]] = {}
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                kept = json.load(f)
            self.synced, self.version = kept.get("synced"), int(kept.get("version", 0))
            self.commits = {k: v for k, v in cast(dict[str, Any], kept.get("commits", {})).items() if isinstance(v, dict)}
        except FileNotFoundError:
            return
        except (OSError, ValueError, AttributeError, TypeError) as err:
            self.log.warning("starting the commits again: %s can't be read (%s)", self.path, err,
                             extra={"event": "commits_unreadable", "reason": str(err)})

    def save(self) -> None:
        temp = self.path + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            json.dump({"synced": self.synced, "version": self.version, "commits": self.commits}, f)
        os.replace(temp, self.path)

    def since(self) -> datetime | None:
        """What to ask the runner for: commits since the last sync, less OVERLAP; None for all."""
        return datetime.fromisoformat(self.synced) - OVERLAP if self.synced else None

    def merge(self, found: list[dict[str, Any]], gw: PrivacyGateway, now: datetime) -> int:
        """Keep the runner's commits, redacted in one pass, and return how many are new or changed.
        Raises PrivacyGatewayError, keeping nothing; OSError if it can't be saved."""
        good = [c for c in found if isinstance(c.get("repo"), str) and isinstance(c.get("hash"), str)
                and isinstance(c.get("date"), str) and isinstance(c.get("subject"), str)]
        given = [strings(c.get("decisions")) for c in good]
        parts: list[str] = []
        for c, decisions in zip(good, given):
            body = c.get("body")
            parts += [c["subject"], body if isinstance(body, str) else "", *decisions]
        out = gw.redact_parts(*parts)[0] if parts else []
        changed = 0
        at = 0
        for c, decisions in zip(good, given):
            n = len(decisions)
            subject, body, decisions = out[at], out[at + 1], out[at + 2:at + 2 + n]
            at += 2 + n
            kept = {"project": c.get("project") if isinstance(c.get("project"), str) else None, "repo": c["repo"],
                    "hash": c["hash"], "date": c["date"], "subject": subject, "body": body, "decisions": decisions}
            key = f"{c['repo']}/{c['hash']}"
            if self.commits.get(key) != kept:
                self.commits[key] = kept
                changed += 1
        self.synced = now.isoformat()
        if changed:
            self.version += 1
        self.save()
        return changed

    def signature(self) -> str:
        return f"{self.version}:{len(self.commits)}"

    def items(self) -> list[Item]:
        """The commits, as notes for the index."""
        projects = set(self.projects())
        found: list[Item] = []
        for c in self.commits.values():
            try:
                when = local(c["date"]).isoformat(timespec="minutes")
            except (ValueError, TypeError, KeyError):
                continue
            project = c.get("project") if c.get("project") in projects else None
            short = c["hash"][:12]
            body = (c.get("body") or "").strip()
            said = f"Committed in {c['repo']} as {short}."
            found.append(Item("commit", commit_id(c["repo"], c["hash"]), project, when, c["subject"] or short,
                              f"{body}\n\n{said}" if body else said, c["repo"],
                              decision_ids(strings(c.get("decisions")), project)))
        return found

    def made(self, project: str, after: datetime) -> list[tuple[str, str, str]]:
        """The commits in `project` committed at `after` or later, oldest first: (repo, short hash,
        subject). Git keeps whole seconds, so a commit in the same second as `after` counts."""
        after = after.replace(microsecond=0)
        found = [(local(c["date"]), c["repo"], c["hash"][:12], c["subject"]) for c in self.commits.values()
                 if c.get("project") == project]
        return [(repo, short, subject) for when, repo, short, subject in sorted(found) if when >= after]