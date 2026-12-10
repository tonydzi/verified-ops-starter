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
value instead of running a command. A relative "db" resolves against the config
file's directory (like freshness artifacts), so a cron job gives the same answer
from any working directory. The file is opened read-only (SQLite
"mode=ro"), the query runs, and ONLY THE FIRST COLUMN OF THE FIRST ROW is
compared, as text and exactly, with the block's "expect". No row, a NULL or a
different value is MISSING; a database that cannot be opened, a query that
fails or one still running after the target's timeout_s is UNREACHABLE; a
"sql" block without "expect", or whose query does not start with SELECT or
WITH, is WEAK (mode=ro alone would still let VACUUM INTO write a copy).
The query runs in a child process that is killed after timeout_s (plus a
start-up allowance), so even a single long SQL function cannot hang the rollout.
sqlite3 is imported only when such a target exists.
"""

import json
import os
import http.client
import re
import subprocess
import sys
import time

from . import contract
from .alert import Alerter
from .report import try_write_report

APPLIED = "APPLIED"
MISSING = "MISSING"
UNREACHABLE = "UNREACHABLE"
WEAK = "WEAK"
NOT_FOR_ME = "NOT_FOR_ME"

_BAD = (MISSING, UNREACHABLE, WEAK)


_SQL_GRACE = 1.0  # seconds a "sql" reader process gets to start, on top of timeout_s

_DETAIL_LIMIT = 200  # bytes of a read-back value shown in a message
_BODY_CAP = 1024 * 1024  # never read more than this from an http target


def _detail(value, limit=_DETAIL_LIMIT):
    """Bound a read-back value for a message.

    The full text still drives the comparison. Only the copy that reaches a
    report is shortened, because a report becomes an alert command argument and
    a huge value in the database would otherwise exceed the OS argument limit
    and stop delivery of every finding.
    """
    text = value if isinstance(value, str) else str(value)
    if len(text) <= limit:
        return text
    return "%s... (%d bytes)" % (text[:limit], len(text))


# Runs in the child process: reads job JSON on stdin, prints {"row": [first column as text]},
# {"row": null} or {"error": "..."}.
_SQL_CHILD = r"""
import json, sqlite3, sys, time
from pathlib import Path
job = json.load(sys.stdin)
try:
    deadline = time.monotonic() + job["timeout"]
    try:
        uri = Path(job["db"]).resolve().as_uri() + "?mode=ro"
    except RecursionError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise sqlite3.OperationalError(str(exc))
    conn = sqlite3.connect(uri, uri=True, timeout=job["timeout"])
    conn.execute("PRAGMA query_only = ON")
    conn.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
    # LIMIT 1 at the SQL level: a later row must never be computed, so it cannot fail
    row = conn.execute("SELECT * FROM (%s\n) LIMIT 1" % job["query"]).fetchone()
    conn.close()
    if time.monotonic() > deadline:
        raise TimeoutError("answered after %gs, past timeout_s" % job["timeout"])
    print(json.dumps({"row": None if row is None else [None if row[0] is None else str(row[0])]}))
except (sqlite3.Error, TimeoutError) as exc:
    print(json.dumps({"error": str(exc)}))
