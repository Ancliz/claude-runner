"""What sessions use of the subscription: how much of the 5-hour and weekly limits one has used, and about
how much carrying it on will.

Claude Code reports how much of each limit is used, but not what a session's part in it was or what a turn
will take. Those are worked out from its saved transcripts, which have every message's token counts:
everything used on this machine since a limit's window opened, at API prices, against how much of the limit
that took, gives what a dollar's worth is of each limit. Use elsewhere (claude.ai, another machine) counts
towards the limits but isn't in the transcripts, so it makes the estimates high rather than low.

A session whose prompt cache is still warm rereads its context for next to nothing. Once the cache has
expired, or the model changes, or it was last run by something other than the runner (whose system prompt
differs), the next turn pays to send all of it again: that's what makes a stale session expensive.

Only counts and times are kept or logged, never what was said. `digest` is the exception: a session's
requests and answers, for a new session to carry on from without rereading the old one."""

import asyncio, json, logging, os, time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

log = logging.getLogger("claude_runner")

# Dollars per million tokens: input, output and cache reads. Writing to the cache costs 1.25 times the input
# price for five minutes' keeping, and twice it for an hour's. Only their proportions matter here
PRICES = {"fable": (8.0, 40.0, 0.2), "opus": (4.0, 20.0, 0.2), "sonnet": (2.0, 10.0, 0.1), "haiku": (0.1, 0.5, 0.01)}
WINDOWS = {"five_hour": 5 * 3600, "seven_day": 7 * 24 * 3600}
# Less of a limit than this used, in percent, is too little to work out what a dollar's worth is
ENOUGH = {"five_hour": 3.0, "seven_day": 2.0}
# Turns looked back over for what a turn usually takes
TURNS = 5
# A quota reading this recent does for a turn about to start
RECENT_SECONDS = 300
READ_SECONDS = 10
RUNNER_ENTRY = "sdk-py"  # how Claude Code marks what the runner ran in a transcript
DIGEST_CHARS = 30_000
REQUEST = "\n\n===\n\nThe request:\n\n"  # what the dispatcher's plugin puts between a first turn's brief and its request


def price(model: str | None) -> tuple[float, float, float]:
    return next((p for name, p in PRICES.items() if name in (model or "").lower()), PRICES["opus"])


@dataclass(frozen=True)
class Message:
    """One answer from Claude, as its tokens."""
    when: float
    model: str
    entry: str | None  # what ran it: the runner, the CLI, an editor
    aside: bool  # a subagent's, so not the session's own context
    turn: int  # which of the session's turns it was in
    fresh: int
    short: int  # written to the cache for five minutes
    long: int  # written to the cache for an hour
    read: int
    out: int

    @property
    def context(self) -> int:
        return self.fresh + self.short + self.long + self.read + self.out

    def cost(self) -> float:
        given, out, read = price(self.model)
        return ((self.fresh + 1.25 * self.short + 2 * self.long) * given + self.read * read + self.out * out) / 1e6


@dataclass
class Transcript:
    """A saved session's messages, read as far as `offset`: files only grow, so only what's new is read."""
    offset: int = 0
    turn: int = 0
    messages: dict[str, Message] = field(default_factory=dict[str, Message])


def count(value: Any) -> int:
    return value if isinstance(value, int) else 0


def is_request(entry: dict[str, Any]) -> bool:
    """Whether a transcript's line is something the user said, rather than a tool's result or a reminder."""
    return (entry.get("type") == "user" and "toolUseResult" not in entry and not entry.get("isMeta")
            and not entry.get("isSidechain"))


def text_of(entry: dict[str, Any]) -> str:
    content: Any = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    blocks = cast(list[Any], content) if isinstance(content, list) else []
    return "\n".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()


def entries(raw: bytes) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(cast(dict[str, Any], entry))
    return out


def read_message(entry: dict[str, Any], turn: int) -> tuple[str, Message] | None:
    message: Any = entry.get("message")
    if entry.get("type") != "assistant" or not isinstance(message, dict):
        return None
    m = cast(dict[str, Any], message)
    used: Any = m.get("usage")
    if not isinstance(used, dict) or m.get("model") == "<synthetic>" or not isinstance(m.get("id"), str):
        return None
    u = cast(dict[str, Any], used)
    try:
        when = datetime.fromisoformat(str(entry.get("timestamp"))).timestamp()
    except ValueError:
        return None
    written: Any = u.get("cache_creation")
    long = count(cast(dict[str, Any], written).get("ephemeral_1h_input_tokens")) if isinstance(written, dict) else 0
    return m["id"], Message(when, str(m.get("model")), entry.get("entrypoint"), bool(entry.get("isSidechain")), turn,
                            count(u.get("input_tokens")), max(0, count(u.get("cache_creation_input_tokens")) - long), long,
                            count(u.get("cache_read_input_tokens")), count(u.get("output_tokens")))


@dataclass(frozen=True)
class Limit:
    """How much of one of the subscription's limits is used, in percent, and when its window ends."""
    percent: float
    resets: float | None


