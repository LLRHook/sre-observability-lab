"""Offline exercise with one synthetic episode per alert and explicit recovery events."""

import argparse
import csv
import re
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/alert_drill.csv"
STEP = timedelta(seconds=15)
STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(Z|[+-][0-9]{2}:[0-5][0-9])"
)


def timestamp(value: str, row: int) -> datetime:
    try:
        if not STAMP.fullmatch(value):
            raise ValueError
        return datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"row {row}: expected whole seconds with Z or an offset") from exc


def recovery(events: dict[tuple[datetime, str], int]) -> str:
    firing = [at for at, state in events if state == "firing"]
    resolved = [at for at, state in events if state == "resolved"]
    if not firing:
        return "unknown (no firing)"
    if not resolved:
        return "unknown (no resolution)"
    if len(resolved) != 1:
        return "ambiguous (multiple resolutions)"
    end = resolved[0]
    if end in firing:
        return "ambiguous (conflicting states at one instant)"
    if end < max(firing):
        return "ambiguous (firing after resolution)"
    start = min(firing)
    seconds = (end - start) // timedelta(seconds=1)
    return f"{seconds}s (rows {events[start, 'firing']} -> {events[end, 'resolved']})"


def scorecard(rows: list[list[str]]) -> str:
    streams: dict[str, list[tuple[int, datetime, str]]] = {}
    for row, fields in enumerate(rows, 1):
        if len(fields) != 3 or not fields[0].strip() or fields[2] not in {"firing", "resolved"}:
            raise ValueError(f"row {row}: expected alert,at,firing|resolved")
        alert, at, state = fields
        streams.setdefault(alert, []).append((row, timestamp(at, row), state))

    lines = []
    for alert, stream in streams.items():
        events = {}
        ticks = {}
        duplicates, late, gaps = [], [], []
        latest = stream[0][1]
        for row, at, state in stream:
            # Classify retries before testing order. Keep the first row as evidence.
            if (at, state) in events:
                duplicates.append(str(row))
                continue
            events[at, state] = row
            ticks.setdefault(at, row)
            if at < latest:
                late.append(str(row))
            latest = max(latest, at)

        for left, right in pairwise(sorted(ticks)):
            steps, remainder = divmod(right - left, STEP)
            if remainder:
                raise ValueError(f"row {ticks[right]}: off the 15s cadence for {alert}")
            if steps > 1:
                first = (left + STEP).isoformat().replace("+00:00", "Z")
                gaps.append(
                    f"{steps - 1} missing from {first} (rows {ticks[left]} -> {ticks[right]})"
                )
        lines.extend(
            [
                f"{alert} | recovery = {recovery(events)}",
                f"  duplicate rows = {', '.join(duplicates) or 'none'}"
                f" | late rows = {', '.join(late) or 'none'}",
                f"  gaps = {', '.join(gaps) or 'none'}",
            ]
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", action="store_true", help="show the scored handoff")
    args = parser.parse_args()
    with FIXTURE.open(encoding="utf-8", newline="") as source:
        reader = csv.reader(source)
        header, rows = next(reader, None), list(reader)
    if header != ["alert", "at", "status"] or not rows:
        parser.error("expected alert,at,status and at least one observation")
    try:
        answers = scorecard(rows)
    except ValueError as exc:
        parser.error(str(exc))
    if args.answers:
        print(answers)
        return
    print("One episode per alert. Expect a sample every 15s. Rows are in arrival order.")
    print("Compare times in UTC. Ignore retries before checking for late arrivals.")
    print("Measure from first firing to explicit resolution. A gap alone proves neither.")
    for row, (alert, at, state) in enumerate(rows, 1):
        print(f"{row:2}  {alert:36}  {at:25}  {state}")
    print("Which rows are retries or late? Which ticks are missing?")
    print("How long until each alert resolved? Flag any uncertain answers.")
    print("Run again with --answers to check your handoff.")


if __name__ == "__main__":
    main()
