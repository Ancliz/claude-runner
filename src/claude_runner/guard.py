"""The rules on what a session may do, checked before every tool call by a PreToolUse hook (see
runner.Runner.hook), since Claude Code only asks about calls its own rules don't already allow.

- **Edits** stay in the session's worktree, and out of its `.git`, `.claude` and `.mcp.json`.
- **Commands in a worktree** run freely, in Claude Code's sandbox: they can write to the worktree and
  the repo's git data, and reach no network but the config's `domains`.
- **git** may read anything, but change only the session's own branch: no pushing, switching branches,
  or moving, deleting or committing to another.
- **ssh, scp and rsync to another machine** must be a whole command of their own, with options that
  can't run anything here. `ssh -G` says which login they'd use, without connecting: root's, or a remote
  command that uses sudo, always needs a spoken yes. They run outside the sandbox, which has no network
  or SSH keys.
- With **approvals** on, every edit and command in a worktree needs a spoken yes.

The sandbox is a wall; reading commands is best-effort, a rule rather than a wall: a script can move one
of the repo's branches, say, without this seeing it. Reasons go to Claude, so it can do it another way or
say what it couldn't do; they and the questions are never logged."""

import asyncio, os, re, shlex, socket
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from claude_runner.config import EDITING

# A command longer than this can't be judged by ear, so it's refused rather than asked cut short
SPOKEN_CHARS = 240
SSH_SECONDS = 10

REMOTE = ("ssh", "scp", "rsync")
# Options that can't run a command here, write a file here or open a way in: those with no value, then
# those with one. Anything else is refused
SSH_FLAGS, SSH_VALUES = set("46CTanqtvx"), set("ilop")
SCP_FLAGS, SCP_VALUES = set("346BCTpqrv"), set("Pilo")
SSH_SETTINGS = {"batchmode", "connecttimeout", "connectionattempts", "loglevel", "passwordauthentication", "port",
                "requesttty", "serveralivecountmax", "serveraliveinterval", "user"}
RSYNC_FLAGS = set("AHPXacghilnopqrtuvxz")
RSYNC_LONG = {"--archive", "--checksum", "--compress", "--delete", "--dry-run", "--human-readable", "--itemize-changes",
              "--partial", "--progress", "--quiet", "--recursive", "--stats", "--update", "--verbose"}
RSYNC_LONG_VALUES = {"--bwlimit", "--exclude", "--include", "--timeout"}

# git commands that only read, which may look at any repo
GIT_READS = {"blame", "cat-file", "describe", "diff", "for-each-ref", "grep", "log", "ls-files", "ls-tree", "merge-base",
             "name-rev", "rev-list", "rev-parse", "shortlog", "show", "status", "version"}
# Those that change the branch that's checked out, which in a worktree is the session's own
GIT_WRITES = {"add", "am", "apply", "cherry-pick", "clean", "commit", "merge", "mv", "reset", "restore", "revert", "rm"}
# Those that read with only these arguments first, and can change what's shared with the user otherwise
GIT_LISTS = {"config": {"--get", "--list", "-l"}, "remote": {"", "-v", "get-url"}, "stash": {"list", "show"},
             "tag": {"", "-l", "--list"}, "worktree": {"list"}}
GIT_BRANCH = {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--list", "--show-current"}
GIT_VALUES = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}

# Words that may come before a command's name
PREFIXES = {"!", "{", "command", "do", "elif", "else", "env", "exec", "if", "nice", "nohup", "then", "time", "until",
            "while", "xargs"}
SEPARATORS = set(";&|()\n")
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
SUDO = re.compile(r"\b(sudo|doas|su|pkexec|run0)\b")
# Parts of a worktree Claude Code or git take instructions from
KEPT = {".git", ".claude", ".mcp.json"}

HINT = ("Run ssh, scp or rsync as a whole command of its own, with nothing before or after it and the remote command in "
        "single quotes, like: ssh host 'df -h | tail -1'")


class Refused(Exception):
    """The call may not run; the message tells Claude why."""


