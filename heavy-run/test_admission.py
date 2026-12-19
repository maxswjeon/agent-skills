"""Regression cases for shared cgroup admission. No live systemd changes."""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import admission
import run_profiles as run
from admission import GIB, HIGH, MAX, MIB, Usage


class AdmissionTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pool = self.root / "pool"
        self.pool.mkdir()
        self.locks = self.root / "heavy-run"
        self.locks.mkdir()
        self.heavy = run.PROFILES["2xlarge-run"]
        self.medium = run.PROFILES["medium-run"]

    def test_observed_snapshot_admits_a_second_heavy_and_medium(self) -> None:
        usage = Usage(4258336768, 0, 0, MAX, 32 * GIB, 0)
        self.assertFalse(usage.reason(24 * GIB))
        self.assertFalse(usage.reason(4 * GIB))
        self.assertEqual((self.heavy.slots, self.medium.slots), (2, 4))
        self.assertEqual(self.heavy.units[1], "heavy-job-2.scope")
        self.assertEqual(self.medium.units[3], "medium-job-4.scope")

    def test_boundaries_host_pressure_and_old_scopes(self) -> None:
        request = 4 * GIB
        u = Usage(HIGH - request, 0, 0, 48 * GIB, request, 0)
        self.assertEqual(u.reason(request), "")
        self.assertIn("threshold", Usage(HIGH - request, 1, 0, MAX, MAX, 0).reason(request))
        self.assertIn("headroom", u.reason(request + 1))
        self.assertIn("pressure", Usage(0, 0, 0, 0, MAX, 5).reason(request))
        self.assertIn("legacy", Usage(0, 0, GIB, MAX, MAX, 0).reason(request))
        self.assertIn("threshold", Usage(0, 0, 32 * GIB, 32 * GIB, MAX, 0).reason(request))

    def test_early_job_and_invisible_lock_count_once(self) -> None:
        unit = "heavy-job.scope"
        (self.pool / unit).mkdir()
        (self.pool / unit / "memory.current").write_text(str(GIB))
        (self.pool / "memory.current").write_text(str(2 * GIB))
        stamp = self.locks / f"{unit}.lock"
        stamp.write_text(str(time.monotonic()))
        with patch.object(admission, "headroom", return_value=(MAX, 0)):
            fresh = admission.sample(self.pool, {unit, "medium-job.scope"}, run.UNIT_MIB, self.locks, {unit})
            self.assertEqual((fresh.current, fresh.pending, fresh.outside), (2*GIB, 23*GIB, 4*GIB))
            self.assertEqual((fresh.room, fresh.outside_current), (MAX-4*GIB, 4*GIB))
            self.assertIn("headroom", fresh.reason(12*GIB))
            self.assertTrue(fresh.reason(24 * GIB))
            stamp.write_text(str(time.monotonic() - 10))
            stable = admission.sample(self.pool, {unit}, run.UNIT_MIB, self.locks, {unit})
            self.assertEqual(stable.pending, 0)
            self.assertFalse(stable.reason(24 * GIB))

    def legacy_scope(self, unit: str, limit: int, current: int) -> str:
        scope = self.root / "app.slice" / unit
        scope.mkdir(parents=True, exist_ok=True)
        (scope / "memory.max").write_text(str(limit))
        (scope / "memory.swap.max").write_text("0")
        return (f"Id={unit}\nActiveState=active\nControlGroup=/app.slice/{unit}\n"
                f"MemoryMax={limit}\nMemoryCurrent={current}\n")

    def test_verified_live_limits_release_capacity_without_reprofiling(self) -> None:
        busy = {"heavy-job.scope", "large-job.scope", "medium-job.scope"}
        (self.pool / "memory.current").write_text(str(GIB))
        output = "\n".join((
            self.legacy_scope("heavy-job.scope", 24*GIB, 3*GIB),
            self.legacy_scope("large-job.scope", 4*GIB, GIB),
            self.legacy_scope("medium-job.scope", 512*MIB, 94*MIB),
        ))
        result = subprocess.CompletedProcess([], 0, output)
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "headroom", return_value=(MAX, 0)), \
                patch.object(admission.subprocess, "run", return_value=result):
            view = admission.sample(self.pool, busy, run.UNIT_MIB, self.locks, busy)
            self.assertTrue(view.bridge)
            self.assertEqual(MAX - view.outside, 9728*MIB)
            self.assertEqual(view.outside_current, 4*GIB + 94*MIB)
            self.assertFalse(view.reason(8*GIB))
            self.assertTrue(view.reason(9*GIB))
            # The original medium job exits and its name is reused at full size.
            result.stdout = self.legacy_scope("medium-job.scope", 4*GIB, 10*MIB)
            active = {"medium-job.scope"}
            later = admission.sample(self.pool, active, run.UNIT_MIB, self.locks, active)
            self.assertEqual(later.outside, 4*GIB)
            self.assertEqual(run.PROFILES["large-run"].limit, "8G")
            self.assertEqual(run.PROFILES["medium-run"].limit, "4G")

    def test_never_lend_on_stale_or_unverified_reduction(self) -> None:
        unit = "medium-job.scope"
        caps = {unit: 4*GIB}
        output = self.legacy_scope(unit, 512*MIB, 90*MIB)
        result = subprocess.CompletedProcess([], 0, output)
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission.subprocess, "run", return_value=result):
            self.assertEqual(admission.legacy_memory(caps), (512*MIB, 90*MIB))
            for value in ("", output.replace("=active", "=inactive"),
                          output.replace("app.slice", "missing"), output.replace("/app.slice/", "/../"),
                          output.replace(str(90*MIB), str(600*MIB)),
                          output.replace(str(512*MIB), str(256*MIB))):
                result.stdout = value
                self.assertEqual(admission.legacy_memory(caps)[0], 4*GIB)
            result.stdout = output
            (self.root/"app.slice"/unit/"memory.swap.max").write_text("max")
            self.assertEqual(admission.legacy_memory(caps)[0], 4*GIB)
            result.returncode = 1
            self.assertEqual(admission.legacy_memory(caps), (4*GIB, 4*GIB))

    def test_remaining_server_releases_only_its_verified_reduction(self) -> None:
        unit = "medium-job.scope"
        (self.pool / "memory.current").write_text(str(8*GIB))
        output = self.legacy_scope(unit, 512*MIB, 94*MIB)
        with patch.object(admission, "CGROUP", self.root), \
                patch.object(admission, "headroom", return_value=(MAX, 0)), \
                patch.object(admission.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)), \
                patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={unit}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "bridge_limit", return_value=True) as limit, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.heavy, 0), ("heavy-job.scope", "--slice=pool-drain.slice"))
            limit.assert_called_once_with(admission.bridge_path(self.pool), MAX - 512*MIB)

    def test_wrong_memory_controller_values_never_enable_pool(self) -> None:
        for key, wanted in (("memory.high", HIGH), ("memory.max", MAX), ("memory.swap.max", 0),
                            ("memory.oom.group", 0)):
            (self.pool / key).write_text(str(wanted))
        admission.verify(self.pool)
        for path in self.pool.iterdir():
            saved = path.read_text()
            path.write_text("max")
            with self.assertRaises(ValueError):
                admission.verify(self.pool)
            path.write_text(saved)

    def test_child_of_stricter_slice_stays_there(self) -> None:
        with patch.object(admission, "CGROUP", self.root):
            path = admission.pool_path(admission.pool_name("app-t3code-agents.slice"))
            env = path.parent / "app-t3code-agents-example.slice"
            env.mkdir(parents=True)
            caller = "/" + str(env.relative_to(self.root)) + "/worker.scope"
            for key in ("memory.max", "memory.high", "memory.swap.max"):
                (env / key).write_text("max")
            self.assertTrue(admission.compatible(path, caller))
            (env / "memory.max").write_text(str(4 * GIB))
            self.assertFalse(admission.compatible(path, caller))
            self.assertFalse(admission.compatible(path, "/../worker.scope"))
            self.assertFalse(admission.compatible(path, "/" + str(path.relative_to(self.root)) + "/job.scope"))

    def test_headroom_uses_lowest_finite_ancestor(self) -> None:
        parent = self.root / "ancestor"
        pool = parent / "pool"
        pool.mkdir(parents=True)
        (parent / "memory.high").write_text(str(12*GIB))
        (parent / "memory.max").write_text(str(14*GIB))
        (parent / "memory.current").write_text(str(11*GIB))
        with patch.object(admission, "CGROUP", self.root), patch.object(admission, "pressure", return_value=1):
            room, psi = admission.headroom(pool)
        self.assertLessEqual(room, GIB)
        self.assertEqual(psi, 1)

    def test_old_limits_reserved_while_smaller_jobs_can_fill_remaining_space(self) -> None:
        original = Usage(0, 0, MAX, MAX, MAX, 0, 4*GIB, True)
        self.assertIn("legacy", original.reason(256*MIB))
        freed = Usage(0, 0, 36*GIB, 36*GIB, MAX, 0, 4*GIB, True)
        self.assertFalse(freed.reason(GIB))
        self.assertTrue(freed.reason(4*GIB))
        # The child is capped at 14 GiB while one old 24 GiB job remains.
        mixed = Usage(2*GIB, 0, 24*GIB, 36*GIB, MAX, 0, 4*GIB, True)
        self.assertFalse(mixed.reason(8*GIB))
        self.assertTrue(mixed.reason(16*GIB))

    def test_never_lower_live_bridge_limit_and_verify_changes(self) -> None:
        path = admission.bridge_path(self.pool)
        path.mkdir()
        maximum = path / "memory.max"
        maximum.write_text(str(14*GIB))
        (path / "cgroup.events").write_text("populated 1\nfrozen 0\n")
        with patch.object(admission, "control") as ctl:
            self.assertFalse(admission.bridge_limit(path, 8*GIB))
            self.assertTrue(admission.bridge_limit(path, 14*GIB))
            ctl.assert_not_called()
            self.assertFalse(admission.bridge_limit(path, 16*GIB))
            ctl.assert_called_once_with("set-property", "--runtime", path.name, f"MemoryMax={16*GIB}")

    def test_final_legacy_exit_releases_child_capacity_and_routes_to_parent(self) -> None:
        child = admission.bridge_path(self.pool)
        child.mkdir()
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"medium-job.scope"}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=Usage(GIB, 0, 0, 4*GIB, MAX, 0)), \
                patch.object(admission, "bridge_limit", return_value=True) as limit, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.medium, 0), ("medium-job-2.scope", "--slice=pool"))
            limit.assert_called_once_with(child, MAX)

    def test_bridge_cannot_lend_until_kernel_cap_is_verified(self) -> None:
        view = Usage(2*GIB, 0, 24*GIB, 36*GIB, MAX, 0, 4*GIB, True)
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"heavy-job.scope","large-job.scope","medium-job.scope"}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=view), \
                patch.object(admission, "bridge_limit", return_value=False) as limit, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertIsNone(run.reserve(self.medium, 0)[0])
            limit.side_effect = OSError("manager unavailable")
            self.assertIsNone(run.reserve(self.medium, 0)[0])
            self.assertEqual(run.reserve(run.PROFILES["small-run"], 0)[1], "--slice=pool")
            limit.side_effect = None
            limit.return_value = True
            self.assertEqual(run.reserve(self.medium, 0), ("medium-job-2.scope", "--slice=pool-drain.slice"))

    def test_second_heavy_uses_pool_and_holds_distinct_slot(self) -> None:
        fds: list[int] = []
        real_dup = os.dup

        def retain(fd: int) -> int:
            new = real_dup(fd)
            fds.append(new)
            return new

        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"heavy-job.scope"}), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=Usage(GIB, 0, 0, 24*GIB, MAX, 0)), \
                patch.object(os, "dup", side_effect=retain):
            try:
                self.assertEqual(run.reserve(self.heavy, 0), ("heavy-job-2.scope", "--slice=pool"))
                self.assertIsNone(run.reserve(self.heavy, 0)[0])
            finally:
                for fd in fds:
                    os.close(fd)

    def test_stagger_only_overlapping_heavy_grants(self) -> None:
        (self.pool / "memory.events").write_text("high 0\noom_kill 0\n")
        unit = self.heavy.units[1]
        stamp = self.locks / f"{unit}.lock"
        stamp.write_text("97.0")
        view = Usage(GIB, 0, 0, 24*GIB, MAX, 0)
        busy = {unit}
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                patch.object(run, "running_units", return_value=busy), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=view) as sample, \
                patch.object(time, "monotonic", return_value=100.0) as clock, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            blocked, detail = run.reserve(self.heavy, 0)
            self.assertIsNone(blocked)
            self.assertIn("2xlarge start spacing", detail)
            self.assertEqual(stamp.read_text(), "97.0")
            self.assertIn("2xlarge_spacing=5s", run.reserve(self.medium, 0, True)[1])
            self.assertEqual(run.reserve(self.medium, 0)[0], "medium-job.scope")
            busy.clear()
            self.assertEqual(run.reserve(self.heavy, 0)[0], "heavy-job.scope")
            busy.add(unit)
            clock.return_value = 102.0
            self.assertEqual(run.reserve(self.heavy, 0)[0], "heavy-job.scope")
            clock.return_value = 103.0
            stamp.write_text("102.0")
            sample.return_value = Usage(HIGH, 0, 0, 24*GIB, MAX, 0)
            self.assertIn("threshold", run.reserve(self.heavy, 0)[1])
            busy.add("heavy-job.scope")
            self.assertIn("슬롯", run.reserve(self.heavy, 0)[1])

    def test_spacing_sleep_releases_locks_and_obeys_original_deadline(self) -> None:
        unit = self.heavy.units[0]
        (self.locks / f"{unit}.lock").write_text("97.25")
        now = 100.0

        def advance(seconds: float) -> None:
            nonlocal now
            for name in ("admission", "heavy-job-2.scope", "medium-job.scope"):
                with (self.locks / f"{name}.lock").open("a") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            now += seconds

        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                patch.object(run, "running_units", return_value=set()), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "sample", return_value=Usage(GIB, 0, 0, 24*GIB, MAX, 0)), \
                patch.object(time, "monotonic", side_effect=lambda: now), \
                patch.object(time, "sleep", side_effect=advance), \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"), \
                (self.locks / f"{unit}.lock").open("rb") as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)
            self.assertIsNone(run.reserve(self.heavy, 1)[0])
            self.assertAlmostEqual(now, 101.0)
            self.assertEqual(run.reserve(self.heavy, 10)[0], "heavy-job-2.scope")
            self.assertAlmostEqual(now, 102.25)
        denied, admitted = map(json.loads, (self.locks / "admissions.jsonl").read_text().splitlines())
        self.assertEqual(denied["spacing_sleep_ms"], 1000)
        self.assertEqual(admitted["spacing_sleep_ms"], 1250)
        self.assertEqual(admitted["sleep_ms"], 1250)
        self.assertEqual(admitted["first_block"], "2xlarge start spacing")

    def test_capacity_first_then_spacing_until_early_exit(self) -> None:
        unit = self.heavy.units[0]
        (self.locks / f"{unit}.lock").write_text("100")
        (self.pool / unit).mkdir()
        (self.pool / unit / "memory.current").write_text(str(GIB))
        (self.pool / "memory.current").write_text(str(GIB))
        now = 101.95
        busy = {unit}

        def advance(seconds: float) -> None:
            nonlocal now
            now += seconds
            if now > 102.1:
                busy.clear()

        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root), HOME=str(self.root)), \
                patch.object(run, "running_units", return_value=busy), \
                patch.object(admission, "open_pool", return_value=self.pool), \
                patch.object(admission, "headroom", return_value=(64 * GIB, 0)), \
                patch.object(time, "monotonic", side_effect=lambda: now), \
                patch.object(time, "sleep", side_effect=advance), \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.heavy, 10)[0], unit)
        event = json.loads((self.locks / "admissions.jsonl").read_text())
        self.assertIn("threshold", event["first_block"])
        self.assertEqual((event["sleep_ms"], event["spacing_sleep_ms"]), (300, 200))
        self.assertEqual(event["spacing_seconds"], 5)

    def test_spacing_setting_is_bounded_private_and_optional(self) -> None:
        path = self.root / ".config/heavy-run/2xlarge-start-seconds"
        path.parent.mkdir(parents=True)
        with patch.dict(os.environ, HOME=str(self.root)):
            self.assertEqual(run.heavy_spacing(), 5)
            path.touch(mode=0o600)
            for value in ("0", "6", "bad", "9" * 80):
                path.write_text(value)
                self.assertEqual(run.heavy_spacing(), 5)
            path.write_text("3\n")
            path.chmod(0o600)
            self.assertEqual(run.heavy_spacing(), 3)
            path.chmod(0o666)
            self.assertEqual(run.heavy_spacing(), 5)
            path.rename(self.root / "other")
            (self.root / "other").chmod(0o600)
            path.symlink_to(self.root / "other")
            self.assertEqual(run.heavy_spacing(), 5)

    def test_wait_does_not_block_other_profiles_or_execute(self) -> None:
        def check_free(_: float) -> None:
            for name in ("admission", "heavy-job.scope", "medium-job.scope"):
                with (self.locks / f"{name}.lock").open("a") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", side_effect=[{"heavy-job.scope"}, set()]), \
                patch.object(admission, "open_pool", return_value=None), \
                patch.object(run.time, "sleep", side_effect=check_free) as wait, \
                patch.object(os, "dup", return_value=999), patch.object(os, "set_inheritable"):
            self.assertEqual(run.reserve(self.heavy, 1), ("heavy-job.scope", "--slice-inherit"))
            wait.assert_called_once()
        event = json.loads((self.locks / "admissions.jsonl").read_text())
        self.assertEqual(event["retries"], 1)
        self.assertIn("슬롯", event["first_block"])
        self.assertGreaterEqual(event["sleep_ms"], 0)

    def test_pool_read_failure_preserves_nominal_policy(self) -> None:
        with patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.root)), \
                patch.object(run, "running_units", return_value={"heavy-job.scope"}), \
                patch.object(admission, "open_pool", side_effect=ValueError("bad cap")):
            unit, error = run.reserve(run.PROFILES["xlarge-run"], 0)
            self.assertIsNone(unit)
            self.assertIn("cannot verify pool", error)
            self.assertIn("38 GiB", error)
            self.assertEqual(run.UNIT_MIB["heavy-job.scope"] * MIB, 24 * GIB)


if __name__ == "__main__":
    unittest.main()
