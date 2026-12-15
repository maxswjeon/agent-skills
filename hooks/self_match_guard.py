#!/usr/bin/env python3
"""self_match_guard.py — Claude Code PreToolUse hook: refuse a process kill whose pattern also
matches the shell that runs it.

`pkill -f PAT`, `kill $(pgrep -f PAT)` and `ps ... | grep PAT | ... kill` test PAT against every
process's full command line. The shell running the command carries the command text in its own
command line: Claude Code's Bash tool wrapper, `bash -c`, the remote shell `ssh host '...'`
starts, `qm guest exec ID -- sh -c "..."`, `docker exec c sh -c`, and every `$(...)` subshell.
pgrep and pkill skip only their own process, so when PAT matches that text the command kills its
own shell midway, counts the shell as a process that is still alive, or polls forever.

The hook parses the command, follows sh -c, ssh, eval, sudo, docker/kubectl/qm/pct exec, $(...)
and shell heredocs into the inner commands, works out which command lines each lookup can see on
the machine it runs on, and applies the lookup's own filters (pgrep -f/-x/-i/-A/-P, grep
-v/-E/-F/-i/-w/-x, awk /re/, `grep -v $$`, a per-PID `ps -p $p | grep -q` check) to them.

  deny   a shell line survives and the result is killed (pkill, xargs kill, kill $(...), a
         variable or loop variable that is killed), or it is the condition of a while/until
         loop, which then never ends
  warn   a shell line survives and the result is used otherwise: a count, an exit status,
         $(...) that is not killed, xargs or while-read without a kill
  allow  everything else, including a lookup whose output is only printed and anything the
         parser cannot follow: the hook never blocks on its own failure

  self_match_guard.py              hook mode: PreToolUse JSON on stdin, decision JSON on stdout
  self_match_guard.py --check CMD  print the decision for CMD (stdin when CMD is omitted)
  self_match_guard.py --self-test  offline checks

A command containing `self-match-ok` is let through, for a false positive you have checked.
"""
import collections
import json
import re
import shlex
import sys

OVERRIDE = 'self-match-ok'
LIT = '\ue000'          # a $ quoted literal ('$p', \$): not an expansion, though shown as $
SHELLVAL = '\ue001'     # in a program handed on (awk), a value the shell expands and we cannot know
SELF_PID = '424242'                      # stands for $$ when testing grep -v ...$$...
SHELL = 'the shell running it'
# Claude Code's Bash tool runs `<shell> -c "source <snapshot> && eval '<command>' && pwd -P >| ..."`
# with every ' of the command written as '"'"'. This is that command line, as pgrep sees it.
WRAPPER = ("/bin/bash -c source /home/user/.claude/shell-snapshots/snapshot-bash.sh 2>/dev/null || true "
           "&& eval '%s' < /dev/null && pwd -P >| /tmp/claude-cwd")
WRAPPER_HEAD = WRAPPER.split('%s')[0]
# process names above a Bash tool command: its shell, and Claude Code
TOP_NAMES = [(SHELL, 'bash'), (SHELL, 'zsh'), ('Claude Code itself, an ancestor of this command', 'claude')]
KILLERS = {'kill', 'pkill', 'killall', 'skill', 'taskkill', 'stop-process'}
GREPS = {'grep', 'egrep', 'fgrep'}
SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ash', 'ksh', 'mksh', 'fish'}
PWSH = {'pwsh', 'powershell'}
C_RUNNERS = {'su', 'runuser', 'flock', 'script'}          # run the argument of -c / --command
DECLARERS = {'export', 'local', 'readonly', 'declare', 'typeset'}
EXEC_SHELLS = {'bash'}    # replace themselves (exec) with a single external command; dash and sh do not
# a shell running one of these stays alive: only an external command can replace it by exec
SHELL_BUILTINS = {
    'eval', 'source', '.', 'cd', 'export', 'read', 'test', '[', '[[', 'echo', 'printf', 'set',
    'shift', 'trap', 'wait', 'local', 'declare', 'typeset', 'readonly', 'unset', 'alias', 'let',
    'true', 'false', ':', 'type', 'hash', 'ulimit', 'umask', 'times', 'kill', 'for', 'case',
    'select', 'function', 'exit', 'return', 'break', 'continue', 'getopts', 'jobs', 'fg', 'bg',
    'disown', 'pushd', 'popd', 'dirs', 'shopt', 'enable', 'mapfile', 'readarray', 'history',
}
LEAD = {'!', '{', '}', 'if', 'then', 'else', 'elif', 'do', 'while', 'until', 'time'}
# wrapper: (option letters that take an argument, positional arguments before the command)
WRAPPERS = {
    'sudo': ('ugpCDhUrtT', 0), 'doas': ('uC', 0), 'command': ('', 0), 'exec': ('a', 0),
    'builtin': ('', 0), 'nohup': ('', 0), 'nice': ('n', 0), 'ionice': ('cnp', 0),
    'timeout': ('sk', 1), 'env': ('uCS', 0), 'stdbuf': ('ioe', 0), 'setsid': ('', 0),
    'chrt': ('', 1), 'taskset': ('', 1), 'xargs': ('IdEnLPsa', 0), 'busybox': ('', 0),
    'unbuffer': ('', 0),
}
WRAPPER_LONG_ARG = {
    'sudo': {'user', 'group', 'host', 'prompt', 'close-from', 'chdir', 'chroot', 'other-user',
             'role', 'type', 'command-timeout'},
    'env': {'unset', 'chdir', 'split-string', 'argv0'},
    'timeout': {'signal', 'kill-after'},
    'nice': {'adjustment'},
    'ionice': {'class', 'classdata', 'pid', 'pgid', 'uid'},
    'stdbuf': {'input', 'output', 'error'},
    'xargs': {'max-args', 'max-procs', 'delimiter', 'arg-file', 'max-chars', 'process-slot-var'},
}
PARENT_WRAPPERS = {'sudo', 'doas', 'timeout', 'xargs', 'unbuffer'}   # stay alive as the parent
EXEC_LAUNCHERS = {'docker', 'podman', 'nerdctl', 'kubectl', 'oc', 'lxc', 'incus', 'pct', 'qm',
                  'lxc-attach'}
DOCKER_ARG = {'-e', '--env', '-u', '--user', '-w', '--workdir', '--env-file', '--detach-keys'}
SSH_ARG = set('BbcDEeFIiJLlmOoPpQRSWw')
PG_ARG_SHORT = set('dgGPstuUFrqO')
PG_ARG_LONG = {'delimiter', 'pgroup', 'group', 'parent', 'session', 'terminal', 'euid', 'uid',
               'pidfile', 'signal', 'ns', 'nslist', 'cgroup', 'env', 'older', 'queue', 'runstates'}
PG_RESTRICT_LONG = {'parent', 'pidfile'}    # -g/-s/-t/--cgroup may select the shell's own group
PS_ARG_LONG = {'pid', 'ppid', 'sid', 'quick-pid', 'tty', 'format', 'sort', 'cols', 'columns',
               'rows', 'width', 'group', 'Group', 'user', 'User', 'pgrp'}
PS_SELECT_LONG = {'pid', 'ppid', 'sid', 'quick-pid', 'tty', 'pgrp'}
ASSIGN = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\+?=')
VAR = re.compile(r'\$[\w{($]')
NAME_REF = re.compile(r'\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))')
VAR_WORD = re.compile(r'^\$\{?([A-Za-z_]\w*)\}?$')
PROC_CMDLINE = re.compile(r'/proc/\$\{?([A-Za-z_]\w*)\}?/cmdline')
UNPRINTABLE = re.compile(r'[\x00-\x1f\x7f]')
OPS = re.compile(r'\|\||&&|;;&|;;|;&|\|&|>>|<<<|<<-|<<|&>>|&>|>&|<&|>\||<>|[|&;<>()\n]')
REDIRS = {'<', '>', '>>', '<<', '<<-', '<<<', '&>', '&>>', '>&', '<&', '>|', '<>'}
POSIX_CLASSES = {
    '[:alpha:]': 'a-zA-Z', '[:digit:]': '0-9', '[:alnum:]': 'a-zA-Z0-9', '[:upper:]': 'A-Z',
    '[:lower:]': 'a-z', '[:space:]': r'\s', '[:blank:]': r' \t', '[:xdigit:]': '0-9A-Fa-f',
    '[:punct:]': r'!-/:-@\[-`{-~', '[:word:]': r'\w',
}


# ---------------------------------------------------------------- shell lexer

def unlit(s):
    """Text as the next shell or program sees it: literal $ back to $."""
    return s.replace(LIT, '$') if s else s


def shell_text(w):
    """A word as the program it is handed to reads it: a $x the shell expands becomes SHELLVAL,
    a quoted-literal $ is a plain $."""
    return unlit(re.sub(r'\$(\{[^}]*\}|[A-Za-z_]\w*|[0-9@*#?$!-])', SHELLVAL, w))


def match_paren(text, k):
    """text[k] == '('. Return the index of the matching ')', skipping quoted parts."""
    depth, i, n = 0, k, len(text)
    while i < n:
        c = text[i]
        if c == '\\':
            i += 2
            continue
        if c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                break
            i = j + 1
            continue
        if c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == '\\' else 1
            i += 1
            continue
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError('unbalanced (')


def match_backtick(text, k):
    i = k + 1
    while i < len(text):
        if text[i] == '\\':
            i += 2
            continue
        if text[i] == '`':
            return i
        i += 1
    raise ValueError('unbalanced `')


def body_substs(body):
    """The command substitutions a shell runs while expanding an unquoted heredoc body."""
    out, i = [], 0
    try:
        while i < len(body):
            if body[i] == '\\':
                i += 2
            elif body.startswith('$(', i):
                j = match_paren(body, i + 1)
                if not body.startswith('$((', i):
                    out.append(body[i + 2:j])
                else:
                    out += body_substs(body[i + 3:j - 1])
                i = j + 1
            elif body[i] == '`':
                j = match_backtick(body, i)
                out.append(body[i + 1:j])
                i = j + 1
            else:
                i += 1
    except ValueError:
        pass
    return out


ANSI_C = {'n': '\n', 't': '\t', 'r': '\r', 'a': '\a', 'b': '\b', 'e': '\x1b', 'E': '\x1b', 'f': '\f',
          'v': '\v', '\\': '\\', "'": "'", '"': '"', '?': '?'}


def ansi_c(body):
    """The text of a $'...' body: backslash escapes decoded as bash does."""
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c != '\\' or i + 1 >= len(body):
            out.append(c)
            i += 1
            continue
        d = body[i + 1]
        m = None
        if d in ANSI_C:
            out.append(ANSI_C[d])
            i += 2
        elif d in '01234567' and re.match(r'[0-7]{1,3}', body[i + 1:]):
            m = re.match(r'[0-7]{1,3}', body[i + 1:])
            out.append(chr(int(m.group(), 8)))
            i += 1 + len(m.group())
        elif d in 'xuU' and re.match(r'[0-9A-Fa-f]{1,%d}' % {'x': 2, 'u': 4, 'U': 8}[d], body[i + 2:]):
            m = re.match(r'[0-9A-Fa-f]{1,%d}' % {'x': 2, 'u': 4, 'U': 8}[d], body[i + 2:])
            out.append(chr(int(m.group(), 16)))
            i += 2 + len(m.group())
        elif d == 'c' and i + 2 < len(body):
            out.append(chr(ord(body[i + 2]) & 0x1f))
            i += 3
        else:
            out.append(c)
            i += 1
    return ''.join(out)


def lex(text, env=None):
    """Split shell text into ('w', word, substitutions) and ('op', operator) tokens, plus the
    heredoc bodies in operator order. Quotes are removed and $NAME is replaced where env knows
    NAME; the bodies of $(...), `...`, <(...) and >(...) are returned as substitutions: text the
    shell runs in a subshell."""
    toks, docs, pending = [], [], []
    st = {'word': None, 'subs': [], 'delim': None, 'quoted': False, 'hd': 0}
    i, n = 0, len(text)

    def add(s):
        st['word'] = (st['word'] or '') + s

    def flush():
        if st['word'] is not None:
            if st['delim']:
                pending.append((st['word'], st['delim'], st['quoted']))
                st['delim'] = None
            toks.append(('w', st['word'], st['subs'], st['quoted']))
        st['word'], st['subs'], st['quoted'] = None, [], False

    def known(j):
        m = NAME_REF.match(text, j) if env else None
        if m and (m.group(1) or m.group(2)) in env:
            return env[m.group(1) or m.group(2)], m.end()
        return None

    while i < n:
        c = text[i]
        if c in ' \t\r':
            flush()
            i += 1
        elif c == '#' and st['word'] is None:
            j = text.find('\n', i)
            i = n if j < 0 else j
        elif c == '\\':
            st['quoted'] = True
            if not text.startswith('\n', i + 1):
                add(text[i + 1:i + 2].replace('$', LIT))
            i += 2
        elif c == "'":
            st['quoted'] = True
            j = text.find("'", i + 1)
            if j < 0:
                raise ValueError('unterminated quote')
            add(text[i + 1:j].replace('$', LIT))
            i = j + 1
        elif c == '"':
            st['quoted'] = True
            i += 1
            buf = []
            while True:
                if i >= n:
                    raise ValueError('unterminated quote')
                d = text[i]
                x = known(i) if d == '$' else None
                if d == '"':
                    i += 1
                    break
                if x:
                    buf.append(x[0])
                    i = x[1]
                elif d == '\\' and i + 1 < n and text[i + 1] in '"\\$`\n':
                    if text[i + 1] != '\n':
                        buf.append(LIT if text[i + 1] == '$' else text[i + 1])
                    i += 2
                elif text.startswith('$(', i):
                    j = match_paren(text, i + 1)
                    if not text.startswith('$((', i):
                        st['subs'].append(text[i + 2:j])
                    else:                                # $(( ... )): its $(...) still run
                        st['subs'] += body_substs(text[i + 3:j - 1])
                    buf.append(text[i:j + 1])
                    i = j + 1
                elif d == '`':
                    j = match_backtick(text, i)
                    st['subs'].append(text[i + 1:j])
                    buf.append(text[i:j + 1])
                    i = j + 1
                else:
                    buf.append(d)
                    i += 1
            add(''.join(buf))
        elif text.startswith("$'", i):                  # $'...': ANSI-C quoting, escapes decoded, no expansion
            st['quoted'] = True
            j = i + 2
            while j < n and text[j] != "'":
                j += 2 if text[j] == '\\' else 1
            if j >= n:
                raise ValueError('unterminated quote')
            add(ansi_c(text[i + 2:j]).replace('$', LIT))
            i = j + 1
        elif c == '$' and known(i):
            v, i = known(i)
            add(v)
        elif text.startswith('$(', i):
            j = match_paren(text, i + 1)
            if not text.startswith('$((', i):
                st['subs'].append(text[i + 2:j])
            else:                                        # $(( ... )): its $(...) still run
                st['subs'] += body_substs(text[i + 3:j - 1])
            add(text[i:j + 1])
            i = j + 1
        elif c == '`':
            j = match_backtick(text, i)
            st['subs'].append(text[i + 1:j])
            add(text[i:j + 1])
            i = j + 1
        elif c in '<>' and text.startswith('(', i + 1):
            j = match_paren(text, i + 1)
            flush()
            toks.append(('w', text[i:j + 1], [text[i + 2:j]], False))
            i = j + 1
        elif c in '|&;<>()\n':
            op = OPS.match(text, i).group()
            if (op[0] in '<>' or op.startswith('&>')) and (st['word'] or '').isdigit() and not st['subs']:
                st['word'] = None                      # the fd number of 2>/dev/null
            flush()
            if op in ('<<', '<<-'):                     # the k-th heredoc operator reads docs[k]
                toks.append(('op', op, st['hd']))
                st['hd'] += 1
            else:
                toks.append(('op', op))
            i += len(op)
            if op in ('<<', '<<-'):
                st['delim'] = op
            if op == '\n' and pending:
                for delim, kind, quoted in pending:
                    body = []
                    while i < n:
                        j = text.find('\n', i)
                        j = n if j < 0 else j
                        line, i = text[i:j], min(j + 1, n)
                        if (line.lstrip('\t') if kind == '<<-' else line) == delim:
                            break
                        body.append(line)
                    body = '\n'.join(body)
                    docs.append((body, [] if quoted else body_substs(body)))
                pending.clear()
        else:
            add(c)
            i += 1
    flush()
    return toks, docs


class Cmd:
    def __init__(self):
        self.words, self.subs, self.docs, self.redirs = [], [], [], []   # subs: (word index or -1, text)
        self.quoted = []                                 # per word: did quoting keep it from splitting
        self.fdef = None                                 # (name, k): a function definition, not a command
        self.redirected = False
        self.sub = False                                 # inside ( ... ): a subshell
        self.paren = 0                                   # how many ( ... ) it is inside
        self.stdin = False                               # input redirected: <, <<, <<<


class Pipeline(list):
    sep = None                                           # the operator that ends it


def split_env(c):
    """env -S 'cmd args' (--split-string): the split words are the command, so put them in place."""
    w = c.words
    for i, x in enumerate(w):
        if cmd_name(x) != 'env':
            continue
        j = i + 1
        while j < len(w) and w[j].startswith('-') and w[j] != '--':
            t, op = w[j], None
            if t in ('-S', '--split-string') and j + 1 < len(w):
                op, n = w[j + 1], 2
            elif t.startswith('--split-string='):
                op, n = t.split('=', 1)[1], 1
            elif t.startswith('-S') and len(t) > 2:
                op, n = t[2:], 1
            if op is not None:
                try:
                    new = shlex.split(unlit(op))
                except ValueError:
                    new = unlit(op).split()
                c.words = w[:j] + new + w[j + n:]
                c.quoted = c.quoted[:j] + [False] * len(new) + c.quoted[j + n:]
                shift = len(new) - n
                c.subs = [(k if k < j else j if k < j + n else k + shift, sub) for k, sub in c.subs]
                return
            j += 2 if t in ('-u', '-C', '--unset', '--chdir') else 1
        return


