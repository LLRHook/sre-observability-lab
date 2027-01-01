#!/usr/bin/env python3
"""Generate Prometheus recording and alerting rules from slo/slos.yaml.

Usage:
    python tools/slo_gen.py                        # write prometheus/rules/generated/slo_rules.yml
    python tools/slo_gen.py --check                # exit 1 if the committed file is stale (CI)
    python tools/slo_gen.py --validate-only        # validate spec without serializing rules
    python tools/slo_gen.py --spec f --out g       # explicit paths
    python tools/slo_gen.py --spec f --out-dir d   # one rule file per service (<service>.yml)

Why generate instead of hand-write: one SLO needs ~7 windows x 2 recording rules
plus 2 alerts plus budget rules. Hand-maintaining that for every service is where
inconsistencies creep in (a window missing here, a wrong threshold there). The
spec is the thing humans edit; the rules are an artifact, checked in so promtool
can test them and reviewers can diff them.
"""

from __future__ import annotations

import argparse
import functools
import math
import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parent.parent
DEFAULT_SPEC = REPO / "slo" / "slos.yaml"
DEFAULT_OUT = REPO / "prometheus" / "rules" / "generated" / "slo_rules.yml"

_DURATION = re.compile(r"^(\d+)([smhdw])$")
_SLO_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SAFE_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_SEVERITIES = ("page", "ticket")
_CLOSING_DELIM = {"(": ")", "[": "]", "{": "}"}
_OPENING_FOR = {v: k for k, v in _CLOSING_DELIM.items()}

_YAML_LOADER: type[yaml.SafeLoader] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_BASE_DUMPER: type[yaml.SafeDumper] = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


@functools.lru_cache(maxsize=256)
def _parse_duration_seconds(text: str) -> int:
    m = _DURATION.match(text)
    if not m:
        raise ValueError(f"bad duration {text!r}; expected e.g. 5m, 1h, 30d")
    return int(m.group(1)) * _SECONDS[m.group(2)]


def duration_seconds(text: str, *, allow_zero: bool = False) -> int:
    if isinstance(text, bool) or not isinstance(text, (str, int)):
        raise ValueError(f"bad duration {text!r}; expected e.g. 5m, 1h, 30d")
    seconds = _parse_duration_seconds(str(text))
    if not allow_zero and seconds <= 0:
        raise ValueError(f"duration must be positive: {text!r}")
    return seconds


def _finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number: {value!r}")
    try:
        out = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} must be finite") from exc
    if not math.isfinite(out):
        raise ValueError(f"{label} must be finite: {value!r}")
    return out


def _check_balanced_promql(expr: str) -> str | None:
    """Verify balanced (), [], {} and closed string literals in a PromQL template."""
    stack: list[str] = []
    in_quote: str | None = None
    escaped = False
    for ch in expr:
        if in_quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\" and in_quote != "`":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'", "`"):
            in_quote = ch
        elif ch in _CLOSING_DELIM:
            stack.append(ch)
        elif ch in _OPENING_FOR:
            if not stack or stack[-1] != _OPENING_FOR[ch]:
                return f"unbalanced {ch!r}"
            stack.pop()
    if in_quote is not None:
        return f"unterminated {in_quote} string"
    if stack:
        return f"unclosed {stack[-1]!r}"
    return None


def _alert_stem(slo_name: str) -> str:
    return "".join(part.capitalize() for part in slo_name.split("-"))