@dataclass(frozen=True)
class Verdict:
    """`allow` runs the call (with `wrapped`, outside the sandbox), `deny` refuses it with `text` as the
    reason, `ask` needs a spoken yes to `text`, and `none` leaves it to Claude Code's own rules."""
    say: Literal["allow", "deny", "ask", "none"]
    text: str = ""
    wrapped: bool = False


@dataclass(frozen=True)
class Login:
    """What ssh would connect to: the login, and the real host name behind what was typed."""
    user: str
    host: str


@dataclass
class Remote:
    """A parsed ssh, scp or rsync: the machines it reaches, each with the options to ask `ssh -G` with,
    the command run there, and the paths here that it reads and writes."""
    targets: list[tuple[str, list[str]]]
    command: str = ""
    reads: list[str] = field(default_factory=list[str])
    writes: list[str] = field(default_factory=list[str])


async def login(target: str, options: Sequence[str]) -> Login:
    """Who ssh would log in as, and where, from `ssh -G`, which reads the config without connecting."""
    try:
        proc = await asyncio.create_subprocess_exec("ssh", "-G", *options, target, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        raise Refused("ssh can't be run here") from None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), SSH_SECONDS)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise Refused("ssh took too long to say who it would log in as") from None
    found = dict(line.split(" ", 1) for line in out.decode("utf-8", "replace").splitlines() if " " in line)
    if proc.returncode != 0 or "user" not in found or "hostname" not in found:
        raise Refused("ssh can't say who it would log in as, so it isn't run")
    return Login(found["user"], found["hostname"])


def is_here(host: str) -> bool:
    """Whether a host name is this machine: one of its addresses can be bound to. ssh to here would get
    round the sandbox."""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    for family, kind, proto, _, address in found:
        try:
            with socket.socket(family, kind, proto) as s:
                s.bind((address[0], 0, *address[2:]))
            return True
        except OSError:
            continue
    return False


def plain_words(command: str) -> list[str]:
    """The words of one plain command, as the shell would pass them. Raises Refused if the shell would do
    anything else with it: a second command, a pipe, a redirect, or anything it fills in. This runs
    outside the sandbox, so nothing here may be left to the shell."""
    quote = ""
    i = 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\":
            i += 1
        elif c in "`$":
            raise Refused(HINT)
        elif quote == '"':
            quote = "" if c == '"' else quote
        elif c in "'\"":
            quote = c
        elif c in ";&|<>(){}*?[]~#!\n\r":
            raise Refused(HINT)
        i += 1
    try:
        return shlex.split(command)
    except ValueError:
        raise Refused(HINT) from None


def ssh_setting(value: str) -> str:
    name = re.split(r"[=\s]", value.strip(), maxsplit=1)[0].lower()
    if name not in SSH_SETTINGS:
        raise Refused(f"the ssh setting {name} isn't allowed")
    return value


def options(words: list[str], flags: set[str], values: set[str]) -> tuple[list[tuple[str, str | None]], list[str]]:
    """The leading options of `words`, as (letter, value), and what's after them."""
    found: list[tuple[str, str | None]] = []
    while words and words[0].startswith("-") and words[0] != "-":
        word, words = words[0], words[1:]
        rest = word[1:]
        while rest:
            letter, rest = rest[0], rest[1:]
            if letter in values:
                if not rest:
                    if not words:
                        raise Refused(f"-{letter} needs a value")
                    rest, words = words[0], words[1:]
                found.append((letter, ssh_setting(rest) if letter == "o" else rest))
                break
            if letter not in flags:
                raise Refused(f"the option -{letter} isn't allowed")
            found.append((letter, None))
    return found, words


def connecting(found: Sequence[tuple[str, str | None]], port: str) -> list[str]:
    """The options that decide the login, as ssh takes them; `port` is the letter for the port."""
    out: list[str] = []
    for letter, value in found:
        if value is not None and letter in (port, "o"):
            out += ["-p" if letter == port else "-o", value]
    return out


