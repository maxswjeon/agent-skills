# Memory limits for Codex and Claude Code

This optional hook asks Codex and Claude Code to retry a shell command in
the appropriate systemd scope. Each limit includes the job's children.

| Command | Concurrent jobs per user | Memory per job | Typical use |
| --- | ---: | ---: | --- |
| Direct | No extra limit | Existing agent scope | Small probes and focused tests |
| `micro-run` | 8 | 256 MiB | Short, in-memory standard library transformations |
| `small-run` | 4 | 1 GiB | Inline loops, local JSON transformations and single-file edits |
| `medium-run` | 4 | 4 GiB | Directory scans, multiple reads, SQLite and known bounded scripts |
| `large-run` | 3 | 8 GiB | Reviewed jobs with a known working set below 8 GiB |
| `xlarge-run` | 2 | 16 GiB | Reviewed jobs that need more than 8 GiB and fit in 16 GiB |
| `2xlarge-run` | 2 | 24 GiB | Unknown inputs, models, full builds and large test suites |

The table shows concurrency with the shared pool enabled. Each job keeps its
own limit and zero swap. The pool measures all jobs and their children through
`memory.current`. It starts reclaiming memory at **34 GiB** and enforces
**38 GiB** across sessions. Both a second 24 GiB job and four 4 GiB jobs
are possible when their actual memory use leaves enough space.

The launcher counts a request at its full limit for the first two seconds,
subtracting memory already charged to the pool. It charges a pending lock
in full until the new scope appears. It checks the 34 GiB threshold, keeps
4 GiB of host MemAvailable free, checks finite ancestor high and max limits
and pauses starts when the 10-second memory PSI `some` average reaches 5%.
If several jobs grow together, the kernel may terminate a job in the pool,
including one that started earlier. Check for partial writes before retrying.

Old scopes remain in place. Their full limits count against 38 GiB until
they exit. If a running scope's limit is lowered, the launcher credits the
difference only after systemd and the kernel agree on the active scope's
hard limit, swap is disabled and current usage fits. It checks again on
each admission. The next job with the same name uses its own profile.
In `--status`, `outside` shows reserved bytes in MiB for jobs outside the
pool and pending locks, while `nominal` shows the original profile total.
During migration a child slice named `-drain.slice` can share
the remainder using a verified runtime MemoryMax. The allocator never
lowers the child limit while populated. When no external jobs remain, new
scopes go straight into the pool. If the child cannot be verified, only
jobs fitting by nominal limits are eligible. If a caller would leave a
constrained slice, or the shared pool is unavailable, the inherited slice
uses the prior reservation policy with two medium slots and one 2xlarge
slot. A failed user manager inventory stops the launch.

`light-run` remains an alias for `small-run`, and `heavy-run` for
`2xlarge-run`. These pairs share the original `light-job` and `heavy-job`
scope names, locks and statistics. Each profile's first scope is unnumbered,
followed by `-2.scope`, `-3.scope` and so on up to its slot count.

## Install on a Linux host

Use a host with cgroup v2 memory controls, a working systemd user manager,
`systemd-run` with `--slice-inherit` and `--expand-environment=no`, `/usr/bin/flock`, and Python
3.10 or later at `/usr/bin/python3`. Review the scripts first. From this directory run

```sh
/usr/bin/python3 -I install.py --pool-parent app.slice
/usr/bin/python3 -I install.py --check
```

For a host with T3's shared agents slice, select `--pool-parent app-t3code-agents.slice`
on the first install instead. This installs one user unit named
`app-t3code-agents-heavy_run.slice` under the same aggregate agent limits.
The installer remembers this choice, reloads the user manager, starts the
unit and verifies the kernel settings. The wrapper starts it on demand after
a reboot. An initial installation without the option retains reservation
mode. Reinstall with the option to enable the pool. Keep the same parent
across all clients. Drain jobs before changing the parent or downgrading.

The installer copies the same wrapper to six names, two aliases and `auto-run`
in `~/.local/bin/`. The filename selects the scope or automatic routing. The allocator, guard and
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

Put the wrapper around the outer command once. The hook never executes input.
By default it denies a missing or undersized wrapper and gives a retry
instruction. Measured builds and tests can opt into automatic routing below.
Other requests get no decision.

```sh
"$HOME/.local/bin/micro-run" python -c 'import json; print(json.dumps([1,2]))'
"$HOME/.local/bin/small-run" python -m json.tool config.json
"$HOME/.local/bin/medium-run" python scan.py
"$HOME/.local/bin/large-run" python prepare.py
"$HOME/.local/bin/xlarge-run" python aggregate.py
"$HOME/.local/bin/2xlarge-run" uv run python batch.py
"$HOME/.local/bin/2xlarge-run" bash -o pipefail -c 'python make_data.py | python process.py'
```

