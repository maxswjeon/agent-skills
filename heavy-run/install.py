"""Install the shared run wrappers and PreToolUse guard for Codex and Claude."""
import argparse
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import admission

COMMAND = '/usr/bin/python3 -I "$HOME/.local/libexec/heavy-run/guard.py"'
HOOK = {"type": "command", "command": COMMAND, "timeout": 5}
GROUP = {"matcher": "Bash", "hooks": [HOOK]}
RUNNERS = (
    "auto-run",
    "micro-run",
    "small-run",
    "medium-run",
    "large-run",
    "xlarge-run",
    "2xlarge-run",
    "light-run",
    "heavy-run",
)


def merge(document: dict, uninstall: bool) -> bool:
    """Keep unrelated hooks in order. Leave a correct registration in place."""
    hooks = document.get("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(hooks.get("PreToolUse", []), list):
        raise TypeError("expected an object with an optional hooks.PreToolUse array")
    groups = hooks.get("PreToolUse", [])
    new = []
    found = False
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            raise TypeError("invalid PreToolUse group")
        if group.get("matcher") != "Bash":
            new.append(group)
            continue
        keep = [h for h in group["hooks"] if not (
            isinstance(h, dict) and h.get("type") == "command" and h.get("command") == COMMAND
        )]
        if keep == group["hooks"]:
            new.append(group)
        else:
            if keep:
                new.append({**group, "hooks": keep})
            if not found and not uninstall:
                new.append(GROUP)
                found = True
    if not found and not uninstall:
        new.append(GROUP)
    if new == groups:
        return False
    document.setdefault("hooks", {})["PreToolUse"] = new
    return True


def replace(path: Path, data: bytes, mode: int, before: bytes | None, state: Path) -> None:
    """Back up the exact old bytes privately, then replace one file atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if (path.read_bytes() if path.exists() else None) != before:
        raise ValueError(f"{path} changed during installation, retry")
    if before is not None:
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        state.chmod(0o700)
        with tempfile.NamedTemporaryFile(
            prefix=f"{time.time_ns()}-{path.parent.name}-{path.name}-", dir=state, delete=False
        ) as backup:
            backup.write(before)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        temp.chmod(mode)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="verify files and registrations without writing")
    action.add_argument("--uninstall", action="store_true", help="remove only hook registrations")
    parser.add_argument("--claude-dir", action="append", type=Path, default=[], help="additional Claude config directory")
    parser.add_argument("--pool-parent", help="enable a single shared job slice under app.slice or a child")
    args = parser.parse_args()
    home = Path.home()
    source = Path(__file__).resolve().parent
    codex = Path(os.getenv("CODEX_HOME") or home / ".codex")
    claude = Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude")
    configs = [codex / "hooks.json", *(d / "settings.json" for d in (claude, *args.claude_dir))]
    targets = dict.fromkeys(p.expanduser().resolve() for p in configs)
    changes: list[tuple[Path, bytes, int, bytes | None]] = []
    try:
        pool = None
        if not args.uninstall:
            marker = home / ".local/libexec/heavy-run/pool-name"
            saved = marker.read_bytes() if marker.exists() else None
            if args.pool_parent or saved is not None:
                pool = (admission.pool_name(args.pool_parent) if args.pool_parent
                        else marker.read_text().strip())
                admission.pool_path(pool)
                if saved is not None and saved.decode().strip() != pool:
                    raise ValueError("drain the old pool and remove pool-name before changing its parent")
                unit = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "systemd/user" / pool
                old = unit.read_bytes() if unit.exists() else None
                if old is not None and old != admission.UNIT.encode():
                    raise ValueError(f"conflicting unit: {unit}")
                if not old:
                    changes.append((unit, admission.UNIT.encode(), 0o644, None))
                if saved is None:
                    changes.append((marker, (pool + "\n").encode(), 0o644, None))
            for name, dest, mode in (
                ("admission.py", ".local/libexec/heavy-run/admission.py", 0o644),
                ("history.py", ".local/libexec/heavy-run/history.py", 0o644),
                ("capture.py", ".local/libexec/heavy-run/capture.py", 0o644),
                ("measured_jobs.py", ".local/libexec/heavy-run/measured_jobs.py", 0o644),
                ("run_profiles.py", ".local/libexec/heavy-run/run_profiles.py", 0o644),
                *(("heavy-run", f".local/bin/{runner}", 0o755) for runner in RUNNERS),
                ("guard.py", ".local/libexec/heavy-run/guard.py", 0o644),
                ("stats.py", ".local/libexec/heavy-run/stats.py", 0o644),
            ):
                path = home / dest
                data = (source / name).read_bytes()
                previous = path.read_bytes() if path.exists() else None
                if previous != data or stat.S_IMODE(path.stat().st_mode) != mode:
                    changes.append((path, data, mode, previous))

        # Parse every profile before changing anything.
        for path in targets:
            previous = path.read_bytes() if path.exists() else None
            document = json.loads(previous) if previous is not None else {}
            if not isinstance(document, dict):
                raise TypeError(f"{path} must contain a JSON object")
            if merge(document, args.uninstall):
                mode = stat.S_IMODE(path.stat().st_mode) if previous is not None else 0o600
                data = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()
                changes.append((path, data, mode, previous))

        if args.check:
            for path, *_ in changes:
                print(f"Missing or different: {path}")
            if not changes:
                if pool:
                    admission.verify(admission.pool_path(pool))
                print(f"Verified files and {len(targets)} hook registrations. Check trust in /hooks.")
            return int(bool(changes))
        for change in changes:
            replace(*change, state=home / ".local/state/heavy-run")
        if pool:
            admission.control("daemon-reload")
            admission.control("start", pool)
            admission.verify(admission.pool_path(pool))
            print(f"Verified {pool}: high=34G max=38G swap=0")
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        print(f"heavy-run: {error}")
        return 2
    print(f"Updated {len(changes)} path(s).")
    if not args.uninstall:
        print("Start new sessions. Review and trust the user hook in Codex /hooks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
