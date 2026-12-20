import json
import statistics

from . import memory, service
from .db import Store, now


def _metric_values(rows: list[dict], metric: str) -> dict[str, list[float]]:
    grouped: dict[str, list[float]] = {}
    for row in rows:
        props = row["s"]
        metrics = json.loads(props.get("metrics_json") or "{}")
        value = metrics.get(metric)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        grouped.setdefault(row["experiment_id"], []).append(float(value))
    return grouped


def _summary(values: list[float]) -> dict:
    return {
        "count": len(values),
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "std": statistics.stdev(values) if len(values) > 1 else None,
        "min": min(values),
        "max": max(values),
    }


def _result_rows(
    store: Store,
    root_id: str | None = None,
    include_invalid: bool = False,
    filters: dict | None = None,
) -> list[dict]:
    filters = filters or {}
    project = store.settings.project
    params = {"project": project}
    if root_id:
        service._require_experiment(store, root_id)
        match = (
            "MATCH (root:Experiment {uid: $root_uid})"
            "<-[:DERIVED_FROM*0..20]-(e:Experiment {project: $project}) "
            "MATCH (e)-[:HAS_RUN]->(r:Run)-[:HAS_RESULT]->(s:Result)"
        )
        params["root_uid"] = f"{project}:{root_id}"
    else:
        match = (
            "MATCH (e:Experiment {project: $project})"
            "-[:HAS_RUN]->(r:Run)-[:HAS_RESULT]->(s:Result)"
        )
    rows = store.read(
        match
        + """
        RETURN e.id AS experiment_id, e.name AS name,
               e.model_name AS model_name, e.model_type AS model_type,
               e.quantization AS quantization, e.algorithm AS algorithm,
               e.theme AS theme, r.id AS run_id, r.assessment AS assessment,
               s.dataset AS dataset, s.split AS split, s.game AS game,
               s.created_at AS result_created_at, properties(s) AS s
        ORDER BY e.id, r.created_at, s.created_at
        """,
        **params,
    )
    result = []
    for row in rows:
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
    rows = _result_rows(store, include_invalid=True)
    metrics: set[str] = set()
    for row in rows:
        try:
            metrics.update(json.loads(row["s"].get("metrics_json") or "{}").keys())
        except json.JSONDecodeError:
            continue
    return sorted(metrics)


def leaderboard(
    store: Store,
    root_id: str | None = None,
    metric: str = "score",
    include_invalid: bool = False,
    filters: dict | None = None,
    limit: int = 100,
) -> list[dict]:
    rows = _result_rows(store, root_id, include_invalid, filters)
    grouped = _metric_values(rows, metric)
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
    for experiment_id, values in grouped.items():
        item = dict(meta[experiment_id])
        item.update({"metric": metric, **_summary(values)})
        board.append(item)
    board.sort(
        key=lambda x: (x["mean"] is None, -(x["mean"] or 0), x["experiment_id"])
    )
    return board[: max(1, min(int(limit), 500))]


def compare_experiments(
    store: Store,
    experiment_ids: list[str],
    metrics: list[str],
    include_invalid: bool = False,
) -> dict:
    ids = list(dict.fromkeys(experiment_ids))
    if not ids:
        raise ValueError("experiment_ids must not be empty")
    rows = _result_rows(store, root_id=None, include_invalid=include_invalid)
    rows = [row for row in rows if row["experiment_id"] in ids]
    meta = {}
    for row in rows:
        meta.setdefault(row["experiment_id"], row)
    result = {}
    for experiment_id in ids:
        summary = {"metrics": {}}
        if experiment_id in meta:
            row = meta[experiment_id]
            summary.update(
                {
                    "name": row.get("name"),
                    "model_name": row.get("model_name"),
                    "quantization": row.get("quantization"),
                    "result_count": sum(
                        1 for r in rows if r["experiment_id"] == experiment_id
                    ),
                }
            )
        for metric in metrics:
            values = _metric_values(
                [r for r in rows if r["experiment_id"] == experiment_id], metric
            ).get(experiment_id, [])
            summary["metrics"][metric] = _summary(values) if values else None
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
        lines.append("| Experiment | Runs | Mean | Median | Min | Max |")
        lines.append("|---|---:|---:|---:|---:|---:|")
        for row in board:
            lines.append(
                f"| {row['experiment_id']} | {row['count']} | "
                f"{row['mean']:.4g} | {row['median']:.4g} | "
                f"{row['min']:.4g} | {row['max']:.4g} |"
            )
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
