"""Select a measured build or test profile from a private, per-user policy."""
import hashlib
import json
import os
import stat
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


def measured_runner(args: list[str], cwd: str | None) -> str | None:
    """Never use a project-supplied policy or execute a command during lookup."""
    if not cwd or not os.path.isabs(cwd) or not args:
        return None
    venv = args[0] in {".venv/bin/python", "./.venv/bin/python"} and args[1:] == ["-m", "pytest"]
    if venv:
        args = ["python", "-m", "pytest"]
    if args[0] not in {"pnpm", "cargo", "python"}:
        return None
    try:
        config = Path.home() / ".config/heavy-run/jobs.json"
        meta = config.lstat()
        if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
            return None
        policy = json.loads(read_file(config, 256 * 1024))
        if policy["version"] != 1 or not isinstance(policy["projects"], list):
            return None
        directory = Path(cwd)
        for project in policy["projects"]:
            for job in project["jobs"]:
                if job["argv"] != args:
                    continue
                runner = job["runner"]
                if runner not in ("medium-run", "large-run", "xlarge-run"):
                    return None
                if checkout(Path(project["root"]), directory) and matches(job, directory):
                    if venv and not os.access(directory / ".venv/bin/python", os.X_OK):
                        return None
                    return str(runner)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None
    return None
