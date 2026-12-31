"""Alert noise report: episode reconstruction and recommendations."""

from __future__ import annotations

import alert_noise_report as anr


def series(name: str, state: str, samples: list[int], step: int = 15, **labels):
    metric = {
        "alertname": name,
        "alertstate": state,
        "severity": "page",
        "service": "ticketing-api",
        **labels,
    }
    return {"metric": metric, "values": [[t * step, "1"] for t in samples]}


def test_episodes_split_on_gaps():
    eps = anr.episodes_from_samples(
        [[0, "1"], [15, "1"], [30, "1"], [300, "1"], [315, "1"]], step=15
    )
    assert [(e.start, e.end) for e in eps] == [(0, 45), (300, 330)]


def test_flapping_and_pending_only_are_counted():
    matrix = [
        # three firing episodes: two short flaps and one long
        series("A", "firing", [0, 1, 2] + [100, 101] + list(range(200, 260))),
        series("A", "pending", list(range(0, 3)) + [500, 501, 502]),  # last one never fired
        series("B", "pending", [10, 11, 12], severity="ticket"),
    ]
    stats = anr.build_stats(matrix, step=15)
    a = next(s for k, s in stats.items() if k.startswith("A{")).summary(flap_seconds=300)
    assert a["firings"] == 3 and a["flaps"] == 2 and a["pending_only"] == 1
    assert a["max_ttr_s"] == 60 * 15
    b = next(s for k, s in stats.items() if k.startswith("B{")).summary(flap_seconds=300)
    assert b["firings"] == 0 and b["pending_only"] == 1
    notes = anr.recommendations([a, b], flap_seconds=300)
    assert any("flapping" in n for n in notes)


def test_table_renders_without_rows():
    assert anr.render_table([]).startswith("alert")


def test_parse_window_validation():
    assert anr.parse_window("15s") == 15
    assert anr.parse_window("24h") == 86400
    assert anr.parse_window("1w") == 604800
    for bad in ("", "0h", "0s", "24", "h", "-5m"):
        try:
            anr.parse_window(bad)
            raise AssertionError(f"accepted bad window {bad!r}")
        except ValueError:
            pass


def test_filter_pending_only_matches_naive_reference_on_edge_cases():
    # Unsorted, touching endpoints, nested intervals, overlapping firing intervals
    firing = [
        anr.Episode(100, 130),
        anr.Episode(120, 160),
        anr.Episode(10, 20),
        anr.Episode(15, 18),
        anr.Episode(300, 315),
    ]
    pending = [
        anr.Episode(0, 9),  # before first firing
        anr.Episode(5, 10),  # touches start of [10, 20] -> overlaps
        anr.Episode(20, 25),  # touches end of [10, 20] -> overlaps
        anr.Episode(21, 99),  # strictly between [10, 20] and [100, 160]
        anr.Episode(135, 140),  # inside merged [100, 160]
        anr.Episode(155, 200),  # overlaps end of [100, 160]
        anr.Episode(250, 299),  # strictly between [100, 160] and [300, 315]
        anr.Episode(316, 400),  # after last firing
    ]
    expected = sorted(
        (p for p in pending if not any(f.start <= p.end and p.start <= f.end for f in firing)),
        key=lambda e: (e.start, e.end),
    )
    got = anr.filter_pending_only(pending, firing)
    assert [(e.start, e.end) for e in got] == [(e.start, e.end) for e in expected]


def test_filter_pending_only_does_bounded_linear_work():
    class CountedFloat(float):
        comparisons = 0

        def __lt__(self, other):
            CountedFloat.comparisons += 1
            return super().__lt__(other)

        def __le__(self, other):
            CountedFloat.comparisons += 1
            return super().__le__(other)

        def __gt__(self, other):
            CountedFloat.comparisons += 1
            return super().__gt__(other)

        def __ge__(self, other):
            CountedFloat.comparisons += 1
            return super().__ge__(other)

    n = 1500
    firing = [anr.Episode(CountedFloat(i * 40 + 10), CountedFloat(i * 40 + 20)) for i in range(n)]
    pending = [anr.Episode(CountedFloat(i * 20), CountedFloat(i * 20 + 5)) for i in range(n)]
    CountedFloat.comparisons = 0
    kept = anr.filter_pending_only(pending, firing)
    # Odd pending intervals [40k+20, 40k+25] touch firing [40k+10, 40k+20]; even ones survive.
    assert len(kept) == n // 2
    # Naive O(P * F) would require >= 2,250,000 comparisons; O((P + F) log(P + F)) stays tiny.
    assert CountedFloat.comparisons < 40_000