"""


class _ReaderCrash(RuntimeError):
    """The sql reader process died or broke its protocol: the checker failed, not the target."""


class _SqlReportedError(RuntimeError):
    """The reader ran and reported a database or query error (a target finding)."""


def _skip_blank(q, i):
    """Index of the first character at or after i that is not whitespace or a comment."""
    while i < len(q):
        if q[i].isspace():
            i += 1
        elif q.startswith("--", i):
            j = q.find("\n", i)
            i = len(q) if j < 0 else j + 1
        elif q.startswith("/*", i):
            j = q.find("*/", i + 2)
            i = len(q) if j < 0 else j + 2
        else:
            break
    return i


def _sql_body(query):
    """The query without a trailing ';' (and any comment after it), so it can be wrapped.

    Quotes and comments are skipped, so a ';' inside a string is left alone. A ';' followed
    by a second statement is also left alone; SQLite then refuses it.
    """
    q = query.strip()
    i = 0
    while i < len(q):
        c = q[i]
        if c in "'\"`[":
            end = "]" if c == "[" else c
            j = q.find(end, i + 1)
            while c != "[" and j >= 0 and q.startswith(c, j + 1):  # doubled quote escapes
                j = q.find(c, j + 2)
            i = len(q) if j < 0 else j + 1
        elif q.startswith("--", i) or q.startswith("/*", i):
            i = _skip_blank(q, i)
        elif c == ";":
            return q[:i] if _skip_blank(q, i + 1) >= len(q) else q
        else:
            i += 1
    return q


def _check_sql(spec, out, timeout, root=None):
    """Judge a "sql" block: first column of the first row, as text, must equal expect.

    Read-only; only the first row is ever computed (the query is wrapped in
    LIMIT 1). A lock wait or query running past `timeout` seconds is aborted and
    reported UNREACHABLE (the reader process is killed). A database or query error
    that the reader reports is UNREACHABLE too. A relative "db" resolves against `root`
    (the config file's directory) when one is given. Raises _ReaderCrash when the
    reader process cannot be started (the OS refuses the spawn) or itself dies (it exits
    non-zero, or prints no JSON answer): that is the checker crashing, so it reaches
    `contract.guard` and exits 4. Any other parent-side failure while reading the answer
    (a decode error, `MemoryError` on a huge value) is a crash for the same reason: only
    a timeout or an error the reader itself reports is a finding about the target.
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
        # The query runs in a child process: SQLite's progress handler cannot interrupt a
        # single long native function (replace(), printf() ...), but the parent can kill the
        # child. `_SQL_GRACE` is extra time for the child to start before the kill.
        db = str(spec["db"])
        if root and not os.path.isabs(db):
            db = os.path.join(root, db)
        job = json.dumps({"db": db, "query": _sql_body(str(spec["query"])),
                          "timeout": timeout})
        try:
            proc = subprocess.run([sys.executable, "-c", _SQL_CHILD], input=job, text=True,
                                  capture_output=True, timeout=timeout + _SQL_GRACE)
        except subprocess.TimeoutExpired:
            raise TimeoutError("no answer within timeout_s (%gs)" % timeout)
        except OSError as exc:  # our own interpreter could not be started: the checker failed
            raise _ReaderCrash("sql reader could not start: %s" % exc)
        try:
            reply = json.loads(proc.stdout)
        except ValueError:
            reply = None
        if proc.returncode != 0 or not isinstance(reply, dict) or not ("row" in reply or "error" in reply):
            raise _ReaderCrash("sql reader failed (exit %s): %s"
                               % (proc.returncode, proc.stderr.strip()[-200:] or "no answer"))
        if "error" in reply:
            raise _SqlReportedError(reply["error"])
        row = reply["row"]
    except _ReaderCrash:
        raise
    except (TimeoutError, _SqlReportedError) as exc:
        out["state"] = UNREACHABLE
        out["detail"] = "sql did not answer: %s" % _detail(exc)
        return out
    if row is None or row[0] is None:
        out["state"] = MISSING
        out["detail"] = "query returned no value"
        return out
    got = str(row[0])
    if got != str(expect):
        out["state"] = MISSING
        out["detail"] = "read %r, expected %r" % (_detail(got), _detail(str(expect)))
        return out
    out["detail"] = "read %r" % _detail(got)
    return out


def _read_http_body(resp, deadline, limit):
    """Read at most `_BODY_CAP` bytes, and stop at the wall-clock deadline.

    The socket timeout passed to `urlopen` covers one read, not the whole
    response: a server that trickles bytes faster than that would hold the run
    open indefinitely. Returns (text, truncated); `truncated` means the read
    stopped at the cap, not at the end of the body.
    """
    chunks = []
    total = 0
    # read1() returns after one underlying read, so the deadline is checked
    # between bytes rather than between buffer-sized blocks.
    read = getattr(resp, "read1", None) or resp.read
    while total < _BODY_CAP:
        if time.monotonic() > deadline:
            raise TimeoutError("no complete answer within %gs" % limit)
        chunk = read(min(65536, _BODY_CAP - total))
        if not chunk:
            remaining = getattr(resp, "length", None)
            if remaining:
                # The peer closed before Content-Length was satisfied.
                raise http.client.IncompleteRead(b"".join(chunks), remaining)
            return b"".join(chunks).decode("utf-8", "replace"), False
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks).decode("utf-8", "replace"), True