class Parsed(list):
    fbodies = []                                         # the Parsed body of each function definition, in order


def cut_functions(toks):
    """Take `name() { ... }` and `function name [()] { ... }` out of the token stream: a body runs
    only where the function is called. Each definition leaves a ('fdef', name, k) marker where it
    runs, k indexing the returned [(name, body tokens)]."""
    out, defs, i = [], [], 0
    while i < len(toks):
        t = toks[i]
        name, j = None, None
        at_start = i == 0 or toks[i - 1][0] == 'op' or toks[i - 1][1] in LEAD
        if (at_start and t[0] == 'w' and re.fullmatch(r'[A-Za-z_][\w.:-]*', t[1]) and not t[2]
                and toks[i + 1:i + 3] == [('op', '('), ('op', ')')]):
            name, j = t[1], i + 3
        elif at_start and t[0] == 'w' and t[1] == 'function' and i + 1 < len(toks) and toks[i + 1][0] == 'w':
            name, j = toks[i + 1][1], i + 2
            if toks[j:j + 2] == [('op', '('), ('op', ')')]:
                j += 2
        if name is not None:
            while j < len(toks) and toks[j] == ('op', '\n'):
                j += 1
            if j < len(toks) and toks[j][0] == 'w' and toks[j][1] == '{':
                depth, k = 0, j
                while k < len(toks):
                    if toks[k][0] == 'w' and toks[k][1] == '{':
                        depth += 1
                    elif toks[k][0] == 'w' and toks[k][1] == '}':
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                defs.append((name, toks[j + 1:k]))
                out.append(('fdef', name, len(defs) - 1))
                i = k + 1
                continue
        out.append(t)
        i += 1
    return out, defs


def parse(text, env=None):
    toks, docs = lex(text, env)
    toks, defs = cut_functions(toks)
    out = assemble(toks, docs)
    out.fbodies = [assemble(body, docs) for _, body in defs]
    return out


def assemble(toks, docs):
    out, st = Parsed(), {'pl': Pipeline(), 'cmd': None, 'depth': 0}
    target = False

    def cmd():
        if st['cmd'] is None:
            st['cmd'] = Cmd()
            st['cmd'].sub = st['depth'] > 0
            st['cmd'].paren = st['depth']
        return st['cmd']

    def close_cmd():
        c = st['cmd']
        if c is not None and (c.words or c.docs or c.subs):
            split_env(c)
            st['pl'].append(c)
        st['cmd'] = None

    def close_pl(sep):
        close_cmd()
        if st['pl']:
            st['pl'].sep = sep
            out.append(st['pl'])
        st['pl'] = Pipeline()

    for t in toks:
        if t[0] == 'fdef':                               # a function definition runs here
            close_pl(';')
            d = Cmd()
            d.fdef, d.paren = (t[1], t[2]), st['depth']
            st['pl'].append(d)
            close_pl(';')
            continue
        if t[0] == 'op':
            op = t[1]
            if op in ('|', '|&'):
                close_cmd()
            elif op in REDIRS:
                cmd().redirected = True
                if op.startswith('<'):
                    cmd().stdin = True
                if op in ('<<', '<<-') and len(t) > 2 and t[2] < len(docs):
                    body, subs = docs[t[2]]
                    cmd().docs.append(body)
                    cmd().subs += [(-1, x) for x in subs]
                target = True
            else:
                if op == '(':
                    st['depth'] += 1
                elif op == ')':
                    st['depth'] = max(0, st['depth'] - 1)
                close_pl(op)
            continue
        c = cmd()
        if target:                                       # redirect target: not an argument
            target = False
            c.redirs.append(t[1])
            c.subs += [(-1, x) for x in t[2]]
            continue
        c.subs += [(len(c.words), x) for x in t[2]]
        c.words.append(t[1])
        c.quoted.append(t[3] if len(t) > 3 else False)
    close_pl(None)
    return out


def cmd_name(w):
    n = w.replace('\\', '/').rsplit('/', 1)[-1].lower()
    return n[:-4] if n.endswith('.exe') else n


def proc_name(cmdline):
    """The process name (comm, 15 characters) pgrep matches without -f."""
    return cmd_name(cmdline.split(' ', 1)[0])[:15]


def resolve(words):
    """(index, name, leading keywords) of the command word, past assignments, keywords and
    wrappers such as sudo, env, timeout and xargs. (None, None, lead) when there is none."""
    i, lead = 0, []
    while i < len(words):
        w = words[i]
        if w in LEAD:
            lead.append(w)
            i += 1
            continue
        if ASSIGN.match(w):
            i += 1
            continue
        name = cmd_name(w)
        if name == 'command' and words[i + 1:i + 2] and words[i + 1] in ('-v', '-V'):
            return None, None, lead
        if name in WRAPPERS:
            argopts, skip = WRAPPERS[name]
            i += 1
            while i < len(words):
                t = words[i]
                if t == '--':
                    i += 1
                    break
                if t.startswith('--'):
                    nm, eq, _ = t[2:].partition('=')
                    i += 2 if not eq and nm in WRAPPER_LONG_ARG.get(name, ()) else 1
                    continue
                if t.startswith('-') and len(t) > 1:
                    i += 2 if len(t) == 2 and t[1] in argopts else 1
                    continue
                if ASSIGN.match(t):
                    i += 1
                    continue
                if skip:
                    skip -= 1
                    i += 1
                    continue
                break
            continue
        return i, name, lead
    return None, None, lead


def kill_zero(args):
    """True when kill's arguments select signal 0, which only tests: -0, -s 0, -n 0, --signal 0,
    --signal=0, -SIG0."""
    sig = None
    if args[:1] and args[0] in ('-s', '-n', '--signal') and len(args) > 1:
        sig = args[1]
    elif args[:1] and args[0].startswith('--signal='):
        sig = args[0].split('=', 1)[1]
    elif args[:1] and args[0].startswith('-') and len(args[0]) > 1 and not args[0].startswith('--'):
        sig = args[0][1:]
    if sig is None:
        return False
    sig = sig.upper()
    return (sig[3:] if sig.startswith('SIG') else sig) == '0'


def is_killer(name, args):
    """True for a command that sends a real signal: kill -0 and pkill -0 only test."""
    if name not in KILLERS:
        return False
    if name == 'kill':
        return not (args[:1] in (['-l'], ['-L'], ['--list'], ['--table']) or kill_zero(args))
    if name == 'pkill':
        spec = pgrep_spec(args)
        return not (spec and spec['signal'] in ('0', 'SIG0'))
    return True


def literal_envs(pipelines, cap=8):
    """The ways to read "$NAME" patterns: one env per combination of the literal values each
    variable is set to (a name set to A and later B is tried as both, since the parse has no
    order). A name also set by for, read or a computed value stays unresolved. A `NAME=value cmd`
    prefix sets only cmd's environment, after the shell expanded cmd's words: it resolves nothing."""
    seen = collections.defaultdict(set)
    for pl in pipelines:
        for c in pl:
            idx, name, _ = resolve(c.words)
            if c.words[:1] == ['for'] and len(c.words) > 1:
                seen[c.words[1]].add(None)
            if name == 'read':
                for a in c.words[idx + 1:]:
                    if re.fullmatch(r'[A-Za-z_]\w*', a):
                        seen[a].add(None)
            words = c.words if idx is None else c.words[idx + 1:] if name in DECLARERS else []
            for w in words:
                m = ASSIGN.match(w)
                if m:
                    seen[m.group(1)].add(None if '$' in w or '`' in w else w[m.end():])
    envs = [{}]
    for k, vals in sorted(seen.items()):
        if None in vals or len(envs) * len(vals) > cap:
            continue
        envs = [dict(e, **{k: v}) for e in envs for v in sorted(vals)]
    return envs if envs != [{}] else []


# ---------------------------------------------------------------- nested commands

def ssh_remote(args, argset=SSH_ARG):
    """The remote command string of an ssh invocation, or None for a login shell."""
    j = 0
    while j < len(args):
        a = args[j]
        if a == '--':
            j += 1
            break
        if a.startswith('-') and len(a) > 1:
            for k, ch in enumerate(a[1:]):
                if ch in argset:
                    if k == len(a) - 2:
                        j += 1
                    break
            j += 1
            continue
        break
    rest = args[j + 1:]
    return ' '.join(rest) if rest else None


def shell_c(name, args):
    """The -c command text of a shell invocation, or None."""
    if name in PWSH:
        for j, a in enumerate(args):
            if a.lower() in ('-c', '-command'):
                return ' '.join(args[j + 1:]) or None
        return None
    cflag, j = False, 0
    while j < len(args):
        a = args[j]
        if a == '--':
            j += 1
            break
        if a[:1] in '-+' and len(a) > 1:
            if a.startswith('--'):
                j += 2 if a in ('--rcfile', '--init-file') else 1
                continue
            if 'c' in a[1:]:
                cflag = True
            j += 2 if a in ('-o', '+o', '-O', '+O') else 1
            continue
        break
    return args[j] if cflag and j < len(args) else None


def runs(name, args, argv):
    """_runs, with each text as the shell it is handed to reads it."""
    return [(unlit(t), m, unlit(line) if line else line) for t, m, line in _runs(name, args, argv)]


def _runs(name, args, argv):
    """Shell text this command runs: [(text, mode, command line)]. mode is 'same' (this shell,
    eval), 'local' (a child shell on this machine) or 'remote' (another machine or container,
    where only the given command line is visible)."""
    if name in SHELLS or name in PWSH:
        t = shell_c(name, args)
        if not t or (name in SHELLS and shell_noexec(args)):
            return []                                    # bash -n: reads the script, runs nothing
        return [(bind_script_args(unlit(t), args[args.index(t) + 1:]), 'local', ' '.join(argv))]
    if name == 'eval':
        return [(' '.join(args), 'same', None)]
    if name in C_RUNNERS:
        for j, a in enumerate(args):
            if a in ('-c', '--command') and j + 1 < len(args):
                return [(args[j + 1], 'local', ' '.join(argv))]
            if a.startswith('--command='):
                return [(a.split('=', 1)[1], 'local', ' '.join(argv))]
        return []
    if name in ('ssh', 'autossh'):
        remote = ssh_remote(args, SSH_ARG | {'M'} if name == 'autossh' else SSH_ARG)
        return [(remote, 'remote', 'bash -c ' + remote)] if remote else []
    if name == 'vagrant' and args[:1] == ['ssh']:
        for j, a in enumerate(args):
            if a in ('-c', '--command') and j + 1 < len(args):
                return [(args[j + 1], 'remote', 'bash -c ' + args[j + 1])]
        return []
    if name in EXEC_LAUNCHERS:
        if name == 'qm':
            if args[:2] != ['guest', 'exec']:
                return []
            if '--' in args:
                inner = args[args.index('--') + 1:]
            else:
                j = 3
                while j < len(args) and args[j].startswith('--'):
                    j += 2
                inner = args[j:]
        elif name != 'lxc-attach' and 'exec' not in args[:2]:
            return []
        elif '--' in args:
            inner = args[args.index('--') + 1:]
        elif name in ('docker', 'podman', 'nerdctl'):
            j = args.index('exec') + 1
            while j < len(args) and args[j].startswith('-'):
                j += 2 if args[j] in DOCKER_ARG else 1
            inner = args[j + 1:]
        else:
            return []
        # the launched program is the process there; a shell in it is added by its own -c
        return [(shlex.join(inner), 'remote', None)] if inner else []
    return []


def shell_noexec(args):
    """True when a shell's options turn execution off (-n, -o noexec): it only reads the script."""
    j = 0
    while j < len(args):
        a = args[j]
        if a == '--' or a[:1] not in '-+' or len(a) < 2:
            return False
        if a in ('-o', '+o', '-O', '+O'):
            if a == '-o' and j + 1 < len(args) and args[j + 1] == 'noexec':
                return True
            j += 2
            continue
        if a.startswith('--'):
            j += 2 if a in ('--rcfile', '--init-file') else 1
            continue
        if a[0] == '-' and 'n' in a[1:]:
            return True
        j += 1
    return False


def bind_script_args(text, pos):
    """sh -c TEXT a0 a1 ...: TEXT with $0, $1, ... (and "$@", $* when one argument follows $0)
    put in where the argument is a plain literal; others stay for the child shell to expand."""
    known = {}
    for k, a in enumerate(pos[:10]):
        if not re.search(r'\$|`', a) and re.fullmatch(r'[\w.,:/@%+=\[\]{}^~-]+', unlit(a)):
            known[str(k)] = unlit(a)
    if len(pos) == 2 and '1' in known:
        known['@'] = known['*'] = known['1']
    if not known:
        return text
    return re.sub(r'\$(?:\{([0-9@*])\}|([0-9@*]))', lambda m: known.get(m.group(1) or m.group(2), m.group(0)), text)


def stdin_shell(name, args):
    """True when this command is a shell reading its script from stdin (a heredoc): no -c, and
    either -s or no script-file operand (bash FILE runs the file, not its input)."""
    if not (name in SHELLS or name in PWSH) or shell_c(name, args) is not None:
        return False
    if name in SHELLS and shell_noexec(args):
        return False                                     # bash -n <<EOF: read, not run
    if name in PWSH:
        return not any(a.lower() in ('-file', '-f') for a in args)
    j = 0
    while j < len(args):
        a = args[j]
        if a == '--':
            j += 1
            break
        if a[:1] in '-+' and len(a) > 1:
            if a.startswith('--'):
                j += 2 if a in ('--rcfile', '--init-file') else 1
                continue
            if 's' in a[1:]:
                return True
            j += 2 if a in ('-o', '+o', '-O', '+O') else 1
            continue
        break
    return j >= len(args)


# ---------------------------------------------------------------- pattern matching

def to_py(pat, dialect):
    if dialect == 'fixed':
        return re.escape(pat)
    if dialect == 'bre':
        out, i = [], 0
        while i < len(pat):
            c = pat[i]
            if c == '\\' and i + 1 < len(pat):
                nxt = pat[i + 1]
                out.append(nxt if nxt in '|+?(){}' else c + nxt)
                i += 2
                continue
            out.append('\\' + c if c in '|+?(){}' else c)
            i += 1
        pat = ''.join(out)
    pat = pat.replace(r'\<', r'\b').replace(r'\>', r'\b')
    for k, v in POSIX_CLASSES.items():
        pat = pat.replace(k, v)
    return pat


class Filter:
    def __init__(self, pats, dialect, icase=False, invert=False, word=False, line=False, dotall=False):
        parts, self.anchored = [], bool(line)
        for p in pats:
            p = unlit(p)
            q = to_py(p, dialect)
            self.anchored = self.anchored or q.startswith('^') or '|^' in q
            m = re.match(r'\(\?([aiLmsux]+)\)', q)       # grep -P '(?i)x': global flags must become scoped
            if m:
                q = '(?%s:%s)' % (m.group(1), q[m.end():])
            try:
                re.compile(q)
            except re.error:
                q = re.escape(p)
            parts.append('(?:%s)' % q)
        rx = '|'.join(parts) or '(?!)'
        if word:
            rx = r'(?<!\w)(?:%s)(?!\w)' % rx
        if line:
            rx = r'\A(?:%s)\Z' % rx
        try:
            self.rx = re.compile(rx, (re.I if icase else 0) | (re.S if dotall else 0))
        except re.error:
            self.rx = None                               # unreadable here: it clears nothing
        self.invert = invert

    def keeps(self, text):
        if self.rx is None:
            return True
        if self.anchored and getattr(text, 'lead_unknown', False):
            return True                                  # ^deploy against an unknown USER column: unknown
        hits = {bool(self.rx.search(x)) for x in getattr(text, 'lines', [text])}
        return True if len(hits) > 1 else hits.pop() != self.invert   # unknown keeps the line


def pids_miss_shell(val, parent=False):
    """True when a PID operand cannot select the shell running the command: literal PIDs, an xargs
    {} or a variable holding some other PID. $$, $BASHPID and $PPID name the shell or its parent,
    and a $(...) is unknown. For a parent selector (-P, --ppid) $$ is fine: the shell is not its own child."""
    if re.search(r'\$\{?PPID\b|\$\(|`', val):
        return False
    if re.search(r'\$\$|\$\{\$\}|\$\{?BASHPID\b', val):
        return parent
    return True                                          # literal PIDs, {} from xargs, a variable from elsewhere


