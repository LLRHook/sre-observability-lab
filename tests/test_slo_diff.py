"""Paired changes to the effective groups used by the Prometheus rule tests."""

from __future__ import annotations

import copy
import json

import pytest
import yaml

from tools import slo_diff, slo_gen


@pytest.fixture
def spec():
    return slo_gen.load_spec(slo_gen.DEFAULT_SPEC)


def test_spec_order_and_formatting_do_not_trigger_a_review(spec):
    candidate = copy.deepcopy(spec)
    candidate["slos"].reverse()
    candidate["slos"][0]["sli"]["total"] += "  \n"
    assert not slo_diff.compare(spec, candidate)["changes"]


def test_one_objective_affects_only_its_own_budget(spec):
    candidate = copy.deepcopy(spec)
    candidate["slos"][0]["objective"] = 99.99
    report = slo_diff.compare(spec, candidate)
    (row,) = report["changes"]
    assert row["name"] == "ticketing-api-availability"
    assert row["before"]["budget_per_million"] == "1000"
    assert row["after"]["budget_per_million"] == "100"
    assert row["modified"]["slo:objective:ratio"] == ["expr"]
    assert not row["added"] and not row["removed"]
    assert "1000 -> 100" in slo_diff.describe(report)
    slo_diff.describe(report).encode("ascii")


def test_evaluation_interval_changes_the_group_but_not_rule_text(spec):
    after = copy.deepcopy(spec)
    after["defaults"]["evaluation_interval"] = "30s"
    after["slos"][0]["evaluation_interval"] = "15s"
    report = slo_diff.compare(spec, after)
    assert {r["after"]["interval"] for r in report["changes"]} == {"15s", "30s"}
    assert all(not r["modified"] for r in report["changes"])
    assert "global default -> 15s" in slo_diff.describe(report)


def test_effective_alert_changes_include_routing_and_inherited_windows(spec):
    after = copy.deepcopy(spec)
    after["slos"][0]["team"] = "evening"
    after["defaults"]["alerting"]["page"]["for"] = "90s"
    after["slos"][1]["alerting"] = {"page": {"for": "2m"}}
    report = slo_diff.compare(spec, after)
    (row,) = report["changes"]
    pages = [key for key in row["modified"] if key.endswith("Page")]
    tickets = [key for key in row["modified"] if key.endswith("Ticket")]
    assert row["modified"][pages[0]] == ["for", "labels"]
    assert row["modified"][tickets[0]] == ["labels"]
    assert "team   platform-sre -> evening" in slo_diff.describe(report)


def test_renamed_objectives_are_an_explicit_add_and_removal(spec):
    after = copy.deepcopy(spec)
    after["slos"][0].update(name="pay-api-availability", service="pay-api")
    report = slo_diff.compare(spec, after)
    new, removed = report["changes"]
    assert new["change"] == "added" and removed["change"] == "removed"
    assert len(new["added"]) == len(removed["removed"]) == 21
    assert "removed alert" in slo_diff.describe(report)


def test_new_window_reports_records_and_which_alert_changed(spec):
    after = copy.deepcopy(spec)
    after["defaults"]["alerting"]["ticket"]["windows"][0]["short"] = "4h"
    for row in slo_diff.compare(spec, after)["changes"]:
        assert "slo:burn_rate:ratio_rate4h" in row["added"]
        assert "slo:burn_rate:ratio_rate2h" in row["removed"]
        assert not row["reordered"]
        assert any(key.endswith("Ticket") for key in row["modified"])


