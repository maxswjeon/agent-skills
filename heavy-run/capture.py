"""Run one command inside a fresh cgroup and record its memory outcome."""
from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

CGROUP_ROOT = Path("/sys/fs/cgroup")
FORWARDED: tuple[int, ...] = tuple(map(int, (
    signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT,
)))


def history_module() -> ModuleType:
    # Isolated Python omits the script directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import history

    return history


def cgroup_path(unit: str, proc: Path = Path("/proc/self/cgroup")) -> Path:
    """Return our cgroup only when it is the expected systemd scope."""
    entries = [line.split(":", 2) for line in proc.read_text().splitlines()]
    paths = [parts[2] for parts in entries if len(parts) == 3 and parts[:2] == ["0", ""]]
    if len(paths) != 1 or not paths[0].startswith("/") or "/../" in paths[0] + "/":
        raise ValueError("expected one unified cgroup")
    path = CGROUP_ROOT / paths[0].lstrip("/")
    if path.name != unit or not path.is_dir():
        raise ValueError("unexpected cgroup scope")
    return path


def events(path: Path) -> dict[str, int]:
    result: dict[str, int] = {}
    for line in (path / "memory.events").read_text().splitlines():
        name, value = line.split()
        result[name] = int(value)
    if not {"max", "oom", "oom_kill"} <= result.keys():
        raise ValueError("missing memory events")
    return result


def safe_begin(module: ModuleType, key: str, runner: str, scope: Path) -> int | None:
    try:
        return module.begin(key, runner, scope)
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"capture: history begin failed ({type(error).__name__})", file=sys.stderr)
        return None


def safe_finish(
    module: ModuleType, row: int | None, peak: int | None, status: int, outcome: str,
) -> None:
    if row is None:
        return
    try:
        module.finish(row, peak, status, outcome)
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"capture: history finish failed ({type(error).__name__})", file=sys.stderr)


def outcome(
    before: dict[str, int], after: dict[str, int], status: int, complete: bool,
) -> str:
    if after["oom_kill"] > before["oom_kill"] or after["oom"] > before["oom"]:
        return "oom"
    if after["max"] > before["max"]:
        return "pressure"
    if not complete:
        return "incomplete"
    return "ok" if status == 0 else "failed"


def run(key: str, runner: str, unit: str, argv: list[str]) -> tuple[int, int | None]:
    """Return a shell status and an optional signal that main must reproduce."""
    if not argv:
        return 125, None
    try:
        path = cgroup_path(unit)
    except (OSError, ValueError):
        print("capture: expected systemd scope is unavailable", file=sys.stderr)
        return 125, None
    before: dict[str, int] | None = None
    try:
        before = events(path)
        # Reading the peak here proves the controller file is available.
        int((path / "memory.peak").read_text().strip())
    except (OSError, ValueError):
        pass

    module = history_module()
    row = safe_begin(module, key, runner, path)
    try:
        child = subprocess.Popen(argv)
    except FileNotFoundError:
        safe_finish(module, row, None, 127, "failed")
        print("capture: command was not found", file=sys.stderr)
        return 127, None
    except PermissionError:
        safe_finish(module, row, None, 126, "failed")
        print("capture: command is not executable", file=sys.stderr)
        return 126, None
    except OSError:
        safe_finish(module, row, None, 125, "failed")
        print("capture: command could not be started", file=sys.stderr)
        return 125, None

    received: list[int] = []
    previous: dict[int, Any] = {}

    def forward(signum: int, _frame: object) -> None:
        received.append(signum)
        sent: set[int] = set()
        try:
            for value in (path / "cgroup.procs").read_text().split():
                pid = int(value)
                if pid > 1 and pid != os.getpid():
                    try:
                        os.kill(pid, signum)
                        sent.add(pid)
                    except ProcessLookupError:
                        continue
        except (OSError, ValueError):
            pass
        try:
            if getattr(child, "pid", None) not in sent:
                child.send_signal(signum)
        except ProcessLookupError:
            pass

    try:
        for signum in FORWARDED:
            previous[signum] = signal.signal(signum, forward)
        status = child.wait()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)

    peak: int | None = None
    result = "incomplete"
    try:
        peak = int((path / "memory.peak").read_text().strip())
        after = events(path)
        remaining = {
            int(value) for value in (path / "cgroup.procs").read_text().split()
        } - {os.getpid()}
        if before is not None:
            result = outcome(before, after, status, not remaining and not received)
    except (OSError, ValueError):
        pass
    safe_finish(module, row, peak, status, result)

    killed_by = -status if status < 0 else None
    terminating = received[-1] if received else (
        killed_by if killed_by in FORWARDED else None
    )
    shell_status = 128 + killed_by if killed_by else status
    return (128 + terminating if terminating else shell_status), terminating


def main(args: list[str]) -> int:
    if len(args) < 4:
        return 125
    status, terminating = run(args[0], args[1], args[2], args[3:])
    if terminating:
        signal.signal(terminating, signal.SIG_DFL)
        os.kill(os.getpid(), terminating)
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
