"""Several sessions by voice: changing between them, their settings, what they'd cost, and starting over from a
handoff. A real dispatcher and runner, with a fake Claude Code and made-up usage. All names are made up."""

# pyright: reportOptionalSubscript=false, reportOptionalMemberAccess=false

import asyncio, json, logging

import pytest
from aiohttp import web

import claude_code
from claude_code import costs
from claude_code.session import Session, find
from claude_runner.runner import Runner
from claude_runner.server import make_app
from dispatcher.voice.replies import LOCAL_ONLY
from fakes import TOKEN, FakeClient, FakeUsage, config, result, saved, used
from support import run_dispatcher, say, until
from test_plugin import ANSWER, SUMMARY, finished, garden, notes, plugin_of, runner_port

__all__ = ["runner_port"]
SATELLITE = "assist_satellite.study"


class Numbered(FakeClient):
    """Each new Claude Code session gets its own id, and one resumed keeps it. With a schema, it sums up."""
    def __init__(self, options):
        key = options.resume or f"session-{len(FakeClient.made) + 1}"
        if options.output_format:
            super().__init__(options, [result(text="", session=key, structured={
                **SUMMARY, "handoff": "Fileserver's cache is in /srv; clearing it by hand worked."})])
        else:
            super().__init__(options, [result(ANSWER, session=key)])


def go(tmp_path, port, steps, client: type[FakeClient] = Numbered, satellite=False):
    notes(tmp_path)
    garden(tmp_path)
    (tmp_path / "work" / "garden").mkdir(parents=True)

    async def body(d, fake):
        (tmp_path / "private" / "terms.yaml").write_text("identifiers:\n  host:\n    - fileserver\n")
        c = config(tmp_path / "work")
        c.projects["garden"] = [str(tmp_path / "work" / "garden")]
        app = web.AppRunner(make_app(Runner(c, client)), handler_cancellation=True)  # as __main__ has it
        await app.setup()
        await web.TCPSite(app, "127.0.0.1", port).start()
        try:
            if satellite:
                await until(lambda: d.house.connected)
                await fake.wake(SATELLITE)
                await until(lambda: d.jobs.recall("last_satellite") == SATELLITE)
                await fake.change(SATELLITE, "idle")
            return await steps(d, fake)
        finally:
            await app.cleanup()
    return run_dispatcher(tmp_path, body, plugins=["claude_code"])


async def ask(d, text):
    await say(d, action="ask", request=text)
    return await finished(d, d.jobs.latest()["id"])


def questions(fake):
    return [data["question"] for _, service, data in fake.calls if service == "ask_question"]


def test_changing_between_sessions_by_project_name_and_words(tmp_path, runner_port):
    async def steps(d, fake):
        p = plugin_of(d)
        await say(d, action="claude_code_session", project="render-box")
        await ask(d, "why is it slow?")
        await say(d, action="claude_code_session", project="garden")
        out = [len(p.open_now), p.session.project]
        await ask(d, "plan the beds")
        out.append(await say(d, action="claude_code_switch", about="render box"))
        back = await ask(d, "and the fans?")
        # Naming the other's project changes to it
        out.append(await say(d, action="ask", request="what about the garden hose?"))
        await finished(d, d.jobs.latest()["id"])
        out.append(d.jobs.latest()["project"])
        new = await say(d, action="claude_code_session", project="the render box called noise", new=True)
        out += [new, len(p.open_now), await say(d, action="claude_code_list")]
        called = await ask(d, "in the noise session, is it loud?")
        return out, back, called, [c.options.resume for c in FakeClient.made], p.session.label()

    out, back, called, resumed, label = go(tmp_path, runner_port, steps)
    assert out[:2] == [2, "garden"]
    assert out[2] == "Okay, you're on render box. Go ahead." and back["project"] == "render-box"
    assert out[3] == "On the garden session." and out[4] == "garden"
    assert out[5] == "Okay, Claude Code is on render box, as noise. What are we looking at?" and out[6] == 3
    assert out[7].startswith("3 sessions open: noise; garden about plan the beds; render box about why is it slow?.")
    assert out[7].endswith("You're talking to noise.")
    assert resumed == [None, None, "session-1", "session-2", None] and label == "noise"
    assert called["thread"] != back["thread"]


