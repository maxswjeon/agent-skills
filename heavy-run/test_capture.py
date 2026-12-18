"""Tests for the in-scope memory capture without touching live history."""
from __future__ import annotations

import io
import os
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import capture


class FakeHistory:
    def __init__(self, fail: str = "") -> None:
        self.fail = fail
        self.calls: list[tuple] = []

    def begin(self, key: str, runner: str, scope: Path) -> int:
        assert scope.name == "medium-job.scope"
        self.calls.append(("begin", key, runner))
        if self.fail == "begin":
            raise OSError("private state unavailable")
        return 7

    def finish(self, *args: object) -> None:
        self.calls.append(("finish", *args))
        if self.fail == "finish":
            raise OSError("private state unavailable")


class FakeChild:
    def __init__(self, status: int = 0, on_wait=None) -> None:
        self.status = status
        self.on_wait = on_wait
        self.signals: list[int] = []

    def wait(self) -> int:
        if self.on_wait:
            self.on_wait()
        return self.status

    def send_signal(self, signum: int) -> None:
        self.signals.append(signum)


class CaptureTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scope = self.root / "medium-job.scope"
        self.scope.mkdir()
        self.proc = self.root / "cgroup"
        self.proc.write_text("0::/medium-job.scope\n")
        self.write(peak=10, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()])
        original_cgroup_path = capture.cgroup_path
        root = patch.object(capture, "CGROUP_ROOT", self.root)
        path = patch.object(capture, "cgroup_path", lambda unit: original_cgroup_path(unit, self.proc))
        root.start()
        path.start()
        self.addCleanup(root.stop)
        self.addCleanup(path.stop)

    def write(
        self, *, peak: int, maximum: int, oom: int, oom_kill: int, procs: list[int],
    ) -> None:
        (self.scope / "memory.peak").write_text(str(peak))
        (self.scope / "memory.events").write_text(
            f"low 0\nhigh 0\nmax {maximum}\noom {oom}\noom_kill {oom_kill}\n"
        )
        (self.scope / "cgroup.procs").write_text("\n".join(map(str, procs)))

    def execute(self, child: FakeChild, history: FakeHistory | None = None):
        history = history or FakeHistory()
        popen = Mock(return_value=child)
        with patch.object(capture, "history_module", return_value=history), \
             patch.object(capture.subprocess, "Popen", popen):
            result = capture.run("opaque-key", "medium-run", "medium-job.scope", ["tool", "a b"])
        self.assertEqual(popen.call_args.args, (["tool", "a b"],))
        self.assertEqual(popen.call_count, 1)
        return result, history

    def test_success_records_peak_once(self) -> None:
        child = FakeChild(on_wait=lambda: self.write(
            peak=1234, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()]))
        result, history = self.execute(child)
        self.assertEqual(result, (0, None))
        self.assertEqual(history.calls, [
            ("begin", "opaque-key", "medium-run"),
            ("finish", 7, 1234, 0, "ok"),
        ])

    def test_failure_pressure_oom_and_survivor_are_never_success(self) -> None:
        cases = (
            (3, {"maximum": 0, "oom": 0, "oom_kill": 0, "procs": [os.getpid()]}, "failed"),
            (0, {"maximum": 1, "oom": 0, "oom_kill": 0, "procs": [os.getpid()]}, "pressure"),
            (0, {"maximum": 1, "oom": 1, "oom_kill": 1, "procs": [os.getpid()]}, "oom"),
            (0, {"maximum": 0, "oom": 0, "oom_kill": 0,
                 "procs": [os.getpid(), 99999]}, "incomplete"),
        )
        for status, values, wanted in cases:
            with self.subTest(outcome=wanted):
                self.write(peak=10, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()])
                child = FakeChild(status, lambda values=values: self.write(peak=999, **values))
                result, history = self.execute(child)
                self.assertEqual(result, (status, None))
                self.assertEqual(history.calls[-1], ("finish", 7, 999, status, wanted))

    def test_history_errors_never_replace_child_status(self) -> None:
        for failure in ("begin", "finish"):
            with self.subTest(failure=failure):
                child = FakeChild(9, lambda: self.write(
                    peak=99, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()]))
                with patch("sys.stderr", new_callable=io.StringIO) as errors:
                    self.assertEqual(self.execute(child, FakeHistory(failure))[0], (9, None))
                self.assertEqual(errors.getvalue(), f"capture: history {failure} failed (OSError)\n")

    def test_missing_metrics_marks_incomplete(self) -> None:
        def remove_peak() -> None:
            (self.scope / "memory.peak").unlink()

        result, history = self.execute(FakeChild(0, remove_peak))
        self.assertEqual(result, (0, None))
        self.assertEqual(history.calls[-1], ("finish", 7, None, 0, "incomplete"))

    def test_missing_initial_metrics_still_launches_once(self) -> None:
        (self.scope / "memory.events").unlink()
        child = FakeChild(0, lambda: self.write(
            peak=88, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()]))
        result, history = self.execute(child)
        self.assertEqual(result, (0, None))
        self.assertEqual(history.calls[-1], ("finish", 7, 88, 0, "incomplete"))

    def test_signal_is_forwarded_and_reported_for_main_to_reproduce(self) -> None:
        handlers: dict[int, object] = {}

        def install(signum: int, handler: object) -> object:
            old = handlers.get(signum, signal.SIG_DFL)
            handlers[signum] = handler
            return old

        def on_wait() -> None:
            handler = handlers[signal.SIGTERM]
            assert callable(handler)
            handler(signal.SIGTERM, None)
            self.write(peak=10, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()])

        child = FakeChild(-signal.SIGTERM, on_wait)
        with patch.object(capture.signal, "signal", side_effect=install), \
             patch.object(capture.os, "kill") as kill:
            result, history = self.execute(child)
        self.assertEqual(result, (128 + signal.SIGTERM, signal.SIGTERM))
        self.assertEqual(child.signals, [signal.SIGTERM])
        kill.assert_not_called()
        self.assertEqual(history.calls[-1][-2:], (-signal.SIGTERM, "incomplete"))

    def test_signal_reaches_every_process_in_the_scope(self) -> None:
        handlers: dict[int, object] = {}

        def install(signum: int, handler: object) -> object:
            old = handlers.get(signum, signal.SIG_DFL)
            handlers[signum] = handler
            return old

        child = FakeChild(-signal.SIGTERM)

        def on_wait() -> None:
            self.write(peak=10, maximum=0, oom=0, oom_kill=0,
                       procs=[os.getpid(), 1234, 5678])
            handler = handlers[signal.SIGTERM]
            assert callable(handler)
            handler(signal.SIGTERM, None)
            self.write(peak=10, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()])

        child.on_wait = on_wait
        with patch.object(capture.signal, "signal", side_effect=install), \
             patch.object(capture.os, "kill") as kill:
            result, _ = self.execute(child)
        self.assertEqual(result, (128 + signal.SIGTERM, signal.SIGTERM))
        self.assertEqual({call.args for call in kill.call_args_list},
                         {(1234, signal.SIGTERM), (5678, signal.SIGTERM)})
        self.assertEqual(child.signals, [signal.SIGTERM])

    def test_sigkill_uses_137_without_installing_an_uncatchable_handler(self) -> None:
        child = FakeChild(-signal.SIGKILL, lambda: self.write(
            peak=90, maximum=0, oom=0, oom_kill=0, procs=[os.getpid()]))
        result, history = self.execute(child)
        self.assertEqual(result, (128 + signal.SIGKILL, None))
        self.assertEqual(history.calls[-1][-2:], (-signal.SIGKILL, "failed"))

    def test_invalid_scope_refuses_to_launch(self) -> None:
        self.proc.write_text("0::/other.scope\n")
        with patch.object(capture.subprocess, "Popen") as popen:
            self.assertEqual(capture.run("key", "medium-run", "medium-job.scope", ["tool"]), (125, None))
        popen.assert_not_called()

    def test_spawn_errors_use_shell_compatible_status(self) -> None:
        for error, status in ((FileNotFoundError(), 127), (PermissionError(), 126), (OSError(), 125)):
            history = FakeHistory()
            with patch.object(capture, "history_module", return_value=history), \
                 patch.object(capture.subprocess, "Popen", side_effect=error):
                self.assertEqual(capture.run("key", "medium-run", "medium-job.scope", ["tool"]),
                                 (status, None))
            self.assertEqual(history.calls[-1], ("finish", 7, None, status, "failed"))


if __name__ == "__main__":
    unittest.main()
