"""An open Claude Code session: a project you're working on with Claude Code, over many turns, in one
thread. Whether it's open, whether it has the focus, and conversation mode are three separate things:

- **Open** until you close it ("we're done with Claude Code") or it's idle for long.
- **Focused** while you're talking to it: then every question for Claude goes to it, with the wake
  word or in conversation mode alike. It gets the focus when it opens, or when a question names its
  project or asks how it's going ("where are we at"). It loses it on a question about another project,
  "leave the session", or FOCUS_MINUTES without anything said to it.
- **Conversation mode** only keeps the satellite listening, and never focuses a session.

Unfocused, a session carries on with what it was asked, its answer is announced, and only questions
that are clearly for it reach it."""

import re, time
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any

from dispatcher.notes.inference import Inference

# Without anything said to it for this long, a session loses the focus
FOCUS_MINUTES = 10
# Without a turn for this long, a session closes: focused, then not
IDLE_FOCUSED_MINUTES = 20
IDLE_MINUTES = 60

# Asking how it's going: a question for the open session, whatever project it names
STATUS = re.compile(r"\b(where (are|were) we( at| up to)?|how('s| is| are)( it| that| things| we)( going| getting on)"
                    r"|what's the (status|progress)|status update|any progress|how far (along )?(are|is))\b", re.IGNORECASE)
# Naming Claude Code itself
NAMED = re.compile(r"\bclau?de?\s+code\b", re.IGNORECASE)


@dataclass
class Session:
    """`project` is None for a session picked up from elsewhere whose folder isn't a project's.
    `resume_from` is the Claude Code session it was picked up from, if it was, and `fork` whether its
    first turn branches it, since it may be open elsewhere."""
    project: str | None
    resume_from: str | None = None
    fork: bool = False
    thread: int | None = None  # the thread its turns go in, once the first is queued
    focused: bool = True
    opened: float = field(default_factory=time.monotonic)
    last: float = field(default_factory=time.monotonic)  # when something was last said to it, or it answered
    running: set[int] = field(default_factory=set[int])  # its jobs not yet finished
    turns: list[int] = field(default_factory=list[int])  # its jobs, in order
    # Its turns' exchanges in the day's conversation logs, (id, question), for its note to link to
    exchanges: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    began: datetime = field(default_factory=datetime.now)  # when it opened, for its note

    def touch(self) -> None:
        self.last = time.monotonic()

    def quiet_minutes(self) -> float:
        return (time.monotonic() - self.last) / 60

    def focus_lapsed(self) -> bool:
        return self.focused and not self.running and self.quiet_minutes() > FOCUS_MINUTES

    def idle(self) -> bool:
        """Whether it has been idle long enough to close: never while a turn runs."""
        if self.running:
            return False
        return self.quiet_minutes() > (IDLE_FOCUSED_MINUTES if self.focused else IDLE_MINUTES)


def for_session(session: Session, text: str, found: Inference) -> bool | None:
    """Whether a question is for the open session: True if it is, False if it's clearly about
    another project (so the session loses the focus), None if neither, when it goes to the session
    only while it has the focus. `found` is the project the notes work out for the question."""
    if STATUS.search(text) or NAMED.search(text):
        return True
    # Only a project named outright moves the focus: one worked out from shared words in the notes is
    # too loose a guess to take it away mid-conversation
    if found.why == "named":
        return found.project == session.project
    return None


def pick(sessions: list[dict[str, Any]], about: str | None) -> dict[str, Any] | None:
    """The session to pick up from the runner's list, newest first: the newest, or the one whose title,
    first request, folder and branch share the most words with `about`. None if none shares any."""
    if not sessions:
        return None
    wanted = keywords(about or "")
    if not wanted:
        return sessions[0]
    best, score = None, 0
    for found in sessions:
        text = " ".join(str(found.get(k) or "") for k in ("title", "first_prompt", "folder", "branch"))
        shared = len(wanted & keywords(text))
        if shared > score:
            best, score = found, shared
    return best


def keywords(text: str) -> set[str]:
    """Words of three letters or more, lower case, split on anything that isn't a letter or digit."""
    return {w for w in re.split(r"[^a-z0-9]+", text.lower()) if len(w) >= 3 and w not in COMMON}


# Words too common in a spoken request to say which session it means
COMMON = {"the", "and", "about", "with", "session", "claude", "code", "that", "this", "one", "where", "was", "were",
          "for", "from", "what", "why", "how", "continue", "pick", "carry"}
