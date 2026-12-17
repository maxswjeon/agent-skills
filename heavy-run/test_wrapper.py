"""Unit tests for concurrent memory wrappers using disposable command stubs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from stats import summarize

PACKAGE = Path(__file__).resolve().parent


class WrapperTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.args = self.root / "args"
        self.stdin = self.root / "stdin"
        self.calls = self.root / "calls"
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        wrapper = (PACKAGE / "heavy-run").read_bytes()
        for name in ("micro-run", "light-run", "medium-run", "heavy-run"):
            path = self.bin / name
            path.write_bytes(wrapper)
            path.chmod(0o755)
        systemd_run = self.bin / "systemd-run"
        systemd_run.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$@\" > \"$WRAPPER_ARGS\"\n"
            "for arg do case \"$arg\" in --unit=*) unit=${arg#--unit=};; esac; done\n"
            "printf '%s\\n' \"$unit\" >> \"$WRAPPER_CALLS\"\n"
            "if [ -n \"${STUB_BLOCK_DIR:-}\" ]; then\n"
            "  : > \"$STUB_BLOCK_DIR/$$\"\n"
            "  while [ ! -e \"$STUB_RELEASE\" ]; do /usr/bin/sleep .01; done\n"
            "fi\n"
            "if [ -n \"${WRAPPER_STDIN:-}\" ]; then /usr/bin/cat > \"$WRAPPER_STDIN\"; fi\n"
            "printf '%s' \"${STUB_STDOUT:-}\"\n"
            "printf '%s' \"${STUB_STDERR:-}\" >&2\n"
            "exit \"${STUB_STATUS:-0}\"\n"
        )
        systemd_run.chmod(0o755)
        systemctl = self.bin / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\n"
            "if [ -n \"${STUB_SYSTEMCTL_STATUS:-}\" ]; then exit \"$STUB_SYSTEMCTL_STATUS\"; fi\n"
            "for unit do :; done\n"
            "case \"|${ACTIVE_UNITS:-}|\" in *\"|$unit|\"*) exit 0;; *) exit 3;; esac\n"
        )
        systemctl.chmod(0o755)
        self.env = os.environ | {
            "PATH": str(self.bin), "WRAPPER_ARGS": str(self.args),
            "WRAPPER_STDIN": str(self.stdin), "WRAPPER_CALLS": str(self.calls),
            "XDG_RUNTIME_DIR": str(self.runtime),
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def invoke(
        self, name: str, *args: str, status: int = 0, input_text: str | None = None,
        stdout: str = "", stderr: str = "", extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.env | {
            "STUB_STATUS": str(status), "STUB_STDOUT": stdout, "STUB_STDERR": stderr,
        } | (extra_env or {})
        return subprocess.run(
            [str(self.bin / name), *args], env=env, text=True,
            input=input_text, capture_output=True, check=False,
        )

    def arguments(self) -> list[str]:
        return self.args.read_text().splitlines()

    def called_units(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_selects_independent_units_and_limits(self) -> None:
        for name, unit, limit in (
            ("micro-run", "micro-job.scope", "MemoryMax=256M"),
            ("light-run", "light-job.scope", "MemoryMax=1G"),
            ("medium-run", "medium-job.scope", "MemoryMax=4G"),
            ("heavy-run", "heavy-job.scope", "MemoryMax=24G"),
        ):
            with self.subTest(name=name):
                result = self.invoke(name, "python", "job.py", "argument with space")
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments = self.arguments()
                self.assertIn(f"--unit={unit}", arguments)
                self.assertIn(limit, arguments)
                self.assertIn("MemorySwapMax=0", arguments)
                self.assertNotIn("MemoryOOMGroup=yes", arguments)
                self.assertIn("OOMPolicy=kill", arguments)
                self.assertEqual(arguments[-4:], ["--", "python", "job.py", "argument with space"])

    def test_uses_first_inactive_slot_and_preserves_old_unit_name(self) -> None:
        cases: tuple[tuple[str, list[str], str], ...] = (
            ("micro-run", ["micro-job.scope", *(f"micro-job-{n}.scope" for n in range(2, 8))],
             "micro-job-8.scope"),
            ("light-run", ["light-job.scope", "light-job-2.scope"], "light-job-3.scope"),
            ("medium-run", ["medium-job.scope"], "medium-job-2.scope"),
            ("heavy-run", [], "heavy-job.scope"),
        )
        for name, active, expected in cases:
            with self.subTest(name=name):
                result = self.invoke(name, "true", extra_env={"ACTIVE_UNITS": "|".join(active)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"--unit={expected}", self.arguments())

    def test_busy_tier_returns_75_without_running_command(self) -> None:
        cases = (("micro-run", "micro-job", 8), ("light-run", "light-job", 4),
                 ("medium-run", "medium-job", 2), ("heavy-run", "heavy-job", 1))
        for name, base, count in cases:
            units = [f"{base}.scope", *(f"{base}-{n}.scope" for n in range(2, count + 1))]
            with self.subTest(name=name):
                before = list(self.called_units())
                result = self.invoke(name, "true", extra_env={"ACTIVE_UNITS": "|".join(units)})
                self.assertEqual(result.returncode, 75)
                self.assertIn(f"슬롯 {count}개가 모두 사용 중", result.stderr)
                self.assertEqual(self.called_units(), before)

    def test_user_manager_error_fails_closed(self) -> None:
        result = self.invoke("micro-run", "true", extra_env={"STUB_SYSTEMCTL_STATUS": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("상태를 확인하지 못했습니다", result.stderr)
        self.assertEqual(self.called_units(), [])

    def test_command_status_75_is_not_retried_in_another_slot(self) -> None:
        result = self.invoke("light-run", "false", status=75)
        self.assertEqual(result.returncode, 75)
        self.assertEqual(self.called_units(), ["light-job.scope"])

    def test_concurrent_calls_claim_distinct_slots(self) -> None:
        block = self.root / "blocked"
        block.mkdir()
        release = self.root / "release"
        env = self.env | {"STUB_BLOCK_DIR": str(block), "STUB_RELEASE": str(release)}
        processes = [subprocess.Popen(
            [str(self.bin / "light-run"), "true"], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for _ in range(5)]
        try:
            deadline = time.monotonic() + 5
            while len(list(block.iterdir())) < 4 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(list(block.iterdir())), 4)
            busy = next(process for process in processes if process.poll() is not None)
            _stdout, stderr = busy.communicate(timeout=1)
            self.assertEqual(busy.returncode, 75, stderr)
            release.touch()
            for process in processes:
                if process is not busy:
                    process.communicate(timeout=2)
                    self.assertEqual(process.returncode, 0)
            self.assertEqual(set(self.called_units()), {
                "light-job.scope", "light-job-2.scope", "light-job-3.scope", "light-job-4.scope",
            })
        finally:
            release.touch()
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()

    def test_preserves_systemd_run_status(self) -> None:
        self.assertEqual(self.invoke("light-run", "false", status=73).returncode, 73)

    def test_preserves_standard_streams(self) -> None:
        result = self.invoke(
            "light-run", "processor", input_text="input data\n",
            stdout="output data\n", stderr="warning\n",
        )
        self.assertEqual(result.stdout, "output data\n")
        self.assertEqual(result.stderr, "warning\n")
        self.assertEqual(self.stdin.read_text(), "input data\n")

    def test_help_and_missing_command(self) -> None:
        help_result = self.invoke("light-run", "--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("최대 4개", help_result.stdout)
        self.assertIn("1G", help_result.stdout)
        missing = self.invoke("heavy-run")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("최대 1개", missing.stdout)

    def test_rejects_unknown_invocation_name(self) -> None:
        path = self.bin / "other-run"
        shutil.copyfile(self.bin / "heavy-run", path)
        path.chmod(0o755)
        result = subprocess.run(
            [str(path), "true"], env=self.env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("micro-run, light-run, medium-run, or heavy-run", result.stderr)

    def test_stats_aggregate_only_expected_numbered_units(self) -> None:
        base = {"USER_UNIT": "light-job.scope", "USER_INVOCATION_ID": "private", "MESSAGE": "private"}
        events = [base | fields for fields in (
            {"JOB_RESULT": "done"}, {"MEMORY_PEAK": "4096"}, {"MEMORY_PEAK": "4096"},
            {"UNIT_RESULT": "oom-kill"}, {"MEMORY_PEAK": str(2**64 - 1)},
            {"USER_UNIT": "other", "MEMORY_PEAK": "8192"},
        )]
        events += [
            {"USER_UNIT": "light-job-4.scope", "USER_INVOCATION_ID": "second", "JOB_RESULT": "done"},
            {"USER_UNIT": "light-job-4.scope", "USER_INVOCATION_ID": "second", "MEMORY_PEAK": "8192"},
            {"USER_UNIT": "light-job-5.scope", "USER_INVOCATION_ID": "unexpected", "MEMORY_PEAK": "99999"},
        ]
        report = summarize(map(json.dumps, events))
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(report["light-job.scope"], {
            "starts_reported": 2, "peaks_reported": 2, "max_peak_bytes": 8192,
            "p95_peak_bytes": 8192, "oom_kills_reported": 1,
        })
        self.assertIsNone(report["heavy-job.scope"]["max_peak_bytes"])
        self.assertIsNone(report["micro-job.scope"]["max_peak_bytes"])
        self.assertIsNone(report["medium-job.scope"]["max_peak_bytes"])


if __name__ == "__main__":
    unittest.main()
