"""Allocate one systemd scope, sharing memory and slot accounting across aliases."""
import fcntl
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import NamedTuple

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import admission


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
    "medium-run": Profile(4096, 4, "medium-job"),
    "large-run": Profile(8192, 3, "large-job"),
    "xlarge-run": Profile(16384, 2, "xlarge-job"),
    "2xlarge-run": Profile(24576, 2, "heavy-job"),
}
ALIASES = {"light-run": "small-run", "heavy-run": "2xlarge-run"}
BUDGET_MIB = admission.MAX // admission.MIB
UNIT_MIB = {unit: p.mib for p in PROFILES.values() for unit in p.units}
HEAVY_SPACING = 5
SPACING_REASON = "2xlarge start spacing"


def heavy_spacing() -> int:
    """Allow the owner to tune start spacing independently of memory limits."""
    from measured_jobs import read_file

    path = Path.home() / ".config/heavy-run/2xlarge-start-seconds"
    try:
        meta = path.lstat()
        if meta.st_uid == os.getuid() and not meta.st_mode & 0o077:
            seconds = int(read_file(path, 16))
            if admission.START_SECONDS <= seconds <= HEAVY_SPACING:
                return seconds
    except (OSError, ValueError, RuntimeError):
        pass
    return HEAVY_SPACING


def spacing_left(directory: Path, busy: set[str], seconds: int) -> float:
    """Check only occupied slots. A completed short job leaves no cooldown."""
    for unit in busy.intersection(PROFILES["2xlarge-run"].units):
        with (directory / f"{unit}.lock").open("rb") as stream:
            stamp = stream.read(64)
        # Admission accounts for missing stamps and unobserved scopes separately.
        if stamp:
            age = time.monotonic() - float(stamp)
            if 0 <= age < seconds:
                return seconds - age
    return 0.0


