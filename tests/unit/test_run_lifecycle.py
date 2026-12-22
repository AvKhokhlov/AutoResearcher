from pathlib import Path

import pytest

from autoresearch import artifacts, service, stats


def test_run_01_normal_execution_records_state_metrics_and_artifacts(store, tmp_path):
    service.create_experiment(store, "run_normal", overrides={"prompt": "A"})
    command = ["python", "toy.py", "--seed", "42"]
    run = service.create_run(
        store,
        "run_normal",
        command=command,
        seed=42,
        git_commit="abc123",
        hardware={"cpu": 4},
        metadata={"note": "normal"},
        started_at="2026-01-01T00:00:00Z",
    )
    result = service.add_result(
        store,
        run["id"],
        {"score": 12.5, "latency": 2.0},
        dataset="toy",
        split="test",
        game="g1",
    )
    log_file = tmp_path / "run.log"
    log_file.write_text("completed\n", encoding="utf-8")
    artifacts.attach_artifact(
        store, run["id"], log_file, role="log", logical_path="run.log"
    )
    finished_at = "2026-01-01T00:00:05Z"
    service.update_run(
        store, run["id"], status="completed", exit_code=0, finished_at=finished_at
    )
    stored = service.get_run(store, run["id"])
    assert stored["status"] == "completed"
    assert stored["exit_code"] == 0
    assert stored["command"] == command
    assert stored["seed"] == 42
    assert stored["git_commit"] == "abc123"
    assert stored["hardware"] == {"cpu": 4}
    assert stored["metadata"] == {"note": "normal"}
    assert stored["started_at"] == "2026-01-01T00:00:00Z"
    assert stored["finished_at"] == finished_at
    assert stored["assessment"] == "unverified"
    assert len(stored["results"]) == 1
    assert stored["results"][0]["id"] == result["id"]
    assert stored["results"][0]["metrics"] == {"score": 12.5, "latency": 2.0}
    assert stored["results"][0]["dataset"] == "toy"
    assert stored["results"][0]["split"] == "test"
    assert stored["results"][0]["game"] == "g1"
    logs = [item for item in stored["artifacts"] if item["role"] == "log"]
    assert len(logs) == 1
    assert logs[0]["logical_path"] == "run.log"
    assert (tmp_path / "run.log").read_text(encoding="utf-8") == "completed\n"
    assert stats.leaderboard(store, metric="score")[0]["mean"] == 12.5


def test_run_02_nonzero_exit_records_failure_and_diagnostics(store, tmp_path):
    service.create_experiment(store, "run_failed", overrides={"prompt": "A"})
    run = service.create_run(store, "run_failed", seed=1, command=["toy", "--fail"])
    log_file = tmp_path / "failure.log"
    log_file.write_text("Traceback: simulated error\n", encoding="utf-8")
    artifacts.attach_artifact(
        store, run["id"], log_file, role="stderr", logical_path="failure.log"
    )
    service.update_run(
        store,
        run["id"],
        status="failed",
        exit_code=2,
        finished_at="2026-01-01T00:00:02Z",
    )
    stored = service.get_run(store, run["id"])
    assert stored["status"] == "failed"
    assert stored["exit_code"] == 2
    assert stored["finished_at"] == "2026-01-01T00:00:02Z"
    assert stored["results"] == []
    logs = [item for item in stored["artifacts"] if item["role"] == "stderr"]
    assert len(logs) == 1
    assert Path(logs[0]["abs_path"]).read_text(encoding="utf-8") == (
        "Traceback: simulated error\n"
    )


