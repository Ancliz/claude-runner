"""The dispatcher's claude_code plugin: hands requests to Claude Code, through claude-runner on the
machine you work on, and says its answers wherever you are.

Turned on with DISPATCH_PLUGINS=claude_code, with CLAUDE_RUNNER_URL (where the dispatcher reaches the
runner) and CLAUDE_RUNNER_TOKEN (the runner's token) set. It adds:

    the claude_code kind   one turn: the request, secrets-only redacted, goes to the runner in its
                           project's folders, and the answer is announced. A follow-up in the same
                           thread resumes the session
    the claude_code action {"request": ..., "project": optional}: from the local model's
                           hand_to_claude_code script and the "ask Claude Code" sentences. A request
                           soon after Claude Code's last answer, in the same project, follows it up
    claude_code_session    {"project": ..., "new": optional, "name": optional}: opens a session on a project,
                           or goes back to the one open there unless it's to be new, focused, and turns
                           conversation mode on ("let's work on the render box with Claude Code")
    claude_code_continue   {"about": optional}: picks up a saved session, wherever it was started
    claude_code_switch     {"about": ...}: gives another open session the focus
    claude_code_list       says which are open
    claude_code_settings   {"model": optional, "effort": optional}: changes the session's, or says them
    claude_code_usage      says what the session has used of the subscription, and will
    claude_code_fresh      starts the session over from a handoff note, and goes ahead with a request that
                           was waiting for a yes
    claude_code_anyway     goes ahead with that request in the session as it is
    claude_code_status     says whether Claude Code can be reached, and whether it's working
    claude_code_stop       stops what it's working on
    claude_code_manage     {"do": ..., ...}: the local model's way to most of these (see manage)
    claude_code_leave      takes the focus off the session, which carries on ("leave the session")
    claude_code_done       closes the session ("we're done with Claude Code")
    a claim                on every question for Claude, while a session is open: the session takes
                           the ones that are for it (see session.py)

Before a turn likely to use more than 5% of the subscription's 5-hour or weekly limit, it asks aloud whether
to start over from a handoff instead (see costs.py). A session that's still cached writes that note itself;
one that isn't would have to be reread to, so a new session writes it from the old one's transcript.

Claude Code works with the real names, which is the point of it, so only secrets and personal details
are taken out of what's sent. What goes in the notes (the day's conversation log and proposed
decisions) is fully redacted, as all notes are."""

import asyncio, contextlib, json, os, random, re, time
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime
from typing import Any

# First, so a dispatcher that's too old is said to be, rather than failing one of the imports below
from claude_code import needs

needs.check_dispatcher()

from dispatcher.claude.answer import split_memory, split_say
from dispatcher.claude.prompt import dated
from dispatcher.jobs import Conflict, Job, JobError, NotFound
from dispatcher.jobs.kinds import Kind, Outcome
from dispatcher.notes import NotesError
from dispatcher.notes.conversations import write_exchange
from dispatcher.notes.index import RECALLED, recall_cutoff
from dispatcher.notes.links import cite, relate
from dispatcher.notes.repo import SESSIONS
from dispatcher.plugins import PluginError
from dispatcher.plugins.context import Context, Plugin
from dispatcher.privacy import PrivacyGatewayError, same
from dispatcher.privacy.gateway import PrivacyGateway
from dispatcher.voice.commands import Reply, carries_on
from dispatcher.voice.replies import LOCAL_NOTE, LOCAL_ONLY, spoken_list

from claude_code import costs
from claude_code import notes as session_notes
from claude_code import session as open_sessions
from claude_code.commits import CommitStore
from claude_code.runner_client import RunnerClient, RunnerUnavailable
from claude_code.session import STATUS, Session, for_session, pick

KIND = "claude_code"

# A request this soon after Claude Code's last answer, in the same project, follows it up
FOLLOW_SECONDS = 30 * 60

# How often open sessions are checked for quiet
WATCH_SECONDS = 60
# How often the commits are synced from the runner, for the memory
SYNC_MINUTES = 30

# The longest a turn may take here, whatever the runner's own cap
TURN_MINUTES = float(os.environ.get("CLAUDE_CODE_MINUTES", "30"))

# On, every edit and command of a session that changes things needs a spoken yes; off, only root's and sudo's
# on other machines do
APPROVALS = "input_boolean.claude_code_approvals"
# Said once a question has its answer
WENT_AHEAD = "Okay, it's going ahead."
SAID_NO = "Okay, it won't."
NOT_HEARD = "I didn't hear a yes, so it won't."
TOO_LATE = "Claude Code has already moved on, so it wasn't done."

STARTED = "Okay, Claude Code is looking into it. I'll tell you when it's done."
CONTINUED = "Okay, I've passed that on to Claude Code. I'll tell you when it answers."
# Sent to the local model with the reply, never spoken
STARTED_NOTE = ("Claude Code has the request and will say its answer aloud by itself when it's done, which can "
                "take several minutes. Say only the speech above, then stop: no other tools.")
# Said when a question goes to an open session; its answer follows when it's ready
IN_SESSION = ["Looking.", "On it.", "Checking.", "Let me look."]
STILL_WORKING = "Claude Code is still working on it."
# Between what a first turn is given and its request. The runner looks for it too (claude_runner.usage.REQUEST)
BEFORE_REQUEST = "\n\n===\n\nThe request:\n\n"
NO_SESSION = "There's no Claude Code session open."
# The most sessions open at once: they share the subscription's limits
MAX_OPEN = 3
ALL_WORKING = "Three Claude Code sessions are already working. Stop or close one first."
# Claude Code's own names for the latest of each, and how hard it can think, as said and as it's called
MODELS = ["fable", "opus", "sonnet", "haiku"]
EFFORTS = {"low": "low", "medium": "medium", "high": "high", "extra high": "xhigh", "xhigh": "xhigh", "max": "max",
           "maximum": "max"}
ONLY_YOU = "Max effort has to come from you: say, use max effort."
# Said when an expensive turn has its answer, or hasn't
STARTING_OVER = "Okay, I'm starting a fresh one from a handoff."
CARRYING_ON = "Okay, carrying on."
NO_CHOICE = "I didn't catch a yes or no."
HELD = ("I haven't sent that to Claude Code, since it would use a lot of your limit. Say start fresh for a new "
        "session with a handoff, or carry on anyway.")
