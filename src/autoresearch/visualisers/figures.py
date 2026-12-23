from collections import Counter

import plotly.graph_objects as go


def empirical_cdf(samples):
    values = sorted(float(value) for value in samples)
    if not values:
        return [], []
    total = len(values)
    counts = Counter(values)
    unique_values = sorted(counts)
    cumulative = []
    running = 0
    for value in unique_values:
        running += counts[value]
        cumulative.append(running / total)
    return unique_values, cumulative


def build_cdf_figure(samples, *, name: str = "empirical_cdf"):
    x_values, y_values = empirical_cdf(samples)
    fig = go.Figure()
    if x_values:
        fig.add_trace(
            go.Scatter(
                x=x_values,
                y=y_values,
                mode="lines+markers",
                line={"shape": "hv"},
                name=name,
            )
        )
    fig.update_layout(
        xaxis_title="value",
        yaxis_title="cdf",
        yaxis=dict(range=[0, 1.05]),
        height=340,
        uirevision=f"cdf:{name}",
    )
    return fig


def histogram_counts(samples, bins=None, bins_count: int = 10):
    values = [float(value) for value in samples]
    if not values:
        return [], [], []
    if bins is not None:
        if all(isinstance(item, (list, tuple)) and len(item) == 2 for item in bins):
            ranges = [(float(a), float(b)) for a, b in bins]
        else:
            edges = [float(item) for item in bins]
            if len(edges) < 2:
                raise ValueError("histogram requires at least two bin edges")
            ranges = list(zip(edges[:-1], edges[1:]))
        labels = []
        counts = []
        for index, (low, high) in enumerate(ranges):
            last = index == len(ranges) - 1
            if last:
                count = sum(1 for value in values if low <= value <= high)
            else:
                count = sum(1 for value in values if low <= value < high)
            labels.append(f"[{low:g}, {high:g}{']' if last else ')'}")
            counts.append(count)
        return labels, counts, ranges
    lower, upper = min(values), max(values)
    if lower == upper:
        lower -= 0.5
        upper += 0.5
    bins_count = max(1, int(bins_count))
    width = (upper - lower) / bins_count
    ranges = [(lower + i * width, lower + (i + 1) * width) for i in range(bins_count)]
    counts = [0] * bins_count
    for value in values:
        index = int((value - lower) / width)
        if index >= bins_count:
            index = bins_count - 1
        if index < 0:
            index = 0
        counts[index] += 1
    labels = [f"[{low:g}, {high:g}]" for low, high in ranges]
    return labels, counts, ranges


def build_histogram_figure(samples, bins=None, bins_count: int = 10, *, name: str = "samples"):
    labels, counts, ranges = histogram_counts(samples, bins=bins, bins_count=bins_count)
    fig = go.Figure()
    if labels:
        fig.add_trace(
            go.Bar(
                x=labels,
                y=counts,
                customdata=ranges,
                name=name,
            )
        )
    fig.update_layout(
        xaxis_title="bin",
        yaxis_title="count",
        height=340,
        uirevision=f"histogram:{name}",
    )
    return fig


def build_history_figure(series, *, title: str = "Metric history"):
    fig = go.Figure()
    for item in series or []:
        label = ":".join(
            str(part)
            for part in (
                item.get("run_id") or "run",
                item.get("tag") or "tag",
                f"segment {item.get('segment')}",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=list(item.get("x") or []),
                y=list(item.get("y") or []),
                mode="lines+markers",
                name=label,
            )
        )
    fig.update_layout(
        title=title,
        xaxis_title="step",
        yaxis_title="value",
        height=340,
        uirevision=f"history:{title}",
    )
    return fig


def build_line_figure(series, *, title: str = "Cross-experiment summary"):
    fig = go.Figure()
    for item in series or []:
        fig.add_trace(
            go.Scatter(
                x=list(item.get("x") or []),
                y=list(item.get("y") or []),
                mode="lines+markers",
                name=item.get("name") or item.get("run_id") or "series",
            )
        )
    fig.update_layout(
        title=title,
        height=340,
        uirevision=f"line:{title}",
    )
    return fig


def crosstab_counts(rows, first_column: str, second_column: str):
    pairs = []
    for row in rows:
        if first_column in row and second_column in row:
            pairs.append((row.get(first_column), row.get(second_column)))
    first_values = sorted({str(a) for a, _ in pairs})
    second_values = sorted({str(b) for _, b in pairs})
    counts = Counter((str(a), str(b)) for a, b in pairs)
    table_rows = []
    for first in first_values:
        row = {"category": first}
        for second in second_values:
            row[second] = counts.get((first, second), 0)
        table_rows.append(row)
    return {
        "first_column": first_column,
        "second_column": second_column,
        "first_values": first_values,
        "second_values": second_values,
        "rows": table_rows,
        "counts": counts,
        "total": len(pairs),
    }


def build_stacked_bar_figure(crosstab, *, title: str = "Categorical counts"):
    fig = go.Figure()
    first_values = crosstab.get("first_values") or []
    for second in crosstab.get("second_values") or []:
        y_values = [crosstab["counts"].get((first, second), 0) for first in first_values]
        fig.add_trace(
            go.Bar(
                name=str(second),
                x=first_values,
                y=y_values,
            )
        )
    fig.update_layout(
        barmode="stack",
        title=title,
        height=340,
        uirevision=f"stacked:{title}",
    )
    return fig


def build_frequency_figure(frequencies, *, title: str = "Frequency"):
    labels = [row.get("label") for row in frequencies]
    counts = [row.get("count") for row in frequencies]
    fig = go.Figure(go.Bar(x=labels, y=counts, name="count"))
    fig.update_layout(title=title, height=340, uirevision=f"frequency:{title}")
    return fig