def test_a_fourth_session_closes_the_quietest(tmp_path, runner_port):
    async def steps(d, fake):
        p = plugin_of(d)
        for name in ("one", "two", "three", "four"):
            await say(d, action="claude_code_session", project="garden", new=True, name=name)
        left = [s.name for s in p.open_now]
        for s in p.open_now:
            s.running.add(99)
        full = await say(d, action="claude_code_session", project="garden", new=True, name="five")
        return left, full, len(p.open_now)

    assert go(tmp_path, runner_port, steps) == (["two", "three", "four"], claude_code.ALL_WORKING, 3)


def test_finding_a_session_by_what_was_said():
    disks = Session("render-box", title="plan the disks")
    beds = Session("garden", title="water the beds", name="hose")
    assert find([disks, beds], "Render box") is disks and find([disks, beds], "hose") is beds
    assert find([disks, beds], "the one about the disks") is disks and find([disks, beds], "the weather") is None


def test_open_sessions_outlast_a_restart(tmp_path, runner_port):
    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box", name="noise")
        await say(d, action="claude_code_settings", model="sonnet", effort="extra high")
        await ask(d, "why is it slow?")
        p = plugin_of(d)
        again = p.reopened()
        (tmp_path / "broken").write_text("{")
        p.kept = str(tmp_path / "broken")
        return p.session, again, p.reopened()

    before, [after], broken = go(tmp_path, runner_port, steps)
    for field in ("project", "name", "model", "effort", "thread", "turns", "exchanges", "focused", "title", "began", "running"):
        assert getattr(after, field) == getattr(before, field), field
    assert abs(after.last - before.last) < 1 and broken == []


def test_model_and_effort_are_the_sessions_own(tmp_path, runner_port):
    async def steps(d, fake):
        none = await say(d, action="claude_code_settings", effort="high")
        await say(d, action="claude_code_session", project="render-box")
        changed = await say(d, action="claude_code_settings", model="sonnet", effort="extra high")
        await ask(d, "why is it slow?")
        refused = await say(d, action="claude_code_manage", do="settings", effort="max")
        allowed = await say(d, action="claude_code_settings", effort="max")
        wrong = await say(d, action="claude_code_settings", model="abacus")
        await ask(d, "and the fans?")
        await say(d, action="claude_code_session", project="garden")
        other = await say(d, action="claude_code_settings")
        await ask(d, "plan the beds")
        return none, changed, refused, allowed, wrong, other

    none, changed, refused, allowed, wrong, other = go(tmp_path, runner_port, steps)
    assert none == claude_code.NO_SESSION and refused == claude_code.ONLY_YOU
    assert changed == "Okay, the render box session is on sonnet with extra high effort, from the next question."
    assert "max effort" in allowed and wrong == "Claude Code can use fable, opus, sonnet or haiku."
    assert other == "The garden session is on the usual model with the usual effort."
    assert [(c.options.model, c.options.effort) for c in FakeClient.made] == [("sonnet", "xhigh"), ("sonnet", "max"), (None, None)]


