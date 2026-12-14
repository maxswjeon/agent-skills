#!/usr/bin/env python3
"""pr_state.py — deterministic PR review-state oracle + watcher.

  pr_state.py <owner/repo> <pr>            snapshot: print state JSON, exit
  pr_state.py <owner/repo> <pr> --wait     block until state is actionable, then exit

Options:
  --wait                  poll until action != wait (or the state fingerprint moves)
  --interval N            base poll seconds (default 5). Each poll is a cached conditional
                          probe (free when nothing moved); a change re-reads only what
                          moved, and a full snapshot runs every PR_STATE_FULL_EVERY s
                          (300). The interval stretches as the
                          shared rate-limit budget drains (gh_rl.py rl_interval).
  --timeout N             give up waiting after N seconds (default 1800 = 30 min; the
                          caller re-checks and re-queues while the wait is legitimate —
                          some reviews take hours)
  --bot LOGIN             review bot, case-insensitive, [bot] suffix optional
                          (default chatgpt-codex-connector)
  --ignore SUBSTR         thread to never count as actionable; repeatable (loop's
                          --leave-open); empty/whitespace-only phrases are rejected —
                          contains("") matches every thread
  --grace N               don't ask for a review until HEAD is N seconds old (default 900;
                          observed bot latency is 6–40 min, 180s just double-queued reviews)
  --retrigger-after N     re-post the review request if unanswered this long; also the
                          quiet window before nudging a reviewed-but-un-👍'd HEAD (default 1800)
  --eyes-ttl N            a 👀 older than this no longer blocks the trigger (default 3600;
                          a stray 👀 otherwise livelocks the loop forever)
  --limit-ttl N           after the bot replies "reached your Codex usage limits", hold
                          (wait) this long before asking again (default 3600). Limit and
                          error replies count as the bot being present, so they never
                          trip the bot-never-engaged no_reviewer stop; three unanswered
                          requests on one HEAD still stop the loop if limits persist.
  --self-test             run the decision-table asserts and exit

Always prints one JSON object on stdout, on every exit path. `.action` is the decision:
  address | conflict | trigger_review | converged | no_reviewer | wait | closed | timeout
  | killed | error
Exit: 0 actionable, 10 timeout, 1 usage/API error, 128+n killed by signal n.

Thread classification (empirically derived):
  unresolved + last speaker is the reviewer side (bot, or a human who is not the PR
  author/operator) = actionable. unresolved + last speaker is the author side = the
  deliberate "answered, left open for a human" convention — reported as answered_open,
  never actionable. Codex review bodies are always ~621 chars of boilerplate; findings
  live in inline comments, so the body counts only after stripping the known template.
  A clean pass is a 👍 reaction, a "Didn't find any major issues" comment, or the bot's
  sticky summary comment (<!-- codex-review-state:v1 {json} -->, edited in place) saying
  code_review completed with has_any_findings=false on HEAD's sha — there is no such
  thing as a clean review object. The summary's status=running is the in-flight marker.
  Observed formats, lifecycle and pitfalls: codex-artifacts.md beside this script.

Requires Python 3.10+ (stdlib only) and gh; runs on Linux, macOS and Windows.

Known limitations (deliberate):
  - HEAD age uses the commit's committer date, not push time: pushing a pre-built commit
    ages it instantly past --grace and can make an old 👍 look fresh. Rare; accepted.
    The summary's clean signal is sha-exact and immune; PRs predating it are not.
  - A summary status other than running/completed (limits, crashes) is not interpreted —
    it falls through to the older signals and is surfaced as .code_review.status.
  - `gh pr checks` failures (auth loss, no checks configured) read as "no checks";
    CI gating then rests on the review channels alone. A converging signal with CI
    stuck pending waits forever here — the loop's ~4h same-reason escalation is the cap.
  - Review-body scanning covers the bot's LAST review only; an earlier substantive body
    on the same HEAD, or a human's body-only COMMENTED review, is not oracle-visible
    (the address skill's step 2B still reads all bodies during a round).
  - Reviewer-side top-level issue comments never drive `address` (they no longer clear
    feedback either); they get triaged when a round runs for another reason.
  - The author-side answer clock counts issue comments only: a human CR answered solely
    via inline thread replies stays `address` until the loop's no-progress stop ends it.
  - Concurrency: one loop per PR is assumed. The task-list check in the loop skill is
    advisory, not an atomic lease — don't run two sessions against the same PR.
  - Windows: a watcher stopped with TerminateProcess (what most tools do there) can't trap
    it, so it leaves only its `start` line in the wait log; Ctrl-C and Ctrl-Break are trapped.
"""
import hashlib
import json
import os
import re
import signal
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path: sys.path.insert(0, HERE)
import gh  # noqa: E402
import gh_rl  # noqa: E402
from gh_rl import (ascii_lower, epoch, iso_utc, jdump, lines, now, rl_kind, say, tostring,  # noqa: E402
                   truthy, who)


class Die(Exception):
    pass


def die_json(msg):
    say(jdump({'action': 'error', 'error': msg}))


# ---------------------------------------------------------------- decision
# Pure function over the state below, so --self-test can drive it directly.
#   pr_open head_sha head_at reviewed_sha reviewed_at eyes_at thumbs_at thumbs_by clean_at
#   code_status code_sha code_findings sec_unresolved summary_at limit_at
#   approved_at human_cr_at last_reply_at trigger_at trigger_count triggers_head bot_seen
#   actionable body_pending ci_fail ci_pending mergeable now
def count_rounds(epochs, start):
    """Rounds in a train: those after `start` count; a row < 300s after the previous one
    joins its round (chained, so a burst of reviews is one round)."""
    n, p = 0, 0
    for x in sorted(epochs):
        if x > start and (not n or x - p >= 300): n += 1
        if x > start: p = x
    return n


class S:
    """The oracle's state: attribute names are the bash globals, lower-cased."""

    def __init__(self, **kv): self.__dict__.update(kv)


