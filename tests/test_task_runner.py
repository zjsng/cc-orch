#!/usr/bin/env python3
"""Tests for cc-task's routed task runner, against tests/fake_cc_orch.py: never a live worker or real state."""

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_task_companion import SCRIPT, Base  # noqa: E402

FAKE = Path(__file__).resolve().parent / "fake_cc_orch.py"
CONTINUE = "progress so far\ncc-task: continue"
HANDOFF = "goal: fix A\ndone: X\nnext: Y\nchecks: make test passed\nUNIQUE-HANDOFF-MARKER"
BRIEF = "Fix the parser. UNIQUE-BRIEF-MARKER\n"


class RunnerBase(Base):
    def setUp(self):
        super().setUp()
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        orch = self.tmp / "cc-orch"
        orch.write_text("#!/bin/sh\nexec %s -B %s \"$@\"\n" % (sys.executable, FAKE))
        orch.chmod(0o755)
        self.env.update(FAKE_CC_ORCH_DIR=str(self.fake), CC_TASK_CC_ORCH=str(orch))
        self.repo = self.make_repo()

    def plan(self, *steps):
        (self.fake / "plan.json").write_text(json.dumps(list(steps)))

    def run_cmd(self, *args, brief=BRIEF):
        p = subprocess.run([sys.executable, "-B", str(SCRIPT), "--dir", str(self.state)] + list(args),
                           input=brief, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                           timeout=60, cwd=self.tmp)
        return p.returncode, p.stdout + p.stderr

    def run_fix(self, task, *extra, brief=BRIEF):
        return self.run_cmd("run", task, "--shape", "small-repro", "--repo", str(self.repo), *extra, brief=brief)

    def calls(self):
        lines = (self.fake / "calls.jsonl").read_text().splitlines() if (self.fake / "calls.jsonl").exists() else []
        return [json.loads(l) for l in lines]

    def spawns(self):
        return [c for c in self.calls() if isinstance(c, list) and c[0] == "spawn"]

    def fix(self, task):
        return json.loads((self.state / "fixes" / (task + ".json")).read_text())


class RouteTests(RunnerBase):
    def route(self, *args):
        code, out = self.run_cmd("route", *args)
        self.assertEqual(code, 0, out)
        return json.loads(out)

    def test_table_defaults_and_overrides(self):
        expect = {"small-repro": ("writer", "opus", "high"), "uncertain": ("reader", "opus", "high"),
                  "high-impact": ("writer", "opus", "high"), "sweep": ("reader", "opus", "high"),
                  "mechanical": ("writer", "sonnet", "medium")}
        for shape, (role, model, effort) in expect.items():
            r = self.route(shape)
            self.assertEqual((r["role"], r["model"], r["effort"]), (role, model, effort), shape)
        r = self.route("mechanical", "--model", "opus", "--effort", "high", "--role", "reader")
        self.assertEqual((r["role"], r["model"], r["effort"]), ("reader", "opus", "high"))
        self.assertEqual(self.route("mechanical", "--script")["role"], "script")
        code, out = self.run_cmd("route", "sweep", "--script")
        self.assertEqual(code, 2, out)


