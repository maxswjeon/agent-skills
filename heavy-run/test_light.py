"""Three-way routing. Commands are hook data only."""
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
        runner = "light-run" if "light-run" in reason else "heavy-run"
        self.assertIn(f'"$HOME/.local/bin/{runner}"', reason)
        self.assertIn("1 GiB" if runner == "light-run" else "24 GiB", reason)
        return runner

    def test_light(self) -> None:
        for command in [
            inline('import json; d=json.load(open("data.json")); print([k for k in d])'),
            inline('from pathlib import Path; p=Path("a"); p.write_text(p.read_text().upper())'),
            inline('import re; print(re.sub("x", "y", "PRIVATE_TEXT"))'),
            "python - <<'PY'\nfor x in range(10): print(x)\nPY",
            "uv run python -c 'import json; print(json.dumps([1,2]))'",
            "python -m json.tool file.json",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.route(command), "light-run")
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
            inline('from pathlib import Path; print(list(Path(".").rglob("*")))'),
            inline('for path in paths: print(open(path).read())'),
            inline('print(open("a").read(),open("b").read())'),
            "python batch.py", "python -m trainer", "python -", "pnpm build", "pytest",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.route(command), "heavy-run")
                self.assertEqual(self.route("light-run " + command), "heavy-run")
                self.assertEqual(self.route("heavy-run " + command), "direct")

    def test_pipeline_and_nested_shell(self) -> None:
        light = inline('import json; print(json.dumps({"n":42}))')
        for command in [light + " | cat", "echo ok && " + light]:
            nested = "bash -o pipefail -c " + shlex.quote(command)
            self.assertEqual(self.route(nested), "light-run")
            self.assertEqual(self.route("light-run " + nested), "direct")
        for command in [light + " && python train.py", "pnpm build | " + light]:
            self.assertEqual(self.route(command), "heavy-run")
            self.assertEqual(self.route("light-run bash -c " + shlex.quote(command)), "heavy-run")
        self.assertEqual(self.route("light-run " + light + " && " + light), "light-run")
        self.assertEqual(self.route("light-run " + light + " | python train.py"), "heavy-run")
        self.assertEqual(self.route("echo light-run && " + light), "light-run")

    def test_local_queries_and_edits(self) -> None:
        with tempfile.TemporaryDirectory() as cwd:
            path = Path(cwd) / "file"
            path.write_text('{"a":[1]}')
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
