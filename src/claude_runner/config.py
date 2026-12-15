"""The runner's config: where it listens, the token the dispatcher sends, which folders each project
works in, what a session may do, and where the household's memory is. Read from a YAML file (see
config/runner.example.yaml); the tokens come from the environment, so they aren't in the file."""

import os
from dataclasses import dataclass, field
from typing import Any, cast

import yaml

# Read-only tools, the default for an errand
READ_ONLY = ["Read", "Grep", "Glob", "WebSearch", "WebFetch"]
# Offered only to a session in its own worktree, whatever the config says (see guard.py)
EDITING = ["Edit", "Write", "NotebookEdit"]
# Taken out of the runner's environment before Claude Code starts, so a session can't use them
# ANTHROPIC_API_KEY so Claude Code signs in as you, on the subscription, rather than billing the key
DROP_ENV = ["CLAUDE_RUNNER_TOKEN", "CLAUDE_RUNNER_MEMORY_TOKEN", "DISPATCH_MCP_TOKEN", "ANTHROPIC_API_KEY", "HA_TOKEN",
            "DISPATCH_HA_TOKEN", "SUPERVISOR_TOKEN"]
# The dispatcher's memory server, as a session reaches it, and its tools, which a session is allowed when
# the runner has the memory's token
MEMORY_URL = "http://127.0.0.1:11437/mcp"
MEMORY_TOOLS = ["mcp__memory__search_memory", "mcp__memory__read_memory", "mcp__memory__remember",
                "mcp__memory__link_memory", "mcp__memory__propose_decision"]


# Where the worktrees sessions make changes in go
WORKTREES = "~/.local/share/claude-runner/worktrees"
# The runner's own folder, with the tokens a session must not read: one could answer its own questions
PRIVATE = "~/.config/claude-runner"


# How hard Claude can be told to think, least first
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


class ConfigError(ValueError):
    """The config can't be used; the message says where."""


@dataclass(frozen=True)
class Config:
    """`projects` maps a notes project to its folders, absolute: a session starts in the first, and
    may read the rest. `default` is the folders for a request in no project, empty to refuse one.
    `external` is where sessions started elsewhere (the CLI, an editor) may be continued from, on top
    of the project and default folders. `changes` are the projects whose sessions may change things, each
    in its own worktree under `worktrees`, where its commands reach only `domains` on the network.
    `blocked_hosts` are machines no session may reach over ssh."""
    token: str
    projects: dict[str, list[str]]
    default: list[str] = field(default_factory=list[str])
    host: str = "127.0.0.1"
    port: int = 11438
    model: str | None = None
    effort: str | None = None  # how hard a session thinks, one of EFFORTS, unless its turn says
    allowed_tools: list[str] = field(default_factory=lambda: list(READ_ONLY))
    disallowed_tools: list[str] = field(default_factory=list[str])
    setting_sources: list[str] = field(default_factory=lambda: ["user", "project", "local"])
    minutes: float = 20
    budget_usd: float | None = None
    concurrency: int = 2
    drop_env: list[str] = field(default_factory=lambda: list(DROP_ENV))
    external: list[str] = field(default_factory=list[str])
    memory_url: str = MEMORY_URL
    # Where to find the git repos whose commits go in the memory, on top of the projects' folders, and
    # folders under them to leave out, such as other people's software
    repos: list[str] = field(default_factory=list[str])
    repos_exclude: list[str] = field(default_factory=list[str])
    changes: list[str] = field(default_factory=list[str])
    worktrees: str = field(default_factory=lambda: os.path.expanduser(WORKTREES))
    domains: list[str] = field(default_factory=list[str])
    blocked_hosts: list[str] = field(default_factory=list[str])
    memory_token: str = ""  # CLAUDE_RUNNER_MEMORY_TOKEN, the dispatcher's DISPATCH_MCP_TOKEN; "" for no memory

    def allows(self, cwd: str | None) -> bool:
        """Whether a session that runs in `cwd` may be continued: it's in, or under, a project's
        folder, a default folder or an external one."""
        if not cwd:
            return False
        path = os.path.normpath(cwd)
        roots = [*(f for folders in self.projects.values() for f in folders), *self.default, *self.external]
        return any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in roots)

    def project_of(self, cwd: str | None) -> str | None:
        """The project whose first folder `cwd` is in, or under, if any."""
        if not cwd:
            return None
        path = os.path.normpath(cwd)
        for project, folders in self.projects.items():
            root = folders[0]
            if path == root or path.startswith(root.rstrip(os.sep) + os.sep):
                return project
        return None

    def folders(self, project: str | None) -> list[str]:
        """The folders a session for `project` works in. Raises ConfigError for one that has none."""
        if project is None:
            if not self.default:
                raise ConfigError("there's no folder for a request in no project")
            return self.default
        if project not in self.projects:
            raise ConfigError(f"there's no folder for the project {project}")
        return self.projects[project]


def strings(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):  # pyright: ignore[reportUnknownVariableType]
        raise ConfigError(f"{where} must be a list of strings")
    return list(value)  # pyright: ignore[reportUnknownArgumentType]