def decide(s, o):
    """s: state, o: options (grace, retrigger, eyes_ttl, limit_ttl). Sets s.action, s.reason
    and the derived flags emit() reports."""
    NOW = s.now
    s.eyes_active = int(s.eyes_at > 0 and s.eyes_at > s.reviewed_at and NOW - s.eyes_at < o.eyes_ttl)
    # The summary's "running" is TTL'd off its last edit like 👀, so a wedged run can't livelock.
    running = s.code_status == 'running' and NOW - s.summary_at < o.eyes_ttl
    # Only a literal false converges: has_any_findings is null while a review runs. A usage-limit
    # reply on this HEAD disqualifies it — Codex has flipped the row to Completed (and even 👍'd)
    # with no review behind it (sachiniyer/agent-factory#4052).
    summary_clean = (s.code_status == 'completed' and s.code_sha == s.head_sha and s.code_findings == 'false'
                     and s.sec_unresolved != 'true' and s.limit_at <= s.head_at)
    # A 👍 older than HEAD approved an older commit — it does not converge this HEAD.
    s.thumbs_fresh = int(s.thumbs_at > s.head_at)
    s.converged_by = ''
    if summary_clean: s.converged_by = 'summary: code review clean on HEAD'
    elif s.thumbs_fresh: s.converged_by = f'fresh 👍 ({s.thumbs_by or "bot"})'
    elif s.clean_at > s.head_at: s.converged_by = 'bot replied: no major issues'
    elif s.approved_at > s.head_at: s.converged_by = 'human approval'
    s.trigger_pending = int(s.trigger_at > s.reviewed_at and s.trigger_at >= s.head_at)
    quiet = max(s.reviewed_at, s.last_reply_at)
    # A request only counts as "dead" once it has had its full answer window.
    trigger_stale = s.trigger_at > 0 and NOW - s.trigger_at >= o.retrigger

    def r(a, why): s.action, s.reason = a, why

    if s.pr_open != 1: r('closed', 'PR is not open')
    elif s.mergeable == 'CONFLICTING': r('conflict', 'branch conflicts with base')
    elif s.ci_fail > 0: r('address', f'{s.ci_fail} failing/canceled check(s)')
    elif s.actionable > 0: r('address', f'{s.actionable} open thread(s) await a fix or reply')
    elif s.body_pending == 1: r('address', 'review body carries unanswered feedback')
    elif s.human_cr_at > 0 and s.human_cr_at > s.last_reply_at:
        r('address', 'a human requested changes and nobody has answered')
    elif s.converged_by and s.ci_pending > 0:
        r('wait', f'{s.converged_by}, but {s.ci_pending} check(s) still running')
    elif s.converged_by and s.mergeable == 'UNKNOWN':
        r('wait', f'{s.converged_by}, but mergeability still computing')
    elif s.converged_by: r('converged', f'{s.converged_by} newer than HEAD, CI done, nothing open')
    elif s.limit_at > s.trigger_at and s.limit_at > s.reviewed_at and NOW - s.limit_at < o.limit_ttl:
        r('wait', f'bot hit its usage limit {NOW - s.limit_at}s ago — holding {o.limit_ttl}s before asking again')
    # An active 👀 is a RELIABLE in-flight marker — it outranks the no_reviewer stops: a
    # reviewer that finally starts after 3 aged requests must not be declared absent.
    elif running: r('wait', 'summary says code review running — review in flight')
    elif s.eyes_active: r('wait', '👀 newer than last review — review in flight')
    elif s.bot_seen == 0 and s.trigger_count >= 2 and trigger_stale:
        r('no_reviewer', f'{s.trigger_count} review requests and the bot has never touched this PR')
    elif s.trigger_pending and s.triggers_head >= 3 and trigger_stale:
        r('no_reviewer', f'reviewer unresponsive: {s.triggers_head} requests on this HEAD unanswered')
    elif s.trigger_pending and NOW - s.trigger_at < o.retrigger:
        r('wait', f'review requested {NOW - s.trigger_at}s ago, unanswered')
    elif s.reviewed_sha == s.head_sha and NOW - quiet < o.retrigger:
        r('wait', "HEAD reviewed, nothing open; waiting for the bot's 👍")
    elif NOW - s.head_at < o.grace: r('wait', f'HEAD is {NOW - s.head_at}s old, grace {o.grace}s')
    else: r('trigger_review', 'HEAD needs a review pass and nobody is on it')


