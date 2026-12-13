"""One turn through a fake Claude Agent SDK client: what Claude Code is started with, the events, and
how a turn that fails or runs over ends."""

import asyncio, logging

import pytest

from claude_runner.config import ConfigError
from claude_runner.runner import VOICE, Runner, RunnerError
from fakes import FakeClient, config, result


def turn(runner, prompt="why is the render box slow?", project="render-box", resume=None):
    async def main():
        return [event async for event in runner.turn(prompt, project, resume)]
    return asyncio.run(main())


def test_a_turn_runs_read_only_in_the_projects_folders(tmp_path):
    made = []
    runner = Runner(config(tmp_path), lambda options: made.append(FakeClient(options)) or made[-1])
    events = turn(runner, resume="session-0")
    assert events == [{"event": "tool", "name": "Bash"},
                      {"event": "done", "text": "SAY: The disk is full.\n\nThe render box's disk is at 99%.",
                       "session": "session-1", "cost_usd": 0.02, "turns": 3, "seconds": events[-1]["seconds"]}]
    client = made[0]
    o = client.options
    assert o.cwd == str(tmp_path / "render-box") and o.add_dirs == [str(tmp_path / "shared")]
    assert o.resume == "session-0"
    assert o.permission_mode == "dontAsk"
    assert "Edit" in o.disallowed_tools and "Write" in o.disallowed_tools
    assert o.system_prompt == {"type": "preset", "preset": "claude_code", "append": VOICE}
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