def folders(value: Any, where: str) -> list[str]:
    """Folders, with ~ expanded; each must be absolute and exist."""
    out: list[str] = []
    for folder in strings(value, where):
        path = os.path.expanduser(folder)
        if not os.path.isabs(path):
            raise ConfigError(f"{where}: {folder} isn't an absolute path")
        if not os.path.isdir(path):
            raise ConfigError(f"{where}: {folder} isn't a folder")
        out.append(os.path.normpath(path))
    return out


def parse(raw: Any, token: str, memory_token: str = "") -> Config:
    """A Config from the YAML's contents. Raises ConfigError."""
    if not token:
        raise ConfigError("CLAUDE_RUNNER_TOKEN isn't set: the dispatcher must send it, so it's required")
    if not isinstance(raw, dict):
        raise ConfigError("the config must be a mapping")
    raw = cast(dict[str, Any], raw)
    known = {"listen", "projects", "default", "model", "effort", "allowed_tools", "disallowed_tools", "setting_sources",
             "minutes", "budget_usd", "concurrency", "drop_env", "external", "memory_url", "repos", "repos_exclude",
             "changes", "worktrees", "domains", "blocked_hosts"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"unknown setting(s): {', '.join(unknown)}")
    projects_raw: Any = raw.get("projects") or {}
    if not isinstance(projects_raw, dict):
        raise ConfigError("projects must map each project to its folders")
    projects: dict[str, list[str]] = {}
    for name, value in cast(dict[str, Any], projects_raw).items():
        found = folders(value, f"projects.{name}")
        if not found:
            raise ConfigError(f"projects.{name} has no folders")
        projects[str(name)] = found
    listen_raw: Any = raw.get("listen") or {}
    if not isinstance(listen_raw, dict):
        raise ConfigError("listen must have host and port")
    listen = cast(dict[str, Any], listen_raw)
    allowed = strings(raw.get("allowed_tools", READ_ONLY), "allowed_tools")
    editing = [tool for tool in allowed if tool.split("(")[0] in EDITING]
    if editing:
        raise ConfigError(f"allowed_tools: {', '.join(editing)} can't be allowed here: list the project under changes")
    try:
        minutes = float(raw.get("minutes", 20))
        budget = raw.get("budget_usd")
        budget = None if budget is None else float(budget)
        concurrency = int(raw.get("concurrency", 2))
        port = int(listen.get("port", 11438))
    except (TypeError, ValueError) as err:
        raise ConfigError(f"a number is wrong: {err}") from None
    if minutes <= 0 or concurrency < 1 or (budget is not None and budget <= 0):
        raise ConfigError("minutes and budget_usd must be above 0, and concurrency at least 1")
    model = raw.get("model")
    if model is not None and not isinstance(model, str):
        raise ConfigError("model must be a model's name")
    effort = raw.get("effort")
    if effort is not None and effort not in EFFORTS:
        raise ConfigError(f"effort must be one of {', '.join(EFFORTS)}")
    memory_url = raw.get("memory_url", MEMORY_URL)
    if not isinstance(memory_url, str) or not memory_url.startswith(("http://", "https://")):
        raise ConfigError("memory_url must be the dispatcher's memory server, like http://127.0.0.1:11437/mcp")
    changes = strings(raw.get("changes"), "changes")
    missing = [p for p in changes if p not in projects]
    if missing:
        raise ConfigError(f"changes: {', '.join(missing)} isn't one of the projects")
    worktrees = raw.get("worktrees", WORKTREES)
    if not isinstance(worktrees, str) or not os.path.isabs(os.path.expanduser(worktrees)):
        raise ConfigError("worktrees must be an absolute path")
    return Config(
        token=token,
        projects=projects,
        default=folders(raw.get("default"), "default"),
        host=str(listen.get("host", "127.0.0.1")),
        port=port,
        model=model,
        effort=effort,
        allowed_tools=allowed,
        disallowed_tools=sorted(set(strings(raw.get("disallowed_tools"), "disallowed_tools"))),
        setting_sources=strings(raw.get("setting_sources", ["user", "project", "local"]), "setting_sources"),
        minutes=minutes,
        budget_usd=budget,
        concurrency=concurrency,
        drop_env=sorted(set(strings(raw.get("drop_env"), "drop_env")) | set(DROP_ENV)),
        external=folders(raw.get("external"), "external"),
        memory_url=memory_url,
        memory_token=memory_token,
        changes=changes,
        worktrees=os.path.normpath(os.path.expanduser(worktrees)),
        domains=strings(raw.get("domains"), "domains"),
        blocked_hosts=strings(raw.get("blocked_hosts"), "blocked_hosts"),
        repos=folders(raw.get("repos"), "repos"),
        repos_exclude=[os.path.normpath(os.path.expanduser(p)) for p in strings(raw.get("repos_exclude"), "repos_exclude")]
    )


def load(path: str, token: str, memory_token: str = "") -> Config:
    """Read the config file. Raises ConfigError."""
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    except OSError as err:
        raise ConfigError(f"cannot read {path}: {err.strerror}") from None
    except yaml.YAMLError as err:
        raise ConfigError(f"{path} isn't valid YAML: {err}") from None
    return parse(raw, token, memory_token)