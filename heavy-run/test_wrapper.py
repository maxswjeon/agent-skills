"""Unit tests for concurrent memory wrappers using disposable command stubs."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import guard
from run_profiles import ALIASES, PROFILES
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
        lib = self.root / ".local/libexec/heavy-run"
        lib.mkdir(parents=True)
        for helper in ("run_profiles.py", "stats.py", "measured_jobs.py", "history.py", "capture.py", "admission.py"):
            shutil.copyfile(PACKAGE / helper, lib / helper)
        for name in (*PROFILES, *ALIASES, "auto-run"):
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
            "if [ -n \"${BAD_OUTPUT:-}\" ]; then echo invalid; exit 0; fi\n"
            "for unit do\n"
            "  case \"|${ACTIVE_UNITS:-}|\" in *\"|$unit|\"*) echo \"$unit loaded active running\";; esac\n"
            "done\n"
        )
        systemctl.chmod(0o755)
        self.env = os.environ | {
            "PATH": str(self.bin), "HOME": str(self.root), "WRAPPER_ARGS": str(self.args),
            "WRAPPER_STDIN": str(self.stdin), "WRAPPER_CALLS": str(self.calls),
            "XDG_RUNTIME_DIR": str(self.runtime),
            "HEAVY_RUN_WAIT_SECONDS": "1",
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def invoke(
        self, name: str, *args: str, status: int = 0, input_text: str | None = None,
        stdout: str = "", stderr: str = "", extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = self.env | {
            "STUB_STATUS": str(status), "STUB_STDOUT": stdout, "STUB_STDERR": stderr,
            "HEAVY_RUN_WAIT_SECONDS": "0",
        } | (extra_env or {})
        return subprocess.run(
            [str(self.bin / name), *args], env=env, text=True,
            input=input_text, capture_output=True, check=False,
        )

    def arguments(self) -> list[str]:
        return self.args.read_text().splitlines()

    def called_units(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_auto_resolves_again_at_launch_without_changing_argv(self) -> None:
        command = ["pnpm", "--filter", "@example/ui", "test", "--maxWorkers=2"]
        config = self.root / ".config/heavy-run/jobs.json"
        config.parent.mkdir(parents=True)
        (self.root / ".git").mkdir()
        manifest = self.root / "package.json"
        manifest.write_bytes(b"{}")
        job = {"argv": command, "runner": "large-run", "requires": [],
               "sha256": {"package.json": hashlib.sha256(b"{}").hexdigest()}}
        project = {"root": str(self.root.resolve()), "jobs": [job]}
        config.write_text(json.dumps({"version": 1, "projects": [project]}))
        config.chmod(0o600)

        def launch(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([str(self.bin / "auto-run"), *args], cwd=self.root,
                                  env=self.env, text=True, capture_output=True, check=True)

        self.assertEqual(launch("--resolve", *command).stdout.strip(), "large-run")
        self.assertEqual(launch("--resolve", *command[:-1]).stdout.strip(), "2xlarge-run")
        self.assertEqual(self.called_units(), [])
        launch(*command)
        self.assertEqual(self.called_units(), ["large-job.scope"])
        self.assertIn("MemoryMax=8G", self.arguments())
        self.assertIn("MemorySwapMax=0", self.arguments())
        self.assertEqual(self.arguments()[-len(command):], command)
        manifest.write_bytes(b"changed")
        launch(*command)
        self.assertEqual(self.called_units(), ["large-job.scope", "heavy-job.scope"])
        self.assertIn("MemoryMax=24G", self.arguments())

    def test_reviewed_server_replaces_previous_wrapper_only_when_opted_in(self) -> None:
        config = self.root / ".config/heavy-run/jobs.json"
        config.parent.mkdir(parents=True)
        script = self.root / "server.py"
        script.write_bytes(b"pinned")
        python = self.root / "python"
        python.touch(mode=0o700)
        command = [str(python), "-Bu", script.name]
        entry = {"cwd": str(self.root), "executable": str(python), "argv": command[1:],
                 "sha256": {script.name: hashlib.sha256(script.read_bytes()).hexdigest()},
                 "runner": "small-run", "requires": []}

        def launch(wrapper: str) -> str:
            config.write_text(json.dumps({"version": 1, "projects": [], "commands": [entry]}))
            config.chmod(0o600)
            subprocess.run([self.bin / wrapper, *command], cwd=self.root, env=self.env, check=True)
            self.assertEqual(self.arguments()[-len(command):], command)
            self.assertIn("MemorySwapMax=0", self.arguments())
            return self.called_units()[-1]

        self.assertEqual(launch("medium-run"), "medium-job.scope")
        self.assertEqual(launch("auto-run"), "light-job.scope")
        entry["replace_wrapper"] = "medium-run"
        self.assertEqual(launch("medium-run"), "light-job.scope")
        self.assertEqual(launch("large-run"), "large-job.scope")
        script.write_bytes(b"changed")
        self.assertEqual(launch("medium-run"), "medium-job.scope")
        self.assertEqual(launch("auto-run"), "heavy-job.scope")

    def test_new_job_can_start_alongside_heavy_without_bypassing_budget(self) -> None:
        config = self.root / ".config/heavy-run/jobs.json"
        config.parent.mkdir(parents=True)
        (self.root / ".git").mkdir()
        (self.root / "manifest").write_bytes(b"test")
        project = {"root": str(self.root.resolve()), "jobs": [], "learn": {"pytest": ["manifest"]}}
        config.write_text(json.dumps({"version": 1, "projects": [project]}))
        config.chmod(0o600)

        def launch(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([self.bin / "auto-run", *args], cwd=self.root, env=self.env,
                                  text=True, capture_output=True, check=False)

        self.env.update(ACTIVE_UNITS="heavy-job.scope|large-job.scope",
                        PYTEST_ADDOPTS="", PYTEST_XDIST_AUTO_NUM_WORKERS="")
        self.assertEqual(json.loads(launch("--history").stdout)["state"], "missing")
        for args, reason in ((["bash", "-c", "pytest"], "unsupported_command"),
                             (["python", "-m", "unittest", "discover"], "family_disabled")):
            self.assertEqual(json.loads(launch("--explain", *args).stdout), {
                "runner": "2xlarge-run", "learning": False, "reason": reason,
            })
        self.assertFalse((self.root / ".local/state/heavy-run/usage.sqlite3").exists())
        report = json.loads(launch("--explain", "pytest").stdout)
        self.assertEqual((report["initial"], report["runner"]), ("medium-run", "medium-run"))
        self.assertEqual(report["reason"], "initial")
        self.assertEqual(launch("pytest").returncode, 0)
        self.assertTrue(any(arg.endswith("/capture.py") for arg in self.arguments()))
        self.assertIn("MemoryMax=4G", self.arguments())
        self.assertIn("MemorySwapMax=0", self.arguments())
        self.assertEqual(launch("pytest", "-n", "auto").returncode, 75)
        self.assertEqual(launch("python", "train.py").returncode, 75)
        self.env["ACTIVE_UNITS"] = "heavy-job.scope"
        self.assertEqual(launch("pytest", "-n", "auto").returncode, 0)
        self.assertEqual(self.called_units(), ["medium-job.scope", "large-job.scope"])
        self.assertIn("MemoryMax=8G", self.arguments())
        events = (self.runtime / "heavy-run/admissions.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(e)["learning"] for e in events],
                         ["eligible", "eligible", "unsupported_command", "eligible"])
        (self.root / "manifest").unlink()
        self.assertEqual(json.loads(launch("--explain", "pytest").stdout)["reason"], "invalid_inputs")

    def test_selects_independent_units_and_limits(self) -> None:
        for name, unit, limit in (
            ("micro-run", "micro-job.scope", "MemoryMax=256M"),
            ("small-run", "light-job.scope", "MemoryMax=1G"),
            ("light-run", "light-job.scope", "MemoryMax=1G"),
            ("medium-run", "medium-job.scope", "MemoryMax=4G"),
            ("large-run", "large-job.scope", "MemoryMax=8G"),
            ("xlarge-run", "xlarge-job.scope", "MemoryMax=16G"),
            ("2xlarge-run", "heavy-job.scope", "MemoryMax=24G"),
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
            ("large-run", ["large-job.scope", "large-job-2.scope"], "large-job-3.scope"),
            ("xlarge-run", ["xlarge-job.scope"], "xlarge-job-2.scope"),
            ("heavy-run", [], "heavy-job.scope"),
        )
        for name, active, expected in cases:
            with self.subTest(name=name):
                result = self.invoke(name, "true", extra_env={"ACTIVE_UNITS": "|".join(active)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"--unit={expected}", self.arguments())

    def test_busy_tier_returns_75_without_running_command(self) -> None:
        cases = (("micro-run", "micro-job", 8), ("light-run", "light-job", 4),
                 ("medium-run", "medium-job", 2), ("heavy-run", "heavy-job", 1),
                 ("small-run", "light-job", 4), ("large-run", "large-job", 3),
                 ("xlarge-run", "xlarge-job", 2), ("2xlarge-run", "heavy-job", 1))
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
        invalid = self.invoke("small-run", "true", extra_env={"BAD_OUTPUT": "1"})
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(self.called_units(), [])

    def test_budget_includes_legacy_scopes_and_accepts_exact_fit(self) -> None:
        active = ["heavy-job.scope", "large-job.scope", "medium-job.scope", "light-job.scope"]
        env = {"ACTIVE_UNITS": "|".join(active)}
        self.assertEqual(self.invoke("small-run", "true", extra_env=env).returncode, 0)
        active.append("micro-job.scope")
        result = self.invoke("light-run", "true", extra_env={"ACTIVE_UNITS": "|".join(active)})
        self.assertEqual(result.returncode, 75)
        self.assertIn("38 GiB", result.stderr)
        self.assertEqual(self.called_units(), ["light-job-2.scope"])
        self.assertEqual(self.invoke("xlarge-run", "true",
                         extra_env={"ACTIVE_UNITS": "heavy-job.scope"}).returncode, 75)

    def test_cross_profile_race_and_release(self) -> None:
        block = self.root / "waiting"
        block.mkdir()
        release = self.root / "release"
        env = self.env | {"STUB_BLOCK_DIR": str(block), "STUB_RELEASE": str(release)}
        # 24 + 16 exceeds 38. Neither invocation is visible to the systemctl stub.
        jobs = [subprocess.Popen([self.bin / name, "true"], env=env, text=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for name in ("2xlarge-run", "xlarge-run")]
        try:
            deadline = time.monotonic() + 5
            while all(p.poll() is None for p in jobs) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(sum(p.poll() == 75 for p in jobs), 1)
            self.assertEqual(len(self.called_units()), 1)
            # A new slot that fits can still start while the winner runs.
            self.assertEqual(self.invoke("large-run", "true").returncode, 0)
            self.assertEqual(self.invoke("heavy-run", "true").returncode, 75)
        finally:
            release.touch()
            for p in jobs:
                p.communicate(timeout=5)
        self.assertEqual(self.invoke("heavy-run", "true").returncode, 0)

    def test_profile_listing_and_guard_agree(self) -> None:
        result = self.invoke("medium-run", "--profiles")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(set(guard.WRAPPERS), {*PROFILES, *ALIASES})
        for name, scope in guard.WRAPPERS.items():
            canonical = ALIASES.get(name, name)
            self.assertIn(name, result.stdout)
            self.assertEqual(guard.RUNNERS[scope], canonical)
            self.assertEqual(guard.LIMITS[scope].removesuffix("iB").replace(" ", ""), PROFILES[canonical].limit)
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
            [str(self.bin / name), "true"], env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) for name in ("small-run", "light-run", "light-run", "small-run", "small-run")]
        try:
            deadline = time.monotonic() + 5
            while (len(list(block.iterdir())) < 4 or all(p.poll() is None for p in processes)) and time.monotonic() < deadline:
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
        self.assertIn("최대 2개", missing.stdout)

    def test_status_does_not_reserve_and_reports_inherited_fallback(self) -> None:
        result = self.invoke("small-run", "--status", extra_env={"ACTIVE_UNITS": "heavy-job.scope"})
        self.assertEqual(result.returncode, 0)
        self.assertIn("fallback=", result.stdout)
        self.assertIn("nominal=24576 MiB", result.stdout)
        self.assertFalse(self.called_units())
        self.assertFalse((self.runtime / "heavy-run/admissions.jsonl").exists())

    def test_private_admission_diagnostics_do_not_store_arguments(self) -> None:
        self.assertEqual(self.invoke("small-run", "private-argument").returncode, 0)
        self.assertEqual(self.invoke("heavy-run", "private-argument",
                                     extra_env={"ACTIVE_UNITS": "heavy-job.scope"}).returncode, 75)
        log = (self.runtime / "heavy-run/admissions.jsonl").read_text()
        self.assertNotIn("private", log)
        accepted, rejected = map(json.loads, log.splitlines())
        self.assertTrue(accepted["admitted"])
        self.assertEqual((accepted["retries"], accepted["sleep_ms"], accepted["first_block"]), (0, 0, None))
        self.assertFalse(rejected["admitted"])
        self.assertGreaterEqual(rejected["wait_ms"], 0)
        self.assertIn("슬롯", rejected["reason"])

    def test_bad_wait_is_rejected_before_execution(self) -> None:
        for wait in ("-1", "61", "forever"):
            result = self.invoke("small-run", "true", extra_env={"HEAVY_RUN_WAIT_SECONDS": wait})
            self.assertEqual(result.returncode, 1)
            self.assertFalse(self.called_units())

    def test_rejects_unknown_invocation_name(self) -> None:
        path = self.bin / "other-run"
        shutil.copyfile(self.bin / "heavy-run", path)
        path.chmod(0o755)
        result = subprocess.run(
            [str(path), "true"], env=self.env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("micro-run, small-run, medium-run, large-run, xlarge-run, 2xlarge-run", result.stderr)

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
            "profile": "small-run",
            "starts_reported": 2, "peaks_reported": 2, "max_peak_bytes": 8192,
            "p95_peak_bytes": 8192, "oom_kills_reported": 1,
        })
        self.assertIsNone(report["heavy-job.scope"]["max_peak_bytes"])
        self.assertIsNone(report["micro-job.scope"]["max_peak_bytes"])
        self.assertIsNone(report["medium-job.scope"]["max_peak_bytes"])
        self.assertEqual(report["heavy-job.scope"]["profile"], "2xlarge-run")
        self.assertEqual(report["xlarge-job.scope"]["profile"], "xlarge-run")
        self.assertEqual(report["large-job.scope"]["profile"], "large-run")


if __name__ == "__main__":
    unittest.main()
