"""What a session has used of the subscription and will, from made-up transcripts and a made-up quota."""

import asyncio, json, time
from datetime import UTC, datetime

import pytest

from claude_runner.usage import REQUEST, RUNNER_ENTRY, Usage, limits

NOW = time.time()


def asked(text, **more):
    return {"type": "user", "message": {"content": text}, **more}


def said(text, key, minutes_ago=10.0, context=100_000, long=0, entry=RUNNER_ENTRY, model="claude-opus-5-5", **more):
    """An answer with `context` tokens in all, of which `long` are written to the cache and the rest read."""
    blocks = [{"type": "text", "text": text}, *more.pop("tools", [])]
    return {"type": "assistant", "entrypoint": entry, "timestamp": datetime.fromtimestamp(NOW - minutes_ago * 60, UTC).isoformat(),
            "message": {"id": key, "model": model, "content": blocks, "usage": {
                "input_tokens": 0, "cache_creation_input_tokens": long, "cache_creation": {"ephemeral_1h_input_tokens": long},
                "cache_read_input_tokens": context - long, "output_tokens": 0}}, **more}


def quota(five=20.0, week=40.0):
    def one(percent, hours):
        return {"utilization": round(percent), "utilization_precise": percent,
                "resets_at": datetime.fromtimestamp(NOW + hours * 3600, UTC).isoformat()}
    return {"rate_limits": {"five_hour": one(five, 1), "seven_day": one(week, 24), "seven_day_opus": None}}


def usage(tmp_path, sessions, answer=None):
    for name, lines in sessions.items():
        path = tmp_path / "projects" / "-x" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))

    async def ask():
        if isinstance(answer, Exception):
            raise answer
        return quota() if answer is None else answer
    return Usage(str(tmp_path / "kept"), ask, str(tmp_path / "projects"))


# Writing 100,000 tokens for an hour is 80 cents at Opus's price, and rereading them 2 cents
FIRST = [asked("why is it slow?"), said("It's full.", "m1", 30, long=100_000)]


def test_a_warm_session_is_cheap_and_a_stale_one_pays_for_its_context_again(tmp_path):
    u = usage(tmp_path, {"s1": FIRST, "other": [asked("hi"), said("hi", "m2", 20, long=100_000)]})
    warm = asyncio.run(u.report("s1"))
    assert warm is not None and not warm["cold"] and warm["context"] == 100_000
    # 20% of the limit is $1.60 of use, half of it this session's
    assert warm["used"] == {"five_hour": 10.0, "seven_day": 20.0} and warm["now"] == {"five_hour": 20.0, "seven_day": 40.0}
    # Its next turn: what a turn usually writes, and a reread. Once stale, all of it written again as well
    assert warm["next"]["five_hour"] == pytest.approx(10.25, abs=0.1)
    assert warm["later"]["five_hour"] == pytest.approx(20.25, abs=0.1)


@pytest.mark.parametrize("line, model, why", [
    (said("x", "m1", 70, long=1), None, "expired"), (said("x", "m1", 50, long=1), None, None),
    (said("x", "m1", 10), None, "expired"),  # only ever written for five minutes
    (said("x", "m1", 1, long=1), "sonnet", "model"), (said("x", "m1", 1, long=1), "opus", None),
    (said("x", "m1", 1, long=1, entry="cli"), None, "elsewhere")
])
def test_why_a_session_is_stale(tmp_path, line, model, why):
    found = asyncio.run(usage(tmp_path, {"s1": [asked("q"), line]}).report("s1", model))
    assert found is not None and found["why"] == why and found["cold"] is (why is not None)


def test_an_answer_repeated_in_a_branch_or_for_each_block_counts_once(tmp_path):
    u = usage(tmp_path, {"s1": [*FIRST, FIRST[-1]], "branch": FIRST})
    found = asyncio.run(u.report("s1"))
    assert found is not None and found["used"]["five_hour"] == 20.0


def test_only_what_is_new_is_read_and_half_a_line_waits(tmp_path):
    u = usage(tmp_path, {"s1": FIRST})
    asyncio.run(u.report("s1"))
    path = tmp_path / "projects" / "-x" / "s1.jsonl"
    line = json.dumps(said("More.", "m3", 1, context=120_000, long=20_000))
    with path.open("a") as f:
        f.write(line[:50])
    half = asyncio.run(u.report("s1"))
    with path.open("a") as f:
        f.write(line[50:] + "\n")
    whole = asyncio.run(u.report("s1"))
    assert half is not None and half["context"] == 100_000
    assert whole is not None and whole["context"] == 120_000


def test_a_window_just_opened_uses_what_was_found_before(tmp_path):
    asyncio.run(usage(tmp_path, {"s1": FIRST}).report("s1"))
    later = asyncio.run(usage(tmp_path, {}, quota(five=0.0)).report("s1"))
    assert later is not None and later["next"]["five_hour"] == pytest.approx(20.25, abs=10.1)
    assert later["next"]["five_hour"] > 0


@pytest.mark.parametrize("answer", [RuntimeError("gone"), {"rate_limits": None}, {"rate_limits_available": False}, "odd"])
def test_without_limits_it_says_the_tokens_and_no_shares(tmp_path, answer):
    found = asyncio.run(usage(tmp_path, {"s1": FIRST}, answer).report("s1"))
    assert found is not None and found["context"] == 100_000
    assert found["next"] == found["used"] == found["now"] == {"five_hour": None, "seven_day": None}


def test_a_session_that_is_not_there(tmp_path):
    u = usage(tmp_path, {"s1": FIRST})
    assert asyncio.run(u.report("nope")) is None and asyncio.run(u.report("../x")) is None and u.digest("nope") is None
    assert limits(None) == {}


def test_the_digest_has_requests_answers_and_files_but_not_the_work(tmp_path):
    edit = {"type": "tool_use", "name": "Edit", "input": {"file_path": "fans.py"}}
    u = usage(tmp_path, {"s1": [
        asked(f"The notes say a lot.{REQUEST}why is it slow?"), said("Let me look.", "m1", tools=[edit]),
        asked([{"type": "tool_result", "content": "99% full"}], toolUseResult={}), said("The disk is full.", "m2"),
        asked("a reminder", isMeta=True), asked([{"type": "text", "text": "and the fans?"}]), said("They're fine.", "m3")]})
    assert u.digest("s1") == ("Asked: why is it slow?\n\nAnswered: The disk is full.\n\n---\n\n"
                              "Asked: and the fans?\n\nAnswered: They're fine.\n\n---\n\nFiles it changed:\n- fans.py")


def test_a_long_digest_keeps_the_first_request_and_the_latest(tmp_path):
    lines = [x for n in range(40) for x in (asked(f"question {n}"), said("word " * 600, f"m{n}"))]
    digest = usage(tmp_path, {"s1": lines}).digest("s1")
    assert digest is not None and len(digest) < 35_000
    assert digest.startswith("Asked: question 0\n") and "question 39" in digest and "turns left out here" in digest
    assert "question 5\n" not in digest