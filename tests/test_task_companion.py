#!/usr/bin/env python3
"""Tests for the optional skill companion skills/claude-orchestrator/scripts/cc-task.py. Python 3 stdlib only.

Run: `python3 tests/test_task_companion.py [-k NAME]`. Each test uses its own private temp state dir, disposable Git
repos and harmless commands (sh, echo, sleep); nothing touches live workers, Claude or the user's state.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "claude-orchestrator" / "scripts" / "cc-task.py"
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.invalid"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cc-task-test-"))
        self.state = self.tmp / "state"
        self.env = dict(os.environ, **GIT_ENV)
        self.env.pop("CC_TASK_DIR", None)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for started in self.state.glob("jobs/*/started.json"):
            try:  # the supervisor leads its own session, so this ends it and any child still running
                os.killpg(json.loads(started.read_text())["pid"], signal.SIGKILL)
            except (OSError, ValueError):
                pass
        subprocess.run(["rm", "-rf", str(self.tmp)], check=False)

    def run_task(self, *args, cwd=None):
        p = subprocess.run([sys.executable, str(SCRIPT), "--dir", str(self.state)] + list(args), cwd=cwd or self.tmp,
                           env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def git(self, repo, *args):
        subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false"] + list(args), env=self.env,
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def make_repo(self, name="repo"):
        repo = self.tmp / name
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        (repo / "a.txt").write_text("alpha UNIQUE-SOURCE-MARKER\n")
        self.git(repo, "add", "a.txt")
        self.git(repo, "commit", "-q", "-m", "init")
        return repo


class JobTests(Base):
    def test_concurrent_duplicate_start_launches_once(self):
        counter = self.tmp / "count"
        argv = ["job", "start", "dup", "--", "sh", "-c", 'echo x >> "$0"; sleep 0.5', str(counter)]
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: self.run_task(*argv), range(8)))
        self.assertEqual([rc for rc, _ in results], [0] * 8, results)
        self.assertEqual(sum("not launching it again" in out for _, out in results), 7)
        rc, out = self.run_task("job", "wait", "dup", "--timeout", "20")
        self.assertEqual(rc, 0, out)
        self.assertEqual(counter.read_text(), "x\n")
        rc, out = self.run_task(*argv)  # reuse after completion also never relaunches
        self.assertEqual(rc, 0, out)
        self.assertIn("succeeded", out)
        self.assertEqual(counter.read_text(), "x\n")

    def test_reuse_after_checkout_change_is_refused_and_advised(self):
        repo = self.make_repo()
        rc, out = self.run_task("job", "start", "gate", "--cwd", str(repo), "--", "true")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.run_task("job", "wait", "gate", "--timeout", "20")[0], 0)
        rc, out = self.run_task("job", "start", "gate", "--cwd", str(repo), "--", "true")
        self.assertEqual(rc, 0, out)  # unchanged checkout: the finished job is reported, not rerun
        self.assertIn("not launching it again", out)
        self.assertNotIn("advisory", out)

        (repo / "a.txt").write_text("edited\n")
        rc, out = self.run_task("job", "status", "gate")
        self.assertEqual(rc, 0, out)  # the record stands; the drift is advisory
        self.assertIn("advisory: checkout changed since start: uncommitted changes differ", out)
        rc, out = self.run_task("job", "start", "gate", "--cwd", str(repo), "--", "true")
        self.assertEqual(rc, 2, out)
        self.assertIn("use a new id", out)

        self.git(repo, "commit", "-q", "-am", "two")
        rc, out = self.run_task("job", "status", "gate")
        self.assertIn("HEAD", out)
        rc, out = self.run_task("job", "start", "gate", "--cwd", str(self.tmp), "--", "true")
        self.assertEqual(rc, 2, out)
        self.assertIn("already ran in", out)
        meta = json.loads((self.state / "jobs" / "gate" / "meta.json").read_text())
        self.assertEqual(sorted(meta), ["argv_sha256", "checkout", "created", "cwd", "id", "schema"])
        self.assertEqual(len(meta["checkout"]["head"]), 40)

    def test_reused_id_with_another_command_is_refused(self):
        rc, out = self.run_task("job", "start", "same", "--", "true")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.run_task("job", "wait", "same", "--timeout", "20")[0], 0)
        rc, out = self.run_task("job", "start", "same", "--", "false")
        self.assertEqual(rc, 2, out)  # never the old success for a different command
        self.assertIn("different command; use a new id", out)
        self.assertNotIn("succeeded", out)
        rc, out = self.run_task("job", "start", "same", "--", "true")
        self.assertEqual(rc, 0, out)  # the same command still deduplicates
        self.assertIn("not launching it again", out)
        rc, out = self.run_task("job", "start", "fresh-id", "--", "false")
        if rc == 0:  # the launch may settle while `false` still runs: transient, so wait for its exit
            self.assertIn("running", out)
            rc, out = self.run_task("job", "wait", "fresh-id", "--timeout", "20")
        self.assertEqual(rc, 1, out)  # the verdict is still the failed exit

        for job_id, first, second in (("split", ["echo", "a b"], ["echo", "a", "b"]),
                                      ("shift", ["echo", "ab", ""], ["echo", "a", "b"]),
                                      ("empty", ["echo", ""], ["echo"])):
            self.assertEqual(self.run_task("job", "start", job_id, "--", *first)[0], 0)
            rc, out = self.run_task("job", "start", job_id, "--", *second)
            self.assertEqual(rc, 2, (job_id, out))

        meta_path = self.state / "jobs" / "same" / "meta.json"
        meta = json.loads(meta_path.read_text())
        self.assertRegex(meta["argv_sha256"], "^[0-9a-f]{64}$")
        del meta["argv_sha256"]  # a job claimed before the identity existed
        meta_path.write_text(json.dumps(meta))
        rc, out = self.run_task("job", "start", "same", "--", "true")
        self.assertEqual(rc, 2, out)
        self.assertIn("no recorded command identity; use a new id", out)

    def test_command_exit_124_is_not_a_wait_timeout(self):
        self.run_task("job", "start", "t", "--", "sh", "-c", "exit 124")
        rc, out = self.run_task("job", "wait", "t", "--timeout", "20")
        self.assertEqual(rc, 1, out)
        self.assertIn("command exit=124", out)
        self.assertNotIn("timed out", out)

    def test_failure_that_prints_passed_is_failed(self):
        self.run_task("job", "start", "f", "--", "sh", "-c", "echo 'all tests passed'; exit 1")
        rc, out = self.run_task("job", "wait", "f", "--timeout", "20")
        self.assertEqual(rc, 1, out)
        self.assertIn("job f: failed command exit=1", out)
        self.assertIn("all tests passed", out)  # shown verbatim, never interpreted

    def test_job_survives_its_observers(self):
        marker = self.tmp / "finished"
        t0 = time.monotonic()
        rc, out = self.run_task("job", "start", "d", "--", "sh", "-c", 'sleep 1.5; echo ok > "$0"', str(marker))
        self.assertEqual(rc, 0, out)
        self.assertLess(time.monotonic() - t0, 1.4, "start must return without waiting for the job")
        observer = subprocess.Popen([sys.executable, str(SCRIPT), "--dir", str(self.state), "job", "wait", "d"],
                                    env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.3)
        observer.kill()
        observer.wait()
        rc, out = self.run_task("job", "wait", "d", "--timeout", "20")  # reattach
        self.assertEqual(rc, 0, out)
        self.assertEqual(marker.read_text(), "ok\n")

    def test_wait_timeout_then_status(self):
        self.run_task("job", "start", "slow", "--", "sleep", "30")
        rc, out = self.run_task("job", "wait", "slow", "--timeout", "0.3")
        self.assertEqual(rc, 124, out)
        self.assertIn("wait timed out after 0.3s; the command is still running", out)
        self.assertEqual(self.run_task("job", "status", "slow")[0], 5)

    def test_killed_supervisor_is_interrupted(self):
        self.run_task("job", "start", "k", "--", "sleep", "30")
        started = json.loads((self.state / "jobs" / "k" / "started.json").read_text())
        os.killpg(started["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            rc, out = self.run_task("job", "status", "k")
            if rc != 5:
                break
            time.sleep(0.05)
        self.assertEqual(rc, 4, out)
        self.assertIn("interrupted", out)

    def test_claimed_but_never_launched_goes_pending_then_interrupted(self):
        jobs = self.state / "jobs"
        jobs.mkdir(parents=True, mode=0o700)
        self.state.chmod(0o700)
        for job_id, age in (("fresh", 0), ("stale", 3600)):
            (jobs / job_id).mkdir()
            meta = {"schema": 1, "id": job_id, "argv_sha256": "0", "argc": 1, "cwd": str(self.tmp), "label": None,
                    "created": time.time() - age}
            (jobs / job_id / "meta.json").write_text(json.dumps(meta))
        rc, out = self.run_task("job", "status", "fresh")
        self.assertEqual(rc, 5, out)
        self.assertIn("pending", out)
        rc, out = self.run_task("job", "status", "stale")
        self.assertEqual(rc, 4, out)

    def test_missing_and_bad_ids(self):
        rc, out = self.run_task("job", "status", "nope")
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.run_task("job", "start", "../x", "--", "true")[0], 2)
        self.assertEqual(self.run_task("job", "start", "x")[0], 2)
        self.assertEqual(self.run_task("job", "start", "x", "--cwd", str(self.tmp / "no"), "--", "true")[0], 2)

    def test_command_not_found_fails(self):
        self.run_task("job", "start", "nf", "--", str(self.tmp / "no-such-binary"))
        rc, out = self.run_task("job", "wait", "nf", "--timeout", "20")
        self.assertEqual(rc, 1, out)
        self.assertIn("command exit=127", out)

    def test_argv_is_not_evaluated_or_stored(self):
        pwned = self.tmp / "pwned"
        secret = "SECRET-VALUE-4242"
        self.run_task("job", "start", "lit", "--", "echo", "$(touch %s)" % pwned, ";", secret)
        rc, out = self.run_task("job", "wait", "lit", "--timeout", "20")
        self.assertEqual(rc, 0, out)
        self.assertNotIn(secret, out)  # success prints no log excerpt
        self.assertFalse(pwned.exists())
        log = (self.state / "jobs" / "lit" / "output.log").read_text()
        self.assertEqual(log, "$(touch %s) ; %s\n" % (pwned, secret))
        jobdir = self.state / "jobs" / "lit"
        for f in jobdir.iterdir():
            if f.name != "output.log":
                self.assertNotIn(secret, f.read_text(), f.name)
        self.assertEqual(jobdir.stat().st_mode & 0o077, 0)
        self.assertEqual((jobdir / "output.log").stat().st_mode & 0o077, 0)

    def test_failure_excerpt_is_short(self):
        loop = "i=0; while [ $i -lt 500 ]; do echo line$i; i=$((i+1)); done; exit 2"
        self.run_task("job", "start", "big", "--", "sh", "-c", loop)
        rc, out = self.run_task("job", "wait", "big", "--timeout", "20")
        self.assertEqual(rc, 1, out)
        self.assertIn("line499", out)
        self.assertNotIn("line480", out)
        self.assertLess(len(out), 2600)

    def test_shared_state_dir_must_be_private(self):
        self.state.mkdir(mode=0o755)
        self.state.chmod(0o755)
        rc, out = self.run_task("job", "status", "x")
        self.assertEqual(rc, 2)
        self.assertIn("private", out)


class NoteTests(Base):
    def test_dirty_evidence_goes_stale(self):
        repo = self.make_repo()
        (repo / "u.txt").write_text("untracked\n")
        (repo / "a.txt").write_text("alpha dirty UNIQUE-SOURCE-MARKER\n")
        save = ["note", "save", "n", "--repo", str(repo), "--path", "a.txt", "--path", "u.txt", "--dep", "cfg.json",
                "--caller", "a.txt:1", "--oracle", "prints alpha", "--unknown", "why alpha"]
        rc, out = self.run_task(*save, cwd=repo)
        self.assertEqual(rc, 0, out)
        self.assertIn("cfg.json does not exist", out)
        rc, out = self.run_task("note", "check", "n")
        self.assertEqual(rc, 0, out)
        self.assertIn("fresh", out)
        self.assertIn("navigation only", out)
        self.assertIn("caller: a.txt:1", out)
        self.assertIn("[file, untracked]", out)
        self.assertIn("[file, changed]", out)
        self.assertIn("[missing, absent]", out)
        record = (self.state / "notes" / "n.json").read_text()
        self.assertNotIn("UNIQUE-SOURCE-MARKER", record)

        (repo / "u.txt").write_text("untracked, edited\n")
        rc, out = self.run_task("note", "check", "n")
        self.assertEqual(rc, 1, out)
        self.assertIn("stale: source u.txt changed", out)

        self.run_task(*save, cwd=repo)
        (repo / "cfg.json").write_text("{}\n")
        rc, out = self.run_task("note", "check", "n")
        self.assertEqual(rc, 1, out)
        self.assertIn("dep cfg.json appeared", out)

        self.run_task(*save, cwd=repo)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "two")
        rc, out = self.run_task("note", "check", "n")
        self.assertEqual(rc, 1, out)
        self.assertIn("HEAD moved", out)

    def test_two_checkouts_and_base(self):
        repo = self.make_repo()
        other = self.tmp / "wt"
        self.git(repo, "branch", "side")
        self.git(repo, "branch", "base")
        self.git(repo, "worktree", "add", "-q", str(other), "side")
        (other / "d").mkdir()
        (other / "d" / "x.cfg").write_text("v1\n")
        rc, out = self.run_task("note", "save", "two", "--repo", str(repo), "--repo", str(other), "--base", "base",
                                "--path", str(repo / "a.txt"), "--dep", str(other / "d"))
        self.assertEqual(rc, 0, out)
        rc, out = self.run_task("note", "check", "two")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("base base @"), 2, out)

        (other / "d" / "x.cfg").write_text("v2\n")
        rc, out = self.run_task("note", "check", "two")
        self.assertEqual(rc, 1, out)
        self.assertIn("dep d changed", out)

        (other / "d" / "x.cfg").write_text("v1\n")
        self.assertEqual(self.run_task("note", "check", "two")[0], 0)
        (other / "b.txt").write_text("b\n")
        self.git(other, "add", "b.txt")
        self.git(other, "commit", "-q", "-m", "side")
        self.git(repo, "branch", "-f", "base", "side")  # moves the base for both checkouts
        rc, out = self.run_task("note", "check", "two")
        self.assertEqual(rc, 1, out)
        self.assertIn("base base moved in %s" % os.path.realpath(repo), out)

    def test_missing_inputs(self):
        rc, out = self.run_task("note", "check", "none")
        self.assertEqual(rc, 3, out)
        rc, out = self.run_task("note", "save", "n", "--repo", str(self.tmp))
        self.assertEqual(rc, 2, out)
        self.assertIn("not a git checkout", out)
        repo = self.make_repo()
        self.assertEqual(self.run_task("note", "save", "n", "--repo", str(repo))[0], 0)
        subprocess.run(["rm", "-rf", str(repo)], check=True)
        rc, out = self.run_task("note", "check", "n")
        self.assertEqual(rc, 1, out)
        self.assertIn("checkout gone", out)

    def test_pointers_reject_content_and_credentials(self):
        repo = self.make_repo()
        for flag, value in (("--owner", "token=abcdef123456"), ("--repro", "line one\nline two"),
                            ("--log", "x" * 400), ("--caller", "ghp_" + "a" * 30)):
            rc, out = self.run_task("note", "save", "bad", "--repo", str(repo), flag, value)
            self.assertEqual(rc, 2, (flag, out))
            self.assertNotIn(value, out)
        self.assertFalse((self.state / "notes" / "bad.json").exists())


if __name__ == "__main__":
    unittest.main(verbosity=1)
