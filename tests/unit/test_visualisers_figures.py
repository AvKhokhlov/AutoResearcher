import pytest

from autoresearch.visualisers import data as visualiser_data
from autoresearch.visualisers import figures
from autoresearch.visualisers import metrics as mm


def test_r2_cdf_step_trace():
    fig = figures.build_cdf_figure([1, 1, 3])
    trace = fig.data[0]
    assert list(trace.x) == [1, 3]
    assert list(trace.y) == pytest.approx([2 / 3, 1.0])
    assert trace.line.shape == "hv"
    changed = figures.build_cdf_figure([1, 2, 3])
    assert list(changed.data[0].x) == [1, 2, 3]


def test_r3_history_figure_trace_arrays_and_restart():
    fig = figures.build_history_figure(
        [
            {"run_id": "run1", "tag": "loss", "segment": 0, "x": [0, 7, 40], "y": [9, 5, 2]},
            {"run_id": "run1", "tag": "loss", "segment": 1, "x": [0, 1], "y": [8, 4]},
        ]
    )
    assert list(fig.data[0].x) == [0, 7, 40]
    assert list(fig.data[0].y) == [9, 5, 2]
    assert list(fig.data[1].x) == [0, 1]
    assert "segment 1" in fig.data[1].name
    empty = visualiser_data.resolve_history_data(None, {"kind": "line"})
    assert empty["available"] is False


def test_r4_histogram_sample_count_and_explicit_means():
    labels, counts, _ = figures.histogram_counts(list(range(100)), bins_count=10)
    assert sum(counts) == 100
    snapshots = {
        "E1": {
            "metrics": {"score": 5.0},
            "metric_observations": {
                "score": [{"value": float(i), "run_id": "r1"} for i in range(100)]
            },
        },
        "E2": {"metrics": {"score": 7.0}, "metric_observations": {"score": []}},
    }
    state = {"selection": {"ids": ["E1", "E2"]}}
    raw = visualiser_data.resolve_samples_data(
        state, {"metrics": ["score"]}, snapshots
    )
    assert len(raw["values"]) == 100
    means = visualiser_data.resolve_samples_data(
        state,
        {"metrics": ["score"], "source": "experiment_means"},
        snapshots,
    )
    assert len(means["values"]) == 2


def test_r5_categorical_crosstab_and_stacked_traces():
    rows = [
        {"experiment_id": "E1", "config.a": "x", "config.b": "p"},
        {"experiment_id": "E2", "config.a": "x", "config.b": "q"},
        {"experiment_id": "E3", "config.a": "y", "config.b": "p"},
        {"experiment_id": "E4", "config.a": "x", "config.b": "p"},
    ]
    crosstab = figures.crosstab_counts(rows, "config.a", "config.b")
    assert crosstab["total"] == 4
    assert crosstab["counts"][("x", "p")] == 2
    fig = figures.build_stacked_bar_figure(crosstab)
    assert len(fig.data) == 2
    assert sum(fig.data[0].y) + sum(fig.data[1].y) == 4


def test_r6_no_fixture_default_inference_and_scales():
    base = mm.default_metric_definition("accuracy")
    assert base["unit"] is None
    assert base["direction"] is None
    assert base["bounds"] is None
    fraction = mm.compare_values(
        0.90, 0.80, {"scale": "fraction", "direction": "max", "tolerance": 0.25}
    )
    percent = mm.compare_values(
        90, 80, {"scale": "percent", "direction": "max", "tolerance": 0.25}
    )
    assert fraction["formatted_delta"] == "+10 pp"
    assert percent["formatted_delta"] == "+10 pp"
    assert fraction["status"] == percent["status"] == "better"
    radar = mm.radar_series(
        {"E1": {"eval.loss": 20}, "E2": {"eval.loss": 50}},
        ["eval.loss"],
        bounds=[0, 100],
        direction="max",
        definitions={"eval.loss": {"direction": "min"}},
    )
    assert radar["experiments"]["E1"]["desirability"]["eval.loss"] == 0.8
    unknown = mm.compare_values(90, 80, {"direction": "unknown", "unit": "%"})
    assert unknown["status"] == "neutral"
    with pytest.raises(ValueError):
        mm.radar_series(
            {"E1": {"eval.loss": 20}},
            ["eval.loss"],
            bounds=[0, 100],
            direction="max",
            definitions={"eval.loss": {"direction": None}},
        )
