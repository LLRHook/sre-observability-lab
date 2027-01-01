"""Preview the operational effect of two SLO specs without writing rules."""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

if __package__:
    from . import slo_gen
else:
    import slo_gen


def _describe(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    generated = slo_gen.generate(spec)
    defaults = spec.get("defaults", {})
    by_name = {}
    for slo in spec["slos"]:
        objective = Decimal(str(slo["objective"]))
        by_name[slo["name"]] = {
            "settings": {
                "service": slo["service"],
                "team": slo.get("team", "platform-sre"),
                "objective_percent": format(objective.normalize(), "f"),
                "budget_per_million": format(((100 - objective) * 10_000).normalize(), "f"),
                "window": slo.get("window", defaults.get("window", "30d")),
                "interval": slo.get("evaluation_interval", defaults.get("evaluation_interval")),
            },
            "groups": [],
            "rules": {},
        }
    for group in generated["groups"]:
        name = group["rules"][0]["labels"]["slo"]
        item = by_name[name]
        item["groups"].append(group)
        for rule in group["rules"]:
            key = rule.get("record") or rule["alert"]
            item["rules"][key] = rule
    return by_name


def _changed_fields(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    return sorted(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare effective groups per SLO, independent of spec and service order."""
    base = _describe(before)
    candidate = _describe(after)
    changes = []
    for name in sorted(base.keys() | candidate.keys()):
        old, new = base.get(name), candidate.get(name)
        if old and new and old["groups"] == new["groups"]:
            continue
        left = old["rules"] if old else {}
        right = new["rules"] if new else {}
        common = left.keys() & right.keys()
        changes.append(
            {
                "name": name,
                "change": "added" if not old else "removed" if not new else "changed",
                "before": old["settings"] if old else None,
                "after": new["settings"] if new else None,
                "added": sorted(right.keys() - left.keys()),
                "removed": sorted(left.keys() - right.keys()),
                "modified": {
                    key: _changed_fields(left[key], right[key])
                    for key in sorted(common)
                    if left[key] != right[key]
                },
                "reordered": (
                    [key for key in left if key in common]
                    != [key for key in right if key in common]
                ),
            }
        )
    return {"before_count": len(base), "after_count": len(candidate), "changes": changes}


def describe(report: dict[str, Any]) -> str:
    rows = report["changes"]
    lines = [
        f"SLOs   {report['before_count']} before   {report['after_count']} after   {len(rows)} affected"
    ]
    for row in rows:
        old = row["before"] or {}
        new = row["after"] or {}
        lines.append(f"\n{row['change'].upper()}   {row['name']}")
        for field in _changed_fields(old, new):
            values = []
            for entry in (old, new):
                if entry:
                    value = entry[field]
                    values.append("global default" if value is None else value)
            label = field.replace("_", " ")
            lines.append(f"  {label}   {' -> '.join(values)}")
        counts = [f"{len(row[k])} {k}" for k in ("added", "removed", "modified")]
        lines.append(f"  rules   {', '.join(counts)}")
        if row["reordered"]:
            lines.append("  shared rules changed order")
        for kind in ("added", "removed", "modified"):
            for key in row[kind]:
                if not key.startswith("slo:"):
                    fields = ", ".join(row["modified"].get(key, []))
                    suffix = f"   {fields}" if fields else ""
                    lines.append(f"  {kind} alert   {key}{suffix}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path, help="earlier SLO specification")
    parser.add_argument("after", type=Path, nargs="?", default=slo_gen.DEFAULT_SPEC)
    parser.add_argument("--json", action="store_true", help="include every affected rule and field")
    parser.add_argument("--check", action="store_true", help="exit 1 when generated groups differ")
    args = parser.parse_args(argv)
    try:
        report = compare(slo_gen.load_spec(args.before), slo_gen.load_spec(args.after))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Cannot compare specifications. {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else describe(report))
    return int(args.check and bool(report["changes"]))


if __name__ == "__main__":
    sys.exit(main())
