import hashlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from autoresearch import artifacts, profiles, service, stats
from autoresearch.config import Settings
from autoresearch.db import Store


@pytest.fixture()
def env(tmp_path: Path):
    settings = Settings(
        home=tmp_path / "home",
        project="test_" + uuid.uuid4().hex[:8],
        neo4j_uri="bolt://localhost:7687",
        neo4j_user="neo4j",
        neo4j_password="autoresearch",
    )
    settings.ensure_dirs()
    store = Store(settings)
    store.init_schema()
    try:
        yield settings, store
    finally:
        store.write(
            "MATCH (n {project: $project}) DETACH DELETE n",
            project=settings.project,
        )
        store.close()


def _write_profile(settings: Settings, kind: str, name: str, data: dict) -> None:
    path = settings.profiles_dir / kind / f"{name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_ingest_path_stores_bytes_matching_digest_despite_source_mutation(
    env, tmp_path: Path, monkeypatch
):
    _, store = env
    src = tmp_path / "race.log"
    src.write_bytes(b"old")
    real_open = Path.open
    open_count = {"n": 0}

    def mutating_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if self.resolve() == src.resolve():
            open_count["n"] += 1
            if open_count["n"] == 2:
                with real_open(self, "r+b") as other:
                    other.write(b"new")
        return handle

    monkeypatch.setattr(Path, "open", mutating_open)
    artifact = artifacts.ingest_path(store, src)
    stored = Path(artifact["abs_path"]).read_bytes()
    assert hashlib.sha256(stored).hexdigest() == artifact["sha256"]
    assert len(stored) == artifact["size_bytes"]
    assert artifact["sha256"] == hashlib.sha256(b"old").hexdigest()


def test_ingest_path_cleans_staging_file_after_publish_failure(
    env, tmp_path: Path, monkeypatch
):
    settings, store = env
    src = tmp_path / "data.bin"
    src.write_bytes(b"payload")
    original_replace = artifacts.os.replace

    def failing_replace(src_path, dest_path):
        raise OSError("simulated publish failure")

    monkeypatch.setattr(artifacts.os, "replace", failing_replace)
    with pytest.raises(OSError):
        artifacts.ingest_path(store, src)
    sha = hashlib.sha256(b"payload").hexdigest()
    assert not artifacts._artifact_path(store, sha).exists()
    leftovers = [path for path in settings.store_dir.rglob("*") if path.is_file()]
    assert leftovers == []
    monkeypatch.setattr(artifacts.os, "replace", original_replace)


def test_concurrent_identical_ingestion_stores_one_correct_object(env, tmp_path: Path):
    settings, store = env
    src = tmp_path / "same.bin"
    payload = b"same content for concurrent ingest"
    src.write_bytes(payload)

    def ingest():
        return artifacts.ingest_path(store, src)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(ingest), pool.submit(ingest)]
        first, second = [future.result() for future in futures]
    assert first["sha256"] == second["sha256"] == hashlib.sha256(payload).hexdigest()
    stored_path = Path(first["abs_path"])
    assert stored_path.read_bytes() == payload
    files = [path for path in settings.store_dir.rglob("*") if path.is_file()]
    assert len(files) == 1


def test_existing_corrupted_object_is_reported_not_overwritten(env, tmp_path: Path):
    _, store = env
    src = tmp_path / "data.bin"
    src.write_bytes(b"good")
    artifact = artifacts.ingest_path(store, src)
    stored_path = Path(artifact["abs_path"])
    stored_path.write_bytes(b"evil")
    with pytest.raises(RuntimeError, match="does not match"):
        artifacts.ingest_path(store, src)
    assert stored_path.read_bytes() == b"evil"


