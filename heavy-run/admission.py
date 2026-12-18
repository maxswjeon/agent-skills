"""Read cgroup v2 usage for the one shared user pool. All sizes are bytes."""
from __future__ import annotations

import math
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

MIB = 1024 ** 2
GIB = 1024 * MIB
HIGH = 34 * GIB
MAX = 38 * GIB
START_SECONDS = 2
CGROUP = Path("/sys/fs/cgroup")
CONFIG = Path(__file__).with_name("pool-name")
UNIT = """[Unit]
Description=Shared memory limit for bounded shell jobs

[Slice]
MemoryAccounting=yes
MemoryHigh=34G
MemoryMax=38G
MemorySwapMax=0
"""


def pool_name(parent: str) -> str:
    if not re.fullmatch(r"app(?:-[A-Za-z0-9_]+)*\.slice", parent):
        raise ValueError("expected app.slice or a child of app.slice")
    return parent.removesuffix(".slice") + "-heavy_run.slice"


def pool_path(name: str) -> Path:
    if name != pool_name(name.removesuffix("-heavy_run.slice") + ".slice"):
        raise ValueError("invalid shared slice name")
    path = CGROUP / "user.slice" / f"user-{os.getuid()}.slice" / f"user@{os.getuid()}.service"
    parts = name.removesuffix(".slice").split("-")
    for i in range(1, len(parts) + 1):
        path /= "-".join(parts[:i]) + ".slice"
    return path


