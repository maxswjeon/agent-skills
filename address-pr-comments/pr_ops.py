#!/usr/bin/env python3
"""pr_ops.py — the deterministic half of address-pr-comments / loop-pr-comments.

The model keeps every judgment (triage, fixes, reply wording, judge verdicts, report
prose). Everything mechanical lives here: paginated queries, comment stripping, quoting,
label bookkeeping, and the comment formats pr_state.py parses back. State is always read
through pr_state.py (the oracle); this script never re-derives a decision, it only maps
the oracle's answer to side effects (`sync`).

Invariants worth knowing before editing:
  - `sync` gate order: waived > converged > closed > error > judge_due (--loop) > action.
    A waived PR gets no side effects at all. Convergence outranks a due judge.
  - review-converged and the visible "## Review loop summary" follow the oracle: converged
    adds the label; address/conflict/trigger_review on a labelled PR hides the summaries,
    then drops the label — and keeps the label if hiding failed, so the next sync retries.
  - `reply` resolves only when the reply (or, for a resolve-only item, the thread's last
    comment) cites "Fixed in <sha>" for a commit on the PR head — the regex pr_report.py
    uses for its Fixed list. Reply and resolve are separate calls reported separately
    (`replied`, `resolved`), so a retry never double-posts.
  - judge/reset bodies must open with "> **" — pr_state.py keys on that prefix.
  - Rate limits (gh_rl.py): REST wherever it is exact (PR, labels, comments, issues);
    GraphQL only for threads, resolve and minimize, with a REST fallback for thread
    reads and replies. Foreground commands fail within ~90s naming the reset; `sync` turns
    that into next=rate_limited. A rate-limited write fails fast (no_wait) so its
    result line always prints before the tool timeout.
Requires Python 3.10+ (stdlib only) and gh. --self-test asserts the pure parts.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path: sys.path.insert(0, HERE)
import gh  # noqa: E402
import gh_rl  # noqa: E402
from gh_rl import (FIXED_RE, alt, ascii_lower, chomp, ghx, jdump, jsonl, now, read_text,  # noqa: E402
                   rl_kind, rl_status, rl_until, say, truthy, who)

STATE = os.path.join(HERE, 'pr_state.py')
SUMMARY_H = '## Review loop summary'
WAIVE_H = '## Known limitations (review waived)'


class Die(Exception):
    pass


def die(msg):
    raise Die(msg)


def usage():
    return read_text(os.path.join(HERE, 'pr-ops-usage.txt'))


class Ctx:
    repo = pr = owner = name = ''
    me = ''
    ign, ign_raw, loop = [], [], 0


X = Ctx()


def need_pr(a, b):
    if not ('/' in (a or '') and re.fullmatch(r'[0-9]+', b or '')):
        die(f'need <owner/repo> <pr>, got: {a or ""} {b or ""}')
    X.repo, X.pr = a, b
    X.owner, X.name = a.split('/', 1)[0], a.rsplit('/', 1)[-1]


def parse_flags(args):
    X.ign, X.ign_raw, X.loop = [], [], 0
    it = iter(args)
    for a in it:
        if a == '--ignore':
            v = next(it, '')
            if not v.strip(): die('empty --ignore phrase would mute every thread')
            X.ign += ['--ignore', v]; X.ign_raw.append(v)
        elif a == '--loop': X.loop = 1
        else: die(f'unknown argument: {a}')


def me():
    r = ghx('user', '--jq', '.login|ascii_downcase')
    X.me = r.out if r.rc == 0 else ''


def post_comment(body):
    """body → {ok,url}; REST."""
    r = ghx('-X', 'POST', f'repos/{X.repo}/issues/{X.pr}/comments', '-f', f'body={body}', '--jq', '{ok:true,url:.html_url}')
    if r.rc != 0: die(f'comment: {r.both[:300]}')
    say(r.out)


# ------------------------------------------------------------------ pure parts
def plan(st, labels, loop):
    """sync's decision: oracle JSON in, {next, ops} out."""
    def has(l): return l in labels
    a = st.get('action')
    if truthy(st.get('waived')) and a != 'error': nxt = 'waive'
    elif a == 'converged': nxt = 'report'
    elif a == 'closed': nxt = 'stop'
    elif a == 'error': nxt = 'rate_limited' if re.search('rate limit', str(alt(st.get('error'), '')), re.I) else 'error'
    elif loop and truthy(st.get('judge_due')): nxt = 'judge'
    elif a == 'no_reviewer': nxt = 'blocked'
    elif a in ('address', 'conflict'): nxt = a
    else: nxt = 'wait'
    if nxt == 'waive' or a == 'error': ops = []
    elif a == 'converged':
        ops = ([] if has('review-converged') else ['label:review-converged']) + \
              ['unlabel:' + l for l in ('review-blocked', 'review-waived') if has(l)]
    else:
        ops = (['hide', 'unlabel:review-converged']
               if a in ('address', 'conflict', 'trigger_review') and has('review-converged') else []) + \
              (['trigger'] if a == 'trigger_review' and nxt == 'wait' else [])
    return {'next': nxt, 'ops': ops}


