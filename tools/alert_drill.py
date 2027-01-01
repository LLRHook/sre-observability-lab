"""Offline exercise with one synthetic episode per alert and explicit recovery events."""

import argparse
import csv
import json
import re
from dataclasses import asdict, dataclass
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


def recovery(events: dict[tuple[datetime, str], int]) -> tuple[str, int | None, str]:
    firing = [at for at, state in events if state == "firing"]
    resolved = [at for at, state in events if state == "resolved"]
    if not firing:
        return "unknown", None, "unknown (no firing)"
    if not resolved:
        return "unknown", None, "unknown (no resolution)"
    if len(resolved) != 1:
        return "ambiguous", None, "ambiguous (multiple resolutions)"
    end = resolved[0]
    if end in firing:
        return "ambiguous", None, "ambiguous (conflicting states at one instant)"
    if end < max(firing):
        return "ambiguous", None, "ambiguous (firing after resolution)"
    start = min(firing)
    seconds = (end - start) // timedelta(seconds=1)
    return (
        "resolved",
        seconds,
        f"{seconds}s (rows {events[start, 'firing']} -> {events[end, 'resolved']})",
    )


@dataclass
class Episode:
    name: str
    arrivals: list[dict[str, str | int]]
    verdict: str
    seconds: int | None
    explanation: str
    duplicates: list[str]
    late: list[str]
    gaps: list[str]
    missing: int

    def summary(self) -> str:
        return (
            f"{self.name} | recovery = {self.explanation}\n"
            f"  duplicate rows = {', '.join(self.duplicates) or 'none'}"
            f" | late rows = {', '.join(self.late) or 'none'}\n"
            f"  gaps = {', '.join(self.gaps) or 'none'}"
        )


def grade(rows: list[list[str]]) -> list[Episode]:
    streams: dict[str, list[tuple[int, datetime, str]]] = {}
    for row, fields in enumerate(rows, 1):
        if len(fields) != 3 or not fields[0].strip() or fields[2] not in {"firing", "resolved"}:
            raise ValueError(f"row {row}: expected alert,at,firing|resolved")
        alert, at, state = fields
        streams.setdefault(alert, []).append((row, timestamp(at, row), state))

    episodes = []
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

        missing = 0
        for left, right in pairwise(sorted(ticks)):
            steps, remainder = divmod(right - left, STEP)
            if remainder:
                raise ValueError(f"row {ticks[right]}: off the 15s cadence for {alert}")
            if steps > 1:
                missing += steps - 1
                first = (left + STEP).isoformat().replace("+00:00", "Z")
                gaps.append(
                    f"{steps - 1} missing from {first} (rows {ticks[left]} -> {ticks[right]})"
                )
        verdict, seconds, explanation = recovery(events)
        episodes.append(
            Episode(
                name=alert,
                arrivals=[
                    {
                        "row": row,
                        "value": rows[row - 1][1],
                        "utc": at.isoformat().replace("+00:00", "Z"),
                        "state": state,
                    }
                    for row, at, state in stream
                ],
                verdict=verdict,
                seconds=seconds,
                explanation=explanation,
                duplicates=duplicates,
                late=late,
                gaps=gaps,
                missing=missing,
            )
        )
    return episodes


def scorecard(rows: list[list[str]]) -> str:
    return "\n".join(episode.summary() for episode in grade(rows))


def workbook(episodes: list[Episode]) -> str:
    template = Path(__file__).with_name("alert_drill.html").read_text(encoding="utf-8")
    payload = json.dumps([asdict(episode) for episode in episodes], separators=(",", ":"))
    return template.replace("<!--EPISODES-->", payload.replace("<", r"\u003c"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--html", type=Path, help="create a self-contained exercise at a new path")
    output.add_argument("--answers", action="store_true", help="show the scored handoff")
    args = parser.parse_args()
    with FIXTURE.open(encoding="utf-8", newline="") as source:
        reader = csv.reader(source)
        header, rows = next(reader, None), list(reader)
    if header != ["alert", "at", "status"] or not rows:
        parser.error("expected alert,at,status and at least one observation")
    try:
        episodes = grade(rows)
    except ValueError as exc:
        parser.error(str(exc))
    if args.html:
        try:
            with args.html.open("x", encoding="utf-8") as output_file:
                output_file.write(workbook(episodes))
        except OSError as exc:
            parser.error(str(exc))
        return
    if args.answers:
        print("\n".join(episode.summary() for episode in episodes))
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
