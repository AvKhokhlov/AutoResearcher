import json
import shutil
import sys
import textwrap
import time
from pathlib import Path

import pytest

from autoresearch import artifacts, runner, service, stats

pytestmark = pytest.mark.integration


def _copy_repo(tmp_path: Path, script: Path) -> Path:
    repo = tmp_path / "target_repo"
    repo.mkdir()
    shutil.copyfile(script, repo / script.name)
    return repo


def _write_script(repo: Path, name: str, content: str) -> Path:
    path = repo / name
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    return path


def _wait_terminal(store, run_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = runner.get_run_status(store, run_id)
        if status["status"] in service.TERMINAL_RUN_STATUSES:
            return status
        time.sleep(0.05)
    raise AssertionError(f"run did not finish: {runner.get_run_status(store, run_id)}")


def test_tracked_runner_completes_fixture_and_collects_evidence(
    store, db_settings, dummy_experiment_script, tmp_path
):
    experiment = service.create_experiment(
        store,
        "runner_ok",
        overrides={"prompt": "B", "model": {"name": "M"}},
    )
    repo = _copy_repo(tmp_path, dummy_experiment_script)
    result = runner.launch_run(
        store,
        "runner_ok",
        repo_root=repo,
        command=[
            "{python}",
            "dummy_experiment.py",
            "--seed",
            "{seed}",
            "--config",
            "{config}",
            "--out-dir",
            "{out_dir}",
        ],
        seed=2,
        request_id="runner_ok_seed_2",
        wait=True,
    )
    assert result["run_id"]
    assert result["status"] == "completed"
    assert result["exit_code"] == 0
    assert result["source_digest"]
    assert result["config_hash"] == experiment["config_hash"]
    assert result["metadata"]["metrics_status"] == "ok"
    assert result["metadata"]["evaluation_complete"] is True
    assert len(result["results"]) == 1
    assert result["results"][0]["metrics"]["score"] == 22
    assert result["results"][0].get("dataset") is None
    roles = {item["role"] for item in result["artifacts"]}
    assert {"code", "config", "stdout", "stderr", "metrics"} <= roles
    logs = runner.get_run_logs(store, result["run_id"])
    assert logs["stdout_path"].endswith("stdout.log")
    config_file = Path(result["metadata"]["config_path"])
    assert json.loads(config_file.read_text(encoding="utf-8")) == {
        "prompt": "B",
        "model": {"name": "M"},
    }


def test_tracked_runner_failure_is_preserved_and_excluded(
    store, dummy_experiment_script, tmp_path
):
    service.create_experiment(
        store, "runner_fail", overrides={"prompt": "B", "model": {"name": "M"}}
    )
    repo = _copy_repo(tmp_path, dummy_experiment_script)
    result = runner.launch_run(
        store,
        "runner_fail",
        repo_root=repo,
        command=[
            "{python}",
            "dummy_experiment.py",
            "--seed",
            "{seed}",
            "--config",
            "{config}",
            "--out-dir",
            "{out_dir}",
            "--fail",
        ],
        seed=2,
        wait=True,
    )
    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert result["results"][0]["metrics"]["score"] == 999
    assert stats.leaderboard(store, metric="score") == []
    diagnostic = stats.leaderboard(
        store, metric="score", include_incomplete=True
    )
    assert diagnostic[0]["experiment_id"] == "runner_fail"
    logs = runner.get_run_logs(store, result["run_id"])
    assert "simulated failure" in logs["stderr"]
    roles = {item["role"] for item in result["artifacts"]}
    assert "metrics" in roles


def test_preset_runner_and_staged_source_isolation(store, db_settings, tmp_path):
    service.create_experiment(
        store, "runner_stage", overrides={"prompt": "A", "model": {"name": "M"}}
    )
    repo = tmp_path / "stage_repo"
    repo.mkdir()
    _write_script(
        repo,
        "helper.py",
        """
        VALUE = 1
        """,
    )
    _write_script(
        repo,
        "evaluate.py",
        """
        import argparse
        import json
        from pathlib import Path
        import helper

        parser = argparse.ArgumentParser()
        parser.add_argument("--config")
        parser.add_argument("--seed", type=int)
        parser.add_argument("--out-dir")
        args = parser.parse_args()
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        config = json.loads(Path(args.config).read_text())
        (out / "metrics.json").write_text(
            json.dumps({"score": helper.VALUE + args.seed + len(config["prompt"])}),
            encoding="utf-8",
        )
        """,
    )
    preset_dir = db_settings.profiles_dir / "harnesses"
    preset_dir.mkdir(parents=True, exist_ok=True)
    preset_path = preset_dir / "stage.json"
    preset_path.write_text(
        json.dumps(
            {
                "id": "stage",
                "repo_root": str(repo),
                "python": sys.executable,
                "entry": "evaluate.py",
                "args": [
                    "--config",
                    "{config}",
                    "--seed",
                    "{seed}",
                    "--out-dir",
                    "{out_dir}",
                ],
                "metrics_file": "{out_dir}/metrics.json",
            }
        ),
        encoding="utf-8",
    )
    first = runner.launch_run(
        store, "runner_stage", preset="stage", seed=1, wait=False
    )
    assert first["status"] in {"pending", "running"}
    (repo / "helper.py").write_text("VALUE = 100\n", encoding="utf-8")
    first_done = _wait_terminal(store, first["run_id"])
    assert first_done["status"] == "completed"
    assert first_done["results"][0]["metrics"]["score"] == 3
    second = runner.launch_run(
        store, "runner_stage", preset="stage", seed=1, wait=True
    )
    assert second["results"][0]["metrics"]["score"] == 102
    assert second["source_digest"] != first_done["source_digest"]
    presets = runner.list_presets(db_settings)
    assert presets and presets[0]["id"] == "stage"


def test_request_id_retry_is_idempotent_and_measurements_deduplicate(
    store, tmp_path
):
    service.create_experiment(
        store, "runner_idem", overrides={"prompt": "A", "model": {"name": "M"}}
    )
    repo = tmp_path / "idem_repo"
    repo.mkdir()
    _write_script(
        repo,
        "evaluate.py",
        """
        import argparse
        import json
        import time
        from pathlib import Path

        parser = argparse.ArgumentParser()
        parser.add_argument("--seed", type=int)
        parser.add_argument("--out-dir")
        args = parser.parse_args()
        time.sleep(0.3)
        out = Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "metrics.json").write_text(
            json.dumps(
                {
                    "records": [
                        {"measurement_id": "g1", "game": "g1", "metrics": {"score": 10}},
                        {"measurement_id": "g2", "game": "g2", "metrics": {"score": 20}},
                    ]
                }
            ),
            encoding="utf-8",
        )
        """,
    )
    first = runner.launch_run(
        store,
        "runner_idem",
        repo_root=repo,
        command=["{python}", "evaluate.py", "--seed", "{seed}", "--out-dir", "{out_dir}"],
        seed=5,
        request_id="retry_me",
        wait=False,
    )
    retry = runner.launch_run(
        store,
        "runner_idem",
        repo_root=repo,
        command=["{python}", "evaluate.py", "--seed", "{seed}", "--out-dir", "{out_dir}"],
        seed=5,
        request_id="retry_me",
        wait=False,
    )
    assert first["run_id"] == retry["run_id"]
    assert retry["created"] is False
    done = _wait_terminal(store, first["run_id"])
    assert done["status"] == "completed"
    assert sorted(item["metrics"]["score"] for item in done["results"]) == [10, 20]
    manifests = store.read(
        "MATCH (r:Run {project: $project}) RETURN count(r) AS count",
        project=store.settings.project,
    )
    assert manifests == [{"count": 1}]
    replay = runner.reconcile_run(store, first["run_id"])
    assert len(replay["results"]) == 2
    assert sorted(item["metrics"]["score"] for item in replay["results"]) == [10, 20]


def test_invalid_executable_and_malformed_or_missing_metrics(store, tmp_path):
    service.create_experiment(store, "runner_errors", overrides={"prompt": "A"})
    repo = tmp_path / "error_repo"
    repo.mkdir()
    _write_script(repo, "ok.py", "print('ok')\n")
    invalid = runner.launch_run(
        store,
        "runner_errors",
        repo_root=repo,
        command=["/definitely/missing/executable"],
        seed=1,
        wait=True,
    )
    assert invalid["status"] == "failed"
    assert invalid["metadata"]["error"].startswith("spawn error")
    logs = runner.get_run_logs(store, invalid["run_id"])
    assert "spawn error" in logs["stderr"]

    malformed_script = _write_script(
        repo,
        "malformed.py",
        """
        import sys
        from pathlib import Path
        out = Path(sys.argv[1])
        out.mkdir(parents=True, exist_ok=True)
        (out / "metrics.json").write_text("not json", encoding="utf-8")
        """,
    )
    assert malformed_script.exists()
    malformed = runner.launch_run(
        store,
        "runner_errors",
        repo_root=repo,
        command=["{python}", "malformed.py", "{out_dir}"],
        seed=1,
        wait=True,
    )
    assert malformed["status"] == "completed"
    assert malformed["exit_code"] == 0
    assert malformed["metadata"]["metrics_status"] == "malformed"
    assert malformed["metadata"]["evaluation_complete"] is False
    assert malformed["results"] == []

    missing = runner.launch_run(
        store,
        "runner_errors",
        repo_root=repo,
        command=["{python}", "ok.py"],
        seed=1,
        wait=True,
    )
    assert missing["status"] == "completed"
    assert missing["metadata"]["metrics_status"] == "missing"
    assert missing["metadata"]["evaluation_complete"] is False
    assert missing["results"] == []


def test_reconnect_status_and_cancellation(store, tmp_path):
    service.create_experiment(store, "runner_cancel", overrides={"prompt": "A"})
    repo = tmp_path / "cancel_repo"
    repo.mkdir()
    _write_script(
        repo,
        "sleepy.py",
        """
        import time
        time.sleep(30)
        """,
    )
    launched = runner.launch_run(
        store,
        "runner_cancel",
        repo_root=repo,
        command=["{python}", "sleepy.py"],
        seed=1,
        wait=False,
    )
    running = None
    deadline = time.time() + 10
    while time.time() < deadline:
        status = runner.get_run_status(store, launched["run_id"])
        if status["status"] == "running" and status.get("runtime", {}).get("target_pid"):
            running = status
            break
        time.sleep(0.05)
    assert running is not None
    stopped = runner.stop_run(store, launched["run_id"])
    assert stopped["status"] == "interrupted"
    assert stopped["metadata"]["termination_reason"] in {"cancelled", "timeout"}
    assert runner.get_run_status(store, launched["run_id"])["status"] == "interrupted"


def test_best_experiment_export_code_and_specific_target_selection(store, tmp_path):
    tree_a = tmp_path / "tree_a"
    tree_b = tmp_path / "tree_b"
    tree_a.mkdir()
    tree_b.mkdir()
    (tree_a / "controller.py").write_text("VERSION = 'a'\n", encoding="utf-8")
    (tree_b / "controller.py").write_text("VERSION = 'b'\n", encoding="utf-8")
    (tree_b / "extra.py").write_text("VALUE = 1\n", encoding="utf-8")
    service.create_experiment(store, "exp_a", overrides={"prompt": "A"})
    service.create_experiment(store, "exp_b", overrides={"prompt": "B"})
    run_a = service.create_run(store, "exp_a", seed=1)
    run_b = service.create_run(store, "exp_b", seed=1)
    artifacts.snapshot_code(store, run_a["id"], tree_a)
    artifacts.snapshot_code(store, run_b["id"], tree_b)
    service.add_result(store, run_a["id"], {"score": 10})
    service.add_result(store, run_b["id"], {"score": 20})
    service.update_run(store, run_a["id"], status="completed", exit_code=0)
    service.update_run(store, run_b["id"], status="completed", exit_code=0)

    best = runner.best_experiment(store, metric="score")
    assert best["found"] is True
    assert best["experiment_id"] == "exp_b"
    assert best["best_run"]["id"] == run_b["id"]
    exported_best = runner.export_code(
        store, experiment_id="exp_b", destination=tmp_path / "export_best"
    )
    assert (Path(exported_best["destination"]) / "controller.py").read_text(
        encoding="utf-8"
    ) == "VERSION = 'b'\n"

    exported_specific = runner.export_code(
        store, experiment_id="exp_a", destination=tmp_path / "export_a"
    )
    assert (Path(exported_specific["destination"]) / "controller.py").read_text(
        encoding="utf-8"
    ) == "VERSION = 'a'\n"
    exported_run = runner.export_code(
        store, run_id=run_a["id"], destination=tmp_path / "export_run_a"
    )
    assert exported_run["run_id"] == run_a["id"]

    diff = runner.compare_source(store, experiment_id_a="exp_a", experiment_id_b="exp_b")
    assert "extra.py" in diff["added"]
    assert "controller.py" in {item["path"] for item in diff["changed"]}