# Thread / review-body cleanup: drop HTML comments and Codex boilerplate, keep severity.
def clean(s):
    s = re.sub(r'<!--[\s\S]*?-->', '', s or '')
    s = re.sub(r'\*\*<sub><sub>!\[(?P<s>P[0-3]) Badge\]\([^)]*\)</sub></sub>\s*', r'[\g<s>] **', s)
    s = re.sub(r'\s*Useful\? React with 👍 / 👎\.?', '', s)
    return re.sub(r'^\s+|\s+$', '', s)


def strip_review(s):
    s = re.sub(r'<details>[\s\S]*</details>', '', s or '')
    s = re.sub(r'<!--[\s\S]*?-->', '', s)
    s = re.sub(r'### 💡 Codex[^\n]*Review', '', s)
    s = re.sub(r'Here are some automated[^\n]*review suggestions for this pull request.', '', s)
    s = re.sub(r'\*\*Reviewed commit:\*\*[^\n]*', '', s)
    return re.sub(r'^\s+|\s+$', '', s)


def authorside(login, author, me_):
    return login == author or (me_ != '' and login == me_)


LOOPMARKER = re.compile(r'^(## |> \*\*)(review (loop summary|train reset|train judge)|known limitations)')
TRIGGER = re.compile(r'^\s*@(chatgpt-codex-connector|codex)\s+review\b')


def loopmarker(body): return LOOPMARKER.search(ascii_lower(body)) is not None


def trigger(body): return TRIGGER.search(ascii_lower(body)) is not None


def fmt_judge(r='', v='', w='', p='', reason='', k='', c=''):
    """round VERDICT findings p1 reason [issue concern] → the judge comment body."""
    v, reason = v.upper(), reason.replace('\n', ' ')
    if not (re.fullmatch(r'[0-9]+', r) and re.fullmatch(r'[0-9]+', w) and re.fullmatch(r'[0-9]+', p)):
        die('round, findings and p1 must be integers')
    if not reason: die('judge needs a reason')
    if v == 'ISSUE':
        if not (re.fullmatch(r'[0-9]+', k) and c): die('ISSUE needs <issue#> <concern>')
    elif v not in ('CONTINUE', 'SPLIT', 'STOP'):
        die('verdict must be CONTINUE, ISSUE, SPLIT or STOP')
    b = f'> **Review train judge — round {r}: {v}** — {w} findings, {p} P1 in window; {reason}'
    if v == 'ISSUE': b += f'; issue #{k}: ' + c.replace('\n', ' ')
    return b


def fixed_sha(s):
    m = FIXED_RE.findall(s or '')
    return m[-1] if m else ''


# ------------------------------------------------------------------ commands
def cmd_resolve(a=''):
    if re.match(r'https?://', a) and not re.match(r'https://github\.com/', a):
        die(f'only github.com PRs are supported: {a}')
    m = re.match(r'https://github\.com/([^/]+/[^/]+)/pull/([0-9]+)', a)
    if m:   # REST: no GraphQL needed
        r = ghx(f'repos/{m[1]}/pulls/{m[2]}', '--jq', '''{number, url: .html_url,
          headRefName: .head.ref, baseRefName: .base.ref,
          state: (if .merged_at then "MERGED" else (.state | ascii_upcase) end)}''')
        if r.rc != 0: die(f'pulls: {r.both[:300]}')
        v = r.out
    else:
        r = gh.run(['pr', 'view'] + ([a] if a else []) + ['--json', 'number,url,headRefName,baseRefName,state'])
        v = r.out if r.rc == 0 else r.both
        if r.rc != 0:
            die(f'gh pr view: {v[:300]}' + (' — pass the PR URL to resolve over REST' if rl_kind(v) != 'none' else ''))
    br, clean_ = '', False
    if git('rev-parse', '--git-dir').returncode == 0:
        br = chomp(git('rev-parse', '--abbrev-ref', 'HEAD').stdout)
        clean_ = git('status', '--porcelain').stdout.strip('\n') == ''
    try:
        j, _ = json.JSONDecoder().raw_decode(v.lstrip())
        if not isinstance(j, dict): raise ValueError
    except ValueError:
        die(f'could not parse the PR: {v[:200]}')
    # The base repo comes from the URL: headRepository is the fork on a fork PR.
    m = re.search(r'https?://[^/]+/(?P<r>[^/]+/[^/]+)/pull/', str(j.get('url') or ''))
    if m:
        say(jdump({'repo': m['r'], 'pr': j.get('number'), 'url': j.get('url'), 'state': j.get('state'),
                   'head_ref': j.get('headRefName'), 'base_ref': j.get('baseRefName'),
                   'branch': br, 'clean': clean_, 'checkout_ok': br == j.get('headRefName') and clean_}))
    if not str(j.get('url') or '').startswith('https://github.com/'):
        die(f'only github.com PRs are supported: {j.get("url") if j.get("url") is not None else "null"}')


