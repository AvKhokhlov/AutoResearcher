import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from autoresearch import dashboard_state, dashboard_view, service, stats
from autoresearch.config import Settings
from autoresearch.db import Store

pytestmark = pytest.mark.integration


def _settings(tmp_path):
    settings = Settings(
        home=tmp_path / "home",
        project="test_dash_review",
        neo4j_uri="bolt://localhost:7687",
        neo4j_user="neo4j",
        neo4j_password="autoresearch",
    )
    settings.ensure_dirs()
    return settings


def _state(project_id="test_dash_review", workspace="main"):
    return {
        "schema_version": 1,
        "project_id": project_id,
        "workspace_id": workspace,
        "generation": "gen-1",
        "revision": 1,
        "updated_at": "2026-01-01T00:00:00Z",
        "updated_by": "test",
        "selection": {
            "scope": {"root": None, "include_root": True, "max_depth": None},
            "mode": "explicit",
            "ids": ["A", "B"],
            "filters": {},
        },
        "reference": {"mode": "parent", "parent_by_child": {}},
        "panels": [
            {
                "id": "tree",
                "kind": "lineage",
                "display": "custom",
                "fields": ["metrics.score"],
                "show_delta": True,
            }
        ],
        "layout": [["tree"]],
        "metric_definitions": {
            "score": {"unit": "points", "direction": "max", "tolerance": 0.0}
        },
    }


def test_r1_snapshot_objective_matches_leaderboard(tmp_path):
    settings = _settings(tmp_path)
    store = Store(settings)
    store.init_schema()
    try:
        service.create_experiment(store, "A", overrides={"prompt": "A"})
        service.create_experiment(store, "B", overrides={"prompt": "B"})
        run_a = service.create_run(store, "A", seed=1)
        run_b = service.create_run(store, "B", seed=1)
        for index in range(9):
            service.add_result(
                store,
                run_a["id"],
                {"score": 100},
                game="X",
                measurement_id=f"a-x-{index}",
            )
        service.add_result(
            store, run_a["id"], {"score": 0}, game="Y", measurement_id="a-y-0"
        )
        for game in ("X", "Y"):
            service.add_result(
                store, run_b["id"], {"score": 60}, game=game, measurement_id=f"b-{game}"
            )
        service.update_run(store, run_a["id"], status="completed", exit_code=0)
        service.update_run(store, run_b["id"], status="completed", exit_code=0)
        board = stats.leaderboard(
            store,
            metric="score",
            games=["X", "Y"],
            aggregation="macro_mean",
            require_full_coverage=True,
        )
        by_exp = {row["experiment_id"]: row["score"] for row in board}
        assert by_exp == {"B": 60.0, "A": 50.0}
        objective = {
            "aggregation": "macro_mean",
            "games": ["X", "Y"],
            "direction": "max",
            "require_full_coverage": True,
        }
        snapshots = dashboard_state.load_snapshots(store, objective=objective)
        assert snapshots["A"]["metrics"]["score"] == by_exp["A"]
        assert snapshots["B"]["metrics"]["score"] == by_exp["B"]
        assert snapshots["A"]["metric_status"]["score"]["status"] == "ok"
        snapshot = dashboard_state.load_snapshots(store)
        assert snapshot["A"]["metrics"]["score"] is None
        assert (
            snapshot["A"]["metric_status"]["score"]["status"]
            == "aggregation_required"
        )
        state = _state()
        evaluated = dashboard_view.evaluate_node_fields(
            "A",
            ["metrics.score"],
            state,
            snapshot,
            metric_definitions=state["metric_definitions"],
        )
        assert evaluated["fields"][0]["status"] == "aggregation_required"
        assert "aggregation required" in evaluated["fields"][0]["value_text"]
    finally:
        store.write(
            "MATCH (n {project: $project}) DETACH DELETE n",
            project=settings.project,
        )
        store.close()


