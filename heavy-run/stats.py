"""Summarize systemd accounting for both job sizes without reading command text."""
import argparse
import json
import subprocess
from collections.abc import Iterable

UNITS = ("light-job.scope", "heavy-job.scope")
FIELDS = "USER_UNIT,USER_INVOCATION_ID,JOB_RESULT,UNIT_RESULT,MEMORY_PEAK"


def summarize(lines: Iterable[str]) -> dict:
    starts: dict[str, set[str]] = {unit: set() for unit in UNITS}
    peaks: dict[str, dict[str, int]] = {unit: {} for unit in UNITS}
    ooms: dict[str, set[str]] = {unit: set() for unit in UNITS}
    for line in lines:
        event = json.loads(line)
        unit = event.get("USER_UNIT")
        job = event.get("USER_INVOCATION_ID")
        if unit not in UNITS or not isinstance(job, str) or not job:
            continue
        if event.get("JOB_RESULT") == "done":
            starts[unit].add(job)
        if event.get("UNIT_RESULT") == "oom-kill":
            ooms[unit].add(job)
        value = str(event.get("MEMORY_PEAK", ""))
        if value.isdecimal() and 0 < int(value) < 2**64 - 1:
            peaks[unit][job] = max(peaks[unit].get(job, 0), int(value))

    report = {}
    for unit in UNITS:
        samples = sorted(peaks[unit].values())
        report[unit] = {
            "starts_reported": len(starts[unit]),
            "peaks_reported": len(samples),
            "p95_peak_bytes": samples[(len(samples) * 95 - 1) // 100] if samples else None,
            "max_peak_bytes": samples[-1] if samples else None,
            "oom_kills_reported": len(ooms[unit]),
        }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", default="7 days ago", help="journal start time (default: 7 days ago)")
    args = parser.parse_args()
    command = [
        "journalctl", "--user", "--quiet", "--no-pager", "--output=json",
        f"--output-fields={FIELDS}", f"--since={args.since}",
        *(f"--user-unit={unit}" for unit in UNITS),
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