def _validate_alerting(
    alerting: dict[str, Any], slo_window_s: int | None, context: str, errors: list[str]
) -> dict[int, str]:
    """Return spellings of valid windows without rereading malformed entries."""
    window_by_sec: dict[int, str] = {}
    for severity in _SEVERITIES:
        cfg = alerting.get(severity)
        if not isinstance(cfg, dict):
            errors.append(f"{context}: {severity} alerting config must be a mapping")
            continue
        if "for" in cfg:
            try:
                duration_seconds(cfg["for"], allow_zero=True)
            except ValueError as exc:
                errors.append(f"{context}.{severity}.for: {exc}")
        windows_cfg = cfg.get("windows")
        if not isinstance(windows_cfg, list) or not windows_cfg:
            errors.append(f"{context}: no {severity} windows defined")
            continue
        seen_pairs: set[tuple[int, int]] = set()
        for w in windows_cfg:
            if not isinstance(w, dict):
                errors.append(f"{context}.{severity}: window entry must be a mapping: {w!r}")
                continue
            missing = [k for k in ("long", "short", "burn_rate") if k not in w]
            if missing:
                errors.append(f"{context}.{severity}: window missing {', '.join(missing)}: {w!r}")
                continue
            try:
                long_s = duration_seconds(w["long"])
                short_s = duration_seconds(w["short"])
            except ValueError as exc:
                errors.append(f"{context}.{severity}: {exc}")
                continue
            if long_s <= short_s:
                errors.append(f"{context}.{severity}: long window must exceed short window: {w}")
            if slo_window_s is not None and long_s > slo_window_s:
                errors.append(f"{context}.{severity}: long window {w['long']!r} exceeds SLO window")
            pair = (long_s, short_s)
            if pair in seen_pairs:
                errors.append(f"{context}.{severity}: duplicate window pair: {w}")
            seen_pairs.add(pair)
            try:
                br = _finite_float(w["burn_rate"], "burn_rate")
            except ValueError as exc:
                errors.append(f"{context}.{severity}: {exc}")
            else:
                if br <= 0:
                    errors.append(f"{context}.{severity}: burn_rate must be positive: {w}")
            for key, sec in (("long", long_s), ("short", short_s)):
                w_str = str(w[key])
                prev = window_by_sec.get(sec)
                if prev is not None and prev != w_str:
                    errors.append(
                        f"{context}: equivalent window durations {prev!r} and {w_str!r} conflict"
                    )
                else:
                    window_by_sec[sec] = w_str
    return window_by_sec