def git_cmd():
    """git by absolute path (gh.which_trusted): a bare 'git' would run a checkout's git.exe on Windows."""
    g = gh.which_trusted('git')
    if not g: die('git: not found on PATH (the current directory is not searched)')
    return g


def git(*args):
    return subprocess.run([git_cmd(), *args], capture_output=True, text=True, encoding='utf-8', errors='replace')


def cmd_feedback(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2]); parse_flags(args[2:]); me()
    r = ghx(f'repos/{X.repo}/pulls/{X.pr}')
    if r.rc != 0: die(f'pulls: {r.both[:300]}')
    pr = json.loads(r.out)
    author, head = who((pr.get('user') or {}).get('login')), gh_rl.tostring((pr.get('head') or {}).get('sha'))
    ig = [ascii_lower(x) for x in X.ign_raw if x]
    ok, threads, tsrc = gh_rl.threads_read(X.repo, X.pr, 30)
    if not ok: die(f'threads: {str(threads)[:300]}')
    r = ghx('--paginate', f'repos/{X.repo}/issues/{X.pr}/comments', '--jq',
            r'.[] | {id, user: .user.login, bot: (.user.login | test("\\[bot\\]$")), at: .created_at, url: .html_url, body}')
    if r.rc != 0: die(f'comments: {r.both[:300]}')
    cm = jsonl(r.out)
    r = ghx('--paginate', f'repos/{X.repo}/pulls/{X.pr}/reviews', '--jq',
            '.[] | {id, user: .user.login, state, at: (.submitted_at // ""), url: .html_url, body}')
    if r.rc != 0: die(f'reviews: {r.both[:300]}')
    rv = jsonl(r.out)
    ok, checks, csrc = gh_rl.ci_checks(X.repo, X.pr, head)
    if not ok: die(f'checks: {str(checks)[:300]}')
    fails = []
    for row in checks:
        if row.get('bucket') not in ('fail', 'cancel'): continue
        m = re.search(r'/job/(?P<j>[0-9]+)', str(alt(row.get('link'), '')))
        tail = ''
        if m:
            log = gh.run(['run', 'view', '--job', m['j'], '--repo', X.repo, '--log-failed']).out
            ls = log.split('\n')
            if log.endswith('\n'): ls.pop()
            ls = [ln if '\t' not in ln else '\t'.join(ln.split('\t')[2:]) for ln in ls]       # cut -f3-
            ls = [re.sub(r'^[0-9]{4}-[0-9-]+T[0-9:.]+Z ?', '', ln) for ln in ls][-40:]   # sed, tail -n 40
            tail = chomp('\n'.join(ln[:300] for ln in ls)) if log else ''                # cut -c1-300
        fails.append({**row, 'log_tail': tail})
    say(jdump(feedback_doc(author, X.me, head, ig, fails, tsrc, csrc, threads, cm, rv)))


def feedback_doc(au, mm, head, ig, fails, tsrc, csrc, threads, cm, rv):
    """feedback's pure part: what the model triages."""
    def aside(u): return authorside(who(u), au, mm)
    # Author-side answer clock: the newest non-marker, non-trigger comment by the author/operator.
    last = max([c.get('at') for c in cm if not truthy(c.get('bot')) and aside(c.get('user'))
                and not loopmarker(alt(c.get('body'), '')) and not trigger(alt(c.get('body'), ''))], default=None) or ''
    out_th = []
    for t in threads:
        if truthy(t.get('resolved')): continue
        if authorside(who(alt(t.get('last_by'), '')), au, mm): continue
        c0 = (t.get('comments') or [{}])[0] or {}
        hay = ascii_lower(str(alt(t.get('path'), '')) + ' ' + str(alt(c0.get('body'), '')))
        if any(i in hay for i in ig): continue
        out_th.append({'id': t.get('id'), 'root': t.get('root'), 'url': t.get('url'), 'path': t.get('path'),
                       'line': t.get('line'), 'outdated': t.get('outdated'), 'thumbs_down': t.get('thumbs_down'),
                       'count': t.get('count'),
                       'comments': [{'by': who(alt(c.get('by'), '')), 'body': clean(c.get('body'))}
                                    for c in t.get('comments') or []]})
    # Bot bodies are template unless > 50 chars survive stripping; a human CHANGES_REQUESTED
    # always shows (the oracle keeps saying address until it is answered).
    bodies = []
    for v in rv:
        if aside(v.get('user')) or not (str(v.get('at')) > last): continue
        b = strip_review(v.get('body'))
        if v.get('state') == 'CHANGES_REQUESTED' or \
                len(re.sub(r'\s', '', b)) > (50 if str(v.get('user')).endswith('[bot]') else 0):
            bodies.append({'id': v.get('id'), 'user': v.get('user'), 'state': v.get('state'), 'url': v.get('url'), 'body': b})
    comments = [{'id': c.get('id'), 'user': c.get('user'), 'url': c.get('url'), 'body': c.get('body')} for c in cm
                if not truthy(c.get('bot')) and not aside(c.get('user')) and not trigger(alt(c.get('body'), ''))
                and str(c.get('at')) > last]
    return ({'head': head[:7], 'sources': {'threads': tsrc, 'ci': csrc}, 'threads': out_th,
               'review_bodies': bodies, 'comments': comments, 'failing_checks': fails})


