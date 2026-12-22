import statistics
from functools import lru_cache

import plotly.graph_objects as go
import streamlit as st

from autoresearch import artifacts, memory, service, stats
from autoresearch.config import load_settings
from autoresearch.db import Store

st.set_page_config(page_title="AutoResearcher", layout="wide")


@lru_cache(maxsize=1)
def _ctx():
    settings = load_settings()
    settings.ensure_dirs()
    store = Store(settings)
    store.init_schema()
    return settings, store


def _experiments(store):
    return service.search_experiments(store, limit=500)


def _lineage_graph(store, project, selected_id):
    nodes = _experiments(store)
    edges = store.read(
        """
        MATCH (c:Experiment {project: $project})-[:DERIVED_FROM]->(p:Experiment {project: $project})
        RETURN c.id AS child, p.id AS parent
        """,
        project=project,
    )
    names = {n["id"]: n.get("name") or n["id"] for n in nodes}
    if not nodes:
        st.info("No experiments yet.")
        return
    children: dict[str, list[str]] = {}
    parents: dict[str, list[str]] = {}
    for edge in edges:
        children.setdefault(edge["parent"], []).append(edge["child"])
        parents.setdefault(edge["child"], []).append(edge["parent"])
    depth: dict[str, int] = {}

    def get_depth(node_id, seen=None):
        if node_id in depth:
            return depth[node_id]
        seen = seen or set()
        if node_id in seen:
            return 0
        seen.add(node_id)
        node_parents = parents.get(node_id, [])
        value = 0 if not node_parents else 1 + max(get_depth(p, seen) for p in node_parents)
        depth[node_id] = value
        return value

    levels: dict[int, list[str]] = {}
    for node in nodes:
        levels.setdefault(get_depth(node["id"]), []).append(node["id"])
    positions = {}
    for level, ids in levels.items():
        for index, node_id in enumerate(sorted(ids)):
            positions[node_id] = (index - (len(ids) - 1) / 2, -level)
    fig = go.Figure()
    for edge in edges:
        if edge["child"] in positions and edge["parent"] in positions:
            x1, y1 = positions[edge["parent"]]
            x2, y2 = positions[edge["child"]]
            fig.add_trace(
                go.Scatter(
                    x=[x1, x2],
                    y=[y1, y2],
                    mode="lines",
                    line={"color": "#888", "width": 1},
                    hoverinfo="skip",
                    showlegend=False,
                )
            )
    node_ids = list(positions)
    fig.add_trace(
        go.Scatter(
            x=[positions[i][0] for i in node_ids],
            y=[positions[i][1] for i in node_ids],
            mode="markers+text",
            text=node_ids,
            textposition="top center",
            hovertext=[f"{i}: {names.get(i, i)}" for i in node_ids],
            hoverinfo="text",
            marker={
                "size": [18 if i == selected_id else 12 for i in node_ids],
                "color": ["#e45756" if i == selected_id else "#4c78a8" for i in node_ids],
            },
            showlegend=False,
        )
    )
    fig.update_layout(
        height=max(300, 160 * (max(levels) + 1)),
        margin=dict(l=20, r=20, t=20, b=20),
        xaxis=dict(visible=False),
        yaxis=dict(visible=False),
    )
    st.plotly_chart(fig, width="stretch")


def _default_metric(metric_names):
    for candidate in (
        "score",
        "reward",
        "mean_reward",
        "win_rate",
        "success_rate",
        "accuracy",
    ):
        if candidate in metric_names:
            return candidate
    return metric_names[0]


def _metrics_overview(store, root_id, metric_names, include_invalid):
    overview = []
    for metric in metric_names:
        board = stats.leaderboard(
            store,
            root_id=root_id,
            metric=metric,
            include_invalid=include_invalid,
            limit=500,
        )
        for row in board:
            overview.append(
                {
                    "metric": metric,
                    "experiment_id": row["experiment_id"],
                    "name": row.get("name") or "",
                    "dataset": row.get("dataset"),
                    "split": row.get("split"),
                    "game": row.get("game"),
                    "mean": row.get("mean"),
                    "median": row.get("median"),
                    "std": row.get("std"),
                    "min": row.get("min"),
                    "max": row.get("max"),
                    "result_count": row.get("result_count", row.get("count")),
                    "run_count": row.get("run_count"),
                }
            )
    overview.sort(
        key=lambda item: (
            item["experiment_id"],
            item["metric"],
            str(item.get("dataset")),
            str(item.get("split")),
            str(item.get("game")),
        )
    )
    return overview


def _experiment_metric_summary(results):
    values_by_metric = {}
    for result in results:
        for metric, value in (result.get("metrics") or {}).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            values_by_metric.setdefault(metric, []).append(float(value))
    summary = []
    for metric in sorted(values_by_metric):
        values = values_by_metric[metric]
        summary.append(
            {
                "metric": metric,
                "count": len(values),
                "mean": statistics.fmean(values),
                "median": statistics.median(values),
                "std": statistics.stdev(values) if len(values) > 1 else None,
                "min": min(values),
                "max": max(values),
            }
        )
    return summary