def collect_validation_errors(spec: Any) -> list[str]:
    """Return all validation errors for a spec without stopping on the first."""
    if not isinstance(spec, dict):
        return ["spec must be a YAML mapping"]

    errors: list[str] = []
    if spec.get("apiVersion") != "lab/v1":
        errors.append("apiVersion must be lab/v1")

    defaults = spec.get("defaults", {})
    if not isinstance(defaults, dict):
        errors.append("defaults must be a mapping")
        defaults = {}

    default_window = defaults.get("window", "30d")
    default_window_s: int | None = None
    try:
        default_window_s = duration_seconds(default_window)
    except ValueError as exc:
        errors.append(f"defaults.window: {exc}")

    if "evaluation_interval" in defaults:
        try:
            duration_seconds(defaults["evaluation_interval"])
        except ValueError as exc:
            errors.append(f"defaults.evaluation_interval: {exc}")

    default_alerting: dict[str, Any] | None = None
    default_spellings: dict[int, str] = {}
    if "alerting" in defaults:
        try:
            default_alerting = merged_alerting(spec, {})
        except ValueError as exc:
            errors.append(f"defaults.alerting: {exc}")
        else:
            default_spellings = _validate_alerting(
                default_alerting, default_window_s, "defaults.alerting", errors
            )

    slos = spec.get("slos")
    if not isinstance(slos, list) or not slos:
        errors.append("slos must be a non-empty list")
        return errors

    names: set[str] = set()
    alert_stems: dict[str, str] = {}

    for idx, slo in enumerate(slos):
        if not isinstance(slo, dict):
            errors.append(f"slos[{idx}] must be a mapping")
            continue
        label = str(slo.get("name", f"slos[{idx}]"))

        for key in ("name", "service", "objective", "sli", "runbook_url", "dashboard_url"):
            if key not in slo:
                errors.append(f"slo missing {key!r}: {slo}")

        name = slo.get("name")
        if isinstance(name, str):
            if not _SLO_NAME.fullmatch(name):
                errors.append(f"slo name must be lowercase kebab-case: {name!r}")
            elif name in names:
                errors.append(f"duplicate slo name {name!r}")
            else:
                names.add(name)
                stem = _alert_stem(name)
                prev_name = alert_stems.get(stem)
                if prev_name is not None:
                    errors.append(
                        f"duplicate alert name stem {stem!r} from {prev_name!r} and {name!r}"
                    )
                else:
                    alert_stems[stem] = name
        elif "name" in slo:
            errors.append(f"slo name must be lowercase kebab-case: {name!r}")

        if "service" in slo:
            svc = slo["service"]
            if not isinstance(svc, str) or not _SAFE_LABEL.fullmatch(svc):
                errors.append(f"{label}: invalid service label {svc!r}")

        if "team" in slo:
            team = slo["team"]
            if not isinstance(team, str) or not _SAFE_LABEL.fullmatch(team):
                errors.append(f"{label}: invalid team label {team!r}")

        for url_key in ("runbook_url", "dashboard_url"):
            if url_key in slo:
                val = slo[url_key]
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{label}: {url_key} must be a non-empty string")

        if "objective" in slo:
            try:
                obj = _finite_float(slo["objective"], "objective")
            except ValueError as exc:
                errors.append(f"{label}: {exc}")
            else:
                if not 0 < obj < 100:
                    errors.append(f"objective must be a percentage in (0, 100): {slo['objective']}")

        slo_window = slo.get("window", default_window)
        slo_window_s = default_window_s
        if "window" in slo:
            try:
                slo_window_s = duration_seconds(slo_window)
            except ValueError as exc:
                errors.append(f"{label}.window: {exc}")
                slo_window_s = None

        if "evaluation_interval" in slo:
            try:
                duration_seconds(slo["evaluation_interval"])
            except ValueError as exc:
                errors.append(f"{label}.evaluation_interval: {exc}")

        if "sli" in slo:
            sli = slo["sli"]
            if not isinstance(sli, dict):
                errors.append(f"{label}: sli must be a mapping")
            else:
                if sli.get("type") != "ratio":
                    errors.append(f"{label}: only sli.type=ratio is supported")
                for key in ("errors", "total"):
                    expr = sli.get(key)
                    if not isinstance(expr, str) or "{{window}}" not in expr:
                        errors.append(
                            f"{label}: sli.{key} must contain the [{{{{window}}}}] placeholder"
                        )
                    else:
                        syntax_err = _check_balanced_promql(expr)
                        if syntax_err is not None:
                            errors.append(f"{label}: sli.{key} syntax error: {syntax_err}")

        # Validate per-SLO alerting overrides, or check defaults against a shorter SLO window.
        spellings = default_spellings
        has_override = "alerting" in slo
        if (
            has_override
            or default_alerting is None
            or (
                slo_window_s is not None
                and default_window_s is not None
                and slo_window_s < default_window_s
            )
        ):
            try:
                eff_alerting = merged_alerting(spec, slo)
            except ValueError as exc:
                errors.append(f"{label}.alerting: {exc}")
            else:
                spellings = _validate_alerting(
                    eff_alerting, slo_window_s, f"{label}.alerting", errors
                )

        if slo_window_s is not None:
            other = spellings.get(slo_window_s)
            if other is not None and other != slo_window:
                errors.append(
                    f"{label}: equivalent window durations {other!r} and {slo_window!r} conflict"
                )

    return errors


def validate_spec(spec: dict[str, Any]) -> None:
    errors = collect_validation_errors(spec)
    if errors:
        raise ValueError("\n".join(errors))


def merged_alerting(spec: dict[str, Any], slo: dict[str, Any]) -> dict[str, Any]:
    defaults = spec.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError("defaults must be a mapping")
    base = defaults.get("alerting", {})
    override = slo.get("alerting", {})
    if not isinstance(base, dict) or not isinstance(override, dict):
        raise ValueError("alerting must be a mapping")
    out: dict[str, Any] = {}
    for severity in _SEVERITIES:
        base_sev = base.get(severity, {})
        over_sev = override.get(severity, {})
        if not isinstance(base_sev, dict) or not isinstance(over_sev, dict):
            raise ValueError(f"{severity} alerting must be a mapping")
        merged = dict(base_sev)
        merged.update(over_sev)
        if "windows" not in merged:
            raise ValueError(f"no {severity} windows defined")
        out[severity] = merged
    return out


def metric_name(slo_name: str) -> str:
    return slo_name.replace("-", "_")


def render(query: str, window: str) -> str:
    return " ".join(query.replace("{{window}}", window).split())


def _ordered_windows(alerting: dict[str, Any], slo_window: str) -> list[str]:
    seen: set[str] = {slo_window}
    for severity in _SEVERITIES:
        for w in alerting[severity]["windows"]:
            seen.add(w["long"])
            seen.add(w["short"])
    return sorted(seen, key=lambda text: (_parse_duration_seconds(text), text))