def self_test():
    rc = 0
    o = S(grace=900, retrigger=1800, eyes_ttl=3600, limit_ttl=3600)   # asserts assume the defaults
    NOW = 1000000
    s = S(now=NOW, pr_open=1, mergeable='MERGEABLE', ci_fail=0, ci_pending=0,
          actionable=0, body_pending=0, human_cr_at=0, last_reply_at=0,
          head_sha='aaa', head_at=NOW - 1200, reviewed_sha='', reviewed_at=0,
          eyes_at=0, thumbs_at=0, thumbs_by='', clean_at=0, approved_at=0, limit_at=0,
          trigger_at=0, trigger_count=0, triggers_head=0, bot_seen=1,
          code_status='', code_sha='', code_findings='', sec_unresolved='', summary_at=0)

    def t(want, label, **kv):
        nonlocal rc
        s.__dict__.update(kv)
        decide(s, o)
        if s.action == want: print(f'ok   {label}')
        else: print(f'FAIL {label}: got {s.action} ({s.reason}), want {want}'); rc = 1

    t('trigger_review', 'fresh PR, no review, no eyes -> trigger')
    t('wait', 'eyes with no review yet (fresh-PR auto-review) -> wait', eyes_at=NOW - 60)
    t('trigger_review', 'eyes OLDER than last review is stale -> trigger', reviewed_sha='old', reviewed_at=NOW - 30)
    t('wait', 'eyes NEWER than last review -> in flight', eyes_at=NOW - 10)
    t('trigger_review', 'eyes past --eyes-ttl no longer blocks -> trigger', eyes_at=NOW - 4000, reviewed_at=NOW - 5000)
    t('wait', 'trigger already posted for this HEAD -> wait',
      eyes_at=0, reviewed_at=NOW - 3000, trigger_at=NOW - 60, trigger_count=1)
    t('trigger_review', 'trigger unanswered past --retrigger-after -> re-post',
      head_at=NOW - 4000, reviewed_at=NOW - 3900, trigger_at=NOW - 2000)
    t('wait', 'HEAD younger than grace -> wait', trigger_at=0, trigger_count=0, reviewed_at=NOW - 30, head_at=NOW - 300)
    t('wait', 'HEAD reviewed, quiet window fresh -> wait for 👍', head_at=NOW - 1200, reviewed_sha='aaa', reviewed_at=NOW - 600)
    t('trigger_review', 'reviewed HEAD quiet past --retrigger-after -> nudge', reviewed_at=NOW - 2500)
    t('wait', '👍 OLDER than HEAD is stale -> does not converge', reviewed_at=NOW - 600, thumbs_at=NOW - 1500)
    t('converged', '👍 newer than HEAD -> converged', thumbs_at=NOW - 100, thumbs_by='bot')
    t('wait', '👍 but CI still running -> wait, not converged', ci_pending=1)
    t('address', 'failing CI outranks a 👍', ci_pending=0, ci_fail=1)
    t('address', 'actionable threads outrank a 👍', ci_fail=0, actionable=2)
    t('address', 'unanswered review body outranks a 👍', actionable=0, body_pending=1)
    t('address', 'human CHANGES_REQUESTED unanswered -> address', body_pending=0, human_cr_at=NOW - 50)
    t('converged', 'human CR answered, 👍 fresh -> converged', last_reply_at=NOW - 40)
    s.__dict__.update(thumbs_at=0, thumbs_by='', human_cr_at=0, last_reply_at=0)
    t('converged', 'human GitHub approval newer than HEAD -> converged', approved_at=NOW - 100)
    t('converged', "bot 'no major issues' comment -> converged", approved_at=0, clean_at=NOW - 100)
    t('wait', 'converging signal while mergeability UNKNOWN -> wait, not converged', mergeable='UNKNOWN')
    s.__dict__.update(mergeable='MERGEABLE', clean_at=0)
    t('converged', "summary clean on HEAD's sha -> converged", code_status='completed', code_sha='aaa', code_findings='false')
    t('wait', 'summary clean but security findings open -> no converge', sec_unresolved='true')
    t('wait', 'summary clean after a usage-limit reply on HEAD -> no converge', sec_unresolved='', limit_at=NOW - 100)
    s.limit_at = 0
    t('wait', 'summary clean on an older sha -> no converge', sec_unresolved='', code_sha='old')
    t('wait', 'has_any_findings null -> no converge', code_sha='aaa', code_findings='null')
    t('wait', 'summary running -> review in flight, no nudge',
      code_status='running', summary_at=NOW - 60, reviewed_at=NOW - 2500)
    t('trigger_review', 'summary running past --eyes-ttl -> nudge', summary_at=NOW - 4000)
    s.__dict__.update(code_status='', code_sha='', code_findings='', summary_at=0, reviewed_at=NOW - 600)
    t('no_reviewer', '2 STALE triggers, bot never engaged -> no_reviewer', bot_seen=0, trigger_count=2,
      triggers_head=2, trigger_at=NOW - 2000, reviewed_sha='', reviewed_at=0)
    t('wait', '2nd trigger still fresh -> wait, not no_reviewer', trigger_at=NOW - 60)
    s.__dict__.update(bot_seen=1, trigger_count=3, triggers_head=3, trigger_at=NOW - 2000)
    t('no_reviewer', '3 unanswered requests on this HEAD -> reviewer unresponsive',
      head_at=NOW - 9000, reviewed_sha='old', reviewed_at=NOW - 8000)
    t('wait', 'fresh 👀 outranks the unresponsive stop -> review in flight', eyes_at=NOW - 60)
    s.eyes_at = 0
    t('wait', "bot replied 'usage limit' after the request -> hold, don't re-ask",
      triggers_head=1, trigger_count=1, trigger_at=NOW - 2000, limit_at=NOW - 300)
    t('trigger_review', 'usage-limit hold expired -> ask again', limit_at=NOW - 4000, trigger_at=NOW - 5000)

    def r(start, rows, want, label):
        nonlocal rc
        got = count_rounds([int(x) for x in rows.split()], start)
        if got == want: print(f'ok   {label}')
        else: print(f'FAIL {label}: want {want} got {got}'); rc = 1
    r(0, '100 200 1000 1100 1350 1700', 3, 'rounds: <300s chains merge (1000/1100/1350 is one round)')
    r(150, '100 200 1000', 2, 'rounds: only rows after the train start count')
    r(5000, '100 200', 0, 'rounds: train start after every review -> 0')
    r(0, '', 0, 'rounds: no reviews -> 0')
    s.__dict__.update(triggers_head=0, trigger_count=0, trigger_at=0, limit_at=0, head_at=NOW - 1200,
                      reviewed_sha='', reviewed_at=0)
    t('conflict', 'conflict outranks everything but a closed PR', mergeable='CONFLICTING')
    t('closed', 'closed PR -> stop', pr_open=0)

    # The snapshot's row parsing, offline: summary JSON, human review reduction.
    def e(label, got, want):
        nonlocal rc
        if got == want: print(f'ok   {label}')
        else: print(f'FAIL {label}: got {got!r}, want {want!r}'); rc = 1
    e('summary: a null commit stays empty, findings "null"',
      summary_fields('{"code_review":{"status":"completed","commit_sha":null,"has_any_findings":null},'
                     '"security_review":{"has_unresolved_findings":false}}'), ('completed', '', 'null', 'false'))
    e('summary: malformed JSON → no signal', summary_fields('{"code_review":'), ('', '', '', ''))
    cr, ap, ok3 = 'CHANGES_REQUESTED', 'APPROVED', '2026-01-03T00:00:00Z'
    e("reviews: Alice's newer approval clears her CR",
      human_reviews([['alice', 'false', cr, '', '2026-01-01T00:00:00Z', '0'], ['bob', 'false', ap, '', '2026-01-02T00:00:00Z', '0'],
                     ['alice', 'false', ap, '', ok3, '0']]), (0, epoch(ok3)))
    e("reviews: Bob's approval does not clear Alice's CR",
      human_reviews([['alice', 'false', cr, '', '2026-01-01T00:00:00Z', '0'], ['bob', 'false', ap, '', '2026-01-02T00:00:00Z', '0']]),
      (epoch('2026-01-01T00:00:00Z'), 0))
    e('comments filter: the bash bytes (cache keys stay shared)',
      hashlib.sha1(comments_jq('chatgpt-codex-connector').encode()).hexdigest()[:12], '3841e5dd64cf')
    return rc