def test_deduplicated_artifacts_preserve_each_attachment_identity(env, tmp_path: Path):
    _, store = env
    service.create_experiment(store, "exp")
    run = service.create_run(store, "exp")
    source = tmp_path / "prompt.txt"
    source.write_text("shared prompt bytes\n", encoding="utf-8")

    first = artifacts.attach_artifact(
        store,
        "exp",
        source,
        role="planner_prompt",
        logical_path="prompts/planner.txt",
    )
    second = artifacts.attach_artifact(
        store,
        "exp",
        source,
        role="controller_prompt",
        logical_path="prompts/controller.txt",
    )
    assert first["sha256"] == second["sha256"]
    attachments = [
        item
        for item in artifacts.list_artifacts(store, "exp")
        if item["role"] in {"planner_prompt", "controller_prompt"}
    ]
    assert {
        (item["role"], item["logical_path"]) for item in attachments
    } == {
        ("planner_prompt", "prompts/planner.txt"),
        ("controller_prompt", "prompts/controller.txt"),
    }
    assert len(attachments) == 2
    info = artifacts.get_artifact_info(store, first["sha256"])
    assert len(info["owners"]) == 2

    artifacts.attach_artifact(
        store,
        "exp",
        source,
        role="planner_prompt",
        logical_path="prompts/planner.txt",
    )
    attachments = [
        item
        for item in artifacts.list_artifacts(store, "exp")
        if item["role"] in {"planner_prompt", "controller_prompt"}
    ]
    assert len(attachments) == 2

    artifacts.attach_artifact(
        store,
        "exp",
        source,
        role="planner_prompt",
        logical_path="prompts/planner_other.txt",
    )
    artifacts.attach_artifact(
        store,
        "exp",
        source,
        role="planner_prompt",
        logical_path="prompts/planner.txt",
    )
    attachments = [
        item
        for item in artifacts.list_artifacts(store, "exp")
        if item["logical_path"].startswith("prompts/planner")
    ]
    assert {
        (item["role"], item["logical_path"]) for item in attachments
    } == {
        ("planner_prompt", "prompts/planner.txt"),
        ("planner_prompt", "prompts/planner_other.txt"),
    }

    artifacts.attach_artifact(
        store,
        run["id"],
        source,
        role="planner_prompt",
        logical_path="prompts/planner.txt",
    )
    artifacts.attach_artifact(
        store,
        run["id"],
        source,
        role="controller_prompt",
        logical_path="prompts/controller.txt",
    )
    run_attachments = [
        item
        for item in artifacts.list_artifacts(store, run["id"])
        if item["role"] in {"planner_prompt", "controller_prompt"}
    ]
    assert len(run_attachments) == 2
    assert len(artifacts.get_artifact_info(store, first["sha256"])["owners"]) == 5

    fallback = artifacts.ingest_bytes(store, b"blob", owner_id="exp", role="blob")
    listed = [
        item
        for item in artifacts.list_artifacts(store, "exp")
        if item["role"] == "blob"
    ]
    assert len(listed) == 1
    assert listed[0]["logical_path"] == fallback["sha256"]


def test_coverage_is_computed_from_requested_metric_values(env):
    _, store = env
    service.create_experiment(store, "exp_a")
    service.create_experiment(store, "exp_b")
    run_a = service.create_run(store, "exp_a")
    run_b = service.create_run(store, "exp_b")
    service.add_result(
        store,
        run_a["id"],
        {"score": 12},
        dataset="d1",
        split="test",
        game="g1",
    )
    service.add_result(
        store,
        run_a["id"],
        {"latency": 20},
        dataset="d1",
        split="test",
        game="g2",
    )
    service.add_result(
        store,
        run_b["id"],
        {"score": 10},
        dataset="d1",
        split="test",
        game="g1",
    )
    service.add_result(
        store,
        run_b["id"],
        {"score": 0},
        dataset="d1",
        split="test",
        game="g2",
    )
    service.update_run(store, run_a["id"], status="completed", exit_code=0)
    service.update_run(store, run_b["id"], status="completed", exit_code=0)
    g1 = stats._group_id(("d1", "test", "g1"))
    g2 = stats._group_id(("d1", "test", "g2"))

    board = stats.leaderboard(store, metric="score")
    by_key = {(row["experiment_id"], row["game"]): row for row in board}
    assert ("exp_a", "g1") in by_key
    assert ("exp_a", "g2") not in by_key
    assert by_key[("exp_a", "g1")]["coverage"] == {
        "groups_present": [g1],
        "groups_missing": [g2],
        "complete": False,
    }
    assert by_key[("exp_b", "g2")]["mean"] == 0.0
    assert by_key[("exp_b", "g2")]["coverage"] == {
        "groups_present": [g1, g2],
        "groups_missing": [],
        "complete": True,
    }

    g1_board = stats.leaderboard(store, metric="score", game="g1")
    assert all(row["coverage"]["complete"] for row in g1_board)
    assert {row["experiment_id"] for row in g1_board} == {"exp_a", "exp_b"}

    pooled = stats.leaderboard(store, metric="score", aggregation="mean")
    pooled_by_exp = {row["experiment_id"]: row for row in pooled}
    assert pooled_by_exp["exp_a"]["mean"] == 12
    assert pooled_by_exp["exp_a"]["coverage"]["complete"] is False
    assert pooled_by_exp["exp_b"]["mean"] == 5
    assert pooled_by_exp["exp_b"]["coverage"]["complete"] is True

    comparison = stats.compare_experiments(
        store, ["exp_a", "exp_b"], ["score", "latency"]
    )
    assert comparison["exp_a"]["coverage"]["complete"] is True
    assert comparison["exp_a"]["metric_coverage"]["score"] == {
        "groups_present": [g1],
        "groups_missing": [g2],
        "complete": False,
    }
    assert comparison["exp_a"]["metric_coverage"]["latency"] == {
        "groups_present": [g2],
        "groups_missing": [g1],
        "complete": False,
    }
    assert comparison["exp_b"]["metric_coverage"]["score"]["complete"] is True
    assert comparison["exp_b"]["metric_coverage"]["latency"]["complete"] is False

    service.create_experiment(store, "exp_c")
    run_c = service.create_run(store, "exp_c")
    for game, metrics in [
        ("g1", {"score": True}),
        ("g2", {"score": None}),
        ("g3", {"score": "12"}),
    ]:
        service.add_result(
            store, run_c["id"], metrics, dataset="d1", split="test", game=game
        )
    service.update_run(store, run_c["id"], status="completed", exit_code=0)
    c_board = [
        row
        for row in stats.leaderboard(store, metric="score")
        if row["experiment_id"] == "exp_c"
    ]
    assert c_board == []


