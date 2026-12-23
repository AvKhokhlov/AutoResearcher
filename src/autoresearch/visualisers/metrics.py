import math
import statistics
from copy import deepcopy


METRIC_KINDS = ("scalar", "series", "samples", "categorical", "table")

VISUALIZERS = {
    "scalar": {
        "value": "scalar value",
        "comparison_bar": "comparison bar",
        "table_cell": "table cell",
        "node_field": "tree node field",
        "table": "table",
    },
    "series": {
        "line": "line chart",
        "points": "scatter points",
        "aligned_band": "aligned band across runs",
        "rolling_mean": "rolling mean series",
        "table": "table",
    },
    "samples": {
        "histogram": "histogram",
        "box": "box plot",
        "violin": "violin plot",
        "cdf": "empirical CDF",
        "paired_scatter": "paired scatter",
        "table": "table",
    },
    "categorical": {
        "frequency_bars": "frequency bars",
        "stacked_bars": "stacked bars",
        "contingency": "contingency table",
        "table": "table",
    },
    "table": {
        "sortable_grid": "sortable grid",
        "pivot": "pivot table",
        "heatmap": "heatmap",
        "scatter_matrix": "scatter matrix",
        "table": "table",
    },
}

COMPATIBILITY_REASONS = {
    "categorical_numeric_reduction": (
        "Numeric reduction is unavailable for categorical metrics; integer codes are labels, "
        "not quantities."
    ),
    "unknown_visualizer": "Visualizer is not registered for this metric kind.",
}

_VALUE_VISUALIZERS = {
    "mean",
    "numeric_mean",
    "average",
    "numeric_reduction",
    "min",
    "max",
    "value",
    "comparison_bar",
    "node_field",
}


def default_metric_definition(name: str, **overrides) -> dict:
    definition = {
        "name": name,
        "kind": "scalar",
        "unit": None,
        "scale": None,
        "direction": None,
        "tolerance": 0.0,
        "bounds": None,
        "axis": None,
        "dimensions": [],
        "provenance": {},
    }
    for key, value in overrides.items():
        definition[key] = value
    return definition


def metric_definition_from_state(name: str, definitions: dict | None = None) -> dict:
    merged = default_metric_definition(name)
    if definitions and name in definitions and isinstance(definitions[name], dict):
        for key, value in definitions[name].items():
            merged[key] = value
    return merged


def check_visualizer_compatibility(kind: str, visualizer: str) -> dict:
    kind = (kind or "").lower()
    visualizer = (visualizer or "").lower()
    if kind == "categorical" and visualizer in _VALUE_VISUALIZERS:
        return {
            "allowed": False,
            "reason_code": "categorical_numeric_reduction",
            "reason": COMPATIBILITY_REASONS["categorical_numeric_reduction"],
        }
    if kind not in VISUALIZERS:
        return {
            "allowed": False,
            "reason_code": "unknown_kind",
            "reason": f"Unknown metric kind: {kind!r}",
        }
    if visualizer in VISUALIZERS[kind]:
        return {"allowed": True, "reason_code": None, "reason": None}
    return {
        "allowed": False,
        "reason_code": "unknown_visualizer",
        "reason": f"Visualizer {visualizer!r} is not registered for {kind} metrics.",
    }


def visualizer_capabilities(definitions: dict | None = None) -> dict:
    capabilities = {}
    for kind, mapping in VISUALIZERS.items():
        capabilities[kind] = [
            {"visualizer": visualizer, "description": description}
            for visualizer, description in mapping.items()
        ]
    capabilities["compatibility"] = {
        "categorical_numeric_reduction": COMPATIBILITY_REASONS["categorical_numeric_reduction"]
    }
    return capabilities


def require_compatible(kind: str, visualizer: str) -> None:
    result = check_visualizer_compatibility(kind, visualizer)
    if not result["allowed"]:
        raise ValueError(result["reason"])


def _table(columns: list[dict], rows: list[dict], metadata: dict | None = None) -> dict:
    return {
        "kind": "table",
        "columns": columns,
        "rows": rows,
        "data": rows,
        "metadata": metadata or {},
    }


