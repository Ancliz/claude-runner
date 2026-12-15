#!/usr/bin/env bash
# Install or update the runner, then (re)start it. Safe to run again: each step only does what's missing.
#
#   ./install.sh               install or update the runner, and restart it
#   ./install.sh --dispatcher  also rebuild and restart the dispatcher, which loads the claude_code plugin
#                              from src/claude_code, so a change to the plugin needs this
#
# First run: it copies config/runner.example.yaml to ~/.config/claude-runner/runner.yaml and stops, for
# you to edit it; it makes the shared tokens in ~/.config/claude-runner/env, which the dispatcher's .env
# needs too: CLAUDE_RUNNER_TOKEN, the same value, and CLAUDE_RUNNER_MEMORY_TOKEN's value as
# DISPATCH_MCP_TOKEN, for sessions to reach the household's memory.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG="$HOME/.config/claude-runner"
UNITS="$HOME/.config/systemd/user"
DISPATCHER=0
for arg in "$@"; do
    case "$arg" in
        --dispatcher) DISPATCHER=1 ;;
        -h|--help) sed -n '2,/^set -euo/{/^set -euo/d;p}' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
    esac
done
cd "$HERE"

echo "== Python environment"
if [ ! -x .venv/bin/python ]; then
    conda env create -p .venv -f environment.yml
else
    # The runner, and the dispatcher from its sibling folder (for the plugin's tests), with their dependencies
    .venv/bin/pip install -q -e '.[runner]' -e ../dispatcher
fi

echo "== Config"
mkdir -p "$CONFIG"
if [ ! -f "$CONFIG/runner.yaml" ]; then
    cp config/runner.example.yaml "$CONFIG/runner.yaml"
    echo "Made $CONFIG/runner.yaml from the example. Edit it (listen.host, projects), then run this again."
    exit 1
fi
if [ ! -f "$CONFIG/env" ]; then
    (umask 077 && printf 'CLAUDE_RUNNER_TOKEN=%s\n' "$(openssl rand -hex 32)" > "$CONFIG/env")
    echo "Made the shared token in $CONFIG/env. Put the same CLAUDE_RUNNER_TOKEN in the dispatcher's .env."
fi
if ! grep -q '^CLAUDE_RUNNER_MEMORY_TOKEN=' "$CONFIG/env"; then
    printf 'CLAUDE_RUNNER_MEMORY_TOKEN=%s\n' "$(openssl rand -hex 32)" >> "$CONFIG/env"
    echo "Made the memory's token in $CONFIG/env. Put its value in the dispatcher's .env as DISPATCH_MCP_TOKEN."
fi
chmod 600 "$CONFIG/env"

command -v bwrap >/dev/null && command -v socat >/dev/null ||
    echo "Sessions can't change anything (changes: in the config) without bubblewrap and socat: install them for the sandbox."

echo "== Service"
mkdir -p "$UNITS"
install -m 644 systemd/claude-runner.service "$UNITS/claude-runner.service"
systemctl --user daemon-reload
systemctl --user enable claude-runner >/dev/null
systemctl --user restart claude-runner

# Where it listens, from its config
read -r HOST PORT < <(.venv/bin/python -c '
import sys, yaml
listen = (yaml.safe_load(open(sys.argv[1])) or {}).get("listen") or {}
print(listen.get("host", "127.0.0.1"), listen.get("port", 11438))' "$CONFIG/runner.yaml")
for _ in $(seq 20); do
    if HEALTH="$(curl -fsS --max-time 2 "http://$HOST:$PORT/health" 2>/dev/null)"; then
        echo "The runner is up at $HOST:$PORT: $HEALTH"
        break
    fi
    sleep 0.5
done
if [ -z "${HEALTH:-}" ]; then
    echo "The runner didn't answer at $HOST:$PORT. See: journalctl --user -u claude-runner -n 50" >&2
    exit 1
fi

if [ "$DISPATCHER" = 1 ]; then
    echo "== Dispatcher"
    (cd ../dispatcher && docker compose up -d --build)
    for _ in $(seq 60); do
        if PLUGINS="$(curl -fsS --max-time 2 http://127.0.0.1:11437/health 2>/dev/null)"; then
            break
        fi
        sleep 1
    done
    case "${PLUGINS:-}" in
        *claude_code*) echo "The dispatcher is up with the claude_code plugin: $PLUGINS" ;;
        "") echo "The dispatcher didn't answer on 11437. See: docker compose -f ../dispatcher/compose.yaml logs" >&2; exit 1 ;;
        *) echo "The dispatcher is up but without the claude_code plugin: $PLUGINS" >&2; exit 1 ;;
    esac
fi