class Err(Exception):
    pass


def reply_post(thread, root, body):
    """GraphQL; REST via the root comment when limited. Raises Err."""
    if thread:
        r = ghx('graphql', '-f', f't={thread}', '-f', f'b={body}', '-f', '''query=mutation($t:ID!,$b:String!){
      addPullRequestReviewThreadReply(input:{pullRequestReviewThreadId:$t, body:$b}){ comment{ id } } }''',
                no_wait=True)
        if r.rc == 0: return
        if rl_kind(r.err) == 'none': raise Err(r.err[:300])
        if not root:
            try:
                for ln in read_text(gh_rl.tcache_file(X.repo, X.pr)).split('\n'):
                    f = ln.split('\t')
                    if f[0] == thread and len(f) > 1: root = f[1]; break
            except OSError:
                pass
    if not root:
        raise Err(f'GraphQL is rate-limited and {thread} has no known root comment; re-send with "root" from feedback')
    r = ghx('-X', 'POST', f'repos/{X.repo}/pulls/{X.pr}/comments/{root}/replies', '-f', f'body={body}')
    if r.rc != 0: raise Err(r.err[:300])


def resolve_thread(thread):
    """GraphQL only: REST cannot resolve. Raises Err."""
    r = ghx('graphql', '-f', f't={thread}', '-f',
            'query=mutation($t:ID!){ resolveReviewThread(input:{threadId:$t}){ thread{ isResolved } } }', no_wait=True)
    if r.rc != 0: raise Err(r.err[:300])


def jraw(v):
    """jq -r '.x // empty'."""
    return '' if not truthy(v) else gh_rl.tostring(v)


