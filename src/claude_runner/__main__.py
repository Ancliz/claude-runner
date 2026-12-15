"""Running the runner: python -m claude_runner [--config FILE]. The token is CLAUDE_RUNNER_TOKEN, and the
memory's, if sessions are to have it, CLAUDE_RUNNER_MEMORY_TOKEN."""

import argparse, logging, os, sys

from aiohttp import web

from claude_runner import VERSION, logsetup
from claude_runner.config import ConfigError, load
from claude_runner.runner import Runner
from claude_runner.server import make_app

log = logging.getLogger("claude_runner")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main() -> None:
    p = argparse.ArgumentParser(prog="claude-runner", description="Runs Claude Code sessions for the house's dispatcher.")
    p.add_argument("--config", default=os.environ.get("CLAUDE_RUNNER_CONFIG", "~/.config/claude-runner/runner.yaml"))
    args = p.parse_args()
    logsetup.setup("claude-runner", ROOT)
    try:
        config = load(args.config, os.environ.get("CLAUDE_RUNNER_TOKEN", ""), os.environ.get("CLAUDE_RUNNER_MEMORY_TOKEN", ""))
    except ConfigError as err:
        sys.exit(f"claude-runner: {err}")
    # Claude Code is started from this process, so it would inherit these
    dropped = [name for name in config.drop_env if os.environ.pop(name, None) is not None]
    log.info("claude-runner %s listening on %s:%d with %d project(s), %s", VERSION, config.host, config.port,
             len(config.projects), "with the household's memory" if config.memory_token else "without the memory",
             extra={"event": "started", "projects": len(config.projects), "dropped_env": dropped,
                    "memory": bool(config.memory_token)})
    # A turn stops as soon as the dispatcher drops its connection, rather than working on, and using the
    # subscription, until it next has something to send
    web.run_app(make_app(Runner(config)), host=config.host, port=config.port, print=None, handler_cancellation=True)


if __name__ == "__main__":
    main()