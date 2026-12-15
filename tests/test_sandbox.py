"""The real Claude Code, with its hooks and sandbox, against a fake API on this machine: nothing is sent to
Claude. It checks what the runner counts on but doesn't do itself, so a new version that changes it is
noticed. Skipped where there's no sandbox."""

import asyncio, functools, shutil, subprocess

import pytest

from claude_runner import guard, runner as module
from claude_runner.runner import SAID_NO, START_TOOL, Runner, sdk_client
from claude_runner.usage import Usage, ask_claude_code, limits
from fake_api import FakeApi
from fakes import config, git, repo

pytestmark = pytest.mark.skipif(not all(map(shutil.which, ("bwrap", "socat", "ssh"))), reason="needs bubblewrap, socat and ssh")


def bash(command):
    return "Bash", {"command": command, "description": "Try it"}


def test_changes_stay_in_the_worktree_and_root_s_command_waits_for_a_yes(tmp_path, monkeypatch):
    async def login(target, options):
        return guard.Login("root", "render-box.invalid")
    monkeypatch.setattr(module, "Guard", functools.partial(guard.Guard, resolve=login))
    home, yours = tmp_path / "claude", tmp_path / "render-box"
    repo(yours, "one")
    git(yours, "config", "user.name", "Test")
    git(yours, "config", "user.email", "test@example.invalid")
    git(yours, "branch", "dev")
    root = "ssh -o ConnectTimeout=2 root@render-box.invalid 'reboot'"
    script = [
        ("Write", {"file_path": str(yours / "no.txt"), "content": "x"}), (START_TOOL, {}), "Starting.",  # 0, 1
        ("Write", {"file_path": str(tmp_path / "worktrees/render-box/job-1/fix.py"), "content": "print('fixed')\n"}),  # 2
        bash("python3 fix.py && git add fix.py && git commit -q -m 'fix: it' && git log --format=%s -1"),  # 3
        bash(f"python3 -c \"open('{yours}/no.txt', 'w')\""),  # 4: what the rules can't see, the sandbox stops
        bash(f"python3 -c \"open('{yours}/.git/hooks/post-commit', 'w')\""),  # 5
        bash("python3 -c \"import socket; socket.create_connection(('127.0.0.1', int(open('port').read())), 2)\""),  # 6
        bash("git push"), bash(root), bash(root), "SAY: Fixed."  # 7, 8, 9
    ]

    async def main():
        api = FakeApi(script)
        await api.start()

        def client(options):
            options.env = {**options.env, "ANTHROPIC_BASE_URL": api.url, "ANTHROPIC_API_KEY": "fake", "CLAUDE_CONFIG_DIR": str(home),
                           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_TMPDIR": str(tmp_path / "tmp")}
            tree = tmp_path / "worktrees/render-box/job-1"
            if tree.exists():
                (tree / "port").write_text(api.url.rpartition(":")[2])
            return sdk_client(options)
        (tmp_path / "tmp").mkdir()
        runner = Runner(config(tmp_path, changes=["render-box"], setting_sources=["project"]), client)
        answers, events = [False, True], []
        try:
            async for event in runner.turn("fix it", "render-box", branch="job-1", effort="high"):
                events.append(event)
                if event["event"] == "ask":
                    runner.answer(event["id"], answers.pop(0))
        finally:
            await api.stop()
        return events, api.results

    events, results = asyncio.run(main())
    assert not (yours / "no.txt").exists() and not (yours / ".git/hooks/post-commit").exists()
    assert "fix: it" in results[3]
    assert "Read-only" in results[4] and "Read-only" in results[5] and "Error" in results[6]
    assert "pushing is never allowed" in results[7] and SAID_NO in results[8]
    assert "Could not resolve hostname" in results[9]  # it ran, outside the sandbox
    assert sum(e["event"] == "ask" for e in events) == 2
    done = events[-1]
    assert done["text"] == "SAY: Fixed." and done["changes"]["commits"] == ["fix: it"]
    branches = subprocess.run(["git", "-C", str(yours), "for-each-ref", "--format=%(refname:short) %(subject)", "refs/heads"],
                              capture_output=True, text=True).stdout.split("\n")[:3]
    assert branches == ["claude/job-1 fix: it", "dev one", "main one"]
    # What it saved can be read for what it used, and for a handoff
    usage = Usage(str(tmp_path / "kept"), no_limits, str(home / "projects"))
    report, digest = asyncio.run(usage.report(done["session"])), usage.digest(done["session"])
    assert report is not None and report["context"] == 2 and report["why"] != "elsewhere"
    assert digest is not None and digest.startswith("Asked: fix it") and "SAY: Fixed." in digest and "fix.py" in digest


async def no_limits():
    return {}


def test_claude_code_still_says_what_is_used(tmp_path, monkeypatch):
    """The SDK has no method for this, so a new version could drop it. A made-up key has no limits to say."""
    for name, value in (("ANTHROPIC_API_KEY", "fake"), ("ANTHROPIC_BASE_URL", "http://127.0.0.1:9"),
                        ("CLAUDE_CONFIG_DIR", str(tmp_path)), ("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")):
        monkeypatch.setenv(name, value)
    answer = asyncio.run(ask_claude_code())
    assert "rate_limits" in answer and limits(answer) == {}