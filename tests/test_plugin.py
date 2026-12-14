"""The claude_code plugin, end to end: a real dispatcher hands a request to a real runner running a fake
Claude Code. What's sent keeps the real names but not the secrets; what goes in the notes is fully
redacted; a follow-up resumes the session. All names are made up."""

# pyright: reportOptionalSubscript=false

import asyncio, logging, re, socket
from datetime import datetime

import pytest
from aiohttp import web

import claude_code
from claude_runner.runner import Runner
from claude_runner.server import make_app
from dispatcher.notes.conversations import write_exchange
from dispatcher.voice.replies import LOCAL_NOTE, LOCAL_ONLY
from fake_embedder import FakeEmbedder
from fakes import TOKEN, FakeClient, config, repo, result, saved
from support import answer, run_dispatcher, say, until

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

# Sessions (step 22b)

def plugin_of(d):
    return d.plugins.loaded["claude_code"]


def garden(tmp_path):
    (tmp_path / "notes" / "garden").mkdir(parents=True, exist_ok=True)
    (tmp_path / "notes" / "garden" / "state.md").write_text("# Garden\n\nRaised beds and watering.")


async def finished(d, job_id):
    await until(lambda: d.jobs.get(job_id)["status"] in ("done", "failed"))
    return d.jobs.get(job_id)


def test_a_session_takes_plain_questions_while_focused_and_resumes_each_turn(tmp_path, runner_port):
    async def steps(d, fake):
        talked = []

        async def start_talking():
            talked.append(True)

        plugin_of(d).ctx.start_talking = start_talking
        opened = await say(d, action="claude_code_session", project="render box")
        first = await answer(d, action="ask", request="why is it slow?")
        second = await answer(d, action="ask", request="and what about the fans?")
        jobs = [j for j in d.jobs.recent(10) if j["kind"] == "claude_code"]
        done = [await finished(d, j["id"]) for j in sorted(jobs, key=lambda j: j["id"])]
        return opened, first, second, done, talked

    opened, first, second, done, talked = with_runner(tmp_path, runner_port, steps)
    assert opened == "Okay, Claude Code is on render box. What are we looking at?" and talked == [True]
    assert first["speech"] in claude_code.IN_SESSION and first["note"] == claude_code.STARTED_NOTE
    assert second["speech"] in claude_code.IN_SESSION
    assert [j["status"] for j in done] == ["done", "done"]
    assert done[0]["thread"] == done[1]["thread"] and done[0]["project"] == "render-box"
    # The second waited for the first, and resumed its session
    assert [c.options.resume for c in FakeClient.made] == [None, "session-1"]


def test_conversation_mode_alone_never_focuses_a_session(tmp_path, runner_port):
    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        left = await say(d, action="claude_code_leave")
        await say(d, action="ask", request="what's the tallest mountain?")
        unfocused = d.jobs.latest()
        await say(d, action="ask", request="where are we at?")
        refocused = d.jobs.latest()
        return left, unfocused, refocused, plugin_of(d).session.focused

    left, unfocused, refocused, focused = with_runner(tmp_path, runner_port, steps)
    assert left.startswith("Okay, I've left Claude Code to it.")
    assert unfocused["kind"] == "quick"
    assert refocused["kind"] == "claude_code" and focused


def test_naming_another_project_takes_the_focus_away(tmp_path, runner_port):
    garden(tmp_path)

    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="plan the garden beds")
        other = d.jobs.latest()
        await say(d, action="ask", request="and what about the fans?")
        after = d.jobs.latest()
        await say(d, action="ask", request="back to the render box, what about the fans?")
        named = d.jobs.latest()
        return other, after, named

    other, after, named = with_runner(tmp_path, runner_port, steps)
    assert other["kind"] == "quick" and other["project"] == "garden"
    assert after["kind"] == "quick"
    assert named["kind"] == "claude_code" and named["project"] == "render-box"


def test_asking_how_it_is_going_while_it_works_says_so(tmp_path, runner_port):
    gate = asyncio.Event()

    class Slow(FakeClient):
        async def receive_response(self):
            await gate.wait()
            async for message in super().receive_response():
                yield message

    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="why is it slow?")
        status = await say(d, action="ask", request="where are we at?")
        count = len([j for j in d.jobs.recent(10) if j["kind"] == "claude_code"])
        gate.set()
        await finished(d, d.jobs.latest()["id"])
        return status, count

    status, count = with_runner(tmp_path, runner_port, steps, Slow)
    assert status == claude_code.STILL_WORKING and count == 1


