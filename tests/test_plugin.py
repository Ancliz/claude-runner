"""The claude_code plugin, end to end: a real dispatcher hands a request to a real runner running a fake
Claude Code. What's sent keeps the real names but not the secrets; what goes in the notes is fully
redacted; a follow-up resumes the session. All names are made up."""

# pyright: reportOptionalSubscript=false

import socket

import pytest
from aiohttp import web

import claude_code
from claude_runner.runner import Runner
from claude_runner.server import make_app
from dispatcher.voice.replies import LOCAL_NOTE, LOCAL_ONLY
from fakes import TOKEN, FakeClient, config, result
from support import answer, run_dispatcher, until

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJyb2JpbiJ9.c2lnbmF0dXJlLWhlcmU"
ANSWER = ("SAY: Fileserver's disk is full.\n\nFileserver's cache filled its disk.\n\n"
          "MEMORY: Clear fileserver's cache weekly\nFileserver's cache fills its disk, so it's cleared every week.")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def runner_port(monkeypatch):
    port = free_port()
    monkeypatch.setenv("CLAUDE_RUNNER_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("CLAUDE_RUNNER_TOKEN", TOKEN)
    FakeClient.made.clear()
    return port


def notes(tmp_path):
    (tmp_path / "notes" / "render-box").mkdir(parents=True)
    (tmp_path / "notes" / "render-box" / "state.md").write_text("# Render box\n\nA box that renders.")


def with_runner(tmp_path, port, steps, client=None):
    """Run `steps(d, fake)` with the plugin loaded and the runner listening."""
    notes(tmp_path)

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  host:\n    - fileserver\n")
        app = web.AppRunner(make_app(Runner(config(tmp_path / "work"),
                                            client or (lambda o: FakeClient(o, [result(ANSWER)])))))
        await app.setup()
        await web.TCPSite(app, "127.0.0.1", port).start()
        try:
            return await steps(d, fake)
        finally:
            await app.cleanup()

    (tmp_path / "work").mkdir()
    return run_dispatcher(tmp_path, body, plugins=["claude_code"])


def test_a_request_goes_with_its_names_but_not_its_secrets(tmp_path, runner_port):
    async def steps(d, fake):
        reply = await answer(d, action="claude_code", request=f"Why is fileserver slow on the render box? Token {JWT}")
        job = d.jobs.latest()
        await until(lambda: d.jobs.get(job["id"])["status"] == "done")
        return reply, d.jobs.get(job["id"])

    reply, job = with_runner(tmp_path, runner_port, steps)
    assert reply == {"speech": claude_code.STARTED, "note": claude_code.STARTED_NOTE}
    assert job["kind"] == "claude_code" and job["project"] == "render-box"
    sent = FakeClient.made[0].prompts[0]
    assert "fileserver" in sent and JWT not in sent
    assert job["say"] == "Fileserver's disk is full."
    assert "cache filled its disk" in job["result"] and "Proposed as decision render-box/0001" in job["result"]
    # What's kept for a follow-up to Claude, and in the notes, is fully redacted
    assert "fileserver" not in job["sent"].lower() and "fileserver" not in job["reply"].lower()
    logs = list((tmp_path / "notes" / "render-box" / "conversations").glob("*.md"))
    decisions = list((tmp_path / "notes" / "render-box" / "decisions").glob("*.md"))
    assert len(logs) == 1 and len(decisions) == 1
    for path in (*logs, *decisions):
        text = path.read_text()
        assert "fileserver" not in text.lower() and JWT not in text and "<HOST-1>" in text


def test_a_follow_up_resumes_the_session(tmp_path, runner_port):
    async def steps(d, fake):
        await answer(d, action="claude_code", request="why is the render box slow?")
        first = d.jobs.latest()
        await until(lambda: d.jobs.get(first["id"])["status"] == "done")
        reply = await answer(d, action="claude_code", request="and what about its fans?")
        second = d.jobs.latest()
        await until(lambda: d.jobs.get(second["id"])["status"] == "done")
        return reply, d.jobs.get(first["id"]), d.jobs.get(second["id"])

    reply, first, second = with_runner(tmp_path, runner_port, steps)
    assert reply["speech"] == claude_code.CONTINUED
    assert second["thread"] == first["thread"] and second["project"] == "render-box"
    assert FakeClient.made[0].options.resume is None
    assert FakeClient.made[1].options.resume == "session-1"


def test_a_request_for_no_known_project_asks_which(tmp_path, runner_port):
    async def steps(d, fake):
        return await answer(d, action="claude_code", request="why is the kettle slow?")

    reply = with_runner(tmp_path, runner_port, steps)
    assert reply["speech"] == "Which project is that for? Claude Code works on render-box."


def test_a_named_project_is_used(tmp_path, runner_port):
    async def steps(d, fake):
        await answer(d, action="claude_code", request="why is it slow?", project="Render-Box")
        return d.jobs.latest()

    assert with_runner(tmp_path, runner_port, steps)["project"] == "render-box"


def test_a_failed_turn_fails_the_job(tmp_path, runner_port):
    async def steps(d, fake):
        await answer(d, action="claude_code", request="why is the render box slow?")
        job = d.jobs.latest()
        await until(lambda: d.jobs.get(job["id"])["status"] == "failed")
        return d.jobs.get(job["id"])

    job = with_runner(tmp_path, runner_port, steps,
                      lambda o: FakeClient(o, [result(subtype="error_max_budget_usd", is_error=True)]))
    assert "budget" in job["error"]


def test_without_the_runner_it_says_so(tmp_path, runner_port):
    notes(tmp_path)

    async def body(d, fake):
        return await answer(d, action="claude_code", request="why is the render box slow?")

    reply = run_dispatcher(tmp_path, body, plugins=["claude_code"])
    assert reply == {"speech": claude_code.UNREACHABLE, "note": claude_code.UNREACHABLE_NOTE}


def test_local_only_sends_nothing(tmp_path, runner_port):
    async def steps(d, fake):
        d.house.set_local_only(True)
        return await answer(d, action="claude_code", request="why is the render box slow?"), d.jobs.latest()

    reply, job = with_runner(tmp_path, runner_port, steps)
    assert reply == {"speech": LOCAL_ONLY, "note": LOCAL_NOTE} and job is None


def test_it_needs_the_runners_address_and_token(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_RUNNER_URL", raising=False)

    async def body(d, fake):
        return list(d.plugins.loaded)

    assert run_dispatcher(tmp_path, body, plugins=["claude_code"]) == []