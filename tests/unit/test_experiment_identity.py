import pytest

from autoresearch import service


def test_exp_01_create_experiment_metadata(store):
    experiment = service.create_experiment(
        store,
        "exp_meta",
        name="Meta Experiment",
        description="description",
        theme="theme-a",
        status="active",
        hypothesis="h1",
        motivation="because",
        observations="obs",
        conclusion="conclusion",
        limitations="limits",
        next_steps="next",
        overrides={"prompt": "A"},
    )
    assert experiment["id"] == "exp_meta"
    assert experiment["name"] == "Meta Experiment"
    assert experiment["description"] == "description"
    assert experiment["theme"] == "theme-a"
    assert experiment["status"] == "active"
    assert experiment["hypothesis"] == "h1"
    assert experiment["motivation"] == "because"
    assert experiment["observations"] == "obs"
    assert experiment["conclusion"] == "conclusion"
    assert experiment["limitations"] == "limits"
    assert experiment["next_steps"] == "next"
    assert experiment["created_at"]
    assert experiment["updated_at"]
    assert experiment["config"] == {"prompt": "A"}
    assert experiment["config_hash"]


def test_exp_02_runs_with_two_seeds_attach_to_same_experiment(store):
    service.create_experiment(store, "exp_seeds", overrides={"prompt": "A"})
    run_one = service.create_run(store, "exp_seeds", seed=1, command=["toy"])
    run_two = service.create_run(store, "exp_seeds", seed=2, command=["toy"])
    assert run_one["id"] != run_two["id"]
    runs = service.list_runs(store, "exp_seeds")
    assert {run["id"] for run in runs} == {run_one["id"], run_two["id"]}
    assert {run["seed"] for run in runs} == {1, 2}
    assert all(run["experiment_id"] == "exp_seeds" for run in runs)


def test_exp_03_changed_prompt_creates_new_experiment_identity(store):
    baseline = service.create_experiment(
        store, "exp_prompt_a", overrides={"prompt": "A", "model": {"name": "M"}}
    )
    derived = service.create_experiment(
        store,
        "exp_prompt_b",
        parents=["exp_prompt_a"],
        overrides={"prompt": "B"},
    )
    assert derived["id"] != baseline["id"]
    assert derived["config"]["prompt"] == "B"
    assert derived["config"]["model"] == {"name": "M"}
    assert derived["config_hash"] != baseline["config_hash"]
    assert derived["parents"] == ["exp_prompt_a"]
    lineage = service.get_lineage(store, "exp_prompt_a")
    assert [item["id"] for item in lineage["descendants"]] == ["exp_prompt_b"]


def test_exp_04_duplicate_ids_and_invalid_references_rejected(store):
    service.create_experiment(store, "exp_dup")
    with pytest.raises(ValueError, match="already exists"):
        service.create_experiment(store, "exp_dup")
    with pytest.raises(KeyError):
        service.create_experiment(
            store, "exp_bad_parent", parents=["missing_parent"]
        )
    with pytest.raises(KeyError):
        service.get_experiment(store, "exp_bad_parent")
    service.create_run(store, "exp_dup", run_id="run_dup")
    with pytest.raises(ValueError, match="already exists"):
        service.create_run(store, "exp_dup", run_id="run_dup")
    with pytest.raises(ValueError):
        service.create_run(store, "exp_dup", run_id="bad run id")
    with pytest.raises(KeyError):
        service.create_run(store, "missing_exp", run_id="run_bad_owner")


def test_exp_05_completed_run_history_survives_experiment_updates(store):
    service.create_experiment(
        store,
        "exp_history",
        overrides={"prompt": "A", "temperature": 0.3},
    )
    run = service.create_run(store, "exp_history", seed=7, command=["toy"])
    service.add_result(store, run["id"], {"score": 12.0}, dataset="d", split="test")
    service.update_run(
        store, run["id"], status="completed", exit_code=0, finished_at="2026-01-01T00:00:01Z"
    )
    log = service.get_run(store, run["id"])
    experiment_before = service.get_experiment(store, "exp_history")
    service.update_experiment(
        store,
        "exp_history",
        {"hypothesis": "updated", "observations": "new observation"},
    )
    experiment_after = service.get_experiment(store, "exp_history")
    run_after = service.get_run(store, run["id"])
    assert experiment_after["config"] == experiment_before["config"]
    assert experiment_after["config_hash"] == experiment_before["config_hash"]
    assert run_after["status"] == "completed"
    assert run_after["exit_code"] == 0
    assert run_after["results"] == log["results"]
    assert run_after["artifacts"] == log["artifacts"]


def test_exp_06_runtime_settings_stay_on_runs(store):
    experiment = service.create_experiment(
        store, "exp_runtime", overrides={"prompt": "A"}
    )
    first = service.create_run(
        store,
        "exp_runtime",
        seed=1,
        git_commit="aaa",
        hardware={"gpu": "A"},
        metadata={"batch": 1},
    )
    second = service.create_run(
        store,
        "exp_runtime",
        seed=2,
        git_commit="bbb",
        hardware={"gpu": "B"},
        metadata={"batch": 2},
    )
    assert first["id"] != second["id"]
    assert service.search_experiments(store, filters={"theme": "none"}) == []
    matches = service.search_experiments(store)
    assert [item["id"] for item in matches] == ["exp_runtime"]
    reread = service.get_experiment(store, "exp_runtime")
    assert reread["config"] == experiment["config"]
    assert reread["config_hash"] == experiment["config_hash"]
    assert "seed" not in reread["config"]
    assert "hardware" not in reread["config"]
    assert service.get_run(store, first["id"])["seed"] == 1
    assert service.get_run(store, second["id"])["seed"] == 2
