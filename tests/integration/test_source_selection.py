import textwrap
from pathlib import Path

import pytest

from autoresearch import artifacts, runner, service, stats, workspace

pytestmark = pytest.mark.integration


def _make_code_tree(tmp_path: Path, name: str, value: int) -> Path:
    tree = tmp_path / name
    tree.mkdir()
    (tree / "controller.py").write_text(f"VALUE = {value}\n", encoding="utf-8")
    return tree


def _add_run(
    store,
    tmp_path,
    experiment_id: str,
    *,
    run_id: str,
    score: float | None,
    value: int,
    game: str = "g1",
    status: str = "completed",
    assessment: str | None = None,
    metadata: dict | None = None,
    seed: int | None = 1,
):
    run = service.create_run(
        store,
        experiment_id,
        seed=seed,
        run_id=run_id,
        status="running",
        metadata=metadata,
    )
    tree = _make_code_tree(tmp_path, f"tree_{run_id}", value)
    artifact = artifacts.snapshot_code(store, run["id"], tree)
    service.update_run(
        store, run["id"], source_digest=artifact["sha256"], git_commit="abc"
    )
    if score is not None:
        service.add_result(
            store,
            run["id"],
            {"score": score},
            game=game,
            measurement_id=f"{run_id}-{game}",
        )
    service.update_run(
        store,
        run["id"],
        status=status,
        exit_code=0 if status == "completed" else 1,
    )
    if assessment:
        service.update_assessment(store, run["id"], assessment, "test")
    return service.get_run(store, run["id"])


def test_best_experiment_uses_eligible_measurement_run_and_source(store, tmp_path):
    service.create_experiment(store, "elig_exp", overrides={"prompt": "A"})
    good = _add_run(
        store, tmp_path, "elig_exp", run_id="run_good", score=42, value=42
    )
    bad = _add_run(
        store,
        tmp_path,
        "elig_exp",
        run_id="run_invalid",
        score=99,
        value=99,
        assessment="invalid",
    )
    board = stats.leaderboard(store, metric="score")
    assert board[0]["mean"] == 42
    assert board[0]["count"] == 1
    best = runner.best_experiment(store, metric="score")
    assert best["found"] is True
    assert best["experiment_id"] == "elig_exp"
    assert best["score"] == 42
    assert best["source_run_id"] == good["id"]
    assert best["source_digest"] == good["source_digest"]
    assert best["best_run"]["id"] == good["id"]
    assert bad["source_digest"] != best["source_digest"]
    checkout = workspace.checkout_experiment(store, experiment_id="elig_exp")
    assert checkout["source_run_id"] == good["id"]

    disputed = _add_run(
        store,
        tmp_path,
        "elig_exp",
        run_id="run_disputed",
        score=500,
        value=500,
        assessment="disputed",
    )
    missing_metric = _add_run(
        store,
        tmp_path,
        "elig_exp",
        run_id="run_missing_metric",
        score=None,
        value=7,
    )
    failed = _add_run(
        store,
        tmp_path,
        "elig_exp",
        run_id="run_failed",
        score=1000,
        value=1000,
        status="failed",
    )
    incomplete = _add_run(
        store,
        tmp_path,
        "elig_exp",
        run_id="run_incomplete",
        score=2000,
        value=2000,
        metadata={"tracked_launch": True, "evaluation_complete": False},
    )
    wrong_game = _add_run(
        store,
        tmp_path,
        "elig_exp",
        run_id="run_wrong_game",
        score=3000,
        value=3000,
        game="g2",
    )
    board = stats.leaderboard(store, metric="score", game="g1")
    assert board[0]["mean"] == 42
    best = runner.best_experiment(store, metric="score", game="g1")
    assert best["source_run_id"] == good["id"]
    assert best["source_digest"] == good["source_digest"]
    assert best["score"] == 42
    assert best["source_run_id"] == good["id"]
    for other in (
        disputed["id"],
        missing_metric["id"],
        failed["id"],
        incomplete["id"],
        wrong_game["id"],
    ):
        assert best["source_run_id"] != other


def test_multiple_eligible_source_digests_require_selection(store, tmp_path):
    service.create_experiment(store, "multi_exp", overrides={"prompt": "A"})
    first = _add_run(
        store, tmp_path, "multi_exp", run_id="run_a", score=42, value=1
    )
    second = _add_run(
        store, tmp_path, "multi_exp", run_id="run_b", score=43, value=2
    )
    best = runner.best_experiment(store, metric="score")
    assert best["score"] == 42.5
    assert best["source_selection_required"] is True
    assert best["source_run_id"] is None
    assert best["source_digest"] is None
    assert best["best_run"] is None
    assert set(best["candidate_digests"]) == {
        first["source_digest"],
        second["source_digest"],
    }
    checkout = workspace.checkout_experiment(store, experiment_id="multi_exp")
    assert checkout["source_selection_required"] is True
    assert len(checkout["candidate_runs"]) == 2
    explicit = workspace.checkout_experiment(store, run_id=second["id"])
    assert explicit["source_run_id"] == second["id"]
    assert explicit["base_digest"] == second["source_digest"]


