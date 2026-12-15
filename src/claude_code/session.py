"""Open Claude Code sessions. Each is a project you're working on with Claude Code, over many turns, in one
thread; several can be open, and at most one has the focus. Whether it's open, whether it has the focus, and conversation mode are three separate things:

- **Open** until you close it ("we're done with Claude Code") or it's idle for long.
- **Focused** while you're talking to it: then every question for Claude goes to it, with the wake
  word or in conversation mode alike. It gets the focus when it opens, or when a question names its
  project or asks how it's going ("where are we at"). It loses it on a question about another project,
  "leave the session", or FOCUS_MINUTES without anything said to it.
- **Conversation mode** only keeps the satellite listening, and never focuses a session.

Unfocused, a session carries on with what it was asked, its answer is announced, and only questions
that are clearly for it reach it."""

import json, os, re, time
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
    name: str | None = None  # what you called it
    title: str | None = None  # what it's about: its first request, or the title of one picked up
    model: str | None = None  # or the runner's
    effort: str | None = None
    # Starting over: `fresh` is asked for and not done yet. Once it's done, `after` is the Claude Code session
    # that came before and `handoff` its note, redacted, or None to be given its transcript's digest
    fresh: bool = False
    after: str | None = None
    handoff: str | None = None
    accepted: float = 0.0  # the costliest next turn you've said to go ahead with, in percent of a limit
    told: int = 0  # how many lots of TOLD_EVERY percent you've been told it has used
    advised: int = 0  # how big it was when you were last told to start over

    def touch(self) -> None:
        self.last = time.monotonic()

    def label(self) -> str:
        """What to call it aloud."""
        if self.name:
            return self.name
        if self.project:
            return self.project.replace("-", " ")
        return " ".join((self.title or "other").split()[:6])

    def start_over(self, after: str, handoff: str | None, waiting: list[int]) -> None:
        """Carry on as a new Claude Code session, with only the turns not yet answered."""
        self.after, self.handoff, self.fresh = after, handoff, False
        self.turns, self.exchanges, self.began = waiting, [], datetime.now()
        self.resume_from, self.fork = None, False
        self.accepted, self.told, self.advised = 0.0, 0, 0

    def quiet_minutes(self) -> float:
        return (time.monotonic() - self.last) / 60

    def focus_lapsed(self) -> bool:
        return self.focused and not self.running and self.quiet_minutes() > FOCUS_MINUTES

    def idle(self) -> bool:
        """Whether it has been idle long enough to close: never while a turn runs."""
        if self.running:
            return False
        return self.quiet_minutes() > (IDLE_FOCUSED_MINUTES if self.focused else IDLE_MINUTES)


# What's kept of an open session, for after a restart; the times are worked out
KEPT = ["project", "resume_from", "fork", "thread", "focused", "turns", "exchanges", "name", "title", "model", "effort",
        "fresh", "after", "handoff", "accepted", "told", "advised"]


def save(sessions: list[Session], path: str) -> None:
    """Keep the open sessions. Their questions and notes are redacted already; names and titles are as said,
    so the file belongs in the plugin's own folder."""
    now = time.monotonic()
    out = [{**{k: getattr(s, k) for k in KEPT}, "began": s.began.isoformat(), "opened": time.time() - (now - s.opened),
            "last": time.time() - (now - s.last)} for s in sessions]
    part = path + ".part"
    with open(part, "w", encoding="utf-8") as f:
        json.dump(out, f)
    os.replace(part, path)


def load(path: str) -> list[Session]:
    """The sessions that were open. Raises OSError, ValueError, KeyError or TypeError if they can't be read."""
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    now = time.monotonic()
    out: list[Session] = []
    for one in raw:
        session = Session(**{k: one[k] for k in KEPT if k in one}, began=datetime.fromisoformat(one["began"]),
                          opened=now - (time.time() - one["opened"]), last=now - (time.time() - one["last"]))
        session.exchanges = [(str(i), str(q)) for i, q in session.exchanges]
        out.append(session)
    return out


def named_in(sessions: list[Session], text: str) -> Session | None:
    """The session whose own name the text says, if any."""
    return next((s for s in sessions if s.name and re.search(rf"\b{re.escape(s.name)}\b", text, re.IGNORECASE)), None)


def find(sessions: list[Session], said: str) -> Session | None:
    """The open session someone means: by its name or project, or else the one sharing the most words with
    what was said. The last spoken to wins a tie."""
    wanted = " ".join(re.split(r"[^a-z0-9]+", said.lower())).strip()
    latest = sorted(sessions, key=lambda s: s.last, reverse=True)
    for known in ([(s, s.name) for s in latest], [(s, s.project) for s in latest]):
        for s, name in known:
            if wanted and " ".join(re.split(r"[^a-z0-9]+", (name or "").lower())).strip() == wanted:
                return s
    words = keywords(said)
    best = max(latest, key=lambda s: len(words & keywords(f"{s.name} {s.project} {s.title}")), default=None)
    return best if best is not None and words & keywords(f"{best.name} {best.project} {best.title}") else None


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
