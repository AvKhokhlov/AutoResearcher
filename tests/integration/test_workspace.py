import json
import sys
import textwrap

import pytest

from pathlib import Path

from autoresearch import artifacts, runner, service, workspace

pytestmark = pytest.mark.integration


def _write_controller_repo(repo, value: int):
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "controller.py").write_text(
        f"VALUE = {value}\n", encoding="utf-8"
    )
    (repo / "evaluate.py").write_text(
        textwrap.dedent(
            """
            import argparse
            import json
            from pathlib import Path
            import controller

            parser = argparse.ArgumentParser()
            parser.add_argument("--config")
            parser.add_argument("--seed", type=int)
            parser.add_argument("--out-dir")
            args = parser.parse_args()
            out = Path(args.out_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "metrics.json").write_text(
                json.dumps({"score": controller.VALUE}), encoding="utf-8"
            )
            """
        ),
        encoding="utf-8",
    )


def _write_preset(db_settings, repo, name="controller"):
    directory = db_settings.profiles_dir / "harnesses"
    directory.mkdir(parents=True, exist_ok=True)
    preset = {
        "id": name,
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
    (directory / f"{name}.json").write_text(json.dumps(preset), encoding="utf-8")


def _wait_terminal(store, run_id, timeout=10.0):
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        status = runner.get_run_status(store, run_id)
        if status["status"] in service.TERMINAL_RUN_STATUSES:
            return status
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def test_workspace_bound_launch_and_exact_replay(store, db_settings, tmp_path):
    live_repo = tmp_path / "live_repo"
    _write_controller_repo(live_repo, 42)
    _write_preset(db_settings, live_repo)
    service.create_experiment(store, "ws_base", overrides={"prompt": "A"})
    baseline = runner.launch_run(
        store, "ws_base", preset="controller", seed=1, wait=True
    )
    assert baseline["status"] == "completed"
    assert baseline["results"][0]["metrics"]["score"] == 42
    baseline_digest = baseline["source_digest"]

    checkout = workspace.checkout_experiment(store, run_id=baseline["run_id"])
    checkout_path = Path(checkout["path"])
    assert (checkout["files"])
    assert "controller.py" in checkout["files"]
    assert checkout["source_experiment_id"] == "ws_base"
    assert checkout["source_run_id"] == baseline["run_id"]
    assert checkout["base_digest"] == baseline_digest
    manifest = (
        db_settings.root
        / "workspaces"
        / checkout["workspace_id"]
        / "manifest.json"
    )
    assert manifest.is_file()
    assert not (checkout_path / "manifest.json").exists()
    (checkout_path / "controller.py").write_text("VALUE = 43\n", encoding="utf-8")
    (live_repo / "controller.py").write_text("VALUE = 99\n", encoding="utf-8")
    child = service.create_experiment(
        store,
        "ws_child",
        parents=["ws_base"],
        overrides={"prompt": "B"},
        workspace_id=checkout["workspace_id"],
    )
    assert child["workspace_id"] == checkout["workspace_id"]
    assert child["workspace"]["source_experiment_id"] == "ws_base"
    recovered = service.get_experiment(store, "ws_child")
    assert recovered["workspace_id"] == checkout["workspace_id"]
    assert recovered["workspace"]["source_run_id"] == baseline["run_id"]

    first = runner.launch_run(store, "ws_child", preset="controller", seed=42)
    assert first["status"] in {"pending", "running"}
    assert first["source_origin"] == "workspace"
    assert first["workspace_id"] == checkout["workspace_id"]
    (checkout_path / "controller.py").write_text("VALUE = 44\n", encoding="utf-8")
    first_done = _wait_terminal(store, first["run_id"])
    assert first_done["status"] == "completed"
    assert first_done["results"][0]["metrics"]["score"] == 43
    assert (live_repo / "controller.py").read_text(encoding="utf-8") == "VALUE = 99\n"
    archived = workspace.checkout_experiment(store, run_id=first["run_id"])
    assert (archived["path"] and (archived["path"] + "/controller.py"))
    assert open(f"{archived['path']}/controller.py").read() == "VALUE = 43\n"

    replayed = []
    for seed in (43, 44):
        result = runner.launch_run(
            store,
            "ws_child",
            preset="controller",
            seed=seed,
            source_run_id=first["run_id"],
            wait=True,
        )
        assert result["status"] == "completed"
        assert result["results"][0]["metrics"]["score"] == 43
        assert result["source_digest"] == first_done["source_digest"]
        assert result["source_origin"] == "source_run_archive"
        assert result["source_run_id"] == first["run_id"]
        replayed.append(result)
    assert first_done["source_digest"] == replayed[0]["source_digest"]
    assert first_done["source_digest"] == replayed[1]["source_digest"]

    fresh = runner.launch_run(store, "ws_child", preset="controller", seed=45, wait=True)
    assert fresh["status"] == "completed"
    assert fresh["results"][0]["metrics"]["score"] == 44
    assert fresh["source_digest"] != first_done["source_digest"]


def test_checkout_twice_is_independent_and_rejects_nonempty_destination(
    store, tmp_path
):
    live_repo = tmp_path / "live_repo"
    _write_controller_repo(live_repo, 7)
    service.create_experiment(store, "ws_copy")
    run = service.create_run(store, "ws_copy", seed=1)
    artifacts.snapshot_code(store, run["id"], live_repo)
    service.update_run(store, run["id"], status="completed", exit_code=0)
    first = workspace.checkout_experiment(store, run_id=run["id"])
    second = workspace.checkout_experiment(store, run_id=run["id"])
    assert first["workspace_id"] != second["workspace_id"]
    assert first["path"] != second["path"]
    (Path(first["path"]) / "evaluate.py").unlink()
    assert not (Path(first["path"]) / "evaluate.py").exists()
    assert (Path(second["path"]) / "evaluate.py").exists()
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "existing.txt").write_text("data", encoding="utf-8")
    with pytest.raises(ValueError, match="not empty"):
        workspace.checkout_experiment(
            store, run_id=run["id"], destination=nonempty
        )


