import pytest

from autoresearch import artifacts, profiles, service

pytestmark = pytest.mark.integration


def test_db_08_failed_multistep_write_rolls_back_and_retry_succeeds(
    store, db_settings, profile_writer, monkeypatch
):
    profile_writer(
        db_settings,
        "models",
        "db_model",
        {"id": "db_model", "type": "model", "model": {"name": "M"}},
    )
    profiles.load_profiles(store)
    service.create_experiment(store, "db_parent_a", overrides={"a": 1})
    service.create_experiment(store, "db_parent_b", overrides={"b": 2})
    original_write = store.write
    calls = {"count": 0}

    def failing_write(cypher, **params):
        calls["count"] += 1
        if calls["count"] == 3:
            raise RuntimeError("injected failure")
        return original_write(cypher, **params)

    monkeypatch.setattr(store, "write", failing_write)
    with pytest.raises(RuntimeError, match="injected failure"):
        service.create_experiment(
            store,
            "db_atomic_child",
            parents=["db_parent_a", "db_parent_b"],
            profiles=["db_model"],
        )
    monkeypatch.setattr(store, "write", original_write)
    assert not store.read(
        "MATCH (e:Experiment {project: $project, id: 'db_atomic_child'}) RETURN e",
        project=db_settings.project,
    )
    assert service.get_experiment(store, "db_parent_a")["config"] == {"a": 1}
    assert service.get_experiment(store, "db_parent_b")["config"] == {"b": 2}
    child = service.create_experiment(
        store,
        "db_atomic_child",
        parents=["db_parent_a", "db_parent_b"],
        profiles=["db_model"],
    )
    assert child["parents"] == ["db_parent_a", "db_parent_b"]
    edges = store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'db_atomic_child'})-[r]->(n)
        RETURN type(r) AS kind, count(r) AS count
        ORDER BY kind
        """,
        project=db_settings.project,
    )
    assert {row["kind"]: row["count"] for row in edges} == {
        "BASED_ON": 1,
        "DERIVED_FROM": 2,
        "HAS_ARTIFACT": 1,
    }

    run_failure_calls = {"count": 0}

    def failing_run_write(cypher, **params):
        run_failure_calls["count"] += 1
        if run_failure_calls["count"] == 2:
            raise RuntimeError("injected run failure")
        return original_write(cypher, **params)

    monkeypatch.setattr(store, "write", failing_run_write)
    with pytest.raises(RuntimeError, match="injected run failure"):
        service.create_run(store, "db_atomic_child", run_id="db_atomic_run")
    monkeypatch.setattr(store, "write", original_write)
    assert not store.read(
        "MATCH (r:Run {project: $project, id: 'db_atomic_run'}) RETURN r",
        project=db_settings.project,
    )
    run = service.create_run(store, "db_atomic_child", run_id="db_atomic_run")
    assert run["experiment_id"] == "db_atomic_child"
    linked = store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'db_atomic_child'})
              -[r:HAS_RUN]->(run:Run {project: $project, id: 'db_atomic_run'})
        RETURN count(r) AS count
        """,
        project=db_settings.project,
    )
    assert linked == [{"count": 1}]


def test_db_02_lifecycle_edges_results_and_artifacts_are_stored(store, tmp_path):
    service.create_experiment(store, "db_lifecycle", overrides={"prompt": "A"})
    run = service.create_run(store, "db_lifecycle", seed=2, command=["toy"])
    service.add_result(store, run["id"], {"score": 3.0}, dataset="d", split="test")
    log = tmp_path / "life.log"
    log.write_text("log", encoding="utf-8")
    service.update_run(store, run["id"], status="completed", exit_code=0)
    artifacts.attach_artifact(store, run["id"], log, role="log")
    counts = store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'db_lifecycle'})
        OPTIONAL MATCH (e)-[:HAS_RUN]->(r:Run)
        OPTIONAL MATCH (r)-[:HAS_RESULT]->(s:Result)
        OPTIONAL MATCH (r)-[ha:HAS_ARTIFACT]->(a:Artifact)
        RETURN count(DISTINCT r) AS runs, count(DISTINCT s) AS results,
               count(DISTINCT CASE WHEN ha.role = 'log' THEN a END) AS logs
        """,
        project=store.settings.project,
    )
    assert counts == [{"runs": 1, "results": 1, "logs": 1}]
