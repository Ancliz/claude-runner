"""Saying what a session costs: when carrying one on should be asked about first, and when to suggest starting
over. The figures are the runner's (claude_runner.usage.Usage.report): percent of the subscription's 5-hour
and weekly limits."""

from typing import Any, cast

# Ask before a turn likely to use more than this much of either limit, in percent
ASK_OVER = 5.0
# Say what a session has used each time it's used this much more of either limit, in percent
TOLD_EVERY = 5
# Suggest starting over once a session holds this many tokens, and again each time it's this much bigger
LONG = 150_000
LONGER = 1.3

LIMITS = {"five_hour": "your 5 hour limit", "seven_day": "your weekly limit"}


def shares(usage: dict[str, Any], key: str) -> dict[str, float]:
    """The percent of each limit under `key`, leaving out what the runner couldn't tell."""
    found: Any = usage.get(key)
    given = cast(dict[str, Any], found) if isinstance(found, dict) else {}
    return {name: float(given[name]) for name in LIMITS if isinstance(given.get(name), int | float)}


def worst(usage: dict[str, Any], key: str) -> float:
    return max(shares(usage, key).values(), default=0.0)


def context(usage: dict[str, Any]) -> int:
    tokens = usage.get("context")
    return tokens if isinstance(tokens, int) else 0


def percent(value: float) -> str:
    return "under 1 percent" if value < 0.95 else f"about {round(value)} percent"


def spoken(found: dict[str, float]) -> str:
    """Shares of the limits in words, the weekly one left out when it's small beside the other."""
    parts = [f"{percent(value)} of {LIMITS[name]}" for name, value in found.items()
             if name == "five_hour" or value >= 0.95 or len(found) == 1]
    return " and ".join(parts)


def tokens(count: int) -> str:
    return f"{round(count / 1000)} thousand tokens" if count >= 1000 else f"{count} tokens"


def question(usage: dict[str, Any], label: str | None) -> str:
    """What's asked before an expensive turn. Yes starts over."""
    what = f"the {label} session" if label else "that session"
    why = {"expired": f"{what} has gone stale, so Claude has to reread all of it",
           "elsewhere": f"{what} was last used somewhere else, so Claude has to reread all of it",
           "model": f"changing model means {what} is reread from the start"}.get(str(usage.get("why")), f"{what} is very long")
    return (f"{why[0].upper()}{why[1:]}: {tokens(context(usage))}. Carrying on would use {spoken(shares(usage, 'next'))}. "
            "Shall I start a fresh one with a handoff instead?")


def line(usage: dict[str, Any]) -> str:
    """The figures in full, for the end of the written answer."""
    def listed(key: str) -> str:
        found = shares(usage, key)
        return ", ".join(f"{found[name]:g}% of {words}" for name, words in (("five_hour", "5 hours"), ("seven_day", "the week"))
                         if name in found)
    parts = [f"{context(usage):,} tokens in this session"]
    for key, words in (("used", "used so far: {}"), ("next", "next question: about {}"),
                       ("later", "once it's stale: about {}"), ("now", "used by everything: {}")):
        if found := listed(key):
            parts.append(words.format(found))
    return f"\n\n*{'; '.join(parts)}.*"


def summary(usage: dict[str, Any], label: str) -> str:
    """The answer to "how much has this session used"."""
    said = [f"The {label} session holds {tokens(context(usage))}."]
    if used := shares(usage, "used"):
        said.append(f"It has used {spoken(used)}.")
        said.append(f"The next question would use {spoken(shares(usage, 'next'))}"
                    + ("." if usage.get("cold") else f", or {spoken(shares(usage, 'later'))} if you leave it to go stale."))
        now = shares(usage, "now")
        said.append("In all, " + " and ".join(f"{round(v)} percent of {LIMITS[k]}" for k, v in now.items()) + " is used.")
    else:
        said.append("I can't tell how much of your limits that is.")
    if context(usage) >= LONG or worst(usage, "next") > ASK_OVER:
        said.append("I'd start a fresh one: say start fresh.")
    return " ".join(said)