async def ask_claude_code() -> dict[str, Any]:
    """How much of the subscription is used, from Claude Code: what /usage shows. No prompt is sent, so it
    uses none of it. The SDK has no method for it, so this sends the request it would."""
    client = ClaudeSDKClient(ClaudeAgentOptions(cwd=os.path.expanduser("~"), setting_sources=[]))
    try:
        await client.connect()
        query: Any = client._query  # pyright: ignore[reportPrivateUsage]
        return await query._send_control_request({"subtype": "get_usage"})
    finally:
        await client.disconnect()


def limits(raw: Any) -> dict[str, Limit]:
    """The limits in Claude Code's answer. None with an API key, which has no such limits."""
    found: Any = cast(dict[str, Any], raw).get("rate_limits") if isinstance(raw, dict) else None
    out: dict[str, Limit] = {}
    for name in WINDOWS if isinstance(found, dict) else ():
        one: Any = cast(dict[str, Any], found).get(name)
        if not isinstance(one, dict):
            continue
        limit = cast(dict[str, Any], one)
        percent = limit.get("utilization_precise", limit.get("utilization"))
        if not isinstance(percent, int | float):
            continue
        try:
            resets = datetime.fromisoformat(str(limit.get("resets_at"))).timestamp()
        except ValueError:
            resets = None
        out[name] = Limit(float(percent), resets)
    return out