# ---------------------------------------------------------------- snapshot
# Filters the snapshot reads with and the watcher probes with — one cache entry each.
# Reviews: body length is measured AFTER stripping the known Codex template — the raw body
# is ~621 chars of boilerplate whether there are 0 or 19 findings.
REVIEWS_JQ = r'''.[] | [ (.user.login|ascii_downcase|rtrimstr("[bot]")),
             (.user.login|test("\\[bot\\]$")|tostring),
             .state, (.commit_id // ""), (.submitted_at // ""),
             ( (.body // "")
               | gsub("<details>[\\s\\S]*</details>"; "")
               | gsub("<!--[\\s\\S]*?-->"; "")
               | gsub("### 💡 Codex[^\n]*Review"; "")
               | gsub("Here are some automated[^\n]*review suggestions for this pull request."; "")
               | gsub("\\*\\*Reviewed commit:\\*\\*[^\n]*"; "")
               | gsub("\\s"; "") | length ) ] | @tsv'''
REACTIONS_JQ = r'''.[] | [.content, (.user.login|ascii_downcase|rtrimstr("[bot]")), (.user.login|test("\\[bot\\]$")|tostring), .created_at] | @tsv'''


def comments_jq(bot):
    """Issue comments. The sticky summary always names "Security Review" and the trigger
    phrases, so its body is blanked for the phrase columns (5-7) and only feeds the state
    JSON (12, 13). Column meanings are documented where snapshot() reads them."""
    bot_re = bot.replace('.', '\\.')
    return (r'''def marker: (.body // "")|ascii_downcase
       | if test("^(## |> \\*\\*)") then sub("^(## |> \\*\\*)"; "") else "" end;
     def summary: (.body // "")|contains("<!-- codex-pull-request-review-summary -->");
     def prose: if summary then "" else (.body // "")|ascii_downcase end;
     .[] | [ ((.body // "")|ascii_downcase|test("^\\s*@(''' + bot_re + r'''|codex)\\s+review\\b")|tostring),
             (.user.login|test("\\[bot\\]$")|tostring),
             (.user.login|ascii_downcase|rtrimstr("[bot]")),
             .created_at,
             (prose|test("codex review: didn.t find any major issues")|tostring),
             (prose|(test("reached (your|its) codex usage limits") and (test("security review")|not))|tostring),
             (prose|test("codex review: something went wrong")|tostring),
             (marker|test("^(review (loop summary|train reset|train judge)|known limitations)")|tostring),
             (marker|if startswith("review train reset") then "reset"
                 elif startswith("review train judge") then "judge" else "-" end),
             (marker|(capture("^review train judge . round (?<n>[0-9]+)").n) // "0"),
             (marker|(capture("^review train judge . round [0-9]+: (?<v>[a-z]+)").v) // "-"),
             (if summary then ((.body|capture("<!-- codex-review-state:v1 (?<j>\\{.*?\\}) -->").j) // "-") else "-" end),
             (.updated_at // "") ] | @tsv''')


def rows(body, n):
    """TSV lines → rows of at least n fields (awk reads a missing field as "")."""
    return [(x.split('\t') + [''] * n)[:max(n, x.count('\t') + 1)] for x in lines(body)]


def latest(vals):
    """sort | tail -n1"""
    return max(vals, default='')


def summary_fields(j):
    """(status, sha, findings, security unresolved) from a codex-review-state:v1 JSON."""
    try:
        v = json.loads(j)
        cr, sr = v.get('code_review'), v.get('security_review')
        cr = cr if isinstance(cr, dict) else {}
        sr = sr if isinstance(sr, dict) else {}
        return (tostring(gh_rl.alt(cr.get('status'), '')), tostring(gh_rl.alt(cr.get('commit_sha'), '')),
                tostring(cr.get('has_any_findings')), tostring(sr.get('has_unresolved_findings')))
    except (ValueError, AttributeError):
        return '', '', '', ''


def human_reviews(rv):
    """(human_cr_at, approved_at): human review state reduces PER REVIEWER to their latest
    approve/CR (a dismissed CR reads as DISMISSED and drops out). Any reviewer whose latest
    state is CHANGES_REQUESTED blocks; approvals converge only when no CR is outstanding —
    Bob's approve must not clear Alice's open request."""
    st, at = {}, {}
    for f in rv:
        if f[1] == 'false' and f[2] in ('APPROVED', 'CHANGES_REQUESTED'):
            st[f[0]], at[f[0]] = f[2], f[4]
    cr = epoch(latest([at[k] for k in st if st[k] == 'CHANGES_REQUESTED']))
    ap = 0 if cr else epoch(latest([at[k] for k in st if st[k] == 'APPROVED']))
    return cr, ap


