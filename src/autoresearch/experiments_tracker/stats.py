import json
import math
import statistics

from .. import memory
from . import service
from ..db import Store, now

GROUP_FIELDS = ("dataset", "split", "game")
DEFAULT_RUN_STATUSES = frozenset({"completed"})


def _metric_entries(
    rows: list[dict], metric: str
) -> dict[str, list[tuple[float, str | None, tuple]]]:
    grouped: dict[str, list[tuple[float, str | None, tuple]]] = {}
    for row in rows:
        props = row["s"]
        metrics = json.loads(props.get("metrics_json") or "{}")
        value = metrics.get(metric)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        numeric = float(value)
        if not math.isfinite(numeric):
            continue
        grouped.setdefault(row["experiment_id"], []).append(
            (numeric, row.get("run_id"), _group_key(row))
        )
    return grouped


def _metric_records(rows: list[dict], metric: str) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        props = row["s"]
        metrics = json.loads(props.get("metrics_json") or "{}")
        value = metrics.get(metric)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        numeric = float(value)
        if not math.isfinite(numeric):
            continue
        grouped.setdefault(row["experiment_id"], []).append(
            {
                "experiment_id": row["experiment_id"],
                "run_id": row.get("run_id"),
                "seed": row.get("run_seed"),
                "group_key": _group_key(row),
                "value": numeric,
                "source_digest": row.get("source_digest"),
                "episode": row.get("episode"),
                "measurement_id": row.get("measurement_id"),
            }
        )
    return grouped


def _metric_values(rows: list[dict], metric: str) -> dict[str, list[float]]:
    return {
        experiment_id: [value for value, _, _ in entries]
        for experiment_id, entries in _metric_entries(rows, metric).items()
    }


