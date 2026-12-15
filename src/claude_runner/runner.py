"""Running a request through Claude Code: one turn of a session, new or resumed, in the project's
folders, with the config's tools and caps. Each turn gives events as it goes: the tools it uses (by
name only), questions that need a spoken yes, and, at the end, the answer with the session's id, so a
follow-up can resume it.

A session starts out only reading, in your own folders. In a project listed under `changes`, it's given a
tool, start_changes, for when something has to change: the runner makes it a worktree (see worktrees.py),
and once that part of the turn ends, carries the same session on in there, where it may edit and run
commands in Claude Code's sandbox. Its later turns go straight back to the worktree. Every tool call goes
through the rules in guard.py first.

What was asked and answered is never logged, only its shape: the project, how long it took, what it
cost and how it ended."""

import asyncio, contextlib, logging, os, secrets, shutil, time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ClaudeSDKError, HookMatcher,
                              ResultMessage, McpServerConfig, SDKSessionInfo, create_sdk_mcp_server, get_session_info,
                              list_sessions, rename_session, tool, ToolUseBlock)

from claude_runner.config import EDITING, MEMORY_TOOLS, PRIVATE, Config, ConfigError
from claude_runner.guard import Guard, Verdict
from claude_runner.usage import Usage
from claude_runner.worktrees import Worktree, WorktreeError, Worktrees

log = logging.getLogger("claude_runner")

# Added to Claude Code's own system prompt: how the answer is used. {may} is what the session may do
VOICE_TEMPLATE = """\
You are being asked by voice, through a household's dispatcher: a local assistant hands over requests \
that need real investigation, such as debugging, finding out why something happens, or planning. \
You can't control the house (lights, climate, music, timers); if that's what's asked, say it's one \
for the house. {may}

Your final message is read aloud and kept for reading later. Start it with a line beginning "SAY:" \
that answers in at most two short sentences of plain speech, with no markdown, lists, links, code or \
symbols that don't read aloud well, and the first sentence eight words or fewer. Spell out numbers, \
units and abbreviations the way a person says them. Then leave a blank line and give the full answer \
in Markdown, as long as it needs to be: what you found, the evidence, and what to do next.

If your answer settles a decision the household is likely to act on, end the final message with a \
line starting "MEMORY:" and a short title for it, then a few sentences saying what was decided and \
why, to stand alone when read later. Leave it out when nothing was settled."""

READS = "In this session you can read and search, but not change files."
MAY_START = """\
You can read and search, but not change files here. If what's asked needs something changed (a file, or a \
command that changes things), look into it first, then call start_changes, which gives you a git worktree of your own \
to do it in. Don't call it for a question."""
CHANGES = """\
You're in a git worktree of your own, {path}, on the branch {branch}, made for this session. You may edit \
files and run commands here freely; nothing outside it can be changed.
- Commands run in a sandbox with no network{domains}, and files git ignores (virtual environments, .env) are \
only in the user's own checkout, {repo}: run tools from there by their full path, and make sure they load \
this worktree's code.
- Commit your work to this branch: for this branch the user has asked for that, whatever their own instructions say \
about committing. Their instructions about how to write commits still hold. Run the repo's tests first, and say if they \
fail. Never push, switch branch or touch another one: the user reviews the branch and merges it.
- To run something on another machine, use ssh, scp or rsync as a whole command of its own, with the remote \
command in single quotes. As root or with sudo, the user is asked aloud, and hears the command and your \
description of it: keep the command short, one step at a time, and have the description say what it changes. \
If they say no, don't try another way round it.
- Never do anything that spends money.
- Say in the SAY: lines what you changed and that it's on a branch to review."""


def voice(may: str) -> str:
    return VOICE_TEMPLATE.replace("{may}", may)


VOICE = voice(READS)
START_TOOL = "mcp__changes__start_changes"
# What start_changes answers, and what the session is then carried on with
STARTED = "Your worktree is ready. Stop here: write one word, use no more tools, and you'll be carried on in it."
CARRY_ON = "You're in your worktree now. Carry on with what was asked, and finish with your final message as usual."
DIRTY = (" The user's own checkout has changes that aren't committed, so they aren't in the worktree: read them there with "
         "git diff if they matter, and say so in your answer.")