class Oracle:
    def __init__(self, repo, pr, opt):
        self.repo, self.pr, self.o = repo, pr, opt
        self.bot = opt.bot
        self.ignore = [ascii_lower(x) for x in opt.ignore]
        self.me = ''            # looked up in snapshot() until it succeeds
        self.cdate_sha = self.cdate = ''
        self.s = S(threads_src='', ci_src='', ci_sha='', threads_json=[], ci_json=[])
        self.snap_reuse = 0
        self.dirty_threads = self.dirty_ci = 1
        self.comments_jq = comments_jq(self.bot)
        self.errmsg = ''

    # -- snapshot -------------------------------------------------------------------
    def take_snapshot(self):
        try:
            self.snapshot(); return True
        except Die as d:
            self.errmsg = str(d); return False

    def snapshot(self):
        C, R, N, s = gh_rl.C, self.repo, self.pr, self.s
        if not self.me:
            self.me = ascii_lower(C.body) if C.cget('user', '.login') else ''
        if not C.cget(f'repos/{R}/pulls/{N}'): raise Die(f'pulls/{N}: {C.err[:200]}')
        pr = json.loads(C.body)
        s.pr_open = 1 if pr.get('state') == 'open' else 0
        s.head_sha = tostring((pr.get('head') or {}).get('sha'))
        s.author = who((pr.get('user') or {}).get('login'))
        s.mergeable = {'dirty': 'CONFLICTING', 'unknown': 'UNKNOWN'}.get(pr.get('mergeable_state'), 'MERGEABLE')
        # A sha's commit date never changes: fetch it once per HEAD (not gh --cache, which also
        # stores error responses).
        if s.head_sha != self.cdate_sha:
            if not C.cget(f'repos/{R}/commits/{s.head_sha}', '.commit.committer.date'):
                raise Die(f'commits/{s.head_sha[:7]}: {C.err[:200]}')
            self.cdate_sha, self.cdate = s.head_sha, C.body
        s.head_at = epoch(self.cdate)
        # HEAD_AT=0 would make every historical 👍 "fresh" -> false converged. Never proceed on it.
        if s.head_at <= 0: raise Die(f'unparsable committer date: {self.cdate[:100]}')

        # ALL reviews (paginated). Bot rows drive reviewed_*; non-bot rows drive human
        # approval/CR (REVIEWS_JQ, above).
        if not C.cget_all(f'repos/{R}/pulls/{N}/reviews?per_page=100', REVIEWS_JQ):
            raise Die(f'reviews: {C.err[:200]}')
        reviews = rows(C.body, 6)
        bot_rows = [f for f in reviews if f[0] == self.bot]
        last = bot_rows[-1] if bot_rows else None
        s.reviewed_sha = last[3] if last else ''
        s.reviewed_at = epoch(last[4]) if last else 0
        head_body = bool(last) and s.reviewed_sha == s.head_sha and (gh_rl._int(last[5]) or 0) > 50
        bot_reviews = len(bot_rows)
        s.human_cr_at, s.approved_at = human_reviews(reviews)

        if not C.cget_all(f'repos/{R}/issues/{N}/reactions?per_page=100', REACTIONS_JQ):
            raise Die(f'reactions: {C.err[:200]}')
        reactions = rows(C.body, 4)
        # 👀 from anyone (a human looking is also a reason not to summon the bot) — but TTL'd in decide().
        s.eyes_at = epoch(latest([f[3] for f in reactions if f[0] == 'eyes']))
        # 👍 that converges: the review bot, or any non-bot account. Other [bot]s are noise.
        tb = latest([f'{f[3]}\t{f[1]}' for f in reactions if f[0] == '+1' and (f[1] == self.bot or f[2] == 'false')])
        s.thumbs_at = epoch(tb.split('\t', 1)[0])
        s.thumbs_by = tb.split('\t', 1)[1] if '\t' in tb else tb
        bot_reactions = sum(f[1] == self.bot for f in reactions)

        # Issue comments. A trigger is a NON-bot comment that IS the command (anchored) — a
        # prose mention of "@codex review" (reports, quotes, the bot's own boilerplate) is not
        # a trigger. The clean "no major issues" reply is the bot's converge signal on manual
        # triggers. last_reply_at is the AUTHOR side answering feedback — a reviewer's comment
        # or a trigger must never count as an answer (comments_jq, above).
        if not C.cget_all(f'repos/{R}/issues/{N}/comments?per_page=100', self.comments_jq):
            raise Die(f'comments: {C.err[:200]}')
        cm = rows(C.body, 13)
        me, bot, author = self.me, self.bot, s.author
        trig = [f for f in cm if f[0] == 'true' and f[1] == 'false']
        s.trigger_at = epoch(latest([f[3] for f in trig]))
        s.trigger_count = len(trig)
        # Unanswered requests on this HEAD: a completed review answers every request before it,
        # so only triggers newer than both HEAD and the last review count toward no_reviewer.
        s.triggers_head = sum(1 for f in trig if epoch(f[3]) >= s.head_at and epoch(f[3]) > s.reviewed_at)
        # The author-side answer clock excludes the loop's own comments (col 8: convergence
        # report, train reset/judge markers, waive notice) — they must never "answer" a human
        # CR or body.
        s.last_reply_at = epoch(latest([f[3] for f in cm if f[0] != 'true' and f[1] == 'false' and f[7] != 'true'
                                        and (f[2] == author or (me and f[2] == me))]))
        botc = [f for f in cm if f[1] == 'true' and f[2] == bot]
        s.clean_at = epoch(latest([f[3] for f in botc if f[4] == 'true']))
        # "reached your/its Codex usage limits" — the bot answered the request with "no quota".
        # Security-review limit replies are excluded: code review still runs and PRs converge.
        s.limit_at = epoch(latest([f[3] for f in botc if f[5] == 'true']))
        # Limit/error replies prove the bot is installed and talking — they must count as seen.
        bot_replies = sum(1 for f in botc if f[5] == 'true' or f[6] == 'true')
        # Newest-edited summary; absent or malformed JSON leaves every field empty (no signal).
        st = latest([f'{f[12]}\t{f[11]}' for f in botc if f[11] != '-'])
        s.summary_at = epoch(st.split('\t', 1)[0])
        s.code_status, s.code_sha, s.code_findings, s.sec_unresolved = (
            summary_fields(st.split('\t', 1)[1]) if st else ('', '', '', ''))
        s.body_pending = int(head_body and s.last_reply_at <= s.reviewed_at)

        # GraphQL, or REST + the resolution cache when GraphQL is low/limited (gh_rl threads_read).
        # A watcher's partial snapshot (snap_reuse) keeps the last read when the probe saw no
        # review-comment change; resolve clicks wait for the periodic full one, as before.
        if not (self.snap_reuse and not self.dirty_threads and s.threads_src):
            ok, v, s.threads_src = gh_rl.threads_read(R, N, 1)
            if not ok: raise Die(f'threads: {str(v)[:200]}')
            s.threads_json = v
        self.count_threads()

        # `gh pr checks` (GraphQL), or its REST equivalent when GraphQL is low/limited. A rate
        # limit used to read as "no checks" here, which could converge with CI unknown. Kept
        # across a partial snapshot unless check runs or statuses moved, or HEAD did.
        if not (self.snap_reuse and not self.dirty_ci and s.ci_sha == s.head_sha):
            ok, v, s.ci_src = gh_rl.ci_checks(R, N, s.head_sha)
            if not ok: raise Die(f'checks: {str(v)[:200]}')
            s.ci_json, s.ci_sha = v, s.head_sha
        # "cancel" is a terminal non-green bucket — a canceled required check must not converge.
        s.ci_fail = sum(1 for c in s.ci_json if c.get('bucket') in ('fail', 'cancel'))
        s.ci_pending = sum(1 for c in s.ci_json if c.get('bucket') == 'pending')

        # Review train: rounds since the latest "Review train reset" (else the first review).
        # Control markers open with "> **" (blockquote) or "## " (older PRs); `marker` strips either.
        # A round is a bot review (reviews < 300s apart merge into one) or a "no major issues"
        # reply. last_judged is the newest "Review train judge — round N" in this train.
        # Only the PR author or the operator (me) can post these control markers.
        ctl = [f for f in cm if f[1] == 'false' and (f[2] == author or (me and f[2] == me))]
        s.train_start = epoch(latest([f[3] for f in ctl if f[8] == 'reset']))
        s.train_rounds = count_rounds([epoch(f[4]) for f in bot_rows if f[4]] +
                                      [epoch(f[3]) for f in botc if f[4] == 'true' and f[3]], s.train_start)
        judged = [(gh_rl._int(f[9]) or 0, f'{f[9]}\t{f[10]}', f) for f in ctl
                  if f[8] == 'judge' and epoch(f[3]) > s.train_start]
        if judged:
            j = max(judged, key=lambda x: (x[0], x[1]))[2]   # sort -n | tail -n1
            s.last_judged, s.last_verdict = gh_rl._int(j[9]) or 0, j[10]
        else:
            s.last_judged, s.last_verdict = 0, ''
        # A STOP verdict is terminal the moment it is posted, before the label lands: a crash
        # between the two must not resume reviewing.
        s.waived = 'review-waived' in [x.get('name') for x in pr.get('labels') or []] or s.last_verdict == 'stop'

        s.bot_seen = int(bot_reviews > 0 or bot_reactions > 0 or s.clean_at > 0 or bot_replies > 0 or bool(st))

        s.now = now()
        decide(s, self.o)
        # REST can't see a bare "Unresolve" click, so a convergence read from REST threads is
        # confirmed over GraphQL (one cheap query, even at the reserve) before it is reported.
        if s.action == 'converged' and s.threads_src == 'rest':
            low, gh_rl.GQL_LOW = gh_rl.GQL_LOW, 0
            # (Under PR_REVIEW_FORCE_REST=1, a test flag, the confirmation is REST too: always held.)
            ok, v, src = gh_rl.threads_read(R, N, 1)
            if ok and src == 'graphql':
                s.threads_json, s.threads_src = v, src
                self.count_threads(); decide(s, self.o)
            else:
                if ok: s.threads_json = v   # the counts are still the first REST read's
                s.threads_src = 'rest'; self.hold_rest_converge()
            gh_rl.GQL_LOW = low

    def hold_rest_converge(self):
        s = self.s
        if s.action == 'converged' and s.threads_src == 'rest':
            s.action, s.reason = 'wait', 'converged per REST thread data; confirming over GraphQL once it has budget'

    def count_threads(self):
        """Thread counts from threads_json (gh_rl threads_read)."""
        s, me, a = self.s, self.me, s_author(self.s)
        th = []
        for t in s.threads_json:
            c0 = (t.get('comments') or [{}])[0] or {}
            hay = ascii_lower(tostring(gh_rl.alt(t.get('path'), '')) + ' ' + tostring(gh_rl.alt(c0.get('body'), '')))
            th.append((tostring(t.get('resolved')), who(gh_rl.alt(t.get('last_by'), '')),
                       any(i in hay for i in self.ignore)))
        # On REST, threads missing from the cache count as unresolved: say how many.
        s.threads_uncached = sum(1 for t in s.threads_json if t.get('id') is None) if s.threads_src == 'rest' else 0
        s.threads = len(th)
        open_ = [x for x in th if x[0] == 'false' and not x[2]]
        s.unresolved = len(open_)
        # Author-side last word = deliberately open ("leaving this open for a human") — not actionable.
        s.answered_open = sum(1 for x in open_ if x[1] == a or (me and x[1] == me))
        s.actionable = s.unresolved - s.answered_open
        s.unanswered = sum(1 for x in open_ if x[1] == self.bot)
        s.ignored = sum(1 for x in th if x[0] == 'false' and x[2])

    def emit(self):
        s = self.s
        self.emitted = True
        say(jdump({
            'repo': self.repo, 'pr': int(self.pr), 'action': s.action, 'reason': s.reason,
            'sources': {'threads': s.threads_src, 'ci': s.ci_src}, 'threads_uncached': s.threads_uncached,
            'head': s.head_sha, 'head_reviewed': s.reviewed_sha == s.head_sha, 'reviewed': s.reviewed_sha,
            'head_age_s': s.now - s.head_at,
            'unresolved': s.unresolved, 'actionable': s.actionable, 'answered_open': s.answered_open,
            'unanswered_by_bot': s.unanswered, 'ignored_open': s.ignored, 'threads_total': s.threads,
            'review_body_pending': s.body_pending == 1, 'ci_failing': s.ci_fail, 'ci_pending': s.ci_pending,
            'mergeable': s.mergeable, 'eyes_active': s.eyes_active == 1,
            'thumbs_fresh': s.thumbs_fresh == 1, 'thumbs_by': s.thumbs_by or '', 'converged_by': s.converged_by or '',
            'code_review': None if not s.code_status else
            {'status': s.code_status, 'sha': s.code_sha, 'findings': s.code_findings},
            'human_approved': s.approved_at > 0, 'human_changes_requested': s.human_cr_at > 0,
            'trigger_pending': s.trigger_pending == 1, 'trigger_count': s.trigger_count,
            'triggers_head': s.triggers_head, 'bot_seen': s.bot_seen == 1,
            'train_start': iso_utc(s.train_start) if s.train_start > 0 else None,
            'train_rounds': s.train_rounds, 'last_judged_round': s.last_judged,
            'judge_due': s.train_rounds // 5 > s.last_judged // 5,
            'last_verdict': s.last_verdict.upper() if s.last_verdict else None, 'waived': bool(s.waived)}))

    # -- watcher --------------------------------------------------------------------
    def probe_moved(self):
        """Probe (watcher only): cget every REST URL the snapshot reads, every page, with the
        snapshot's own filters — plus review comments and CI for the GraphQL parts. → True if
        anything moved (or can't tell); sets dirty_threads / dirty_ci."""
        C, R, N, h = gh_rl.C, self.repo, self.pr, self.s.head_sha
        moved = False
        self.dirty_threads = self.dirty_ci = 0
        probes = [('pr', lambda: C.cget(f'repos/{R}/pulls/{N}')),
                  ('reviews', lambda: C.cget_all(f'repos/{R}/pulls/{N}/reviews?per_page=100', REVIEWS_JQ)),
                  ('reactions', lambda: C.cget_all(f'repos/{R}/issues/{N}/reactions?per_page=100', REACTIONS_JQ)),
                  ('comments', lambda: C.cget_all(f'repos/{R}/issues/{N}/comments?per_page=100', self.comments_jq)),
                  ('threads', lambda: C.cget_all(f'repos/{R}/pulls/{N}/comments?per_page=100', gh_rl.THREADS_REST_JQ)),
                  ('runs', lambda: C.cget_all(f'repos/{R}/commits/{h}/check-runs?per_page=100', gh_rl.CI_RUNS_JQ)),
                  ('status', lambda: C.cget_all(f'repos/{R}/commits/{h}/status?per_page=100', gh_rl.CI_STATUS_JQ))]
        for p, f in probes:
            C.changed = 0
            if not f(): C.changed = 1                     # can't tell: assume it moved
            if C.changed != 1: continue
            moved = True
            if p == 'threads': self.dirty_threads = 1
            if p in ('runs', 'status'): self.dirty_ci = 1
        return moved


