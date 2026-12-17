"""Shared Codex and Claude Code PreToolUse guard. Never execute the input."""
import ast
import json
import os
import re
import sys
import warnings
from dataclasses import dataclass, field

RETRY = (
    'This job needs the shared 24 GiB, zero-swap scope. Retry with '
    '"$HOME/.local/bin/heavy-run" before the outer command. For a pipeline, use '
    '"$HOME/.local/bin/heavy-run" bash -o pipefail -c \'...\'. '
    'If busy, wait. If the user bus is blocked, request normal approval for the '
    'wrapped command. Never retry without the limit.'
)

# Keep quoted arguments together, including multiline shell programs. A here-doc
# is input to its declaring command, never a new series of shell commands.
TOKEN = re.compile(r"""
    (?P<comment>\#[^\n]*) |
    (?P<redirect>\d*(?:<<<|<<-?|>>?|<)[&]?) |
    (?P<separator>[\n;|&()]) |
    (?P<word>(?:[^\s;|&()<>'"\\]|\\.|'[^']*'|"(?:[^"\\]|\\.)*")+)
""", re.VERBOSE | re.DOTALL)
QUOTED = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.""", re.DOTALL)


def unquote(match: re.Match[str]) -> str:
    """Remove shell quoting in chunks, even for long pasted scripts."""
    token = match.group()
    if token[0] == "\\":
        return token[1:]
    if token[0] == '"':
        return re.sub(r'\\(["\\$`])', r'\1', token[1:-1])
    return token[1:-1]


@dataclass
class Command:
    args: list[str] = field(default_factory=list)
    stdin: str | None = None


def commands(source: str) -> list[Command]:
    source = source.replace("\\\n", "")
    parts = [Command()]
    pending: list[tuple[Command, str, bool]] = []
    pos, redirect = 0, ""
    while match := TOKEN.search(source, pos):
        pos = match.end()
        token = match.group()
        if match.lastgroup == "separator":
            if token == "\n":
                for owner, end, strip_tabs in pending:
                    prefix = r"^\t*" if strip_tabs else "^"
                    stop = re.compile(prefix + re.escape(end) + r"$", re.MULTILINE).search(source, pos)
                    owner.stdin = source[pos:stop.start() if stop else None]
                    pos = stop.end() if stop else len(source)
                pending.clear()
            if parts[-1].args:
                parts.append(Command())
            redirect = ""
        elif match.lastgroup == "redirect":
            redirect = token.lstrip("0123456789")
        elif match.lastgroup == "word":
            word = QUOTED.sub(unquote, token)
            if redirect in ("<<", "<<-"):
                pending.append((parts[-1], word, redirect == "<<-"))
            elif redirect == "<<<":
                parts[-1].stdin = word
            elif not redirect:
                parts[-1].args.append(word)
            redirect = ""
    return [part for part in parts if part.args]


def probe(code: str | None) -> bool:
    """Exempt small constant/metadata probes. Treat unknown Python as a job."""
    if code is None or len(code) > 1024:
        return False
    try:
        # Parsing historical scripts with legacy escapes can emit SyntaxWarning.
        # The hook must never echo a fragment of the command to stderr.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
            if any(name.split(".")[0] not in sys.stdlib_module_names for name in names):
                return False
        elif isinstance(node, ast.Call):
            if ast.unparse(node.func) not in {
                "print", "len", "type", "str", "repr", "getattr", "dir",
                "os.getcwd", "os.cpu_count", "platform.python_version", "platform.platform",
                "importlib.util.find_spec", "importlib.metadata.version", "shutil.which",
                "Path", "pathlib.Path", "Path.cwd", "pathlib.Path.cwd",
            }:
                return False
        elif not isinstance(node, (
            ast.Module, ast.alias, ast.Expr, ast.Constant, ast.Name, ast.Load,
            ast.Attribute, ast.Subscript, ast.Slice, ast.List, ast.Tuple, ast.Dict,
            ast.BinOp, ast.Add, ast.Sub, ast.UnaryOp, ast.UAdd, ast.USub, ast.keyword,
        )):
            return False
    return True


def full_tests(args: list[str]) -> bool:
    selectors = {"-k", "-t", "--testNamePattern", "--version", "--help", "-h"}
    if any(arg in selectors for arg in args):
        return False
    # A suite can take a .ts config or a .py options file without targeting a test.
    files = [
        arg for i, arg in enumerate(args)
        if not arg.startswith("-") and not any(c in arg for c in "*?[")
        and (i == 0 or args[i - 1] not in {"-c", "--config", "--setupFiles", "--project"})
        and re.search(r"\.(?:py|[cm]?[jt]sx?)(?:::.*)?$", arg)
    ]
    return len(files) != 1


def python_job(args: list[str], stdin: str | None) -> bool:
    while args:
        opt, *args = args
        if opt in ("--version", "-V", "-VV", "--help", "-h"):
            return False
        if inline := re.fullmatch(r"-[BIOSquv]*c(.*)", opt, re.DOTALL):
            return not probe(inline[1] or (args[0] if args else None))
        if opt.startswith("-m"):
            module = opt[2:] or (args.pop(0) if args else "")
            if module in ("pytest", "unittest"):
                if module == "unittest" and any(a.startswith(("tests.", "test_")) for a in args):
                    return False
                return full_tests(args)
            return module not in {
                "pip", "venv", "ruff", "mypy", "py_compile", "compileall",
                "platform", "site", "http.server", "pydoc",
            }
        if opt == "-":
            break
        if not opt.startswith("-") or opt == "--":
            return True
        if opt in ("-W", "-X") and args:
            args.pop(0)
    return not probe(stdin)


def skip_options(args: list[str], with_value: set[str]) -> list[str]:
    while args and args[0].startswith("-"):
        flag = args[0]
        args = args[2 if flag in with_value else 1:]
        if flag == "--":
            break
    return args


def needs_scope(command: Command, depth: int) -> bool:
    args = command.args
    while args:
        exe, *args = args
        name = os.path.basename(exe)
        if re.match(r"^[A-Za-z_]\w*=", exe) or exe in {"if", "then", "do", "elif", "else", "{", "!"}:
            continue
        if name == "command" and args and args[0] in {"-v", "-V"}:
            return False
        if name in {"command", "exec", "env", "time", "nice", "sudo", "nohup", "xargs"}:
            args = skip_options(args, {"-u", "-C", "-n", "-P", "-I", "-o", "--chdir"})
            continue
        if name == "timeout":
            args = skip_options(args, {"-s", "-k", "--signal", "--kill-after"})[1:]
            continue
        if name == "uv":
            args = skip_options(args, {"--project", "--directory"})
            if args[:1] != ["run"]:
                return False
            if args[1:2] in (["-m"], ["--module"]):
                return python_job(["-m", *args[2:]], command.stdin)
            args = skip_options(args[1:], {"--with", "--python", "--project", "--directory", "--group", "-p"})
            if args and args[0].endswith(".py"):
                return True
            continue
        if name in {"poetry", "pipenv"} and args[:1] == ["run"]:
            args = args[1:]
            continue
        if name in {"sh", "bash", "dash", "zsh"}:
            while args and args[0].startswith("-"):
                option, *args = args
                if "c" in option[1:] and not option.startswith("--") and args:
                    return blocked(args[0], depth + 1)
                if option in {"-o", "-O", "--rcfile", "--init-file"}:
                    args = args[1:]
            return bool(command.stdin and blocked(command.stdin, depth + 1))
        if name == "heavy-run":
            return False
        if re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)?t?)?", name):
            return python_job(args, command.stdin)
        if name in {"pytest", "py.test", "vitest", "jest"}:
            return full_tests(args)
        if name in {"torchrun", "accelerate", "deepspeed", "llama-cli"}:
            return not any(a in ("--help", "--version", "-h") for a in args)
        if name in {"pnpm", "npm", "yarn", "bun", "npx", "turbo", "cargo", "go", "nx", "playwright"}:
            values = {"--filter", "-F", "-C", "--dir", "--workspace", "--prefix"}
            if name == "npm":
                values.add("-w")
            args = skip_options(args, values)
            if args and args[0] in {"run", "run-script", "exec", "x", "dlx"}:
                args = skip_options(args[1:], set())
            if not args:
                return False
            task, *args = args
            if task in {"vitest", "jest", "test", "check:test"} or task.startswith("test:"):
                return full_tests(args)
            if task in {"turbo", "nx", "vite", "next", "tsc", "python", "pytest", "playwright"}:
                args.insert(0, task)
                continue
            return task == "build" or task.startswith("build:")
        if name in {"make", "ninja"}:
            return not args or any(a in ("all", "build") or a.startswith("-j") for a in args)
        if name in {"vite", "next", "cmake"}:
            return args[:1] in (["build"], ["--build"])
        if name == "tsc":
            return "-b" in args or "--build" in args
        return False
    return False


def blocked(source: str, depth: int = 0) -> bool:
    return depth < 8 and any(needs_scope(cmd, depth) for cmd in commands(source))


def decision(event: dict) -> dict | None:
    if event.get("tool_name") != "Bash" or event.get("hook_event_name") != "PreToolUse":
        return None
    source = event.get("tool_input", {}).get("command")
    if isinstance(source, str) and blocked(source):
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": RETRY,
        }}
    return None


if __name__ == "__main__":
    result = decision(json.load(sys.stdin))
    if result is not None:
        print(json.dumps(result))
