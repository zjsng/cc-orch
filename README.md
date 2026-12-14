# cc-orch

[![CI](https://github.com/zjsng/cc-orch/actions/workflows/ci.yml/badge.svg)](https://github.com/zjsng/cc-orch/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/zjsng/cc-orch)](https://github.com/zjsng/cc-orch/releases/latest)

**A lightweight talker + headless Claude Code subagents.**

`cc-orch` lets a host agent (Antigravity, Codex, Claude Code itself, or you at a shell) act as a lean *talker* that
scopes work, writes briefs, and steers named, headless [Claude Code](https://docs.claude.com/en/docs/claude-code)
*workers*, which do the reading, editing, and testing. Workers run on your Claude subscription through the normal
`claude` CLI login, keep their sessions between turns, and can be steered mid-turn, resumed, watched live, or taken
over in an interactive terminal.

It is one C file with no dependencies beyond libc, plus an [Agent Skill](skills/claude-orchestrator/SKILL.md) that
teaches a host agent how to use it.

```console
$ cc-orch spawn auth-fix --cwd ~/src/app <<'EOF'
Expired refresh tokens return 500 from /api/session. Make them return 401 and add a test.
Done when `npm test` passes.
EOF
[auth-fix] ok 14t 92.4s ctx=41k
[note] Reading the session handler and its tests.
[tool] Read: src/api/session.ts (+3 similar)
[note] Mapping TokenExpiredError to 401.
[tool] Edit: src/api/session.ts
[tool] Bash: npm test
---
Expired refresh tokens now return 401 (src/api/session.ts:48) ...
```

## Features

- **Named, resumable workers.** `spawn` starts a worker and blocks until its turn ends, then prints a one-line header,
  a short trace of what it did, and its reply. `send` runs a follow-up turn in the same session.
- **Live steering.** `send` during a turn queues a message the worker reads after its current tool. `send --interrupt`
  aborts the current tool and pivots. Both return at once; the original `spawn` prints the final result.
- **Warm or cold.** Workers exit after each turn by default (`--idle-ttl 0`) and are resumed by `send`. With
  `--idle-ttl SECS` the `claude` process stays loaded for fast back-and-forth.
- **Read-only reviewers.** `--ro` limits a worker to `Read`, `Grep`, and `Glob`, with no MCP servers. `--diff [RANGE]`
  attaches `git status` and `git diff` to the brief, so a reviewer can see changes without a shell.
- **Parallel writers.** `--worktree NAME` puts a worker in its own git worktree. The header reports `wt=PATH (BRANCH)`,
  and follow-ups resume there.
- **Watch or take over.** `tail NAME` streams a worker's progress in your terminal; `attach NAME` stops it and opens
  the same session in interactive `claude`, with the same directory and flags. Hosts can't restart it while you're in.
- **Honest headers.** `[name] ok 3t 41.2s ctx=87k peak=140k in=12k read=1.2M out=8k sub=1 denied=... bg=1 wt=...`:
  status, turns, time, context size (and its peak since spawn, when that is higher), this turn's tokens (fresh input
  including cache writes, cache reads, output), subagents run, auto-mode denials, background tasks, and worktree.
  Failures add a `hint:` with the next move; a context of 200k or more adds a handoff hint.
- **Context guard (opt-in).** `--ctx-guard on` steers a worker once at 120k context tokens to keep context lean, and
  once at 150k to write a handoff file at a natural checkpoint. See [Context guard](#context-guard).
- **Token usage.** `cc-orch usage` sums tokens by worker, model and repo from the logs cc-orch already keeps. See
  [Usage](#usage).
- **Bounded output.** Replies over 4 KB print their first ~3 KB plus the path to the full text. Logs and long replies
  older than 7 days are swept on `spawn`, except those of live workers.

## Measurements

| | |
|---|---|
| Binary size | 87 KB stripped on macOS arm64 (`-Oz`, constants moved into `__DATA` to save a 16 KB `__TEXT` page); ~66 KB on Linux aarch64 (`-Os`, stripped) |
| Startup | ~1.7 ms for `cc-orch list` (hyperfine, Apple Silicon) |
| Warm worker | ~300 MB resident: the `claude` process kept loaded by `--idle-ttl` |
| Prompt caching | `--exclude-dynamic-system-prompt-sections` keeps every worker on one cached system prompt: turn 1 writes ~1.3k (8%) fewer cache tokens (Claude Code 2.1.337) |
| Test suite | 47 end-to-end tests against a fake `claude`: ~18 s on macOS, ~7 s on Linux |

## Install

Requirements: macOS or Linux, a C compiler and `make`, and [Claude Code](https://docs.claude.com/en/docs/claude-code)
(`claude`) logged in with `claude auth login`. Python 3 is needed only for the tests.

```sh
git clone https://github.com/zjsng/cc-orch.git
cd cc-orch
./install.sh
```

`install.sh` builds the binary, installs it as `~/.local/bin/cc-orch`, installs the skill into
`~/.agents/skills/claude-orchestrator`, and links it into `~/.gemini/config/skills/` if that directory exists
(Antigravity). It checks that `claude` and `~/.local/bin` are on `PATH`, and prints the optional talker rule without
editing any of your files. An existing skill directory it didn't install is backed up to
`~/.local/state/cc-orch/backups/`.

### Prebuilt binaries

[GitHub Releases](https://github.com/zjsng/cc-orch/releases) has tarballs for macOS arm64 and Linux x86_64 and aarch64
(statically linked, so about 700 KB), so no compiler or `make` is needed. Download one and `SHA256SUMS.txt` into an empty directory, then:

```sh
shasum -a 256 --ignore-missing -c SHA256SUMS.txt   # Linux: sha256sum
tar -xzf cc-orch-v*.tar.gz
./cc-orch-v*/install.sh
```

The macOS binary is not notarized. If a browser download is blocked by Gatekeeper, run
`xattr -d com.apple.quarantine` on the tarball before extracting.

### Installer options

| Option | Effect |
|---|---|
| `--symlink` | Dev mode: link the binary and the skill back to this clone, so `make` and skill edits take effect at once |
| `--prefix DIR` | Install the binary as `DIR/bin/cc-orch` (default `~/.local`) |
| `--skills-dir DIR` | Install the skill as `DIR/claude-orchestrator` (default `~/.agents/skills`) |
| `--antigravity` / `--no-antigravity` | Force or skip the `~/.gemini/config/skills` link |
| `--no-skill` | Binary only |

Without the script: `make && make install PREFIX=~/.local`, then copy `skills/claude-orchestrator` wherever your host
agent loads skills from.

## Quickstart

```sh
# A worker in a repo; blocks until its turn ends.
cc-orch spawn fix-login --cwd ~/src/app "Find why login fails on Safari and fix it. Done when e2e/login passes."

# Follow up in the same session.
cc-orch send fix-login "Also add a regression test."

# A read-only reviewer of your uncommitted changes, or of a branch.
cc-orch spawn review --ro --diff --cwd ~/src/app "Review this change for correctness and missing tests."
cc-orch spawn review2 --ro --diff=main...HEAD --cwd ~/src/app "Review this branch."

# Two writers in parallel, each in its own worktree.
cc-orch spawn api --worktree api --cwd ~/src/app "Add the /v2/users endpoint." &
cc-orch spawn ui  --worktree ui  --cwd ~/src/app "Add the users table page." &
wait
```

Pass long briefs on stdin with a quoted heredoc (`<<'EOF'`) so `$` and backticks arrive unchanged.

## Commands

| Command | What it does |
|---|---|
| `spawn NAME [MSG]` | Start a worker and run its first turn. Blocks; prints header, trace, and reply |
| `send NAME [MSG]` | Mid-turn: steer (returns at once). Between turns: run a follow-up turn (blocks) |
| `send NAME --interrupt MSG` | Abort the current tool, then pivot to MSG |
| `status NAME` | State, age, tool calls, session id, recent events, and the last reply |
| `list [--cwd DIR]` | Workers, newest first, optionally only those in DIR's repo |
| `tail NAME [-f]` | Recent events, then live ones until the turn ends, then the result. `-f` waits for the next turn |
| `attach NAME` | Stop the worker and open its session in interactive `claude` (needs a terminal) |
| `stop NAME` | End it; `send` resumes it later. Returns as soon as the host has the request |
| `stop --all [--cwd DIR]` | Stop every running or warm worker, optionally only DIR's |
| `log NAME` | Friction counts across all its logs, then the latest log's results, errors, rate limits, and stderr |
| `usage [NAME]` | Tokens by worker, model and repo from the logs; filters below |

Common flags for `spawn` and `send`: `--cwd DIR`, `--model M` (`opus`), `--effort low|medium|high|xhigh|max`
(`high`), `--timeout SECS` (7200; 0 = none), `--idle-ttl SECS` (0), `--ro`, `--diff [RANGE]`, `--tools LIST`,
`--allow-agents`, `--add-dir DIR`, `--append-system-prompt TEXT`, `--prompt-file FILE`, `--trace N`,
`--ctx-guard on|off|ADVICE[,CHECKPOINT]`. Spawn only:
`--worktree [NAME]`, `--resume SESSION_ID`. Run `cc-orch --help` for all of them.

Exit codes: 0 ok, stopped, or steered; 1 error; 2 usage; 124 timeout; 127 `claude` not found.

`status NAME` adds a line with the session's totals since spawn:
`usage: ctx=90k peak=160k calls=41 in=30k (writes 25k) read=3.1M out=22k`.

### Context guard

Off by default. Turn it on per worker with `--ctx-guard on` (120k, 150k), set your own thresholds in thousands of
tokens with `--ctx-guard 100,140` (or `--ctx-guard 100` for the advice alone), or default it for every `spawn` with
`CLAUDE_ORCHESTRATOR_CTX_GUARD=on`. The setting is saved with the worker; `send --ctx-guard off` turns it off.

```sh
cc-orch spawn big-refactor --ctx-guard on --cwd ~/src/app "Split the billing module..."
```

- At the first level, the worker gets one steer: keep going, read line ranges instead of whole files, keep command
  output short. At the second, it gets one steer to write a short handoff file (goal, done, next steps, open
  questions, key paths) at a natural checkpoint and name it in its reply. A jump past both sends only the second.
- Steers use the same path as `send` mid-turn, and only right after a top-level tool call, when the turn is sure to
  go on. The guard never interrupts, never stops work or background jobs, never writes to an idle session (which
  would start a turn), and queues behind your own steers without replacing them.
- Context is the size of the worker's latest top-level request. Subagent requests and events without counters are
  ignored. Each level is sent once per session, also across resumes and repeated stream events; `status` and `tail`
  show `[ctx] advice at 125k` and `[ctx] checkpoint at 151k`.
- The header's `ctx>=200k` handoff hint after the turn stays, with or without the guard.

### Usage

```sh
cc-orch usage                          # every worker in the logs, biggest first
cc-orch usage fix-login --today        # one worker, logs written since midnight
cc-orch usage --week --task review     # workers whose names start with "review"
cc-orch usage --repo ~/src/app --top 5 --json
cc-orch usage --repo-name app          # by the REPO column, for deleted worktrees
```

Rows are worker, model and repo, sorted by total tokens: CALLS (API requests), FRESH (uncached input plus cache
writes), WRITES (cache writes alone), READ (cache reads), OUT (output), and PEAK (largest context). `--json` prints
`{"logs", "rows": [{"name", "model", "repo", "calls", "fresh_input", "input", "cache_creation", "cache_read",
"output", "peak", "partial_turns"}], "more", "total"}`. There are no prices.

- Tokens come from each turn's `result` event, which Claude Code totals itself. The counters on assistant events can
  stop short even on a request's last block (one real log summed 280 output tokens there, against 16,960 in its
  result), so they only give CALLS and PEAK. Each request counts once by message id and each result once by uuid, so
  streamed blocks, replayed transcripts and resumed sessions don't double count. A result that ran no turns and is no
  error repeats the one before it and is skipped; an interrupted turn's result counts.
- A turn with requests but no result (crashed, stopped, or still running) is partial: its CALLS and PEAK count, its
  tokens are missing, and the text output says how many such turns there are (`partial_turns` in JSON). A last line
  cut short is skipped.
- A turn's model is that of its last top-level request; subagent requests count with it. Data goes back as far as logs
  are kept (7 days). `--today` and `--week` pick logs by their last write, so a log that spans midnight counts whole.
- `--repo DIR` is exact: it matches logs whose directory is in DIR's repo, or is DIR or below it, even if that
  directory is gone; a DIR that no longer exists must be absolute. A worktree outside its repo has no link back once
  deleted, so its REPO column shows the worktree's own folder name. `--repo-name NAME` matches the REPO column and
  finds those, but it is approximate: two repos with the same folder name match together.

## Using it from a host agent

The bundled [`claude-orchestrator` skill](skills/claude-orchestrator/SKILL.md) gives a host agent the workflow:
scope a self-contained brief, spawn or steer, check the header against a done criterion, and report verified results.
It also covers fan-out, denials, recovery
([`parallel-and-recovery.md`](skills/claude-orchestrator/references/parallel-and-recovery.md)), and how to fix
`cc-orch` itself when it gets in the way ([`self-improve.md`](skills/claude-orchestrator/references/self-improve.md)).

To make delegation the host's default, add the two-line [talker rule](docs/talker-rule.md) to its always-loaded rules
file, such as `~/.gemini/GEMINI.md` for Antigravity.

Run `spawn` and `send` as background tasks in the host, with a long or no notification timeout: their exit is the
signal that the turn is done, so the talker never polls.

## Architecture

```
talker ── cc-orch spawn/send ──▶ unix socket s/NAME ──▶ host (forked, one per worker) ──▶ claude -p (stream-json)
                                                         │ flock + mmap w/NAME: state, ring of recent events
cc-orch status / tail / list ◀── reads w/NAME ───────────┘ l/NAME-*.jsonl: raw transcript; r/: long replies
```

- **Client.** `spawn` and `send` send one request over the worker's Unix socket and relay the reply. If no host
  answers, the client forks one. Killing a client that waits on a turn stops the worker, because the host sees the
  disconnect.
- **Host.** Owns one `claude -p --input-format stream-json --output-format stream-json` child and parses its events
  into the header, trace, and reply. It holds `flock()` on `w/NAME` for its whole life (locked means alive) and
  publishes live progress by `mmap`ing that file. The event loop uses kqueue on macOS and `ppoll` over `signalfd` on
  Linux; `tail` wakes on file changes (kqueue `NOTE_ATTRIB`/`NOTE_FUNLOCK`, or inotify) and never polls.
- **Protocol.** The host acks a request before acting on it. No ack means the message was not delivered, so a client
  can safely boot a fresh host and resend.
- **State dir.** `$CLAUDE_ORCHESTRATOR_DIR`, default `/tmp/cc-orch`: `w/` worker state and saved flags, `s/` sockets,
  `l/` transcripts, `r/` long replies. Every chat on the machine shares it, so scope `list` and `stop --all` with
  `--cwd`.

## Safety notes

- **`--permission-mode auto`, always.** Workers never stop to ask: Claude Code's auto mode allows routine actions and
  blocks risky ones. Blocked actions show up as `denied=` in the header and in `status` and `log`, so the talker can
  take a safer route or ask you.
- **Your login, not an API key.** Workers run your installed `claude` with its normal OAuth login. `cc-orch` never
  passes `--bare`, which would turn that login off.
- **`--ro` has no shell.** In auto mode nothing reliably limits Bash to read-only commands (`git diff --output=F`
  writes files; deny rules miss interpreters), so `--ro` allows only `Read`, `Grep`, and `Glob` and adds
  `--strict-mcp-config` so no MCP tool can write. `--diff` runs git in the client instead, with `--no-ext-diff
  --no-textconv`, refuses any option in the range, and caps the output at 256 KB.
- **No nested fan-out by default.** Workers run with `--disallowedTools Agent,Workflow`, so the talker decides the
  split; `--allow-agents` lifts it, and the header's `sub=N` shows what ran.
- **Private state.** The state dir must be owned by you and is forced to mode 0700, since anyone who can reach a
  worker's socket can drive an auto-mode agent. A `spawn` refuses to replace a live worker from another repo.

## Development

```sh
make             # release build: -Wall -Wextra -Werror, size-optimized, stripped
make debug       # -O0 -g
make test        # end-to-end suite against tests/fake_claude.py
make test-san    # the same suite against an ASan + UBSan build
make install     # PREFIX=~/.local by default; uninstall and clean too
```

The tests need only Python 3's standard library. Each one runs in its own temporary state dir (never
`/tmp/cc-orch`) against a fake `claude` that speaks stream-json and is scripted by `@sleep`, `@tool`, `@deny`, `@crash`,
and similar lines in the brief (see [`tests/fake_claude.py`](tests/fake_claude.py)). Sanitizer reports from forked
hosts, whose stderr is `/dev/null`, are collected through `log_path` and fail the test that caused them. CI runs the
build and both suites on macOS (clang) and Linux (gcc, clang).

`make` replaces `./cc-orch` by rename, so running hosts keep their old binary until they exit.

## License

[MIT](LICENSE)
