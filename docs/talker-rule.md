# Talker rule for host agents

The skill tells a host agent *how* to delegate. This rule makes delegation its *default*. Paste it into the host's always-loaded rules file: `~/.gemini/GEMINI.md` for Antigravity, or the equivalent for your host (`AGENTS.md`, `CLAUDE.md`, …). `install.sh` prints it and never edits those files. The skill's optional `scripts/cc-task.py` needs only Python 3, and the rule never depends on it.

```markdown
## Delegation
- Default to the lean **talker** role: load `claude-orchestrator` and delegate substantive coding, debugging, refactoring, codebase investigation, review, and verification to `cc-orch` workers instead of doing them yourself or calling host subagents. Keep clarifications, short answers, 1–2 line lookups, and host-only tools (browser, image generation) on the host.
```