def test_bound_launch_rejects_missing_or_corrupt_bindings_before_spawn(
    store, db_settings, tmp_path
):
    live_repo = tmp_path / "reject_repo"
    _write_controller_repo(live_repo, 5)
    _write_preset(db_settings, live_repo)
    service.create_experiment(store, "reject_base")
    baseline = runner.launch_run(
        store, "reject_base", preset="controller", seed=1, wait=True
    )
    checkout = workspace.checkout_experiment(store, run_id=baseline["run_id"])
    child = service.create_experiment(
        store,
        "reject_child",
        parents=["reject_base"],
        workspace_id=checkout["workspace_id"],
    )
    assert child["workspace_id"]
    runs_before = store.read(
        "MATCH (r:Run {project: $project}) RETURN count(r) AS count",
        project=store.settings.project,
    )[0]["count"]

    with pytest.raises(ValueError, match="Conflicting repo_root|Conflicting"):
        runner.launch_run(
            store,
            "reject_child",
            preset="controller",
            seed=1,
            repo_root=live_repo,
        )
    assert store.read(
        "MATCH (r:Run {project: $project}) RETURN count(r) AS count",
        project=store.settings.project,
    )[0]["count"] == runs_before

    import shutil

    shutil.rmtree(checkout["path"])
    with pytest.raises(FileNotFoundError):
        runner.launch_run(store, "reject_child", preset="controller", seed=2)
    assert store.read(
        "MATCH (r:Run {project: $project}) RETURN count(r) AS count",
        project=store.settings.project,
    )[0]["count"] == runs_before


def test_escaped_symlink_and_pythonpath_live_helper_are_handled(
    store, db_settings, tmp_path, monkeypatch
):
    live_repo = tmp_path / "py_repo"
    _write_controller_repo(live_repo, 99)
    _write_preset(db_settings, live_repo)
    service.create_experiment(store, "py_base")
    baseline = runner.launch_run(
        store, "py_base", preset="controller", seed=1, wait=True
    )
    checkout = workspace.checkout_experiment(store, run_id=baseline["run_id"])
    path = Path(checkout["path"])
    (path / "controller.py").write_text("VALUE = 43\n", encoding="utf-8")
    service.create_experiment(
        store,
        "py_child",
        parents=["py_base"],
        workspace_id=checkout["workspace_id"],
    )
    monkeypatch.setenv("PYTHONPATH", str(live_repo))
    result = runner.launch_run(store, "py_child", preset="controller", seed=1, wait=True)
    assert result["results"][0]["metrics"]["score"] == 43

    # escaping symlink in staged workspace is rejected before spawn
    checkout_two = workspace.checkout_experiment(store, run_id=baseline["run_id"])
    path_two = Path(checkout_two["path"])
    (live_repo / "outside.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path_two / "link.py").symlink_to(live_repo / "outside.py")
    service.create_experiment(
        store,
        "py_child_two",
        parents=["py_base"],
        workspace_id=checkout_two["workspace_id"],
    )
    with pytest.raises(ValueError, match="symlink"):
        runner.launch_run(store, "py_child_two", preset="controller", seed=1, wait=True)