def test_create_experiment_and_run_are_atomic_on_failure(env, monkeypatch):
    settings, store = env
    _write_profile(
        settings,
        "models",
        "model",
        {"id": "model", "type": "model", "model": {"name": "M"}},
    )
    profiles.load_profiles(store)
    service.create_experiment(store, "parent_a", overrides={"a": 1})
    service.create_experiment(store, "parent_b", overrides={"b": 2})
    original_write = store.write
    calls = {"n": 0}

    def flaky_write(cypher, **params):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("injected failure")
        return original_write(cypher, **params)

    monkeypatch.setattr(store, "write", flaky_write)
    with pytest.raises(RuntimeError, match="injected failure"):
        service.create_experiment(
            store,
            "child",
            parents=["parent_a", "parent_b"],
            profiles=["model"],
        )
    monkeypatch.setattr(store, "write", original_write)
    assert not store.read(
        "MATCH (e:Experiment {project: $project, id: 'child'}) RETURN e",
        project=settings.project,
    )
    with pytest.raises(KeyError):
        service.get_experiment(store, "child")
    assert service.get_experiment(store, "parent_a")["config"] == {"a": 1}
    assert service.get_experiment(store, "parent_b")["config"] == {"b": 2}

    child = service.create_experiment(
        store,
        "child",
        parents=["parent_a", "parent_b"],
        profiles=["model"],
    )
    assert child["parents"] == ["parent_a", "parent_b"]
    edges = store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'child'})-[r]->(n)
        RETURN type(r) AS kind, count(*) AS count
        ORDER BY kind
        """,
        project=settings.project,
    )
    assert {row["kind"]: row["count"] for row in edges} == {
        "BASED_ON": 1,
        "DERIVED_FROM": 2,
        "HAS_ARTIFACT": 1,
    }

    run_calls = {"n": 0}

    def flaky_run_write(cypher, **params):
        run_calls["n"] += 1
        if run_calls["n"] == 2:
            raise RuntimeError("injected run failure")
        return original_write(cypher, **params)

    monkeypatch.setattr(store, "write", flaky_run_write)
    with pytest.raises(RuntimeError, match="injected run failure"):
        service.create_run(store, "child", run_id="run_atomic")
    monkeypatch.setattr(store, "write", original_write)
    assert not store.read(
        "MATCH (r:Run {project: $project, id: 'run_atomic'}) RETURN r",
        project=settings.project,
    )
    assert not store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'child'})-[:HAS_RUN]->(r)
        RETURN r
        """,
        project=settings.project,
    )
    run = service.create_run(store, "child", run_id="run_atomic")
    assert run["experiment_id"] == "child"
    linked = store.read(
        """
        MATCH (e:Experiment {project: $project, id: 'child'})-[:HAS_RUN]->(r:Run)
        RETURN count(r) AS count
        """,
        project=settings.project,
    )
    assert linked[0]["count"] == 1


def test_create_run_rolls_back_when_owner_match_is_missing(env, monkeypatch):
    settings, store = env
    service.create_experiment(store, "existing")
    monkeypatch.setattr(service, "_require_experiment", lambda store, exp_id: {})
    with pytest.raises(ValueError, match="missing experiment"):
        service.create_run(store, "does_not_exist", run_id="orphan_run")
    monkeypatch.undo()
    assert not store.read(
        "MATCH (r:Run {project: $project, id: 'orphan_run'}) RETURN r",
        project=settings.project,
    )
