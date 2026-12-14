#!/usr/bin/env python3
"""cc-task: task notes, durable jobs, and an opt-in routed task runner for the claude-orchestrator skill.

Optional companion to cc-orch: Python 3 stdlib only, no daemon, nothing installed. State lives in one private
directory: --dir, else $CC_TASK_DIR, else ${XDG_STATE_HOME:-~/.local/state}/cc-task.

  note save NAME [--repo DIR]... [--base REF] [--path P]... [--dep P]... [--caller X]...
      Pin exact revisions, content digests of the relevant paths (dirty and untracked content included) and short
      factual pointers. Navigation only: a note is never a gate receipt.
  note check NAME
      Print the note and whether it is still fresh. Exit 0 fresh, 1 stale, 3 missing.
  job start ID [--cwd DIR] -- ARGV...
      Run ARGV (no shell) once for ID, detached. ID is the job's identity: name the command and what it checks.
      Reusing an ID never launches again. It is refused (exit 2) for a different ARGV or --cwd, and for a
      finished job once its checkout has changed.
  job wait ID [--timeout S]   /   job status ID
      State, the command's exit status, log path, and a short log excerpt on failure. Exit 0 succeeded, 1 failed
      (any nonzero command exit), 3 missing, 4 interrupted, 5 pending or running (status), 124 wait timed out
      while the command still runs. A job's exit status is the runner's report, not a gate verdict.
  route SHAPE [--role R] [--model M] [--effort E] [--script]
      Print the worker the routing table picks: opus/high by default, sonnet/medium for mechanical work, a script
      first when a mechanical task has one. Explicit options win.
  run TASK --shape SHAPE --repo DIR [--role R] [--model M] [--effort E] [--note N] [--base REF] <BRIEF
      Spawn the routed worker through cc-orch as TASK.<r|w|v><n>, with --ctx-guard. When a writer ends its reply
      with the continuation line and a bounded handoff file, hand off to a fresh successor only if it exited ok, no
      worker, job or other writer is live in the checkout, and the branch, base and note inputs are unchanged.
      Otherwise save a ready brief and print the resume command. Never stops a worker or job.
      `run TASK --shape mechanical --repo DIR -- ARGV` runs the command as a job instead of a worker.
      Exit 0 completed, 1 failed (cc-orch's own nonzero exit is passed on), 2 refused, 6 stopped at a handoff,
      128+N interrupted by signal N. Every end saves fixes/TASK.json from `cc-orch usage --task TASK. --json`.
  run TASK --resume
      Continue a stopped handoff from its ready brief, after the same live-writer checks.
  fix record TASK [--repo DIR --group baseline|pilot] [--accepted yes|no] [--gates-first-run pass|fail] ...
      Record a fix's quality, or a baseline fix (with --usage-prefix for its cc-orch worker names).
  fix report --repo DIR [--shape SHAPE] [--json]
      Compare baseline and pilot: accepted fixes with complete usage only, medians and ranges, unknowns counted.
"""

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import statistics
import subprocess
import sys
import tempfile
import time

SCHEMA = 1
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
POINTERS = ("caller", "owner", "repro", "oracle", "test", "log", "unknown")
MAX_POINTER = 300
MAX_DIR_FILES = 20000
SECRET_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY|\b(?:sk|rk)-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]+|(?i:\b(?:password|passwd|secret|token|api[_-]?key)\s*[=:]\s*\S+)"
)
LAUNCH_GRACE = 15.0  # seconds a claimed job may wait for its supervisor before it counts as interrupted
EXCERPT_LINES, EXCERPT_CHARS = 15, 2000
EXIT_CODES = {"succeeded": 0, "failed": 1, "missing": 3, "interrupted": 4, "pending": 5, "running": 5}


class Fail(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def now():
    return time.time()


def stamp(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def short(sha):
    return sha[:12] if sha else "none"


def check_name(kind, name):
    if not NAME_RE.match(name):
        raise Fail(2, "%s must match %s" % (kind, NAME_RE.pattern))


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.stat(path)
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise Fail(2, "%s must be a private directory you own (chmod 700)" % path)
    return path


def state_root(args):
    root = args.dir or os.environ.get("CC_TASK_DIR")
    if not root:
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
        root = os.path.join(base, "cc-task")
    return private_dir(os.path.abspath(root))


def write_atomic(path, obj):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"unreadable": True}


# ---------------------------------------------------------------- checkouts and content identity


def git(cwd, *args):
    p = subprocess.run(["git", "-C", cwd] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def repo_top(path):
    if not os.path.isdir(path):
        return None
    rc, out = git(path, "rev-parse", "--show-toplevel")
    return os.path.realpath(out.strip()) if rc == 0 and out.strip() else None


def repo_identity(top):
    """A checkout's repository: its canonical Git common directory, shared by every linked worktree of one clone and
    distinct for separate clones, whatever their basenames. None when top is not a checkout."""
    rc, out = git(top, "rev-parse", "--git-common-dir")
    return os.path.realpath(os.path.join(top, out.strip())) if rc == 0 and out.strip() else None


def same_repo(record, repo_id, top):
    """Whether a run or fix record belongs to the repository at top: by Git common directory when both sides have
    one, which survives removing the linked worktree the record was made in; otherwise by its exact checkout path."""
    if repo_id and record.get("repo_id"):
        return record["repo_id"] == repo_id
    return record.get("repo") == top


def changes(top, *pathspec):
    """Changed and untracked paths as [(XY, path)]; None if git status fails."""
    rc, out = git(top, "status", "--porcelain", "-z", "--untracked-files=all", "--", *pathspec)
    if rc != 0:
        return None
    tokens, entries = out.split("\0"), []
    while tokens:
        token = tokens.pop(0)
        if len(token) > 3:
            entries.append((token[:2], token[3:]))
            if token[0] in "RC" and tokens:
                tokens.pop(0)  # a rename's original path
    return entries


def checkout(top, base=None):
    """HEAD, branch, optional base, and a digest of every uncommitted change (content included)."""
    rc, head = git(top, "rev-parse", "--verify", "-q", "HEAD")
    _, branch = git(top, "symbolic-ref", "--short", "-q", "HEAD")
    h, entries = hashlib.sha256(), changes(top) or []
    for xy, rel in sorted(entries, key=lambda e: e[1]):
        h.update(("%s\0%s\0%s\n" % (xy, rel, content_digest(os.path.join(top, rel)).get("sha256", ""))).encode())
    state = {"top": top, "head": head.strip() if rc == 0 else None, "branch": branch.strip() or None,
             "changed_files": len(entries), "worktree": h.hexdigest()}
    if base:
        rc, sha = git(top, "rev-parse", "--verify", "-q", base + "^{commit}")
        state["base"] = {"ref": base, "sha": sha.strip() if rc == 0 else None}
    return state


def file_sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 16), b""):
            h.update(block)
    return h.hexdigest()


