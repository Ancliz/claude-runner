"""One turn through a fake Claude Agent SDK client: what Claude Code is started with, the events, and
how a turn that fails or runs over ends."""

import asyncio, logging

import pytest

from claude_runner.config import MEMORY_TOOLS, ConfigError
from claude_runner.runner import VOICE, Runner, RunnerError
from fakes import FakeClient, FakeStore, FakeUsage, config, result, saved


def turn(runner, prompt="why is the render box slow?", project="render-box", resume=None, **more):
    async def main():
        return [event async for event in runner.turn(prompt, project, resume, **more)]
    return asyncio.run(main())


def test_a_turn_runs_read_only_in_the_projects_folders(tmp_path):
    made = []
    runner = Runner(config(tmp_path), lambda options: made.append(FakeClient(options)) or made[-1])
    events = turn(runner, resume="session-0")
    assert events == [{"event": "tool", "name": "Bash"},
                      {"event": "done", "text": "SAY: The disk is full.\n\nThe render box's disk is at 99%.",
                       "session": "session-1", "cost_usd": 0.02, "turns": 3, "seconds": events[-1]["seconds"], "usage": None}]
    client = made[0]
    o = client.options
    assert o.cwd == str(tmp_path / "render-box") and o.add_dirs == [str(tmp_path / "shared")]
    assert o.resume == "session-0"
    assert o.permission_mode == "dontAsk"
    assert "Edit" in o.disallowed_tools and "Write" in o.disallowed_tools
    assert o.system_prompt == {"type": "preset", "preset": "claude_code", "append": VOICE}
    assert o.mcp_servers == {} and not set(MEMORY_TOOLS) & set(o.allowed_tools)  # no memory without its token
    assert client.prompts == ["why is the render box slow?"]
    assert client.steps == ["connect", "disconnect"]


def test_an_unknown_project_is_refused_before_starting(tmp_path):
    made = []
    runner = Runner(config(tmp_path), lambda options: made.append(options) or FakeClient(options))
    with pytest.raises(ConfigError):
        turn(runner, project="homelab")
    assert made == []


@pytest.mark.parametrize("message, error", [
    (result(subtype="error_max_budget_usd", is_error=True, text=None), "budget"),
    (result(text="  "), "stopped"),
    (result(subtype="error_during_execution", is_error=True), "failed while it worked")
])
def test_a_turn_without_an_answer_fails(tmp_path, message, error, caplog):
    caplog.set_level(logging.INFO)
    made = []
    runner = Runner(config(tmp_path), lambda options: made.append(FakeClient(options, [message])) or made[-1])
    with pytest.raises(RunnerError, match=error):
        turn(runner)
    assert made[0].steps[-1] == "disconnect"
    assert any(getattr(r, "event", None) == "turn_failed" for r in caplog.records)


def test_a_turn_that_runs_over_is_interrupted(tmp_path):
    made = []
    runner = Runner(config(tmp_path, minutes=0.001), lambda options: made.append(FakeClient(options, [], hang=True)) or made[-1])
    with pytest.raises(RunnerError, match="longer than"):
        turn(runner)
    assert made[0].steps == ["connect", "interrupt", "disconnect"]


def test_nothing_asked_or_answered_is_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    runner = Runner(config(tmp_path), FakeClient)
    turn(runner, prompt="why is fileserver slow?")
    logged = " ".join(r.getMessage() + str(vars(r)) for r in caplog.records)
    assert "fileserver" not in logged and "disk is full" not in logged


def test_running_turns_are_counted(tmp_path):
    seen = []

    class Watching(FakeClient):
        async def query(self, prompt):
            seen.append(runner.running)
            await super().query(prompt)

    runner = Runner(config(tmp_path), Watching)
    turn(runner)
    assert seen == [1] and runner.running == 0

def test_a_turn_with_a_schema_answers_structured(tmp_path):
    made = []
    structured = {"title": "Disk"}
    runner = Runner(config(tmp_path), lambda o: made.append(FakeClient(o, [result(text="", structured=structured)])) or made[-1])

    async def main():
        return [e async for e in runner.turn("sum it up", "render-box", "session-1", {"type": "object"})]

    events = asyncio.run(main())
    assert made[0].options.output_format == {"type": "json_schema", "schema": {"type": "object"}}
    assert events[-1]["structured"] == structured


