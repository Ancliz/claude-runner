"""Running a request through Claude Code: one turn of a session, new or resumed, in the project's
folders, with the config's tools and caps. Each turn gives events as it goes: the tools it uses (by
name only) and, at the end, the answer with the session's id, so a follow-up can resume it.

What was asked and answered is never logged, only its shape: the project, how long it took, what it
cost and how it ended."""

import asyncio, logging, time
from collections.abc import AsyncIterator, Callable
from typing import Any, Protocol

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ClaudeSDKError, ResultMessage,
                              ToolUseBlock)

from claude_runner.config import EDITING, Config

log = logging.getLogger("claude_runner")

# Added to Claude Code's own system prompt: how the answer is used
VOICE = """\
You are being asked by voice, through a household's dispatcher: a local assistant hands over requests \
that need real investigation, such as debugging, finding out why something happens, or planning. \
You can't control the house (lights, climate, music, timers); if that's what's asked, say it's one \
for the house. In this session you can read and search, but not change files.

Your final message is read aloud and kept for reading later. Start it with a line beginning "SAY:" \
that answers in at most two short sentences of plain speech, with no markdown, lists, links, code or \
symbols that don't read aloud well, and the first sentence eight words or fewer. Spell out numbers, \
units and abbreviations the way a person says them. Then leave a blank line and give the full answer \
in Markdown, as long as it needs to be: what you found, the evidence, and what to do next.

If your answer settles a decision the household is likely to act on, end the final message with a \
line starting "MEMORY:" and a short title for it, then a few sentences saying what was decided and \
why, to stand alone when read later. Leave it out when nothing was settled."""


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


class Runner:
    """Runs turns, at most `config.concurrency` at once. `client` makes a client from its options, for
    tests."""

    def __init__(self, config: Config, client: Callable[[ClaudeAgentOptions], Client] = sdk_client):
        self.config = config
        self.client = client
        self.slots = asyncio.Semaphore(config.concurrency)
        self.running = 0  # turns running now, for /metrics

    def options(self, project: str | None, resume: str | None,
                schema: dict[str, Any] | None = None) -> ClaudeAgentOptions:
        """Raises ConfigError for a project with no folders."""
        c = self.config
        where = c.folders(project)
        return ClaudeAgentOptions(
            cwd=where[0],
            add_dirs=list(where[1:]),
            resume=resume,
            model=c.model,
            permission_mode="dontAsk",
            allowed_tools=list(c.allowed_tools),
            # Refused here as well as in the config, whatever made it
            disallowed_tools=sorted(set(c.disallowed_tools) | set(EDITING)),
            setting_sources=c.setting_sources,  # pyright: ignore[reportArgumentType]
            system_prompt={"type": "preset", "preset": "claude_code", "append": VOICE},
            max_budget_usd=c.budget_usd,
            output_format=None if schema is None else {"type": "json_schema", "schema": schema}
        )

    async def turn(self, prompt: str, project: str | None, resume: str | None = None,
                   schema: dict[str, Any] | None = None) -> AsyncIterator[dict[str, Any]]:
        """One turn: yields {"event": "tool", "name": ...} for each tool used, then {"event": "done",
        "text": ..., "session": ..., "cost_usd": ..., "turns": ..., "seconds": ...}. With `schema`, a
        JSON Schema, the answer is structured to it, as "structured" in the done event. Raises
        RunnerError, and ConfigError for a project with no folders. Closing the generator (the
        dispatcher went away, or cancelled the job) stops the turn."""
        options = self.options(project, resume, schema)
        async with self.slots:
            self.running += 1
            try:
                async for event in self.run(options, prompt, project, resume, schema is not None):
                    yield event
            finally:
                self.running -= 1

    async def run(self, options: ClaudeAgentOptions, prompt: str, project: str | None,
                  resume: str | None, structured: bool) -> AsyncIterator[dict[str, Any]]:
        """The turn itself, once it has a slot."""
        began = time.monotonic()
        log.info("started a turn in %s%s", project or "no project", ", resuming" if resume else "",
                 extra={"event": "turn_started", "project": project, "resumed": resume is not None})
        client = self.client(options)
        result: ResultMessage | None = None
        tools = 0
        try:
            await client.connect()
            await client.query(prompt)
            async with asyncio.timeout(self.config.minutes * 60):
                async for message in client.receive_response():
                    if isinstance(message, AssistantMessage):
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
            await self.quietly(client.disconnect)
        if result is None:
            self.failed(project, began, "no_result")
            raise RunnerError("Claude Code ended without an answer")
        seconds = round(time.monotonic() - began, 1)
        fields = {"project": project, "seconds": seconds, "cost_usd": result.total_cost_usd,
                  "turns": result.num_turns, "tools": tools, "stop": result.subtype}
        answered = result.structured_output is not None if structured else bool((result.result or "").strip())
        if result.is_error or not answered:
            log.warning("a turn in %s ended with %s after %.0f s", project or "no project", result.subtype, seconds,
                        extra={"event": "turn_failed", "reason": result.subtype, **fields})
            raise RunnerError(stopped(result.subtype))
        log.info("finished a turn in %s in %.0f s", project or "no project", seconds,
                 extra={"event": "turn_finished", **fields})
        yield {"event": "done", "text": result.result or "", "session": result.session_id,
               "cost_usd": result.total_cost_usd, "turns": result.num_turns, "seconds": seconds,
               **({"structured": result.structured_output} if structured else {})}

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