def s_author(s):
    return getattr(s, 'author', '')


def parse_args(argv):
    o = S(wait=0, interval=5, timeout=1800, grace=900, retrigger=1800, eyes_ttl=3600, limit_ttl=3600,
          bot='chatgpt-codex-connector', ignore=[], self_test=False, repo='', pr='')

    def num(v):
        # All timing flags feed sleeps and arithmetic — bounded base-10 integers, so a typo
        # can't hot-poll GitHub.
        if not re.fullmatch(r'[0-9]{1,9}', v or ''): raise Die(f'expected an integer (1-9 digits), got: {v or "<missing>"}')
        return int(v)

    i = 0
    while i < len(argv):
        a, nxt = argv[i], argv[i + 1] if i + 1 < len(argv) else ''
        if a == '--wait': o.wait = 1
        elif a == '--interval':
            o.interval = num(nxt); i += 1
            if o.interval < 1: raise Die('interval must be >= 1')
        elif a == '--timeout': o.timeout = num(nxt); i += 1
        elif a == '--bot':
            if not nxt: raise Die('missing --bot value')
            b = ascii_lower(nxt); o.bot = b[:-5] if b.endswith('[bot]') else b; i += 1
        elif a == '--ignore':
            if not nxt.strip(): raise Die('empty --ignore phrase would mute every thread')
            o.ignore.append(nxt); i += 1
        elif a == '--grace': o.grace = num(nxt); i += 1
        elif a == '--retrigger-after': o.retrigger = num(nxt); i += 1
        elif a == '--eyes-ttl': o.eyes_ttl = num(nxt); i += 1
        elif a == '--limit-ttl': o.limit_ttl = num(nxt); i += 1
        elif a == '--self-test': o.self_test = True
        elif a.startswith('-'): raise Die(f'unknown option: {a}')
        elif not o.repo: o.repo = a
        elif not o.pr: o.pr = a
        else: raise Die(f'extra arg: {a}')
        i += 1
    return o


