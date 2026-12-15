"""A session that changes things, by voice: a question is asked aloud on the satellite, the answer goes back
to the runner, and the answer says where to review the changes. All names are made up."""

import asyncio, functools, logging

import pytest
from aiohttp import web

import claude_code
from claude_runner import guard, runner as module
from claude_runner.runner import NO_ANSWER, SAID_NO, Runner
from claude_runner.server import make_app
from fakes import FakeClient, config, git, repo, result
from support import answer, run_dispatcher, until
from test_plugin import notes, runner_port

__all__ = ["runner_port"]
SATELLITE = "assist_satellite.study"


def run(tmp_path, port, monkeypatch, heard, satellite=True, states=None):
    """One request that starts changes, commits, and tries a root command; returns the job, the hook's
    output for the command, and what Home Assistant was asked to do."""
    async def login(target, options):
        return guard.Login("root", "fileserver.invalid")
    monkeypatch.setattr(module, "Guard", functools.partial(guard.Guard, resolve=login))
    monkeypatch.setattr(module.shutil, "which", lambda name: name)
    notes(tmp_path)
    (tmp_path / "work").mkdir()
    repo(tmp_path / "work" / "render-box", "one")
    out = []

    async def start(client):
        await client.start_changes()

    async def work(client):
        git(client.options.cwd, "commit", "-q", "--allow-empty", "-m", "fix: fileserver's cache")
        out.append(await client.call("Bash", {"command": "ssh fileserver 'systemctl restart cache'"}))
        out.append(await client.call("Edit", {"file_path": "a.txt"}))
    scripts = [[start, result("ok")], [work, result("SAY: Fixed it.\n\nIt's fixed.")]]

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  host:\n    - fileserver\n")
        fake.answer = heard
        app = web.AppRunner(make_app(Runner(config(tmp_path / "work", changes=["render-box"]),
                                            lambda o: FakeClient(o, scripts.pop(0)))))
        await app.setup()
        await web.TCPSite(app, "127.0.0.1", port).start()
        try:
            await until(lambda: d.house.connected)
            if satellite:
                await fake.wake(SATELLITE)
                await until(lambda: d.jobs.recall("last_satellite") == SATELLITE)
                await fake.change(SATELLITE, "idle")
            await answer(d, action="claude_code", request="fix the render box's cache")
            job = d.jobs.latest()
            await until(lambda: d.jobs.get(job["id"])["status"] in ("done", "failed"))
            return d.jobs.get(job["id"]), out, [(s, data) for domain, s, data in fake.calls if domain == "assist_satellite"]
        finally:
            await app.cleanup()
    return run_dispatcher(tmp_path, body, plugins=["claude_code"], states=states)


@pytest.mark.parametrize("heard, decision, reason, said", [
    ("yes", "allow", None, claude_code.WENT_AHEAD), ("no", "deny", SAID_NO, claude_code.SAID_NO),
    (None, "deny", NO_ANSWER, claude_code.NOT_HEARD)
])
def test_a_root_command_is_asked_aloud(tmp_path, runner_port, monkeypatch, caplog, heard, decision, reason, said):
    caplog.set_level(logging.DEBUG)
    job, out, calls = run(tmp_path, runner_port, monkeypatch, heard)
    asked = [data for service, data in calls if service == "ask_question"]
    assert len(asked) == 1 and asked[0]["entity_id"] == SATELLITE  # the edit isn't asked about
    assert "as root on fileserver: systemctl restart cache." in asked[0]["question"]
    assert (out[0]["permissionDecision"], out[0].get("permissionDecisionReason")) == (decision, reason)
    assert out[1]["permissionDecision"] == "allow"
    assert said in [data["message"] for service, data in calls if service == "announce"]
    # The answer says where to look, and what's kept in the notes has no real names
    assert job["say"] == "Fixed it."
    assert f"branch `claude/job-{job['id']}`" in job["result"] and "- fix: fileserver's cache" in job["result"]
    assert "fileserver" not in job["reply"] and "systemctl restart" not in " ".join(r.getMessage() for r in caplog.records)


def test_without_a_satellite_nothing_risky_runs(tmp_path, runner_port, monkeypatch):
    job, out, calls = run(tmp_path, runner_port, monkeypatch, "yes", satellite=False)
    assert job["status"] == "done" and out[0]["permissionDecisionReason"] == NO_ANSWER
    assert not [c for c in calls if c[0] == "ask_question"]


def test_with_approvals_on_edits_are_asked_too(tmp_path, runner_port, monkeypatch):
    _, out, calls = run(tmp_path, runner_port, monkeypatch, "yes", states={claude_code.APPROVALS: "on"})
    asked = [data["question"] for service, data in calls if service == "ask_question"]
    assert len(asked) == 2 and "change a.txt in render box" in asked[1]
    assert [o["permissionDecision"] for o in out] == ["allow", "allow"]