"""Prove a fix is applied on every target by reading a FACT on each one.

"Rolled out" is the most expensive lie in fleet ops, because three different
things get reported with the same sentence:

    delivered  -- the file/package reached the box
    applied    -- something on the box actually changed
    proven     -- a machine read the changed value back

Only the third one counts here. A target is APPLIED only if its verify command
exits 0 *and* prints an expected fact -- a value, a hash, a version, a marker
line. A verify that merely exits 0 is a report about intent, so this tool
refuses to count it: such a target comes back WEAK and keeps the rollout open.

Silence is the other trap. An offline box, a lagging box and a healthy box are
all quiet, so anything that does not answer is UNREACHABLE, never "probably
fine".

Config (JSON, see examples/verified-ops.json):

    {"rollout": {
       "fix": "cache TTL raised to 900s",
       "timeout_s": 30,
       "targets": [
         {"name": "hub",
          "verify": ["ssh", "hub", "grep -o 'ttl=[0-9]*' /etc/app.conf"],
          "expect": "ttl=900"},
         {"name": "db",
          "sql": {"db": "state/app.sqlite",
                  "query": "SELECT value FROM settings WHERE key='ttl'",
                  "expect": "900"}},   # read-only SQLite read-back, no verify command
         {"name": "laptop",
          "verify": ["cat", "/etc/app.conf"],
          "expect": "ttl=900",
          "not_for_me": "runs the cloud config, no local file"}   # explicit opt-out
       ]}}

A target with a "sql" block and no "verify" is proven by reading one database
value instead of running a command. The file is opened read-only (SQLite
"mode=ro"), the query runs, and ONLY THE FIRST COLUMN OF THE FIRST ROW is
compared, as text and exactly, with the block's "expect". No row, a NULL or a
different value is MISSING; a database that cannot be opened, a query that
fails or one still running after the target's timeout_s is UNREACHABLE; a
"sql" block without "expect", or whose query does not start with SELECT or
WITH, is WEAK (mode=ro alone would still let VACUUM INTO write a copy).
sqlite3 is imported only when such a target exists.
"""

import os
import re
import subprocess
import sys

from . import contract
from .alert import Alerter

APPLIED = "APPLIED"
MISSING = "MISSING"
UNREACHABLE = "UNREACHABLE"
WEAK = "WEAK"
NOT_FOR_ME = "NOT_FOR_ME"

_BAD = (MISSING, UNREACHABLE, WEAK)


def _check_sql(spec, out, timeout):
    """Judge a "sql" block: first column of the first row, as text, must equal expect.

    Read-only; only the first row is ever computed (the query is wrapped in
    LIMIT 1). A lock wait or query running past `timeout` seconds is aborted and
    reported UNREACHABLE. Never raises.
    """
    if not isinstance(spec, dict) or not spec.get("db") or not spec.get("query"):
        out["state"] = WEAK
        out["detail"] = "'sql' needs 'db' and 'query'"
        return out
    expect = spec.get("expect")
    if expect is None or expect == "":
        out["state"] = WEAK
        out["detail"] = "no 'expect' declared in 'sql' -- a query that runs proves nothing"
        return out
    if not re.match(r"\s*(select|with)\b", str(spec["query"]), re.IGNORECASE):
        out["state"] = WEAK
        out["detail"] = "'sql' query must start with SELECT or WITH (read-only)"
        return out
    try:
        import sqlite3  # lazy: only targets that use sql pay for it
        import time
        from pathlib import Path

        uri = Path(str(spec["db"])).resolve().as_uri() + "?mode=ro"
        deadline = time.monotonic() + timeout
        # timeout= bounds the wait for a lock; the progress handler bounds the query itself
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
        try:
            conn.execute("PRAGMA query_only = ON")
            # a non-zero return aborts the running statement ("interrupted")
            conn.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
            # LIMIT 1 at the SQL level: a later row must never be computed, so it cannot fail
            query = str(spec["query"]).strip().rstrip(";")
            row = conn.execute("SELECT * FROM (%s\n) LIMIT 1" % query).fetchone()
        finally:
            conn.close()
        if time.monotonic() > deadline:
            raise TimeoutError("answered after %gs, past timeout_s" % timeout)
    except Exception as exc:
        out["state"] = UNREACHABLE
        out["detail"] = "sql did not answer: %s" % exc
        return out
    if row is None or row[0] is None:
        out["state"] = MISSING
        out["detail"] = "query returned no value"
        return out
    got = str(row[0])
    if got != str(expect):
        out["state"] = MISSING
        out["detail"] = "read %r, expected %r" % (got, str(expect))
        return out
    out["detail"] = "read %r" % got
    return out


