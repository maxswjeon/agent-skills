# heavy-run and light-run

This optional hook asks Codex and Claude Code to retry a shell command in
the appropriate systemd scope. Each limit includes the job's children.

| Command | Scope | Memory | Swap | Typical use |
| --- | --- | ---: | ---: | --- |
| Direct | Existing agent scope | No additional limit | Unchanged | Small probes and focused tests |
| `light-run` | `light-job.scope` | 1 GiB | 0 | Routine inline Python, local JSON transformations and edits |
| `heavy-run` | `heavy-job.scope` | 24 GiB | 0 | Data libraries, unbounded streams, models, builds and test suites |

Each user can run one job of each size at once. Together their limits total
25 GiB. Neither scope reserves memory in advance.

## Install on a Linux host

Use a host with cgroup v2 memory controls, a working systemd user manager,
`systemd-run` with `--slice-inherit` and `--expand-environment=no`, and Python
3.10 or later at `/usr/bin/python3`. Review the scripts first. From this directory run

```sh
/usr/bin/python3 -I install.py
/usr/bin/python3 -I install.py --check
```

The installer copies the same wrapper to `~/.local/bin/heavy-run` and
`~/.local/bin/light-run`. The filename selects the scope. The guard and
accounting helper live in `~/.local/libexec/heavy-run/`. Reinstall after reviewing updates.
It adds one Bash matcher to the user's Codex `hooks.json` and Claude
`settings.json`, respecting `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. Add
`--claude-dir PATH` for each extra Claude profile and use the same options to
check or uninstall. The installer backs up replaced files privately under
`~/.local/state/heavy-run/`.

Start new sessions. In [Codex](https://developers.openai.com/codex/hooks/),
open `/hooks` and review and trust the new user PreToolUse command. In
[Claude Code](https://code.claude.com/docs/en/hooks), verify the command under
`/hooks`. The installer's check covers files and registration only.

## Behavior

A matching shell request receives a denial with a retry instruction. The hook
never executes input, rewrites commands, or grants permission. Other requests
get no decision. Put the wrapper around the outer command once.

```sh
"$HOME/.local/bin/light-run" python -m json.tool config.json
"$HOME/.local/bin/heavy-run" uv run python batch.py
"$HOME/.local/bin/heavy-run" bash -o pipefail -c 'python make_data.py | python process.py'
```

Wait if the scope is busy. If the sandbox denies user bus access, request
approval for the wrapped command. Check for partial writes after OOM before
retrying. Reduce parallelism or batch size where possible. A failed job is
never replayed automatically. Keep the wrapper around the entire pipeline,
using the larger scope when any stage needs it. Avoid nesting wrappers.

The hook recognizes common Python scripts, unbounded inline code, model runners,
builds and full test runs. Version and small metadata probes and focused tests
usually pass. Unknown Python scripts are treated as jobs. Detection uses shell
syntax and command names. It cannot estimate real memory use, expand aliases,
inspect arbitrary scripts or cover every shell construct. Commands outside the
agents' Bash tool are outside its scope.

## Small inline Python tasks

Prefer Codex `apply_patch` or Claude `Edit` for routine edits. For `python -c`
and Python here-docs, the hook parses a limited subset of Python without
running it. A quoted here-doc delimiter keeps dollar signs and backticks in
replacement strings literal.

- Common path, file metadata and version checks can run directly.
- A single `read(n)` or `readline(n)` can sample up to 4,096 characters in
  text mode or 4,096 bytes in binary mode. The count must be a known integer.
  A slice after an unrestricted read requires a verified small file.
- Simple JSON key lookups, length checks, text previews, literal replacements
  and bounded slice edits can read a local regular file once. Edits must write
  it back to the same path once. The file must be at most 256 KiB.
  Each replacement's worst-case result must fit in 4,194,304 characters,
  assuming the largest permitted input. The parser accepts at most 8,192
  source characters and 48 top-level statements for these exceptions.

The edit requires an absolute working directory from the hook event and a
fixed path. The hook checks mount types and file metadata without reading
the file. It skips the exception for symlinks, parent traversal, unknown
mounts, special files and ambiguous directory changes. A leading
`cd /absolute/path &&` can establish the directory for the next command.
Later commands in the request still get checked. A file may change between
the check and execution. Only jobs inside the scope get the memory limit.

Other ordinary inline Python snippets up to 32,768 characters use `light-run`.
Use `heavy-run` for large inputs, file batches, Python scripts, unbounded
standard input, dynamic execution, data libraries and model loading. The
hook checks the contents of a `light-run` command for recognized heavy work.
The model chooses the wrapper up front. The hook can request a corrected
command if it misses one.

## Inspect resource usage

```sh
"$HOME/.local/bin/light-run" --stats
"$HOME/.local/bin/heavy-run" --stats --since "30 days ago"
```

Both commands summarize the two scopes from the current user's systemd
journal. The default window is seven days. The helper requests only unit
names, invocation identifiers, results and peak memory, emits aggregate
counts and bytes, and writes no log files. Some invocations have no peak
record, especially short ones. A null peak means no samples. The OOM count
includes only explicit `oom-kill` results in available records. Missing
records and window boundaries can affect both counts.

## Test or remove

```sh
/usr/bin/python3 -m unittest -v test_guard.py test_inline.py test_light.py test_install.py test_wrapper.py
/usr/bin/python3 -I install.py --uninstall
```

Uninstall removes only the hook registrations. The wrappers, helpers and
private backups remain available.
