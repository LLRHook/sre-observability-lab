"""Unit tests for Grafana dashboard generation."""

from __future__ import annotations

import json

import gen_dashboards

VALID_DATASOURCE_UIDS = {"prometheus", "alertmanager", "opensearch"}


def test_committed_dashboards_are_up_to_date():
    assert gen_dashboards.main(["--check"]) == 0


def test_out_dir_write_check_and_stale_detection(tmp_path):
    out_dir = tmp_path / "dashboards"
    assert gen_dashboards.main(["--out-dir", str(out_dir)]) == 0
    assert gen_dashboards.main(["--out-dir", str(out_dir), "--check"]) == 0
    target = out_dir / "slo-overview.json"
    target.write_text(target.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert gen_dashboards.main(["--out-dir", str(out_dir), "--check"]) == 1


def test_dashboards_have_unique_panel_ids_and_valid_datasources(tmp_path):
    out_dir = tmp_path / "dashboards"
    assert gen_dashboards.main(["--out-dir", str(out_dir)]) == 0
    for name in gen_dashboards.DASHBOARDS:
        data = json.loads((out_dir / name).read_text(encoding="utf-8"))
        panel_ids = [p["id"] for p in data["panels"]]
        assert len(panel_ids) == len(set(panel_ids)), f"duplicate panel id in {name}"
        for panel in data["panels"]:
            assert panel["datasource"]["uid"] in VALID_DATASOURCE_UIDS
            for tgt in panel["targets"]:
                assert tgt["datasource"]["uid"] in VALID_DATASOURCE_UIDS
