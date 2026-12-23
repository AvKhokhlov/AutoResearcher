import fcntl
import hashlib
import json
import math
import os
import re
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from ..experiments_tracker import stats
from ..db import Store, canonical_json, content_hash, now
from ..visualisers.metrics import (
    check_visualizer_compatibility,
    metric_definition_from_state,
    visualizer_capabilities,
)

SCHEMA_VERSION = 1
DEFAULT_WORKSPACE = "main"
DEFAULT_LOCK_TIMEOUT = float(os.environ.get("AUTORESEARCH_DASHBOARD_LOCK_TIMEOUT", "2.0"))
FAILPOINTS = set()
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PANEL_KINDS = {
    "lineage",
    "tree",
    "table",
    "heatmap",
    "radar",
    "line",
    "points",
    "histogram",
    "box",
    "violin",
    "cdf",
    "frequency_bars",
    "frequency",
    "stacked_bars",
    "contingency",
}
_METADATA_FIELDS = {
    "id",
    "name",
    "description",
    "theme",
    "status",
    "hypothesis",
    "motivation",
    "observations",
    "conclusion",
    "limitations",
    "next_steps",
    "model_name",
    "model_type",
    "quantization",
    "algorithm",
    "config_hash",
    "created_at",
    "updated_at",
    "parents",
    "workspace_id",
}


class DashboardError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        return {
            "ok": False,
            "error": self.code,
            "code": self.code,
            "message": self.message,
            **self.details,
        }


def _failpoint(stage: str) -> None:
    env_failpoints = {
        item.strip()
        for item in os.environ.get("AUTORESEARCH_DASHBOARD_FAILPOINT", "").split(",")
        if item.strip()
    }
    if stage in FAILPOINTS or stage in env_failpoints or "all" in FAILPOINTS:
        raise RuntimeError(f"Injected dashboard failure: {stage}")


def _settings_and_store(target, store=None):
    if isinstance(target, Store):
        return target.settings, target
    return target, store


def _safe_id(value: str, kind: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise DashboardError(
            "invalid_identifier",
            f"Unsafe {kind}: {value!r}. Use a safe identifier without path separators.",
            {"identifier": value, "kind": kind},
        )
    return value


def validate_workspace_id(workspace_id: str) -> str:
    return _safe_id(workspace_id, "workspace_id")


def _live_dir(settings) -> Path:
    return settings.root / "dashboards" / "live"


def _workspace_dir(settings, workspace_id: str) -> Path:
    return _live_dir(settings) / validate_workspace_id(workspace_id)


def _saved_dir(settings) -> Path:
    return settings.root / "dashboards" / "saved"


def _live_path(settings, workspace_id: str) -> Path:
    return _workspace_dir(settings, workspace_id) / "state.json"


def _lock_path(settings, workspace_id: str) -> Path:
    return _workspace_dir(settings, workspace_id) / "lock"


def _previous_path(settings, workspace_id: str) -> Path:
    return _workspace_dir(settings, workspace_id) / "previous.json"


def _legacy_live_path(settings, workspace_id: str) -> Path:
    return _live_dir(settings) / f"{validate_workspace_id(workspace_id)}.json"


def _legacy_previous_path(settings, workspace_id: str) -> Path:
    return _live_dir(settings) / f"{validate_workspace_id(workspace_id)}.previous.json"


def _saved_lock_path(settings, name: str) -> Path:
    return _saved_dir(settings) / ".locks" / f"{_safe_id(name, 'saved view name')}.lock"


def _saved_path(settings, name: str) -> Path:
    safe_name = _safe_id(name, "saved view name")
    path = (_saved_dir(settings) / f"{safe_name}.json").resolve()
    saved_root = _saved_dir(settings).resolve()
    if saved_root not in path.parents:
        raise DashboardError("invalid_identifier", f"Unsafe saved view path: {name!r}")
    return path


def default_workspace_state(project_id: str, workspace_id: str = DEFAULT_WORKSPACE) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "project_id": project_id,
        "workspace_id": workspace_id,
        "generation": str(uuid.uuid4()),
        "revision": 0,
        "updated_at": now(),
        "updated_by": "initialize",
        "selection": {
            "scope": {"root": None, "include_root": True, "max_depth": None},
            "mode": "explicit",
            "ids": [],
            "filters": {},
        },
        "reference": {"mode": "parent", "parent_by_child": {}},
        "panels": [
            {
                "id": "tree",
                "kind": "lineage",
                "display": "compact",
                "fields": ["config.model", "quantization"],
                "show_delta": True,
                "follow_selection": True,
            },
            {
                "id": "values",
                "kind": "table",
                "follow_selection": True,
                "fields": ["config.model", "quantization"],
            },
        ],
        "layout": [["tree", "values"]],
        "metric_definitions": {},
    }


def _reject_constant(value):
    raise ValueError(f"Non-finite JSON number is not allowed: {value}")


def _parse_json_text(text: str, path: Path):
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except (ValueError, json.JSONDecodeError) as exc:
        raise DashboardError(
            "malformed_state",
            f"Malformed dashboard JSON in {path.name}: {exc}",
            {"path": str(path), "recovery_available": True},
        ) from exc