def pgrep_spec(args):
    s = {'full': False, 'exact': False, 'icase': False, 'noanc': False, 'restricted': False,
         'count': False, 'list_full': False, 'list_name': False, 'signal': None, 'pattern': None,
         'delim': None}
    j = 0
    while j < len(args):
        a = args[j]
        if a == '--':
            if j + 1 < len(args) and s['pattern'] is None:
                s['pattern'] = args[j + 1]
            break
        if a.startswith('--'):
            nm, eq, val = a[2:].partition('=')
            if nm == 'signal':
                s['signal'] = (val if eq else args[j + 1] if j + 1 < len(args) else '').upper()
            if nm == 'full':
                s['full'] = True
            elif nm == 'exact':
                s['exact'] = True
            elif nm == 'ignore-case':
                s['icase'] = True
            elif nm == 'ignore-ancestors':
                s['noanc'] = True
            elif nm == 'count':
                s['count'] = True
            elif nm == 'list-full':
                s['list_full'] = True
            elif nm == 'list-name':
                s['list_name'] = True
            elif nm == 'inverse':
                return None
            elif nm == 'delimiter':
                s['delim'] = val if eq else args[j + 1] if j + 1 < len(args) else ''
            elif nm == 'pidfile':
                s['restricted'] = True
            elif nm == 'parent':
                op = val if eq else args[j + 1] if j + 1 < len(args) else ''
                s['restricted'] = s['restricted'] or pids_miss_shell(op, parent=True)
            j += 2 if nm in PG_ARG_LONG and not eq else 1
            continue
        if a.startswith('-') and len(a) > 1:
            body = a[1:]
            if body.isdigit() or (len(body) > 1 and body.isupper()):    # pkill -9, -KILL, -USR1
                s['signal'] = body
                j += 1
                continue
            for q, ch in enumerate(body):
                if ch == 'f':
                    s['full'] = True
                elif ch == 'x':
                    s['exact'] = True
                elif ch == 'i':
                    s['icase'] = True
                elif ch == 'A':
                    s['noanc'] = True
                elif ch == 'c':
                    s['count'] = True
                elif ch == 'a':
                    s['list_full'] = True
                elif ch == 'l':
                    s['list_name'] = True
                elif ch == 'v':
                    return None
                elif ch in PG_ARG_SHORT:
                    op = body[q + 1:] or (args[j + 1] if j + 1 < len(args) else '')
                    if ch == 'd':
                        s['delim'] = op
                    if ch == 'F' or (ch == 'P' and pids_miss_shell(op, parent=True)):
                        s['restricted'] = True           # a pidfile, or children of a PID that is not an ancestor
                    if q == len(body) - 1:
                        j += 1
                    break
            j += 1
            continue
        if s['pattern'] is None:
            s['pattern'] = a
        j += 1
    return s


def ps_spec(args):
    """(selects only processes that cannot be the shell, prints full command lines, awk's columns
    or None, the -C names or None) for ps. -p/--pid/-q/--ppid with operands that cannot name
    the shell select safely; $$, $PPID, $(...), -s/-g/-t and -e, -A, BSD ax may take it in."""
    selected = full = unix_f = unix_F = bsd = bsd_u = every = unsafe = False
    fmt, names = [], set()

    def select(ch, val):
        nonlocal selected, unsafe
        if ch in ('p', 'q', 'pid', 'quick-pid', 'ppid'):
            if pids_miss_shell(val, parent=ch == 'ppid'):
                selected = True
            else:
                unsafe = True
        elif ch in ('C',):
            names.update(x for x in val.split(',') if x)
        else:                                            # -s, -g, -t, --sid, --tty, --pgrp: may be the shell's own
            unsafe = True
    j = 0
    while j < len(args):
        a = args[j]
        if a.startswith('--'):
            nm, eq, val = a[2:].partition('=')
            if not eq and nm in PS_ARG_LONG:
                j += 1
                val = args[j] if j < len(args) else ''
            if nm in PS_SELECT_LONG:
                select(nm, val)
            elif nm == 'deselect':
                every = True
            elif nm == 'format':
                fmt.append(val)
        elif a.startswith('-') and len(a) > 1:
            body = a[1:]
            for q, ch in enumerate(body):
                if ch == 'f':
                    full = unix_f = True
                if ch == 'F':
                    full = unix_F = True
                if ch in 'eAadN':                        # every process, or the inverse of a selection
                    every = True
                if ch in 'pqCsgtGuUoOk':
                    val = body[q + 1:]
                    if not val:
                        j += 1
                        val = args[j] if j < len(args) else ''
                    if ch in 'pqCsgt':
                        select(ch, val)
                    if ch in 'oO':
                        fmt.append(val)
                    break
        elif re.fullmatch(r'[\d,]+', a):
            selected = True                              # ps 1234: those PIDs
        else:
            full = bsd = True                            # BSD style (aux, ax, ww) prints COMMAND
            bsd_u = bsd_u or 'u' in a
            every = every or 'a' in a or 'x' in a
            if a.rstrip('w').endswith('o') and j + 1 < len(args):
                j += 1
                fmt.append(args[j])
        j += 1
    fields = None
    if fmt:
        fields = [f.split('=')[0].strip().lower() for v in fmt for f in re.split(r'[,\s]+', v) if f]
        full = any(f in ('args', 'cmd', 'command', '%a') for f in fields)
    elif unix_F or bsd_u:
        fields = ['?'] * 10 + ['args']                   # UID PID PPID C SZ RSS PSR STIME TTY TIME CMD
    elif unix_f:
        fields = ['?'] * 7 + ['args']                    # UID PID PPID C STIME TTY TIME CMD
    elif bsd:
        fields = ['?'] * 4 + ['args']                    # PID TTY STAT TIME COMMAND
    narrow = (selected or names) and not every and not unsafe
    return narrow, full, fields, (names or None) if narrow else None


def ps_row_of(fields, text):
    """The ps row of the shell running text, its PID written as SELF_PID; unknown columns as X_."""
    out = []
    for k, f in enumerate(fields):
        if f in ('args', 'cmd', 'command', '%a'):
            return ' '.join(out + text.split()) if k == len(fields) - 1 else None
        out.append(SELF_PID if f == 'pid' else proc_name(text) if f in ('comm', 'ucomm', 'ucmd', 'fname', '%c') else 'X_')
    return ' '.join(out)


PS_HEADERS = {'args': 'COMMAND', 'command': 'COMMAND', 'cmd': 'CMD', 'comm': 'COMMAND', 'ucomm': 'COMMAND',
              'pid': 'PID', 'ppid': 'PPID', 'user': 'USER', 'uid': 'UID', 'etime': 'ELAPSED', 'time': 'TIME',
              'tty': 'TT', 'stat': 'STAT', 'lstart': 'STARTED', 'pgid': 'PGID', 'sid': 'SID'}


def ps_header(args):
    """The header line ps prints for these options, or None when it prints none
    (--no-headers, BSD h, or every column titled empty as in -o args=)."""
    fmt, off = [], False
    j = 0
    while j < len(args):
        a = args[j]
        if a.startswith('--'):
            nm, eq, val = a[2:].partition('=')
            if nm in ('no-headers', 'no-heading'):
                off = True
            elif nm == 'format':
                fmt.append(val if eq else args[j + 1] if j + 1 < len(args) else '')
                j += 0 if eq else 1
        elif a.startswith('-') and len(a) > 1:
            body = a[1:]
            for q, ch in enumerate(body):
                if ch in 'pqCsgtGuUoOk':
                    val = body[q + 1:]
                    if not val:
                        j += 1
                        val = args[j] if j < len(args) else ''
                    if ch in 'oO':
                        fmt.append(val)
                    break
        elif not re.fullmatch(r'[\d,]+', a) and 'h' in a:
            off = True                                   # BSD h: no header
        j += 1
    if off:
        return None
    if not fmt:
        return 'PID TTY TIME CMD'
    heads = []
    for v in fmt:
        for f in re.split(r'[,\s]+', v):
            if f:
                nm, eq, hd = f.partition('=')
                heads.append(hd if eq else PS_HEADERS.get(nm.lower(), nm.upper()))
    return ' '.join(h for h in heads if h) or None


def ps_num(fields):
    """The positions of numeric columns (PID and the like) in a ps row."""
    return {j for j, f in enumerate(fields or []) if f in NUM_FIELDS}


def ps_fields(fields, text):
    """awk's fields of the ps row of the process running text, None where unknown."""
    if fields is None:
        return None
    out = []
    for k, f in enumerate(fields):
        if f in ('args', 'cmd', 'command', '%a'):     # not last: its width and what follows are unknown
            return out + text.split() if k == len(fields) - 1 else None
        out.append(proc_name(text) if f in ('comm', 'ucomm', 'ucmd', 'fname', '%c') else None)
    return out


GREP_LONG_ARG = {'max-count', 'after-context', 'before-context', 'context', 'label', 'devices',
                 'directories', 'binary-files', 'include', 'exclude', 'exclude-dir', 'group-separator'}


class KeepAll:
    """A grep that prints context lines (-A, -B, -C, -NUM): rows that do not match pass too."""
    invert, rx = False, None

    def keeps(self, text):
        return True


KEEP_ALL = KeepAll()


def grep_filters(name, args):
    """[Filter] for a grep stage; None when it filters nothing we can read (an inverted unknown
    pattern), 'unknown' for a positive pattern known only at run time, 'noself' for grep -v $$."""
    dialect = {'egrep': 'ere', 'fgrep': 'fixed'}.get(name, 'bre')
    icase = inv = word = line = False
    pats, ops, j, fromfile, context, nulldata = [], [], 0, False, False, False
    while j < len(args):
        a = args[j]
        if a == '--':
            ops += args[j + 1:]
            break
        if a.startswith('--'):
            nm, eq, val = a[2:].partition('=')
            if nm in ('context', 'after-context', 'before-context'):
                context = True
            if nm == 'null-data':
                nulldata = True
            if nm in ('extended-regexp', 'perl-regexp'):
                dialect = 'ere'
            elif nm == 'fixed-strings':
                dialect = 'fixed'
            elif nm == 'basic-regexp':
                dialect = 'bre'
            elif nm == 'ignore-case':
                icase = True
            elif nm == 'invert-match':
                inv = True
            elif nm == 'word-regexp':
                word = True
            elif nm == 'line-regexp':
                line = True
            elif nm in ('regexp', 'file'):
                if not eq:
                    j += 1
                    val = args[j] if j < len(args) else ''
                if nm == 'file':
                    fromfile = True
                else:
                    pats.append(val)
            elif nm in GREP_LONG_ARG and not eq:
                j += 1
            j += 1
            continue
        if a.startswith('-') and a[1:].isdigit():       # grep -5: five lines of context
            context = True
            j += 1
            continue
        if a.startswith('-') and len(a) > 1 and not a[1:].isdigit():
            body = a[1:]
            for q, ch in enumerate(body):
                if ch in 'EP':
                    dialect = 'ere'
                elif ch == 'F':
                    dialect = 'fixed'
                elif ch == 'G':
                    dialect = 'bre'
                elif ch in 'iy':
                    icase = True
                elif ch == 'v':
                    inv = True
                elif ch == 'w':
                    word = True
                elif ch == 'x':
                    line = True
                elif ch == 'z':
                    nulldata = True
                elif ch in 'efmABCdD':
                    context = context or ch in 'ABC'
                    val = body[q + 1:]
                    if not val:
                        j += 1
                        val = args[j] if j < len(args) else ''
                    if ch == 'e':
                        pats.append(val)
                    elif ch == 'f':
                        fromfile = True
                    break
            j += 1
            continue
        ops.append(a)
        j += 1
    if context or nulldata:
        return [KEEP_ALL]                                # context rows, or -z records spanning lines
    if not pats and not fromfile:
        if not ops:
            return None
        pats = [ops[0]]
    pats = [x for p in pats for x in p.split('\n')]    # grep: one pattern per line
    if fromfile or any(VAR.search(p) for p in pats):     # known only at run time
        if inv and not fromfile:                         # grep -v ...$$...: the shell's own PID
            own = [p.replace('$$', SELF_PID) for p in pats]
            if any('$$' in p for p in pats) and not any(VAR.search(p) for p in own):
                return ('noself', Filter(own, dialect, icase, False, word, line))
            return None
        return None if inv else 'unknown'
    return [Filter(pats, dialect, icase, inv, word, line)]


def grep_counts(args):
    return any(a == '--count' or (a.startswith('-') and not a.startswith('--') and 'c' in a[1:]
                                  and not a[1:2].isdigit()) for a in args)


AWK_RE_ATOM = re.compile(r'^(!?)\s*(?:\$(\w+)\s*(!?~)\s*)?/((?:\\.|\[[^\]]*\]|[^/\\\n\[])+)/$')
AWK_CMP_ATOM = re.compile(r'^\$(\w+)\s*(==|!=)\s*(?:"([^"]*)"|([^\s"]+))$')


NUM_SAMPLES = ['1', '42', '4242', '424242', '4194304']
ANY_SAMPLES = ['X_', '1', '42', '424242', 'root', 'user', '00:00:01', 'pts/0', 'S+', '?', '0.0']
NUM_FIELDS = {'pid', 'ppid', 'pgid', 'pgrp', 'sid', 'sess', 'tgid', 'tid', 'lwp', 'spid', 'tpgid',
              'uid', 'euid', 'ruid', 'suid', 'gid', 'egid', 'rgid', 'nlwp', 'pri', 'ni', 'rss', 'vsz',
              'sz', 'psr', 'c'}


class Row:
    """One output line of ps or pgrep -a/-l: awk's fields (None for a column we cannot know,
    such as a PID), and the whole line written with many stand-ins for the unknown columns
    (PID-like numbers where the column is numeric, names, times, ttys otherwise). A filter is
    trusted only when every version gives the same answer; otherwise the line is kept."""
    def __init__(self, fields, text, num=()):
        self.fields = fields
        self.lead_unknown = bool(fields) and fields[0] is None and 0 not in num   # e.g. USER first
        if fields is None:
            self.lines = [text]
        else:
            self.lines = [' '.join((NUM_SAMPLES[i % len(NUM_SAMPLES)] if j in num else a) if f is None else f
                                   for j, f in enumerate(fields))
                          for i, a in enumerate(ANY_SAMPLES)]
        self.line = self.lines[0]


def row_field(row, field):
    """awk's $field of row, or None when unknown."""
    line = getattr(row, 'line', row)
    if field == '0':
        return line
    fields = row.fields if isinstance(row, Row) else line.split()
    if fields is None:
        return None
    if field == 'NF':
        return fields[-1] if fields else ''
    if not field.isdigit():
        return None
    n = int(field)
    return fields[n - 1] if n <= len(fields) else ''


def awk_custom_fs(args, prog):
    """True when awk splits fields on something other than blanks (-F, -v FS=, FS= in the program)."""
    for j, a in enumerate(args):
        if a.startswith('-F') or a.startswith('--field-separator') or a.startswith('-vFS='):
            return True
        if a == '-v' and j + 1 < len(args) and args[j + 1].startswith('FS='):
            return True
    return bool(prog and re.search(r'\bFS\s*=', prog))


def awk_atom(text, custom_fs=False):
    """(test, regex) for one awk condition, where test(row) is True, False, or None when the
    column is unknown; None when we cannot read the condition; 'var' for a regex that holds a
    shell variable."""
    m = AWK_RE_ATOM.match(text)
    if m:
        neg = bool(m.group(1)) != (m.group(3) == '!~')
        if SHELLVAL in m.group(4):                       # the shell fills it in: known only at run time
            return None if neg else 'var'
        if re.search(r'\\[A-Za-z<>]', m.group(4)):
            return None                                  # awk escapes differ from Python's: \b is a backspace
        rx, field = Filter([m.group(4)], 'ere').rx, m.group(2) or '0'
        if rx is None:
            return None
        if custom_fs and field != '0':
            return None                                  # $N under -F: columns we do not split the same way

        anchored = m.group(4).startswith('^') or '|^' in m.group(4)

        def test(row):
            if field == '0' and anchored and getattr(row, 'lead_unknown', False):
                return None
            if field == '0':
                rs = {(rx.search(x) is not None) != neg for x in getattr(row, 'lines', [row])}
                return rs.pop() if len(rs) == 1 else None
            v = row_field(row, field)
            return None if v is None else (rx.search(v) is not None) != neg
        return test, None if neg else rx
    m = AWK_CMP_ATOM.match(text)
    if m:
        field, eq = m.group(1), m.group(2) == '=='
        lit = m.group(3) if m.group(3) is not None else m.group(4)
        if custom_fs and field != '0':
            return None
        if m.group(3) is None and not re.fullmatch(r'-?\d+(\.\d+)?', lit):
            return None                                  # an awk variable or field, not a literal

        def test(row):
            v = row_field(row, field)
            return None if v is None else (v == lit) == eq
        return test, None
    return None


class AwkPattern:
    """An awk program as a filter: OR over its rules and ||, AND over &&. A condition we cannot
    read, or on a column we cannot know, counts as true: unknown never clears a shell."""
    invert = False

    def __init__(self, ors, rx):
        self.ors, self.rx = ors, rx

    def keeps(self, row):
        return any(all(t is None or t(row) is not False for t in ands) for ands in self.ors)


def awk_parse(prog):
    """An awk program's rules as (pattern, action) pairs; action is None for a bare pattern."""
    rules, pat, i, n = [], '', 0, len(prog)

    def skip_quoted(j, q):
        j += 1
        while j < n and prog[j] != q:
            j += 2 if prog[j] == '\\' else 1
        return j

    while i < n:
        c = prog[i]
        if c in '/"':
            j = skip_quoted(i, c)
            pat += prog[i:j + 1]
            i = j + 1
        elif c == '{':
            depth, j = 0, i
            while j < n:
                if prog[j] == '"':
                    j = skip_quoted(j, '"')
                elif prog[j] == '{':
                    depth += 1
                elif prog[j] == '}':
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            rules.append((pat.strip(), prog[i + 1:j]))
            pat, i = '', j + 1
        elif c in ';\n' and pat.strip():                 # a bare pattern prints the lines it takes
            rules.append((pat.strip(), None))
            pat, i = '', i + 1
        else:
            pat += c
            i += 1
    if pat.strip():
        rules.append((pat.strip(), None))
    return rules


def awk_rules(prog):
    """The pattern of each rule in an awk program: a string, or None for a rule that takes every
    line (no pattern) or that we cannot read (END, parentheses). BEGIN rules read no input."""
    return [None if not r or r == 'END' or '(' in re.sub(r'/(?:\\.|[^/\\])*/', '', r) else r
            for r, _ in awk_parse(prog) if r != 'BEGIN']


