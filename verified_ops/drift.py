"""Report targets that stay unproven across several runs.

`rollout` answers "is the fix on every target right now". It forgets everything
when it exits, so it cannot answer the next question: "which target has been
quietly failing since last week". This check keeps one JSON line per run and
turns the history into a streak. A target is *drifting* when every one of its
most recent runs inside the window came back bad -- the same set `rollout`
calls bad (`MISSING`, `UNREACHABLE`, `WEAK`).

The history is one JSONL file, appended with a single `write()` on a handle
opened with `O_APPEND`, so two cron runs cannot interleave half a line. A torn
*last* line (the process died mid-write) is dropped; damage anywhere else, or a
file that cannot be read, raises `CorruptHistory` and the CLI exits 4. An
unreadable history must never look like "no drift".

Exit codes come from `verified_ops/contract.py`, and every function takes `now`
so tests need no clock.
"""

import json
import os
import sys
import time

from . import contract, rollout
from .alert import Alerter
from .rollout import NOT_FOR_ME, _BAD

WINDOW_H = 168  # default window: one week
MIN_RUNS = 3    # default streak: three runs in a row


class CorruptHistory(RuntimeError):
    """The history file exists but cannot be trusted."""


def _entry(ts, results):
    return {"ts": ts,
            "results": [{"name": str(r.get("name") or "<unnamed>"),
                         "state": str(r.get("state") or "?")} for r in results]}


def record(history_path, results, now=None):
    """Append one run to `history_path` and return the entry that was written.

    One `write()` of one short line, so concurrent runs append whole lines and
    never a mix. A missing parent directory is created: a first cron run should
    not need a setup step.
    """
    ts = time.time() if now is None else float(now)
    entry = _entry(ts, results)
    line = json.dumps(entry, sort_keys=True) + "\n"
    directory = os.path.dirname(os.path.abspath(history_path))
    os.makedirs(directory, exist_ok=True)
    with open(history_path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return entry


def load(history_path):
    """Return the runs in `history_path`, oldest first.

    A missing file is an empty history. A torn last line is dropped, because
    that is a run that died mid-write and the next run records a fresh one. Any
    other damage raises `CorruptHistory` rather than reading as "no drift".
    """
    if not os.path.exists(history_path):
        return []
    try:
        with open(history_path, encoding="utf-8") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise CorruptHistory("cannot read %s: %s" % (history_path, exc))
    lines = text.splitlines()
    runs = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            if number == len(lines):
                break  # torn last write; the next run appends a whole one
            raise CorruptHistory("line %d is not JSON" % number)
        if (not isinstance(entry, dict)
                or isinstance(entry.get("ts"), bool)
                or not isinstance(entry.get("ts"), (int, float))
                or not isinstance(entry.get("results"), list)):
            raise CorruptHistory("line %d is not a run entry" % number)
        for row in entry["results"]:
            if not isinstance(row, dict) or "name" not in row or "state" not in row:
                raise CorruptHistory("line %d has a malformed result" % number)
        runs.append(entry)
    return runs


def analyse(history_path, window_h=WINDOW_H, min_runs=MIN_RUNS, now=None):
    """Return the targets whose latest runs inside the window were all bad.

    A streak stops at the first run the target was not bad in, and at the first
    run it is missing from. Absence is not a bad run, it is no evidence, and
    this check must not invent one.
    """
    if window_h <= 0:
        raise ValueError("window_h must be > 0")
    if min_runs < 1:
        raise ValueError("min_runs must be >= 1")
    now = time.time() if now is None else float(now)
    since = now - window_h * 3600.0
    recent = [r for r in load(history_path) if since <= float(r["ts"]) <= now + 1.0]

    state_by_run = [{row["name"]: row["state"] for row in entry["results"]}
                    for entry in reversed(recent)]
    names = []
    for states in state_by_run:
        for name in states:
            if name not in names:
                names.append(name)

    drifting = []
    for name in names:
        streak = 0
        last_state = None
        since_ts = None
        for entry, states in zip(reversed(recent), state_by_run):
            state = states.get(name)
            if state is None or state not in _BAD:
                break
            streak += 1
            last_state = state
            since_ts = entry["ts"]
        if streak >= min_runs:
            drifting.append({"name": name, "streak": streak, "state": last_state,
                             "since": since_ts})
    drifting.sort(key=lambda d: (-d["streak"], d["name"]))
    return {"window_h": window_h, "min_runs": min_runs, "runs": len(recent),
            "targets": len(names), "drifting": drifting}


def report(fix, analysis):
    """Human-readable alert text for the targets that are drifting."""
    lines = []
    for item in analysis["drifting"]:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z",
                              time.localtime(float(item["since"])))
        lines.append("  [%s] %s -- not proven in %d consecutive run(s), since %s"
                     % (item["state"], item["name"], item["streak"], stamp))
    if not lines:
        return ""
    return ("verified-ops drift: %r has drifted on %d target(s) "
            "(>= %d run(s) inside %gh)\n%s"
            % (fix, len(lines), analysis["min_runs"], analysis["window_h"],
               "\n".join(lines)))


