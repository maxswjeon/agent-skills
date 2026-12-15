#!/usr/bin/env python3
"""gh.py — the real gh, with every HTTP request it makes filed into the call log (gh_log.py;
tables in gh-log.sql).

    python gh.py <gh args…>      gh itself, logged: for any gh command the agent runs
    import gh; gh.run([...])     how the PR-review scripts run every gh they need

The scripts never put a fake gh on PATH: they call run(), which finds the real gh itself
(which_trusted: absolute PATH entries other than the current directory, skipping this
file), so every gh they run — ghx, `gh pr checks`, `gh run view`, rate_limit reads, ETag
probes — is logged.

How: the real gh runs with GH_DEBUG=api, which writes each HTTP exchange to stderr as a block
from "* Request at" to "* Request took". stdout passes through untouched; stderr is given
back without those blocks (or the "[git …]" lines debug mode adds), so callers that classify
gh's stderr (rl_kind) see exactly what plain gh prints.
PR_REVIEW_LOG=0 or a GH_DEBUG of your own: plain gh, nothing logged.
PR_REVIEW_GH (testing): the command to run as gh, a path or a JSON argv list.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from typing import NamedTuple

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path: sys.path.insert(0, HERE)
import gh_log  # noqa: E402

SCRIPT = None   # the PR-review script running in this process (set_context); None = the agent
CALLER = None   # the function that called ghx, while it runs (gh_rl.ghx sets it)


class Result(NamedTuple):
    rc: int
    out: str    # stdout as gh printed it
    err: str    # stderr as plain gh would have printed it

    @property
    def both(self):
        """stdout then stderr, each without trailing newlines — bash's $(cmd 2>&1) of ghx."""
        return '\n'.join(x for x in (self.out.rstrip('\n'), self.err.rstrip('\n')) if x)


def set_context(script, args):
    """Called once by each entry-point script. The first one also records itself as the
    outermost command, which the scripts it runs inherit through the environment."""
    global SCRIPT
    SCRIPT = script
    os.environ.setdefault(gh_log.OUTER, json.dumps([script] + list(args), ensure_ascii=False))


def _is_self(p):
    try: return os.path.samefile(p, __file__)
    except OSError: return False


def which_trusted(name):
    """name from absolute PATH entries only, never the current directory, and never this
    file or a .py: on Windows, shutil.which() and CreateProcess both look in the
    current directory first, so a PR checkout could plant gh.exe or git.exe there."""
    try: cwd = os.path.normcase(os.path.realpath(os.getcwd()))
    except OSError: cwd = None
    exts = ['']
    if os.name == 'nt':
        exts = [e for e in os.environ.get('PATHEXT', '.COM;.EXE;.BAT;.CMD').lower().split(';')
                if e and e not in ('.py', '.pyw')]
    for d in os.environ.get('PATH', '').split(os.pathsep):
        d = d.strip('"')
        if not d or not os.path.isabs(d): continue
        if os.path.normcase(os.path.realpath(d)) == cwd: continue
        for e in exts:
            c = os.path.join(d, name + e)
            if os.path.isfile(c) and os.access(c, os.X_OK) and not _is_self(c):
                return c
    return None


def real_gh():
    o = os.environ.get('PR_REVIEW_GH')
    if o:
        return json.loads(o) if o.lstrip().startswith('[') else [o]
    p = which_trusted('gh')
    return [p] if p else None


def drop_hint(raw):
    """Drop the "hint: … instead of polling:" block (and its indented lines) that gh ≥ 2.105
    prints on every PR-touching call; callers that read stderr as data would choke on it."""
    out, h = [], False
    lines = raw.split(b'\n')
    if lines and lines[-1] == b'': lines.pop()
    for ln in lines:
        s = ln.rstrip(b'\r')
        if h and s[:1] in (b' ', b'\t'): continue
        h = s.startswith(b'hint: ') and s.endswith(b'instead of polling:')
        if not h: out.append(ln + b'\n')
    return b''.join(out)


def strip_debug(raw):
    """gh's stderr under GH_DEBUG=api → what plain gh prints, minus the polling hint. A depth,
    not a flag: concurrent requests (gh pr checks) overlap their blocks."""
    out, d = [], 0
    lines = drop_hint(raw).split(b'\n')
    if lines and lines[-1] == b'': lines.pop()
    for ln in lines:
        s = ln.rstrip(b'\r')
        if s.startswith(b'* Request at '): d += 1
        if not d and not (s.startswith(b'[git ') and s.endswith(b']')): out.append(ln + b'\n')
        if s.startswith(b'* Request took ') and d: d -= 1
    return b''.join(out)


def logging_on():
    return os.environ.get('PR_REVIEW_LOG', '1') != '0' and not os.environ.get('GH_DEBUG')


def _exec(args, *, stdin, stdout, timeout):
    """Run the real gh → (rc, stdout bytes or None, raw stderr bytes, logged?, t0, t1)."""
    cmd = real_gh()
    if not cmd:
        return 127, b'', f'gh: no gh on PATH besides {__file__}\n'.encode(), False, 0, 0
    log = logging_on()
    env = dict(os.environ, GH_DEBUG='api') if log else None
    with tempfile.TemporaryFile() as ef:   # it holds request bodies: gone when closed
        t0 = time.time()
        try:
            p = subprocess.run(cmd + list(args), stdin=stdin, stdout=stdout, stderr=ef, env=env,
                               timeout=timeout)
            rc, out = p.returncode, p.stdout
        except subprocess.TimeoutExpired as e:   # like timeout(1): gh is killed, exit 124
            rc, out = 124, e.stdout or b''
        except OSError as e:
            rc, out = 127, b''
            ef.write(f'gh: {e}\n'.encode())
        t1 = time.time()
        ef.seek(0)
        raw = ef.read()
    return rc, out, raw, log, t0, t1


def run(args, *, timeout=None, input=None, caller=None):
    """gh <args>, logged → Result(rc, out, err), decoded as UTF-8. stdin is empty unless
    `input` (str or bytes) is given."""
    if input is None:
        rc, out, raw, log, t0, t1 = _exec(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                          timeout=timeout)
    else:
        rc, out, raw, log, t0, t1 = _exec_input(args, input.encode() if isinstance(input, str) else input,
                                                timeout)
    err = strip_debug(raw) if log else drop_hint(raw)
    if log:
        gh_log.log_call(raw, rc, t0, t1, list(args), SCRIPT,
                        caller or CALLER or os.environ.get('GH_LOG_CALLER'))
    dec = lambda b: (b or b'').decode('utf-8', errors='replace')
    return Result(rc, dec(out), dec(err))


def _exec_input(args, data, timeout):
    with tempfile.TemporaryFile() as f:
        f.write(data); f.seek(0)
        return _exec(args, stdin=f, stdout=subprocess.PIPE, timeout=timeout)


def main(argv):
    """CLI: stdin and stdout pass straight through; stderr comes back without debug blocks."""
    rc, _, raw, log, t0, t1 = _exec(argv, stdin=None, stdout=None, timeout=None)
    err = strip_debug(raw) if log else drop_hint(raw)
    if err:
        sys.stderr.buffer.write(err); sys.stderr.flush()
    if log:
        gh_log.log_call(raw, rc, t0, t1, list(argv), SCRIPT, os.environ.get('GH_LOG_CALLER'))
    return rc


if __name__ == '__main__':
    try: sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt: sys.exit(130)
