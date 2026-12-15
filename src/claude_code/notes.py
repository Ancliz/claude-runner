"""What a session leaves in the notes when it closes, and what the next one starts from.

When a session closes it's asked, in one more turn, to sum itself up to SCHEMA. That becomes a session
note (<project>/sessions/YYYY-MM-DD-HHMM-slug.md), proposed decisions, and a revised state.md, all
redacted and left uncommitted for review. The next session in the project starts from a brief, not an
old transcript: state.md, the latest note's open threads and next step, and the decisions that match
the first question."""

import re, shlex
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import yaml

from dispatcher.notes.brief import recalled_section
from dispatcher.notes.index import Hit
from dispatcher.notes.links import href
from dispatcher.notes.memory import Item
from dispatcher.notes.repo import SESSIONS

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "A short title for the session, under eight words"},
        "goal": {"type": "string", "description": "What the session set out to do, in a sentence"},
        "findings": {"type": "array", "items": {"type": "string"},
                     "description": "What was found or done, one point each, most important first"},
        "decisions": {"type": "array", "items": {
            "type": "object",
            "properties": {"title": {"type": "string"},
                           "body": {"type": "string", "description": "What was decided and why, to stand alone"}},
            "required": ["title", "body"], "additionalProperties": False},
            "description": "Decisions the household settled in the session and is likely to act on; empty if none"},
        "open_threads": {"type": "array", "items": {"type": "string"},
                         "description": "Questions left open and work not finished, one each"},
        "next_step": {"type": "string", "description": "The one thing to do next"},
        "state": {"type": "string",
                  "description": "The project's whole state.md, revised: where the project stands now, in Markdown"}
    },
    "required": ["title", "goal", "findings", "decisions", "open_threads", "next_step", "state"],
    "additionalProperties": False
}


# Asked for too when another session carries straight on
HANDOFF: dict[str, Any] = {
    "type": "string",
    "description": "What the next session needs to carry straight on, in Markdown: the files and lines that matter, the "
                   "commands that worked, what was tried and didn't, and what the user asked for or ruled out"}
HANDOFF_SCHEMA: dict[str, Any] = {**SCHEMA, "properties": {**SCHEMA["properties"], "handoff": HANDOFF},
                                  "required": [*SCHEMA["required"], "handoff"]}


def summary_prompt(state: str, budget: int, project: bool = True) -> str:
    """The closing turn's request. `state` is the project's state.md as it stands; without a project
    there's none to revise."""
    if not project:
        return ("The household has finished this session. Sum it up for their notes, which a later session "
                "will start from instead of this conversation, so write each part to stand alone. It isn't in "
                "one of their projects, so leave state empty.")
    current = state.strip() or "(There's no state.md yet.)"
    return f"""\
The household has finished this session. Sum it up for their notes, which the next session will \
start from instead of this conversation, so write each part to stand alone.

Also revise the project's state.md: where the project stands now, kept short (under {budget} \
characters), in Markdown. Keep what's still true, change what this session changed, and drop what's \
done or no longer matters. Here it is as it stands:

{current}"""


def sections(text: str) -> dict[str, str]:
    """A note's "## " sections by heading, lower case."""
    found: dict[str, str] = {}
    for part in re.split(r"^## ", text, flags=re.MULTILINE)[1:]:
        heading, _, body = part.partition("\n")
        found[heading.strip().lower()] = body.strip()
    return found


def note(project: str | None, summary: dict[str, Any], opened: datetime, closed: datetime, thread: int | None,
         session: str | None, decisions: list[tuple[str, str]], unfiled: list[tuple[str, str]] | None = None,
         exchanges: Sequence[tuple[str, str]] = (), commits: Sequence[tuple[str, str, str]] = ()) -> str:
    """The session note's Markdown. `decisions` are the proposed decisions' file names and titles;
    `unfiled`, the titles and bodies of decisions made in no project, which go in the note only;
    `exchanges`, its turns in the day's conversation logs, (id, question), each linked, or else the
    days' logs are; `commits`, what was committed in the project while it was open, (repo, short hash,
    subject), listed in the frontmatter as repo@hash for the index to link. All the text must already
    be redacted."""
    front: dict[str, Any] = {**({"project": project} if project else {}), "date": opened.date(),
                             "opened": f"{opened:%H:%M}", "closed": f"{closed:%H:%M}"}
    if thread is not None:
        front["conversation"] = thread
    if session:
        front["session"] = session
    if commits:
        front["commits"] = [f"{repo}@{short}" for repo, short, _ in commits]
    parts = [f"---\n{yaml.safe_dump(front, sort_keys=False, allow_unicode=True)}---",
             f"# {summary['title'].strip()}",
             f"**Goal:** {summary['goal'].strip()}"]
    parts.append("## Findings\n\n" + bullets(summary["findings"], "Nothing found."))
    if decisions:
        parts.append("## Decisions\n\n" + "\n".join(
            f"- Proposed [decision {name[:4]}](../decisions/{name}): {title}" for name, title in decisions))
    elif unfiled:
        parts.append("## Decisions\n\n" + "\n".join(
            f"- **{title.strip()}:** {' '.join(body.split())}" for title, body in unfiled))
    if str(summary.get("handoff") or "").strip():
        parts.append(f"## Handoff\n\n{summary['handoff'].strip()}")
    parts.append("## Open threads\n\n" + bullets(summary["open_threads"], "None."))
    parts.append(f"## Next step\n\n{summary['next_step'].strip() or 'None.'}")
    if commits:
        parts.append("## Commits\n\n" + "\n".join(f"- `{short}` {' '.join(subject.split())} ({repo})"
                                                    for repo, short, subject in commits))
    if exchanges:
        here = f"{project}/{SESSIONS}/note" if project else f"{SESSIONS}/note"  # only its folder matters
        parts.append("## Conversation\n\n" + "\n".join(
            f"- [{re.sub(r'[][]', '', ' '.join(question.split()))[:120]}]({href(here, id)})" for id, question in exchanges))
    else:
        days = sorted({opened.date(), closed.date()})
        parts.append("## Conversation\n\n" + "\n".join(
            f"- [{day:%A} {day.day} {day:%B}](../conversations/{day:%Y-%m-%d}.md)" for day in days))
    if session:
        where = "the project's folder" if project else "the folder it ran in"
        parts.append(f"## Carry on\n\nAt the keyboard, in {where}: `claude --resume {session}`. It's also in "
                     "the editor's session history. By voice: \"continue the Claude Code session about\" "
                     "and a word or two of its title.")
    return "\n\n".join(parts)


