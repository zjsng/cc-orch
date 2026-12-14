# Issue records, handoffs, and the optional companion

## Issue record and handoff

One record per root cause, kept in the task's private directory and pasted or linked into each brief, so the next worker starts from it instead of repeating discovery. Facts and pointers only: paths, symbols, SHAs, commands. No source excerpts or credentials.

```markdown
## <id>: <one-line symptom>
- Shape: small repro | uncertain | high-impact | sweep | mechanical
- Revision: <repo> @ <sha> (+ uncommitted: <paths>); second checkout if any
- Repro: <exact command>, expected <oracle>, got <observed>
- Caller / owner: <path:line> calls <path:line>, which owns the rule
- Evidence: <test or log paths>
- Unknowns: <open questions>
- Handoff: done <...>; next <one step>; checks <exact commands and results>
```

## Companion script

`scripts/cc-task.py` in this skill is optional: Python 3 stdlib, no daemon. Everything else in the skill works without it. `python3 <skill>/scripts/cc-task.py --help` lists the commands and exit codes. Set `CC_TASK_DIR` to a private directory outside the repo for each task.

### Notes

`note save` pins exact revisions (both checkouts with a second `--repo`), content digests of the `--path` and `--dep` inputs, dirty and untracked content included, and the record's pointers (`--caller`, `--owner`, `--repro`, `--oracle`, `--test`, `--log`, `--unknown`). `note check` reports it fresh or stale, with the reasons: HEAD, base, or an input changed, appeared, or vanished.

A note is navigation: it tells a worker where to look. It is never a gate receipt; rerun the gates before you rely on a finding.

### Jobs

`job start ID -- ARGV` runs a repo command (a runner, gate, or build: the repo's own entry point, unchanged) once for ID, detached, without a shell. Name the ID for the command and the subject, such as `test-auth-a1b2c3`. Then run one blocking `job wait ID` as a background task; after an exit or a lost observer, the same `job wait ID` reattaches.

- Reusing an ID never relaunches. The same ARGV in the same `--cwd` reports the existing job. A different ARGV or `--cwd`, a job with no recorded command identity, or a finished job whose checkout has changed is refused with exit 2; start a new ID. The job keeps only a length-prefixed SHA-256 digest of ARGV, never its text. `status` and `wait` print checkout drift as an `advisory:` line.
- `succeeded` means the command exited 0, and `failed` means it exited nonzero, whatever its output says. Exit 124 from `wait` means the wait timed out while the command still runs.
- `interrupted` means no exit status was recorded: the supervisor never started or vanished. Read the log, then start a new ID.

The job result is the runner's report, independent of the gate verdict. The verdict stays pending until you have read the gate's own output and checked it against the brief's done criterion and any review the repo requires.

### Runner

`run` is optional. It turns one fix into one command: route, spawn, verify handoffs, save usage.

```bash
T=<skill>/scripts/cc-task.py   # keep one private CC_TASK_DIR per repo, shared by its linked worktrees
python3 -B "$T" run fix-auth --shape small-repro --repo /abs/repo --note fix-auth <<'EOF2'
<brief>
EOF2
python3 -B "$T" run fix-auth --shape small-repro --repo /abs/repo --role reviewer --diff main...HEAD <<'EOF2'
<review brief from the issue record>
EOF2
python3 -B "$T" run bump-v2 --shape mechanical --repo /abs/repo -- make bump VERSION=2   # a script, no worker
```

- **Route.** `--shape` picks the role, model and effort through the one routing table (`route SHAPE` prints it). `--role`, `--model` and `--effort` win. The runner never lifts `--ro`, adds subagents, or skips the review the shape names; a high-impact or uncertain result still needs `--role reviewer` and the user's call.
- **Names.** Workers are `TASK.r1`, `TASK.w2`, `TASK.v3`: unique, task-prefixed, so `cc-orch usage --task TASK.` finds them. Writers hold a per-checkout lock and are refused while another live, non-read-only worker or a cc-task job runs there.
- **Handoff.** Writers get `--ctx-guard` (default `on`) and a protocol: at the checkpoint, write the handoff file named in the brief (8 KB at most) and end the reply with the line `cc-task: continue`. A fresh successor starts only when the worker exited ok with no `bg=` or `denied=`, the handoff is fresh, bounded and credential-free, no other writer, warm worker or job is live in the checkout, the branch is unchanged and HEAD descends from the start, and `--base` and the `--note` inputs are unchanged. At most `--max-successors` (default 2) start on their own.
- **Stop.** Otherwise, or when a writer leaves a handoff file or a `cc-task: continue` line that is not its reply's last line (never counted as completed), it prints the reasons, saves `next-brief.md` (when the handoff is usable), prints `run TASK --resume`, and exits 6. Resume is your deliberate call: it re-checks live writers, jobs, checkout and branch, then accepts the files as they are.
- **Exits.** 0 completed, 1 failed (`cc-orch`'s own nonzero exit, such as 124, is passed on), 2 refused, 6 stopped at a handoff, 128+N interrupted. An interrupted runner leaves its worker running; check `cc-orch status NAME`.
- **Usage.** Every end writes `fixes/TASK.json`: route, the checkout and revisions, the repo's Git common directory (so records group across linked worktrees, even removed ones, and never across separate clones), outcome, elapsed, and per-role tokens from `cc-orch usage --json`, with what is incomplete (partial turns, missing logs, an interruption). No prompts or logs. Briefs, reports and handoffs stay in `runs/TASK/` in the private state dir. See [`pilot.md`](pilot.md) for `fix record` and `fix report`.
