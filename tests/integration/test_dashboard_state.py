import copy
import json
from pathlib import Path

import pytest

from autoresearch import dashboard_state
from autoresearch.config import Settings
from autoresearch.db import Store

pytestmark = pytest.mark.integration


def _settings(tmp_path):
    settings = Settings(
        home=tmp_path / "home",
        project="demo",
        neo4j_uri="bolt://localhost:7687",
        neo4j_user="neo4j",
        neo4j_password="autoresearch",
    )
    settings.ensure_dirs()
    return settings


def _fixture_state(project_id="demo"):
    return {
        "schema_version": 1,
        "project_id": project_id,
        "workspace_id": "main",
        "generation": "d85c34fa-37ad-451c-ae34-9519ad0e41b0",
        "revision": 17,
        "updated_at": "2026-12-23T16:30:00Z",
        "updated_by": "browser",
        "selection": {
            "scope": {"root": "E12", "include_root": True, "max_depth": None},
            "mode": "explicit",
            "ids": ["E13", "E14", "E18"],
            "filters": {},
        },
        "reference": {"mode": "parent", "parent_by_child": {"E18": "E14"}},
        "panels": [
            {
                "id": "tree",
                "kind": "lineage",
                "display": "custom",
                "fields": [
                    "config.model",
                    "quantization",
                    "metrics.accuracy",
                    "metrics.latency_ms",
                ],
                "show_delta": True,
            },
            {
                "id": "values",
                "kind": "table",
                "follow_selection": True,
                "fields": ["metrics.accuracy", "metrics.latency_ms"],
            },
        ],
        "layout": [["tree", "values"]],
        "metric_definitions": {},
    }


def _seed_fixture(store):
    experiments = {
        "E12": (None, "A", "BF16", 80.0, 100.0),
        "E13": ("E12", "A", "INT4", 79.0, 75.0),
        "E14": ("E12", "B", "BF16", 82.0, 110.0),
        "E18": (("E13", "E14"), "B", "INT4", 82.25, 109.0),
    }
    for experiment_id, (parents, model, quantization, accuracy, latency) in experiments.items():
        parent_list = (
            list(parents) if isinstance(parents, tuple) else ([parents] if parents else [])
        )
        from autoresearch import service

        service.create_experiment(
            store,
            experiment_id,
            parents=parent_list,
            overrides={"model": model, "quantization": quantization},
        )
        run = service.create_run(store, experiment_id, seed=1)
        metrics = {"accuracy": accuracy, "latency_ms": latency}
        base = 50 + (int(experiment_id[-1]) if experiment_id[-1].isdigit() else 0)
        offsets = {"E12": 50, "E13": 60, "E14": 70, "E18": 80}
        for index, suffix in enumerate("abcdefghij"):
            metrics[f"eval.{suffix}"] = offsets[experiment_id] + index
        service.add_result(store, run["id"], metrics)
        service.update_run(store, run["id"], status="completed", exit_code=0)
    assert base >= 0


def _write_fixture(settings, state):
    path = dashboard_state._live_path(settings, "main")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return path


def _apply_example_patch(settings, target):
    state = dashboard_state.initialize(settings, "main", state=_fixture_state())
    return dashboard_state.update_dashboard(
        target,
        "main",
        state["generation"],
        state["revision"],
        [
            {"op": "set_reference", "mode": "baseline", "id": "E12"},
            {
                "op": "add_panel",
                "panel": {
                    "id": "profile",
                    "kind": "radar",
                    "follow_selection": True,
                    "metrics": [f"eval.{suffix}" for suffix in "abcdefghij"],
                    "bounds": [0, 100],
                    "direction": "max",
                },
            },
            {"op": "set_layout", "rows": [["tree", "profile"], ["values"]]},
        ],
    )


