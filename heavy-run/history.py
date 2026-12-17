"""Private, conservative memory history for eligible build and test jobs."""
from __future__ import annotations

import os
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path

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


def _observer(pid: int) -> str | None:
    """Ignore live peers only. A reused PID must have the same proc inode and timestamp."""
    try:
        meta = Path(f"/proc/{pid}").stat()
        return f"{pid}:{meta.st_ino}:{meta.st_ctime_ns}"
    except OSError:
        return None


def _prune(connection: sqlite3.Connection, now: int) -> None:
    connection.execute("DELETE FROM runs WHERE started < ?", (now - RETENTION,))
    connection.execute("""
        DELETE FROM runs WHERE id IN (
            SELECT id FROM runs ORDER BY started DESC, id DESC LIMIT -1 OFFSET ?
        )
    """, (MAX_ROWS,))


def begin(key: str, runner: str) -> int:
    """Commit a pending record before an eligible command starts."""
    key = _key(key)
    runner = str(_runner(runner))
    now = int(time.time())
    with closing(_write_connection()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute(
            "INSERT INTO runs(job_key, runner, started, observer) VALUES (?, ?, ?, ?)",
            (key, runner, now, _observer(os.getpid())),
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


def _rows(key: str) -> list[tuple[int, int | None, int | None, str | None]]:
    connection = _read_connection()
    if connection is None:
        return []
    try:
        cutoff = int(time.time()) - RETENTION
        rows = connection.execute("""
            SELECT started, peak, status, outcome, observer FROM runs
            WHERE job_key = ? AND started >= ?
            ORDER BY coalesce(finished, started) DESC, id DESC
        """, (key, cutoff))
        return [(started, peak, status, outcome) for started, peak, status, outcome, owner in rows
                if not owner or _observer(int(owner.partition(":")[0])) != owner]
    finally:
        connection.close()


def _decision(key: str, baseline: str | None) -> dict[str, int | str | None]:
    key = _key(key)
    baseline = _runner(baseline, optional=True)
    rows = _rows(key)
    healthy_peaks = [
        peak for _, peak, status, outcome in rows
        if peak is not None and status == 0 and outcome == "ok"
    ]
    consecutive = 0
    for _, peak, status, outcome in rows:
        if peak is None or status != 0 or outcome != "ok":
            break
        consecutive += 1
    peak = max(healthy_peaks, default=None)
    required = "medium-run"
    if peak is not None:
        required = next(
            (name for name, capacity in PROFILES.items() if peak <= capacity * 3 // 4),
            "2xlarge-run",
        )
    rank = list(PROFILES)
    if baseline is not None and rank.index(required) < rank.index(baseline):
        required = baseline
    # A configured baseline applies immediately. New jobs and jobs recovering
    # from an unhealthy record need three uninterrupted healthy samples.
    barrier = consecutive < len(rows)
    if barrier and consecutive < HEALTHY_RUNS:
        runner = "2xlarge-run"
    elif baseline is not None:
        runner = required
    else:
        runner = required if consecutive >= HEALTHY_RUNS else "2xlarge-run"
    last = None
    if rows:
        last = rows[0][3] if rows[0][3] is not None else "incomplete"
    return {
        "runner": runner,
        "baseline": baseline,
        "samples": len(rows),
        "successes": len(healthy_peaks),
        "consecutive_successes": consecutive,
        "peak_bytes": peak,
        "last_outcome": last,
    }


def recommend(key: str, baseline: str | None) -> str:
    """Choose a profile without creating or modifying the history database."""
    return str(_decision(key, baseline)["runner"])


def summary(key: str, baseline: str | None) -> dict[str, int | str | None]:
    """Return bounded decision evidence without command text or paths."""
    return _decision(key, baseline)
