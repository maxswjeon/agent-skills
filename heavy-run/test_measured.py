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
import history
from measured_jobs import family, measured_runner, select_job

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

    def enable_learning(self) -> Path:
        manifest = self.root / "packages/app/package.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(b"{}")
        policy = json.loads(self.config.read_bytes())
        policy["projects"][0]["learn"] = {
            "pnpm": ["manifest", "packages/*/package.json"], "cargo": ["manifest"], "pytest": ["manifest"]
        }
        self.config.write_text(json.dumps(policy))
        return manifest

    def key(self, cmd: str) -> str:
        job = select_job(cmd.split(), str(self.root))
        assert job and job.key
        return job.key

    def test_new_suite_learns_and_separates_different_inputs(self) -> None:
        package = self.enable_learning()
        cmd = "pnpm --filter @example/ui test --maxWorkers=3"
        key = self.key(cmd)
        self.assertEqual(self.hook(cmd, CODEX)["updatedInput"]["command"], f"{guard.AUTO} {cmd}")
        self.assertEqual(self.scope(cmd), guard.Scope.LARGE)
        for _ in range(3):
            history.finish(history.begin(key, "2xlarge-run"), 2**30, 0, "ok")
        self.assertEqual(self.scope(cmd), guard.Scope.MEDIUM)
        self.assertEqual(self.hook("medium-run " + cmd, CLAUDE), {})
        self.assertEqual(self.scope(cmd + " --coverage"), guard.Scope.LARGE)
        self.assertEqual(self.scope(cmd[:-1] + "4"), guard.Scope.LARGE)
        self.assertEqual(self.scope(cmd + " | tee out"), guard.Scope.HEAVY)
        with patch.dict(os.environ, NODE_OPTIONS="--max-old-space-size=5000"):
            self.assertEqual(self.scope(cmd), guard.Scope.LARGE)
        package.write_bytes(b"changed")
        self.assertEqual(self.scope(cmd), guard.Scope.LARGE)
        package.write_bytes(b"{}")
        self.assertEqual(self.scope(cmd), guard.Scope.MEDIUM)
        self.manifest.write_bytes(b"changed")
        self.assertEqual(self.scope(cmd), guard.Scope.LARGE)
        raw = (self.home / ".local/state/heavy-run/usage.sqlite3").read_bytes()
        self.assertNotIn(b"@example", raw)
        self.assertNotIn(os.fsencode(self.root), raw)

    def test_existing_budget_grows_after_pressure_and_new_dependencies_reset_it(self) -> None:
        self.enable_learning()
        key = self.key(BUILD)
        self.assertEqual(self.scope(BUILD), guard.Scope.MEDIUM)
        history.finish(history.begin(key, "medium-run"), 3500 * 1024**2, 0, "ok")
        self.assertEqual(self.scope(BUILD), guard.Scope.LARGE)
        self.assertIn("/large-run", self.hook("medium-run " + BUILD, CODEX)["permissionDecisionReason"])
        history.finish(history.begin(key, "large-run"), 8 * 1024**3, 0, "pressure")
        self.assertEqual(self.scope(BUILD), guard.Scope.XLARGE)
        self.manifest.write_bytes(b"new version")
        self.assertNotEqual(self.key(BUILD), key)
        self.assertEqual(self.scope(BUILD), guard.Scope.MEDIUM)

    def test_initial_profiles_and_preservation_of_known_large_jobs(self) -> None:
        self.jobs[0]["runner"] = "xlarge-run"
        self.save()
        self.enable_learning()
        with patch.dict(os.environ, PYTEST_ADDOPTS="", PYTEST_XDIST_AUTO_NUM_WORKERS=""):
            for cmd in ("pytest", "uv run python -m pytest -q", "pnpm --filter @example/new build",
                        "pnpm -F app run test --maxWorkers=1", "cargo test --frozen -p other -j 2"):
                self.assertEqual(self.scope(cmd), guard.Scope.MEDIUM, cmd)
        with patch.dict(os.environ, PYTEST_ADDOPTS="-n auto"):
            self.assertEqual(self.scope("pytest"), guard.Scope.LARGE)
        for cmd in ("pytest -n auto", "pnpm -r build", "pnpm --filter other test --maxWorkers=2",
                    "pnpm --filter other test", "cargo build --workspace", "cargo test -p example -j 8"):
            self.assertEqual(self.scope(cmd), guard.Scope.LARGE, cmd)
        self.assertEqual(self.scope(BUILD), guard.Scope.XLARGE)
        self.manifest.write_bytes(b"changed")
        self.assertEqual(self.scope(BUILD), guard.Scope.XLARGE)

    def test_supported_suites_and_exclusions(self) -> None:
        self.enable_learning()
        for cmd in ("pnpm -r build", "pnpm -F @example/ui run test", "pnpm test:coverage",
                    "pnpm --filter=@example/ui test", "cargo test --workspace", "cargo build --release",
                    "pytest", "pytest -q", "python3 -m pytest", "uv run pytest", "uv run python -m pytest"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(self.key(cmd))
                self.assertIn("updatedInput", self.hook(cmd, CODEX))
        for cmd in ("python script.py", "python -c print(1)", "pnpm test --watch", "cargo fmt",
                    "uv run python model.py", "sh -c pytest", "cargo build --manifest-path other"):
            self.assertIsNone(family(cmd.split()))
        self.assertEqual(self.hook("pytest tests/test_sample.py", CODEX), {})
        self.assertIsNone(select_job(["pnpm", "build"], str(self.home)))

    def test_opt_in_unittest_discovery_with_quoted_pattern(self) -> None:
        self.enable_learning()
        cmd = "/usr/bin/python3 -m unittest discover -s suite -p 'test_*.py'"
        self.assertIsNone(select_job(cmd.replace("'", "").split(), str(self.root)))
        policy = json.loads(self.config.read_bytes())
        policy["projects"][0]["learn"]["unittest"] = ["manifest"]
        self.config.write_text(json.dumps(policy))
        self.assertIsNotNone(self.key(cmd.replace("'", "")))
        for client in (CODEX, CLAUDE):
            self.assertEqual(self.hook(cmd, client)["updatedInput"]["command"], f"{guard.AUTO} {cmd}")
        self.assertEqual(self.scope(cmd), guard.Scope.LARGE)
        self.assertEqual(self.scope(cmd + " | tail"), guard.Scope.HEAVY)
        self.assertEqual(self.scope(cmd.replace("'", "")), guard.Scope.HEAVY)
        for source in ("python3 -m unittest tests.test_one", "python3 -m other discover",
                       "other/python -m unittest discover", "python3 -m unittest discover -s *"):
            self.assertIsNone(select_job(source.split(), str(self.root)))
        self.assertEqual(self.hook("python3 -m unittest tests.test_one", CODEX), {})
        self.assertEqual(self.hook(cmd.replace("test_*.py", "test_one.py"), CODEX), {})
        self.assertEqual(self.hook(cmd + " -k test_one", CLAUDE), {})

    def test_checkout_pytest_entry_points_preserve_argv_and_separate_keys(self) -> None:
        self.enable_learning()
        venv = self.root / ".venv/bin"
        venv.mkdir(parents=True)
        self.assertIsNone(select_job([".venv/bin/pytest"], str(self.root)))
        for exe in ("python", "pytest"):
            (venv / exe).symlink_to(sys.executable)
        commands = [".venv/bin/pytest -q", "./.venv/bin/pytest", f"{venv}/pytest",
                    f"{venv}/python -m pytest -q", "uv run -m pytest", "uv run --module pytest"]
        for cmd in commands:
            self.assertEqual(self.hook(cmd, CODEX)["updatedInput"]["command"], f"{guard.AUTO} {cmd}")
        self.assertEqual(len({self.key(cmd) for cmd in commands}), len(commands))
        for cmd in ("other/pytest", "/tmp/.venv/bin/pytest", "uv run -m train",
                    ".venv/bin/pytest --help", "uv run -m pytest --watch"):
            self.assertIsNone(select_job(cmd.split(), str(self.root)))
        self.assertEqual(self.hook(".venv/bin/pytest tests/test_a.py", CLAUDE), {})

    def test_owner_configured_python_service_uses_small_profile(self) -> None:
        service = self.root / ".omc/research/review"
        service.mkdir(parents=True)
        script = service / "review_app.py"
        script.write_bytes(b"print('review')\n")
        executable = self.root / ".venv/bin/python"
        executable.parent.mkdir(parents=True)
        executable.symlink_to(sys.executable)
        relative = "../../../.venv/bin/python"
        command = f"{relative} -Bu review_app.py"
        policy = json.loads(self.config.read_bytes())
        rule = {
            "cwd": str(service),
            "executable": str(executable),
            "argv": ["-Bu", "review_app.py"],
            "runner": "small-run",
            "sha256": {"review_app.py": hashlib.sha256(script.read_bytes()).hexdigest()},
            "requires": [],
        }
        policy["commands"] = [rule, {**rule, "argv": ["review_app.py"]}]
        self.config.write_text(json.dumps(policy))

        plain = f"{relative} review_app.py"
        for job in (command, command.replace(relative, str(executable)), plain):
            choice = select_job(job.split(), str(service))
            assert choice is not None
            self.assertEqual(choice.runner, "small-run")
            for client in (CODEX, CLAUDE):
                result = self.hook(job, client, workdir=str(service))
                self.assertEqual(result["updatedInput"]["command"], f"{guard.AUTO} {job}")
        prefix = f"cd {service} && "
        result = self.hook(prefix + command, CLAUDE, workdir=str(self.home))
        self.assertEqual(result["updatedInput"]["command"], f"{prefix}{guard.AUTO} {command}")
        self.assertEqual(self.hook("small-run " + command, CODEX, workdir=str(service)), {})
        nohup = f"nohup {guard.AUTO} {command} >review.log 2>&1 &"
        self.assertEqual(guard.required_scope(nohup, cwd=str(service)), guard.Scope.DIRECT)
        previous = nohup.replace("auto-run", "medium-run")
        self.assertEqual(guard.required_scope(previous, cwd=str(service)), guard.Scope.DIRECT)

        for wrong, directory in (
            (command.replace("-Bu", "-B"), service),
            ("python -Bu review_app.py", service),
            (command, self.root),
        ):
            result = self.hook(wrong, CODEX, workdir=str(directory))
            self.assertNotIn("updatedInput", result)
            self.assertIn("/2xlarge-run", result["permissionDecisionReason"])
        script.write_bytes(b"print('changed')\n")
        result = self.hook(command, CODEX, workdir=str(service))
        self.assertNotIn("updatedInput", result)
        self.assertIn("/2xlarge-run", result["permissionDecisionReason"])

    def test_bad_configured_services_do_not_disable_other_learning(self) -> None:
        policy = json.loads(self.config.read_bytes())
        policy["commands"] = [
            {"cwd": str(self.home / "missing"), "executable": "/missing/python",
             "argv": ["service.py"], "runner": "small-run", "sha256": {"service.py": "0"},
             "requires": []},
            {"cwd": "../relative", "argv": "bad"},
            None,
        ]
        self.config.write_text(json.dumps(policy))
        self.assertEqual(measured_runner(BUILD.split(), str(self.root)), "medium-run")

        service = self.root / "service"
        service.mkdir()
        script = service / "service.py"
        script.write_text("pass\n")
        executable = self.root / ".venv/bin/python"
        executable.parent.mkdir(parents=True)
        executable.symlink_to(sys.executable)
        alias = self.root / "alternate-python"
        alias.symlink_to(sys.executable)
        policy["commands"] = [{
            "cwd": str(service), "executable": str(executable),
            "argv": ["service.py"], "runner": "small-run",
            "sha256": {"service.py": hashlib.sha256(script.read_bytes()).hexdigest()}, "requires": [],
        }]
        self.config.write_text(json.dumps(policy))
        self.assertIsNone(select_job([str(alias), "service.py"], str(service)))
        self.assertEqual(measured_runner([str(executable), "service.py"], str(service)), "small-run")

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
