import json

from ..experiments_tracker import artifacts
from . import figures


HISTORY_COLUMNS = (
    "source, run_id, tag, step, wall_time, value, axis, segment, sequence, "
    "source_file, axis_extra_json, import_version"
)


def _escape(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def resolve_history_data(store, panel: dict, *, limit: int = 5000) -> dict:
    artifact_sha = (
        panel.get("artifact_sha256")
        or panel.get("history_artifact")
        or panel.get("artifact")
    )
    if not artifact_sha:
        return {
            "kind": "history",
            "available": False,
            "reason": "No history artifact is bound to this panel.",
            "series": [],
        }
    tag = panel.get("tag")
    run_id = panel.get("run_id")
    segment = panel.get("segment")
    axis = panel.get("axis") or panel.get("x_axis") or "step"
    clauses = []
    if tag is not None:
        clauses.append(f"tag = {_escape(tag)}")
    if run_id is not None:
        clauses.append(f"run_id = {_escape(run_id)}")
    if segment is not None:
        clauses.append(f"segment = {_escape(segment)}")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        f"SELECT {HISTORY_COLUMNS} FROM data{where} "
        "ORDER BY run_id, tag, segment, sequence"
    )
    try:
        result = artifacts.query_parquet(
            store, artifact_sha, sql, limit=limit
        )
    except (ValueError, FileNotFoundError, KeyError) as exc:
        return {
            "kind": "history",
            "available": False,
            "reason": f"History artifact unavailable: {exc}",
            "series": [],
            "artifact_sha256": artifact_sha,
        }
    rows = result.get("rows") or []
    series_map = {}
    for row in rows:
        segment_value = row.get("segment")
        key = (row.get("run_id"), row.get("tag"), segment_value)
        series_map.setdefault(key, {"x": [], "y": [], "rows": []})
        x_value = row.get("step")
        if axis == "wall_time":
            x_value = row.get("wall_time")
        elif axis not in {None, "", "step"}:
            try:
                extras = json.loads(row.get("axis_extra_json") or "{}")
            except json.JSONDecodeError:
                extras = {}
            x_value = extras.get(axis, row.get("step"))
        series_map[key]["x"].append(x_value)
        series_map[key]["y"].append(row.get("value"))
        series_map[key]["rows"].append(row)
    series = [
        {
            "run_id": key[0],
            "tag": key[1],
            "segment": key[2],
            "axis": axis,
            "x": data["x"],
            "y": data["y"],
            "rows": data["rows"],
        }
        for key, data in series_map.items()
    ]
    return {
        "kind": "history",
        "available": bool(series),
        "reason": None if series else "No matching history rows.",
        "artifact_sha256": artifact_sha,
        "columns": list(rows[0].keys()) if rows else [],
        "series": series,
        "rows": rows,
        "axis": axis,
    }


def _selected_ids(panel, state, snapshots, selected_ids):
    if selected_ids is not None:
        return [item for item in selected_ids if item in snapshots]
    if panel.get("pinned_ids") is not None:
        return [item for item in panel.get("pinned_ids") if item in snapshots]
    return [
        item for item in (state.get("selection") or {}).get("ids") or [] if item in snapshots
    ]


def resolve_samples_data(
    state,
    panel: dict,
    snapshots: dict,
    *,
    selected_ids=None,
) -> dict:
    ids = _selected_ids(panel, state, snapshots, selected_ids)
    metrics = panel.get("metrics") or []
    fields = panel.get("fields") or []
    metric = None
    if metrics:
        metric = metrics[0]
    elif fields:
        field = fields[0]
        if field.startswith("metrics."):
            metric = field[len("metrics.") :]
    if not metric:
        return {
            "kind": "samples",
            "available": False,
            "reason": "No metric or sample source is configured for this panel.",
            "values": [],
            "source_ids": [],
        }
    explicit_means = (
        panel.get("source") in {"experiment_mean", "experiment_means"}
        or panel.get("aggregate") in {"experiment_mean", "experiment_means"}
    )
    values = []
    source_ids = []
    if explicit_means:
        for experiment_id in ids:
            snapshot = snapshots.get(experiment_id) or {}
            value = (snapshot.get("metrics") or {}).get(metric)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                values.append(float(value))
                source_ids.append(experiment_id)
    else:
        for experiment_id in ids:
            snapshot = snapshots.get(experiment_id) or {}
            for observation in (snapshot.get("metric_observations") or {}).get(
                metric, []
            ):
                values.append(observation["value"])
                if observation.get("run_id") is not None:
                    source_ids.append(observation["run_id"])
    return {
        "kind": "samples",
        "available": bool(values),
        "reason": None if values else "No sample observations are available.",
        "metric": metric,
        "values": values,
        "source_ids": sorted(set(source_ids)),
        "aggregation": "explicit_experiment_means" if explicit_means else "raw_observations",
    }


