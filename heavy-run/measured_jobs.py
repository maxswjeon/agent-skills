"""Select a measured build or test profile from a private, per-user policy."""
import hashlib
import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path


def read_file(path: Path, limit: int) -> bytes:
    """Read bounded regular files only. A symlink or missing input cancels the match."""
    if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("expected a canonical path")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit:
            raise ValueError("invalid file type or size")
        data = stream.read(limit + 1)
        if len(data) != meta.st_size:
            raise ValueError("file size changed")
        return data


def checkout(root: Path, cwd: Path) -> bool:
    """Accept the registered root and Git worktrees with matching back-pointers."""
    git = root / ".git"
    if not git.is_dir() or git.resolve(strict=True) != git:
        return False
    if (cwd / ".git").is_dir():
        return cwd == root
    if not (cwd / ".git").is_file():
        return False
    pointer = read_file(cwd / ".git", 4096).decode().rstrip("\n")
    if not pointer.startswith("gitdir: "):
        return False
    entry = Path(pointer.removeprefix("gitdir: "))
    return (
        entry.parent == git / "worktrees" and entry.name != ".."
        and read_file(entry / "commondir", 4096).strip() == b"../.."
        and read_file(entry / "gitdir", 4096).decode().rstrip("\n") == str(cwd / ".git")
    )


def matches(job: dict, cwd: Path) -> bool:
    hashes, required = job["sha256"], job["requires"]
    if not isinstance(hashes, dict) or not hashes or not isinstance(required, list):
        return False
    if len(hashes) + len(required) > 16:
        return False
    for name in dict.fromkeys([*hashes, *required]):
        if not isinstance(name, str) or Path(name).is_absolute() or ".." in Path(name).parts:
            return False
        data = read_file(cwd / name, 2 * 1024 * 1024)
        if not data or (name in hashes and hashlib.sha256(data).hexdigest() != hashes[name]):
            return False
    return True


@dataclass(frozen=True)
class Selection:
    runner: str
    key: str | None = None
    details: dict[str, int | str | None] | None = None
    replace_wrapper: str | None = None


def configured_command(policy: dict[str, object], args: list[str], cwd: Path) -> Selection | None:
    """Match one owner-controlled command without extending generic Python policy."""
    commands = policy.get("commands", [])
    if not isinstance(commands, list) or len(commands) > 128:
        return None
    for command in commands:
        try:
            if not isinstance(command, dict):
                continue
            directory = Path(command["cwd"])
            executable = Path(command["executable"])
            expected = command["argv"]
            runner = command["runner"]
            if (cwd != directory or not directory.is_absolute()
                    or not executable.is_absolute() or ".." in executable.parts
                    or not isinstance(expected, list) or not expected
                    or any(not isinstance(arg, str) or not arg or len(arg) > 512 for arg in expected)
                    or args[1:] != expected or "/" not in args[0]
                    or runner not in ("small-run", "medium-run", "large-run", "xlarge-run")):
                continue
            script = expected[-1]
            if (not script.endswith(".py") or script not in command["sha256"]
                    or any(not re.fullmatch(r"-[BIusS]+", flag) for flag in expected[:-1])):
                continue
            supplied = cwd / args[0]
            if (Path(os.path.normpath(supplied)) != executable or not executable.is_file()
                    or not os.access(executable, os.X_OK)
                    or supplied.resolve(strict=True) != executable.resolve(strict=True)):
                continue
            if matches(command, cwd):
                previous = command.get("replace_wrapper")
                if previous not in (None, "medium-run"):
                    continue
                return Selection(str(runner), replace_wrapper=previous)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError):
            continue
    return None


