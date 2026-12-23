from ..visualisers import metrics as metric_model
from .state import resolve_experiment_field


MISSING_MARKER = "missing"
CHOOSE_PARENT_MARKER = "choose parent"


def _format_number(value) -> str:
    if isinstance(value, bool) or value is None:
        return str(value)
    if isinstance(value, (int, float)):
        numeric = float(value)
        if numeric.is_integer():
            return str(int(numeric))
        return f"{numeric:g}"
    return str(value)


def format_metric_value(value, definition: dict | None = None) -> str:
    if value is None:
        return MISSING_MARKER
    definition = definition or {}
    unit = definition.get("unit")
    scale = str(definition.get("scale") or "").lower()
    text = _format_number(value)
    if unit in {"%", "percent"}:
        return f"{text}%"
    if unit in {"pp", "percentage_points"}:
        return f"{text} {unit}"
    if not unit and scale in {"percent", "percentage"}:
        return f"{text}%"
    if unit:
        return f"{text} {unit}"
    return text


def resolve_reference(experiment_id: str, state: dict, snapshots: dict) -> dict:
    reference = state.get("reference") or {}
    mode = reference.get("mode", "parent")
    snapshot = snapshots.get(experiment_id) or {}
    parents = list(snapshot.get("parents") or [])
    if mode in {"absolute", "none", None}:
        return {
            "mode": mode or "absolute",
            "reference_id": None,
            "status": "absolute",
            "reason": None,
        }
    if mode in {"baseline", "pinned"}:
        reference_id = reference.get("id") or reference.get("baseline")
        if not reference_id:
            return {
                "mode": "baseline",
                "reference_id": None,
                "status": "missing_reference",
                "reason": "baseline id is not configured",
            }
        return {
            "mode": "baseline",
            "reference_id": reference_id,
            "status": "ok",
            "reason": None,
        }
    if mode == "root":
        scope = (state.get("selection") or {}).get("scope") or {}
        reference_id = reference.get("id") or scope.get("root")
        if reference_id is None:
            current = experiment_id
            seen = set()
            while current in snapshots and current not in seen:
                seen.add(current)
                parent_list = snapshots[current].get("parents") or []
                if not parent_list:
                    break
                if len(parent_list) > 1:
                    reference_id = None
                    break
                current = parent_list[0]
            reference_id = current
        return {
            "mode": "root",
            "reference_id": reference_id,
            "status": "ok" if reference_id else "root",
            "reason": None,
        }
    parent_map = reference.get("parent_by_child") or {}
    chosen = parent_map.get(experiment_id)
    if chosen:
        return {
            "mode": "parent",
            "reference_id": chosen,
            "status": "ok",
            "reason": None,
        }
    if len(parents) == 1:
        return {
            "mode": "parent",
            "reference_id": parents[0],
            "status": "ok",
            "reason": None,
        }
    if len(parents) > 1:
        return {
            "mode": "parent",
            "reference_id": None,
            "status": "choose_parent",
            "reason": CHOOSE_PARENT_MARKER,
            "candidate_parents": parents,
        }
    return {
        "mode": "parent",
        "reference_id": None,
        "status": "root",
        "reason": None,
    }


def metric_definition_for_field(field: str, definitions: dict | None = None) -> dict | None:
    if field.startswith("metrics."):
        name = field[len("metrics.") :]
        return metric_model.metric_definition_from_state(name, definitions)
    return None