def target_ok(target: str) -> str:
    if not target or target.startswith("-") or "://" in target:
        raise Refused("name the machine as host or user@host")
    return target


def parse_ssh(words: list[str]) -> Remote:
    found, rest = options(words, SSH_FLAGS, SSH_VALUES)
    if not rest:
        raise Refused("ssh needs a machine")
    target = target_ok(rest[0])
    more, command = options(rest[1:], SSH_FLAGS, SSH_VALUES)  # ssh takes options after the host too
    if not command:
        raise Refused("ssh needs a command to run there: there's no one to type at it")
    found += more
    asked = connecting(found, "p")
    for letter, value in found:
        if letter == "l" and value is not None:
            asked += ["-l", value]
    return Remote([(target, asked)], " ".join(command))


def copying(operands: list[str], asked: list[str]) -> Remote:
    """What a copy from all but the last of `operands` to the last reaches and touches."""
    remote = Remote([])
    for i, operand in enumerate(operands):
        head, colon, rest = operand.partition(":")
        if "://" in operand or (colon and rest.startswith(":")):
            raise Refused("copy with host:path, over ssh")
        if colon and "/" not in head:
            remote.targets.append((target_ok(head), asked))
        elif i == len(operands) - 1:
            remote.writes.append(operand)
        else:
            remote.reads.append(operand)
    return remote


def parse_scp(words: list[str]) -> Remote:
    found, operands = options(words, SCP_FLAGS, SCP_VALUES)
    if len(operands) < 2 or any(o.startswith("-") for o in operands):
        raise Refused("scp needs its options first, then what to copy and where to")
    return copying(operands, connecting(found, "P"))


def parse_rsync(words: list[str]) -> Remote:
    operands: list[str] = []
    words = list(words)
    while words:
        word = words.pop(0)
        if word.startswith("--"):
            name, equals, _ = word.partition("=")
            if name in RSYNC_LONG_VALUES:
                if not equals:
                    words = words[1:]
            elif word not in RSYNC_LONG:
                raise Refused(f"the rsync option {name} isn't allowed")
        elif word.startswith("-") and word != "-":
            for letter in word[1:]:
                if letter not in RSYNC_FLAGS:
                    raise Refused(f"the rsync option -{letter} isn't allowed")
        else:
            operands.append(word)
    if len(operands) < 2:
        raise Refused("rsync needs what to copy and where to")
    return copying(operands, [])


def inside(path: str, folder: str) -> bool:
    """Whether a path is in `folder`, or is it, with every link followed."""
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def commands(command: str) -> list[list[str]]:
    """The simple commands in a shell command, best effort: split at separators outside quotes."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    out: list[list[str]] = [[]]
    for token in lexer:
        if token and set(token) <= SEPARATORS:
            out.append([])
        else:
            out[-1].append(token)
    return [words for words in out if words]


def bare(words: list[str]) -> list[str]:
    """A simple command from its name on, without assignments and words like `env` or `timeout 5`."""
    while words:
        if words[0] in PREFIXES or ASSIGNMENT.match(words[0]):
            words = words[1:]
        elif words[0] == "timeout":
            words = words[1:]
            while words and (words[0].startswith("-") or re.fullmatch(r"[\d.]+[smhd]?", words[0])):
                words = words[1:]
        else:
            break
    return words


def check_git(args: list[str], here: str | None, worktree: str | None) -> None:
    """Refuse a git command that could change anything but the branch checked out in the worktree. `here`
    is the folder it runs in, or None if that can't be told."""
    while args and args[0].startswith("-"):
        name, equals, value = args[0].partition("=")
        if name in GIT_VALUES and not equals:
            value, args = (args[1] if len(args) > 1 else ""), args[1:]
        args = args[1:]
        if name == "-C":
            here = None if here is None or "$" in value else os.path.join(here, os.path.expanduser(value))
        elif name in ("--git-dir", "--work-tree", "--namespace"):
            here = None
    if not args:
        return
    command, rest = args[0], args[1:]
    if command in GIT_READS:
        return
    if command == "push":
        raise Refused("pushing is never allowed: the user reviews the branch and pushes it themselves")
    if command in GIT_LISTS and (rest[0] if rest else "") in GIT_LISTS[command]:
        return
    if command == "branch" and set(rest) <= GIT_BRANCH:
        return
    if worktree is None:
        raise Refused(f"git {command} changes a repo, and this session is only reading it")
    if command in GIT_WRITES or (command == "checkout" and "--" in rest):
        if here is not None and inside(here, worktree):
            return
        raise Refused(f"git {command} may only run in your worktree, {worktree}")
    raise Refused(f"git {command} isn't allowed: only your own branch, checked out in your worktree, may change. "
                  "Commit to it; to undo a file, use git restore")


