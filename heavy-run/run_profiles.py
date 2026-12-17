"""Allocate one systemd scope, sharing memory and slot accounting across aliases."""
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import NamedTuple


class Profile(NamedTuple):
    mib: int
    slots: int
    base: str

    @property
    def limit(self) -> str:
        return f"{self.mib // 1024}G" if self.mib % 1024 == 0 else f"{self.mib}M"

    @property
    def units(self) -> tuple[str, ...]:
        return (f"{self.base}.scope", *(f"{self.base}-{i}.scope" for i in range(2, self.slots + 1)))


# Preserve legacy unit names, locks, and journal history across upgrades.
PROFILES = {
    "micro-run": Profile(256, 8, "micro-job"),
    "small-run": Profile(1024, 4, "light-job"),
    "medium-run": Profile(4096, 2, "medium-job"),
    "large-run": Profile(8192, 3, "large-job"),
    "xlarge-run": Profile(16384, 2, "xlarge-job"),
    "2xlarge-run": Profile(24576, 1, "heavy-job"),
}
ALIASES = {"light-run": "small-run", "heavy-run": "2xlarge-run"}
BUDGET_MIB = 38 * 1024
UNIT_MIB = {unit: p.mib for p in PROFILES.values() for unit in p.units}


def running_units() -> set[str]:
    # A job may close its inherited lock fd. Its scope still counts until it ends.
    result = subprocess.run(
        ["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend",
         "--no-pager", "--full", "--type=scope", *UNIT_MIB],
        stdout=subprocess.PIPE, check=True, env={**os.environ, "LC_ALL": "C"},
    )
    active = set()
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split(maxsplit=3)
        if len(fields) < 3 or fields[0].decode() not in UNIT_MIB:
            raise ValueError("unexpected systemctl output")
        if fields[2] not in (b"inactive", b"failed"):
            active.add(fields[0].decode())
    return active


def reserve(program: str, profile: Profile) -> str | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    directory = Path(runtime) / "heavy-run"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    # Serialise admission only. An inherited per-slot lock spans the gap between
    # releasing the admission lock and systemd making the new scope visible.
    with (directory / "admission.lock").open("a") as gate, ExitStack() as stack:
        fcntl.flock(gate, fcntl.LOCK_EX)
        busy = set()
        available = {}
        for unit in UNIT_MIB:
            slot = stack.enter_context((directory / f"{unit}.lock").open("a"))
            try:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                busy.add(unit)
            else:
                available[unit] = slot
        busy.update(running_units())
        chosen = next((u for u in profile.units if u not in busy), None)
        if chosen is None:
            print(f"{program}: 슬롯 {profile.slots}개가 모두 사용 중입니다.", file=sys.stderr)
            return None
        used = sum(UNIT_MIB[u] for u in busy)
        if used + profile.mib > BUDGET_MIB:
            print(f"{program}: 공용 한도 38 GiB 초과 (사용 중 {used} MiB, 요청 {profile.mib} MiB).",
                  file=sys.stderr)
            return None
        # Keep the same open file description alive past ExitStack and exec.
        inherited = os.dup(available[chosen].fileno())
        os.set_inheritable(inherited, True)
        return chosen


def main(program: str, args: list[str]) -> int:
    name = ALIASES.get(program, program)
    auto = name == "auto-run"
    query = args[0] if auto and args and args[0] in ("--resolve", "--explain") else None
    if query:
        args = args[1:]
    if auto and (not args or args[0] == "--help"):
        print("auto-run [--resolve | --explain] COMMAND [ARG ...]")
        print("Preview the selected profile with --resolve or its memory history with --explain.")
        return 0 if args else 2
    job = None
    if auto or (name in PROFILES and PROFILES[name].mib >= 4096):
        from measured_jobs import select_job

        job = select_job(args, os.getcwd())
    if auto:
        name = job.runner if job else "2xlarge-run"
    if query == "--resolve":
        print(name)
        return 0
    if query == "--explain":
        from history import summary

        try:
            details = summary(job.key, job.baseline) if job and job.key else {"runner": name}
        except (OSError, ValueError, sqlite3.Error):
            details = {"runner": "2xlarge-run"}
        print(json.dumps({"learning": bool(job and job.key), **details}, indent=2))
        return 0
    if name not in PROFILES:
        print(f"{program}: invoke as {', '.join(PROFILES)}", file=sys.stderr)
        return 2
    profile = PROFILES[name]
    if args[:1] == ["--stats"]:
        script = str(Path(__file__).with_name("stats.py"))
        os.execv("/usr/bin/python3", ["/usr/bin/python3", "-I", script, *args[1:]])
    if args[:1] == ["--profiles"]:
        print("PROFILE       MEMORY  SLOTS  ALIAS")
        for key, item in PROFILES.items():
            aliases = ", ".join(alias for alias, target in ALIASES.items() if key == target)
            print(f"{key:13} {item.limit:>6}  {item.slots:>5}  {aliases}".rstrip())
        print("Shared limit: 38 GiB per user, zero swap.")
        return 0
    if not args or args[0] == "--help":
        print(f"{program} COMMAND [ARG ...]")
        print(f"{name}  최대 {profile.slots}개, 자식 포함 {profile.limit}, 스왑 0")
        print("사용자별 공용 한도는 38 GiB입니다. 정원 또는 공용 한도 초과 시 종료 코드 75를 반환합니다.")
        print(f"{program} --profiles")
        print(f"{program} --stats [--since TIME]")
        return 0 if args else 2
    try:
        unit = reserve(program, profile)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"{program}: 슬롯 상태를 확인하지 못했습니다. {error}", file=sys.stderr)
        return 1
    if unit is None:
        return 75
    if job and job.key:
        # Only admitted jobs get a pending row. The observer must live in the
        # scope so memory.peak remains readable even for very short commands.
        observer = str(Path(__file__).with_name("capture.py"))
        args = ["/usr/bin/python3", "-I", observer, job.key, name, unit, *args]
    os.execvp("systemd-run", [
        "systemd-run", "--user", "--scope", "--slice-inherit", "--collect",
        f"--unit={unit}", "--expand-environment=no", "-p", f"MemoryMax={profile.limit}",
        "-p", "MemorySwapMax=0", "-p", "OOMPolicy=kill", "--", *args,
    ])


if __name__ == "__main__":
    # Isolated Python omits the script directory. Load only our installed sibling.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
