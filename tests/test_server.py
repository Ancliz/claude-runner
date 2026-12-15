"""The runner's HTTP API: the token, the checks on a request, and a turn streamed as JSON lines."""

import asyncio, json
from collections.abc import Callable
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

from claude_runner.runner import Runner
from claude_runner.server import make_app
from fakes import TOKEN, FakeClient, FakeStore, FakeUsage, config, result, saved, used

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def call(tmp_path, steps, client: Callable[[Any], FakeClient] = FakeClient):
    async def main():
        async with TestClient(TestServer(make_app(Runner(config(tmp_path), client)))) as http:
            return await steps(http)
    return asyncio.run(main())


def test_everything_but_health_needs_the_token(tmp_path):
    async def steps(http):
        health = await http.get("/health")
        without = await http.get("/projects")
        wrong = await http.post("/turns", json={"prompt": "hi"}, headers={"Authorization": "Bearer nope"})
        right = await http.get("/projects", headers=AUTH)
        return health.status, without.status, wrong.status, await right.json()

    health, without, wrong, projects = call(tmp_path, steps)
    assert (health, without, wrong) == (200, 401, 401)
    assert projects == {"projects": ["render-box"], "default": False}


def test_a_turn_is_streamed(tmp_path):
    async def steps(http):
        r = await http.post("/turns", json={"prompt": "why so slow?", "project": "render-box"}, headers=AUTH)
        return r.status, [json.loads(line) for line in (await r.text()).splitlines()]

    status, events = call(tmp_path, steps)
    assert status == 200
    assert [e["event"] for e in events] == ["tool", "done"]
    assert events[-1]["session"] == "session-1"


def test_a_failed_turn_ends_with_an_error_event(tmp_path):
    async def steps(http):
        r = await http.post("/turns", json={"prompt": "why?", "project": "render-box"}, headers=AUTH)
        return [json.loads(line) for line in (await r.text()).splitlines()]

    events = call(tmp_path, steps, lambda o: FakeClient(o, [result(subtype="error_max_budget_usd", is_error=True)]))
    assert events == [{"event": "error", "message": "it reached its budget, so it was stopped"}]


def test_bad_requests_are_refused(tmp_path):
    async def steps(http):
        out = []
        for body in ({"prompt": ""}, {"prompt": "hi", "project": 3}, {"prompt": "hi", "resume": 1}, [1],
                     {"prompt": "hi", "project": "homelab"}, {"prompt": "hi"}):
            r = await http.post("/turns", json=body, headers=AUTH)
            out.append(r.status)
        return out

    assert call(tmp_path, steps) == [400, 400, 400, 400, 404, 404]


def test_metrics_need_no_token_and_say_how_busy_it_is(tmp_path):
    async def steps(http):
        r = await http.get("/metrics")
        return r.status, await r.text()

    status, text = call(tmp_path, steps)
    assert status == 200
    assert "claude_runner_turns_running 0" in text and "claude_runner_slots 2" in text
    assert "claude_runner_projects 1" in text and "render-box" not in text


def test_sessions_are_listed(tmp_path):
    store = FakeStore([saved("a", str(tmp_path / "render-box"), "Fix the fans")])

    async def steps(http):
        r = await http.get("/sessions?limit=5", headers=AUTH)
        bad = await http.get("/sessions?limit=lots", headers=AUTH)
        return await r.json(), bad.status

    async def main():
        from aiohttp.test_utils import TestClient, TestServer
        async with TestClient(TestServer(make_app(Runner(config(tmp_path), FakeClient, store)))) as http:
            return await steps(http)

    listed, bad = asyncio.run(main())
    assert [s["session"] for s in listed["sessions"]] == ["a"] and bad == 400


def test_model_effort_and_taking_over_are_checked(tmp_path):
    async def steps(http):
        out = []
        for more in ({"model": "--flag"}, {"effort": "huge"}, {"after": 3}, {"after": "a", "resume": "b"},
                     {"model": "sonnet", "effort": "xhigh"}):
            r = await http.post("/turns", json={"prompt": "hi", "project": "render-box", **more}, headers=AUTH)
            out.append(r.status)
        return out

    assert call(tmp_path, steps) == [400, 400, 400, 400, 200]


def test_a_sessions_usage(tmp_path):
    async def steps(http):
        FakeUsage.reports["a"] = used(next=7)
        known, unknown, bad = [await http.get(f"/sessions/{p}", headers=AUTH) for p in ("a/usage", "b/usage", "a/usage?model=--x")]
        return (await known.json())["usage"]["next"]["five_hour"], await unknown.json(), bad.status

    assert call(tmp_path, steps) == (7, {"usage": None}, 400)