def _check_http(spec, out, timeout):
    """Read one URL and judge the body, not the fact that it answered.

    A 2xx is the server saying "I am here", which is exactly the self-report this
    kit exists to distrust. `expect` (or `expect_regex`) must appear in the body,
    and the status must be the declared one. A wrong status or a body without the
    fact is MISSING; a connection that fails or times out is UNREACHABLE.
    """
    import urllib.error
    import urllib.request

    if not isinstance(spec, dict):
        out["state"] = WEAK
        out["detail"] = "http must be an object with url and expect"
        return out
    url = spec.get("url")
    if not url:
        out["state"] = WEAK
        out["detail"] = "http has no url"
        return out
    expect = spec.get("expect") or spec.get("expect_regex")
    if not expect:
        out["state"] = WEAK
        out["detail"] = "no 'expect' declared -- a 2xx alone proves nothing"
        return out
    want_status = int(spec.get("expect_status", 200))
    limit = float(spec.get("timeout_s", timeout))
    deadline = time.monotonic() + limit
    request = urllib.request.Request(str(url), headers={"User-Agent": "verified-ops-rollout"})
    truncated = False
    try:
        with urllib.request.urlopen(request, timeout=limit) as resp:
            status = int(resp.getcode() or 0)
            body, truncated = _read_http_body(resp, deadline, limit)
    except urllib.error.HTTPError as exc:
        # An error response still carries a status. Judge it below, so a 500 is
        # reported as a wrong status rather than as an unreachable host.
        status = int(exc.code or 0)
        try:
            body, truncated = _read_http_body(exc, deadline, limit)
        except Exception:
            body, truncated = "", False
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError,
            OSError, ValueError) as exc:
        # IncompleteRead is an HTTPException, and a body cut short by a proxy is
        # a target finding (UNREACHABLE), not a crash that stops the other targets.
        out["state"] = UNREACHABLE
        out["detail"] = "http did not answer: %s" % _detail(exc)
        return out
    if status != want_status:
        out["state"] = MISSING
        out["detail"] = "read status %d, expected %d" % (status, want_status)
        return out
    rx = spec.get("expect_regex")
    if rx:
        if not re.search(rx, body):
            out["state"] = MISSING
            out["detail"] = "pattern %r did not match the response body" % rx
            return out
        if truncated:
            # A regex can match the artificial end of a cut body: "\\bttl=900\\b"
            # matches a prefix of "ttl=9000" when the cap lands there. That is
            # not proof, so a truncated body cannot carry a regex finding.
            out["state"] = MISSING
            out["detail"] = ("pattern %r matched, but the body was cut at %d bytes: "
                             "a match at the cut is not proof" % (rx, _BODY_CAP))
            return out
        out["detail"] = "read status %d, matched %r" % (status, rx)
        return out
    if expect not in body:
        out["state"] = MISSING
        out["detail"] = "status %d, but %r is not in the response body%s" % (
            status, expect, " (read stopped at %d bytes)" % _BODY_CAP if truncated else "")
        return out
    out["detail"] = "read status %d and %r" % (status, expect)
    return out


def check_target(target, timeout=30, root=None):
    """Run one target's verify command (or sql read-back) and judge it.

    Never raises for a target's own failure; a crash of the sql reader process
    propagates (see _check_sql).
    """
    name = target.get("name") or "<unnamed>"
    out = {"name": name, "state": APPLIED, "detail": ""}

    if target.get("not_for_me"):
        out["state"] = NOT_FOR_ME
        out["detail"] = str(target["not_for_me"])
        return out

    if target.get("sql") is not None and not target.get("verify"):
        return _check_sql(target["sql"], out, float(target.get("timeout_s", timeout)), root)

    if target.get("http") is not None and not target.get("verify"):
        return _check_http(target["http"], out, float(target.get("timeout_s", timeout)))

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
    except (subprocess.TimeoutExpired, OSError) as exc:
        # The command could not be run or did not answer: a finding about the target,
        # the same way the sql reader treats a timeout. Anything else here is the
        # checker itself failing, so it propagates to contract.guard (exit 4).
        out["state"] = UNREACHABLE
        out["detail"] = "verify did not answer: %s" % _detail(exc)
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


def run(config, dry_run=False, as_json=False, out=None, root=None, report_path=None):
    """Check every target in `config`. Returns an exit code from the contract.

    With `report_path`, the same results are written as one self-contained HTML
    file before any alert is delivered -- first as UNDELIVERED, then promoted to
    FOUND only after delivery returns success. A run killed while the alert is
    still waiting therefore leaves a page that does not claim a delivery it never
    finished.
    """
    import json
    import sys

    out = out or sys.stdout
    spec = config.get("rollout") or {}
    fix = spec.get("fix", "<unnamed fix>")
    timeout = float(spec.get("timeout_s", 30))
    results = [check_target(t, timeout, root) for t in spec.get("targets", [])]
    bad = [r for r in results if r["state"] in _BAD]
    measured = [r for r in results if r["state"] != NOT_FOR_ME]

    if as_json:
        out.write(json.dumps({"fix": fix, "results": results, "bad": len(bad)}, indent=2) + "\n")
    else:
        out.write("fix: %s\n" % fix)
        for r in results:
            out.write("%-12s %s -- %s\n" % (r["state"], r["name"], r["detail"]))

    if not measured:
        if report_path:
            try_write_report(report_path, fix, results, contract.CRASHED)
        out.write("nothing was proven: %d target(s) declared, all opted out or none listed\n"
                  % len(results))
        out.flush()
        return contract.CRASHED
    if not bad:
        if report_path:
            try_write_report(report_path, fix, results, contract.CLEAN)
        return contract.CLEAN
    text = report(fix, results)
    if dry_run:
        if report_path:
            try_write_report(report_path, fix, results, contract.UNDELIVERED)
        out.write("\n--dry-run: alert NOT delivered. It would have said:\n" + text + "\n")
        return contract.UNDELIVERED
    if report_path:
        # Provisional: only a completed delivery may be reported as FOUND. An
        # interrupted run (SIGINT, power loss) leaves this truthful page behind.
        try_write_report(report_path, fix, results, contract.UNDELIVERED)
    out.flush()
    ok, how = Alerter(config.get("alert")).deliver(text)
    if not ok:
        return contract.UNDELIVERED
    if report_path:
        # Promote only now: reaching this line means the alert was delivered.
        try_write_report(report_path, fix, results, contract.FOUND)
    out.write("alert delivered via %s\n" % how)
    return contract.FOUND