def awk_prog(args):
    j = 0
    while j < len(args):
        a = args[j]
        if a == '--':
            return shell_text(args[j + 1]) if j + 1 < len(args) else None
        if a in ('-F', '-v'):
            j += 2
            continue
        if a == '-f' or a.startswith('--file'):
            return None
        if a.startswith('-') and len(a) > 1:
            j += 1
            continue
        return shell_text(a)
    return None


def keeps_lines(name, args):
    """True when a pipeline stage passes whole input lines on (or drops some), so a later text
    filter still sees the lookup's rows; False when it rewrites them (awk '{print $1}', cut, tr)."""
    if name in GREPS:
        for a in args:
            if a in ('--only-matching', '--count', '--files-with-matches', '--files-without-match', '--null-data',
                     '--line-number', '--byte-offset', '--with-filename', '--initial-tab'):
                return False                             # prefixes (-n, -b, -H, -T) rewrite the line
            if a.startswith(('--color=', '--colour=')) and a.split('=', 1)[1] == 'always':
                return False                             # escape codes inside the matched text
            if a.startswith('-') and not a.startswith('--'):
                for ch in a[1:]:
                    if ch in 'ocLlznbHT':
                        return False
                    if ch in 'efmABCdD':
                        break
        return True
    if name in ('awk', 'gawk', 'mawk', 'nawk'):
        prog = awk_prog(args)
        return bool(prog) and all(
            act is None or re.fullmatch(r'\s*(print(\s+\$0)?\s*;?)?\s*', act)
            for pat, act in awk_parse(prog) if pat not in ('BEGIN', 'END'))
    if name == 'uniq':
        return not any(a.startswith('-') and not a.startswith('--') and 'c' in a for a in args)
    return name in ('head', 'tail', 'sort', 'cat', 'tee')


def awk_filters(args):
    j, prog = 0, None
    while j < len(args):
        a = args[j]
        if a == '--':
            prog = args[j + 1] if j + 1 < len(args) else None
            break
        if a in ('-F', '-v'):
            j += 2
            continue
        if a == '-f' or a.startswith('--file'):
            return None
        if a.startswith('-') and len(a) > 1:
            j += 1
            continue
        prog = a
        break
    if not prog:
        return None
    prog = shell_text(prog)
    rules = awk_rules(prog)
    if not rules:
        return None
    ors, rx, custom = [], None, awk_custom_fs(args, prog)
    for pat in rules:                                    # a line is printed if any rule takes it
        if pat is None:
            return [AwkPattern([[None]], None)]
        for part in pat.split('||'):
            ands = []
            for atom in part.split('&&'):
                a = awk_atom(atom.strip(), custom)
                if a == 'var':
                    return 'unknown'                     # the regex is known only at run time
                ands.append(a[0] if a else None)
                rx = rx or (a[1] if a else None)
            ors.append(ands)
    return [AwkPattern(ors, rx)]


def filters(name, args):
    if name in GREPS:
        return grep_filters(name, args)
    if name in ('awk', 'gawk', 'mawk', 'nawk'):
        return awk_filters(args)
    return None


# ---------------------------------------------------------------- analysis

def short(s, n=100):
    s = ' '.join(s.split())
    return s if len(s) <= n else s[:n - 1] + '…'


class Hit:
    def __init__(self, desc, label, snip, how, cands, pipe=False, ctx=None):
        self.desc, self.label, self.snip, self.how, self.cands = desc, label, snip, how, cands
        self.pipe = pipe                                 # the PIDs reach the kill through a pipe
        self.ctx = ctx                                   # the shell whose variables hold them


def is_peer(label):
    """True for a candidate that is another command of the pipeline, not a shell."""
    return label.startswith('`')


class Ctx:
    """One shell: the variables it exports, and those exported to it by its parent shell."""
    def __init__(self, parent=None, inherited=()):
        self.parent, self.inherited, self.exported = parent, set(inherited), set()

    def passes(self):
        return self.exported | self.inherited


def sees(kctx, hctx, var):
    """True when $var in shell kctx is the variable a lookup in shell hctx filled: the same
    shell, or a child shell it was exported to."""
    c = kctx
    while c is not None:
        if c is hctx:
            return True
        if var not in c.inherited:
            return False
        c = c.parent
    return False


class Killer:
    """A kill command, and the guards an && chain or if puts before it:
    ('self', var, shell command line) for [ "$var" != "$$" ], which spares only the shell whose
    $$ it is; ('check', var, [Filter]) for `ps -p $var -o args= | grep -q X`."""
    def __init__(self, text, guards, ctx=None):
        self.text, self.guards, self.ctx = text, guards, ctx


class Scan:
    def __init__(self, text):
        self.text = text
        self.hits, self.killers = [], []
        self.aliases = []                                # (shell, from var, to var): for p in $pids, a=$b
        self.feeds = []                                  # (shell, var): $var printed into a kill (echo $v | xargs kill)

    def verdict(self, h):
        if h.how == 'loop':
            return 'deny'
        if h.how in ('pkill', 'killcmd', 'pipe-kill'):  # a pipeline peer has exited when kill runs
            return 'deny' if any(not is_peer(lab) for lab, _ in h.cands) else 'warn'
        if not h.how.startswith('var:'):
            return 'warn'
        names, grew = {h.how[4:]}, True                  # the variable, and those its PIDs are copied into
        while grew:
            grew = False
            for c, src, dst in self.aliases:
                if src in names and dst not in names and sees(c, h.ctx, src):
                    names.add(dst)
                    grew = True
        fed = False
        for c, v, rm in self.feeds:                      # printed into xargs kill, or a here-string to it
            if v in names and sees(c, h.ctx, v):
                fed = True
                if any(not is_peer(lab) and t != rm for lab, t in h.cands):
                    return 'deny'
        kills = [k for k in self.killers
                 if any(re.search(r'\$\{?%s\b' % re.escape(v), k.text) and sees(k.ctx, h.ctx, v) for v in names)]
        if not kills:
            return 'allow' if fed else 'warn'
        for k in kills:
            cands = h.cands
            for g in k.guards:
                kind, v, x = g[:3]
                if v not in names:
                    continue
                if kind == 'self' and not h.pipe:        # a piped loop runs in a subshell: $$ is not it
                    cands = [c for c in cands if c[1] != x]
                elif kind == 'check':                    # what the check's ps prints of each candidate
                    row = (lambda t: Row(ps_fields(g[3], t), t, ps_num(g[3]))) if g[3] is not None else (lambda t: t)
                    cands = [c for c in cands if all(f.keeps(row(c[1])) for f in x)]
            if any(not is_peer(lab) for lab, _ in cands):
                return 'deny'
        return 'allow'


def AND(a, b):
    return False if a is False else b if a is True else (False if b is False else None)


def OR(a, b):
    return True if a is True else b if a is False else (True if b is True else None)


class Cond:
    """The condition list of a while/until loop: for each pipeline the status a self-match forces
    (True, False) or None when unknown, joined by && and ||. The loop is endless when the whole
    list is forced to the value that keeps it going; its lookups are judged once it is read."""
    def __init__(self, kw):
        self.kw, self.vals, self.ops, self.hits, self.cur = kw, [], [], [], None
        self.depth, self.opened, self.exits = 0, False, False   # the body: do ... done nesting, a way out
        self.paren = 0                                   # the ( ... ) depth of the loop's own shell

    def settle(self):
        v = self.vals[0] if self.vals else None
        for op, x in zip(self.ops, self.vals[1:]):
            v = AND(v, x) if op == '&&' else OR(v, x)
        endless = (v is True if self.kw == 'while' else v is False) and not self.exits
        for h in self.hits:
            h.how = 'loop' if endless else 'status'


def constant_status(pl):
    """True for `true` or `:`, False for `false` (with ! applied), else None."""
    if len(pl) != 1:
        return None
    _, name, lead = resolve(pl[0].words)
    v = {'true': True, ':': True, 'false': False}.get(name)
    return None if v is None or pl[0].subs else v != ('!' in lead)


def shadowed(cmd, idx, funcs):
    """True when cmd calls a shell function (pkill() { ...; }; pkill ...), not the command of that
    name; `command` and `builtin` skip functions."""
    return (bool(funcs) and idx is not None and cmd.words[idx] in funcs
            and not any(cmd_name(w) in WRAPPERS for w in cmd.words[:idx]))   # env, sudo, command ... run the file


def subst_sink(cmd, wi, idx, name, lead, loopc=None, funcs=None):
    """Where the output of a substitution in word wi of cmd goes. In a loop condition (loopc) it
    is ('cond', loopc, status) when cmd's status follows from a self-match."""
    w = cmd.words
    if idx is not None and wi > idx >= 0 and shadowed(cmd, idx, funcs):   # f() { kill "$@"; }; f $(pgrep ...)
        return 'killcmd' if pls_kill_args(funcs[w[idx]], arg_binding(cmd, idx + 1, wi, 1)) else 'subst'
    if name and wi > idx and wi >= 0 and is_killer(name, w[idx + 1:]):
        return 'killcmd'                                 # a kill is a kill, in a loop condition too
    if name in SHELLS and wi > idx >= 0:                 # sh -c 'kill "$@"' _ $(pgrep ...)
        a = w[idx + 1:]
        text = shell_c(name, a)
        ti = idx + 1 + a.index(text) if text is not None else None
        if ti is not None and wi > ti and script_kills_args(unlit(text), arg_binding(cmd, ti + 1, wi, 0)):
            return 'killcmd'                             # $0 is the first word after the script
    if loopc is not None:
        found = None
        if name == 'kill' and kill_zero(w[idx + 1:]):
            found = True                                 # kill -0 on a live PID succeeds
        elif name in ('[', 'test', '[['):
            found = True if '-n' in w else False if '-z' in w else None
        return 'status' if found is None else ('cond', loopc, found != ('!' in lead))
    if wi < 0:
        return 'subst'
    if w and w[0] == 'for' and len(w) > 2 and w[2] == 'in' and wi > 2:
        return 'var:' + w[1]
    m = ASSIGN.match(w[wi])
    if m:
        return 'var:' + m.group(1)
    if name and wi > idx and is_killer(name, w[idx + 1:]):
        return 'killcmd'
    return 'subst'


INPUT_STAGES = {'grep', 'egrep', 'fgrep', 'awk', 'gawk', 'mawk', 'nawk', 'sed', 'cut', 'tr', 'head',
                'tail', 'sort', 'uniq', 'cat', 'tee', 'rev'}


STAGE_ARG_OPTS = {'head': 'nc', 'tail': 'ncs', 'cut': 'dfbc', 'sort': 'ktoST', 'uniq': 'fsw', 'sed': 'ef'}


def stage_operands(name, args):
    """The operands of a pipeline stage that are not option values (files, a sed script)."""
    ops, j, argopts = [], 0, STAGE_ARG_OPTS.get(name, '')
    while j < len(args):
        x = args[j]
        if x == '--':
            ops += args[j + 1:]
            break
        if x.startswith('-') and len(x) > 1:
            j += 2 if len(x) == 2 and x[1] in argopts else 1
            continue
        ops.append(x)
        j += 1
    return ops


def grep_has_files(args):
    """True when grep reads files (or -r) instead of its input."""
    given, ops, j = False, [], 0
    while j < len(args):
        x = args[j]
        if x == '--':
            ops += args[j + 1:]
            break
        if x.startswith('--'):
            nm, eq, _ = x[2:].partition('=')
            given = given or nm in ('regexp', 'file')
            j += 2 if not eq and nm in GREP_LONG_ARG | {'regexp', 'file'} else 1
            continue
        if x.startswith('-') and x[1:].isdigit():
            j += 1                                       # grep -5: context, not an operand
            continue
        if x.startswith('-') and len(x) > 1 and not x[1:].isdigit():
            if set(x[1:]) & set('rR'):
                return True
            for q, ch in enumerate(x[1:]):
                if ch in 'efmABCdD':
                    given = given or ch in 'ef'
                    if not x[q + 2:]:
                        j += 1
                    break
            j += 1
            continue
        ops.append(x)
        j += 1
    return bool(ops if given else ops[1:])


def depends_on_input(c):
    """True for a pipeline stage that prints only what its input leads to: no output of its own
    (printf, echo, wc, an awk BEGIN/END rule), no file it reads instead (grep X FILE, cat FILE),
    no redirected input."""
    if c.stdin:
        return False
    i, n, _ = resolve(c.words)
    if n not in INPUT_STAGES:
        return False
    a = c.words[i + 1:]
    if n in GREPS:
        return not (grep_has_files(a) or grep_counts(a)    # -c prints 0 for no input, -L names stdin
                    or any(x == '--files-without-match' or (x[:1] == '-' and x[1:2] != '-' and 'L' in x) for x in a))
    if n in ('awk', 'gawk', 'mawk', 'nawk'):
        prog = awk_prog(a)
        files = [x for x in stage_operands(n, [y for k, y in enumerate(a) if not (k and a[k - 1] in ('-F', '-v'))])]
        return bool(prog) and len(files) <= 1 and not any(r in ('BEGIN', 'END') for r, _ in awk_parse(prog))
    if n == 'sed':
        ops = stage_operands(n, a)
        return len(ops) <= (0 if any(x in ('-e', '-f') or x.startswith(('-e', '-f', '--expression', '--file')) for x in a) else 1)
    if n in ('tee', 'tr'):
        return True
    return not stage_operands(n, a)


def prints_per_line(c, name, args):
    """True when this stage prints a variable's PIDs one per line: printf '%s\n' ..., or echo "$v"
    quoted (unquoted, echo joins them with spaces on one line)."""
    if name == 'printf':
        fmt = next((x for x in args if not x.startswith('-')), '')
        return fmt in ('%s\\n', '%d\\n', '%i\\n', '%s\n', '%d\n', '%i\n')   # a prefix would change each row
    if name == 'echo':
        qs = c.quoted + [False] * (len(c.words) - len(c.quoted))
        return all(q for wd, q in zip(c.words, qs) if re.search(r'\$\{?[A-Za-z_]', wd))
    return False


def only_pid_selector(args, var):
    """True when ps selects exactly the process in $var: one -p/-q/--pid of that variable alone,
    and no other selection (more -p, -C, -u, -g, -t, -e, BSD a/x, bare PIDs) that adds rows."""
    picks, j = [], 0
    while j < len(args):
        a = args[j]
        if a.startswith('--'):
            nm, eq, val = a[2:].partition('=')
            if not eq and nm in PS_ARG_LONG:
                j += 1
                val = args[j] if j < len(args) else ''
            if nm in ('pid', 'quick-pid'):
                picks.append(val)
            elif nm in PS_SELECT_LONG or nm in ('user', 'User', 'group', 'Group', 'deselect'):
                return False
        elif a.startswith('-') and len(a) > 1:
            body = a[1:]
            for q, ch in enumerate(body):
                if ch in 'eAadN':
                    return False
                if ch in 'pqCsgtGuUoOk':
                    val = body[q + 1:]
                    if not val:
                        j += 1
                        val = args[j] if j < len(args) else ''
                    if ch in 'pq':
                        picks.append(val)
                    elif ch not in 'oOk':
                        return False
                    break
        else:
            return False                                 # BSD selection or bare PIDs
        j += 1
    m = VAR_WORD.match(picks[0]) if len(picks) == 1 else None
    return bool(m and m.group(1) == var)


def guards_of(pl, self_text, sep):
    """Guards pl sets up for the command an && (or || for an equality test) puts after it."""
    out = []
    if not pl or '!' in resolve(pl[0].words)[2]:       # if ! CHECK; then kill: kills what fails it
        return out
    if len(pl) == 1:                                     # [ "$p" != "$$" ] && ..., [ "$p" = "$$" ] || ...
        i, n, _ = resolve(pl[0].words)
        a = pl[0].words[i + 1:] if i is not None else []
        bad = {'-o', '||', '!', '(', ')'} if sep == '&&' else {'-a', '&&', '!', '(', ')'}
        if n in ('[', 'test', '[[') and not set(a) & bad:   # success of A -a B, failure of A -o B imply each part
            ops = ('!=', '-ne') if sep == '&&' else ('=', '==', '-eq')
            for j in range(len(a) - 2):
                if a[j + 1] in ops:
                    for v, o in ((a[j], a[j + 2]), (a[j + 2], a[j])):
                        m = VAR_WORD.match(v)
                        if m and o == '$$':
                            out.append(('self', m.group(1), self_text))
    if sep == '&&' and len(pl) >= 2:                     # ps -p $p -o args= | grep -q X && ...
        i0, n0, _ = resolve(pl[0].words)
        var = None
        if n0 == 'ps':
            a = pl[0].words[i0 + 1:]
            for j, w in enumerate(a):
                nxt = a[j + 1] if w in ('-p', '--pid', '-q', 'p') and j + 1 < len(a) else w[2:] if w.startswith('-p') else ''
                m = VAR_WORD.match(nxt)
                if m:
                    var = m.group(1)
                    break
        elif n0 == 'tr' and pl[0].words[i0 + 1:i0 + 3] in (['\\0', ' '], ['\\000', ' ']):
            for w in pl[0].words + pl[0].redirs:         # NULs to spaces: the command line, one line
                m = PROC_CMDLINE.search(w)
                if m:
                    var = m.group(1)
                    break
        fields, only = None, True
        if var and n0 == 'ps':
            _, full, fields, _ = ps_spec(pl[0].words[i0 + 1:])
            only = only_pid_selector(pl[0].words[i0 + 1:], var)   # -p 1234, -C, -u, -e ... add rows
            if fields is None and not full:
                fields = ['?', '?', '?', 'comm']        # ps -p PID: PID TTY TIME CMD (the name)
        header = ps_header(pl[0].words[i0 + 1:]) if var and n0 == 'ps' else None
        if var and only and resolve(pl[-1].words)[1] in GREPS:   # the status is the last grep's
            fs_all = []
            for c in pl[1:]:
                i2, n2, _ = resolve(c.words)
                a2 = c.words[i2 + 1:] if n2 else []
                fs = filters(n2, a2) if n2 else None
                if isinstance(fs, list):
                    fs_all += fs
                if not (n2 and keeps_lines(n2, a2)):
                    break                                # later stages see rewritten lines
            if (fs_all and all(depends_on_input(c) for c in pl[1:])
                    and not (header is not None and all(f.keeps(header) for f in fs_all))):
                out.append(('check', var, fs_all, fields))  # a header that passes makes it always succeed
    return out


