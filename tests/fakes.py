"""A fake Claude Agent SDK client, and a config, for the tests. All names are made up."""

import asyncio, subprocess
from typing import Any

import time

from claude_agent_sdk import AssistantMessage, ResultMessage, SDKSessionInfo, TextBlock, ToolUseBlock

from mcp.types import CallToolRequestParams

from claude_runner.config import Config

TOKEN = "runner-token"


def config(tmp_path, **changes: Any) -> Config:
    (tmp_path / "render-box").mkdir(exist_ok=True)
    (tmp_path / "shared").mkdir(exist_ok=True)
    fields: dict[str, Any] = {"token": TOKEN,
                              "projects": {"render-box": [str(tmp_path / "render-box"), str(tmp_path / "shared")]},
                              "minutes": 1, "worktrees": str(tmp_path / "worktrees")}
    return Config(**{**fields, **changes})


def result(text: str | None = "SAY: The disk is full.\n\nThe render box's disk is at 99%.", subtype: str = "success",
           is_error: bool = False, session: str = "session-1", structured: Any = None) -> ResultMessage:
    return ResultMessage(subtype=subtype, duration_ms=1200, duration_api_ms=1000, is_error=is_error, num_turns=3,
                         session_id=session, total_cost_usd=0.02, result=text, structured_output=structured)


class FakeClient:
    """Records what it's given, and answers with `messages`. `hang` makes it wait forever."""
    made: list["FakeClient"] = []

    def __init__(self, options: Any, messages: list[Any] | None = None, hang: bool = False):
        self.options = options
        self.messages = messages if messages is not None else [
            AssistantMessage(content=[TextBlock("Looking."), ToolUseBlock("1", "Bash", {"command": "df -h"})],
                             model="claude-opus-5-5"),
            result()]
        self.hang = hang
        self.prompts: list[str] = []
        self.steps: list[str] = []
        FakeClient.made.append(self)

    async def connect(self) -> None:
        self.steps.append("connect")

    async def query(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self):
        message: Any
        for message in self.messages:
            if callable(message):  # a step: what Claude Code does between messages, such as a tool call
                step: Any = message
                await step(self)
                continue
            yield message
        if self.hang:
            await asyncio.Event().wait()

    async def call(self, name: str, given: dict[str, Any]) -> dict[str, Any]:
        """Make a tool call as Claude Code would, through the PreToolUse hook; returns its output."""
        hook = self.options.hooks["PreToolUse"][0].hooks[0]
        out = await hook({"tool_name": name, "tool_input": given, "cwd": self.options.cwd}, "1", {})
        return out.get("hookSpecificOutput", {})

    async def start_changes(self) -> Any:
        """Call the runner's own start_changes tool."""
        server = self.options.mcp_servers["changes"]["instance"]
        return await server.get_request_handler("tools/call").handler(
            None, CallToolRequestParams(name="start_changes", arguments={}))

    async def interrupt(self) -> None:
        self.steps.append("interrupt")

    async def disconnect(self) -> None:
        self.steps.append("disconnect")


def saved(session: str, cwd: str, title: str, minutes_ago: float = 60, first_prompt: str | None = None) -> SDKSessionInfo:
    """A session as Claude Code saved it."""
    return SDKSessionInfo(session_id=session, summary=title, last_modified=int((time.time() - minutes_ago * 60) * 1000),
                          custom_title=None, first_prompt=first_prompt or title, git_branch="main", cwd=cwd)


class FakeStore:
    """Claude Code's saved sessions, newest first, and the titles the runner gives."""

    def __init__(self, sessions: list[SDKSessionInfo] | None = None):
        self.saved = sessions or []
        self.renamed: list[tuple[str, str, str]] = []

    def list(self, limit: int) -> list[SDKSessionInfo]:
        return self.saved[:limit]

    def info(self, session: str) -> SDKSessionInfo | None:
        return next((s for s in self.saved if s.session_id == session), None)

    def rename(self, session: str, title: str, cwd: str) -> None:
        self.renamed.append((session, title, cwd))


class FakeUsage:
    """What each session has used, by its id: nothing known, unless a test says."""
    reports: dict[str, Any] = {}
    digests: dict[str, str] = {}

    def __init__(self, folder: str):
        FakeUsage.reports, FakeUsage.digests = {}, {}

    async def report(self, session: str, model: str | None = None, recent: bool = True) -> dict[str, Any] | None:
        return FakeUsage.reports.get(session)

    def digest(self, session: str) -> str | None:
        return FakeUsage.digests.get(session)


def used(next=1.0, context=50_000, cold=False, so_far=2.0, why=None) -> dict[str, Any]:
    """A report, with the week's shares a tenth of the five hours'."""
    def both(value: float) -> dict[str, float]:
        return {"five_hour": value, "seven_day": round(value / 10, 1)}
    return {"context": context, "cold": cold, "why": why or ("expired" if cold else None), "used": both(so_far),
            "next": both(next), "later": both(next + 5), "now": both(40.0)}


def git(folder, *args, when=None):
    env = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid", "GIT_COMMITTER_NAME": "Test",
           "GIT_COMMITTER_EMAIL": "test@example.invalid", "PATH": "/usr/bin:/bin", "HOME": str(folder)}
    if when:
        env |= {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True, env=env)


def repo(folder, *messages, when=None):
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "-q", "-b", "main")
    for i, message in enumerate(messages):
        (folder / f"f{i}.txt").write_text(message)
        git(folder, "add", ".")
        git(folder, "commit", "-q", "-m", message, when=when)