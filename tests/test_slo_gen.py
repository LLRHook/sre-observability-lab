"""Unit tests for the SLO rule generator."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

import slo_gen

REPO = Path(__file__).resolve().parent.parent
SPEC = yaml.safe_load((REPO / "slo" / "slos.yaml").read_text())


def test_committed_rules_are_up_to_date():
    assert slo_gen.main(["--check"]) == 0


def test_relative_spec_from_subdirectory_checks_cleanly(monkeypatch):
    monkeypatch.chdir(REPO / "tools")
    assert slo_gen.main(["--spec", "../slo/slos.yaml", "--check"]) == 0


def test_duration_parsing():
    assert slo_gen.duration_seconds("5m") == 300
    assert slo_gen.duration_seconds("1d") == 86400
    assert slo_gen.duration_seconds("1w") == 604800
    assert slo_gen.duration_seconds("0m", allow_zero=True) == 0
    with pytest.raises(ValueError):
        slo_gen.duration_seconds("5 minutes")
    with pytest.raises(ValueError, match="positive"):
        slo_gen.duration_seconds("0m")
    with pytest.raises(ValueError):
        slo_gen.duration_seconds(True)  # type: ignore[arg-type]


def test_every_window_gets_sli_and_burn_rate_rules():
    rules = slo_gen.generate(SPEC)
    rec = next(
        g for g in rules["groups"] if g["name"] == "slo-ticketing-api-availability-recording"
    )
    records = [r["record"] for r in rec["rules"]]
    for window in ("5m", "30m", "1h", "2h", "6h", "1d", "3d", "30d"):
        assert f"slo:sli_error:ratio_rate{window}" in records
        assert f"slo:burn_rate:ratio_rate{window}" in records
    assert "slo:error_budget_remaining:ratio" in records
    assert all(
        r["labels"] == {"slo": "ticketing-api-availability", "service": "ticketing-api"}
        for r in rec["rules"]
    )


def test_burn_rate_divides_by_error_budget():
    rules = slo_gen.generate(SPEC)
    rec = next(
        g for g in rules["groups"] if g["name"] == "slo-ticketing-api-availability-recording"
    )
    br = next(r for r in rec["rules"] if r["record"] == "slo:burn_rate:ratio_rate1h")
    assert br["expr"] == 'slo:sli_error:ratio_rate1h{slo="ticketing-api-availability"} / 0.001'
    rec_lat = next(g for g in rules["groups"] if g["name"] == "slo-ticketing-api-latency-recording")
    br_lat = next(r for r in rec_lat["rules"] if r["record"] == "slo:burn_rate:ratio_rate1h")
    assert br_lat["expr"].endswith("/ 0.01")


def test_alerts_follow_sre_workbook_ladder():
    rules = slo_gen.generate(SPEC)
    alerts = next(
        g for g in rules["groups"] if g["name"] == "slo-ticketing-api-availability-alerts"
    )
    page = next(r for r in alerts["rules"] if r["alert"].endswith("Page"))
    ticket = next(r for r in alerts["rules"] if r["alert"].endswith("Ticket"))
    assert (
        "ratio_rate1h" in page["expr"]
        and "> 14.4" in page["expr"]
        and "ratio_rate5m" in page["expr"]
    )
    assert (
        "ratio_rate6h" in page["expr"] and "> 6" in page["expr"] and "ratio_rate30m" in page["expr"]
    )
    assert (
        "ratio_rate1d" in ticket["expr"]
        and "> 3" in ticket["expr"]
        and "ratio_rate2h" in ticket["expr"]
    )
    assert (
        "ratio_rate3d" in ticket["expr"]
        and "> 1" in ticket["expr"]
        and "ratio_rate6h" in ticket["expr"]
    )
    assert page["labels"]["severity"] == "page" and ticket["labels"]["severity"] == "ticket"
    for rule in (page, ticket):
        for key in ("summary", "description", "runbook_url", "dashboard_url"):
            assert rule["annotations"][key]
        for key in ("severity", "service", "slo", "team"):
            assert rule["labels"][key]


def test_short_window_is_one_twelfth_of_long_window():
    for severity in ("page", "ticket"):
        for w in SPEC["defaults"]["alerting"][severity]["windows"]:
            assert slo_gen.duration_seconds(w["long"]) == 12 * slo_gen.duration_seconds(w["short"])


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda s: s.__setitem__("apiVersion", "v2"), "apiVersion"),
        (lambda s: s["slos"][0].__setitem__("objective", 100), "objective"),
        (lambda s: s["slos"][0].__setitem__("name", "Bad Name"), "kebab"),
        (lambda s: s["slos"].append(copy.deepcopy(s["slos"][0])), "duplicate"),
        (lambda s: s["slos"][0]["sli"].__setitem__("errors", "up"), "placeholder"),
        (
            lambda s: s["defaults"]["alerting"]["page"]["windows"][0].__setitem__("short", "2h"),
            "exceed",
        ),
        (
            lambda s: s["defaults"]["alerting"]["page"]["windows"][0].__setitem__("burn_rate", 0),
            "positive",
        ),
        (
            lambda s: s["slos"][0].__setitem__(
                "alerting", {"page": {"windows": [{"long": "5m", "short": "1h", "burn_rate": 2}]}}
            ),
            "exceed",
        ),
        (
            lambda s: s["slos"][0].__setitem__(
                "alerting", {"page": {"windows": [{"long": "1h", "short": "5m", "burn_rate": 0}]}}
            ),
            "positive",
        ),
        (
            lambda s: s["slos"][0].__setitem__("alerting", {"page": {"windows": []}}),
            "no page windows",
        ),
        (
            lambda s: s["slos"][0].__setitem__(
                "alerting",
                {
                    "page": {
                        "for": "not-a-duration",
                        "windows": [{"long": "1h", "short": "5m", "burn_rate": 14.4}],
                    }
                },
            ),
            "bad duration",
        ),
        (
            lambda s: s["slos"][0].__setitem__("window", "0d"),
            "positive",
        ),
        (
            lambda s: s["slos"][0].__setitem__("window", "1d"),
            "exceeds SLO window",
        ),
        (
            lambda s: s["slos"][0].__setitem__("objective", True),
            "number",
        ),
        (
            lambda s: s["slos"][0].__setitem__("objective", float("nan")),
            "finite",
        ),
        (
            lambda s: s["slos"][0].__setitem__(
                "alerting",
                {"page": {"windows": [{"long": "1h", "short": "5m", "burn_rate": float("inf")}]}},
            ),
            "finite",
        ),
        (
            lambda s: s["slos"][0].pop("runbook_url"),
            "runbook_url",
        ),
        (
            lambda s: s["slos"][0].__setitem__("service", 'bad"service'),
            "invalid service",
        ),
        (
            lambda s: (
                s["slos"][0].__setitem__("name", "api-1"),
                s["slos"][1].__setitem__("name", "api1"),
            ),
            "duplicate alert name stem",
        ),
        (
            lambda s: s["slos"][0]["sli"].__setitem__(
                "errors", "sum(rate(http_requests_total[{{window}}]"
            ),
            "syntax error",
        ),
        (
            lambda s: s["slos"][0].__setitem__(
                "alerting",
                {
                    "page": {
                        "windows": [
                            {"long": "1h", "short": "5m", "burn_rate": 14.4},
                            {"long": "60m", "short": "30m", "burn_rate": 6},
                        ]
                    }
                },
            ),
            "equivalent window durations",
        ),
        (
            lambda s: s["slos"][0].__setitem__(
                "alerting",
                {
                    "page": {
                        "windows": [
                            {"long": "1h", "short": "5m", "burn_rate": 14.4},
                            {"long": "1h", "short": "5m", "burn_rate": 6},
                        ]
                    }
                },
            ),
            "duplicate window pair",
        ),
    ],
)
def test_spec_validation_rejects_bad_specs(mutate, message):
    spec = copy.deepcopy(SPEC)
    mutate(spec)
    with pytest.raises(ValueError, match=message):
        slo_gen.generate(spec)


def test_collect_validation_errors_reports_multiple_issues():
    spec = copy.deepcopy(SPEC)
    spec["apiVersion"] = "v2"
    spec["slos"][0]["objective"] = 100
    spec["slos"][1]["window"] = "0d"
    errors = slo_gen.collect_validation_errors(spec)
    assert len(errors) >= 3
    joined = "\n".join(errors)
    assert "apiVersion" in joined and "objective" in joined and "positive" in joined


def test_validate_only_mode(tmp_path):
    assert slo_gen.main(["--validate-only"]) == 0
    bad = copy.deepcopy(SPEC)
    bad["slos"][0]["objective"] = 0
    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text(yaml.dump(bad, sort_keys=False), encoding="utf-8")
    assert slo_gen.main(["--spec", str(bad_path), "--validate-only"]) == 1


def test_evaluation_interval_emitted_when_configured():
    spec = copy.deepcopy(SPEC)
    spec["defaults"]["evaluation_interval"] = "1m"
    spec["slos"][1]["evaluation_interval"] = "30s"
    rules = slo_gen.generate(spec)
    intervals = {g["name"]: g.get("interval") for g in rules["groups"]}
    assert intervals["slo-ticketing-api-availability-recording"] == "1m"
    assert intervals["slo-ticketing-api-availability-alerts"] == "1m"
    assert intervals["slo-ticketing-api-latency-recording"] == "30s"
    assert intervals["slo-ticketing-api-latency-alerts"] == "30s"


def test_out_dir_shards_by_service_and_detects_drift(tmp_path):
    spec = copy.deepcopy(SPEC)
    extra = copy.deepcopy(SPEC["slos"][0])
    extra["name"] = "billing-api-availability"
    extra["service"] = "billing-api"
    spec["slos"].append(extra)
    spec_path = tmp_path / "slos.yaml"
    spec_path.write_text(yaml.dump(spec, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "generated"

    assert slo_gen.main(["--spec", str(spec_path), "--out-dir", str(out_dir)]) == 0
    assert sorted(p.name for p in out_dir.glob("*.yml")) == [
        "billing-api.yml",
        "ticketing-api.yml",
    ]
    assert slo_gen.main(["--spec", str(spec_path), "--out-dir", str(out_dir), "--check"]) == 0

    # Stray stale rule file must fail --check
    (out_dir / "retired-svc.yml").write_text("---\ngroups: []\n", encoding="utf-8")
    assert slo_gen.main(["--spec", str(spec_path), "--out-dir", str(out_dir), "--check"]) == 1


def test_main_generates_only_once_on_write(tmp_path, monkeypatch):
    calls = 0
    real_generate = slo_gen.generate

    def counted(spec):
        nonlocal calls
        calls += 1
        return real_generate(spec)

    monkeypatch.setattr(slo_gen, "generate", counted)
    out = tmp_path / "rules.yml"
    assert slo_gen.main(["--out", str(out), "--stats"]) == 0
    assert calls == 1


def test_multi_service_synthetic_catalog_round_trips(tmp_path):
    spec = {
        "apiVersion": "lab/v1",
        "defaults": copy.deepcopy(SPEC["defaults"]),
        "slos": [],
    }
    spec["defaults"]["alerting"]["ticket"]["windows"].extend(
        [
            {"long": "12h", "short": "1h", "burn_rate": 4.5},
            {"long": "7d", "short": "12h", "burn_rate": 0.8},
        ]
    )
    for i in range(50):
        svc = f"svc-{i:03d}"
        for kind, obj in (("availability", 99.9), ("latency", 99.0)):
            name = f"{svc}-{kind}"
            spec["slos"].append(
                {
                    "name": name,
                    "service": svc,
                    "description": f"{kind} for {svc}",
                    "objective": obj,
                    "sli": {
                        "type": "ratio",
                        "errors": f'sum(rate(http_requests_total{{job="{svc}",status=~"5.."}}[{{{{window}}}}]))',
                        "total": f'sum(rate(http_requests_total{{job="{svc}"}}[{{{{window}}}}]))',
                    },
                    "runbook_url": f"http://localhost:8001/runbooks/{name}.md",
                    "dashboard_url": f"http://localhost:3000/d/slo-overview?var-slo={name}",
                }
            )
    spec_path = tmp_path / "slos.yaml"
    out_path = tmp_path / "slo_rules.yml"
    spec_path.write_text(yaml.dump(spec, sort_keys=False), encoding="utf-8")

    assert slo_gen.main(["--spec", str(spec_path), "--out", str(out_path)]) == 0
    assert slo_gen.main(["--spec", str(spec_path), "--out", str(out_path), "--check"]) == 0

    parsed = slo_gen.load_spec(out_path)
    stats = slo_gen.spec_stats(spec, parsed)
    # 10 unique windows: 5m, 30m, 1h, 2h, 6h, 12h, 1d, 3d, 7d, 30d
    # per SLO: 2 static + 2*10 window rules + 1 remaining = 23 recording + 2 alerts = 25 rules
    assert stats == {
        "services": 50,
        "slos": 100,
        "unique_windows": 10,
        "groups": 200,
        "recording_rules": 2300,
        "alert_rules": 200,
        "total_rules": 2500,
    }


def test_check_mode_detects_stale_output(tmp_path):
    out = tmp_path / "rules.yml"
    assert slo_gen.main(["--out", str(out)]) == 0
    assert slo_gen.main(["--out", str(out), "--check"]) == 0
    out.write_text(out.read_text() + "\n# drift\n")
    assert slo_gen.main(["--out", str(out), "--check"]) == 1


def test_error_budget_math_documented_in_deep_dive():
    """99.9% over 30 days is 43.2 minutes of full outage."""
    objective = SPEC["slos"][0]["objective"] / 100
    minutes = 30 * 24 * 60 * (1 - objective)
    assert round(minutes, 1) == 43.2
