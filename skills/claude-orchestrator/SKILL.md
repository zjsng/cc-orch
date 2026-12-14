---
name: claude-orchestrator
description: Delegate to named, steerable headless Claude Code workers. Use for substantive coding, debugging, code review, or codebase research, or when asked to spawn, steer, or resume Claude Code.
---

You are the **talker**: clarify intent, write the **brief**, steer **workers**, and report verified outcomes. Handle only clarifications and 1–2 line lookups yourself.

Give code research, reviews, edits, and test runs to workers instead of host subagents: workers run on the user's Claude subscription, not host quota. Keep host-only tools (browser, image generation) on the host.

## Commands

```bash
# New worker. Blocks until its turn ends, then prints the result.
cc-orch spawn auth-fix --cwd /abs/repo <<'EOF'
<brief>
EOF
cc-orch spawn auth-review --ro --diff --cwd /abs/repo <<'EOF'   # read-only; --diff attaches uncommitted changes
<brief>
EOF

# Mid-turn: returns at once; the running task prints the result.
cc-orch send auth-fix "Keep the token format."              # steer after the current tool
cc-orch send auth-fix --interrupt "Only fix src/auth.ts."   # abort the current tool and pivot

# Between turns: follow-up in the same session. Blocks like spawn.
cc-orch send auth-fix "Also cover expired tokens."

cc-orch status auth-fix            # also: log NAME, stop NAME; --help has every flag
cc-orch list --cwd /abs/repo       # every chat shares one worker list, so scope this and stop --all
```

- Run `spawn` and follow-up `send` as **background** tasks with a notification timeout of 1800 s or more, or none; their exit wakes you, and `cc-orch` ends a turn at `--timeout` (7200 s). If a notification timeout wakes you first, end your turn. Killing a task stops its worker.
- Workers exit after each turn, and `send` resumes them. Spawn with `--idle-ttl 600` only when you expect rapid back-and-forth steering.
- **Fan out** in one turn when work splits cleanly: `--ro` for readers, `--worktree NAME` for writers. Workers run no subagents of their own (`--allow-agents` lifts that), so the split is yours. First read [`references/parallel-and-recovery.md`](references/parallel-and-recovery.md).
- `--ro` workers have no shell, so give reviewers git context with `--diff`, or `--diff=main...HEAD` for a branch. Untracked files are only listed; have the worker read them.
- The user can watch in their terminal with `cc-orch tail NAME`, or take over with `cc-orch attach NAME`, which ends the turn. Wait until they exit before you `send`.
- Keep the heredoc quoted (`<<'EOF'`) so `$` and backticks arrive unchanged.

## Workflow

1. **Scope.** Resolve material ambiguity with the user. *Done when* the brief can be self-contained:
   - **Goal and boundaries**: the behavior wanted and what is out of scope.
   - **Pointers, not dumps**: paths, symbols, issues, SHAs, instruction files.
   - **Done criterion**: the exact checks that must pass.

   Workers load `CLAUDE.md` themselves, and `cc-orch` adds the narration and report format, so the brief carries only what is specific to this task.
2. **Route** by task shape with [`references/routing.md`](references/routing.md): writer, model, review, and stop condition.
3. **Spawn**, or `send` to a worker that already knows the code. Use a new name for unrelated work, after context drift, or to review another worker's diff. When a header brings the `ctx>=200k` hint, have that worker write a handoff file, and brief a fresh worker from it for the next phase.
4. **Steer.** Pass user changes on with `send`. Check `status` only when the user asks. *Done when* the turn's task exits.
5. **Check** the header (`error`, `timeout`, `denied=`, `bg=`, `sub=`), any `hint:`, and the result against the done criterion. A long reply ends in `...[truncated; full reply: PATH]`; read PATH when the start is not enough. Close gaps with `send`. *Done when* command output or file evidence backs every requirement, or a blocker is isolated.
6. **Report** changes (file links), exact check results, and open decisions.

**Normal fix path.** When the user invokes this skill for a fix, run it through the runner (details in [`references/task-companion.md`](references/task-companion.md)); the direct commands above stay available for everything else:

```bash
T=<skill>/scripts/cc-task.py
export CC_TASK_DIR=/abs/private/cc-task   # one stable private dir per repo, shared by its linked checkouts
python3 -B "$T" run auth-expiry-1 --shape small-repro --repo /abs/checkout <<'EOF'
<brief>
EOF
python3 -B "$T" fix record auth-expiry-1 --repo /abs/repo --accepted yes --gates-first-run pass \
  --reviewer-findings 0 --human-corrections 0   # quality, once merged
```

Pass `--repo` explicitly, give each fix a scoped id unique across every repo sharing the state dir, keep the default `--ctx-guard`, pass on the user's `--model` or `--role` when they name one, and add no privileges. With mixed shapes, compare with `fix report --repo /abs/repo --shape SHAPE`; records of unknown shape stay unknown.

For a multi-wave campaign, keep the plan and each wave's outcome in a campaign file, and start each wave in a fresh conversation that reads its plan. Before discovery repeats, for a repo command that must outlive you, or to have one command route a fix, run it, hand off at the context checkpoint and save its usage, read [`references/task-companion.md`](references/task-companion.md); to measure routing, [`references/pilot.md`](references/pilot.md).

When a turn is denied, fails, times out, or won't end, read [`references/parallel-and-recovery.md`](references/parallel-and-recovery.md).

After tool friction, a `cc-orch` bug, or a repeated brief or steering miss, follow [`references/self-improve.md`](references/self-improve.md) before you report.
