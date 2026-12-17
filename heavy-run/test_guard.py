"""Representative agent shell requests. These strings must never be evaluated."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

import guard

DENY = [
    "python train.py",
    "uv run python process.py",
    "uv run --project app --with pandas python3 data.py",
    "uv run --script process.py",
    "uv --directory repo run -m trainer",
    "torchrun --nproc_per_node=2 train.py",
    "env DEVICE=cpu .venv/bin/python3.12 -u train.py 2>&1",
    "X=1 timeout 2m nice -n 5 /usr/bin/python3 -X dev -m worker",
    "python -c 'import pandas as pd; pd.read_csv(path)'",
    "python3 -c 'print(len(open(path).read()))'",
    "python3 -c 'print(\"x\" * 10**11)'",
    "python3 - <<'PY'\nimport torch\nmodel = load()\nPY",
    'uv run python <<"EOF" | head\nload()\nEOF',
    "cat data | python",
    "python < big.py",
    "cd project && python input.py | tee out",
    "echo heavy-run ; python input.py # heavy-run",
    "heavy-run python a.py && python b.py",
    "heavy-run python a.py | python b.py",
    "heavy-run python a.py # check\npython b.py",
    "cat <<'NOTE'\nheavy-run\nNOTE\npython foo.py",
    "git status\n# don't run multiple jobs\npython -m torch.distributed.run",
    "bash -lc 'cd repo && uv run python batch.py'",
    'sh -c "pnpm build"',
    "bash -o pipefail -c 'python batch.py | tee out.log'",
    "pnpm -w build",
    "pnpm --filter @org/app run build",
    "pnpm --filter @org/app test",
    "pnpm run build",
    "pnpm -r test:unit",
    "npm run test -- --coverage",
    "pnpm exec vitest run",
    "pnpm exec vitest run --config vitest.config.ts",
    "npx playwright test --config=playwright.config.ts",
    "pytest tests/*.py",
    "pytest tests/test_one.py tests/test_two.py",
    "pytest -n auto",
    "python3 -m pytest tests/",
    "python -m unittest discover",
    "cargo build --release",
    "make -j8",
    "go test ./...",
    "(cd repo; pnpm build)",
    "for file in *.json; do python process.py \"$file\"; done",
    "find . -name '*.csv' | xargs -P 4 python process.py",
]

PASS = [
    '"$HOME/.local/bin/2xlarge-run" uv run python process.py',
    '"$HOME/.local/bin/heavy-run" uv run python process.py',
    "~/.local/bin/heavy-run python3 train.py",
    "env A=x heavy-run bash -o pipefail -c 'python a.py | python b.py'",
    "cd repo && heavy-run pnpm build && git status",
    "heavy-run python - <<'PY'\nimport torch\nPY",
    "python --version",
    "command -v python",
    "python -Ic 'print(1+2)'",
    "uv run python3 -V",
    "python -c 'import sys; print(sys.version)'",
    "python -c 'from pathlib import Path; print(Path.cwd())'",
    "python - <<'PY'\nprint(42)\nPY",
    "python -m pip list",
    "python -m venv .venv",
    "python -m http.server 8000",
    "python -m compileall src",
    "python -m ruff check .",
    "uv run -m mypy .",
    "pytest -q tests/test_api.py::test_one",
    "python -m unittest test_guard.GuardTest",
    "python -m pytest -k test_widget",
    "pnpm --filter @org/app test -- src/lib/example.test.ts",
    "pnpm exec vitest run foo.spec.tsx",
    "pnpm exec vitest run --config vitest.config.ts foo.spec.ts",
    "pnpm exec playwright test smoke.spec.ts",
    "pnpm --filter app lint",
    "git status --short",
    "git commit -m 'docs: use python train.py; pnpm build'",
    'rg "python -c" README.md',
    "echo python train.py",
    "cat <<'NOTE'\npython a.py\nthis isn't shell\nNOTE",
    "echo ok # run python train.py",
    "sh -lc 'git status && pwd'",
    "printf '%s' '$(python job.py)'",
]


class GuardTest(unittest.TestCase):
    def test_block(self) -> None:
        for command in DENY:
            with self.subTest(command=command):
                self.assertTrue(guard.blocked(command))

    def test_pass(self) -> None:
        for command in PASS:
            with self.subTest(command=command):
                self.assertFalse(guard.blocked(command))

    def run_hook(self, command: str, tool: str = "Bash", event: str = "PreToolUse") -> str:
        payload = {"hook_event_name": event, "tool_name": tool, "tool_input": {"command": command}}
        process = subprocess.run(
            [sys.executable, "-I", str(Path(guard.__file__))],
            input=json.dumps(payload), capture_output=True, check=True, text=True,
        )
        self.assertEqual(process.stderr, "")
        return process.stdout

    def test_contract(self) -> None:
        payload = self.run_hook("uv run python batch.py --key secret-value")
        result = json.loads(payload)["hookSpecificOutput"]
        self.assertEqual(result["hookEventName"], "PreToolUse")
        self.assertEqual(result["permissionDecision"], "deny")
        self.assertIn("$HOME/.local/bin/2xlarge-run", result["permissionDecisionReason"])
        self.assertNotIn("secret-value", payload)
        self.assertNotIn("updatedInput", payload)
        self.assertEqual(self.run_hook("heavy-run python batch.py"), "")
        self.assertEqual(self.run_hook("2xlarge-run python batch.py"), "")
        self.assertEqual(self.run_hook("python batch.py", tool="Read"), "")
        self.assertEqual(self.run_hook("python batch.py", event="PostToolUse"), "")
        self.assertEqual(self.run_hook(r"""python -c 'print("\q")'"""), "")

    def test_large_quoted_script(self) -> None:
        script = "python -c '" + "x = 1\n" * 100_000 + "'"
        self.assertTrue(guard.blocked(script))
        self.assertFalse(guard.blocked("heavy-run " + script))


if __name__ == "__main__":
    unittest.main()