@pytest.mark.parametrize("heard", ["yes", "no", None])
def test_a_costly_stale_session_is_asked_about_first(tmp_path, runner_port, heard, caplog):
    caplog.set_level(logging.INFO)

    async def steps(d, fake):
        fake.answer = heard
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="claude_code_settings", effort="high")
        await ask(d, "why is fileserver slow?")
        FakeUsage.reports["session-1"] = used(next=9.2, context=240_000, cold=True)
        FakeUsage.digests["session-1"] = "Asked: why is fileserver slow?\n\nAnswered: Its disk is full."
        second = await ask(d, "and the fans?")
        third = await ask(d, "and the noise?") if heard == "yes" else None
        return second, third, questions(fake), [(c.options.resume, c.options.effort, c.prompts[0]) for c in FakeClient.made]

    second, third, asked, made = go(tmp_path, runner_port, steps, satellite=True)
    assert asked == ["The render box session has gone stale, so Claude has to reread all of it: 240 thousand tokens. "
                     "Carrying on would use about 9 percent of your 5 hour limit. "
                     "Shall I start a fresh one with a handoff instead?"]
    if heard == "no":
        assert [m[0] for m in made] == [None, "session-1"] and second["status"] == "done"
    elif heard is None:
        assert len(made) == 1 and second["say"] == claude_code.HELD  # nothing was sent
    else:
        # A new session writes the note from the transcript, then another starts from the note: the old one isn't resumed
        _, (resumed, effort, summing), (fresh, kept_effort, prompt), (later, _, _) = made
        assert resumed is None and effort == "low" and "Answered: Its disk is full." in summing
        assert fresh is None and kept_effort == "high" and later == "session-3"
        assert "taking over from an earlier Claude Code session" in prompt and "and the fans?" in prompt
        assert "Fileserver's cache is in /srv".lower() in prompt.lower()  # the real names are back
        [note] = list((tmp_path / "notes" / "render-box" / "sessions").glob("*.md"))
        text = note.read_text()
        assert "## Handoff\n\n<HOST-1>'s cache is in /srv" in text and "fileserver" not in text.lower()
        assert third["status"] == "done"
    logged = [r for r in caplog.records if getattr(r, "event", "") == "claude_code_cost"]
    assert len(logged) == 1 and "slow" not in logged[0].getMessage()


@pytest.mark.parametrize("action, resumes", [("claude_code_anyway", "cli-old"), ("claude_code_fresh", None)])
def test_a_request_not_sent_goes_once_you_say_how(tmp_path, runner_port, fake_store, action, resumes):
    """Without a satellite there's no asking, so nothing is sent. Here in a session picked up, on its first turn."""
    fake_store.saved[:] = [saved("cli-old", str(tmp_path / "work" / "render-box"), "Plan the disks")]

    async def steps(d, fake):
        FakeUsage.reports["cli-old"] = used(next=22, context=600_000, cold=True, why="elsewhere")
        FakeUsage.digests["cli-old"] = "Asked: plan the disks"
        nothing = await say(d, action="claude_code_anyway")
        await say(d, action="claude_code_continue")
        held = await ask(d, "what's left?")
        sent = len(FakeClient.made)
        await say(d, action=action)
        job = await finished(d, d.jobs.latest()["id"])
        return nothing, held, sent, job

    nothing, held, sent, job = go(tmp_path, runner_port, steps)
    assert nothing == claude_code.NOTHING_HELD and held["say"] == claude_code.HELD and sent == 0
    assert job["request"] == "what's left?" and job["status"] == "done"
    assert FakeClient.made[-1].options.resume == resumes and "what's left?" in FakeClient.made[-1].prompts[0]


def test_a_cheap_turn_is_not_asked_about(tmp_path, runner_port):
    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        await ask(d, "why is it slow?")
        FakeUsage.reports["session-1"] = used(next=4.9, cold=True)
        await ask(d, "and the fans?")
        return questions(fake)

    assert go(tmp_path, runner_port, steps, satellite=True) == []
    assert FakeClient.made[-1].options.resume == "session-1"


