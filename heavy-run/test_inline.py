"""Regression tests for narrowly allowed inline Python file operations."""

import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest.mock import mock_open, patch

import guard


def inline(code: str) -> str:
    return "python -c " + shlex.quote(code)


class InlinePythonTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.cwd = Path(self.temp.name)
        (self.cwd / "small.txt").write_text("alpha alpha\n", encoding="utf-8")
        (self.cwd / "limit.txt").write_bytes(b"z" * (256 * 1024))
        with (self.cwd / "large.txt").open("wb") as stream:
            stream.truncate(256 * 1024 + 1)
        (self.cwd / "sub").mkdir()
        (self.cwd / "sub" / "file.txt").write_text("alpha\n", encoding="utf-8")
        (self.cwd / "linked.txt").symlink_to("small.txt")
        (self.cwd / "linked-parent").symlink_to("sub", target_is_directory=True)
        os.mkfifo(self.cwd / "pipe")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def decision(self, command: str, cwd: Path | str | None = None):
        event = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
        }
        if cwd is not None:
            event["cwd"] = str(cwd)
        return guard.decision(event)

    def assert_allowed(self, command: str, cwd: Path | str | None = None) -> None:
        self.assertIsNone(self.decision(command, self.cwd if cwd is None else cwd))

    def assert_denied(self, command: str, cwd: Path | str | None = None) -> None:
        result = self.decision(command, self.cwd if cwd is None else cwd)
        self.assertIsNotNone(result)
        self.assertEqual(
            result["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )

    def test_allows_bounded_metadata_and_reads(self) -> None:
        self.assert_allowed(inline('import sys; v=sys.version; print(v)'))
        self.assert_allowed(inline('import os; p="missing"; print(os.path.exists(p))'))
        self.assert_allowed(inline('import platform; v=platform.python_version(); print(v)'))
        self.assert_allowed(inline(
            'from pathlib import Path; p=Path("small.txt"); '
            'print(p.exists(), p.is_file(), p.stat().st_size)'
        ))
        self.assert_allowed(inline(
            'p="small.txt"; print(len(open(p).read(4096)))'
        ))
        self.assert_allowed(inline(
            'p="large.txt"; print(len(open(p).read(4096)))'
        ))
        self.assert_allowed(inline('print(open("large.txt","rb").readline(1024))'))
        self.assert_allowed(
            "printf data | " + inline(
                "import sys; print(len(sys.stdin.read(4096)))"
            )
        )

    def test_allows_one_small_same_file_edit(self) -> None:
        self.assert_allowed(inline(
            'p="small.txt"; s=open(p).read(); assert "alpha" in s; '
            'assert s.count("alpha") == 2; '
            's=s.replace("alpha","beta",1); open(p,"w").write(s)'
        ))
        self.assert_allowed(
            "python - <<'PY'\n"
            "from pathlib import Path\n"
            'p = Path("small.txt")\n'
            "s = p.read_text(encoding='utf-8')\n"
            "assert 'alpha' in s\n"
            "p.write_text(s.replace('alpha', 'beta', 1), encoding='utf-8')\n"
            "PY"
        )
        self.assert_allowed(inline(
            'p="limit.txt"; s=open(p).read(); '
            'open(p,"w").write(s.replace("z","y",1))'
        ))

    def test_file_edit_requires_safe_existing_regular_file(self) -> None:
        template = (
            'p={path!r}; s=open(p).read(); '
            'open(p,"w").write(s.replace("a","b",1))'
        )
        for path in (
            "large.txt",
            "missing.txt",
            "linked.txt",
            "linked-parent/file.txt",
            "pipe",
            "sub",
            "sub/../small.txt",
            "/proc/self/status",
            "/dev/zero",
        ):
            with self.subTest(path=path):
                self.assert_denied(inline(template.format(path=path)))

    def test_metadata_only_and_mount_checks(self) -> None:
        edit = inline('p="small.txt"; s=open(p).read(); open(p,"w").write(s.replace("a","b"))')
        root = "1 0 1:1 / / rw - ext4 /dev/root rw\n"
        with patch("builtins.open", mock_open(read_data=root)) as files:
            self.assert_allowed(edit)
            self.assertEqual([call.args[0] for call in files.call_args_list], ["/proc/self/mountinfo"])
        remote = f"2 1 2:1 / {self.cwd} rw - nfs4 remote rw\n"
        with patch("builtins.open", mock_open(read_data=root + remote)):
            self.assert_denied(edit)
        with patch("builtins.open", side_effect=OSError):
            self.assert_denied(edit)

    def test_workdir_takes_precedence(self) -> None:
        code = 'p="small.txt"; s=open(p).read(); open(p,"w").write(s.replace("a","b"))'
        tool = {"command": inline(code), "workdir": str(self.cwd)}
        event = {"tool_name": "Bash", "hook_event_name": "PreToolUse",
                 "cwd": str(self.cwd / "sub"), "tool_input": tool}
        self.assertIsNone(guard.decision(event))
        event["cwd"] = str(self.cwd)
        for path in ("relative", str(self.cwd / "sub")):
            tool["workdir"] = path
            self.assertIsNotNone(guard.decision(event))

    def test_denies_dynamic_or_unbounded_input(self) -> None:
        commands = [
            inline('import sys; p=sys.argv[1]; s=open(p).read(); open(p,"w").write(s)'),
            inline('print(open("small.txt").read())'),
            inline('print(open("large.txt").read()[:4096])'),
            inline('print(open("large.txt").read(-1))'),
            inline('print(open("large.txt").read(len("x")))'),
            inline('print(open("large.txt").read(1024), open("small.txt").read(10))'),
            inline('p="small.txt"; s=open(p).read(); open(p,"w").write(s)'),
            inline('p="small.txt"; s=open(p).read(); open("other.txt","w").write(s.replace("a","b"))'),
            inline('p="small.txt"; s=open(p).read(); open(p,"w").write(s.replace("a","b",len(s)))'),
            inline('p="small.txt"; s=open(p).read(); open(p,"w").write(s.replace("","abc"))'),
            inline('p="small.txt"; s=open(p).read(); open(p,"w").write(s.replace("a","12345").replace("1","12345"))'),
            inline('p="small.txt"; s=open(p).read(); open(p,"w").write(s.replace("a","b")); exec(s)'),
            inline("import json, sys; print(json.load(sys.stdin))"),
            "printf data | " + inline("import sys; print(sys.stdin.read())"),
            "printf data | " + inline("import sys; print(sys.stdin.read(4097))"),
            inline('p="limit.txt"; s=open(p).read(); '
                   'open(p,"w").write(s.replace("z","0123456789abcdefg"))'),
            inline('p="small.txt"; s=open(p).read(); '
                   'open("other.txt","w").write(s)'),
        ]
        for command in commands:
            with self.subTest(command=command[:80]):
                self.assert_denied(command)

    def test_denies_computation_processes_and_large_imports(self) -> None:
        commands = [
            inline("for i in range(1000000): print(i)"),
            inline('import subprocess; subprocess.run(["worker"])'),
            inline('import pandas as pd; pd.read_csv("small.txt")'),
            inline("import numpy as np; print(np.zeros(10))"),
            inline("import torch; print(torch.zeros((10000,10000)))"),
        ]
        for command in commands:
            with self.subTest(command=command[:80]):
                self.assert_denied(command)

    def test_cwd_must_be_known_and_unambiguous(self) -> None:
        edit = inline(
            'p="small.txt"; s=open(p).read(); '
            'open(p,"w").write(s.replace("alpha","beta",1))'
        )
        self.assertIsNotNone(self.decision(edit))
        self.assert_denied(edit, cwd="")
        self.assert_denied(edit, cwd=self.cwd / "missing-directory")
        self.assert_denied("cd sub && " + edit)
        self.assert_denied("env -C sub " + edit)
        self.assert_denied("uv --directory sub run " + edit)
        self.assert_denied("bash -c " + shlex.quote(edit))

    def test_other_heavy_command_in_chain_still_denies(self) -> None:
        edit = inline(
            'p="small.txt"; s=open(p).read(); '
            'open(p,"w").write(s.replace("alpha","beta",1))'
        )
        self.assert_denied(edit + " && python train.py")
        self.assert_allowed(edit + " && git diff")
        self.assert_allowed(f"cd {self.cwd} && " + edit + " && git diff", self.cwd / "sub")
        self.assert_allowed(f'cd "{self.cwd}" && ' + edit, self.cwd / "sub")
        self.assert_denied(f"cd {self.cwd}/sub && " + edit)
        self.assert_denied(f"cd {self.cwd}; " + edit)
        self.assert_denied(f"cd {self.cwd} && " + edit + " && python train.py")
        self.assert_denied('cd "$HOME" && ' + edit)

    def test_only_quoted_heredoc_allows_literal_shell_syntax(self) -> None:
        body = ('p="small.txt"\ns=open(p).read()\n'
                'open(p,"w").write(s.replace("alpha", "`$HOME`", 1))\nPY\n')
        self.assert_allowed("python - <<'PY'\n" + body + "git diff")
        self.assert_allowed('python - <<"PY"\n' + body)
        self.assert_denied("python - <<PY\n" + body)
        self.assert_denied("python - <<'PY'\n" + body + "python train.py")


if __name__ == "__main__":
    unittest.main()
