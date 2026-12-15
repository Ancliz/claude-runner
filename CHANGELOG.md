# Changelog

## Unreleased

### Added

- "Is Claude Code reachable?" says whether the runner answers and what it's doing. `GET /health` has how many
  turns are running.
- The plugin checks versions. With a dispatcher older than 0.5.0 it's left out and says why, and it warns about one
  newer than it's been tested with, or a runner older than 0.2.0.

## 0.2.0 - 2026-12-15

Several Claude Code sessions by voice, each with its own model and effort, with warnings before one uses a
lot of the subscription and handoffs to a fresh one.

### Added

- Up to three sessions can be open at once, and they outlast a dispatcher restart. By voice: start a new one,
  with a name if you like, switch between them and list them.
- Each session has its own model and effort, set by voice. `effort` in the config is what new ones start
  with.
- Before a question likely to use more than 5% of the 5-hour or weekly limit, such as one in a stale session, it
  asks aloud whether to start a fresh session from a handoff instead.
- Answers say when a session has used another 5% of a limit, and when it's long enough to start over.
  "How much has this session used?" says it any time.
- "Start fresh" starts a session over from a handoff note, in the same worktree.
- "Stop Claude Code" stops the turn that's running.
- `script.manage_claude_code`, in the Home Assistant package, for the local model.
- `GET /sessions/{id}/usage`, and `model`, `effort`, `after` and `digest` on `POST /turns`.

### Changed

- Opening a session on another project leaves the first one open.
- A stale session is written up from its transcript when it closes, rather than by rereading it.

### Fixed

- Cancelling a turn stops Claude Code straight away. It used to carry on until it next had something to
  send.

## 0.1.3 - 2026-12-15

Claude Code sessions can change things, in a git worktree of their own. The plugin needs dispatcher
0.5.0.

### Added

- A session in a project listed under `changes` in the config can edit files, run commands and commit,
  in its own git worktree on a new branch, `claude/job-<n>`. Your checkout and branches are left alone,
  pushing is refused, and the answer ends with what changed and the commands to look at it, merge it and
  tidy up. Without `changes`, every session still only reads.
- Commands in a worktree run in Claude Code's sandbox, which needs `bubblewrap` and `socat`. They reach
  no network but the config's `domains`. `worktrees` sets where the worktrees go.
- ssh, scp and rsync with a root login, and remote commands with `sudo`, need a spoken yes. No answer, or
  no satellite to ask on, is a no. The runner takes the answer at `POST /approvals/{id}`.
- `input_boolean.claude_code_approvals`, in the Home Assistant package: while it's on, every edit and
  command in a worktree needs a spoken yes too.
- `blocked_hosts` in the config: machines no session may reach over ssh.
- The `worktree_made`, `worktree_failed`, `worktrees_unreadable`, `call_refused`, `approval` and
  `claude_code_approval` log events.

### Changed

- `hand_to_claude_code`'s description tells the local model that Claude Code can change a project's code.

## 0.1.2 - 2026-12-15

### Added

- Sessions with the household's memory can remember facts, with the memory server's `remember` tool.

## 0.1.1 - 2026-12-15

### Added

- The household's commits are in its memory. `GET /commits` reads every commit in the projects' folders
  and in the repos under the config's `repos` folders, apart from `repos_exclude`. The plugin syncs them
  every 30 minutes and when a session closes, fully redacted, and links them to the decisions they name.
- A session note lists what was committed while the session was open.

## 0.1.0 - 2026-12-15

The first release: Claude Code by voice, reading only.

### Added

- The runner: Claude Code turns through the Claude Agent SDK, in each project's folders, behind an HTTP
  API with a shared token, with a `/metrics` page.
- The dispatcher's `claude_code` plugin, which hands requests over from the local model's
  `hand_to_claude_code` script and the "ask Claude Code" sentences, redacts their secrets, and announces
  the answers.
- Sessions: one opens on a project and takes every question for Claude while it has the focus. It closes
  when asked or when idle.
- Closed sessions are written up in the notes, fully redacted: a session note, proposed decisions and a
  revised state. A new session is briefed from them, and from the notes its request refers to.
- Session notes link to their turns and decisions, and to the notes most like them.
- Sessions started in the CLI or VS Code can be carried on by voice, and voice sessions at the keyboard.
- With `CLAUDE_RUNNER_MEMORY_TOKEN`, sessions have the household's memory, the dispatcher's MCP server.
- `install.sh` installs or updates the runner, and with `--dispatcher` rebuilds the dispatcher too.