def compare_field_values(
    current,
    reference,
    field: str,
    metric_definitions: dict | None = None,
    *,
    reference_unit=None,
) -> dict:
    definition = metric_definition_for_field(field, metric_definitions)
    if definition is not None:
        result = metric_model.compare_values(current, reference, definition)
        result["field"] = field
        result["value_text"] = format_metric_value(current, definition)
        if reference is not None:
            result["reference_text"] = format_metric_value(reference, definition)
        return result
    if current is None or reference is None:
        return {
            "field": field,
            "current": current,
            "reference": reference,
            "delta": None,
            "relative_change": None,
            "status": "missing",
            "reason": "missing value",
            "value_text": MISSING_MARKER if current is None else _format_number(current),
            "formatted_delta": None,
        }
    if (
        isinstance(current, (int, float))
        and not isinstance(current, bool)
        and isinstance(reference, (int, float))
        and not isinstance(reference, bool)
    ):
        delta = float(current) - float(reference)
        return {
            "field": field,
            "current": current,
            "reference": reference,
            "delta": delta,
            "relative_change": delta / float(reference) if reference != 0 else None,
            "status": "changed" if delta != 0 else "same",
            "reason": None,
            "value_text": _format_number(current),
            "formatted_delta": f"{'+' if delta > 0 else ''}{_format_number(delta)}",
        }
    same = current == reference
    return {
        "field": field,
        "current": current,
        "reference": reference,
        "delta": None,
        "relative_change": None,
        "status": "same" if same else "changed",
        "reason": None,
        "value_text": _format_number(current),
        "formatted_delta": None
        if same
        else f"{_format_number(reference)} -> {_format_number(current)}",
    }


def evaluate_node_fields(
    experiment_id: str,
    fields: list[str],
    state: dict,
    snapshots: dict,
    *,
    metric_definitions: dict | None = None,
) -> dict:
    snapshot = snapshots.get(experiment_id) or {}
    reference = resolve_reference(experiment_id, state, snapshots)
    reference_id = reference.get("reference_id")
    reference_snapshot = snapshots.get(reference_id) if reference_id else None
    entries = []
    for field in fields:
        current = resolve_experiment_field(snapshot, field)
        if field.startswith("metrics."):
            metric_name = field[len("metrics.") :]
            metric_state = (snapshot.get("metric_status") or {}).get(metric_name) or {}
            if metric_state.get("status") == "aggregation_required":
                entries.append(
                    {
                        "field": field,
                        "current": None,
                        "reference": None,
                        "delta": None,
                        "relative_change": None,
                        "status": "aggregation_required",
                        "reason": "Select a game/group or explicit aggregation",
                        "value_text": "aggregation required",
                        "formatted_delta": None,
                        "groups": metric_state.get("groups"),
                        "contributing_run_ids": metric_state.get("contributing_run_ids"),
                    }
                )
                continue
            if metric_state.get("status") == "coverage_incomplete":
                entries.append(
                    {
                        "field": field,
                        "current": None,
                        "reference": None,
                        "delta": None,
                        "relative_change": None,
                        "status": "coverage_incomplete",
                        "reason": "Required groups are missing",
                        "value_text": "coverage incomplete",
                        "formatted_delta": None,
                        "coverage": metric_state.get("coverage"),
                    }
                )
                continue
        if reference.get("status") == "choose_parent":
            entries.append(
                {
                    "field": field,
                    "current": current,
                    "reference": None,
                    "status": "choose_parent",
                    "reason": CHOOSE_PARENT_MARKER,
                    "value_text": (
                        format_metric_value(
                            current,
                            metric_definition_for_field(field, metric_definitions),
                        )
                        if current is not None
                        else MISSING_MARKER
                    ),
                    "formatted_delta": None,
                }
            )
            continue
        if reference_snapshot is None:
            definition = metric_definition_for_field(field, metric_definitions)
            entries.append(
                {
                    "field": field,
                    "current": current,
                    "reference": None,
                    "delta": None,
                    "relative_change": None,
                    "status": "absolute"
                    if reference.get("status") == "absolute"
                    else "no_reference",
                    "reason": None,
                    "value_text": (
                        format_metric_value(current, definition)
                        if current is not None
                        else MISSING_MARKER
                    ),
                    "formatted_delta": None,
                }
            )
            continue
        reference_value = resolve_experiment_field(reference_snapshot, field)
        entry = compare_field_values(current, reference_value, field, metric_definitions)
        entry["reference_id"] = reference_id
        entries.append(entry)
    return {
        "experiment_id": experiment_id,
        "reference": reference,
        "fields": entries,
    }


