"""One self-contained HTML report for a freshness or rollout run.

The exit code is the contract, but a person who wants to see what happened last
night needs a file they can open or attach to a ticket. This module renders one
HTML file with a row per result: name, state, detail and cure. It uses inline
CSS only -- no JavaScript, no fonts and no network requests -- so it opens on a
box that has never seen the internet.

The report is written atomically (temp file in the same directory, then
`os.replace`), so a reader never sees a half-written page. Every value from the
config or the check is escaped with `html.escape`.
"""

import html
import os
import sys
import tempfile
import time

from . import contract

_GREEN = ("FRESH", "APPLIED", "CLEAN")
_GREY = ("NOT_FOR_ME", "SKIPPED")

_CSS = """
body { font: 15px/1.45 system-ui, -apple-system, Segoe UI, sans-serif; margin: 2rem; color: #1b1f23; }
h1 { font-size: 1.35rem; margin: 0 0 .25rem; }
p.meta { color: #57606a; margin: 0 0 1.25rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; padding: .5rem .65rem; border-bottom: 1px solid #d0d7de; vertical-align: top; }
th { background: #f6f8fa; font-size: .8rem; text-transform: uppercase; letter-spacing: .04em; }
td.state { font-weight: 600; white-space: nowrap; }
tr.ok td.state { color: #1a7f37; }
tr.grey td.state { color: #57606a; }
tr.bad td.state { color: #cf222e; }
code { font-size: .9em; }
"""


def _text(value):
    """Return `value` as text that strict UTF-8 can encode.

    A directory on Linux can hold a name with a byte that is not valid UTF-8.
    Python decodes it as a surrogate escape (U+DC80..U+DCFF), and the strict
    UTF-8 write of the page then raises `UnicodeEncodeError` -- outside the
    `OSError` handler, so `--report` could change the exit code. The escape is
    made visible as `\\udcXX` text instead. The report stays evidence: it must
    never turn a normal run into a crash.
    """
    return str(value).encode("utf-8", "backslashreplace").decode("utf-8")


def _row_class(state):
    if state in _GREEN:
        return "ok"
    if state in _GREY:
        return "grey"
    return "bad"


def render_html(title, results, exit_code=None):
    """Return one HTML page for `results`; `exit_code` is shown by contract name."""
    rows = []
    for result in results:
        state = _text(result.get("state", "?"))
        name = html.escape(_text(result.get("name", "")))
        detail = html.escape(_text(result.get("detail") or ""))
        cure = result.get("cure")
        rows.append(
            '<tr class="%s"><td>%s</td><td class="state">%s</td><td>%s</td><td><code>%s</code></td></tr>'
            % (_row_class(state), name, html.escape(state), detail,
               html.escape(_text(cure)) if cure else "")
        )
    outcome = contract.name(exit_code) if exit_code is not None else "?"
    run_at = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%s</title>
<style>%s</style>
</head>
<body>
<h1>%s</h1>
<p class="meta">Run at %s &middot; outcome <strong>%s</strong> (%s) &middot; %d result(s)</p>
<table>
<thead><tr><th>Check</th><th>State</th><th>Detail</th><th>Cure</th></tr></thead>
<tbody>
%s
</tbody>
</table>
</body>
</html>
""" % (html.escape(_text(title)), _CSS, html.escape(_text(title)), html.escape(run_at),
       html.escape(outcome), exit_code if exit_code is not None else "?", len(results),
       "\n".join(rows) if rows else '<tr><td colspan="4">No results were recorded.</td></tr>')


def write_report(path, title, results, exit_code=None):
    """Write `render_html(...)` to `path` atomically, then return the path."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    body = render_html(title, results, exit_code)
    fd, tmp = tempfile.mkstemp(prefix=".report-", suffix=".html", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o644)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def try_write_report(path, title, results, exit_code=None, stream=None):
    """Write the report, but never let a report problem change the verdict.

    A report is evidence, not the check. If the path is unwritable the run still
    delivers its alert and returns exactly the code it would have returned
    without `--report`; the warning goes to stderr.
    """
    if not path:
        return False
    out = stream or sys.stderr
    try:
        write_report(path, title, results, exit_code)
    except OSError as exc:
        out.write("verified-ops: could not write report %s: %s\n" % (path, exc))
        return False
    return True