# How long a question waits for its yes, and how much longer its hook may take
ASK_SECONDS = 180
HOOK_SECONDS = 60 * 60
SAID_NO = "The user said no to this. Don't try it another way; carry on without it, and say it wasn't done."
NO_ANSWER = ("No one answered, so this wasn't run. Carry on without it, and say in your answer what still needs a yes, so the "
             "user can ask for it again.")
# Marks an approved command to run outside the sandbox: only the hook may put it there (see guard.py)
WRAPPER = '#!/bin/sh\nexec "$@"\n'


class RunnerError(Exception):
    """A turn that couldn't be done, with a message that's safe to log and speak."""


class Client(Protocol):
    """What it needs of ClaudeSDKClient."""
    async def connect(self) -> None: ...
    async def query(self, prompt: str) -> None: ...
    def receive_response(self) -> AsyncIterator[Any]: ...
    async def interrupt(self) -> None: ...
    async def disconnect(self) -> None: ...


def sdk_client(options: ClaudeAgentOptions) -> Client:
    return ClaudeSDKClient(options)


# A session changed this recently may be open in another window, so it's branched rather than added to
OPEN_SECONDS = 120
# What the runner titles a session it starts, so it's easy to find in `claude --resume` and editors
TITLE_PREFIX = "Voice: "
# What it titles one that only wrote another up, from its digest: nothing to carry on, so it isn't offered
WRITE_UP = "Write-up"
# Put before a prompt that carries on from another session, without rereading it
HANDED_OVER = """\
This carries on from an earlier Claude Code session, which had grown too expensive to reread. Here's what was asked \
and answered in it, from its transcript, without the work in between. Check anything you rely on.

{digest}

===

"""


class Saved(Protocol):
    """What it needs of Claude Code's saved sessions."""
    def list(self, limit: int) -> list[SDKSessionInfo]: ...
    def info(self, session: str) -> SDKSessionInfo | None: ...
    def rename(self, session: str, title: str, cwd: str) -> None: ...


class Store:
    """Claude Code's saved sessions (the CLI's, editors' and the runner's own), through the SDK; a
    fake one in tests."""

    def list(self, limit: int) -> list[SDKSessionInfo]:
        return list_sessions(limit=limit)

    def info(self, session: str) -> SDKSessionInfo | None:
        return get_session_info(session)

    def rename(self, session: str, title: str, cwd: str) -> None:
        rename_session(session, title, directory=cwd)


class End:
    """After a client's last message."""


@dataclass
class Turn:
    """One turn under way. `events` takes what the client says and the questions its hook asks; the time
    spent waiting for answers doesn't count towards `deadline`."""
    project: str | None
    branch: str | None
    approvals: bool
    deadline: float
    model: str | None = None
    effort: str | None = None
    after: str | None = None  # the session it takes over from, whose folder it runs in if it has no project
    worktree: Worktree | None = None
    events: asyncio.Queue[Any] = field(default_factory=asyncio.Queue[Any])
    cap: asyncio.Timeout | None = None
    asking: asyncio.Lock = field(default_factory=asyncio.Lock)


