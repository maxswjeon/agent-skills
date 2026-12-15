#!/usr/bin/env python3
"""gh_rl.py — rate-limit-aware GitHub access. Imported by pr_state.py, pr_ops.py and
pr_report.py. `python gh_rl.py --self-test` asserts the pure parts, offline.

Why: one watcher polling every ~8s spent ~3000 REST + ~550 GraphQL points an hour (of
5000 each), so two loops plus everyday `gh` use exhausted a bucket. Four defences:
  1. ghx: `gh api` with backoff, same stdout/stderr as gh api. Primary limit (bucket
     empty) → sleep to that bucket's reset; secondary limit (too fast) → 60s, 120s, …
     with jitter. All sleeping in a process shares one wall-clock deadline,
     GH_RL_DEADLINE (epoch seconds; default now + GH_RL_MAX_WAIT, 75s). Foreground
     commands set ~90s because the Bash tool times out at 120s; watchers set their own
     deadline. GH_RL_NO_WAIT=1 (or no_wait=True) fails at once — for GraphQL calls with a
     REST fallback, and for writes whose caller must report before the tool timeout.
  2. rl_interval: a watcher's poll interval spreads the budget left above a reserve
     (PR_REVIEW_RESERVE_PCT, default 20% of the limit, kept for the agent's own writes)
     over the time to reset; at the reserve it waits for the reset. /rate_limit is free.
  3. Cget: conditional GETs over an on-disk cache. A 304 costs no rate limit, so a
     watcher can ask "did anything move?" for free and skip the snapshot when nothing
     did; the snapshot reads the same URLs, so what didn't move costs it nothing either.
  4. GraphQL → REST fallback where REST can answer: CI (ci_rest stands in for
     `gh pr checks`) and review threads (threads_rest). REST has no resolution state;
     it comes from a per-PR cache refreshed by every GraphQL thread read, trusted only
     while the thread's comment count is unchanged. A bare "Unresolve" click is still
     invisible to REST, so pr_state.py confirms a REST-derived `converged` over GraphQL
     and reports `wait` when it can't.
PR_REVIEW_FORCE_REST=1 forces the REST paths (testing).

Every gh here runs through gh.run (gh.py), which files each HTTP request (rate-limit
headers, expected vs actual cost, query text, never a mutation's body) into the SQLite call
log; see gh-log.sql. PR_REVIEW_LOG=0 turns it off.

jq filters passed to gh (--jq) are kept byte-identical to the bash version, so the disk
cache keys (URL + filter) and gh's own evaluation stay the same; everything the bash
version did with a local jq is done in Python here.
"""
import contextlib
import hashlib
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path: sys.path.insert(0, HERE)
import gh  # noqa: E402

# ---------------------------------------------------------------- jq-alikes and I/O
_LOWER = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')


def ascii_lower(s):
    """jq ascii_downcase."""
    return (s or '').translate(_LOWER)


def rtrimstr(s, suf):
    return s[:-len(suf)] if suf and s.endswith(suf) else s


def who(login):
    """ascii_downcase | rtrimstr("[bot]")"""
    return rtrimstr(ascii_lower(login), '[bot]')


# "Fixed in <sha>" in a reply: the commit pr_ops resolves on and pr_report lists.
FIXED_RE = re.compile(r'(?<![Nn]ot )[Ff]ixed in[^0-9a-f]{0,4}([0-9a-f]{6,40})')


def truthy(v):
    """jq truthiness: only null and false are false."""
    return v is not None and v is not False


def alt(v, d):
    """jq `v // d`."""
    return v if truthy(v) else d


def jdump(v):
    """jq -c."""
    return json.dumps(v, ensure_ascii=False, separators=(',', ':'))


def tostring(v):
    """jq tostring."""
    if isinstance(v, str): return v
    return jdump(v)


def tsv(fields):
    """jq @tsv."""
    def one(v):
        if v is None: return ''
        if isinstance(v, str):
            return v.replace('\\', '\\\\').replace('\t', '\\t').replace('\n', '\\n').replace('\r', '\\r')
        return tostring(v)
    return '\t'.join(one(v) for v in fields)


def lines(s):
    """Non-empty lines: what `grep .`/jq -s see in a newline-joined body."""
    return [x for x in (s or '').split('\n') if x]


def jsonl(s):
    """One JSON value per line (gh --jq output) → list."""
    return [json.loads(x) for x in lines(s)]


def chomp(s):
    """$(…) strips every trailing newline."""
    return (s or '').rstrip('\n')


def epoch(s):
    """date -d <ISO> +%s, 0 when empty, null or unparsable."""
    if not s or s == 'null': return 0
    try:
        d = datetime.fromisoformat(s.strip().replace('Z', '+00:00'))
    except ValueError:
        return 0
    if d.tzinfo is None: d = d.astimezone()   # date -d reads a zone-less time as local
    return int(d.timestamp())