def bullets(items: list[str], empty: str) -> str:
    lines = [f"- {' '.join(item.split())}" for item in items if item.strip()]
    return "\n".join(lines) if lines else empty


def valid(summary: Any) -> dict[str, Any] | None:
    """The summary, if it has what the note needs, with the types it should have."""
    if not isinstance(summary, dict):
        return None
    s: dict[str, Any] = dict(summary)  # pyright: ignore[reportUnknownArgumentType]
    texts = ("title", "goal", "next_step", "state")
    if not all(isinstance(s.get(k), str) for k in texts) or not s["title"].strip():
        return None
    lists = ("findings", "open_threads")
    if not all(isinstance(s.get(k), list) and all(isinstance(i, str) for i in s[k]) for k in lists):
        return None
    decisions = s.get("decisions")
    if not isinstance(decisions, list) or not all(
            isinstance(d, dict) and isinstance(d.get("title"), str) and isinstance(d.get("body"), str)  # pyright: ignore[reportUnknownMemberType]
            for d in decisions):  # pyright: ignore[reportUnknownVariableType]
        return None
    return s


def background(project: str, state: str, latest: tuple[str, str] | None, hits: list[Hit],
               recalled: Sequence[Item] = (), handoff: str | None = None) -> str | None:
    """What a new session's first turn is given before the request: where the project stands, where
    the last session left off, the decisions that match the request, and earlier notes it clearly
    refers to. With `handoff`, the note of the session it takes over from, it has that instead of the last
    session's. All of it as stored, redacted. None if the notes have nothing."""
    parts: list[str] = []
    if state.strip():
        parts.append(f"Where the project {project} stands, from the household's notes:\n\n{state.strip()}")
    if handoff is not None:
        parts.append(f"You're taking over from an earlier Claude Code session. Its handoff note:\n\n{handoff.strip()}")
    elif latest is not None:
        name, text = latest
        found = sections(text)
        left = [f"### {heading.capitalize()}\n\n{found[heading]}" for heading in ("open threads", "next step")
                if found.get(heading)]
        if left:
            parts.append(f"Where the last session ({name[:10]}) left off:\n\n" + "\n\n".join(left))
    if hits:
        parts.append("Decisions made before that may bear on this:\n\n" + "\n\n---\n\n".join(
            f"Decision {hit.name[:4]}, made {hit.decided}:\n\n{hit.body.strip()[:2000]}" for hit in hits))
    if recalled:
        parts.append(recalled_section(recalled))
    return "\n\n===\n\n".join(parts) if parts else None


def review(changes: dict[str, Any]) -> str:
    """What a session has changed, and how to look at it, keep it and tidy up, for the end of its answer."""
    repo, path, branch = (shlex.quote(str(changes.get(k))) for k in ("repo", "path", "branch"))
    subjects: list[Any] = changes.get("commits") or []
    commits = [f"- {subject}" for subject in subjects]
    files = changes.get("files")
    loose = " Some of it isn't committed." if changes.get("uncommitted") else ""
    return "\n".join([
        f"\n\n**Changes to review:** {files} file{'' if files == 1 else 's'} on the branch `{changes.get('branch')}`.{loose}",
        *(["", *commits] if commits else []), "",
        "```sh",
        f"git -C {path} diff {changes.get('base')}  # look at it",
        f"git -C {repo} merge {branch}  # keep it",
        f"git -C {repo} worktree remove {path} && git -C {repo} branch -d {branch}  # then tidy up",
        "```"])