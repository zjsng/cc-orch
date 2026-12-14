# Self-improvement

Finish or unblock the user's task first. Then fix the **root cause** at its source, so the next session never hits it.

The source of truth is the `cc-orch` repo (`github.com/zjsng/cc-orch`): `src/cc-orch.c`, `tests/`, and this skill in `skills/claude-orchestrator/`, whose optional `scripts/cc-task.py` is covered by `tests/test_task_*.py` (`python3 -B -m unittest discover -s tests -p 'test_task_*.py'`), with `tests/fake_cc_orch.py` standing in for `cc-orch`. After `install.sh --symlink`, `readlink "$(command -v cc-orch)"` points into the local clone, and the installed skill is that same directory. After a copy install, make every change in the clone and rerun `./install.sh`.

1. **Diagnose.** Use the failing command and its error, the trace, and `cc-orch log NAME`. *Done when* you can reproduce one root cause, or point to it happening twice. Otherwise, change nothing.
2. **Fix** it in the first place below that can hold the fix:
   - **Tool**: `cc-orch` misbehaved, or its error didn't lead to the right next call. Have a worker patch `src/cc-orch.c` and add a regression test to `tests/test_cc_orch.py`. A self-correcting error beats a documented rule.
   - **Rule**: a brief, steering, or invocation habit failed. Sharpen the line in `SKILL.md` or `references/` that should have prevented it.
   - **Gotcha**: it isn't obvious, and neither of those can hold it. Add one line below.

   A denial or safeguard is a boundary: fix the brief that ran into it and leave the guard in place.
3. **Prune**, using `/writing-for-agents`. Rewrite lines instead of adding more, and delete any that are stale, duplicated, or now enforced by the tool. *Done when* each meaning lives in one place.
4. **Verify.**
   - **Docs**: every command and path you changed still works.
   - **Tool**: in the repo, run `make && make test && make test-san`. The tests drive a fake `claude` in temporary state dirs, so they never touch live workers. `make` swaps the binary in by rename, so running workers, perhaps including you, keep the old one until they restart. *Done when* there are no warnings or sanitizer reports, the new test failed before the fix and passes after, and the whole suite passes. For a live check against real Claude, export a temporary `CLAUDE_ORCHESTRATOR_DIR` rather than passing `--state-dir` (after `--`, a flag is message text, and the default dir holds every session's workers), then delete it.
5. **Report** the cause, the fix, and the checks along with the user's results.

## Gotchas

- Asking a worker to extract hidden `thinking` blocks triggers Opus's `[reasoning_extraction]` safeguard, which ends the turn. To learn why a worker did something, use its visible narration and the `[note]` and `[tool]` trace.