class DispatchTests(RunnerBase):
    def test_writer_dispatch_and_usage_record(self):
        self.plan({"reply": "fixed"})
        code, out = self.run_fix("fix1")
        self.assertEqual(code, 0, out)
        spawn = self.spawns()[0]
        self.assertEqual(spawn[1], "fix1.w1")
        for pair in (("--model", "opus"), ("--effort", "high"), ("--ctx-guard", "on"), ("--idle-ttl", "0")):
            self.assertEqual(spawn[spawn.index(pair[0]) + 1], pair[1])
        self.assertIn("--add-dir", spawn)
        self.assertNotIn("--ro", spawn)
        prompt = Path(spawn[spawn.index("--prompt-file") + 1]).read_text()
        self.assertIn("UNIQUE-BRIEF-MARKER", prompt)
        self.assertIn("cc-task: continue", prompt)
        record = self.fix("fix1")
        self.assertEqual((record["outcome"], record["group"], record["incomplete"]), ("completed", "pilot", []))
        self.assertEqual(record["usage"]["by_role"]["writer"]["fresh_input"], 100)
        self.assertEqual(record["workers"][0]["role"], "writer")
        self.assertIsNotNone(record["revision"]["start"])
        text = (self.state / "fixes" / "fix1.json").read_text()
        self.assertNotIn("UNIQUE-BRIEF-MARKER", text)
        self.assertIn(["usage", "--task", "fix1.", "--json", "--top", "0"], self.calls())

    def test_reader_reviewer_and_mechanical_routes(self):
        self.plan({}, {}, {})
        self.assertEqual(self.run_cmd("run", "u1", "--shape", "uncertain", "--repo", str(self.repo))[0], 0)
        self.assertEqual(self.run_cmd("run", "u1", "--shape", "uncertain", "--repo", str(self.repo),
                                      "--role", "reviewer", "--diff", "main...HEAD")[0], 0)
        self.assertEqual(self.run_cmd("run", "m1", "--shape", "mechanical", "--repo", str(self.repo))[0], 0)
        reader, reviewer, mech = self.spawns()
        self.assertEqual(reader[1], "u1.r1")
        self.assertIn("--ro", reader)
        self.assertNotIn("cc-task: continue", Path(reader[reader.index("--prompt-file") + 1]).read_text())
        self.assertEqual((reviewer[1], reviewer[reviewer.index("--diff") + 1]), ("u1.v2", "main...HEAD"))
        self.assertEqual(mech[mech.index("--model") + 1], "sonnet")
        self.assertEqual(mech[mech.index("--effort") + 1], "medium")
        self.assertEqual(set(self.fix("u1")["usage"]["by_role"]), {"reader", "reviewer"})

    def test_mechanical_script_runs_without_a_worker_and_reports_failure(self):
        code, out = self.run_cmd("run", "m2", "--shape", "mechanical", "--repo", str(self.repo), "--",
                                 sys.executable, "-c", "print('passed'); raise SystemExit(3)", brief="")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.spawns(), [])
        record = self.fix("m2")
        self.assertEqual((record["outcome"], record["workers"][0]["role"]), ("failed", "script"))
        self.assertEqual(record["usage"]["total"]["calls"], 0)

    def test_worker_failure_and_timeout_exits_pass_through(self):
        self.plan({"exit": 1, "status": "error"}, {"exit": 124, "status": "timeout"})
        self.assertEqual(self.run_fix("f1")[0], 1)
        self.assertEqual(self.fix("f1")["outcome"], "failed")
        self.assertEqual(self.run_fix("f2")[0], 124)

    def test_refusals(self):
        self.assertEqual(self.run_fix("bad.id")[0], 2)
        self.assertEqual(self.run_fix("e1", brief="  \n")[0], 2)
        (self.fake / "list.txt").write_text("other working 1m 3t opus/high @repo editing\n")
        code, out = self.run_fix("busy")
        self.assertEqual(code, 2, out)
        self.assertIn("worker other is live", out)
        self.assertEqual(self.spawns(), [])
        (self.fake / "list.txt").write_text("reader warm 5m left 1t opus/high ro @repo\n")
        self.plan({})
        self.assertEqual(self.run_fix("ok")[0], 0)  # a live read-only worker is no writer

    def test_usage_incomplete_is_recorded_not_failed(self):
        self.plan({"partial": 1})
        self.assertEqual(self.run_fix("p1")[0], 0)
        self.assertIn("p1.w1: 1 turn(s) without a result", self.fix("p1")["incomplete"])
        (self.fake / "usage-fail").write_text("")
        self.plan({}, {})
        (self.fake / "step.json").write_text("0")
        self.assertEqual(self.run_fix("p2")[0], 0)
        self.assertIsNone(self.fix("p2")["usage"])


