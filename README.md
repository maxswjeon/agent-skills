# agent-skills

Sangwan Jeon's own agent skills (the `SKILL.md` format Claude Code loads from `~/.claude/skills`).

| Skill | What it does |
|---|---|
| [address-pr-comments](address-pr-comments/) | One round of PR review: triage feedback and failing checks, fix, reply with the fix commit, resolve. `pr_state.py` is the review-state oracle, `pr_ops.py` does the mechanical steps, `gh_rl.py` handles GitHub rate limits, `gh.py` logs every GitHub request to SQLite (`gh-log.sql`). |
| [loop-pr-comments](loop-pr-comments/) | Repeats address-pr-comments until Codex or a human approves, with a judge agent every 5 review rounds. Needs address-pr-comments. |
| [cleanup-worktree](cleanup-worktree/) | Removes git worktrees and branches already merged into the integration branch, squash merges included. |

## Install

Clone into your skills directory, or symlink the skills you want:

```bash
git clone https://github.com/maxswjeon/agent-skills ~/.claude/skills
```

The PR skills need Python 3.10+ (standard library only) and an authenticated `gh`; they run on Linux, macOS and Windows. Their scripts have `--self-test`.

## Optional Linux hooks

[Memory limits for shell jobs](heavy-run/) use one Codex and Claude Code `PreToolUse`
hook for six job sizes, from 256 MiB to 24 GiB. The optional shared systemd
slice admits work by current usage and caps the group at 38 GiB.
Install them explicitly on each host.

## Adding a skill

`.gitignore` is an allow-list: add a `!/<skill>/` line for each new skill directory.
