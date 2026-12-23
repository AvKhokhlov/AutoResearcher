from autoresearch import runner, service, stats


def _base_run(store, experiment_id, run_id, seed=1):
    if not service.search_experiments(store, filters={"status": "planned"}) or all(
        item["id"] != experiment_id for item in service.search_experiments(store, limit=500)
    ):
        service.create_experiment(
            store, experiment_id, overrides={"prompt": experiment_id}
        )
    run = service.create_run(
        store, experiment_id, seed=seed, run_id=run_id
    )
    service.update_run(store, run["id"], status="completed", exit_code=0)
    return run["id"]


def _add(store, run_id, game, score, measurement_id=None, episode=None):
    service.add_result(
        store,
        run_id,
        {"score": score, "latency": score},
        game=game,
        measurement_id=measurement_id or f"{run_id}-{game}-{episode or 0}-{score}",
        episode=episode,
    )


def test_objectives_macro_mean_multi_group_and_reversed_order(store):
    _base_run(store, "obj_x", "obj_run_x")
    _base_run(store, "obj_y", "obj_run_y")
    for game, score in [("A", 10), ("B", 0), ("C", 0), ("D", 0)]:
        _add(store, "obj_run_x", game, score)
    for game in ["A", "B", "C", "D"]:
        _add(store, "obj_run_y", game, 9)
    required = runner.best_experiment(store, metric="score")
    assert required["aggregation_required"] is True
    assert required["found"] is False
    assert {item["game"] for item in required["available_groups"]} == {
        "A",
        "B",
        "C",
        "D",
    }
    result = runner.best_experiment(
        store,
        metric="score",
        games=["A", "B", "C", "D"],
        aggregation="macro_mean",
        direction="max",
        require_full_coverage=True,
    )
    assert result["found"] is True
    assert result["experiment_id"] == "obj_y"
    assert result["score"] == 9
    by_exp = {item["experiment_id"]: item for item in result["candidates"]}
    assert by_exp["obj_x"]["score"] == 2.5
    reversed_result = runner.best_experiment(
        store,
        metric="score",
        games=["D", "C", "B", "A"],
        aggregation="macro_mean",
        direction="max",
        require_full_coverage=True,
    )
    assert reversed_result["experiment_id"] == "obj_y"
    assert reversed_result["score"] == 9
    board = stats.leaderboard(
        store,
        metric="score",
        games=["A", "B", "C", "D"],
        aggregation="macro_mean",
        require_full_coverage=True,
    )
    assert [row["experiment_id"] for row in board] == ["obj_y", "obj_x"]


def test_objectives_episodes_seeds_missing_games_and_full_coverage(store):
    _base_run(store, "seed_x", "seed_run_x", seed=1)
    _base_run(store, "seed_x", "seed_run_x_2", seed=1)
    _base_run(store, "seed_y", "seed_run_y", seed=1)
    _add(store, "seed_run_x", "A", 10, measurement_id="x-a-1", episode=1)
    _add(store, "seed_run_x", "A", 0, measurement_id="x-a-2", episode=2)
    _add(store, "seed_run_x", "A", 0, measurement_id="x-a-3", episode=3)
    _add(store, "seed_run_x_2", "A", 0, measurement_id="x2-a-1")
    _add(store, "seed_run_y", "A", 3, measurement_id="y-a-1")
    for game in ["B", "C", "D"]:
        _add(store, "seed_run_x", game, 0)
        _add(store, "seed_run_x_2", game, 0)
    for game in ["B", "C"]:
        _add(store, "seed_run_y", game, 3)
    result = runner.best_experiment(
        store,
        metric="score",
        games=["A", "B", "C", "D"],
        aggregation="macro_mean",
        direction="max",
        require_full_coverage=True,
    )
    assert result["experiment_id"] == "seed_x"
    by_exp = {item["experiment_id"]: item for item in result["candidates"]}
    assert by_exp["seed_y"]["coverage"]["missing_games"] == ["D"]
    assert by_exp["seed_y"]["score"] is None
    assert "A" in by_exp["seed_y"]["coverage"]["seed_counts_by_game"]


def test_objectives_min_direction_ties_empty_and_no_matched_pairs(store):
    _base_run(store, "tie_b", "tie_run_b")
    _base_run(store, "tie_a", "tie_run_a")
    _add(store, "tie_run_a", "A", 5)
    _add(store, "tie_run_b", "A", 5)
    best = runner.best_experiment(
        store,
        metric="score",
        games=["A"],
        aggregation="macro_mean",
        direction="max",
    )
    assert best["experiment_id"] == "tie_a"
    latency_best = runner.best_experiment(
        store,
        metric="latency",
        games=["A"],
        aggregation="macro_mean",
        direction="min",
    )
    assert latency_best["score"] == 5
    _base_run(store, "empty_exp", "empty_run")
    empty = runner.best_experiment(
        store, metric="score", root_id="empty_exp"
    )
    assert empty["found"] is False

    _base_run(store, "pair_a", "pair_run_a")
    _base_run(store, "pair_b", "pair_run_b")
    _add(store, "pair_run_a", "A", 10)
    _add(store, "pair_run_b", "B", 20)
    comparison = stats.compare_experiments(
        store, ["pair_a", "pair_b"], ["score"], games=["A"], aggregation="macro_mean"
    )
    assert comparison["pair_a"]["metrics"]["score"]["mean"] == 10
    assert comparison["pair_b"]["metrics"]["score"] is None
    paired = stats.compare_paired(store, ["pair_a", "pair_b"], "score")
    assert paired["pairs"][0]["matched_pair_count"] == 0
    assert paired["pairs"][0]["excluded_pairs_a"]
    assert paired["pairs"][0]["excluded_pairs_b"]