def test_diff_cli_reads_only_specs_and_has_distinct_exit_codes(spec, tmp_path, capsys, monkeypatch):
    baseline = tmp_path / "base.yaml"
    baseline.write_text(yaml.safe_dump(spec), encoding="utf-8")
    after = tmp_path / "new.yaml"
    monkeypatch.setattr(slo_gen, "to_yaml", lambda *args: pytest.fail("serialized rules"))
    assert slo_diff.main([str(baseline), "--check"]) == 0
    capsys.readouterr()
    spec["slos"][0]["team"] = "second-line"
    after.write_text(yaml.safe_dump(spec), encoding="utf-8")
    args = [str(baseline), str(after), "--json"]
    assert slo_diff.main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["changes"][0]["after"]["team"] == "second-line"
    assert slo_diff.main([*args, "--check"]) == 1
    capsys.readouterr()
    after.write_text("defaults: []\nslos: []\n", encoding="utf-8")
    assert slo_diff.main(args) == 2
    assert "slos must be a non-empty list" in capsys.readouterr().err
    after.write_text("[broken", encoding="utf-8")
    assert slo_diff.main(args) == 2
    after.unlink()
    assert slo_diff.main(args) == 2
    assert list(tmp_path.iterdir()) == [baseline]


@pytest.mark.parametrize("windows", [None, [{}], [{"long": "1h", "burn_rate": 5}], ["bad"]])
def test_incomplete_defaults_report_the_problem_instead_of_raising_key_errors(spec, windows):
    spec["defaults"]["alerting"]["page"]["windows"] = windows
    errors = slo_gen.collect_validation_errors(spec)
    assert any("defaults.alerting" in err for err in errors)


def test_invalid_defaults_mapping_does_not_abort_validation(spec):
    spec["defaults"] = []
    spec["slos"][1]["objective"] = 10**500
    problems = slo_gen.collect_validation_errors(spec)
    assert "defaults must be a mapping" in problems
    assert any("finite" in p for p in problems)


@pytest.mark.parametrize("override", [True, False])
def test_window_spellings_match_the_effective_shorter_window(spec, override):
    spec["slos"][0]["window"] = "72h"
    if override:
        spec["slos"][0]["alerting"] = {"ticket": {"for": "2m"}}
    with pytest.raises(ValueError, match="equivalent window durations"):
        slo_gen.validate_spec(spec)


def test_precision_survives_recording_and_alert_generation(spec):
    spec["slos"][0]["objective"] = 99.99999
    spec["defaults"]["alerting"]["page"]["windows"][0]["burn_rate"] = 14.400001
    records, alerts = slo_gen.generate(spec)["groups"][:2]
    expr = [row["expr"] for row in records["rules"]]
    assert expr[:2] == ["vector(0.9999999)", "vector(0.0000001)"]
    assert " / 0.0000001" in expr[-1]
    assert alerts["rules"][0]["expr"].count("> 14.400001") == 2


def test_only_changed_service_files_are_written(tmp_path, spec, monkeypatch):
    other = copy.deepcopy(spec["slos"][0])
    other.update(name="events-availability", service="events")
    spec["slos"].append(other)
    source = tmp_path / "spec.yaml"
    source.write_text(yaml.safe_dump(spec), encoding="utf-8")
    folder = tmp_path / "generated"
    args = ["--spec", str(source), "--out-dir", str(folder)]
    assert slo_gen.main(args) == 0
    changed = []
    write = type(source).write_text

    def observe(path, *args, **kwargs):
        if path.parent == folder:
            changed.append(path.name)
        return write(path, *args, **kwargs)

    monkeypatch.setattr(type(source), "write_text", observe)
    assert slo_gen.main(args) == 0
    assert not changed
    spec["slos"][0]["team"] = "second-line"
    source.write_text(yaml.safe_dump(spec), encoding="utf-8")
    assert slo_gen.main([*args, "--check"]) == 1
    assert not changed
    assert slo_gen.main(args) == 0
    assert changed == ["ticketing-api.yml"]
    assert slo_gen.main([*args, "--check"]) == 0


def test_single_output_preserves_a_clean_copy_and_recovers_from_invalid_utf8(tmp_path):
    out = tmp_path / "rules.yml"
    args = ["--out", str(out)]
    assert slo_gen.main(args) == 0
    expected = out.read_bytes()
    assert not slo_gen._write_changed(out, out.read_text(encoding="utf-8"))
    out.write_bytes(b"\xff")
    assert slo_gen.main([*args, "--check"]) == 1
    assert out.read_bytes() == b"\xff"
    assert slo_gen.main(args) == 0
    assert out.read_bytes() == expected