def test_closing_ends_the_session(tmp_path, runner_port, caplog):
    caplog.set_level(logging.INFO)

    async def steps(d, fake):
        none = await say(d, action="claude_code_done")
        await say(d, action="claude_code_session", project="render-box")
        closed = await say(d, action="claude_code_done")
        await say(d, action="ask", request="where are we at?")
        return none, closed, d.jobs.latest(), plugin_of(d).session

    none, closed, job, session = with_runner(tmp_path, runner_port, steps)
    assert none == claude_code.NO_SESSION and closed == "Okay, I've closed the Claude Code session."
    assert job["kind"] == "quick" and session is None
    events = [getattr(r, "event", None) for r in caplog.records]
    assert "session_opened" in events and "session_closed" in events


def test_a_session_needs_a_project_the_runner_has(tmp_path, runner_port):
    async def steps(d, fake):
        return await say(d, action="claude_code_session", project="garden"), plugin_of(d).session

    reply, session = with_runner(tmp_path, runner_port, steps)
    assert reply == "Which project? Claude Code works on render-box." and session is None


# What a session leaves in the notes (step 22c)

SUMMARY = {
    "title": "Fileserver's full disk",
    "goal": "Find out why fileserver is slow.",
    "findings": ["Fileserver's cache filled its disk.", "  "],
    "decisions": [{"title": "Clear fileserver's cache weekly", "body": "It fills the disk otherwise."}],
    "open_threads": ["Whether fileserver's fans are loud."],
    "next_step": "Add the weekly clear to fileserver's timers.",
    "state": "# Render box\n\nFileserver's cache is cleared weekly."
}


class Summing(FakeClient):
    """Answers a turn, or with a schema, sums the session up as `summary`."""
    summary = SUMMARY

    def __init__(self, options):
        if options.output_format:
            super().__init__(options, [result(text="", structured=self.summary, session="session-1")])
        else:
            super().__init__(options, [result(ANSWER)])


def test_a_closed_session_is_written_up_in_the_notes(tmp_path, runner_port):
    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="why is fileserver slow?")
        await finished(d, d.jobs.latest()["id"])
        repo(tmp_path / "work" / "render-box", "Clear fileserver's cache weekly")  # while it's open
        closed = await say(d, action="claude_code_done")
        await until(lambda: not plugin_of(d).writing)
        return closed

    closed = with_runner(tmp_path, runner_port, steps, Summing)
    assert closed == "Okay, I've closed the Claude Code session. I'll write it up in the notes."
    summing = FakeClient.made[-1]
    assert summing.options.output_format["type"] == "json_schema" and summing.options.resume == "session-1"
    assert "# Render box" in summing.prompts[0]
    root = tmp_path / "notes" / "render-box"
    [note] = list((root / "sessions").glob("*.md"))
    text = note.read_text()
    assert note.name.endswith("-host-1-s-full-disk.md")
    for heading in ("## Findings", "## Decisions", "## Open threads", "## Next step", "## Conversation"):
        assert heading in text
    assert "session: session-1" in text and "(../decisions/0002-" in text
    # The note links its turn in the day's log; the turn's decision cites the turn, the session's cites the note
    turn = re.search(r"## Conversation\n\n- \[why is <HOST-1> slow\?\]\(\.\./conversations/(\d{4}-\d\d-\d\d)\.md#\^(e\d{4})\)", text)
    assert turn
    first, second = (p.read_text() for p in sorted((root / "decisions").glob("*.md")))
    assert f"Proposed in [the conversation](../conversations/{turn.group(1)}.md#^{turn.group(2)})." in first
    assert f"Proposed in [the work session](../sessions/{note.name})." in second
    # What was committed while it was open
    short = re.search(r"commits:\n- render-box@([0-9a-f]{12})\n", text)
    assert short and f"## Commits\n\n- `{short.group(1)}` Clear <HOST-1>'s cache weekly (render-box)" in text
    # Everything written is fully redacted
    decisions = sorted((root / "decisions").glob("*.md"))
    state = (root / "state.md").read_text()
    for written in (text, state, *(p.read_text() for p in decisions)):
        assert "fileserver" not in written.lower() and "<HOST-1>" in written
    assert "cleared weekly" in state


