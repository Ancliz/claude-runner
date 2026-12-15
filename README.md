# claude-runner

Claude Code by voice, for the house's dispatcher. You hand a request over, either by saying "ask Claude
Code why the render box is slow" or because the local model decides it needs real digging. Claude
Code works on it in that project's folders on this machine, and its answer is spoken wherever you
are. Ask again soon after, in the same project, and it carries on the same session.

Two parts, in one repo:

- **`claude_runner`**, a small service on the machine you work on, run as you (a systemd user
  service), so Claude Code has your login, `~/.claude` and your repos. It runs sessions through the
  Claude Agent SDK and offers them over HTTP, with a shared token.
- **`claude_code`**, the dispatcher's plugin. It takes the request by voice, sends it to the runner,
  and does the bookkeeping: the job, the announcement, the day's conversation log and proposed
  decisions in the notes.

## What it may do

A session starts out only reading, in your own folders. What it may run is `allowed_tools` in the
config, in Claude Code's permission syntax, and the commands Claude Code always allows because they
only read (`ls`, `cat`, `git log`); anything else is refused, since there's no one at the keyboard.
Each turn has a time cap (`minutes`) and, with an API key, a budget (`budget_usd`).

### Changing things

In a project listed under `changes` in the config, a session that finds something has to change is
given a git worktree of its own, on a new branch, `claude/job-<n>`, made from your last commit. It
carries on there, edits files, runs commands and commits to that branch, and its later turns go
back to it. Your checkout and your branches are left alone. The answer ends with what changed and the
commands to look at it, merge it and tidy up. Worktrees stay, under `worktrees`, until you remove them.

| | |
| --- | --- |
| Runs freely | Edits and commands in the worktree, the commands in Claude Code's sandbox. ssh, scp and rsync to another machine, with a login that isn't root |
| Needs a spoken yes | ssh, scp or rsync with a root login (`ssh -G` says which it would be, without connecting), and remote commands with `sudo`, whether or not the project is under `changes`. It's asked on the satellite you last spoke to, with the machine, the command and what Claude Code says it's for. No answer, or no satellite, is a no |
| Always refused | Pushing, switching branch or changing any other one, changing files outside the worktree, editing `.git`, `.claude` or `.mcp.json`, reaching this machine or `blocked_hosts` over ssh, and reading `~/.config/claude-runner` |

With `input_boolean.claude_code_approvals` on in Home Assistant, every edit and command in a worktree
needs a yes too. It's read at the start of each turn, and counts as on if it can't be read. Don't
expose it to Assist, or the local model could turn it off.

How far to trust it:

- **The sandbox is a wall.** Commands can write only to the worktree and the repo's git data (not its
  hooks or config), can't read your SSH keys, and reach no network but `domains`. It needs
  `bubblewrap` and `socat`; without them nothing can be changed.
- **Reading commands is a rule.** A script the session writes could still move another of the repo's
  branches, since a worktree shares the repo's git data; `git reflog` would show it. Nothing recognises
  spending money: the session is only told not to.
- **ssh runs outside the sandbox,** so it has to be one plain command, with only options that can't
  run or write anything here. What a login other than root does on the other machine isn't checked.
- Commits in a worktree aren't signed, since the sandbox hides the key.

A session that's only reading can use ssh without root only if `allowed_tools` has it.

### The memory and secrets