def family(args: list[str]) -> str | None:
    """Accept foreground builds and test suites with literal arguments."""
    if not args or len(args) > 128:
        return None
    discover = (args[0] in {"python", "python3", "/usr/bin/python3", ".venv/bin/python", "./.venv/bin/python"}
                and args[1:4] == ["-m", "unittest", "discover"])
    if (
            any(not re.fullmatch(r"[\w@./=+:-]{1,512}", a)
                   and not (discover and i > 4 and args[i-1] == "-p" and a in ("test*.py", "test_*.py"))
                   for i, a in enumerate(args))
            or any(a.split("=")[0] in {"--help", "-h", "--version", "--watch", "--watchAll",
                                       "--manifest-path", "--dir", "-C", "--cwd"} for a in args)):
        return None
    if discover:
        return "unittest"
    if args[0] == "pnpm":
        tail = args[1:]
        if tail[:1] in (["--filter"], ["-F"]):
            tail = tail[2:]
        elif tail and (tail[0].startswith("--filter=")
                       or tail[0] in ("-r", "-w", "--recursive", "--workspace-root")):
            tail = tail[1:]
        if tail[:1] == ["run"]:
            tail = tail[1:]
        if tail and re.fullmatch(r"(build|test)(:[\w:-]+)?", tail[0]):
            return "pnpm"
    if args[0] == "cargo" and args[1:2] in (["build"], ["test"]):
        return "cargo"
    if args[:3] in (["uv", "run", "-m"], ["uv", "run", "--module"]):
        return "pytest" if args[3:4] == ["pytest"] else None
    python = args[2:] if args[:2] == ["uv", "run"] else args
    if python and python[0] in {"pytest", ".venv/bin/pytest", "./.venv/bin/pytest"}:
        return "pytest"
    if python[1:3] == ["-m", "pytest"] and python[0] in {
            "python", "python3", ".venv/bin/python", "./.venv/bin/python"}:
        return "pytest"
    return None


def initial_runner(kind: str, args: list[str]) -> str:
    """Choose by command shape alone, never by free slots."""
    command = " ".join(args)
    if (kind == "pytest"
            and not (os.getenv("PYTEST_ADDOPTS") or os.getenv("PYTEST_XDIST_AUTO_NUM_WORKERS"))
            and re.fullmatch(r"(?:uv run )?(?:(?:python3?|(?:\./)?\.venv/bin/python) -m )?pytest(?: -[qvx]+)*",
                             command)):
        return "medium-run"
    if kind == "pnpm" and re.fullmatch(
        r"pnpm (?:--filter[ =]|-F )(?:@[\w.-]+/)?[\w][\w.-]* (?:run )?"
        r"(?:build|test (?:--maxWorkers[ =]1|--runInBand))", command,
    ):
        return "medium-run"
    if kind == "cargo" and re.fullmatch(
        r"cargo (?:build|test) (?:--frozen )?-p [\w-]+ -j ?[12]", command,
    ):
        return "medium-run"
    return "large-run"


def inputs(cwd: Path, patterns: list[str]) -> list[Path]:
    """Expand only a single directory level, with bounded work in the hook."""
    if not isinstance(patterns, list) or not 1 <= len(patterns) <= 32:
        raise ValueError("invalid learning inputs")
    files = set()
    for pattern in patterns:
        path = Path(pattern)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("expected checkout-relative metadata")
        if "*" not in pattern:
            files.add(cwd / path)
            continue
        if path.parent.name != "*" or pattern.count("*") != 1:
            raise ValueError("expected directory/*/manifest")
        parent = cwd / path.parent.parent
        if parent.resolve(strict=True) != parent:
            raise ValueError("invalid manifest directory")
        with os.scandir(parent) as entries:
            for index, entry in enumerate(entries):
                if index >= 128:
                    raise ValueError("too many packages")
                if entry.is_dir(follow_symlinks=False):
                    manifest = Path(entry.path) / path.name
                    if manifest.exists():
                        files.add(manifest)
    if not 1 <= len(files) <= 128:
        raise ValueError("missing or excessive metadata")
    return sorted(files)