# --------------------------------------------------------------- wait audit
# Background watchers get reaped without a word: the harness only records "[killed]" in the
# task file, and no exit code survives. So --wait journals its own lifecycle. SIGKILL (and
# TerminateProcess on Windows) cannot be trapped — a `start` line with no matching `exit`
# line IS that record (harness reap or OOM); a `signal` line names a catchable killer.
# Override the path with $PR_STATE_LOG.
class WaitLog:
    def __init__(self, o):
        self.path = os.environ.get('PR_STATE_LOG') or os.path.join(os.path.expanduser('~'), '.pr-state-wait.log')
        self.o = o

    def __call__(self, ev, msg=''):
        try:
            ts = time.strftime('%Y-%m-%dT%H:%M:%S%z')
            ts = ts[:-2] + ':' + ts[-2:] if re.search(r'[+-]\d{4}$', ts) else ts
            with open(self.path, 'a', encoding='utf-8', newline='\n') as f:
                f.write(f'{ts} {ev:<6} pid={os.getpid():<7d} ppid={os.getppid():<7d} '
                        f'{self.o.repo}#{self.o.pr} {msg}\n')
        except OSError:
            pass


def parent_cmdline():
    try:
        with open(f'/proc/{os.getppid()}/cmdline', 'rb') as f:
            return f.read().replace(b'\0', b' ').replace(b'\n', b' ').decode(errors='replace')[:50]
    except OSError:
        return ''


