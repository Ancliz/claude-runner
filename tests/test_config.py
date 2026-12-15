"""The runner's config: what it takes, and what it refuses."""

import os

import pytest

from claude_runner.config import ConfigError, parse


def test_a_config_is_read_with_defaults(tmp_path):
    (tmp_path / "render-box").mkdir()
    c = parse({"projects": {"render-box": [str(tmp_path / "render-box")]}}, "t")
    assert c.folders("render-box") == [str(tmp_path / "render-box")]
    assert c.host == "127.0.0.1" and c.port == 11438
    assert "Read" in c.allowed_tools
    assert c.changes == [] and os.path.isabs(c.worktrees)
    assert {"CLAUDE_RUNNER_TOKEN", "ANTHROPIC_API_KEY", "HA_TOKEN"} <= set(c.drop_env)


def test_home_is_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "repo").mkdir()
    c = parse({"projects": {"x": "~/repo"}, "default": ["~/repo"]}, "t")
    assert c.folders("x") == [str(tmp_path / "repo")] and c.folders(None) == [str(tmp_path / "repo")]


@pytest.mark.parametrize("raw, token, error", [
    ({}, "", "CLAUDE_RUNNER_TOKEN"),
    ([], "t", "mapping"),
    ({"colour": "red"}, "t", "unknown setting"),
    ({"projects": {"x": ["relative/path"]}}, "t", "absolute"),
    ({"projects": {"x": ["/no/such/folder/anywhere"]}}, "t", "isn't a folder"),
    ({"projects": {"x": []}}, "t", "no folders"),
    ({"allowed_tools": ["Read", "Edit"]}, "t", "under changes"),
    ({"allowed_tools": ["Write(src/**)"]}, "t", "under changes"),
    ({"changes": ["render-box"]}, "t", "isn't one of the projects"),
    ({"worktrees": "relative"}, "t", "absolute"),
    ({"minutes": 0}, "t", "above 0"),
    ({"concurrency": "lots"}, "t", "number"),
    ({"memory_url": "127.0.0.1:11437/mcp"}, "t", "memory_url"),
    ({"memory_url": 5}, "t", "memory_url")
])
def test_a_bad_config_is_refused(raw, token, error):
    with pytest.raises(ConfigError, match=error):
        parse(raw, token)


def test_the_memory_is_where_the_dispatcher_serves_it_and_its_token_comes_from_the_environment():
    c = parse({}, "t")
    assert (c.memory_url, c.memory_token) == ("http://127.0.0.1:11437/mcp", "")
    c = parse({"memory_url": "http://172.17.0.2:11437/mcp"}, "t", "m")
    assert (c.memory_url, c.memory_token) == ("http://172.17.0.2:11437/mcp", "m")
    assert {"CLAUDE_RUNNER_MEMORY_TOKEN", "DISPATCH_MCP_TOKEN"} <= set(c.drop_env)


def test_repos_folders_must_be_there_but_excluded_ones_needn_t_be(tmp_path):
    c = parse({"repos": [str(tmp_path)], "repos_exclude": ["~/repos/others"]}, "t")
    assert c.repos == [str(tmp_path)] and c.repos_exclude == [os.path.expanduser("~/repos/others")]
    with pytest.raises(ConfigError, match="repos"):
        parse({"repos": ["/no/such/folder/anywhere"]}, "t")


def test_a_project_without_folders_is_refused(tmp_path):
    c = parse({}, "t")
    with pytest.raises(ConfigError, match="no folder for the project homelab"):
        c.folders("homelab")
    with pytest.raises(ConfigError, match="no project"):
        c.folders(None)