def content_digest(path):
    """What is at `path` now: missing, a file, a symlink, or a directory tree (skipping .git)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"state": "missing"}
    if os.path.islink(path):
        return {"state": "symlink", "sha256": hashlib.sha256(os.readlink(path).encode()).hexdigest()}
    if not os.path.isdir(path):
        return {"state": "file", "sha256": file_sha(path), "size": st.st_size}
    h, count = hashlib.sha256(), 0
    for dirpath, dirnames, filenames in os.walk(path):
        links = [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]
        dirnames[:] = sorted(d for d in dirnames if d != ".git" and d not in links)
        for name in sorted(filenames + links):
            full = os.path.join(dirpath, name)
            h.update(("%s\0%s\n" % (os.path.relpath(full, path), content_digest(full).get("sha256", ""))).encode())
            count += 1
            if count > MAX_DIR_FILES:
                raise Fail(2, "%s holds over %d files; name narrower paths" % (path, MAX_DIR_FILES))
    return {"state": "dir", "sha256": h.hexdigest(), "files": count}


# ---------------------------------------------------------------- notes


def locate(path, tops):
    """Map a path to (repo index, path relative to that repo), or (None, absolute path) outside every repo."""
    real, best = os.path.realpath(path), None
    for i, top in enumerate(tops):
        if (real == top or real.startswith(top + os.sep)) and (best is None or len(top) > len(tops[best])):
            best = i
    return (None, real) if best is None else (best, os.path.relpath(real, tops[best]))


def absolute(entry, tops):
    return entry["path"] if entry["repo"] is None else os.path.join(tops[entry["repo"]], entry["path"])


def git_label(top, rel, state):
    entries = changes(top, rel)
    if entries is None:
        return "unknown"
    codes = {xy for xy, _ in entries}
    if not codes:
        return "absent" if state == "missing" else "clean"
    return "untracked" if codes == {"??"} else "changed"


def checked_pointer(field, value):
    if "\n" in value or "\r" in value or len(value) > MAX_POINTER:
        raise Fail(2, "--%s takes one line of at most %d characters: a pointer, not content" % (field, MAX_POINTER))
    if SECRET_RE.search(value):
        raise Fail(2, "--%s looks like it holds a credential; point to where it lives instead" % field)
    return value


def note_save(args, root):
    check_name("note name", args.name)
    pointers = {}
    if args.summary:
        pointers["summary"] = [checked_pointer("summary", args.summary)]
    for field in POINTERS:
        values = [checked_pointer(field, v) for v in getattr(args, field) or []]
        if values:
            pointers[field] = values
    tops = []
    for given in args.repo or [os.getcwd()]:
        top = repo_top(given)
        if top is None:
            raise Fail(2, "not a git checkout: %s (pass --repo)" % given)
        if top not in tops:
            tops.append(top)
    repos = [checkout(top, args.base) for top in tops]
    paths, missing = [], []
    for kind, given in [("source", p) for p in args.path or []] + [("dep", p) for p in args.dep or []]:
        idx, rel = locate(os.path.abspath(given), tops)
        entry = {"kind": kind, "repo": idx, "path": rel}
        entry.update(content_digest(absolute(entry, tops)))
        entry["git"] = "outside" if idx is None else git_label(tops[idx], rel, entry["state"])
        if entry["state"] == "missing":
            missing.append(given)
        paths.append(entry)
    record = {"schema": SCHEMA, "name": args.name, "saved": stamp(now()),
              "use": "navigation only; not a gate receipt", "repos": repos, "paths": paths, "pointers": pointers}
    target = os.path.join(private_dir(os.path.join(root, "notes")), args.name + ".json")
    existed = os.path.exists(target)
    write_atomic(target, record)
    for given in missing:
        print("note: %s does not exist; recorded as missing" % given, file=sys.stderr)
    print("%s note %s: %d repo(s), %d path(s) -> %s"
          % ("replaced" if existed else "saved", args.name, len(repos), len(paths), target))
    return 0


def stale_reasons(record, own=None):
    """Why a note is stale. own: a writer's checkout, whose HEAD and source paths are expected to change."""
    reasons, tops = [], [r["top"] for r in record["repos"]]
    for old in record["repos"]:
        if repo_top(old["top"]) != old["top"]:
            reasons.append("checkout gone: %s" % old["top"])
            continue
        cur = checkout(old["top"], (old.get("base") or {}).get("ref"))
        if cur["head"] != old["head"] and old["top"] != own:
            reasons.append("HEAD moved in %s: %s -> %s" % (old["top"], short(old["head"]), short(cur["head"])))
        if old.get("base") and cur["base"]["sha"] != old["base"]["sha"]:
            reasons.append("base %s moved in %s: %s -> %s"
                           % (old["base"]["ref"], old["top"], short(old["base"]["sha"]), short(cur["base"]["sha"])))
    for entry in record["paths"]:
        if entry["repo"] is not None and entry["repo"] >= len(tops):
            reasons.append("bad repo index for %s" % entry["path"])
            continue
        if own is not None and entry["kind"] == "source" and entry["repo"] is not None and tops[entry["repo"]] == own:
            continue
        cur = content_digest(absolute(entry, tops))
        if (cur["state"], cur.get("sha256")) != (entry["state"], entry.get("sha256")):
            what = "appeared" if entry["state"] == "missing" else "is gone" if cur["state"] == "missing" else "changed"
            reasons.append("%s %s %s" % (entry["kind"], entry["path"], what))
    return reasons


def note_check(args, root):
    check_name("note name", args.name)
    path = os.path.join(root, "notes", args.name + ".json")
    record = read_json(path)
    if record is None:
        print("note %s: missing (no %s)" % (args.name, path))
        return 3
    if record.get("schema") != SCHEMA or "repos" not in record or "paths" not in record:
        print("note %s: unreadable (%s); save it again" % (args.name, path))
        return 3
    reasons = stale_reasons(record)
    print("note %s: %s, saved %s; navigation only, rerun the gates before relying on it"
          % (args.name, "stale" if reasons else "fresh", record["saved"]))
    for reason in reasons:
        print("  stale: " + reason)
    for field in ("summary",) + POINTERS:
        for value in record["pointers"].get(field, []):
            print("%s: %s" % (field, value))
    for r in record["repos"]:
        base = r.get("base")
        print("repo: %s @ %s%s%s, %d changed file(s) at save" % (
            r["top"], short(r["head"]), " (%s)" % r["branch"] if r["branch"] else "",
            ", base %s @ %s" % (base["ref"], short(base["sha"])) if base else "", r["changed_files"]))
    tops = [r["top"] for r in record["repos"]]
    for entry in record["paths"]:
        print("%s: %s [%s, %s]" % (entry["kind"], absolute(entry, tops), entry["state"], entry["git"]))
    return 1 if reasons else 0


# ---------------------------------------------------------------- jobs
# A job directory holds meta.json (id, cwd, start checkout, argv digest; never the command text), lock (flocked
# by the live supervisor), started.json, output.log and, once the command ends, exit.json.


def argv_digest(argv):
    """The command's identity: sha256 over the argument count and each argument length-prefixed, so ["a b"],
    ["a", "b"] and ["ab", ""] all differ. The only trace of the command a job directory keeps outside its log."""
    h = hashlib.sha256(b"argv\0%d\0" % len(argv))
    for arg in argv:
        raw = os.fsencode(arg)
        h.update(b"%d\0" % len(raw) + raw)
    return h.hexdigest()


def job_checkout(cwd):
    top = repo_top(cwd)
    return None if top is None else {k: v for k, v in checkout(top).items() if k in ("top", "head", "worktree")}


def checkout_drift(meta):
    """Advisory: how the job's checkout differs now from when it started, or None."""
    was = meta.get("checkout")
    if not was:
        return None
    now_ = job_checkout(was["top"])
    if now_ is None:
        return "checkout %s is gone" % was["top"]
    drift = []
    if now_["head"] != was["head"]:
        drift.append("HEAD %s -> %s" % (short(was["head"]), short(now_["head"])))
    if now_["worktree"] != was["worktree"]:
        drift.append("uncommitted changes differ")
    return "checkout changed since start: " + ", ".join(drift) if drift else None


