#!/usr/bin/env python3
"""Self-test: every check in this kit must be broken by a mutant.

The rule this repo lives by: a check with no mutant that makes it fail measures
nothing. So each test below does not just assert the happy path -- it plants the
exact failure the check exists to catch (a backdated file, an empty rewrite, a
verify that only exits 0, a job that no-ops, a checker that crashes) and demands
the right state AND the right exit code.

Runs the real CLI as a subprocess, so the exit codes tested are the ones your
scheduler will see, not what the library returns in-process.

    python selftest.py        # 0 = all green, 1 = something failed
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
FAILS = []
TOTAL = [0]


def ck(name, ok, detail=""):
    TOTAL[0] += 1
    print(("OK   " if ok else "FAIL ") + name + (("  -- " + detail) if detail else ""))
    if not ok:
        FAILS.append(name)


def cli(args, cwd=None):
    """Run the CLI, return (exit code, stdout+stderr)."""
    p = subprocess.run([PY, "-m", "verified_ops"] + args, cwd=cwd or HERE,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       env=dict(os.environ, PYTHONPATH=HERE))
    return p.returncode, p.stdout.decode("utf-8", "replace")


def write(path, body="payload\n", age_h=0.0):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    if age_h:
        old = time.time() - age_h * 3600
        os.utime(path, (old, old))
    return path


def cfg(tmp, obj):
    p = os.path.join(tmp, "verified-ops.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    return p


# --------------------------------------------------------------- freshness ---
def test_freshness():
    with tempfile.TemporaryDirectory() as tmp:
        art = write(os.path.join(tmp, "export.json"), '{"rows": 3}\n')
        c = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json",
                                     "max_age_h": 26, "min_bytes": 1, "contains": '"rows"'}]})
        rc, out = cli(["freshness", "--config", c])
        ck("freshness: fresh artifact -> CLEAN(0)", rc == 0 and "FRESH" in out, "rc=%d" % rc)

        # MUTANT 1: same job, same exit 0, but the artifact stopped moving.
        os.utime(art, (time.time() - 40 * 3600,) * 2)
        rc, out = cli(["freshness", "--config", c])
        ck("freshness: stale artifact -> FOUND(1)", rc == 1 and "STALE" in out, "rc=%d" % rc)

        # MUTANT 2: the artifact is gone entirely.
        os.remove(art)
        rc, out = cli(["freshness", "--config", c])
        ck("freshness: missing artifact -> FOUND(1)", rc == 1 and "MISSING" in out, "rc=%d" % rc)

        # only_if_exists: absence is a declared non-event, not an alarm -- as long as
        # something else was actually measured (see test_nothing_measured).
        write(os.path.join(tmp, "export.json"), '{"rows": 1}\n')
        c2 = cfg(tmp, {"artifacts": [
            {"name": "export", "path": "export.json", "max_age_h": 26},
            {"name": "opt", "path": "nope.json", "max_age_h": 1, "only_if_exists": True}]})
        rc, out = cli(["freshness", "--config", c2])
        ck("freshness: only_if_exists -> SKIPPED, CLEAN(0)",
           rc == 0 and "SKIPPED" in out and "FRESH" in out, "rc=%d" % rc)

        # MUTANT 3: fresh, but the job wrote an empty file (a very common quiet failure).
        write(os.path.join(tmp, "export.json"), "")
        c3 = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json",
                                      "max_age_h": 26, "min_bytes": 1}]})
        rc, out = cli(["freshness", "--config", c3])
        ck("freshness: fresh but empty -> FOUND(1)", rc == 1 and "EMPTY" in out, "rc=%d" % rc)

        # MUTANT 4: fresh, non-empty, but the body marker is gone (200-with-wrong-body class).
        write(os.path.join(tmp, "export.json"), "an error page, served with a smile\n")
        c4 = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json",
                                      "max_age_h": 26, "contains": '"rows"'}]})
        rc, out = cli(["freshness", "--config", c4])
        ck("freshness: marker missing -> FOUND(1)", rc == 1 and "NO_MARKER" in out, "rc=%d" % rc)


def test_nothing_measured():
    """MUTANT 14 (Codex T3 #1): a config that measures nothing must never report CLEAN."""
    with tempfile.TemporaryDirectory() as tmp:
        rc, out = cli(["freshness", "--config", cfg(tmp, {"artifacts": []})])
        ck("freshness: no artifacts declared -> CRASHED(4)", rc == 4, "rc=%d" % rc)
        # typo in the key: the config parses, declares nothing, and used to exit 0
        rc, out = cli(["freshness", "--config", cfg(tmp, {"artefacts": [{"name": "x"}]})])
        ck("freshness: misspelled key -> CRASHED(4), never 0", rc == 4, "rc=%d" % rc)
        # everything optional and absent = nothing measured, however cheerful the config looks
        rc, out = cli(["freshness", "--config", cfg(tmp, {"artifacts": [
            {"name": "opt", "path": "nope.json", "max_age_h": 1, "only_if_exists": True}]})])
        ck("freshness: all rows skipped -> CRASHED(4)", rc == 4, "rc=%d" % rc)


def test_grok_round():
    """MUTANTS 16-19: the holes the second external reviewer (Grok) opened after the first fix."""
    with tempfile.TemporaryDirectory() as tmp:
        # 16: a DIRECTORY where the artifact should be -- has an mtime, has a size, no body.
        os.mkdir(os.path.join(tmp, "export.json"))
        c = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json", "max_age_h": 26}]})
        rc, out = cli(["freshness", "--config", c])
        ck("freshness: directory in place of the artifact -> not FRESH",
           rc == 1 and "UNREADABLE" in out, "rc=%d" % rc)

        # 17: a hung job. Without a timeout the wrapper waits forever and the scheduler
        # shows "still running", which is the quietest failure there is.
        art = os.path.join(tmp, "out.json")
        rc, out = cli(["wrap", "--artifact", art, "--config", os.path.join(tmp, "none.json"),
                       "--timeout-s", "1", "--", PY, "-c", "import time;time.sleep(30)"])
        ck("wrap: hung job killed and announced -> FOUND(1)", rc == 1 and "hung" in out,
           "rc=%d" % rc)

        # 18: substring expect matches a longer neighbour; expect_regex must not.
        base = {"rollout": {"fix": "ttl", "targets": [
            {"name": "loose", "verify": [PY, "-c", "print('ttl=9000')"], "expect": "ttl=900"}]}}
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: substring expect is documented-loose (ttl=9000 matches)",
           rc == 0 and "APPLIED" in out, "rc=%d" % rc)
        base["rollout"]["targets"] = [{"name": "tight", "verify": [PY, "-c", "print('ttl=9000')"],
                                       "expect_regex": r"\bttl=900\b"}]
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: expect_regex rejects the neighbour -> FOUND(1)",
           rc == 1 and "MISSING" in out, "rc=%d" % rc)

        # 19: a bare invocation checked nothing, and used to say so with exit 0.
        rc, out = cli([])
        ck("cli: no subcommand -> CRASHED(4), never 0", rc == 4, "rc=%d" % rc)


