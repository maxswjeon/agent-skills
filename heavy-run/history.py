"""Private, conservative memory history for eligible build and test jobs."""
from __future__ import annotations

import os
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

import admission
from run_profiles import PROFILES as ALL_PROFILES

DAY = 24 * 60 * 60
RETENTION = 30 * DAY
MAX_ROWS = 10_000
HEALTHY_RUNS = 3
PROFILES = {name: p.mib * 1024**2 for name, p in ALL_PROFILES.items() if p.mib >= 4096}
OUTCOMES = {"ok", "failed", "pressure", "oom", "incomplete"}
KEY = re.compile(r"[0-9a-f]{64}")


def _path() -> Path:
    return Path.home() / ".local/state/heavy-run/usage.sqlite3"


def _key(value: str) -> str:
    if not isinstance(value, str) or KEY.fullmatch(value) is None:
        raise ValueError("history key must be a lowercase SHA-256 digest")
    return value


def _runner(value: str | None, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if value not in PROFILES:
        raise ValueError("unknown memory profile")
    return value


def _check_private(path: Path, kind: int = stat.S_IFREG) -> None:
    meta = path.lstat()
    if stat.S_IFMT(meta.st_mode) != kind or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        raise OSError("memory history must be private")


def _write_connection() -> sqlite3.Connection:
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_private(path.parent, stat.S_IFDIR)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    _check_private(path)
    connection = sqlite3.connect(path, timeout=5, isolation_level=None)
    try:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_key TEXT NOT NULL,
                runner TEXT NOT NULL,
                started INTEGER NOT NULL,
                observer TEXT,
                finished INTEGER,
                peak INTEGER,
                status INTEGER,
                outcome TEXT
            ) STRICT
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS runs_job_started ON runs(job_key, started DESC, id DESC)"
        )
        return connection
    except Exception:
        connection.close()
        raise


def _read_connection() -> sqlite3.Connection | None:
    path = _path()
    if not path.exists():
        return None
    _check_private(path.parent, stat.S_IFDIR)
    _check_private(path)
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)


def activity(since: float, until: float) -> dict:
    """Count runs by start time without creating a database or returning job keys."""
    try:
        connection = _read_connection()
        if connection is None:
            return {"state": "missing", "runs": 0, "outcomes": {}}
        with closing(connection):
            counts = {}
            for outcome, count in connection.execute(
                "SELECT outcome, COUNT(*) FROM runs WHERE started >= ? AND started < ? GROUP BY outcome",
                (since, until),
            ):
                if outcome is not None and outcome not in OUTCOMES:
                    raise ValueError("unexpected outcome")
                counts[outcome or "unfinished"] = count
            return {"state": "available", "runs": sum(counts.values()), "outcomes": counts}
    except (OSError, ValueError, sqlite3.Error):
        return {"state": "unavailable", "runs": None, "outcomes": {}}


def _observer(pid: int) -> str | None:
    """Ignore live peers only. A reused PID must have the same proc inode and timestamp."""
    try:
        meta = Path(f"/proc/{pid}").stat()
        return f"{pid}:{meta.st_ino}:{meta.st_ctime_ns}"
    except OSError:
        return None


def _scope_id(scope: Path) -> str:
    meta = scope.stat()
    return f"{scope.name}:{meta.st_dev}:{meta.st_ino}:{meta.st_ctime_ns}"


def _running(owner: str, runner: str) -> bool:
    process, _, scope = owner.partition("|")
    if _observer(int(process.partition(":")[0])) == process:
        return True
    # A sandbox can hide the observer's host PID while exposing the shared
    # cgroup tree. A recycled slot name alone cannot establish liveness.
    unit = scope.partition(":")[0]
    if not scope or runner not in PROFILES or unit not in ALL_PROFILES[runner].units:
        return False
    try:
        pool = admission.pool_path(admission.CONFIG.read_text().strip())
        for parent in (pool, admission.bridge_path(pool)):
            path = parent / unit
            if path.is_dir() and _scope_id(path) == scope:
                return True
    except (OSError, ValueError):
        pass
    return False


def _prune(connection: sqlite3.Connection, now: int) -> None:
    connection.execute("DELETE FROM runs WHERE started < ?", (now - RETENTION,))
    connection.execute("""
        DELETE FROM runs WHERE id IN (
            SELECT id FROM runs ORDER BY started DESC, id DESC LIMIT -1 OFFSET ?
        )
    """, (MAX_ROWS,))


