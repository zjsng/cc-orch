#!/usr/bin/env python3
"""A stand-in for the cc-orch client, for cc-task's runner tests. Stdlib only; state in $FAKE_CC_ORCH_DIR:

  plan.json      a list of spawn steps, used in order:
                 {"exit": 0, "status": "ok", "header": " bg=1", "reply": "...", "handoff": "text", "sleep": 0,
                  "after": "idle" | "warm", "run": [ARGV run in the worker's cwd], "usage": {...}, "partial": 0}
  list.txt       extra lines `list` prints, as other workers
  usage-fail     when present, `usage` exits 1
  calls.jsonl    every invocation's argv, plus {"done": NAME} when a spawn finishes
"""

import json
import os
import re
import subprocess
import sys
import time

DIR = os.environ["FAKE_CC_ORCH_DIR"]


def path(name):
    return os.path.join(DIR, name)


def load(name, default):
    try:
        with open(path(name)) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(name, obj):
    with open(path(name), "w") as f:
        json.dump(obj, f)


def log(obj):
    with open(path("calls.jsonl"), "a") as f:
        f.write(json.dumps(obj) + "\n")


def flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


def headline(name, w):
    state = "warm 5m left" if w["state"] == "warm" else "%s 1m" % w["state"]
    return "%s %s 1t %s/%s%s" % (name, state, w["model"], w["effort"], " ro" if w["ro"] else "")


def spawn(argv):
    name, workers = argv[1], load("workers.json", {})
    step_no = load("step.json", 0)
    plan = load("plan.json", [])
    step = plan[step_no] if step_no < len(plan) else {}
    save("step.json", step_no + 1)
    with open(flag(argv, "--prompt-file")) as f:
        prompt = f.read()
    cwd = flag(argv, "--cwd")
    workers[name] = {"cwd": cwd, "ro": "--ro" in argv, "model": flag(argv, "--model"), "effort": flag(argv, "--effort"),
                     "state": "working", "usage": step.get("usage", {"calls": 2, "fresh_input": 100,
                                                                      "cache_creation": 40, "cache_read": 900,
                                                                      "output": 50, "peak": 3000}),
                     "partial": step.get("partial", 0)}
    save("workers.json", workers)
    time.sleep(step.get("sleep", 0))
    if step.get("run"):
        subprocess.run(step["run"], cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    m = re.search(r"^Handoff file: (.+)$", prompt, re.M)
    if "handoff" in step and m:
        with open(m.group(1), "w") as f:
            f.write(step["handoff"])
    workers = load("workers.json", {})
    workers[name]["state"] = step.get("after", "idle")
    save("workers.json", workers)
    sys.stdout.write("[%s] %s 1t 0.1s in=1k read=2k out=1k%s\n%s\n" % (
        name, step.get("status", "ok"), step.get("header", ""), step.get("reply", "done")))
    log({"done": name})
    return step.get("exit", 0)


def main(argv):
    log(argv)
    workers = load("workers.json", {})
    if argv[0] == "spawn":
        return spawn(argv)
    if argv[0] == "status":
        if argv[1] not in workers:
            print("cc-orch: no worker '%s'" % argv[1], file=sys.stderr)
            return 1
        print(headline(argv[1], workers[argv[1]]) + " sid=x cwd=%s" % workers[argv[1]]["cwd"])
        return 0
    if argv[0] == "list":
        top, lines = flag(argv, "--cwd"), []
        for name, w in workers.items():
            if w["cwd"] == top:
                lines.append(headline(name, w) + " @repo last event")
        if os.path.exists(path("list.txt")):
            with open(path("list.txt")) as f:
                lines += [l for l in f.read().splitlines() if l]
        print("\n".join(lines) if lines else "(no workers in %s)" % top)
        return 0
    if argv[0] == "usage":
        if os.path.exists(path("usage-fail")):
            return 1
        prefix = flag(argv, "--task") or ""
        rows = [dict(w["usage"], name=n, model=w["model"], repo="repo", partial_turns=w["partial"])
                for n, w in workers.items() if n.startswith(prefix)]
        print(json.dumps({"logs": len(rows), "rows": rows, "more": 0, "total": {}}))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
