"""Reading the projects' commits from real git repos made for the test. Every name is made up."""

import asyncio
from datetime import datetime, timedelta

from aiohttp.test_utils import TestClient, TestServer

from claude_runner.commits import commits
from claude_runner.runner import Runner
from claude_runner.server import make_app
from fakes import TOKEN, FakeClient, config, git, repo


def test_every_commit_is_read_with_its_decisions_but_no_merges(tmp_path):
    c = config(tmp_path)
    repo(tmp_path / "render-box", "Add the render queue",
         "Move backups off the box\n\nThe disk filled.\n\nDecision: render-box/decisions/0003-move-backups\nDecision: 0004")
    git(tmp_path / "render-box", "checkout", "-q", "-b", "side")
    (tmp_path / "render-box" / "side.txt").write_text("x")
    git(tmp_path / "render-box", "add", ".")
    git(tmp_path / "render-box", "commit", "-q", "-m", "On a side branch")
    git(tmp_path / "render-box", "checkout", "-q", "main")
    git(tmp_path / "render-box", "merge", "-q", "--no-ff", "-m", "Merge the side branch", "side")
    # Made within a second, so their order isn't certain
    found = {x["subject"]: x for x in asyncio.run(commits(c))}
    assert sorted(found) == ["Add the render queue", "Move backups off the box", "On a side branch"]  # no merge
    moved = found["Move backups off the box"]
    assert moved["project"] == "render-box" and moved["repo"] == "render-box" and len(moved["hash"]) == 40
    assert moved["body"].startswith("The disk filled.") and moved["decisions"] == ["render-box/decisions/0003-move-backups", "0004"]
    assert found["Add the render queue"]["decisions"] == [] and found["Add the render queue"]["body"] == ""
    assert datetime.fromisoformat(moved["date"])  # with its offset


def test_a_shared_repo_goes_with_the_project_it_s_the_main_folder_of(tmp_path):
    c = config(tmp_path)
    repo(tmp_path / "shared", "A shared script")
    c = config(tmp_path, projects={"render-box": [str(tmp_path / "render-box"), str(tmp_path / "shared")],
                                   "scripts": [str(tmp_path / "shared")]})
    found = asyncio.run(commits(c))  # render-box isn't a repo, so it's left out
    assert [(x["project"], x["repo"], x["subject"]) for x in found] == [("scripts", "shared", "A shared script")]


def test_since_leaves_out_older_commits(tmp_path):
    c = config(tmp_path)
    repo(tmp_path / "render-box", "Old one", when="2026-01-01T09:00:00+10:00")
    (tmp_path / "render-box" / "new.txt").write_text("x")
    git(tmp_path / "render-box", "add", ".")
    git(tmp_path / "render-box", "commit", "-q", "-m", "New one")
    found = asyncio.run(commits(c, datetime.now().astimezone() - timedelta(days=1)))
    assert [x["subject"] for x in found] == ["New one"]


def test_the_commits_need_the_token_and_a_good_since(tmp_path):
    repo(tmp_path / "render-box", "Add the render queue")

    async def steps():
        async with TestClient(TestServer(make_app(Runner(config(tmp_path), FakeClient)))) as http:
            denied = await http.get("/commits")
            listed = await http.get("/commits", headers={"Authorization": f"Bearer {TOKEN}"})
            since = await http.get("/commits?since=2026-01-01T00:00", headers={"Authorization": f"Bearer {TOKEN}"})
            bad = await http.get("/commits?since=yesterday", headers={"Authorization": f"Bearer {TOKEN}"})
            return denied.status, await listed.json(), (await since.json())["commits"], bad.status

    denied, listed, since, bad = asyncio.run(steps())
    assert denied == 401 and bad == 400
    assert [x["subject"] for x in listed["commits"]] == ["Add the render queue"] == [x["subject"] for x in since]

def test_repos_are_found_under_the_repos_folders_but_not_in_excluded_ones(tmp_path):
    root = tmp_path / "repos"
    repo(root / "render-box", "In a project")
    repo(root / "tools", "A loose repo")
    repo(root / "group" / "lights", "Grouped")
    repo(root / "others" / "someone-elses", "Not ours")
    repo(root / ".hidden" / "x", "Hidden")
    repo(root / "tools" / "vendor" / "inner", "Inside another repo")
    repo(root / "a" / "b" / "c" / "d" / "e" / "too-deep", "Too deep")
    c = config(tmp_path, projects={"render-box": [str(root / "render-box")]}, repos=[str(root)],
               repos_exclude=[str(root / "others")])
    found = {x["subject"]: (x["project"], x["repo"]) for x in asyncio.run(commits(c))}
    assert found == {"In a project": ("render-box", "render-box"), "A loose repo": (None, "tools"),
                     "Grouped": (None, "lights")}