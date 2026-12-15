"""The runner's HTTP API, for the dispatcher's claude_code plugin. Every request carries the shared
token as a bearer token, apart from /health and /metrics, which say nothing private.

    GET  /health   {"ok": true, "version": ..., "running": how many turns are running}
    GET  /metrics  the runner's state for Prometheus: its version, slots, turns running and projects.
                   What happened over time (turns, how long they took, what they cost) is in the logs
    GET  /projects {"projects": [...], "default": bool}: the projects that have folders
    GET  /sessions {"sessions": [...]}: the most recent Claude Code sessions that may be continued,
                   wherever they were started (?limit=, default 10; see runner.Runner.sessions)
    GET  /sessions/{id}/usage  {"usage": ...}: what a session has used of the subscription, and what its next
                   turn is likely to, with ?model= if it's changing (see usage.Usage.report), or null
    GET  /commits  {"commits": [...]}: every commit in the projects' repos, or with ?since= (an ISO
                   time) those committed since (see commits.commits)
    POST /turns    {"prompt": ..., "project": ... or null, "resume": session id or null,
                    "schema": a JSON Schema for a structured answer, or null,
                    "fork": true to branch the resumed session, "title": a title for a new one,
                    "branch": a name, like job-12, for the branch claude/job-12 if the session starts
                    changing things, which it can't without, "approvals": true to have every edit and
                    command there asked about, "model" and "effort": the config's if left out, "after": a
                    session id this new one takes over from, with its worktree, "digest": true to be given
                    that one's requests and answers first}
                   A session resumed without a project runs in the folder it ran in.
                   streams one JSON line per event (see runner.Runner.turn), ending with "done" or
                   {"event": "error", "message": ...}. Closing the connection stops the turn.
    POST /approvals/{id}  {"answer": true, false or null}: the spoken answer to an "ask" event's
                   question; 404 if it isn't waiting any more"""

import hmac, json, logging, re
from datetime import datetime
from typing import Any

from aiohttp import web

from claude_runner import VERSION
from claude_runner.commits import commits as read_commits
from claude_runner.config import EFFORTS, ConfigError
from claude_runner.runner import Runner, RunnerError
from claude_runner.worktrees import NAME

log = logging.getLogger("claude_runner")

RUNNER = web.AppKey("runner", Runner)
MODEL = re.compile(r"[a-z0-9][a-z0-9.\-]{0,60}(\[1m\])?")


@web.middleware
async def token_required(request: web.Request, handler: Any) -> web.StreamResponse:
    if request.path not in ("/health", "/metrics"):
        given = request.headers.get("Authorization", "")
        expected = f"Bearer {request.app[RUNNER].config.token}"
        if not hmac.compare_digest(given.encode(), expected.encode()):
            log.warning("refused a request without the token", extra={"event": "unauthorised", "path": request.path})
            return web.json_response({"error": "the token is missing or wrong"}, status=401)
    return await handler(request)


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "version": VERSION, "running": request.app[RUNNER].running})


async def projects(request: web.Request) -> web.Response:
    config = request.app[RUNNER].config
    return web.json_response({"projects": sorted(config.projects), "default": bool(config.default)})


def gauge(name: str, description: str, value: object, labels: str = "") -> list[str]:
    return [f"# HELP {name} {description}", f"# TYPE {name} gauge", f"{name}{labels} {value}"]


async def metrics(request: web.Request) -> web.Response:
    runner = request.app[RUNNER]
    lines = [
        *gauge("claude_runner_info", "The running version.", 1, f'{{version="{VERSION}"}}'),
        *gauge("claude_runner_slots", "Turns that can run at once (concurrency).", runner.config.concurrency),
        *gauge("claude_runner_turns_running", "Turns running now.", runner.running),
        *gauge("claude_runner_projects", "Projects with folders to work in.", len(runner.config.projects))
    ]
    return web.Response(text="\n".join(lines) + "\n", content_type="text/plain")


async def sessions(request: web.Request) -> web.Response:
    try:
        limit = max(1, min(50, int(request.query.get("limit", "10"))))
    except ValueError:
        return web.json_response({"error": "limit must be a number"}, status=400)
    return web.json_response({"sessions": request.app[RUNNER].sessions(limit)})