With `CLAUDE_RUNNER_MEMORY_TOKEN` in its environment, each session also has the household's memory:
the dispatcher's MCP server (`memory_url`, `http://127.0.0.1:11437/mcp` by default), with its five
tools allowed: `search_memory`, `read_memory`, `remember`, `link_memory` and `propose_decision`. The
last three write to the notes, fully redacted and uncommitted for review (see the dispatcher's docs/notes.md).

The runner takes `CLAUDE_RUNNER_TOKEN`, the memory's token, `ANTHROPIC_API_KEY` and Home Assistant's tokens out of its
environment before Claude Code starts, so a session has none of them, and Claude Code signs in as you
(on the subscription) rather than billing the API key. Keep Home Assistant's host in `disallowed_tools`. On this
machine that's a rule, not a wall: a container would make it one. Put it in `blocked_hosts` too, so no
session reaches it over ssh.

## Works with

| | Version | Without it |
| --- | --- | --- |
| [dispatcher](../dispatcher) | 0.5.x | `claude_runner` runs alone, but `claude_code` is the dispatcher's plugin and uses its modules, so it needs one. With an older one it's left out, and says why in the dispatcher's log. With 0.6 or later it loads, with a warning, since it hasn't been tested |

The plugin also needs a runner from 0.2.0. They're in one repo but restarted separately, so after an update run
`./install.sh --dispatcher`, which does both. The versions are in `src/claude_code/needs.py`, and a test fails
when the dispatcher beside this repo is outside them.

## Privacy

Claude Code works with the real names, which is the point of it. So what's sent goes through the
gateway's secrets-only mode: tokens, passwords, keys, emails, phone numbers, addresses and coordinates
are replaced, and names go through. What's written to the notes (the conversation log and proposed
decisions) is fully redacted, as all notes are. The runner never logs what was asked or answered,
only the project, how long a turn took, what it cost and how it ended.

## Setting it up

On the machine that runs the dispatcher, `./install.sh` does all of this, and is safe to run again to
update: it installs or updates the environment, makes the config and the shared token if they're
missing (stopping once for you to edit the config), installs the service and restarts it, and checks
`/health`. `./install.sh --dispatcher` also rebuilds and restarts the dispatcher, which loads the
plugin from `src/claude_code`, so run that after a change to the plugin. By hand:

```sh
conda env create -p .venv -f environment.yml
mkdir -p ~/.config/claude-runner
cp config/runner.example.yaml ~/.config/claude-runner/runner.yaml   # then edit it
printf 'CLAUDE_RUNNER_TOKEN=%s\n' "$(openssl rand -hex 32)" > ~/.config/claude-runner/env
chmod 600 ~/.config/claude-runner/env
cp systemd/claude-runner.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now claude-runner
```

`environment.yml` installs the dispatcher from its sibling folder too, for the plugin's tests. The
service needs only `pip install -e '.[runner]'`.

Claude Code signs in as you do at the keyboard. On a subscription its sessions share your limits;
with an API key, set `budget_usd`.

### The dispatcher

The dispatcher runs in Docker, so it reaches the runner at the host's address on the Docker bridge,
which is what `listen.host` is set to. In a `compose.override.yaml` next to the dispatcher's
`compose.yaml`:

```yaml
services:
  dispatcher:
    extra_hosts:
      - host.docker.internal:host-gateway
    environment:
      PYTHONPATH: /app/src:/plugins
      DISPATCH_PLUGINS: claude_code
      CLAUDE_RUNNER_URL: http://host.docker.internal:11438
    volumes:
      - ../claude-runner/src/claude_code:/plugins/claude_code:ro
```

Put `CLAUDE_RUNNER_TOKEN` in the dispatcher's `.env`, the same as the runner's. It's a password the
two share, made up above, not an Anthropic key: keep the dispatcher's `ANTHROPIC_API_KEY` as it is. Then rebuild and
restart the dispatcher. `GET /health` lists `claude_code` among the plugins once it loaded.

