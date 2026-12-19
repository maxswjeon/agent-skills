"""Synthetic records only. Never read actual session history in the test suite."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import audit_sessions as audit


class AuditTest(unittest.TestCase):
    def test_admission_times_and_reason_precedence(self) -> None:
        rows: list[dict] = [
            {"admitted": True, "wait_ms": 1200, "learning": "eligible"},
            {"admitted": True, "wait_ms": 152, "sleep_ms": 100, "retries": 1, "first_block": "admission lock busy"},
            {"admitted": False, "wait_ms": 10006, "reason": "슬롯 4개가 모두 사용 중입니다.", "learning": "eligible",
             "retries": 11, "sleep_ms": 9700, "first_block": "host or ancestor headroom"},
        ]
        report = audit.waits(rows)
        self.assertEqual((report["n"], report["ge_1s"], report["admitted_ge_1s"]), (3, 2, 1))
        self.assertEqual((report["exact_n"], report["admitted_after_retry"], report["retried"]), (2, 1, 2))
        self.assertEqual(report["reasons"], {"slots": 1})
        self.assertEqual(report["first_blocks"], {"lock": 1, "headroom": 1})
        self.assertEqual(report["learning_admitted"], {"eligible": 1, "unknown": 1})
        self.assertEqual(report["learning_denied"], {"eligible": 1})
        self.assertEqual((report["p50_ms"], report["p95_ms"], report["sleep_ms"]), (1200, 10006, 9800))
        self.assertIsNone(audit.waits([])["p95_ms"])

    def test_do_not_label_ordinary_failures_or_printed_logs_as_capacity(self) -> None:
        text = "medium-run: 34 GiB admission threshold (wait=10s)"
        self.assertEqual(audit.classify(True, True, text, 75), "threshold")
        self.assertEqual(audit.classify(True, False, text, 75), "other_failure")
        self.assertEqual(audit.classify(True, True, text, 1), "other_failure")
        self.assertEqual(audit.classify(False, True, text, 0), "ok")
        self.assertEqual(audit.classify(True, True, "Running as unit: x\n" + text, 75), "other_failure")
        self.assertEqual(audit.classify(True, True, "Failed to connect to user bus", 1), "bus")

    def test_spacing_separates_wait_from_final_refusal(self) -> None:
        message = "2xlarge-run: 2xlarge start spacing (interval=5s) (wait=1s)"
        self.assertEqual(audit.classify(True, True, message, 75), "spacing")
        self.assertEqual(audit.classify(True, True, message, 1), "other_failure")
        window = audit.Window()
        window.sources["union"]["spacing"] = 1
        window.admissions = [
            {"profile": "heavy-job", "admitted": True, "wait_ms": 100},
            {"profile": "heavy-job", "admitted": True, "wait_ms": 5100, "spacing_seconds": 5,
             "spacing_sleep_ms": 2590, "retries": 6, "first_block": "host or ancestor headroom", "sleep_ms": 4900},
            {"profile": "heavy-job", "admitted": False, "wait_ms": 1000, "spacing_seconds": 5,
             "reason": "2xlarge start spacing", "spacing_sleep_ms": 980, "retries": 3,
             "sleep_ms": 980, "first_block": "2xlarge start spacing"},
            {"profile": "heavy-job", "admitted": False, "wait_ms": 10000, "spacing_seconds": 4,
             "reason": "34 GiB admission threshold", "spacing_sleep_ms": 300, "retries": 9,
             "sleep_ms": 9500, "first_block": "2xlarge start spacing"},
        ]
        report = window.report()
        self.assertEqual(report["commands"]["union"]["denied"], 1)
        jobs = report["by_profile"]["2xlarge"]
        self.assertEqual(jobs["reasons"], {"spacing": 1, "threshold": 1})
        self.assertEqual(jobs["sleep_ms"], 15380)
        self.assertEqual(jobs["spacing"], {"seconds": {5: 2, 4: 1}, "sleep_ms": 3870,
                                           "admitted_after_wait": 1, "denied_after_wait": 2})
        self.assertNotIn("spacing", audit.waits(window.admissions[:1]))

    def test_snapshots_and_mirrors_never_add_an_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            t = "2020-01-01T00:00:00.000Z"
            second = audit.stamp(t)
            query = audit.Audit([second - 1, second, second + 1])
            with sqlite3.connect(home / "statev2.sqlite") as db:
                db.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id, updated_at)")
                db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (1,?)", (t,))
                db.execute("CREATE TABLE orchestration_v2_projection_turn_items (thread_id, type, updated_at, payload_json)")
                row = {"type": "command_execution", "status": "failed", "input": "medium-run secret",
                       "updatedAt": t, "output": "medium-run: legacy reservations",
                       "nativeItemRef": {"nativeId": "exec-1"}, "exitCode": 75}
                db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (1,?,?,?)",
                           (row["type"], t, json.dumps(row)))
            hook = "This job needs a 24 GiB, zero-swap scope."
            cmd = {"type": "CommandExecution", "id": "exec-1", "exit_code": 75,
                   "command": ["medium-run", "secret"], "aggregated_output": "medium-run: legacy reservations"}
            data = [
                {"type": "api-request-blob", "message": {"content": [{"type": "tool_result"}]}},
                {"type": "assistant", "timestamp": audit.iso(second-2), "message": {
                    "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": "secret"}]}},
                {"type": "user", "timestamp": t, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True, "content": hook}]}},
            ]
            claude = home / ".claude/projects/one.jsonl"
            claude.parent.mkdir(parents=True)
            claude.write_text("".join(json.dumps(r) + "\n" for r in data))
            codex = home / ".codex/sessions/two.jsonl"
            codex.parent.mkdir(parents=True)
            codex.write_text(json.dumps({"type": "event_msg", "timestamp": t, "payload": {"item": cmd}}) + "\n")
            backup = home / "audit/sessions/codex/copy.jsonl"
            backup.parent.mkdir(parents=True)
            backup.write_bytes(codex.read_bytes())
            provider = home / "logs/provider/events.test.log"
            provider.parent.mkdir(parents=True)
            event = {"event": {"payload": {"method": "hook/completed",
                                           "params": {"run": {"id": "abc", "text": hook}}}}}
            provider.write_text((f"[{t}]: " + json.dumps(event) + "\n") * 2)
            with patch.multiple(audit, HOME=home, T3=home, AUDIT=home/"audit"), \
                    patch.object(audit.history, "_path", return_value=home / "usage.sqlite3"):
                query.t3()
                query.transcripts()
                query.hooks()
                query.finish("codex", "after", second+1, "ok")
                result = query.report()
            self.assertNotIn("secret", json.dumps(result))
            self.assertNotIn("invalid_claude", result["coverage"])
            left, right = result["windows"]
            self.assertEqual(right["learning"]["state"], "missing")
            self.assertEqual(left["commands"]["union"]["outcomes"], 0)
            self.assertEqual(right["commands"]["union"]["breakdown"], {"legacy": 1, "hook": 1})
            self.assertEqual(right["commands"]["codex"]["denied"], 1)
            self.assertEqual(right["provider_hook_blocks"], {"24 GiB": 1})
            self.assertEqual(result["coverage"]["mirrored"], 1)