def read_target(cmd, idx, name, done_var):
    """The variable a redirected input is read into: read V, mapfile/readarray ARR, or the
    read V of the while loop this done closes."""
    if cmd.words[:1] == ['done']:
        return done_var
    if name == 'read':
        return read_var(cmd.words[idx + 1:])
    if name in ('mapfile', 'readarray'):
        a, j, ops = cmd.words[idx + 1:], 0, []
        while j < len(a):
            if a[j] in ('-d', '-n', '-O', '-s', '-u', '-C', '-c'):
                j += 2
                continue
            if not a[j].startswith('-'):
                ops.append(a[j])
            j += 1
        return ops[-1] if ops else 'MAPFILE'
    return None


def read_var(args):
    j = 0
    while j < len(args):
        a = args[j]
        if a in ('-d', '-n', '-N', '-p', '-t', '-u'):
            j += 2
            continue
        if a == '-a':
            return args[j + 1] if j + 1 < len(args) else None
        if a.startswith('-'):
            j += 1
            continue
        return a
    return None


def snippet(f, text):
    rx = getattr(f, 'rx', None)
    m = rx.search(text) if rx is not None else None
    s, e = m.span() if m else (0, 0)
    return short(text[max(0, s - 30):e + 30], 90)


def script_kills_args(text, binding=None):
    """True when a shell script passes its positional arguments ("$@", $*, $1 ...) to a kill."""
    try:
        return pls_kill_args(parse(text), binding)
    except (ValueError, IndexError):
        return False


def arg_feeds(cmd, first, base, kills, ctx):
    """(shell, var, None) for each $var passed as an argument (from word `first` on, the first
    being $base) that lands in a positional parameter `kills(binding)` says is killed."""
    out = []
    for k in range(first, len(cmd.words)):
        vs = re.findall(r'\$\{?([A-Za-z_]\w*)', cmd.words[k])
        if vs and kills(arg_binding(cmd, first, k, base)):
            out += [(ctx, v, None) for v in vs]
    return out


def arg_binding(cmd, first, wi, base):
    """Which positional parameters word wi of cmd fills, when cmd's arguments from word `first`
    on become $base, $base+1, ...: ('eq', N) for one quoted word, ('ge', N) when it may split
    into several, None when an unquoted expansion before it may shift it."""
    qs = cmd.quoted + [False] * (len(cmd.words) - len(cmd.quoted))
    if any(not qs[k] and re.search(r'\$|`', cmd.words[k]) for k in range(first, wi)):
        return None
    return ('eq' if qs[wi] else 'ge', base + wi - first)


def pls_kill_args(pls, binding=None):
    """True when parsed commands (a script, a function body) pass "$@", $*, or the $N that
    binding ('eq'|'ge', N) names (any $N when binding is None), to a kill."""
    for p2 in pls:
        for c2 in p2:
            i2, n2, _ = resolve(c2.words)
            if not (n2 and is_killer(n2, c2.words[i2 + 1:])):
                continue
            text = ' '.join(c2.words)
            if re.search(r'\$\{?[@*]', text):
                return True
            for m in re.finditer(r'\$\{?(\d+)', text):
                n = int(m.group(1))
                if binding is None or (n == binding[1] if binding[0] == 'eq' else n >= binding[1]):
                    return True
    return False


NO_INPUT = {'echo', 'printf', 'true', 'false', ':', 'sleep', 'date', 'kill', 'pkill'}


def reads_stdin(c, idx, name, args):
    """True when a pipeline stage reads its input: not redirected away, no file operand read
    instead (grep X FILE, cat FILE), not a command that ignores it (echo, printf, bare kill)."""
    if c.stdin:
        return False
    if reads_input(c, idx):
        return True                                      # xargs, parallel
    if name in NO_INPUT:
        return False
    if name in GREPS:
        return not grep_has_files(args)
    if name in ('awk', 'gawk', 'mawk', 'nawk'):
        return len([x for x in stage_operands(name, [y for k, y in enumerate(args) if not (k and args[k - 1] in ('-F', '-v'))])
                    if x != '-']) <= 1
    if name == 'sed':
        ops = [x for x in stage_operands(name, args) if x != '-']
        return len(ops) <= (0 if any(x in ('-e', '-f') or x.startswith(('-e', '-f', '--expression', '--file')) for x in args) else 1)
    if name in ('cut', 'head', 'tail', 'sort', 'uniq', 'rev', 'cat'):
        return not [x for x in stage_operands(name, args) if x != '-']
    return True


def reads_input(c, idx):
    """True when a pipeline stage's command takes its arguments from its input: xargs, parallel."""
    return idx is not None and any(cmd_name(w) in ('xargs', 'parallel') for w in c.words[:idx])


def xargs_kills(words):
    """True when an xargs stage passes its input to a kill: xargs kill, or a sh -c script whose
    kill names the replacement string (-I R, -i, --replace) or "$@", "$1", "$*"."""
    rs, j = None, 1                                      # the replacement string, past every option operand
    while j < len(words):
        a = words[j]
        if a == '--' or a == '-' or not a.startswith('-'):
            break
        if a.startswith('--'):
            nm, eq, val = a[2:].partition('=')
            if nm == 'replace':
                rs = val if eq else '{}'
            elif not eq and nm in WRAPPER_LONG_ARG['xargs']:
                j += 1
        else:
            for q, ch in enumerate(a[1:]):
                rest = a[q + 2:]
                if ch == 'I':
                    if not rest:
                        j += 1
                    rs = rest or (words[j] if j < len(words) else None)
                    break
                if ch == 'i':
                    rs = rest or '{}'
                    break
                if ch in 'dEnLPsa':
                    if not rest:
                        j += 1
                    break
        j += 1
    idx, name, _ = resolve(words)
    if name is None:
        return False
    args = words[idx + 1:]
    if is_killer(name, args):
        return True
    raw = shell_c(name, args) if name in SHELLS else None
    if not raw:
        return False
    try:
        pls = parse(unlit(raw))
    except (ValueError, IndexError):
        return False
    if not rs:                                           # input appended after the script's own words:
        return pls_kill_args(pls, ('ge', len(args) - args.index(raw) - 1))   # $0 when there are none
    for p2 in pls:
        for c2 in p2:
            i2, n2, _ = resolve(c2.words)
            if n2 and is_killer(n2, c2.words[i2 + 1:]) and rs in ' '.join(c2.words):
                return True
    return False


def lookup(pl, k, name, args, targets, scan, sink, lead, self_text, loopc=None, ctx=None):
    cands = [(SHELL, t) for t in targets]
    peers = [('`%s` in the same pipeline' % short(' '.join(c.words), 40), ' '.join(c.words))
             for j, c in enumerate(pl) if j != k and c.words]
    count = False
    view = None                                          # what downstream filters see of a process
    if name == 'ps':
        narrow, full, fields, names = ps_spec(args)
        if not full or (narrow and not names):          # no command lines, or only PIDs that are not the shell
            return
        if names:                                        # ps -C NAME: only processes of that name
            cands = [(lab, t) for lab, t in cands
                     if (({'bash', 'zsh'} if t.startswith(WRAPPER_HEAD) else {proc_name(t)}) & names)]
            if not cands:
                return
        cands = [(lab, UNPRINTABLE.sub('?', t)) for lab, t in cands + peers]
        cands.append(('`ps` itself', ' '.join(pl[k].words)))
        first, desc = None, ' | '.join(' '.join(c.words) for c in pl[k:])
        view = lambda t: Row(ps_fields(fields, t), t, ps_num(fields))
        selfrow = (lambda t: ps_row_of(fields, t)) if fields is not None else None
        pid_first = bool(fields) and fields[0] == 'pid'
    else:
        spec = pgrep_spec(args)
        if not spec or spec['restricted'] or spec['pattern'] is None or VAR.search(spec['pattern']):
            return
        first = Filter([spec['pattern']], 'ere', spec['icase'], line=spec['exact'], dotall=True)
        anc, sib = cands, peers
        if not spec['full']:                             # without -f only the process name counts
            anc = [ln for lab, t in anc
                   for ln in (TOP_NAMES if t.startswith(WRAPPER_HEAD) else [(lab, proc_name(t))])]
            sib = [(lab, proc_name(t)) for lab, t in sib]
        cands = [(lab, t) for lab, t in ([] if spec['noanc'] else anc) + sib if first.keeps(t)]
        desc, count = '%s %s' % (name, ' '.join(args)), spec['count']
        selfrow, pid_first = (lambda t: SELF_PID), True  # plain pgrep prints PIDs
        if spec['list_full']:                            # pgrep -a prints PID and command line
            view = (lambda t: Row([None] + t.split(), t, {0})) if spec['full'] else None
            selfrow = (lambda t: SELF_PID + ' ' + t) if spec['full'] else None
        elif spec['list_name']:                          # pgrep -l prints PID and name
            nm = proc_name if spec['full'] else (lambda t: t)
            view = lambda t: Row([None, nm(t)], nm(t), {0})
            selfrow = lambda t: SELF_PID + ' ' + nm(t)
        if spec['delim'] not in (None, '\n'):           # pgrep -d,: every PID on one line
            view = selfrow = None
        # plain pgrep prints only PIDs: a text filter downstream cannot tell the shell apart
    filtered, how, pipe, blind = False, None, False, False
    stages = [] if name == 'pkill' and is_killer(name, args) else pl[k + 1:]   # pkill signals by itself
    for c in stages:
        i2, n2, _ = resolve(c.words)
        a2 = c.words[i2 + 1:] if n2 else []
        if not reads_stdin(c, i2, n2, a2):
            break                                        # grep X FILE, cmd < f, echo: the PIDs stop here
        if n2 and is_killer(n2, a2) and reads_input(c, i2):   # kill alone ignores its input
            how = how or 'pipe-kill'
        elif n2 == 'read':
            v = read_var(a2)
            how, pipe = how or ('var:' + v if v else 'pipe'), True
        elif c.words and cmd_name(c.words[0]) == 'xargs' and xargs_kills(c.words):
            how = how or 'pipe-kill'
        elif c.words and cmd_name(c.words[0]) in ('xargs', 'parallel'):
            how = how or 'pipe'
        if n2 == 'wc' or (n2 in GREPS and grep_counts(a2)):
            count = True
        fs = filters(n2, a2) if n2 else None
        if fs == 'unknown' and view is not None:
            return
        if isinstance(fs, tuple):                        # grep -v ...$$...: drops this shell if its row matches
            row = selfrow(self_text) if selfrow is not None and self_text is not None else None
            if row is not None and fs[1].keeps(row):
                cands = [c2 for c2 in cands if c2[1] != self_text]
        elif isinstance(fs, list) and view is not None:
            filtered = True
            if first is None:
                first = next((f for f in fs if not f.invert), None)
            cands = [(lab, t) for lab, t in cands if all(f.keeps(view(t)) for f in fs)]
        if view is None and (isinstance(fs, list) or fs == 'unknown'):
            blind = True                                 # a filter on output we cannot see (plain pgrep PIDs)
        if not (n2 and keeps_lines(n2, a2)):            # this stage rewrites the lines
            view = None                                  # later text filters clear nothing
            prog = awk_prog(a2) if n2 in ('awk', 'gawk', 'mawk', 'nawk') else None
            selfrow = (lambda t: SELF_PID) if (pid_first and prog and not awk_custom_fs(a2, prog)
                                               and re.fullmatch(r'\s*\{\s*print\s+\$1\s*;?\s*\}\s*', prog)) else None
    if (name == 'ps' and not filtered) or not cands:
        return
    cond = None                                          # (Cond, the status this lookup forces)
    if name == 'pkill' and is_killer(name, args):
        how = 'pkill'
    elif how:
        pass
    elif isinstance(sink, tuple):                        # $(...) feeding a loop condition
        how, cond = 'status', sink[1:]
    elif sink:
        how = sink
    elif loopc is not None:                              # a lookup in a loop condition
        val = True if not blind and all(resolve(c2.words)[1] in GREPS for c2 in pl[k + 1:]) else None
        how, cond = 'status', (loopc, None if val is None else val != ('!' in resolve(pl[0].words)[2]))
    elif pl.sep in ('&&', '||') or set(lead) & {'if', 'elif', '!'}:
        how = 'status'
    elif count or name == 'pkill':                      # pkill -0: its exit status is the answer
        how = 'count' if count else 'status'
    else:
        return
    label, text = next((c for c in cands if not is_peer(c[0])), cands[0])
    hit = Hit(short(unlit(desc)), label, snippet(first, text), how, cands, pipe, ctx)
    scan.hits.append(hit)
    if cond:
        cond[0].hits.append(hit)
        if cond[1] is not None:
            cond[0].cur = cond[1]


def execs(cmd):
    """True when cmd is one external command the shell can replace itself with (exec)."""
    idx, name, lead = resolve(cmd.words)
    if name is None or lead or name in SHELL_BUILTINS:
        return False
    return not any(cmd_name(w) in ('command', 'builtin') for w in cmd.words[:idx])


def analyze(text, targets, scan, depth=0, sink=None, own=None, env=None, ctx=None, subshell=False):
    """Record in scan every self-matching lookup in text. targets: the command lines of the
    processes on this machine that run text; own: the command line of a shell started just to
    run text, which it leaves by exec when text is one external command."""
    if depth > 12 or not text:
        return
    try:
        pipelines = parse(text, env)
        parsed = [(dict(env or {}, **e), parse(text, dict(env or {}, **e))) for e in literal_envs(pipelines)]
    except (ValueError, IndexError):
        return                                           # cannot follow it: allow
    ctx = ctx if ctx is not None else Ctx()             # this shell: its variables, its $$
    for env, pipelines in parsed or [(env, pipelines)]:  # one pass per reading of $NAME; worst wins
        analyze_parsed(pipelines, targets, scan, depth, sink, own, env, ctx, subshell)


def subst_env(pls, env):
    """A copy of parsed commands with each $NAME whose literal value env knows put in, as the
    shell expands it (a quoted-literal $ is LIT, so it is left alone)."""
    def sub(wd):
        return re.sub(r'\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))',
                      lambda m: env.get(m.group(1) or m.group(2), m.group(0)), wd)
    out = Parsed()
    for pl in pls:
        np = Pipeline()
        np.sep = pl.sep
        for c in pl:
            nc = Cmd()
            nc.__dict__.update(c.__dict__)
            nc.words, nc.redirs = [sub(x) for x in c.words], [sub(x) for x in c.redirs]
            np.append(nc)
        out.append(np)
    out.fbodies = getattr(pls, 'fbodies', [])
    return out


def child_env(env, pre):
    """The literal variables a child process sees: the caller's, with VAR=value prefixes (and env
    VAR=value) put over them; a prefix value the shell still expands makes that variable unknown."""
    e = dict(env or {})
    for w in pre:
        m = ASSIGN.match(w)
        if m:
            v = w[m.end():]
            if re.search(r'\$|`', v):
                e.pop(m.group(1), None)
            else:
                e[m.group(1)] = v
    return e


def bind_positional(pls, args):
    """A copy of a function body with $1..$9 (and "$@", $* for one argument) put in where the
    call passed a literal; an argument the shell still expands stays unknown."""
    known = {str(k): a for k, a in enumerate(args[:9], 1) if not re.search(r'\$|`', a)}
    if len(args) == 1 and '1' in known:
        known['@'] = known['*'] = known['1']
    if not known:
        return pls

    def sub(wd):
        return re.sub(r'\$(?:\{([1-9@*])\}|([1-9@*]))', lambda m: known.get(m.group(1) or m.group(2), m.group(0)), wd)
    out = Parsed()
    for pl in pls:
        np = Pipeline()
        np.sep = pl.sep
        for c in pl:
            nc = Cmd()
            nc.__dict__.update(c.__dict__)
            nc.words, nc.redirs = [sub(x) for x in c.words], [sub(x) for x in c.redirs]
            np.append(nc)
        out.append(np)
    out.fbodies = getattr(pls, 'fbodies', [])
    return out


