"""Memory tier routing. Commands are hook data only."""
import re
import shlex
import tempfile
import unittest
from pathlib import Path

import guard


def inline(source: str) -> str:
    return "python -c " + shlex.quote(source)


class RoutingTest(unittest.TestCase):
    def route(self, command: str, cwd: str | None = None) -> str:
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "tool_input": {"command": command}, "cwd": cwd}
        response = guard.decision(event)
        if response is None:
            return "direct"
        output = response["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertNotIn("updatedInput", output)
        reason = output["permissionDecisionReason"]
        self.assertNotIn("PRIVATE_TEXT", reason)
        limits = {
            "micro-run": "256 MiB",
            "small-run": "1 GiB",
            "medium-run": "4 GiB",
            "large-run": "8 GiB",
            "xlarge-run": "16 GiB",
            "2xlarge-run": "24 GiB",
        }
        match = re.search(r'\.local/bin/([^"/]+)', reason)
        if match is None:
            self.fail(f"missing wrapper path in {reason!r}")
        runner = match.group(1)
        self.assertIn(runner, limits)
        self.assertIn(f'"$HOME/.local/bin/{runner}"', reason)
        self.assertIn(limits[runner], reason)
        return runner

    def test_light(self) -> None:
        for command in [
            inline('import json; d=json.load(open("data.json")); print([k for k in d])'),
            inline('from pathlib import Path; p=Path("a"); p.write_text(p.read_text().upper())'),
            "python - <<'PY'\nfor x in range(10): print(x)\nPY",
            "python -m json.tool file.json",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.route(command), "small-run")
                self.assertEqual(self.route('"$HOME/.local/bin/light-run" ' + command), "direct")
                self.assertEqual(self.route("heavy-run " + command), "direct")

    def test_heavy(self) -> None:
        for command in [
            inline("import numpy as np; print(np.zeros(2))"), inline("from torch import nn"),
            inline("import pandas as pd; print(pd.read_csv('x'))"),
            inline('import sys,json; print(json.load(sys.stdin))'),
            inline("import sys; print(sys.stdin.read())"),
            inline("print('x' * 10**11)"), inline("print(list(range(100000000)))"),
            inline("import subprocess; subprocess.run(['build'])"),
            inline('exec(open("x").read())'),
            inline('from sys import stdin; print(stdin.read())'),
            inline('import sqlite3, torch; print(torch.__version__)'),
            "python batch.py", "python -m trainer", "python -", "pnpm build", "pytest",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.route(command), "2xlarge-run")
                self.assertEqual(self.route("light-run " + command), "2xlarge-run")
                self.assertEqual(self.route("heavy-run " + command), "direct")

    def test_parallel_tiers(self) -> None:
        groups = {
            "micro-run": [
                inline('import re; print(re.sub("x", "y", "PRIVATE_TEXT"))'),
                "uv run python -c 'import json; print(json.dumps([1,2]))'",
            ],
            "small-run": [inline('print(open("a").read().upper())')],
            "medium-run": [
                inline('import sqlite3; db=sqlite3.connect(":memory:")'),
                inline('from pathlib import Path; print(list(Path(".").rglob("*")))'),
                inline('for path in paths: print(open(path).read())'),
                inline('print(open("a").read(),open("b").read())'),
            ],
            "large-run": [],
            "xlarge-run": [],
            "2xlarge-run": ["python -m trainer", "pytest", "pnpm build"],
        }
        for index, (name, commands) in enumerate(groups.items()):
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(self.route(command), name)
                    for i, runner in enumerate(groups):
                        expected = name if i < index else "direct"
                        self.assertEqual(self.route(runner + " " + command), expected)
                        pipeline = " bash -o pipefail -c " + shlex.quote(command + " | cat")
                        self.assertEqual(self.route(runner + pipeline), expected)

    def test_explicit_bounded_script(self) -> None:
        self.assertEqual(self.route("python3 -I scan.py"), "2xlarge-run")
        self.assertEqual(self.route("light-run python3 -I scan.py"), "2xlarge-run")
        self.assertEqual(self.route("medium-run python3 -I scan.py"), "direct")
        self.assertEqual(self.route("large-run python3 -I scan.py"), "direct")
        self.assertEqual(self.route("xlarge-run python3 -I scan.py"), "direct")
        self.assertEqual(self.route("medium-run python3 -I scan.py && python train.py"), "2xlarge-run")
        self.assertEqual(self.route("large-run python -c 'import torch'"), "2xlarge-run")

    def test_legacy_aliases_and_canonical_names(self) -> None:
        self.assertEqual(
            guard.WRAPPERS,
            {
                "micro-run": guard.Scope.MICRO,
                "small-run": guard.Scope.SMALL,
                "light-run": guard.Scope.SMALL,
                "medium-run": guard.Scope.MEDIUM,
                "large-run": guard.Scope.LARGE,
                "xlarge-run": guard.Scope.XLARGE,
                "2xlarge-run": guard.Scope.XXLARGE,
                "heavy-run": guard.Scope.XXLARGE,
            },
        )
        light = inline('print(open("a").read().upper())')
        heavy = "pnpm build"
        self.assertEqual(self.route("light-run " + light), "direct")
        self.assertEqual(self.route("small-run " + light), "direct")
        self.assertEqual(self.route("heavy-run " + heavy), "direct")
        self.assertEqual(self.route("2xlarge-run " + heavy), "direct")
        self.assertEqual(self.route("large-run " + heavy), "2xlarge-run")
        self.assertEqual(self.route("xlarge-run " + heavy), "2xlarge-run")

    def test_pipeline_and_nested_shell(self) -> None:
        light = inline('import json; print(json.load(open("input.json")).keys())')
        for command in [light + " | cat", "echo ok && " + light]:
            nested = "bash -o pipefail -c " + shlex.quote(command)
            self.assertEqual(self.route(nested), "small-run")
            self.assertEqual(self.route("light-run " + nested), "direct")
        for command in [light + " && python train.py", "pnpm build | " + light]:
            self.assertEqual(self.route(command), "2xlarge-run")
            self.assertEqual(self.route("light-run bash -c " + shlex.quote(command)), "2xlarge-run")
        self.assertEqual(self.route("light-run " + light + " && " + light), "small-run")
        self.assertEqual(self.route("light-run " + light + " | python train.py"), "2xlarge-run")
        self.assertEqual(self.route("echo light-run && " + light), "small-run")

    def test_local_queries_and_edits(self) -> None:
        with tempfile.TemporaryDirectory() as cwd:
            path = Path(cwd) / "file"
            path.write_text('{"a":[1]}')
            query = inline('import json; print(json.load(open("file"))["a"])')
            micro = inline("import json; print(json.dumps([1]))")
            mixed = f"cd {shlex.quote(cwd)} && {query} && {micro}"
            self.assertEqual(self.route(mixed, cwd), "small-run")
            self.assertEqual(self.route("light-run bash -o pipefail -c " + shlex.quote(mixed), cwd), "direct")
            self.assertEqual(self.route(micro + " | cat", cwd), "micro-run")
            for source in [
                'import json; d=json.load(open("file")); print(d["a"][0])',
                'import json; from pathlib import Path; d=json.loads(Path("file").read_text()); print(len(d))',
                'import json; print(json.load(open("file")).get("a", ""))',
                's=open("file").read(); print(len(s), s[:100])',
                'p="file"; s=open(p).read(); i=s.index("a"); open(p,"w").write(s[:i]+"b"+s[i+1:])',
            ]:
                with self.subTest(source=source):
                    self.assertEqual(self.route(inline(source), cwd), "direct")
                    self.assertNotEqual(self.route(inline(source)), "direct")
                    path.write_bytes(b"x" * (256*1024+1))
                    self.assertNotEqual(self.route(inline(source), cwd), "direct")
                    path.write_text('{"a":[1]}')
            for source in [
                'import json; print(json.load(open("file"),object_hook=exec))',
                'import json; print(json.load(open("file"))["a"]*99999999)',
                's=open("file").read(); open("other","w").write(s[:1]+"x"+s[1:])',
                's=open("file").read(); print(s[:4097])',
            ]:
                self.assertNotEqual(self.route(inline(source), cwd), "direct")