The wrapper checks outstanding slot locks and running systemd scopes under
a short admission lock. It releases the admission lock before the job runs.
If admission is blocked, it releases the locks and rechecks for up to ten
seconds. Smaller requests may start during that time. Set
`HEAVY_RUN_WAIT_SECONDS` to an integer from 0 to 60 to adjust the wait.

When two 24 GiB jobs overlap, the second admission must be at least five
seconds after the first. This applies to `2xlarge-run`, `heavy-run` and
`auto-run` when it selects that profile. A finished job leaves no cooldown.
The delay uses the existing wait budget. Capacity and pressure checks still
take priority at each retry. `--status` shows the effective interval.
To tune it, put an integer from 2 to 5 in the owner-only regular file
`~/.config/heavy-run/2xlarge-start-seconds` (mode 0600). Missing or invalid
settings use five seconds. Changes apply to new requests only.

On timeout the wrapper prints the reason and exits with status 75.
A child program can also return 75, so
check the diagnostic before retrying. If the sandbox denies user bus access, request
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

## Registered Python services

For a reviewed service with a stable working set, add a `commands` array
beside `projects` in the private `~/.config/heavy-run/jobs.json`. A service
uses a fixed profile and does not train the build and test history.

```json
{
  "cwd": "/home/user/project/review",
  "executable": "/home/user/project/.venv/bin/python",
  "argv": ["-Bu", "server.py"],
  "runner": "small-run",
  "replace_wrapper": "medium-run",
  "sha256": {"server.py": "<sha256 of the reviewed file>"},
  "requires": []
}
```

Use the canonical directory and interpreter path, including the virtual
environment name. Each set of interpreter flags needs its own rule.
The script must be the last argument and its hash must match. A different
script, path or argument list returns to the usual `auto-run` policy.
Use an explicit path to Python. Both hooks can rewrite a simple foreground
launch. For background jobs write `nohup auto-run ../.venv/bin/python -Bu server.py >server.log 2>&1 &`.
The optional `replace_wrapper` field migrates an existing `medium-run` launch
only on an exact match. Other explicit wrappers retain their normal limits.

## Automatic profiles for measured builds and tests

Use `auto-run` from a checkout root. It looks up the actual directory and
argument list at launch. It reserves the same slots and memory budget as
an explicit wrapper. Unmatched jobs use `2xlarge-run`. Preview the decision
without reserving a slot or running the command with `--resolve`.

```sh
auto-run --resolve pnpm --filter @example/ui test --maxWorkers=2
auto-run --explain pnpm --filter @example/ui test --maxWorkers=2
auto-run pnpm --filter @example/ui test --maxWorkers=2
```

Store measurements privately in `~/.config/heavy-run/jobs.json`. The file
must be owned by the user and have no group or other write bits. The
installer leaves it alone. Replace the example digest with the output of
`sha256sum` for the measured manifest. Include lockfiles, workspace configuration
and relevant package manifests in `sha256`. Use `requires` for additional
nonempty files that must exist, such as generated sources.

```json
{
  "version": 1,
  "projects": [{
    "root": "/home/user/projects/example",
    "learn": {
      "pnpm": ["package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "packages/*/package.json"]
    },
    "jobs": [{
      "argv": ["pnpm", "--filter", "@example/ui", "test", "--maxWorkers=2"],
      "runner": "medium-run",
      "sha256": {"packages/ui/package.json": "<sha256>"},
      "requires": []
    }]
  }]
}
```

Use canonical absolute Git roots. Linked worktrees qualify when their Git
metadata points back to the same root and the manifests match. Each job
must pin at least one file. The policy is limited to 256 KiB, each job to
16 local regular files of up to 2 MiB each. A changed digest invalidates
the baseline. Missing prerequisites prevent a match. Choose `medium-run`,
`large-run` or `xlarge-run` with
room for child processes and cache. Recheck peaks as code and tools change.
Only configured files are checked. Source changes, the environment and
the installed dependencies can still affect memory use.

For a single matching pnpm, Cargo or Python job the hook adds `auto-run`
before the command. A literal `cd /absolute/path &&` may precede it. Quote
marks around literal arguments are fine. A measured `python -m pytest`
also accepts the checkout's executable `.venv/bin/python`. Worker counts
and other arguments are preserved. Extra flags have separate histories.
Redirection, pipelines and other compound commands receive ordinary checks. Explicit wrappers
at or above the measured size stay in place.

