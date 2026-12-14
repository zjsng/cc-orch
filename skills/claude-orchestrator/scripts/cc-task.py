#!/usr/bin/env python3
"""cc-task: task-local evidence notes and durable jobs for the claude-orchestrator skill.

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
"""

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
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


def stale_reasons(record):
    reasons, tops = [], [r["top"] for r in record["repos"]]
    for old in record["repos"]:
        if repo_top(old["top"]) != old["top"]:
            reasons.append("checkout gone: %s" % old["top"])
            continue
        cur = checkout(old["top"], (old.get("base") or {}).get("ref"))
        if cur["head"] != old["head"]:
            reasons.append("HEAD moved in %s: %s -> %s" % (old["top"], short(old["head"]), short(cur["head"])))
        if old.get("base") and cur["base"]["sha"] != old["base"]["sha"]:
            reasons.append("base %s moved in %s: %s -> %s"
                           % (old["base"]["ref"], old["top"], short(old["base"]["sha"]), short(cur["base"]["sha"])))
    for entry in record["paths"]:
        if entry["repo"] is not None and entry["repo"] >= len(tops):
            reasons.append("bad repo index for %s" % entry["path"])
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
    return top


def main(argv):
    if len(argv) == 2 and argv[0] == "_supervise":
        return supervise(argv[1])
    command = []
    if "--" in argv:  # everything after the first -- is the job's argv, untouched by option parsing
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = parser().parse_args(argv)
    if command and args.func is not job_start:
        print("cc-task: only job start takes a command after --", file=sys.stderr)
        return 2
    args.argv = command
    try:
        return args.func(args, state_root(args))
    except Fail as e:
        print("cc-task: " + str(e), file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