def test_freshness_glob_decoy():
    with tempfile.TemporaryDirectory() as tmp:
        os.mkdir(os.path.join(tmp, "out"))
        write(os.path.join(tmp, "out", "dump-2020-01-01.json"), "old\n", age_h=100)
        write(os.path.join(tmp, "out", "dump-2020-01-02.json"), "new\n")
        c = cfg(tmp, {"artifacts": [{"name": "dumps", "newest_glob": "out/dump-*.json",
                                     "max_age_h": 26}]})
        rc, out = cli(["freshness", "--config", c])
        ck("freshness: newest_glob measures the newest match", rc == 0 and "matched 2" in out,
           "rc=%d out=%s" % (rc, out.strip()[:80]))
        # MUTANT 5: a wide mask lets a decoy hide a stall -- the tool must NAME the file it read.
        ck("freshness: names the file it measured", "dump-2020-01-02.json" in out)


def test_alert_rail():
    with tempfile.TemporaryDirectory() as tmp:
        write(os.path.join(tmp, "export.json"), "x\n", age_h=99)
        sentinel = os.path.join(tmp, "delivered.txt")
        good = [PY, "-c", "import sys;open(%r,'w').write('sent')" % sentinel]
        c = cfg(tmp, {"artifacts": [{"name": "e", "path": "export.json", "max_age_h": 1}],
                      "alert": {"command": good}})
        rc, _ = cli(["freshness", "--config", c])
        ck("alert: delivered -> FOUND(1)", rc == 1 and os.path.exists(sentinel), "rc=%d" % rc)

        # MUTANT 6: the alert rail is dead. A found problem that nobody heard is NOT a 1.
        os.remove(sentinel)
        bad = [PY, "-c", "import sys;sys.exit(7)"]
        c = cfg(tmp, {"artifacts": [{"name": "e", "path": "export.json", "max_age_h": 1}],
                      "alert": {"command": bad}})
        rc, out = cli(["freshness", "--config", c])
        ck("alert: undeliverable -> UNDELIVERED(3), not 1", rc == 3, "rc=%d" % rc)
        ck("alert: undelivered finding still printed", "STALE" in out)

        # --dry-run must never touch the rail.
        c = cfg(tmp, {"artifacts": [{"name": "e", "path": "export.json", "max_age_h": 1}],
                      "alert": {"command": good}})
        rc, out = cli(["freshness", "--config", c, "--dry-run"])
        ck("alert: --dry-run delivers nothing -> UNDELIVERED(3)",
           rc == 3 and not os.path.exists(sentinel), "rc=%d" % rc)


# ----------------------------------------------------------------- rollout ---
def test_rollout():
    with tempfile.TemporaryDirectory() as tmp:
        conf = write(os.path.join(tmp, "app.conf"), "ttl=900\n")
        base = {"rollout": {"fix": "ttl raised to 900", "targets": []}}

        base["rollout"]["targets"] = [{"name": "hub", "verify": [PY, "-c",
                                       "print(open(%r).read())" % conf], "expect": "ttl=900"}]
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: fact read back -> CLEAN(0)", rc == 0 and "APPLIED" in out, "rc=%d" % rc)

        # MUTANT 7: the box was reached, the fix is simply not there.
        write(conf, "ttl=60\n")
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: fact absent -> FOUND(1)", rc == 1 and "MISSING" in out, "rc=%d" % rc)

        # MUTANT 8: the box does not answer. Silence must never read as applied.
        base["rollout"]["targets"] = [{"name": "offline", "verify": [PY, "-c", "import sys;sys.exit(9)"],
                                       "expect": "ttl=900"}]
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: unreachable -> FOUND(1)", rc == 1 and "UNREACHABLE" in out, "rc=%d" % rc)

        # MUTANT 9: the whole point -- a verify that only exits 0 proves nothing.
        base["rollout"]["targets"] = [{"name": "lazy", "verify": [PY, "-c", "pass"]}]
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: exit-0-only verify -> WEAK, FOUND(1)", rc == 1 and "WEAK" in out, "rc=%d" % rc)

        # ${PYTHON} keeps portable examples off the python/python3/py guessing game.
        base["rollout"]["targets"] = [{"name": "portable", "verify": ["${PYTHON}", "-c",
                                       "print('ttl=900')"], "expect": "ttl=900"}]
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: ${PYTHON} expands to this interpreter", rc == 0 and "APPLIED" in out,
           "rc=%d" % rc)

        # An explicit opt-out is an answer, so it does not hold the rollout open -- as long
        # as at least one target actually proved something.
        base["rollout"]["targets"] = [
            {"name": "hub", "verify": ["${PYTHON}", "-c", "print('ttl=900')"], "expect": "ttl=900"},
            {"name": "cloud", "not_for_me": "no local config"}]
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: not_for_me beside a proof -> CLEAN(0)",
           rc == 0 and "NOT_FOR_ME" in out and "APPLIED" in out, "rc=%d" % rc)

        # MUTANT 12 (Codex T3 #1): every target opted out -> nothing was proven. Not green.
        base["rollout"]["targets"] = [{"name": "cloud", "not_for_me": "no local config"}]
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        ck("rollout: only opt-outs -> CRASHED(4), never 0", rc == 4, "rc=%d" % rc)

        # MUTANT 13: an empty target list is a config that checks nothing.
        rc, out = cli(["rollout", "--config", cfg(tmp, {"rollout": {"fix": "x", "targets": []}})])
        ck("rollout: no targets -> CRASHED(4)", rc == 4, "rc=%d" % rc)


