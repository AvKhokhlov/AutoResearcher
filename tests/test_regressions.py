import os
import tarfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from autoresearch import artifacts, memory, profiles, service, stats
from autoresearch.config import Settings
from autoresearch.db import Store, content_hash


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


def _completed_run(store, experiment_id: str, metrics: dict | None = None, **kwargs):
    service.create_experiment(store, experiment_id)
    run = service.create_run(store, experiment_id, **kwargs)
    if metrics is not None:
        service.add_result(store, run["id"], metrics)
    service.update_run(store, run["id"], status="completed", exit_code=0)
    return run


def test_terminal_runs_are_frozen_and_assessment_history_preserved(env):
    _, store = env
    for index, terminal_status in enumerate(["completed", "failed", "interrupted"]):
        experiment_id = f"exp_{index}"
        service.create_experiment(store, experiment_id)
        run = service.create_run(
            store,
            experiment_id,
            command=["python", "eval.py"],
            seed=7,
            git_commit="abc",
            hardware={"gpu": "A"},
            metadata={"note": "start"},
        )
        service.add_result(store, run["id"], {"score": 1.0})
        service.update_run(
            store,
            run["id"],
            status=terminal_status,
            exit_code=0,
            finished_at="2026-01-01T00:00:00Z",
        )
        before = service.get_run(store, run["id"])
        frozen_fields = [
            "status",
            "exit_code",
            "finished_at",
            "started_at",
            "git_commit",
            "hardware",
            "metadata",
            "command",
        ]
        attempts = [
            {"status": "running"},
            {"git_commit": "different"},
            {"command": ["python", "other.py"]},
            {"status": terminal_status, "exit_code": 1},
            {"metadata": {"note": "changed"}},
            {"hardware": {"gpu": "B"}},
            {"started_at": "2026-01-02T00:00:00Z"},
            {"finished_at": "2026-01-02T00:00:00Z"},
        ]
        for changes in attempts:
            with pytest.raises(ValueError):
                service.update_run(store, run["id"], **changes)
            after = service.get_run(store, run["id"])
            assert {field: after.get(field) for field in frozen_fields} == {
                field: before.get(field) for field in frozen_fields
            }
        assert len(service.get_run(store, run["id"])["results"]) == 1

    run = service.create_run(store, "exp_0", command=["python", "eval.py"])
    service.update_run(store, run["id"], status="completed", exit_code=0)
    service.update_assessment(store, run["id"], "valid", "checked")
    service.update_assessment(store, run["id"], "disputed", "flaky")
    service.update_assessment(store, run["id"], "valid", "confirmed")
    final = service.get_run(store, run["id"])
    assert final["assessment"] == "valid"
    assert final["status"] == "completed"
    assert final["exit_code"] == 0
    history = final["assessment_history"]
    assert [(item["previous"], item["current"], item["reason"]) for item in history] == [
        ("unverified", "valid", "checked"),
        ("valid", "disputed", "flaky"),
        ("disputed", "valid", "confirmed"),
    ]


def test_concurrent_finalization_changes_outcome_once(env):
    _, store = env
    service.create_experiment(store, "race")
    run = service.create_run(store, "race")
    barrier = threading.Barrier(2)

    def finalize(status, exit_code):
        barrier.wait()
        return service.update_run(
            store, run["id"], status=status, exit_code=exit_code
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(finalize, "completed", 0),
            pool.submit(finalize, "failed", 1),
        ]
        successes = []
        failures = []
        for future in futures:
            try:
                successes.append(future.result())
            except ValueError as exc:
                failures.append(exc)
    assert len(successes) == 1
    assert len(failures) == 1
    stored = service.get_run(store, run["id"])
    assert (stored["status"], stored["exit_code"]) in {
        ("completed", 0),
        ("failed", 1),
    }


def test_diamond_inheritance_does_not_duplicate_results(env):
    _, store = env
    service.create_experiment(store, "root")
    service.create_experiment(store, "left", parents=["root"])
    service.create_experiment(store, "right", parents=["root"])
    service.create_experiment(store, "diamond", parents=["left", "right"])
    first = service.create_run(store, "diamond")
    service.add_result(store, first["id"], {"score": 1500.0})
    service.update_run(store, first["id"], status="completed", exit_code=0)

    for root_id in ["root", "left", "right", "diamond"]:
        board = stats.leaderboard(store, root_id=root_id, metric="score")
        assert len(board) == 1
        assert board[0]["experiment_id"] == "diamond"
        assert board[0]["mean"] == 1500.0
        assert board[0]["count"] == 1
        assert board[0]["run_count"] == 1

    second = service.create_run(store, "diamond")
    service.add_result(store, second["id"], {"score": 1500.0})
    service.update_run(store, second["id"], status="completed", exit_code=0)
    board = stats.leaderboard(store, root_id="root", metric="score")
    assert board[0]["count"] == 2
    assert board[0]["run_count"] == 2
    report = stats.generate_report(store, "root")["report"]
    assert "| diamond | 2 | 2 | 1500 |" in report