def test_dashboard_initialization_and_example_patch(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    store = Store(settings)
    store.init_schema()
    _seed_fixture(store)
    try:
        first = dashboard_state.initialize(settings, "main", state=_fixture_state())
        second = dashboard_state.initialize(settings, "main")
        assert first["generation"] == second["generation"]
        assert first["revision"] == second["revision"] == 17
        patched = _apply_example_patch(settings, store)
        assert patched["ok"] is True
        assert patched["revision"] == 18
        state = patched["state"]
        assert state["reference"] == {"mode": "baseline", "id": "E12", "parent_by_child": {}}
        assert state["layout"] == [["tree", "profile"], ["values"]]
        assert state["selection"]["ids"] == ["E13", "E14", "E18"]
        assert "profile" in patched["changed_panel_ids"]
        loaded = dashboard_state.get_dashboard(store, "main")
        assert loaded["revision"] == 18
        assert loaded["resolved_ids"] == ["E13", "E14", "E18"]
        assert "accuracy" in loaded["available_metrics"]["items"]
        assert loaded["visualizer_capabilities"]["categorical"]
    finally:
        store.write(
            "MATCH (n {project: $project}) DETACH DELETE n",
            project=store.settings.project,
        )
        store.close()


def test_dashboard_invalid_operation_preserves_state(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings)
    store.init_schema()
    _seed_fixture(store)
    try:
        state = dashboard_state.initialize(settings, "main", state=_fixture_state())
        live = dashboard_state._live_path(settings, "main")
        before_bytes = live.read_bytes()
        before_mtime = live.stat().st_mtime_ns
        with pytest.raises(dashboard_state.DashboardError) as excinfo:
            dashboard_state.update_dashboard(
                store,
                "main",
                state["generation"],
                state["revision"],
                [
                    {"op": "set_reference", "mode": "baseline", "id": "E12"},
                    {
                        "op": "add_panel",
                        "panel": {
                            "id": "bad",
                            "kind": "radar",
                            "metrics": ["missing.metric"],
                            "bounds": [0, 100],
                        },
                    },
                ],
            )
        exc = excinfo.value
        assert exc.code == "unknown_metric"
        assert exc.details["operation_index"] == 1
        assert exc.details["metric"] == "missing.metric"
        assert live.read_bytes() == before_bytes
        assert live.stat().st_mtime_ns == before_mtime
        assert not dashboard_state._previous_path(settings, "main").exists()
    finally:
        store.write(
            "MATCH (n {project: $project}) DETACH DELETE n",
            project=settings.project,
        )
        store.close()


def test_dashboard_conflicts_dry_run_and_idle_polls(tmp_path):
    settings = _settings(tmp_path)
    state = dashboard_state.initialize(settings, "main", state=_fixture_state())
    dry = dashboard_state.update_dashboard(
        settings,
        "main",
        state["generation"],
        state["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
        dry_run=True,
    )
    assert dry["dry_run"] is True
    assert dry["changed"] is True
    assert dry["revision"] == 17
    live = dashboard_state._live_path(settings, "main")
    before = live.read_bytes()
    for _ in range(5):
        loaded = dashboard_state.get_dashboard(settings, "main")
        assert loaded["revision"] == 17
    assert live.read_bytes() == before
    unchanged = dashboard_state.update_dashboard(
        settings,
        "main",
        state["generation"],
        state["revision"],
        [{"op": "set_selection", "mode": "explicit", "ids": ["E13", "E14", "E18"]}],
    )
    assert unchanged.get("no_op") is True
    assert unchanged["revision"] == 17
    first = dashboard_state.update_dashboard(
        settings,
        "main",
        state["generation"],
        state["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
    )
    assert first["revision"] == 18
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.update_dashboard(
            settings,
            "main",
            state["generation"],
            state["revision"],
            [{"op": "set_selection", "mode": "explicit", "ids": ["E13"]}],
        )
    assert excinfo.value.code == "revision_conflict"
    assert excinfo.value.details["current_revision"] == 18


def test_dashboard_failpoints_and_recovery(tmp_path):
    settings = _settings(tmp_path)
    state = dashboard_state.initialize(settings, "main", state=_fixture_state())
    dashboard_state.FAILPOINTS.add("after_temp_fsync")
    try:
        with pytest.raises(RuntimeError, match="Injected"):
            dashboard_state.update_dashboard(
                settings,
                "main",
                state["generation"],
                state["revision"],
                [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
            )
    finally:
        dashboard_state.FAILPOINTS.discard("after_temp_fsync")
    assert dashboard_state.read_state(settings, "main")["revision"] == 17

    first = dashboard_state.update_dashboard(
        settings,
        "main",
        state["generation"],
        state["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
    )
    assert first["revision"] == 18
    dashboard_state.FAILPOINTS.add("after_replace")
    try:
        with pytest.raises(RuntimeError, match="Injected"):
            dashboard_state.update_dashboard(
                settings,
                "main",
                first["generation"],
                first["revision"],
                [{"op": "set_reference", "mode": "baseline", "id": "E14"}],
            )
    finally:
        dashboard_state.FAILPOINTS.discard("after_replace")
    recovered_state = dashboard_state.read_state(settings, "main")
    assert recovered_state["revision"] == 19
    assert recovered_state["reference"]["id"] == "E14"
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.update_dashboard(
            settings,
            "main",
            first["generation"],
            first["revision"],
            [{"op": "set_selection", "mode": "explicit", "ids": ["E13"]}],
        )
    assert excinfo.value.code == "revision_conflict"

    live = dashboard_state._live_path(settings, "main")
    live.write_text("{broken", encoding="utf-8")
    malformed = dashboard_state.get_dashboard(settings, "main")
    assert malformed["ok"] is False
    assert malformed["recovery_available"] is True
    assert malformed["previous_revision"] == 18
    recovered = dashboard_state.recover_dashboard(settings, "main")
    assert recovered["revision"] == 18
    assert recovered["generation"] != first["generation"]
    assert recovered["damaged_path"]
    assert Path(recovered["damaged_path"]).is_file()
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.update_dashboard(
            settings,
            "main",
            first["generation"],
            18,
            [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
        )
    assert excinfo.value.code == "revision_conflict"


def test_dashboard_lock_timeout_and_validation(tmp_path):
    settings = _settings(tmp_path)
    state = dashboard_state.initialize(settings, "main", state=_fixture_state())
    lock_path = dashboard_state._lock_path(settings, "main")
    handle = lock_path.open("a+")
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(dashboard_state.DashboardError) as excinfo:
            dashboard_state.update_dashboard(
                settings,
                "main",
                state["generation"],
                state["revision"],
                [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
                lock_timeout=0.1,
            )
        assert excinfo.value.code == "lock_timeout"
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
    result = dashboard_state.update_dashboard(
        settings,
        "main",
        state["generation"],
        state["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
        lock_timeout=0.5,
    )
    assert result["revision"] == 18

    with pytest.raises(dashboard_state.DashboardError):
        dashboard_state.validate_workspace_id("../other")
    live = dashboard_state._live_path(settings, "main")
    before = live.read_bytes()
    for bad_state in (
        {**state, "schema_version": 99},
        {**state, "panels": [*state["panels"], copy.deepcopy(state["panels"][0])]},
        {**state, "layout": [["tree", "missing"]]},
    ):
        dashboard_state.initialize(settings, "main", state=bad_state) if False else None
        with pytest.raises(dashboard_state.DashboardError):
            dashboard_state.validate_state(bad_state, settings.project, "main")
    assert live.read_bytes() == before


def test_dashboard_saved_views(tmp_path):
    settings = _settings(tmp_path)
    state = dashboard_state.initialize(settings, "main", state=_fixture_state())
    saved = dashboard_state.manage_dashboard(
        settings,
        "save",
        workspace_id="main",
        name="eval-review",
        expected_generation=state["generation"],
        expected_revision=state["revision"],
    )
    assert saved["name"] == "eval-review"
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.manage_dashboard(
            settings,
            "save",
            workspace_id="main",
            name="eval-review",
            expected_generation=state["generation"],
            expected_revision=state["revision"],
        )
    assert excinfo.value.code == "name_exists"
    changed = dashboard_state.update_dashboard(
        settings,
        "main",
        state["generation"],
        state["revision"],
        [{"op": "set_layout", "rows": [["values", "tree"]]}],
    )
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.manage_dashboard(
            settings,
            "load",
            workspace_id="main",
            name="eval-review",
            expected_generation=state["generation"],
            expected_revision=state["revision"],
        )
    assert excinfo.value.code == "revision_conflict"
    loaded = dashboard_state.manage_dashboard(
        settings,
        "load",
        workspace_id="main",
        name="eval-review",
        expected_generation=changed["generation"],
        expected_revision=changed["revision"],
    )
    assert loaded["revision"] == changed["revision"] + 1
    assert loaded["state"]["layout"] == [["tree", "values"]]
    with pytest.raises(dashboard_state.DashboardError):
        dashboard_state.update_dashboard(
            settings,
            "main",
            changed["generation"],
            changed["revision"],
            [{"op": "set_reference", "mode": "baseline", "id": "E12"}],
        )
    listed = dashboard_state.manage_dashboard(settings, "list")
    assert [item["name"] for item in listed["items"]] == ["eval-review"]
    deleted = dashboard_state.manage_dashboard(settings, "delete", name="eval-review")
    assert deleted["action"] == "delete"