NOTHING_HELD = "There's nothing waiting."
# A stale session smaller than this, in tokens, is reread for its note rather than noted from its transcript
CHEAP_TO_REREAD = 40_000
UNREACHABLE = "I can't reach Claude Code right now."
UNREACHABLE_NOTE = "Tell the user Claude Code can't be reached, and don't answer the request yourself."


class Sessions:
    """Which Claude Code session each job's answer came from, kept in the plugin's folder, so a
    follow-up can resume it."""

    def __init__(self, folder: str):
        self.path = os.path.join(folder, "sessions.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                loaded = json.load(f)
            self.by_job: dict[str, str] = {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError, AttributeError):
            self.by_job = {}

    def get(self, job_id: int) -> str | None:
        return self.by_job.get(str(job_id))

    def save(self, job_id: int, session: str) -> None:
        self.by_job[str(job_id)] = session
        self.write()

    def start(self, job_id: int) -> tuple[str | None, bool]:
        """The session a job starts from, picked up from elsewhere, and whether it branches it."""
        return self.by_job.get(f"start:{job_id}"), self.by_job.get(f"fork:{job_id}") == "1"

    def save_start(self, job_id: int, session: str, fork: bool) -> None:
        self.by_job[f"start:{job_id}"] = session
        if fork:
            self.by_job[f"fork:{job_id}"] = "1"
        self.write()

    def write(self) -> None:
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.by_job, f)


@dataclass(frozen=True)
class Held:
    """A request that wasn't sent, since it would cost a lot and no one said yes or no."""
    text: str
    project: str | None
    thread: int | None
    session: Session | None