def check_local(command: str, cwd: str, worktree: str | None, depth: int = 0) -> None:
    """Refuse a command that uses ssh among others, or git on anything but the session's own branch."""
    try:
        found = commands(command)
    except ValueError:  # quotes that don't match up as shlex reads them, such as in a here-document
        if re.search(r"\bgit\b[^\n;&|]*\b(push|update-ref|worktree|checkout|switch|branch)\b", command):
            raise Refused("that command can't be read well enough to check its git part: run git by itself") from None
        return
    here: str | None = cwd
    for words in map(bare, found):
        if not words:
            continue
        name = os.path.basename(words[0])
        if name in ("ssh", "scp", "sftp") or (name == "rsync" and any(re.match(r"[^/]+:", w) for w in words[1:])):
            raise Refused(HINT)
        if name in ("cd", "pushd"):
            to = words[1] if len(words) > 1 else "~"
            here = None if here is None or "$" in to or "`" in to or to == "-" else os.path.join(here, os.path.expanduser(to))
        elif name == "git":
            check_git(words[1:], here, worktree)
        elif name in ("bash", "sh", "zsh") and depth < 3:
            for flag, script in zip(words[1:], words[2:]):
                if re.fullmatch(r"-[a-z]*c", flag):
                    check_local(script, here or os.sep, worktree, depth + 1)
                    break


def spoken(text: Any, limit: int) -> str:
    """One line of text, cut at a word."""
    line = " ".join(str(text or "").split()).rstrip(".")
    return line if len(line) <= limit else line[:limit].rsplit(" ", 1)[0] + "…"


def question(what: str, command: str, description: Any) -> str:
    """What's asked aloud. The command is said whole or not asked at all: a yes is to what was heard."""
    command = " ".join(command.split())
    if len(command) > SPOKEN_CHARS:
        raise Refused(f"that needs a spoken yes, and is too long to read aloud: keep it under {SPOKEN_CHARS} characters, "
                      "one step at a time")
    why = spoken(description, 160)
    return f"Claude Code wants to {what}: {command}. {f'It says: {why}. ' if why else ''}Should it go ahead?"