The plugin also syncs the commits in the household's code into the memory, every 30 minutes and when
a session closes, from `GET /commits`: every commit on every branch in each project's folders and in
every repo under `repos` (in the config), apart from those under `repos_exclude`. They're redacted
before they're kept, in `data/plugins/claude_code/commits.json`, and a session note lists what was
committed in its project while it was open. A commit names the decision it carries out in a
`Decision:` trailer (see the dispatcher's docs/notes.md, Commits).

For the memory, put `CLAUDE_RUNNER_MEMORY_TOKEN`'s value (`install.sh` makes one) in the dispatcher's
`.env` as `DISPATCH_MCP_TOKEN`, so the dispatcher serves `/mcp` and sessions can reach it.

### Home Assistant

Copy `homeassistant/config/packages/claude_code.yaml` next to `claude.yaml` in `packages/`, and
`homeassistant/config/custom_sentences/en/claude_code.yaml` into `custom_sentences/en/`. Expose
`script.hand_to_claude_code` to Assist, so the local model can hand requests over, and
`script.manage_claude_code`, so it can manage sessions, and restart Home Assistant. Don't expose
`input_boolean.claude_code_approvals`.

"Ask Claude Code …" is also matched by the dispatcher's "ask Claude …" sentence, with "code" as the
start of the request. Check which one Home Assistant picks before relying on it.

## Using it

### A one-off request

- "Ask Claude Code why the render box keeps restarting", or "have Claude Code look into the backups".
  Or just ask, and the local model hands it over when it needs digging.
- It says "Okay, Claude Code is looking into it", and announces the answer when it's done.
- Asked again within half an hour in the same project, it carries on the same session.
- A request has to be in a project the runner has folders for. With no project named or worked out
  from the notes, it asks which, unless `default` gives folders for no project.

### A session

For debugging or planning back and forth, open a session on a project: "let's work on the render box
with Claude Code". It opens with the focus, and turns conversation mode on so you can keep talking
without the wake word.

Three things are separate: whether a session is open, whether it has the focus, and conversation
mode.

- **While it has the focus,** every question for Claude goes to it, whether you used the wake word or
  conversation mode was listening. "Looking." Its answer follows when it's ready. Each turn
  resumes the one before, so it remembers the conversation, and turns wait for each other.
- **It gets the focus** when it opens, or when you name its project, say "Claude Code", or ask how
  it's going ("where are we at", "how's it going"), with the wake word or not.
- **It loses the focus** when you name another project, say "leave the session", or after ten minutes
  with nothing said to it (not while it's working). It carries on in the background: its answers are
  still announced, and everything else goes to Claude as usual.
- **Conversation mode only keeps the satellite listening.** "Let's talk" never focuses a session, so
  you can talk about something else. While a focused session is working, conversation mode doesn't
  turn itself off for quiet.
- Asking how it's going while it's still working says so, without asking it again.
- "We're done with Claude Code" closes it. It also closes after twenty minutes idle with the focus, or
  an hour without.

### Several sessions

Up to three can be open, at most one with the focus. Opening a fourth closes the one quiet longest. They're
kept if the dispatcher restarts.

| Say | |
| --- | --- |
| "Start a new session on the render box", "… called noise" | Opens another, even on the same project. "Let's work on the render box with Claude Code" goes back to the one that's open |
| "Switch to the garden session", "go back to the session about the disks" | Gives that one the focus, by its name, its project or what it's about. Naming its project in a question does too |
| "Is Claude Code reachable?", "what's Claude Code doing?" | Whether the runner answers and takes the dispatcher's token, and whether it's working |
| "What sessions are open?" | Lists them, and says which are working |
| "Use high effort", "switch to Sonnet", "use Opus with low effort" | Sets this session's, from its next question: low, medium, high, extra high or max, and Fable, Opus, Sonnet or Haiku. New sessions start with the config's `model` and `effort` |
| "What model is Claude Code using?" | Says them |
| "How much has this session used?" | See below |
| "Start fresh" | Starts the session over from a handoff |
| "Stop Claude Code" | Stops what it's working on, and anything waiting behind that. The session stays open |

An answer from a session that isn't the one you're talking to starts with which it's from. Expose
`script.manage_claude_code` to Assist and the local model can do most of this when you put it another way. It
can't set max effort, or go ahead with an expensive request: those take your own words.

### What sessions cost

Each question sends Claude the whole session again. That's nearly free while the session is cached, which
lasts an hour after its last answer. After that, or if the model changes, or it was last used at the keyboard, the next
question pays for all of it.

- **Before a question likely to use more than 5% of your 5-hour or weekly limit,** it asks: "The render box
  session has gone stale, so Claude has to reread all of it: 240 thousand tokens. Carrying on would use
  about 9 percent of your 5 hour limit. Shall I start a fresh one with a handoff instead?" Yes starts over,
  no carries on. With no answer, or no satellite to ask on, nothing is sent until you say "start fresh" or
  "carry on anyway".
- **As a session grows,** its answer says so each time it has used another 5% of either limit, and once it
  holds 150,000 tokens, suggests starting over. The written answer always ends with the figures.
- **Starting over** writes the session up in the notes, with what the next one needs to carry on, and a new
  Claude Code session starts from that, in the same worktree if there was one. A session that's still cached
  writes its own note. A stale one would have to be reread to do that, so a new session writes it from the
  old one's requests and answers instead. Closing a stale session does the same.

How far to trust the figures: Claude Code says how much of each limit is used, but not what a question will
take. That's an estimate, from what everything in Claude Code's transcripts on this machine would cost at
API prices against how much of the limit it used, and from the session's last five turns. Use elsewhere, such as
claude.ai, makes it come out high. A question that turns into a lot of work can go well past it. With an API
key there are no limits to compare with, so it only says the tokens, and never asks.

### Sessions started elsewhere

A session started at the keyboard, in the CLI or an editor, can be carried on by voice, and the other
way round:

- "Continue my last Claude Code session" picks up the newest. "Continue the Claude Code session about
  the disks" picks the one whose title, first request, folder or branch shares the most words with
  "the disks".
- It resumes in the folder it ran in, as resuming needs. If that folder is in a project's, it's that
  project's session, with its notes; otherwise it has no project. Only sessions in the project,
  `default` or `external` folders of the config can be picked up.
- If it changed in the last two minutes, it may be open in another window, so the first turn branches
  it rather than writing into it, and says so.
- It's then a session like any other: focus, conversation mode and closing work the same. One in no
  project writes its note to the notes repo's top-level `sessions/` folder, with its decisions in the
  note, since decisions and `state.md` belong to a project.
- The other way: a session the runner starts is titled "Voice: " and its first request, so it's easy
  to find in `claude --resume` (run in the project's folder) and in the editor's session history.
  Each session note ends with the command to carry it on.

### What a session leaves in the notes

Each turn goes in the day's conversation log, like any answer. When a session closes, however it
closes, it sums itself up in one more turn, and the plugin writes to the notes repo, fully redacted and
left uncommitted for you to review:

- a session note, `<project>/sessions/YYYY-MM-DD-HHMM-slug.md`: the goal, findings, proposed
  decisions, open threads and the next step, with links to the decisions and to each turn's exchange
  in the day's log, and a related block of the notes most like it (see the dispatcher's
  docs/notes.md, Links)
- each decision it settled, proposed for review (`status: proposed`), saying it came from the session
- a revised `state.md`, so `git diff` shows what the session changed

The next session in that project, or a one-off request, starts from the notes rather than an old
transcript: `state.md`, where the last session left off, and the decisions that match the request,
with the real names put back. Review the state and decisions with `git diff` in the notes repo, and
commit what you keep.

## Logs and metrics

Neither ever has what was asked or answered.

The runner logs to the console (the journal, under systemd), or wherever its `logging.json` says
(see `config/logging.example.json`):

| `event` | Level | Fields |
| --- | --- | --- |
| `started` | info | `projects`, `dropped_env`: the variables taken out before Claude Code starts |
| `turn_started` | info | `project`, `resumed` |
| `turn_finished` | info | `project`, `seconds`, `cost_usd`, `turns`, `tools`, `stop` |
| `turn_failed` | warning | `project`, `seconds`, `reason` (`timeout`, the SDK's error, or how Claude Code stopped) |
| `unauthorised` | warning | `path`: a request without the right token |
| `worktree_made` | info | `project`: a session started changing things, so its turn logs a second start and finish |
| `worktree_failed` | warning | `project`, `reason` |
| `worktrees_unreadable` | warning | `reason`: which sessions have worktrees is lost, so they're back to reading |
| `call_refused` | info | `project`, `tool`: the rules refused a tool call; never what it was |
| `approval` | info | `project`, `answer` (`yes`, `no`, or null), `seconds` waited |
| `quota_failed` | warning | `reason`: Claude Code didn't say how much of the limits is used, so there are no percentages |
| `usage_failed` | warning | `reason`: what a session used couldn't be worked out |
| `title_failed` | warning | `reason`: a session it started couldn't be titled |
| `commits_read` | info | `commits`: commits read for `/commits` |
| `git_failed` | warning | `reason`: git couldn't run, or took too long in a repo |

`GET /metrics` gives its state for Prometheus: `claude_runner_info{version}`, `claude_runner_slots`,
`claude_runner_turns_running` and `claude_runner_projects`. It runs on the host, not in Docker, so
Alloy needs a scrape for it.

The plugin logs in the dispatcher's own logs, as `dispatcher.plugins.claude_code`:

| `event` | Level | Fields |
| --- | --- | --- |
| `claude_code_queued` | info | `job`, `project`, `follow_up`, `in_session` |
| `claude_code_answered` | info | `job`, `project`, `resumed`, `seconds`, `cost_usd`, `turns` |
| `untested_version` | warning | `version`, `tested_before`: the dispatcher is newer than the plugin has been tested with |
| `runner_outdated` | warning | `version`, `needs`: the runner is older than the plugin works with |
| `claude_code_cost` | info | `job`, `percent` (of a limit, its next turn), `stale`, `tokens`, `answer` (`fresh`, `carry_on`, or null for neither, so it wasn't sent) |
| `session_handed_over` | info | `project`, `noted`: false if it starts from the transcript, since the note failed |
| `session_settings` | info | `model`, `effort` |
| `usage_unknown` | warning | `reason`: the runner couldn't be asked, so nothing was asked about |
| `sessions_unreadable`, `sessions_unkept` | warning | `reason`: which sessions are open was lost, or will be on a restart |
| `claude_code_approval` | info | `job`, `answer` (`yes`, `no`, or null for neither, or no satellite) |
| `session_opened` | info | `project`, `open` (how many are), `carried_on`: it carried on a recent request's thread; for one picked up from elsewhere, `picked_up`, `forked` and `matched` (picked by what it was about) |
| `session_focused`, `session_unfocused` | info | `why`: `named`, `focused`, `opened`; `asked`, `quiet`, `another project`, `another session` |
| `session_closed` | info | `project`, `why` (`asked`, `idle`, `replaced`), `minutes` |
| `runner_unavailable` | warning | `reason` |
| `briefed` | info | `job`, `project`, `decisions`, `recalled`: a session's first turn was given the project's notes, and earlier notes its request refers to |
| `session_noted`, `state_revised` | info | `project`, `file` or `chars`: the core's notes writer |
| `session_note_failed` | warning | `project`, `reason`: nothing was written |
| `memory_failed`, `conversation_log_failed` | warning | `job`, `reason` |
| `links_failed` | warning | `job`, `note`, `reason`: a note couldn't be linked; it still stands |
| `notes_error` | warning | `job`, `reason`: a session started without its notes |
| `state_over_budget` | warning | `project`, `chars`, `budget`: a `state.md` to trim |
| `commits_synced` | info | `read`, `changed`, `kept`: commits synced from the runner for the memory |
| `commits_failed` | warning | `reason`: the commits couldn't be fetched, redacted (so none were kept), stored or indexed |
| `commits_unreadable` | warning | `reason`: the kept commits couldn't be read, so they start again |

A failed turn fails its job, which the dispatcher logs as `failed` with `kind="claude_code"`. The
dispatcher's Grafana dashboard has a Claude Code row built from these.

## Developing

```sh
.venv/bin/python -m pytest
.venv/bin/pyright
```

The plugin's tests run a real dispatcher with the dispatcher's own test helpers, from the sibling
folder, against a real runner with a fake Claude Code. `tests/test_sandbox.py` runs the real Claude Code,
with its hooks and sandbox, against a fake API on this machine, so nothing is sent or billed. It needs
`bubblewrap` and `socat`, and is the one to watch when updating the SDK: it also checks that Claude Code still says how much of
the limits is used, which the SDK has no method for.

`tests/test_needs.py` fails when the dispatcher's version is past what the plugin has been tested with. If the
rest pass, raise the limit in `src/claude_code/needs.py` and [Works with](#works-with).