def _validate_finite(value, path: str = "$") -> None:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise DashboardError("invalid_state", f"Non-finite number at {path}", {"path": path})
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_finite(item, f"{path}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _validate_finite(item, f"{path}.{key}")
        return
    raise DashboardError("invalid_state", f"Unsupported JSON value at {path}")


def _validate_panel(panel: dict, index: int, available_metrics: set | None) -> None:
    if not isinstance(panel, dict):
        raise DashboardError("invalid_panel", f"Panel {index} must be an object")
    panel_id = _safe_id(panel.get("id"), "panel id") if panel.get("id") else None
    if not panel_id:
        raise DashboardError("invalid_panel", f"Panel {index} needs an id")
    kind = panel.get("kind")
    if kind not in _PANEL_KINDS:
        raise DashboardError(
            "invalid_panel",
            f"Panel {panel_id!r} has unknown kind {kind!r}",
            {"panel_id": panel_id, "kind": kind},
        )
    if "fields" in panel:
        fields = panel["fields"]
        if not isinstance(fields, list) or any(
            not isinstance(item, str) or not item for item in fields
        ):
            raise DashboardError(
                "invalid_field",
                f"Panel {panel_id!r} fields must be non-empty strings",
                {"panel_id": panel_id},
            )
        for field in fields:
            if field.startswith("metrics."):
                metric_name = field[len("metrics.") :]
                _validate_metric_reference(metric_name, available_metrics, panel_id)
            elif field.startswith("config."):
                tail = field[len("config.") :]
                if not tail or any(not part for part in tail.split(".")):
                    raise DashboardError(
                        "invalid_field",
                        f"Invalid configuration field path {field!r}",
                        {"panel_id": panel_id, "field": field},
                    )
            elif field not in _METADATA_FIELDS:
                raise DashboardError(
                    "invalid_field",
                    f"Unknown field path {field!r}",
                    {"panel_id": panel_id, "field": field},
                )
    if "metrics" in panel:
        metrics = panel["metrics"]
        if not isinstance(metrics, list) or any(
            not isinstance(item, str) or not item for item in metrics
        ):
            raise DashboardError(
                "invalid_metric",
                f"Panel {panel_id!r} metrics must be non-empty strings",
                {"panel_id": panel_id},
            )
        for metric_name in metrics:
            _validate_metric_reference(metric_name, available_metrics, panel_id)
    if "pinned_ids" in panel:
        pinned_ids = panel["pinned_ids"]
        if not isinstance(pinned_ids, list) or any(
            not isinstance(item, str) for item in pinned_ids
        ):
            raise DashboardError(
                "invalid_selection",
                f"Panel {panel_id!r} pinned_ids must be strings",
                {"panel_id": panel_id},
            )
    if panel.get("display") is not None and not isinstance(panel.get("display"), str):
        raise DashboardError("invalid_panel", f"Panel {panel_id!r} display must be a string")
    if panel.get("kind") == "radar" and "bounds" in panel:
        bounds = panel["bounds"]
        if isinstance(bounds, (list, tuple)):
            if len(bounds) == 2:
                if not all(
                    isinstance(item, (int, float)) and not isinstance(item, bool) for item in bounds
                ):
                    raise DashboardError("invalid_panel", "Radar bounds must be numbers")
                if float(bounds[0]) == float(bounds[1]):
                    raise DashboardError("invalid_panel", "Radar bounds must not be degenerate")
                if float(bounds[1]) < float(bounds[0]):
                    raise DashboardError(
                        "invalid_panel", "Radar upper bound must be >= lower bound"
                    )
            else:
                raise DashboardError("invalid_panel", "Radar bounds must have two values")
        elif isinstance(bounds, dict):
            for key, value in bounds.items():
                if (
                    not isinstance(value, (list, tuple))
                    or len(value) != 2
                    or float(value[0]) == float(value[1])
                ):
                    raise DashboardError("invalid_panel", f"Invalid radar bounds for axis {key!r}")
        else:
            raise DashboardError("invalid_panel", "Radar bounds must be a list or mapping")
    if panel.get("direction") is not None and panel.get("direction") not in {"max", "min"}:
        raise DashboardError("invalid_panel", "Panel direction must be 'max' or 'min'")
    if panel.get("aggregation") not in (None, "mean", "pooled", "macro_mean"):
        raise DashboardError("invalid_panel", "Panel aggregation is not supported")
    if panel.get("games") is not None and (
        not isinstance(panel["games"], list)
        or any(not isinstance(item, str) for item in panel["games"])
    ):
        raise DashboardError("invalid_panel", "Panel games must be a list of strings")
    if panel.get("require_full_coverage") is not None and not isinstance(
        panel["require_full_coverage"], bool
    ):
        raise DashboardError("invalid_panel", "require_full_coverage must be boolean")


def _validate_metric_reference(
    metric_name: str, available_metrics: set | None, panel_id: str
) -> None:
    if available_metrics is None:
        return
    if metric_name.endswith("*"):
        prefix = metric_name[:-1]
        if not any(item.startswith(prefix) for item in available_metrics):
            raise DashboardError(
                "unknown_metric",
                f"Panel {panel_id!r} references unknown metric pattern {metric_name!r}",
                {"panel_id": panel_id, "metric": metric_name},
            )
        return
    if metric_name not in available_metrics:
        raise DashboardError(
            "unknown_metric",
            f"Panel {panel_id!r} references unknown metric {metric_name!r}",
            {"panel_id": panel_id, "metric": metric_name},
        )


def _validate_selection(selection: dict, known_ids: set | None) -> None:
    if not isinstance(selection, dict):
        raise DashboardError("invalid_selection", "selection must be an object")
    mode = selection.get("mode", "explicit")
    if mode not in {"explicit", "query"}:
        raise DashboardError("invalid_selection", "selection.mode must be explicit or query")
    ids = selection.get("ids", [])
    if not isinstance(ids, list) or any(not isinstance(item, str) for item in ids):
        raise DashboardError("invalid_selection", "selection.ids must be strings")
    for item in ids:
        _safe_id(item, "experiment id")
        if known_ids is not None and item not in known_ids:
            raise DashboardError("unknown_experiment", f"Unknown experiment in selection: {item!r}")
    scope = selection.get("scope") or {}
    if not isinstance(scope, dict):
        raise DashboardError("invalid_selection", "selection.scope must be an object")
    root = scope.get("root")
    if root is not None:
        _safe_id(root, "scope root")
        if known_ids is not None and root not in known_ids:
            raise DashboardError("unknown_experiment", f"Unknown scope root: {root!r}")
    max_depth = scope.get("max_depth")
    if max_depth is not None and (not isinstance(max_depth, int) or max_depth < 0):
        raise DashboardError(
            "invalid_selection", "selection.scope.max_depth must be a non-negative integer"
        )
    filters = selection.get("filters") or {}
    if not isinstance(filters, dict):
        raise DashboardError("invalid_selection", "selection.filters must be an object")


def _validate_reference(reference: dict, known_ids: set | None) -> None:
    if not isinstance(reference, dict):
        raise DashboardError("invalid_reference", "reference must be an object")
    mode = reference.get("mode", "parent")
    if mode not in {"parent", "root", "baseline", "pinned", "absolute", "none"}:
        raise DashboardError(
            "invalid_reference",
            f"Unknown reference mode: {mode!r}",
        )
    reference_id = reference.get("id")
    if reference_id is not None:
        _safe_id(reference_id, "reference id")
        if known_ids is not None and reference_id not in known_ids:
            raise DashboardError(
                "unknown_experiment", f"Unknown reference experiment: {reference_id!r}"
            )
    parent_map = reference.get("parent_by_child") or {}
    if not isinstance(parent_map, dict):
        raise DashboardError("invalid_reference", "parent_by_child must be an object")
    for child, parent in parent_map.items():
        _safe_id(child, "child experiment id")
        _safe_id(parent, "parent experiment id")
        if known_ids is not None:
            if child not in known_ids:
                raise DashboardError("unknown_experiment", f"Unknown child experiment: {child!r}")
            if parent not in known_ids:
                raise DashboardError("unknown_experiment", f"Unknown reference parent: {parent!r}")


def validate_state(
    state: dict,
    project_id: str,
    workspace_id: str,
    *,
    available_metrics: set | None = None,
    known_ids: set | None = None,
) -> dict:
    _validate_finite(state)
    if not isinstance(state, dict):
        raise DashboardError("invalid_state", "Dashboard state must be an object")
    version = state.get("schema_version")
    if version != SCHEMA_VERSION:
        if isinstance(version, int) and version > SCHEMA_VERSION:
            raise DashboardError(
                "unsupported_schema_version",
                f"Dashboard schema version {version} is newer than supported "
                f"version {SCHEMA_VERSION}",
                {"schema_version": version, "supported": SCHEMA_VERSION},
            )
        raise DashboardError(
            "unsupported_schema_version",
            f"Unsupported dashboard schema version: {version!r}",
            {"schema_version": version},
        )
    if state.get("project_id") != project_id:
        raise DashboardError(
            "project_mismatch",
            f"Dashboard project {state.get('project_id')!r} does not match {project_id!r}",
        )
    if state.get("workspace_id") != workspace_id:
        raise DashboardError(
            "workspace_mismatch",
            f"Dashboard workspace {state.get('workspace_id')!r} does not match {workspace_id!r}",
        )
    if not isinstance(state.get("generation"), str) or not state["generation"]:
        raise DashboardError("invalid_state", "Dashboard generation must be a nonempty string")
    revision = state.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise DashboardError("invalid_state", "Dashboard revision must be a non-negative integer")
    if not isinstance(state.get("updated_at"), str):
        raise DashboardError("invalid_state", "Dashboard updated_at must be a string")
    if not isinstance(state.get("updated_by"), str):
        raise DashboardError("invalid_state", "Dashboard updated_by must be a string")
    _validate_selection(state.get("selection") or {}, known_ids)
    _validate_reference(state.get("reference") or {}, known_ids)
    panels = state.get("panels")
    if not isinstance(panels, list):
        raise DashboardError("invalid_panel", "panels must be a list")
    panel_ids = []
    for index, panel in enumerate(panels):
        _validate_panel(panel, index, available_metrics)
        panel_ids.append(panel["id"])
    if len(panel_ids) != len(set(panel_ids)):
        duplicates = sorted({item for item in panel_ids if panel_ids.count(item) > 1})
        raise DashboardError(
            "duplicate_panel_id",
            f"Duplicate panel IDs: {', '.join(duplicates)}",
            {"panel_ids": duplicates},
        )
    layout = state.get("layout")
    if not isinstance(layout, list):
        raise DashboardError("invalid_layout", "layout must be a list of rows")
    layout_ids = []
    for row in layout:
        if not isinstance(row, list) or any(not isinstance(item, str) for item in row):
            raise DashboardError("invalid_layout", "Layout rows must contain panel ID strings")
        layout_ids.extend(row)
    if len(layout_ids) != len(set(layout_ids)):
        raise DashboardError("invalid_layout", "Layout contains duplicate panel IDs")
    dangling = sorted(set(layout_ids) - set(panel_ids))
    if dangling:
        raise DashboardError(
            "dangling_layout",
            f"Layout references unknown panel IDs: {', '.join(dangling)}",
            {"panel_ids": dangling},
        )
    missing_layout = sorted(set(panel_ids) - set(layout_ids))
    if missing_layout:
        raise DashboardError(
            "dangling_layout",
            f"Layout is missing panel IDs: {', '.join(missing_layout)}",
            {"panel_ids": missing_layout},
        )
    definitions = state.get("metric_definitions") or {}
    if not isinstance(definitions, dict):
        raise DashboardError("invalid_metric", "metric_definitions must be an object")
    for name, definition in definitions.items():
        if not isinstance(definition, dict):
            raise DashboardError("invalid_metric", f"Metric definition {name!r} must be an object")
        bounds = definition.get("bounds")
        if bounds is not None:
            if (
                not isinstance(bounds, (list, tuple))
                or len(bounds) != 2
                or not all(isinstance(item, (int, float)) for item in bounds)
            ):
                raise DashboardError("invalid_metric", f"Invalid bounds for metric {name!r}")
            if float(bounds[0]) == float(bounds[1]):
                raise DashboardError("invalid_metric", f"Degenerate bounds for metric {name!r}")
        if definition.get("direction") not in (None, "max", "min"):
            raise DashboardError("invalid_metric", f"Invalid direction for metric {name!r}")
        tolerance = definition.get("tolerance")
        if tolerance is not None and (
            not isinstance(tolerance, (int, float)) or isinstance(tolerance, bool) or tolerance < 0
        ):
            raise DashboardError("invalid_metric", f"Invalid tolerance for metric {name!r}")
    return state


def data_revision(store: Store) -> str:
    rows = store.read(
        """
        MATCH (n)
        WHERE n.project = $project
          AND any(label IN labels(n) WHERE label IN ['Experiment', 'Run', 'Result', 'Artifact'])
        RETURN count(n) AS count,
               max(coalesce(n.updated_at, n.created_at)) AS latest
        """,
        project=store.settings.project,
    )
    if not rows:
        return "0:"
    row = rows[0]
    return f"{row.get('count', 0)}:{row.get('latest') or ''}"


def resolve_state_objective(state: dict, panel_id: str | None = None) -> dict | None:
    panels = state.get("panels") or []
    if panel_id is not None:
        panel = next((item for item in panels if item.get("id") == panel_id), None)
        if panel and panel.get("aggregation") is not None:
            return {
                "aggregation": panel.get("aggregation"),
                "games": panel.get("games"),
                "direction": panel.get("direction") or "max",
                "require_full_coverage": bool(panel.get("require_full_coverage", False)),
                "game": panel.get("game"),
                "dataset": panel.get("dataset"),
                "split": panel.get("split"),
            }
    state_objective = state.get("objective")
    if isinstance(state_objective, dict) and state_objective.get("aggregation") is not None:
        return state_objective
    for panel in panels:
        if panel.get("aggregation") is not None:
            return {
                "aggregation": panel.get("aggregation"),
                "games": panel.get("games"),
                "direction": panel.get("direction") or "max",
                "require_full_coverage": bool(panel.get("require_full_coverage", False)),
                "game": panel.get("game"),
                "dataset": panel.get("dataset"),
                "split": panel.get("split"),
            }
    return None


def load_snapshots(
    store: Store,
    *,
    objective: dict | None = None,
    page_size: int = 500,
) -> dict:
    project = store.settings.project
    experiments = []
    skip = 0
    while True:
        rows = store.read(
            """
            MATCH (e:Experiment {project: $project})
            OPTIONAL MATCH (e)-[:DERIVED_FROM]->(p:Experiment {project: $project})
            RETURN properties(e) AS e, collect(DISTINCT p.id) AS parents
            ORDER BY e.id SKIP $skip LIMIT $limit
            """,
            project=project,
            skip=skip,
            limit=page_size,
        )
        if not rows:
            break
        experiments.extend(rows)
        if len(rows) < page_size:
            break
        skip += page_size
    rows = stats._result_rows(store, include_invalid=False)
    observations: dict[str, dict[str, list[dict]]] = {}
    for row in rows:
        try:
            metrics = json.loads(row["s"].get("metrics_json") or "{}")
        except json.JSONDecodeError:
            continue
        group_key = tuple(row.get(field) for field in ("dataset", "split", "game"))
        for key, value in metrics.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            numeric = float(value)
            if not math.isfinite(numeric):
                continue
            observations.setdefault(row["experiment_id"], {}).setdefault(key, []).append(
                {
                    "value": numeric,
                    "run_id": row.get("run_id"),
                    "seed": row.get("run_seed"),
                    "group_key": group_key,
                    "episode": row.get("episode"),
                    "measurement_id": row.get("measurement_id"),
                    "source_digest": row.get("source_digest"),
                }
            )
    snapshots = {}
    experiment_ids = [row["e"].get("id") for row in experiments if row["e"].get("id")]
    all_metrics = sorted({metric for exp_obs in observations.values() for metric in exp_obs})
    objective_rows: dict[str, dict[str, dict]] = {}
    if objective is not None and objective.get("aggregation") is not None:
        for metric in all_metrics:
            selection = stats.select_experiment_scores(
                store,
                metric=metric,
                experiment_ids=experiment_ids,
                aggregation=objective.get("aggregation"),
                games=objective.get("games"),
                direction=objective.get("direction") or "max",
                require_full_coverage=bool(objective.get("require_full_coverage", False)),
                dataset=objective.get("dataset"),
                split=objective.get("split"),
                game=objective.get("game"),
            )
            objective_rows[metric] = {
                item["experiment_id"]: item for item in selection.get("ranking") or []
            }
            if selection.get("aggregation_required"):
                objective_rows[metric] = {}
    children_map: dict[str, list[str]] = {}
    for row in experiments:
        props = row["e"]
        experiment_id = props.get("id")
        for parent in row.get("parents") or []:
            if parent:
                children_map.setdefault(parent, []).append(experiment_id)
    for row in experiments:
        props = row["e"]
        experiment_id = props.get("id")
        config = {}
        try:
            config = json.loads(props.get("config_json") or "{}")
        except json.JSONDecodeError:
            config = {}
        model_means = {}
        metric_status = {}
        metric_coverage = {}
        exp_observations = observations.get(experiment_id, {})
        if objective is not None and objective.get("aggregation") is not None:
            for metric in all_metrics:
                selected_row = objective_rows.get(metric, {}).get(experiment_id)
                if selected_row is not None and selected_row.get("score") is not None:
                    model_means[metric] = selected_row["score"]
                    metric_status[metric] = {
                        "status": "ok",
                        "aggregation": selected_row.get("aggregation"),
                        "direction": selected_row.get("direction"),
                        "contributing_run_ids": selected_row.get("contributing_run_ids"),
                        "source_digest": selected_row.get("source_digest"),
                        "source_digests": selected_row.get("source_digests"),
                    }
                    metric_coverage[metric] = selected_row.get("coverage")
                else:
                    model_means[metric] = None
                    coverage = selected_row.get("coverage") if selected_row else None
                    if coverage is None and exp_observations.get(metric):
                        groups = sorted(
                            {str(item["group_key"]) for item in exp_observations[metric]}
                        )
                        coverage = {
                            "groups_present": [],
                            "groups_missing": groups,
                            "complete": False,
                            "groups": groups,
                        }
                    metric_status[metric] = {
                        "status": (
                            "coverage_incomplete"
                            if coverage and not coverage.get("complete", True)
                            else "missing"
                        ),
                        "aggregation": objective.get("aggregation"),
                        "coverage": coverage,
                    }
                    metric_coverage[metric] = coverage
        else:
            for metric, metric_obs in exp_observations.items():
                group_keys = sorted({item["group_key"] for item in metric_obs})
                if len(group_keys) > 1:
                    model_means[metric] = None
                    metric_status[metric] = {
                        "status": "aggregation_required",
                        "groups": [
                            dict(zip(("dataset", "split", "game"), key)) for key in group_keys
                        ],
                        "observations": len(metric_obs),
                        "contributing_run_ids": sorted(
                            {item["run_id"] for item in metric_obs if item["run_id"] is not None}
                        ),
                    }
                    metric_coverage[metric] = {
                        "groups_present": [],
                        "groups_missing": [
                            "|".join(f"x={value}" for value in key) for key in group_keys
                        ],
                        "complete": False,
                    }
                else:
                    values = [item["value"] for item in metric_obs]
                    model_means[metric] = sum(values) / len(values)
                    metric_status[metric] = {
                        "status": "ok",
                        "aggregation": "mean",
                        "groups": len(group_keys),
                        "observations": len(values),
                        "contributing_run_ids": sorted(
                            {item["run_id"] for item in metric_obs if item["run_id"] is not None}
                        ),
                    }
                    metric_coverage[metric] = {
                        "groups_present": [
                            "|".join(f"x={value}" for value in key) for key in group_keys
                        ],
                        "groups_missing": [],
                        "complete": True,
                    }
        snapshots[experiment_id] = {
            "id": experiment_id,
            "name": props.get("name"),
            "description": props.get("description"),
            "theme": props.get("theme"),
            "status": props.get("status"),
            "hypothesis": props.get("hypothesis"),
            "motivation": props.get("motivation"),
            "observations": props.get("observations"),
            "conclusion": props.get("conclusion"),
            "limitations": props.get("limitations"),
            "next_steps": props.get("next_steps"),
            "model_name": props.get("model_name"),
            "model_type": props.get("model_type"),
            "quantization": props.get("quantization"),
            "algorithm": props.get("algorithm"),
            "config_hash": props.get("config_hash"),
            "created_at": props.get("created_at"),
            "updated_at": props.get("updated_at"),
            "workspace_id": props.get("workspace_id"),
            "parents": sorted(parent for parent in row.get("parents") or [] if parent),
            "children": sorted(children_map.get(experiment_id, [])),
            "config": config,
            "metrics": model_means,
            "metric_observations": exp_observations,
            "metric_status": metric_status,
            "metric_coverage": metric_coverage,
            "objective": objective,
        }
    return snapshots


def available_metrics(store: Store | None = None, snapshots: dict | None = None) -> set[str]:
    if snapshots is not None:
        names = set()
        for snapshot in snapshots.values():
            names.update((snapshot.get("metrics") or {}).keys())
        return names
    if store is not None:
        return set(stats.list_metrics(store))
    return set()


def discover_fields(snapshots: dict) -> list[str]:
    fields = set()
    for snapshot in snapshots.values():
        for key in snapshot:
            if key in _METADATA_FIELDS:
                fields.add(key)
        fields.update((snapshot.get("metrics") or {}).keys())
        config = snapshot.get("config") or {}

        def walk(prefix, value):
            if isinstance(value, dict):
                for key, nested in value.items():
                    walk(f"{prefix}.{key}" if prefix else key, nested)
            else:
                fields.add(f"config.{prefix}")

        walk("", config)
    metrics = {
        f"metrics.{name}"
        for snapshot in snapshots.values()
        for name in (snapshot.get("metrics") or {})
    }
    return sorted(fields | metrics | _METADATA_FIELDS)


def _resolve_field_value(snapshot: dict, field: str):
    if field.startswith("metrics."):
        return (snapshot.get("metrics") or {}).get(field[len("metrics.") :])
    if field.startswith("config."):
        current = snapshot.get("config") or {}
        for part in field[len("config.") :].split("."):
            if not isinstance(current, dict) or part not in current:
                return None
            current = current[part]
        return current
    return snapshot.get(field)


def resolve_experiment_field(snapshot: dict, field: str):
    return _resolve_field_value(snapshot, field)


def resolve_selection(state: dict, snapshots: dict) -> dict:
    selection = state.get("selection") or {}
    mode = selection.get("mode", "explicit")
    ids = list(selection.get("ids") or [])
    scope = selection.get("scope") or {}
    if mode == "query":
        root = scope.get("root")
        include_root = scope.get("include_root", True)
        max_depth = scope.get("max_depth")
        if max_depth is None:
            max_depth = 20
        result_ids = []
        if root and root in snapshots:
            children = {item: [] for item in snapshots}
            for experiment_id, snapshot in snapshots.items():
                for parent in snapshot.get("parents") or []:
                    children.setdefault(parent, []).append(experiment_id)
            frontier = [(root, 0)]
            seen = set()
            while frontier:
                node, depth = frontier.pop(0)
                if node in seen:
                    continue
                seen.add(node)
                if depth == 0 and not include_root:
                    pass
                else:
                    result_ids.append(node)
                if depth >= max_depth:
                    continue
                for child in sorted(children.get(node, [])):
                    if child not in seen:
                        frontier.append((child, depth + 1))
            filters = selection.get("filters") or {}
            if filters:
                filtered = []
                for experiment_id in result_ids:
                    snapshot = snapshots.get(experiment_id) or {}
                    matched = True
                    for key, expected in filters.items():
                        if key.startswith("metrics."):
                            actual = _resolve_field_value(snapshot, key)
                        elif key.startswith("config."):
                            actual = _resolve_field_value(snapshot, key)
                        else:
                            actual = snapshot.get(key)
                        if isinstance(expected, list):
                            if actual not in expected:
                                matched = False
                                break
                        elif actual != expected:
                            matched = False
                            break
                    if matched:
                        filtered.append(experiment_id)
                result_ids = filtered
        ids = sorted(dict.fromkeys(result_ids))
    else:
        ids = sorted(dict.fromkeys(ids))
    fingerprint = content_hash({"selection": selection, "resolved_ids": ids})
    return {
        "mode": mode,
        "ids": ids,
        "scope": scope,
        "filters": selection.get("filters") or {},
        "cohort_fingerprint": fingerprint,
    }


def _read_state_file(settings, workspace_id: str) -> dict:
    path = _live_path(settings, workspace_id)
    if not path.exists():
        raise DashboardError("missing_state", f"Dashboard state not found: {path}")
    text = path.read_text(encoding="utf-8")
    state = _parse_json_text(text, path)
    return validate_state(state, settings.project, workspace_id)


def _read_previous_state(settings, workspace_id: str) -> dict | None:
    path = _previous_path(settings, workspace_id)
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        state = _parse_json_text(text, path)
        return validate_state(state, settings.project, workspace_id)
    except DashboardError:
        return None


@contextmanager
def _lease_file_lock(lock_file: Path, timeout: float | None = None):
    if timeout is None:
        timeout = float(os.environ.get("AUTORESEARCH_DASHBOARD_LOCK_TIMEOUT", DEFAULT_LOCK_TIMEOUT))
    else:
        timeout = float(timeout)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_file.open("a+", encoding="utf-8")
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise DashboardError(
                        "lock_timeout",
                        f"Could not acquire dashboard lock {lock_file.name!r} within {timeout}s",
                        {"lock": str(lock_file), "timeout": timeout},
                    )
                time.sleep(0.02)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        else:
            handle.close()


@contextmanager
def _lease_lock(settings, workspace_id: str, timeout: float | None = None):
    with _lease_file_lock(_lock_path(settings, workspace_id), timeout=timeout):
        yield


def _fsync_directory(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, data: bytes, *, fail_after_fsync: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if fail_after_fsync:
            _failpoint("after_temp_fsync")
        os.replace(tmp, path)
        _fsync_directory(path.parent)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _state_bytes(state: dict) -> bytes:
    _validate_finite(state)
    return (json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _write_state_atomic(settings, workspace_id: str, state: dict, old_text: str | None) -> None:
    live = _live_path(settings, workspace_id)
    previous = _previous_path(settings, workspace_id)
    data = _state_bytes(state)
    live_dir = live.parent
    live_dir.mkdir(parents=True, exist_ok=True)
    # Stage and fsync new live content first; crash before this point leaves old state.
    tmp = live.with_name(f".{live.name}.tmp-{uuid.uuid4().hex}")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _failpoint("after_temp_fsync")
        if old_text is not None:
            _atomic_write_bytes(previous, old_text.encode("utf-8"))
            _failpoint("after_previous")
        os.replace(tmp, live)
        _fsync_directory(live_dir)
        _failpoint("after_replace")
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _migrate_legacy_locked(settings, workspace_id: str) -> dict | None:
    legacy_live = _legacy_live_path(settings, workspace_id)
    if not legacy_live.exists():
        return None
    try:
        text = legacy_live.read_text(encoding="utf-8")
        state = _parse_json_text(text, legacy_live)
        validate_state(state, settings.project, workspace_id)
    except DashboardError:
        return None
    if state.get("workspace_id") != workspace_id or state.get("project_id") != settings.project:
        return None
    live = _live_path(settings, workspace_id)
    _atomic_write_bytes(live, text.encode("utf-8"))
    legacy_previous = _legacy_previous_path(settings, workspace_id)
    if legacy_previous.exists():
        try:
            previous_text = legacy_previous.read_text(encoding="utf-8")
            previous_state = _parse_json_text(previous_text, legacy_previous)
            if (
                previous_state.get("workspace_id") == workspace_id
                and previous_state.get("project_id") == settings.project
            ):
                _atomic_write_bytes(
                    _previous_path(settings, workspace_id), previous_text.encode("utf-8")
                )
        except DashboardError:
            pass
    return state


def _initialize_locked(settings, workspace_id: str, state: dict | None = None) -> dict:
    live = _live_path(settings, workspace_id)
    if live.exists():
        return _read_state_file(settings, workspace_id)
    migrated = _migrate_legacy_locked(settings, workspace_id)
    if migrated is not None:
        return migrated
    initial = (
        state if state is not None else default_workspace_state(settings.project, workspace_id)
    )
    initial = deepcopy(initial)
    initial.setdefault("schema_version", SCHEMA_VERSION)
    initial.setdefault("project_id", settings.project)
    initial["workspace_id"] = workspace_id
    initial.setdefault("generation", str(uuid.uuid4()))
    initial.setdefault("revision", 0)
    initial.setdefault("updated_at", now())
    initial.setdefault("updated_by", "initialize")
    validate_state(initial, settings.project, workspace_id)
    _atomic_write_bytes(live, _state_bytes(initial))
    return initial


def initialize(
    settings, workspace_id: str = DEFAULT_WORKSPACE, *, state: dict | None = None
) -> dict:
    workspace_id = validate_workspace_id(workspace_id)
    with _lease_lock(settings, workspace_id):
        return _initialize_locked(settings, workspace_id, state=state)


def _ensure_live_locked(settings, workspace_id: str) -> dict:
    live = _live_path(settings, workspace_id)
    if live.exists():
        return _read_state_file(settings, workspace_id)
    return _initialize_locked(settings, workspace_id)


def read_state(
    settings,
    workspace_id: str = DEFAULT_WORKSPACE,
    *,
    create: bool = True,
    store: Store | None = None,
    snapshots: dict | None = None,
) -> dict:
    workspace_id = validate_workspace_id(workspace_id)
    live = _live_path(settings, workspace_id)
    if not live.exists():
        if create:
            return initialize(settings, workspace_id)
        raise DashboardError("missing_state", f"Dashboard state not found: {live}")
    text = live.read_text(encoding="utf-8")
    state = _parse_json_text(text, live)
    if snapshots is None and store is not None:
        snapshots = load_snapshots(store)
    known_ids = set(snapshots) if snapshots is not None else None
    metrics_set = (
        available_metrics(store, snapshots)
        if (store is not None or snapshots is not None)
        else None
    )
    return validate_state(
        state,
        settings.project,
        workspace_id,
        available_metrics=metrics_set,
        known_ids=known_ids,
    )


def _metrics_validation_set(store, state, snapshots):
    if snapshots is not None:
        return available_metrics(store, snapshots)
    if store is not None:
        return available_metrics(store)
    definitions = state.get("metric_definitions") or {}
    if definitions:
        return set(definitions)
    return None


def _apply_operations(
    state: dict,
    operations: list[dict],
    *,
    settings,
    workspace_id: str,
    available_metrics_set: set | None,
    known_ids: set | None,
) -> tuple[dict, set[str], list[str]]:
    if not isinstance(operations, list):
        raise DashboardError("invalid_operation", "operations must be a list")
    new_state = deepcopy(state)
    changed_panels: set[str] = set()
    warnings: list[str] = []
    before_panels = {panel["id"]: panel for panel in new_state.get("panels") or []}

    def fail(index, message, code="invalid_operation", extra=None):
        details = {
            "operation_index": index,
            "operation_number": index + 1,
            **(extra or {}),
        }
        raise DashboardError(code, f"Operation {index + 1}: {message}", details)

    for index, operation in enumerate(operations):
        if not isinstance(operation, dict):
            fail(index, "operation must be an object")
        op = operation.get("op")
        if not isinstance(op, str):
            fail(index, "operation is missing op")
        try:
            if op == "set_selection":
                selection = operation.get("selection")
                if selection is None:
                    selection = deepcopy(new_state.get("selection") or {})
                    for key in ("mode", "ids", "scope", "filters"):
                        if key in operation:
                            selection[key] = operation[key]
                _validate_selection(selection, known_ids)
                new_state["selection"] = deepcopy(selection)
                for panel in new_state.get("panels") or []:
                    if panel.get("follow_selection", True) or panel.get("show_delta"):
                        changed_panels.add(panel["id"])
            elif op == "set_reference":
                reference = operation.get("reference")
                if reference is None:
                    reference = {
                        key: operation.get(key)
                        for key in ("mode", "id", "parent_by_child", "baseline")
                        if key in operation
                    }
                    if "baseline" in reference and "id" not in reference:
                        reference["id"] = reference.pop("baseline")
                if reference.get("mode") == "pinned":
                    reference["mode"] = "baseline"
                reference.setdefault("parent_by_child", {})
                _validate_reference(reference, known_ids)
                new_state["reference"] = deepcopy(reference)
                for panel in new_state.get("panels") or []:
                    if panel.get("show_delta") or panel.get("kind") in {
                        "lineage",
                        "tree",
                        "table",
                        "heatmap",
                    }:
                        changed_panels.add(panel["id"])
            elif op == "add_panel":
                panel = operation.get("panel")
                _validate_panel(panel, index, available_metrics_set)
                panel_id = panel["id"]
                existing_ids = {item["id"] for item in new_state.get("panels") or []}
                if panel_id in existing_ids:
                    fail(
                        index,
                        f"panel {panel_id!r} already exists",
                        "duplicate_panel_id",
                        {"panel_id": panel_id},
                    )
                new_state.setdefault("panels", []).append(deepcopy(panel))
                layout = new_state.setdefault("layout", [])
                if layout:
                    layout[-1].append(panel_id)
                else:
                    layout.append([panel_id])
                changed_panels.add(panel_id)
            elif op == "update_panel":
                panel_id = operation.get("id") or (operation.get("panel") or {}).get("id")
                if not panel_id:
                    fail(index, "update_panel requires an id")
                panels = new_state.get("panels") or []
                target = next((item for item in panels if item["id"] == panel_id), None)
                if target is None:
                    fail(
                        index,
                        f"panel {panel_id!r} does not exist",
                        "unknown_panel",
                        {"panel_id": panel_id},
                    )
                updates = operation.get("panel")
                if updates is None:
                    updates = operation.get("changes")
                if updates is None:
                    updates = {
                        key: value for key, value in operation.items() if key not in {"op", "id"}
                    }
                if not isinstance(updates, dict):
                    fail(index, "update_panel panel changes must be an object")
                if "id" in updates and updates["id"] != panel_id:
                    fail(index, "update_panel cannot change panel id")
                candidate = deepcopy(target)
                candidate.update(deepcopy(updates))
                candidate["id"] = panel_id
                _validate_panel(candidate, index, available_metrics_set)
                target.clear()
                target.update(candidate)
                changed_panels.add(panel_id)
            elif op == "remove_panel":
                panel_id = operation.get("id")
                if not panel_id:
                    fail(index, "remove_panel requires an id")
                panels = new_state.get("panels") or []
                if not any(item["id"] == panel_id for item in panels):
                    fail(
                        index,
                        f"panel {panel_id!r} does not exist",
                        "unknown_panel",
                        {"panel_id": panel_id},
                    )
                new_state["panels"] = [item for item in panels if item["id"] != panel_id]
                for row in new_state.get("layout") or []:
                    if panel_id in row:
                        row.remove(panel_id)
                new_state["layout"] = [row for row in new_state.get("layout") or [] if row]
                changed_panels.add(panel_id)
            elif op == "set_layout":
                rows = operation.get("rows", operation.get("layout"))
                if not isinstance(rows, list):
                    fail(index, "set_layout requires rows")
                layout_ids = []
                for row in rows:
                    if not isinstance(row, list) or any(not isinstance(item, str) for item in row):
                        fail(index, "layout rows must contain panel IDs")
                    layout_ids.extend(row)
                panel_ids = {item["id"] for item in new_state.get("panels") or []}
                unknown = sorted(set(layout_ids) - panel_ids)
                if unknown:
                    fail(
                        index,
                        f"layout references unknown panels: {unknown}",
                        "dangling_layout",
                        {"panel_ids": unknown},
                    )
                if len(layout_ids) != len(set(layout_ids)):
                    fail(index, "layout contains duplicate panel IDs", "invalid_layout")
                missing = sorted(panel_ids - set(layout_ids))
                if missing:
                    fail(
                        index,
                        f"layout is missing panels: {missing}",
                        "dangling_layout",
                        {"panel_ids": missing},
                    )
                new_state["layout"] = deepcopy(rows)
                changed_panels.update(panel_ids)
            elif op in {"set_metric_definitions", "update_metric_definition"}:
                if op == "set_metric_definitions":
                    definitions = operation.get("definitions") or operation.get(
                        "metric_definitions"
                    )
                    if not isinstance(definitions, dict):
                        fail(index, "set_metric_definitions requires a definitions object")
                    new_state["metric_definitions"] = deepcopy(definitions)
                else:
                    name = operation.get("metric") or operation.get("name")
                    definition = operation.get("definition")
                    if not name or not isinstance(definition, dict):
                        fail(index, "update_metric_definition requires metric and definition")
                    new_state.setdefault("metric_definitions", {})[name] = deepcopy(definition)
                changed_panels.update(panel["id"] for panel in new_state.get("panels") or [])
            else:
                fail(index, f"unsupported dashboard operation: {op!r}", "invalid_operation")
            validate_state(
                new_state,
                settings.project,
                workspace_id,
                available_metrics=available_metrics_set,
                known_ids=known_ids,
            )
        except DashboardError as exc:
            if "operation_index" in exc.details:
                raise
            details = {
                "operation_index": index,
                "operation_number": index + 1,
                **(exc.details or {}),
            }
            raise DashboardError(
                exc.code,
                f"Operation {index + 1}: {exc.message}",
                details,
            ) from exc
    after_panels = {panel["id"]: panel for panel in new_state.get("panels") or []}
    for panel_id in set(before_panels) | set(after_panels):
        if before_panels.get(panel_id) != after_panels.get(panel_id):
            changed_panels.add(panel_id)
    return new_state, changed_panels, warnings


def update_dashboard(
    target,
    workspace_id: str,
    expected_generation: str,
    expected_revision: int,
    operations: list[dict],
    *,
    dry_run: bool = False,
    writer: str = "agent",
    expected_cohort_fingerprint: str | None = None,
    cohort_fingerprint: str | None = None,
    lock_timeout: float | None = None,
    store: Store | None = None,
) -> dict:
    settings, store = _settings_and_store(target, store)
    workspace_id = validate_workspace_id(workspace_id)
    expected_fingerprint = expected_cohort_fingerprint or cohort_fingerprint
    with _lease_lock(settings, workspace_id, timeout=lock_timeout):
        live = _live_path(settings, workspace_id)
        state = _ensure_live_locked(settings, workspace_id)
        old_text = live.read_text(encoding="utf-8")
        snapshots = load_snapshots(store) if store is not None else None
        known_ids = set(snapshots) if snapshots is not None else None
        metrics_set = _metrics_validation_set(store, state, snapshots)
        if expected_generation is None or expected_revision is None:
            raise DashboardError(
                "missing_state",
                "A committed dashboard version is required for this write",
                {
                    "current_generation": state["generation"],
                    "current_revision": state["revision"],
                },
            )
        if expected_generation != state["generation"] or expected_revision != state["revision"]:
            raise DashboardError(
                "revision_conflict",
                "Dashboard revision or generation is stale",
                {
                    "expected_generation": expected_generation,
                    "expected_revision": expected_revision,
                    "current_generation": state["generation"],
                    "current_revision": state["revision"],
                },
            )
        if snapshots is not None:
            current_resolution = resolve_selection(state, snapshots)
            if (
                expected_fingerprint is not None
                and current_resolution["cohort_fingerprint"] != expected_fingerprint
            ):
                raise DashboardError(
                    "cohort_conflict",
                    "Dashboard selection cohort changed since it was read",
                    {
                        "expected_cohort_fingerprint": expected_fingerprint,
                        "current_cohort_fingerprint": current_resolution["cohort_fingerprint"],
                        "resolved_ids": current_resolution["ids"],
                    },
                )
            if isinstance(operations, list):
                for op_index, operation in enumerate(operations):
                    if not isinstance(operation, dict):
                        continue
                    op_fingerprint = operation.get("expected_cohort_fingerprint") or operation.get(
                        "cohort_fingerprint"
                    )
                    if (
                        op_fingerprint
                        and op_fingerprint != current_resolution["cohort_fingerprint"]
                    ):
                        raise DashboardError(
                            "cohort_conflict",
                            "Operation is tied to a stale selection cohort",
                            {
                                "operation_index": op_index,
                                "operation_number": op_index + 1,
                                "expected_cohort_fingerprint": op_fingerprint,
                                "current_cohort_fingerprint": current_resolution[
                                    "cohort_fingerprint"
                                ],
                                "resolved_ids": current_resolution["ids"],
                            },
                        )
        new_state, changed_panels, warnings = _apply_operations(
            state,
            operations,
            settings=settings,
            workspace_id=workspace_id,
            available_metrics_set=metrics_set,
            known_ids=known_ids,
        )
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "workspace_id": workspace_id,
                "project_id": settings.project,
                "generation": state["generation"],
                "revision": state["revision"],
                "changed_panel_ids": sorted(changed_panels),
                "warnings": warnings,
                "state": new_state,
                "changed": canonical_json(new_state) != canonical_json(state),
            }
        if canonical_json(new_state) == canonical_json(state):
            return {
                "ok": True,
                "dry_run": False,
                "no_op": True,
                "workspace_id": workspace_id,
                "project_id": settings.project,
                "generation": state["generation"],
                "revision": state["revision"],
                "changed_panel_ids": [],
                "warnings": warnings,
                "state": state,
            }
        new_state["revision"] = state["revision"] + 1
        new_state["updated_at"] = now()
        new_state["updated_by"] = writer
        validate_state(
            new_state,
            settings.project,
            workspace_id,
            available_metrics=metrics_set,
            known_ids=known_ids,
        )
        _write_state_atomic(settings, workspace_id, new_state, old_text)
        return {
            "ok": True,
            "dry_run": False,
            "no_op": False,
            "workspace_id": workspace_id,
            "project_id": settings.project,
            "generation": new_state["generation"],
            "revision": new_state["revision"],
            "changed_panel_ids": sorted(changed_panels),
            "warnings": warnings,
            "state": new_state,
        }


def get_dashboard(
    target,
    workspace_id: str = DEFAULT_WORKSPACE,
    *,
    include_capabilities: bool = True,
    include_inventory: bool = True,
    offset: int = 0,
    limit: int = 100,
    store: Store | None = None,
    snapshots: dict | None = None,
) -> dict:
    settings, store = _settings_and_store(target, store)
    workspace_id = validate_workspace_id(workspace_id)
    try:
        state = read_state(
            settings,
            workspace_id,
            create=True,
            store=store,
            snapshots=snapshots,
        )
        warnings = []
    except DashboardError as exc:
        if exc.code == "malformed_state":
            previous = _read_previous_state(settings, workspace_id)
            return {
                "ok": False,
                "error": exc.code,
                "malformed": True,
                "message": exc.message,
                "workspace_id": workspace_id,
                "project_id": settings.project,
                "recovery_available": previous is not None,
                "previous_revision": previous.get("revision") if previous else None,
                "previous_generation": previous.get("generation") if previous else None,
                "warnings": [
                    "Live dashboard state is malformed. Explicit recovery is required; "
                    "the damaged file is preserved and the previous validated copy is offered."
                ],
            }
        raise
    if snapshots is None:
        snapshots = load_snapshots(store) if store is not None else {}
    resolution = resolve_selection(state, snapshots)
    metric_set = (
        available_metrics(store, snapshots)
        if store is not None
        else set((state.get("metric_definitions") or {}).keys())
    )
    fields = discover_fields(snapshots) if snapshots else list(_METADATA_FIELDS)
    metrics_list = sorted(metric_set)
    result = {
        **state,
        "resolved_selection": resolution,
        "resolved_ids": resolution["ids"],
        "cohort_fingerprint": resolution["cohort_fingerprint"],
        "objective": resolve_state_objective(state),
        "warnings": warnings,
    }
    if include_capabilities:
        result["metric_definitions"] = {
            name: metric_definition_from_state(name, state.get("metric_definitions") or {})
            for name in metrics_list
        }
        result["visualizer_capabilities"] = visualizer_capabilities()
        result["compatibility"] = {
            "categorical_numeric_reduction": check_visualizer_compatibility("categorical", "mean")
        }
    if include_inventory:
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 500))
        result["available_fields"] = {
            "items": fields[offset : offset + limit],
            "total": len(fields),
            "offset": offset,
            "limit": limit,
        }
        result["available_metrics"] = {
            "items": metrics_list[offset : offset + limit],
            "total": len(metrics_list),
            "offset": offset,
            "limit": limit,
        }
        selected_experiments = []
        for experiment_id in resolution["ids"][:limit]:
            snapshot = snapshots.get(experiment_id)
            if snapshot:
                selected_experiments.append(
                    {
                        "id": experiment_id,
                        "name": snapshot.get("name"),
                        "parents": snapshot.get("parents") or [],
                        "config": snapshot.get("config") or {},
                        "metrics": snapshot.get("metrics") or {},
                        "metric_status": snapshot.get("metric_status") or {},
                        "metric_coverage": snapshot.get("metric_coverage") or {},
                    }
                )
        result["selected_experiments"] = selected_experiments
    return result


