"""Run the actual hook against disposable manifests. Never run the payloads."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import guard
from measured_jobs import measured_runner

BUILD = "pnpm --filter @example/ui build"
TEST = "pnpm --filter @example/ui test --maxWorkers=2"
RUST = "cargo test --frozen -p example -j 2"
PYTEST = "python -m pytest"
CODEX = {"turn_id": "turn", "tool_use_id": "call_abc", "transcript_path": "/logs/rollout-1.jsonl"}
CLAUDE = {"permission_mode": "default", "tool_use_id": "toolu_abc"}


class MeasuredTest(unittest.TestCase):
    def setUp(self) -> None:
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.root = self.home / "app"
        (self.root / ".git").mkdir(parents=True)
        self.manifest = self.root / "manifest"
        self.manifest.write_bytes(b"measured")
        self.config = self.home / ".config/heavy-run/jobs.json"
        self.config.parent.mkdir(parents=True)
        self.jobs = [{
            "argv": cmd.split(),
            "runner": "large-run" if cmd == TEST else "medium-run",
            "sha256": {"manifest": hashlib.sha256(b"measured").hexdigest()},
            "requires": [],
        } for cmd in (BUILD, TEST, RUST, PYTEST)]
        self.save()

    def save(self) -> None:
        project = {"root": str(self.root), "jobs": self.jobs}
        self.config.write_text(json.dumps({"version": 1, "projects": [project]}))
        self.config.chmod(0o600)

    def scope(self, cmd: str, root: Path | None = None) -> guard.Scope:
        return guard.required_scope(cmd, cwd=str(root or self.root))

    def hook(self, cmd: str, client: dict, **tool: object) -> dict:
        event = {
            **client, "hook_event_name": "PreToolUse", "tool_name": "Bash",
            "cwd": str(self.root), "tool_input": {"command": cmd, **tool},
        }
        result = subprocess.run(
            [sys.executable, "-I", guard.__file__], input=json.dumps(event), check=True,
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)["hookSpecificOutput"] if result.stdout else {}

    def test_client_rewrites_keep_tool_fields_and_do_not_stack(self) -> None:
        for client in (CLAUDE, CODEX):
            result = self.hook(TEST, client, timeout=2500, description="run test")
            wrapped = f"{guard.AUTO} {TEST}"
            self.assertEqual(result["updatedInput"], {
                "command": wrapped, "timeout": 2500, "description": "run test",
            })
            if client is CODEX:
                self.assertEqual(result["permissionDecision"], "allow")
            else:
                self.assertNotIn("permissionDecision", result)
            self.assertEqual(self.hook(wrapped, client), {})
            self.assertEqual(self.hook("large-run " + TEST, client), {})
            self.assertEqual(self.hook("2xlarge-run " + TEST, client), {})
            denied = self.hook("medium-run " + TEST, client)
            self.assertIn("/large-run", denied["permissionDecisionReason"])
            self.assertNotIn("updatedInput", denied)

    def test_no_approval_on_unknown_clients_or_auto_mode(self) -> None:
        self.assertNotIn("permissionDecision", self.hook(BUILD, {**CLAUDE, "turn_id": "turn"}))
        for client in ({}, {**CLAUDE, "permission_mode": "auto"},
                       {**CODEX, "transcript_path": None}):
            result = self.hook(BUILD, client)
            self.assertEqual(result["permissionDecision"], "deny")
            self.assertIn("/medium-run", result["permissionDecisionReason"])
            self.assertNotIn("updatedInput", result)

    def test_locations_and_preserved_cd(self) -> None:
        self.assertEqual(guard.required_scope(BUILD), guard.Scope.HEAVY)
        self.assertEqual(self.scope(BUILD, self.home), guard.Scope.HEAVY)
        self.assertEqual(self.scope(BUILD, self.root / "sub"), guard.Scope.HEAVY)
        other = self.home / "other/app"
        (other / ".git").mkdir(parents=True)
        (other / "manifest").write_bytes(b"measured")
        self.assertIsNone(measured_runner(BUILD.split(), str(other)))
        result = self.hook(BUILD, CODEX, workdir=str(other))
        self.assertIn("/2xlarge-run", result["permissionDecisionReason"])
        prefix = f"cd {self.root} && "
        result = self.hook(prefix + BUILD, CLAUDE, workdir=str(other))
        self.assertEqual(result["updatedInput"]["command"], f"{prefix}{guard.AUTO} {BUILD}")

    def test_git_linked_checkout_requires_both_directions(self) -> None:
        other = self.home / "worktree"
        other.mkdir()
        (other / "manifest").write_bytes(b"measured")
        entry = self.root / ".git/worktrees/demo"
        entry.mkdir(parents=True)
        (other / ".git").write_text(f"gitdir: {entry}\n")
        (entry / "commondir").write_text("../..\n")
        (entry / "gitdir").write_text("/another/checkout/.git\n")
        self.assertEqual(self.scope(BUILD, other), guard.Scope.HEAVY)
        (entry / "gitdir").write_text(f"{other}/.git\n")
        self.assertEqual(self.scope(BUILD, other), guard.Scope.MEDIUM)

    def test_exact_argv_only(self) -> None:
        venv = self.root / ".venv/bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(sys.executable)
        self.assertEqual(self.scope("./.venv/bin/python -m pytest"), guard.Scope.MEDIUM)
        self.assertEqual(self.scope("other/bin/python -m pytest"), guard.Scope.HEAVY)
        for cmd in (BUILD, PYTEST, RUST, BUILD.replace("@example/ui", "'@example/ui'")):
            self.assertEqual(self.scope(cmd), guard.Scope.MEDIUM)
            self.assertEqual(self.scope('"$HOME/.local/bin/medium-run" ' + cmd), guard.Scope.DIRECT)
            self.assertEqual(self.scope("small-run " + cmd), guard.Scope.MEDIUM)
        self.assertEqual(self.scope(TEST), guard.Scope.LARGE)
        for cmd in (
            TEST.split(" --max")[0], TEST[:-1] + "3", TEST + " --coverage", BUILD + " --force",
            BUILD.replace("@example/ui", "@example/ui --filter @example/lib"),
            BUILD.replace("@example/ui", "$APP"), "pnpm -r build", "pnpm build",
            RUST[:-1] + "8", RUST.replace(" --frozen", ""), PYTEST + " -n auto",
            "X=1 " + BUILD, "cd . && " + BUILD, BUILD + " | tail", BUILD + " # x",
            BUILD + " && true", BUILD + " > file", BUILD + "\n" + TEST,
            "bash -c '" + BUILD + "'", "env " + BUILD, BUILD + "; python train.py",
        ):
            with self.subTest(command=cmd):
                self.assertEqual(self.scope(cmd), guard.Scope.HEAVY)

    def test_metadata_and_prerequisites(self) -> None:
        self.jobs[0]["requires"] = ["generated"]
        self.save()
        self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
        generated = self.root / "generated"
        generated.symlink_to(self.manifest)
        self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
        generated.unlink()
        os.mkfifo(generated)
        self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
        generated.unlink()
        generated.write_bytes(b"ready")
        self.assertEqual(self.scope(BUILD), guard.Scope.MEDIUM)
        self.manifest.write_bytes(b"edited")
        self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
        self.assertEqual(self.scope("medium-run " + BUILD), guard.Scope.HEAVY)

    def test_unusable_policy_falls_back(self) -> None:
        self.config.chmod(0o666)
        self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
        for key, value in (("requires", ["../outside"]), ("runner", "micro-run"), ("sha256", {})):
            old = self.jobs[0][key]
            self.jobs[0][key] = value
            self.save()
            self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
            self.jobs[0][key] = old
        for policy in ("{", "[]", "null", '{"version":2}', "0" * 300_000):
            self.config.write_text(policy)
            self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
        self.config.unlink()
        self.assertEqual(self.scope(BUILD), guard.Scope.HEAVY)