def test_a_turn_with_a_schema_and_no_structured_answer_fails(tmp_path):
    runner = Runner(config(tmp_path), lambda o: FakeClient(o, [result(text="prose instead")]))

    async def main():
        return [e async for e in runner.turn("sum it up", "render-box", None, {"type": "object"})]

    with pytest.raises(RunnerError):
        asyncio.run(main())


# Sessions started elsewhere


def test_sessions_that_may_be_continued_are_listed_with_their_project(tmp_path):
    c = config(tmp_path, external=[str(tmp_path / "scratch")])
    (tmp_path / "scratch").mkdir()
    store = FakeStore([saved("a", str(tmp_path / "render-box" / "src"), "Fix the fans", minutes_ago=1),
                       saved("b", "/somewhere/else", "Not allowed"),
                       saved("c", str(tmp_path / "scratch"), "Try a thing")])
    listed = Runner(c, FakeClient, store).sessions(10)
    assert [(s["session"], s["project"], s["folder"], s["open"]) for s in listed] == [
        ("a", "render-box", "src", True), ("c", None, "scratch", False)]


def test_a_session_resumed_without_a_project_runs_in_its_own_folder(tmp_path):
    store = FakeStore([saved("cli-1", str(tmp_path / "render-box"), "Fix the fans")])
    made = []
    runner = Runner(config(tmp_path), lambda o: made.append(FakeClient(o)) or made[-1], store)

    async def main(resume, fork):
        return [e async for e in runner.turn("and now?", None, resume, fork=fork, title="and now?")]

    asyncio.run(main("cli-1", False))
    asyncio.run(main("cli-1", True))
    assert made[0].options.cwd == str(tmp_path / "render-box") and made[0].options.resume == "cli-1"
    assert not made[0].options.fork_session and made[1].options.fork_session
    # Only a session the runner started, or a branch, is titled: one picked up keeps its own
    assert store.renamed == [("session-1", "Voice: and now?", str(tmp_path / "render-box"))]
    with pytest.raises(ConfigError, match="no such session"):
        runner.where(None, "missing")
    store.saved.append(saved("far", "/somewhere/else", "x"))
    with pytest.raises(ConfigError, match="isn't one the runner may work in"):
        runner.where(None, "far")


def test_a_new_session_is_titled(tmp_path):
    store = FakeStore()
    runner = Runner(config(tmp_path), FakeClient, store)

    async def main():
        return [e async for e in runner.turn("x", "render-box", title="why   is it slow?")]

    asyncio.run(main())
    assert store.renamed == [("session-1", "Voice: why is it slow?", str(tmp_path / "render-box"))]


def test_with_the_memory_s_token_a_session_has_the_memory_and_its_tools(tmp_path):
    made = []
    runner = Runner(config(tmp_path, memory_token="memory-token"), lambda options: made.append(FakeClient(options)) or made[-1])
    turn(runner)
    o = made[0].options
    assert o.mcp_servers == {"memory": {"type": "http", "url": "http://127.0.0.1:11437/mcp",
                                        "headers": {"Authorization": "Bearer memory-token"}}}
    assert o.allowed_tools[-5:] == MEMORY_TOOLS and len(set(o.allowed_tools)) == len(o.allowed_tools)


def test_a_session_that_only_wrote_another_up_is_not_offered(tmp_path):
    store = FakeStore([saved("a", str(tmp_path / "render-box"), "Fix the fans")])
    runner = Runner(config(tmp_path), FakeClient, store)
    FakeUsage.digests["old"] = "Asked: why?"
    runner.client = lambda options: FakeClient(options, [result(text="", structured={"title": "x"}, session="sum")])
    turn(runner, after="old", digest=True, schema={"type": "object"})
    [(session, title, _)] = store.renamed
    assert session == "sum"
    info = saved("sum", str(tmp_path / "render-box"), "x")
    info.custom_title = title
    store.saved.insert(0, info)
    assert [s["session"] for s in runner.sessions()] == ["a"]