def test_snapshot_code_is_deterministic_and_preserves_permissions(env, tmp_path: Path):
    _, store = env
    service.create_experiment(store, "owner_a")
    service.create_experiment(store, "owner_b")
    tree_one = tmp_path / "tree_one"
    tree_two = tmp_path / "tree_two_other_name"
    for tree in (tree_one, tree_two):
        (tree / "pkg").mkdir(parents=True)
        script = tree / "run.sh"
        script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        script.chmod(0o755)
        (tree / "pkg" / "data.txt").write_text("same\n", encoding="utf-8")
        (tree / "pkg" / "data.txt").chmod(0o644)
        link = tree / "current"
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to("run.sh")
    os.utime(tree_one / "pkg" / "data.txt", (1000000000, 1000000000))
    os.utime(tree_two / "pkg" / "data.txt", (1234567890, 1234567890))
    os.utime(tree_one / "run.sh", (1000000000, 1000000000))
    os.utime(tree_two / "run.sh", (1234567890, 1234567890))

    first = artifacts.snapshot_code(store, "owner_a", tree_one)
    second = artifacts.snapshot_code(store, "owner_b", tree_two)
    assert first["sha256"] == second["sha256"]
    assert Path(first["abs_path"]).exists()
    code_a = [item for item in artifacts.list_artifacts(store, "owner_a") if item["role"] == "code"]
    code_b = [item for item in artifacts.list_artifacts(store, "owner_b") if item["role"] == "code"]
    assert len(code_a) == 1
    assert len(code_b) == 1
    assert code_a[0]["sha256"] == code_b[0]["sha256"]

    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    with tarfile.open(first["abs_path"], "r:gz") as tar:
        tar.extractall(restore_dir)
    assert (restore_dir / "run.sh").read_text(encoding="utf-8") == "#!/bin/sh\necho hi\n"
    assert os.stat(restore_dir / "run.sh").st_mode & 0o111
    assert (restore_dir / "current").is_symlink()
    assert os.readlink(restore_dir / "current") == "run.sh"
    assert (restore_dir / "pkg" / "data.txt").read_text(encoding="utf-8") == "same\n"

    (tree_two / "pkg" / "data.txt").write_text("changed\n", encoding="utf-8")
    third = artifacts.snapshot_code(store, "owner_b", tree_two)
    assert third["sha256"] != first["sha256"]


def test_child_profile_overrides_inherited_model(env):
    settings, store = env
    _write_profile(
        settings,
        "models",
        "gemma",
        {
            "id": "gemma",
            "type": "model",
            "model": {
                "name": "Gemma",
                "architecture": "gemma",
                "quantization": "int4",
                "backend": "vllm",
            },
        },
    )
    _write_profile(
        settings,
        "models",
        "qwen",
        {
            "id": "qwen",
            "type": "model",
            "model": {
                "name": "Qwen",
                "architecture": "qwen",
                "quantization": "int8",
            },
        },
    )
    _write_profile(
        settings,
        "experiments",
        "template",
        {
            "id": "template",
            "type": "experiment",
            "algorithm": {"name": "direct", "memory": {"size": 16}},
            "inference": {"temperature": 0.7},
        },
    )
    profiles.load_profiles(store)
    parent = service.create_experiment(
        store, "parent", profiles=["gemma", "template"]
    )
    assert parent["model_name"] == "Gemma"
    child = service.create_experiment(
        store, "child", parents=["parent"], profiles=["qwen"]
    )
    assert child["model_name"] == "Qwen"
    assert child["model_type"] == "qwen"
    assert child["quantization"] == "int8"
    assert child["model_card"] == {
        "name": "Qwen",
        "architecture": "qwen",
        "quantization": "int8",
    }
    assert "backend" not in child["config"]["model"]
    assert child["config"]["algorithm"] == {
        "name": "direct",
        "memory": {"size": 16},
    }
    assert child["config"]["inference"]["temperature"] == 0.7
    assert child["config_hash"] == content_hash(child["config"])

    overridden = service.create_experiment(
        store,
        "overridden",
        parents=["parent"],
        profiles=["qwen"],
        overrides={
            "model": {"quantization": "int4"},
            "inference": {"temperature": 0.2},
        },
    )
    assert overridden["model_name"] == "Qwen"
    assert overridden["config"]["model"]["quantization"] == "int4"
    assert overridden["config"]["inference"]["temperature"] == 0.2
    assert service.get_experiment(store, "parent")["model_name"] == "Gemma"