def _label_for_code(code, labels) -> str:
    if isinstance(labels, dict):
        return str(labels.get(code, code))
    if isinstance(labels, (list, tuple)) and isinstance(code, int) and 0 <= code < len(labels):
        return str(labels[code])
    return str(code)


def frequency_counts(values, labels=None, order=None) -> dict:
    counts: dict[str, int] = {}
    for value in values:
        label = _label_for_code(value, labels)
        counts[label] = counts.get(label, 0) + 1
    if order is None and isinstance(labels, (list, tuple)):
        order = [str(item) for item in labels]
    elif order is None and isinstance(labels, dict):
        order = [str(labels[key]) for key in labels]
    ordered_labels = []
    if order:
        for label in order:
            label = str(label)
            if label not in ordered_labels:
                ordered_labels.append(label)
    for label in sorted(counts):
        if label not in ordered_labels:
            ordered_labels.append(label)
    rows = [{"label": label, "count": counts.get(label, 0)} for label in ordered_labels]
    return _table(
        [
            {"name": "label", "type": "categorical"},
            {"name": "count", "type": "number"},
        ],
        rows,
        {"kind": "categorical", "source_values": list(values)},
    )


def histogram(samples, bins) -> dict:
    values = [float(value) for value in samples]
    if not bins:
        raise ValueError("histogram requires bins")
    if all(isinstance(item, (list, tuple)) and len(item) == 2 for item in bins):
        edges = [(float(low), float(high)) for low, high in bins]
    else:
        edge_list = [float(edge) for edge in bins]
        if len(edge_list) < 2:
            raise ValueError("histogram requires at least two bin edges")
        edges = list(zip(edge_list[:-1], edge_list[1:]))
    rows = []
    for index, (low, high) in enumerate(edges):
        if high < low or (high == low):
            if high == low:
                raise ValueError("histogram bin bounds must be distinct")
        last = index == len(edges) - 1
        count = 0
        for value in values:
            if last:
                if low <= value <= high:
                    count += 1
            else:
                if low <= value < high:
                    count += 1
        rows.append(
            {
                "bin_start": low,
                "bin_end": high,
                "bin": f"[{low:g}, {high:g}{']' if last else ')'}",
                "count": count,
            }
        )
    return _table(
        [
            {"name": "bin", "type": "categorical"},
            {"name": "bin_start", "type": "number"},
            {"name": "bin_end", "type": "number"},
            {"name": "count", "type": "number"},
        ],
        rows,
        {"kind": "samples", "transform": "histogram", "bins": edges},
    )


def rolling_mean(values, window: int = 2, *, full_windows: bool = True) -> dict:
    if not isinstance(window, int) or window < 1:
        raise ValueError("rolling_mean window must be a positive integer")
    source = [float(value) for value in values]
    result = []
    for index in range(len(source)):
        start = index - window + 1
        if start < 0:
            if full_windows:
                continue
            start = 0
        window_values = source[start : index + 1]
        result.append(statistics.fmean(window_values))
    return {
        "kind": "series",
        "values": result,
        "metadata": {
            "transform": "rolling_mean",
            "window": window,
            "full_windows": full_windows,
            "source_values": list(source),
        },
    }


def _pair_rows(rows):
    normalized = []
    for index, row in enumerate(rows):
        if isinstance(row, dict):
            if "key" in row and "value" in row:
                normalized.append((row["key"], row["value"]))
            else:
                values = list(row.values())
                if len(values) < 2:
                    raise ValueError(f"Row {index} needs a key and value")
                normalized.append((values[0], values[1]))
        elif isinstance(row, (list, tuple)) and len(row) >= 2:
            normalized.append((row[0], row[1]))
        else:
            raise ValueError(f"Row {index} must contain a key and value")
    return normalized