def analyze_parsed(pipelines, targets, scan, depth, sink, own, env, ctx=None, subshell=False, funcs=None):
    funcs = dict(funcs) if funcs is not None else {}     # the functions defined so far, in order
    fbodies = getattr(pipelines, 'fbodies', [])
    single = (own is not None and len(pipelines) == 1 and len(pipelines[0]) == 1
              and not pipelines[0][0].redirected and pipelines[0].sep in (None, '\n')
              and proc_name(own) in EXEC_SHELLS and execs(pipelines[0][0]))
    full = targets + [own] if own else targets
    here = targets if single else full
    self_text = full[-1] if full else None               # the shell whose $$ this text sees
    chain = []                                           # guards an && or || hands to the next pipeline
    branch = []                                          # guards of each enclosing if ...; then branch
    cond_if = loopc = None                               # reading the condition of an if / of a loop
    bodies = []                                          # loops whose body is being read, to the done
    loop_vars = []                                       # per open loop: the variable its `while read V` fills
    or_seen, prev = False, None                          # an || earlier in this and-or list
    scoped = []                                          # (paren depth, name, the function it hid) per ( f() {..} )
    for pl in pipelines:
        cur = pl[0].paren if pl else 0
        while scoped and scoped[-1][0] > cur:            # leaving ( ... ): its functions go with it
            _, nm, old = scoped.pop()
            if old is None:
                funcs.pop(nm, None)
            else:
                funcs[nm] = old
        if pl and pl[0].fdef:                            # name() { ...; } runs: it shadows from here on
            nm = pl[0].fdef[0]
            if cur > 0:
                scoped.append((cur, nm, funcs.get(nm)))
            funcs[nm] = fbodies[pl[0].fdef[1]]
            continue
        w0 = pl[0].words[0] if pl and pl[0].words else ''
        if w0 == 'fi' and branch:
            branch.pop()
        elif w0 in ('else', 'elif') and branch:
            branch[-1] = []                              # else runs when the check failed
        lead0 = resolve(pl[0].words)[2] if pl else []
        for c in bodies:                                 # do ... done nesting below each pending loop
            if 'do' in lead0:
                c.depth, c.opened = c.depth + 1, True
            if w0 == 'done':
                c.depth -= 1
        for c in [c for c in bodies if c.opened and c.depth <= 0]:
            c.settle()
            bodies.remove(c)
        done_var = loop_vars.pop() if w0 == 'done' and loop_vars else None
        if set(lead0) & {'while', 'until'}:
            i0, n0, _ = resolve(pl[0].words)
            loop_vars.append(read_var(pl[0].words[i0 + 1:]) if n0 == 'read' else None)
        elif w0 in ('for', 'select'):
            loop_vars.append(None)
        start = prev not in ('&&', '||')                 # pl starts an and-or list
        if set(lead0) & {'if', 'elif'}:                  # a condition list starts here, even after &&
            cond_if, chain, start = ('elif' if 'elif' in lead0 else 'if'), [], True
        elif set(lead0) & {'while', 'until'}:
            loopc, chain, start = Cond('while' if 'while' in lead0 else 'until'), [], True
            loopc.paren = pl[0].paren
        if start:
            or_seen = False
        last = pl.sep not in ('&&', '||')                # pl ends its and-or list
        if loopc is not None:
            loopc.cur = constant_status(pl)
        guards = chain + [g for gs in branch for g in gs]
        for k, cmd in enumerate(pl):
            idx, name, lead = resolve(cmd.words)
            for wi, sub in cmd.subs:                     # the nearest consumer decides, a kill anywhere wins
                imm = subst_sink(cmd, wi, idx, name, lead, loopc, funcs)
                rd = read_target(cmd, idx, name, done_var) if wi < 0 else None
                if rd:                                   # < <(pgrep ...) read into a variable
                    imm = 'var:' + rd
                sub_sink = 'killcmd' if 'killcmd' in (imm, sink) else imm if imm != 'subst' else sink or imm
                analyze(sub, full, scan, depth + 1, sub_sink, None, env, ctx, True)
            w = cmd.words                                # PIDs copied from one variable into another
            if w[:1] == ['for'] and len(w) > 2 and w[2] == 'in':
                scan.aliases += [(ctx, src, w[1]) for x in w[3:] for src in re.findall(r'\$\{?([A-Za-z_]\w*)', x)]
            for x in (w if idx is None else w[:idx] if name not in DECLARERS else w[idx + 1:]):
                m = ASSIGN.match(x)
                if m:
                    scan.aliases += [(ctx, src, m.group(1)) for src in re.findall(r'\$\{?([A-Za-z_]\w*)', x[m.end():])]
            if name is None:
                continue
            args, argv = cmd.words[idx + 1:], cmd.words[idx:]
            prefix = {m.group(1) for m in (ASSIGN.match(w) for w in cmd.words[:idx]) if m}   # VAR=x cmd
            if name == 'export' or (name in DECLARERS and any(a[:1] == '-' and 'x' in a for a in args)):
                ctx.exported |= {m.group(1) for m in (re.match(r'([A-Za-z_]\w*)(=|$)', a) for a in args if a[:1] != '-') if m}
            if shadowed(cmd, idx, funcs) and depth < 12:   # a function runs its body here, in this shell
                body = bind_positional(funcs[cmd.words[idx]], cmd.words[idx + 1:])   # f worker.py: $1
                for e in [dict(env or {}, **x) for x in literal_envs(body)] or [env]:
                    analyze_parsed(subst_env(body, e) if e else body, full, scan, depth + 1, sink, None, e, ctx,
                                   subshell, funcs)
            if shadowed(cmd, idx, funcs):               # f $pids: stored PIDs into f's "$@"
                body = funcs[cmd.words[idx]]
                scan.feeds += arg_feeds(cmd, idx + 1, 1, lambda b, body=body: pls_kill_args(body, b), ctx)
                continue                                 # the function ran, not the command of its name
            sc = shell_c(name, args) if name in SHELLS else None
            if sc is not None:                           # sh -c 'kill "$@"' _ $pids
                ti = idx + 1 + args.index(sc)
                scan.feeds += arg_feeds(cmd, ti + 1, 0, lambda b, sc=sc: script_kills_args(unlit(sc), b), ctx)
            if name in ('break', 'exit', 'return') and len(pl) == 1 and pl.sep != '&':   # not in a pipeline or &
                n = int(args[0]) if name == 'break' and args[:1] and args[0].isdigit() else 1
                for c in bodies:                         # (exit) leaves only its subshell
                    if cmd.paren == c.paren and (name != 'break' or n >= c.depth):
                        c.exits = True
            parents = [' '.join(cmd.words[j:]) for j in range(idx) if cmd_name(cmd.words[j]) in PARENT_WRAPPERS]
            if (any(cmd_name(cmd.words[j]) == 'exec' for j in range(idx)) and len(pl) == 1
                    and pl.sep != '&' and not cmd.sub and not subshell):
                near = [t for t in here if t != self_text] + parents     # exec replaces this shell
            else:
                near = here + parents
            if is_killer(name, args):
                scan.killers.append(Killer(' '.join(argv), guards, ctx))
            for inner, mode, line in runs(name, args, argv):
                if mode == 'remote':
                    analyze(inner, [], scan, depth + 1, sink, line, env)
                elif mode == 'same':                     # eval: this shell, its variables
                    analyze(inner, near, scan, depth + 1, sink, None, env, ctx, subshell)
                else:                                    # a child shell: it sees what was exported
                    analyze(inner, near, scan, depth + 1, sink, line, child_env(env, cmd.words[:idx]),
                            Ctx(ctx, ctx.passes() | prefix))
            for doc in cmd.docs:
                if stdin_shell(name, args):
                    analyze(doc, near + [' '.join(argv)], scan, depth + 1, sink, None, child_env(env, cmd.words[:idx]),
                            Ctx(ctx, ctx.passes() | prefix))
                elif name in ('ssh', 'autossh'):
                    remote = ssh_remote(args)
                    rw = remote.split() if remote else []
                    ri, rn, _ = resolve(rw)
                    if remote is None or (rn and stdin_shell(rn, rw[ri + 1:])):
                        analyze(doc, ['bash -c ' + unlit(remote)] if remote else [], scan, depth + 1, sink, None, env)
            if name in ('pgrep', 'pkill', 'ps'):
                lookup(pl, k, name, args, near, scan, sink, lead, self_text, loopc, ctx)
        refs, drop_self, per_line = set(), False, False  # variables printed into this pipeline so far
        for k, c in enumerate(pl):
            i2, n2, _ = resolve(c.words)
            a2 = c.words[i2 + 1:] if n2 else []
            if refs and not reads_stdin(c, i2, n2, a2):
                refs, drop_self, per_line = set(), False, False   # cat FILE, cmd < f: the printed PIDs stop
            kills_input = (bool(n2 and is_killer(n2, a2)) and reads_input(c, i2) and not shadowed(c, i2, funcs)) or bool(
                c.words and cmd_name(c.words[0]) == 'xargs' and xargs_kills(c.words))
            mine = set(re.findall(r'\$\{?([A-Za-z_]\w*)', ' '.join(c.redirs)))   # xargs kill <<< "$pids"
            if kills_input and (refs or (mine and cmd_name(c.words[0]) == 'xargs')):
                scan.feeds += [(ctx, v, self_text if drop_self else None) for v in refs | mine]
            elif n2 == 'read' and refs and read_var(a2):  # echo "$pids" | while read p
                scan.aliases += [(ctx, v, read_var(a2)) for v in refs]
            fs2 = filters(n2, a2) if n2 and refs else None
            if per_line and isinstance(fs2, tuple) and fs2[1].keeps(SELF_PID):   # grep -v $$, one PID a line
                drop_self = True
            if refs and not (n2 and keeps_lines(n2, a2)):
                per_line = False                         # tr, sed, awk ... may merge or rewrite the rows
            named = set(re.findall(r'\$\{?([A-Za-z_]\w*)', ' '.join(c.words + c.redirs)))
            if named and not refs:
                per_line = prints_per_line(c, n2, a2)
            refs |= named
        if loopc is not None:
            loopc.vals.append(loopc.cur)
            if last:                                     # judged at its done, once the body is read
                bodies.append(loopc)
                loopc = None
            else:
                loopc.ops.append(pl.sep)
        if pl.sep == '&&':                               # what follows ran only if this succeeded
            chain = chain + ([] if or_seen else guards_of(pl, self_text, '&&'))
        elif pl.sep == '||':                             # what follows runs when something before failed
            chain = guards_of(pl, self_text, '||') if start else []
            or_seen = True
        else:
            if cond_if:                                  # if CHECK; then ...: the guards hold until else/fi
                g = [] if or_seen else chain + guards_of(pl, self_text, '&&')
                if cond_if == 'elif' and branch:
                    branch[-1] = g
                else:
                    branch.append(g)
            chain, cond_if = [], None
        prev = pl.sep
    for c in bodies + ([loopc] if loopc is not None else []):
        c.settle()                                       # a loop left open at the end of the text


DENY_FIX = (
    "pgrep and pkill skip only their own process, and ps lists every command line. The shell "
    "running this command (Claude Code's Bash wrapper, bash -c / sh -c, the remote shell of ssh, "
    "a $(...) subshell) has the whole command text in its command line, so it is selected too.\n"
    "Fix it, then rerun:\n"
    "- make the pattern miss the command text: bracket one character (pkill -f '[w]orker.py') and "
    "keep the plain string out of the rest of the command (echo, case patterns, paths, comments);\n"
    "- or exclude ancestors with pgrep -A / pkill -A (procps-ng 4.0.3 and later);\n"
    "- or kill the PIDs you already looked up (kill 1234 1235), or select by parent (pkill -P PPID).\n"
    "Add the comment `# self-match-ok` only after checking that no shell can match."
)


def decide(command, tool='Bash'):
    """None, or the PreToolUse hookSpecificOutput for command."""
    if OVERRIDE in command:
        return None
    scan = Scan(command)
    top = WRAPPER % command.replace("'", "'\"'\"'") if tool == 'Bash' else command
    analyze(command, [top], scan)
    deny = [h for h in scan.hits if scan.verdict(h) == 'deny']
    warn = [h for h in scan.hits if scan.verdict(h) == 'warn']
    out = {'hookEventName': 'PreToolUse'}
    if deny:
        lines = ['self-match-guard blocked this command: it would kill, or wait forever on, its own shell.']
        for h in deny[:3]:
            lines.append('- `%s` also matches %s: "%s"%s' % (
                h.desc, h.label, h.snip, ' (as a loop condition it never turns false)' if h.how == 'loop' else ''))
        out.update(permissionDecision='deny', permissionDecisionReason='\n'.join(lines) + '\n' + DENY_FIX)
        return out
    if warn:
        h = warn[0]
        out['additionalContext'] = (
            'self-match-guard: `%s` also matches %s ("%s"), so its PID list, count or exit status '
            'includes the shell running this command. If you rely on the result, bracket one '
            'character of the pattern and keep the plain string out of the rest of the command, '
            'or use pgrep -A.' % (h.desc, h.label, h.snip))
        return out
    return None


def verdict(command, tool='Bash'):
    out = decide(command, tool)
    return 'allow' if out is None else 'deny' if out.get('permissionDecision') == 'deny' else 'warn'


# ---------------------------------------------------------------- self-test