def test_a_summary_without_what_a_note_needs_writes_nothing(tmp_path, runner_port, caplog):
    caplog.set_level(logging.INFO)

    class Broken(Summing):
        summary = {"title": "No body"}

    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="why is it slow?")
        await finished(d, d.jobs.latest()["id"])
        await say(d, action="claude_code_done")
        await until(lambda: not plugin_of(d).writing)

    with_runner(tmp_path, runner_port, steps, Broken)
    assert not (tmp_path / "notes" / "render-box" / "sessions").exists()
    assert (tmp_path / "notes" / "render-box" / "state.md").read_text() == "# Render box\n\nA box that renders."
    assert any(getattr(r, "event", None) == "session_note_failed" for r in caplog.records)


def test_a_new_session_starts_from_the_notes_with_the_names_put_back(tmp_path, runner_port):
    sessions = tmp_path / "notes" / "render-box" / "sessions"

    async def steps(d, fake):
        (tmp_path / "notes" / "render-box" / "state.md").write_text("# Render box\n\nBacks up to <HOST-1>.")
        sessions.mkdir()
        (sessions / "2026-12-13-0900-disk.md").write_text(
            "# Disk\n\n## Open threads\n\n- Whether <HOST-1> needs a new disk.\n\n## Next step\n\nOrder one.")
        d.ready_gateway().redact("fileserver")  # so <HOST-1> is fileserver
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="where were we with the disk?")
        await finished(d, d.jobs.latest()["id"])
        await say(d, action="ask", request="and the fans?")
        await finished(d, d.jobs.latest()["id"])

    with_runner(tmp_path, runner_port, steps)
    first, second = FakeClient.made[0].prompts[0], FakeClient.made[1].prompts[0]
    assert "Backs up to fileserver." in first and "<HOST-1>" not in first
    assert "Where the last session (2026-12-13) left off" in first and "Order one." in first
    assert first.rstrip().endswith("where were we with the disk?")
    # Only a session's first turn is briefed: the rest resume it
    assert "Backs up" not in second


def test_a_new_session_is_given_the_earlier_notes_its_request_refers_to(tmp_path, runner_port):
    async def steps(d, fake):
        d.index.embedder = FakeEmbedder()
        (tmp_path / "notes" / "render-box" / "state.md").write_text("# Render box\n\nA box that renders.")
        d.ready_gateway().redact("fileserver")  # so <HOST-1> is fileserver
        write_exchange(d.notes, datetime(2026, 12, 1, 9, 0), 1, None, "are the fish lights on <HOST-1>",
                       "Yes, <HOST-1> runs them.", "The lamp goes on at nine. " * 10)
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="what about the fish and their lights?")
        await finished(d, d.jobs.latest()["id"])

    with_runner(tmp_path, runner_port, steps)
    first = FakeClient.made[0].prompts[0]
    assert ("Earlier notes from the household's memory that this seems to refer to:\n\nAn earlier question and its "
            "answer (conversations/2026-12-01#e0900, 2026-12-01):\n\nare the fish lights on fileserver") in first
    assert "<HOST-1>" not in first and first.rstrip().endswith("what about the fish and their lights?")


def test_the_projects_commits_go_in_the_memory_redacted_and_linked_to_decisions(tmp_path, runner_port):
    async def steps(d, fake):
        decisions = tmp_path / "notes" / "render-box" / "decisions"
        decisions.mkdir()
        (decisions / "0001-clear-the-cache.md").write_text(
            "---\nproject: render-box\ndate: 2026-12-04\nstatus: accepted\n---\n# Clear the cache weekly\n\nIt fills.")
        repo(tmp_path / "work" / "render-box", "Clear fileserver's cache weekly\n\nDecision: 0001")
        await plugin_of(d).sync_commits()
        found = await d.toolbox.use("search_memory", {"query": "clear the cache", "kind": "commit"})
        [commit] = d.index.find("cache", kinds=["commit"])
        return found.text, commit, d.index.links(commit.id)

    found, commit, (out, _) = with_runner(tmp_path, runner_port, steps)
    assert commit.title == "Clear <HOST-1>'s cache weekly" and commit.project == "render-box"
    assert [i.id for i in out] == ["render-box/decisions/0001-clear-the-cache"]
    assert f"{commit.id} (commit in render-box, " in found and "Clear fileserver's cache weekly" in found  # names back
    kept = (tmp_path / "plugins" / "claude_code" / "commits.json").read_text()
    assert "fileserver" not in kept and "<HOST-1>" in kept


# Sessions started elsewhere: the CLI, an editor


