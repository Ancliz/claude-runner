"""claude-runner: runs Claude Code sessions on this machine for the house's dispatcher, which hands it
requests by voice through its claude_code plugin.

    config.py   the config: where it listens, each project's folders, what a session may do
    runner.py   Runner: one turn of a session through the Claude Agent SDK
    server.py   the HTTP API the plugin calls
    logsetup.py logging, shared unchanged with the dispatcher"""

VERSION = "0.1.2"