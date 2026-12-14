# Pilot: does task routing save tokens without losing quality?

Run per repo. Record real measurements only: a value nobody captured is written `unknown`, never estimated.

1. **Pick the baseline.** Take the last 10 merged fixes of comparable shape and size, done before routing. *Done when* each has its usage, or is marked `unknown`, and its quality signals.
2. **Run the trial.** Route the next 10 fixes with [`routing.md`](routing.md) and the issue record. Change nothing else about how work is chosen.
3. **Measure each fix.**
   - Usage: fresh input, cache creation, cache read, and output tokens, and request count. Take them from `cc-orch usage`, which the runtime owns; run `cc-orch usage --help` for its current flags, and where it is unavailable, record `unknown`.
   - Quality: gates passing on the first run, reliable reviewer findings, human corrections, and reopens or regressions within 14 days.
4. **Report.** For each group, give n, the median and range of each metric, and the per-fix table. Draw a conclusion only with 10 measured fixes in each group, and name any confounders, such as a different model, effort, or fix size.