def test_the_newest_session_is_picked_up_in_its_own_project(tmp_path, runner_port, fake_store):
    fake_store.saved[:] = [saved("cli-new", str(tmp_path / "work" / "render-box"), "Fix the fans"),
                           saved("cli-old", str(tmp_path / "work" / "render-box"), "Plan the disks")]

    async def steps(d, fake):
        reply = await say(d, action="claude_code_continue")
        await say(d, action="ask", request="and the speeds?")
        job = await finished(d, d.jobs.latest()["id"])
        await say(d, action="ask", request="and the noise?")
        second = await finished(d, d.jobs.latest()["id"])
        return reply, job, second

    reply, job, second = with_runner(tmp_path, runner_port, steps)
    assert reply == "Okay, I've picked up the session about Fix the fans. Go ahead."
    assert job["kind"] == "claude_code" and job["project"] == "render-box" and second["thread"] == job["thread"]
    first, then = FakeClient.made[0], FakeClient.made[1]
    assert first.options.resume == "cli-new" and not first.options.fork_session
    # It carries on the conversation it had, so it isn't briefed; the next turn resumes what it answered
    assert first.prompts[0].rstrip().endswith("and the speeds?") and "A box that renders" not in first.prompts[0]
    assert then.options.resume == "session-1"
    assert fake_store.renamed == []  # a session picked up keeps its own title


def test_a_session_is_picked_up_by_what_it_was_about(tmp_path, runner_port, fake_store):
    fake_store.saved[:] = [saved("cli-new", str(tmp_path / "work" / "render-box"), "Fix the fans"),
                           saved("cli-old", str(tmp_path / "work" / "render-box"), "Plan the disks")]

    async def steps(d, fake):
        found = await say(d, action="claude_code_continue", about="the disks")
        missing = await say(d, action="claude_code_continue", about="the garden hose")
        return found, plugin_of(d).session.resume_from, missing

    found, resumed, missing = with_runner(tmp_path, runner_port, steps)
    assert found.startswith("Okay, I've picked up the session about Plan the disks.") and resumed == "cli-old"
    assert missing == "I couldn't find a Claude Code session about the garden hose."


def test_a_session_open_elsewhere_is_branched(tmp_path, runner_port, fake_store):
    fake_store.saved[:] = [saved("cli-open", str(tmp_path / "work" / "render-box"), "Fix the fans", minutes_ago=0.5)]

    async def steps(d, fake):
        reply = await say(d, action="claude_code_continue")
        await say(d, action="ask", request="and the speeds?")
        await finished(d, d.jobs.latest()["id"])
        return reply

    reply = with_runner(tmp_path, runner_port, steps)
    assert "open somewhere else, so I've started a branch of it" in reply
    assert FakeClient.made[0].options.fork_session and FakeClient.made[0].options.resume == "cli-open"
    assert fake_store.renamed[0][1] == "Voice: and the speeds?"


def test_a_session_in_no_project_runs_in_its_folder_and_is_noted_at_the_top(tmp_path, runner_port, fake_store):
    scratch = tmp_path / "work" / "scratch"

    async def steps(d, fake):
        scratch.mkdir()
        # Claude Code saves each session it runs, so the one the turn answers from is there to resume too
        fake_store.saved[:] = [saved("cli-x", str(scratch), "Tidy fileserver's shares"),
                               saved("session-1", str(scratch), "Tidy fileserver's shares", minutes_ago=90)]
        reply = await say(d, action="claude_code_continue", about="shares")
        await say(d, action="ask", request="what's left?")
        await finished(d, d.jobs.latest()["id"])
        await say(d, action="claude_code_done")
        await until(lambda: not plugin_of(d).writing)
        return reply

    notes(tmp_path)
    (tmp_path / "work").mkdir()

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  host:\n    - fileserver\n")
        app = web.AppRunner(make_app(Runner(config(tmp_path / "work", external=[str(tmp_path / "work")]), Summing)))
        await app.setup()
        await web.TCPSite(app, "127.0.0.1", runner_port).start()
        try:
            return await steps(d, fake)
        finally:
            await app.cleanup()

    reply = run_dispatcher(tmp_path, body, plugins=["claude_code"])
    assert reply.startswith("Okay, I've picked up the session about Tidy fileserver's shares.")
    turn = FakeClient.made[0]
    assert turn.options.cwd == str(scratch) and turn.options.resume == "cli-x"
    [note] = list((tmp_path / "notes" / "sessions").glob("*.md"))
    text = note.read_text()
    assert "claude --resume session-1" in text and "the folder it ran in" in text
    assert "fileserver" not in text.lower() and "project:" not in text
    # Decisions and state belong to a project: none are written for a session in none
    assert not list((tmp_path / "notes").glob("*/decisions/*.md"))
    assert (tmp_path / "notes" / "render-box" / "state.md").read_text() == "# Render box\n\nA box that renders."