class ClaudeCode(Plugin):
    def __init__(self, ctx: Context, runner: RunnerClient):
        self.ctx = ctx
        self.log = ctx.log
        self.runner = runner
        self.sessions = Sessions(ctx.data)
        self.kept = os.path.join(ctx.data, "open.json")
        self.open_now: list[Session] = self.reopened()
        self.held: Held | None = None
        self.allowed: set[int] = set()  # jobs to go ahead whatever they cost
        self.starting_over: set[int] = set()  # jobs to start over with
        self.locks: dict[int, asyncio.Lock] = {}  # by thread: a session's turns run one at a time
        self.watcher: asyncio.Task[None] | None = None
        self.writing: set[asyncio.Task[None]] = set()  # sessions being written up
        self.commits = CommitStore(os.path.join(ctx.data, "commits.json"), ctx.notes.projects, self.log)
        ctx.index.add_source("commits", self.commits.items, self.commits.signature)
        self.syncing = asyncio.Lock()
        self.syncer: asyncio.Task[None] | None = None
        self.old_runner: str | None = None  # the runner's version, if it's been said to be too old

    @property
    def session(self) -> Session | None:
        """The session with the focus, or else the last spoken to."""
        return max(self.open_now, key=lambda s: (s.focused, s.last), default=None)

    def reopened(self) -> list[Session]:
        """The sessions open before a restart. Jobs that were running then run again."""
        try:
            found = open_sessions.load(self.kept)
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
            self.log.warning("couldn't read which Claude Code sessions were open: %s", type(err).__name__,
                             extra={"event": "sessions_unreadable", "reason": type(err).__name__})
            return []
        for session in found:
            session.running = {n for n in session.turns
                               if (job := self.ctx.jobs.get(n)) is not None and job["status"] in ("queued", "running")}
        return found

    def keep(self) -> None:
        try:
            open_sessions.save(self.open_now, self.kept)
        except OSError as err:
            self.log.warning("couldn't keep which Claude Code sessions are open: %s", type(err).__name__,
                             extra={"event": "sessions_unkept", "reason": type(err).__name__})

    def holding(self, job_id: int) -> Session | None:
        """The open session a job is a turn of."""
        return next((s for s in self.open_now if job_id in s.turns), None)

    async def start(self) -> None:
        self.watcher = asyncio.create_task(self.watch(), name="claude-code-sessions")
        self.syncer = asyncio.create_task(self.keep_syncing(), name="claude-code-commits")

    async def stop(self) -> None:
        for task in [*([self.watcher] if self.watcher else []), *([self.syncer] if self.syncer else []), *self.writing]:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.runner.close()

    async def keep_syncing(self) -> None:
        while True:
            await self.check_runner()
            await self.sync_commits()
            await asyncio.sleep(SYNC_MINUTES * 60)

    async def check_runner(self) -> None:
        """Warn, once, if the runner is older than the plugin works with."""
        try:
            version, _ = await self.runner.health()
        except RunnerUnavailable:
            return  # the sync that follows says so
        old = version if needs.old_runner(version) else None
        if old is not None and old != self.old_runner:
            self.log.warning("the runner is %s, and claude_code needs %s or later: restart it", old or "too old to say",
                             needs.RUNNER, extra={"event": "runner_outdated", "version": old, "needs": needs.RUNNER})
        self.old_runner = old

    async def sync_commits(self) -> None:
        """Get what's been committed since the last sync from the runner, keep it redacted, and build
        the index with it, in a thread. A problem is logged, and what was kept stays."""
        async with self.syncing:
            try:
                found = await self.runner.commits(self.commits.since())
                changed = self.commits.merge(found, self.ctx.gateway(), datetime.now().astimezone())
            except RunnerUnavailable as err:
                self.log.warning("couldn't get the commits: %s", err, extra={"event": "commits_failed", "reason": str(err)})
                return
            except PrivacyGatewayError as err:
                self.log.warning("kept no commits, since they can't be redacted: %s", err,
                                 extra={"event": "commits_failed", "reason": str(err)})
                return
            except OSError as err:
                self.log.warning("couldn't keep the commits: %s", err, extra={"event": "commits_failed", "reason": str(err)})
                return
            self.log.info("synced %d commit(s), %d new or changed, %d kept", len(found), changed, len(self.commits.commits),
                          extra={"event": "commits_synced", "read": len(found), "changed": changed,
                                 "kept": len(self.commits.commits)})
            if changed:
                await asyncio.to_thread(self.build_index)

    def build_index(self) -> None:
        try:
            self.ctx.index.connect().close()
        except Exception as err:
            self.log.warning("couldn't build the notes index with the commits: %s", err,
                             extra={"event": "commits_failed", "reason": str(err)})

    async def watch(self) -> None:
        """Once a minute: each open session loses the focus, or closes, after its quiet time. While a
        focused session has a turn running, conversation mode is kept from turning itself off."""
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            for session in list(self.open_now):
                if session.focused and session.running:
                    self.ctx.keep_talking()
                if session.idle():
                    self.close("idle", session)
                elif session.focus_lapsed():
                    self.unfocus("quiet")

    # The session

    def add(self, session: Session) -> bool:
        """Open a session, with the focus. With too many open, the one quiet longest closes first; False if
        they're all working."""
        if len(self.open_now) >= MAX_OPEN:
            quiet = [s for s in self.open_now if not s.running]
            if not quiet:
                return False
            self.close("replaced", min(quiet, key=lambda s: s.last))
        self.unfocus("another session")
        self.open_now.append(session)
        self.keep()
        return True

    def open(self, project: str, name: str | None = None, new: bool = False) -> Session | None:
        """Open a session on `project`, focused. One already open on it is focused again, unless this is to
        be a new one. None if too many are working."""
        last = self.recent()
        if not new:
            if (session := self.on(project)) is not None:
                self.focus("opened", session)
                session.name = name or session.name
                return session
        carry_on = not new and last is not None and last["project"] == project
        session = Session(project, thread=last["thread"] if carry_on and last is not None else None, name=name)
        if not self.add(session):
            return None
        self.log.info("opened a Claude Code session on %s", project,
                      extra={"event": "session_opened", "project": project, "carried_on": carry_on,
                             "open": len(self.open_now)})
        return session

    def on(self, project: str | None) -> Session | None:
        """The open session on a project: the one with the focus, or else the last spoken to."""
        return max((s for s in self.open_now if s.project == project), key=lambda s: (s.focused, s.last), default=None)

    def focus(self, why: str, session: Session | None = None) -> None:
        session = session or self.session
        if session is None:
            return
        session.touch()
        if not session.focused:
            self.unfocus("another session")
            session.focused = True
            self.log.info("a Claude Code session has the focus", extra={"event": "session_focused", "why": why})
        self.keep()

    def unfocus(self, why: str) -> None:
        for session in self.open_now:
            if session.focused:
                session.focused = False
                self.log.info("the Claude Code session lost the focus", extra={"event": "session_unfocused", "why": why})
                self.keep()

    def close(self, why: str, session: Session | None = None) -> None:
        session = session or self.session
        if session is None:
            return
        self.open_now.remove(session)
        self.keep()
        self.log.info("closed the Claude Code session on %s after %.0f minutes", session.project,
                      (time.monotonic() - session.opened) / 60,
                      extra={"event": "session_closed", "project": session.project, "why": why,
                             "minutes": round((time.monotonic() - session.opened) / 60, 1)})
        if session.turns:
            self.in_background(self.write_up(session), "claude-code-write-up")

    def in_background(self, work: Coroutine[Any, Any, None], name: str) -> None:
        task = asyncio.create_task(work, name=name)
        self.writing.add(task)
        task.add_done_callback(self.writing.discard)

    def last_of(self, session: Session) -> str | None:
        """The Claude Code session an open one's next turn would resume."""
        return next((s for job_id in reversed(session.turns) if (s := self.sessions.get(job_id))), session.resume_from)

    async def write_up(self, session: Session) -> None:
        """Have the closed session sum itself up in the notes, once its last turn is done. A problem is
        logged, and nothing half-done is left behind it."""
        lock = self.locks.setdefault(session.thread, asyncio.Lock()) if session.thread is not None else asyncio.Lock()
        async with lock:
            resume = next((s for job_id in reversed(session.turns) if (s := self.sessions.get(job_id))), None)
            if resume is not None:
                await self.sum_up(session, resume)

    async def sum_up(self, session: Session, resume: str, handoff: bool = False) -> str | None:
        """Write a session up to the notes: a session note, proposed decisions and a revised state.md, fully
        redacted and uncommitted. It writes that itself, in one more turn, unless it has gone stale: then
        a new one does, from its transcript, since rereading it is what costs. With `handoff`, the note also
        has what the next session needs. Returns the note, or None after logging a problem."""
        project = session.project
        try:
            gw = self.ctx.gateway()
            state = self.ctx.notes.state(project) if project else ""
            prompt = gw.redact(session_notes.summary_prompt(gw.restore(state), self.ctx.args.state_budget,
                                                            project is not None), names=False).text
            usage = await self.measure(resume, session.model)
            stale = usage is not None and usage.get("cold") is True and costs.context(usage) > CHEAP_TO_REREAD
            done: dict[str, Any] | None = None
            async with asyncio.timeout(TURN_MINUTES * 60):
                async for event in self.runner.turn(prompt, project, None if stale else resume,
                                                    session_notes.HANDOFF_SCHEMA if handoff else session_notes.SCHEMA,
                                                    model=session.model, effort="low" if stale else session.effort,
                                                    after=resume if stale else None, digest=stale):
                    if event.get("event") == "done":
                        done = event
                    elif event.get("event") == "error":
                        raise RunnerUnavailable(str(event.get("message")))
            summary = session_notes.valid(done.get("structured") if done else None)
            if summary is None:
                raise ValueError("the summary didn't have what a note needs")
            await self.sync_commits()  # so the note has what was committed while it was open
            return self.write_notes(session, summary, resume, state)
        except (RunnerUnavailable, NotesError, PrivacyGatewayError, TimeoutError, ValueError) as err:
            self.log.warning("couldn't write up the Claude Code session on %s: %s", project, err,
                             extra={"event": "session_note_failed", "project": project, "reason": str(err)})
            return None

    async def measure(self, resume: str, model: str | None) -> dict[str, Any] | None:
        """What a Claude Code session has used and will, or None if that can't be told, which is logged."""
        try:
            return await self.runner.usage(resume, model)
        except RunnerUnavailable as err:
            self.log.warning("couldn't tell what a session will use: %s", err,
                             extra={"event": "usage_unknown", "reason": str(err)})
            return None

    async def hand_off(self, session: Session, resume: str) -> None:
        """Start an open session over: write it up, and have its next turn begin a new Claude Code session
        from that, or from its transcript if it couldn't be. Called with the thread's lock held."""
        note = await self.sum_up(session, resume, handoff=True)
        session.start_over(resume, note, [n for n in session.turns if self.sessions.get(n) is None])
        self.keep()
        self.log.info("handed a Claude Code session on %s over to a new one", session.project,
                      extra={"event": "session_handed_over", "project": session.project, "noted": note is not None})

    async def hand_off_now(self, session: Session) -> None:
        async with self.locks.setdefault(session.thread or 0, asyncio.Lock()):
            resume = self.last_of(session)
            # A turn may have done it meanwhile
            if session.fresh and session in self.open_now and resume is not None:
                await self.hand_off(session, resume)

    def write_notes(self, session: Session, summary: dict[str, Any], resume: str, state: str) -> str:
        """Redact the summary fully, as all notes are, then write its decisions, the revised state.md
        and the session note, and return the note. Raises NotesError or PrivacyGatewayError."""
        project = session.project
        texts: list[str] = [summary["title"], summary["goal"], summary["next_step"], summary["state"],
                            str(summary.get("handoff") or ""),
                            *summary["findings"], *summary["open_threads"],
                            *(part for d in summary["decisions"] for part in (d["title"], d["body"]))]
        out, _ = self.ctx.gateway().redact_parts(*texts)
        title, goal, next_step, revised, handoff = out[:5]
        rest = out[5:]
        findings, rest = rest[:len(summary["findings"])], rest[len(summary["findings"]):]
        threads, rest = rest[:len(summary["open_threads"])], rest[len(summary["open_threads"]):]
        decided = [(rest[i], rest[i + 1]) for i in range(0, len(rest), 2)]
        today = datetime.now()
        proposed: list[tuple[str, str]] = []
        if project is None:
            # Decisions and state.md belong to a project: in no project, the decisions go in the note only
            text = session_notes.note(None, {**summary, "title": title, "goal": goal, "next_step": next_step,
                                             "findings": findings, "open_threads": threads, "handoff": handoff},
                                      session.began, today, session.thread, resume, [], decided, session.exchanges)
            name = self.ctx.notes.write_session(None, session.began, title, text)
            self.link_notes([(f"{SESSIONS}/{name.removesuffix('.md')}", None, "")])
            return text
        for heading, body in decided:
            name = self.ctx.notes.write_decision(project, heading, body, None, f"session {resume[:8]}", today.date())
            proposed.append((name, heading))
        if revised.strip() and revised.strip() != state.strip():
            if len(revised) > self.ctx.args.state_budget:
                self.log.warning("the revised %s/state.md is %d characters, over its budget of %d; trim it",
                                 project, len(revised), self.ctx.args.state_budget,
                                 extra={"event": "state_over_budget", "project": project, "chars": len(revised),
                                        "budget": self.ctx.args.state_budget})
            self.ctx.notes.write_state(project, revised)
        cleaned = {**summary, "title": title, "goal": goal, "next_step": next_step, "findings": findings,
                   "open_threads": threads, "handoff": handoff}
        text = session_notes.note(project, cleaned, session.began, today, session.thread, resume, proposed,
                                  exchanges=session.exchanges, commits=self.commits.made(project, session.began))
        name = self.ctx.notes.write_session(project, session.began, title, text)
        note = f"{project}/{SESSIONS}/{name.removesuffix('.md')}"
        self.link_notes([*((f"{project}/decisions/{n.removesuffix('.md')}", note, "the work session") for n, _ in proposed),
                         (note, None, "")])
        return text

    async def open_session(self, body: dict[str, Any]) -> Reply:
        target = body.get("project")
        if self.ctx.local_only():
            return LOCAL_ONLY, LOCAL_NOTE
        try:
            projects, _ = await self.runner.projects()
        except RunnerUnavailable as err:
            self.log.warning("couldn't open a Claude Code session: %s", err,
                             extra={"event": "runner_unavailable", "reason": str(err)})
            return UNREACHABLE, UNREACHABLE_NOTE
        heard = target.strip() if isinstance(target, str) else ""
        name = body.get("name")
        # Home Assistant may match all of "the render box called noise" as the project
        if not name and (called := re.fullmatch(r"(.+?) (?:called|named) (.+)", heard)) is not None:
            heard, name = called[1], called[2]
        heard = heard.removeprefix("the ")
        project = next((p for p in projects if same(p) == same(heard)), None) if heard else None
        if project is None:
            if not projects:
                return "Claude Code has no folders to work in yet."
            return f"Which project? Claude Code works on {spoken_list(projects, 'and')}."
        name = " ".join(name.split())[:40] if isinstance(name, str) and name.strip() else None
        session = self.open(project, name, body.get("new") is True)
        if session is None:
            return ALL_WORKING
        await self.ctx.start_talking()
        called = f", as {name}" if name else ""
        return f"Okay, Claude Code is on {project.replace('-', ' ')}{called}. What are we looking at?"

    async def continue_session(self, body: dict[str, Any]) -> Reply:
        """Pick up a Claude Code session, wherever it was started (the CLI, an editor, by voice): the
        newest, or the one about what was said. Its project is the one its folder is in, if any."""
        about = body.get("about")
        about = about.strip() if isinstance(about, str) and about.strip() else None
        if self.ctx.local_only():
            return LOCAL_ONLY, LOCAL_NOTE
        try:
            found = await self.runner.sessions(20)
        except RunnerUnavailable as err:
            self.log.warning("couldn't list Claude Code sessions: %s", err,
                             extra={"event": "runner_unavailable", "reason": str(err)})
            return UNREACHABLE, UNREACHABLE_NOTE
        chosen = pick(found, about)
        if chosen is None:
            return (f"I couldn't find a Claude Code session about {about}." if about and found
                    else "I can't find a Claude Code session to continue.")
        try:
            known = self.ctx.notes.projects()
        except NotesError:
            known = []
        project = chosen.get("project") if chosen.get("project") in known else None
        title = " ".join(str(chosen.get("title") or "").split()[:8]) or "your last one"
        already = next((s for s in self.open_now if self.last_of(s) == chosen["session"]), None)
        if already is not None:
            self.focus("opened", already)
            await self.ctx.start_talking()
            return f"Okay, we're back on {already.label()}. Go ahead."
        fork = chosen.get("open") is True
        if not self.add(Session(project, resume_from=chosen["session"], fork=fork, title=title)):
            return ALL_WORKING
        self.log.info("picked up a Claude Code session in %s", project or "no project",
                      extra={"event": "session_opened", "project": project, "carried_on": True, "picked_up": True,
                             "forked": fork, "matched": about is not None})
        await self.ctx.start_talking()
        branched = " It looks open somewhere else, so I've started a branch of it." if fork else ""
        return f"Okay, I've picked up the session about {title}.{branched} Go ahead."

    async def leave_session(self, body: dict[str, Any]) -> Reply:
        if self.session is None:
            return NO_SESSION
        self.unfocus("asked")
        return "Okay, I've left Claude Code to it. Name the project to come back."

    async def end_session(self, body: dict[str, Any]) -> Reply:
        if self.session is None:
            return NO_SESSION
        about, session = body.get("about"), self.session
        if isinstance(about, str) and about.strip():
            session = open_sessions.find(self.open_now, about)
            if session is None:
                return f"I don't have a session open about {about.strip()}."
        writing = bool(session.turns)
        self.close("asked", session)
        return "Okay, I've closed the Claude Code session." + (" I'll write it up in the notes." if writing else "")

    async def switch_session(self, body: dict[str, Any]) -> Reply:
        about = body.get("about")
        if not self.open_now:
            return NO_SESSION
        session = open_sessions.find(self.open_now, about) if isinstance(about, str) else None
        if session is None:
            return f"I don't have that one open. Open now: {self.listed()}."
        self.focus("named", session)
        await self.ctx.start_talking()
        return f"Okay, you're on {session.label()}." + (" It's still working." if session.running else " Go ahead.")

    def listed(self) -> str:
        def one(s: Session) -> str:
            about = f" about {' '.join(s.title.split()[:6])}" if s.title and s.label() != s.title else ""
            doing = ", working" if s.running else ""
            return f"{s.label()}{about}{doing}"
        return "; ".join(one(s) for s in sorted(self.open_now, key=lambda s: (s.focused, s.last), reverse=True))

    async def list_sessions(self, body: dict[str, Any]) -> Reply:
        if not self.open_now:
            return NO_SESSION
        session = self.session
        on = f" You're talking to {session.label()}." if session is not None and session.focused else ""
        count = len(self.open_now)
        return f"{count} session{'' if count == 1 else 's'} open: {self.listed()}.{on}"

    async def how_it_is(self, body: dict[str, Any]) -> Reply:
        try:
            version, running = await self.runner.health()
        except RunnerUnavailable as err:
            self.log.warning("Claude Code can't be reached: %s", err,
                             extra={"event": "runner_unavailable", "reason": str(err)})
            why = "the runner doesn't take the dispatcher's token" if "token" in str(err) else "its runner isn't answering"
            return f"Claude Code can't be reached: {why}."
        doing = "idle" if not running else "working" if running == 1 else f"working on {running} things"
        count = len(self.open_now)
        sessions = f" {count} session{' is' if count == 1 else 's are'} open." if count else ""
        old = " Its runner is out of date, so some things won't work until it's updated." if needs.old_runner(version) else ""
        return f"Claude Code is up and {doing}.{sessions}{old}"

    async def settings(self, body: dict[str, Any]) -> Reply:
        """Change the session's model or effort, from its next turn, or say what they are."""
        session = self.session
        if session is None:
            return NO_SESSION
        model, effort = (str(body.get(k) or "").strip().lower() for k in ("model", "effort"))
        if model and model not in MODELS:
            return f"Claude Code can use {spoken_list(MODELS, 'or')}."
        if effort and effort not in EFFORTS:
            return "Effort can be low, medium, high, extra high or max."
        if EFFORTS.get(effort) == "max" and body.get("from_model") is True:
            return ONLY_YOU
        session.model = model or session.model
        session.effort = EFFORTS.get(effort, session.effort)
        session.touch()
        self.keep()
        now = (f"{session.model or 'the usual model'} with "
               f"{'extra high' if session.effort == 'xhigh' else session.effort or 'the usual'} effort")
        if not model and not effort:
            return f"The {session.label()} session is on {now}."
        self.log.info("changed a Claude Code session's settings",
                      extra={"event": "session_settings", "model": session.model, "effort": session.effort})
        return f"Okay, the {session.label()} session is on {now}, from the next question."

    async def usage(self, body: dict[str, Any]) -> Reply:
        session = self.session
        if session is None:
            return NO_SESSION
        resume = session.after or self.last_of(session)
        if resume is None or session.after:
            return f"The {session.label()} session has only just started."
        try:
            found = await self.runner.usage(resume, session.model)
        except RunnerUnavailable as err:
            self.log.warning("couldn't tell what a session will use: %s", err,
                             extra={"event": "usage_unknown", "reason": str(err)})
            return UNREACHABLE, UNREACHABLE_NOTE
        return costs.summary(found, session.label()) if found is not None else "I can't tell what that session has used."

    def release(self, how: set[int], ack: str) -> Reply:
        """Queue the request that was waiting for a yes, with its job in `how`."""
        held, self.held = self.held, None
        assert held is not None
        session = held.session if held.session in self.open_now else None
        before = self.ctx.jobs.latest_id()
        reply = self.queue(held.text, held.project, held.thread, ack, session)
        if (job_id := self.ctx.jobs.latest_id()) != before:
            how.add(job_id)
        return reply

    async def start_fresh(self, body: dict[str, Any]) -> Reply:
        """Start the session over from a handoff note, with the request that was waiting, if there is one."""
        if self.ctx.local_only():
            return LOCAL_ONLY, LOCAL_NOTE
        if self.held is not None:
            return self.release(self.starting_over, STARTING_OVER)
        session = self.session
        if session is None:
            return NO_SESSION
        if session.after or self.last_of(session) is None:
            return "That one's already fresh. Go ahead."
        session.fresh = True
        self.focus("opened", session)
        # One picked up and not yet spoken to has no thread to wait in: its first turn does it
        if session.thread is not None:
            self.in_background(self.hand_off_now(session), "claude-code-handoff")
        return "Okay, I'm writing a handoff and starting a fresh session. Go ahead when you're ready."

    async def anyway(self, body: dict[str, Any]) -> Reply:
        if self.held is None:
            return NOTHING_HELD
        if self.ctx.local_only():
            return LOCAL_ONLY, LOCAL_NOTE
        return self.release(self.allowed, CARRYING_ON)

    async def stop_turn(self, body: dict[str, Any]) -> Reply:
        """Stop what the session is working on, or else the last request handed over."""
        session = self.session
        working = sorted(session.running) if session is not None else []
        if not working:
            working = [j["id"] for j in self.ctx.jobs.recent(0) if j["kind"] == KIND and j["status"] in ("queued", "running")][:1]
        stopped = 0
        for job_id in reversed(working):  # the waiting ones first, so none starts as another stops
            with contextlib.suppress(NotFound, Conflict):  # it finished meanwhile
                await self.ctx.jobs.cancel(job_id)
                stopped += 1
            if session is not None:
                session.running.discard(job_id)  # one that was only waiting never runs, so never says it's done
        return "Okay, I've stopped it." if stopped else "Claude Code isn't working on anything."

    async def manage(self, body: dict[str, Any]) -> Reply:
        """What the local model may do with sessions, when what was said matched no sentence. Going ahead
        with an expensive request and max effort aren't here: those take your own words."""
        target = str(body.get("target") or "").strip()
        does = {"open": self.open_session, "new": self.open_session, "switch": self.switch_session,
                "continue": self.continue_session, "list": self.list_sessions, "settings": self.settings,
                "usage": self.usage, "fresh": self.start_fresh, "stop": self.stop_turn, "close": self.end_session}
        do = str(body.get("do") or "")
        if do not in does:
            return f"I can {spoken_list(list(does), 'or')} Claude Code sessions."
        return await does[do]({"project": target, "about": target, "new": do == "new", "name": body.get("name"),
                               "model": body.get("model"), "effort": body.get("effort"), "from_model": True})

    async def claim(self, body: dict[str, Any]) -> Reply | None:
        """Take a question for Claude if it's for an open session: see session.for_session."""
        session = self.session
        if session is None:
            return None
        text = str(body.get("request", "")).strip()
        if body.get("more"):
            verdict = True if session.focused else None
        elif (called := open_sessions.named_in(self.open_now, text)) is not None:
            session, verdict = called, True
        else:
            found = self.ctx.projects.project_for(text)
            verdict = for_session(session, text, found)
            if verdict is False and (other := self.on(found.project)) is not None:
                session, verdict = other, True
        if verdict is False:
            self.unfocus("another project")
            return None
        if verdict is None and not (session.focused and not session.focus_lapsed()):
            return None
        moved = not session.focused and len(self.open_now) > 1
        self.focus("named" if verdict else "focused", session)
        if session.running and STATUS.search(text):
            return STILL_WORKING
        return self.queue(text, session.project, session.thread,
                          f"On the {session.label()} session." if moved else random.choice(IN_SESSION), session)

    def queue(self, text: str, project: str | None, thread: int | None, ack: str, session: Session | None) -> Reply:
        """Queue a turn, in an open session if there's one for it, and say so."""
        if session is not None:
            thread = session.thread if session.thread is not None else thread
        try:
            job_id, held = self.ctx.jobs.add(KIND, text, thread, project)
        except PrivacyGatewayError:
            return "I can't hand that to Claude Code right now: the privacy check isn't working, so nothing was sent."
        if held:
            return "Sorry, I couldn't hand that to Claude Code."
        if session is not None:
            queued = self.ctx.jobs.get(job_id)
            if session.thread is None and queued is not None:
                session.thread = queued["thread"]
            session.running.add(job_id)
            if session.resume_from is not None and not any(map(self.sessions.get, session.turns)):
                self.sessions.save_start(job_id, session.resume_from, session.fork)
            session.turns.append(job_id)
            session.title = session.title or text[:80]
            session.touch()
            self.keep()
            if session.focused:
                self.ctx.keep_talking()
        self.log.info("handed job %d to Claude Code", job_id,
                      extra={"event": "claude_code_queued", "job": job_id, "project": project,
                             "follow_up": thread is not None, "in_session": session is not None})
        return ack, STARTED_NOTE

    # The kind

    def check(self, text: str) -> list[str]:
        """Nothing is held for architecture, since Claude Code works with the real names; but a gateway
        that can't run raises, which refuses the job."""
        return self.ctx.gateway().redact(text, save=False, names=False).architecture

    def resume_for(self, job: Job) -> tuple[str | None, bool]:
        """The session to resume, and whether to branch it: the latest earlier answer's in the job's
        thread that came from Claude Code, or the one the job starts from, picked up from elsewhere."""
        for earlier in reversed(self.ctx.jobs.earlier(job["id"])):
            if earlier["kind"] == KIND and (session := self.sessions.get(earlier["id"])):
                return session, False
        return self.sessions.start(job["id"])

    async def run(self, job: Job) -> Outcome:
        """One turn. Turns in the same thread wait for each other, so each resumes the one before."""
        lock = self.locks.setdefault(job["thread"], asyncio.Lock())
        try:
            async with lock:
                return await self.turn(job)
        finally:
            self.allowed.discard(job["id"])
            self.starting_over.discard(job["id"])
            session = self.holding(job["id"])
            if session is not None and job["id"] in session.running:
                session.running.discard(job["id"])
                session.touch()
                self.keep()
                if session.focused:
                    # Its answer is about to be said: conversation mode should still be listening after it
                    self.ctx.keep_talking()

    async def turn(self, job: Job) -> Outcome:
        job_id, project = job["id"], job["project"]
        resume, fork = self.resume_for(job)
        session = self.holding(job_id)
        after: str | None = None  # the session this one takes over from, starting over
        if resume is not None and not (session is not None and session.after):
            over = job_id in self.starting_over or (session is not None and session.fresh)
            choice = True if over else await self.weigh(job, session, resume)
            if choice is None:
                self.held = Held(job["request"], project, job["thread"], session)
                return Outcome(HELD, HELD)
            if choice and session is not None:
                await self.hand_off(session, resume)
            elif choice:
                after = resume
        handoff: str | None = None
        if session is not None and session.after:
            after, handoff = session.after, session.handoff
        if after:
            resume, fork = None, False
        model, effort = (session.model, session.effort) if session is not None else (None, None)
        try:
            gw = self.ctx.gateway()
            text = job["request"]
            if resume is None and project:
                text = self.briefed(job, text, gw, handoff)
            elif handoff:
                text = f"{gw.restore(handoff)}{BEFORE_REQUEST}{text}"
            prompt = gw.redact(text, names=False).text
        except PrivacyGatewayError as err:
            raise JobError(str(err)) from None
        done: dict[str, Any] | None = None
        try:
            approvals = await self.ctx.switched_on(APPROVALS)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + TURN_MINUTES * 60
            async with asyncio.timeout_at(deadline) as cap:
                async for event in self.runner.turn(dated(prompt, datetime.now()), project, resume, fork=fork,
                                                    title=job["request"], branch=f"job-{job_id}", approvals=approvals,
                                                    model=model, effort=effort, after=after,
                                                    digest=after is not None and handoff is None):
                    if event.get("event") == "done":
                        done = event
                    elif event.get("event") == "ask":
                        # Waiting for you doesn't count as the turn's time
                        cap.reschedule(None)
                        began = loop.time()
                        await self.ask(job_id, str(event.get("id")), str(event.get("question")))
                        deadline += loop.time() - began
                        cap.reschedule(deadline)
                    elif event.get("event") == "error":
                        raise JobError(f"Claude Code couldn't answer: {event.get('message')}")
        except RunnerUnavailable as err:
            raise JobError(str(err)) from None
        except TimeoutError:
            raise JobError(f"Claude Code took longer than {TURN_MINUTES:g} minutes") from None
        if done is None or not isinstance(done.get("text"), str):
            raise JobError("Claude Code ended without an answer")
        if isinstance(done.get("session"), str):
            self.sessions.save(job_id, done["session"])
            if session is not None and session.after:
                session.after = session.handoff = None
                self.keep()
        say, full = split_say(done["text"])
        full, memory = split_memory(full)
        if isinstance(done.get("changes"), dict):
            full += session_notes.review(done["changes"])
        try:
            # Kept fully redacted, as notes and the thread's history are
            (sent, said, kept), _ = gw.redact_parts(job["request"], say, full)
        except PrivacyGatewayError as err:
            raise JobError(str(err)) from None
        proposed = None
        if memory and project:
            proposed = self.remember(job, memory.title, memory.body, memory.supersedes)
        if proposed:
            full += f"\n\n*(Proposed as decision {project}/{proposed}, for review.)*"
        exchange = self.log_exchange(job, sent, said, kept, proposed) if self.ctx.args.conversations else None
        if exchange is not None and session is not None:
            session.exchanges.append((exchange, sent))
        if proposed and project:
            self.link_notes([(f"{project}/decisions/{proposed.removesuffix('.md')}", exchange, "the conversation")], job_id)
        self.log.info("job %d answered by Claude Code%s", job_id, ", resumed" if resume else "",
                      extra={"event": "claude_code_answered", "job": job_id, "project": project,
                             "resumed": resume is not None, "seconds": done.get("seconds"),
                             "cost_usd": done.get("cost_usd"), "turns": done.get("turns")})
        if isinstance(done.get("usage"), dict):
            full += costs.line(done["usage"])
            if session is not None:
                say = f"{say} {self.mention(session, done['usage'])}".strip()
        if session is not None and not session.focused and len(self.open_now) > 1:
            say = f"From the {session.label()} session: {say}"
        return Outcome(full, say, sent=sent, reply=f"SAY: {said}\n\n{kept}")

    def mention(self, session: Session, usage: dict[str, Any]) -> str:
        """What to add aloud about a session's use: each time it passes another 5% of a limit, and when it's
        grown long enough to start over."""
        parts: list[str] = []
        step = int(costs.worst(usage, "used") // costs.TOLD_EVERY)
        if step > session.told:
            parts.append(f"This session has now used {costs.spoken(costs.shares(usage, 'used'))}.")
        session.told = step  # it goes down when a limit's window ends
        size = costs.context(usage)
        if size >= max(costs.LONG, session.advised * costs.LONGER):
            session.advised = size
            later = costs.shares(usage, "later")
            cost = f", and once it's stale the next question would use {costs.spoken(later)}" if later else ""
            parts.append(f"It's getting long{cost}. I'd start a fresh one: say start fresh.")
        self.keep()
        return " ".join(parts)

    async def weigh(self, job: Job, session: Session | None, resume: str) -> bool | None:
        """Whether to start over rather than resume: asked aloud if the turn is likely to use more than
        ASK_OVER percent of a limit. False to carry on, None if that wasn't answered, so nothing should be
        sent. A long session still cached is asked about once, a stale one each time."""
        usage = await self.measure(resume, session.model if session is not None else None)
        if usage is None or job["id"] in self.allowed:
            return False
        cost = costs.worst(usage, "next")
        agreed = (session is not None and session.accepted > 0 and not usage.get("cold")
                  and cost <= session.accepted + costs.ASK_OVER)
        if cost <= costs.ASK_OVER or agreed:
            return False
        answered: asyncio.Future[bool | None] = asyncio.get_running_loop().create_future()

        async def then(answer: bool | None) -> str:
            if not answered.done():
                answered.set_result(answer)
            return {True: STARTING_OVER, False: CARRYING_ON, None: NO_CHOICE}[answer]

        label = session.label() if session is not None else None
        answer = await answered if self.ctx.confirm(costs.question(usage, label), then) else None
        if answer is False and session is not None:
            session.accepted = cost
        self.log.info("job %d would use %.1f%% of a limit: %s", job["id"], cost,
                      {True: "starting over", False: "carrying on", None: "no answer, so not sent"}[answer],
                      extra={"event": "claude_code_cost", "job": job["id"], "percent": cost, "stale": usage.get("cold"),
                             "tokens": costs.context(usage),
                             "answer": {True: "fresh", False: "carry_on", None: None}[answer]})
        return answer

    async def ask(self, job_id: int, question_id: str, question: str) -> None:
        """Ask a turn's question aloud on the satellite last spoken to, and send the runner the answer. No
        satellite, or no yes or no heard, is no answer, and what was asked isn't done. The question is
        never logged: it has the command in it."""
        answered: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        async def then(answer: bool | None) -> str:
            try:
                waiting = await self.runner.answer(question_id, answer)
            except RunnerUnavailable as err:
                self.log.warning("couldn't send job %d's answer: %s", job_id, err,
                                 extra={"event": "runner_unavailable", "reason": str(err)})
                waiting = False
            finally:
                if not answered.done():
                    answered.set_result(None)
            self.log.info("job %d asked for a yes: %s", job_id, {True: "yes", False: "no", None: "no answer"}[answer],
                          extra={"event": "claude_code_approval", "job": job_id,
                                 "answer": {True: "yes", False: "no", None: None}[answer]})
            if answer is None:
                return NOT_HEARD
            if not answer:
                return SAID_NO
            return WENT_AHEAD if waiting else TOO_LATE

        if self.ctx.confirm(question, then):
            await answered
        else:
            await then(None)

    def briefed(self, job: Job, request: str, gw: PrivacyGateway, handoff: str | None = None) -> str:
        """The first turn of a session, with what the notes say about its project before it: state.md,
        where the last session left off (or `handoff`, the note of the one it takes over from), and the
        decisions that match. The notes are redacted, so the
        real names are put back, as Claude Code works with them. A problem with the notes is logged,
        and the request goes without them."""
        project = job["project"]
        try:
            redacted = gw.redact(request, save=False).text
            hits = self.ctx.index.search(project, redacted, limit=3)
            latest = self.ctx.notes.latest_session(project)
            known = {f"{project}/state", *(f"{project}/decisions/{h.name.removesuffix('.md')}" for h in hits)}
            if latest is not None:
                known.add(f"{project}/sessions/{latest[0].removesuffix('.md')}")
            recalled = [note for note, _ in self.ctx.index.recall(redacted, before=recall_cutoff(), limit=RECALLED + len(known))
                        if note.id not in known][:RECALLED]
            given = session_notes.background(project, self.ctx.notes.state(project), latest, hits, recalled,
                                             handoff)
        except NotesError as err:
            given = handoff
            self.log.warning("job %d goes without its notes: %s", job["id"], err,
                             extra={"event": "notes_error", "job": job["id"], "reason": str(err)})
            return f"{gw.restore(given)}{BEFORE_REQUEST}{request}" if given else request
        if given is None:
            return request
        self.log.info("briefed job %d from %s's notes", job["id"], project,
                      extra={"event": "briefed", "job": job["id"], "project": project, "decisions": len(hits),
                             "recalled": len(recalled)})
        return f"{gw.restore(given)}{BEFORE_REQUEST}{request}"

    def remember(self, job: Job, title: str, body: str, supersedes: str | None) -> str | None:
        """Write the decision the answer proposed, fully redacted, for review. Returns its file name."""
        try:
            (heading, text), _ = self.ctx.gateway().redact_parts(title, body)
            return self.ctx.notes.write_decision(job["project"], heading, text, supersedes, f"job {job['id']}",
                                                 datetime.now().date())
        except (NotesError, PrivacyGatewayError) as err:
            self.log.warning("couldn't keep job %d's proposed decision: %s", job["id"], err,
                             extra={"event": "memory_failed", "job": job["id"], "reason": str(err)})
            return None

    def log_exchange(self, job: Job, question: str, say: str, answer: str, proposed: str | None) -> str | None:
        """Add the exchange to the day's conversation log, and return its id. All of it is already
        fully redacted."""
        try:
            return write_exchange(self.ctx.notes, datetime.now(), job["thread"], job["project"], question, say, answer,
                                  proposed)
        except NotesError as err:
            self.log.warning("couldn't log job %d's exchange: %s", job["id"], err,
                             extra={"event": "conversation_log_failed", "job": job["id"], "reason": str(err)})
            return None

    def link_notes(self, notes: list[tuple[str, str | None, str]], job: int | None = None) -> None:
        """For each (note, source, words): say in the note, a decision, where it came from, the note
        `source` if there is one, and give the note its related block; a note with no words is only
        related. A problem is logged, and the rest still stand."""
        for note, source, words in notes:
            try:
                if source is not None and words:
                    cite(self.ctx.notes, note, source, words)
                relate(self.ctx.notes, self.ctx.index, note)
            except NotesError as err:
                self.log.warning("couldn't link %s: %s", note, err,
                                 extra={"event": "links_failed", "job": job, "note": note, "reason": str(err)})

    # The voice action

    def recent(self) -> Job | None:
        """Claude Code's last answer, if it came within FOLLOW_SECONDS."""
        last = self.ctx.jobs.latest_answered((KIND,))
        if last is None or not last["finished"]:
            return None
        age = datetime.now().astimezone() - datetime.fromisoformat(last["finished"])
        return last if age.total_seconds() < FOLLOW_SECONDS else None

    async def project_for(self, text: str, named: str | None) -> tuple[str | None, int | None, str | None]:
        """The project a request goes in, from those the runner has folders for, the thread it carries
        on (Claude Code's last answer, if it was recent and the request isn't clearly about another
        project), and what to say instead if there's no project for it. Raises RunnerUnavailable."""
        projects, default = await self.runner.projects()
        last = self.recent()
        if named:
            match = next((p for p in projects if p.lower() == named.strip().lower()), None)
            if match:
                return match, last["thread"] if last is not None and last["project"] == match else None, None
        else:
            found = self.ctx.projects.project_for(text)
            if last is not None and carries_on(found, last["project"]):
                return last["project"], last["thread"], None
            if found.project in projects:
                return found.project, None, None
            possible = [p for p in found.candidates if p in projects]
            if len(possible) == 1:
                return possible[0], None, None
            if default and not possible:
                return None, None, None
        if not projects:
            return None, None, "Claude Code has no folders to work in yet."
        return None, None, f"Which project is that for? Claude Code works on {spoken_list(projects, 'and')}."

    async def act(self, body: dict[str, Any]) -> Reply:
        request, named = body.get("request"), body.get("project")
        if not isinstance(request, str) or not request.strip():
            return "What should Claude Code look into?"
        if self.ctx.local_only():
            return LOCAL_ONLY, LOCAL_NOTE
        text = request.strip()
        named = named if isinstance(named, str) and named.strip() else None
        try:
            project, thread, instead = await self.project_for(text, named)
        except RunnerUnavailable as err:
            self.log.warning("couldn't hand a request to Claude Code: %s", err,
                             extra={"event": "runner_unavailable", "reason": str(err)})
            return UNREACHABLE, UNREACHABLE_NOTE
        if instead:
            return instead
        session = self.on(project)
        return self.queue(text, project, thread, CONTINUED if thread is not None or session is not None else STARTED, session)


def setup(ctx: Context) -> Plugin:
    url, token = os.environ.get("CLAUDE_RUNNER_URL", ""), os.environ.get("CLAUDE_RUNNER_TOKEN", "")
    if not url or not token:
        raise PluginError("CLAUDE_RUNNER_URL and CLAUDE_RUNNER_TOKEN must both be set")
    plugin = ClaudeCode(ctx, RunnerClient(url, token))
    ctx.add_kind(KIND, Kind(plugin.run, check=plugin.check, announce=True))
    ctx.add_action(KIND, plugin.act)
    ctx.add_action("claude_code_session", plugin.open_session)
    ctx.add_action("claude_code_continue", plugin.continue_session)
    ctx.add_action("claude_code_leave", plugin.leave_session)
    ctx.add_action("claude_code_done", plugin.end_session)
    ctx.add_action("claude_code_switch", plugin.switch_session)
    ctx.add_action("claude_code_list", plugin.list_sessions)
    ctx.add_action("claude_code_settings", plugin.settings)
    ctx.add_action("claude_code_usage", plugin.usage)
    ctx.add_action("claude_code_fresh", plugin.start_fresh)
    ctx.add_action("claude_code_anyway", plugin.anyway)
    ctx.add_action("claude_code_status", plugin.how_it_is)
    ctx.add_action("claude_code_stop", plugin.stop_turn)
    ctx.add_action("claude_code_manage", plugin.manage)
    ctx.claim_questions(plugin.claim)
    return plugin