class HandoffTests(RunnerBase):
    def test_verified_handoff_starts_a_fresh_successor(self):
        self.plan({"reply": CONTINUE, "handoff": HANDOFF, "run": ["sh", "-c", "echo b > b.txt"]}, {"reply": "done"})
        code, out = self.run_fix("h1")
        self.assertEqual(code, 0, out)
        first, second = self.spawns()
        self.assertEqual((first[1], second[1]), ("h1.w1", "h1.w2"))
        prompt = Path(second[second.index("--prompt-file") + 1]).read_text()
        self.assertIn("UNIQUE-HANDOFF-MARKER", prompt)
        self.assertIn("UNIQUE-BRIEF-MARKER", prompt)
        self.assertEqual(len(self.fix("h1")["workers"]), 2)

    def test_unsafe_handoffs_stop_with_a_ready_brief(self):
        cases = {
            "bg": ({"header": " bg=1"}, "bg=1"),
            "branch": ({"run": ["git", "checkout", "-q", "-b", "other"]}, "branch changed"),
            "limit": ({}, "limit of 0"),
            "big": ({"handoff": "x" * 9000}, "must be 1-8192"),
            "secret": ({"handoff": "next: token=abcdef123"}, "credential"),
            "missing": ({"handoff": None}, "no handoff file"),
            "writer": ({"run": ["sh", "-c", "echo 'other working 1m 3t opus/high @repo' > %s"
                                % (self.fake / "list.txt")]}, "worker other is live"),
            "warm": ({"after": "warm"}, "h-warm.w1 is live"),  # last: its worker stays warm
        }
        for case, (step, reason) in cases.items():
            with self.subTest(case):
                (self.fake / "list.txt").write_text("")
                full = dict({"reply": CONTINUE, "handoff": HANDOFF}, **step)
                if full["handoff"] is None:
                    del full["handoff"]
                self.plan(full, {})
                (self.fake / "step.json").write_text("0")
                before = len(self.spawns())
                code, out = self.run_fix("h-" + case, *(["--max-successors", "0"] if case == "limit" else []))
                self.assertEqual(code, 6, out)
                self.assertIn(reason, out)
                self.assertIn("resume: ", out)
                self.assertEqual(len(self.spawns()), before + 1)
                ready = self.state / "runs" / ("h-" + case) / "next-brief.md"
                self.assertEqual(ready.exists(), case not in ("big", "secret", "missing"))
                self.assertEqual(self.fix("h-" + case)["outcome"], "handoff-stopped")
                self.git(self.repo, "checkout", "-q", "main")
        self.assertFalse([c for c in self.calls() if isinstance(c, list) and c[0] == "stop"])

    def test_ambiguous_endings_fail_closed(self):
        cases = {  # a handoff file or a misplaced signal without a final signal line is never "completed"
            "tail": ({"reply": CONTINUE + "\nHandoff: X", "handoff": HANDOFF}, "not as its last line", True),
            "nosig": ({"reply": "all done", "handoff": HANDOFF}, "does not end with the continuation", True),
            "bad": ({"reply": "all done", "handoff": "next: token=abcdef123"}, "credential", False),
        }
        for case, (step, reason, ready) in cases.items():
            with self.subTest(case):
                self.plan(step, {"reply": "done"})
                (self.fake / "step.json").write_text("0")
                before = len(self.spawns())
                code, out = self.run_fix("a-" + case)
                self.assertEqual(code, 6, out)
                self.assertIn(reason, out)
                self.assertEqual(len(self.spawns()), before + 1)
                self.assertEqual((self.state / "runs" / ("a-" + case) / "next-brief.md").exists(), ready)
                self.assertEqual(self.fix("a-" + case)["outcome"], "handoff-stopped")
        code, out = self.run_cmd("run", "a-tail", "--resume")  # only a deliberate resume continues
        self.assertEqual(code, 0, out)
        self.assertIn("UNIQUE-HANDOFF-MARKER", Path(self.spawns()[-1][self.spawns()[-1].index("--prompt-file") + 1])
                      .read_text())

    def test_running_job_and_stale_note_stop_the_handoff(self):
        dep = self.repo / "dep.cfg"
        dep.write_text("v1\n")
        self.assertEqual(self.run_task("note", "save", "n1", "--repo", str(self.repo), "--dep", str(dep))[0], 0)
        self.plan({"reply": CONTINUE, "handoff": HANDOFF, "run": ["sh", "-c", "echo v2 > dep.cfg"]})
        code, out = self.run_fix("n1", "--note", "n1")
        self.assertEqual(code, 6, out)
        self.assertIn("note n1: dep dep.cfg changed", out)
        code, out = self.run_task("job", "start", "slow", "--cwd", str(self.repo), "--", "sleep", "30")
        self.assertEqual(code, 0, out)
        self.plan({"reply": CONTINUE, "handoff": HANDOFF})
        (self.fake / "step.json").write_text("0")
        code, out = self.run_fix("j1")
        self.assertEqual(code, 2, out)  # refused before it starts a writer
        self.assertIn("job slow is running", out)

    def test_resume_after_a_stop_and_refusal_while_a_writer_is_live(self):
        self.plan({"reply": CONTINUE, "handoff": HANDOFF}, {"reply": "done"})
        self.assertEqual(self.run_fix("r1", "--max-successors", "0")[0], 6)
        self.assertEqual(self.run_fix("r1")[0], 2)  # a plain run refuses a stopped task
        (self.fake / "list.txt").write_text("other working 1m 3t opus/high @repo\n")
        code, out = self.run_cmd("run", "r1", "--resume")
        self.assertEqual(code, 2, out)
        self.assertIn("cannot resume", out)
        (self.fake / "list.txt").write_text("")
        code, out = self.run_cmd("run", "r1", "--resume")
        self.assertEqual(code, 0, out)
        last = self.spawns()[-1]
        self.assertEqual(last[1], "r1.w2")
        self.assertIn("UNIQUE-HANDOFF-MARKER", Path(last[last.index("--prompt-file") + 1]).read_text())
        self.assertEqual(self.fix("r1")["outcome"], "completed")

    def test_interrupted_runner_never_stops_its_worker(self):
        self.plan({"sleep": 3})
        p = subprocess.Popen([sys.executable, "-B", str(SCRIPT), "--dir", str(self.state), "run", "i1", "--shape",
                              "small-repro", "--repo", str(self.repo)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=self.env, text=True)
        p.stdin.write(BRIEF)
        p.stdin.close()
        deadline = time.time() + 20
        while not self.spawns() and time.time() < deadline:
            time.sleep(0.05)
        os.kill(p.pid, signal.SIGTERM)
        out = p.stdout.read()
        p.stdout.close()
        self.assertEqual(p.wait(timeout=20), 128 + signal.SIGTERM, out)
        self.assertIn("never stopped", out)
        record = self.fix("i1")
        self.assertEqual(record["outcome"], "interrupted")
        self.assertTrue(any("interrupted" in r for r in record["incomplete"]))
        while {"done": "i1.w1"} not in self.calls() and time.time() < deadline:
            time.sleep(0.05)
        self.assertIn({"done": "i1.w1"}, self.calls())  # the worker finished on its own
        self.assertFalse([c for c in self.calls() if isinstance(c, list) and c[0] == "stop"])


class ReportTests(RunnerBase):
    def record(self, task, group, accepted, fresh, incomplete=(), **quality):
        record = {"schema": 1, "task": task, "repo": os.path.realpath(self.repo), "group": group,
                  "usage": {"by_role": {}, "total": {"calls": 1, "fresh_input": fresh, "cache_creation": 0,
                                                     "cache_read": 10, "output": 5, "peak": 1}},
                  "incomplete": list(incomplete), "elapsed_s": 60, "workers": [],
                  "quality": dict(quality, **({"accepted": accepted} if accepted else {}))}
        self.state.mkdir(exist_ok=True, mode=0o700)
        (self.state / "fixes").mkdir(exist_ok=True, mode=0o700)
        (self.state / "fixes" / (task + ".json")).write_text(json.dumps(record))

    def test_report_medians_exclusions_and_warnings(self):
        for i, fresh in enumerate((100, 300, 200)):
            self.record("b%d" % i, "baseline", "yes", fresh, gates_first_run="pass")
        self.record("b-inc", "baseline", "yes", 9999, incomplete=["x"])
        self.record("b-no", "baseline", "no", 1)
        self.record("b-unk", "baseline", None, 1)
        for i in range(10):
            self.record("p%d" % i, "pilot", "yes", 50 + i)
        code, out = self.run_cmd("fix", "report", "--repo", str(self.repo), "--json")
        self.assertEqual(code, 0, out)
        groups = json.loads(out)["groups"]
        b, p = groups["baseline"], groups["pilot"]
        self.assertEqual((b["comparable"], b["excluded_incomplete"], b["rejected"], b["acceptance_unknown"]),
                         (3, 1, 1, 1))
        self.assertEqual(b["tokens"]["fresh_input"]["median"], 200)
        self.assertIn("draw no conclusion", b["warning"])
        self.assertIsNone(p["warning"])
        self.assertEqual(p["gates_first_run"], {"pass": 0, "known": 0, "unknown": 10})
        code, out = self.run_cmd("fix", "report", "--repo", str(self.repo))
        self.assertIn("not dollars, and not plan quota", out)
        self.assertNotIn("$", out)

    def test_linked_worktree_records_group_by_repository(self):
        wt = self.tmp / "wt"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat", str(wt))
        code, out = self.run_cmd("run", "m-wt", "--shape", "mechanical", "--repo", str(wt), "--",
                                 sys.executable, "-c", "pass", brief="")
        self.assertEqual(code, 0, out)
        record = self.fix("m-wt")
        self.assertEqual(record["repo"], os.path.realpath(wt))  # the actual worktree stays for handoff and locks
        self.assertEqual(record["repo_id"], os.path.realpath(self.repo / ".git"))
        self.record("legacy-wt", "pilot", "yes", 1)  # a record without an identity matches its exact path only
        legacy = self.state / "fixes" / "legacy-wt.json"
        legacy.write_text(legacy.read_text().replace(os.path.realpath(self.repo), os.path.realpath(wt)))
        other = self.tmp / "other"
        other.mkdir()
        self.git(self.tmp, "clone", "-q", str(self.repo), str(other / "repo"))  # same basename, separate clone

        def records(repo, *extra):
            code, out = self.run_cmd("fix", "report", "--repo", str(repo), "--json", *extra)
            self.assertEqual(code, 0, out)
            return json.loads(out)["groups"]["pilot"]["records"]

        self.assertEqual((records(self.repo), records(wt), records(other / "repo")), (1, 2, 0))
        self.assertEqual((records(self.repo, "--shape", "mechanical"), records(self.repo, "--shape", "sweep")), (1, 0))
        self.git(self.repo, "worktree", "remove", "--force", str(wt))
        self.assertEqual(records(self.repo), 1)
        code, out = self.run_cmd("fix", "record", "m-wt", "--repo", str(self.repo), "--accepted", "yes")
        self.assertEqual(code, 0, out)
        code, out = self.run_cmd("fix", "record", "m-wt", "--repo", str(other / "repo"), "--accepted", "no")
        self.assertEqual(code, 2, out)
        self.assertEqual(self.fix("m-wt")["quality"], {"accepted": "yes"})

    def test_record_keeps_quality_across_runner_saves(self):
        self.plan({}, {})
        self.assertEqual(self.run_fix("q1")[0], 0)
        code, out = self.run_cmd("fix", "record", "q1", "--accepted", "yes", "--reviewer-findings", "2")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.run_fix("q1")[0], 0)
        record = self.fix("q1")
        self.assertEqual(record["quality"], {"accepted": "yes", "reviewer_findings": 2})
        self.assertEqual(len(record["workers"]), 2)
        code, out = self.run_cmd("fix", "record", "q1", "--usage-prefix", "x")
        self.assertEqual(code, 2, out)
        code, out = self.run_cmd("fix", "record", "old1", "--repo", str(self.repo), "--group", "baseline",
                                 "--usage-prefix", "q1.", "--accepted", "yes")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.fix("old1")["usage"]["total"]["fresh_input"], 200)


if __name__ == "__main__":
    unittest.main()
