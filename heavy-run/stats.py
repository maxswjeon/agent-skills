"""Summarize systemd accounting for bounded job scopes without command text."""
import argparse
import json
import subprocess
from collections.abc import Iterable

GROUPS = {
    "micro-job.scope": ("micro-job.scope", *(f"micro-job-{n}.scope" for n in range(2, 9))),
    "light-job.scope": ("light-job.scope", *(f"light-job-{n}.scope" for n in range(2, 5))),
    "medium-job.scope": ("medium-job.scope", "medium-job-2.scope"),
    "heavy-job.scope": ("heavy-job.scope",),
}
UNIT_GROUP = {unit: group for group, units in GROUPS.items() for unit in units}
FIELDS = "USER_UNIT,USER_INVOCATION_ID,JOB_RESULT,UNIT_RESULT,MEMORY_PEAK"


def summarize(lines: Iterable[str]) -> dict:
    starts: dict[str, set[str]] = {group: set() for group in GROUPS}
    peaks: dict[str, dict[str, int]] = {group: {} for group in GROUPS}
    ooms: dict[str, set[str]] = {group: set() for group in GROUPS}
    for line in lines:
        event = json.loads(line)
        group = UNIT_GROUP.get(event.get("USER_UNIT"))
        job = event.get("USER_INVOCATION_ID")
        if group is None or not isinstance(job, str) or not job:
            continue
        if event.get("JOB_RESULT") == "done":
            starts[group].add(job)
        if event.get("UNIT_RESULT") == "oom-kill":
            ooms[group].add(job)
        value = str(event.get("MEMORY_PEAK", ""))
        if value.isdecimal() and 0 < int(value) < 2**64 - 1:
            peaks[group][job] = max(peaks[group].get(job, 0), int(value))

    report = {}
    for group in GROUPS:
        samples = sorted(peaks[group].values())
        report[group] = {
            "starts_reported": len(starts[group]),
            "peaks_reported": len(samples),
            "p95_peak_bytes": samples[(len(samples) * 95 - 1) // 100] if samples else None,
            "max_peak_bytes": samples[-1] if samples else None,
            "oom_kills_reported": len(ooms[group]),
        }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", default="7 days ago", help="journal start time (default: 7 days ago)")
    args = parser.parse_args()
    command = [
        "journalctl", "--user", "--quiet", "--no-pager", "--output=json",
        f"--output-fields={FIELDS}", f"--since={args.since}",
        *(f"--user-unit={unit}" for units in GROUPS.values() for unit in units),
    ]
    with subprocess.Popen(command, text=True, stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        report = summarize(process.stdout)
        if process.wait():
            return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