def lock_free(jobdir):
    try:
        fd = os.open(os.path.join(jobdir, "lock"), os.O_RDONLY)
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)  # also releases a lock we took


def job_state(jobdir):
    """(state, meta, exit record). The state never comes from the command's output."""
    meta = read_json(os.path.join(jobdir, "meta.json"))
    if meta is None or meta.get("unreadable"):
        return ("missing" if meta is None else "interrupted"), meta or {}, None
    exit_path = os.path.join(jobdir, "exit.json")
    done = read_json(exit_path)
    if done is None:
        if not lock_free(jobdir):
            return "running", meta, None
        done = read_json(exit_path)  # the supervisor may have finished between the two looks
    if done is not None:
        if done.get("code") == 0:
            return "succeeded", meta, done
        if isinstance(done.get("code"), int) or done.get("signal"):
            return "failed", meta, done
        return "interrupted", meta, done  # no command exit: the supervisor could not run it
    if os.path.exists(os.path.join(jobdir, "started.json")):
        return "interrupted", meta, None  # supervisor vanished without an exit record
    if now() - meta.get("created", 0) < LAUNCH_GRACE:
        return "pending", meta, None
    return "interrupted", meta, None  # claimed, but no supervisor ever started


def excerpt(path):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 16384))
            lines = [l[:300] for l in f.read().decode("utf-8", "replace").splitlines()[-EXCERPT_LINES:]]
    except FileNotFoundError:
        return []
    while lines and sum(len(l) + 1 for l in lines) > EXCERPT_CHARS:
        lines.pop(0)
    return lines


def show_job(job_id, jobdir):
    state, meta, done = job_state(jobdir)
    parts = ["job %s: %s" % (job_id, state)]
    if done:
        if done.get("signal"):
            parts.append("command killed by signal %d" % done["signal"])
        elif isinstance(done.get("code"), int):
            parts.append("command exit=%d" % done["code"])
        if done.get("error"):
            parts.append("error=%s" % done["error"])
        started = read_json(os.path.join(jobdir, "started.json")) or {}
        if started.get("started") and done.get("ended"):
            parts.append("took=%.1fs" % (done["ended"] - started["started"]))
    print(" ".join(parts))
    if state == "missing":
        return state
    drift = checkout_drift(meta)
    if drift:
        print("advisory: " + drift)
    if state == "interrupted":
        print("  no command exit was recorded; read the log, then start a new id")
    log = os.path.join(jobdir, "output.log")
    print("log: %s" % log)
    if state in ("failed", "interrupted"):
        lines = excerpt(log)
        if lines:
            print("--- log excerpt (last %d line(s)) ---" % len(lines))
            for l in lines:
                print(l)
    return state


def job_start(args, root):
    check_name("job id", args.id)
    if not args.argv:
        raise Fail(2, "job start needs a command after --")
    cwd = os.path.abspath(args.cwd or os.getcwd())
    if not os.path.isdir(cwd):
        raise Fail(2, "no such directory: %s" % cwd)
    jobs = private_dir(os.path.join(root, "jobs"))
    final = os.path.join(jobs, args.id)
    meta = {"schema": SCHEMA, "id": args.id, "cwd": cwd, "checkout": job_checkout(cwd), "created": now(),
            "argv_sha256": argv_digest(args.argv)}
    staging = tempfile.mkdtemp(dir=jobs, prefix=".new-")
    write_atomic(os.path.join(staging, "meta.json"), meta)
    try:
        os.rename(staging, final)  # the atomic claim: fails when the id already holds a job
    except OSError as e:
        shutil.rmtree(staging, ignore_errors=True)
        if e.errno not in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR):
            raise
        return reuse(args.id, final, cwd, args.argv)
    try:
        sup = subprocess.Popen([sys.executable, "-I", os.path.abspath(__file__), "_supervise", final],
                               stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True, close_fds=True)
        sup.stdin.write(json.dumps(args.argv).encode())  # the command travels by pipe, never to disk
        sup.stdin.close()
    except OSError as e:
        write_atomic(os.path.join(final, "exit.json"), {"code": None, "error": "supervisor: " + type(e).__name__,
                                                        "ended": now()})
    return settled_start(args.id, final)


def settled_start(job_id, jobdir):
    """Report a just-claimed or reused job once its launch settles; 0 while it runs, else as status."""
    deadline = now() + 5
    while job_state(jobdir)[0] == "pending" and now() < deadline:
        time.sleep(0.02)
    state = show_job(job_id, jobdir)
    return 0 if state == "running" else EXIT_CODES[state]


def reuse(job_id, jobdir, cwd, argv):
    """Report the job already claimed under this id, only when it is the same command in the same cwd."""
    state, meta, _ = job_state(jobdir)
    if meta.get("cwd") != cwd:
        raise Fail(2, "job %s already ran in %s; use a new id" % (job_id, meta.get("cwd")))
    recorded = meta.get("argv_sha256")
    if not recorded:
        raise Fail(2, "job %s has no recorded command identity; use a new id" % job_id)
    if recorded != argv_digest(argv):
        raise Fail(2, "job %s was started with a different command; use a new id" % job_id)
    drift = checkout_drift(meta) if state in ("succeeded", "failed", "interrupted") else None
    if drift:  # a finished result describes the old checkout; never hand it back as current
        raise Fail(2, "job %s already finished and its %s; use a new id to rerun it" % (job_id, drift))
    print("job %s already started; not launching it again" % job_id)
    return settled_start(job_id, jobdir)


def job_status(args, root):
    check_name("job id", args.id)
    return EXIT_CODES[show_job(args.id, os.path.join(root, "jobs", args.id))]


def job_wait(args, root):
    check_name("job id", args.id)
    jobdir = os.path.join(root, "jobs", args.id)
    deadline = None if args.timeout is None else now() + args.timeout
    pause = 0.05
    while job_state(jobdir)[0] in ("pending", "running"):
        if deadline is not None and now() >= deadline:
            show_job(args.id, jobdir)
            print("wait timed out after %gs; the command is still running (no exit yet); wait again" % args.timeout)
            return 124
        time.sleep(pause if deadline is None else max(0.0, min(pause, deadline - now())))
        pause = min(pause * 1.5, 1.0)
    return EXIT_CODES[show_job(args.id, jobdir)]


