"""The versions the plugin works with. It uses the dispatcher's own modules, so an older dispatcher breaks it,
and a newer one might. The runner is a service of its own, restarted separately, so the two can differ for a
while; an older one only lacks some commands.

Raise these when the plugin starts using something newer, or has been tested with a newer dispatcher."""

import logging, re

from dispatcher.plugins import PluginError
from dispatcher.service import VERSION

log = logging.getLogger("dispatcher.plugins.claude_code")

# The oldest dispatcher it works with, and the first it hasn't been tested with
DISPATCHER = ("0.5.0", "0.6")
# The oldest runner
RUNNER = "0.2.0"


def parts(version: str) -> tuple[int, ...]:
    """A version's numbers, for comparing: "0.10.2" is (0, 10, 2)."""
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


def check_dispatcher(version: str = VERSION) -> None:
    """Raises PluginError for a dispatcher that's too old; one that's newer than tested is only warned about."""
    oldest, untested = DISPATCHER
    if parts(version) < parts(oldest):
        raise PluginError(f"claude_code needs dispatcher {oldest} or later; this is {version}")
    if parts(version) >= parts(untested):
        log.warning("claude_code hasn't been tested with dispatcher %s, only up to before %s", version, untested,
                    extra={"event": "untested_version", "version": version, "tested_before": untested})


def old_runner(version: str) -> bool:
    return parts(version) < parts(RUNNER)