def _state_view_from_saved(saved: dict) -> dict:
    content_keys = (
        "selection",
        "reference",
        "panels",
        "layout",
        "metric_definitions",
    )
    return {key: deepcopy(saved.get(key)) for key in content_keys if key in saved}


def manage_dashboard(
    target,
    action: str,
    *,
    workspace_id: str = DEFAULT_WORKSPACE,
    name: str | None = None,
    expected_generation: str | None = None,
    expected_revision: int | None = None,
    lock_timeout: float | None = None,
    store: Store | None = None,
) -> dict:
    settings, store = _settings_and_store(target, store)
    workspace_id = validate_workspace_id(workspace_id)
    action = (action or "").lower()
    if action == "list":
        directory = _saved_dir(settings)
        items = []
        if directory.is_dir():
            for path in sorted(directory.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    items.append(
                        {
                            "name": path.stem,
                            "project_id": data.get("project_id"),
                            "saved_at": data.get("saved_at"),
                            "schema_version": data.get("schema_version"),
                        }
                    )
                except (OSError, json.JSONDecodeError):
                    items.append({"name": path.stem, "error": "malformed"})
        return {"ok": True, "action": "list", "items": items}
    if action == "save":
        if not name:
            raise DashboardError("invalid_identifier", "save requires a name")
        safe_name = _safe_id(name, "saved view name")
        saved_path = _saved_path(settings, safe_name)
        with _lease_lock(settings, workspace_id, timeout=lock_timeout):
            state = _ensure_live_locked(settings, workspace_id)
            if expected_generation is None or expected_revision is None:
                raise DashboardError(
                    "missing_state",
                    "A committed dashboard version is required before saving",
                    {
                        "current_generation": state["generation"],
                        "current_revision": state["revision"],
                    },
                )
            if expected_generation != state["generation"] or expected_revision != state["revision"]:
                raise DashboardError(
                    "revision_conflict",
                    "Dashboard revision or generation is stale",
                    {
                        "current_generation": state["generation"],
                        "current_revision": state["revision"],
                    },
                )
            snapshots = load_snapshots(store) if store is not None else None
            validate_state(
                state,
                settings.project,
                workspace_id,
                available_metrics=_metrics_validation_set(store, state, snapshots),
                known_ids=set(snapshots) if snapshots is not None else None,
            )
            saved_doc = {
                "schema_version": SCHEMA_VERSION,
                "project_id": settings.project,
                "workspace_id": workspace_id,
                "name": safe_name,
                "saved_at": now(),
                "saved_from_generation": state["generation"],
                "saved_from_revision": state["revision"],
                **_state_view_from_saved(state),
            }
            with _lease_file_lock(_saved_lock_path(settings, safe_name), timeout=lock_timeout):
                if saved_path.exists():
                    raise DashboardError(
                        "name_exists",
                        f"Saved dashboard view already exists: {safe_name!r}",
                        {"name": safe_name},
                    )
                saved_path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(saved_path, _state_bytes(saved_doc))
        return {
            "ok": True,
            "action": "save",
            "name": safe_name,
            "path": str(saved_path),
            "saved_at": saved_doc["saved_at"],
        }
    if action == "load":
        if not name:
            raise DashboardError("invalid_identifier", "load requires a name")
        safe_name = _safe_id(name, "saved view name")
        saved_path = _saved_path(settings, safe_name)
        if not saved_path.exists():
            raise DashboardError(
                "saved_view_missing", f"Saved dashboard view not found: {safe_name!r}"
            )
        saved_doc = json.loads(saved_path.read_text(encoding="utf-8"))
        if saved_doc.get("project_id") != settings.project:
            raise DashboardError(
                "project_mismatch",
                f"Saved view belongs to project {saved_doc.get('project_id')!r}",
            )
        with _lease_lock(settings, workspace_id, timeout=lock_timeout):
            live = _live_path(settings, workspace_id)
            current = _ensure_live_locked(settings, workspace_id)
            old_text = live.read_text(encoding="utf-8")
            if expected_generation is None or expected_revision is None:
                raise DashboardError(
                    "missing_state",
                    "A committed dashboard version is required before loading",
                    {
                        "current_generation": current["generation"],
                        "current_revision": current["revision"],
                    },
                )
            if expected_generation != current.get("generation") or expected_revision != current.get(
                "revision"
            ):
                raise DashboardError(
                    "revision_conflict",
                    "Dashboard revision or generation is stale",
                    {
                        "current_generation": current.get("generation"),
                        "current_revision": current.get("revision"),
                    },
                )
            new_state = deepcopy(current)
            new_state.update(_state_view_from_saved(saved_doc))
            new_state["project_id"] = settings.project
            new_state["workspace_id"] = workspace_id
            new_state["generation"] = str(uuid.uuid4())
            new_state["revision"] = int(current.get("revision") or 0) + 1
            new_state["updated_at"] = now()
            new_state["updated_by"] = "load_saved"
            snapshots = load_snapshots(store) if store is not None else None
            validate_state(
                new_state,
                settings.project,
                workspace_id,
                available_metrics=_metrics_validation_set(store, new_state, snapshots),
                known_ids=set(snapshots) if snapshots is not None else None,
            )
            _write_state_atomic(settings, workspace_id, new_state, old_text)
        return {
            "ok": True,
            "action": "load",
            "name": safe_name,
            "workspace_id": workspace_id,
            "generation": new_state["generation"],
            "revision": new_state["revision"],
            "state": new_state,
        }
    if action == "delete":
        if not name:
            raise DashboardError("invalid_identifier", "delete requires a name")
        safe_name = _safe_id(name, "saved view name")
        saved_path = _saved_path(settings, safe_name)
        with _lease_file_lock(_saved_lock_path(settings, safe_name), timeout=lock_timeout):
            if not saved_path.exists():
                raise DashboardError(
                    "saved_view_missing",
                    f"Saved dashboard view not found: {safe_name!r}",
                )
            saved_path.unlink()
        return {"ok": True, "action": "delete", "name": safe_name}
    raise DashboardError("invalid_operation", f"Unknown dashboard action: {action!r}")


def recover_dashboard(
    target,
    workspace_id: str = DEFAULT_WORKSPACE,
    *,
    lock_timeout: float | None = None,
    store: Store | None = None,
    expected_generation: str | None = None,
    observed_damage_sha256: str | None = None,
) -> dict:
    settings, _ = _settings_and_store(target, store)
    workspace_id = validate_workspace_id(workspace_id)
    previous_path = _previous_path(settings, workspace_id)
    with _lease_lock(settings, workspace_id, timeout=lock_timeout):
        live = _live_path(settings, workspace_id)
        damaged_bytes = None
        if live.exists():
            live_bytes = live.read_bytes()
            try:
                existing_text = live_bytes.decode("utf-8")
                existing_state = _parse_json_text(existing_text, live)
                validate_state(existing_state, settings.project, workspace_id)
            except (UnicodeDecodeError, DashboardError):
                existing_state = None
                damaged_bytes = live_bytes
            if existing_state is not None:
                raise DashboardError(
                    "workspace_healthy",
                    "Dashboard workspace is healthy; refusing stale recovery",
                    {"workspace_id": workspace_id},
                )
            if (
                observed_damage_sha256 is not None
                and hashlib.sha256(damaged_bytes).hexdigest() != observed_damage_sha256
            ):
                raise DashboardError(
                    "recovery_stale",
                    "Observed dashboard damage changed before recovery",
                    {"workspace_id": workspace_id},
                )
        if not previous_path.exists():
            raise DashboardError("recovery_unavailable", "No previous dashboard copy is available")
        previous_text = previous_path.read_text(encoding="utf-8")
        previous = _parse_json_text(previous_text, previous_path)
        validate_state(previous, settings.project, workspace_id)
        damaged_path = None
        if damaged_bytes is not None:
            damaged_dir = _workspace_dir(settings, workspace_id) / "damaged"
            damaged_dir.mkdir(parents=True, exist_ok=True)
            safe_time = now().replace(":", "-")
            damaged_path = damaged_dir / f"{safe_time}-{uuid.uuid4().hex[:8]}.json"
            damaged_path.write_bytes(damaged_bytes)
        recovered = deepcopy(previous)
        recovered["generation"] = str(uuid.uuid4())
        recovered["updated_at"] = now()
        recovered["updated_by"] = "recovery"
        validate_state(recovered, settings.project, workspace_id)
        _atomic_write_bytes(live, _state_bytes(recovered))
        return {
            "ok": True,
            "workspace_id": workspace_id,
            "project_id": settings.project,
            "generation": recovered["generation"],
            "revision": recovered["revision"],
            "damaged_path": str(damaged_path) if damaged_path else None,
            "state": recovered,
        }


class DashboardStateService:
    def __init__(self, settings, store=None):
        self.settings = settings
        self.store = store

    @property
    def _target(self):
        return self.store if self.store is not None else self.settings

    def get(self, workspace_id: str = DEFAULT_WORKSPACE, **kwargs) -> dict:
        return get_dashboard(self._target, workspace_id, **kwargs)

    def update(
        self,
        workspace_id: str,
        expected_generation: str,
        expected_revision: int,
        operations: list[dict],
        **kwargs,
    ) -> dict:
        return update_dashboard(
            self._target,
            workspace_id,
            expected_generation,
            expected_revision,
            operations,
            **kwargs,
        )

    def manage(self, action: str, **kwargs) -> dict:
        return manage_dashboard(self._target, action, **kwargs)

    def recover(self, workspace_id: str = DEFAULT_WORKSPACE, **kwargs) -> dict:
        return recover_dashboard(self._target, workspace_id, **kwargs)
