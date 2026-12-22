import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from autoresearch import artifacts, service, stats

pytestmark = pytest.mark.integration


def test_db_01_init_schema_creates_constraints_and_indexes(store):
    constraints = {
        row["name"]
        for row in store.read("SHOW CONSTRAINTS YIELD name RETURN name")
    }
    indexes = {
        row["name"] for row in store.read("SHOW INDEXES YIELD name RETURN name")
    }
    assert {
        "experiment_uid",
        "profile_uid",
        "run_uid",
        "result_uid",
        "artifact_uid",
    } <= constraints
    assert {"experiment_project", "run_project"} <= indexes


def test_db_02_experiment_and_run_roundtrip(store, tmp_path):
    experiment = service.create_experiment(
        store,
        "db_roundtrip",
        name="Roundtrip",
        description="desc",
        hypothesis="hypothesis",
        overrides={"prompt": "A", "model": {"name": "M"}},
    )
    run = service.create_run(
        store,
        "db_roundtrip",
        command=["python", "run.py"],
        seed=9,
        status="running",
        git_commit="deadbeef",
        hardware={"gpu": "none"},
        metadata={"tier": "test"},
        started_at="2026-01-01T00:00:00Z",
    )
    loaded_experiment = service.get_experiment(store, "db_roundtrip")
    assert loaded_experiment["name"] == experiment["name"]
    assert loaded_experiment["config"] == {"prompt": "A", "model": {"name": "M"}}
    assert loaded_experiment["config_hash"] == experiment["config_hash"]
    loaded_run = service.get_run(store, run["id"])
    assert loaded_run["id"] == run["id"]
    assert loaded_run["experiment_id"] == "db_roundtrip"
    assert loaded_run["command"] == ["python", "run.py"]
    assert loaded_run["seed"] == 9
    assert loaded_run["git_commit"] == "deadbeef"
    assert loaded_run["hardware"] == {"gpu": "none"}
    assert loaded_run["metadata"] == {"tier": "test"}
    assert loaded_run["started_at"] == "2026-01-01T00:00:00Z"
    assert loaded_run["status"] == "running"
    edges = store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'db_roundtrip'})
              -[r:HAS_RUN]->(run:Run {project: $project, id: $run_id})
        RETURN count(r) AS count
        """,
        project=store.settings.project,
        run_id=run["id"],
    )
    assert edges[0]["count"] == 1


def test_db_05_missing_ids_raise_not_found(store):
    with pytest.raises(KeyError):
        service.get_experiment(store, "missing_experiment")
    with pytest.raises(KeyError):
        service.get_run(store, "missing_run")
    with pytest.raises(KeyError):
        service.list_runs(store, "missing_experiment")
    with pytest.raises(KeyError):
        service.update_experiment(store, "missing_experiment", {"name": "x"})
    with pytest.raises(KeyError):
        artifacts.list_artifacts(store, "missing_experiment")
    with pytest.raises(KeyError):
        artifacts.get_artifact_info(store, "f" * 64)
    with pytest.raises(KeyError):
        stats.leaderboard(store, root_id="missing_experiment", metric="score")


def test_db_06_duplicates_and_invalid_references_create_no_orphans(store):
    service.create_experiment(store, "db_dup")
    with pytest.raises(ValueError, match="already exists"):
        service.create_experiment(store, "db_dup")
    with pytest.raises(KeyError):
        service.create_experiment(store, "db_orphan_child", parents=["nope"])
    with pytest.raises(ValueError):
        service.create_experiment(store, "db invalid id")
    run = service.create_run(store, "db_dup", run_id="db_run_dup")
    with pytest.raises(ValueError, match="already exists"):
        service.create_run(store, "db_dup", run_id=run["id"])
    with pytest.raises(KeyError):
        service.create_run(store, "missing_owner", run_id="db_orphan_run")
    counts = store.read(
        """
        MATCH (e:Experiment {project: $project})
        OPTIONAL MATCH (e)-[:HAS_RUN]->(r:Run)
        RETURN count(DISTINCT e) AS experiments,
               count(DISTINCT CASE WHEN e.id = 'db_dup' THEN r END) AS dup_runs
        """,
        project=store.settings.project,
    )
    assert counts == [{"experiments": 1, "dup_runs": 1}]
    assert not store.read(
        "MATCH (e:Experiment {project: $project, id: 'db_orphan_child'}) RETURN e",
        project=store.settings.project,
    )
    assert not store.read(
        "MATCH (r:Run {project: $project, id: 'db_orphan_run'}) RETURN r",
        project=store.settings.project,
    )


def test_db_09_schema_initialization_is_idempotent(store):
    store.init_schema()
    store.init_schema()
    constraint_names = [
        row["name"]
        for row in store.read("SHOW CONSTRAINTS YIELD name RETURN name")
        if row["name"]
        in {"experiment_uid", "profile_uid", "run_uid", "result_uid", "artifact_uid"}
    ]
    assert sorted(constraint_names) == [
        "artifact_uid",
        "experiment_uid",
        "profile_uid",
        "result_uid",
        "run_uid",
    ]
    index_names = [
        row["name"]
        for row in store.read("SHOW INDEXES YIELD name RETURN name")
        if row["name"] in {"experiment_project", "run_project"}
    ]
    assert sorted(index_names) == ["experiment_project", "run_project"]


def test_db_12_concurrent_create_same_identity_preserves_constraint(store):
    barrier = threading.Barrier(2)

    def create():
        barrier.wait()
        return service.create_experiment(store, "db_concurrent")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create), pool.submit(create)]
        successes = []
        failures = []
        for future in futures:
            try:
                successes.append(future.result())
            except Exception as exc:
                failures.append(exc)
    assert len(successes) == 1
    assert len(failures) == 1
    rows = store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'db_concurrent'})
        RETURN count(e) AS count
        """,
        project=store.settings.project,
    )
    assert rows == [{"count": 1}]
