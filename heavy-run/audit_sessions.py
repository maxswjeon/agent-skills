"""Aggregate shell outcomes and launcher waits locally. Never run recorded inputs."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import admission
import history
from run_profiles import PROFILES, SPACING_REASON, runtime_dir

HOME = Path.home()
T3 = HOME / ".t3/userdata"
AUDIT = Path("/mnt/audit/claude")
NAMES = {p.base: name.removesuffix("-run") for name, p in PROFILES.items()}
HOOK = re.compile(r"This job needs (?:a|the shared) (\d+ [MG]iB), zero-swap scope\.")
WRAPPER = re.compile(r"\b(?:micro|small|light|medium|large|xlarge|2xlarge|heavy|auto)-run\b")
REJECTION = re.compile(
    r"(?:^|\s)(?:(?:micro|small|light|medium|large|xlarge|2xlarge|heavy|auto)-run: )?"
    r"(슬롯 \d+개가 모두 사용 중|공용 한도 38 GiB 초과|host or ancestor headroom|"
    rf"memory pressure|34 GiB admission threshold|legacy reservations|admission lock busy|{re.escape(SPACING_REASON)})"
)
LIMIT = 16 * 1024**2


def stamp(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not parsed.tzinfo:
        raise ValueError("timezone required")
    return parsed.timestamp()


def iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def rows(path: Path, coverage: Counter) -> Iterator[bytes]:
    """Bound a snapshot of an append-only log, skipping oversized records."""
    try:
        with path.open("rb") as stream:
            left = os.fstat(stream.fileno()).st_size
            while left:
                line = stream.readline(min(left, LIMIT))
                if not line:
                    coverage["short_reads"] += 1
                    break
                left -= len(line)
                if not line.endswith(b"\n") and left:
                    coverage["oversized"] += 1
                    while left and not line.endswith(b"\n"):
                        line = stream.readline(min(left, LIMIT))
                        if not line:
                            return
                        left -= len(line)
                else:
                    yield line
    except OSError:
        coverage["read_errors"] += 1


def paths(since: float, coverage: Counter) -> Iterator[tuple[str, Path]]:
    roots = {p.resolve() for pattern in (".claude/projects", ".claude-*/projects", ".claude-*/*/projects")
             for p in HOME.glob(pattern) if p.is_dir()}
    roots.update((AUDIT / "configs").glob("*/projects"))
    roots.add(AUDIT / "sessions")
    roots.update(HOME / ".codex" / name for name in ("sessions", "archived_sessions"))
    seen = set()

    def failed(_: OSError) -> None:
        coverage["walk_errors"] += 1

    for base in sorted(roots):
        if not base.is_dir():
            continue
        for parent, _, files in os.walk(base, onerror=failed):
            for name in files:
                if not name.endswith(".jsonl"):
                    continue
                path = Path(parent, name)
                try:
                    meta = path.lstat()
                except OSError:
                    coverage["stat_errors"] += 1
                    continue
                key = meta.st_dev, meta.st_ino
                if key in seen or path.is_symlink() or not path.is_file():
                    continue
                seen.add(key)
                src = ("codex" if path.is_relative_to(HOME / ".codex")
                       or path.is_relative_to(AUDIT / "sessions/codex") else "claude")
                coverage[src + "_files"] += 1
                if meta.st_mtime >= since:
                    coverage[src + "_read"] += 1
                    yield src, path


def reason(detail: str) -> str:
    for prefix, category in (("슬롯", "slots"), ("공용 한도", "budget"), ("legacy", "legacy"),
                             ("memory pressure", "psi"), ("host or ancestor", "headroom"),
                             ("34 GiB", "threshold"), ("admission lock", "lock"), (SPACING_REASON, "spacing")):
        if detail.startswith(prefix):
            return category
    return "other"


def classify(failed: bool, wrapped: bool, output: str, code: int | None) -> str:
    if not failed:
        return "ok"
    if HOOK.search(output[:2048]):
        return "hook"
    if wrapped and "Running as unit:" not in output:
        if code in (None, 75) and (match := REJECTION.search(output[:2048])):
            return reason(match[1])
        if "슬롯 상태를 확인하지 못했습니다" in output or "Failed to connect to" in output[:500] and "bus" in output[:500]:
            return "bus"
    return "other_failure"


def pool_snapshot() -> dict[str, int] | None:
    """Sample now, not at the time of historical refusals."""
    try:
        name = (HOME / ".local/libexec/heavy-run/pool-name").read_text().strip()
        pool = admission.pool_path(name)
        stats = dict(line.split() for line in (pool / "memory.stat").read_text().splitlines())
        values = {key: int(stats[key]) for key in ("anon", "file", "inactive_file", "shmem")}
        for field in ("current", "peak", "max", "high"):
            values[field] = admission.number(pool / ("memory." + field))
        return {key: value // admission.MIB for key, value in values.items()}
    except (OSError, ValueError, KeyError):
        return None


class Window:
    def __init__(self) -> None:
        self.sources: dict[str, Counter] = {k: Counter() for k in ("t3", "claude", "codex", "union")}
        self.hooks: Counter = Counter()
        self.admissions: list[dict] = []

    def report(self) -> dict:
        counts = {}
        for key, values in self.sources.items():
            counts[key] = {"outcomes": sum(values.values()), "failed": sum(values.values()) - values["ok"],
                           "denied": sum(values[c] for c in ("slots", "budget", "legacy", "psi", "headroom",
                                                             "threshold", "lock", "spacing")), "breakdown": values}
        return {"commands": counts, "provider_hook_blocks": self.hooks,
                "admissions": waits(self.admissions),
                "by_profile": {name: waits([e for e in self.admissions if e["profile"] == base])
                               for base, name in NAMES.items() if any(e["profile"] == base for e in self.admissions)}}


class Audit:
    def __init__(self, times: list[float]) -> None:
        self.times = times
        self.windows = [Window() for _ in times[1:]]
        self.seen: set[tuple[str, str]] = set()
        self.union: dict[str, str] = {}
        self.coverage: Counter = Counter()

    def window(self, ts: float) -> Window | None:
        for i, window in enumerate(self.windows):
            if self.times[i] <= ts < self.times[i+1]:
                return window
        return None

    def finish(self, src: str, ident: str, ts: float, result: str) -> None:
        window = self.window(ts)
        if not window or not ident or (src, ident) in self.seen:
            return
        self.seen.add((src, ident))
        window.sources[src][result] += 1
        if ident not in self.union:
            window.sources["union"][result] += 1
            self.union[ident] = result
        else:
            self.coverage["mirrored"] += 1
            if self.union[ident] != result:
                self.coverage["discordant"] += 1

    def t3(self) -> None:
        db = T3 / "statev2.sqlite"
        if not db.is_file():
            self.coverage["missing_t3"] += 1
            return
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=20)) as conn:
            conn.execute("PRAGMA query_only=1")
            conn.execute("PRAGMA cache_size=-16384")
            # Restrict to recently updated threads so SQLite can seek by
            # (thread_id, type) instead of reading every historical payload.
            for (raw,) in conn.execute("""
                SELECT payload_json FROM orchestration_v2_projection_turn_items
                WHERE thread_id IN (SELECT thread_id FROM orchestration_v2_projection_threads WHERE updated_at>=?)
                AND updated_at>=? AND type IN ('command_execution','dynamic_tool')
            """, (iso(self.times[0]), iso(self.times[0]))):
                try:
                    item = json.loads(raw)
                    if item["type"] == "dynamic_tool" and item.get("toolName") not in (
                            "Bash", "shell", "shell_command", "exec_command", "run_shell_command"):
                        continue
                    ts = stamp(item.get("completedAt") or item["updatedAt"])
                    if not self.window(ts):
                        continue
                    if item["status"] not in ("completed", "failed"):
                        self.coverage["t3_" + ("running" if item["status"] == "running" else "other_status")] += 1
                        continue
                    ident = (item.get("nativeItemRef") or {}).get("nativeId") or item["id"]
                    wrapped = bool(WRAPPER.search(str(item.get("input", ""))))
                    self.finish("t3", ident, ts, classify(item["status"] == "failed", wrapped,
                                                        str(item.get("output") or ""), item.get("exitCode")))
                except (ValueError, TypeError, KeyError, AttributeError):
                    self.coverage["invalid_t3"] += 1

    def transcripts(self) -> None:
        for src, path in paths(self.times[0], self.coverage):
            bash: dict[str, bool] = {}
            for line in rows(path, self.coverage):
                if src == "codex":
                    if not any(k in line for k in (b'CommandExecution"', b'exec_command_end"', b'commandExecution"')):
                        continue
                elif b'"tool_use"' not in line and b'"tool_result"' not in line:
                    continue
                try:
                    r = json.loads(line)
                    if src == "claude" and r.get("type") not in ("assistant", "user"):
                        continue  # API request snapshots include copies of past tool results.
                    ts = stamp(r["timestamp"])
                    if src == "codex":
                        payload = r.get("payload") or {}
                        cmd = payload.get("item") or payload
                        if r["type"] != "event_msg" or cmd.get("type") not in (
                                "CommandExecution", "commandExecution", "exec_command_end"):
                            continue
                        if "stdin" in str(cmd.get("source", "")).lower():
                            continue
                        code = cmd.get("exit_code", cmd.get("exitCode"))
                        status = cmd.get("status")
                        if status in ("cancelled", "interrupted") or code is None and status not in ("completed", "failed"):
                            continue
                        result = classify(status == "failed" or code not in (None, 0),
                                          bool(WRAPPER.search(str(cmd.get("command", "")))),
                                          str(cmd.get("aggregated_output") or cmd.get("aggregatedOutput") or ""), code)
                        self.finish(src, cmd.get("id") or cmd.get("call_id") or "", ts, result)
                    else:
                        for part in (r.get("message") or {}).get("content") or []:
                            if not isinstance(part, dict):
                                continue
                            if part.get("type") == "tool_use" and part.get("name") in ("Bash", "BashTool", "bash"):
                                bash[part["id"]] = bool(WRAPPER.search(str(part.get("input"))))
                            if part.get("type") == "tool_result" and (ident := part.get("tool_use_id")) in bash:
                                result = classify(bool(part.get("is_error")), bash[ident], str(part.get("content")), None)
                                self.finish(src, ident, ts, result)
                except (ValueError, TypeError, KeyError, AttributeError):
                    self.coverage["invalid_" + src] += 1

    def hooks(self) -> None:
        seen = set()
        for path in (T3 / "logs/provider").glob("events.*.log*"):
            if path.is_symlink() or path.stat().st_mtime < self.times[0]:
                continue
            self.coverage["provider_files"] += 1
            for line in rows(path, self.coverage):
                if b"hook/completed" not in line or b"zero-swap scope." not in line:
                    continue
                try:
                    window = self.window(stamp(line[1:25].decode()))
                    if not window:
                        continue
                    payload = json.loads(line.split(b": ", 1)[1])["event"]["payload"]
                    if payload.get("method") != "hook/completed":
                        continue
                    run = payload["params"]["run"]
                    match = HOOK.search(str(run))
                    if match and run["id"] not in seen:
                        window.hooks[match[1]] += 1
                        seen.add(run["id"])
                except (KeyError, AttributeError, ValueError, IndexError, TypeError):
                    self.coverage["invalid_hook"] += 1

    def launcher(self) -> None:
        for line in rows(runtime_dir() / "admissions.jsonl", self.coverage):
            try:
                event = json.loads(line)
                ts = int(event["time"])
                self.coverage.setdefault("log_first_epoch", ts)
                self.coverage["log_last_epoch"] = ts
                window = self.window(ts)
                if window and event["profile"] in NAMES and type(event["admitted"]) is bool:
                    window.admissions.append(event)
            except (KeyError, ValueError, TypeError):
                self.coverage["invalid_admission"] += 1

    def report(self) -> dict:
        return {"coverage": self.coverage, "pool_now_mib": pool_snapshot(),
                "windows": [dict(since=iso(self.times[i]), until=iso(self.times[i+1]),
                                 learning=history.activity(self.times[i], self.times[i+1]), **window.report())
                            for i, window in enumerate(self.windows)]}


def waits(events: list[dict]) -> dict:
    elapsed = sorted(e["wait_ms"] for e in events)
    exact = [e for e in events if "retries" in e]
    slow = [e for e in events if e["wait_ms"] >= 1000]
    denied = [e for e in events if not e["admitted"]]
    result: dict = {
        "n": len(events), "denied": len(denied), "reasons": Counter(reason(e["reason"]) for e in denied),
        "learning_admitted": Counter(e.get("learning", "unknown") for e in events if e["admitted"]),
        "learning_denied": Counter(e.get("learning", "unknown") for e in denied),
        "elapsed_ms": sum(elapsed), "p50_ms": elapsed[(len(elapsed)-1)//2] if elapsed else None,
        "p95_ms": elapsed[(len(elapsed)*95-1)//100] if elapsed else None,
        "max_ms": max(elapsed, default=None), "ge_1s": len(slow),
        "admitted_ge_1s": sum(e["admitted"] for e in slow),
        "denied_ms": sum(e["wait_ms"] for e in denied), "exact_n": len(exact),
        "retried": sum(e["retries"] > 0 for e in exact),
        "admitted_after_retry": sum(e["retries"] > 0 and e["admitted"] for e in exact),
        "first_blocks": Counter(reason(e["first_block"]) for e in exact if e.get("first_block")),
        "sleep_ms": sum(e["sleep_ms"] for e in exact),
    }
    measured = [e for e in events if type(e.get("spacing_seconds")) is int
                and type(e.get("spacing_sleep_ms")) is int]
    if measured:
        held = [e for e in measured if e["spacing_sleep_ms"] > 0]
        result["spacing"] = {
            "seconds": Counter(e["spacing_seconds"] for e in measured),
            "sleep_ms": sum(e["spacing_sleep_ms"] for e in held),
            "admitted_after_wait": sum(e["admitted"] for e in held),
            "denied_after_wait": sum(not e["admitted"] for e in held),
        }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, type=stamp)
    parser.add_argument("--until", required=True, type=stamp)
    parser.add_argument("--split", type=stamp, action="append", default=[])
    args = parser.parse_args()
    times = [args.since, *args.split, args.until]
    if times != sorted(set(times)):
        parser.error("boundaries must be in strictly increasing order")
    audit = Audit(times)
    for source in (audit.launcher, audit.t3, audit.transcripts, audit.hooks):
        try:
            source()
        except (OSError, sqlite3.Error):
            audit.coverage[source.__name__ + "_error"] += 1
    print(json.dumps(audit.report(), indent=2))


if __name__ == "__main__":
    main()