def supervise(jobdir):
    """Detached per-job supervisor: holds the job lock, runs argv, records its exit status, then exits."""
    argv = json.loads(sys.stdin.read())
    lock = os.open(os.path.join(jobdir, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)  # held until exit; blocking, so a status probe can't make it give up
    meta = read_json(os.path.join(jobdir, "meta.json"))
    write_atomic(os.path.join(jobdir, "started.json"), {"pid": os.getpid(), "started": now()})
    log = os.open(os.path.join(jobdir, "output.log"), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        child = subprocess.Popen(argv, cwd=meta["cwd"], stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    except OSError as e:
        code = 127 if isinstance(e, FileNotFoundError) else 126
        write_atomic(os.path.join(jobdir, "exit.json"), {"code": code, "error": type(e).__name__, "ended": now()})
        return 0
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda signum, _frame: child.send_signal(signum))
    rc = child.wait()
    done = {"code": rc, "ended": now()} if rc >= 0 else {"code": None, "signal": -rc, "ended": now()}
    write_atomic(os.path.join(jobdir, "exit.json"), done)
    return 0


# ---------------------------------------------------------------- routing: the one owner of task shape -> worker

SHAPES = {  # shape: (default role, model, effort, the review a result needs before it counts)
    "small-repro": ("writer", "opus", "high", "the repo's gates"),
    "uncertain": ("reader", "opus", "high", "a fresh reviewer on the writer's diff (--role reviewer)"),
    "high-impact": ("writer", "opus", "high", "an independent reviewer (--role reviewer), then the user decides on merge"),
    "sweep": ("reader", "opus", "high", "the talker dedups findings by root cause and decides"),
    "mechanical": ("writer", "sonnet", "medium", "the repo's gates"),
}
LETTER = {"reader": "r", "writer": "w", "reviewer": "v"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")


def route(shape, role=None, model=None, effort=None, script=False):
    """The worker for a task shape. Explicit role, model and effort win; a mechanical task with a command runs it
    instead of a worker. Never lifts --ro, adds subagents or skips a review: those stay the user's call."""
    default_role, default_model, default_effort, review = SHAPES[shape]
    if script:
        if shape != "mechanical" or role or model or effort:
            raise Fail(2, "only a mechanical task runs a command after --, and it takes no --role, --model or --effort")
        return {"shape": shape, "role": "script", "model": None, "effort": None, "review": review}
    return {"shape": shape, "role": role or default_role, "model": model or default_model,
            "effort": effort or default_effort, "review": review}


def cmd_route(args, _root):
    print(json.dumps(route(args.shape, args.role, args.model, args.effort, args.script), sort_keys=True))
    return 0


# ---------------------------------------------------------------- runner
# runs/TASK/ holds run.json (route, checkout, workers, counters; never prompt text), brief.md, briefs/ (what each
# worker was sent), out/ (each cc-orch report), handoffs/ (worker-written), next-brief.md (a stopped handoff's ready
# brief) and lock (held by the live runner). writers/ holds one lock per checkout. fixes/TASK.json is the per-fix
# record: route, revision, outcome, elapsed, per-role usage from `cc-orch usage --json`, and quality.

TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")  # no dots: "TASK." prefixes only this task's workers
SIGNAL = "cc-task: continue"
HANDOFF_MAX = 8192
MAX_SUCCESSORS = 5
TRUNCATED_RE = re.compile(r"\.\.\.\[truncated; full reply: (/[^\]]+)\]$")
NOT_LIVE = ("idle", "error", "crashed", "stopped", "timeout")
USAGE_KEYS = ("calls", "fresh_input", "cache_creation", "cache_read", "output")
PROTOCOL = """
[cc-task] Context handoff, only when cc-orch asks you to checkpoint and the work should go on in a fresh worker:
1. Reach a natural checkpoint. Cancel nothing; let any background job you started finish first.
2. Write the handoff (at most %d bytes: goal, done, next step, checks run with results, key paths; no source
   excerpts or credentials) to this file:
Handoff file: %s
3. End your final reply with this line, alone:
%s
When the task is done or blocked, never write that line.
"""


class Interrupted(Exception):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def on_signal(signum, _frame):
    raise Interrupted(signum)


def write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def lock_or_fail(path, msg):
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Fail(2, msg)
    return fd  # held until this process exits


def orch(args):
    return [getattr(args, "cc_orch", None) or os.environ.get("CC_TASK_CC_ORCH") or "cc-orch"]


def orch_query(args, *argv):
    """A short cc-orch query: (exit code, stdout), or (None, "") when cc-orch cannot run."""
    try:
        p = subprocess.run(orch(args) + list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return p.returncode, p.stdout.decode("utf-8", "replace")


def headline(line):
    """A `cc-orch list` line as {name, state, live, ro}, or None when it is not understood."""
    tokens = line.split()
    for i, t in enumerate(tokens):
        if t.startswith("@"):
            tokens = tokens[:i]
            break
    if len(tokens) < 3:
        return None
    live = tokens[1] in ("working", "attached") or "warm" in tokens[1:4]
    if not live and tokens[1] not in NOT_LIVE:
        return None
    return {"name": tokens[0], "state": tokens[1], "live": live, "ro": tokens[-1] == "ro"}


def inside(path, top):
    return path == top or path.startswith(top + os.sep) or top.startswith(path + os.sep)


def blockers(args, root, top):
    """What could still write to this checkout: a live worker that is not read-only, or a running cc-task job.
    Anything it cannot read counts as a blocker."""
    rc, out = orch_query(args, "list", "--cwd", top, "--limit", "1000")
    reasons = [] if rc == 0 else ["cannot list cc-orch workers in %s" % top]
    for line in out.splitlines() if rc == 0 else []:
        if not line.strip() or line.startswith("(no workers"):
            continue
        h = headline(line)
        if h is None:
            reasons.append("cannot read worker line: %s" % line.strip()[:120])
        elif h["live"] and not h["ro"]:
            reasons.append("worker %s is live (%s) in this checkout" % (h["name"], h["state"]))
    jobs = os.path.join(root, "jobs")
    for job_id in sorted(os.listdir(jobs)) if os.path.isdir(jobs) else []:
        if job_id.startswith("."):
            continue
        state, meta, _ = job_state(os.path.join(jobs, job_id))
        if state in ("pending", "running") and inside(os.path.realpath(meta.get("cwd") or "/"), top):
            reasons.append("job %s is %s in this checkout" % (job_id, state))
    return reasons


def note_reasons(root, run, top):
    if not run.get("note"):
        return []
    record = read_json(os.path.join(root, "notes", run["note"] + ".json"))
    if not record or record.get("schema") != SCHEMA:
        return ["note %s is missing or unreadable" % run["note"]]
    return ["note %s: %s" % (run["note"], r) for r in stale_reasons(record, own=top)]


def drift(root, run, top):
    """Why the checkout is no longer the one this run started from, or its inputs changed. A writer's own commits
    on the same branch and its own source edits are expected; anything else stops the handoff."""
    seg = run["seg"]
    if repo_top(top) != top:
        return ["checkout %s is gone" % top]
    cur = checkout(top, (seg.get("base") or {}).get("ref"))
    reasons = []
    if cur["branch"] != seg["branch"]:
        reasons.append("branch changed: %s -> %s" % (seg["branch"], cur["branch"]))
    if cur["head"] != seg["head"]:
        rc = git(top, "merge-base", "--is-ancestor", seg["head"], cur["head"])[0] if seg["head"] and cur["head"] else 1
        if rc != 0:
            reasons.append("HEAD %s does not descend from the start %s" % (short(cur["head"]), short(seg["head"])))
    if seg.get("base") and cur["base"]["sha"] != seg["base"]["sha"]:
        reasons.append("base %s moved: %s -> %s" % (seg["base"]["ref"], short(seg["base"]["sha"]),
                                                    short(cur["base"]["sha"])))
    return reasons + note_reasons(root, run, top)


def read_handoff(path, since):
    """(problems, text). The handoff must be a regular, fresh, bounded UTF-8 file with no credentials."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return ["no handoff file at %s" % path], None
    if not stat.S_ISREG(st.st_mode):
        return ["handoff %s is not a regular file" % path], None
    if not 0 < st.st_size <= HANDOFF_MAX:
        return ["handoff is %d bytes; it must be 1-%d" % (st.st_size, HANDOFF_MAX)], None
    if st.st_mtime < since - 2:
        return ["handoff %s predates its worker" % path], None
    try:
        with open(path, "rb") as f:
            text = f.read(HANDOFF_MAX + 1).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return ["handoff %s is unreadable or not UTF-8" % path], None
    if SECRET_RE.search(text):
        return ["handoff %s looks like it holds a credential" % path], None
    return [], text


def continuation(report):
    """Where the reply carries the continuation signal: "last" (its final line), "elsewhere", "absent", or None
    when the full reply cannot be read."""
    lines = [l.strip() for l in report.splitlines() if l.strip()]
    m = TRUNCATED_RE.search(lines[-1]) if lines else None
    if m:
        try:
            with open(m.group(1), "rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 4096))
                lines = [l.strip() for l in f.read().decode("utf-8", "replace").splitlines() if l.strip()]
        except OSError:
            return None
    if lines and lines[-1] == SIGNAL:
        return "last"
    return "elsewhere" if SIGNAL in lines else "absent"


def save_run(rdir, run):
    write_atomic(os.path.join(rdir, "run.json"), run)


def spawn(args, run, rdir, top, r, brief):
    """One blocking cc-orch spawn under a fresh task-prefixed name; returns (worker, report, header, handoff path)."""
    for _ in range(100):
        run["counter"] += 1
        name = "%s.%s%d" % (run["task"], LETTER[r["role"]], run["counter"])
        rc, _ = orch_query(args, "status", name)
        if rc is None:
            raise Fail(1, "cannot run %s" % orch(args)[0])
        if rc != 0:
            break  # unknown to cc-orch, so the name is fresh
    else:
        raise Fail(2, "no fresh worker name for %s" % run["task"])
    handoff = os.path.join(rdir, "handoffs", name + ".md")
    prompt = os.path.join(rdir, "briefs", name + ".md")
    extra = PROTOCOL % (HANDOFF_MAX, handoff, SIGNAL) if r["role"] == "writer" else ""
    write_private(prompt, brief.rstrip("\n") + "\n" + extra)
    argv = orch(args) + ["spawn", name, "--cwd", top, "--model", r["model"], "--effort", r["effort"],
                         "--ctx-guard", args.ctx_guard, "--idle-ttl", "0", "--prompt-file", prompt]
    argv += ["--add-dir", os.path.dirname(handoff)] if r["role"] == "writer" else ["--ro"]
    if r["role"] == "reviewer":
        argv += ["--diff", args.diff or "HEAD"]
    if args.timeout is not None:
        argv += ["--timeout", str(args.timeout)]
    worker = {"name": name, "role": r["role"], "model": r["model"], "effort": r["effort"], "started": now(),
              "exit": None, "status": "running"}
    run["workers"].append(worker)
    save_run(rdir, run)
    print("cc-task: spawning %s (%s, %s/%s, ctx-guard %s)" % (name, r["role"], r["model"], r["effort"],
                                                             args.ctx_guard), flush=True)
    out = os.path.join(rdir, "out", name + ".txt")
    try:
        with open(out, "wb") as f:  # a file, not a pipe: if this runner dies, the worker still has somewhere to report
            child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                                     start_new_session=True)  # a signal to the runner's group never reaches it
    except OSError as e:
        worker.update(status="not-started", ended=now())
        raise Fail(1, "cannot run %s: %s" % (argv[0], e))
    code = child.wait()
    with open(out, "rb") as f:
        report = f.read().decode("utf-8", "replace")
    sys.stdout.write(report if report.endswith("\n") else report + "\n")
    m = re.search(r"\[%s\] (\S+)(.*)" % re.escape(name), report.split("\n", 1)[0])
    worker.update(exit=code, ended=now(), status=m.group(1) if m else "unknown")
    save_run(rdir, run)
    return worker, report, m.group(2) if m else "", handoff


def successor_brief(run, rdir, worker, handoff_text):
    with open(os.path.join(rdir, "brief.md")) as f:
        original = f.read().rstrip("\n")
    return ("Task %s (%s), continued by a fresh worker from %s's handoff. Checkout: %s, branch %s.\n"
            "The handoff is navigation: verify before relying on it, and rerun the gates.\n\n"
            "## Original brief\n\n%s\n\n## Handoff from %s\n\n%s\n"
            % (run["task"], run["shape"], worker["name"], run["repo"], run["seg"]["branch"], original,
               worker["name"], handoff_text.rstrip("\n")))


def resume_command(args, root, task):
    argv = ["python3", "-B", os.path.abspath(__file__), "--dir", root, "run", task, "--resume"]
    if getattr(args, "cc_orch", None):
        argv += ["--cc-orch", args.cc_orch]
    return " ".join(shlex.quote(a) for a in argv)


def stop_at_handoff(args, root, run, rdir, worker, text, reasons):
    print("cc-task: %s asked to continue; not continuing automatically:" % worker["name"])
    for reason in reasons:
        print("  - " + reason)
    ready = os.path.join(rdir, "next-brief.md")
    if text is None:
        if os.path.exists(ready):
            os.unlink(ready)
        print("no usable handoff, so no ready brief. Have %s write one (`cc-orch send %s ...`) to %s, then"
              % (worker["name"], worker["name"], os.path.join(rdir, "handoffs", worker["name"] + ".md")))
    else:
        write_private(ready, successor_brief(run, rdir, worker, text))
        print("ready brief: %s" % ready)
    print("resume: %s" % resume_command(args, root, run["task"]))
    return 6


def drive(args, root, run, rdir, top, r, brief):
    """Spawn, then hand off to a fresh successor only when every check passes; else stop with a ready brief."""
    while True:
        worker, report, header, handoff = spawn(args, run, rdir, top, r, brief)
        if worker["exit"] != 0 or worker["status"] != "ok":
            print("cc-task: %s ended %s (exit %d); not continuing" % (worker["name"], worker["status"], worker["exit"]))
            return worker["exit"] or 1, "failed"
        sig = continuation(report) if r["role"] == "writer" else "absent"
        if sig == "absent" and not os.path.lexists(handoff):
            print("cc-task: %s finished. Review before it counts: %s" % (worker["name"], r["review"]))
            return 0, "completed"
        # Anything short of a final signal line is ambiguous: stop (fail closed), never continue or call it done.
        reasons = {"last": [], None: ["cannot read %s's full reply to confirm its continuation line" % worker["name"]],
                   "elsewhere": ["%s's reply has the continuation line, but not as its last line" % worker["name"]],
                   "absent": ["%s wrote a handoff but its reply does not end with the continuation line"
                              % worker["name"]]}[sig]
        reasons += ["its header shows %s" % t for t in header.split() if t.startswith(("bg=", "denied="))]
        problems, text = read_handoff(handoff, worker["started"])
        reasons += problems + blockers(args, root, top) + drift(root, run, top)
        if run["successors"] >= run["max_successors"]:
            reasons.append("the limit of %d fresh successor(s) is reached" % run["max_successors"])
        if reasons:
            return stop_at_handoff(args, root, run, rdir, worker, text, reasons), "handoff-stopped"
        run["successors"] += 1
        brief = successor_brief(run, rdir, worker, text)
        print("cc-task: handoff from %s verified; fresh successor %d of at most %d"
              % (worker["name"], run["successors"], run["max_successors"]), flush=True)


def run_script(args, root, run, rdir, top):
    """A mechanical task's own command, run once as a durable job instead of a worker."""
    run["counter"] += 1
    job_id = "%s.s%d" % (run["task"], run["counter"])
    worker = {"name": job_id, "role": "script", "model": None, "effort": None, "started": now(), "exit": None,
              "status": "running"}
    run["workers"].append(worker)
    save_run(rdir, run)
    print("cc-task: mechanical task: running its command as job %s, no worker" % job_id, flush=True)
    job_start(argparse.Namespace(id=job_id, cwd=top, argv=args.argv), root)
    code = job_wait(argparse.Namespace(id=job_id, timeout=None), root)
    state = {v: k for k, v in EXIT_CODES.items() if k != "pending"}.get(code, "unknown")
    worker.update(exit=code, ended=now(), status=state)
    return (0, "completed") if code == 0 else (1, "failed")


def resume(args, root, run, rdir):
    """A deliberate continuation after a stopped handoff: still refuses live writers, jobs, and another checkout or
    branch, then accepts the checkout and its inputs as they are now."""
    if any(getattr(args, k) for k in ("shape", "repo", "role", "model", "effort", "argv")):
        raise Fail(2, "--resume reuses the saved route; drop the other task options")
    if run.get("state") != "handoff-stopped":
        raise Fail(2, "%s is not stopped at a handoff (state: %s); nothing to resume" % (run["task"], run.get("state")))
    last, top = run["workers"][-1], run["repo"]
    ready = os.path.join(rdir, "next-brief.md")
    if os.path.exists(ready):
        with open(ready) as f:
            brief = f.read()
    else:
        problems, text = read_handoff(os.path.join(rdir, "handoffs", last["name"] + ".md"), last["started"])
        if problems:
            raise Fail(2, "no ready brief to resume from: " + "; ".join(problems))
        brief = successor_brief(run, rdir, last, text)
    reasons = blockers(args, root, top)
    if repo_top(top) != top or checkout(top)["branch"] != run["seg"]["branch"]:
        reasons.append("checkout %s is gone or no longer on branch %s" % (top, run["seg"]["branch"]))
    if reasons:
        raise Fail(2, "cannot resume %s yet:\n  - %s" % (run["task"], "\n  - ".join(reasons)))
    base = (run["seg"].get("base") or {}).get("ref")
    cur = checkout(top, base)
    run["seg"].update(started=now(), head=cur["head"], base=cur.get("base"))
    if os.path.exists(ready):
        os.unlink(ready)
    print("cc-task: resuming %s from %s's handoff; the checkout is accepted as it is now" % (run["task"], last["name"]))
    run["successors"] = 0
    return route(run["shape"], last["role"], last["model"], last["effort"]), brief


def task_run(args, root):
    if not TASK_RE.match(args.task):
        raise Fail(2, "task must match %s" % TASK_RE.pattern)
    if not 0 <= args.max_successors <= MAX_SUCCESSORS:
        raise Fail(2, "--max-successors takes 0-%d" % MAX_SUCCESSORS)
    rdir = private_dir(os.path.join(private_dir(os.path.join(root, "runs")), args.task))
    for sub in ("briefs", "out", "handoffs"):
        private_dir(os.path.join(rdir, sub))
    lock_or_fail(os.path.join(rdir, "lock"), "another cc-task run of %s is active" % args.task)
    run = read_json(os.path.join(rdir, "run.json"))
    if run is not None and (run.get("unreadable") or run.get("schema") != SCHEMA):
        raise Fail(2, "%s is unreadable; start a new task id" % os.path.join(rdir, "run.json"))
    if args.resume:
        if run is None:
            raise Fail(2, "no run %s to resume" % args.task)
        top = run["repo"]
        r, brief = resume(args, root, run, rdir)
    else:
        if not args.shape or not args.repo:
            raise Fail(2, "run needs --shape and --repo (or --resume)")
        top = repo_top(args.repo)
        if top is None:
            raise Fail(2, "not a git checkout: %s" % args.repo)
        r = route(args.shape, args.role, args.model, args.effort, bool(args.argv))
        if run is None:
            run = {"schema": SCHEMA, "task": args.task, "repo": top, "repo_id": repo_identity(top), "shape": args.shape,
                   "counter": 0, "workers": [], "elapsed_s": 0.0, "first_head": None}
        elif run["repo"] != top or run["shape"] != args.shape:
            raise Fail(2, "%s is a %s task in %s; use a new task id" % (args.task, run["shape"], run["repo"]))
        elif run.get("state") == "handoff-stopped":
            raise Fail(2, "%s is stopped at a handoff; resume: %s" % (args.task, resume_command(args, root, args.task)))
        brief = None
        if not args.argv:
            if sys.stdin.isatty():
                raise Fail(2, "pipe the brief on stdin")
            brief = sys.stdin.read()
            if not brief.strip():
                raise Fail(2, "the brief on stdin is empty")
            write_private(os.path.join(rdir, "brief.md"), brief)
        if args.note:
            check_name("note name", args.note)
        run["note"] = args.note
        cur = checkout(top, args.base)
        run["seg"] = {"started": now(), "head": cur["head"], "branch": cur["branch"], "base": cur.get("base")}
        run["first_head"] = run["first_head"] or cur["head"]
        run["successors"] = 0
    run["max_successors"] = args.max_successors
    if r["role"] in ("writer", "script"):
        key = hashlib.sha256(top.encode()).hexdigest()[:16]
        lock_or_fail(os.path.join(private_dir(os.path.join(root, "writers")), key + ".lock"),
                     "another cc-task writer run is active in %s" % top)
        reasons = blockers(args, root, top) + note_reasons(root, run, top)
        if reasons:
            raise Fail(2, "refusing to start a writer in %s:\n  - %s" % (top, "\n  - ".join(reasons)))
    run["state"] = "running"
    save_run(rdir, run)
    started, code, outcome = now(), 1, "failed"
    previous = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        if r["role"] == "script":
            code, outcome = run_script(args, root, run, rdir, top)
        else:
            code, outcome = drive(args, root, run, rdir, top, r, brief)
    except Interrupted as e:
        code, outcome = 128 + e.signum, "interrupted"
        for w in run["workers"]:
            if w["status"] == "running":
                w["status"] = "runner-interrupted"
                print("cc-task: interrupted; %s was left running, never stopped. Check it with `%s`"
                      % (w["name"], "cc-task.py job status " + w["name"] if w["role"] == "script"
                         else "cc-orch status " + w["name"]), file=sys.stderr)
    finally:
        for s, handler in previous.items():
            signal.signal(s, handler)
        run["state"] = outcome
        run["elapsed_s"] += now() - started
        save_run(rdir, run)
        persist_fix(args, root, run, outcome)
    return code


# ---------------------------------------------------------------- per-fix usage, quality, and the pilot report


def collect_usage(args, prefix, roles):
    """Per-role tokens from `cc-orch usage --task PREFIX --json`, which owns transcript parsing, plus why they are
    incomplete. roles maps worker name -> role; None counts every row under the prefix as role "worker"."""
    rc, out = orch_query(args, "usage", "--task", prefix, "--json", "--top", "0")
    try:
        data = json.loads(out) if rc == 0 else None
        rows = data["rows"]
        by_role, seen, incomplete = {}, set(), []
        for row in rows:
            name = row["name"]
            if roles is not None and name not in roles:
                continue
            agg = by_role.setdefault(roles[name] if roles is not None else "worker",
                                     dict.fromkeys(USAGE_KEYS + ("peak",), 0))
            for k in USAGE_KEYS:
                agg[k] += int(row[k])
            agg["peak"] = max(agg["peak"], int(row["peak"]))
            seen.add(name)
            if int(row.get("partial_turns") or 0):
                incomplete.append("%s: %d turn(s) without a result" % (name, int(row["partial_turns"])))
        if data.get("more"):
            incomplete.append("cc-orch usage left %s row(s) out" % data["more"])
    except (TypeError, KeyError, ValueError):
        return None, ["cc-orch usage --json failed or was unreadable"]
    for name in sorted(set(roles or ()) - seen):
        incomplete.append("%s: no usage in cc-orch's logs (no requests, or past their 7-day retention)" % name)
    if roles is None and not seen:
        incomplete.append("no cc-orch usage under %s" % prefix)
    total = dict.fromkeys(USAGE_KEYS + ("peak",), 0)
    for agg in by_role.values():
        for k in USAGE_KEYS:
            total[k] += agg[k]
        total["peak"] = max(total["peak"], agg["peak"])
    return {"by_role": by_role, "total": total}, incomplete


def fix_path(root, task):
    return os.path.join(private_dir(os.path.join(root, "fixes")), task + ".json")


def persist_fix(args, root, run, outcome):
    """Save the fix's usage and outcome; never prompts or logs. Keeps the quality fields and group already there."""
    path = fix_path(root, run["task"])
    record = read_json(path) or {}
    if record.get("unreadable"):
        print("cc-task: %s is unreadable; usage not saved, and the file left as it is" % path, file=sys.stderr)
        return
    roles = {w["name"]: w["role"] for w in run["workers"] if w["role"] != "script"}
    if roles:
        usage, incomplete = collect_usage(args, run["task"] + ".", roles)
    else:
        usage, incomplete = {"by_role": {}, "total": dict.fromkeys(USAGE_KEYS + ("peak",), 0)}, []
    if outcome == "interrupted":
        incomplete.append("the runner was interrupted; a worker may still be spending")
    end = checkout(run["repo"])["head"] if repo_top(run["repo"]) == run["repo"] else None
    workers = []
    for w in run["workers"]:
        entry = {k: w.get(k) for k in ("name", "role", "model", "effort", "exit", "status")}
        entry["elapsed_s"] = round(w["ended"] - w["started"], 1) if w.get("ended") else None
        workers.append(entry)
    record.update(schema=SCHEMA, task=run["task"], repo=run["repo"], repo_id=run.get("repo_id"), shape=run["shape"],
                  outcome=outcome,
                  group=record.get("group", "pilot"), elapsed_s=round(run["elapsed_s"], 1), workers=workers,
                  revision={"start": run["first_head"], "end": end, "branch": run["seg"]["branch"]},
                  usage=usage, incomplete=incomplete, updated=stamp(now()))
    record.setdefault("quality", {})
    write_atomic(path, record)
    print("cc-task: %s %s; usage saved to %s%s" % (run["task"], outcome, path,
                                                    "; incomplete: " + "; ".join(incomplete) if incomplete else ""))


def fix_record(args, root):
    if not TASK_RE.match(args.task):
        raise Fail(2, "task must match %s" % TASK_RE.pattern)
    path = fix_path(root, args.task)
    record = read_json(path)
    if record is not None and record.get("unreadable"):
        raise Fail(2, "%s is unreadable; repair or move it by hand" % path)
    top = repo_top(args.repo) if args.repo else None
    if args.repo and top is None:
        raise Fail(2, "not a git checkout: %s" % args.repo)
    repo_id = repo_identity(top) if top else None
    if record is None:
        if not top or not args.group:
            raise Fail(2, "a new fix record needs --repo and --group (baseline: a fix done before routing)")
        record = {"schema": SCHEMA, "task": args.task, "repo": top, "repo_id": repo_id, "shape": args.shape,
                  "outcome": "recorded", "usage": None, "incomplete": ["usage unknown"], "workers": [], "quality": {}}
    elif top and not same_repo(record, repo_id, top):
        raise Fail(2, "%s belongs to %s" % (args.task, record.get("repo_id") or record.get("repo")))
    for field in ("group", "shape"):
        if getattr(args, field):
            record[field] = getattr(args, field)
    if args.usage_prefix:
        if record.get("workers"):
            raise Fail(2, "%s's usage comes from its runner; --usage-prefix is for fixes done without it" % args.task)
        record["usage"], record["incomplete"] = collect_usage(args, args.usage_prefix, None)
        record["usage_prefix"] = args.usage_prefix
    quality = record.setdefault("quality", {})
    for field in ("accepted", "gates_first_run", "reviewer_findings", "human_corrections", "reopened"):
        if getattr(args, field) is not None:
            quality[field] = getattr(args, field)
    record["updated"] = stamp(now())
    write_atomic(path, record)
    print("fix %s (%s): %s; quality %s; usage %s" % (
        args.task, record.get("group"), record.get("outcome"), json.dumps(quality, sort_keys=True),
        "unknown" if record.get("usage") is None else "incomplete" if record.get("incomplete") else "complete"))
    return 0


def spread(values):
    if not values:
        return {"n": 0}
    return {"n": len(values), "median": statistics.median(values), "min": min(values), "max": max(values)}


def group_summary(records):
    q = [r.get("quality") or {} for r in records]
    accepted = [r for r, qr in zip(records, q) if qr.get("accepted") == "yes"]
    comparable = [r for r in accepted if r.get("usage") and not r.get("incomplete")]
    cq = [r.get("quality") or {} for r in comparable]

    def known(field):
        return [qr[field] for qr in cq if field in qr]

    gates, reopened = known("gates_first_run"), known("reopened")
    return {
        "records": len(records), "accepted": len(accepted),
        "rejected": sum(1 for qr in q if qr.get("accepted") == "no"),
        "acceptance_unknown": sum(1 for qr in q if "accepted" not in qr),
        "excluded_incomplete": len(accepted) - len(comparable), "comparable": len(comparable),
        "warning": None if len(comparable) >= 10 else "%d comparable fix(es), under 10: draw no conclusion"
                                                       % len(comparable),
        "tokens": {k: spread([r["usage"]["total"][k] for r in comparable]) for k in USAGE_KEYS},
        "elapsed_s": spread([r["elapsed_s"] for r in comparable if isinstance(r.get("elapsed_s"), (int, float))]),
        "gates_first_run": {"pass": gates.count("pass"), "known": len(gates), "unknown": len(cq) - len(gates)},
        "reviewer_findings": dict(spread(known("reviewer_findings")),
                                  unknown=len(cq) - len(known("reviewer_findings"))),
        "human_corrections": dict(spread(known("human_corrections")),
                                  unknown=len(cq) - len(known("human_corrections"))),
        "reopened_14d": {"yes": reopened.count("yes"), "known": len(reopened), "unknown": len(cq) - len(reopened)},
        "routes": sorted({"%s %s/%s" % (w.get("role"), w.get("model"), w.get("effort"))
                          for r in comparable for w in r.get("workers") or []}),
        "fixes": [r["task"] for r in comparable],
    }


def fix_report(args, root):
    top = repo_top(args.repo) or os.path.realpath(args.repo)
    repo_id = repo_identity(top)
    fixes, records = os.path.join(root, "fixes"), []
    for fn in sorted(os.listdir(fixes)) if os.path.isdir(fixes) else []:
        r = read_json(os.path.join(fixes, fn)) if fn.endswith(".json") else None
        if r and not r.get("unreadable") and same_repo(r, repo_id, top):
            records.append(r)
    shape_unknown = sum(1 for r in records if not r.get("shape"))
    if args.shape:  # a record without a shape stays unknown: never guessed into one
        records = [r for r in records if r.get("shape") == args.shape]
    groups = {g: group_summary([r for r in records if r.get("group") == g]) for g in ("baseline", "pilot")}
    report = {"repo": top, "repo_id": repo_id, "shape": args.shape, "shape_unknown": shape_unknown,
              "note": "token counts only: not dollars, and not plan quota", "groups": groups}
    if args.json:
        print(json.dumps(report, indent=1, sort_keys=True))
        return 0
    print("cc-task report for %s%s\nToken counts only: they are not dollars, and not plan quota. Compared: accepted "
          "fixes with complete usage." % (top, ", shape %s (%d record(s) of unknown shape left out)"
                                          % (args.shape, shape_unknown) if args.shape else ""))
    for g, s in groups.items():
        print("\n[%s] %d fix(es): %d accepted, %d rejected, %d acceptance unknown; %d accepted excluded for "
              "incomplete or unknown usage; %d comparable" % (g, s["records"], s["accepted"], s["rejected"],
                                                              s["acceptance_unknown"], s["excluded_incomplete"],
                                                              s["comparable"]))
        if s["warning"]:
            print("  WARNING: " + s["warning"])
        for k, v in list(s["tokens"].items()) + [("elapsed_s", s["elapsed_s"])]:
            print("  %-16s %s" % (k, "median %g, range %g-%g (n=%d)" % (v["median"], v["min"], v["max"], v["n"])
                                  if v["n"] else "unknown"))
        for k in ("reviewer_findings", "human_corrections"):
            v = s[k]
            print("  %-16s %s, %d unknown" % (k, "median %g, range %g-%g (n=%d)" % (v["median"], v["min"], v["max"],
                                                                                     v["n"]) if v["n"] else "none known",
                                              v["unknown"]))
        print("  gates pass on first run: %d of %d known, %d unknown" % (
            s["gates_first_run"]["pass"], s["gates_first_run"]["known"], s["gates_first_run"]["unknown"]))
        print("  reopened within 14 days: %d of %d known, %d unknown" % (
            s["reopened_14d"]["yes"], s["reopened_14d"]["known"], s["reopened_14d"]["unknown"]))
        print("  routes: %s" % (", ".join(s["routes"]) or "none recorded"))
    return 0


# ---------------------------------------------------------------- CLI


def parser():
    top = argparse.ArgumentParser(prog="cc-task.py", description=__doc__.split("\n\n")[0],
                                  formatter_class=argparse.RawDescriptionHelpFormatter,
                                  epilog=__doc__.split("\n\n", 2)[2])
    top.add_argument("--dir", help="private state dir (default $CC_TASK_DIR or ~/.local/state/cc-task)")
    area = top.add_subparsers(dest="area", required=True)

    note = area.add_parser("note", help="task-local evidence notes").add_subparsers(dest="verb", required=True)
    save = note.add_parser("save", help="pin revisions, path digests and pointers")
    save.add_argument("name")
    save.add_argument("--repo", action="append",
                      help="git checkout to pin; repeat for a second one (default: the current directory's)")
    save.add_argument("--base", help="base ref to pin in each checkout, e.g. origin/main")
    save.add_argument("--path", action="append", help="source file or directory the finding depends on")
    save.add_argument("--dep", action="append", help="dependency, config or asset whose identity matters")
    save.add_argument("--summary", help="one-line finding")
    for field in POINTERS:
        save.add_argument("--" + field, action="append", help="one-line pointer (repeatable)")
    save.set_defaults(func=note_save)
    check = note.add_parser("check", help="print a note and whether it is still fresh")
    check.add_argument("name")
    check.set_defaults(func=note_check)

    job = area.add_parser("job", help="durable local commands").add_subparsers(dest="verb", required=True)
    start = job.add_parser("start", help="run the command after -- once for ID, detached")
    start.add_argument("id")
    start.add_argument("--cwd")
    start.set_defaults(func=job_start)
    status = job.add_parser("status")
    status.add_argument("id")
    status.set_defaults(func=job_status)
    wait = job.add_parser("wait")
    wait.add_argument("id")
    wait.add_argument("--timeout", type=float, help="seconds before giving up with 124 (default: no limit)")
    wait.set_defaults(func=job_wait)

    rt = area.add_parser("route", help="print the worker the routing table picks for a task shape")
    rt.add_argument("shape", choices=SHAPES)
    rt.add_argument("--role", choices=LETTER)
    rt.add_argument("--model")
    rt.add_argument("--effort", choices=EFFORTS)
    rt.add_argument("--script", action="store_true", help="the mechanical task has its own command")
    rt.set_defaults(func=cmd_route)

    run = area.add_parser("run", help="route a task, spawn it through cc-orch, verify handoffs, save usage")
    run.add_argument("task")
    run.add_argument("--shape", choices=SHAPES)
    run.add_argument("--repo", help="the git checkout the worker works in")
    run.add_argument("--role", choices=LETTER, help="override the shape's role")
    run.add_argument("--model", help="override the routed model")
    run.add_argument("--effort", choices=EFFORTS, help="override the routed effort")
    run.add_argument("--ctx-guard", default="on", help="cc-orch --ctx-guard value (default: on)")
    run.add_argument("--max-successors", type=int, default=2,
                     help="fresh successors one run may start on its own (0-%d, default 2)" % MAX_SUCCESSORS)
    run.add_argument("--base", help="base ref that must not move before a handoff, e.g. origin/main")
    run.add_argument("--note", help="cc-task note whose deps and other checkouts must stay fresh")
    run.add_argument("--diff", help="reviewer: cc-orch --diff RANGE (default HEAD)")
    run.add_argument("--timeout", type=int, help="cc-orch --timeout SECS")
    run.add_argument("--cc-orch", help="cc-orch binary (default $CC_TASK_CC_ORCH or cc-orch on PATH)")
    run.add_argument("--resume", action="store_true", help="continue a stopped handoff from its ready brief")
    run.set_defaults(func=task_run)

    fix = area.add_parser("fix", help="per-fix quality and the baseline/pilot report").add_subparsers(
        dest="verb", required=True)
    rec = fix.add_parser("record", help="record quality, or a baseline fix")
    rec.add_argument("task")
    rec.add_argument("--repo")
    rec.add_argument("--group", choices=("baseline", "pilot"))
    rec.add_argument("--shape", choices=SHAPES)
    rec.add_argument("--usage-prefix", help="baseline: cc-orch worker-name prefix whose usage this fix spent")
    rec.add_argument("--accepted", choices=("yes", "no"))
    rec.add_argument("--gates-first-run", choices=("pass", "fail"))
    rec.add_argument("--reviewer-findings", type=int, help="reliable reviewer findings")
    rec.add_argument("--human-corrections", type=int)
    rec.add_argument("--reopened", choices=("yes", "no"), help="reopened or regressed within 14 days")
    rec.add_argument("--cc-orch", help="cc-orch binary (default $CC_TASK_CC_ORCH or cc-orch on PATH)")
    rec.set_defaults(func=fix_record)
    rep = fix.add_parser("report", help="compare baseline and pilot fixes in one repo")
    rep.add_argument("--repo", required=True, help="any checkout of the repo: linked worktrees share its records")
    rep.add_argument("--shape", choices=SHAPES, help="only fixes of this shape (unknown shapes are left out)")
    rep.add_argument("--json", action="store_true")
    rep.set_defaults(func=fix_report)
    return top


def main(argv):
    if len(argv) == 2 and argv[0] == "_supervise":
        return supervise(argv[1])
    command = []
    if "--" in argv:  # everything after the first -- is the job's argv, untouched by option parsing
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = parser().parse_args(argv)
    if command and args.func not in (job_start, task_run):
        print("cc-task: only job start and run take a command after --", file=sys.stderr)
        return 2
    args.argv = command
    try:
        return args.func(args, state_root(args))
    except Fail as e:
        print("cc-task: " + str(e), file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
