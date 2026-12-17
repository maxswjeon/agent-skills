"""Unit tests for heavy-run and light-run using a disposable systemd-run stub."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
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
        wrapper = (PACKAGE / "heavy-run").read_bytes()
        for name in ("heavy-run", "light-run"):
            path = self.bin / name
            path.write_bytes(wrapper)
            path.chmod(0o755)
        stub = self.bin / "systemd-run"
        stub.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$@\" > \"$WRAPPER_ARGS\"\n"
            "if [ -n \"${WRAPPER_STDIN:-}\" ]; then /usr/bin/cat > \"$WRAPPER_STDIN\"; fi\n"
            "printf '%s' \"${STUB_STDOUT:-}\"\n"
            "printf '%s' \"${STUB_STDERR:-}\" >&2\n"
            "exit \"${STUB_STATUS:-0}\"\n"
        )
        stub.chmod(0o755)
        self.env = os.environ | {
            "PATH": str(self.bin), "WRAPPER_ARGS": str(self.args),
            "WRAPPER_STDIN": str(self.stdin),
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def invoke(
        self, name: str, *args: str, status: int = 0, input_text: str | None = None,
        stdout: str = "", stderr: str = "",
    ) -> subprocess.CompletedProcess[str]:
        env = self.env | {
            "STUB_STATUS": str(status), "STUB_STDOUT": stdout, "STUB_STDERR": stderr,
        }
        return subprocess.run(
            [str(self.bin / name), *args], env=env, text=True,
            input=input_text, capture_output=True, check=False,
        )

    def arguments(self) -> list[str]:
        return self.args.read_text().splitlines()

    def test_selects_independent_units_and_limits(self) -> None:
        for name, unit, limit in (
            ("heavy-run", "heavy-job.scope", "MemoryMax=24G"),
            ("light-run", "light-job.scope", "MemoryMax=1G"),
        ):
            with self.subTest(name=name):
                result = self.invoke(name, "python", "job.py", "argument with space")
                self.assertEqual(result.returncode, 0, result.stderr)
                args = self.arguments()
                self.assertIn(f"--unit={unit}", args)
                self.assertIn(limit, args)
                self.assertIn("MemorySwapMax=0", args)
                self.assertNotIn("MemoryOOMGroup=yes", args)
                self.assertIn("OOMPolicy=kill", args)
                self.assertEqual(args[-4:], ["--", "python", "job.py", "argument with space"])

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
        self.assertIn("light-job.scope", help_result.stdout)
        self.assertIn("1 GiB", help_result.stdout)
        missing = self.invoke("heavy-run")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("heavy-job.scope", missing.stdout)

    def test_rejects_unknown_invocation_name(self) -> None:
        path = self.bin / "other-run"
        shutil.copyfile(self.bin / "heavy-run", path)
        path.chmod(0o755)
        result = subprocess.run(
            [str(path), "true"], env=self.env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("heavy-run or light-run", result.stderr)

    def test_stats_only_aggregate_reported_invocations(self) -> None:
        base = {"USER_UNIT": "light-job.scope", "USER_INVOCATION_ID": "private", "MESSAGE": "private"}
        events = [base | fields for fields in (
            {"JOB_RESULT": "done"}, {"MEMORY_PEAK": "4096"}, {"MEMORY_PEAK": "4096"},
            {"UNIT_RESULT": "oom-kill"}, {"MEMORY_PEAK": str(2**64-1)},
            {"USER_UNIT": "other", "MEMORY_PEAK": "8192"},
        )]
        report = summarize(map(json.dumps, events))
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(report["light-job.scope"], {
            "starts_reported": 1, "peaks_reported": 1, "max_peak_bytes": 4096,
            "p95_peak_bytes": 4096, "oom_kills_reported": 1,
        })
        self.assertIsNone(report["heavy-job.scope"]["max_peak_bytes"])


if __name__ == "__main__":
    unittest.main()
