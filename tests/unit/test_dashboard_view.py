from autoresearch import dashboard_state, dashboard_view


def _snapshots():
    return {
        "E12": {
            "id": "E12", "parents": [], "children": ["E13", "E14"],
            "config": {"model": "A", "quantization": "BF16"},
            "metrics": {"accuracy": 80, "latency_ms": 100},
        },
        "E13": {
            "id": "E13", "parents": ["E12"], "children": ["E18"],
            "config": {"model": "A", "quantization": "INT4"},
            "metrics": {"accuracy": 79, "latency_ms": 75},
        },
        "E14": {
            "id": "E14", "parents": ["E12"], "children": ["E18"],
            "config": {"model": "B", "quantization": "BF16"},
            "metrics": {"accuracy": 82, "latency_ms": 110},
        },
        "E18": {
            "id": "E18", "parents": ["E13", "E14"], "children": [],
            "config": {"model": "B", "quantization": "INT4"},
            "metrics": {"accuracy": 82.25, "latency_ms": 109},
        },
    }


def _defs():
    return {
        "accuracy": {"unit": "%", "direction": "max", "tolerance": 0.25, "bounds": [0, 100]},
        "latency_ms": {"unit": "ms", "direction": "min", "tolerance": 1.0},
    }


def _state(reference=None, selection=None):
    return {
        "selection": selection
        or {
            "mode": "explicit",
            "ids": ["E13", "E14", "E18"],
            "scope": {"root": "E12", "include_root": True, "max_depth": None},
            "filters": {},
        },
        "reference": reference or {"mode": "parent", "parent_by_child": {"E18": "E14"}},
    }


def test_t01_descendants_and_diamond_edges():
    snapshots = _snapshots()
    state = _state(
        selection={
            "mode": "query",
            "ids": [],
            "scope": {"root": "E12", "include_root": False, "max_depth": 1},
            "filters": {},
        }
    )
    one = dashboard_state.resolve_selection(state, snapshots)
    assert one["ids"] == ["E13", "E14"]
    state["selection"]["scope"]["max_depth"] = 2
    two = dashboard_state.resolve_selection(state, snapshots)
    assert two["ids"] == ["E13", "E14", "E18"]
    graph = dashboard_view.build_lineage_graph(
        snapshots, root_id="E12", include_root=False, max_depth=2
    )
    incoming = [edge for edge in graph["edges"] if edge["target"] == "E18"]
    assert {(edge["source"], edge["target"]) for edge in incoming} == {
        ("E13", "E18"),
        ("E14", "E18"),
    }
    state["selection"]["scope"]["include_root"] = True
    three = dashboard_state.resolve_selection(state, snapshots)
    assert three["ids"] == ["E12", "E13", "E14", "E18"]


def test_t03_t04_t05_t06_comparisons_and_pinned_panel():
    snapshots = _snapshots()
    state = _state()
    e13 = dashboard_view.evaluate_node_fields(
        "E13",
        ["metrics.accuracy", "metrics.latency_ms"],
        state,
        snapshots,
        metric_definitions=_defs(),
    )
    entries = {item["field"]: item for item in e13["fields"]}
    assert entries["metrics.accuracy"]["value_text"] == "79%"
    assert entries["metrics.accuracy"]["formatted_delta"] == "-1 pp"
    assert entries["metrics.accuracy"]["status"] == "worse"
    assert entries["metrics.latency_ms"]["value_text"] == "75 ms"
    assert entries["metrics.latency_ms"]["formatted_delta"] == "-25 ms"
    assert entries["metrics.latency_ms"]["status"] == "better"

    e18 = dashboard_view.evaluate_node_fields(
        "E18",
        ["metrics.accuracy", "metrics.latency_ms"],
        state,
        snapshots,
        metric_definitions=_defs(),
    )
    e18_entries = {item["field"]: item for item in e18["fields"]}
    assert e18_entries["metrics.accuracy"]["status"] == "within_tolerance"
    assert e18_entries["metrics.latency_ms"]["status"] == "within_tolerance"

    state["reference"] = {"mode": "parent", "parent_by_child": {"E18": "E13"}}
    e18_against_13 = dashboard_view.evaluate_node_fields(
        "E18",
        ["metrics.accuracy", "metrics.latency_ms"],
        state,
        snapshots,
        metric_definitions=_defs(),
    )
    entries_13 = {item["field"]: item for item in e18_against_13["fields"]}
    assert entries_13["metrics.accuracy"]["delta"] == 3.25
    assert entries_13["metrics.accuracy"]["status"] == "better"
    assert entries_13["metrics.latency_ms"]["delta"] == 34
    assert entries_13["metrics.latency_ms"]["status"] == "worse"

    state["reference"] = {"mode": "parent", "parent_by_child": {}}
    ambiguous = dashboard_view.evaluate_node_fields(
        "E18", ["metrics.accuracy"], state, snapshots, metric_definitions=_defs()
    )
    assert ambiguous["reference"]["status"] == "choose_parent"
    assert ambiguous["fields"][0]["status"] == "choose_parent"

    state["reference"] = {"mode": "baseline", "id": "E12"}
    baseline = dashboard_view.evaluate_node_fields(
        "E18",
        ["metrics.accuracy", "metrics.latency_ms"],
        state,
        snapshots,
        metric_definitions=_defs(),
    )
    baseline_entries = {item["field"]: item for item in baseline["fields"]}
    assert baseline_entries["metrics.accuracy"]["delta"] == 2.25
    assert baseline_entries["metrics.latency_ms"]["delta"] == 9

    follow = {"id": "follow", "follow_selection": True}
    pinned = {"id": "pinned", "pinned_ids": ["E13"]}
    resolution = {"ids": []}
    assert dashboard_view.panel_selected_ids(follow, state, resolution, snapshots) == []
    assert dashboard_view.panel_selected_ids(pinned, state, resolution, snapshots) == [
        "E13"
    ]


def test_t06_missing_unknown_direction_and_mismatched_units():
    snapshots = _snapshots()
    snapshot = snapshots["E18"]
    missing = dashboard_view.compare_field_values(
        None, 80, "metrics.accuracy", _defs()
    )
    assert missing["status"] == "missing"
    assert missing["value_text"] == "missing"
    zero = dashboard_view.compare_field_values(5, 0, "metrics.custom", {})
    assert zero["delta"] == 5
    assert zero["relative_change"] is None
    neutral = dashboard_view.metric_model.compare_values(
        5, 4, {"direction": None, "unit": None}
    )
    assert neutral["status"] == "neutral"
    incompatible = dashboard_view.metric_model.compare_values(
        5, 4, {"unit": "ms", "direction": "min"}, reference_definition={"unit": "pp"}
    )
    assert incompatible["status"] == "incomparable"
    assert snapshot["id"] == "E18"