def panel_selected_ids(panel: dict, state: dict, resolution: dict, snapshots: dict) -> list[str]:
    if panel.get("pinned_ids") is not None:
        return [item for item in panel.get("pinned_ids") if item in snapshots]
    if panel.get("follow_selection", True):
        return list(resolution.get("ids") or [])
    return []


def resolve_panel_metrics(panel: dict, available_metrics: list[str]) -> list[str]:
    resolved = []
    metrics = panel.get("metrics")
    if metrics:
        for name in metrics:
            if isinstance(name, str) and name.endswith("*"):
                prefix = name[:-1]
                resolved.extend(
                    sorted(item for item in available_metrics if item.startswith(prefix))
                )
            elif name in available_metrics:
                resolved.append(name)
        return list(dict.fromkeys(resolved))
    fields = panel.get("fields") or []
    for field in fields:
        if isinstance(field, str) and field.startswith("metrics."):
            name = field[len("metrics.") :]
            if name.endswith("*"):
                prefix = name[:-1]
                resolved.extend(
                    sorted(item for item in available_metrics if item.startswith(prefix))
                )
            elif name in available_metrics:
                resolved.append(name)
    return list(dict.fromkeys(resolved))


def build_lineage_graph(
    snapshots: dict,
    *,
    root_id: str | None = None,
    include_root: bool = True,
    max_depth: int | None = None,
    limit: int = 200,
    reference_map: dict | None = None,
) -> dict:
    ids = set(snapshots)
    if root_id and root_id in snapshots:
        max_depth = 20 if max_depth is None else max_depth
        children = {item: [] for item in snapshots}
        for experiment_id, snapshot in snapshots.items():
            for parent in snapshot.get("parents") or []:
                children.setdefault(parent, []).append(experiment_id)
        seen = set()
        queue = [(root_id, 0)]
        scoped = []
        while queue:
            node, depth = queue.pop(0)
            if node in seen:
                continue
            seen.add(node)
            if depth > 0 or include_root:
                scoped.append(node)
            if depth >= max_depth:
                continue
            for child in sorted(children.get(node, [])):
                if child not in seen:
                    queue.append((child, depth + 1))
        ids = set(scoped)
    truncated = len(ids) > limit
    selected_ids = set(sorted(ids)[:limit])
    nodes = []
    edges = []
    parents_map = {}
    children_map = {item: [] for item in selected_ids}
    for experiment_id in selected_ids:
        snapshot = snapshots.get(experiment_id) or {}
        parents = [parent for parent in (snapshot.get("parents") or []) if parent in selected_ids]
        parents_map[experiment_id] = parents
        for parent in parents:
            children_map.setdefault(parent, []).append(experiment_id)
            edges.append({"source": parent, "target": experiment_id})

    depth = {}

    def get_depth(node, active=None):
        if node in depth:
            return depth[node]
        active = active or set()
        if node in active:
            return 0
        active.add(node)
        node_parents = parents_map.get(node, [])
        value = (
            0 if not node_parents else 1 + max(get_depth(parent, active) for parent in node_parents)
        )
        depth[node] = value
        return value

    levels = {}
    for experiment_id in sorted(selected_ids):
        levels.setdefault(get_depth(experiment_id), []).append(experiment_id)
    positions = {}
    for level, level_ids in levels.items():
        for index, experiment_id in enumerate(level_ids):
            positions[experiment_id] = (
                index - (len(level_ids) - 1) / 2,
                -level,
            )
    for experiment_id in sorted(selected_ids):
        x, y = positions[experiment_id]
        nodes.append(
            {
                "id": experiment_id,
                "x": x,
                "y": y,
                "parents": parents_map.get(experiment_id, []),
                "reference": (reference_map or {}).get(experiment_id),
            }
        )
    return {
        "nodes": nodes,
        "edges": edges,
        "positions": positions,
        "truncated": truncated,
        "total_nodes": len(ids),
        "shown_nodes": len(selected_ids),
    }