def iso_utc(t):
    """date -u -d @t +%FT%TZ, and jq todate."""
    return datetime.fromtimestamp(int(t), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def now():
    return int(time.time())


def stdio_utf8():
    """UTF-8 and LF on stdout/stderr whatever the console code page (cp949 here) says."""
    for s in (sys.stdout, sys.stderr):
        try: s.reconfigure(encoding='utf-8', newline='\n')
        except (AttributeError, ValueError): pass


def read_stdin():
    return sys.stdin.buffer.read().decode('utf-8', errors='replace')


def read_text(path):
    """A text file, CRLF read as LF (a Windows checkout may hold CRLF)."""
    with open(path, encoding='utf-8', errors='replace') as f:
        return f.read()


def say(s):
    sys.stdout.write(s + '\n'); sys.stdout.flush()


def env_int(name, default):
    v = os.environ.get(name, '')
    return int(v) if v else default


def check_env():
    """GH_RL_MAX_WAIT, GH_RL_DEADLINE and PR_REVIEW_RESERVE_PCT must be integers."""
    for v in ('GH_RL_MAX_WAIT', 'GH_RL_DEADLINE', 'PR_REVIEW_RESERVE_PCT'):
        x = os.environ.get(v, '')
        if x and not re.fullmatch(r'0|[1-9][0-9]{0,9}', x):
            say(jdump({'ok': False, 'action': 'error', 'error': f'{v} must be an integer'}))
            sys.exit(1)


def cache_home():
    return os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache')


@contextlib.contextmanager
def file_lock(path):
    """An exclusive lock on <path> across processes: fcntl on POSIX, msvcrt on Windows. It
    guards the shared cache files: on Windows a file another process holds open can't be
    replaced, so readers and writers take turns."""
    f = open(path, 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            f.seek(0)
            for _ in range(600):   # LK_NBLCK fails at once; give up after ~30s and go unlocked
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1); break
                except OSError:
                    time.sleep(0.05)
            try: yield
            finally:
                try:
                    f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError: pass
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try: yield
            finally: fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()


def write_atomic(path, data):
    """Write <path>.<pid>, then rename over <path> (retried: Windows refuses while a reader
    of another process has the file open)."""
    tmp = f'{path}.{os.getpid()}'
    with open(tmp, 'wb') as f: f.write(data)
    for i in range(50):
        try:
            os.replace(tmp, path); return
        except PermissionError:
            if i == 49:
                with contextlib.suppress(OSError): os.remove(tmp)
                raise
            time.sleep(0.02)


# ---------------------------------------------------------------- rate limits
def rl_kind(m):
    """gh stderr → primary | secondary | none. Stderr only: stdout can hold page text."""
    m = (m or '').lower()
    if 'secondary rate limit' in m or 'abuse' in m or 'too quickly' in m: return 'secondary'
    if 'rate limit' in m: return 'primary'
    if 'http 429' in m: return 'secondary'
    return 'none'


RL_JQ = '''.resources | [.core.remaining, .core.reset, .core.limit,
    .graphql.remaining, .graphql.reset, .graphql.limit, .search.remaining, .search.reset] | @tsv'''


def rl_status():
    """"core_rem core_reset core_limit gql_rem gql_reset gql_limit search_rem search_reset"
    (tab-separated), or None when /rate_limit can't be read."""
    r = gh.run(['api', 'rate_limit', '--jq', RL_JQ], timeout=30)
    return chomp(r.out) if r.rc == 0 else None


def rl_until(bucket):
    """" until <ISO reset>" (empty if unknown) — for error messages."""
    s = rl_status()
    if s is None: return ''
    i = {'core': 1, 'graphql': 4}.get(bucket, 7)
    f = s.split('\n')[0].split('\t')
    r = f[i] if len(f) > i else ''
    return f' until {iso_utc(int(r))}' if re.fullmatch(r'[0-9]+', r) else ''


def _int(s):
    try: return int(s)
    except (TypeError, ValueError): return None


_PASS = {'ghx', 'cget', 'cget_all', '<lambda>'}   # the bash caller names: snapshot, probe_moved, main…


def ghx(*args, no_wait=False):
    """gh api <args> with backoff → gh.Result(rc, out, err), out and err without trailing
    newlines. A rate-limited err is "rate limited (<bucket>, <kind>)[ until <reset>]: <gh's>"."""
    f = sys._getframe(1)
    while f is not None and f.f_code.co_name in _PASS: f = f.f_back
    name = 'main' if f is None or f.f_code.co_name == '<module>' else f.f_code.co_name
    outer = gh.CALLER
    gh.CALLER = os.environ.get('GH_LOG_CALLER') or outer or name   # the call log's `caller`
    try:
        return _ghx(args, no_wait)
    finally:
        gh.CALLER = outer


def _ghx(args, no_wait):
    res, delay, quick = 'core', 60, True
    for a in args:   # the bucket follows the endpoint, never a -f value that mentions one
        if a == 'graphql': res = 'graphql'
        if a.startswith('search/'): res = 'search'
    end = _int(os.environ.get('GH_RL_DEADLINE'))
    if end is None: end = now() + env_int('GH_RL_MAX_WAIT', 75)
    while True:
        r = gh.run(['api', *args], timeout=120)
        out, err, rc = chomp(r.out), chomp(r.err), r.rc
        kind = rl_kind(err) if rc != 0 else 'none'
        if kind == 'none' or no_wait or os.environ.get('GH_RL_NO_WAIT'):
            if kind != 'none': err = f'rate limited ({res}, {kind}){rl_until(res)}: {err}'
            return gh.Result(rc, out, err)
        t = now()
        if kind == 'primary':
            f = (rl_status() or '').split()
            k = {'core': 0, 'graphql': 3, 'search': 6}[res]
            rem = f[k] if len(f) > k else ''
            reset = _int(f[k + 1]) if len(f) > k + 1 else None
            if reset is None:   # /rate_limit unreadable: back off like a secondary limit
                w = delay + random.randrange(10); delay *= 2
            else:
                w = reset - t + 2
            # Budget left yet still limited (the reset just passed, or a costly query): retry
            # quickly once, then treat it like a secondary limit.
            if (_int(rem) or 0) > 0:
                if quick: w, quick = 1, False
                else: w = delay + random.randrange(10); delay *= 2
            w = max(w, 1)
        else:
            w = delay + random.randrange(10); delay *= 2
        if t + w > end:
            # The reset time leads the message: callers truncate errors from the front.
            return gh.Result(rc, out, f'rate limited ({res}, {kind}) until {iso_utc(t + w)}: {err}')
        time.sleep(w)


def rl_calc(base, t, pct, *buckets):
    """rl_calc <base> <now> <pct> <rem reset limit cost>… → seconds (pure; see rl_interval)."""
    i = base
    for k in range(0, len(buckets) - 3, 4):
        rem, rst, lim, cost = buckets[k:k + 4]
        if not cost > 0: continue
        left = max(rst - t, 1)
        avail = rem - lim * pct // 100
        if avail < cost: v = left + 2                      # at the reserve: wait out the reset
        else: v = (left * cost + avail - 1) // avail       # spread the rest over the window
        i = max(i, v)
    return i


GQL_LOW = 0


def rl_interval(base, core_cost, gql_cost):
    """→ the poll interval in seconds; sets GQL_LOW. GQL_LOW=1 when the GraphQL bucket is at
    its reserve: snapshots then read threads and CI over REST (+4 core each, 0 GraphQL) and
    leave GraphQL to the writes that have no REST equivalent (resolve, minimize)."""
    global GQL_LOW
    GQL_LOW = 0
    pct = env_int('PR_REVIEW_RESERVE_PCT', 20)
    s = rl_status()
    if s is None: return base
    f = [_int(x) for x in s.split()[:6]]
    if len(f) < 6 or None in f: return base
    cr, crs, cl, gr, grs, gl = f
    if gr <= gl * pct // 100:
        GQL_LOW = 1
        return rl_calc(base, now(), pct, cr, crs, cl, core_cost + 4)
    return rl_calc(base, now(), pct, cr, crs, cl, core_cost, gr, grs, gl, gql_cost)


def rest_preferred():
    return GQL_LOW == 1 or os.environ.get('PR_REVIEW_FORCE_REST') == '1'


# ---------------------------------------------------------------- cached conditional GETs
class Cget:
    """cget(url, jq) → True with .body (gh's --jq output, or the body) and .next (the Link
    rel="next" URL); sets .changed = 1 when the content differs from what THIS process last
    read for that key (callers reset it); False with gh's stderr in .err.
    Each response is kept on disk with its ETag, keyed by URL + filter, so the next read — in
    this process or a later one — is a conditional GET: a 304 costs no rate limit and serves
    the stored output. The disk cache is shared, so another process may have refreshed an
    entry since this one last read it: a 304 then still hands out content this process hasn't
    seen. "Changed" therefore compares ETags against .seen (per process), never the 304.
    Inside one round (.round, reset by the caller) a key already read is served from disk
    with no request at all; .memo counts those. The filter still runs in gh (gojq), exactly
    as `--paginate --jq` did. ponytail: no eviction — entries are a few KB per page.
    Entries are the bash version's: "<etag>\\n<next>\\n<body>" named sha1(url NUL jq)."""

    def __init__(self, dir=None):
        self.dir = dir or os.path.join(cache_home(), 'pr-review', 'http')
        self.round, self.seen = set(), {}
        self.changed = self.memo = 0
        self.body = self.next = self.err = ''

    def _lock(self):
        self._mkdir()
        return file_lock(os.path.join(self.dir, '.lock'))

    def _mkdir(self):
        if not os.path.isdir(self.dir):
            os.makedirs(os.path.dirname(self.dir), exist_ok=True)
            with contextlib.suppress(FileExistsError):
                os.mkdir(self.dir)
                os.chmod(self.dir, 0o700)   # only the cache dir itself needs 700

    def _load(self, f):
        """(etag, next, body) from a cache entry, or None."""
        try:
            with open(f, 'rb') as h: data = h.read().decode('utf-8', errors='replace')
        except OSError:
            return None
        parts = data.split('\n', 2) + ['', '']
        return parts[0], parts[1], chomp(parts[2])

    def cget(self, url, jq=''):
        key = hashlib.sha1(f'{url}\0{jq}'.encode()).hexdigest()
        f = os.path.join(self.dir, key)
        if key in self.round:
            with self._lock(): e = self._load(f)
            if e:
                et, self.next, self.body = e
                self.memo += 1; self._seen(key, et); return True
        with self._lock():
            e = self._load(f)
        et = e[0] if e else ''
        args = ['-i']
        if et: args += ['-H', f'If-None-Match: {et}']   # never an empty one
        if jq: args += ['--jq', jq]
        r = ghx(*args, url)
        out, rc, self.err = r.out, r.rc, r.err
        # gh -i: status line, CRLF headers, a blank line, then the (filtered) body.
        if '\n\r\n' in out: hdr, body = out.split('\n\r\n', 1)
        elif '\n\n' in out: hdr, body = out.split('\n\n', 1)
        else: hdr, body = out, ''
        hdr = hdr.replace('\r', '')
        st = hdr.split('\n', 1)[0]
        st = st.split(' ', 1)[1] if ' ' in st else st
        st = st.split(' ', 1)[0]
        with self._lock():
            e = self._load(f) if st == '304' else None
            if st == '304' and e:                            # gh exits 1 on a 304: the status decides
                et, self.next, self.body = e                 # one read: a matching pair
            elif st == '200' and rc == 0:                    # 200 with rc≠0 is a --jq error, not data
                self.body = body
                et = next((x for x in hdr.split('\n') if x.lower().startswith('etag:')), '')
                et = et.split(': ', 1)[1] if ': ' in et else et
                lk = next((x for x in hdr.split('\n') if x.lower().startswith('link:')), '')
                m = re.search(r'<[^>]*>; rel="next"', lk)
                self.next = m.group(0)[1:].split('>', 1)[0] if m else ''
                if et:
                    self._mkdir()
                    write_atomic(f, f'{et}\n{self.next}\n{self.body}'.encode())
                else:                                        # no ETag: nothing to be conditional on
                    with contextlib.suppress(OSError): os.remove(f)
            else:
                if not self.err: self.err = f'HTTP {st or "?"}: {out[:200]}'
                return False
        self._seen(key, et)
        self.round.add(key)
        return True

    def _seen(self, key, et):
        """Record what this process just handed out; no ETag can't be compared."""
        if not (et and self.seen.get(key) == et): self.changed = 1
        self.seen[key] = et

    def cget_all(self, url, jq=''):
        """Every page's output in .body, following Link rel="next"; the drop-in for
        `ghx --paginate <path> --jq <jq>`."""
        acc = []
        while url:
            if not self.cget(url, jq): return False
            if self.body: acc.append(self.body)
            url = self.next
        self.body = '\n'.join(acc)
        return True


C = Cget()

# ---------------------------------------------------------------- CI
CI_BUCKET = '''if .status != "completed" then "pending"
  elif .conclusion == "success" then "pass"
  elif .conclusion == "neutral" or .conclusion == "skipped" then "skipping"
  elif .conclusion == "cancelled" then "cancel"
  elif .conclusion == "stale" then "pending"
  else "fail" end'''
STATUS_BUCKET = 'if .state == "success" then "pass" elif .state == "pending" then "pending" else "fail" end'
# Filters shared with pr_state.py's probes, so a probe and ci_rest read one cache entry.
CI_RUNS_JQ = '''.check_runs[] | {name, suite: .check_suite.id, app: .app.slug, at: (.started_at // ""),
  link: .html_url, bucket: (''' + CI_BUCKET + ''')}'''
CI_STATUS_JQ = '.statuses[] | {name: .context, bucket: (' + STATUS_BUCKET + '), link: .target_url}'


def ci_bucket(r):
    """CI_BUCKET in Python (self-test only: the live filter runs in gh)."""
    if r.get('status') != 'completed': return 'pending'
    c = r.get('conclusion')
    return {'success': 'pass', 'neutral': 'skipping', 'skipped': 'skipping', 'cancelled': 'cancel',
            'stale': 'pending'}.get(c, 'fail')


EVENTS = re.compile(r'^(push|pull_request|pull_request_target|pull_request_review|merge_group)$')


def ci_merge(runs, wf, st):
    """The rows `gh pr checks` shows, from check runs, workflow runs and statuses.
    Matched empirically against gh on 14 PRs (worker#195 forced the rules): GraphQL's
    statusCheckRollup drops Actions runs from events other than push / pull_request* /
    merge_group (Dependabot "dynamic", workflow_dispatch) and keeps the newest run per
    name + workflow + event. Non-Actions apps (Socket, Vercel) have no workflow run."""
    wm = {tostring(w.get('suite')): w for w in wf}
    keep = []
    for c in runs:
        run = wm.get(tostring(c.get('suite')))
        if c.get('app') != 'github-actions' or (
                run is not None and EVENTS.search(run.get('event') or '\x00') is not None):
            run = run or {}
            keep.append((c, [c.get('name'), alt(run.get('wf'), ''), alt(run.get('event'), '')]))
    groups = {}
    for c, k in keep: groups.setdefault(jdump(k), (k, []))[1].append(c)
    out = []
    for k, cs in sorted(groups.values(), key=lambda g: [tostring(x) for x in g[0]]):
        best = cs[0]
        for c in cs[1:]:
            if (c.get('at') or '') >= (best.get('at') or ''): best = c   # jq max_by: last of equals
        out.append({'name': best.get('name'), 'bucket': best.get('bucket'), 'link': best.get('link')})
    return out + list(st)


def ci_rest(repo, sha):
    """→ (True, [{name, bucket, link}]) or (False, error)."""
    if not C.cget_all(f'repos/{repo}/commits/{sha}/check-runs?per_page=100', CI_RUNS_JQ): return False, C.err
    runs = jsonl(C.body)
    if not C.cget_all(f'repos/{repo}/actions/runs?head_sha={sha}&per_page=100',
                      '.workflow_runs[] | {suite: .check_suite_id, wf: .name, event}'): return False, C.err
    wf = jsonl(C.body)
    if not C.cget_all(f'repos/{repo}/commits/{sha}/status?per_page=100', CI_STATUS_JQ): return False, C.err
    return True, ci_merge(runs, wf, jsonl(C.body))


def ci_checks(repo, pr, sha):
    """→ (ok, [{name, bucket, link}] or error, 'graphql'|'rest'). Any non-rate-limit gh
    failure ("no checks reported") reads as no checks, as it always has."""
    if not rest_preferred():
        r = gh.run(['pr', 'checks', str(pr), '--repo', repo, '--json', 'bucket,name,link'], timeout=120)
        try:
            v = json.loads(r.out)
            if isinstance(v, list): return True, v, 'graphql'
        except ValueError:
            pass
        if rl_kind(chomp(r.err)) == 'none': return True, [], 'graphql'
    ok, v = ci_rest(repo, sha)
    return ok, v, 'rest'


# ---------------------------------------------------------------- review threads
def tcache_file(repo, pr):
    """Per-PR cache: "thread_id \\t root_comment_id \\t isResolved \\t comment_count" per thread."""
    return os.path.join(cache_home(), 'pr-review', f'{repo.replace("/", "_")}_{pr}.tsv')


def tcache_put(repo, pr, text):
    f = tcache_file(repo, pr)
    os.makedirs(os.path.dirname(f), exist_ok=True)
    write_atomic(f, text.encode())


# Thread shape shared by both paths (comments: the first, then the newest n):
#   {id, root, url, resolved, outdated, path, line, thumbs_down, count, comments: [{by, body}], last_by}
THREADS_REST_JQ = '''.[] | {root: (.in_reply_to_id // .id), by: .user.login, at: .created_at, path,
  line: (.line // .original_line), body, url: .html_url, down: (.reactions["-1"] // 0)}'''


def tcache_parse(text):
    c = {}
    for ln in (text or '').split('\n'):
        f = ln.split('\t')
        if len(f) != 4: continue
        n = _int(f[3])
        c[f[1]] = {'id': f[0], 'resolved': f[2] == 'true', 'count': -1 if n is None else n}
    return c


def threads_group(cm, cache, n):
    """threads_rest's pure part: REST review comments + the resolution cache → threads. id
    (GraphQL node id) and resolved come from the cache — null / false when the thread isn't
    cached, and resolved only while the count is unchanged (a reply after the cached read may
    have reopened it)."""
    groups = {}
    for x in cm: groups.setdefault(x.get('root'), []).append(x)
    out = []
    for root in sorted(groups, key=lambda r: (r is None, r)):
        g = sorted(groups[root], key=lambda x: x.get('at') or '')
        r, ln = tostring(g[0].get('root')), len(g)
        e = cache.get(r) or {}
        out.append({'id': e.get('id'), 'root': g[0].get('root'), 'url': g[0].get('url'),
                    'resolved': bool(e.get('resolved')) and e.get('count') == ln,
                    'outdated': None, 'path': alt(g[0].get('path'), ''), 'line': g[0].get('line'),
                    'thumbs_down': g[0].get('down'), 'count': ln,
                    'comments': [{'by': x.get('by'), 'body': x.get('body')} for x in [g[0]] + g[max(1, ln - n):]],
                    'last_by': g[-1].get('by')})
    return out


def threads_rest(repo, pr, n):
    """→ (True, threads) or (False, error)."""
    if not C.cget_all(f'repos/{repo}/pulls/{pr}/comments?per_page=100', THREADS_REST_JQ): return False, C.err
    try: cache = read_text(tcache_file(repo, pr))
    except OSError: cache = ''
    return True, threads_group(jsonl(C.body), tcache_parse(cache.replace('\r', '')), n)


THREADS_QUERY = '''
      query($owner:String!,$repo:String!,$number:Int!,$n:Int!,$endCursor:String){
        repository(owner:$owner,name:$repo){ pullRequest(number:$number){
          reviewThreads(first:50, after:$endCursor){ pageInfo{ hasNextPage endCursor }
            nodes{ id isResolved isOutdated path line originalLine
              head: comments(first:1){ nodes{ databaseId url author{ login } body
                                              reactions(content:THUMBS_DOWN){ totalCount } } }
              tail: comments(last:$n){ totalCount nodes{ databaseId author{ login } body } } } } } } }'''
THREADS_JQ = '''.data.repository.pullRequest.reviewThreads.nodes[] | (.head.nodes[0] // {}) as $h
        | {id, root: $h.databaseId, url: ($h.url // null), resolved: .isResolved, outdated: .isOutdated,
           path: (.path // ""), line: (.line // .originalLine), thumbs_down: ($h.reactions.totalCount // 0),
           count: .tail.totalCount,
           comments: ([$h] + [.tail.nodes[] | select(.databaseId != $h.databaseId)]
                      | map({by: (.author.login // ""), body: (.body // "")})),
           last_by: (.tail.nodes[-1].author.login // "")}'''


def threads_read(repo, pr, n):
    """→ (ok, threads or error, 'graphql'|'rest')."""
    if not rest_preferred():
        r = ghx('graphql', '--paginate', '-f', 'query=' + THREADS_QUERY,
                '-F', f'owner={repo.split("/", 1)[0]}', '-F', f'repo={repo.rsplit("/", 1)[-1]}',
                '-F', f'number={pr}', '-F', f'n={n}', '--jq', THREADS_JQ, no_wait=True)
        if r.rc == 0:
            th = jsonl(r.out)
            with contextlib.suppress(OSError):
                tcache_put(repo, pr, ''.join(tsv([t.get('id'), tostring(t.get('root')), tostring(t.get('resolved')),
                                                  tostring(t.get('count'))]) + '\n' for t in th))
            return True, th, 'graphql'
        if rl_kind(r.err) == 'none': return False, r.err, 'graphql'
    ok, v = threads_rest(repo, pr, n)
    return ok, v, 'rest'


# ---------------------------------------------------------------- self-test
def self_test():
    import shutil
    import sqlite3
    import subprocess
    import tempfile
    global C
    rc = 0
    os.environ['PR_REVIEW_LOG'] = '0'   # keep test traffic out of the real call log; gh.py's test opts back in

    def e(label, got, want):
        nonlocal rc
        if got == want: print(f'ok   {label}')
        else: print(f"FAIL {label}: got {got!r}, want {want!r}"); rc = 1

    import gh as _gh
    hint = (b'gh: Not Found (HTTP 404)\nhint: if you need to wait for this pull request, use this instead of polling:\n'
            b'    gh event listen --resource X\n  - It prints the first event\n')
    e('polling hint dropped', _gh.drop_hint(hint), b'gh: Not Found (HTTP 404)\n')
    e('polling hint dropped under debug', _gh.strip_debug(b'* Request at 1\n* Request took 2\n' + hint),
      b'gh: Not Found (HTTP 404)\n')
    e('other hints kept', _gh.drop_hint(b'hint: something else\n  indented\n'), b'hint: something else\n  indented\n')
    # which_trusted: a gh planted in the current directory (a PR checkout) or reached through a
    # relative PATH entry is never picked; the absolute PATH entry is.
    with tempfile.TemporaryDirectory() as wd:
        chk, trusted = os.path.join(wd, 'checkout'), os.path.join(wd, 'bin')
        exe = '.exe' if os.name == 'nt' else ''
        for d in (chk, trusted):
            os.mkdir(d)
            with open(os.path.join(d, 'gh' + exe), 'w') as f: f.write('#!/bin/sh\n')
            os.chmod(os.path.join(d, 'gh' + exe), 0o755)
        old = os.getcwd(), os.environ.get('PATH', '')
        try:
            os.chdir(chk)
            os.environ['PATH'] = os.pathsep.join(['.', chk, trusted])
            e('which_trusted: the checkout\'s gh is skipped', _gh.which_trusted('gh'),
              os.path.join(trusted, 'gh' + exe))
            os.environ['PATH'] = os.pathsep.join(['.', chk])
            e('which_trusted: only the checkout has gh → none', _gh.which_trusted('gh'), None)
        finally:
            os.chdir(old[0]); os.environ['PATH'] = old[1]
    e('primary (REST)', rl_kind('gh: API rate limit exceeded for user ID 1. (HTTP 403)'), 'primary')
    e('primary (GraphQL)', rl_kind('GraphQL: API rate limit already exceeded for user ID 1.'), 'primary')
    e('secondary', rl_kind('You have exceeded a secondary rate limit. (HTTP 403)'), 'secondary')
    e('429 is secondary', rl_kind('gh: Too Many Requests (HTTP 429)'), 'secondary')
    e('other errors', rl_kind('gh: Not Found (HTTP 404)'), 'none')
    # rl_calc base now pct  rem reset limit cost …   (now=0; reserve 20% of 5000 = 1000)
    e('full budget: ~base', rl_calc(5, 0, 20, 4900, 3600, 5000, 8), 8)   # 3600*8/3900 → 8
    e('half budget: slower', rl_calc(5, 0, 20, 2000, 3600, 5000, 8), 29)
    e('near reserve: much slower', rl_calc(5, 0, 20, 1100, 3600, 5000, 8), 288)
    e('at reserve: wait for the reset', rl_calc(5, 0, 20, 1000, 1200, 5000, 8), 1202)
    e('the scarcer bucket decides', rl_calc(5, 0, 20, 4900, 3600, 5000, 8, 1500, 600, 5000, 1), 8)
    e('graphql at reserve decides', rl_calc(5, 0, 20, 4900, 3600, 5000, 8, 900, 600, 5000, 1), 602)
    e('cost 0 is ignored', rl_calc(5, 0, 20, 4900, 3600, 5000, 8, 0, 600, 5000, 0), 8)
    e('base floor', rl_calc(30, 0, 20, 4900, 3600, 5000, 8), 30)
    e('in_progress → pending', ci_bucket({'status': 'in_progress', 'conclusion': None}), 'pending')
    e('success → pass', ci_bucket({'status': 'completed', 'conclusion': 'success'}), 'pass')
    e('skipped → skipping', ci_bucket({'status': 'completed', 'conclusion': 'skipped'}), 'skipping')
    e('cancelled → cancel', ci_bucket({'status': 'completed', 'conclusion': 'cancelled'}), 'cancel')
    e('timed_out → fail', ci_bucket({'status': 'completed', 'conclusion': 'timed_out'}), 'fail')
    e('action_required → fail', ci_bucket({'status': 'completed', 'conclusion': 'action_required'}), 'fail')

    # threads_rest's resolution rule, offline: a cached resolved=true counts only at the same count
    def trs(cache, cm):
        return threads_group(cm, tcache_parse(cache), 1)[0]['resolved']
    c1, c2 = {'root': 7, 'at': '1'}, {'root': 7, 'at': '2'}
    e('cached resolved, same count → resolved', trs('T\t7\ttrue\t2', [c1, c2]), True)
    e('a reply since the cache → unresolved', trs('T\t7\ttrue\t1', [c1, c2]), False)
    e('uncached → unresolved', trs('', [c1]), False)
    e('old 3-column cache → unresolved', trs('T\t7\ttrue', [c1]), False)
    # ci_rest's merge: Actions runs from other events drop out, the newest run per key stays
    m = ci_merge([{'name': 'b', 'suite': 1, 'app': 'github-actions', 'at': '1', 'link': 'l1', 'bucket': 'fail'},
                  {'name': 'b', 'suite': 2, 'app': 'github-actions', 'at': '2', 'link': 'l2', 'bucket': 'pass'},
                  {'name': 'a', 'suite': 3, 'app': 'github-actions', 'at': '3', 'link': 'l3', 'bucket': 'fail'},
                  {'name': 'v', 'suite': 4, 'app': 'vercel', 'at': '', 'link': 'l4', 'bucket': 'pass'}],
                 [{'suite': 1, 'wf': 'W', 'event': 'pull_request'}, {'suite': 2, 'wf': 'W', 'event': 'pull_request'},
                  {'suite': 3, 'wf': 'W', 'event': 'workflow_dispatch'}],
                 [{'name': 's', 'bucket': 'pending', 'link': 'l5'}])
    e('ci_rest: newest run per name+workflow+event, dispatch runs dropped, statuses appended',
      [(x['name'], x['bucket']) for x in m], [('b', 'pass'), ('v', 'pass'), ('s', 'pending')])

    # ghx against a fake gh (offline): what gets retried, how often, and for how long.
    td = os.path.join(HERE, 'testdata')
    fk = tempfile.mkdtemp()
    saved = {k: os.environ.get(k) for k in ('PR_REVIEW_GH', 'FAKE_LOG', 'FAKE_MODE', 'FAKE_RL', 'FAKE_VER',
                                            'FAKE_NOETAG', 'FAKE_DEBUG', 'GH_RL_MAX_WAIT', 'GH_RL_DEADLINE')}
    try:
        os.environ['PR_REVIEW_GH'] = json.dumps([sys.executable, '-I', os.path.join(td, 'fake_gh.py')])
        log = os.environ['FAKE_LOG'] = os.path.join(fk, 'log')

        def calls():
            try: return len(lines(read_text(log)))
            except OSError: return 0

        def reset_log(): open(log, 'w').close()

        @contextlib.contextmanager
        def env(**kv):
            old = {k: os.environ.get(k) for k in kv}
            os.environ.update({k: str(v) for k, v in kv.items()})
            try: yield
            finally:
                for k, v in old.items():
                    if v is None: os.environ.pop(k, None)
                    else: os.environ[k] = v

        t = now()
        reset_log(); os.environ['FAKE_MODE'] = 'page502'
        with env(GH_RL_MAX_WAIT=6): ghx('--paginate', 'repos/o/r/issues/1/comments')
        e("ghx: a 502 whose page text says 'rate limit' is not retried", calls(), 1)
        reset_log(); os.environ['FAKE_MODE'] = 'primary'
        os.environ['FAKE_RL'] = f'5\t{t + 3}\t5000\t5000\t{t + 3}\t5000\t30\t{t + 3}'
        with env(GH_RL_MAX_WAIT=6): err = ghx('repos/o/r/pulls/1').err
        e('ghx: limited with budget left → one quick retry, then gives up', calls(), 2)
        e('ghx: the reset time leads the error', err[:22], 'rate limited (core, pr')
        reset_log(); os.environ['FAKE_RL'] = f'0\t{t + 300}\t5000\t5000\t{t + 300}\t5000\t30\t{t + 300}'
        t0 = time.time()
        with env(GH_RL_DEADLINE=t + 5): ghx('repos/o/r/pulls/1')
        e('ghx: reset past the deadline → fails at once', int(time.time() - t0 <= 2), 1)
        with env(GH_RL_MAX_WAIT=0):
            err = ghx('-X', 'POST', 'repos/o/r/issues/1/comments', '-f', 'body=mentions graphql here').err
        e('ghx: the bucket follows the endpoint, not a -f value', err[:18], 'rate limited (core')

        # cget against the same fake: storage, 304 replay, the round memo, pages, filters, errors.
        os.environ['FAKE_MODE'] = 'http'; C = Cget(os.path.join(fk, 'http')); reset_log()
        C.round = set(); C.changed = 0; C.cget_all('p1', 'F')
        e('cget: a first read fetches every page', f'{C.body}|{calls()}|{C.changed}', 'data-p1-F\ndata-p2-F|2|1')
        if os.name == 'nt': print('skip cget: the cache dir is private (no POSIX modes on Windows)')
        else: e('cget: the cache dir is private', oct(os.stat(C.dir).st_mode & 0o777), '0o700')
        C.round = set(); C.changed = 0; reset_log(); C.cget_all('p1', 'F')
        e('cget: next round → conditional 304s, same body',
          f'{C.body}|{calls()}|{C.changed}|' + str(read_text(log).count('If-None-Match: W/"e-p1-1"')),
          'data-p1-F\ndata-p2-F|2|0|1')
        reset_log(); m0 = C.memo; C.cget_all('p1', 'F')
        e('cget: same round → no request at all', f'{C.body}|{calls()}|{C.memo - m0}', 'data-p1-F\ndata-p2-F|0|2')
        reset_log(); C.cget('p1', 'G')
        e('cget: another filter is another entry', f'{C.body}|{calls()}', 'data-p1-G|1')
        with env(FAKE_VER=2):
            C.round = set(); C.changed = 0; C.cget('p1', 'F')
        e('cget: a new ETag → fresh read, marked changed', f'{C.body}|{C.changed}', 'data-p1-F|1')
        # Another process refreshes the shared entry (v3) after this one read v2: this process's
        # next probe gets a 304 on v3's ETag, yet v3 is news to it.
        with env(FAKE_VER=3):
            Cget(C.dir).cget('p1', 'F')
            C.round = set(); C.changed = 0; reset_log(); C.cget('p1', 'F')
            e("cget: a 304 on another process's refresh still counts as changed here",
              f'{C.changed}|' + str(read_text(log).count('If-None-Match: W/"e-p1-3"')), '1|1')
            C.round = set(); C.changed = 0; C.cget('p1', 'F')
            e('cget: ...and only once', C.changed, 0)
        # Another process caches v4, then the server goes back to v3 — what this process last read.
        with env(FAKE_VER=4): Cget(C.dir).cget('p1', 'F')
        with env(FAKE_VER=3):
            C.round = set(); C.changed = 0; C.cget('p1', 'F')
        e('cget: a 200 back to the content this process read is not a change', C.changed, 0)
        with env(FAKE_NOETAG=1):
            C.round = set(); reset_log(); C.cget('q', 'F'); C.cget('q', 'F')
        e('cget: no ETag → nothing kept, never an empty If-None-Match',
          f'{calls()}|' + str(read_text(log).count('If-None-Match')), '2|0')
        w = C.cget('fail', 'F')
        e("cget: an error returns 1 with gh's stderr", f'{int(not w)}|{C.err}', '1|gh: Server Error (HTTP 500)')

        # gh.py against the same fake (which gh.py runs as the real gh).
        p = subprocess.run([sys.executable, '-I', os.path.join(HERE, 'gh_log.py'), '--self-test'])
        if p.returncode: rc = 1
        db = os.path.join(fk, 'calls.sqlite')

        def q(sql):
            con = sqlite3.connect(db)
            try: return '\n'.join(' '.join(map(str, r)) for r in con.execute(sql))
            finally: con.close()

        reset_log()
        with env(FAKE_MODE='debug', FAKE_DEBUG=os.path.join(td, 'gh-debug.txt'), PR_REVIEW_LOG=1,
                 PR_REVIEW_LOG_DB=db):
            p = subprocess.run([sys.executable, os.path.join(HERE, 'gh.py'), 'api', 'graphql', '-f',
                                'body=SECRET-ARG'], input=b'piped\n', capture_output=True)
        e('gh.py: stdin and stdout pass through', p.stdout.decode().replace('\r\n', '\n'), 'piped\n{"ok":1}\n')
        e("gh.py: stderr is plain gh's (bodies say 'rate limit', blocks overlap)",
          p.stderr.decode().replace('\r\n', '\n'), 'gh: HTTP 502: Bad Gateway\n')
        e("gh.py: gh's exit code", p.returncode, 1)
        e('log: a row per request; 304 and gh-cache free; GraphQL cost from the used step',
          q("select intent, operation, expected_cost, coalesce(actual_cost, '-'), coalesce(cache, '-'),"
            " coalesce(rl_used, '-') from calls order by id"),
          'query repository.pullRequest.reviewThreads 1 - - 10\n'
          'mutation addPullRequestReviewThreadReply 1 1 - 11\n'
          'mutation POST /repos/{owner}/{repo}/issues/{n}/comments 1 1 - 500\n'
          'query GET /repos/{owner}/{repo}/pulls/{n} 1 0 etag 500\n'
          'query PullRequest_fields 1 0 gh -\n'
          'query PullRequest_fields2 1 0 gh -\n'
          'mutation addComment 1 1 - 12')
        e('log: query variables and query-string kept, as rows',
          ' '.join(lines(q("select name || '=' || value from request_params order by request_id, name"))) + ' ',
          'n=3 owner="o" per_page=100 ')
        con = sqlite3.connect(db)
        try: e('log: no mutation text anywhere (variables, bodies, argv)', sum('SECRET' in x for x in con.iterdump()), 0)
        finally: con.close()
        # In-process run(): the scripts' path, with the script and the caller recorded.
        with env(FAKE_MODE='debug', FAKE_DEBUG=os.path.join(td, 'gh-debug.txt'), PR_REVIEW_LOG=1,
                 PR_REVIEW_LOG_DB=db, PR_REVIEW_LOG_OUTER=json.dumps(['pr_ops.py', 'sync', 'o/r', '5', '--loop'])):
            old, gh.SCRIPT = gh.SCRIPT, 'pr_state.py'
            try: r = ghx('graphql', '-f', 'query=x', no_wait=True)
            finally: gh.SCRIPT = old
        e('run(): stdout and plain stderr', f'{chomp(r.out)}|{r.err}', '{"ok":1}|gh: HTTP 502: Bad Gateway')
        e('log: script, outer command, caller and repo/pr of an in-process call',
          q('select distinct script, command, caller, repo, pr from calls where invocation_id = (select max(id) from invocations)'),
          'pr_state.py pr_ops.py sync --loop self_test o/r 5')
    finally:
        for k, v in saved.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        C = Cget()
        shutil.rmtree(fk, ignore_errors=True)
    return rc


if __name__ == '__main__':
    stdio_utf8()
    if sys.argv[1:] == ['--self-test']:
        check_env()
        sys.exit(self_test())
    print(__doc__.strip(), file=sys.stderr)
    sys.exit(2)