def test_reused_request_id_with_different_seed_is_rejected(store, tmp_path):
    service.create_experiment(
        store, "req_exp", overrides={"prompt": "A", "model": {"name": "M"}}
    )
    repo = tmp_path / "req_repo"
    repo.mkdir()
    (repo / "evaluate.py").write_text(
        textwrap.dedent(
            """
            import argparse
            import json
            from pathlib import Path

            parser = argparse.ArgumentParser()
            parser.add_argument("--seed", type=int)
            parser.add_argument("--out-dir")
            args = parser.parse_args()
            out = Path(args.out_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "metrics.json").write_text(
                json.dumps({"score": args.seed}), encoding="utf-8"
            )
            """
        ),
        encoding="utf-8",
    )
    first = runner.launch_run(
        store,
        "req_exp",
        repo_root=repo,
        command=["{python}", "evaluate.py", "--seed", "{seed}", "--out-dir", "{out_dir}"],
        seed=1,
        request_id="fixed_request",
        wait=True,
    )
    retry = runner.launch_run(
        store,
        "req_exp",
        repo_root=repo,
        command=["{python}", "evaluate.py", "--seed", "{seed}", "--out-dir", "{out_dir}"],
        seed=1,
        request_id="fixed_request",
        wait=True,
    )
    assert retry["created"] is False
    assert retry["run_id"] == first["run_id"]
    with pytest.raises(ValueError, match="different launch parameters"):
        runner.launch_run(
            store,
            "req_exp",
            repo_root=repo,
            command=["{python}", "evaluate.py", "--seed", "{seed}", "--out-dir", "{out_dir}"],
            seed=2,
            request_id="fixed_request",
            wait=False,
        )


def test_duplicate_measurement_and_conflicting_payload(store, tmp_path):
    service.create_experiment(store, "measure_exp")
    run = service.create_run(store, "measure_exp", seed=1)
    service.add_result(store, run["id"], {"score": 1}, measurement_id="m1")
    service.add_result(store, run["id"], {"score": 1}, measurement_id="m1")
    assert len(service.get_run(store, run["id"])["results"]) == 1
    with pytest.raises(ValueError, match="Conflicting payload"):
        service.add_result(store, run["id"], {"score": 2}, measurement_id="m1")
    with pytest.raises(ValueError, match="non-finite"):
        service.add_result(store, run["id"], {"score": float("nan")})
    with pytest.raises(ValueError, match="non-finite"):
        service.add_result(store, run["id"], {"score": float("inf")})


def test_tracked_runner_empty_records_and_duplicate_ids_are_incomplete(store, tmp_path):
    import textwrap

    service.create_experiment(store, "bad_metric_exp", overrides={"prompt": "A"})
    repo = tmp_path / "bad_metrics_repo"
    repo.mkdir()
    (repo / "empty.py").write_text(
        textwrap.dedent(
            """
            import json
            import sys
            from pathlib import Path
            out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
            (out / "metrics.json").write_text(json.dumps({"records": []}))
            """
        ),
        encoding="utf-8",
    )
    empty = runner.launch_run(
        store,
        "bad_metric_exp",
        repo_root=repo,
        command=["{python}", "empty.py", "{out_dir}"],
        seed=1,
        wait=True,
    )
    assert empty["status"] == "completed"
    assert empty["metadata"]["metrics_status"] == "malformed"
    assert empty["metadata"]["evaluation_complete"] is False
    assert stats.leaderboard(store, metric="score") == []

    (repo / "dupe.py").write_text(
        textwrap.dedent(
            """
            import json
            import sys
            from pathlib import Path
            out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
            (out / "metrics.json").write_text(json.dumps({"records": [
                {"measurement_id": "same", "metrics": {"score": 10}},
                {"measurement_id": "same", "metrics": {"score": 20}}
            ]}))
            """
        ),
        encoding="utf-8",
    )
    duplicate = runner.launch_run(
        store,
        "bad_metric_exp",
        repo_root=repo,
        command=["{python}", "dupe.py", "{out_dir}"],
        seed=1,
        wait=True,
    )
    assert duplicate["status"] == "completed"
    assert duplicate["metadata"]["metrics_status"] == "malformed"
    assert duplicate["metadata"]["evaluation_complete"] is False
    assert duplicate["results"] == []
