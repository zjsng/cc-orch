# Routing by task shape

Pick the shape before the first spawn and put it in the brief. `cc-task.py route SHAPE` prints this table's pick, and `cc-task.py run` applies it ([`task-companion.md`](task-companion.md)); change both together. The default model is `opus` at `high`. Explicit user, project, and approval rules on model, effort, tools, and review always win over this table.

| Shape | Who | Model | Review | Stop when |
| --- | --- | --- | --- | --- |
| **Small repro**: a known failing case with a local fix | one writer | default | the repo's gates | the repro goes red, then green, and the gates pass |
| **Uncertain**: the root cause is unknown | one `--ro` reader, then one writer | default; `--effort xhigh` for a hard root cause | a fresh reader on the diff | the root cause reproduces, or two hypotheses fail: report what was ruled out and ask |
| **High-impact**: protocol, economy, persistence, migrations, data formats | one writer | default or `--effort xhigh` | an independent `--ro --diff` reviewer | the gates pass and the reviewer finds no reliable issue, then the user decides on merge |
| **Sweep**: hunt many issues | `--ro` readers, one area each | default | the talker dedups and decides | a round finds no reliable new root cause |
| **Mechanical**: rename, format, version bump, rebase, merge, worktree cleanup, PR body, doc edit | a script or repo command first, else one writer | `--model sonnet --effort medium` when the rules allow | the repo's gates | the command exits and the gates pass |

- Integration and benchmark runs keep the default model whatever their shape.
- **One writer** per checkout at a time. A sweep's findings go to one writer as one plan.
- **Independent review** means a new worker name on the diff, briefed with the issue record, not the writer's reasoning. Spend it where a wrong change is expensive: the high-impact and uncertain rows.
- **Dedup by root cause**: one issue record per root cause, with each symptom listed under it. A finding that shares a root cause joins that record instead of starting a fix.
- **Escalation is the user's call.** Routing never lifts `--ro`, adds `--allow-agents`, switches model, or skips an approval on its own; ask when a row needs one of those.
- **Fresh context**: brief from the current issue record and handoff ([`task-companion.md`](task-companion.md)). Read campaign history only where the record points into it.