async def usage(request: web.Request) -> web.Response:
    model = request.query.get("model")
    if model is not None and not MODEL.fullmatch(model):
        return web.json_response({"error": "model must be a model's name"}, status=400)
    return web.json_response({"usage": await request.app[RUNNER].report(request.match_info["id"], model, True)})


async def commits(request: web.Request) -> web.Response:
    since = request.query.get("since")
    try:
        when = datetime.fromisoformat(since) if since else None
    except ValueError:
        return web.json_response({"error": "since must be an ISO time, like 2026-12-15T09:00"}, status=400)
    return web.json_response({"commits": await read_commits(request.app[RUNNER].config, when)})


def line(event: dict[str, Any]) -> bytes:
    return (json.dumps(event) + "\n").encode()


async def turns(request: web.Request) -> web.StreamResponse:
    try:
        body = await request.json()
    except ValueError:
        return web.json_response({"error": "the body must be JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "the body must be an object"}, status=400)
    prompt, project, resume = body.get("prompt"), body.get("project"), body.get("resume")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(prompt, str) or not prompt.strip():
        return web.json_response({"error": "prompt must be some text"}, status=400)
    if project is not None and not isinstance(project, str):
        return web.json_response({"error": "project must be a name or null"}, status=400)
    if resume is not None and not isinstance(resume, str):
        return web.json_response({"error": "resume must be a session id or null"}, status=400)
    schema = body.get("schema")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if schema is not None and not isinstance(schema, dict):
        return web.json_response({"error": "schema must be a JSON Schema object or null"}, status=400)
    fork, title = body.get("fork") is True, body.get("title")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if title is not None and not isinstance(title, str):
        return web.json_response({"error": "title must be text or null"}, status=400)
    branch, approvals = body.get("branch"), body.get("approvals", False)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if branch is not None and not (isinstance(branch, str) and NAME.fullmatch(branch)):
        return web.json_response({"error": "branch must be a name like job-12, or null"}, status=400)
    if not isinstance(approvals, bool):
        return web.json_response({"error": "approvals must be true or false"}, status=400)
    model, effort, after = body.get("model"), body.get("effort"), body.get("after")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if model is not None and not (isinstance(model, str) and MODEL.fullmatch(model)):
        return web.json_response({"error": "model must be a model's name or null"}, status=400)
    if effort is not None and effort not in EFFORTS:
        return web.json_response({"error": f"effort must be one of {', '.join(EFFORTS)}, or null"}, status=400)
    if after is not None and (not isinstance(after, str) or resume is not None):
        return web.json_response({"error": "after must be a session id or null, and not with resume"}, status=400)
    digest = body.get("digest") is True  # pyright: ignore[reportUnknownMemberType]
    runner = request.app[RUNNER]
    try:
        runner.where(project, resume or (after if project is None else None))  # pyright: ignore[reportUnknownArgumentType]
    except ConfigError as err:
        return web.json_response({"error": str(err)}, status=404)
    response = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
    await response.prepare(request)
    try:
        async for event in runner.turn(prompt, project, resume, schema, fork, title, branch, approvals, model,  # pyright: ignore[reportUnknownArgumentType]
                                       effort, after, digest):  # pyright: ignore[reportUnknownArgumentType]
            await response.write(line(event))
    except (RunnerError, ConfigError) as err:
        await response.write(line({"event": "error", "message": str(err)}))
    await response.write_eof()
    return response


async def approvals(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except ValueError:
        return web.json_response({"error": "the body must be JSON"}, status=400)
    answer = body.get("answer", "") if isinstance(body, dict) else ""  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if answer is not None and not isinstance(answer, bool):
        return web.json_response({"error": "answer must be true, false or null"}, status=400)
    if not request.app[RUNNER].answer(request.match_info["id"], answer):
        return web.json_response({"error": "that question isn't waiting for an answer"}, status=404)
    return web.json_response({"ok": True})


def make_app(runner: Runner) -> web.Application:
    app = web.Application(middlewares=[token_required])
    app[RUNNER] = runner
    app.router.add_get("/health", health)
    app.router.add_get("/metrics", metrics)
    app.router.add_get("/projects", projects)
    app.router.add_get("/sessions", sessions)
    app.router.add_get("/sessions/{id}/usage", usage)
    app.router.add_get("/commits", commits)
    app.router.add_post("/turns", turns)
    app.router.add_post("/approvals/{id}", approvals)
    return app