def _reduce_values(values, reducer):
    if reducer in {"last", "last_value"}:
        return values[-1]
    if reducer in {"first", "first_value"}:
        return values[0]
    if reducer == "min":
        return min(values)
    if reducer == "max":
        return max(values)
    if reducer in {"mean", "average"}:
        return statistics.fmean(values)
    if reducer == "median":
        return statistics.median(values)
    if reducer in {"p95", "percentile95"}:
        ordered = sorted(values)
        position = 0.95 * (len(ordered) - 1)
        lower = int(math.floor(position))
        upper = int(math.ceil(position))
        if lower == upper:
            return ordered[lower]
        return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)
    if reducer == "sum":
        return sum(values)
    raise ValueError(f"Unsupported reducer: {reducer!r}")


def reduce_series(values, reducer, *, source_name: str | None = None) -> dict:
    if reducer is None or not str(reducer).strip():
        raise ValueError("A series metric needs an explicit reducer")
    source = list(values)
    if not source:
        raise ValueError("Cannot reduce an empty series")
    result = _reduce_values(source, reducer)
    return {
        "value": result,
        "reducer": reducer,
        "source_series": source,
        "source_name": source_name,
        "kind": "scalar",
        "metadata": {"transform": "reduce_series", "reducer": reducer},
    }


def pair_observations(x_rows, y_rows, *, duplicate_reducer=None) -> dict:
    x_pairs = _pair_rows(x_rows)
    y_pairs = _pair_rows(y_rows)

    def dedupe(pairs, side):
        grouped = {}
        for key, value in pairs:
            grouped.setdefault(key, []).append(value)
        if any(len(values) > 1 for values in grouped.values()):
            if duplicate_reducer is None:
                raise ValueError(
                    f"Ambiguous duplicate keys in {side} observations; provide a reducer"
                )
        return grouped

    x_grouped = dedupe(x_pairs, "x")
    y_grouped = dedupe(y_pairs, "y")
    if duplicate_reducer is not None:
        x_values = {
            key: _reduce_values(values, duplicate_reducer) for key, values in x_grouped.items()
        }
        y_values = {
            key: _reduce_values(values, duplicate_reducer) for key, values in y_grouped.items()
        }
    else:
        x_values = {key: values[0] for key, values in x_grouped.items()}
        y_values = {key: values[0] for key, values in y_grouped.items()}
    common = [key for key in x_values if key in y_values]
    order = {key: index for index, (key, _) in enumerate(x_pairs)}
    common.sort(key=lambda key: order.get(key, 0))
    points = [(x_values[key], y_values[key]) for key in common]
    unmatched_x = [key for key in x_values if key not in y_values]
    unmatched_y = [key for key in y_values if key not in x_values]
    return {
        "kind": "table",
        "points": points,
        "matched_keys": common,
        "matched_count": len(common),
        "unmatched_x": unmatched_x,
        "unmatched_y": unmatched_y,
        "rows": [{"key": key, "x": x_values[key], "y": y_values[key]} for key in common],
        "metadata": {"transform": "pair_observations"},
    }


def compare_values(
    current,
    reference,
    definition: dict | None = None,
    *,
    reference_definition: dict | None = None,
) -> dict:
    definition = definition or {}
    reference_definition = reference_definition or definition
    unit = definition.get("unit")
    reference_unit = reference_definition.get("unit")
    scale = str(definition.get("scale") or "").lower()
    direction = definition.get("direction")
    if direction == "unknown":
        direction = None
    tolerance = float(definition.get("tolerance") or 0.0)
    if tolerance < 0:
        raise ValueError("tolerance must be non-negative")
    percentage_points = str(unit).lower() in {
        "pp",
        "percentage_points",
        "percent",
        "%",
    } or scale in {"fraction", "ratio", "percent", "percentage", "pp"}
    result = {
        "current": current,
        "reference": reference,
        "delta": None,
        "relative_change": None,
        "status": "missing",
        "reason": None,
        "unit": unit,
        "scale": definition.get("scale"),
        "delta_unit": "pp" if percentage_points else unit,
        "direction": direction,
        "tolerance": tolerance,
        "within_tolerance": None,
        "percentage_points": percentage_points,
        "formatted_delta": None,
    }
    if current is None or reference is None:
        result["reason"] = "missing value"
        return result
    if (
        isinstance(current, bool)
        or isinstance(reference, bool)
        or not isinstance(current, (int, float))
        or not isinstance(reference, (int, float))
    ):
        result["status"] = "incomparable"
        result["reason"] = "non-numeric value"
        return result
    current_value = float(current)
    reference_value = float(reference)
    if not math.isfinite(current_value) or not math.isfinite(reference_value):
        result["status"] = "incomparable"
        result["reason"] = "non-finite value"
        return result
    if unit and reference_unit and str(unit) != str(reference_unit):
        result["status"] = "incomparable"
        result["reason"] = "incompatible units"
        return result
    delta = current_value - reference_value
    result["delta"] = delta
    if reference_value != 0:
        result["relative_change"] = delta / reference_value
    comparable_delta = delta * 100.0 if scale in {"fraction", "ratio"} else delta
    delta_unit = "pp" if result["percentage_points"] else (unit or "")
    sign = "+" if comparable_delta > 0 else ""
    if delta_unit:
        result["formatted_delta"] = f"{sign}{comparable_delta:g} {delta_unit}"
    else:
        result["formatted_delta"] = f"{sign}{comparable_delta:g}"
    if direction == "max":
        signed = comparable_delta
    elif direction == "min":
        signed = -comparable_delta
    else:
        result["status"] = "neutral"
        result["reason"] = "unknown direction"
        return result
    if signed > tolerance:
        result["status"] = "better"
    elif signed < -tolerance:
        result["status"] = "worse"
    else:
        result["status"] = "within_tolerance"
    result["within_tolerance"] = result["status"] == "within_tolerance"
    return result