[Codex](https://developers.openai.com/codex/hooks/) requires an `allow`
decision with the changed input for a PreToolUse rewrite. The hook leaves
sandbox settings and approval requests alone.
[Claude Code](https://code.claude.com/docs/en/hooks#pretooluse-decision-control)
receives the changed input without an approval decision. Command-based
permission rules can see the wrapper as the executable. In Claude auto
mode or when client metadata is ambiguous, the hook requires a wrapped
retry. Use `auto-run` on the first call to avoid a retry.

### Learn from local runs

The optional `learn` object enables recording per checkout family. Use
`pnpm` for build and test scripts, `cargo` for Cargo build and test, and
`pytest` for pytest, including `python -m pytest`, `uv run pytest`,
`uv run -m pytest` and the checkout's executable `.venv/bin/pytest` or
`.venv/bin/python -m pytest`. Both relative and absolute venv paths work.
Enable `unittest` separately for Python's `-m unittest discover`. Single
test names stay direct. Quote a discovery pattern like `-p 'test_*.py'`
or `-p 'test*.py'` so the shell passes the literal pattern. For example,
a standard-library suite can use `"learn": {"unittest": ["suite/test_main.py"]}`.
Use an empty `jobs` array to start without any manually measured baselines.
Each family lists its manifests and lockfiles relative to the root. For
Cargo include `Cargo.toml`, `Cargo.lock` and any member manifests. For
pytest include `pyproject.toml` and the dependency lockfile. The single
directory wildcard in `packages/*/package.json` scans one level. Inputs
are bounded to 32 patterns, 128 entries per directory, 128 files, 2 MiB
per file and 8 MiB total. Keep these on local storage.

The history key hashes the verified repository root, exact arguments,
manifest contents and selected environment settings affecting workers or
runtime memory. Linked worktrees can share matching measurements. Changing
the command or fingerprint starts a new sample series. A matching manual
profile remains the starting size and minimum. Ordinary source changes,
cache state and untracked inputs may still change actual memory use.

* New jobs in a registered learning family start at 8 GiB. Use 4 GiB for a
  single named pnpm package build, its tests with one worker or `--runInBand`,
  a single Cargo package with `-j 1` or `-j 2`, and plain pytest with optional
  verbosity or fail-fast flags and no worker or addopts environment overrides.
  Extra options generally start at 8 GiB. An exact command with changed
  manifests keeps any larger configured starting size. Available slots never
  lower the selected limit. Unregistered jobs still default to 24 GiB.
* Three successful measurements allow a smaller profile. Use the highest
  successful peak from the last 30 days, reserving 25 percent headroom
  where possible. Peaks up to 3, 6 and 12 GiB select 4, 8 and 16 GiB
  respectively. Larger peaks select 24 GiB. Growth takes effect immediately.
* An ordinary test or build failure is recorded without changing the
  recommendation. It contributes no peak and preserves previous successes.
  Cancelled or otherwise incomplete observations with a final record are
  also neutral. A cgroup limit hit or OOM raises the next recommendation
  one tier above the affected limit, capped at 24 GiB. Three subsequent
  successes clear that increase. The launcher never retries a command.
* `auto-run` and explicit wrappers from 4 GiB upward record eligible jobs.
  Manually selected profiles keep their limits. The observer runs inside
  the scope, starts the command once and reads `memory.peak` and
  `memory.events` after it exits. A surviving subprocess makes the sample
  incomplete. If the observer disappears without a final record, a whole-scope
  OOM is possible. Apply the same one-tier increase and report `observer_lost`
  when it determines the limit. Live peers are ignored.
* `--explain` reports the recommendation, its reason, the initial profile,
  sample counts, highest successful peak in bytes and last outcome. The
  `successes_since_pressure` count tracks progress toward downsizing even
  when an ordinary failure interrupts `consecutive_successes`. When learning is
  off, `reason` distinguishes an unsupported command, unregistered checkout,
  disabled family, fixed service, missing executable, invalid inputs and
  policy or history errors. No job runs.
* `auto-run --history` reports the last 30 days of recorded outcomes across
  jobs. A missing database is normal before the first eligible launch.
  Unfinished rows include active observers. An unavailable database reports
  an error instead of zero samples. Write failures emit a warning without
  changing the child exit status. `--stats` remains a separate systemd
  journal summary covering all profiles.
* In each session audit window, `admissions.learning_admitted` and
  `admissions.learning_denied` group launcher decisions by eligibility.
  Earlier events are marked `unknown`. Compare admitted `eligible` jobs with
  `learning.runs` by start time. Admission precedes systemd startup and the
  observer's first write, so these counts can differ across a time boundary.

The private SQLite file `~/.local/state/heavy-run/usage.sqlite3` stores
only a digest, profile, timestamps, peak, exit status and outcome. Pending
rows include the observer's process and scope identity. When a sandbox
hides host PIDs, the same shared scope can still identify a running peer.
Reusing a slot name does not count as the same scope. No command text, paths,
environment values or output are stored in this database. New runs prune
records older than 30 days and keep at most 10,000 rows. Remove `learn`
from a project to disable its recording and use its manual profiles only.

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

Other short in-memory operations up to 4,096 source characters can use
`micro-run`. Ordinary loops, single-file operations and longer inline Python
up to 32,768 characters normally use `small-run`. Standard library directory
scans, repeated file reads, archive work and SQLite queries typically use
`medium-run`. Use `2xlarge-run` for large or unknown inputs, unbounded standard
input, dynamic execution, data libraries and model loading. Python script
files default to `2xlarge-run`. For a reviewed Python file with a known
working set, explicitly invoke `medium-run`, `large-run` or `xlarge-run`
followed by `python script.py`. The hook cannot inspect its contents.
Keep headroom for child processes and file cache. Use the largest profile
when uncertain. Use `auto-run` for standalone builds and suites. It defaults
to `2xlarge-run` outside the registered projects and job families.
The hook checks smaller wrappers for recognizable larger tasks.
The model chooses the wrapper up front. The hook can request a corrected
command if it misses one.

## Inspect resource usage

```sh
"$HOME/.local/bin/small-run" --profiles
"$HOME/.local/bin/small-run" --status
"$HOME/.local/bin/small-run" --stats
"$HOME/.local/bin/2xlarge-run" --stats --since "30 days ago"
```

Every wrapper lists the same profiles with `--profiles`. Use `--status` to
check the shared slice, current and pending memory, external reservations
and usage, host and ancestor headroom, PSI and busy units. The output
identifies fallback mode when necessary and shows pool high and OOM kill
counters when available. The private user runtime directory holds
`heavy-run/admissions.jsonl` with the time, profile, admission result,
total admission time (`wait_ms`), retry count, time spent sleeping between
checks (`sleep_ms`), first blocking reason and slice or refusal reason.
For 24 GiB jobs, `spacing_sleep_ms` is the part of `sleep_ms` spent waiting
solely for start spacing. The audit's `by_profile.2xlarge.spacing.seconds`
counts requests by configured interval. It excludes older entries without
these fields. `admitted_after_wait` and `denied_after_wait` count outcomes
after a spacing delay. Only `reasons.spacing` counts final spacing refusals.
Older entries have only total admission time. The log resets at 1 MiB and
omits command arguments. An admission precedes command execution and
does not imply a successful launch. The `--stats` report
keeps the original unit keys and identifies the canonical command in each
`profile` field. It summarizes all slots by tier from the current user's systemd
journal. The default window is seven days. The helper requests only unit
names, invocation identifiers, results and peak memory, emits aggregate
counts and bytes, and writes no log files. Some invocations have no peak
record, especially short ones. A null peak means no samples. The OOM count
includes only explicit `oom-kill` results in available records. Missing
records and window boundaries can affect both counts.

## Local session audit

From the repository root, use timezone-aware ISO 8601 boundaries.

```sh
"$HOME/.local/bin/medium-run" /usr/bin/python3 -I heavy-run/audit_sessions.py \
  --since 2026-12-18T15:00:00Z --split 2026-12-18T18:00:00Z --until 2026-12-18T21:00:00Z
```

The read-only report groups completed shell outcomes by end time in
half-open intervals. It reads the T3 projection, Claude and Codex JSONL
sessions, and available copies under `/mnt/audit/claude`. Native tool IDs
deduplicate mirrors, with T3 taking precedence. Records without matching
IDs can appear separately. Provider hook blocks and launcher decisions
measure different stages. Keep them separate from command failures.
The one-second threshold includes inspection time. Use `exact_n` for the
coverage of retry and sleep metrics. Check the runtime log's first
timestamp, source coverage and error counters before comparing windows.
The current pool snapshot is sampled at report time. Session contents
remain local. The report prints aggregates and never executes logged commands.

## Test or remove

```sh
/usr/bin/python3 -m unittest discover -v
/usr/bin/python3 -I install.py --uninstall
```

Uninstall removes only the hook registrations. The wrappers, helpers and
private backups remain available.