def main(argv):
    try:
        o = parse_args(argv)
    except Die as d:
        die_json(str(d)); return 1
    if o.self_test: return self_test()
    if not (o.repo and o.pr): die_json('usage: pr_state.py <owner/repo> <pr> [--wait]'); return 1
    if '/' not in o.repo: die_json(f'repo must be owner/name, got: {o.repo}'); return 1
    if not re.fullmatch(r'[0-9]+', o.pr): die_json(f'pr must be a number, got: {o.pr}'); return 1
    if not re.fullmatch(r'[A-Za-z0-9._-]+', o.bot): die_json(f'bad --bot: {o.bot}'); return 1
    gh.set_context('pr_state.py', argv)
    gh_rl.check_env()
    if o.wait != 1: return run(o, None)

    wlog = WaitLog(o)
    orc_box = {}
    rc = [1]

    def wdie(name, code):
        wlog('signal', f'SIG{name}')
        orc = orc_box.get('o')
        if not (orc and getattr(orc, 'emitted', False)):
            say(jdump({'repo': o.repo, 'pr': int(o.pr), 'action': 'killed',
                       'reason': f'SIG{name} — watcher terminated externally, not a state change'}))
        raise SystemExit(code)

    for name in ('HUP', 'INT', 'TERM', 'BREAK'):
        sig = getattr(signal, 'SIG' + name, None)
        if sig is None: continue
        try: signal.signal(sig, lambda n, _f, name=name: wdie(name, 128 + n))
        except (OSError, ValueError): pass
    wlog('start', f'timeout={o.timeout}s parent={parent_cmdline()}')
    try:
        rc[0] = run(o, wlog, orc_box)
    except SystemExit as e:
        rc[0] = e.code if isinstance(e.code, int) else 1
    finally:
        orc = orc_box.get('o')
        st = getattr(orc, 'stats', {}) if orc else {}
        wlog('exit', f'rc={rc[0]} reparented={"yes" if os.getppid() == 1 else "no"} full={st.get("full", 0)} '
                     f'partial={st.get("partial", 0)} cached={st.get("cached", 0)} memo={gh_rl.C.memo}')
    return rc[0]


def run(o, wlog, box=None):
    orc = Oracle(o.repo, o.pr, o)
    if box is not None: box['o'] = orc
    orc.stats = st = {'full': 0, 'partial': 0, 'cached': 0}
    s = orc.s
    deadline = now() + o.timeout
    prev, fails = '', 0
    # Snapshot cost before cget: 7 REST + 2 GraphQL (threads, gh pr checks). Its REST reads are
    # now 304s (free) unless something moved, so SNAP_CORE is an upper bound. The watcher's poll
    # interval stretches as the shared budget drains (gh_rl rl_interval), and sets GQL_LOW
    # so snapshots move to REST once GraphQL is down to its reserve.
    SNAP_CORE, SNAP_GQL = 7, 2
    # Probe (watcher only): see probe_moved. All 304 (free) → nothing moved: re-run decide()
    # on the last snapshot with a fresh clock, since grace / retrigger / TTL windows are
    # time-based. Something moved → a partial snapshot: its REST reads come from this round's
    # cache (no second request), and the two GraphQL reads run only if their probes moved
    # (threads: review comments; CI: check runs or statuses, or a new HEAD). A probe error
    # counts as everything moved. A full snapshot (both GraphQL reads) still runs every
    # FULL_EVERY: resolve/unresolve clicks are GraphQL-only, so they show at most FULL_EVERY +
    # one interval late. Deletions and edits on any page do show, since a 304 is checked
    # against the very bytes the snapshot used.
    fe = os.environ.get('PR_STATE_FULL_EVERY', '300')
    if not re.fullmatch(r'[0-9]{1,6}', fe): die_json('PR_STATE_FULL_EVERY must be an integer'); return 1
    FULL_EVERY = int(fe)
    last_full = 0
    # Polls are mostly free 304s, so the budget-aware interval charges a snapshot's cost
    # amortized over FULL_EVERY. The cache is on disk, so even the first probe of a new watcher
    # compares against the bytes its first snapshot read.
    POLL_CORE = SNAP_CORE * o.interval // max(FULL_EVERY, 1) + 1 if FULL_EVERY else 1
    POLL_GQL = SNAP_GQL * o.interval // max(FULL_EVERY, 1) + 1 if FULL_EVERY else 1
    if o.wait == 1: interval = gh_rl.rl_interval(o.interval, POLL_CORE, POLL_GQL)
    elif not os.environ.get('GH_RL_DEADLINE'): os.environ['GH_RL_DEADLINE'] = str(now() + 90)   # foreground snapshot
    while True:
        gh_rl.C.round = set()   # a new round: every read is conditional again
        if o.wait == 1:   # ghx may sleep out a limit for ≤75s; longer waits are ours, below
            os.environ['GH_RL_DEADLINE'] = str(min(now() + 75, deadline))
        if o.wait == 1 and last_full > 0 and now() - last_full < FULL_EVERY:
            if not orc.probe_moved():
                s.now = now(); decide(s, o); orc.hold_rest_converge(); st['cached'] += 1; got = True
            else:              # partial: last_full stays, so the periodic full snapshot still comes
                orc.snap_reuse = 1
                got = orc.take_snapshot()
                if got: st['partial'] += 1
                else: last_full = 0
                orc.snap_reuse = 0
        elif orc.take_snapshot():
            got = True; last_full = now(); st['full'] += 1
        else:
            got = False; last_full = 0
        if got:
            fails = 0
            if o.wait == 0: orc.emit(); return 0
            fp = '|'.join(str(x) for x in (s.action, s.head_sha, s.reviewed_sha, s.actionable, s.ci_fail, s.mergeable,
                                           s.thumbs_at, s.approved_at, s.clean_at, s.limit_at, s.code_status, s.code_sha))
            if s.action != 'wait': orc.emit(); return 0
            if prev and fp != prev: orc.emit(); return 0
            prev = fp
        else:
            # A rate limit is not an API failure: the watcher waits it out (the interval below
            # reaches the reset); only real errors count toward the 3-strikes stop.
            if rl_kind(orc.errmsg) == 'none': fails += 1
            if o.wait == 0: die_json(orc.errmsg); return 1
            if fails >= 3: die_json(f'3 consecutive API failures: {orc.errmsg}'); return 1
        left = deadline - now()
        if left <= 0:
            say(jdump({'repo': o.repo, 'pr': int(o.pr), 'action': 'timeout', 'reason': f'no change in {o.timeout}s'}))
            return 10
        interval = gh_rl.rl_interval(o.interval, POLL_CORE, POLL_GQL)
        if interval > o.interval * 4 and wlog: wlog('budget', f'interval={interval}s gql_low={gh_rl.GQL_LOW}')
        # never sleep past the deadline — --timeout is a wall-clock bound.
        time.sleep(min(interval, left))


if __name__ == '__main__':
    gh_rl.stdio_utf8()
    sys.exit(main(sys.argv[1:]))