def test_three_way_parent_merge_with_unique_common_ancestor(env):
    _, store = env
    service.create_experiment(
        store,
        "ancestor",
        overrides={
            "resolution": 512,
            "memory": {"size": 8},
            "temperature": 0.7,
        },
    )
    service.create_experiment(
        store,
        "parent_b",
        parents=["ancestor"],
        overrides={"resolution": 1024, "temperature": 0.3},
    )
    service.create_experiment(
        store,
        "parent_c",
        parents=["ancestor"],
        overrides={"memory": {"size": 32}, "temperature": 0.5},
    )
    with pytest.raises(ValueError) as excinfo:
        service.create_experiment(store, "blocked", parents=["parent_b", "parent_c"])
    message = str(excinfo.value)
    assert "temperature" in message
    assert "resolution" not in message
    assert "memory" not in message

    child = service.create_experiment(
        store,
        "child",
        parents=["parent_b", "parent_c"],
        overrides={"temperature": 0.4},
    )
    assert child["config"]["resolution"] == 1024
    assert child["config"]["memory"]["size"] == 32
    assert child["config"]["temperature"] == 0.4
    reversed_child = service.create_experiment(
        store,
        "child_reversed",
        parents=["parent_c", "parent_b"],
        overrides={"temperature": 0.4},
    )
    assert reversed_child["config"] == child["config"]
    assert reversed_child["config_hash"] == child["config_hash"]

    service.create_experiment(store, "disjoint_b", parents=["ancestor"], overrides={"new_b": 1})
    service.create_experiment(
        store, "disjoint_c", parents=["ancestor"], overrides={"new_c": [1, 2]}
    )
    disjoint = service.create_experiment(
        store, "disjoint", parents=["disjoint_b", "disjoint_c"]
    )
    assert disjoint["config"]["new_b"] == 1
    assert disjoint["config"]["new_c"] == [1, 2]

    service.create_experiment(store, "other_root", overrides={"resolution": 256})
    with pytest.raises(ValueError, match="Inheritance conflict"):
        service.create_experiment(
            store, "ambiguous", parents=["ancestor", "other_root"]
        )
    resolved = service.create_experiment(
        store,
        "ambiguous_ok",
        parents=["ancestor", "other_root"],
        overrides={"resolution": 768},
    )
    assert resolved["config"]["resolution"] == 768


def test_default_stats_exclude_failed_and_running_runs(env):
    _, store = env
    service.create_experiment(store, "metrics_exp")
    completed = service.create_run(store, "metrics_exp")
    service.add_result(store, completed["id"], {"score": 10.0})
    service.update_run(store, completed["id"], status="completed", exit_code=0)

    failed = service.create_run(store, "metrics_exp")
    service.add_result(store, failed["id"], {"score": 1000.0})
    service.update_run(store, failed["id"], status="failed", exit_code=1)

    running = service.create_run(store, "metrics_exp")
    service.add_result(store, running["id"], {"score": 500.0})

    disputed = service.create_run(store, "metrics_exp")
    service.add_result(store, disputed["id"], {"score": 200.0})
    service.update_run(store, disputed["id"], status="completed", exit_code=0)
    service.update_assessment(store, disputed["id"], "disputed", "suspicious")

    board = stats.leaderboard(store, metric="score")
    assert len(board) == 1
    assert board[0]["mean"] == 10.0
    assert board[0]["count"] == 1
    assert board[0]["result_count"] == 1
    assert board[0]["run_count"] == 1
    comparison = stats.compare_experiments(store, ["metrics_exp"], ["score"])
    assert comparison["metrics_exp"]["metrics"]["score"]["mean"] == 10.0
    assert comparison["metrics_exp"]["metrics"]["score"]["count"] == 1

    valid_only = stats.leaderboard(store, metric="score", include_invalid=True)
    assert valid_only[0]["mean"] == 105.0
    assert valid_only[0]["count"] == 2
    incomplete_only = stats.leaderboard(store, metric="score", include_incomplete=True)
    assert incomplete_only[0]["count"] == 3
    everything = stats.leaderboard(
        store, metric="score", include_invalid=True, include_incomplete=True
    )
    assert everything[0]["count"] == 4
    explicit = stats.leaderboard(
        store, metric="score", statuses=["failed", "running"]
    )
    assert explicit[0]["mean"] == 750.0
    assert len(service.get_results(store, "metrics_exp")) == 4


