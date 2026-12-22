import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from autoresearch import artifacts, service, stats
from autoresearch.db import Store

pytestmark = pytest.mark.e2e


def run_fixture(script: Path, config_path: Path, out_dir: Path, seed: int, fail: bool):
    command = [
        sys.executable,
        str(script),
        "--seed",
        str(seed),
        "--config",
        str(config_path),
        "--out-dir",
        str(out_dir),
    ]
    if fail:
        command.append("--fail")
    process = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return command, process


def test_e2e_research_workflow(db_settings, dummy_experiment_script, tmp_path: Path):
    settings = db_settings
    store = Store(settings)
    store.init_schema()
    reopened = None
    try:
        e0 = service.create_experiment(
            store,
            "e2e_e0",
            name="Baseline",
            hypothesis="baseline prompt A with model M",
            overrides={
                "prompt": "A",
                "model": {"name": "M"},
                "inference": {"temperature": 0.3},
                "dataset": "toy",
            },
        )
        e1 = service.create_experiment(
            store,
            "e2e_e1",
            name="Prompt B",
            hypothesis="prompt B changes behavior",
            parents=["e2e_e0"],
            overrides={"prompt": "B"},
        )
        e2 = service.create_experiment(
            store,
            "e2e_e2",
            name="Model N",
            hypothesis="model N changes behavior",
            parents=["e2e_e0"],
            overrides={"model": {"name": "N"}},
        )
        assert e0["config"] == {
            "prompt": "A",
            "model": {"name": "M"},
            "inference": {"temperature": 0.3},
            "dataset": "toy",
        }
        assert e1["config"] == {
            "prompt": "B",
            "model": {"name": "M"},
            "inference": {"temperature": 0.3},
            "dataset": "toy",
        }
        assert e2["config"] == {
            "prompt": "A",
            "model": {"name": "N"},
            "inference": {"temperature": 0.3},
            "dataset": "toy",
        }
        config_paths = {}
        for experiment in (e0, e1, e2):
            path = tmp_path / f"config_{experiment['id']}.json"
            path.write_text(
                json.dumps(experiment["config"], sort_keys=True), encoding="utf-8"
            )
            config_paths[experiment["id"]] = path

        run_plan = [
            ("e2e_e0", 1, False),
            ("e2e_e0", 2, False),
            ("e2e_e1", 1, False),
            ("e2e_e1", 2, False),
            ("e2e_e2", 1, False),
            ("e2e_e2", 2, True),
        ]
        run_records = {}
        for index, (experiment_id, seed, should_fail) in enumerate(run_plan):
            out_dir = tmp_path / f"run_{index}"
            command, process = run_fixture(
                dummy_experiment_script,
                config_paths[experiment_id],
                out_dir,
                seed,
                should_fail,
            )
            run = service.create_run(
                store,
                experiment_id,
                command=command,
                seed=seed,
                started_at=f"2026-01-01T00:00:{index:02d}Z",
                metadata={"workflow": "e2e", "planned_failure": should_fail},
            )
            terminal_status = "completed" if process.returncode == 0 else "failed"
            service.update_run(
                store,
                run["id"],
                status=terminal_status,
                exit_code=process.returncode,
                finished_at=f"2026-01-01T00:01:{index:02d}Z",
                metadata={
                    "workflow": "e2e",
                    "planned_failure": should_fail,
                    "stderr": process.stderr.strip(),
                },
            )
            metrics = json.loads(
                (out_dir / "metrics.json").read_text(encoding="utf-8")
            )
            service.add_result(
                store,
                run["id"],
                metrics,
                dataset="toy",
                split="test",
                game="g1",
            )
            artifacts.attach_artifact(
                store,
                run["id"],
                out_dir / "artifact.txt",
                role="output",
                logical_path="output/artifact.txt",
            )
            artifacts.attach_artifact(
                store,
                run["id"],
                out_dir / "run.log",
                role="log",
                logical_path="run.log",
            )
            artifacts.attach_artifact(
                store,
                run["id"],
                out_dir / "metrics.json",
                role="metrics",
                logical_path="metrics.json",
            )
            run_records[(experiment_id, seed)] = {
                "run_id": run["id"],
                "returncode": process.returncode,
                "metrics": metrics,
            }

        snapshot_tree = tmp_path / "snapshot_tree"
        snapshot_tree.mkdir()
        copied_script = snapshot_tree / "dummy_experiment.py"
        shutil.copyfile(dummy_experiment_script, copied_script)
        original_script_text = copied_script.read_text(encoding="utf-8")
        snapshot = artifacts.snapshot_code(store, "e2e_e0", snapshot_tree)
        baseline_input = tmp_path / "baseline_input.txt"
        baseline_input.write_text("baseline inputs", encoding="utf-8")
        input_artifact = artifacts.attach_artifact(
            store, "e2e_e0", baseline_input, role="input", logical_path="baseline_input.txt"
        )
        copied_script.write_text("# mutated after snapshot\n", encoding="utf-8")
        baseline_input.write_text("mutated inputs", encoding="utf-8")
        restore_dir = tmp_path / "restore"
        restore_dir.mkdir()
        with tarfile.open(snapshot["abs_path"], "r:gz") as tar:
            tar.extractall(restore_dir, filter="data")
        assert (restore_dir / "dummy_experiment.py").read_text(
            encoding="utf-8"
        ) == original_script_text
        assert Path(input_artifact["abs_path"]).read_text(
            encoding="utf-8"
        ) == "baseline inputs"

        experiment_counts = store.read(
            "MATCH (e:Experiment {project: $project}) RETURN count(e) AS count",
            project=settings.project,
        )
        run_counts = store.read(
            "MATCH (r:Run {project: $project}) RETURN count(r) AS count",
            project=settings.project,
        )
        assert experiment_counts == [{"count": 3}]
        assert run_counts == [{"count": 6}]
        assert service.get_experiment(store, "e2e_e1")["parents"] == ["e2e_e0"]
        assert service.get_experiment(store, "e2e_e2")["parents"] == ["e2e_e0"]
        assert service.get_experiment(store, "e2e_e0")["children"] == [
            "e2e_e1",
            "e2e_e2",
        ]
        assert service.get_experiment(store, "e2e_e1")["children"] == []
        assert service.get_experiment(store, "e2e_e2")["children"] == []
        for experiment_id in ("e2e_e0", "e2e_e1", "e2e_e2"):
            assert len(service.list_runs(store, experiment_id)) == 2
        completed_count = store.read(
            """
            MATCH (r:Run {project: $project, status: 'completed'})
            RETURN count(r) AS count
            """,
            project=settings.project,
        )
        failed_count = store.read(
            """
            MATCH (r:Run {project: $project, status: 'failed'})
            RETURN count(r) AS count
            """,
            project=settings.project,
        )
        assert completed_count == [{"count": 5}]
        assert failed_count == [{"count": 1}]
        for (experiment_id, seed), record in run_records.items():
            stored = service.get_run(store, record["run_id"])
            assert stored["experiment_id"] == experiment_id
            assert stored["seed"] == seed
            assert stored["results"][0]["metrics"] == record["metrics"]
            roles = {item["role"] for item in stored["artifacts"]}
            assert {"output", "log", "metrics"} <= roles
            output_artifact = next(
                item for item in stored["artifacts"] if item["role"] == "output"
            )
            assert f"seed={seed}" in Path(output_artifact["abs_path"]).read_text(
                encoding="utf-8"
            )
        assert run_records[("e2e_e2", 2)]["returncode"] != 0
        assert service.get_run(
            store, run_records[("e2e_e2", 2)]["run_id"]
        )["status"] == "failed"

        store.close()
        store = None
        reopened = Store(settings)
        reopened.init_schema()
        assert service.get_experiment(reopened, "e2e_e1")["config"] == e1["config"]
        assert service.get_experiment(reopened, "e2e_e2")["config"] == e2["config"]
        assert service.get_experiment(reopened, "e2e_e1")["parents"] == ["e2e_e0"]
        assert len(service.list_runs(reopened, "e2e_e0")) == 2
        for record in run_records.values():
            stored = service.get_run(reopened, record["run_id"])
            assert stored["results"][0]["metrics"] == record["metrics"]
            assert {item["role"] for item in stored["artifacts"]} >= {
                "output",
                "log",
                "metrics",
            }
        board = stats.leaderboard(reopened, metric="score")
        by_experiment = {row["experiment_id"]: row for row in board}
        assert [row["experiment_id"] for row in board] == [
            "e2e_e1",
            "e2e_e2",
            "e2e_e0",
        ]
        assert by_experiment["e2e_e0"]["mean"] == 11.5
        assert by_experiment["e2e_e1"]["mean"] == 21.5
        assert by_experiment["e2e_e2"]["mean"] == 16.0
        assert by_experiment["e2e_e2"]["count"] == 1
        assert by_experiment["e2e_e2"]["run_count"] == 1
        diagnostic_board = stats.leaderboard(
            reopened, metric="score", include_incomplete=True
        )
        diagnostic_by_exp = {row["experiment_id"]: row for row in diagnostic_board}
        assert diagnostic_by_exp["e2e_e2"]["mean"] == 507.5
        assert diagnostic_by_exp["e2e_e2"]["count"] == 2
        assert diagnostic_by_exp["e2e_e2"]["run_count"] == 2
        comparison = stats.compare_experiments(
            reopened, ["e2e_e0", "e2e_e1", "e2e_e2"], ["score"]
        )
        assert comparison["e2e_e0"]["metrics"]["score"]["mean"] == 11.5
        assert comparison["e2e_e1"]["metrics"]["score"]["mean"] == 21.5
        assert comparison["e2e_e2"]["metrics"]["score"]["mean"] == 16.0
        assert comparison["e2e_e2"]["metrics"]["score"]["count"] == 1
        diagnostic_comparison = stats.compare_experiments(
            reopened,
            ["e2e_e0", "e2e_e1", "e2e_e2"],
            ["score"],
            include_incomplete=True,
        )
        assert diagnostic_comparison["e2e_e2"]["metrics"]["score"]["mean"] == 507.5
        assert diagnostic_comparison["e2e_e2"]["metrics"]["score"]["count"] == 2
    finally:
        if store is not None:
            store.close()
        if reopened is not None:
            reopened.close()
