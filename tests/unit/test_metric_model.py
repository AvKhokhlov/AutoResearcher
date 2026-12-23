import pytest

from autoresearch import metric_model as mm


def test_v01_categorical_frequency_and_incompatible_mean():
    table = mm.frequency_counts([0, 1, 1], labels={0: "red", 1: "blue"})
    assert {row["label"]: row["count"] for row in table["rows"]} == {
        "red": 1,
        "blue": 2,
    }
    compatible = mm.check_visualizer_compatibility("categorical", "frequency_bars")
    assert compatible["allowed"] is True
    incompatible = mm.check_visualizer_compatibility("categorical", "mean")
    assert incompatible["allowed"] is False
    assert incompatible["reason"] == mm.COMPATIBILITY_REASONS[
        "categorical_numeric_reduction"
    ]
    with pytest.raises(ValueError, match="categorical"):
        mm.require_compatible("categorical", "mean")


def test_v02_histogram_and_rolling_mean_preserve_input():
    samples = [0, 1, 2, 3, 4]
    original = list(samples)
    hist = mm.histogram(samples, [(0, 2), (2, 4)])
    assert [row["count"] for row in hist["rows"]] == [2, 3]
    assert samples == original
    series = [0, 1, 2, 3, 4]
    rolled = mm.rolling_mean(series, window=2, full_windows=True)
    assert rolled["values"] == [0.5, 1.5, 2.5, 3.5]
    assert series == original
    assert rolled["metadata"]["transform"] == "rolling_mean"
    assert mm.check_visualizer_compatibility("categorical", "min")["allowed"] is False


def test_v03_pair_observations_alignment_and_duplicate_rejection():
    x_rows = [("A", 1), ("B", 2)]
    y_rows = [("B", 20), ("A", 10), ("C", 30)]
    result = mm.pair_observations(x_rows, y_rows)
    assert result["points"] == [(1, 10), (2, 20)]
    assert result["unmatched_y"] == ["C"]
    with pytest.raises(ValueError, match="duplicate"):
        mm.pair_observations(
            [("A", 1), ("A", 3)], [("A", 10), ("B", 20)]
        )
    reduced = mm.pair_observations(
        [("A", 1), ("A", 3)], [("A", 10)], duplicate_reducer="mean"
    )
    assert reduced["points"] == [(2, 10)]


def test_v04_radar_series_normalization_and_missing_axis():
    metrics = [f"eval.{suffix}" for suffix in "abcdefghij"]
    values = {
        "E12": {metric: 50 + index for index, metric in enumerate(metrics)},
        "E13": {metric: 60 + index for index, metric in enumerate(metrics)},
        "E14": {metric: 70 + index for index, metric in enumerate(metrics)},
        "E18": {metric: 80 + index for index, metric in enumerate(metrics)},
    }
    radar = mm.radar_series(
        values, metrics, bounds=[0, 100], direction="max"
    )
    e18 = radar["experiments"]["E18"]
    assert e18["incomplete"] is False
    assert e18["desirability"]["eval.a"] == pytest.approx(0.80)
    assert e18["desirability"]["eval.j"] == pytest.approx(0.89)
    row = next(row for row in radar["table_rows"] if row["experiment_id"] == "E18")
    assert row["eval.a"] == 80
    assert row["eval.j"] == 89
    values["E18"].pop("eval.j")
    radar_missing = mm.radar_series(
        values, metrics, bounds=[0, 100], direction="max"
    )
    e18_missing = radar_missing["experiments"]["E18"]
    assert e18_missing["incomplete"] is True
    assert e18_missing["missing_axes"] == ["eval.j"]
    assert e18_missing["desirability"]["eval.j"] is None
    assert e18_missing["desirability"]["eval.j"] != 0


def test_v05_radar_desirability_min_direction_and_degenerate_bounds():
    latency = mm.radar_desirability(75, [0, 100], "min")
    assert latency["desirability"] == pytest.approx(0.25)
    assert latency["out_of_range"] is False
    with pytest.raises(ValueError, match="degenerate"):
        mm.radar_desirability(75, [10, 10], "min")
    with pytest.raises(ValueError, match="bounds"):
        mm.radar_series({"E1": {"latency_ms": 75}}, ["latency_ms"], bounds=[0, 0])


def test_v06_series_requires_explicit_reducer():
    with pytest.raises(ValueError, match="explicit reducer"):
        mm.reduce_series([10, 8, 9], None)
    last = mm.reduce_series([10, 8, 9], "last")
    assert last["value"] == 9
    assert last["reducer"] == "last"
    assert last["source_series"] == [10, 8, 9]
    minimum = mm.reduce_series([10, 8, 9], "min")
    assert minimum["value"] == 8
    assert minimum["reducer"] == "min"
    assert minimum["source_series"] == [10, 8, 9]
    assert [10, 8, 9] == [10, 8, 9]


def test_comparison_and_paired_seed_rules():
    definitions = {
        "accuracy": {"unit": "%", "direction": "max", "tolerance": 0.25, "bounds": [0, 100]},
        "latency_ms": {"unit": "ms", "direction": "min", "tolerance": 1.0},
    }
    accuracy = mm.metric_definition_from_state("accuracy", definitions)
    latency = mm.metric_definition_from_state("latency_ms", definitions)
    accuracy_diff = mm.compare_values(79, 80, accuracy)
    assert accuracy_diff["delta"] == -1
    assert accuracy_diff["status"] == "worse"
    assert accuracy_diff["formatted_delta"] == "-1 pp"
    latency_diff = mm.compare_values(75, 100, latency)
    assert latency_diff["delta"] == -25
    assert latency_diff["status"] == "better"
    assert latency_diff["formatted_delta"] == "-25 ms"
    within = mm.compare_values(82.25, 82, accuracy)
    assert within["status"] == "within_tolerance"
    assert within["within_tolerance"] is True
    zero_ref = mm.compare_values(5, 0, accuracy)
    assert zero_ref["delta"] == 5
    assert zero_ref["relative_change"] is None
    missing = mm.compare_values(None, 80, accuracy)
    assert missing["status"] == "missing"
    unknown = mm.compare_values(5, 4, {"direction": None, "unit": None})
    assert unknown["status"] == "neutral"
    incompatible = mm.compare_values(
        5, 4, {"unit": "ms", "direction": "min"}, reference_definition={"unit": "pp"}
    )
    assert incompatible["status"] == "incomparable"
    fraction = mm.compare_values(
        0.90,
        0.80,
        {"scale": "fraction", "direction": "max", "tolerance": 0.25},
    )
    assert fraction["formatted_delta"] == "+10 pp"
    percent = mm.compare_values(
        90,
        80,
        {"scale": "percent", "direction": "max", "tolerance": 0.25},
    )
    assert percent["formatted_delta"] == "+10 pp"
    unknown_metadata = mm.compare_values(
        90,
        80,
        {"direction": "unknown", "unit": "%"},
    )
    assert unknown_metadata["status"] == "neutral"
    paired = mm.paired_seed_comparison(
        {1: 10, 2: 20, 3: 90}, {1: 12, 2: 19, 4: 100}
    )
    assert paired["matched_count"] == 2
    assert paired["mean_difference"] == pytest.approx(0.5)
    assert paired["unmatched_reference_seeds"] == [3]
    assert paired["unmatched_candidate_seeds"] == [4]