class Runner:
    """Runs turns, at most `config.concurrency` at once. `client` makes a client from its options, for
    tests."""

    def __init__(self, config: Config, client: Callable[[ClaudeAgentOptions], Client] = sdk_client,
                 store: Saved | None = None, usage: Usage | None = None):
        self.config = config
        self.client = client
        self.store: Saved = store or Store()
        self.slots = asyncio.Semaphore(config.concurrency)
        self.running = 0  # turns running now, for /metrics
        self.worktrees = Worktrees(config.worktrees)
        self.wrapper = os.path.join(config.worktrees, ".runner", "unsandboxed")
        self.usage = usage or Usage(os.path.dirname(self.wrapper))
        self.asked: dict[str, asyncio.Future[bool | None]] = {}  # questions waiting for an answer, by id

    def sessions(self, limit: int = 10) -> list[dict[str, Any]]:
        """The most recent sessions that may be continued, newest first: each one's id, title, the
        project its folder is in (or None), the folder's name, its git branch, when it last changed
        (Unix seconds), and whether it may be open elsewhere."""
        now = time.time()
        out: list[dict[str, Any]] = []
        for info in self.store.list(limit * 5):
            if info.custom_title == TITLE_PREFIX + WRITE_UP:
                continue
            project = self.worktrees.project_of(info.cwd)
            if project is None and not self.config.allows(info.cwd):
                continue
            modified = info.last_modified / 1000
            out.append({"session": info.session_id, "title": info.custom_title or info.summary,
                        "first_prompt": info.first_prompt, "project": project or self.config.project_of(info.cwd),
                        "folder": (info.cwd or "").rstrip("/").rsplit("/", 1)[-1], "branch": info.git_branch,
                        "modified": round(modified), "open": now - modified < OPEN_SECONDS})
            if len(out) == limit:
                break
        return out

    def where(self, project: str | None, resume: str | None) -> list[str]:
        """The folders a turn runs in: its project's, or for a session resumed without a project, the
        folder it ran in, which resuming needs. Raises ConfigError."""
        worktree = self.worktrees.get(resume)
        if worktree is not None:
            # Only the worktree: the project's other folders would be open to changes too
            return [worktree.cwd]
        if project is None and resume is not None:
            info = self.store.info(resume)
            if info is None or not info.cwd:
                raise ConfigError("there's no such session")
            if not self.config.allows(info.cwd):
                raise ConfigError("that session's folder isn't one the runner may work in")
            return [info.cwd]
        return self.config.folders(project)

    def options(self, project: str | None, resume: str | None, schema: dict[str, Any] | None = None,
                fork: bool = False, turn: Turn | None = None) -> ClaudeAgentOptions:
        """What a session starts with: in its worktree if `turn` has one, or else only reading. Raises
        ConfigError for a project with no folders, or a session that can't be resumed."""
        c = self.config
        worktree = turn.worktree if turn is not None else None
        where = [worktree.cwd] if worktree is not None else self.where(
            project, resume or (turn.after if turn is not None and project is None else None))
        servers: dict[str, McpServerConfig] = {}
        allowed = list(c.allowed_tools)
        if c.memory_token:
            servers["memory"] = {"type": "http", "url": c.memory_url, "headers": {"Authorization": f"Bearer {c.memory_token}"}}
            allowed += [name for name in MEMORY_TOOLS if name not in allowed]
        may = READS
        if turn is not None and worktree is None and turn.branch and schema is None and project in c.changes:
            servers["changes"] = self.start_changes(turn, where[0])
            allowed.append(START_TOOL)
            may = MAY_START
        private = os.path.expanduser(PRIVATE)
        refused = {*c.disallowed_tools, f"Read({PRIVATE}/**)"}
        options = ClaudeAgentOptions(
            cwd=where[0],
            add_dirs=list(where[1:]),
            resume=resume,
            fork_session=fork and resume is not None,
            model=(turn.model if turn is not None else None) or c.model,
            effort=(turn.effort if turn is not None else None) or c.effort,  # pyright: ignore[reportArgumentType]
            permission_mode="dontAsk",
            allowed_tools=allowed,
            mcp_servers=servers,
            setting_sources=c.setting_sources,  # pyright: ignore[reportArgumentType]
            max_budget_usd=c.budget_usd,
            output_format=None if schema is None else {"type": "json_schema", "schema": schema}
        )
        if worktree is not None:
            may = (CHANGES.replace("{path}", worktree.cwd).replace("{branch}", worktree.branch)
                   .replace("{repo}", worktree.repo)
                   .replace("{domains}", f" but {', '.join(c.domains)}" if c.domains else ""))
            options.sandbox = {"enabled": True, "failIfUnavailable": True, "autoAllowBashIfSandboxed": False,  # pyright: ignore[reportAttributeAccessIssue]
                               "allowUnsandboxedCommands": False, "excludedCommands": [f"{self.wrapper} *"],
                               "network": {"allowedDomains": list(c.domains), "strictAllowlist": True},
                               "filesystem": {"denyRead": [private] if os.path.isdir(private) else []}}
            # The key that signs your commits can't be read in the sandbox
            options.env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "commit.gpgsign", "GIT_CONFIG_VALUE_0": "false"}
        else:
            refused |= set(EDITING)  # refused here as well as by the hook
        options.disallowed_tools = sorted(refused)
        options.system_prompt = {"type": "preset", "preset": "claude_code", "append": voice(may)}
        if turn is not None:
            guard = Guard(worktree.path if worktree is not None else None,
                          c.projects.get(project or "", []), turn.approvals, c.blocked_hosts, [private], self.wrapper, project)
            # A hook that fails blocks the call, rather than leaving it to Claude Code's rules
            options.hooks = {"PreToolUse": [HookMatcher(hooks=[self.hook(turn, guard)], timeout=HOOK_SECONDS,
                                                        on_failure="block")]}
        return options

    def start_changes(self, turn: Turn, folder: str) -> McpServerConfig:
        """The server with the tool a session calls when something has to change."""
        @tool("start_changes", "Get a git worktree of your own to change files and run commands in, on a new branch the user "
              "reviews. Call it once you know something has to change.", {})
        async def start(given: dict[str, Any]) -> dict[str, Any]:
            try:
                if turn.worktree is None:
                    assert turn.project is not None and turn.branch is not None
                    if not shutil.which("bwrap") or not shutil.which("socat"):
                        raise WorktreeError("the sandbox needs bubblewrap and socat, which aren't installed")
                    turn.worktree = await self.worktrees.make(turn.project, folder, turn.branch)
            except (WorktreeError, OSError) as err:
                reason = str(err) if isinstance(err, WorktreeError) else type(err).__name__
                log.warning("couldn't make a worktree in %s: %s", turn.project, reason,
                            extra={"event": "worktree_failed", "project": turn.project, "reason": reason})
                return {"content": [{"type": "text", "text": f"Nothing can be changed: {reason}. Answer without it."}],
                        "is_error": True}
            return {"content": [{"type": "text", "text": STARTED}]}
        return create_sdk_mcp_server("changes", tools=[start])

    def hook(self, turn: Turn, guard: Guard) -> Any:
        """The PreToolUse hook: the guard's verdict on each call, asking for a yes where it says to."""
        async def check(given: Any, tool_use_id: str | None, context: Any) -> dict[str, Any]:
            name, asked_for = str(given["tool_name"]), dict(given["tool_input"])
            verdict = await guard.check(name, asked_for, str(given["cwd"]))
            if verdict.say == "ask":
                answer = await self.ask(turn, verdict.text)
                verdict = (Verdict("allow", "", verdict.wrapped) if answer is True
                           else Verdict("deny", SAID_NO if answer is False else NO_ANSWER))
            elif verdict.say == "deny":
                log.info("refused a %s call in %s", name, turn.project or "no project",
                         extra={"event": "call_refused", "tool": name, "project": turn.project})
            if verdict.say == "none":
                return {}
            out: dict[str, Any] = {"hookEventName": "PreToolUse", "permissionDecision": verdict.say}
            if verdict.say == "deny":
                out["permissionDecisionReason"] = verdict.text
            elif verdict.wrapped and turn.worktree is not None:
                out["updatedInput"] = {**asked_for, "command": f"{self.wrapper} {asked_for['command']}"}
            return {"hookSpecificOutput": out}
        return check

    async def ask(self, turn: Turn, question: str) -> bool | None:
        """Send a question to the dispatcher, as an "ask" event, and wait for answer(): True for yes, False
        for no, None for neither, or no answer in time. One at a time in a turn, whose clock stops."""
        async with turn.asking:
            loop = asyncio.get_running_loop()
            began = loop.time()
            key = secrets.token_hex(16)
            waiting = self.asked[key] = loop.create_future()
            self.recap(turn, None)
            answer: bool | None = None
            try:
                await turn.events.put({"event": "ask", "id": key, "question": question})
                with contextlib.suppress(TimeoutError):
                    answer = await asyncio.wait_for(waiting, ASK_SECONDS)
            finally:
                del self.asked[key]
                turn.deadline += loop.time() - began
                self.recap(turn, turn.deadline)
            log.info("asked for a yes in %s: %s", turn.project or "no project",
                     {True: "yes", False: "no", None: "no answer"}[answer],
                     extra={"event": "approval", "project": turn.project, "seconds": round(loop.time() - began, 1),
                            "answer": {True: "yes", False: "no", None: None}[answer]})
            return answer

    @staticmethod
    def recap(turn: Turn, when: float | None) -> None:
        if turn.cap is not None:
            with contextlib.suppress(RuntimeError):  # the turn has ended meanwhile
                turn.cap.reschedule(when)

    def answer(self, key: str, answer: bool | None) -> bool:
        """Answer a question by its id. False if it isn't waiting any more."""
        waiting = self.asked.get(key)
        if waiting is None or waiting.done():
            return False
        waiting.set_result(answer)
        return True

    def put_wrapper(self) -> None:
        os.makedirs(os.path.dirname(self.wrapper), exist_ok=True)
        with open(self.wrapper, "w", encoding="utf-8") as f:
            f.write(WRAPPER)
        os.chmod(self.wrapper, 0o755)

    async def turn(self, prompt: str, project: str | None, resume: str | None = None,
                   schema: dict[str, Any] | None = None, fork: bool = False, title: str | None = None,
                   branch: str | None = None, approvals: bool = False, model: str | None = None,
                   effort: str | None = None, after: str | None = None,
                   digest: bool = False) -> AsyncIterator[dict[str, Any]]:
        """One turn: yields {"event": "tool", "name": ...} for each tool used, {"event": "ask", "id": ...,
        "question": ...} for each call that needs a spoken yes, for answer(), then {"event": "done",
        "text": ..., "session": ..., "cost_usd": ..., "turns": ..., "seconds": ...}, with "changes" if the
        session has changed anything (see worktrees.Worktrees.changes). With `schema`, a JSON Schema, the
        answer is structured to it, as "structured" in the done event. `branch` names the branch for a
        session that starts changing things, which it can't without, and `approvals` has every edit and
        command there asked about. `model` and `effort` are the config's unless given.

        `after` is a session this new one takes over from: it carries on in that one's worktree, if it has
        one, and with `digest` is given its requests and answers first (see usage.Usage.digest). The done
        event has "usage", what the session has used of the subscription and will (see usage.Usage.report),
        or null if that can't be told. Raises RunnerError, and ConfigError for a project with no folders.
        Closing the generator (the dispatcher went away, or cancelled the job) stops the turn."""
        async with self.slots:
            self.running += 1
            try:
                turn = Turn(project, branch, approvals, asyncio.get_running_loop().time() + self.config.minutes * 60,
                            model, effort, after, self.worktrees.get(resume or after) if schema is None else None)
                if after is not None and digest:
                    said = await asyncio.to_thread(self.usage.digest, after)
                    if said is None:
                        raise RunnerError("the session to carry on from has no transcript")
                    prompt = HANDED_OVER.replace("{digest}", said) + prompt
                started = turn.worktree
                if started is not None:
                    self.put_wrapper()
                options = self.options(project, resume, schema, fork, turn)
                first: dict[str, Any] | None = None
                async for event in self.run(options, prompt, turn, resume, schema is not None):
                    if event["event"] != "done":
                        yield event
                        continue
                    first = event
                assert first is not None  # or run raised
                if schema is not None and after is not None:
                    self.title(first["session"], WRITE_UP, str(options.cwd))
                elif title and (resume is None or fork):
                    self.title(first["session"], title, str(options.cwd))
                worktree = turn.worktree
                if worktree is not None:
                    self.worktrees.keep(first["session"], worktree)
                if worktree is not None and started is None:
                    # It asked to change something: the same session carries on in its worktree
                    self.put_wrapper()
                    carry_on = CARRY_ON + (DIRTY if await self.worktrees.dirty(worktree) else "")
                    options = self.options(project, first["session"], None, False, turn)
                    async for event in self.run(options, carry_on, turn, first["session"], False):
                        if event["event"] != "done":
                            yield event
                            continue
                        self.worktrees.keep(event["session"], worktree)
                        first = {**event, "turns": first["turns"] + event["turns"],
                                 "seconds": round(first["seconds"] + event["seconds"], 1),
                                 "cost_usd": (first["cost_usd"] or 0) + (event["cost_usd"] or 0)}
                changes = await self.worktrees.changes(worktree) if worktree is not None else None
                usage = await self.report(first["session"], model, False) if schema is None else None
                yield {**first, "usage": usage, **({"changes": changes} if changes else {})}
            finally:
                self.running -= 1

    async def report(self, session: str, model: str | None, recent: bool) -> dict[str, Any] | None:
        """What a session has used and will (see usage.Usage.report). A failure is logged, and is None: it
        never costs an answer."""
        try:
            return await self.usage.report(session, model or self.config.model, recent)
        except Exception as err:
            log.warning("couldn't work out what a session has used: %s", type(err).__name__,
                        extra={"event": "usage_failed", "reason": type(err).__name__})
            return None

    async def run(self, options: ClaudeAgentOptions, prompt: str, turn: Turn,
                  resume: str | None, structured: bool) -> AsyncIterator[dict[str, Any]]:
        """One run of Claude Code in a turn. One that ends by starting changes needs no answer."""
        began = time.monotonic()
        project, had_worktree = turn.project, turn.worktree is not None
        log.info("started a turn in %s%s", project or "no project", ", resuming" if resume else "",
                 extra={"event": "turn_started", "project": project, "resumed": resume is not None})
        client = self.client(options)
        result: ResultMessage | None = None
        tools = 0
        turn.events = asyncio.Queue()
        pump: asyncio.Task[None] | None = None
        try:
            await client.connect()
            await client.query(prompt)
            pump = asyncio.create_task(self.pump(client, turn.events), name="claude-code-messages")
            async with asyncio.timeout_at(turn.deadline) as turn.cap:
                while not isinstance(message := await turn.events.get(), End):
                    if isinstance(message, Exception):
                        raise message
                    if isinstance(message, dict):
                        yield message  # a question, from ask()
                    elif isinstance(message, AssistantMessage):
                        for block in message.content:
                            if isinstance(block, ToolUseBlock):
                                tools += 1
                                yield {"event": "tool", "name": block.name}
                    elif isinstance(message, ResultMessage):
                        result = message
        except TimeoutError:
            await self.quietly(client.interrupt)
            self.failed(project, began, "timeout")
            raise RunnerError(f"it took longer than {self.config.minutes:g} minutes, so it was stopped") from None
        except ClaudeSDKError as err:
            self.failed(project, began, type(err).__name__)
            raise RunnerError(f"Claude Code failed ({type(err).__name__})") from None
        finally:
            turn.cap = None
            if pump is not None:
                pump.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pump
            await self.quietly(client.disconnect)
        if result is None:
            self.failed(project, began, "no_result")
            raise RunnerError("Claude Code ended without an answer")
        seconds = round(time.monotonic() - began, 1)
        fields = {"project": project, "seconds": seconds, "cost_usd": result.total_cost_usd,
                  "turns": result.num_turns, "tools": tools, "stop": result.subtype}
        answered = result.structured_output is not None if structured else bool((result.result or "").strip())
        starting = turn.worktree is not None and not had_worktree
        if result.is_error or not (answered or starting):
            log.warning("a turn in %s ended with %s after %.0f s", project or "no project", result.subtype, seconds,
                        extra={"event": "turn_failed", "reason": result.subtype, **fields})
            raise RunnerError(stopped(result.subtype))
        log.info("finished a turn in %s in %.0f s", project or "no project", seconds,
                 extra={"event": "turn_finished", **fields})
        yield {"event": "done", "text": result.result or "", "session": result.session_id,
               "cost_usd": result.total_cost_usd, "turns": result.num_turns, "seconds": seconds,
               **({"structured": result.structured_output} if structured else {})}

    @staticmethod
    async def pump(client: Client, events: asyncio.Queue[Any]) -> None:
        """Put what the client says in with the questions, so the turn hears both as they come."""
        try:
            async for message in client.receive_response():
                await events.put(message)
            await events.put(End())
        except Exception as err:
            await events.put(err)

    def title(self, session: str, title: str, cwd: str) -> None:
        """Title a session the runner started, so it's easy to find elsewhere. A failure is logged."""
        try:
            self.store.rename(session, TITLE_PREFIX + " ".join(title.split())[:70], cwd)
        except Exception as err:
            log.warning("couldn't title a session: %s", type(err).__name__,
                        extra={"event": "title_failed", "reason": type(err).__name__})

    def failed(self, project: str | None, began: float, reason: str) -> None:
        seconds = round(time.monotonic() - began, 1)
        log.warning("a turn in %s failed after %.0f s: %s", project or "no project", seconds, reason,
                    extra={"event": "turn_failed", "project": project, "seconds": seconds, "reason": reason})

    @staticmethod
    async def quietly(step: Callable[[], Any]) -> None:
        """Interrupting or disconnecting, which may fail once the CLI has gone; that's logged, not raised."""
        try:
            await step()
        except Exception as err:
            log.debug("cleaning up a turn failed: %s", type(err).__name__)


def stopped(subtype: str) -> str:
    """Why a turn ended without an answer, in words."""
    return {"error_max_budget_usd": "it reached its budget, so it was stopped",
            "error_max_turns": "it took too many steps, so it was stopped",
            "error_during_execution": "Claude Code failed while it worked"}.get(subtype, f"Claude Code stopped ({subtype})")