def cmd_reply(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    me()
    r = ghx(f'repos/{X.repo}/pulls/{X.pr}', '--jq', '.head.sha')
    if r.rc != 0: die(f'pulls: {r.both[:300]}')
    head, i, failed, onpr = r.out, 0, 0, {}
    for line in gh_rl.read_stdin().split('\n'):
        line = line.rstrip('\r')
        if not line.strip(): continue
        i += 1; err = ''; rep = resd = False
        try: item = json.loads(line)
        except ValueError: item = None
        if not isinstance(item, dict):
            err = 'not a JSON object'
        else:
            t, rv, root, b = jraw(item.get('thread')), jraw(item.get('review')), jraw(item.get('root')), jraw(item.get('body'))
            res = item.get('resolve') is True
            if root and not re.fullmatch(r'[0-9]+', root): err = '"root" must be a number'
            elif not t and not root and not re.fullmatch(r'[0-9]+', rv): err = 'item needs "thread", "root" or a numeric "review"'
            elif res and not t: err = 'resolve needs "thread"'
            elif not b and not res: err = 'item needs a non-empty body'
            sha = ''
            if not err and res:
                # Resolving needs GraphQL: check the budget before posting anything, so a re-send is safe.
                f = (rl_status() or '').split('\t')
                g = f[3] if len(f) > 3 else ''
                if g and not ((gh_rl._int(g) or 0) > 0):
                    err = f'GraphQL rate limit exhausted{rl_until("graphql")}; nothing posted — re-send after the reset'
                src = b
                if not err and not b:   # resolve-only: our own last comment must cite the fix
                    q = ghx('graphql', '-f', f't={t}', '-f', '''query=query($t:ID!){ node(id:$t){ ... on PullRequestReviewThread{
                  comments(last:1){ nodes{ author{ login } body } } } } }''',
                            '--jq', '.data.node.comments.nodes[0] | ((.author.login // "") | ascii_downcase) + "\\t" + (.body // "")')
                    if q.rc != 0: err = f'could not read the thread: {q.both[:200]}'
                    else:
                        src = q.out
                        if not X.me: err = "could not read your login, so the thread's last comment can't be checked; try again"
                        elif src.split('\t', 1)[0] != X.me:
                            err = "resolve-only needs your own 'Fixed in <sha>' reply as the thread's last comment"
                        src = src.split('\t', 1)[1] if '\t' in src else src
                if not err:
                    sha = fixed_sha(src)
                    if not sha:
                        err = "resolve needs 'Fixed in <sha>' (in the body, or as the thread's last comment); explain/defer replies stay open"
                if not err and sha not in onpr:
                    c = ghx(f'repos/{X.repo}/compare/{sha}...{head}', '--jq', '.status')
                    st = c.out if c.rc == 0 else c.both
                    if st in ('ahead', 'identical'): onpr[sha] = 1
                    elif st in ('behind', 'diverged') or 'HTTP 404' in st: onpr[sha] = 0   # 404: GitHub has never seen it
                    else: err = f'could not verify {sha} against the PR head: {st[:200]}'
                if not err and onpr.get(sha) == 0: err = f'cited {sha} is not on the PR head ({head[:7]}) — push first'
            if not err and b:
                try:
                    if t or root: reply_post(t, root, b)
                    else:
                        p = ghx('-X', 'POST', f'repos/{X.repo}/issues/{X.pr}/comments', '-f',
                                f'body=Re: [review](https://github.com/{X.repo}/pull/{X.pr}#pullrequestreview-{rv})\n\n{b}')
                        if p.rc != 0: raise Err(p.err[:300])
                    rep = True
                except Err as e:
                    err = str(e)
            if not err and res:
                try: resolve_thread(t); resd = True
                except Err as e: err = f'resolve failed: {e}'
        if err: failed += 1
        say(jdump({'item': i, 'ok': err == '', 'replied': rep, 'resolved': resd, **({} if not err else {'error': err})}))
    return 0 if failed == 0 else 1


def cmd_push(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    p = subprocess.run([git_cmd(), 'push'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    out = chomp(p.stdout.decode('utf-8', errors='replace'))
    if p.returncode != 0: die(f'push failed: {out[-300:]}')
    l = chomp(git('rev-parse', 'HEAD').stdout)
    rr = ''
    for _ in range(5):   # the PR's head ref lags the push by a moment
        r = ghx(f'repos/{X.repo}/pulls/{X.pr}', '--jq', '.head.sha')
        rr = r.out
        if l == rr:
            say(jdump({'ok': True, 'sha': l[:7]})); return 0
        time.sleep(2)
    die(f'pushed, but the PR head is {rr[:7]} and local HEAD is {l[:7]} — wrong branch or remote?')


def hide_summaries():
    """Minimize every visible "## Review loop summary" as OUTDATED. Raises Err if any fails."""
    r = ghx('graphql', '--paginate', '-f', '''query=
    query($owner:String!,$repo:String!,$number:Int!,$endCursor:String){
      repository(owner:$owner,name:$repo){ pullRequest(number:$number){
        comments(first:100, after:$endCursor){ pageInfo{ hasNextPage endCursor }
          nodes{ id isMinimized viewerCanMinimize body } } } } }''',
            '-F', f'owner={X.owner}', '-F', f'repo={X.name}', '-F', f'number={X.pr}',
            '--jq', '''.data.repository.pullRequest.comments.nodes[]
          | select(.viewerCanMinimize and (.isMinimized | not) and (.body | startswith("## Review loop summary"))) | .id''')
    if r.rc != 0: raise Err(r.both[:300])
    bad = False
    for i in r.out.split():
        m = ghx('graphql', '-f', f'id={i}', '-f', '''query=mutation($id:ID!){
      minimizeComment(input:{subjectId:$id, classifier:OUTDATED}){ minimizedComment{ isMinimized } } }''')
        if m.rc != 0: bad = True
    if bad: raise Err('')


def hide_ok():
    try: hide_summaries(); return True, ''
    except Err as e: return False, str(e)


def label_add(name, color, desc):
    """REST."""
    gh.run(['label', 'create', name, '--repo', X.repo, '--color', color, '--description', desc, '--force'])
    return ghx('-X', 'POST', f'repos/{X.repo}/issues/{X.pr}/labels', '-f', f'labels[]={name}').rc == 0


def label_rm(name):
    """404 = not on the PR any more, which is the goal."""
    r = ghx('-X', 'DELETE', f'repos/{X.repo}/issues/{X.pr}/labels/{urllib.parse.quote(name, safe="")}')
    return r.rc == 0 or 'HTTP 404' in r.both


def oracle(*extra):
    p = subprocess.run([sys.executable, STATE, X.repo, X.pr, *extra], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
    return chomp(p.stdout.decode('utf-8', errors='replace'))


def parse_oracle(s):
    try:
        v = json.loads(s)
        if isinstance(v, dict) and truthy(v.get('action')): return v
    except ValueError:
        pass
    return None


def sync():
    """→ (output object, ok)."""
    raw = oracle(*X.ign)
    st = parse_oracle(raw) or {'action': 'error', 'error': f'oracle: {raw[:300]}'}
    labels = []
    if st.get('action') != 'error':
        r = ghx(f'repos/{X.repo}/issues/{X.pr}/labels', '--jq', '[.[].name]')
        try:
            if r.rc != 0: raise ValueError
            labels = json.loads(r.out)
        except ValueError:
            st = {**st, 'oracle_action': st.get('action'), 'action': 'error', 'error': f'labels: {r.both[:300]}'}
            labels = []
    pl = plan(st, labels, X.loop == 1)
    did, h_ok = [], True
    for op in pl['ops']:
        if os.environ.get('PR_OPS_DRY_RUN'):   # testing: plan only
            did.append(f'{op}:dry-run'); continue
        if op == 'trigger':
            ok = ghx('-X', 'POST', f'repos/{X.repo}/issues/{X.pr}/comments', '-f', 'body=@codex review').rc == 0
        elif op == 'hide':
            h_ok = ok = hide_ok()[0]
        elif op == 'label:review-converged':
            ok = label_add('review-converged', '0e8a16', 'Review loop converged; no open actionable feedback')
        elif op == 'unlabel:review-converged':
            ok = h_ok and label_rm('review-converged')   # keep it until the summary is hidden
        elif op.startswith('unlabel:'):
            ok = label_rm(op[len('unlabel:'):])
        else:
            ok = True
        did.append(op if ok else f'{op}:failed')
    out = {'next': pl['next'], 'did': did}
    out.update(st)
    return out, out['next'] not in ('error', 'rate_limited')


def cmd_sync(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2]); parse_flags(args[2:])
    out, ok = sync()
    say(jdump(out))
    return 0 if ok else 1


def cmd_block(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    if not label_add('review-blocked', 'd73a4a', 'Review loop blocked by Codex or devbox problems'):
        die('could not add review-blocked')
    say(jdump({'ok': True}))


def cmd_unblock(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    if not label_rm('review-blocked'): die('could not remove review-blocked')
    say(jdump({'ok': True}))


def cmd_reset(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    what = args[2] if len(args) > 2 else ''
    if not what: die('reset needs <what the user asked for>')
    post_comment('> **Review train reset** — ' + what.replace('\n', ' '))


def cmd_judge(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    a = list(args[2:])
    if len(a) < 5: die('judge <repo> <n> <train_rounds> <VERDICT> <findings> <p1> <reason> [<issue#> <concern>]')
    post_comment(fmt_judge(*a[:7]))


def cmd_issue(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    r_, title, file = (list(args[2:5]) + ['', '', ''])[:3]
    if not (re.fullmatch(r'[0-9]+', r_) and title and os.path.isfile(file)):
        die('issue <repo> <n> <train_rounds> <title> <body-file> [<thread-id>…]')
    threads = list(args[5:]); me()
    if not X.me: die("could not read the operator's login")
    first = f'Follow-up from #{X.pr} (review train round {r_})'
    # Dedupe on the REST issue list, not the search index (it lags new issues): a crash between
    # create and the judge comment must not open a second issue.
    r = ghx(f'repos/{X.repo}/issues?state=all&creator={X.me}&sort=created&direction=desc&per_page=100')
    if r.rc != 0: die(f'issue list: {r.both[:300]}')
    k = next((x.get('number') for x in json.loads(r.out)
              if x.get('pull_request') is None and str(alt(x.get('body'), '')).startswith(first)), None)
    k = '' if k is None else str(k)
    if not k:
        fd, tmp = tempfile.mkstemp()
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(f'{first}\n\n'.encode()); f.write(open(file, 'rb').read())
            c = ghx('-X', 'POST', f'repos/{X.repo}/issues', '-f', f'title={title}', '-F', f'body=@{tmp}', '--jq', '.number')
        finally:
            os.remove(tmp)
        k = c.out if c.rc == 0 else c.both
        if not (c.rc == 0 and re.fullmatch(r'[0-9]+', k)): die(f'issue create: {k[:300]}')
    # Reply only, never resolve: the thread becomes answered_open and stops counting.
    failed = []
    for t in threads:
        try: reply_post(t, '', f'Tracked in #{k} — out of scope for this PR.')
        except Err: failed.append(t)
    # Re-run with only failed_threads: the issue is found again, the others aren't re-replied.
    say(jdump({'ok': not failed, 'issue': int(k), 'failed_threads': failed}))
    return 0 if not failed else 1


def first_line(path):
    with open(path, 'rb') as f:
        return f.readline().decode('utf-8', errors='replace').rstrip('\n').rstrip('\r')


def cmd_post_summary(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    f = args[2] if len(args) > 2 else ''
    if not os.path.isfile(f): die(f'post-summary <repo> <n> <file> [--ignore P]…: no such file: {f}')
    parse_flags(args[3:])
    if first_line(f) != SUMMARY_H: die(f"first line must be exactly '{SUMMARY_H}'")
    body = read_text(f)
    if '<FILL' in body or 'SOURCE MATERIAL' in body: die(f'unfilled <FILL> slot or SOURCE MATERIAL block left in {f}')
    ok, e = hide_ok()
    if not ok: die(f'could not hide the earlier summaries: {e}')
    r = ghx('-X', 'POST', f'repos/{X.repo}/issues/{X.pr}/comments', '-F', f'body=@{f}', '--jq', '.html_url')
    if r.rc != 0: die(f'post: {r.both[:300]}')
    # Re-run the oracle: feedback that raced the convergence snapshot must be caught.
    X.loop = 1
    s, _ = sync()
    say(jdump({'posted': r.out, 'sync': s}))


def cmd_waive(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    f = args[2] if len(args) > 2 else ''
    me()
    if not os.path.isfile(f): die(f'no such file: {f}')
    if first_line(f) != WAIVE_H: die(f"first line must be exactly '{WAIVE_H}'")
    if not X.me: die("could not read the operator's login")
    r = ghx('--paginate', f'repos/{X.repo}/issues/{X.pr}/comments', '--jq',
            '.[] | {id, u: (.user.login | ascii_downcase), b: (.body // "")[0:60]}')
    if r.rc != 0: die(f'comments: {r.both[:300]}')
    mine = [x for x in jsonl(r.out) if x.get('u') == X.me and str(x.get('b')).startswith(WAIVE_H)]
    cid = mine[-1].get('id') if mine else None
    if cid is not None:
        o = ghx('-X', 'PATCH', f'repos/{X.repo}/issues/comments/{cid}', '-F', f'body=@{f}', '--jq', '.html_url')
        if o.rc != 0: die(f'update: {o.both[:300]}')
        how = 'updated'
    else:
        o = ghx('-X', 'POST', f'repos/{X.repo}/issues/{X.pr}/comments', '-F', f'body=@{f}', '--jq', '.html_url')
        if o.rc != 0: die(f'post: {o.both[:300]}')
        how = 'created'
    if not label_add('review-waived', 'fbca04', 'Codex review loop waived; see Known limitations comment'):
        die('could not add review-waived')
    probs = []   # the summary goes before the label, as in sync; a rerun retries both
    ok, e = hide_ok()
    if ok:
        if not label_rm('review-converged'): probs.append('could not remove review-converged')
    else:
        probs.append(f'could not hide the convergence summary: {e}')
    if not label_rm('review-blocked'): probs.append('could not remove review-blocked')
    say(jdump({'ok': not probs, 'comment': how, 'url': o.out, **({'problems': probs} if probs else {})}))
    return 0 if not probs else 1


def cmd_settle(*args):
    need_pr(*(list(args[:2]) + ['', ''])[:2])
    end = now() + 4800                         # ~80 min, wall clock
    os.environ['GH_RL_DEADLINE'] = str(end)    # background: rate limits may be slept out, not past it
    v = None
    while now() < end:
        raw = oracle()
        v = parse_oracle(raw)
        # Settled: CI finished, HEAD got a review or a converging signal, nothing in flight.
        if v and v.get('action') != 'error' and v.get('ci_pending') == 0 \
                and (truthy(v.get('head_reviewed')) or str(alt(v.get('converged_by'), '')) != '') \
                and not truthy(v.get('eyes_active')) and str(alt((v.get('code_review') or {}).get('status'), '')) != 'running':
            say(jdump({'settled': True, **v})); return 0
        iv = gh_rl.rl_interval(150, 7, 2)
        if now() + iv > end: break
        time.sleep(iv)
    say(jdump({'settled': False, **(v or {})}))
    return 0


# ------------------------------------------------------------------ self-test
def self_test():
    rc = 0

    def p(want_next, want_ops, label, st, labels=None, loop=False):
        nonlocal rc
        r = plan(json.loads(st), json.loads(labels or '[]'), loop)
        got = r['next'] + ' ' + ','.join(r['ops'])
        if got == f'{want_next} {want_ops}': print(f'ok   {label}')
        else: print(f"FAIL {label}: got '{got}', want '{want_next} {want_ops}'"); rc = 1
    p('waive', '', 'waived: no side effects at all', '{"action":"address","waived":true,"judge_due":true}', '["review-converged"]', True)
    p('report', 'label:review-converged', 'converged: add the label', '{"action":"converged","waived":false,"judge_due":false}')
    p('report', 'unlabel:review-blocked', 'converged: drop blocked, keep label', '{"action":"converged","waived":false,"judge_due":false}', '["review-converged","review-blocked"]')
    p('report', 'label:review-converged', 'converged outranks a due judge', '{"action":"converged","waived":false,"judge_due":true}', '[]', True)
    p('address', 'hide,unlabel:review-converged', 'regression: hide summary, drop label', '{"action":"address","waived":false,"judge_due":false}', '["review-converged"]')
    p('address', '', 'address on an unlabelled PR: nothing', '{"action":"address","waived":false,"judge_due":false}')
    p('judge', '', 'loop + judge due: hold the trigger', '{"action":"trigger_review","waived":false,"judge_due":true}', '[]', True)
    p('wait', 'trigger', 'no --loop: judge_due is ignored', '{"action":"trigger_review","waived":false,"judge_due":true}')
    p('wait', 'hide,unlabel:review-converged,trigger', 'new HEAD on a converged PR', '{"action":"trigger_review","waived":false,"judge_due":false}', '["review-converged"]')
    p('wait', '', 'wait: nothing', '{"action":"wait","waived":false,"judge_due":false}')
    p('blocked', '', 'no_reviewer -> blocked', '{"action":"no_reviewer","waived":false,"judge_due":false}')
    p('stop', '', 'closed -> stop', '{"action":"closed","waived":false,"judge_due":false}')
    p('error', '', 'error, even on a waived PR', '{"action":"error","waived":true}')
    p('rate_limited', '', 'rate-limit error -> rate_limited', '{"action":"error","error":"threads: rate limited (graphql, primary) until 2026-11-03T18:00:00Z"}')
    p('error', '', 'label-read error keeps no ops', '{"action":"error","oracle_action":"converged","error":"labels: HTTP 502"}', '[]', True)
    p('conflict', '', 'conflict', '{"action":"conflict","waived":false,"judge_due":false}')

    # The oracle's marker parsing (mirror of pr_state.py's `marker` jq) must read our formats back.
    def mk(b):
        m = ascii_lower(b)
        m = re.sub(r'^(## |> \*\*)', '', m) if re.match(r'^(## |> \*\*)', m) else ''
        kind = 'reset' if m.startswith('review train reset') else 'judge' if m.startswith('review train judge') else '-'
        n = re.match(r'review train judge . round (?P<n>[0-9]+)', m)
        v = re.match(r'review train judge . round [0-9]+: (?P<v>[a-z]+)', m)
        return f'{kind} {n["n"] if n else "0"} {v["v"] if v else "-"}'

    def e(label, got, want):
        nonlocal rc
        if got == want: print(f'ok   {label}')
        else: print(f"FAIL {label}: got '{got}', want '{want}'"); rc = 1

    def bad(*a):
        try: fmt_judge(*a); return 'true'
        except Die: return 'false'
    e('judge marker round+verdict', mk(fmt_judge('10', 'continue', '7', '1', 'shrinking')), 'judge 10 continue')
    e('ISSUE marker + issue suffix', mk(fmt_judge('15', 'ISSUE', '13', '2', 'one concern', '42', 'retries')), 'judge 15 issue')
    e('ISSUE suffix text', (re.search(r'issue #42: retries$', fmt_judge('15', 'ISSUE', '13', '2', 'x', '42', 'retries')) or [''])[0],
      'issue #42: retries')
    e('reset marker', mk('> **Review train reset** — add SSO'), 'reset 0 -')
    e('bad verdict rejected', bad('5', 'MAYBE', '1', '0', 'x'), 'false')
    e('ISSUE without issue rejected', bad('5', 'ISSUE', '1', '0', 'x'), 'false')

    e('Fixed in `sha` parsed', fixed_sha('Fixed in `b166d0d3`. Redacted.'), 'b166d0d3')
    e("'Not fixed in' ignored", fixed_sha('Not fixed in abc1234; leaving open'), '')
    e('last Fixed in wins', fixed_sha('Fixed in 1111111, then fixed in 2222222'), '2222222')
    e('multi-line body', fixed_sha('Thanks.\n\nFixed in abcdef1: moved it.'), 'abcdef1')

    body = ('**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-orange?style=flat)</sub></sub>  Redact tokens**\n\n'
            'Text.\n\nUseful? React with 👍 / 👎.\n\n<!-- codex-code-review-finding:v1 -->')
    e('codex finding cleaned', clean(body), '[P1] **Redact tokens**\n\nText.')
    e('review body stripped to nothing',
      strip_review('<!-- codex-review-receipt:v1 -->\n### 💡 Codex Review\nHere are some automated review suggestions '
                   'for this pull request.\n**Reviewed commit:** `abc`\n<details>x</details>'), '')
    e('loop markers and triggers', [loopmarker('> **Review train judge — round 5: CONTINUE**'), loopmarker('## Review loop summary'),
                                    loopmarker('Review loop summary'), trigger('  @codex review please'), trigger('see @codex review')],
      [True, True, False, True, False])
    return rc


COMMANDS = {'resolve', 'feedback', 'reply', 'push', 'sync', 'block', 'unblock', 'reset', 'judge', 'issue', 'waive', 'settle'}


def main(argv):
    c = argv[0] if argv else ''
    if c == '--self-test': return self_test()
    if c in ('-h', '--help', ''):
        sys.stdout.write(usage()); return 0
    if c not in COMMANDS and c != 'post-summary':
        sys.stderr.write(usage()); return 1
    gh.set_context('pr_ops.py', argv)
    gh_rl.check_env()
    # One wall-clock deadline for all rate-limit sleeping in this command (and the oracle it
    # runs): ~90s keeps a foreground command inside the Bash tool's 120s timeout.
    if not os.environ.get('GH_RL_DEADLINE'): os.environ['GH_RL_DEADLINE'] = str(now() + 90)
    fn = cmd_post_summary if c == 'post-summary' else globals()['cmd_' + c]
    try:
        rc = fn(*argv[1:])
    except Die as d:
        say(jdump({'ok': False, 'error': str(d)})); return 1
    return rc or 0


if __name__ == '__main__':
    gh_rl.stdio_utf8()
    sys.exit(main(sys.argv[1:]))