def run(config, history_path, window_h=WINDOW_H, min_runs=MIN_RUNS,
        dry_run=False, as_json=False, out=None, root=None, now=None):
    """Run the rollout checks once, record them, then judge the streak.

    Exit codes: 0 nothing drifting, 1 drift found and delivered, 3 found but
    not delivered (or `--dry-run`), 4 nothing was measured or the history could
    not be read.
    """
    out = out or sys.stdout
    spec = config.get("rollout") or {}
    fix = spec.get("fix", "<unnamed fix>")
    timeout = float(spec.get("timeout_s", 30))
    results = [rollout.check_target(t, timeout, root) for t in spec.get("targets", [])]
    measured = [r for r in results if r["state"] != NOT_FOR_ME]

    if as_json:
        out.write(json.dumps({"results": results}, indent=2) + "\n")
    else:
        out.write("fix: %s\n" % fix)
        for r in results:
            out.write("%-12s %s -- %s\n" % (r["state"], r["name"], r["detail"]))
    if not measured:
        # A run where every target opted out would otherwise add a row of
        # NOT_FOR_ME states to the history and dilute every real streak.
        out.write("nothing was measured: %d target(s) declared, all opted out or none listed\n"
                  % len(results))
        return contract.CRASHED

    try:
        record(history_path, results, now=now)
        analysis = analyse(history_path, window_h, min_runs, now=now)
    except CorruptHistory as exc:
        sys.stderr.write("verified-ops drift: history is not readable (%s) -> exit %d\n"
                         % (exc, contract.CRASHED))
        return contract.CRASHED
    if analysis["runs"] == 0:
        out.write("no runs inside the window: history holds nothing to judge\n")
        return contract.CRASHED

    if as_json:
        out.write(json.dumps(analysis, indent=2) + "\n")
    else:
        out.write("drift: %d run(s) in the last %gh, %d target(s), min %d run(s)\n"
                  % (analysis["runs"], window_h, analysis["targets"], min_runs))
        for item in analysis["drifting"]:
            out.write("DRIFTING    %s -- %s in %d consecutive run(s)\n"
                      % (item["name"], item["state"], item["streak"]))
    if not analysis["drifting"]:
        return contract.CLEAN

    text = report(fix, analysis)
    if dry_run:
        # UNDELIVERED, not FOUND: 1 means "announced", and --dry-run announces nothing.
        out.write("\n--dry-run: alert NOT delivered. It would have said:\n" + text + "\n")
        return contract.UNDELIVERED
    out.flush()
    ok, how = Alerter(config.get("alert")).deliver(text)
    if not ok:
        return contract.UNDELIVERED
    out.write("alert delivered via %s\n" % how)
    return contract.FOUND
