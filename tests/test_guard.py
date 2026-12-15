"""The rules on what a session may do: what runs, what's asked aloud, and what's refused. All names are
made up."""

import asyncio, os

import pytest

from claude_runner.guard import Guard, Login, is_here

LOGINS = {"render-box": Login("root", "render-box.lan"), "fileserver": Login("sam", "fileserver.lan"),
          "ha": Login("sam", "homeassistant.lan"), "me": Login("sam", "desk.lan")}


async def resolve(target, options):
    user, _, host = target.rpartition("@")
    found = LOGINS[host]
    if "-l" in options:
        user = options[options.index("-l") + 1]
    return Login(user or found.user, found.host)


@pytest.fixture
def tree(tmp_path):
    for folder in ("repo", "tree/src", "tree/.git", "private"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "tree" / "out").symlink_to(tmp_path / "repo")
    return tmp_path


def check(tree, command, tool="Bash", worktree=True, cwd=None, **options):
    guard = Guard(str(tree / "tree") if worktree else None, [str(tree / "repo")], blocked=["homeassistant.lan"],
                  private=[str(tree / "private")], wrapper="/run/unsandboxed", project="render-box", resolve=resolve,
                  here=lambda host: host == "desk.lan", **options)
    given = command if isinstance(command, dict) else {"command": command, "description": "Restart the web server"}
    return asyncio.run(guard.check(tool, given, str(cwd or tree / ("tree" if worktree else "repo"))))


@pytest.mark.parametrize("command", [
    "pytest -q && echo ok | tail -1", "git add . && git commit -m 'stop the push from failing'", "git log --grep push",
    "git -C ../repo log", "git checkout HEAD~1 -- src/a.py", "git branch --show-current", "git stash list",
    "cd src && git commit -am x", "grep -rn ssh .", "rm -rf build", "rsync -a src/ build/", "echo 'git push'",
    "timeout 5 python -m pytest", "git merge main", "git commit -m \"$(cat <<'EOF'\nfix: it's done\nEOF\n)\""
])
def test_commands_run_in_the_worktree(tree, command):
    verdict = check(tree, command)
    assert (verdict.say, verdict.wrapped) == ("allow", False)


@pytest.mark.parametrize("command", [
    "git push", "git push origin HEAD", "cd src; git push", "true && git -c x=y push", "bash -c 'git push'",
    "GIT_SSH=x git push", "env git push", "echo a\ngit push", "/usr/bin/git push", "(git push)", "echo \"it's\" && git push",
    "git checkout main", "git switch dev", "git branch -f main HEAD", "git branch -D dev", "git update-ref refs/heads/main HEAD",
    "git worktree remove x", "git stash", "git config user.name x", "git remote add x y", "git tag v1", "git rebase main dev",
    "cd ../repo && git commit -am x", "git -C ../repo merge claude/job-1", "git --git-dir=../repo/.git commit -m x",
    "cd $HOME/repo && git commit -m x", "git made-up-alias", "cat <<EOF\nit's\nEOF\ngit push"
])
def test_git_changes_only_the_session_s_own_branch(tree, command):
    assert check(tree, command).say == "deny"


def test_while_reading_git_only_reads_and_the_config_decides_the_rest(tree):
    assert check(tree, "git log", worktree=False).say == "none"
    assert check(tree, "df -h", worktree=False).say == "none"
    assert check(tree, "ssh fileserver 'df -h'", worktree=False).say == "none"
    assert check(tree, "git commit -m x", worktree=False).say == "deny"
    assert check(tree, {"file_path": "a.py"}, "Edit", worktree=False).say == "deny"


def test_root_and_sudo_on_another_machine_need_a_yes_whatever_the_session(tree):
    for worktree in (True, False):
        verdict = check(tree, "ssh render-box 'systemctl restart nginx'", worktree=worktree)
        assert (verdict.say, verdict.wrapped) == ("ask", True)
        assert verdict.text == ("Claude Code wants to run this as root on render-box: systemctl restart nginx. "
                                "It says: Restart the web server. Should it go ahead?")
        verdict = check(tree, "ssh fileserver 'sudo reboot'", worktree=worktree)
        assert verdict.say == "ask" and "with sudo on fileserver: sudo reboot." in verdict.text
    for command in ("ssh root@fileserver ls", "ssh -l root fileserver ls", "ssh fileserver -l root ls",
                    "scp src/a root@fileserver:/etc/a", "rsync -a src/ render-box:/srv/"):
        assert check(tree, command).say == "ask", command