def test_r7_workspace_previous_name_collision(tmp_path):
    settings = _settings(tmp_path)
    other_state = _state(workspace="main.previous")
    main_state = _state(workspace="main")
    dashboard_state.initialize(settings, "main.previous", state=other_state)
    main = dashboard_state.initialize(settings, "main", state=main_state)
    updated = dashboard_state.update_dashboard(
        settings,
        "main",
        main["generation"],
        main["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "A"}],
    )
    dashboard_state.update_dashboard(
        settings,
        "main",
        updated["generation"],
        updated["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "B"}],
    )
    other_bytes = dashboard_state._live_path(settings, "main.previous").read_bytes()
    assert json.loads(other_bytes)["workspace_id"] == "main.previous"
    assert dashboard_state._live_path(settings, "main") != dashboard_state._previous_path(
        settings, "main"
    )
    backup = json.loads(
        dashboard_state._previous_path(settings, "main").read_text()
    )
    assert backup["workspace_id"] == "main"
    assert backup["reference"]["id"] == "A"
    assert dashboard_state.read_state(settings, "main.previous")["workspace_id"] == "main.previous"


def test_r8_cold_write_and_save_do_not_self_deadlock(tmp_path):
    settings = _settings(tmp_path)
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.update_dashboard(
            settings,
            "main",
            None,
            None,
            [{"op": "set_reference", "mode": "baseline", "id": "A"}],
            lock_timeout=0.2,
        )
    assert excinfo.value.code != "lock_timeout"
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.manage_dashboard(
            settings,
            "save",
            workspace_id="main",
            name="cold",
            expected_generation=None,
            expected_revision=None,
            lock_timeout=0.2,
        )
    assert excinfo.value.code != "lock_timeout"


def test_r9_missing_live_and_stale_recovery(tmp_path):
    settings = _settings(tmp_path)
    state = dashboard_state.initialize(settings, "main", state=_state())
    first = dashboard_state.update_dashboard(
        settings,
        "main",
        state["generation"],
        state["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "A"}],
    )
    live = dashboard_state._live_path(settings, "main")
    live.unlink()
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.update_dashboard(
            settings,
            "main",
            state["generation"],
            state["revision"],
            [{"op": "set_reference", "mode": "baseline", "id": "B"}],
        )
    assert excinfo.value.code != "lock_timeout"
    live.write_text("{damaged", encoding="utf-8")
    recovered = dashboard_state.recover_dashboard(settings, "main")
    assert recovered["generation"] != first["generation"]
    with pytest.raises(dashboard_state.DashboardError) as excinfo:
        dashboard_state.recover_dashboard(settings, "main")
    assert excinfo.value.code == "workspace_healthy"
    edited = dashboard_state.update_dashboard(
        settings,
        "main",
        recovered["generation"],
        recovered["revision"],
        [{"op": "set_reference", "mode": "baseline", "id": "B"}],
    )
    with pytest.raises(dashboard_state.DashboardError):
        dashboard_state.update_dashboard(
            settings,
            "main",
            recovered["generation"],
            recovered["revision"],
            [{"op": "set_reference", "mode": "baseline", "id": "A"}],
        )
    assert dashboard_state.read_state(settings, "main")["reference"]["id"] == "B"
    assert edited["state"]["reference"]["id"] == "B"


def test_r10_concurrent_saved_name_race(tmp_path):
    settings = _settings(tmp_path)
    one = dashboard_state.initialize(
        settings, "one", state=_state(workspace="one")
    )
    two = dashboard_state.initialize(
        settings, "two", state=_state(workspace="two")
    )
    barrier = threading.Barrier(2)

    def save(ws, state):
        barrier.wait()
        try:
            dashboard_state.manage_dashboard(
                settings,
                "save",
                workspace_id=ws,
                name="review",
                expected_generation=state["generation"],
                expected_revision=state["revision"],
                lock_timeout=2.0,
            )
            return "ok"
        except dashboard_state.DashboardError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda args: save(*args), [("one", one), ("two", two)]
            )
        )
    assert sorted(results) == ["name_exists", "ok"]
    saved = json.loads(
        (settings.root / "dashboards" / "saved" / "review.json").read_text()
    )
    assert saved["workspace_id"] in {"one", "two"}