def _leaderboard_page(store):
    st.header("Leaderboard")
    experiments = _experiments(store)
    roots = ["(all experiments)"] + [e["id"] for e in experiments]
    root_choice = st.selectbox("Subtree root", roots)
    root_id = None if root_choice == "(all experiments)" else root_choice
    metric_names = stats.list_metrics(store)
    if not metric_names:
        st.info("No results recorded yet.")
        return
    include_invalid = st.checkbox("Include invalid/disputed runs", value=False)

    st.subheader(f"All metrics ({len(metric_names)})")
    overview = _metrics_overview(store, root_id, metric_names, include_invalid)
    if overview:
        st.dataframe(overview, width="stretch", hide_index=True)
    else:
        st.info("No matching results for any metric.")

    st.subheader("Metric detail")
    metric = st.selectbox(
        "Metric",
        metric_names,
        index=metric_names.index(_default_metric(metric_names)),
    )
    board = stats.leaderboard(
        store, root_id=root_id, metric=metric, include_invalid=include_invalid
    )
    if not board:
        st.info(f"No matching results for metric {metric!r}.")
        return
    st.dataframe(board, width="stretch", hide_index=True)
    fig = go.Figure(
        go.Bar(
            x=[row["mean"] for row in board],
            y=[row["experiment_id"] for row in board],
            orientation="h",
            error_y=dict(
                type="data",
                array=[row["std"] or 0 for row in board],
                visible=True,
            ),
        )
    )
    fig.update_layout(yaxis=dict(autorange="reversed"), xaxis_title=metric, height=350)
    st.plotly_chart(fig, width="stretch")


def _experiments_page(store, settings):
    st.header("Experiments")
    experiments = _experiments(store)
    if not experiments:
        st.info("No experiments yet. Ask the agent to create one.")
        return
    ids = [e["id"] for e in experiments]
    selected = st.selectbox("Select experiment", ids)
    exp = service.get_experiment(store, selected)

    cols = st.columns(3)
    cols[0].metric("Status", exp.get("status") or "-")
    cols[1].metric("Model", exp.get("model_name") or "-")
    cols[2].metric("Quantization", str(exp.get("quantization") or "-"))
    if exp.get("description"):
        st.write(exp["description"])
    research_fields = (
        "hypothesis",
        "motivation",
        "observations",
        "conclusion",
        "limitations",
        "next_steps",
    )
    for label in research_fields:
        if exp.get(label):
            st.markdown(f"**{label.replace('_', ' ').title()}:** {exp[label]}")
    st.caption(f"parents: {exp.get('parents')} | children: {exp.get('children')}")

    with st.expander("Resolved configuration", expanded=False):
        st.json(exp.get("config"))
    with st.expander("Lineage", expanded=True):
        _lineage_graph(store, settings.project, selected)
        lineage = service.get_lineage(store, selected)
        st.caption(
            f"ancestors: {[a['id'] for a in lineage['ancestors']]} | "
            f"descendants: {[d['id'] for d in lineage['descendants']]}"
        )

    runs = service.list_runs(store, selected)
    st.subheader(f"Runs ({len(runs)})")
    if runs:
        st.dataframe(
            [
                {
                    "run_id": run["id"],
                    "status": run.get("status"),
                    "assessment": run.get("assessment"),
                    "seed": run.get("seed"),
                    "started_at": run.get("started_at"),
                    "finished_at": run.get("finished_at"),
                    "exit_code": run.get("exit_code"),
                }
                for run in runs
            ],
            width="stretch",
        )
    results = service.get_results(store, selected)
    st.subheader(f"Results ({len(results)})")
    if results:
        rows = []
        for result in results:
            row = {
                "run_id": result["run_id"],
                "game": result.get("game"),
                "split": result.get("split"),
                "assessment": result.get("assessment"),
            }
            row.update(result.get("metrics") or {})
            rows.append(row)
        st.dataframe(rows, width="stretch")
        metric_summary = _experiment_metric_summary(results)
        if metric_summary:
            st.markdown("**Metric summary**")
            st.dataframe(metric_summary, width="stretch", hide_index=True)
    else:
        st.caption("No results yet.")

    artifacts_list = artifacts.list_artifacts(store, selected)
    st.subheader(f"Artifacts ({len(artifacts_list)})")
    if artifacts_list:
        st.dataframe(
            [
                {
                    "role": item.get("role"),
                    "logical_path": item.get("logical_path"),
                    "format": item.get("format"),
                    "size_bytes": item.get("size_bytes"),
                    "sha256": item.get("sha256"),
                }
                for item in artifacts_list
            ],
            width="stretch",
        )
    if st.button("Generate report"):
        report = stats.generate_report(store, selected)
        st.success(f"Saved to {report['path']}")
        st.markdown(report["report"])


def _memory_page(settings):
    st.header("Memory & tasks")
    files = memory.list_memory(settings)
    selected = st.selectbox(
        "File", ["RESEARCH_STATE.md"] + [f for f in files if f != "RESEARCH_STATE.md"]
    )
    content = memory.read_memory(settings, selected)
    st.markdown(content or "_Empty_")
    st.subheader("Tasks")
    tasks = memory.list_tasks(settings)
    if tasks:
        st.dataframe(tasks, width="stretch")
    else:
        st.caption("No tasks yet.")


def main():
    settings, store = _ctx()
    st.sidebar.title("AutoResearcher")
    st.sidebar.caption(f"project: {settings.project}\n\n{settings.root}")
    page = st.sidebar.radio("Page", ["Leaderboard", "Experiments", "Memory & tasks"])
    if page == "Leaderboard":
        _leaderboard_page(store)
    elif page == "Experiments":
        _experiments_page(store, settings)
    else:
        _memory_page(settings)


if __name__ == "__main__":
    main()
