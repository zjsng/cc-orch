# Parallel workers and recovery

## Parallel workers

- **Readers** (`--ro`) can share a `--cwd`. `send NAME --tools default` lifts `--ro` between turns.
- **Writers** each need `--worktree NAME` and their own set of files in the brief. Have them commit. Afterwards, have one worker integrate the branches from their `wt=PATH (BRANCH)` headers and verify the combined result.
- **Worktree cleanup**: Claude leaves worktrees locked. Once a branch is merged and its worker has exited, run `git worktree unlock PATH && git worktree remove PATH`, which refuses to delete uncommitted work. That worker can't be resumed afterwards.

## Denials

Auto mode blocks risky actions instead of asking. The header shows `denied=<action>`; `status` and `log` show why. Decide with the user whether the action is needed:

- If there is a safer way, `send` the worker that way.
- If it needs a human (destructive git, a credentialed deploy, an external change), ask the user to run or confirm it before continuing.

## Failures

Follow the `hint:` line if there is one. Otherwise start with `cc-orch log NAME`: friction counts for all the worker's logs, then the latest log's results, errors, and stderr, without the transcript.

- **Rate limit or overload**: ask the user before switching to `--model sonnet` instead of waiting.
- **Stopped, timed out, or crashed**: check `status` and `git status`, then `send` a tighter follow-up.
- **Turn won't end**: a background process, such as a dev server, holds the turn open for up to 10 minutes, and then the header shows `bg=`. Steer the worker to stop it.
- **`cc-orch` won't run**: rebuild it as in step 4 of [`self-improve.md`](self-improve.md).