def paired_seed_comparison(reference_values, candidate_values) -> dict:
    def to_map(values):
        if isinstance(values, dict):
            return dict(values)
        result = {}
        for row in values:
            if isinstance(row, dict):
                seed = row.get("seed", row.get("id"))
                value = row.get("value", row.get("score"))
            else:
                seed, value = row
            result[seed] = value
        return result

    reference = to_map(reference_values)
    candidate = to_map(candidate_values)
    common_seeds = sorted(
        [seed for seed in reference if seed in candidate],
        key=lambda seed: str(seed),
    )
    differences = [float(candidate[seed]) - float(reference[seed]) for seed in common_seeds]
    return {
        "common_seeds": common_seeds,
        "matched_pairs": [
            {
                "seed": seed,
                "reference": reference[seed],
                "candidate": candidate[seed],
                "difference": float(candidate[seed]) - float(reference[seed]),
            }
            for seed in common_seeds
        ],
        "matched_count": len(common_seeds),
        "differences": differences,
        "mean_difference": statistics.fmean(differences) if differences else None,
        "unmatched_reference_seeds": sorted(
            [seed for seed in reference if seed not in candidate],
            key=lambda seed: str(seed),
        ),
        "unmatched_candidate_seeds": sorted(
            [seed for seed in candidate if seed not in reference],
            key=lambda seed: str(seed),
        ),
        "reference_mean": (
            statistics.fmean([float(value) for value in reference.values()]) if reference else None
        ),
        "candidate_mean": (
            statistics.fmean([float(value) for value in candidate.values()]) if candidate else None
        ),
    }


def radar_desirability(value, bounds, direction: str = "max") -> dict:
    if value is None:
        return {
            "value": None,
            "desirability": None,
            "out_of_range": False,
            "missing": True,
        }
    if not bounds or len(bounds) != 2:
        raise ValueError("Radar axis bounds must be [lower, upper]")
    lower, upper = float(bounds[0]), float(bounds[1])
    if lower == upper:
        raise ValueError("Radar axis bounds must not be degenerate (lower == upper)")
    if upper < lower:
        raise ValueError("Radar axis upper bound must be greater than lower bound")
    numeric = float(value)
    if direction == "min":
        desirability = (upper - numeric) / (upper - lower)
    elif direction == "max":
        desirability = (numeric - lower) / (upper - lower)
    else:
        raise ValueError(f"Radar direction must be 'min' or 'max', got {direction!r}")
    return {
        "value": numeric,
        "desirability": desirability,
        "out_of_range": numeric < lower or numeric > upper,
        "missing": False,
    }


