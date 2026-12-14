#!/usr/bin/env python3
"""pr_report.py — deterministic data layer for the loop-pr-comments convergence report.

  pr_report.py <owner/repo> <pr> [--bot LOGIN] [--ignore SUBSTR]... [--unresolved]

--unresolved prints one JSON object per unresolved thread instead of the report:
{t, path, reply, url, sev, state: answered_open|muted_open|unanswered} — the waive comment's source.

Journey/Fixed metrics are THREAD-derived: a CI-only fix or a review-body-only fix has
no thread and will not appear in the counts — carry those in Goal/Decisions prose.
--ignore mirrors the oracle's matching (path or first comment, case-insensitive);
matched open threads render under Left over as "muted by --leave-open".

Prints the "## Review loop summary" markdown with every mechanical section already
filled — Journey numbers, the Fixed list (resolved threads with a "Fixed in <sha>"
reply), and Left over (unresolved threads whose last word is the author side) — plus a
fenced SOURCE MATERIAL block for the two judgment sections. The model fills the two
<FILL> slots (Goal, Decisions), deletes the source block, and posts. This script never
writes to GitHub; read-only gh calls only.

Bucketing rules (mirror pr_state.py):
  fixed          resolved thread with an author-side reply citing a commit SHA
  resolved_other resolved thread without a SHA reply (silent resolve, rebuttal, …)
  answered_open  unresolved, author-side last comment  -> Left over
  unanswered     unresolved, reviewer-side last comment -> should be none at convergence

`--self-test` asserts the digest and the template fill, offline.
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
# gh api with rate-limit backoff (ghx); lives beside the oracle in address-pr-comments.
LIB = os.path.join(HERE, '..', 'address-pr-comments')
if LIB not in sys.path: sys.path.insert(0, LIB)
import gh  # noqa: E402
import gh_rl  # noqa: E402
from gh_rl import alt, ascii_lower, chomp, ghx, jdump, jsonl, lines, now, read_text, say, who  # noqa: E402

FIXED_RE = re.compile(r'(?<![Nn]ot )[Ff]ixed in[^0-9a-f]{0,4}([0-9a-f]{6,40})')


class Die(Exception):
    pass


def die(msg):
    raise Die(msg)


def first_line(s):
    """split lines, trim each, drop empty, first or ''."""
    return next((x for x in (y.strip() for y in s.split('\n')) if x), '')


def digest(threads, author, me, ignore):
    """The pure jq digest over the collected threads."""
    ig = [ascii_lower(x) for x in ignore]

    def aside(a): return a == author or (me != '' and a == me)

    def title(t):
        b = alt((t['c'][0] if t['c'] else {}).get('b'), '')
        b = re.sub(r'</?su[bp]>', '', b)
        b = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', b)
        b = b.replace('*', '')
        x = next((y for y in (re.sub(r'^\s+|\s+$', '', z) for z in b.split('\n')) if y), None)
        return (x if x is not None else '(no comment)')[:90]

    def sev(t):
        b = alt((t['c'][0] if t['c'] else {}).get('b'), '')
        for p in ('P0', 'P1', 'P2', 'P3'):
            if f'{p} Badge' in b: return p
        return '-'

    def sha(t):
        found = []
        for c in t['c'] + [t['l']]:
            if aside(c.get('a')): found += FIXED_RE.findall(alt(c.get('b'), ''))
        return found[-1][:7] if found else None

    def lastreply(t):
        b = alt(t['l'].get('b'), '')
        x = next((y for y in (re.sub(r'^\s+|\s+$', '', z) for z in b.split('\n')) if y), '')
        return x[:160]

    rows = []
    for t in threads:
        c0 = t['c'][0] if t['c'] else {}
        hay = ascii_lower(alt(t.get('path'), '') + ' ' + alt(c0.get('b'), ''))
        rows.append({'resolved': t.get('resolved'), 'path': t.get('path'), 't': title(t), 'sev': sev(t), 'sha': sha(t),
                     'last_a': alt(t['l'].get('a'), ''), 'reply': lastreply(t), 'url': alt(c0.get('u'), ''),
                     'muted': any(i in hay for i in ig)})
    tr = gh_rl.truthy
    pick = lambda r, *k: {x: r[x] for x in k}
    return {
        'findings': len(rows),
        'p1': sum(r['sev'] == 'P1' for r in rows), 'p2': sum(r['sev'] == 'P2' for r in rows),
        'p3': sum(r['sev'] == 'P3' for r in rows),
        'fixed': [pick(r, 't', 'sha') for r in rows if tr(r['resolved']) and r['sha'] is not None],
        'commits': len({r['sha'] for r in rows if tr(r['resolved']) and r['sha'] is not None}),
        'resolved_other': [pick(r, 't', 'path', 'reply') for r in rows if tr(r['resolved']) and r['sha'] is None],
        'answered_open': [pick(r, 't', 'path', 'reply', 'url', 'sev') for r in rows
                          if not tr(r['resolved']) and not r['muted'] and aside(r['last_a'])],
        'muted_open': [pick(r, 't', 'path', 'reply', 'url', 'sev') for r in rows if not tr(r['resolved']) and r['muted']],
        'unanswered': [pick(r, 't', 'path', 'reply', 'url', 'sev') for r in rows
                       if not tr(r['resolved']) and not r['muted'] and not aside(r['last_a'])]}


def envsubst(text, env):
    """envsubst with an explicit variable list: other $… stay; values are never re-expanded."""
    def sub(m):
        k = m.group(1) or m.group(2)
        return env[k] if k in env else m.group(0)
    return re.sub(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)', sub, text)


def render(tmpl, env, body):
    """review-summary.tmpl filled; BODY spliced in at the "${BODY}" line after "Body:"."""
    out, prev, done = [], None, False
    ls = envsubst(tmpl, env).split('\n')
    if ls and ls[-1] == '': ls.pop()
    for ln in ls:
        if not done and prev == 'Body:' and ln == '${BODY}':
            out.append(body + '\n'); done = True; continue
        out.append(ln + '\n'); prev = ln
    return ''.join(out)


def lists(d):
    t = lambda x: f'- {x["t"]}'
    fixed = '- none' if not d['fixed'] else '\n'.join(f'{t(x)} → `{x["sha"]}`' for x in d['fixed'])
    left = [f'{t(x)} — "{x["reply"]}" (`{x["path"]}`)' for x in d['answered_open']] + \
           [f'{t(x)} — muted by --leave-open (`{x["path"]}`)' for x in d['muted_open']]
    if not d['answered_open'] and not d['muted_open']: left.append('- none')
    other = '- none' if not d['resolved_other'] else '\n'.join(
        f'{t(x)} — "{x["reply"]}" (`{x["path"]}`)' for x in d['resolved_other'])
    unans = '- none' if not d['unanswered'] else '\n'.join(f'{t(x)} (`{x["path"]}`)' for x in d['unanswered'])
    return fixed, '\n'.join(left), other, unans


THREADS_Q = '''
  query($owner:String!,$repo:String!,$number:Int!,$endCursor:String){
    repository(owner:$owner,name:$repo){ pullRequest(number:$number){
      reviewThreads(first:50, after:$endCursor){
        pageInfo{ hasNextPage endCursor }
        nodes{ isResolved path
               comments(first:50){ nodes{ author{ login } body url } }
               last: comments(last:1){ nodes{ author{ login } body } } }
      }}}}'''
THREADS_JQ = '''
    .data.repository.pullRequest.reviewThreads.nodes[]
    | {resolved: .isResolved, path: (.path // ""),
       c: [.comments.nodes[] | {a: ((.author.login // "")|ascii_downcase|rtrimstr("[bot]")), b: (.body // ""), u: (.url // "")}],
       l: (.last.nodes[0] // {} | {a: ((.author.login // "")|ascii_downcase|rtrimstr("[bot]")), b: (.body // "")})}'''


def main(argv):   # named for the call log's `caller`: the bash script called ghx at top level
    bot, repo, prn, ignore, unresolved = 'chatgpt-codex-connector', '', '', [], False
    it = iter(argv)
    for a in it:
        if a == '--bot':
            v = next(it, '')
            if not v: die('missing --bot value')
            bot = ascii_lower(v); bot = bot[:-5] if bot.endswith('[bot]') else bot
        elif a == '--unresolved': unresolved = True
        elif a == '--ignore':
            v = next(it, '')
            if not v.strip(): die('empty --ignore phrase')
            ignore.append(v)
        elif a.startswith('-'): die(f'unknown option: {a}')
        elif not repo: repo = a
        elif not prn: prn = a
        else: die(f'extra arg: {a}')
    if not (repo and prn): die('usage: pr_report.py <owner/repo> <pr> [--bot LOGIN]')
    if '/' not in repo: die('repo must be owner/name')
    if not re.fullmatch(r'[0-9]+', prn): die('pr must be a number')
    if not re.fullmatch(r'[A-Za-z0-9._-]+', bot): die('bad --bot')
    owner, name = repo.split('/', 1)[0], repo.rsplit('/', 1)[-1]
    gh.set_context('pr_report.py', argv)
    gh_rl.check_env()
    if not os.environ.get('GH_RL_DEADLINE'): os.environ['GH_RL_DEADLINE'] = str(now() + 90)   # fits the Bash tool's 120s

    r = ghx(f'repos/{repo}/pulls/{prn}')
    if r.rc != 0: die(f'pulls/{prn}: {r.both[:200]}')
    pr = json.loads(r.out)
    title = gh_rl.tostring(pr.get('title'))
    body = chomp(alt(pr.get('body'), ''))
    author = who((pr.get('user') or {}).get('login'))
    merged_at = alt(pr.get('merged_at'), '')
    url = gh_rl.tostring(pr.get('html_url'))
    head_sha = alt((pr.get('head') or {}).get('sha'), '')
    # HEAD's commit date, so a 👍 older than it can be labelled. The ORACLE owns the
    # freshness rule; this only stops the report asserting convergence on a signal the
    # oracle would reject. Non-fatal: an empty date skips the check rather than dying.
    head_date = ''
    if head_sha:
        head_date = ghx(f'repos/{repo}/commits/{head_sha}', '--jq', '.commit.committer.date // ""').out
    m = ghx('user', '--jq', '.login')
    me = ascii_lower(m.out) if m.rc == 0 else ''

    # reviews: bot round count + latest non-bot approval
    r = ghx('--paginate', f'repos/{repo}/pulls/{prn}/reviews', '--jq',
            r'.[] | [(.user.login|ascii_downcase|rtrimstr("[bot]")), (.user.login|test("\\[bot\\]$")|tostring), .state, (.submitted_at // "")] | @tsv')
    if r.rc != 0: die(f'reviews: {r.both[:200]}')
    reviews = [(x.split('\t') + [''] * 4)[:4] for x in lines(r.out)]
    rounds = sum(f[0] == bot for f in reviews)
    approval = max([f'{f[3]}\t{f[0]}' for f in reviews if f[1] == 'false' and f[2] == 'APPROVED'], default='')

    # reactions: freshest converging 👍 (review bot, or any non-bot)
    r = ghx('--paginate', f'repos/{repo}/issues/{prn}/reactions', '--jq',
            r'.[] | [.content, (.user.login|ascii_downcase|rtrimstr("[bot]")), (.user.login|test("\\[bot\\]$")|tostring), .created_at] | @tsv')
    if r.rc != 0: die(f'reactions: {r.both[:200]}')
    reactions = [(x.split('\t') + [''] * 4)[:4] for x in lines(r.out)]
    thumb = max([f'{f[3]}\t{f[1]}' for f in reactions if f[0] == '+1' and (f[1] == bot or f[2] == 'false')], default='')

    # the bot's clean "no major issues" issue comment is a converging signal too
    clean = max(lines(ghx('--paginate', f'repos/{repo}/issues/{prn}/comments', '--jq',
                          '''.[] | select(.user.login|ascii_downcase|rtrimstr("[bot]") == "''' + bot + '''")
       | select(.body|ascii_downcase|test("codex review: didn.t find any major issues"))
       | .created_at''').out), default='')
    # the bot's sticky summary comment: code review completed, no findings, on HEAD's sha
    summary = max(lines(ghx('--paginate', f'repos/{repo}/issues/{prn}/comments', '--jq',
                            '''.[] | select(.user.login|ascii_downcase|rtrimstr("[bot]") == "''' + bot + r'''")
       | (.body // "" | capture("<!-- codex-review-state:v1 (?<j>\\{.*?\\}) -->").j | fromjson.code_review) as $c
       | select($c.status=="completed" and $c.has_any_findings==false and $c.commit_sha=="''' + head_sha + '''")
       | .updated_at''').out), default='')

    # freshest of the three signals wins (ISO timestamps sort lexicographically);
    # the report labels the freshest signal — the ORACLE owns actual convergence.
    best, conv = ('', ''), ''
    for cand in (('T', thumb.split('\t', 1)[0]), ('A', approval.split('\t', 1)[0]), ('C', clean), ('S', summary)):
        if cand[1] > best[1]: best = cand
    if best[0] == 'T' and best[1]:
        thumb_at = thumb.split('\t', 1)[0]
        conv = f'👍 from {thumb.split(chr(9), 1)[1] if chr(9) in thumb else thumb} at {thumb_at}'
        # A 👍 older than HEAD is the first entry in the skill's own Common Mistakes
        # table. Say so rather than reporting it as a convergence.
        if head_date and thumb_at < head_date:
            conv += f' — STALE, predates HEAD ({head_date}); the oracle does NOT converge on this'
    elif best[0] == 'A' and best[1]:
        conv = f'GitHub approval from {approval.split(chr(9), 1)[1] if chr(9) in approval else approval} at {best[1]}'
    elif best[0] == 'C' and best[1]: conv = f"bot replied 'no major issues' at {clean}"
    elif best[0] == 'S' and best[1]: conv = f'bot summary: code review clean on HEAD {head_sha[:7]} at {summary}'
    if not conv:
        conv = f'no reaction/approval — merged at {merged_at}' if merged_at else 'no converging signal yet'

    # threads: one compact JSON object per thread. `last:1` is fetched separately so the
    # last-speaker classification survives threads longer than the first-50 comment page.
    r = ghx('graphql', '--paginate', '-f', 'query=' + THREADS_Q, '-F', f'owner={owner}', '-F', f'repo={name}',
            '-F', f'number={prn}', '--jq', THREADS_JQ)
    if r.rc != 0: die(f'threads: {r.both[:200]}')
    d = digest(jsonl(r.out), author, me, ignore)

    if unresolved:
        for k in ('answered_open', 'muted_open', 'unanswered'):
            for x in d[k]: say(jdump({**x, 'state': k}))
        return 0
    sev = f'{d["p1"]} P1, {d["p2"]} P2' + (f', {d["p3"]} P3' if d['p3'] > 0 else '')
    fixed, left, other, unans = lists(d)
    env = {'ROUNDS': str(rounds), 'FINDINGS': str(d['findings']), 'SEVSTR': sev, 'COMMITS': str(d['commits']),
           'CONVERGED_BY': conv, 'FIXED': fixed, 'LEFT_OVER': left, 'URL': url, 'TITLE': title,
           'RESOLVED_OTHER': other, 'UNANSWERED': unans}
    sys.stdout.write(render(read_text(os.path.join(HERE, 'review-summary.tmpl')), env, body))
    return 0


def self_test():
    rc = 0

    def e(label, got, want):
        nonlocal rc
        if got == want: print(f'ok   {label}')
        else: print(f'FAIL {label}: got {got!r}, want {want!r}'); rc = 1
    c = lambda a, b, u='': {'a': a, 'b': b, 'u': u}
    th = [{'resolved': True, 'path': 'a.py', 'c': [c('codex', '**<sub><sub>![P1 Badge](x)</sub></sub> Fix it**', 'U1'),
                                                    c('me', 'Fixed in abcdef1234: done')], 'l': c('me', 'Fixed in abcdef1234: done')},
          {'resolved': True, 'path': 'b.py', 'c': [c('codex', '![P2 Badge](x) Nit')], 'l': c('codex', '![P2 Badge](x) Nit')},
          {'resolved': False, 'path': 'c.md', 'c': [c('codex', 'P3 Badge docs')], 'l': c('auth', '\n  Left open: later.\n')},
          {'resolved': False, 'path': 'd.py', 'c': [c('codex', 'Leave me')], 'l': c('codex', 'Leave me')},
          {'resolved': False, 'path': 'e.py', 'c': [c('codex', 'Open')], 'l': c('codex', 'Not fixed in abcdef1')}]
    d = digest(th, 'auth', 'me', ['LEAVE'])
    e('digest: counts', [d['findings'], d['p1'], d['p2'], d['p3'], d['commits']], [5, 1, 1, 1, 1])
    e('digest: fixed takes the author-side SHA, 7 chars', d['fixed'], [{'t': 'Fix it', 'sha': 'abcdef1'}])
    e('digest: buckets', [len(d['resolved_other']), [x['reply'] for x in d['answered_open']],
                          [x['path'] for x in d['muted_open']], [x['path'] for x in d['unanswered']]],
      [1, ['Left open: later.'], ['d.py'], ['e.py']])
    env = {'A': 'x $B ${C}', 'B': 'no'}
    e('envsubst: listed names only, values not re-expanded', envsubst('${A} $B $Z ${Z}', env), 'x $B ${C} no $Z ${Z}')
    e('render: BODY spliced only right after "Body:"',
      render('Title: ${A}\n${BODY}\nBody:\n${BODY}\n${BODY}\n', {'A': 'T'}, 'line1\n$B'),
      'Title: T\n${BODY}\nBody:\nline1\n$B\n${BODY}\n')
    return rc


def cli(argv):
    if argv[:1] == ['--self-test']: return self_test()
    try:
        return main(argv)
    except Die as d:
        sys.stderr.write(f'pr_report.py: {d}\n'); return 1


if __name__ == '__main__':
    gh_rl.stdio_utf8()
    sys.exit(cli(sys.argv[1:]))
