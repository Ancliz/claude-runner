"""A session that changes things: its worktree, the turns in it, and questions that need a spoken yes,
through a fake Claude Agent SDK client."""

import asyncio, functools, json, logging, os, shutil

import pytest
from aiohttp.test_utils import TestClient, TestServer

from claude_runner import guard, runner as module
from claude_runner.runner import CARRY_ON, DIRTY, NO_ANSWER, READS, SAID_NO, START_TOOL, Runner
from claude_runner.server import make_app
from claude_runner.worktrees import Worktrees
from fakes import TOKEN, FakeClient, FakeUsage, config, git, repo, result

ROOT = {"command": "ssh render-box 'reboot'", "description": "Restart it"}


@pytest.fixture(autouse=True)
def tools_there(monkeypatch):
    monkeypatch.setattr(module.shutil, "which", lambda name: f"/usr/bin/{name}")

    async def login(target, options):
        return guard.Login("root", "render-box.invalid")
    monkeypatch.setattr(module, "Guard", functools.partial(guard.Guard, resolve=login))


def made_by(tmp_path, *scripts, **changes):
    """A runner whose clients play `scripts` in turn, and the clients it made."""
    repo(tmp_path / "render-box", "one")
    made = []

    def client(options):
        made.append(FakeClient(options, list(scripts[len(made)])))
        return made[-1]
    return Runner(config(tmp_path, changes=["render-box"], **changes), client), made


async def play(runner, answer=None, **given):
    """One turn, answering each question with `answer`."""
    events = []
    async for event in runner.turn("fix it", "render-box", **{"branch": "job-12", **given}):
        events.append(event)
        if event["event"] == "ask":
            assert runner.answer(event["id"], answer)
    return events


async def start(client):
    assert not (await client.start_changes()).is_error


async def commit(client):
    folder = client.options.cwd
    with open(os.path.join(folder, "fix.txt"), "w") as f:
        f.write("fixed")
    with open(os.path.join(folder, "loose.txt"), "w") as f:
        f.write("not committed")
    git(folder, "add", "fix.txt")
    git(folder, "commit", "-q", "-m", "fix: it")


def test_a_session_that_changes_something_carries_on_in_its_own_worktree(tmp_path):
    runner, made = made_by(tmp_path, [start, result("ok")], [commit, result("SAY: Fixed.")], [result("SAY: Yes.")], [result("", structured={})])

    async def main():
        first = await play(runner)
        again = [e async for e in runner.turn("sure?", "render-box", "session-1", branch="job-13")]
        async for _ in runner.turn("sum up", "render-box", "session-1", {"type": "object"}):
            pass
        return first, again

    first, again = asyncio.run(main())
    tree = str(tmp_path / "worktrees" / "render-box" / "job-12")
    reading, changing, later, summing = [m.options for m in made]
    assert reading.cwd == str(tmp_path / "render-box") and START_TOOL in reading.allowed_tools
    assert "Edit" in reading.disallowed_tools and not reading.sandbox
    assert (changing.cwd, changing.resume, changing.add_dirs) == (tree, "session-1", [])
    assert "Edit" not in changing.disallowed_tools and START_TOOL not in changing.allowed_tools
    assert changing.sandbox["enabled"] and changing.sandbox["failIfUnavailable"] and not changing.sandbox["allowUnsandboxedCommands"]
    assert "claude/job-12" in changing.system_prompt["append"] and made[1].prompts == [CARRY_ON]
    assert later.cwd == tree and later.sandbox["enabled"]  # a later turn goes straight back
    assert summing.cwd == tree and "Edit" in summing.disallowed_tools  # the write-up only reads
    assert [e["event"] for e in first] == ["done"] and first[0]["text"] == "SAY: Fixed." and first[0]["turns"] == 6
    changes = first[0]["changes"]
    assert (changes["branch"], changes["commits"], changes["files"], changes["uncommitted"]) == ("claude/job-12", ["fix: it"], 2, True)
    assert again[0]["changes"] == changes
    # Your own checkout and branch are as they were
    assert not (tmp_path / "render-box" / "fix.txt").exists()


def test_only_listed_projects_can_start_changes(tmp_path):
    made = []
    runner = Runner(config(tmp_path), lambda o: made.append(FakeClient(o)) or made[-1])
    asyncio.run(play(runner))
    assert made[0].options.mcp_servers == {} and READS in made[0].options.system_prompt["append"]


def test_uncommitted_work_in_your_checkout_is_pointed_out(tmp_path):
    runner, made = made_by(tmp_path, [start, result("ok")], [result()])
    (tmp_path / "render-box" / "f0.txt").write_text("half done")
    asyncio.run(play(runner))
    assert made[1].prompts == [CARRY_ON + DIRTY]