def fingerprint(root: Path, cwd: Path, args: list[str], patterns: list[str]) -> str:
    env = {name: os.getenv(name) for name in (
        "CI", "NODE_OPTIONS", "NODE_ENV", "CARGO_BUILD_JOBS", "RUSTFLAGS",
        "RAYON_NUM_THREADS", "PYTEST_ADDOPTS", "PYTEST_XDIST_AUTO_NUM_WORKERS",
    )}
    files = {}
    size = 0
    for path in inputs(cwd, patterns):
        data = read_file(path, 2 * 1024 * 1024)
        size += len(data)
        if not data or size > 8 * 1024 * 1024:
            raise ValueError("invalid metadata size")
        files[str(path.relative_to(cwd))] = hashlib.sha256(data).hexdigest()
    identity = json.dumps([1, str(root), args, env, files], sort_keys=True)
    return hashlib.sha256(identity.encode()).hexdigest()


def lookup_job(args: list[str], cwd: str | None) -> tuple[Selection | None, str]:
    """Return a selection and a fixed diagnostic label without exposing inputs."""
    if not args or not cwd or not os.path.isabs(cwd):
        return None, "invalid_request"
    reason = "policy_unavailable"
    try:
        config = Path.home() / ".config/heavy-run/jobs.json"
        meta = config.lstat()
        if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
            return None, "unsafe_policy"
        policy = json.loads(read_file(config, 256 * 1024))
        if policy["version"] != 1 or not isinstance(policy["projects"], list):
            return None, "invalid_policy"
        reason = "unverified_checkout"
        directory = Path(cwd)
        if directory.resolve(strict=True) != directory:
            return None, reason
        if command := configured_command(policy, args, directory):
            return command, "fixed_command"
        # Recognize the checkout's own venv even when the caller uses its
        # absolute path. Keep the original argv for execution and fingerprinting.
        invocation = args
        if args[0].startswith(str(directory / ".venv/bin") + "/"):
            invocation = [args[0].removeprefix(str(directory) + "/"), *args[1:]]
        if not (kind := family(invocation)):
            return None, "unsupported_command"
        executable = invocation[2] if invocation[:2] == ["uv", "run"] else invocation[0]
        if (executable.startswith((".venv/bin/", "./.venv/bin/"))
                and (not (directory / executable).is_file() or not os.access(directory / executable, os.X_OK))):
            return None, "missing_executable"
        canonical = (["python", "-m", "pytest"] if invocation[0] in (".venv/bin/python", "./.venv/bin/python")
                     and invocation[1:] == ["-m", "pytest"] else args)
        for project in policy["projects"]:
            root = Path(project["root"])
            if not checkout(root, directory):
                continue
            reason = "invalid_inputs"
            baseline = None
            initial = initial_runner(kind, args)
            required = []
            for job in project["jobs"]:
                if job["argv"] != canonical:
                    continue
                runner = job["runner"]
                if runner not in ("medium-run", "large-run", "xlarge-run"):
                    return None, "invalid_policy"
                required = job["requires"]
                if matches(job, directory):
                    baseline = str(runner)
                elif runner in ("large-run", "xlarge-run"):
                    # Changed manifests reset learning. Keep the last known
                    # larger starting size until fresh evidence is available.
                    initial = str(runner)
                break
            learn = project.get("learn", {})
            if kind not in learn:
                return (Selection(baseline) if baseline else None), "family_disabled"
            key = fingerprint(root, directory, args, learn[kind] + required)
            from history import summary

            reason = "history_unavailable"
            details = summary(key, baseline, initial)
            return Selection(str(details["runner"]), key, details), "eligible"
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return None, reason
    return None, "unregistered_checkout"


def select_job(args: list[str], cwd: str | None) -> Selection | None:
    """Never use a project-supplied policy or execute a command during lookup."""
    return lookup_job(args, cwd)[0]


def measured_runner(args: list[str], cwd: str | None) -> str | None:
    choice = select_job(args, cwd)
    return choice.runner if choice else None