def check_target(target, timeout=30):
    """Run one target's verify command (or sql read-back) and judge it. Never raises."""
    name = target.get("name") or "<unnamed>"
    out = {"name": name, "state": APPLIED, "detail": ""}

    if target.get("not_for_me"):
        out["state"] = NOT_FOR_ME
        out["detail"] = str(target["not_for_me"])
        return out

    if target.get("sql") is not None and not target.get("verify"):
        return _check_sql(target["sql"], out, float(target.get("timeout_s", timeout)))

    expect = target.get("expect") or target.get("expect_regex")
    if not expect:
        # Deliberate: exit 0 alone is the verify saying "I ran", not "the fact is here".
        out["state"] = WEAK
        out["detail"] = "no 'expect' declared -- exit 0 alone proves nothing"
        return out

    cmd = target.get("verify")
    if not cmd:
        out["state"] = WEAK
        out["detail"] = "no 'verify' command declared"
        return out
    if isinstance(cmd, str):
        cmd = [cmd]
    # ${PYTHON} -> the interpreter running this check, and $VARS -> the environment.
    # Without it every portable example has to guess between python / python3 / py.
    cmd = [os.path.expandvars(str(c).replace("${PYTHON}", sys.executable)) for c in cmd]

    try:
        p = subprocess.run(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=float(target.get("timeout_s", timeout)),
        )
    except Exception as exc:
        out["state"] = UNREACHABLE
        out["detail"] = "verify did not answer: %s" % exc
        return out

    body = p.stdout.decode("utf-8", "replace")
    if p.returncode != 0:
        out["state"] = UNREACHABLE
        out["detail"] = "verify exited %d: %s" % (p.returncode, body.strip()[:200])
        return out
    rx = target.get("expect_regex")
    if rx:
        # expect is a plain substring, so "ttl=900" also matches "ttl=9000". Use
        # expect_regex when the fact has neighbours: "\\bttl=900\\b".
        if not re.search(rx, body):
            out["state"] = MISSING
            out["detail"] = "pattern %r did not match the verify output" % rx
            return out
        out["detail"] = "matched %r" % rx
        return out
    if expect not in body:
        out["state"] = MISSING
        out["detail"] = "fact %r not found in the verify output" % expect
        return out
    out["detail"] = "read %r" % expect
    return out


def report(fix, results):
    lines = []
    for r in results:
        if r["state"] in _BAD:
            lines.append("  [%s] %s -- %s" % (r["state"], r["name"], r["detail"]))
    if not lines:
        return ""
    return "verified-ops rollout: %r is NOT proven on %d target(s)\n%s" % (
        fix, len(lines), "\n".join(lines))


def run(config, dry_run=False, as_json=False, out=None):
    import json
    import sys

    out = out or sys.stdout
    spec = config.get("rollout") or {}
    fix = spec.get("fix", "<unnamed fix>")
    timeout = float(spec.get("timeout_s", 30))
    results = [check_target(t, timeout) for t in spec.get("targets", [])]
    bad = [r for r in results if r["state"] in _BAD]
    measured = [r for r in results if r["state"] != NOT_FOR_ME]

    if as_json:
        out.write(json.dumps({"fix": fix, "results": results, "bad": len(bad)}, indent=2) + "\n")
    else:
        out.write("fix: %s\n" % fix)
        for r in results:
            out.write("%-12s %s -- %s\n" % (r["state"], r["name"], r["detail"]))

    if not measured:
        out.write("nothing was proven: %d target(s) declared, all opted out or none listed\n"
                  % len(results))
        out.flush()
        return contract.CRASHED
    if not bad:
        return contract.CLEAN
    text = report(fix, results)
    if dry_run:
        out.write("\n--dry-run: alert NOT delivered. It would have said:\n" + text + "\n")
        return contract.UNDELIVERED
    out.flush()
    ok, how = Alerter(config.get("alert")).deliver(text)
    if not ok:
        return contract.UNDELIVERED
    out.write("alert delivered via %s\n" % how)
    return contract.FOUND
