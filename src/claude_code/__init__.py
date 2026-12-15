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
    claude_code_session    {"project": ...}: opens a session on a project, focused, and turns
                           conversation mode on ("let's work on the render box with Claude Code")
    claude_code_leave      takes the focus off the session, which carries on ("leave the session")
    claude_code_done       closes the session ("we're done with Claude Code")
    a claim                on every question for Claude, while a session is open: the session takes
                           the ones that are for it (see session.py)

Claude Code works with the real names, which is the point of it, so only secrets and personal details
are taken out of what's sent. What goes in the notes (the day's conversation log and proposed
decisions) is fully redacted, as all notes are."""

import asyncio, contextlib, json, os, random, time
from datetime import datetime
from typing import Any

from dispatcher.claude.answer import split_memory, split_say
from dispatcher.claude.prompt import dated
from dispatcher.jobs import Job, JobError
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

from claude_code import notes as session_notes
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
NO_SESSION = "There's no Claude Code session open."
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


class ClaudeCode(Plugin):
    def __init__(self, ctx: Context, runner: RunnerClient):
        self.ctx = ctx
        self.log = ctx.log
        self.runner = runner
        self.sessions = Sessions(ctx.data)
        self.session: Session | None = None
        self.locks: dict[int, asyncio.Lock] = {}  # by thread: a session's turns run one at a time
        self.watcher: asyncio.Task[None] | None = None
        self.writing: set[asyncio.Task[None]] = set()  # sessions being written up
        self.commits = CommitStore(os.path.join(ctx.data, "commits.json"), ctx.notes.projects, self.log)
        ctx.index.add_source("commits", self.commits.items, self.commits.signature)
        self.syncing = asyncio.Lock()
        self.syncer: asyncio.Task[None] | None = None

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
            await self.sync_commits()
            await asyncio.sleep(SYNC_MINUTES * 60)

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
        """Once a minute: an open session loses the focus, or closes, after its quiet time. While a
        focused session has a turn running, conversation mode is kept from turning itself off."""
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            session = self.session
            if session is None:
                continue
            if session.focused and session.running:
                self.ctx.keep_talking()
            if session.idle():
                self.close("idle")
            elif session.focus_lapsed():
                self.unfocus("quiet")

    # The session

    def open(self, project: str) -> Session:
        """Open a session on `project`, focused, closing any other first. One already open on it is
        focused again."""
        if self.session is not None and self.session.project == project:
            self.focus("opened")
            return self.session
        if self.session is not None:
            self.close("replaced")
        last = self.recent()
        self.session = Session(project, thread=last["thread"] if last is not None and last["project"] == project else None)
        self.log.info("opened a Claude Code session on %s", project,
                      extra={"event": "session_opened", "project": project, "carried_on": self.session.thread is not None})
        return self.session

    def focus(self, why: str) -> None:
        session = self.session
        if session is not None:
            session.touch()
            if not session.focused:
                session.focused = True
                self.log.info("the Claude Code session has the focus", extra={"event": "session_focused", "why": why})

    def unfocus(self, why: str) -> None:
        session = self.session
        if session is not None and session.focused:
            session.focused = False
            self.log.info("the Claude Code session lost the focus", extra={"event": "session_unfocused", "why": why})

    def close(self, why: str) -> None:
        session = self.session
        if session is None:
            return
        self.session = None
        self.log.info("closed the Claude Code session on %s after %.0f minutes", session.project,
                      (time.monotonic() - session.opened) / 60,
                      extra={"event": "session_closed", "project": session.project, "why": why,
                             "minutes": round((time.monotonic() - session.opened) / 60, 1)})
        if session.turns:
            task = asyncio.create_task(self.write_up(session), name="claude-code-write-up")
            self.writing.add(task)
            task.add_done_callback(self.writing.discard)

    async def write_up(self, session: Session) -> None:
        """Have the closed session sum itself up, and write that to the notes: a session note,
        proposed decisions and a revised state.md, fully redacted and uncommitted. It waits for the
        session's last turn. A problem is logged, and nothing half-done is left behind it."""
        project = session.project
        lock = self.locks.setdefault(session.thread, asyncio.Lock()) if session.thread is not None else asyncio.Lock()
        try:
            async with lock:
                resume = next((s for job_id in reversed(session.turns) if (s := self.sessions.get(job_id))), None)
                if resume is None:
                    return
                gw = self.ctx.gateway()
                state = self.ctx.notes.state(project) if project else ""
                prompt = gw.redact(session_notes.summary_prompt(gw.restore(state), self.ctx.args.state_budget,
                                                                project is not None), names=False).text
                done: dict[str, Any] | None = None
                async with asyncio.timeout(TURN_MINUTES * 60):
                    async for event in self.runner.turn(prompt, project, resume, session_notes.SCHEMA):
                        if event.get("event") == "done":
                            done = event
                        elif event.get("event") == "error":
                            raise RunnerUnavailable(str(event.get("message")))
            summary = session_notes.valid(done.get("structured") if done else None)
            if summary is None:
                raise ValueError("the summary didn't have what a note needs")
            await self.sync_commits()  # so the note has what was committed while it was open
            self.write_notes(session, summary, resume, state)
        except (RunnerUnavailable, NotesError, PrivacyGatewayError, TimeoutError, ValueError) as err:
            self.log.warning("couldn't write up the Claude Code session on %s: %s", project, err,
                             extra={"event": "session_note_failed", "project": project, "reason": str(err)})

    def write_notes(self, session: Session, summary: dict[str, Any], resume: str, state: str) -> None:
        """Redact the summary fully, as all notes are, then write its decisions, the revised state.md
        and the session note. Raises NotesError or PrivacyGatewayError."""
        project = session.project
        texts: list[str] = [summary["title"], summary["goal"], summary["next_step"], summary["state"],
                            *summary["findings"], *summary["open_threads"],
                            *(part for d in summary["decisions"] for part in (d["title"], d["body"]))]
        out, _ = self.ctx.gateway().redact_parts(*texts)
        title, goal, next_step, revised = out[:4]
        rest = out[4:]
        findings, rest = rest[:len(summary["findings"])], rest[len(summary["findings"]):]
        threads, rest = rest[:len(summary["open_threads"])], rest[len(summary["open_threads"]):]
        decided = [(rest[i], rest[i + 1]) for i in range(0, len(rest), 2)]
        today = datetime.now()
        proposed: list[tuple[str, str]] = []
        if project is None:
            # Decisions and state.md belong to a project: in no project, the decisions go in the note only
            text = session_notes.note(None, {**summary, "title": title, "goal": goal, "next_step": next_step,
                                             "findings": findings, "open_threads": threads},
                                      session.began, today, session.thread, resume, [], decided, session.exchanges)
            name = self.ctx.notes.write_session(None, session.began, title, text)
            self.link_notes([(f"{SESSIONS}/{name.removesuffix('.md')}", None, "")])
            return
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
                   "open_threads": threads}
        text = session_notes.note(project, cleaned, session.began, today, session.thread, resume, proposed,
                                  exchanges=session.exchanges, commits=self.commits.made(project, session.began))
        name = self.ctx.notes.write_session(project, session.began, title, text)
        note = f"{project}/{SESSIONS}/{name.removesuffix('.md')}"
        self.link_notes([*((f"{project}/decisions/{n.removesuffix('.md')}", note, "the work session") for n, _ in proposed),
                         (note, None, "")])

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
        project = next((p for p in projects if same(p) == same(heard)), None) if heard else None
        if project is None:
            if not projects:
                return "Claude Code has no folders to work in yet."
            return f"Which project? Claude Code works on {spoken_list(projects, 'and')}."
        self.open(project)
        await self.ctx.start_talking()
        return f"Okay, Claude Code is on {project.replace('-', ' ')}. What are we looking at?"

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
        fork = chosen.get("open") is True
        if self.session is not None:
            self.close("replaced")
        self.session = Session(project, resume_from=chosen["session"], fork=fork)
        self.log.info("picked up a Claude Code session in %s", project or "no project",
                      extra={"event": "session_opened", "project": project, "carried_on": True, "picked_up": True,
                             "forked": fork, "matched": about is not None})
        await self.ctx.start_talking()
        title = " ".join(str(chosen.get("title") or "").split()[:8]) or "your last one"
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
        writing = bool(self.session.turns)
        self.close("asked")
        return "Okay, I've closed the Claude Code session." + (" I'll write it up in the notes." if writing else "")

    async def claim(self, body: dict[str, Any]) -> Reply | None:
        """Take a question for Claude if it's for the open session: see session.for_session."""
        session = self.session
        if session is None:
            return None
        text = str(body.get("request", "")).strip()
        if body.get("more"):
            verdict = True if session.focused else None
        else:
            verdict = for_session(session, text, self.ctx.projects.project_for(text))
        if verdict is False:
            self.unfocus("another project")
            return None
        if verdict is None and not (session.focused and not session.focus_lapsed()):
            return None
        self.focus("named" if verdict else "focused")
        if session.running and STATUS.search(text):
            return STILL_WORKING
        return self.queue(text, session.project, session.thread, random.choice(IN_SESSION))

    def queue(self, text: str, project: str | None, thread: int | None, ack: str) -> Reply:
        """Queue a turn and say so. One in the open session's project joins the session."""
        session = self.session if self.session is not None and self.session.project == project else None
        if session is not None and thread is None:
            thread = session.thread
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
            if session.resume_from is not None and not session.turns:
                self.sessions.save_start(job_id, session.resume_from, session.fork)
            session.turns.append(job_id)
            session.touch()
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
            session = self.session
            if session is not None and job["id"] in session.running:
                session.running.discard(job["id"])
                session.touch()
                if session.focused:
                    # Its answer is about to be said: conversation mode should still be listening after it
                    self.ctx.keep_talking()

    async def turn(self, job: Job) -> Outcome:
        job_id, project = job["id"], job["project"]
        resume, fork = self.resume_for(job)
        try:
            gw = self.ctx.gateway()
            text = job["request"]
            if resume is None and project:
                text = self.briefed(job, text, gw)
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
                                                    title=job["request"], branch=f"job-{job_id}", approvals=approvals):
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
        session = self.session
        if exchange is not None and session is not None and job_id in session.turns:
            session.exchanges.append((exchange, sent))
        if proposed and project:
            self.link_notes([(f"{project}/decisions/{proposed.removesuffix('.md')}", exchange, "the conversation")], job_id)
        self.log.info("job %d answered by Claude Code%s", job_id, ", resumed" if resume else "",
                      extra={"event": "claude_code_answered", "job": job_id, "project": project,
                             "resumed": resume is not None, "seconds": done.get("seconds"),
                             "cost_usd": done.get("cost_usd"), "turns": done.get("turns")})
        return Outcome(full, say, sent=sent, reply=f"SAY: {said}\n\n{kept}")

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

    def briefed(self, job: Job, request: str, gw: PrivacyGateway) -> str:
        """The first turn of a session, with what the notes say about its project before it: state.md,
        where the last session left off, and the decisions that match. The notes are redacted, so the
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
            given = session_notes.background(project, self.ctx.notes.state(project), latest, hits, recalled)
        except NotesError as err:
            self.log.warning("job %d goes without its notes: %s", job["id"], err,
                             extra={"event": "notes_error", "job": job["id"], "reason": str(err)})
            return request
        if given is None:
            return request
        self.log.info("briefed job %d from %s's notes", job["id"], project,
                      extra={"event": "briefed", "job": job["id"], "project": project, "decisions": len(hits),
                             "recalled": len(recalled)})
        return f"{gw.restore(given)}\n\n===\n\nThe request:\n\n{request}"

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
        in_session = self.session is not None and self.session.project == project
        return self.queue(text, project, thread, CONTINUED if thread is not None or in_session else STARTED)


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
    ctx.claim_questions(plugin.claim)
    return plugin