def test_another_login_runs_outside_the_sandbox(tree):
    for command in ("ssh fileserver 'df -h | tail -1; echo $HOME'", "ssh -o ConnectTimeout=5 -p 22 fileserver uptime",
                    "scp fileserver:/var/log/x.log src/x.log", "rsync -av --delete src/ fileserver:/srv/"):
        verdict = check(tree, command)
        assert (verdict.say, verdict.wrapped) == ("allow", True), command


@pytest.mark.parametrize("command", [
    # More than one plain command: this runs outside the sandbox, so nothing is left to the shell
    "ssh fileserver ls; rm -rf ~/x", "ssh fileserver ls | sh", "ssh fileserver \"$(cat ~/x)\"", "ssh fileserver `id`",
    "ssh fileserver ls > ~/x", "ssh fileserver ls\nrm x", "ssh fileserver ls &", "echo x && ssh fileserver ls", "ssh fileserver ls ~/x",
    "scp src/* fileserver:/srv", "X=1 ssh fileserver ls", "/usr/bin/ssh fileserver ls", "ssh fileserver 'ls", "sftp fileserver",
    # Options that run something here, write here or open a way in
    "ssh -o ProxyCommand='sh -c id' fileserver ls", "ssh -oLocalCommand=id fileserver ls", "ssh -F x fileserver ls",
    "ssh -E log fileserver ls", "ssh -R 80:localhost:80 fileserver ls", "ssh fileserver -o ProxyCommand=id ls",
    "scp -S ./x src/a fileserver:/a", "rsync -e ./x src/ fileserver:/a", "rsync --rsh=./x src/ fileserver:/a",
    "rsync -a --rsync-path='sudo rsync' src/ fileserver:/a", "rsync -a src/ fileserver::module", "ssh -- fileserver ls",
    # No command, machines never reached, and this one
    "ssh fileserver", "ssh ha ls", "ssh homeassistant.lan ls", "ssh me ls",
    # Paths here that aren't the session's
    "scp fileserver:/x ../repo/x", "scp fileserver:/x out/x", "scp /etc/hosts fileserver:/x", "rsync -a fileserver:/x /home/",
    "/run/unsandboxed sh -c id"
])
def test_other_ways_to_another_machine_are_refused(tree, command):
    LOGINS.setdefault("homeassistant.lan", Login("sam", "homeassistant.lan"))
    assert check(tree, command).say == "deny"


def test_a_command_too_long_to_hear_is_refused_rather_than_cut(tree):
    assert check(tree, f"ssh render-box 'echo {'a' * 300}; reboot'").say == "deny"


def test_edits_stay_in_the_worktree(tree):
    for path in ("src/a.py", str(tree / "tree" / "new.txt")):
        assert check(tree, {"file_path": path}, "Write").say == "allow"
    assert check(tree, {"notebook_path": "a.ipynb"}, "NotebookEdit").say == "allow"
    for path in ("../repo/a.py", "out/a.py", "/etc/hosts", "~/x", "", ".git/config", ".claude/settings.json", "src/.claude/x", ".mcp.json"):
        assert check(tree, {"file_path": path}, "Edit").say == "deny", path


def test_the_runner_s_own_folder_can_t_be_read(tree):
    assert check(tree, {"file_path": "../private/env"}, "Read").say == "deny"
    assert check(tree, {"path": str(tree / "private")}, "Grep").say == "deny"
    assert check(tree, {"file_path": "src/a.py"}, "Read").say == "none"


def test_with_approvals_every_edit_and_command_is_asked(tree):
    assert check(tree, "pytest -q", approvals=True).text.startswith("Claude Code wants to run this: pytest -q.")
    assert check(tree, {"file_path": "src/a.py"}, "Edit", approvals=True).text == (
        "Claude Code wants to change src/a.py in render box. Should it go ahead?")
    verdict = check(tree, "ssh fileserver 'df -h'", approvals=True)
    assert (verdict.say, verdict.wrapped) == ("ask", True)
    assert check(tree, "git push", approvals=True).say == "deny"


def test_this_machine_is_known():
    assert is_here("localhost") and is_here("127.0.0.1") and not is_here("192.0.2.1") and not is_here("no-such-host.invalid")