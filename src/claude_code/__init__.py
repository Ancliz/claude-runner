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

Claude Code works with the real names, which is the point of it, so only secrets and personal details
are taken out of what's sent. What goes in the notes (the day's conversation log and proposed
decisions) is fully redacted, as all notes are."""

import asyncio, json, os
from datetime import datetime
from typing import Any

from dispatcher.claude.answer import split_memory, split_say
from dispatcher.claude.prompt import dated
from dispatcher.jobs import Job, JobError
from dispatcher.jobs.kinds import Kind, Outcome
from dispatcher.notes import NotesError
from dispatcher.notes.conversations import write_exchange
from dispatcher.plugins import PluginError
from dispatcher.plugins.context import Context, Plugin
from dispatcher.privacy import PrivacyGatewayError
from dispatcher.voice.commands import Reply, carries_on
from dispatcher.voice.replies import LOCAL_NOTE, LOCAL_ONLY, spoken_list

from claude_code.runner_client import RunnerClient, RunnerUnavailable

KIND = "claude_code"

# A request this soon after Claude Code's last answer, in the same project, follows it up
FOLLOW_SECONDS = 30 * 60

# The longest a turn may take here, whatever the runner's own cap
TURN_MINUTES = float(os.environ.get("CLAUDE_CODE_MINUTES", "30"))

STARTED = "Okay, Claude Code is looking into it. I'll tell you when it's done."
CONTINUED = "Okay, I've passed that on to Claude Code. I'll tell you when it answers."
# Sent to the local model with the reply, never spoken
STARTED_NOTE = ("Claude Code has the request and will say its answer aloud by itself when it's done, which can "
                "take several minutes. Say only the speech above, then stop: no other tools.")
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
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.by_job, f)


class ClaudeCode(Plugin):
    def __init__(self, ctx: Context, runner: RunnerClient):
        self.ctx = ctx
        self.log = ctx.log
        self.runner = runner
        self.sessions = Sessions(ctx.data)

    async def stop(self) -> None:
        await self.runner.close()

    # The kind

    def check(self, text: str) -> list[str]:
        """Nothing is held for architecture, since Claude Code works with the real names; but a gateway
        that can't run raises, which refuses the job."""
        return self.ctx.gateway().redact(text, save=False, names=False).architecture

    def resume_for(self, job: Job) -> str | None:
        """The session of the latest earlier answer in the job's thread that came from Claude Code."""
        for earlier in reversed(self.ctx.jobs.earlier(job["id"])):
            if earlier["kind"] == KIND and (session := self.sessions.get(earlier["id"])):
                return session
        return None

    async def run(self, job: Job) -> Outcome:
        job_id, project = job["id"], job["project"]
        try:
            gw = self.ctx.gateway()
            prompt = gw.redact(job["request"], names=False).text
        except PrivacyGatewayError as err:
            raise JobError(str(err)) from None
        resume = self.resume_for(job)
        done: dict[str, Any] | None = None
        try:
            async with asyncio.timeout(TURN_MINUTES * 60):
                async for event in self.runner.turn(dated(prompt, datetime.now()), project, resume):
                    if event.get("event") == "done":
                        done = event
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
        if self.ctx.args.conversations:
            self.log_exchange(job, sent, said, kept, proposed)
        self.log.info("job %d answered by Claude Code%s", job_id, ", resumed" if resume else "",
                      extra={"event": "claude_code_answered", "job": job_id, "project": project,
                             "resumed": resume is not None, "seconds": done.get("seconds"),
                             "cost_usd": done.get("cost_usd"), "turns": done.get("turns")})
        return Outcome(full, say, sent=sent, reply=f"SAY: {said}\n\n{kept}")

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

    def log_exchange(self, job: Job, question: str, say: str, answer: str, proposed: str | None) -> None:
        """Add the exchange to the day's conversation log. All of it is already fully redacted."""
        try:
            write_exchange(self.ctx.notes, datetime.now(), job["thread"], job["project"], question, say, answer,
                           proposed)
        except NotesError as err:
            self.log.warning("couldn't log job %d's exchange: %s", job["id"], err,
                             extra={"event": "conversation_log_failed", "job": job["id"], "reason": str(err)})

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
        try:
            job_id, held = self.ctx.jobs.add(KIND, text, thread, project)
        except PrivacyGatewayError:
            return "I can't hand that to Claude Code right now: the privacy check isn't working, so nothing was sent."
        if held:
            return "Sorry, I couldn't hand that to Claude Code."
        self.log.info("handed job %d to Claude Code", job_id,
                      extra={"event": "claude_code_queued", "job": job_id, "project": project,
                             "follow_up": thread is not None})
        return (CONTINUED if thread is not None else STARTED), STARTED_NOTE


def setup(ctx: Context) -> Plugin:
    url, token = os.environ.get("CLAUDE_RUNNER_URL", ""), os.environ.get("CLAUDE_RUNNER_TOKEN", "")
    if not url or not token:
        raise PluginError("CLAUDE_RUNNER_URL and CLAUDE_RUNNER_TOKEN must both be set")
    plugin = ClaudeCode(ctx, RunnerClient(url, token))
    ctx.add_kind(KIND, Kind(plugin.run, check=plugin.check, announce=True))
    ctx.add_action(KIND, plugin.act)
    return plugin