"""Check the operator's answer key and the rules for incomplete evidence."""

import subprocess
import sys

import pytest

from tools import alert_drill


def run_drill(*args):
    # Run without site packages or an implicit repository import path.
    return subprocess.check_output(
        [sys.executable, "-I", "-S", alert_drill.__file__, *args], text=True
    )


def test_drill_and_answer_key():
    prompt = run_drill()
    assert "11  BlackboxProbeFailed" in prompt
    assert "--answers" in prompt
    assert "recovery =" not in prompt
    assert (
        run_drill("--answers")
        == """TicketingApiAvailabilityBurnRatePage | recovery = 60s (rows 1 -> 5)
  duplicate rows = 4, 6 | late rows = 3
  gaps = 1 missing from 2030-04-02T00:00:00Z (rows 3 -> 2)
TargetDown | recovery = unknown (no resolution)
  duplicate rows = none | late rows = none
  gaps = 2 missing from 2030-04-02T00:00:15Z (rows 7 -> 8)
BlackboxProbeFailed | recovery = ambiguous (conflicting states at one instant)
  duplicate rows = none | late rows = none
  gaps = none
"""
    )


def test_order_uses_latest_unique_instant_per_alert_before_sorting():
    result = alert_drill.scorecard(
        [
            ["A", "2030-04-02T00:00:30Z", "resolved"],
            ["B", "2030-04-02T00:00:00Z", "firing"],
            ["A", "2030-04-01T20:00:00-04:00", "firing"],
            ["A", "2030-04-02T00:00:15Z", "firing"],
            ["A", "2030-04-02T00:00:00Z", "firing"],
            ["B", "2030-04-02T00:00:15Z", "resolved"],
        ]
    )
    assert result.splitlines() == [
        "A | recovery = 30s (rows 3 -> 1)",
        "  duplicate rows = 5 | late rows = 3, 4",
        "  gaps = none",
        "B | recovery = 15s (rows 2 -> 6)",
        "  duplicate rows = none | late rows = none",
        "  gaps = none",
    ]


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (["resolved"], "unknown (no firing)"),
        (["firing", "firing"], "unknown (no resolution)"),
        (["resolved", "firing"], "ambiguous (firing after resolution)"),
        (["firing", "resolved", "firing"], "ambiguous (firing after resolution)"),
        (["firing", "resolved", "resolved"], "ambiguous (multiple resolutions)"),
    ],
)
def test_do_not_invent_a_recovery_time(states, expected):
    rows = [["A", f"2030-04-02T00:00:{15 * i:02d}Z", state] for i, state in enumerate(states)]
    assert f"recovery = {expected}" in alert_drill.scorecard(rows)


@pytest.mark.parametrize(
    "stamp",
    [
        "2030-04-01T00:00:00",
        "2030-02-30T00:00:00Z",
        "2030-04-01T00:00:00+00:60",
        "2030-04-01T00:00:00.9999999Z",
        "",
    ],
)
def test_invalid_timestamps_cannot_turn_into_retries(stamp):
    with pytest.raises(ValueError, match="row 2"):
        alert_drill.scorecard(
            [
                ["A", "2030-04-01T00:00:00Z", "firing"],
                ["A", stamp, "firing"],
            ]
        )


def test_partial_step_is_not_rounded_to_a_gap():
    with pytest.raises(ValueError, match="row 2: off the 15s cadence"):
        alert_drill.scorecard(
            [
                ["A", "2030-04-01T00:00:00Z", "firing"],
                ["A", "2030-04-01T00:00:29Z", "resolved"],
            ]
        )


def test_script_free_workbook_data():
    rows = [["</script><b>name", "2030-04-02T00:00:00Z", "firing"]]
    [episode] = alert_drill.grade(rows)
    assert episode.verdict == "unknown"
    html = alert_drill.workbook([episode])
    assert "</script><b>name" not in html and r"\u003c/script>" in html


def test_portable_drill_reuses_the_cli_answer_key(tmp_path):
    output = tmp_path / "drill.html"
    run_drill("--html", str(output))
    html = output.read_text(encoding="utf-8")
    assert '"seconds":60' in html and '"missing":2' in html and '"duplicates":["4","6"]' in html
    assert "<!--EPISODES-->" not in html
    with pytest.raises(subprocess.CalledProcessError):
        run_drill("--html", str(output))
    assert output.read_text(encoding="utf-8") == html
