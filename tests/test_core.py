import uuid
from pathlib import Path

import pytest
import yaml

from autoresearch import artifacts, memory, profiles, service, stats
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


def test_profiles_inheritance_and_lineage(env):
    settings, store = env
    _write_profile(
        settings,
        "models",
        "qwen",
        {"id": "qwen", "type": "model", "model": {"name": "Qwen", "quantization": "int4"}},
    )
    _write_profile(
        settings,
        "experiments",
        "direct",
        {
            "id": "direct",
            "type": "experiment",
            "algorithm": {"name": "direct", "action_encoding": "semantic"},
            "inference": {"temperature": 0.3},
        },
    )
    loaded = profiles.load_profiles(store)
    assert {p["id"] for p in loaded} == {"qwen", "direct"}
    assert profiles.get_profile(store, "qwen")["config"]["model"]["name"] == "Qwen"

    root = service.create_experiment(
        store, "root", name="Root", profiles=["qwen", "direct"], hypothesis="h1"
    )
    assert root["config"]["algorithm"]["action_encoding"] == "semantic"
    assert root["model_name"] == "Qwen"

    child = service.create_experiment(
        store,
        "child",
        name="Child",
        parents=["root"],
        overrides={"algorithm": {"action_encoding": "numeric"}},
        hypothesis="h2",
    )
    assert child["parents"] == ["root"]
    assert child["model_name"] == "Qwen"
    assert child["config"]["algorithm"]["action_encoding"] == "numeric"
    assert child["config"]["inference"]["temperature"] == 0.3
    assert service.get_lineage(store, "root")["descendants"][0]["id"] == "child"
    assert [x["id"] for x in service.get_subtree(store, "root")] == ["child", "root"]
    diff = service.get_config_diff(store, "root", "child")
    assert diff == [
        {
            "path": "algorithm.action_encoding",
            "change": "changed",
            "a": "semantic",
            "b": "numeric",
        }
    ]

    _write_profile(
        settings,
        "experiments",
        "other",
        {
            "id": "other",
            "type": "experiment",
            "algorithm": {"name": "direct", "action_encoding": "numeric"},
        },
    )
    profiles.load_profiles(store)
    with pytest.raises(ValueError, match="Inheritance conflict"):
        service.create_experiment(store, "conflict", profiles=["direct", "other"])
    resolved = service.create_experiment(
        store,
        "conflict_ok",
        profiles=["direct", "other"],
        overrides={"algorithm": {"action_encoding": "hybrid"}},
    )
    assert resolved["config"]["algorithm"]["action_encoding"] == "hybrid"


def test_runs_results_artifacts_memory_and_report(env, tmp_path: Path):
    settings, store = env
    service.create_experiment(store, "base", name="Base", hypothesis="base hypothesis")
    service.create_experiment(store, "variant", name="Variant", parents=["base"])

    run1 = service.create_run(store, "base", command=["python", "eval.py"], seed=42)
    run2 = service.create_run(store, "variant", command=["python", "eval.py"], seed=42)
    service.add_result(store, run1["id"], {"score": 10.0, "latency": 2.0}, game="g1")
    service.add_result(store, run1["id"], {"score": 14.0}, game="g2")
    service.add_result(store, run2["id"], {"score": 20.0}, game="g1")
    service.add_result(store, run2["id"], {"score": 22.0}, game="g2")
    service.update_run(store, run2["id"], status="completed", exit_code=0, metadata={"note": "ok"})
    service.update_run(store, run1["id"], status="failed", exit_code=1)
    service.update_assessment(store, run1["id"], "invalid", "broken evaluation")
    history = service.get_run(store, run1["id"])["assessment_history"]
    assert history[-1]["current"] == "invalid"

    board = stats.leaderboard(store, root_id="base", metric="score")
    assert {(row["experiment_id"], row["game"]) for row in board} == {
        ("variant", "g1"),
        ("variant", "g2"),
    }
    assert next(row for row in board if row["game"] == "g1")["mean"] == 20.0
    assert next(row for row in board if row["game"] == "g2")["mean"] == 22.0
    board_all = stats.leaderboard(
        store, root_id="base", metric="score", include_invalid=True
    )
    assert len(board_all) == 2
    board_diag = stats.leaderboard(
        store,
        root_id="base",
        metric="score",
        include_invalid=True,
        include_incomplete=True,
    )
    assert len(board_diag) == 4
    comparison = stats.compare_experiments(store, ["base", "variant"], ["score"])
    g1 = stats._group_id((None, None, "g1"))
    g2 = stats._group_id((None, None, "g2"))
    assert comparison["variant"]["groups"][g1]["metrics"]["score"]["mean"] == 20.0
    assert comparison["variant"]["groups"][g2]["metrics"]["score"]["mean"] == 22.0
    assert comparison["base"]["groups"][g1]["metrics"]["score"] is None
    assert comparison["base"]["coverage"]["complete"] is False
    comparison_all = stats.compare_experiments(
        store,
        ["base", "variant"],
        ["score"],
        include_invalid=True,
        include_incomplete=True,
    )
    assert comparison_all["base"]["result_count"] == 2
    assert comparison_all["base"]["groups"][g1]["metrics"]["score"]["count"] == 1
    assert comparison_all["base"]["groups"][g2]["metrics"]["score"]["count"] == 1

    log_file = tmp_path / "run.log"
    log_file.write_text("hello log\n", encoding="utf-8")
    first = artifacts.attach_artifact(
        store, run1["id"], log_file, role="log", logical_path="run.log"
    )
    second = artifacts.attach_artifact(
        store, run1["id"], log_file, role="log", logical_path="run.log"
    )
    assert first["sha256"] == second["sha256"]
    assert len(artifacts.list_artifacts(store, run1["id"])) == 1

    code_dir = tmp_path / "code"
    code_dir.mkdir()
    (code_dir / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (code_dir / ".env").write_text("SECRET=x\n", encoding="utf-8")
    code_art = artifacts.snapshot_code(store, "base", code_dir)
    assert code_art["format"] == "tar.gz"

    import duckdb

    parquet_path = tmp_path / "telemetry.parquet"
    duckdb.sql("SELECT * FROM (VALUES (1, 0.5), (2, 0.7)) t(step, reward)").write_parquet(
        str(parquet_path)
    )
    parquet_art = artifacts.attach_artifact(
        store, run1["id"], parquet_path, role="telemetry", logical_path="telemetry.parquet"
    )
    queried = artifacts.query_parquet(
        store, parquet_art["sha256"], "SELECT step, reward FROM data ORDER BY step"
    )
    assert queried["rows"] == [{"step": 1, "reward": 0.5}, {"step": 2, "reward": 0.7}]

    service.update_experiment(
        store, "base", {"observations": "seen", "conclusion": "done"}
    )
    memory.write_memory(settings, "RESEARCH_STATE.md", "# State\n\nTesting.\n")
    memory.write_memory(settings, "experiments/base.md", "Base journal\n")
    task = memory.add_task(settings, "Run next experiments", experiment_id="base")
    updated = memory.update_task(settings, task["id"], status="in_progress")
    assert updated["status"] == "in_progress"
    context = memory.get_research_context(settings, experiment_id="base")
    assert "Testing." in context and "Base journal" in context

    report = stats.generate_report(store, "base")
    Path(report["path"]).write_text(report["report"], encoding="utf-8")
    assert "Leaderboard (score)" in report["report"]
    assert "base hypothesis" in report["report"]