def begin(key: str, runner: str, scope: Path | None = None) -> int:
    """Commit a pending record before an eligible command starts."""
    key = _key(key)
    runner = str(_runner(runner))
    now = int(time.time())
    owner = _observer(os.getpid())
    if owner and scope and scope.name in ALL_PROFILES[runner].units:
        owner += "|" + _scope_id(scope)
    with closing(_write_connection()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            "INSERT INTO runs(job_key, runner, started, observer) VALUES (?, ?, ?, ?)",
            (key, runner, now, owner),
        )
        _prune(connection, now)
        row = cursor.lastrowid
        if not isinstance(row, int):
            raise sqlite3.DatabaseError("missing history row id")
        connection.commit()
        return row


def finish(row: int, peak: int | None, status: int, outcome: str) -> None:
    """Complete one pending record without changing any other invocation."""
    if not isinstance(row, int) or isinstance(row, bool) or row <= 0:
        raise ValueError("invalid history row")
    if peak is not None and (not isinstance(peak, int) or isinstance(peak, bool) or not 0 < peak < 2**63):
        raise ValueError("invalid memory peak")
    if not isinstance(status, int) or isinstance(status, bool):
        raise TypeError("invalid exit status")
    if outcome not in OUTCOMES:
        raise ValueError("invalid outcome")
    if outcome == "ok" and (status != 0 or peak is None):
        raise ValueError("a healthy run needs status 0 and a memory peak")
    now = int(time.time())
    with closing(_write_connection()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute("""
            UPDATE runs SET finished = ?, peak = ?, status = ?, outcome = ?, observer = NULL
            WHERE id = ? AND finished IS NULL
        """, (now, peak, status, outcome, row))
        if cursor.rowcount != 1:
            raise ValueError("history row is missing or already finished")
        connection.commit()


def _rows(key: str) -> list[tuple[str, int | None, int | None, str | None]]:
    connection = _read_connection()
    if connection is None:
        return []
    try:
        cutoff = int(time.time()) - RETENTION
        rows = connection.execute("""
            SELECT runner, peak, status, outcome, observer FROM runs
            WHERE job_key = ? AND started >= ?
            ORDER BY coalesce(finished, started) DESC, id DESC
        """, (key, cutoff))
        return [(runner, peak, status, outcome) for runner, peak, status, outcome, owner in rows
                if not owner or not _running(owner, runner)]
    finally:
        connection.close()


def summary(key: str, baseline: str | None, initial: str = "large-run") -> dict[str, int | str | None]:
    """Return the selected limit and the evidence used to choose it."""
    baseline = _runner(baseline, optional=True)
    initial = baseline or str(_runner(initial))
    rows = _rows(_key(key))
    rank = list(PROFILES)
    peak = None
    successes = consecutive = 0
    since_pressure = None
    raised = cause = None
    # Newest first. Failures and cancelled observations are neutral. A lost
    # observer can mean the entire scope was killed by OOMPolicy=kill.
    for index, (used, sample, status, outcome) in enumerate(rows):
        if outcome == "ok" and status == 0 and sample is not None:
            peak = max(peak or 0, sample)
            successes += 1
            if index == consecutive:
                consecutive += 1
        elif outcome in ("pressure", "oom", None):
            if since_pressure is None:
                since_pressure = successes
            if successes < HEALTHY_RUNS:
                next_tier = rank[min(rank.index(used) + 1, len(rank) - 1)]
                if raised is None or PROFILES[next_tier] > PROFILES[raised]:
                    raised = next_tier
                    cause = outcome or "observer_lost"

    if since_pressure is None:
        since_pressure = successes
    runner, reason = initial, "baseline" if baseline else "initial"
    if not baseline and since_pressure >= HEALTHY_RUNS:
        runner, reason = "medium-run", "learned"
    if peak is not None:
        required = next(
            (name for name, capacity in PROFILES.items() if peak <= capacity * 3 // 4),
            "2xlarge-run",
        )
        if PROFILES[required] > PROFILES[runner]:
            runner, reason = required, "peak"
    if raised and PROFILES[raised] >= PROFILES[runner]:
        runner, reason = raised, str(cause)
    return {
        "runner": runner,
        "baseline": baseline,
        "initial": initial,
        "reason": reason,
        "samples": len(rows),
        "successes": successes,
        "consecutive_successes": consecutive,
        "successes_since_pressure": since_pressure,
        "peak_bytes": peak,
        "last_outcome": (rows[0][3] or "incomplete") if rows else None,
    }


def recommend(key: str, baseline: str | None) -> str:
    """Choose a profile without creating or modifying the history database."""
    return str(summary(key, baseline)["runner"])