def control(*args: str) -> None:
    subprocess.run(["systemctl", "--user", *args], check=True, timeout=4,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


def number(file: Path) -> int:
    value = int(file.read_text().strip())
    if value < 0:
        raise ValueError(f"invalid {file.name}")
    return value


def verify(path: Path) -> None:
    for key, wanted in (("memory.high", HIGH), ("memory.max", MAX), ("memory.swap.max", 0),
                        ("memory.oom.group", 0)):
        if number(path / key) != wanted:
            raise ValueError(f"unexpected {path.name}/{key}")


def compatible(path: Path, caller: str) -> bool:
    """Never leave a different constrained slice to obtain the shared budget."""
    if not caller.startswith("/") or ".." in Path(caller).parts:
        return False
    current = CGROUP / caller.lstrip("/")
    if current.is_relative_to(path):
        return False
    for parent in current.parents:
        if parent == CGROUP or parent in path.parents:
            return True
        if parent.name.endswith(".slice"):
            for key in ("memory.max", "memory.high", "memory.swap.max"):
                if (parent / key).read_text().strip() != "max":
                    return False
    return False


def open_pool() -> Path | None:
    if not CONFIG.exists():
        return None
    path = pool_path(CONFIG.read_text().strip())
    caller = Path("/proc/self/cgroup").read_text().strip().removeprefix("0::")
    if not compatible(path, caller):
        return None
    if not path.is_dir():
        control("start", path.name)
    verify(path)
    return path


def pressure(file: Path) -> float:
    value = float(next((line.split()[1].removeprefix("avg10=")
                        for line in file.read_text().splitlines() if line.startswith("some ")), "nan"))
    if not math.isfinite(value) or not 0 <= value <= 100:
        raise ValueError("invalid memory pressure")
    return value


def bridge_path(pool: Path) -> Path:
    return pool / (pool.stem + "-drain.slice")


def bridge_limit(path: Path, limit: int) -> bool:
    """Reserve the full legacy budget outside a temporary child of the pool.

    Only increase limits on a populated child. Never reclaim from an existing
    job to make room. The ordinary pool keeps its fixed 34/38 GiB boundaries.
    """
    if not 0 < limit <= MAX:
        return False
    if not path.exists():
        control("start", path.name)
    previous = (path / "memory.max").read_text().strip()
    if previous != str(limit):
        if (previous == "max" or int(previous) > limit) and "populated 1" in (path / "cgroup.events").read_text():
            return False
        control("set-property", "--runtime", path.name, f"MemoryMax={limit}")
    return number(path / "memory.max") == limit


def legacy_limit(name: str, data: dict[str, str], nominal: int, current: int) -> int:
    """Credit a lower live cap only while the manager and kernel agree."""
    path = Path(data.get("ControlGroup", ""))
    if (data.get("ActiveState") != "active" or not path.is_absolute()
            or ".." in path.parts or path.name != name):
        return nominal
    scope = CGROUP / path.relative_to("/")
    try:
        limit = number(scope / "memory.max")
        configured = int(data["MemoryMax"])
        if (limit == configured and 0 < limit and current <= limit
                and number(scope / "memory.swap.max") == 0):
            return limit
        return max(nominal, limit, configured)
    except (OSError, KeyError, ValueError):
        return nominal


def legacy_memory(units: dict[str, int]) -> tuple[int, int]:
    """Read hard reservations and pressure separately, without caching scope names."""
    if not units:
        return 0, 0
    result = subprocess.run(
        ["systemctl", "--user", "show",
         "--property=Id,ActiveState,ControlGroup,MemoryCurrent,MemoryMax", *units],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=4, check=False,
    )
    if result.returncode:
        return sum(units.values()), sum(units.values())
    limits = units.copy()
    usage = units.copy()
    for block in result.stdout.split("\n\n"):
        data = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        name, current = data.get("Id", ""), data.get("MemoryCurrent", "")
        if name in units and current.isdecimal() and int(current) < 2**64 - 1:
            usage[name] = int(current)
            limits[name] = legacy_limit(name, data, units[name], usage[name])
    return sum(limits.values()), sum(usage.values())


def headroom(pool: Path) -> tuple[int, float]:
    available = next(line for line in Path("/proc/meminfo").read_text().splitlines()
                     if line.startswith("MemAvailable:"))
    room = int(available.split()[1]) * 1024 - 4 * GIB
    psi = max(pressure(Path("/proc/pressure/memory")), pressure(pool / "memory.pressure"))
    for parent in pool.parents:
        if parent == CGROUP:
            break
        for key in ("memory.high", "memory.max"):
            value = (parent / key).read_text().strip()
            if value != "max":
                room = min(room, int(value) - number(parent / "memory.current"))
                psi = max(psi, pressure(parent / "memory.pressure"))
    return max(0, room), psi


@dataclass(frozen=True)
class Usage:
    current: int
    pending: int
    outside: int
    nominal: int
    room: int
    psi: float
    outside_current: int | None = None
    bridge: bool = False

    def reason(self, request: int) -> str:
        if self.psi >= 5:
            return "memory pressure"
        if self.pending + request > self.room:
            return "host or ancestor headroom"
        # Old, unmovable jobs retain their full limits. Only a separate,
        # verified child limit can safely lend unused capacity within the rest.
        total = self.current + self.pending + request
        reserved = total + self.outside if self.bridge else self.nominal + request
        if self.outside and reserved > MAX:
            return "legacy reservations"
        other = self.outside if self.outside_current is None else self.outside_current
        if total + other > HIGH:
            return "34 GiB admission threshold"
        return ""


def sample(pool: Path, busy: set[str], caps: dict[str, int], directory: Path,
           active: set[str]) -> Usage:
    legacy: dict[str, int] = {}
    unseen = 0
    pending = 0
    child = bridge_path(pool)
    bridge = True
    now = time.monotonic()
    for unit in busy:
        cap = caps[unit] * MIB
        scope = child / unit
        if not scope.exists():
            scope = pool / unit
        try:
            current = number(scope / "memory.current")
        except FileNotFoundError:
            # Also protects an inherited lock during the systemd launch gap.
            if unit in active:
                legacy[unit] = cap
            else:
                unseen += cap
                bridge = False
            continue
        if scope.parent != child:
            bridge = False
        with (directory / f"{unit}.lock").open("rb") as stream:
            stamp = stream.read(64)
        if not stamp or now - float(stamp) < START_SECONDS:
            pending += max(0, cap - current)
    current = number(pool / "memory.current")
    room, psi = headroom(pool)
    # Lock-only requests have no reliable MemoryCurrent yet. They can consume
    # headroom at both the host and the ancestor before our request starts.
    reserved, observed = legacy_memory(legacy)
    nominal = sum(caps[u] for u in busy if u not in legacy) * MIB + reserved
    return Usage(current, pending, reserved + unseen, nominal,
                 max(0, room - unseen), psi, observed + unseen, bridge and bool(legacy))
