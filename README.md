# agent-skills

Sangwan Jeon's own agent skills (the `SKILL.md` format Claude Code loads from `~/.claude/skills`).

| Skill | What it does |
|---|---|
| [address-pr-comments](address-pr-comments/) | One round of PR review: triage feedback and failing checks, fix, reply with the fix commit, resolve. `pr_state.py` is the review-state oracle, `pr_ops.py` does the mechanical steps, `gh_rl.py` handles GitHub rate limits, `gh.py` logs every GitHub request to SQLite (`gh-log.sql`). |
| [loop-pr-comments](loop-pr-comments/) | Repeats address-pr-comments until Codex or a human approves, with a judge agent every 5 review rounds. Needs address-pr-comments. |
| [cleanup-worktree](cleanup-worktree/) | Removes git worktrees and branches already merged into the integration branch, squash merges included. |

## Hooks

| Hook | What it does |
|---|---|
| [self_match_guard.py](hooks/self_match_guard.py) | `PreToolUse` for Bash and PowerShell. Blocks `pkill -f`, `kill $(pgrep -f ...)` and `ps ... \| grep ... \| xargs kill` when the pattern also matches the shell running the command (the Bash tool's wrapper, `sh -c`, the remote shell of `ssh`, `qm guest exec ... sh -c`), which makes the command kill itself. It also blocks `while`/`until` loops polling such a lookup, which never end. Follows `sh -c`, `ssh`, `sudo`, `docker`/`kubectl`/`qm` exec, `$(...)` and heredocs, and applies the lookup's own filters (`grep`, `awk`, `grep -v $$`, a per-PID `ps -p $p` check). It warns, without blocking, when such a lookup only feeds a count or a test. Python 3.8+, standard library only, `--self-test`. |

Register it in `settings.json` (in `~/.claude`, or the directory `CLAUDE_CONFIG_DIR` points at), with the path of your clone:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|PowerShell",
        "hooks": [{ "type": "command", "command": "python3 ~/.claude/skills/hooks/self_match_guard.py", "timeout": 10 }]
      }
    ]
  }
}
```

`python3 hooks/self_match_guard.py --check 'pkill -f worker.py'` shows the decision for one command.

## Install

Clone into your skills directory, or symlink the skills you want:

```bash
git clone https://github.com/maxswjeon/agent-skills ~/.claude/skills
```

The PR skills need Python 3.10+ (standard library only) and an authenticated `gh`; they run on Linux, macOS and Windows. Their scripts have `--self-test`.

## Adding a skill

`.gitignore` is an allow-list: add a `!/<skill>/` line for each new skill directory.
