"""The plugin's side of the runner's HTTP API (see claude_runner.server)."""

import asyncio, json, time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, cast

import aiohttp

# How long the list of projects with folders is kept before it's asked for again
PROJECTS_SECONDS = 60
# Reading every repo's commits can take a while
COMMITS_SECONDS = 120


class RunnerUnavailable(Exception):
    """The runner couldn't be reached, or refused the request; the message is safe to log."""


class RunnerClient:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}
        self.session: aiohttp.ClientSession | None = None
        self.known: tuple[float, list[str], bool] | None = None  # when, projects, whether there's a default

    def http(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            # No overall limit: a turn can take many minutes, and the runner has its own cap
            self.session = aiohttp.ClientSession(headers=self.headers,
                                                 timeout=aiohttp.ClientTimeout(total=None, connect=5))
        return self.session

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()

    async def projects(self) -> tuple[list[str], bool]:
        """The projects the runner has folders for, and whether it takes a request in no project.
        Raises RunnerUnavailable."""
        if self.known and time.monotonic() - self.known[0] < PROJECTS_SECONDS:
            return self.known[1], self.known[2]
        try:
            async with asyncio.timeout(3):
                async with self.http().get(f"{self.url}/projects") as response:
                    if response.status != 200:
                        raise RunnerUnavailable(f"the runner answered {response.status}")
                    body = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise RunnerUnavailable(f"the runner can't be reached ({type(err).__name__})") from None
        projects = [p for p in body.get("projects", []) if isinstance(p, str)]
        default = body.get("default") is True
        self.known = (time.monotonic(), projects, default)
        return projects, default

    async def sessions(self, limit: int = 10) -> list[dict[str, Any]]:
        """The most recent Claude Code sessions the runner may continue, newest first, wherever they were
        started. Raises RunnerUnavailable."""
        try:
            async with asyncio.timeout(5):
                async with self.http().get(f"{self.url}/sessions", params={"limit": str(limit)}) as response:
                    if response.status != 200:
                        raise RunnerUnavailable(f"the runner answered {response.status}")
                    body = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise RunnerUnavailable(f"the runner can't be reached ({type(err).__name__})") from None
        found: Any = cast(dict[str, Any], body).get("sessions") if isinstance(body, dict) else None
        if not isinstance(found, list):
            return []
        items = cast(list[Any], found)
        return [cast(dict[str, Any], i) for i in items if isinstance(i, dict) and isinstance(cast(dict[str, Any], i).get("session"), str)]

    async def commits(self, since: datetime | None = None) -> list[dict[str, Any]]:
        """The commits in the projects' repos, or those committed since `since`, as the runner reads
        them (claude_runner.commits). Raises RunnerUnavailable."""
        try:
            async with asyncio.timeout(COMMITS_SECONDS):
                params = {"since": since.isoformat()} if since else {}
                async with self.http().get(f"{self.url}/commits", params=params) as response:
                    if response.status != 200:
                        raise RunnerUnavailable(f"the runner answered {response.status}")
                    body = await response.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise RunnerUnavailable(f"the runner can't be reached ({type(err).__name__})") from None
        found: Any = cast(dict[str, Any], body).get("commits") if isinstance(body, dict) else None
        if not isinstance(found, list):
            return []
        return [cast(dict[str, Any], c) for c in cast(list[Any], found) if isinstance(c, dict)]

    async def answer(self, question: str, answer: bool | None) -> bool:
        """Send the spoken answer to a turn's question. False if it wasn't waiting any more. Raises
        RunnerUnavailable."""
        try:
            async with asyncio.timeout(5):
                async with self.http().post(f"{self.url}/approvals/{question}", json={"answer": answer}) as response:
                    if response.status not in (200, 404):
                        raise RunnerUnavailable(f"the runner answered {response.status}")
                    return response.status == 200
        except (aiohttp.ClientError, TimeoutError) as err:
            raise RunnerUnavailable(f"the runner can't be reached ({type(err).__name__})") from None

    async def turn(self, prompt: str, project: str | None, resume: str | None,
                   schema: dict[str, Any] | None = None, fork: bool = False,
                   title: str | None = None, branch: str | None = None,
                   approvals: bool = False) -> AsyncIterator[dict[str, Any]]:
        """The turn's events, as the runner sends them. Raises RunnerUnavailable."""
        try:
            async with self.http().post(f"{self.url}/turns",
                                        json={"prompt": prompt, "project": project, "resume": resume,
                                              "schema": schema, "fork": fork, "title": title,
                                              "branch": branch, "approvals": approvals}) as response:
                if response.status != 200:
                    try:
                        reason = (await response.json()).get("error")
                    except (aiohttp.ClientError, ValueError):
                        reason = None
                    raise RunnerUnavailable(reason or f"the runner answered {response.status}")
                async for raw in response.content:
                    if raw.strip():
                        event = json.loads(raw)
                        if isinstance(event, dict):
                            yield event  # pyright: ignore[reportReturnType]
        except (aiohttp.ClientError, ValueError) as err:
            raise RunnerUnavailable(f"the runner can't be reached ({type(err).__name__})") from None