def resolve_categorical_data(
    state,
    panel: dict,
    snapshots: dict,
    *,
    selected_ids=None,
) -> dict:
    ids = _selected_ids(panel, state, snapshots, selected_ids)
    fields = panel.get("fields") or []
    if not fields:
        return {
            "kind": "categorical",
            "available": False,
            "reason": "Categorical panels require one or two fields.",
            "rows": [],
        }
    rows = []
    for experiment_id in ids:
        snapshot = snapshots.get(experiment_id) or {}
        row = {"experiment_id": experiment_id}
        for field in fields:
            if field.startswith("config."):
                current = snapshot.get("config") or {}
                for part in field[len("config.") :].split("."):
                    current = current.get(part) if isinstance(current, dict) else None
            elif field.startswith("metrics."):
                current = (snapshot.get("metrics") or {}).get(field[len("metrics.") :])
            else:
                current = snapshot.get(field)
            row[field] = current
        rows.append(row)
    if len(fields) == 1:
        from . import metrics as metric_model

        values = [row.get(fields[0]) for row in rows if row.get(fields[0]) is not None]
        table = metric_model.frequency_counts(values)
        return {
            "kind": "categorical",
            "available": bool(values),
            "reason": None if values else "No categorical values are available.",
            "columns": fields,
            "frequency": table["rows"],
            "rows": rows,
            "crosstab": None,
        }
    crosstab = figures.crosstab_counts(rows, fields[0], fields[1])
    return {
        "kind": "categorical",
        "available": bool(crosstab["total"]),
        "reason": None if crosstab["total"] else "No categorical observations are available.",
        "columns": fields,
        "crosstab": crosstab,
        "rows": rows,
    }


def resolve_panel_data(
    store,
    state: dict,
    panel: dict,
    snapshots: dict,
    *,
    selected_ids=None,
) -> dict:
    kind = panel.get("kind")
    if kind in {"line", "points", "history"} and (
        panel.get("artifact_sha256")
        or panel.get("history_artifact")
        or panel.get("artifact")
        or panel.get("history")
    ):
        return resolve_history_data(store, panel)
    if kind in {"histogram", "box", "violin", "cdf"}:
        return resolve_samples_data(
            state, panel, snapshots, selected_ids=selected_ids
        )
    if kind in {
        "frequency",
        "frequency_bars",
        "stacked_bars",
        "contingency",
    }:
        return resolve_categorical_data(
            state, panel, snapshots, selected_ids=selected_ids
        )
    return {
        "kind": kind,
        "available": False,
        "reason": "Panel data resolver is not defined for this panel kind.",
    }


def build_panel_figure(store, state: dict, panel: dict, snapshots: dict, *, selected_ids=None):
    resolved = resolve_panel_data(
        store, state, panel, snapshots, selected_ids=selected_ids
    )
    if not resolved.get("available"):
        return None, resolved
    kind = panel.get("kind")
    if kind == "cdf":
        return figures.build_cdf_figure(
            resolved["values"], name=str(panel.get("id") or "empirical_cdf")
        ), resolved
    if kind == "histogram":
        return figures.build_histogram_figure(
            resolved["values"],
            bins=panel.get("bins"),
            bins_count=int(panel.get("bins_count") or 10),
            name=str(panel.get("id") or "samples"),
        ), resolved
    if kind in {"line", "points", "history"} and resolved.get("kind") == "history":
        return figures.build_history_figure(
            resolved["series"], title=str(panel.get("id") or "Metric history")
        ), resolved
    if kind == "stacked_bars" and resolved.get("crosstab"):
        return figures.build_stacked_bar_figure(
            resolved["crosstab"], title=str(panel.get("id") or "Categorical counts")
        ), resolved
    if kind in {"frequency", "frequency_bars"}:
        if resolved.get("crosstab"):
            return figures.build_stacked_bar_figure(
                resolved["crosstab"], title=str(panel.get("id") or "Categorical counts")
            ), resolved
        return figures.build_frequency_figure(
            resolved.get("frequency") or [], title=str(panel.get("id") or "Frequency")
        ), resolved
    if kind == "contingency" and resolved.get("crosstab"):
        return None, resolved
    return None, resolved
