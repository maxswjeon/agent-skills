"""Conservative automatic-profile history tests using disposable homes."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import history

KEY = "a" * 64
OTHER = "b" * 64
GIB = 1024**3


class HistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = patch.dict(os.environ, HOME=str(self.home))
        environment.start()
        self.addCleanup(environment.stop)
        clock = patch("history.time.time", return_value=2_000_000_000)
        self.now = clock.start()
        self.addCleanup(clock.stop)

    def complete(
        self, peak: int, outcome: str = "ok", status: int = 0,
        key: str = KEY, runner: str = "2xlarge-run",
    ) -> int:
        row = history.begin(key, runner)
        history.finish(row, peak, status, outcome)
        return row

    def test_missing_history_is_read_only_and_conservative(self) -> None:
        path = self.home / ".local/state/heavy-run/usage.sqlite3"
        self.assertEqual(history.recommend(KEY, None), "large-run")
        self.assertEqual(history.summary(KEY, "medium-run"), {
            "runner": "medium-run", "baseline": "medium-run", "samples": 0,
            "successes": 0, "consecutive_successes": 0, "peak_bytes": None,
            "last_outcome": None, "initial": "medium-run", "reason": "baseline",
            "successes_since_pressure": 0,
        })
        self.assertFalse(path.exists())

    def test_activity_distinguishes_absent_unreadable_and_empty_windows(self) -> None:
        now = int(self.now.return_value)
        self.assertEqual(history.activity(now, now + 1), {"state": "missing", "runs": 0, "outcomes": {}})
        self.assertFalse(history._path().exists())
        self.complete(GIB)
        self.complete(GIB, "failed", 1, OTHER)
        history.begin(OTHER, "medium-run")
        self.assertEqual(history.activity(now - 1, now)["runs"], 0)
        self.assertEqual(history.activity(now, now + 1), {
            "state": "available", "runs": 3, "outcomes": {"ok": 1, "failed": 1, "unfinished": 1},
        })
        history._path().chmod(0o644)
        self.assertEqual(history.activity(now, now + 1), {"state": "unavailable", "runs": None, "outcomes": {}})

    def test_three_successes_unlock_profile_with_headroom(self) -> None:
        for count, peak in enumerate((2 * GIB, 2 * GIB, 3 * GIB), 1):
            self.complete(peak)
            expected = "medium-run" if count == 3 else "large-run"
            self.assertEqual(history.recommend(KEY, None), expected)
        report = history.summary(KEY, None)
        self.assertEqual(report["peak_bytes"], 3 * GIB)
        self.assertEqual(report["consecutive_successes"], 3)

    def test_baseline_is_a_floor_and_high_peak_raises_immediately(self) -> None:
        self.assertEqual(history.recommend(KEY, "medium-run"), "medium-run")
        self.complete(5 * GIB)
        self.assertEqual(history.recommend(KEY, "medium-run"), "large-run")
        self.complete(7 * GIB)
        self.assertEqual(history.recommend(KEY, "large-run"), "xlarge-run")
        self.complete(13 * GIB)
        self.assertEqual(history.recommend(KEY, "medium-run"), "2xlarge-run")
        for _ in range(3):
            self.complete(2 * GIB, key=OTHER)
        self.assertEqual(history.recommend(OTHER, "large-run"), "large-run")

    def test_failed_tests_neither_erase_history_nor_count_as_successes(self) -> None:
        self.complete(2 * GIB, "failed", 1, runner="medium-run")
        self.assertEqual(history.recommend(KEY, "medium-run"), "medium-run")
        self.assertEqual(history.recommend(KEY, None), "large-run")
        for _ in range(2):
            self.complete(2 * GIB)
        self.complete(1, "failed", 2)
        self.assertEqual(history.recommend(KEY, None), "large-run")
        self.complete(2 * GIB)
        self.complete(1, "failed", 1)
        report = history.summary(KEY, None)
        self.assertEqual(report["last_outcome"], "failed")
        self.assertEqual(report["runner"], "medium-run")
        self.assertEqual(report["successes"], 3)
        self.assertEqual(report["successes_since_pressure"], 3)
        self.assertEqual(report["consecutive_successes"], 0)
        self.complete(1, "incomplete", -15)
        self.assertEqual(history.recommend(KEY, None), "medium-run")

    def test_memory_events_raise_one_tier_and_survive_ordinary_failures(self) -> None:
        for current, expected, outcome in (
            ("medium-run", "large-run", "pressure"), ("large-run", "xlarge-run", "oom"),
            ("xlarge-run", "2xlarge-run", "oom"), ("2xlarge-run", "2xlarge-run", "pressure"),
        ):
            self.complete(1, outcome, 137 if outcome == "oom" else 0, runner=current)
            self.complete(1, "failed", 1, runner=expected)
            self.assertEqual(history.recommend(KEY, "medium-run"), expected)
        self.complete(GIB)
        self.complete(GIB)
        self.assertEqual(history.recommend(KEY, None), "2xlarge-run")
        self.complete(GIB)
        self.assertEqual(history.recommend(KEY, None), "medium-run")

    def test_memory_evidence_applies_before_three_successes(self) -> None:
        self.complete(7 * GIB, runner="large-run")
        self.assertEqual(history.recommend(KEY, None), "xlarge-run")
        self.complete(1, "failed", 1)
        self.assertEqual(history.recommend(KEY, None), "xlarge-run")
        self.complete(1, "pressure", runner="medium-run")
        self.assertEqual(history.recommend(KEY, None), "xlarge-run")

    def test_running_peer_does_not_look_like_a_killed_observer(self) -> None:
        for _ in range(3):
            self.complete(GIB)
        row = history.begin(KEY, "medium-run")
        self.assertEqual(history.recommend(KEY, None), "medium-run")
        with patch("history._observer", return_value=None):
            self.assertEqual(history.recommend(KEY, None), "large-run")
            self.assertEqual(history.summary(KEY, None)["reason"], "observer_lost")
        history.finish(row, 4 * GIB, 0, "ok")
        self.assertEqual(history.recommend(KEY, None), "large-run")

    def test_hidden_host_pid_uses_scope_identity_and_rejects_reused_slot(self) -> None:
        config = self.home / "pool-name"
        config.write_text("app-heavy_run.slice")
        with patch.multiple(history.admission, CONFIG=config, CGROUP=self.home):
            pool = history.admission.pool_path("app-heavy_run.slice")
            scope = pool / "large-job.scope"
            scope.mkdir(parents=True)
            row = history.begin(KEY, "large-run", scope)
            with patch("history._observer", return_value=None):
                self.assertEqual(history.summary(KEY, None)["samples"], 0)
                scope.rename(pool / "old")
                scope.mkdir()
                self.assertEqual(history.summary(KEY, None)["reason"], "observer_lost")
            history.finish(row, GIB, 0, "ok")
            self.assertEqual(history.summary(KEY, None)["successes"], 1)

    def test_retention_and_bounded_rows(self) -> None:
        self.complete(20 * GIB)
        self.now.return_value += history.RETENTION + 1
        for _ in range(3):
            self.complete(2 * GIB)
        self.assertEqual(history.recommend(KEY, None), "medium-run")
        connection = sqlite3.connect(self.home / ".local/state/heavy-run/usage.sqlite3")
        self.assertEqual(connection.execute("SELECT count(*) FROM runs").fetchone()[0], 3)
        connection.close()

        with patch("history.MAX_ROWS", 10):
            for _ in range(12):
                self.complete(2 * GIB, key=OTHER)
        connection = sqlite3.connect(self.home / ".local/state/heavy-run/usage.sqlite3")
        self.assertEqual(connection.execute("SELECT count(*) FROM runs").fetchone()[0], 10)
        connection.close()

    def test_concurrent_writers_are_unique_and_private(self) -> None:
        def record(_: int) -> int:
            row = history.begin(KEY, "2xlarge-run")
            history.finish(row, 2 * GIB, 0, "ok")
            return row

        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(record, range(32)))
        self.assertEqual(len(set(rows)), 32)
        path = self.home / ".local/state/heavy-run/usage.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(history.summary(KEY, None)["samples"], 32)

    def test_validation_and_single_completion(self) -> None:
        for key in ("raw command", "A" * 64, "a" * 63):
            with self.assertRaises(ValueError):
                history.recommend(key, None)
        with self.assertRaises(ValueError):
            history.begin(KEY, "small-run")
        row = history.begin(KEY, "2xlarge-run")
        with self.assertRaises(ValueError):
            history.finish(row, None, 0, "ok")
        history.finish(row, None, 1, "incomplete")
        with self.assertRaises(ValueError):
            history.finish(row, 1, 0, "ok")

    def test_insecure_or_broken_storage_fails_closed(self) -> None:
        self.complete(2 * GIB)
        path = self.home / ".local/state/heavy-run/usage.sqlite3"
        path.chmod(0o644)
        with self.assertRaises(OSError):
            history.recommend(KEY, None)
        path.chmod(0o600)
        path.write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            history.recommend(KEY, None)

    def test_symlink_database_and_directory_are_rejected(self) -> None:
        state = self.home / ".local/state/heavy-run"
        state.parent.mkdir(parents=True)
        target = self.home / "elsewhere"
        target.mkdir()
        state.symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError):
            history.begin(KEY, "2xlarge-run")
        state.unlink()
        state.mkdir(mode=0o700)
        database = state / "usage.sqlite3"
        database.symlink_to(self.home / "outside.sqlite3")
        with self.assertRaises(OSError):
            history.begin(KEY, "2xlarge-run")


if __name__ == "__main__":
    unittest.main()