def radar_series(
    experiment_values: dict,
    metrics: list[str],
    *,
    bounds=None,
    direction: str = "max",
    definitions: dict | None = None,
) -> dict:
    axes = list(metrics)
    bounds_by_axis = {}
    direction_by_axis = {}
    for metric in axes:
        definition = metric_definition_from_state(metric, definitions)
        axis_bounds = definition.get("bounds")
        if isinstance(bounds, dict):
            axis_bounds = bounds.get(metric, axis_bounds)
        elif bounds is not None:
            if isinstance(bounds, (list, tuple)):
                if len(bounds) == 2 and all(isinstance(item, (int, float)) for item in bounds):
                    axis_bounds = bounds
                elif len(bounds) == len(axes):
                    axis_bounds = bounds[axes.index(metric)]
            elif isinstance(bounds, dict):
                axis_bounds = bounds.get(metric)
        if axis_bounds is None:
            axis_bounds = definition.get("bounds")
        if axis_bounds is None:
            raise ValueError(f"Radar axis {metric!r} requires bounds")
        lower, upper = float(axis_bounds[0]), float(axis_bounds[1])
        if lower == upper:
            raise ValueError(f"Radar axis {metric!r} has degenerate bounds [{lower}, {upper}]")
        bounds_by_axis[metric] = [lower, upper]
        explicit_definition = (
            definitions is not None
            and metric in definitions
            and isinstance(definitions[metric], dict)
        )
        if explicit_definition and "direction" in definitions[metric]:
            axis_direction = definitions[metric]["direction"]
        else:
            axis_direction = definition.get("direction") or direction
        if axis_direction == "unknown":
            axis_direction = None
        if axis_direction not in {"max", "min"}:
            raise ValueError(f"Radar axis {metric!r} has unknown direction; declare 'max' or 'min'")
        direction_by_axis[metric] = axis_direction
    series = {}
    table_rows = []
    for experiment_id, values in experiment_values.items():
        raw = {}
        desirability = {}
        missing_axes = []
        out_of_range = []
        for metric in axes:
            value = values.get(metric) if isinstance(values, dict) else None
            if value is None:
                missing_axes.append(metric)
                raw[metric] = None
                desirability[metric] = None
                continue
            result = radar_desirability(value, bounds_by_axis[metric], direction_by_axis[metric])
            raw[metric] = result["value"]
            desirability[metric] = result["desirability"]
            if result["out_of_range"]:
                out_of_range.append(metric)
        row = {"experiment_id": experiment_id}
        row.update(raw)
        table_rows.append(row)
        series[experiment_id] = {
            "raw": raw,
            "desirability": desirability,
            "missing_axes": missing_axes,
            "incomplete": bool(missing_axes),
            "out_of_range": out_of_range,
        }
    return {
        "axes": axes,
        "bounds": bounds_by_axis,
        "direction": direction,
        "direction_by_axis": direction_by_axis,
        "experiments": series,
        "table_rows": table_rows,
    }


def transform_metric(
    values,
    kind: str,
    transform: str,
    *,
    parameters: dict | None = None,
    reducer: str | None = None,
    labels=None,
    bins=None,
    window: int = 2,
    full_windows: bool = True,
    source_name: str | None = None,
) -> dict:
    parameters = parameters or {}
    source_copy = deepcopy(list(values)) if not isinstance(values, dict) else deepcopy(values)
    if transform == "identity":
        return {"kind": kind, "values": source_copy, "metadata": {"transform": "identity"}}
    if transform in {"reduce", "reduction"}:
        if kind == "categorical":
            raise ValueError(COMPATIBILITY_REASONS["categorical_numeric_reduction"])
        return reduce_series(
            values,
            reducer or parameters.get("reducer"),
            source_name=source_name,
        )
    if transform in {"frequency", "counts"}:
        return frequency_counts(values, labels or parameters.get("labels"), parameters.get("order"))
    if transform == "histogram":
        return histogram(values, bins or parameters.get("bins"))
    if transform == "rolling_mean":
        return rolling_mean(
            values,
            window or parameters.get("window", 2),
            full_windows=full_windows
            if full_windows is not None
            else parameters.get("full_windows", True),
        )
    raise ValueError(f"Unsupported transform: {transform!r}")
