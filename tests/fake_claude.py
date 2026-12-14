#!/usr/bin/env python3
"""A stand-in for `claude` that speaks just enough stream-json for cc-orch's tests. Stdlib only.

Headless (`-p`): reads stream-json user messages and control requests on stdin and answers each turn with init,
session state, command lifecycle, assistant, and result events. Lines of a message that start with `@` script the
turn:

  @sleep SECS              wait, while still reading stdin (steers, interrupts, EOF)
  @say TEXT                visible assistant text
  @tool NAME JSON          a tool call and its result ($CWD in JSON becomes the session directory)
  @tool-error NAME JSON    a tool call whose result is an error
  @deny                    an auto-mode denial of `Bash: rm -rf build`
  @reply TEXT              the final reply (default: "done: FIRST LINE", plus " | steer: TEXT" per steer)
  @reply-bytes N           a final reply of N bytes over many lines
  @ctx N                   context size in tokens
  @emit JSON               write JSON to stdout as is (raw assistant usage events, streamed or nested blocks)
  @usage IN MADE READ OUT  the result's usage totals: input, cache writes, cache reads, output
  @result-uuid UUID        the result's uuid (default: random)
  @zero-turn               after the result, repeat it as a result that ran no turns, as after a background subagent
  @sub N                   subagents spawned by this process so far
  @api-error STATUS        fail the turn with this API status
  @stderr TEXT             write TEXT to stderr
  @crash                   exit 3 at once, without a result

Interactive (no `-p`, as `cc-orch attach` runs it): records its arguments, then waits for the file named by
$FAKE_CLAUDE_ATTACH_WAIT, if set, to exist.

Every start, message, and attach is appended as JSON to $FAKE_CLAUDE_LOG. Sessions live in $FAKE_CLAUDE_HOME, keyed by
session id and tied to the directory they ran in, like Claude Code's own.
"""

import json
import os
import select
import subprocess
import sys
import time
import uuid

LOG = os.environ.get("FAKE_CLAUDE_LOG")
HOME = os.environ.get("FAKE_CLAUDE_HOME", "/nonexistent")


def record(**event):
    if not LOG:
        return
    event.setdefault("pid", os.getpid())
    with open(LOG, "a") as f:
        f.write(json.dumps(event) + "\n")


def emit(obj):
    try:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        os._exit(0)


def flag(argv, name):
    """The value of `--name VALUE` or `--name=VALUE`, "" for a bare `--name`, or None."""
    for i, a in enumerate(argv):
        if a == name:
            nxt = argv[i + 1] if i + 1 < len(argv) else ""
            return "" if nxt.startswith("-") else nxt
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def interactive(argv):
    record(ev="attach", argv=argv, cwd=os.getcwd(), ppid=os.getppid())
    release = os.environ.get("FAKE_CLAUDE_ATTACH_WAIT")
    deadline = time.time() + 60
    while release and not os.path.exists(release) and time.time() < deadline:
        time.sleep(0.02)
    return 0


class Stdin:
    """Line reader over fd 0 that can wait with a timeout."""

    def __init__(self):
        self.buf = b""
        self.eof = False

    def line(self, timeout):
        deadline = None if timeout is None else time.monotonic() + timeout
        while b"\n" not in self.buf and not self.eof:
            left = None if deadline is None else max(0.0, deadline - time.monotonic())
            ready, _, _ = select.select([0], [], [], left)
            if not ready:
                return None
            chunk = os.read(0, 65536)
            if chunk:
                self.buf += chunk
            else:
                self.eof = True
        if b"\n" in self.buf:
            raw, self.buf = self.buf.split(b"\n", 1)
            return json.loads(raw)
        return None