CASES = [
    # (expect, command)
    ('deny', "pkill -f worker.py"),
    ('allow', "pkill -f '[w]orker.py'"),
    ('deny', "pkill -f '[w]orker.py'; echo 'stopped worker.py'"),
    ('deny', "pkill -f '[w]orker.py' # restart worker.py next"),
    ('allow', "pkill -A -f worker.py"),
    ('allow', "pkill --ignore-ancestors -f worker.py"),
    ('allow', "pkill -P 1234 -f worker.py"),
    ('allow', "pkill worker"),
    ('allow', "pkill -xf 'python app.py'"),
    ('allow', 'pkill -f "$PATTERN"'),
    ('deny', 'PATTERN=worker.py; pkill -f "$PATTERN"'),
    ('allow', "pkill -9 -f '[m]yserver'"),
    ('deny', "pkill -9 -f myserver"),
    ('deny', "sudo pkill -f myserver"),
    ('deny', 'pkill -f "node .*server.js"'),
    ('allow', "pkill -f 'worker\\.py'"),
    ('allow', "pkill -f \"git-upload-pack 'org/repo.git'\""),     # the wrapper writes ' as '"'"'
    ('deny', "pkill -f claude"),                                  # the wrapper sources ~/.claude/...
    ('deny', "kill $(pgrep -f myserver)"),
    ('deny', 'kill -9 "$(pgrep -f myserver)"'),
    ('deny', "kill `pgrep -f myserver`"),
    ('allow', "kill $(pgrep myserver)"),
    ('deny', "pkill -x bash"),                                    # by name: the shell itself
    ('deny', "pkill claude"),                                     # by name: Claude Code itself
    ('warn', "pgrep -cx zsh"),
    ('allow', "pgrep -x node"),
    ('allow', 'pgrep -f "^bash .*watch.sh" >/dev/null && echo alive'),   # the wrapper starts /bin/...
    ('warn', "bash -c 'pgrep -f \"^bash .*watch.sh\" >/dev/null && echo alive'"),   # bash -c ... does
    ('allow', "kill $(pgrep -f '[m]yserver')"),
    ('warn', "kill -0 $(pgrep -f myserver)"),
    ('warn', "cat /proc/$(pgrep -f 'vite --port' | head -1)/environ | tr '\\0' '\\n' | grep ^VITE"),
    ('deny', "for p in $(pgrep -f myserver); do kill $p; done"),
    ('deny', "pids=$(pgrep -f myserver); kill $pids"),
    ('deny', "pids=$(pgrep -f myserver)\n[ -n \"$pids\" ] && kill -TERM ${pids}"),
    ('warn', "pids=$(pgrep -f myserver); echo $pids"),
    ('allow', 'for p in $(pgrep -f worker.py); do [ "$p" != "$$" ] && kill "$p"; done'),
    ('allow', 'for p in $(pgrep -f worker.py | grep -vw $$); do kill -9 "$p"; done'),
    ('allow', 'for p in $(pgrep -f "watch.sh org/repo 299"); do ps -p "$p" -o args= | grep -q "^bash /home" && kill "$p"; done'),
    ('deny', 'for p in $(pgrep -f "codex exec -s read-only"); do ps -o args= -p $p | grep -q fix-report && kill $p; done'),
    ('deny', "pgrep -f myserver | xargs -r kill"),
    ('deny', "pgrep -f myserver | xargs kill -9"),
    ('allow', "pgrep -f '[m]yserver' | xargs -r kill"),
    ('allow', "pgrep -fa '[m]yserver' | grep -v bash | awk '{print $1}' | xargs -r kill"),
    ('deny', "pgrep -f myserver | while read p; do kill $p; done"),
    ('warn', 'pgrep -af "verify:p0" | while read p rest; do echo "$p $(readlink /proc/$p/cwd)"; done; kill 4242'),
    ('allow', "pgrep -f myserver"),
    ('allow', "pgrep -af myserver; kill 4242"),
    ('warn', "pgrep -fc jest"),
    ('warn', "echo running: $(pgrep -fc myserver)"),
    ('warn', "if pgrep -f myserver >/dev/null; then echo up; fi"),
    ('warn', "pgrep -f myserver >/dev/null && echo up || echo down"),
    ('warn', 'pgrep -af "codex exec" | grep -v "zsh -c\\|snapshot" | grep -o "codex exec" | head -1 && echo ALIVE'),
    ('deny', "until ! pgrep -f vitest >/dev/null; do sleep 5; done; echo free"),
    ('deny', 'while kill -0 $(pgrep -f "eslint . --fix" | head -1) 2>/dev/null; do sleep 3; done'),
    ('allow', "until ! pgrep -f '[v]itest' >/dev/null; do sleep 5; done"),
    ('allow', "ps aux | grep myserver"),
    ('warn', "ps aux | grep -c myserver"),
    ('allow', 'ps aux | grep -c "[m]yserver"'),
    ('allow', "ps aux | grep myserver | grep -v grep | awk '{print $2}' | xargs kill"),
    ('allow', "ps -ef | grep -v grep | grep myserver | awk '{print $2}' | xargs kill"),
    ('deny', "ps aux | grep myserver | awk '{print $2}' | xargs kill -9"),
    ('allow', "ps aux | grep '[m]yserver' | awk '{print $2}' | xargs kill"),
    ('deny', "ps aux | grep -E 'myserver|other' | awk '{print $2}' | xargs kill"),
    ('allow', "ps -eo pid,args | awk '/myserve[r]/ {print $1}' | xargs kill"),
    ('deny', "ps -eo pid,args | awk '/myserver/ {print $1}' | xargs kill"),
    ('allow', "ps -eo pid,args | awk '/myserver/ && !/awk/ {print $1}' | xargs kill"),
    ('allow', "ps -e | grep myserver | awk '{print $1}' | xargs kill"),           # comm only
    ('allow', "ps -p $p -o args= | grep -q vite && kill $p"),
    ('allow', "ps -C python3 -o pid=,args= | grep train | awk '{print $1}' | xargs kill"),
    ('deny', "kill $(ps aux | grep myserver | awk '{print $2}')"),
    ('allow', "kill $(ps aux | grep '[m]yserver' | awk '{print $2}')"),
    ('warn', "n=$(ps aux | grep -c myserver); echo $n"),
    ('allow', "ssh host 'pkill -f [m]yserver'"),
    ('allow', "ssh host 'pkill -f myserver'"),                    # the remote shell execs pkill
    ('allow', 'ssh host "pkill -f myserver"'),
    ('deny', "ssh host 'pkill -f myserver 2>/dev/null'"),         # a redirect keeps the shell
    ('deny', "ssh host 'pkill -f myserver; sleep 1; echo done'"),
    ('deny', 'ssh -i ~/.ssh/key -p 2222 user@host "sudo pkill -f myserver"'),     # sudo stays as parent
    ('deny', 'B=run_vllm; ssh host "pkill -f \'${B}\'; sleep 3"'),
    ('warn', "ssh host 'nohup bash run_box3.sh > out.log 2>&1 & sleep 3; echo \"alive: $(pgrep -fc \"[r]un_box3\")\"'"),
    ('deny', "docker exec app sh -c 'pkill -f myserver; sleep 1'"),
    ('allow', "kubectl exec pod -- pkill -f myserver"),
    ('deny', "kubectl exec -n ns pod -- sh -c 'pkill -f myserver; echo done'"),
    ('deny', "bash -c 'pkill -f myserver; echo done'"),
    ('deny', "nohup sh -c 'sleep 5; pkill -f myserver' >/dev/null 2>&1 &"),
    ('deny', 'timeout 10 bash -lc "pkill -f myserver; true"'),
    ('deny', 'eval "pkill -f myserver"'),
    ('allow', "git commit -m 'stop using pkill -f myserver'"),
    ('allow', 'echo "pkill -f myserver" >> notes.md'),
    ('deny', "bash <<'EOF'\npkill -f myserver\necho done\nEOF"),
    ('allow', "ssh host bash -s <<'EOF'\npkill -f myserver\necho done\nEOF"),
    ('allow', "python3 - <<'EOF'\nprint(\"don't pkill -f myserver\")\nEOF"),
    ('allow', "pkill -f myserver # self-match-ok"),
    # review round 1 (PR #3)
    # a per-PID check guards a kill only when it controls it
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep -q '^python'; kill "$p"; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do kill "$p"; ps -p "$p" -o args= | grep -q '^python' && echo left; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do if ps -p "$p" -o args= | grep -q '^python'; then kill "$p"; fi; done"""),
    # $$ spares only the shell it names
    ('deny', """bash -c 'for p in $(pgrep -f worker.py); do [ "$p" != "$$" ] && kill "$p"; done'"""),
    ('allow', """for p in $(pgrep -f worker.py); do [ "$p" = "$$" ] || kill "$p"; done"""),
    ('deny', """pgrep -f worker.py | while read p; do [ "$p" != "$$" ] && kill "$p"; done"""),
    # a loop hangs only when the self-match keeps it going
    ('warn', "until pgrep -f worker.py >/dev/null; do sleep 1; done"),
    ('warn', "while ! pgrep -f worker.py >/dev/null; do sleep 1; done"),
    ('deny', "while pgrep -f worker.py >/dev/null; do sleep 1; done"),
    ('deny', 'while [ -n "$(pgrep -f worker.py)" ]; do sleep 1; done'),
    ('warn', 'until [ -n "$(pgrep -f worker.py)" ]; do sleep 1; done'),
    ('warn', 'while [ -z "$(pgrep -f worker.py)" ]; do sleep 1; done'),
    # a variable set twice is read both ways; a prefix assignment resolves nothing
    ('deny', """PAT=worker.py; pkill -f "$PAT"; PAT='[s]afe'"""),
    ('allow', """PAT='[w]orker.py'; pkill -f "$PAT"; PAT='[s]afe'"""),
    ('allow', 'PAT=worker.py pkill -f "$PAT"'),
    # plain pgrep prints PIDs: a text filter after it removes nothing
    ('deny', "pgrep -f worker.py | grep -v bash | xargs kill"),
    ('allow', "pgrep -af worker.py | grep -v bash | awk '{print $1}' | xargs kill"),
    ('allow', "pgrep -f worker.py | grep -vw $$ | xargs kill"),
    # awk keeps || and &&
    ('deny', "ps -eo pid,args | awk '/worker.py/ || /[o]ther/ {print $1}' | xargs kill"),
    ('allow', "ps -eo pid,args | awk '/worker.py/ && !/awk/ && !/bash/ {print $1}' | xargs kill"),
    ('deny', """ps -eo pid,args | awk '$2=="python" || /worker.py/ {print $1}' | xargs kill"""),
    # a shell running a builtin stays alive
    ('deny', """ssh host 'eval "pkill -f worker.py"'"""),
    ('allow', "ssh host 'exec pkill -f worker.py'"),
    # review round 2 (PR #3)
    ('deny', """for p in $(pgrep -f worker.py); do if ! ps -p "$p" -o args= | grep -q '^python'; then kill "$p"; fi; done"""),
    ('deny', "ps -eo pid,args | awk '/worker.py/ && $1 !~ /bash/ {print $1}' | xargs kill"),
    ('allow', "ps -eo pid,args | awk '/worker.py/ && $0 !~ /bash/ && !/awk/ {print $1}' | xargs kill"),
    ('deny', "ps -eo pid,args | awk '/[o]ther/ {print $1} /worker.py/ {print $1}' | xargs kill"),
    ('allow', "ps -eo pid,args | awk 'BEGIN {n = 0} /[w]orker.py/ {print $1}' | xargs kill"),
    ('deny', "ps -eo pid,args | awk '/[w]orker.py/ {print $1} END {print n}' | xargs kill"),
    ('deny', 'docker exec app sh -c "pkill -f worker.py"'),
    ('allow', 'docker exec app bash -c "pkill -f worker.py"'),
    ('warn', "pkill -0 -f worker.py"),
    ('warn', "pkill -0 -f worker.py && echo running"),
    ('deny', "while pkill -0 -f worker.py; do sleep 1; done"),
    ('deny', "pkill --signal TERM -f worker.py"),
    ('deny', 'cat <<EOF\n$(pkill -f worker.py)\nEOF'),
    ('allow', "cat <<'EOF'\n$(pkill -f worker.py)\nEOF"),
    ('allow', 'cat <<EOF\n\\$(pkill -f worker.py)\nEOF'),
    # awk conditions on ps columns
    ('allow', """for p in $(ps -eo pid=,comm=,args= | awk '$2 ~ /^python/ && $0 ~ /fakeapi/ {print $1}'); do kill $p; done"""),
    ('allow', """for p in $(ps -eo pid,ppid,args | awk '$3=="sleep" && $4=="600" {print $1}'); do kill $p; done"""),
    ('deny', """for p in $(ps -eo pid,ppid,args | awk '$3 ~ /bash/ && /sleep 600/ {print $1}'); do kill $p; done"""),
    ('allow', """ps aux | awk '$11 == "node" && /server.js/ {print $2}' | xargs kill"""),
    ('allow', """p=$(ps -eo pid,args | awk '$2=="node" && /(crash|capture).mjs/ {print $1; exit}'); [ -n "$p" ] && tail --pid=$p -f /dev/null"""),
    ('allow', """ps -eo pid,args | awk "/[${n:0:1}]${n:1}\\.sh/ && !/awk/ {print \\$1}" | xargs kill"""),
    # review round 3 (PR #3)
    ('deny', "pgrep -af worker.py | grep '^[0-9]' | awk '{print $1}' | xargs kill"),
    ('deny', "ps -eo pid,args | grep '^ *[0-9]' | grep worker.py | awk '{print $1}' | xargs kill"),
    ('allow', "ps -eo pid,args | grep -v '^ *[0-9]' | grep worker.py | awk '{print $1}' | xargs kill"),   # every ps row starts with its PID
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep -q '^python' && echo python || kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep -q '^python' && kill "$p" || echo skip; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do echo "$p" || ps -p "$p" -o args= | grep -q '^python' && kill "$p"; done"""),
    ('deny', "ps -p 999999999 -eo pid,args | grep worker.py | awk '{print $1}' | xargs kill"),
    ('allow', "ps -p 1234 -o pid,args | grep worker.py | awk '{print $1}' | xargs kill"),
    ('deny', "ps -N -p 1234 -o pid,args | grep worker.py | awk '{print $1}' | xargs kill"),
    # review round 4 (PR #3)
    ('deny', 'echo "$(kill $(pgrep -f worker.py))"'),
    ('deny', 'kill $(echo $(pgrep -f worker.py))'),
    ('deny', "pgrep -af worker.py | awk '{print $1}' | grep -v bash | xargs kill"),
    ('deny', "ps -eo pid,args | grep worker.py | cut -d' ' -f1 | grep -v bash | xargs kill"),
    ('allow', """for p in $(pgrep -f worker.py); do if ps -p "$p" -o args= | grep -q '^python'; then echo stopping; kill "$p"; fi; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do if ps -p "$p" -o args= | grep -q '^python'; then echo ok; else kill "$p"; fi; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do if ps -p "$p" -o args= | grep -q '^python'; then echo ok; fi; kill "$p"; done"""),
    ('allow', 'docker exec app sh -c "exec pkill -f worker.py"'),
    ('allow', "ssh host 'echo stopping; exec pkill -f worker.py'"),
    ('deny', "bash -c 'echo stopping; exec pkill -f worker.py'"),
    ('warn', "while pgrep -f worker.py >/dev/null && false; do sleep 1; done"),
    ('warn', 'n=0; while pgrep -f worker.py >/dev/null && [ $n -lt 10 ]; do n=$((n+1)); sleep 1; done'),
    ('deny', "while true && pgrep -f worker.py >/dev/null; do sleep 1; done"),
    ('deny', "env --unset SOME_VAR pkill -f worker.py"),
    ('deny', "sudo --user root pkill -f worker.py"),
    ('deny', "timeout --signal TERM 10 pkill -f worker.py"),
    # a loop is endless only when its whole condition is forced
    ('deny', "while kill -0 4242 2>/dev/null || pgrep -f worker.py >/dev/null; do sleep 15; done"),
    ('warn', "until [ -s out.md ] || ! pgrep -f worker.py >/dev/null; do sleep 15; done"),
    ('deny', "until [ -s out.md ] && ! pgrep -f worker.py >/dev/null; do sleep 15; done"),
    ('warn', "until ! pgrep -f worker.py >/dev/null || grep -q '^done' out.log; do sleep 15; done"),
    ('deny', "cd /tmp && while kill -0 $(pgrep -f jest | head -1) 2>/dev/null; do sleep 5; done"),
    ('deny', "cd /tmp && until ! pgrep -f worker.py >/dev/null; do sleep 5; done"),
    ('deny', "while pgrep -af worker.py | grep -q worker; do sleep 5; done"),
    # review round 5 (PR #3)
    ('deny', "pkill -g 0 -f worker.py"),
    ('deny', "pkill -s 0 -f worker.py"),
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o pid= | grep -qv bash && kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep -qv bash && kill "$p"; done"""),
    ('deny', "while kill $(pgrep -f worker.py); do sleep 1; done"),
    ('warn', """attempts=0; while pgrep -f worker.py >/dev/null; do attempts=$((attempts+1)); [ "$attempts" -ge 3 ] && break; done"""),
    ('deny', "while pgrep -f worker.py >/dev/null; do for i in 1 2; do break; done; sleep 1; done"),
    ('warn', "while pgrep -f worker.py >/dev/null; do for i in 1 2; do break 2; done; done"),
    ('warn', "until ! pgrep -f worker.py >/dev/null; do sleep 1; [ -f stop ] && exit 1; done"),
    ('deny', "pkill -f worker.py | grep -v $$"),
    ('deny', "pkill -e -f worker.py | grep -v bash"),
    # review round 6 (PR #3)
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep '^python' | cat && kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep '^python' | grep -q . && kill "$p"; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | awk '/^python/' && kill "$p"; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -eo args= | grep -q '^python' && kill "$p"; done"""),
    ('warn', "while pgrep -f worker.py | grep -q worker; do sleep 1; done"),
    ('deny', "env -S 'pkill -f worker.py'"),
    ('deny', "env --split-string='pkill -f worker.py'"),
    ('deny', "env -u X -S 'pkill -f worker.py'"),
    ('deny', "pgrep -f worker.py | xargs -I{} sh -c 'kill {}'"),
    ('deny', """pgrep -f worker.py | xargs sh -c 'kill "$@"' _"""),
    ('warn', "pgrep -f worker.py | xargs -I{} sh -c 'echo {}'"),
    # review round 7 (PR #3)
    ('deny', 'pgrep -f worker.py | grep -v "pid=$$" | xargs kill'),
    ('allow', 'pgrep -f worker.py | grep -vx "$$" | xargs kill'),
    ('allow', """pgrep -af worker.py | grep -v "^$$ " | awk '{print $1}' | xargs kill"""),
    ('allow', "pgrep -af worker.py | awk '{print $1}' | grep -vw $$ | xargs kill"),
    ('deny', "pgrep -af worker.py | cut -d' ' -f1 | grep -vw $$ | xargs kill"),
    ('warn', """for p in $(pgrep -f worker.py); do echo "$p"; done; ssh host 'for p in 1234; do kill "$p"; done'"""),
    ('deny', "exec pkill -f worker.py | cat"),
    ('deny', "exec pkill -f worker.py &"),
    ('deny', "(exec pkill -f worker.py)"),
    ('allow', "exec pkill -f worker.py"),
    # review round 8 (PR #3)
    ('deny', "pgrep -af worker.py | grep -E '^[0-9]{2,} ' | awk '{print $1}' | xargs kill"),
    ('deny', """ps -eo pid,args | awk -F/ '$2=="bin" && /worker.py/ {print $1}' | xargs kill"""),
    ('deny', """for p in $(pgrep -f worker.py); do [ "$p" != "$$" -o 1 = 1 ] && kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do [ "$p" != "$$" -a -n "$p" ] && kill "$p"; done"""),
    ('allow', "cleanup() { pkill -f worker.py; }; echo ready"),
    ('deny', "cleanup() { pkill -f worker.py; }; echo ready; cleanup"),
    ('allow', "function stop {\n  pkill -f worker.py\n}\necho defined"),
    ('deny', "function stop() { pkill -f worker.py; }\nstop"),
    ('deny', "ps -eo pid,args | grep -e 'worker.py\n[o]ther' | awk '{print $1}' | xargs kill"),
    # review round 9 (PR #3)
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args | grep -qv bash && kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args --no-headers | grep -qv bash && kill "$p"; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do [ '$p' != '$$' ] && kill "$p"; done"""),
    ('deny', "pgrep -f worker.py | grep -Fv '$$' | xargs kill"),
    ('allow', 'pgrep -f worker.py | grep -Fvx "$$" | xargs kill'),
    ('deny', """bash -c 'kill "$@"' _ $(pgrep -f worker.py)"""),
    ('deny', "sh -c 'kill $1' sh $(pgrep -f worker.py)"),
    ('warn', """bash -c 'echo "$@"' _ $(pgrep -f worker.py)"""),
    ('deny', "echo $(( $(pkill -f worker.py) + 1 ))"),
    ('deny', 'echo "$(( $(pkill -f worker.py) + 1 ))"'),
    ('deny', "cat <<EOF\n$(( $(pkill -f worker.py) + 1 ))\nEOF"),
    # review round 10 (PR #3)
    ('deny', "ps -eo pid,args | grep -E -B 1000000 '^ *[0-9]+ (/[^ ]*/)?python3 .*worker.py' | awk '{print $1}' | xargs kill"),
    ('deny', "ps -eo pid,args | grep -C2 '[w]orker.py' | awk '{print $1}' | xargs kill"),
    ('deny', "ps -eo pid,args | grep -5 '[w]orker.py' | awk '{print $1}' | xargs kill"),
    ('deny', """for p in $(pgrep -f worker.py); do tr '\\0' '\\n' < /proc/$p/cmdline | grep -qv bash && kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do tr '\\0' ' ' < /proc/$p/cmdline | grep -qv bash && kill "$p"; done"""),
    ('deny', "export p=$(pgrep -f worker.py); bash -c 'kill $p'"),
    ('deny', "p=$(pgrep -f worker.py) bash -c 'kill $p'"),
    ('warn', "p=$(pgrep -f worker.py); bash -c 'kill $p'"),
    # review round 11 (PR #3)
    ('deny', "pkill -P $PPID -f worker.py"),
    ('allow', "pkill -P $$ -f worker.py"),
    ('deny', "ps -p $$ -o pid=,args= | grep worker.py | awk '{print $1}' | xargs kill"),
    ('deny', "ps -C bash -o pid=,args= | grep worker.py | awk '{print $1}' | xargs kill"),
    ('allow', "ps -C python3 -o pid=,args= | grep worker.py | awk '{print $1}' | xargs kill"),
    ('allow', "tmux list-panes -F '#{pane_pid}' | xargs -I{} ps -o args= -p {} | grep -q -- '--agent-name pr-7'"),
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep '^python' | printf ok | grep -q ok && kill "$p"; done"""),
    ('deny', 'pids=$(pgrep -f worker.py); for p in $pids; do kill "$p"; done'),
    ('warn', 'pids=$(pgrep -f worker.py); for p in $pids; do echo "$p"; done'),
    ('deny', 'pids=$(pgrep -f worker.py); list="$pids"; kill $list'),
    # review round 12 (PR #3)
    ('deny', 'cleanup() { kill "$@"; }; cleanup $(pgrep -f worker.py)'),
    ('warn', 'show() { echo "$@"; }; show $(pgrep -f worker.py)'),
    ('deny', """pids=$(pgrep -f worker.py); printf '%s\\n' "$pids" | xargs kill"""),
    ('deny', 'pids=$(pgrep -f worker.py); echo "$pids" | while read p; do kill "$p"; done'),
    ('deny', 'pids=$(pgrep -f worker.py); xargs kill <<< "$pids"'),
    ('warn', 'pids=$(pgrep -f worker.py); echo "$pids" | wc -l'),
    # review round 13 (PR #3)
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep '^python' | grep -q Linux /proc/sys/kernel/ostype && kill "$p"; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep '^python' | grep -q . < /etc/hostname && kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep '^python' | head -1 | grep -q . && kill "$p"; done"""),
    ('allow', """pids=$(pgrep -f worker.py); printf '%s\\n' "$pids" | grep -vx "$$" | xargs -r kill"""),
    ('deny', """pids=$(pgrep -f worker.py); printf '%s\\n' "$pids" | grep -v bash | xargs -r kill"""),
    ('warn', "/bin/kill --signal 0 $(pgrep -f worker.py)"),
    ('warn', "kill -s 0 $(pgrep -f worker.py)"),
    ('deny', "kill --signal TERM $(pgrep -f worker.py)"),
    # review round 14 (PR #3)
    ('deny', "pgrep -d, -f worker.py | grep -vx \"$$\" | tr , '\\n' | xargs kill"),
    ('allow', "pgrep -f worker.py | grep -vx \"$$\" | tr , '\\n' | xargs kill"),
    ('deny', "pkill -f $'worker.py'"),
    ('allow', "pkill -f $'[w]orker.py'"),
    ('allow', "pkill -f $'worker\\x2epy'"),        # decodes to worker.py; the shell's line holds \x2e
    ('deny', "pkill -f $'\\x77orker.py'; echo worker.py"),   # decoded, then matched by the plain name
    # review round 15 (PR #3)
    ('deny', 'pids=$(pgrep -f worker.py); echo $pids | grep -vx "$$" | xargs -r kill'),
    ('allow', 'pids=$(pgrep -f worker.py); echo "$pids" | grep -vx "$$" | xargs -r kill'),
    ('allow', """pids=$(pgrep -f worker.py); printf '%s\\n' $pids | grep -vx "$$" | xargs -r kill"""),
    ('warn', """bash -c 'kill "$1"' _ 1234 "$(pgrep -f worker.py)\""""),
    ('deny', """bash -c 'kill "$2"' _ 1234 "$(pgrep -f worker.py)\""""),
    ('warn', """bash -c 'kill "$1"' _ 1234 $(pgrep -f worker.py)"""),   # splitting only fills $2 and on
    ('deny', """bash -c 'kill "$3"' _ 1234 $(pgrep -f worker.py)"""),
    ('deny', """bash -c 'kill "$1"' _ $X "$(pgrep -f worker.py)\""""),
    ('warn', 'stop() { kill "$1"; }; stop 1234 "$(pgrep -f worker.py)"'),
    ('deny', 'stop() { kill "$2"; }; stop 1234 "$(pgrep -f worker.py)"'),
    ('deny', 'cleanup() { PAT=worker.py; pkill -f "$PAT"; }; cleanup'),
    ('deny', "ps -eo pid=,args= | grep --color=always work | grep -v worker.py | awk '{print $1}' | xargs -r kill"),
    # review round 16 (PR #3)
    ('deny', """for p in $(pgrep -f worker.py); do [ "$p" = "$$" -a 1 = 2 ] || kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do [ "$p" = "$$" -o "$p" = 1 ] || kill "$p"; done"""),
    ('deny', """pids=$(pgrep -f worker.py); printf '%s\\n' "$pids" | tr '\\n' ' ' | grep -vx "$$" | xargs -r kill"""),
    ('deny', "while pgrep -f worker.py >/dev/null; do (exit 0); sleep 1; done"),
    ('deny', "while pgrep -f worker.py >/dev/null; do echo x | exit; sleep 1; done"),
    ('warn', "while pgrep -f worker.py >/dev/null; do [ -f stop ] && exit; sleep 1; done"),
    # review round 17 (PR #3)
    ('deny', 'while read p; do kill "$p"; done < <(pgrep -f worker.py)'),
    ('warn', 'while read p; do echo "$p"; done < <(pgrep -f worker.py)'),
    ('deny', 'read p < <(pgrep -f worker.py); kill "$p"'),
    ('deny', 'mapfile -t pids < <(pgrep -f worker.py); kill "${pids[@]}"'),
    ('deny', 'pgrep -f worker.py | grep -zvx "$$" | xargs kill'),
    ('deny', "ps -eo pid,args | awk -v shell=/bin/bash '$2 == shell && /worker.py/ {print $1}' | xargs kill"),
    ('deny', "ps -eo pid,args | awk '$2 == $2 && /worker.py/ {print $1}' | xargs kill"),
    ('allow', """ps -eo pid,args | awk '$2 == "python3" && /worker.py/ {print $1}' | xargs kill"""),
    # review round 18 (PR #3)
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -o args= | grep '^python' | grep -c . | grep -q 0 && kill "$p"; done"""),
    ('deny', """pgrep -f worker.py | xargs -r -n1 sh -c 'kill "$0"'"""),
    ('warn', """pgrep -f worker.py | xargs -r -n1 sh -c 'kill "$0"' _"""),
    ('deny', """pgrep -f worker.py | xargs -r sh -c 'kill "$@"' _"""),
    ('deny', """pids=$(pgrep -f worker.py); printf 'pid:%s\\n' $pids | grep -vx "$$" | cut -d: -f2 | xargs kill"""),
    ('allow', "bash /dev/null <<'EOF'\npkill -f worker.py\nEOF"),
    ('deny', "bash -s <<'EOF'\npkill -f worker.py\nEOF"),
    ('allow', """pkill() { printf '%s\\n' "$@"; }; pkill -f worker.py"""),
    ('deny', """pkill() { printf '%s\\n' "$@"; }; command pkill -f worker.py"""),
    ('warn', 'kill() { echo "would kill $*"; }; kill $(pgrep -f worker.py)'),
    # review round 19 (PR #3)
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -p 1234 -o args= | grep -q '^python3' && kill "$p"; done"""),
    ('deny', """for p in $(pgrep -f worker.py); do ps -p "$p" -C python3 -o args= | grep -q '^python3' && kill "$p"; done"""),
    ('allow', """for p in $(pgrep -f worker.py); do ps -o args= -p "$p" | grep -q '^python3' && kill "$p"; done"""),
    ('deny', 'pids=$(pgrep -f worker.py); cleanup() { kill "$@"; }; cleanup $pids'),
    ('warn', 'pids=$(pgrep -f worker.py); show() { echo "$@"; }; show $pids'),
    ('warn', 'pids=$(pgrep -f worker.py); stop() { kill "$1"; }; stop 1234 "$pids"'),
    ('deny', """pids=$(pgrep -f worker.py); bash -c 'kill "$@"' _ $pids"""),
    # review round 20 (PR #3)
    ('deny', "ps -eo pid=,args= | grep -n worker.py | grep -v '^[[:space:]]*[0-9]* /bin/bash' | cut -d: -f2- | awk '{print $1}' | xargs kill"),
    ('deny', "pgrep -f worker.py | xargs -P 4 -I{} sh -c 'kill {}'"),
    ('deny', "pgrep -f worker.py | xargs -rP4 -I {} sh -c 'kill {}'"),
    ('warn', "pgrep -f worker.py | xargs -P 4 -I{} sh -c 'echo {}'"),
    # review round 21 (PR #3)
    ('deny', 'pkill() { echo dry-run; }; env pkill -f worker.py'),
    ('deny', 'pkill() { echo dry-run; }; sudo pkill -f worker.py'),
    ('deny', 'pkill -f worker.py; pkill() { echo dry-run; }'),
    ('allow', 'cleanup; cleanup() { pkill -f worker.py; }'),
    ('deny', "ps -eo pid=,args= | awk '/worker.py/ && !/bash\\b/ {print $1}' | xargs kill"),
    ('deny', "ps -eo args=,pid= | awk '/bash/ && $NF ~ /^[0-9]+$/ {print $NF}' | xargs kill"),
    # review round 22 (PR #3)
    ('deny', 'cleanup() { pkill -f "$1"; }; cleanup worker.py'),
    ('allow', 'cleanup() { pkill -f "$1"; }; cleanup "[w]orker.py"'),
    ('allow', 'pgrep -f worker.py | kill 1234'),
    ('deny', "ps -eo user=,pid=,args= | grep '^deploy ' | grep worker.py | awk '{print $2}' | xargs kill"),
    ('allow', "ps -eo pid=,args= | grep '^ *[0-9]* python3' | awk '{print $1}' | xargs kill"),
    ('allow', "ps aux | grep '[m]yserver' | awk '{print $2}' | xargs kill"),
    # review round 23 (PR #3)
    ('deny', """bash -c 'pkill -f "$1"; echo done' _ worker.py"""),
    ('allow', """bash -c 'pkill -f "$1"; echo done' _ '[w]orker.py'"""),
    ('allow', "ps -eo pid=,args= | grep worker.py /dev/null | awk '{print $1}' | xargs -r kill"),
    ('allow', "ps -eo pid=,args= | grep worker.py < /dev/null | awk '{print $1}' | xargs -r kill"),
    ('allow', "bash -n -c 'pkill -f worker.py'"),
    ('allow', "bash -n <<'EOF'\npkill -f worker.py\nEOF"),
    ('deny', "bash -c 'pkill -f worker.py; echo'"),
    # review round 24 (PR #3)
    ('deny', "(pkill() { :; }); pkill -f worker.py"),
    ('allow', "(pkill() { :; }; pkill -f worker.py)"),
    ('warn', """pids=$(pgrep -f worker.py); printf '%s\\n' "$pids" | cat /dev/null | xargs -r kill"""),   # stored, not killed
    ('deny', "ps -eo pid=,args= | grep -P '(?i)worker.py' | awk '{print $1}' | xargs -r kill"),
    ('deny', """PAT="^python worker.py$"; env PAT=worker.py bash -c 'pkill -f "$PAT"; :'"""),
    ('deny', """PAT=worker.py bash -c 'pkill -f "$PAT"; :'"""),
    # from Claude Code transcripts (sanitized): shells that killed themselves, and safe forms
    ('deny', "pkill -9 -f scan_schema 2>/dev/null; echo stopped"),
    ('deny', 'pkill -f "until ! pgrep" ; true'),
    ('deny', 'pgrep -f "http.server 4335" | xargs -r kill; pgrep -af "4335" | grep -v pgrep | head -3; echo done'),
    ('deny', "pgrep -f 'catchup.sh 900' | while read p; do kill \"$p\" 2>/dev/null; done; sleep 3; "
             "echo \"old loop: $(pgrep -f 'catchup.sh 900' | wc -l) remaining\""),
    ('deny', 'sleep 2; P=$(pgrep -f "watch.sh org/repo 299 --wait" | head -1); if [ -n "$P" ]; then kill -9 "$P"; fi'),
    ('deny', "timeout 100 ssh mac-host 'pkill -f idb_companion; pkill -f \"idb.*daemon\"; sleep 1'"),
    ('allow', "for p in $(pgrep -f 'tmux list.panes -a -F' 2>/dev/null); do [ \"$p\" != \"$$\" ] && kill \"$p\" 2>/dev/null; done"),
    ('allow', "pkill -TERM -P 1000001; kill -9 1000001; sleep 1; ps -p 1000001 -o pid= || echo gone"),
    ('allow', "ssh host 'docker exec -i app-1 pkill -f bf.py; sleep 2; docker top app-1 -o pid,cmd'"),
    ('allow', "kill 1000001 2>/dev/null; sleep 2; pkill -f \"git-upload-pack 'org/repo.git'\" 2>/dev/null; echo killed"),
    ('warn', "ps -eo pid,args | grep -F 'while :; do :; done' | grep -v grep | awk '{print $1}' | xargs -r kill; "
             "sleep 1; ps -eo args | grep -cF 'while :; do :; done'"),
    ('deny', 'O=/tmp/task.output; while pgrep -f "codex exec -s read-only" >/dev/null; do sleep 10; done; tail -80 $O'),
    ('allow', 'ps -eo pid,etime,args | grep -E "claude .*(-p|--print)" | grep -v grep | wc -l'),
    # today's three commands: killed itself twice, then a safe check
    ('deny', "ssh -o BatchMode=yes root@hypervisor 'qm guest exec 101 --timeout 90 -- sh -c \"\n"
             "p=2322150\n"
             "if ! tr \\\"\\\\0\\\" \\\" \\\" < /proc/\\$p/cmdline 2>/dev/null | grep -q worker.py; then echo gone; exit 1; fi\n"
             "kids=\\$(pgrep -P \\$p | tr \\\"\\\\n\\\" \\\" \\\"); echo killing \\$p and: \\$kids\n"
             "kill -TERM \\$kids \\$p\n"
             "for i in 1 2 3 4 5; do sleep 2; left=\\$(pgrep -f scripts/worker.py | tr \\\"\\\\n\\\" \\\" \\\"); "
             "[ -z \\\"\\$left\\\" ] && break; done\n"
             "if [ -n \\\"\\$left\\\" ]; then echo still alive: \\$left; kill -KILL \\$left; sleep 3; fi\n"
             "echo remaining: \\$(pgrep -f scripts/worker.py | wc -l)\n\"'"),
    ('deny', "ssh -o BatchMode=yes root@hypervisor 'qm guest exec 101 --timeout 90 -- sh -c \"\n"
             "p=2454803\n"
             "args=\\$(tr \\\"\\\\0\\\" \\\" \\\" < /proc/\\$p/cmdline 2>/dev/null); echo parent: \\$args\n"
             "case \\\"\\$args\\\" in *worker.py*) ;; *) echo not the worker, abort; exit 1;; esac\n"
             "kill -TERM \\$(pgrep -P \\$p) \\$p\n"
             "sleep 4\n"
             "left=\\$(ps -eo pid=,args= | grep [w]orker.py | awk \\\"{print \\\\\\$1}\\\" | tr \\\"\\\\n\\\" \\\" \\\"); "
             "[ -n \\\"\\$left\\\" ] && { echo KILL \\$left; kill -KILL \\$left; sleep 2; }\n"
             "echo remaining: \\$(ps -eo args | grep -c [w]orker.py)\n\"'"),
    ('allow', "ssh root@hypervisor 'qm guest exec 101 --timeout 60 -- sh -c \"echo procs: \\$(ps -eo args | grep -c "
              "\\\"worker.p[y]\\\"); free -m | head -3\"'"),
]