def test_starting_fresh_while_warm_has_the_session_write_its_own_handoff(tmp_path, runner_port):
    async def steps(d, fake):
        none = await say(d, action="claude_code_fresh")
        await say(d, action="claude_code_session", project="render-box")
        empty = await say(d, action="claude_code_fresh")
        await ask(d, "why is fileserver slow?")
        FakeUsage.reports["session-1"] = used(context=180_000)
        fresh = await say(d, action="claude_code_fresh")
        await ask(d, "and the fans?")  # straight away: it waits for the handoff
        return none, empty, fresh, plugin_of(d).session

    none, empty, fresh, session = go(tmp_path, runner_port, steps)
    assert none == claude_code.NO_SESSION and empty.startswith("That one's already fresh")
    assert fresh.startswith("Okay, I'm writing a handoff")
    assert [c.options.resume for c in FakeClient.made] == [None, "session-1", None]
    assert "handoff" in FakeClient.made[1].options.output_format["schema"]["properties"]
    assert session.after is None and len(session.turns) == 1  # the new one's own


def test_a_handoff_that_cannot_be_noted_uses_the_transcript(tmp_path, runner_port):
    class Unsummed(Numbered):
        def __init__(self, options):
            super().__init__(options)
            if options.output_format:
                self.messages = [result(text="", structured={"title": ""})]

    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        await ask(d, "why is it slow?")
        FakeUsage.digests["session-1"] = "Asked: why is it slow?"
        await say(d, action="claude_code_fresh")
        return await ask(d, "and the fans?")

    job = go(tmp_path, runner_port, steps, Unsummed)
    assert job["status"] == "done" and FakeClient.made[-1].options.resume is None
    assert "had grown too expensive to reread" in FakeClient.made[-1].prompts[0]


def test_it_says_what_a_session_uses_as_it_grows(tmp_path, runner_port):
    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        said = []
        for so_far, context in ((2, 50_000), (6, 90_000), (7, 160_000), (8, 170_000), (11, 220_000)):
            FakeUsage.reports["session-1"] = used(so_far=so_far, context=context)
            job = await ask(d, "why is it slow?")
            said.append(job["say"].removeprefix("Fileserver's disk is full.").strip())
        return said, job["result"], await say(d, action="claude_code_usage"), d.jobs.latest()["reply"]

    said, full, summary, reply = go(tmp_path, runner_port, steps)
    long = "It's getting long, and once it's stale the next question would use about 6 percent of your 5 hour limit."
    assert said[0] == "" and said[1] == "This session has now used about 6 percent of your 5 hour limit."
    assert said[2] == f"{long} I'd start a fresh one: say start fresh." and said[3] == ""
    assert said[4].startswith("This session has now used about 11 percent") and "start fresh" in said[4]
    assert full.endswith("*220,000 tokens in this session; used so far: 11% of 5 hours, 1.1% of the week; next question: "
                         "about 1% of 5 hours, 0.1% of the week; once it's stale: about 6% of 5 hours, 0.6% of the week; "
                         "used by everything: 40% of 5 hours, 4% of the week.*")
    assert "220 thousand tokens" in summary and "used about 11 percent" in summary and summary.endswith("say start fresh.")
    assert "220,000" not in reply  # not in the notes or the thread's history


def test_stopping_a_turn(tmp_path, runner_port):
    class Hanging(FakeClient):
        def __init__(self, options):
            super().__init__(options, [], hang=True)

    async def steps(d, fake):
        idle = await say(d, action="claude_code_stop")
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="why is it slow?")
        first = d.jobs.latest()["id"]
        await say(d, action="ask", request="and the fans?")
        await until(lambda: FakeClient.made)
        stopped = await say(d, action="claude_code_stop")
        await until(lambda: "disconnect" in FakeClient.made[0].steps)
        return idle, stopped, [d.jobs.get(n)["status"] for n in (first, first + 1)], plugin_of(d).session.running, FakeClient.made

    idle, stopped, status, running, made = go(tmp_path, runner_port, steps, Hanging)
    assert idle == "Claude Code isn't working on anything." and stopped == "Okay, I've stopped it."
    assert status == ["cancelled", "cancelled"] and running == set()
    assert len(made) == 1 and made[0].steps == ["connect", "disconnect"]  # Claude Code itself was stopped


