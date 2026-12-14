# Pilot: does task routing save tokens without losing quality?

Run per repo, with one private `CC_TASK_DIR` for the repo and its linked worktrees, so every fix record lands in one place. Record real measurements only: a value nobody captured stays unknown, never estimated. `T` is `<skill>/scripts/cc-task.py`.

1. **Pick the baseline.** Take the last 10 merged fixes of comparable shape and size, done before routing. Record each one; `--usage-prefix` takes its usage from `cc-orch usage` (logs are kept 7 days), and without it usage stays unknown:
   ```bash
   python3 -B "$T" fix record auth-old --repo /abs/repo --group baseline --shape small-repro \
     --usage-prefix auth-old --accepted yes --gates-first-run pass --reviewer-findings 0 --human-corrections 1 --reopened no
   ```
   *Done when* each fix has a record, with what is unknown left out.
2. **Run the trial.** Route the next 10 fixes with `python3 -B "$T" run FIX --shape SHAPE --repo /abs/repo` ([`task-companion.md`](task-companion.md)). Change nothing else about how work is chosen. Each run saves the fix's per-role usage, outcome and elapsed time as a pilot record, and marks it incomplete when tokens are missing.
3. **Record quality** once it is known: `python3 -B "$T" fix record FIX --accepted yes|no --gates-first-run pass|fail --reviewer-findings N --human-corrections N`, and `--reopened yes|no` after 14 days. A later run never erases these.
4. **Report.** `python3 -B "$T" fix report --repo /abs/repo` (any checkout of it; `--shape SHAPE` when shapes mix, leaving unknown shapes out; `--json` for the table) compares accepted fixes with complete usage: n, median and range per metric, unknowns counted, incomplete ones excluded, and a warning under 10 per group. Token counts are not dollars or plan quota; never convert them. Draw a conclusion only with 10 comparable fixes in each group, and name any confounders, such as a different model, effort, or fix size, from the `routes` line.
