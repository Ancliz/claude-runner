"""The runner's config: what it takes, and what it refuses."""

import pytest

from claude_runner.config import EDITING, ConfigError, parse


def test_a_config_is_read_with_defaults(tmp_path):
    (tmp_path / "render-box").mkdir()
    c = parse({"projects": {"render-box": [str(tmp_path / "render-box")]}}, "t")
    assert c.folders("render-box") == [str(tmp_path / "render-box")]
    assert c.host == "127.0.0.1" and c.port == 11438
    assert "Read" in c.allowed_tools
    assert set(EDITING) <= set(c.disallowed_tools)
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
    ({"allowed_tools": ["Read", "Edit"]}, "t", "worktree"),
    ({"allowed_tools": ["Write(src/**)"]}, "t", "worktree"),
    ({"minutes": 0}, "t", "above 0"),
    ({"concurrency": "lots"}, "t", "number")
])
def test_a_bad_config_is_refused(raw, token, error):
    with pytest.raises(ConfigError, match=error):
        parse(raw, token)


def test_a_project_without_folders_is_refused(tmp_path):
    c = parse({}, "t")
    with pytest.raises(ConfigError, match="no folder for the project homelab"):
        c.folders("homelab")
    with pytest.raises(ConfigError, match="no project"):
        c.folders(None)