def _number(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _ratios(slo: dict[str, Any]) -> tuple[Decimal, Decimal]:
    # Rendering the objective with six significant digits turned 99.99999%
    # into vector(1), while the burn rules still had a non-zero budget.
    objective = Decimal(str(slo["objective"])) / 100
    return objective, 1 - objective


def _recording_rules_fast(
    slo: dict[str, Any],
    slo_window: str,
    windows: list[str],
) -> list[dict[str, Any]]:
    objective, budget = _ratios(slo)
    budget_s = _number(budget)
    slo_name = slo["name"]
    service = slo["service"]

    # Normalize query whitespace once per SLO rather than once per window.
    errors_tmpl = " ".join(slo["sli"]["errors"].split())
    total_tmpl = " ".join(slo["sli"]["total"].split())

    rules: list[dict[str, Any]] = [
        {
            "record": "slo:objective:ratio",
            "expr": f"vector({_number(objective)})",
            "labels": {"slo": slo_name, "service": service},
        },
        {
            "record": "slo:error_budget:ratio",
            "expr": f"vector({budget_s})",
            "labels": {"slo": slo_name, "service": service},
        },
    ]
    for window in windows:
        errors = errors_tmpl.replace("{{window}}", window)
        total = total_tmpl.replace("{{window}}", window)
        # `or vector(0)`: when no error series exist yet (a brand-new service with
        # zero 5xx), sum() of an empty vector is empty, not 0, and the whole ratio
        # would vanish. A healthy SLI must read 0, not "no data".
        rules.append(
            {
                "record": f"slo:sli_error:ratio_rate{window}",
                "expr": f"(({errors}) or vector(0)) / ({total})",
                "labels": {"slo": slo_name, "service": service},
            }
        )
        rules.append(
            {
                "record": f"slo:burn_rate:ratio_rate{window}",
                "expr": f'slo:sli_error:ratio_rate{window}{{slo="{slo_name}"}} / {budget_s}',
                "labels": {"slo": slo_name, "service": service},
            }
        )
    rules.append(
        {
            "record": "slo:error_budget_remaining:ratio",
            "expr": f'1 - (slo:sli_error:ratio_rate{slo_window}{{slo="{slo_name}"}} / {budget_s})',
            "labels": {"slo": slo_name, "service": service},
        }
    )
    return rules


def _alert_rules_fast(
    slo: dict[str, Any],
    slo_window: str,
    alerting: dict[str, Any],
) -> list[dict[str, Any]]:
    _, budget = _ratios(slo)
    name = slo["name"]
    service = slo["service"]
    team = slo.get("team", "platform-sre")
    desc = slo.get("description", name)
    stem = _alert_stem(name)
    out: list[dict[str, Any]] = []
    for severity in _SEVERITIES:
        cfg = alerting[severity]
        clauses = []
        win_parts = []
        for w in cfg["windows"]:
            br = _number(Decimal(str(w["burn_rate"])))
            clauses.append(
                "(\n"
                f'    slo:burn_rate:ratio_rate{w["long"]}{{slo="{name}"}} > {br}\n'
                "    and\n"
                f'    slo:burn_rate:ratio_rate{w["short"]}{{slo="{name}"}} > {br}\n'
                "  )"
            )
            win_parts.append(f"{w['burn_rate']}x over {w['long']}/{w['short']}")
        expr = "\n  or\n  ".join(clauses)
        windows_text = ", ".join(win_parts)
        alert_name = f"{stem}BurnRate{'Page' if severity == 'page' else 'Ticket'}"
        out.append(
            {
                "alert": alert_name,
                "expr": expr,
                "for": cfg.get("for", "0m"),
                "labels": {
                    "severity": severity,
                    "service": service,
                    "slo": name,
                    "team": team,
                },
                "annotations": {
                    "summary": (
                        f"{severity.title()}: {name} is burning error budget ({windows_text})"
                    ),
                    "description": (
                        f"{desc}. Objective {slo['objective']}% "
                        f"(error budget {_number(budget * 100)}% of requests over {slo_window}). "
                        f"Both windows of at least one pair ({windows_text}) exceed their "
                        "burn-rate threshold. Check per-window burn and recent errors on the "
                        "dashboard; the runbook lists the first diagnostic queries."
                    ),
                    "runbook_url": slo["runbook_url"],
                    "dashboard_url": slo["dashboard_url"],
                },
            }
        )
    return out


def recording_rules(spec: dict[str, Any], slo: dict[str, Any]) -> list[dict[str, Any]]:
    slo_window = slo.get("window", spec.get("defaults", {}).get("window", "30d"))
    alerting = merged_alerting(spec, slo)
    windows = _ordered_windows(alerting, slo_window)
    return _recording_rules_fast(slo, slo_window, windows)


def alert_rules(spec: dict[str, Any], slo: dict[str, Any]) -> list[dict[str, Any]]:
    slo_window = slo.get("window", spec.get("defaults", {}).get("window", "30d"))
    alerting = merged_alerting(spec, slo)
    return _alert_rules_fast(slo, slo_window, alerting)


def _build_slo_groups(
    spec: dict[str, Any],
    slo: dict[str, Any],
    default_window: str,
    default_interval: str | None,
    default_alerting: dict[str, Any] | None,
    default_windows: list[str] | None,
) -> list[dict[str, Any]]:
    slo_window = slo.get("window", default_window)
    if "alerting" not in slo and default_alerting is not None:
        alerting = default_alerting
        if slo_window == default_window and default_windows is not None:
            windows = default_windows
        else:
            windows = _ordered_windows(alerting, slo_window)
    else:
        alerting = merged_alerting(spec, slo)
        windows = _ordered_windows(alerting, slo_window)

    interval = slo.get("evaluation_interval", default_interval)
    rec_group: dict[str, Any] = {"name": f"slo-{slo['name']}-recording"}
    alert_group: dict[str, Any] = {"name": f"slo-{slo['name']}-alerts"}
    if interval is not None:
        rec_group["interval"] = interval
        alert_group["interval"] = interval
    rec_group["rules"] = _recording_rules_fast(slo, slo_window, windows)
    alert_group["rules"] = _alert_rules_fast(slo, slo_window, alerting)
    return [rec_group, alert_group]


def generate(spec: dict[str, Any]) -> dict[str, Any]:
    validate_spec(spec)
    defaults = spec.get("defaults", {})
    default_window = defaults.get("window", "30d")
    default_interval = defaults.get("evaluation_interval")
    default_alerting = merged_alerting(spec, {}) if "alerting" in defaults else None
    default_windows = (
        _ordered_windows(default_alerting, default_window) if default_alerting is not None else None
    )

    groups: list[dict[str, Any]] = []
    for slo in spec["slos"]:
        groups.extend(
            _build_slo_groups(
                spec,
                slo,
                default_window,
                default_interval,
                default_alerting,
                default_windows,
            )
        )
    return {"groups": groups}


def generate_by_service(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Generate rule documents partitioned by service name (sorted)."""
    rules = generate(spec)
    by_service: dict[str, list[dict[str, Any]]] = {}
    groups = rules["groups"]
    for slo, rec_group, alert_group in zip(spec["slos"], groups[0::2], groups[1::2], strict=True):
        bucket = by_service.setdefault(slo["service"], [])
        bucket.append(rec_group)
        bucket.append(alert_group)
    return {svc: {"groups": by_service[svc]} for svc in sorted(by_service)}


def spec_stats(spec: dict[str, Any], rules: dict[str, Any]) -> dict[str, int]:
    """Summary counts for a validated spec and its generated rule document."""
    services = {slo["service"] for slo in spec["slos"]}
    recording = 0
    alerting = 0
    unique_windows: set[str] = set()
    for group in rules["groups"]:
        for rule in group["rules"]:
            if "record" in rule:
                recording += 1
                rec = rule["record"]
                if rec.startswith("slo:sli_error:ratio_rate"):
                    unique_windows.add(rec.removeprefix("slo:sli_error:ratio_rate"))
            elif "alert" in rule:
                alerting += 1
    return {
        "services": len(services),
        "slos": len(spec["slos"]),
        "unique_windows": len(unique_windows),
        "groups": len(rules["groups"]),
        "recording_rules": recording,
        "alert_rules": alerting,
        "total_rules": recording + alerting,
    }


def load_spec(path: Path) -> Any:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_YAML_LOADER)


class _Dumper(_YAML_BASE_DUMPER):
    pass


def _str_presenter(dumper: Any, data: str):
    style = "|" if "\n" in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str_presenter)


def to_yaml(rules: dict[str, Any], spec_path: Path) -> str:
    header = (
        "# GENERATED FILE - do not edit by hand.\n"
        f"# Source: {spec_path.as_posix()} via tools/slo_gen.py. Regenerate with `make rules`.\n"
        "---\n"
    )
    return header + yaml.dump(rules, Dumper=_Dumper, sort_keys=False, width=120)


def _display_spec_path(spec_path: Path) -> Path:
    resolved = spec_path.resolve()
    return resolved.relative_to(REPO) if resolved.is_relative_to(REPO) else spec_path


def _matches(path: Path, text: str) -> bool:
    try:
        return path.read_text(encoding="utf-8") == text
    except (FileNotFoundError, UnicodeDecodeError):
        return False


def _write_changed(path: Path, text: str) -> bool:
    # Keep modification times stable for file watchers and incremental builds.
    if _matches(path, text):
        return False
    path.write_text(text, encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--spec", type=Path, default=DEFAULT_SPEC)
    out_group = parser.add_mutually_exclusive_group()
    out_group.add_argument("--out", type=Path, default=None)
    out_group.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="write one rule file per service (<service>.yml) into this directory",
    )
    parser.add_argument("--check", action="store_true", help="fail if output is stale")
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="validate the spec without serializing or writing rules",
    )
    parser.add_argument("--stats", action="store_true", help="print rule count summary")
    args = parser.parse_args(argv)

    spec = load_spec(args.spec)
    if args.validate_only:
        errors = collect_validation_errors(spec)
        if errors:
            for err in errors:
                print(f"error: {err}", file=sys.stderr)
            return 1
        print(f"{args.spec} is valid ({len(spec['slos'])} SLOs)")
        return 0

    display_spec = _display_spec_path(args.spec)

    if args.out_dir is not None:
        by_service = generate_by_service(spec)
        expected_files = {
            f"{svc}.yml": to_yaml(doc, display_spec) for svc, doc in by_service.items()
        }
        if args.check:
            stale: list[str] = []
            for fname, text in expected_files.items():
                path = args.out_dir / fname
                if not _matches(path, text):
                    stale.append(fname)
            extra = (
                sorted(p.name for p in args.out_dir.glob("*.yml") if p.name not in expected_files)
                if args.out_dir.exists()
                else []
            )
            if stale or extra:
                if stale:
                    print(f"stale rule files in {args.out_dir}: {stale}", file=sys.stderr)
                if extra:
                    print(f"unexpected rule files in {args.out_dir}: {extra}", file=sys.stderr)
                return 1
            print(f"{args.out_dir} is up to date ({len(expected_files)} files)")
            return 0

        args.out_dir.mkdir(parents=True, exist_ok=True)
        total_rules = 0
        written = sum(
            _write_changed(args.out_dir / fname, text) for fname, text in expected_files.items()
        )
        for doc in by_service.values():
            total_rules += sum(len(g["rules"]) for g in doc["groups"])
        print(
            f"updated {written} of {len(expected_files)} files in {args.out_dir} ({total_rules} rules)"
        )
        if args.stats:
            merged_rules = {"groups": [g for d in by_service.values() for g in d["groups"]]}
            print("stats:", spec_stats(spec, merged_rules))
        return 0

    out_path = args.out if args.out is not None else DEFAULT_OUT
    rules = generate(spec)
    text = to_yaml(rules, display_spec)
    if args.check:
        if not _matches(out_path, text):
            print(f"{out_path} is stale; run `make rules`", file=sys.stderr)
            return 1
        print(f"{out_path} is up to date")
        if args.stats:
            print("stats:", spec_stats(spec, rules))
        return 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    changed = _write_changed(out_path, text)
    n_rules = sum(len(g["rules"]) for g in rules["groups"])
    action = "wrote" if changed else "unchanged"
    print(f"{action} {out_path} ({n_rules} rules)")
    if args.stats:
        print("stats:", spec_stats(spec, rules))
    return 0


if __name__ == "__main__":
    sys.exit(main())
