#!/usr/bin/env python3
"""End-to-end tests for cc-orch against a fake `claude` (tests/fake_claude.py). Python 3 stdlib only.

Run: `make test` (or `CC_ORCH=/path/to/cc-orch python3 tests/test_cc_orch.py [-k NAME]`).

Every test gets its own temp dir holding the state dir (CLAUDE_ORCHESTRATOR_DIR), a git repo, the fake's sessions and
log, and sanitizer reports. A test fails if a sanitizer wrote a report, including from a forked host, whose stderr is
/dev/null.
"""

import fcntl
import json
import os
import pty
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = os.environ.get("CC_ORCH") or str(ROOT / "cc-orch")
FAKE = ROOT / "tests" / "fake_claude.py"
HEADER = re.compile(r"^\[(?P<name>[\w.-]+)\] (?P<status>\w+) (?P<turns>\d+)t \d+\.\ds")


def wait_until(check, timeout=10.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out waiting for " + what)


def req(mid, ctx, tool=True, nested=False, out=1, model="opus-x", text=None, usage=True):
    """A fake script line: one streamed assistant block of request `mid` with `ctx` context tokens."""
    content = ([{"type": "text", "text": text}] if text else []) + (
        [{"type": "tool_use", "id": "t_" + mid, "name": "Read", "input": {"file_path": "x"}}] if tool else [])
    ev = {"type": "assistant", "message": {"id": mid, "model": model, "content": content}}
    if usage:
        ev["message"]["usage"] = {"input_tokens": 2, "cache_creation_input_tokens": 0,
                                  "cache_read_input_tokens": ctx - 2, "output_tokens": out}
    if nested:
        ev["parent_tool_use_id"] = "toolu_parent"
    return "@emit " + json.dumps(ev)


def script(*lines):
    return "\n".join(lines) + "\n"


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cc-orch-test-")).resolve()
        self.state = self.tmp / "state"
        self.fakebin = self.tmp / "bin"
        self.fakebin.mkdir()
        claude = self.fakebin / "claude"
        claude.write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, FAKE))
        claude.chmod(0o755)
        self.log = self.tmp / "fake.jsonl"
        self.san = self.tmp / "san"
        self.san.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "FAKE_CLAUDE_"))}
        env.update(
            PATH="%s%s%s" % (self.fakebin, os.pathsep, os.environ.get("PATH", "/usr/bin:/bin")),
            CLAUDE_ORCHESTRATOR_DIR=str(self.state),
            FAKE_CLAUDE_LOG=str(self.log),
            FAKE_CLAUDE_HOME=str(self.tmp / "sessions"),
            ASAN_OPTIONS="log_path=%s/asan:abort_on_error=0" % self.san,
            UBSAN_OPTIONS="log_path=%s/ubsan:print_stacktrace=1:halt_on_error=1" % self.san,
            GIT_CONFIG_GLOBAL=str(self.tmp / "gitconfig"),
            GIT_CONFIG_NOSYSTEM="1",
        )
        (self.tmp / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n")
        self.env = env
        self.procs = []
        self.repo = self.make_repo("repo")

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.communicate()
        if self.state.is_dir():
            subprocess.run([BIN, "stop", "--all"], env=self.env, capture_output=True, timeout=60)
            wait_until(lambda: not self.live_workers(), 30, "hosts to exit")
        for e in self.events("start") + self.events("attach"):  # a fake whose host died
            try:
                os.kill(e["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
        reports = sorted(self.san.iterdir())
        text = "".join(p.read_text(errors="replace") for p in reports)
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.assertEqual(reports, [], "sanitizer reports:\n" + text)

    # ---- helpers

    def make_repo(self, name):
        repo = self.tmp / name
        repo.mkdir()
        (repo / "a.txt").write_text("one\n")
        self.git(repo, "init", "-q")
        return repo

    def git(self, repo, *args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=self.env, stdout=subprocess.DEVNULL)

    def commit(self, repo, msg="c"):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", msg)

    def sid(self, name):
        return re.search(r" sid=(\S+) ", self.ok("status", name)).group(1)

    def run_cc(self, *args, input=None, timeout=60, env=None):
        return subprocess.run([BIN, *map(str, args)], input=input, capture_output=True, text=True, timeout=timeout,
                              env=env or self.env, stdin=None if input is not None else subprocess.DEVNULL)

    def ok(self, *args, **kw):
        r = self.run_cc(*args, **kw)
        self.assertEqual(r.returncode, 0, "cc-orch %s\nstdout:\n%s\nstderr:\n%s" % (args, r.stdout, r.stderr))
        return r.stdout

    def fails(self, code, pattern, *args, **kw):
        r = self.run_cc(*args, **kw)
        self.assertEqual(r.returncode, code, "cc-orch %s\nstdout:\n%s\nstderr:\n%s" % (args, r.stdout, r.stderr))
        self.assertRegex(r.stdout + r.stderr, pattern)
        return r

    def start(self, *args, input=None):
        stdin = subprocess.DEVNULL
        if input:  # from a file: a pipe closed by hand trips up communicate() on some Pythons
            stdin = self.tmp / ("stdin-%d" % len(self.procs))
            stdin.write_text(input)
            stdin = open(stdin)
        p = subprocess.Popen([BIN, *map(str, args)], stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=self.env)
        if input:
            stdin.close()
        self.procs.append(p)
        return p

    def finish(self, p, timeout=30):
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err

    def events(self, kind=None):
        if not self.log.exists():
            return []
        rows = [json.loads(l) for l in self.log.read_text().splitlines() if l.strip()]
        return [r for r in rows if kind is None or r["ev"] == kind]

    def wait_for_message(self, text, timeout=10):
        return wait_until(lambda: [e for e in self.events("user") if text in e["text"]], timeout, "message " + text)[0]

    def spawn(self, name, msg, *flags, cwd=None):
        return self.ok("spawn", name, "--cwd", cwd or self.repo, *flags, input=msg)

    def live_workers(self):
        live = []
        for f in (self.state / "w").glob("*"):
            with open(f, "rb") as fd:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except OSError:
                    live.append(f.name)
        return live

    def wait_exited(self, name, timeout=20):
        wait_until(lambda: name not in self.live_workers(), timeout, name + " to exit")

    def header(self, out):
        m = HEADER.match(out)
        self.assertIsNotNone(m, "no header in:\n" + out)
        return m

    def argv(self, n=-1):
        return self.events("start")[n]["argv"]

    def flag(self, argv, name):
        return argv[argv.index(name) + 1] if name in argv else None


class CommandLine(Case):
    def test_version_and_help(self):
        for f in ("--version", "-v"):
            self.assertRegex(self.ok(f), r"^cc-orch \d+\.\d+\.\d+\n$")
        out = self.ok("--help")
        for word in ("usage: cc-orch", "spawn NAME", "--idle-ttl", "--ro", "--diff", "--worktree", "--version"):
            self.assertIn(word, out)
        self.fails(2, "usage: cc-orch")

    def test_misuse_hints(self):
        r = self.repo
        self.fails(2, "unknown command 'frobnicate'", "frobnicate", "w")
        self.fails(2, "spawn needs a worker name: cc-orch spawn NAME MESSAGE", "spawn")
        self.fails(2, "stop needs a worker name.*--all", "stop")
        self.fails(2, "is not a worker name", "status", "_bad")
        self.fails(2, "unknown flag --modle; did you mean --model", "spawn", "w", "--modle", "opus", "x")
        self.fails(2, "unknown flag --bogus-thing; see --help", "spawn", "w", "--bogus-thing", "x")
        self.fails(2, "--model needs a value", "spawn", "w", "--model")
        self.fails(2, "--timeout needs a whole number", "spawn", "w", "--timeout", "soon", "x")
        self.fails(2, "bad --effort 'huge'", "spawn", "w", "--cwd", r, "--effort", "huge", "x")
        self.fails(2, "--ro already sets --tools", "spawn", "w", "--cwd", r, "--ro", "--tools", "Read", "x")
        self.fails(2, "--resume needs a session UUID", "spawn", "w", "--cwd", r, "--resume", "abc", "x")
        self.fails(2, "--interrupt only works with send", "spawn", "w", "--cwd", r, "--interrupt", "x")
        self.fails(2, "--follow only works with tail", "status", "w", "-f")
        self.fails(2, "--diff only works with spawn and send", "status", "w", "--diff")
        self.fails(2, "--all only works with stop", "list", "--all")
        self.fails(2, "got both --all and 'w'", "stop", "w", "--all")
        self.fails(2, "status takes one name, so 'extra' is extra", "status", "w", "extra")
        self.fails(2, "empty message", "spawn", "w", "--cwd", r, input="  \n")
        self.fails(2, "--cwd /nonexistent", "spawn", "w", "--cwd", "/nonexistent", "x")
        self.fails(1, "no worker 'nope'.*cc-orch spawn nope", "status", "nope")
        self.fails(1, "no worker 'nope'", "send", "nope", "hi")

    def test_state_dir_is_private(self):
        self.ok("list")
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.ok("list"), "(no workers)\n")

    def test_claude_missing(self):
        env = dict(self.env, PATH=str(self.tmp / "empty"))
        self.fails(127, r"cannot run `claude`.*PATH", "spawn", "w", "--cwd", self.repo, "x", env=env)


class Turns(Case):
    def test_spawn_flags_header_and_status(self):
        out = self.spawn("w", "hello there")
        m = self.header(out)
        self.assertEqual((m["name"], m["status"], m["turns"]), ("w", "ok", "1"))
        self.assertTrue(out.rstrip().endswith("done: hello there"), out)
        start = self.events("start")[0]
        argv = start["argv"]
        self.assertEqual(start["cwd"], str(self.repo))
        self.assertEqual(start["state_events"], "1")
        for a, b in (("--permission-mode", "auto"), ("--model", "opus"), ("--effort", "high"), ("--name", "w"),
                     ("--input-format", "stream-json"), ("--output-format", "stream-json"),
                     ("--disallowedTools", "Agent,Workflow")):
            self.assertEqual(self.flag(argv, a), b, argv)
        self.assertIn("-p", argv)
        self.assertIn("--exclude-dynamic-system-prompt-sections", argv)
        self.assertNotIn("--bare", argv)
        self.assertNotIn("--resume", argv)
        self.assertIn("Before your first tool call", self.flag(argv, "--append-system-prompt"))
        self.wait_exited("w")
        status = self.ok("status", "w")
        self.assertRegex(status, r"^w idle \d+s 1t opus/high sid=[0-9a-f-]{36} cwd=%s\n" % re.escape(str(self.repo)))
        self.assertIn("[brief] hello there", status)
        self.assertTrue(status.endswith("---\ndone: hello there\n"), status)
        self.assertRegex(self.ok("list"), r"^w idle \d+s 1t opus/high @repo ")

    def test_message_sources(self):
        self.assertIn("done: from args", self.ok("spawn", "a", "--cwd", self.repo, "from", "args"))
        (self.tmp / "brief.md").write_text("from file\n")
        self.assertIn("done: from file", self.ok("spawn", "b", "--cwd", self.repo, "--prompt-file", self.tmp / "brief.md"))
        self.assertIn("done: --dashed", self.ok("spawn", "c", "--cwd", self.repo, "--", "--dashed"))
        self.fails(2, "got both --prompt-file", "spawn", "d", "--cwd", self.repo, "--prompt-file", self.tmp / "brief.md", "x")

    def test_trace_strips_cd_and_folds_lookups(self):
        brief = ("run tests\n@say Running the suite.\n@tool Bash {\"command\": \"cd $CWD && npm test\"}\n"
                 "@tool Read {\"file_path\": \"src/a.txt\"}\n@tool Grep {\"pattern\": \"foo\"}\n"
                 "@tool Bash {\"command\": \"cd '$CWD'; make\"}\n")
        out = self.spawn("w", brief)
        self.assertIn("[note] Running the suite.\n", out)
        self.assertIn("[tool] Bash: npm test\n", out)
        self.assertIn("[tool] Read: src/a.txt (+1 similar)\n", out)
        self.assertIn("[tool] Bash: make\n", out)
        self.assertNotIn("cd ", out)
        self.assertIn("\n---\n", out)
        quiet = self.spawn("q", brief, "--trace", "0")
        self.assertNotIn("[tool]", quiet)

    def test_cold_follow_up_resumes(self):
        self.spawn("w", "first", "--idle-ttl", "0")
        self.wait_exited("w")
        self.assertRegex(self.ok("status", "w"), r"^w idle ")
        out = self.ok("send", "w", "second")
        self.assertEqual(self.header(out)["status"], "ok")
        self.assertIn("done: second", out)
        starts = self.events("start")
        self.assertEqual(len(starts), 2)
        self.assertEqual(self.flag(starts[1]["argv"], "--resume"), self.sid("w"))
        self.assertEqual(starts[1]["cwd"], str(self.repo))
        self.assertRegex(self.ok("status", "w"), r" 2t ")

    def test_warm_follow_up_reuses_process(self):
        self.spawn("w", "first", "--idle-ttl", "30")
        self.assertRegex(self.ok("status", "w"), r"^w warm \d+s left 1t ")
        self.assertIn("done: second", self.ok("send", "w", "second"))
        self.assertEqual(len(self.events("start")), 1)
        self.assertEqual(len({e["pid"] for e in self.events("user")}), 1)
        self.assertEqual(self.ok("stop", "w"), "[w] stopped\n")
        self.wait_exited("w")
        self.assertRegex(self.ok("status", "w"), r"^w stopped ")
        self.assertIn("done: third", self.ok("send", "w", "third"))  # stop leaves it resumable
        self.assertEqual(len(self.events("start")), 2)

    def test_new_flags_retire_a_warm_host(self):
        self.spawn("w", "first", "--idle-ttl", "30")
        self.assertIn("done: second", self.ok("send", "w", "--model", "sonnet", "second"))
        starts = self.events("start")
        self.assertEqual(len(starts), 2)
        self.assertEqual(self.flag(starts[1]["argv"], "--model"), "sonnet")
        self.assertIsNotNone(self.flag(starts[1]["argv"], "--resume"))

    def test_live_steer_joins_the_running_turn(self):
        p = self.start("spawn", "w", "--cwd", self.repo, input="slow work\n@sleep 3\n")
        self.wait_for_message("slow work")
        self.assertEqual(self.ok("send", "w", "focus on X"),
                         "[w] steered; the running task returns the result\n")
        self.assertIsNone(p.poll(), "send waited for the turn to end")
        code, out, err = self.finish(p)
        self.assertEqual(code, 0, err)
        self.assertIn("done: slow work | steer: focus on X", out)
        self.assertIn("steer: focus on X", self.ok("status", "w"))

    def test_interrupt_pivots(self):
        p = self.start("spawn", "w", "--cwd", self.repo, input="long job\n@sleep 30\n")
        self.wait_for_message("long job")
        self.assertEqual(self.ok("send", "w", "--interrupt", "pivot now"),
                         "[w] interrupted; the running task returns the result\n")
        code, out, err = self.finish(p, 15)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.header(out)["status"], "ok")
        self.assertTrue(out.rstrip().endswith("done: pivot now"), out)
        self.assertRegex(self.ok("log", "w"), r"friction \(1 log\): interrupts=1")

    def test_spawn_while_working(self):
        self.start("spawn", "w", "--cwd", self.repo, input="busy\n@sleep 30\n")
        self.wait_for_message("busy")
        self.fails(1, r"\[w\] already working; steer it with send", "spawn", "w", "--cwd", self.repo, "again")
        other = self.make_repo("other")
        self.fails(1, "'w' is a live worker in .*repo; use another name", "spawn", "w", "--cwd", other, "x")

    def test_timeout(self):
        self.fails(124, r"^\[w\] timeout ", "spawn", "w", "--cwd", self.repo, "--timeout", "1", input="hang\n@sleep 60\n")
        self.assertRegex(self.ok("status", "w"), r"^w timeout ")

    def test_crash_prints_stderr(self):
        r = self.fails(1, r"^\[w\] error 0t .*claude exited 3", "spawn", "w", "--cwd", self.repo,
                       input="die\n@stderr fatal: something broke\n@crash\n")
        self.assertIn("fatal: something broke", r.stdout)

    def test_api_error_hint(self):
        r = self.fails(1, r"^\[w\] error 1t .*api=429", "spawn", "w", "--cwd", self.repo, input="x\n@api-error 429\n")
        self.assertIn("hint: the session is fine; wait", r.stdout)

    def test_missing_session_hint(self):
        sid = "12345678-1234-1234-1234-123456789abc"
        r = self.fails(1, r"^\[w\] error", "spawn", "w", "--cwd", self.repo, "--resume", sid, "x")
        self.assertIn("hint: no such session for this --cwd", r.stdout)
        self.assertEqual(self.flag(self.argv(), "--resume"), sid)

    def test_long_reply_goes_to_a_file(self):
        out = self.spawn("w", "x\n@reply-bytes 6000\n")
        m = re.search(r"\n\.\.\.\[truncated; full reply: (\S+)\]\n$", out)
        self.assertIsNotNone(m, out[-300:])
        path = Path(m.group(1))
        self.assertEqual(path.parent, self.state / "r")
        self.assertEqual(len(path.read_text()), 6000)
        shown = out[out.index("\n") + 1:m.start()]  # no trace: the reply starts below the header
        self.assertLessEqual(len(shown), 3000)
        self.assertTrue(path.read_text().startswith(shown))
        short = self.spawn("s", "x\n@reply-bytes 4000\n")
        self.assertNotIn("truncated", short)

    def test_context_size_and_handoff_hint(self):
        out = self.spawn("w", "x\n@ctx 150000\n")
        self.assertRegex(out.splitlines()[0], r" ctx=150k$")
        self.assertNotIn("hint:", out)
        out = self.spawn("big", "x\n@ctx 250000\n")
        self.assertRegex(out.splitlines()[0], r" ctx=250k$")
        self.assertIn("hint: ctx>=200k; give the next phase to a fresh worker", out)

    def test_agents_ban_and_subagent_count(self):
        self.spawn("w", "x")
        self.assertEqual(self.flag(self.argv(), "--disallowedTools"), "Agent,Workflow")
        out = self.spawn("a", "x\n@sub 2\n", "--allow-agents")
        self.assertNotIn("--disallowedTools", self.argv())
        self.assertRegex(out.splitlines()[0], r" sub=2$")
        self.spawn("t", "x", "--tools", "Read,Bash")
        self.assertNotIn("--disallowedTools", self.argv())
        self.assertEqual(self.flag(self.argv(), "--tools"), "Read,Bash")

    def test_denials_and_log_friction(self):
        out = self.spawn("w", "x\n@deny\n@tool-error Bash {\"command\": \"false\"}\n@stderr warn: noisy\n")
        self.assertRegex(out.splitlines()[0], r" denied=Bash: rm -rf build$")
        self.assertIn("denied=Bash: rm -rf build", self.ok("status", "w"))
        log = self.ok("log", "w")
        self.assertRegex(log, r"^log=%s/l/w-\d+-\d+\.jsonl\n" % re.escape(str(self.state)))
        self.assertIn("friction (1 log): denials=1 tool_errors=1\n", log)
        self.assertIn("last tool_error: boom", log)
        self.assertIn("denied: Bash(rm -rf build) was blocked by auto mode", log)
        self.assertIn("--- stderr\nwarn: noisy", log)
        self.ok("send", "w", "again")
        self.assertIn("friction (2 logs): denials=1 tool_errors=1\n", self.ok("log", "w"))


class StopAndList(Case):
    def test_stop_returns_at_once_and_send_waits_for_the_old_host(self):
        p = self.start("spawn", "w", "--cwd", self.repo, input="long\n@sleep 30\n")
        self.wait_for_message("long")
        t = time.monotonic()
        self.assertEqual(self.ok("stop", "w"), "[w] stopped\n")
        self.assertLess(time.monotonic() - t, 3)  # not after the 30 s turn
        out = self.ok("send", "w", "next")
        self.assertIn("done: next", out)
        code, first, _ = self.finish(p)
        self.assertEqual(code, 0)
        self.assertRegex(first, r"^\[w\] stopped ")
        self.assertEqual(len(self.events("start")), 2)
        self.assertEqual(self.ok("stop", "w"), "[w] not running\n")

    def test_stop_all_and_list_scoped_by_cwd(self):
        other = self.make_repo("other")
        (self.repo / "sub").mkdir()
        for name, cwd in (("a1", self.repo), ("a2", self.repo / "sub"), ("b1", other)):
            self.spawn(name, "x", "--idle-ttl", "60", cwd=cwd)
        listed = self.ok("list", "--cwd", self.repo)
        self.assertEqual(sorted(l.split()[0] for l in listed.splitlines()), ["a1", "a2"])
        self.assertEqual(self.ok("list", "--cwd", self.repo / "sub").split()[0], "a2")
        self.assertEqual(len(self.ok("list").splitlines()), 3)
        self.assertEqual(self.ok("list", "--limit", "1").count("\n"), 1)
        self.assertEqual(sorted(self.ok("stop", "--all", "--cwd", self.repo).splitlines()),
                         ["[a1] stopped", "[a2] stopped"])
        self.wait_exited("a1")
        self.wait_exited("a2")
        self.assertRegex(self.ok("status", "b1"), r"^b1 warm ")
        self.assertEqual(self.ok("stop", "--all", "--cwd", self.repo), "(no running workers in %s)\n" % self.repo)
        self.assertEqual(self.ok("stop", "--all"), "[b1] stopped\n")
        self.assertEqual(self.ok("list", "--cwd", self.tmp / "state"), "(no workers in %s)\n" % (self.tmp / "state"))


class Tail(Case):
    def test_tail_prints_live_events_then_the_result(self):
        p = self.start("spawn", "w", "--cwd", self.repo,
                       input="steps\n@say step one\n@sleep 0.6\n@tool Bash {\"command\": \"make\"}\n@sleep 0.6\n")
        self.wait_for_message("steps")
        r = self.run_cc("tail", "w", timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        for line in ("[brief] steps", "[note] step one", "[tool] Bash: make"):
            self.assertRegex(r.stdout, r"\d\d:\d\d:\d\d " + re.escape(line))
        self.assertRegex(r.stdout, r"\n---\nw idle \d+s 1t opus/high\n")
        self.assertTrue(r.stdout.endswith("done: steps\n"), r.stdout)
        self.assertEqual(self.finish(p)[0], 0)

    def test_tail_of_an_idle_worker_returns_at_once(self):
        self.spawn("w", "done already")
        self.wait_exited("w")
        out = self.ok("tail", "w", "--events", "1", timeout=5)
        self.assertRegex(out, r"^\d\d:\d\d:\d\d \[brief\] done already\n---\nw idle ")

    def test_tail_follow_waits_for_the_next_turn(self):
        self.spawn("w", "first")
        self.wait_exited("w")
        p = self.start("tail", "w", "-f")
        time.sleep(0.5)
        self.assertIsNone(p.poll(), "tail -f returned before the next turn")
        self.ok("send", "w", "second")
        code, out, _ = self.finish(p, 10)
        self.assertEqual(code, 0)
        self.assertIn("[brief] second", out)
        self.assertTrue(out.endswith("done: second\n"), out)

    def test_tail_notices_a_crashed_host(self):
        p = self.start("spawn", "w", "--cwd", self.repo, input="long\n@sleep 30\n")
        self.wait_for_message("long")
        t = self.start("tail", "w")
        time.sleep(0.3)
        self.assertIsNone(t.poll())
        os.kill(self.events("start")[0]["ppid"], signal.SIGKILL)  # the host
        code, out, _ = self.finish(t, 5)
        self.assertEqual(code, 0)
        self.assertRegex(out, r"\n---\nw crashed \d+s")
        code, _, err = self.finish(p)
        self.assertEqual(code, 1)
        self.assertIn("host for 'w' died mid-turn", err)


class Attach(Case):
    def attach(self, name, release):
        master, slave = pty.openpty()
        env = dict(self.env, FAKE_CLAUDE_ATTACH_WAIT=str(release))
        p = subprocess.Popen([BIN, "attach", name], stdin=slave, stdout=slave, stderr=slave, env=env,
                             start_new_session=True)
        os.close(slave)
        out = []

        def drain():
            while True:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out.append(chunk)

        threading.Thread(target=drain, daemon=True).start()
        self.procs.append(p)
        return p, out, master

    def test_attach_needs_a_terminal(self):
        self.spawn("w", "x")
        self.fails(2, "attach needs an interactive terminal; run this in one: cc-orch attach w --state-dir",
                   "attach", "w")

    def test_attach_execs_claude_and_locks_out_hosts(self):
        self.spawn("w", "x", "--ro")
        self.wait_exited("w")
        sid = self.sid("w")
        release = self.tmp / "release"
        p, _, master = self.attach("w", release)
        ev = wait_until(lambda: self.events("attach"), 10, "attach")[0]
        argv = ev["argv"]
        self.assertEqual(argv[:6], ["--resume", sid, "--permission-mode", "auto",
                                    "--exclude-dynamic-system-prompt-sections", "--model"])
        self.assertNotIn("-p", argv)
        self.assertEqual(self.flag(argv, "--tools"), "Read,Grep,Glob")
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("read-only", self.flag(argv, "--append-system-prompt"))
        self.assertEqual(ev["cwd"], str(self.repo))
        self.assertRegex(self.ok("status", "w"), r"^w attached ")
        self.fails(1, "'w' is attached in a terminal; exit it there", "send", "w", "hi")
        self.fails(1, "'w' is attached in a terminal", "spawn", "w", "--cwd", self.repo, "hi")
        r = self.fails(1, "attached", "stop", "w")
        self.assertEqual(r.stdout, "[w] attached in a terminal, so left running; exit it there\n")
        release.touch()
        self.assertEqual(p.wait(10), 0)
        os.close(master)
        self.assertIn("done: after", self.ok("send", "w", "after"))

    def test_attach_stops_a_running_turn(self):
        spawn = self.start("spawn", "w", "--cwd", self.repo, input="long\n@sleep 30\n")
        self.wait_for_message("long")
        release = self.tmp / "release"
        release.touch()
        p, _, master = self.attach("w", release)
        self.assertEqual(p.wait(15), 0)
        os.close(master)
        self.assertEqual(len(self.events("attach")), 1)
        code, out, _ = self.finish(spawn)
        self.assertEqual(code, 0)
        self.assertRegex(out, r"^\[w\] stopped ")


class ReadOnlyAndDiff(Case):
    def test_ro_tools_and_lift(self):
        self.spawn("w", "x", "--ro")
        argv = self.argv()
        self.assertEqual(self.flag(argv, "--tools"), "Read,Grep,Glob")
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn("--disallowedTools", argv)
        self.assertIn("This task is read-only", self.flag(argv, "--append-system-prompt"))
        self.assertRegex(self.ok("status", "w"), r"^w idle \d+s 1t opus/high ro ")
        self.wait_exited("w")
        self.ok("send", "w", "still ro")
        self.assertEqual(self.flag(self.argv(), "--tools"), "Read,Grep,Glob")
        self.wait_exited("w")
        self.ok("send", "w", "--tools", "default", "now write")
        argv = self.argv()
        self.assertEqual(self.flag(argv, "--tools"), "default")
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertNotIn("read-only", self.flag(argv, "--append-system-prompt"))

    def test_diff_attaches_status_and_diff(self):
        self.commit(self.repo)
        (self.repo / "a.txt").write_text("one\nchanged\n")
        (self.repo / "new.txt").write_text("untracked\n")
        self.spawn("w", "review this", "--ro", "--diff")
        text = self.events("user")[0]["text"]
        self.assertTrue(text.startswith("review this\n\n<git_context cwd=\"%s\">" % self.repo), text[:200])
        self.assertIn("$ git status --short\n M a.txt\n?? new.txt\n$ git diff HEAD\n", text)
        self.assertIn("+changed", text)
        self.assertTrue(text.endswith("</git_context>"))

    def test_diff_range_and_paths(self):
        self.commit(self.repo, "first")
        (self.repo / "a.txt").write_text("two\n")
        (self.repo / "b.txt").write_text("bee\n")
        self.commit(self.repo, "second")
        self.spawn("w", "x", "--diff=HEAD~1...HEAD -- b.txt")
        text = self.events("user")[0]["text"]
        self.assertIn("$ git diff HEAD~1...HEAD -- b.txt\n", text)
        self.assertIn("+bee", text)
        self.assertNotIn("+two", text)
        self.spawn("v", "y", "--diff", "HEAD~1...HEAD")
        self.assertIn("+two", self.events("user")[1]["text"])

    def test_diff_rejects_options_empty_and_oversize(self):
        self.commit(self.repo)
        r = self.repo
        self.fails(2, "--diff takes revisions, then `--` and paths; drop the option '--output=x'",
                   "spawn", "w", "--cwd", r, "--diff=HEAD --output=x", "x")
        self.fails(2, r"--diff: `git diff HEAD` is empty in .*; name a range", "spawn", "w", "--cwd", r, "--diff", input="x")
        self.fails(2, "--diff took 'review' as its range", "spawn", "w", "--cwd", r, "--diff", "review")
        (r / "a.txt").write_text("y" * 300_000 + "\n")
        self.fails(2, r"--diff: \d+ KB is over the 256 KB limit", "spawn", "w", "--cwd", r, "--diff", input="x")
        self.assertEqual(self.events("start"), [])


class Worktrees(Case):
    def test_worktree_is_captured_and_resumed(self):
        self.commit(self.repo)
        out = self.spawn("w", "make change", "--worktree", "feat")
        tree = self.repo / ".claude" / "worktrees" / "feat"
        self.assertRegex(out.splitlines()[0], r" wt=%s \(worktree-feat\)$" % re.escape(str(tree)))
        self.assertEqual(self.flag(self.argv(), "--worktree"), None)
        self.assertIn("--worktree=feat", self.argv())
        self.assertIn("wt=%s (worktree-feat)" % tree, self.ok("status", "w"))
        self.assertRegex(self.ok("list"), r"@repo wt=feat ")
        self.wait_exited("w")
        out = self.ok("send", "w", "more")
        self.assertIn("done: more", out)
        start = self.events("start")[1]
        self.assertEqual(start["cwd"], str(tree))
        self.assertIsNotNone(self.flag(start["argv"], "--resume"))
        self.assertFalse([a for a in start["argv"] if a.startswith("--worktree")])
        self.fails(2, "'w' works in its worktree", "send", "w", "--cwd", self.make_repo("other"), "x")
        self.assertIn("--worktree only works with spawn", self.run_cc("send", "w", "--worktree", "x", "y").stderr)
        self.assertEqual([l.split()[0] for l in self.ok("list", "--cwd", tree).splitlines()], ["w"])


class ContextGuard(Case):
    def user_texts(self):
        return [e["text"] for e in self.events("user")]

    def test_off_by_default(self):
        out = self.spawn("w", script("x", req("m1", 130000), "@sleep 0.5"))
        self.assertRegex(out.splitlines()[0], r" ctx=130k$")
        self.assertEqual(len(self.user_texts()), 1)

    def test_advises_once_then_checkpoints_and_survives_resume(self):
        out = self.spawn("w", script("go", req("m1", 125000), req("m1", 125000), "@sleep 1", req("m2", 126000),
                                     "@sleep 0.5", req("m3", 151000), "@sleep 1"), "--ctx-guard", "on")
        texts = self.user_texts()
        self.assertEqual(len(texts), 3, texts)
        self.assertIn("about 125k tokens", texts[1])
        self.assertIn("No reply needed", texts[1])
        self.assertIn("about 151k tokens", texts[2])
        self.assertIn("handoff", texts[2])
        self.assertEqual(self.events("interrupt"), [])
        self.assertEqual(self.header(out)["status"], "ok")
        self.assertRegex(out.splitlines()[0], r" ctx=151k$")
        self.assertEqual(out.count("steer: [cc-orch]"), 2, out)
        status = self.ok("status", "w")
        self.assertIn("[ctx] advice at 125k", status)
        self.assertIn("[ctx] checkpoint at 151k", status)
        self.wait_exited("w")
        out = self.ok("send", "w", input=script("more", req("m4", 160000), "@sleep 0.5"))
        self.assertEqual(len(self.events("start")), 2)
        self.assertIsNotNone(self.flag(self.argv(), "--resume"))
        self.assertEqual(len(self.user_texts()), 4, self.user_texts())
        self.assertNotIn("[cc-orch]", out)

    def test_a_jump_past_both_sends_only_the_checkpoint(self):
        self.spawn("w", script("go", req("m1", 170000), "@sleep 1"), "--ctx-guard", "100,140")
        texts = self.user_texts()
        self.assertEqual(len(texts), 2, texts)
        self.assertIn("handoff", texts[1])

    def test_ignores_nested_missing_counters_and_a_final_answer(self):
        out = self.spawn("w", script("go", req("n1", 190000, nested=True), req("m0", 0, usage=False), "@sleep 0.5",
                                     req("m1", 130000, tool=False, text="all done")),
                         "--ctx-guard", "on", "--idle-ttl", "5")
        self.assertRegex(out.splitlines()[0], r" ctx=130k($| )")
        self.assertNotIn("peak=", out.splitlines()[0])
        time.sleep(1)  # warm and idle: nothing may start a turn of its own
        self.assertEqual(len(self.user_texts()), 1, self.user_texts())
        self.assertEqual(len(self.events("start")), 1)
        self.assertNotIn("[ctx]", self.ok("status", "w"))

    def test_keeps_human_steers(self):
        p = self.start("spawn", "w", "--cwd", self.repo, "--ctx-guard", "on",
                       input=script("go", req("m1", 125000), "@sleep 2"))
        self.wait_for_message("about 125k")
        self.ok("send", "w", "human note")
        code, out, err = self.finish(p)
        self.assertEqual(code, 0, err)
        self.assertIn("steer: human note", out)
        self.assertIn("steer: [cc-orch] Your context", out)
        self.assertEqual(self.events("interrupt"), [])

    def test_flag_env_and_validation(self):
        for bad in ("150,120", "abc", "0", "120,"):
            self.fails(2, "--ctx-guard takes on, off", "spawn", "w", "--cwd", self.repo, "--ctx-guard", bad, "x")
        self.fails(2, "--ctx-guard only works with spawn and send", "status", "w", "--ctx-guard", "on")
        env = dict(self.env, CLAUDE_ORCHESTRATOR_CTX_GUARD="100")
        self.ok("spawn", "w", "--cwd", self.repo, input=script("go", req("m1", 170000), "@sleep 1"), env=env)
        texts = self.user_texts()
        self.assertEqual(len(texts), 2, texts)
        self.assertIn("No reply needed", texts[1])
        self.ok("send", "w", "--ctx-guard", "off", input=script("again", req("m2", 300000), "@sleep 0.5"))
        self.assertEqual(len(self.user_texts()), 3)


class UsageReport(Case):
    def usage(self, *args):
        return json.loads(self.ok("usage", "--json", *args))

    def test_results_carry_the_tokens(self):
        # Real logs: assistant counters summed to 280 output tokens where the result said 16,960.
        lines = ["work"]
        for i in range(33):
            lines += [req("m%02d" % i, 20000 + i * 1000, out=3), req("m%02d" % i, 20000 + i * 1000, out=8)]
        lines += ["@usage 100 2000 300000 16960", "@zero-turn"]
        out = self.spawn("a", script(*lines))
        self.assertRegex(out.splitlines()[0], r" ctx=52k in=2k read=300k out=16k$")
        u = self.usage()
        self.assertEqual(len(u["rows"]), 1)
        self.assertEqual(u["total"], {"partial_turns": 0, "calls": 33, "fresh_input": 2100, "input": 100,
                                      "cache_creation": 2000, "cache_read": 300000, "output": 16960, "peak": 52000})
        self.assertEqual((u["rows"][0]["name"], u["rows"][0]["model"], u["rows"][0]["repo"]), ("a", "opus-x", "repo"))
        self.assertRegex(self.ok("status", "a"), r"usage: ctx=52k peak=52k calls=33 in=2k \(writes 2k\) read=300k out=16k")

    def test_replays_resumes_interrupts_and_partial_turns(self):
        self.spawn("a", script("one", req("m1", 50000), "@result-uuid R1", "@usage 10 0 40000 70"))
        self.wait_exited("a")
        # A resumed session replays the earlier request and result: neither counts again.
        self.ok("send", "a", input=script("two", req("m1", 50000), "@result-uuid R1", "@usage 10 0 40000 70"))
        self.ok("send", "a", input=script("three", req("m2", 60000), req("s1", 90000, nested=True, model="haiku-x"),
                                          "@usage 5 100 55000 30"))
        p = self.start("spawn", "b", "--cwd", self.repo, input=script("long", req("b1", 30000), "@usage 7 0 1000 9",
                                                                       "@sleep 30"))
        self.wait_for_message("long")
        self.ok("send", "b", "--interrupt", "pivot")
        self.assertEqual(self.finish(p)[0], 0)
        (self.state / "l" / "c-100-1.jsonl").write_text(
            json.dumps({"type": "system", "subtype": "init", "cwd": str(self.repo), "model": "opus-x"}) + "\n" +
            req("c1", 80000)[6:] + "\n" + '{"type":"assistant","message":{"id":"c2","usage":{"input_tok')
        u = self.usage()
        rows = {r["name"]: r for r in u["rows"]}
        self.assertEqual((rows["a"]["calls"], rows["a"]["output"], rows["a"]["fresh_input"], rows["a"]["peak"]),
                         (3, 100, 115, 60000))
        self.assertEqual((rows["b"]["output"], rows["b"]["partial_turns"]), (9, 0))
        self.assertEqual((rows["c"]["calls"], rows["c"]["output"], rows["c"]["partial_turns"]), (1, 0, 1))
        self.assertEqual(u["total"]["partial_turns"], 1)
        self.assertIn("partial: 1 turn without a result", self.ok("usage"))

    def test_filters_and_misuse(self):
        self.assertEqual(self.ok("usage"), "(no usage found)\n")
        other = self.make_repo("other")
        self.spawn("alpha-1", script("x", req("a1", 10000), "@usage 1 0 0 1"))
        self.spawn("alpha-2", script("x", req("a2", 10000), "@usage 1 0 0 2"), cwd=other)
        self.spawn("beta", script("x", req("b1", 10000), "@usage 1 0 0 300"))
        names = lambda u: sorted(r["name"] for r in u["rows"])
        self.assertEqual(names(self.usage("--task", "alpha")), ["alpha-1", "alpha-2"])
        self.assertEqual(names(self.usage("beta")), ["beta"])
        self.assertEqual(names(self.usage("--repo", other)), ["alpha-2"])
        top = self.usage("--top", "1")
        self.assertEqual((names(top), top["more"], top["total"]["output"]), (["beta"], 2, 303))
        old = time.time() - 2 * 86400
        for f in (self.state / "l").glob("alpha-1-*.jsonl"):
            os.utime(f, (old, old))
        self.assertEqual(names(self.usage("--today")), ["alpha-2", "beta"])
        self.assertEqual(len(self.usage("--week")["rows"]), 3)
        text = self.ok("usage", "--top", "2")
        self.assertRegex(text, r"(?m)^NAME +MODEL +REPO +CALLS")
        self.assertRegex(text, r"(?m)^\(\+1 more rows")
        self.assertRegex(text, r"(?m)^total ")
        self.fails(2, "only work with usage", "status", "beta", "--json")
        self.fails(2, "--today or --week", "usage", "--today", "--week")

    def test_repo_filters_after_worktrees_are_deleted(self):
        self.spawn("wt", script("x", req("w1", 10000), "@usage 1 0 0 5"), "--worktree", "tmp")
        self.git(self.repo, "worktree", "remove", "--force", str(self.repo / ".claude" / "worktrees" / "tmp"))
        gone = self.tmp / "elsewhere" / "wasm-client"  # a worktree outside its repo, since deleted
        (self.state / "l" / "old-100-1.jsonl").write_text(
            json.dumps({"type": "system", "subtype": "init", "cwd": str(gone)}) + "\n" + req("o1", 10000)[6:] + "\n" +
            json.dumps({"type": "result", "num_turns": 1, "uuid": "R-old", "usage": {"input_tokens": 1,
                        "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 7}}) + "\n")
        names = lambda u: sorted((r["name"], r["repo"]) for r in u["rows"])
        self.assertEqual(names(self.usage("--repo", self.repo)), [("wt", "repo")])
        self.assertEqual(names(self.usage("--repo-name", "repo")), [("wt", "repo")])
        self.assertEqual(names(self.usage("--repo-name", "wasm-client")), [("old", "wasm-client")])
        self.assertEqual(names(self.usage("--repo", self.tmp / "elsewhere")), [("old", "wasm-client")])
        self.fails(2, "not both", "usage", "--repo", self.repo, "--repo-name", "repo")
        self.fails(2, "only work with usage", "status", "wt", "--repo-name", "repo")


class Upgrade(Case):
    def test_a_0_1_0_worker_file_still_loads_and_resumes(self):
        self.spawn("w", script("x", req("m1", 40000), "@usage 1 0 0 1"))
        self.wait_exited("w")
        sid = self.sid("w")
        f = self.state / "w" / "w"
        data = f.read_bytes()
        f.write_bytes(b"ccorch1\0" + data[8:5592] + data[5656:])  # the 0.1.0 layout: no usage fields
        status = self.ok("status", "w")
        self.assertIn("sid=" + sid, status)
        self.assertNotIn("usage:", status)
        self.assertIn("done: again", self.ok("send", "w", "again"))
        self.assertEqual(self.flag(self.argv(), "--resume"), sid)
        self.wait_exited("w")
        self.assertEqual(f.read_bytes()[:8], b"ccorch2\0")
        self.assertIn("--model", self.ok("status", "w") + str(self.argv()))


class Retention(Case):
    def test_spawn_sweeps_old_logs_except_live_workers(self):
        self.spawn("live", "x", "--idle-ttl", "60")
        old = time.time() - 8 * 86400
        files = {
            "l/gone-100-1.jsonl": old, "l/gone-100-1.jsonl.err": old, "r/gone-100-0.txt": old,
            "l/live-100-1.jsonl": old, "r/live-100-0.txt": old,
            "l/recent-100-1.jsonl": time.time() - 6 * 86400,
        }
        for rel, mtime in files.items():
            path = self.state / rel
            path.write_text("{}\n")
            os.utime(path, (mtime, mtime))
        self.spawn("other", "x")
        left = {rel for rel in files if (self.state / rel).exists()}
        self.assertEqual(left, {"l/live-100-1.jsonl", "r/live-100-0.txt", "l/recent-100-1.jsonl"})


if __name__ == "__main__":
    if not os.access(BIN, os.X_OK):
        sys.exit("no cc-orch binary at %s; run `make` first, or set CC_ORCH" % BIN)
    unittest.main(verbosity=2)