def test_an_answer_from_a_session_you_have_left_says_which(tmp_path, runner_port):
    gate = asyncio.Event()

    class Slow(Numbered):
        async def receive_response(self):
            await gate.wait()
            async for message in super().receive_response():
                yield message

    async def steps(d, fake):
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="why is it slow?")
        job = d.jobs.latest()["id"]
        await say(d, action="claude_code_session", project="garden")
        gate.set()
        return (await finished(d, job))["say"]

    assert go(tmp_path, runner_port, steps, Slow) == "From the render box session: Fileserver's disk is full."


def test_the_local_model_may_manage_sessions_but_not_spend(tmp_path, runner_port):
    async def steps(d, fake):
        opened = await say(d, action="claude_code_manage", do="open", target="garden")
        unknown = await say(d, action="claude_code_manage", do="anyway")
        closed = await say(d, action="claude_code_manage", do="close", target="garden")
        d.house.local_only = True
        return opened, unknown, closed, await say(d, action="claude_code_fresh")

    opened, unknown, closed, local = go(tmp_path, runner_port, steps)
    assert opened.startswith("Okay, Claude Code is on garden") and unknown.startswith("I can open, new")
    assert closed == "Okay, I've closed the Claude Code session." and local == LOCAL_ONLY


def test_shares_in_words():
    assert costs.spoken({"five_hour": 0.4, "seven_day": 0.1}) == "under 1 percent of your 5 hour limit"
    assert costs.spoken({"five_hour": 22, "seven_day": 2.6}) == ("about 22 percent of your 5 hour limit and about 3 percent "
                                                                 "of your weekly limit")
    assert costs.line({"context": 900, "used": {"five_hour": None}}) == "\n\n*900 tokens in this session.*"
    assert json.dumps(costs.shares({}, "next")) == "{}"


def test_whether_claude_code_can_be_reached(tmp_path, runner_port):
    gate = asyncio.Event()

    class Slow(Numbered):
        async def receive_response(self):
            await gate.wait()
            async for message in super().receive_response():
                yield message

    async def steps(d, fake):
        p = plugin_of(d)
        out = [await say(d, action="claude_code_status")]
        await say(d, action="claude_code_session", project="render-box")
        await say(d, action="ask", request="why is it slow?")
        await until(lambda: FakeClient.made)
        out.append(await say(d, action="claude_code_status"))
        gate.set()
        await finished(d, d.jobs.latest()["id"])
        good = p.runner
        p.runner = claude_code.RunnerClient(good.url, "wrong")
        out.append(await say(d, action="claude_code_status"))
        await p.runner.close()
        p.runner = claude_code.RunnerClient("http://127.0.0.1:9", TOKEN)
        out.append(await say(d, action="claude_code_status"))
        await p.runner.close()
        p.runner = good
        return out

    assert go(tmp_path, runner_port, steps, Slow) == [
        "Claude Code is up and idle.", "Claude Code is up and working. 1 session is open.",
        "Claude Code can't be reached: the runner doesn't take the dispatcher's token.",
        "Claude Code can't be reached: its runner isn't answering."]


def test_an_out_of_date_runner_is_warned_about_once(tmp_path, runner_port, monkeypatch, caplog):
    async def steps(d, fake):
        p = plugin_of(d)
        await p.check_runner()
        fine = [r for r in caplog.records if getattr(r, "event", "") == "runner_outdated"]
        monkeypatch.setattr("claude_runner.server.VERSION", "0.1.3")
        await p.check_runner()
        await p.check_runner()
        return fine, await say(d, action="claude_code_status")

    fine, said = go(tmp_path, runner_port, steps)
    assert fine == [] and said == ("Claude Code is up and idle. Its runner is out of date, so some things won't work until "
                                   "it's updated.")
    assert [getattr(r, "version") for r in caplog.records if getattr(r, "event", "") == "runner_outdated"] == ["0.1.3"]