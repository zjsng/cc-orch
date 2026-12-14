# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Skill companion `cc-task.py route|run|fix` (opt-in): `run TASK --shape SHAPE --repo DIR <brief` routes by task
  shape (opus/high default, sonnet/medium or the task's own script for mechanical work, explicit options win), spawns
  `TASK.<r|w|v><n>` through `cc-orch` with `--ctx-guard`, and hands off to a bounded number of fresh successors only
  after a clean exit, a worker-written handoff file and continuation line, no live writer or job, and an unchanged
  checkout and note inputs; otherwise it saves a ready brief and prints `run TASK --resume`. It never stops a worker.
  Every end saves per-role usage from `cc-orch usage --task --json`; `fix record` and `fix report` compare baseline and
  pilot fixes per repo.
- `--ctx-guard on|off|ADVICE[,CHECKPOINT]` and `$CLAUDE_ORCHESTRATOR_CTX_GUARD`: opt-in, saved with the worker. Steers
  once at 120k context tokens to keep context lean and once at 150k to write a handoff file, only mid-turn after a
  tool call. Never interrupts, stops work, or starts a turn; each level is sent once per session, across resumes.
- `usage [NAME] [--today|--week] [--repo DIR|--repo-name NAME] [--task PREFIX] [--top N] [--json]`: tokens by worker,
  model and repo from the existing logs, from deduplicated `result` events, with partial turns reported.
- Headers show `peak=` when the session's peak context is above the current one, and the turn's tokens as
  `in= read= out=`. `status` shows the totals since spawn.

### Changed

- The worker file layout is `ccorch2`. Files from 0.1.0 still load, and the next turn rewrites them, so workers survive
  the upgrade.

## [0.1.0] - 2026-12-09

Initial release.

### Added

- `cc-orch`, a single C file with no dependencies beyond libc, to run named, resumable, headless Claude Code workers.
- `spawn`, `send`, `status`, `list`, `tail`, `attach`, `stop` and `log` commands.
- Mid-turn steering and `--interrupt`; warm workers with `--idle-ttl`.
- Read-only reviewers (`--ro`, `--diff`) and parallel writers in git worktrees (`--worktree`).
- One-line result headers, recovery hints and bounded reply output.
- The `claude-orchestrator` Agent Skill, `install.sh` and an optional talker rule.
- Prebuilt binaries for macOS arm64 and Linux x86_64 and aarch64, with SHA-256 checksums.

[0.1.0]: https://github.com/zjsng/cc-orch/releases/tag/v0.1.0