def self_test():
    import subprocess
    rc = 0
    for want, cmd in CASES:
        got = verdict(cmd)
        if got == want:
            print('ok   %-5s %s' % (want, short(cmd, 90)))
        else:
            rc = 1
            print('FAIL want %s got %s: %s' % (want, got, short(cmd, 90)))
    # hook mode end to end: JSON in, decision JSON out, exit 0, silence when allowed
    for cmd, want in (("pkill -f myserver", 'deny'), ("ls -la", None), ("echo $(pgrep -fc x)", 'warn')):
        p = subprocess.run([sys.executable, '-I', __file__], capture_output=True, text=True,
                           input=json.dumps({'tool_name': 'Bash', 'tool_input': {'command': cmd}}))
        out = json.loads(p.stdout)['hookSpecificOutput'] if p.stdout.strip() else None
        got = None if out is None else out.get('permissionDecision') or ('warn' if out.get('additionalContext') else '?')
        if p.returncode == 0 and got == want:
            print('ok   hook  %s -> %s' % (cmd, want))
        else:
            rc = 1
            print('FAIL hook  %s: rc=%s out=%r err=%r' % (cmd, p.returncode, p.stdout, p.stderr))
    p = subprocess.run([sys.executable, '-I', __file__], capture_output=True, text=True, input='not json')
    if p.returncode or p.stdout.strip():
        rc = 1
        print('FAIL hook  bad input must pass silently: rc=%s out=%r' % (p.returncode, p.stdout))
    else:
        print('ok   hook  bad input passes silently')
    print('self-test', 'FAILED' if rc else 'passed')
    return rc


def main():
    if sys.argv[1:] == ['--self-test']:
        sys.exit(self_test())
    if sys.argv[1:2] == ['--check']:
        cmd = ' '.join(sys.argv[2:]) if len(sys.argv) > 2 else sys.stdin.read()
        out = decide(cmd)
        print(json.dumps(out, indent=2, ensure_ascii=False) if out else 'allow')
        return
    try:
        data = json.load(sys.stdin)
        cmd = (data.get('tool_input') or {}).get('command')
        out = decide(cmd, data.get('tool_name') or 'Bash') if isinstance(cmd, str) else None
    except Exception:                                    # never block on our own failure
        return
    if out:
        print(json.dumps({'hookSpecificOutput': out}))


if __name__ == '__main__':
    main()