def running_units() -> set[str]:
    # A job may close its inherited lock fd. Its scope still counts until it ends.
    result = subprocess.run(
        ["systemctl", "--user", "list-units", "--all", "--plain", "--no-legend",
         "--no-pager", "--full", "--type=scope", *UNIT_MIB],
        stdout=subprocess.PIPE, check=True, timeout=4, env={**os.environ, "LC_ALL": "C"},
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


def runtime_dir() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "heavy-run"


def attempt(profile: Profile, status: bool, spacing: int) -> tuple[str | None, str, float]:
    directory = runtime_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    # Serialise admission only. An inherited per-slot lock spans the gap between
    # releasing the admission lock and systemd making the new scope visible.
    with (directory / "admission.lock").open("a") as gate, ExitStack() as stack:
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None, "admission lock busy", 0.0
        busy = set()
        available = {}
        for unit in UNIT_MIB:
            slot = stack.enter_context((directory / f"{unit}.lock").open("ab"))
            try:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                busy.add(unit)
            else:
                available[unit] = slot
        active = running_units()
        busy.update(active)
        used = sum(UNIT_MIB[u] for u in busy)
        view = None
        fallback = "pool not configured or incompatible ancestor"
        try:
            pool = admission.open_pool()
            if pool:
                view = admission.sample(pool, busy, UNIT_MIB, directory, active)
        except (OSError, ValueError, subprocess.SubprocessError, StopIteration, IndexError) as error:
            fallback = f"cannot verify pool ({error})"
        if view is not None and pool is not None:
            info = (f"pool={pool.name} current={view.current // admission.MIB} MiB "
                    f"starting={view.pending // admission.MIB} MiB outside={view.outside // admission.MIB} MiB "
                    f"outside_current={(view.outside_current or 0) // admission.MIB} MiB "
                    f"headroom={view.room // admission.MIB} MiB psi10={view.psi:.2f}%")
            boundary = f"--slice={pool.name}"
            reason = view.reason(profile.mib * admission.MIB)
            slots = profile.slots
        else:
            info = f"fallback={fallback}"
            boundary = "--slice-inherit"
            reason = "공용 한도 38 GiB 초과" if used + profile.mib > BUDGET_MIB else ""
            slots = {"heavy-job": 1, "medium-job": 2}.get(profile.base, profile.slots)
        info += f" nominal={used} MiB busy={','.join(sorted(busy)) or '-'}"
        if status:
            if view is not None and pool is not None:
                events = dict(line.split() for line in (pool / "memory.events").read_text().splitlines())
                info += f" high_events={events.get('high', '?')} oom_kill={events.get('oom_kill', '?')}"
            return "status", f"{info} 2xlarge_spacing={spacing}s", 0.0
        chosen = next((u for u in profile.units[:slots] if u not in busy), None)
        if chosen is None or len(busy.intersection(profile.units)) >= slots:
            reason = f"슬롯 {slots}개가 모두 사용 중입니다."
        if reason or chosen is None:
            return None, f"{reason} ({info} requested={profile.mib} MiB)", 0.0
        # Under the same gate as the monotonic grant timestamp below. Never
        # hold a slot during a delay or substitute a smaller profile.
        if spacing:
            remaining = spacing_left(directory, busy, spacing)
            if remaining > 0:
                return None, f"{SPACING_REASON} ({info} interval={spacing}s)", remaining
        if view is not None and pool is not None:
            child = admission.bridge_path(pool)
            if view.bridge or (not view.outside and child.exists()):
                # After the last old job exits, release its reserved space to
                # remaining child jobs. New work goes into the parent directly.
                try:
                    verified = admission.bridge_limit(child, admission.MAX - view.outside)
                except (OSError, ValueError, subprocess.SubprocessError):
                    verified = False
                if view.bridge:
                    if verified:
                        boundary = f"--slice={child.name}"
                    elif used + profile.mib > BUDGET_MIB:
                        return None, f"legacy reservations ({info} requested={profile.mib} MiB)", 0.0
        slot = available[chosen]
        slot.seek(0)
        slot.truncate()
        slot.write(str(time.monotonic()).encode())
        slot.flush()
        # Keep the same open file description alive past ExitStack and exec.
        inherited = os.dup(available[chosen].fileno())
        os.set_inheritable(inherited, True)
        return chosen, boundary, 0.0


def record(profile: Profile, unit: str | None, detail: str, elapsed: float,
           retries: int, slept: float, first_block: str | None, learning: str,
           spacing: int, spacing_slept: float) -> None:
    """Bounded local diagnostics. Never record arguments, paths or child output."""
    event = {"time": int(time.time()), "profile": profile.base, "admitted": bool(unit),
             "wait_ms": round(elapsed * 1000), "reason": detail.split(" (", 1)[0],
             "retries": retries, "sleep_ms": round(slept * 1000), "first_block": first_block,
             "learning": learning}
    if spacing:
        event.update(spacing_seconds=spacing, spacing_sleep_ms=round(spacing_slept * 1000))
    path = runtime_dir() / "admissions.jsonl"
    try:
        with path.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if stream.tell() >= admission.MIB:
                stream.truncate(0)
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass  # A busy log or full runtime directory cannot change admission.


def reserve(profile: Profile, wait: float, status: bool = False,
            learning: str = "unknown") -> tuple[str | None, str]:
    start = time.monotonic()
    deadline = start + wait
    delay = 0.1
    retries = 0
    slept = 0.0
    spacing = heavy_spacing() if status or profile == PROFILES["2xlarge-run"] else 0
    spacing_slept = 0.0
    first_block = None
    while True:
        unit, detail, spacing_left_s = attempt(profile, status, spacing)
        remaining = deadline - time.monotonic()
        if unit or remaining <= 0:
            if not status:
                record(profile, unit, detail, time.monotonic() - start, retries, slept, first_block,
                       learning, spacing, spacing_slept)
            return unit, detail
        # Neither the admission lock nor a job slot is held during a wait.
        if not retries:
            first_block = detail.split(" (", 1)[0]
        retries += 1
        before = time.monotonic()
        time.sleep(min(delay, remaining, spacing_left_s or delay))
        pause = time.monotonic() - before
        slept += pause
        if spacing_left_s:
            spacing_slept += pause
        delay = min(1.0, delay * 2)


def main(program: str, args: list[str]) -> int:
    name = ALIASES.get(program, program)
    auto = name == "auto-run"
    if auto and args == ["--history"]:
        from history import RETENTION, activity

        now = time.time()
        report = activity(now - RETENTION, now + 1)
        print(json.dumps(report, indent=2))
        return int(report["state"] == "unavailable")
    query = args[0] if auto and args and args[0] in ("--resolve", "--explain") else None
    if query:
        args = args[1:]
    if auto and (not args or args[0] == "--help"):
        print("auto-run [--resolve | --explain] COMMAND [ARG ...]")
        print("auto-run --history  Show learning outcomes for the last 30 days.")
        print("Preview the selected profile with --resolve or its memory history with --explain.")
        return 0 if args else 2
    job = None
    learning = "below_learning_tier"
    if auto or (name in PROFILES and PROFILES[name].mib >= 4096):
        from measured_jobs import lookup_job

        job, learning = lookup_job(args, os.getcwd())
    if auto:
        name = job.runner if job else "2xlarge-run"
    elif job and job.replace_wrapper == name:
        # Only an explicitly migrated, exact service command can change slots.
        name = job.runner
    if query == "--resolve":
        print(name)
        return 0
    if query == "--explain":
        details = job.details if job and job.details else {"runner": name, "reason": learning}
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
        print("Shared pool: 34 GiB high, 38 GiB max, zero swap. Check --status for fallback mode.")
        return 0
    if not args or args[0] == "--help":
        print(f"{program} COMMAND [ARG ...]")
        print(f"{name}  최대 {profile.slots}개, 자식 포함 {profile.limit}, 스왑 0")
        print("공용 상한 38 GiB, 시작 기준 34 GiB. 최대 10초 대기 후 거절 시 종료 코드 75를 반환합니다.")
        print(f"{program} --status")
        print(f"{program} --profiles")
        print(f"{program} --stats [--since TIME]")
        return 0 if args else 2
    try:
        wait = int(os.getenv("HEAVY_RUN_WAIT_SECONDS", "10"))
        if not 0 <= wait <= 60:
            raise ValueError("HEAVY_RUN_WAIT_SECONDS must be between 0 and 60")
        unit, detail = reserve(profile, wait, args == ["--status"], learning)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"{program}: 슬롯 상태를 확인하지 못했습니다. {error}", file=sys.stderr)
        return 1
    if unit is None:
        print(f"{program}: {detail} (wait={wait}s)", file=sys.stderr)
        return 75
    if unit == "status":
        print(detail)
        return 0
    if learning == "history_unavailable":
        print(f"{program}: memory history unavailable, learning skipped", file=sys.stderr)
    if job and job.key:
        # Only admitted jobs get a pending row. The observer must live in the
        # scope so memory.peak remains readable even for very short commands.
        observer = str(Path(__file__).with_name("capture.py"))
        args = ["/usr/bin/python3", "-I", observer, job.key, name, unit, *args]
    os.execvp("systemd-run", [
        "systemd-run", "--user", "--scope", detail, "--collect",
        f"--unit={unit}", "--expand-environment=no", "-p", f"MemoryMax={profile.limit}",
        "-p", "MemorySwapMax=0", "-p", "OOMPolicy=kill", "--", *args,
    ])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