# -------------------------------------------------------------- rollout sql ---
def test_rollout_sql():
    import sqlite3
    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "app.sqlite")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE settings (key TEXT, value TEXT)")
        con.execute("INSERT INTO settings VALUES ('ttl', '900')")
        con.commit()
        con.close()
        q = "SELECT value FROM settings WHERE key='ttl'"
        base = {"rollout": {"fix": "ttl raised to 900", "targets": []}}

        def run(sql, **extra):
            t = {"name": "db", "sql": sql}
            t.update(extra)
            base["rollout"]["targets"] = [t]
            return cli(["rollout", "--config", cfg(tmp, base)])

        rc, out = run({"db": db, "query": q, "expect": "900"})
        ck("rollout sql: value present -> APPLIED, CLEAN(0)", rc == 0 and "APPLIED" in out,
           "rc=%d" % rc)

        # MUTANT 14: the row holds the wrong value. A comparison that always passes dies here.
        rc, out = run({"db": db, "query": q, "expect": "60"})
        ck("rollout sql: wrong value -> MISSING, FOUND(1)", rc == 1 and "MISSING" in out,
           "rc=%d" % rc)

        # MUTANT 15: the neighbour. "90" must not match "900" (exact, not substring).
        rc, out = run({"db": db, "query": q, "expect": "90"})
        ck("rollout sql: expect is exact, not a substring -> MISSING", rc == 1 and "MISSING" in out,
           "rc=%d" % rc)

        # MUTANT 16: the query finds no row at all.
        rc, out = run({"db": db, "query": "SELECT value FROM settings WHERE key='nope'",
                       "expect": "900"})
        ck("rollout sql: no row -> MISSING, FOUND(1)", rc == 1 and "MISSING" in out, "rc=%d" % rc)

        # MUTANT 17: the table is gone (a migration never ran). Silence is not success.
        rc, out = run({"db": db, "query": "SELECT value FROM gone", "expect": "900"})
        ck("rollout sql: missing table -> UNREACHABLE, FOUND(1)",
           rc == 1 and "UNREACHABLE" in out, "rc=%d" % rc)

        # MUTANT 18: the database file does not exist. Read-only open must not create it.
        ghost = os.path.join(tmp, "ghost.sqlite")
        rc, out = run({"db": ghost, "query": q, "expect": "900"})
        ck("rollout sql: absent database -> UNREACHABLE, not created",
           rc == 1 and "UNREACHABLE" in out and not os.path.exists(ghost), "rc=%d" % rc)

        # MUTANT 19: sql without expect proves nothing, same as an exit-0-only verify.
        rc, out = run({"db": db, "query": q})
        ck("rollout sql: no expect -> WEAK, FOUND(1)", rc == 1 and "WEAK" in out, "rc=%d" % rc)

        # MUTANT 20: a destructive statement is refused before it runs (WEAK) and the file
        # is byte-identical afterwards.
        def untouched(sql, state, name, **extra):
            with open(db, "rb") as fh:
                before = fh.read()
            rc, out = run(sql, **extra)
            with open(db, "rb") as fh:
                after = fh.read()
            ck(name, before == after and rc == 1 and state in out, "rc=%d" % rc)

        untouched({"db": db, "query": "DELETE FROM settings", "expect": "900"}, "WEAK",
                  "rollout sql: DELETE refused, file unchanged -> WEAK")

        # MUTANT 21: a WITH ... DELETE passes the keyword gate. What stops it here is the
        # `SELECT * FROM (...) LIMIT 1` wrapper in rollout.py: the wrapped text is a syntax
        # error, so it never runs. mode=ro and query_only are a second layer this case does
        # not reach.
        untouched({"db": db, "query": "WITH t AS (SELECT 1) DELETE FROM settings",
                   "expect": "900"}, "UNREACHABLE",
                  "rollout sql: WITH...DELETE cannot change the file -> UNREACHABLE")

        # MUTANT 22: mode=ro does not stop VACUUM INTO from writing a copy of the database.
        copy = os.path.join(tmp, "copy.sqlite")
        rc, out = run({"db": db, "query": "VACUUM INTO '%s'" % copy.replace("'", "''"),
                       "expect": "900"})
        ck("rollout sql: VACUUM INTO refused, no copy written -> WEAK",
           rc == 1 and "WEAK" in out and not os.path.exists(copy), "rc=%d" % rc)

        # MUTANT 23: a query that never ends must hit the target's timeout_s, not hang the
        # whole rollout.
        runaway = ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
                   "SELECT count(*) FROM c")
        base["rollout"]["targets"] = [{"name": "db", "timeout_s": 0.3,
                                       "sql": {"db": db, "query": runaway, "expect": "1"}}]
        t0 = time.time()
        try:
            p = subprocess.run([PY, "-m", "verified_ops", "rollout", "--config", cfg(tmp, base)],
                               cwd=HERE, env=dict(os.environ, PYTHONPATH=HERE), timeout=30,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            rc, out = p.returncode, p.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            rc, out = -1, "hung"
        ck("rollout sql: runaway query hits timeout_s -> UNREACHABLE, FOUND(1)",
           rc == 1 and "UNREACHABLE" in out and time.time() - t0 < 20,
           "rc=%d %.1fs" % (rc, time.time() - t0))

        # MUTANT 24: only the first row is read. A later row that cannot even be computed
        # (abs of the smallest integer overflows) must not turn good evidence into UNREACHABLE.
        db2 = os.path.join(tmp, "readings.sqlite")
        con = sqlite3.connect(db2)
        con.execute("CREATE TABLE readings (v INTEGER)")
        con.executemany("INSERT INTO readings VALUES (?)", [(900,), (-9223372036854775808,)])
        con.commit()
        con.close()
        rc, out = run({"db": db2, "query": "SELECT abs(v) FROM readings ORDER BY rowid",
                       "expect": "900"})
        ck("rollout sql: only the first row is computed -> APPLIED", rc == 0 and "APPLIED" in out,
           "rc=%d" % rc)

        # MUTANT 26: a huge value in the database must not stop delivery. The report
        # becomes an alert command argument, so only a bounded copy may reach it while
        # the comparison still sees the whole value.
        con = sqlite3.connect(db2)
        con.execute("INSERT INTO readings VALUES (?)", ("x" * 200000,))
        con.commit()
        con.close()
        sentinel = os.path.join(tmp, "huge-delivered.txt")
        huge = {"rollout": {"fix": "huge value", "targets": [
                    {"name": "db", "sql": {"db": db2, "query": "SELECT v FROM readings WHERE rowid = 3",
                                           "expect": "small"}}]},
                "alert": {"command": [PY, "-c",
                          "import sys;open(%r,'w').write(str(len(sys.stdin.read())))" % sentinel]}}
        rc, out = cli(["rollout", "--config", cfg(tmp, huge)])
        ck("rollout sql: huge value still delivers the finding",
           rc == 1 and os.path.exists(sentinel), "rc=%d" % rc)
        ck("rollout sql: huge value is bounded in the report",
           "(200000 bytes)" in out, out.strip()[:120])

        # MUTANT 25: another process holds a lock. The wait must follow timeout_s, not
        # SQLite's own 5 s default.
        locker = sqlite3.connect(db2, isolation_level=None)
        locker.execute("BEGIN EXCLUSIVE")
        base["rollout"]["targets"] = [{"name": "db", "timeout_s": 0.3,
                                       "sql": {"db": db2, "query": "SELECT count(*) FROM readings",
                                               "expect": "2"}}]
        t0 = time.time()
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        waited = time.time() - t0
        locker.execute("ROLLBACK")
        locker.close()
        ck("rollout sql: locked database waits timeout_s, not 5 s -> UNREACHABLE",
           rc == 1 and "UNREACHABLE" in out and waited < 3, "rc=%d %.1fs" % (rc, waited))

        # MUTANT 26: one native SQL function that runs for ages never reaches the progress
        # handler, so timeout_s has to be enforced from outside the query.
        slow = ("SELECT length(replace(printf('%.*c',10000000,'a'),"
                "printf('%.*c',50000,'a')||'b','x'))")
        base["rollout"]["targets"] = [{"name": "db", "timeout_s": 0.3,
                                       "sql": {"db": db, "query": slow, "expect": "10000000"}}]
        t0 = time.time()
        rc, out = cli(["rollout", "--config", cfg(tmp, base)])
        waited = time.time() - t0
        ck("rollout sql: one slow native function hits timeout_s -> UNREACHABLE",
           rc == 1 and "UNREACHABLE" in out and waited < 5, "rc=%d %.1fs" % (rc, waited))

        # MUTANT 27: a ';' followed by a comment is still just a terminator.
        for tail in ("; -- read back TTL", ";\n/* done */", " ; "):
            rc, out = run({"db": db, "query": q + tail, "expect": "900"})
            ck("rollout sql: terminator before %r -> APPLIED" % tail.strip(),
               rc == 0 and "APPLIED" in out, "rc=%d" % rc)
        rc, out = run({"db": db, "query": "SELECT 'a;b' || value FROM settings; -- x",
                       "expect": "a;b900"})
        ck("rollout sql: ';' inside a string is kept -> APPLIED", rc == 0 and "APPLIED" in out,
           "rc=%d" % rc)

        con = sqlite3.connect(db)
        n = con.execute("SELECT count(*) FROM settings").fetchone()[0]
        con.close()
        ck("rollout sql: row still there after the DELETE attempt", n == 1, "rows=%d" % n)

        # MUTANT 28: a reader that dies before it prints JSON (here: no usable sqlite3 module)
        # is the checker crashing. It must not be filed as a finding about the target.
        broken = os.path.join(tmp, "broken")
        os.mkdir(broken)
        with open(os.path.join(broken, "sqlite3.py"), "w") as fh:
            fh.write("raise ImportError('no _sqlite3 here')\n")
        base["rollout"]["targets"] = [{"name": "db", "sql": {"db": db, "query": q, "expect": "900"}}]
        p = subprocess.run([PY, "-m", "verified_ops", "rollout", "--config", cfg(tmp, base)],
                           cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=dict(os.environ, PYTHONPATH=HERE + os.pathsep + broken))
        out = p.stdout.decode("utf-8", "replace")
        ck("rollout sql: reader dies before answering -> CRASHED(4), not UNREACHABLE",
           p.returncode == 4 and "UNREACHABLE" not in out, "rc=%d" % p.returncode)

        # MUTANT 29: the reader cannot even be started (here: spawn raises EMFILE). The program
        # being spawned is our own interpreter, so this is the checker failing: exit 4.
        launcher = ("import errno, subprocess, sys\n"
                    "real = subprocess.run\n"
                    "def run(*a, **k):\n"
                    "    if a and a[0][:1] == [sys.executable] and '-c' in a[0]:\n"
                    "        raise OSError(errno.EMFILE, 'Too many open files')\n"
                    "    return real(*a, **k)\n"
                    "subprocess.run = run\n"
                    "from verified_ops.cli import entry\n"
                    "sys.argv = ['verified-ops', 'rollout', '--config', sys.argv[1]]\n"
                    "entry()\n")
        p = subprocess.run([PY, "-c", launcher, cfg(tmp, base)], cwd=HERE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=dict(os.environ, PYTHONPATH=HERE))
        out = p.stdout.decode("utf-8", "replace")
        ck("rollout sql: reader cannot be started -> CRASHED(4), not UNREACHABLE",
           p.returncode == 4 and "UNREACHABLE" not in out, "rc=%d" % p.returncode)

        # MUTANT 30: a relative "db" resolves against the config file's directory, not the
        # working directory, so a cron job answers the same from anywhere.
        conf_dir = os.path.join(tmp, "cfgdir")
        os.makedirs(os.path.join(conf_dir, "state"))
        rel_db = os.path.join(conf_dir, "state", "app.sqlite")
        con = sqlite3.connect(rel_db)
        con.execute("CREATE TABLE settings (key TEXT, value TEXT)")
        con.execute("INSERT INTO settings VALUES ('ttl', '900')")
        con.commit()
        con.close()
        rel = {"rollout": {"fix": "ttl raised to 900", "targets": [
            {"name": "db", "sql": {"db": "state/app.sqlite", "query": q, "expect": "900"}}]}}
        rel_cfg = cfg(conf_dir, rel)
        elsewhere = os.path.join(tmp, "elsewhere")
        os.mkdir(elsewhere)
        rc, out = cli(["rollout", "--config", rel_cfg], cwd=elsewhere)
        ck("rollout sql: relative db resolves against the config dir, from another cwd -> APPLIED",
           rc == 0 and "APPLIED" in out, "rc=%d" % rc)

        # MUTANT 31: a Python bug inside the reader (not a database error) must not be
        # swallowed as {"error": ...} and reported UNREACHABLE. It should crash the
        # reader with a non-zero exit, which becomes exit 4.
        import verified_ops.rollout as rollout
        crash_child = (
            "import json\n"
            "_real_dumps = json.dumps\n"
            "def _boom(obj, *a, **k):\n"
            "    if 'row' in obj:\n"
            "        raise MemoryError('forced')\n"
            "    return _real_dumps(obj, *a, **k)\n"
            "json.dumps = _boom\n"
        ) + rollout._SQL_CHILD
        launcher = (
            "import sys\n"
            "import verified_ops.rollout as r\n"
            "r._SQL_CHILD = sys.argv[2]\n"
            "from verified_ops.cli import entry\n"
            "sys.argv = ['verified-ops', 'rollout', '--config', sys.argv[1]]\n"
            "entry()\n"
        )
        p = subprocess.run([PY, "-c", launcher, cfg(tmp, base), crash_child], cwd=HERE,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env=dict(os.environ, PYTHONPATH=HERE))
        out = p.stdout.decode("utf-8", "replace")
        ck("rollout sql: reader-side MemoryError -> CRASHED(4), not UNREACHABLE",
           p.returncode == 4 and "UNREACHABLE" not in out, "rc=%d out=%s" % (p.returncode, out[-400:]))

        # MUTANT 32: a database-path resolution failure (e.g. a symlink loop) is a target
        # finding (UNREACHABLE), not a checker crash (4), so remaining targets still run
        # and the alert rail delivers.
        loop_a = os.path.join(tmp, "loop_a.sqlite")
        loop_b = os.path.join(tmp, "loop_b.sqlite")
        alert_file = os.path.join(tmp, "loop_alert.txt")
        alert_cmd = [PY, "-c", "import sys;open(%r,'w').write(sys.stdin.read())" % alert_file]
        two_targets = {
            "rollout": {
                "fix": "ttl raised to 900",
                "targets": [
                    {"name": "loop_db", "sql": {"db": loop_a, "query": q, "expect": "900"}},
                    {"name": "good_db", "sql": {"db": db, "query": q, "expect": "900"}},
                ],
            },
            "alert": {"command": alert_cmd},
        }
        try:
            os.symlink(loop_b, loop_a)
            os.symlink(loop_a, loop_b)
            can_symlink = True
        except OSError:
            can_symlink = False
        if can_symlink:
            rc, out = cli(["rollout", "--config", cfg(tmp, two_targets)])
        else:
            loop_child = (
                "from pathlib import Path\n"
                "_real_resolve = Path.resolve\n"
                "def _loop(self, *a, **k):\n"
                "    if 'loop_a.sqlite' in str(self):\n"
                "        raise RuntimeError('Symlink loop from %r' % str(self))\n"
                "    return _real_resolve(self, *a, **k)\n"
                "Path.resolve = _loop\n"
            ) + rollout._SQL_CHILD
            p = subprocess.run([PY, "-c", launcher, cfg(tmp, two_targets), loop_child], cwd=HERE,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               env=dict(os.environ, PYTHONPATH=HERE))
            rc, out = p.returncode, p.stdout.decode("utf-8", "replace")
        ck("rollout sql: db path resolution failure -> UNREACHABLE, second target runs, alert delivered -> FOUND(1)",
           rc == 1 and "UNREACHABLE" in out and "APPLIED" in out and os.path.exists(alert_file),
           "rc=%d" % rc)


# -------------------------------------------------------------------- wrap ---
def test_reader_parent_failure_is_a_crash():
    """MUTANT: the reader answered, but the parent failed while reading the answer.

    A decode error or a MemoryError on a huge value happens in the parent, not in
    the target. That is the checker crashing, so it must reach contract.guard and
    exit 4. Reporting it as UNREACHABLE(1) would blame the database for a checker
    that ran out of memory.
    """
    import sqlite3
    from verified_ops import rollout as R

    with tempfile.TemporaryDirectory() as tmp:
        db = os.path.join(tmp, "app.sqlite")
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE settings (key TEXT, value TEXT)")
        con.execute("INSERT INTO settings VALUES ('ttl', '900')")
        con.commit()
        con.close()

        saved = R.json.loads

        def boom(*a, **k):
            raise MemoryError("cannot allocate")

        R.json.loads = boom
        name = "rollout sql: parent-side read failure -> crash (guard -> 4), not a finding"
        try:
            target = {"name": "db", "sql": {"db": db, "query": "SELECT value FROM settings WHERE key='ttl'",
                                            "expect": "900"}}
            try:
                out = R.check_target(target, timeout=10)
            except MemoryError:
                ck(name, True)
            except BaseException as exc:  # noqa: BLE001 - the test wants to see anything else
                ck(name, False, "raised %r" % (exc,))
            else:
                ck(name, False, "returned state=%r" % (out.get("state"),))
        finally:
            R.json.loads = saved


def test_verify_command_that_cannot_run_is_a_finding():
    """MUTANT: a verify command that does not exist is an unreachable target, not a crash.

    The checker is fine; the target's command is not there. That is UNREACHABLE(1),
    the same as a timeout -- if it were CRASHED(4) a typo in one target would hide
    the findings of every other target behind a checker crash.
    """
    with tempfile.TemporaryDirectory() as tmp:
        c = cfg(tmp, {"rollout": {"fix": "x", "targets": [
            {"name": "gone", "verify": [os.path.join(tmp, "not-created-binary")], "expect": "ok"}]}})
        rc, out = cli(["rollout", "--config", c])
        ck("rollout verify: command that cannot run -> UNREACHABLE, FOUND(1), not CRASHED(4)",
           rc == 1 and "UNREACHABLE" in out, "rc=%d" % rc)


def test_wrap():
    with tempfile.TemporaryDirectory() as tmp:
        art = os.path.join(tmp, "out.json")
        job_ok = [PY, "-c", "open(%r,'w').write('work')" % art]
        rc, out = cli(["wrap", "--artifact", art, "--config", os.path.join(tmp, "none.json"),
                       "--"] + job_ok)
        ck("wrap: job wrote the artifact -> CLEAN(0)", rc == 0 and "work landed" in out,
           "rc=%d" % rc)

        # MUTANT 10: the flagship case. Exit 0, nothing produced, nobody would ever notice.
        job_noop = [PY, "-c", "pass"]
        rc, out = cli(["wrap", "--artifact", art, "--config", os.path.join(tmp, "none.json"),
                       "--"] + job_noop)
        ck("wrap: exit 0 with no work -> FOUND(1)", rc == 1 and "silent no-op" in out,
           "rc=%d" % rc)

        # MUTANT 15 (Codex T3 #2): a wrapped job dying with Python's default exit 1 must NOT
        # land on the code that means "found a problem and announced it".
        job_dead = [PY, "-c", "raise RuntimeError('boom')"]
        rc, out = cli(["wrap", "--artifact", art, "--config", os.path.join(tmp, "none.json"),
                       "--"] + job_dead)
        ck("wrap: child crash (exit 1) -> CRASHED(4), never FOUND(1)", rc == 4, "rc=%d" % rc)

        # ...unless the code is declared a designed finding, and then it passes through.
        rc, out = cli(["wrap", "--artifact", art, "--config", os.path.join(tmp, "none.json"),
                       "--signal", "1,3", "--"] + job_dead)
        ck("wrap: --signal 1 passes the declared code through", rc == 1, "rc=%d" % rc)

        job_loud = [PY, "-c", "import sys;sys.exit(2)"]
        rc, out = cli(["wrap", "--artifact", art, "--config", os.path.join(tmp, "none.json"),
                       "--"] + job_loud)
        ck("wrap: undeclared non-zero -> CRASHED(4)", rc == 4, "rc=%d" % rc)


# ---------------------------------------------------------------- contract ---
def test_rollout_http():
    """MUTANT 14: a status check that always passes makes a 500 look healthy."""
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from verified_ops.rollout import _BODY_CAP

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/ok":
                body, code = b'{"ttl": 900}\n', 200
            elif self.path == "/wrong":
                body, code = b'{"ttl": 100}\n', 200
            elif self.path == "/error":
                body, code = b'{"ttl": 900}\n', 500
            elif self.path == "/slow":
                time.sleep(5)
                body, code = b'{"ttl": 900}\n', 200
            elif self.path == "/trickle":
                self.send_response(200)
                self.send_header("Content-Length", "2000")
                self.end_headers()
                for _ in range(20):
                    self.wfile.write(b"x" * 16)
                    self.wfile.flush()
                    time.sleep(0.1)
                return
            elif self.path == "/partial":
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"short")
                self.wfile.flush()
                self.close_connection = True
                return
            elif self.path == "/big":
                body, code = b"x" * (_BODY_CAP - 8) + b" ttl=9000", 200
            else:
                body, code = b"", 404
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % server.server_address[1]

    # A port nothing listens on, for the connection-error case.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
    probe.close()

    try:
        with tempfile.TemporaryDirectory() as tmp:
            def http_cfg(block):
                return cfg(tmp, {"rollout": {"fix": "f", "targets": [
                    {"name": "health", "http": block}]}})

            rc_ok, out_ok = cli(["rollout", "--config", http_cfg(
                {"url": base + "/ok", "expect": '"ttl": 900'})])
            ck("rollout http: 200 with the fact is APPLIED and CLEAN(0)",
               rc_ok == 0 and "APPLIED" in out_ok, "rc=%d" % rc_ok)

            rc_body, out_body = cli(["rollout", "--config", http_cfg(
                {"url": base + "/wrong", "expect": '"ttl": 900'})])
            ck("rollout http: 200 without the fact is MISSING(1)",
               rc_body == 1 and "MISSING" in out_body, "rc=%d" % rc_body)

            rc_500, out_500 = cli(["rollout", "--config", http_cfg(
                {"url": base + "/error", "expect": '"ttl": 900'})])
            ck("rollout http: a 500 is MISSING(1), not a pass",
               rc_500 == 1 and "MISSING" in out_500, "rc=%d" % rc_500)

            rc_dead, out_dead = cli(["rollout", "--config", http_cfg(
                {"url": "http://127.0.0.1:%d/health" % dead_port, "expect": "x"})])
            ck("rollout http: a closed port is UNREACHABLE(1)",
               rc_dead == 1 and "UNREACHABLE" in out_dead, "rc=%d" % rc_dead)

            rc_weak, out_weak = cli(["rollout", "--config", http_cfg({"url": base + "/ok"})])
            ck("rollout http: no expect is WEAK(1)",
               rc_weak == 1 and "WEAK" in out_weak, "rc=%d" % rc_weak)

            rc_rx, out_rx = cli(["rollout", "--config", http_cfg(
                {"url": base + "/ok", "expect_regex": r'"ttl":\s*9\d\d'})])
            ck("rollout http: expect_regex reads the body",
               rc_rx == 0 and "APPLIED" in out_rx, "rc=%d" % rc_rx)

            started = time.monotonic()
            rc_slow, out_slow = cli(["rollout", "--config", http_cfg(
                {"url": base + "/slow", "expect": '"ttl": 900', "timeout_s": 1})])
            took = time.monotonic() - started
            ck("rollout http: a hung server is UNREACHABLE and the timeout ends the wait",
               rc_slow == 1 and "UNREACHABLE" in out_slow and took < 10,
               "rc=%d took=%.1fs" % (rc_slow, took))

            # The socket timeout covers one read, so a trickling server needs a
            # wall-clock deadline or the run never ends.
            started = time.monotonic()
            rc_trickle, out_trickle = cli(["rollout", "--config", http_cfg(
                {"url": base + "/trickle", "expect": "x", "timeout_s": 0.25})])
            took = time.monotonic() - started
            ck("rollout http: a trickling server is UNREACHABLE inside timeout_s",
               rc_trickle == 1 and "UNREACHABLE" in out_trickle and took < 3,
               "rc=%d took=%.1fs" % (rc_trickle, took))

            # A proxy that cuts a body short must be a finding, not a crash.
            rc_part, out_part = cli(["rollout", "--config", http_cfg(
                {"url": base + "/partial", "expect": "short"})])
            ck("rollout http: an incomplete body is UNREACHABLE(1), not a crash",
               rc_part == 1 and "UNREACHABLE" in out_part, "rc=%d" % rc_part)

            # A regex must not match the artificial end of a capped body.
            rc_big, out_big = cli(["rollout", "--config", http_cfg(
                {"url": base + "/big", "expect_regex": r"\bttl=900\b"})])
            ck("rollout http: a truncated body cannot prove a regex match",
               rc_big == 1 and "MISSING" in out_big and "cut at" in out_big,
               "rc=%d" % rc_big)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_contract():
    prog = (
        "import sys; sys.path.insert(0, %r); from verified_ops import contract, guard\n" % HERE
    )
    cases = [
        ("crash -> CRASHED(4)", "def f():\n raise RuntimeError('boom')\nsys.exit(guard(f))", 4),
        ("finding -> FOUND(1)", "def f():\n return 1\nsys.exit(guard(f))", 1),
        ("clean -> CLEAN(0)", "def f():\n return None\nsys.exit(guard(f))", 0),
        ("explicit SystemExit survives", "def f():\n sys.exit(3)\nsys.exit(guard(f))", 3),
        ("KeyboardInterrupt -> CRASHED(4)",
         "def f():\n raise KeyboardInterrupt()\nsys.exit(guard(f))", 4),
        ("MemoryError -> CRASHED(4)", "def f():\n raise MemoryError()\nsys.exit(guard(f))", 4),
    ]
    for label, body, want in cases:
        p = subprocess.run([PY, "-c", prog + body], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        ck("contract: " + label, p.returncode == want, "rc=%d want=%d" % (p.returncode, want))


def test_report():
    """MUTANT 12: drop the escaping, or a value from the config becomes markup."""
    from verified_ops import contract
    from verified_ops import report as report_module

    results = [
        {"name": "<b>x</b>", "state": "STALE", "detail": "40.0h old & limit 26h", "cure": "run <job>"},
        {"name": "ok", "state": "FRESH", "detail": "", "cure": None},
    ]
    page = report_module.render_html("t & t", results, contract.FOUND)
    ck("report: values are escaped", "&lt;b&gt;x&lt;/b&gt;" in page and "<b>x</b>" not in page)
    ck("report: contract name in the header", "FOUND" in page)
    ck("report: one row per result", page.count("<tr") == 3)
    ck("report: no JavaScript or external request",
       "<script" not in page.lower() and "http://" not in page and "https://" not in page)

    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "report.html")
        report_module.write_report(target, "title", results, contract.CRASHED)
        with open(target, encoding="utf-8") as fh:
            body = fh.read()
        ck("report: written atomically and readable", "<!doctype html>" in body and "CRASHED" in body)
        ck("report: no temp file left behind", os.listdir(tmp) == ["report.html"])
        # The documented destination is inspected structurally: an absolute path
        # in an example would make the report land somewhere this repo forbids.
        with open(os.path.join(HERE, "README.md"), encoding="utf-8") as fh:
            readme = fh.read()
        documented = [tok.strip("`'\"") for tok in re.findall(r"--report\s+([^\s`]+)", readme)]
        ck("docs: every --report example uses a relative path",
           bool(documented) and not any(os.path.isabs(path) for path in documented),
           repr(documented))

        # MUTANT: a filename with a byte that is not UTF-8 decodes to a surrogate
        # escape. A strict write raises UnicodeEncodeError, which is not an
        # OSError, so --report would turn a normal run into exit 4.
        weird = os.path.join(tmp, "weird.html")
        try:
            report_module.write_report(weird, "t", [{"name": "f", "state": "STALE",
                                                     "detail": "name \udcff"}],
                                       contract.UNDELIVERED)
            with open(weird, encoding="utf-8") as fh:
                weird_body = fh.read()
            ck("report: a surrogate-escaped value cannot break the write",
               "udcff" in weird_body)
        except UnicodeEncodeError as exc:
            ck("report: a surrogate-escaped value cannot break the write", False, str(exc))

        art = write(os.path.join(tmp, "export.json"), "payload\n")
        c = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json", "max_age_h": 26}]})
        rc_plain, _ = cli(["freshness", "--config", c])
        rc_report, out = cli(["freshness", "--config", c, "--report", os.path.join(tmp, "r.html")])
        ck("report: exit code is unchanged by --report", rc_plain == rc_report, "rc=%d/%d" % (rc_plain, rc_report))
        ck("report: clean run writes CLEAN", os.path.isfile(os.path.join(tmp, "r.html"))
           and "CLEAN" in open(os.path.join(tmp, "r.html"), encoding="utf-8").read())

        os.utime(art, (time.time() - 40 * 3600,) * 2)
        rc_dry, _ = cli(["freshness", "--config", c, "--dry-run", "--report", os.path.join(tmp, "stale.html")])
        ck("report: a stale run still exits UNDELIVERED(3)", rc_dry == contract.UNDELIVERED, "rc=%d" % rc_dry)
        ck("report: stale page names the contract outcome",
           "UNDELIVERED" in open(os.path.join(tmp, "stale.html"), encoding="utf-8").read())

        sentinel = os.path.join(tmp, "sent.txt")
        good = [PY, "-c", "import sys;open(%r,'w').write('sent')" % sentinel]
        find_cfg = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json", "max_age_h": 1}],
                             "alert": {"command": good}})
        found_page = os.path.join(tmp, "found.html")
        rc_found, _ = cli(["freshness", "--config", find_cfg, "--report", found_page])
        ck("report: delivered finding writes FOUND and keeps rc 1",
           rc_found == 1 and os.path.exists(sentinel)
           and "FOUND" in open(found_page, encoding="utf-8").read(), "rc=%d" % rc_found)

        bad = [PY, "-c", "import sys;sys.exit(7)"]
        fail_cfg = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json", "max_age_h": 1}],
                             "alert": {"command": bad}})
        fail_page = os.path.join(tmp, "failed.html")
        rc_fail, _ = cli(["freshness", "--config", fail_cfg, "--report", fail_page])
        ck("report: failed delivery rewrites UNDELIVERED and keeps rc 3",
           rc_fail == 3 and "UNDELIVERED" in open(fail_page, encoding="utf-8").read(),
           "rc=%d" % rc_fail)

        # Ordering: while the alert command runs, the page must not yet say FOUND.
        # A run killed at this point leaves UNDELIVERED, which is the truth.
        order_page = os.path.join(tmp, "order.html")
        probe = os.path.join(tmp, "probe.txt")
        probe_cmd = [PY, "-c",
                     "b=open(%r,encoding='utf-8').read();"
                     "open(%r,'w').write('FOUND' if 'FOUND' in b else 'UNDELIVERED')"
                     % (order_page, probe)]
        order_cfg = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json", "max_age_h": 1}],
                              "alert": {"command": probe_cmd}})
        rc_order, _ = cli(["freshness", "--config", order_cfg, "--report", order_page])
        seen = open(probe, encoding="utf-8").read()
        ck("report: while the alert runs, the page says UNDELIVERED, not FOUND",
           rc_order == 1 and seen == "UNDELIVERED", "rc=%d seen=%r" % (rc_order, seen))
        final = open(order_page, encoding="utf-8").read()
        ck("report: promoted to FOUND only after delivery succeeded",
           "FOUND" in final and "UNDELIVERED" not in final)

        order_roll = os.path.join(tmp, "order-roll.html")
        probe2 = os.path.join(tmp, "probe2.txt")
        probe_cmd2 = [PY, "-c",
                      "b=open(%r,encoding='utf-8').read();"
                      "open(%r,'w').write('FOUND' if 'FOUND' in b else 'UNDELIVERED')"
                      % (order_roll, probe2)]
        order_roll_cfg = cfg(tmp, {"rollout": {"fix": "f", "targets": [
            {"name": "t", "verify": [PY, "-c", "print('x')"], "expect": "y"}]},
            "alert": {"command": probe_cmd2}})
        rc_order2, _ = cli(["rollout", "--config", order_roll_cfg, "--report", order_roll])
        seen2 = open(probe2, encoding="utf-8").read()
        ck("report: rollout also publishes FOUND only after delivery",
           rc_order2 == 1 and seen2 == "UNDELIVERED"
           and "FOUND" in open(order_roll, encoding="utf-8").read(),
           "rc=%d seen=%r" % (rc_order2, seen2))

        find_cfg = cfg(tmp, {"artifacts": [{"name": "export", "path": "export.json", "max_age_h": 1}],
                             "alert": {"command": good}})
        blocker = os.path.join(tmp, "blocker")
        write(blocker, "not a directory\n")
        blocked = os.path.join(blocker, "r.html")
        rc_blocked, out = cli(["freshness", "--config", find_cfg, "--report", blocked])
        ck("report: an unwritable path cannot change the verdict",
           rc_blocked == 1 and "could not write report" in out, "rc=%d" % rc_blocked)

        fresh_cfg = cfg(tmp, {"artifacts": [{"name": "fresh", "path": "fresh.json", "max_age_h": 26}]})
        write(os.path.join(tmp, "fresh.json"), "ok\n")
        rc_blocked_clean, out = cli(["freshness", "--config", fresh_cfg, "--report", blocked])
        ck("report: unwritable path on a clean run still exits 0",
           rc_blocked_clean == 0 and "could not write report" in out, "rc=%d" % rc_blocked_clean)

        if os.name == "posix":
            ck("report: file is readable by group and other",
               (os.stat(found_page).st_mode & 0o777) == 0o644)

        roll_cfg = cfg(tmp, {"rollout": {"fix": "t & t", "targets": [
            {"name": "t", "verify": [PY, "-c", "print('x')"], "expect": "y"}]}})
        roll_page = os.path.join(tmp, "roll.html")
        rc_roll, _ = cli(["rollout", "--config", roll_cfg, "--report", roll_page])
        ck("report: rollout writes the fix as the title",
           rc_roll == 1 and "t &amp; t" in open(roll_page, encoding="utf-8").read(),
           "rc=%d" % rc_roll)

