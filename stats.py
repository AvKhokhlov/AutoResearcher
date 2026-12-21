import json
import statistics

from . import memory, service
from .db import Store, now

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
        grouped.setdefault(row["experiment_id"], []).append(
            (float(value), row.get("run_id"), _group_key(row))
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
               r.assessment AS assessment,
               s.dataset AS dataset, s.split AS split, s.game AS game,
               s.created_at AS result_created_at, properties(s) AS s
        ORDER BY e.id, r.created_at, s.created_at
        """,
        **params,
    )
    result = []
    for row in rows:
        if allowed_statuses is not None and row.get("run_status") not in allowed_statuses:
            continue
        if not include_invalid and row["assessment"] in {"invalid", "disputed"}:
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
    aggregation: str | None = None,
) -> list[dict]:
    if aggregation not in (None, "mean", "pooled"):
        raise ValueError("aggregation must be None, 'mean' or 'pooled'")
    selection = _apply_selection(filters, dataset, split, game)
    rows = _result_rows(
        store,
        root_id,
        include_invalid,
        selection,
        include_incomplete=include_incomplete or include_all_statuses,
        statuses=statuses,
    )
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
    aggregation: str | None = None,
) -> dict:
    if aggregation not in (None, "mean", "pooled"):
        raise ValueError("aggregation must be None, 'mean' or 'pooled'")
    ids = list(dict.fromkeys(experiment_ids))
    if not ids:
        raise ValueError("experiment_ids must not be empty")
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
                        metric_run_count = len(
                            {run_id for _, run_id, _ in pairs if run_id is not None}
                        )
                        summary_metric["run_count"] = metric_run_count
                        summary_metric["unique_run_count"] = metric_run_count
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
                    metric_run_count = len(
                        {run_id for _, run_id, _ in pairs if run_id is not None}
                    )
                    summary_metric["run_count"] = metric_run_count
                    summary_metric["unique_run_count"] = metric_run_count
                    summary["metrics"][metric] = summary_metric
                else:
                    summary["metrics"][metric] = None
        result[experiment_id] = summary
    return result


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