def test_leaderboard_groups_mixed_games_and_reports_coverage(env):
    _, store = env
    service.create_experiment(store, "agent_a")
    service.create_experiment(store, "agent_b")
    run_a = service.create_run(store, "agent_a")
    for game, score in [
        ("Asteroid", 12000),
        ("Platformer", 100),
        ("Puzzle", 100),
        ("Strategy", 100),
    ]:
        service.add_result(store, run_a["id"], {"score": score}, game=game)
    service.update_run(store, run_a["id"], status="completed", exit_code=0)
    run_b = service.create_run(store, "agent_b")
    for game, score in [("Asteroid", 15000), ("Platformer", 20), ("Strategy", 20)]:
        service.add_result(store, run_b["id"], {"score": score}, game=game)
    service.update_run(store, run_b["id"], status="completed", exit_code=0)

    board = stats.leaderboard(store, metric="score")
    assert len(board) == 7
    by_key = {(row["experiment_id"], row["game"]): row for row in board}
    assert by_key[("agent_b", "Asteroid")]["mean"] == 15000
    assert by_key[("agent_a", "Asteroid")]["mean"] == 12000
    assert by_key[("agent_a", "Platformer")]["mean"] == 100
    assert by_key[("agent_b", "Platformer")]["mean"] == 20
    assert by_key[("agent_a", "Puzzle")]["mean"] == 100
    assert ("agent_b", "Puzzle") not in by_key
    assert by_key[("agent_a", "Strategy")]["mean"] == 100
    assert by_key[("agent_b", "Strategy")]["mean"] == 20

    comparison = stats.compare_experiments(store, ["agent_a", "agent_b"], ["score"])
    puzzle_id = stats._group_id((None, None, "Puzzle"))
    assert comparison["agent_b"]["coverage"]["complete"] is False
    assert puzzle_id in comparison["agent_b"]["coverage"]["groups_missing"]
    assert comparison["agent_b"]["groups"][puzzle_id]["metrics"]["score"] is None
    assert comparison["agent_a"]["coverage"]["complete"] is True
    asteroid_id = stats._group_id((None, None, "Asteroid"))
    assert comparison["agent_b"]["groups"][asteroid_id]["metrics"]["score"]["mean"] == 15000

    asteroid_board = stats.leaderboard(store, metric="score", game="Asteroid")
    assert [row["experiment_id"] for row in asteroid_board] == ["agent_b", "agent_a"]
    assert all(row["game"] == "Asteroid" for row in asteroid_board)
    single = stats.compare_experiments(
        store, ["agent_a", "agent_b"], ["score"], game="Asteroid"
    )
    assert single["agent_b"]["metrics"]["score"]["mean"] == 15000
    pooled = stats.leaderboard(store, metric="score", aggregation="mean")
    assert len(pooled) == 2


def test_memory_context_reserves_tasks_and_respects_budget(env):
    settings, store = env
    run = _completed_run(store, "mem_exp", {"score": 1.0})
    assert run["id"]
    knowledge_dir = settings.memory_dir / "knowledge"
    knowledge_dir.mkdir(parents=True, exist_ok=True)
    (knowledge_dir / "aaa_huge.md").write_text("x" * 20000, encoding="utf-8")
    memory.write_memory(settings, "RESEARCH_STATE.md", "# State\n\nshort\n")
    memory.write_memory(settings, "experiments/mem_exp.md", "# Journal\n\nexperiment notes\n")
    memory.add_task(settings, "pending experiment task", experiment_id="mem_exp")

    context = memory.get_research_context(
        settings, experiment_id="mem_exp", max_chars=500
    )
    assert len(context) <= 500
    assert "pending experiment task" in context
    assert "experiment notes" in context

    tiny = memory.get_research_context(
        settings, experiment_id="mem_exp", max_chars=120
    )
    assert len(tiny) <= 120
    assert "pending experiment task" in tiny