class Session:
    def __init__(self, argv):
        self.argv = argv
        self.stdin = Stdin()
        self.queue = []  # user messages waiting for a turn
        self.spawned = 0
        resume = flag(argv, "--resume")
        self.sid = resume if resume and "--fork-session" not in argv else str(uuid.uuid4())
        self.resume_error = None
        if resume:
            try:
                with open(os.path.join(HOME, resume + ".json")) as f:
                    saved = json.load(f)
            except OSError:
                saved = None
            if not saved or saved["cwd"] != os.getcwd():
                self.resume_error = "No conversation found with session ID: " + resume
        tree = flag(argv, "--worktree")
        if tree is not None and not self.resume_error:
            tree = tree or "wt-" + self.sid[:8]
            path = os.path.join(os.getcwd(), ".claude", "worktrees", tree)
            if not os.path.isdir(path):
                subprocess.run(["git", "worktree", "add", "-q", "-b", "worktree-" + tree, path], check=True,
                               stdout=subprocess.DEVNULL)
            os.chdir(path)
        self.cwd = os.getcwd()
        if not self.resume_error:
            os.makedirs(HOME, exist_ok=True)
            with open(os.path.join(HOME, self.sid + ".json"), "w") as f:
                json.dump({"cwd": self.cwd}, f)

    def read(self, timeout):
        """Take one stdin line. Returns 'eof', 'interrupt', 'user', or None on timeout."""
        msg = self.stdin.line(timeout)
        if msg is None:
            return "eof" if self.stdin.eof else None
        if msg.get("type") == "control_request":
            record(ev="interrupt")
            emit({"type": "control_response", "response": {"subtype": "success", "request_id": msg["request_id"]}})
            return "interrupt"
        self.queue.append(msg)
        record(ev="user", text=msg["message"]["content"], uuid=msg.get("uuid"))
        return "user"

    def run(self):
        record(ev="start", argv=self.argv, cwd=os.getcwd(), ppid=os.getppid(),
               state_events=os.environ.get("CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"))
        while True:
            while not self.queue:
                if self.read(None) == "eof":
                    return 0
            msg = self.queue.pop(0)
            if self.resume_error:
                emit({"type": "result", "subtype": "error_during_execution", "is_error": True, "num_turns": 0,
                      "result": self.resume_error, "session_id": self.sid})
                return 1
            if self.turn(msg) == "eof":
                return 0

    def wait(self, secs, turn):
        """Sleep, but take steers, interrupts, and EOF as they come. Returns 'interrupt', 'eof', or None."""
        deadline = time.monotonic() + secs
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            got = self.read(left)
            if got in ("interrupt", "eof"):
                return got
            if got == "user":  # a steer joins the running turn
                steer = self.queue.pop()
                turn["consumed"].append(steer.get("uuid"))
                turn["steers"].append(steer["message"]["content"])

    def turn(self, msg):
        text = msg["message"]["content"]
        turn = {"consumed": [msg.get("uuid")], "steers": []}
        emit({"type": "system", "subtype": "init", "session_id": self.sid, "cwd": self.cwd, "tools": [],
              "model": flag(self.argv, "--model") or "fake"})
        emit({"type": "system", "subtype": "session_state_changed", "state": "running"})
        emit({"type": "command_lifecycle", "command_uuid": msg.get("uuid"), "state": "started"})
        prose = [l for l in text.splitlines() if l.strip() and not l.startswith("@")]
        reply, ctx, error, denials, ended = None, 0, None, [], None
        totals, result_uuid, zero_turn = None, str(uuid.uuid4()), False
        for n, line in enumerate(l for l in text.splitlines() if l.startswith("@")):
            word, _, arg = line.partition(" ")
            tid = "toolu_%02d" % n
            if word == "@sleep":
                ended = self.wait(float(arg), turn)
                if ended:
                    break
            elif word == "@say":
                emit({"type": "assistant", "message": {"content": [{"type": "text", "text": arg}]}})
            elif word in ("@tool", "@tool-error"):
                name, _, raw = arg.partition(" ")
                tool_input = json.loads(raw.replace("$CWD", self.cwd) or "{}")
                emit({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": tid, "name": name, "input": tool_input}]}})
                emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                      "is_error": word == "@tool-error", "content": "boom" if word == "@tool-error" else "ok"}]}})
            elif word == "@deny":
                emit({"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "rm -rf build"}}]}})
                emit({"type": "system", "subtype": "permission_denied", "tool_use_id": tid,
                      "message": "Bash(rm -rf build) was blocked by auto mode"})
                emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                      "is_error": True, "content": "Permission denied"}]}})
                denials.append({"tool_name": "Bash", "tool_use_id": tid, "tool_input": {"command": "rm -rf build"}})
            elif word == "@reply":
                reply = arg
            elif word == "@reply-bytes":
                size = int(arg)
                body = "".join("line %05d %s\n" % (i, "x" * 60) for i in range(size // 71 + 1))
                reply = body[:size]
            elif word == "@ctx":
                ctx = int(arg)
                emit({"type": "assistant", "message": {"id": "msg_" + uuid.uuid4().hex, "content": [], "usage": {
                    "input_tokens": 3, "cache_creation_input_tokens": 0, "cache_read_input_tokens": ctx - 3}}})
            elif word == "@emit":
                emit(json.loads(arg))
            elif word == "@usage":
                totals = dict(zip(("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                                   "output_tokens"), map(int, arg.split())))
            elif word == "@result-uuid":
                result_uuid = arg
            elif word == "@zero-turn":
                zero_turn = True
            elif word == "@sub":
                self.spawned = int(arg)
            elif word == "@api-error":
                error = int(arg)
            elif word == "@stderr":
                sys.stderr.write(arg + "\n")
                sys.stderr.flush()
            elif word == "@crash":
                os._exit(3)
        if reply is None:
            reply = "done: " + (prose[0] if prose else "(empty)") + "".join(" | steer: " + s for s in turn["steers"])
        result = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": reply,
                  "session_id": self.sid, "uuid": result_uuid, "stop_reason": "end_turn", "terminal_reason": "completed",
                  "permission_denials": denials, "subagent_stats": {"spawned": self.spawned},
                  "usage": {"iterations": [{"input_tokens": 3, "cache_creation_input_tokens": 0,
                                            "cache_read_input_tokens": max(ctx - 3, 0)}] if ctx else []}}
        if ended:
            result.update(subtype="error_during_execution", is_error=True, terminal_reason="aborted_tools",
                          result="[Request interrupted by user]")
        elif error:
            result.update(is_error=True, api_error_status=error, result="API Error: %d" % error)
        if totals:
            result["usage"].update(totals)
        emit(result)
        if zero_turn:
            emit(dict(result, num_turns=0, result="", uuid=str(uuid.uuid4())))
        for done in turn["consumed"]:
            emit({"type": "command_lifecycle", "command_uuid": done, "state": "completed"})
        emit({"type": "system", "subtype": "session_state_changed", "state": "idle"})
        return ended


def main():
    argv = sys.argv[1:]
    if "-p" not in argv:
        return interactive(argv)
    return Session(argv).run()


if __name__ == "__main__":
    sys.exit(main())