def test_drift():
    """MUTANT 13: drop the window or the streak, and last week's lag reads clean."""
    from verified_ops import drift

    now = 1_700_000_000
    with tempfile.TemporaryDirectory() as tmp:
        hist = os.path.join(tmp, "history.jsonl")

        def at(ts, states):
            drift.record(hist, [{"name": k, "state": v, "detail": ""}
                                for k, v in states.items()], now=ts)

        for i in range(3):
            at(now - (3 - i) * 3600, {"lagging": "MISSING", "fine": "APPLIED"})
        found = drift.analyse(hist, 24, 3, now=now)
        ck("drift: three bad runs in a row are drifting",
           [d["name"] for d in found["drifting"]] == ["lagging"], repr(found["drifting"]))
        ck("drift: the streak and the last state are reported",
           found["drifting"][0]["streak"] == 3 and found["drifting"][0]["state"] == "MISSING")

        # MUTANT: an analysis that ignores the window still sees three bad runs here.
        narrow = drift.analyse(hist, 1, 3, now=now)
        ck("drift: runs outside the window are not counted", narrow["drifting"] == [],
           repr(narrow["drifting"]))

        # One good run ends the streak: a target that failed once and recovered is clean.
        at(now, {"lagging": "APPLIED", "fine": "APPLIED"})
        ck("drift: a good run ends the streak",
           drift.analyse(hist, 24, 3, now=now)["drifting"] == [])

        # Damage in the middle is a crash, not a clean run.
        broken = os.path.join(tmp, "broken.jsonl")
        write(broken, '{"ts": 1, "results": []}\nnot json\n{"ts": 2, "results": []}\n')
        try:
            drift.load(broken)
            raised = False
        except drift.CorruptHistory:
            raised = True
        ck("drift: a corrupt history raises instead of reading as no drift", raised)

        # A state that is not one this kit declares is damage. Reading `null` or
        # an unknown word as "not bad" would let a corrupt record end a streak.
        for label, raw in (("null", "null"), ("non-declared", '"SOMETIMES"')):
            damaged = os.path.join(tmp, "state-%s.jsonl" % label)
            write(damaged, '{"ts": 1, "results": [{"name": "a", "state": %s}]}\n' % raw)
            try:
                drift.load(damaged)
                rejected = False
            except drift.CorruptHistory:
                rejected = True
            ck("drift: a %s state is damage, not a result" % label, rejected)

        torn = os.path.join(tmp, "torn.jsonl")
        write(torn, '{"ts": 1, "results": [{"name": "a", "state": "APPLIED"}]}\n{"ts": 2, "res')
        ck("drift: a torn last line is dropped, the runs before it survive",
           len(drift.load(torn)) == 1)
        # A retry cuts the fragment off before appending: the new measurement is
        # kept, and the fragment never becomes damage on an interior line.
        drift.record(torn, [{"name": "a", "state": "MISSING"}], now=now)
        reloaded = drift.load(torn)
        ck("drift: a retry after a torn write keeps the new run", len(reloaded) == 2,
           repr(len(reloaded)))
        retried = drift.analyse(torn, 24, 1, now=now)
        ck("drift: the retried history is still readable",
           retried["runs"] == 1 and retried["drifting"][0]["streak"] == 1, repr(retried))

        # Complete (newline-terminated) invalid last line is damage, not a torn
        # write: load() must raise CorruptHistory on the first run.
        bad_last = os.path.join(tmp, "bad-last.jsonl")
        write(bad_last, '{"ts": 1, "results": [{"name": "a", "state": "APPLIED"}]}\nnot json\n')
        try:
            drift.load(bad_last)
            raised_last = False
        except drift.CorruptHistory:
            raised_last = True
        ck("drift: a complete invalid last line raises CorruptHistory", raised_last)

        # MUTANT: repair and append are not one operation without the lock, so a
        # second writer can truncate a finished measurement. Here another process
        # holds the lock; record() must wait for it before it cuts anything.
        if sys.platform != "win32":
            import fcntl
            locked = os.path.join(tmp, "locked.jsonl")
            write(locked, '{"ts": 1, "results": [{"name": "a", "state": "APPLIED"}]}\n')
            held = os.path.join(tmp, "held.txt")
            holder = [PY, "-c", (
                "import fcntl, sys, time\n"
                "fh = open(sys.argv[1], 'r+b')\n"
                "fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
                "open(sys.argv[2], 'w').write('held')\n"
                "time.sleep(1.5)\n"), locked, held]
            child = subprocess.Popen(holder)
            deadline = time.time() + 5.0
            while not os.path.exists(held) and time.time() < deadline:
                time.sleep(0.01)
            started = time.time()
            drift.record(locked, [{"name": "b", "state": "MISSING"}], now=now)
            waited = time.time() - started
            child.wait()
            ck("drift: repair and append wait for the history lock", waited >= 1.0,
               "waited=%.2fs" % waited)
            kept = drift.load(locked)
            ck("drift: the overlapping runs keep both measurements", len(kept) == 2,
               repr(len(kept)))

        # Two targets with one name cannot share a row: fail closed, do not merge.
        same = os.path.join(tmp, "same.jsonl")
        try:
            drift.record(same, [{"name": "x", "state": "MISSING"},
                                {"name": "x", "state": "APPLIED"}], now=now)
            refused = False
        except ValueError:
            refused = True
        ck("drift: two targets with one name are refused", refused)

        # The reported state is the newest bad one, not the oldest in the streak.
        flappy = os.path.join(tmp, "flappy.jsonl")
        for i, state in enumerate(("WEAK", "MISSING", "UNREACHABLE")):
            drift.record(flappy, [{"name": "f", "state": state}], now=now - (2 - i) * 3600)
        newest = drift.analyse(flappy, 24, 3, now=now)["drifting"][0]
        ck("drift: the newest bad state is reported, not the oldest",
           newest["state"] == "UNREACHABLE", repr(newest))

        bad_target = {"name": "lagging", "verify": [PY, "-c", "print('x')"], "expect": "y"}
        good_target = {"name": "fine", "verify": [PY, "-c", "print('y')"], "expect": "y"}
        c = cfg(tmp, {"rollout": {"fix": "f", "targets": [bad_target, good_target]}})
        runs = os.path.join(tmp, "cli-history.jsonl")
        rcs = [cli(["drift", "--config", c, "--history", runs, "--min-runs", "3"])[0]
               for _ in range(3)]
        ck("drift: two bad runs are not a finding, the third is", rcs == [0, 0, 1],
           "rcs=%r" % (rcs,))
        rc_more, out_more = cli(["drift", "--config", c, "--history", runs, "--min-runs", "3"])
        ck("drift: the delivered alert names the lagging target",
           rc_more == 1 and "lagging" in out_more, "rc=%d" % rc_more)
        rc_dry, out_dry = cli(["drift", "--config", c, "--history", runs, "--min-runs", "3",
                               "--dry-run"])
        ck("drift: --dry-run reports the finding as UNDELIVERED(3), never 1",
           rc_dry == 3 and "lagging" in out_dry, "rc=%d" % rc_dry)

        recovered = cfg(tmp, {"rollout": {"fix": "f", "targets": [
            {"name": "lagging", "verify": [PY, "-c", "print('y')"], "expect": "y"},
            good_target]}})
        rc_ok, _ = cli(["drift", "--config", recovered, "--history", runs, "--min-runs", "3"])
        ck("drift: one recovered run returns CLEAN(0)", rc_ok == 0, "rc=%d" % rc_ok)

        # --json must be one document: two adjacent objects are not parseable.
        clean_cfg = cfg(tmp, {"rollout": {"fix": "f", "targets": [good_target]}})
        rc_json, out_json = cli(["drift", "--config", clean_cfg,
                                 "--history", os.path.join(tmp, "j.jsonl"),
                                 "--json", "--min-runs", "3"])
        try:
            document = json.loads(out_json)
            parsed = True
        except ValueError:
            document = None
            parsed = False
        ck("drift: --json prints one parseable document",
           rc_json == 0 and parsed and document["analysis"]["runs"] == 1,
           "rc=%d parsed=%s" % (rc_json, parsed))

        # The finding path used to append "alert delivered via console" to the
        # document, which made stdout unparseable exactly when a dashboard cares.
        finding_cfg = cfg(tmp, {"rollout": {"fix": "f", "targets": [bad_target]},
                                "alert": {"command": [PY, "-c", "pass"]}})
        rc_json_find, out_json_find = cli(["drift", "--config", finding_cfg,
                                           "--history", os.path.join(tmp, "jf.jsonl"),
                                           "--json", "--min-runs", "1"])
        try:
            found_doc = json.loads(out_json_find)
            parsed_find = True
        except ValueError:
            found_doc = None
            parsed_find = False
        ck("drift: a finding with --json is still one parseable document",
           rc_json_find == 1 and parsed_find
           and found_doc["analysis"]["drifting"][0]["name"] == "lagging",
           "rc=%d parsed=%s" % (rc_json_find, parsed_find))

        rc_bad, _ = cli(["drift", "--config", c, "--history", broken, "--min-runs", "3"])
        ck("drift: a corrupt history exits CRASHED(4), never 0", rc_bad == 4, "rc=%d" % rc_bad)
        rc_bad_last, _ = cli(["drift", "--config", c, "--history", bad_last, "--min-runs", "3"])
        ck("drift: a complete invalid last line exits CRASHED(4) on the first run",
           rc_bad_last == 4, "rc=%d" % rc_bad_last)

        # Three bad runs, one record with `state: null`, another bad run: the
        # null must not read as a good run that resets the streak to zero.
        damaged_runs = os.path.join(tmp, "damaged-runs.jsonl")
        line = '{"ts": %d, "results": [{"name": "lagging", "state": "MISSING"}]}\n'
        write(damaged_runs, line % 1 + line % 2 + line % 3
              + '{"ts": 4, "results": [{"name": "lagging", "state": null}]}\n'
              + line % 5)
        rc_state, _ = cli(["drift", "--config", c, "--history", damaged_runs, "--min-runs", "3"])
        ck("drift: an invalid state in history exits CRASHED(4), never 0",
           rc_state == 4, "rc=%d" % rc_state)

        opted_out = cfg(tmp, {"rollout": {"fix": "f", "targets": [
            {"name": "cloud", "not_for_me": "reads the value from the environment"}]}})
        rc_none, _ = cli(["drift", "--config", opted_out, "--history", os.path.join(tmp, "h3.jsonl")])
        ck("drift: a run with nothing measured exits CRASHED(4)", rc_none == 4, "rc=%d" % rc_none)

