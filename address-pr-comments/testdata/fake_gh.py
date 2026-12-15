#!/usr/bin/env python3
"""Offline stand-in for gh, used by `gh_rl.py --self-test` (through PR_REVIEW_GH).
FAKE_MODE picks the failure:
  primary  a primary rate limit       page502  a 502 whose page text mentions "rate limit"
  debug    a 502 after the HTTP exchanges in $FAKE_DEBUG, written to stderr only under
           GH_DEBUG=api — what gh.py has to strip back down to plain gh's stderr
  http     `gh api -i` for cget: CRLF headers, an ETag per URL (none with FAKE_NOETAG),
           p1 links to page p2, If-None-Match on the current ETag → 304; URL "fail" → 500.
           The body is data-<page>-<filter>, so entries per filter can be told apart.
"""
import os
import sys

E = os.environ.get
out, err = sys.stdout.buffer, sys.stderr.buffer
a = sys.argv[1:]
if a[:2] == ['api', 'rate_limit']:
    out.write((E('FAKE_RL', '') + '\n').encode()); sys.exit(0)
with open(E('FAKE_LOG'), 'a', encoding='utf-8', newline='\n') as f:
    f.write(' '.join(a) + '\n')
mode = E('FAKE_MODE', '')
if mode == 'primary':
    out.write(b'{"message":"API rate limit exceeded"}\n')
    err.write(b'gh: API rate limit exceeded for user ID 1. (HTTP 403)\n')
elif mode == 'page502':
    out.write(b'{"body":"we should handle the rate limit here"}\n')
    err.write(b'gh: HTTP 502: Bad Gateway\n')
elif mode == 'debug':
    out.write(sys.stdin.buffer.read()); out.write(b'{"ok":1}\n'); out.flush()
    if E('GH_DEBUG') == 'api':
        with open(E('FAKE_DEBUG'), encoding='utf-8') as f:   # LF, even from a CRLF checkout
            err.write(f.read().encode())
    err.write(b'gh: HTTP 502: Bad Gateway\n')
elif mode == 'http':
    inm = url = jq = ''
    it = iter(a[1:])   # after "api"
    for x in it:
        if x == '-i': pass
        elif x == '-H': v = next(it, ''); inm = v[len('If-None-Match: '):] if v.startswith('If-None-Match: ') else v
        elif x == '--jq': jq = next(it, '')
        else: url = x
    if url == 'fail':
        err.write(b'gh: Server Error (HTTP 500)\n'); sys.exit(1)
    page = url.rsplit('/', 1)[-1]
    et = '' if E('FAKE_NOETAG') else f'W/"e-{page}-{E("FAKE_VER") or 1}"'
    if et and inm == et:
        out.write(f'HTTP/2.0 304 Not Modified\r\nEtag: {et[2:]}\r\n\r\n'.encode())
        err.write(b'unexpected end of JSON input\n'); sys.exit(1)
    h = 'HTTP/2.0 200 OK\r\n' + (f'Etag: {et}\r\n' if et else '')
    if page == 'p1':
        h += 'Link: <https://api.github.com/p2>; rel="next", <https://api.github.com/p2>; rel="last"\r\n'
    out.write(f'{h}\r\ndata-{page}-{jq}\n'.encode()); sys.exit(0)
sys.exit(1)
