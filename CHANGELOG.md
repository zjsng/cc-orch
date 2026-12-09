# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