def test_cli_crashes_loudly():
    """MUTANT 11: break the checker itself. A dead checker must not look like a finding."""
    with tempfile.TemporaryDirectory() as tmp:
        broken = os.path.join(tmp, "verified-ops.json")
        with open(broken, "w", encoding="utf-8") as fh:
            fh.write("{ this is not json")
        rc, out = cli(["freshness", "--config", broken])
        ck("cli: broken config -> CRASHED(4), never 1", rc == 4, "rc=%d" % rc)
        ck("cli: crash says so on stderr", "crashed" in out.lower())


def test_examples_config_is_valid():
    ex = os.path.join(HERE, "examples", "verified-ops.json")
    with open(ex, "rb") as fh:
        obj = json.loads(fh.read().decode("utf-8"))
    ck("examples: config parses", isinstance(obj.get("artifacts"), list))
    ck("examples: every artifact declares max_age_h",
       all("max_age_h" in a for a in obj["artifacts"]))
    ck("examples: every rollout target declares expect or not_for_me",
       all(("expect" in t) or ("not_for_me" in t) for t in obj["rollout"]["targets"]))


def main():
    print("verified-ops selftest  (python %s)" % sys.version.split()[0])
    test_freshness()
    test_nothing_measured()
    test_grok_round()
    test_freshness_glob_decoy()
    test_alert_rail()
    test_rollout()
    test_rollout_sql()
    test_rollout_http()
    test_reader_parent_failure_is_a_crash()
    test_verify_command_that_cannot_run_is_a_finding()
    test_wrap()
    test_contract()
    test_report()
    test_drift()
    test_cli_crashes_loudly()
    test_examples_config_is_valid()
    print("\n%d checks, %d failed" % (TOTAL[0], len(FAILS)))
    if FAILS:
        print("FAILED: " + ", ".join(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