class Usage:
    """Reads the transcripts and the quota. `folder` keeps what a dollar's worth was last found to be, for
    when a window has only just opened. `ask` and `projects` are for tests."""

    def __init__(self, folder: str, ask: Callable[[], Any] = ask_claude_code, projects: str | None = None):
        self.path = os.path.join(folder, "quota.json")
        self.ask = ask
        self.projects = projects or os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"),
                                                 "projects")
        self.files: dict[str, Transcript] = {}
        self.now: tuple[float, dict[str, Limit]] = (0.0, {})
        self.lock = asyncio.Lock()
        self.rates: dict[str, float] = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.rates = {str(k): float(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    async def quota(self, recent: bool) -> dict[str, Limit]:
        """How much of each limit is used now, or within the last few minutes if `recent` will do. Empty if
        there are no limits or they can't be read, which is logged."""
        async with self.lock:
            when, known = self.now
            if recent and known and time.time() - when < RECENT_SECONDS:
                return known
            try:
                async with asyncio.timeout(READ_SECONDS):
                    found = limits(await self.ask())
            except Exception as err:  # it isn't part of the SDK's API, so it may change in any way
                log.warning("couldn't read how much of the subscription is used: %s", type(err).__name__,
                            extra={"event": "quota_failed", "reason": type(err).__name__})
                return {}
            self.now = (time.time(), found)
            return found

    def scan(self) -> None:
        """Read what's new in the transcripts of the last week. Slow the first time: run it in a thread."""
        oldest = time.time() - WINDOWS["seven_day"]
        for folder, _, names in os.walk(self.projects):
            for name in names:
                path = os.path.join(folder, name)
                if not name.endswith(".jsonl"):
                    continue
                try:
                    if os.path.getmtime(path) >= oldest or path in self.files:
                        self.read(path)
                except OSError:
                    continue

    def read(self, path: str) -> Transcript:
        known = self.files.setdefault(path, Transcript())
        size = os.path.getsize(path)
        if size < known.offset:
            known = self.files[path] = Transcript()
        if size == known.offset:
            return known
        with open(path, "rb") as f:
            f.seek(known.offset)
            raw = f.read()
        whole = raw[:raw.rfind(b"\n") + 1]  # the last line may be half written
        for entry in entries(whole):
            if is_request(entry):
                known.turn += 1
            elif (found := read_message(entry, known.turn)) is not None:
                known.messages[found[0]] = found[1]  # repeated for each of its blocks; the last has it all
        known.offset += len(whole)
        return known

    def find(self, session: str) -> str | None:
        """A session's transcript, if it's there. `session` is checked, since it comes from a request."""
        if not session or not all(c.isalnum() or c in "-_" for c in session):
            return None
        try:
            folders = list(os.scandir(self.projects))
        except OSError:
            return None
        return next((p for f in folders if os.path.isfile(p := os.path.join(f.path, f"{session}.jsonl"))), None)

    def messages(self, path: str) -> dict[str, Message]:
        """A session's messages, with its subagents', which are kept in a folder beside it."""
        beside = path.removesuffix(".jsonl") + os.sep
        out = dict(self.read(path).messages)
        for other, transcript in self.files.items():
            if other.startswith(beside):
                out.update(transcript.messages)
        return out

    def rate(self, name: str, limit: Limit | None) -> float | None:
        """Percent of a limit for each dollar's worth, from this window if enough of it is used, or else as
        it was last found."""
        if limit is not None and limit.resets is not None and limit.percent >= ENOUGH[name]:
            since = limit.resets - WINDOWS[name]
            everything: dict[str, Message] = {}
            for transcript in self.files.values():
                everything.update(transcript.messages)  # by id: a branched session has its parent's messages too
            spent = sum(m.cost() for m in everything.values() if m.when >= since)
            if spent > 0.2:
                self.rates[name] = limit.percent / spent
        return self.rates.get(name)

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.rates, f)
        except OSError:
            pass  # worked out again next time

    async def report(self, session: str, model: str | None = None, recent: bool = True) -> dict[str, Any] | None:
        """What a session has used and what its next turn is likely to, with `model` or the one it had:

            context  tokens it holds            cold     whether its next turn sends them all again
            why      "expired", "model" or "elsewhere", if it's cold
            now      percent of each limit used by everything
            used     percent of each limit this session used, in the window that's open
            next     percent of each limit its next turn is likely to use
            later    the same, once its cache has expired

        Each of the last four has five_hour and seven_day, or null where there's no telling. None if the
        session has no transcript with anything in it."""
        quota, _ = await asyncio.gather(self.quota(recent), asyncio.to_thread(self.scan))
        path = self.find(session)
        if path is None:
            return None
        found = list(self.messages(path).values())
        own = sorted((m for m in found if not m.aside), key=lambda m: m.when)
        if not own:
            return None
        last = own[-1]
        written = next((m for m in reversed(own) if m.long or m.short), None)
        keeps = 3600 if written is not None and written.long else 300
        why = ("model" if model and model.lower() not in last.model.lower() and last.model.lower() not in model.lower()
               else "elsewhere" if last.entry != RUNNER_ENTRY
               else "expired" if time.time() - last.when > keeps * 0.95 else None)
        given, _, read = price(model or last.model)
        # A turn's usual work: what it wrote and said, and a reread of the context for each step
        turns: dict[int, list[Message]] = {}
        for m in own:
            turns.setdefault(m.turn, []).append(m)
        lately = list(turns.values())[-TURNS:]
        new = sum(m.cost() - m.read * price(m.model)[2] / 1e6 for t in lately for m in t
                  if m.short + m.long < m.context / 2 or m is own[0]) / len(lately)
        warm = new + sum(map(len, lately)) / len(lately) * last.context * read / 1e6
        again = last.context * given * (2 if keeps == 3600 else 1.25) / 1e6
        used: dict[str, float | None] = {}
        coming: dict[str, float | None] = {}
        later: dict[str, float | None] = {}
        for name, seconds in WINDOWS.items():
            limit = quota.get(name)
            # With no limits to read, nothing is a share of one
            rate = self.rate(name, limit) if limit is not None else None
            since = limit.resets - seconds if limit is not None and limit.resets is not None else time.time() - seconds
            spent = sum(m.cost() for m in found if m.when >= since)
            used[name] = None if rate is None else round(spent * rate, 1)
            coming[name] = None if rate is None else round((warm + (again if why else 0)) * rate, 1)
            later[name] = None if rate is None else round((warm + again) * rate, 1)
        self.save()
        return {"context": last.context, "cold": why is not None, "why": why, "used": used, "next": coming, "later": later,
                "now": {name: quota[name].percent if name in quota else None for name in WINDOWS}}

    def digest(self, session: str) -> str | None:
        """A session's requests and final answers, oldest first, and the files it changed: what a new session
        needs to carry on without rereading it. If that's too long, the middle goes, not the first request or
        the latest turns. None if it has no transcript."""
        path = self.find(session)
        if path is None:
            return None
        with open(path, "rb") as f:
            raw = f.read()
        turns: list[list[str]] = []
        files: dict[str, None] = {}
        for entry in entries(raw):
            if is_request(entry):
                if asked := text_of(entry).rpartition(REQUEST)[2].strip():
                    turns.append([cut(asked, 2000), ""])
            elif entry.get("type") == "assistant" and not entry.get("isSidechain") and turns:
                if said := text_of(entry):
                    turns[-1][1] = cut(said, 4000)
                for block in (entry.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("name") in ("Edit", "Write", "NotebookEdit"):  # pyright: ignore[reportUnknownMemberType]
                        given = cast(dict[str, Any], block).get("input") or {}
                        files[str(given.get("file_path") or given.get("notebook_path"))] = None
        if not turns:
            return None
        parts = [f"Asked: {asked}\n\nAnswered: {said or '(no answer)'}" for asked, said in turns]
        kept, size = [parts[-1]], len(parts[0]) + len(parts[-1])
        for part in reversed(parts[1:-1]):
            size += len(part)
            if size > DIGEST_CHARS:
                break
            kept.insert(0, part)
        left = len(parts) - len(kept) - 1
        if left > 0:
            kept.insert(0, f"({left} turn{'' if left == 1 else 's'} left out here.)")
        if len(parts) > 1:
            kept.insert(0, parts[0])
        if files:
            kept.append("Files it changed:\n" + "\n".join(f"- {name}" for name in list(files)[-40:]))
        return "\n\n---\n\n".join(kept)


def cut(text: str, most: int) -> str:
    return text if len(text) <= most else text[:most].rstrip() + " […]"