def test_run_04_completed_run_cannot_be_mutated(store):
    service.create_experiment(store, "run_frozen", overrides={"prompt": "A"})
    run = service.create_run(
        store, "run_frozen", seed=5, command=["toy"], metadata={"k": "v"}
    )
    service.add_result(store, run["id"], {"score": 10.0})
    service.update_run(
        store, run["id"], status="completed", exit_code=0, finished_at="2026-01-01T00:00:01Z"
    )
    before = service.get_run(store, run["id"])
    fields = [
        "status",
        "exit_code",
        "started_at",
        "finished_at",
        "command",
        "seed",
        "git_commit",
        "hardware",
        "metadata",
        "results",
        "artifacts",
    ]
    for changes in [
        {"status": "running"},
        {"exit_code": 1},
        {"metadata": {"k": "changed"}},
        {"command": ["other"]},
        {"status": "completed", "exit_code": 1},
    ]:
        with pytest.raises(ValueError):
            service.update_run(store, run["id"], **changes)
        after = service.get_run(store, run["id"])
        assert {field: after.get(field) for field in fields} == {
            field: before.get(field) for field in fields
        }
    service.update_assessment(store, run["id"], "disputed", "checking")
    updated = service.get_run(store, run["id"])
    assert updated["assessment"] == "disputed"
    assert updated["assessment_history"][-1]["reason"] == "checking"
    assert {field: updated.get(field) for field in fields} == {
        field: before.get(field) for field in fields
    }


def test_run_05_interrupted_state_is_terminal_non_success(store):
    service.create_experiment(store, "run_interrupted", overrides={"prompt": "A"})
    run = service.create_run(store, "run_interrupted", seed=3, command=["toy"])
    service.update_run(store, run["id"], status="interrupted", exit_code=130)
    stored = service.get_run(store, run["id"])
    assert stored["status"] == "interrupted"
    assert stored["exit_code"] == 130
    assert stored["finished_at"]
    with pytest.raises(ValueError):
        service.update_run(store, run["id"], status="completed", exit_code=0)
    assert service.get_run(store, run["id"])["status"] == "interrupted"


def test_run_06_retry_after_failure_keeps_both_runs(store):
    service.create_experiment(store, "run_retry", overrides={"prompt": "A"})
    failed = service.create_run(store, "run_retry", seed=11, command=["toy"])
    service.update_run(store, failed["id"], status="failed", exit_code=1)
    retried = service.create_run(store, "run_retry", seed=11, command=["toy"])
    assert retried["id"] != failed["id"]
    service.add_result(store, retried["id"], {"score": 7.0})
    service.update_run(store, retried["id"], status="completed", exit_code=0)
    runs = {run["id"]: run for run in service.list_runs(store, "run_retry")}
    assert runs[failed["id"]]["status"] == "failed"
    assert runs[failed["id"]]["exit_code"] == 1
    assert runs[retried["id"]]["status"] == "completed"
    assert service.get_run(store, failed["id"])["results"] == []
    assert [result["run_id"] for result in service.get_results(store, "run_retry")] == [
        retried["id"]
    ]
    board = stats.leaderboard(store, metric="score")
    assert len(board) == 1
    assert board[0]["mean"] == 7.0


def test_run_07_missing_or_malformed_metrics_are_not_invented(store):
    service.create_experiment(store, "run_metrics", overrides={"prompt": "A"})
    run = service.create_run(store, "run_metrics", seed=1, command=["toy"])
    service.update_run(store, run["id"], status="completed", exit_code=0)
    assert service.get_run(store, run["id"])["results"] == []
    assert service.get_results(store, "run_metrics") == []
    assert stats.leaderboard(store, metric="score") == []
    with pytest.raises(ValueError, match="non-empty mapping"):
        service.add_result(store, run["id"], {})
    with pytest.raises(ValueError, match="non-empty mapping"):
        service.add_result(store, run["id"], ["score", 1])
    service.add_result(store, run["id"], {"score": None, "text": "not numeric"})
    assert stats.leaderboard(store, metric="score") == []
    assert stats.leaderboard(store, metric="text") == []
    result = service.get_run(store, run["id"])["results"][0]
    assert result["metrics"] == {"score": None, "text": "not numeric"}
