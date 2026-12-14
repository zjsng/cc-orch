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