def test_without_a_sandbox_or_a_repo_nothing_can_be_changed(tmp_path, monkeypatch):
    said = []

    async def refused(client):
        said.append(await client.start_changes())
    runner, made = made_by(tmp_path, [refused, result()], [refused, result()])
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    asyncio.run(play(runner))
    monkeypatch.setattr(module.shutil, "which", lambda name: name)
    shutil.rmtree(tmp_path / "render-box" / ".git")
    asyncio.run(play(runner))
    assert all(s.is_error for s in said) and len(made) == 2
    assert "bubblewrap" in said[0].content[0].text and "git repo" in said[1].content[0].text


def test_a_taken_branch_gets_a_number_and_a_removed_worktree_is_forgotten(tmp_path):
    repo(tmp_path / "r" , "one")
    (tmp_path / "r" / "app").mkdir()
    (tmp_path / "r" / "app" / "a.py").write_text("1")
    git(tmp_path / "r", "add", ".")
    git(tmp_path / "r", "commit", "-qm", "two")
    trees = Worktrees(str(tmp_path / "w"))

    async def main():
        return [await trees.make("x", str(tmp_path / "r" / "app"), "job-1") for _ in range(2)]
    first, second = asyncio.run(main())
    assert (first.branch, second.branch) == ("claude/job-1", "claude/job-1-2")
    assert first.cwd == os.path.join(first.path, "app")
    trees.keep("s", first)
    again = Worktrees(str(tmp_path / "w"))
    assert again.get("s") == first and again.project_of(first.cwd) == "x" and again.project_of("/elsewhere") is None
    shutil.rmtree(first.path)
    assert again.get("s") is None


@pytest.mark.parametrize("answer, decision, reason", [(True, "allow", None), (False, "deny", SAID_NO), (None, "deny", NO_ANSWER)])
def test_a_root_command_runs_only_on_a_yes(tmp_path, caplog, answer, decision, reason):
    caplog.set_level(logging.DEBUG)
    out = []

    async def ask(client):
        out.append(await client.call("Bash", ROOT))
    runner, _ = made_by(tmp_path, [start, result("ok")], [ask, result()])
    events = asyncio.run(play(runner, answer))
    assert [e["event"] for e in events] == ["ask", "done"] and "as root on render-box: reboot" in events[0]["question"]
    assert out[0]["permissionDecision"] == decision and out[0].get("permissionDecisionReason") == reason
    if answer:
        assert out[0]["updatedInput"] == {**ROOT, "command": f"{runner.wrapper} {ROOT['command']}"}
        assert os.access(runner.wrapper, os.X_OK)
    assert runner.asked == {} and "reboot" not in " ".join(r.getMessage() + str(vars(r)) for r in caplog.records)


def test_waiting_for_an_answer_doesn_t_use_up_the_turn(tmp_path, monkeypatch):
    out = []

    async def ask(client):
        out.append(await client.call("Bash", ROOT))
    runner, _ = made_by(tmp_path, [ask, result()], minutes=0.01)
    monkeypatch.setattr(module, "ASK_SECONDS", 1)

    async def main():
        return [e["event"] async for e in runner.turn("x", "render-box")]
    assert asyncio.run(main()) == ["ask", "done"]
    assert out[0]["permissionDecisionReason"] == NO_ANSWER


def test_answers_come_over_http(tmp_path):
    async def ask(client):
        await client.call("Bash", ROOT)
    runner, _ = made_by(tmp_path, [ask, result()])

    async def main():
        async with TestClient(TestServer(make_app(runner)), headers={"Authorization": f"Bearer {TOKEN}"}) as http:
            turn = await http.post("/turns", json={"prompt": "x", "project": "render-box", "branch": "job-1"})
            key = json.loads(await turn.content.readline())["id"]
            statuses = [(await http.post(f"/approvals/{k}", json=body, headers=h)).status for k, body, h in (
                (key, {"answer": "yes"}, {}), (key, {}, {}), (key, {"answer": True}, {"Authorization": "Bearer nope"}),
                ("nope", {"answer": True}, {}), (key, {"answer": True}, {}), (key, {"answer": True}, {}))]
            bad = [(await http.post("/turns", json={"prompt": "x", "project": "render-box", **b})).status
                   for b in ({"branch": "../x"}, {"approvals": "yes"})]
            await turn.read()
            return statuses, bad
    assert asyncio.run(main()) == ([400, 400, 401, 404, 200, 404], [400, 400])


def test_a_session_started_over_carries_on_in_the_same_worktree(tmp_path):
    runner, made = made_by(tmp_path, [start, result("ok", session="old")], [commit, result(session="old")],
                           [result(session="new")], [result(session="new")])
    asyncio.run(play(runner))
    FakeUsage.digests["old"] = "Asked: fix it"
    asyncio.run(play(runner, after="old", digest=True, model="sonnet", effort="high"))
    again = asyncio.run(play(runner, resume="new"))
    assert made[2].options.resume is None and made[2].options.cwd == made[1].options.cwd == made[3].options.cwd
    assert (made[2].options.model, made[2].options.effort) == ("sonnet", "high")
    assert "Asked: fix it" in made[2].prompts[0] and made[2].prompts[0].endswith("fix it")
    assert again[-1]["changes"]["branch"] == "claude/job-12"