def _summary(values: list[float]) -> dict:
    return {
        "count": len(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "std": statistics.stdev(values) if len(values) > 1 else None,
        "min": min(values),
        "max": max(values),
    }


def _group_key(row: dict) -> tuple:
    return tuple(row.get(field) for field in GROUP_FIELDS)


def _group_fields(key: tuple) -> dict:
    return dict(zip(GROUP_FIELDS, key))


def _group_id(key: tuple) -> str:
    return "|".join(
        f"{field}={value}" for field, value in zip(GROUP_FIELDS, key)
    )


def _group_sort_key(key: tuple) -> tuple[str, ...]:
    return tuple("" if value is None else str(value) for value in key)


def _coverage(group_keys: list[tuple], present_groups: set) -> dict:
    all_ids = [_group_id(group_key) for group_key in group_keys]
    present_ids = [
        _group_id(group_key)
        for group_key in group_keys
        if group_key in present_groups
    ]
    missing_ids = [group_id for group_id in all_ids if group_id not in present_ids]
    return {
        "groups_present": present_ids,
        "groups_missing": missing_ids,
        "complete": not missing_ids,
    }


def _result_rows(
    store: Store,
    root_id: str | None = None,
    include_invalid: bool = False,
    filters: dict | None = None,
    *,
    include_incomplete: bool = False,
    include_all_statuses: bool = False,
    statuses: list[str] | None = None,
) -> list[dict]:
    filters = filters or {}
    project = store.settings.project
    params = {"project": project}
    if root_id:
        service._require_experiment(store, root_id)
        match = (
            "MATCH (root:Experiment {uid: $root_uid})"
            "<-[:DERIVED_FROM*0..20]-(e:Experiment {project: $project}) "
            "WITH DISTINCT e "
            "MATCH (e)-[:HAS_RUN]->(r:Run)-[:HAS_RESULT]->(s:Result)"
        )
        params["root_uid"] = f"{project}:{root_id}"
    else:
        match = (
            "MATCH (e:Experiment {project: $project})"
            "-[:HAS_RUN]->(r:Run)-[:HAS_RESULT]->(s:Result)"
        )
    if statuses is not None:
        allowed_statuses = set(statuses)
    elif include_incomplete or include_all_statuses:
        allowed_statuses = None
    else:
        allowed_statuses = set(DEFAULT_RUN_STATUSES)
    rows = store.read(
        match
        + """
        RETURN e.id AS experiment_id, e.name AS name,
               e.model_name AS model_name, e.model_type AS model_type,
               e.quantization AS quantization, e.algorithm AS algorithm,
               e.theme AS theme, r.id AS run_id, r.status AS run_status,
               r.assessment AS assessment, r.seed AS run_seed,
               r.source_digest AS source_digest,
               r.metadata_json AS run_metadata_json,
               s.dataset AS dataset, s.split AS split, s.game AS game,
               s.episode AS episode, s.measurement_id AS measurement_id,
               s.created_at AS result_created_at, properties(s) AS s
        ORDER BY e.id, r.created_at, s.created_at
        """,
        **params,
    )
    result = []
    include_tracked_incomplete = include_incomplete or include_all_statuses
    for row in rows:
        if allowed_statuses is not None and row.get("run_status") not in allowed_statuses:
            continue
        if not include_invalid and row["assessment"] in {"invalid", "disputed"}:
            continue
        if not include_tracked_incomplete:
            try:
                metadata = json.loads(row.get("run_metadata_json") or "{}")
            except json.JSONDecodeError:
                metadata = {}
            if isinstance(metadata, dict) and metadata.get("tracked_launch"):
                if metadata.get("evaluation_complete") is False or metadata.get(
                    "metrics_status"
                ) in {"missing", "malformed", "not_collected"}:
                    continue
        matched = True
        for key, expected in filters.items():
            if expected is None:
                continue
            actual = row.get(key)
            if actual != expected:
                matched = False
                break
        if matched:
            result.append(row)
    return result


def list_metrics(store: Store) -> list[str]:
    rows = _result_rows(store, include_invalid=True, include_incomplete=True)
    metrics: set[str] = set()
    for row in rows:
        try:
            metrics.update(json.loads(row["s"].get("metrics_json") or "{}").keys())
        except json.JSONDecodeError:
            continue
    return sorted(metrics)


def _leaderboard_rows(
    rows: list[dict], metric: str, group_key: tuple | None = None
) -> list[dict]:
    entries = _metric_entries(rows, metric)
    meta: dict[str, dict] = {}
    for row in rows:
        meta.setdefault(
            row["experiment_id"],
            {
                "experiment_id": row["experiment_id"],
                "name": row.get("name"),
                "model_name": row.get("model_name"),
                "model_type": row.get("model_type"),
                "quantization": row.get("quantization"),
                "algorithm": row.get("algorithm"),
                "theme": row.get("theme"),
            },
        )
    board = []
    for experiment_id, pairs in entries.items():
        values = [value for value, _, _ in pairs]
        run_ids = {run_id for _, run_id, _ in pairs if run_id is not None}
        item = dict(meta[experiment_id])
        item.update(_summary(values))
        item.update(
            {
                "metric": metric,
                "result_count": len(values),
                "run_count": len(run_ids),
                "unique_run_count": len(run_ids),
            }
        )
        if group_key is not None:
            item.update(_group_fields(group_key))
        board.append(item)
    board.sort(
        key=lambda item: (item["mean"] is None, -(item["mean"] or 0), item["experiment_id"])
    )
    return board


def _apply_selection(
    filters: dict | None,
    dataset: str | None,
    split: str | None,
    game: str | None,
) -> dict:
    selection = dict(filters or {})
    for key, value in (("dataset", dataset), ("split", split), ("game", game)):
        if value is not None:
            selection[key] = value
    return selection


def _empty_coverage() -> dict:
    return {
        "groups_present": [],
        "groups_missing": [],
        "complete": True,
        "games_present": [],
        "games_missing": [],
        "missing_games": [],
        "games": [],
        "seed_counts": {},
        "distinct_seed_counts": {},
    }


def _build_coverage(
    expected_group_keys: list[tuple],
    present_groups: set[tuple],
    seed_counts_by_group: dict[tuple, set] | None = None,
) -> dict:
    missing = [key for key in expected_group_keys if key not in present_groups]
    seed_counts = {}
    if seed_counts_by_group is not None:
        seed_counts = {
            _group_id(key): len(seed_counts_by_group.get(key, set()))
            for key in expected_group_keys
        }
    game_seed_counts = {}
    for key in expected_group_keys:
        game = key[2]
        count = seed_counts.get(_group_id(key), 0)
        game_seed_counts[game] = max(game_seed_counts.get(game, 0), count)
    all_games = sorted({key[2] for key in expected_group_keys if key[2] is not None})
    present_games = sorted(
        {key[2] for key in expected_group_keys if key in present_groups and key[2] is not None}
    )
    missing_games = sorted(
        {group_key[2] for group_key in missing if group_key[2] is not None}
    )
    return {
        "groups_present": [
            _group_id(key) for key in expected_group_keys if key in present_groups
        ],
        "groups_missing": [_group_id(key) for key in missing],
        "complete": not missing,
        "games": all_games,
        "games_present": present_games,
        "games_missing": missing_games,
        "missing_games": missing_games,
        "seed_counts": seed_counts,
        "distinct_seed_counts": seed_counts,
        "seed_counts_by_game": game_seed_counts,
    }


def _records_coverage(
    records: list[dict],
    expected_group_keys: list[tuple],
    require_full_coverage: bool,
) -> tuple[dict, bool]:
    present_groups = {record["group_key"] for record in records}
    seeds_by_group: dict[tuple, set] = {}
    for record in records:
        seed_value = record.get("seed")
        seed_key = ("seed", seed_value) if seed_value is not None else (
            "run",
            record.get("run_id"),
        )
        seeds_by_group.setdefault(record["group_key"], set()).add(seed_key)
    coverage = _build_coverage(expected_group_keys, present_groups, seeds_by_group)
    eligible = not (require_full_coverage and coverage["groups_missing"])
    return coverage, eligible


def _macro_mean_for_experiment(
    records: list[dict],
    expected_group_keys: list[tuple],
    require_full_coverage: bool,
) -> tuple[float | None, dict, bool]:
    values_by_run_group: dict[tuple, list[float]] = {}
    seed_by_run: dict[str, object] = {}
    for record in records:
        run_id = record.get("run_id")
        values_by_run_group.setdefault((run_id, record["group_key"]), []).append(
            record["value"]
        )
        seed_by_run[str(run_id)] = record.get("seed")
    values_by_seed_group: dict[tuple, list[float]] = {}
    for (run_id, group_key), values in values_by_run_group.items():
        seed_value = seed_by_run.get(str(run_id))
        seed_key = ("seed", seed_value) if seed_value is not None else ("run", run_id)
        values_by_seed_group.setdefault((seed_key, group_key), []).append(
            statistics.fmean(values)
        )
    values_by_group: dict[tuple, list[float]] = {}
    seeds_by_group: dict[tuple, set] = {}
    for (seed_key, group_key), values in values_by_seed_group.items():
        values_by_group.setdefault(group_key, []).append(statistics.fmean(values))
        seeds_by_group.setdefault(group_key, set()).add(seed_key)
    present_groups = set(values_by_group)
    coverage = _build_coverage(expected_group_keys, present_groups, seeds_by_group)
    eligible = not (require_full_coverage and coverage["groups_missing"])
    if not eligible:
        return None, coverage, False
    included = [key for key in expected_group_keys if key in values_by_group]
    if not included:
        return None, coverage, False
    game_means = [statistics.fmean(values_by_group[key]) for key in included]
    return statistics.fmean(game_means), coverage, True


def select_experiment_scores(
    store: Store,
    metric: str = "score",
    *,
    root_id: str | None = None,
    experiment_ids: list[str] | None = None,
    include_invalid: bool = False,
    filters: dict | None = None,
    include_incomplete: bool = False,
    include_all_statuses: bool = False,
    statuses: list[str] | None = None,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    games: list[str] | None = None,
    aggregation: str | None = None,
    direction: str = "max",
    require_full_coverage: bool = False,
) -> dict:
    if aggregation not in (None, "mean", "pooled", "macro_mean"):
        raise ValueError(
            "aggregation must be None, 'mean', 'pooled' or 'macro_mean'"
        )
    if direction not in {"max", "min"}:
        raise ValueError("direction must be 'max' or 'min'")
    selection = _apply_selection(filters, dataset, split, game)
    rows = _result_rows(
        store,
        root_id,
        include_invalid,
        selection,
        include_incomplete=include_incomplete,
        include_all_statuses=include_all_statuses,
        statuses=statuses,
    )
    if experiment_ids is not None:
        wanted = set(experiment_ids)
        rows = [row for row in rows if row["experiment_id"] in wanted]
    if games is not None:
        wanted_games = set(games)
        rows = [row for row in rows if row.get("game") in wanted_games]
    group_keys_all = sorted({_group_key(row) for row in rows}, key=_group_sort_key)
    if len(group_keys_all) > 1 and aggregation is None:
        return {
            "found": False,
            "aggregation_required": True,
            "available_groups": [
                _group_fields(group_key) for group_key in group_keys_all
            ],
            "metric": metric,
            "direction": direction,
            "ranking": [],
            "candidates": [],
        }
    base_pairs = sorted(
        {(row.get("dataset"), row.get("split")) for row in rows},
        key=lambda pair: tuple("" if value is None else str(value) for value in pair),
    )
    if games is not None:
        if not base_pairs:
            base_pairs = [(None, None)]
        expected_group_keys = sorted(
            [
                (pair[0], pair[1], game_name)
                for pair in base_pairs
                for game_name in games
            ],
            key=_group_sort_key,
        )
    else:
        expected_group_keys = group_keys_all
    records_by_experiment = _metric_records(rows, metric)
    meta_by_experiment: dict[str, dict] = {}
    for row in rows:
        meta_by_experiment.setdefault(
            row["experiment_id"],
            {
                "name": row.get("name"),
                "model_name": row.get("model_name"),
                "model_type": row.get("model_type"),
                "quantization": row.get("quantization"),
                "algorithm": row.get("algorithm"),
                "theme": row.get("theme"),
            },
        )
    ranking = []
    for experiment_id, records in records_by_experiment.items():
        contributing_run_ids = sorted(
            {record["run_id"] for record in records if record.get("run_id") is not None}
        )
        source_digests = sorted(
            {
                record["source_digest"]
                for record in records
                if record.get("source_digest") is not None
            }
        )
        if aggregation == "macro_mean":
            score, coverage, eligible = _macro_mean_for_experiment(
                records, expected_group_keys, require_full_coverage
            )
        else:
            coverage, eligible = _records_coverage(
                records, expected_group_keys, require_full_coverage
            )
            values = [record["value"] for record in records]
            score = statistics.fmean(values) if values and eligible else None
        if score is not None and not math.isfinite(score):
            score = None
        item = {
            **meta_by_experiment.get(experiment_id, {}),
            "experiment_id": experiment_id,
            "metric": metric,
            "score": score,
            "mean": score,
            "aggregation": aggregation or "single_group",
            "direction": direction,
            "coverage": coverage,
            "contributing_run_ids": contributing_run_ids,
            "source_digests": source_digests,
            "source_digest": source_digests[0] if len(source_digests) == 1 else None,
            "source_selection_required": len(source_digests) > 1,
            "result_count": len(records),
            "run_count": len(contributing_run_ids),
            "unique_run_count": len(contributing_run_ids),
        }
        ranking.append(item)
    ranking.sort(
        key=lambda item: (
            item["score"] is None,
            0.0
            if item["score"] is None
            else (-item["score"] if direction == "max" else item["score"]),
            item["experiment_id"],
        )
    )
    best = next((item for item in ranking if item["score"] is not None), None)
    return {
        "found": best is not None,
        "aggregation_required": False,
        "available_groups": [],
        "metric": metric,
        "aggregation": aggregation or "single_group",
        "direction": direction,
        "best": best,
        "ranking": ranking,
        "candidates": ranking[:10],
    }


select_best = select_experiment_scores
best_experiment = select_experiment_scores


def leaderboard(
    store: Store,
    root_id: str | None = None,
    metric: str = "score",
    include_invalid: bool = False,
    filters: dict | None = None,
    limit: int = 100,
    *,
    include_incomplete: bool = False,
    include_all_statuses: bool = False,
    statuses: list[str] | None = None,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    games: list[str] | None = None,
    aggregation: str | None = None,
    direction: str = "max",
    require_full_coverage: bool = False,
) -> list[dict]:
    if aggregation not in (None, "mean", "pooled", "macro_mean"):
        raise ValueError(
            "aggregation must be None, 'mean', 'pooled' or 'macro_mean'"
        )
    if aggregation == "macro_mean":
        result = select_experiment_scores(
            store,
            metric=metric,
            root_id=root_id,
            include_invalid=include_invalid,
            filters=filters,
            include_incomplete=include_incomplete,
            include_all_statuses=include_all_statuses,
            statuses=statuses,
            dataset=dataset,
            split=split,
            game=game,
            games=games,
            aggregation="macro_mean",
            direction=direction,
            require_full_coverage=require_full_coverage,
        )
        return result["ranking"][: max(1, min(int(limit), 500))]
    selection = _apply_selection(filters, dataset, split, game)
    rows = _result_rows(
        store,
        root_id,
        include_invalid,
        selection,
        include_incomplete=include_incomplete or include_all_statuses,
        statuses=statuses,
    )
    if games is not None:
        allowed_games = set(games)
        rows = [row for row in rows if row.get("game") in allowed_games]
    group_keys = sorted({_group_key(row) for row in rows}, key=_group_sort_key)
    limit = max(1, min(int(limit), 500))
    if len(group_keys) > 1 and aggregation is None:
        board: list[dict] = []
        for group_key in group_keys:
            group_rows = [row for row in rows if _group_key(row) == group_key]
            board.extend(_leaderboard_rows(group_rows, metric, group_key))
        board = board[:limit]
    else:
        group_key = group_keys[0] if len(group_keys) == 1 else None
        board = _leaderboard_rows(rows, metric, group_key)[:limit]
    metric_present_by_experiment: dict[str, set] = {}
    for experiment_id, entries in _metric_entries(rows, metric).items():
        metric_present_by_experiment[experiment_id] = {
            group_key for _, _, group_key in entries
        }
    for row in board:
        present = metric_present_by_experiment.get(row["experiment_id"], set())
        row["coverage"] = _coverage(group_keys, present)
    return board


def compare_experiments(
    store: Store,
    experiment_ids: list[str],
    metrics: list[str],
    include_invalid: bool = False,
    *,
    include_incomplete: bool = False,
    include_all_statuses: bool = False,
    statuses: list[str] | None = None,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    games: list[str] | None = None,
    aggregation: str | None = None,
    direction: str = "max",
    require_full_coverage: bool = False,
) -> dict:
    if aggregation not in (None, "mean", "pooled", "macro_mean"):
        raise ValueError(
            "aggregation must be None, 'mean', 'pooled' or 'macro_mean'"
        )
    ids = list(dict.fromkeys(experiment_ids))
    if not ids:
        raise ValueError("experiment_ids must not be empty")
    if aggregation == "macro_mean":
        result = {}
        selections = {}
        selection_rows = _result_rows(
            store,
            root_id=None,
            include_invalid=include_invalid,
            filters=_apply_selection(None, dataset, split, game),
            include_incomplete=include_incomplete or include_all_statuses,
            statuses=statuses,
        )
        selection_rows = [
            row for row in selection_rows if row["experiment_id"] in set(ids)
        ]
        if games is not None:
            wanted_games = set(games)
            selection_rows = [
                row for row in selection_rows if row.get("game") in wanted_games
            ]
        pair_records: dict[str, dict[str, dict[tuple, list[float]]]] = {}
        for metric in metrics:
            pair_records[metric] = {}
            for experiment_id, records in _metric_records(
                selection_rows, metric
            ).items():
                by_pair: dict[tuple, list[float]] = {}
                for record in records:
                    pair_key = (*record["group_key"], record.get("seed"))
                    by_pair.setdefault(pair_key, []).append(record["value"])
                pair_records[metric][experiment_id] = by_pair
        for metric in metrics:
            selections[metric] = select_experiment_scores(
                store,
                metric=metric,
                experiment_ids=ids,
                include_invalid=include_invalid,
                include_incomplete=include_incomplete,
                include_all_statuses=include_all_statuses,
                statuses=statuses,
                dataset=dataset,
                split=split,
                game=game,
                games=games,
                aggregation="macro_mean",
                direction=direction,
                require_full_coverage=require_full_coverage,
            )
        all_group_keys = set()
        for selection in selections.values():
            for item in selection.get("available_groups") or []:
                all_group_keys.add(
                    (item.get("dataset"), item.get("split"), item.get("game"))
                )
        for experiment_id in ids:
            summary = {"metrics": {}, "result_count": 0, "run_count": 0}
            first_row = None
            for metric in metrics:
                selection = selections[metric]
                row = next(
                    (
                        item
                        for item in selection.get("ranking", [])
                        if item.get("experiment_id") == experiment_id
                    ),
                    None,
                )
                if row is None:
                    summary["metrics"][metric] = None
                    continue
                if first_row is None:
                    first_row = row
                paired_with = {}
                a_pairs = pair_records.get(metric, {}).get(experiment_id, {})
                for other_id in ids:
                    if other_id == experiment_id:
                        continue
                    b_pairs = pair_records.get(metric, {}).get(other_id, {})
                    matched = sorted(
                        set(a_pairs) & set(b_pairs),
                        key=lambda key: tuple(str(item) for item in key),
                    )
                    excluded_a = sorted(
                        set(a_pairs) - set(b_pairs),
                        key=lambda key: tuple(str(item) for item in key),
                    )
                    excluded_b = sorted(
                        set(b_pairs) - set(a_pairs),
                        key=lambda key: tuple(str(item) for item in key),
                    )
                    a_mean = (
                        statistics.fmean(
                            [statistics.fmean(a_pairs[key]) for key in matched]
                        )
                        if matched
                        else None
                    )
                    b_mean = (
                        statistics.fmean(
                            [statistics.fmean(b_pairs[key]) for key in matched]
                        )
                        if matched
                        else None
                    )
                    paired_with[other_id] = {
                        "matched_pairs": matched,
                        "matched_pair_count": len(matched),
                        "excluded_pairs_a": excluded_a,
                        "excluded_pairs_b": excluded_b,
                        "a_mean": a_mean,
                        "b_mean": b_mean,
                    }
                summary_metric = {
                    "mean": row.get("score"),
                    "score": row.get("score"),
                    "count": row.get("result_count", 0),
                    "run_count": row.get("run_count", 0),
                    "unique_run_count": row.get("unique_run_count", 0),
                    "coverage": row.get("coverage"),
                    "contributing_run_ids": row.get("contributing_run_ids") or [],
                    "source_digests": row.get("source_digests") or [],
                    "source_digest": row.get("source_digest"),
                    "source_selection_required": row.get(
                        "source_selection_required", False
                    ),
                    "paired_with": paired_with,
                }
                summary["metrics"][metric] = summary_metric
            if first_row is not None:
                summary.update(
                    {
                        "name": first_row.get("name"),
                        "model_name": first_row.get("model_name"),
                        "quantization": first_row.get("quantization"),
                        "result_count": first_row.get("result_count", 0),
                        "run_count": first_row.get("run_count", 0),
                        "coverage": first_row.get("coverage"),
                    }
                )
            else:
                expected_groups = games or []
                summary["coverage"] = {
                    "groups_present": [],
                    "groups_missing": expected_groups,
                    "complete": not expected_groups,
                    "games_present": [],
                    "games_missing": sorted(expected_groups),
                    "missing_games": sorted(expected_groups),
                }
            summary["paired_pairs"] = []
            summary["excluded_pairs"] = []
            result[experiment_id] = summary
        if any(selection.get("aggregation_required") for selection in selections.values()):
            result["aggregation_required"] = True
            available = []
            for selection in selections.values():
                available.extend(selection.get("available_groups") or [])
            deduped = {
                (item.get("dataset"), item.get("split"), item.get("game")): item
                for item in available
            }
            result["available_groups"] = list(deduped.values())
        return result
    selection = _apply_selection(None, dataset, split, game)
    rows = _result_rows(
        store,
        root_id=None,
        include_invalid=include_invalid,
        filters=selection,
        include_incomplete=include_incomplete or include_all_statuses,
        statuses=statuses,
    )
    rows = [row for row in rows if row["experiment_id"] in ids]
    digest_by_run = {
        row.get("run_id"): row.get("source_digest")
        for row in rows
        if row.get("run_id") is not None
    }
    group_keys = sorted({_group_key(row) for row in rows}, key=_group_sort_key)
    mixed = len(group_keys) > 1
    result = {}
    for experiment_id in ids:
        exp_rows = [row for row in rows if row["experiment_id"] == experiment_id]
        meta = {}
        for row in exp_rows:
            meta.setdefault(experiment_id, row)
        run_count = len(
            {row["run_id"] for row in exp_rows if row.get("run_id") is not None}
        )
        summary: dict = {
            "metrics": {},
            "result_count": len(exp_rows),
            "run_count": run_count,
            "unique_run_count": run_count,
        }
        if experiment_id in meta:
            row = meta[experiment_id]
            summary.update(
                {
                    "name": row.get("name"),
                    "model_name": row.get("model_name"),
                    "quantization": row.get("quantization"),
                }
            )
        present_groups = {_group_key(row) for row in exp_rows}
        summary["coverage"] = _coverage(group_keys, present_groups)
        metric_coverage = {}
        for metric in metrics:
            entries = _metric_entries(exp_rows, metric).get(experiment_id, [])
            present = {group_key for _, _, group_key in entries}
            metric_coverage[metric] = _coverage(group_keys, present)
        summary["metric_coverage"] = metric_coverage
        summary["coverage_by_metric"] = metric_coverage
        if mixed:
            groups_payload = {}
            for group_key in group_keys:
                group_rows = [row for row in exp_rows if _group_key(row) == group_key]
                entry: dict = _group_fields(group_key)
                entry["result_count"] = len(group_rows)
                group_run_count = len(
                    {
                        row["run_id"]
                        for row in group_rows
                        if row.get("run_id") is not None
                    }
                )
                entry["run_count"] = group_run_count
                entry["unique_run_count"] = group_run_count
                entry["metrics"] = {}
                for metric in metrics:
                    pairs = _metric_entries(group_rows, metric).get(experiment_id, [])
                    values = [value for value, _, _ in pairs]
                    if values:
                        summary_metric = _summary(values)
                        run_ids = sorted(
                            {
                                run_id
                                for _, run_id, _ in pairs
                                if run_id is not None
                            }
                        )
                        metric_run_count = len(run_ids)
                        summary_metric["run_count"] = metric_run_count
                        summary_metric["unique_run_count"] = metric_run_count
                        summary_metric["contributing_run_ids"] = run_ids
                        digests = sorted(
                            {
                                digest_by_run.get(run_id)
                                for run_id in run_ids
                                if digest_by_run.get(run_id)
                            }
                        )
                        summary_metric["source_digests"] = digests
                        summary_metric["source_digest"] = (
                            digests[0] if len(digests) == 1 else None
                        )
                        summary_metric["source_selection_required"] = len(digests) > 1
                        entry["metrics"][metric] = summary_metric
                    else:
                        entry["metrics"][metric] = None
                groups_payload[_group_id(group_key)] = entry
            summary["groups"] = groups_payload
        if not mixed or aggregation is not None:
            for metric in metrics:
                pairs = _metric_entries(exp_rows, metric).get(experiment_id, [])
                values = [value for value, _, _ in pairs]
                if values:
                    summary_metric = _summary(values)
                    run_ids = sorted(
                        {run_id for _, run_id, _ in pairs if run_id is not None}
                    )
                    metric_run_count = len(run_ids)
                    summary_metric["run_count"] = metric_run_count
                    summary_metric["unique_run_count"] = metric_run_count
                    summary_metric["contributing_run_ids"] = run_ids
                    digests = sorted(
                        {
                            digest_by_run.get(run_id)
                            for run_id in run_ids
                            if digest_by_run.get(run_id)
                        }
                    )
                    summary_metric["source_digests"] = digests
                    summary_metric["source_digest"] = (
                        digests[0] if len(digests) == 1 else None
                    )
                    summary_metric["source_selection_required"] = len(digests) > 1
                    summary["metrics"][metric] = summary_metric
                else:
                    summary["metrics"][metric] = None
        result[experiment_id] = summary
    return result


def compare_paired(
    store: Store,
    experiment_ids: list[str],
    metric: str = "score",
    *,
    include_invalid: bool = False,
    include_incomplete: bool = False,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    games: list[str] | None = None,
) -> dict:
    ids = list(dict.fromkeys(experiment_ids))
    if len(ids) < 2:
        raise ValueError("compare_paired needs at least two experiment IDs")
    rows = _result_rows(
        store,
        root_id=None,
        include_invalid=include_invalid,
        filters=_apply_selection(None, dataset, split, game),
        include_incomplete=include_incomplete,
        statuses=None,
    )
    rows = [row for row in rows if row["experiment_id"] in set(ids)]
    if games is not None:
        wanted = set(games)
        rows = [row for row in rows if row.get("game") in wanted]
    records = _metric_records(rows, metric)
    by_exp: dict[str, dict[tuple, float]] = {}
    for experiment_id in ids:
        by_pair: dict[tuple, list[float]] = {}
        for record in records.get(experiment_id, []):
            pair_key = (*record["group_key"], record.get("seed"))
            by_pair.setdefault(pair_key, []).append(record["value"])
        by_exp[experiment_id] = {
            key: statistics.fmean(values) for key, values in by_pair.items()
        }
    pairs = []
    for index, a_id in enumerate(ids):
        for b_id in ids[index + 1 :]:
            a_pairs = by_exp.get(a_id, {})
            b_pairs = by_exp.get(b_id, {})
            matched = sorted(
                set(a_pairs) & set(b_pairs),
                key=lambda key: tuple(str(item) for item in key),
            )
            excluded_a = sorted(
                set(a_pairs) - set(b_pairs),
                key=lambda key: tuple(str(item) for item in key),
            )
            excluded_b = sorted(
                set(b_pairs) - set(a_pairs),
                key=lambda key: tuple(str(item) for item in key),
            )
            a_mean = (
                statistics.fmean([a_pairs[key] for key in matched])
                if matched
                else None
            )
            b_mean = (
                statistics.fmean([b_pairs[key] for key in matched])
                if matched
                else None
            )
            pairs.append(
                {
                    "a": a_id,
                    "b": b_id,
                    "matched_pairs": matched,
                    "matched_pair_count": len(matched),
                    "excluded_pairs_a": excluded_a,
                    "excluded_pairs_b": excluded_b,
                    "a_mean": a_mean,
                    "b_mean": b_mean,
                    "delta": (
                        a_mean - b_mean
                        if a_mean is not None and b_mean is not None
                        else None
                    ),
                }
            )
    return {"metric": metric, "experiment_ids": ids, "pairs": pairs}


def generate_report(store: Store, root_id: str) -> dict:
    settings = store.settings
    settings.ensure_dirs()
    subtree = service.get_subtree(store, root_id)
    lineage = service.get_lineage(store, root_id, depth=10)
    all_experiments = [service.get_experiment(store, item["id"]) for item in subtree]
    lines = [f"# Research report: {root_id}", "", f"Generated: {now()}", ""]

    lines.extend(["## Research memory", "", memory.get_research_context(settings), ""])
    lines.extend(["## Experiments", ""])
    for exp in all_experiments:
        lines.append(f"### {exp['id']} — {exp.get('name') or ''}".rstrip(" —"))
        fields = [
            ("status", exp.get("status")),
            ("theme", exp.get("theme")),
            ("model", exp.get("model_name")),
            ("model_type", exp.get("model_type")),
            ("quantization", exp.get("quantization")),
            ("algorithm", exp.get("algorithm")),
            ("hypothesis", exp.get("hypothesis")),
            ("motivation", exp.get("motivation")),
            ("observations", exp.get("observations")),
            ("conclusion", exp.get("conclusion")),
            ("limitations", exp.get("limitations")),
            ("next_steps", exp.get("next_steps")),
        ]
        for label, value in fields:
            if value:
                lines.append(f"- **{label}**: {value}")
        parents = exp.get("parents") or []
        if parents:
            lines.append(f"- **parents**: {', '.join(parents)}")
        runs = service.list_runs(store, exp["id"])
        lines.append(f"- **runs**: {len(runs)}")
        artifacts = _experiment_artifacts(store, exp["id"])
        lines.append(f"- **artifacts**: {len(artifacts)}")
        lines.append("")

    metric_names = list_metrics(store)
    metric = "score" if "score" in metric_names else (metric_names[0] if metric_names else None)
    if metric:
        lines.extend([f"## Leaderboard ({metric})", ""])
        board = leaderboard(store, root_id=root_id, metric=metric, include_invalid=False)
        has_group_fields = any(
            row.get(field) is not None for row in board for field in GROUP_FIELDS
        )
        if has_group_fields:
            lines.append("| Group | Experiment | Results | Runs | Mean | Median | Min | Max |")
            lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        else:
            lines.append("| Experiment | Results | Runs | Mean | Median | Min | Max |")
            lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for row in board:
            group_bits = [
                f"{field}={row.get(field)}"
                for field in GROUP_FIELDS
                if row.get(field) is not None
            ]
            group_label = ", ".join(group_bits) or "all"
            experiment_cell = (
                f"| {group_label} | {row['experiment_id']} |"
                if has_group_fields
                else f"| {row['experiment_id']} |"
            )
            lines.append(
                f"{experiment_cell} {row.get('result_count', row['count'])} | "
                f"{row.get('run_count', row['count'])} | "
                f"{row['mean']:.4g} | {row['median']:.4g} | "
                f"{row['min']:.4g} | {row['max']:.4g} |"
            )
        coverage_notes = sorted(
            {
                (
                    row["experiment_id"],
                    tuple(row["coverage"]["groups_missing"]),
                )
                for row in board
                if row.get("coverage", {}).get("groups_missing")
            }
        )
        if coverage_notes:
            lines.append("")
            lines.append("Coverage gaps:")
            for experiment_id, missing in coverage_notes:
                lines.append(f"- {experiment_id}: missing {', '.join(missing)}")
        lines.append("")

    if lineage["edges"]:
        lines.extend(["## Lineage", ""])
        for edge in lineage["edges"]:
            lines.append(f"- {edge['child']} -> {edge['parent']}")
        lines.append("")

    content = "\n".join(lines).strip() + "\n"
    path = settings.reports_dir / f"{root_id}.md"
    path.write_text(content, encoding="utf-8")
    return {"path": str(path), "report": content}


def _experiment_artifacts(store: Store, experiment_id: str) -> list[dict]:
    from . import artifacts

    return artifacts.list_artifacts(store, experiment_id)