class Guard:
    """The rules for one turn. `worktree` is the session's, or None while it's only reading; `folders` are
    the project's, which a copy to another machine may read from; `private` are folders no session may
    read; `wrapper` is the script that marks a command to run outside the sandbox, which only the hook
    may put there; `blocked` are machines never reached, by the name typed or the real one."""

    def __init__(self, worktree: str | None, folders: Sequence[str], approvals: bool = False, blocked: Sequence[str] = (),
                 private: Sequence[str] = (), wrapper: str = "", project: str | None = None,
                 resolve: Callable[[str, Sequence[str]], Awaitable[Login]] = login,
                 here: Callable[[str], bool] = is_here):
        self.worktree = worktree
        self.folders = list(folders)
        self.approvals = approvals
        self.blocked = {b.lower() for b in blocked}
        self.private = list(private)
        self.wrapper = wrapper
        self.project = (project or "the project").replace("-", " ")
        self.resolve = resolve
        self.here = here

    async def check(self, tool: str, given: dict[str, Any], cwd: str) -> Verdict:
        try:
            if tool in EDITING:
                return self.edit(str(given.get("file_path") or given.get("notebook_path") or ""), cwd)
            if tool in ("Read", "Grep", "Glob"):
                path = os.path.join(cwd, os.path.expanduser(str(given.get("file_path") or given.get("path") or "")))
                if any(inside(path, p) for p in self.private):
                    raise Refused("that folder is private to the runner")
                return Verdict("none")
            if tool == "Bash":
                return await self.bash(str(given.get("command") or ""), given.get("description"), cwd)
        except Refused as err:
            return Verdict("deny", str(err))
        return Verdict("none")

    def edit(self, path: str, cwd: str) -> Verdict:
        if self.worktree is None:
            raise Refused("this session is only reading")
        full = os.path.join(cwd, os.path.expanduser(path))
        if not path or not inside(full, self.worktree):
            raise Refused(f"only files in your worktree may be changed: {self.worktree}")
        within = os.path.relpath(os.path.realpath(full), os.path.realpath(self.worktree))
        if KEPT & set(within.split(os.sep)):
            raise Refused("git's and Claude Code's own files may not be changed: say what to change in them instead")
        if self.approvals:
            return Verdict("ask", f"Claude Code wants to change {spoken(within, 120)} in {self.project}. Should it go ahead?")
        return Verdict("allow")

    async def bash(self, command: str, description: Any, cwd: str) -> Verdict:
        if self.wrapper and self.wrapper in command:
            raise Refused("that script is the runner's own")
        first = command.split(maxsplit=1)
        if first and first[0] in REMOTE:
            remote = self.remote(command)
            if remote is not None:
                return await self.reach(first[0], remote, command, description, cwd)
        check_local(command, cwd, self.worktree)
        if self.worktree is None:
            return Verdict("none")
        if self.approvals:
            return Verdict("ask", question("run this", command, description))
        return Verdict("allow")

    @staticmethod
    def remote(command: str) -> Remote | None:
        """The command as a Remote, or None for an rsync that stays on this machine."""
        if command.startswith("rsync") and not re.search(r"[^\s/]+:", command):
            return None
        words = plain_words(command)
        parsed = {"ssh": parse_ssh, "scp": parse_scp, "rsync": parse_rsync}[words[0]](words[1:])
        if not parsed.targets:
            raise Refused("that copies nothing to or from another machine: use cp")
        return parsed

    async def reach(self, program: str, remote: Remote, command: str, description: Any, cwd: str) -> Verdict:
        for path in remote.writes:
            if self.worktree is None or not inside(os.path.join(cwd, path), self.worktree):
                raise Refused("copying to this machine is only allowed into your worktree"
                              + (f", {self.worktree}" if self.worktree else ", and this session is only reading"))
        readable = [*self.folders, *([self.worktree] if self.worktree else [])]
        for path in remote.reads:
            if not any(inside(os.path.join(cwd, path), f) for f in readable):
                raise Refused("only files in the project's folders may be copied to another machine")
        rooted: list[str] = []
        for target, asked in remote.targets:
            found = await self.resolve(target, asked)
            name = target.rpartition("@")[2]
            if {name.lower(), found.host.lower()} & self.blocked:
                raise Refused(f"{name} may never be reached from a session")
            if await asyncio.to_thread(self.here, found.host):
                raise Refused(f"{name} is this machine: run the command here, without {program}")
            if found.user == "root":
                rooted.append(name)
        sudo = remote.command and SUDO.search(remote.command)
        if rooted or sudo:
            where = " and ".join(rooted) or remote.targets[0][0].rpartition("@")[2]
            if program == "ssh":
                what = f"run this {'as root' if rooted else 'with sudo'} on {where}"
                return Verdict("ask", question(what, remote.command, description), True)
            return Verdict("ask", question(f"copy files as root, with {where}", command, description), True)
        if self.worktree is None:
            return Verdict("none")  # the config's allowed_tools say
        if self.approvals:
            return Verdict("ask", question(f"run this on {remote.targets[0][0].rpartition('@')[2]}",
                                           remote.command or command, description), True)
        return Verdict("allow", "", True)