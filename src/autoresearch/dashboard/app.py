import json
import statistics
from functools import lru_cache

import plotly.graph_objects as go
import streamlit as st

from autoresearch import (
    artifacts,
    dashboard_state,
    dashboard_view,
    memory,
    metric_model,
    service,
    stats,
)
from autoresearch.visualisers import data as visualiser_data
from autoresearch.visualisers import figures as visualiser_figures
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


def _md_table(rows, columns=None):
    if not rows:
        return None
    columns = columns or list(rows[0].keys())

    def clean(value):
        if value is None:
            return "-"
        return str(value).replace("|", "\\|").replace("\n", " ")

    lines = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(clean(row.get(col)) for col in columns) + " |")
    return "\n".join(lines)


def _display_preset_name(display):
    mapping = {
        "compact": "Compact",
        "configuration": "Configuration",
        "metrics": "Metrics",
        "changes": "Changes",
        "custom": "Custom",
    }
    return mapping.get(str(display or "").lower(), "Custom")


def _preset_fields(preset, current_fields, available_fields):
    config_fields = [field for field in available_fields if field.startswith("config.")]
    metric_fields = [field for field in available_fields if field.startswith("metrics.")]
    if preset == "Configuration":
        preferred = [f for f in ("config.model", "quantization") if f in available_fields]
        return preferred or config_fields[:2]
    if preset == "Metrics":
        return metric_fields[:8] or [f for f in current_fields if f.startswith("metrics.")]
    if preset == "Compact":
        preferred = [f for f in ("config.model", "quantization") if f in available_fields]
        return preferred or list(current_fields)[:2]
    if preset == "Changes":
        return list(current_fields)
    return list(current_fields)


def _dashboard_base_state(store, workspace_id):
    result = dashboard_state.get_dashboard(
        store,
        workspace_id,
        include_capabilities=True,
        include_inventory=True,
        limit=500,
    )
    return result


def _commit_browser_ops(store, settings, workspace_id, expected_generation, expected_revision, ops):
    try:
        result = dashboard_state.update_dashboard(
            store,
            workspace_id,
            expected_generation=expected_generation,
            expected_revision=expected_revision,
            operations=ops,
            writer="browser",
        )
        st.session_state.pop(f"dash_pending_{workspace_id}", None)
        return result
    except dashboard_state.DashboardError as exc:
        if exc.code in {"revision_conflict", "cohort_conflict"}:
            st.session_state[f"dash_pending_{workspace_id}"] = {
                "ops": ops,
                "expected_generation": expected_generation,
                "expected_revision": expected_revision,
                "error": exc.to_dict(),
            }
        return {"ok": False, **exc.to_dict()}


def _sync_widget(key, value, token):
    dirty = st.session_state.get("dash_dirty_keys") or set()
    if key in dirty:
        return
    token_key = f"{key}__token"
    if st.session_state.get(token_key) != token or key not in st.session_state:
        st.session_state[key] = value
        st.session_state[token_key] = token


def _mark_dirty_key(workspace_id, key):
    dirty = set(st.session_state.get("dash_dirty_keys") or set())
    dirty.add(key)
    st.session_state["dash_dirty_keys"] = dirty
    base_key = f"dash_draft_base_{workspace_id}"
    if base_key not in st.session_state:
        st.session_state[base_key] = st.session_state.get(f"dash_meta_{workspace_id}") or {}


def _mark_draft_widget(workspace_id, key):
    _mark_dirty_key(workspace_id, key)


def _clear_draft(workspace_id):
    st.session_state.pop(f"dash_draft_base_{workspace_id}", None)
    st.session_state.pop("dash_dirty_keys", None)


def _draft_version(workspace_id, state):
    base = st.session_state.get(f"dash_draft_base_{workspace_id}")
    if base and base.get("generation") and base.get("revision") is not None:
        return base["generation"], base["revision"]
    return state["generation"], state["revision"]


def _field_entry_map(evaluated):
    return {entry["field"]: entry for entry in evaluated["fields"]}


def _display_status(entry):
    status = entry.get("status")
    if status == "choose_parent":
        return "choose parent"
    if status == "within_tolerance":
        return "within tolerance"
    if status == "no_reference":
        return "absolute"
    return str(status).replace("_", " ")


def _format_field_entry(entry):
    value_text = entry.get("value_text") or dashboard_view.MISSING_MARKER
    delta_text = entry.get("formatted_delta")
    status = _display_status(entry)
    if entry.get("status") == "choose_parent":
        return f"{value_text} | choose parent"
    if delta_text:
        return f"{value_text} ({delta_text}, {status})"
    if entry.get("status") not in {"same", "absolute", "no_reference"}:
        return f"{value_text} ({status})"
    return value_text


def _graph_selection_ids(event, visible_ids, node_trace_index):
    if event is None:
        return None
    selection = (
        event.get("selection") if isinstance(event, dict) else getattr(event, "selection", None)
    )
    if selection is None:
        return None
    points = (
        selection.get("points")
        if isinstance(selection, dict)
        else getattr(selection, "points", None)
    )
    if not points:
        return None
    clicked = set()
    for point in points:
        if isinstance(point, dict):
            curve_number = point.get("curve_number")
            point_index = point.get("point_index")
            customdata = point.get("customdata")
        else:
            curve_number = getattr(point, "curve_number", None)
            point_index = getattr(point, "point_index", None)
            customdata = getattr(point, "customdata", None)
        if curve_number is not None and curve_number != node_trace_index:
            continue
        value = None
        if isinstance(customdata, (list, tuple)) and customdata:
            value = customdata[0]
        elif isinstance(customdata, str):
            value = customdata
        elif (
            curve_number == node_trace_index
            and isinstance(point_index, int)
            and 0 <= point_index < len(visible_ids)
        ):
            value = visible_ids[point_index]
        if value in visible_ids:
            clicked.add(value)
    return clicked


def _render_tree_graph(
    store,
    workspace_id,
    state,
    snapshots,
    resolution,
    panel,
    available_metrics,
    metric_definitions,
    collapsed_branches,
):
    scope = (state.get("selection") or {}).get("scope") or {}
    root_id = scope.get("root")
    include_root = scope.get("include_root", True)
    max_depth = scope.get("max_depth")
    if root_id and root_id not in snapshots and snapshots:
        root_id = None
    graph = dashboard_view.build_lineage_graph(
        snapshots,
        root_id=root_id,
        include_root=include_root,
        max_depth=max_depth,
        limit=200,
    )
    all_ids = [node["id"] for node in graph["nodes"]]
    if root_id and root_id in snapshots:
        children = {item: [] for item in snapshots}
        for item, snapshot in snapshots.items():
            for parent in snapshot.get("parents") or []:
                children.setdefault(parent, []).append(item)
        branches = sorted(children.get(root_id, []))
    else:
        branches = sorted(
            item for item, snapshot in snapshots.items() if not (snapshot.get("parents") or [])
        )
    if branches:
        st.caption("Branches")
        for branch in branches:
            key = f"dash_expand_{workspace_id}_{branch}"
            _sync_widget(key, True, f"{workspace_id}:{state['generation']}:{state['revision']}")
            collapsed = not st.checkbox(
                f"Expand branch {branch}",
                key=key,
            )
            if collapsed:
                collapsed_branches.add(branch)
    hidden_ids = set()
    for item in all_ids:
        snapshot = snapshots.get(item) or {}
        parents = snapshot.get("parents") or []
        if item in collapsed_branches:
            hidden_ids.add(item)
        elif any(parent in hidden_ids for parent in parents):
            hidden_ids.add(item)
    visible_ids = [item for item in all_ids if item not in hidden_ids]
    selected_ids = set(resolution.get("ids") or [])
    hidden_selected = len(selected_ids & hidden_ids)
    st.caption(
        f"Selected: {len(selected_ids)} | Hidden selected: {hidden_selected} | "
        f"Visible experiments: {len(visible_ids)} / {len(all_ids)}"
    )
    if graph["truncated"]:
        st.warning(
            f"Graph truncated: showing {graph['shown_nodes']} of "
            f"{graph['total_nodes']} experiments."
        )
    fields = panel.get("fields") or []
    if str(panel.get("display") or "").lower() == "changes":
        fields = dashboard_state.discover_fields(snapshots)
    display = str(panel.get("display") or "compact").lower()
    labels = {}
    evaluated_by_id = {}
    reference_map = {}
    for experiment_id in visible_ids:
        evaluated = dashboard_view.evaluate_node_fields(
            experiment_id,
            fields,
            state,
            snapshots,
            metric_definitions=metric_definitions,
        )
        evaluated_by_id[experiment_id] = evaluated
        reference = evaluated["reference"]
        reference_map[experiment_id] = reference.get("reference_id") or reference.get("status")
        entries = evaluated["fields"]
        if display == "changes":
            entries = [
                entry
                for entry in entries
                if entry.get("status") not in {"same", "within_tolerance"}
            ]
        lines = [experiment_id]
        for entry in entries:
            lines.append(f"{entry['field']}: {_format_field_entry(entry)}")
        if evaluated["reference"].get("status") == "choose_parent":
            lines.append("choose parent")
        labels[experiment_id] = "\n".join(lines)
    fig = go.Figure()
    positions = graph["positions"]
    edge_trace_count = 0
    for edge in graph["edges"]:
        if edge["source"] not in positions or edge["target"] not in positions:
            continue
        if edge["source"] in hidden_ids or edge["target"] in hidden_ids:
            continue
        x1, y1 = positions[edge["source"]]
        x2, y2 = positions[edge["target"]]
        fig.add_trace(
            go.Scatter(
                x=[x1, x2],
                y=[y1, y2],
                mode="lines+markers",
                line={"color": "#888", "width": 1.5},
                marker={"size": [5, 5], "color": "#888"},
                hoverinfo="skip",
                showlegend=False,
                name="edges",
            )
        )
        edge_trace_count += 1
        fig.add_annotation(
            x=x2,
            y=y2,
            ax=x1,
            ay=y1,
            xref="x",
            yref="y",
            axref="x",
            ayref="y",
            showarrow=True,
            arrowhead=2,
            arrowsize=1,
            arrowwidth=1,
            arrowcolor="#888",
            text="",
        )
    visible_node_ids = [item for item in visible_ids if item in positions]
    node_trace_index = edge_trace_count
    if visible_node_ids:
        fig.add_trace(
            go.Scatter(
                x=[positions[item][0] for item in visible_node_ids],
                y=[positions[item][1] for item in visible_node_ids],
                mode="markers+text",
                text=[labels[item] for item in visible_node_ids],
                textposition="top center",
                hovertext=[labels[item] for item in visible_node_ids],
                hoverinfo="text",
                customdata=[[item] for item in visible_node_ids],
                marker={
                    "size": [18 if item in selected_ids else 12 for item in visible_node_ids],
                    "color": [
                        "#e45756" if item in selected_ids else "#4c78a8"
                        for item in visible_node_ids
                    ],
                },
                showlegend=False,
                name="experiments",
            )
        )
    fig.update_layout(
        height=max(360, 180 * (max((node["y"] * -1 for node in graph["nodes"]), default=0) + 1)),
        margin=dict(l=20, r=20, t=30, b=20),
        xaxis=dict(visible=False),
        yaxis=dict(visible=False),
        uirevision=f"{workspace_id}:{root_id}:{scope}",
    )
    graph_event = st.plotly_chart(
        fig,
        width="stretch",
        key=f"tree_graph_{workspace_id}_{panel['id']}",
        on_select="rerun",
        selection_mode=("points", "box", "lasso"),
    )
    clicked_ids = _graph_selection_ids(graph_event, visible_node_ids, node_trace_index)
    if clicked_ids:
        hidden_selected = selected_ids & hidden_ids
        new_ids = sorted(clicked_ids | hidden_selected)
        current_selected = sorted(selected_ids)
        signature = (
            tuple(new_ids),
            state["generation"],
            state["revision"],
        )
        sig_key = f"dash_graph_sig_{workspace_id}_{panel['id']}"
        if new_ids != current_selected and st.session_state.get(sig_key) != signature:
            st.session_state[sig_key] = signature
            current_selection = (
                st.session_state.get(f"dash_current_selection_{workspace_id}")
                or state.get("selection")
                or {}
            )
            new_selection = {
                **current_selection,
                "mode": "explicit",
                "ids": new_ids,
            }
            settings_ctx, store_ctx = _ctx()
            _commit_browser_ops(
                store_ctx,
                settings_ctx,
                workspace_id,
                state["generation"],
                state["revision"],
                [{"op": "set_selection", "selection": new_selection}],
            )
    table_rows = []
    for experiment_id in visible_node_ids:
        evaluated = evaluated_by_id[experiment_id]
        reference = evaluated["reference"]
        for entry in evaluated["fields"]:
            if display == "changes" and entry.get("status") in {"same", "within_tolerance"}:
                continue
            table_rows.append(
                {
                    "experiment": experiment_id,
                    "reference": reference.get("reference_id") or reference.get("status"),
                    "field": entry["field"],
                    "value": entry.get("value_text"),
                    "delta": entry.get("formatted_delta"),
                    "status": _display_status(entry),
                }
            )
    if table_rows:
        table_md = _md_table(
            table_rows, ["experiment", "reference", "field", "value", "delta", "status"]
        )
        if table_md:
            st.markdown(table_md)
    if not selected_ids:
        st.info("No experiments selected.")
    return evaluated_by_id, hidden_selected


def _render_table_panel(workspace_id, state, snapshots, resolution, panel, metric_definitions):
    selected_ids = dashboard_view.panel_selected_ids(panel, state, resolution, snapshots)
    pinned = panel.get("pinned_ids") is not None
    if pinned:
        st.caption(f"Pinned cohort: {', '.join(selected_ids) or '(empty)'}")
    if not selected_ids:
        st.info("Empty selection")
        return
    fields = panel.get("fields") or []
    rows = []
    for experiment_id in selected_ids:
        evaluated = dashboard_view.evaluate_node_fields(
            experiment_id,
            fields,
            state,
            snapshots,
            metric_definitions=metric_definitions,
        )
        entry_map = {item["field"]: item for item in evaluated["fields"]}
        row = {
            "experiment": experiment_id,
            "reference": evaluated["reference"].get("reference_id")
            or evaluated["reference"].get("status"),
        }
        for field in fields:
            entry = entry_map[field]
            row[f"{field} value"] = entry.get("value_text")
            row[f"{field} delta"] = entry.get("formatted_delta")
            row[f"{field} status"] = _display_status(entry)
        rows.append(row)
    columns = list(rows[0].keys()) if rows else []
    md = _md_table(rows, columns)
    if md:
        st.markdown(md)
    st.dataframe(rows, width="stretch", hide_index=True)


def _render_radar_panel(
    workspace_id, state, snapshots, resolution, panel, available_metrics_list, metric_definitions
):
    selected_ids = dashboard_view.panel_selected_ids(panel, state, resolution, snapshots)
    if not selected_ids:
        st.info("Empty selection")
        return
    metrics = dashboard_view.resolve_panel_metrics(panel, available_metrics_list)
    if not metrics:
        st.warning("Radar panel has no resolvable metrics.")
        return
    st.caption("Radar axes: " + ", ".join(metrics))
    experiment_values = {
        experiment_id: (snapshots.get(experiment_id) or {}).get("metrics") or {}
        for experiment_id in selected_ids
    }
    direction = panel.get("direction") or "max"
    bounds = panel.get("bounds")
    try:
        radar = metric_model.radar_series(
            experiment_values,
            metrics,
            bounds=bounds,
            direction=direction,
            definitions=metric_definitions,
        )
    except ValueError as exc:
        st.error(str(exc))
        return
    fig = go.Figure()
    for experiment_id in selected_ids:
        series = radar["experiments"][experiment_id]
        desirability = [series["desirability"].get(metric) for metric in metrics]
        raw = [series["raw"].get(metric) for metric in metrics]
        fig.add_trace(
            go.Scatterpolar(
                r=[value if value is not None else None for value in desirability],
                theta=metrics,
                name=experiment_id,
                customdata=raw,
                hovertemplate=(
                    "%{theta}<br>desirability=%{r}<br>raw=%{customdata}<extra>"
                    + experiment_id
                    + "</extra>"
                ),
                connectgaps=False,
            )
        )
        if series["incomplete"]:
            st.warning(
                f"{experiment_id} polygon incomplete; missing axes: "
                f"{', '.join(series['missing_axes'])}"
            )
        if series["out_of_range"]:
            st.warning(
                f"{experiment_id} has out-of-range values on: {', '.join(series['out_of_range'])}"
            )
    fig.update_layout(
        polar=dict(radialaxis=dict(visible=True, range=[0, 1])),
        height=420,
        uirevision=f"{workspace_id}:{panel['id']}",
    )
    st.plotly_chart(fig, width="stretch", key=f"radar_{workspace_id}_{panel['id']}")
    table_rows = radar["table_rows"]
    md = _md_table(table_rows, ["experiment_id", *metrics])
    if md:
        st.markdown(md)
    desirability_rows = []
    for experiment_id in selected_ids:
        series = radar["experiments"][experiment_id]
        row = {"experiment_id": experiment_id, "incomplete": series["incomplete"]}
        for metric in metrics:
            row[metric] = series["desirability"].get(metric)
        desirability_rows.append(row)
    st.dataframe(desirability_rows, width="stretch", hide_index=True)


def _render_heatmap_panel(workspace_id, state, snapshots, resolution, panel, metric_definitions):
    selected_ids = dashboard_view.panel_selected_ids(panel, state, resolution, snapshots)
    if not selected_ids:
        st.info("Empty selection")
        return
    fields = panel.get("fields") or []
    rows = []
    z = []
    for experiment_id in selected_ids:
        evaluated = dashboard_view.evaluate_node_fields(
            experiment_id, fields, state, snapshots, metric_definitions=metric_definitions
        )
        entry_map = {entry["field"]: entry for entry in evaluated["fields"]}
        row = {"experiment": experiment_id}
        values = []
        for field in fields:
            value = entry_map[field].get("current")
            numeric = (
                float(value)
                if isinstance(value, (int, float)) and not isinstance(value, bool)
                else None
            )
            row[field] = entry_map[field].get("value_text")
            values.append(numeric)
        rows.append(row)
        z.append(values)
    if fields:
        fig = go.Figure(
            go.Heatmap(
                z=z,
                x=fields,
                y=selected_ids,
                colorscale="Viridis",
            )
        )
        fig.update_layout(
            height=360,
            uirevision=f"{workspace_id}:{panel['id']}",
        )
        st.plotly_chart(fig, width="stretch", key=f"heatmap_{workspace_id}_{panel['id']}")
    md = _md_table(rows, ["experiment", *fields])
    if md:
        st.markdown(md)


def _render_basic_panel(
    workspace_id,
    state,
    snapshots,
    resolution,
    panel,
    available_metrics_list,
    metric_definitions,
    store=None,
):
    kind = panel.get("kind")
    selected_ids = dashboard_view.panel_selected_ids(panel, state, resolution, snapshots)
    if not selected_ids:
        st.info("Empty selection")
        return
    if store is None:
        settings_ctx, store = _ctx()
    history_bound = bool(
        panel.get("artifact_sha256")
        or panel.get("history_artifact")
        or panel.get("artifact")
        or panel.get("history")
    )
    resolved = visualiser_data.resolve_panel_data(
        store, state, panel, snapshots, selected_ids=selected_ids
    )
    if not resolved.get("available"):
        if kind not in {"line", "points"} or history_bound:
            st.info(resolved.get("reason") or "Panel data is unavailable.")
            return
        figure = None
    else:
        figure, resolved = visualiser_data.build_panel_figure(
            store,
            state,
            panel,
            snapshots,
            selected_ids=selected_ids,
        )
    if kind == "contingency" and resolved.get("crosstab"):
        crosstab = resolved["crosstab"]
        md = _md_table(
            crosstab["rows"],
            ["category", *crosstab["second_values"]],
        )
        if md:
            st.markdown(md)
        return
    if kind in {"box", "violin"}:
        values = resolved.get("values") or []
        trace = (
            go.Box(y=values, name=str(panel.get("id") or "samples"))
            if kind == "box"
            else go.Violin(y=values, name=str(panel.get("id") or "samples"))
        )
        figure = go.Figure(trace)
        figure.update_layout(height=340, uirevision=f"{workspace_id}:{panel['id']}")
        st.plotly_chart(figure, width="stretch", key=f"{kind}_{workspace_id}_{panel['id']}")
        return
    if figure is not None:
        st.plotly_chart(
            figure,
            width="stretch",
            key=f"visualiser_{workspace_id}_{panel['id']}",
        )
        if resolved.get("metric"):
            st.caption(
                f"Metric: {resolved['metric']} | "
                f"source: {resolved.get('aggregation') or resolved.get('kind')} | "
                f"observations: {len(resolved.get('values') or [])}"
            )
        if resolved.get("rows"):
            columns = list(resolved["rows"][0].keys())
            md = _md_table(resolved["rows"][:50], columns)
            if md:
                st.markdown(md)
        return
    metrics = dashboard_view.resolve_panel_metrics(panel, available_metrics_list)
    if not metrics:
        st.info("No metrics configured for panel.")
        return
    series = []
    for experiment_id in selected_ids:
        values = [
            (snapshots.get(experiment_id) or {}).get("metrics", {}).get(metric)
            for metric in metrics
        ]
        series.append(
            {
                "name": experiment_id,
                "x": metrics,
                "y": values,
            }
        )
    if kind in {"line", "points"}:
        st.caption("Cross-experiment summary (explicitly aggregated values)")
        fig = visualiser_figures.build_line_figure(
            series, title=str(panel.get("id") or "Cross-experiment summary")
        )
        st.plotly_chart(fig, width="stretch", key=f"summary_{workspace_id}_{panel['id']}")
        return
    st.info("This visualizer is unavailable for the selected panel data.")


@st.fragment(run_every=0.5)
def _dashboard_live(settings, store, workspace_id):
    try:
        state_fast = dashboard_state.read_state(settings, workspace_id, create=True, store=None)
        panels_preview = state_fast.get("panels") or []
        lineage_panel = next(
            (item for item in panels_preview if item.get("kind") in {"lineage", "tree"}),
            None,
        )
        tree_panel_id = (
            lineage_panel["id"]
            if lineage_panel
            else (panels_preview[0]["id"] if panels_preview else "tree")
        )
        objective = dashboard_state.resolve_state_objective(state_fast, tree_panel_id)
        cache_key = json.dumps(
            {
                "project": settings.project,
                "workspace": workspace_id,
                "objective": objective,
            },
            sort_keys=True,
        )
        data_rev = dashboard_state.data_revision(store)
        cached = st.session_state.get(f"dash_data_cache_{workspace_id}")
        if cached is None or cached.get("key") != cache_key or cached.get("data_rev") != data_rev:
            snapshots = dashboard_state.load_snapshots(store, objective=objective)
            st.session_state[f"dash_data_cache_{workspace_id}"] = {
                "key": cache_key,
                "data_rev": data_rev,
                "snapshots": snapshots,
            }
        else:
            snapshots = cached["snapshots"]
        result = dashboard_state.get_dashboard(
            store,
            workspace_id,
            include_capabilities=True,
            include_inventory=True,
            limit=500,
            snapshots=snapshots,
        )
    except dashboard_state.DashboardError:
        snapshots = {}
        result = dashboard_state.get_dashboard(
            store, workspace_id, include_capabilities=True, include_inventory=True
        )
    if result.get("ok") is False:
        st.warning(result.get("message") or "Dashboard state is malformed.")
        if result.get("recovery_available"):
            st.caption(
                f"Previous validated copy: revision {result.get('previous_revision')} "
                f"generation {result.get('previous_generation')}"
            )
            if st.button("Recover previous dashboard copy", key=f"recover_{workspace_id}"):
                recovered = dashboard_state.recover_dashboard(store, workspace_id)
                st.success(f"Recovered revision {recovered['revision']}")
                st.rerun()
        return
    state = result
    if not snapshots:
        snapshots = dashboard_state.load_snapshots(store)
    resolution = result["resolved_selection"]
    metric_definitions = result.get("metric_definitions") or {}
    available_metrics_list = sorted(
        {name for snapshot in snapshots.values() for name in (snapshot.get("metrics") or {})}
        | set(metric_definitions)
    )
    available_fields = dashboard_state.discover_fields(snapshots) if snapshots else []
    token = f"{workspace_id}:{state['generation']}:{state['revision']}"
    st.session_state["dash_active_workspace"] = workspace_id
    st.session_state[f"dash_meta_{workspace_id}"] = {
        "generation": state["generation"],
        "revision": state["revision"],
    }
    st.session_state[f"dash_current_selection_{workspace_id}"] = state.get("selection") or {}
    st.session_state[f"dash_available_fields_{workspace_id}"] = available_fields

    st.header("Experiment tree")
    st.caption(
        f"project: {settings.project} | workspace: {workspace_id} | "
        f"revision: {state['revision']} | generation: {state['generation']}"
    )

    pending = st.session_state.get(f"dash_pending_{workspace_id}")
    if pending:
        error = pending.get("error") or {}
        st.warning(
            "Conflict: newer dashboard state exists; your intended edit is preserved. "
            + str(error.get("message") or "")
        )
        col_pending_a, col_pending_b = st.columns(2)
        if col_pending_a.button("Reapply pending edit", key=f"reapply_{workspace_id}"):
            fresh = dashboard_state.get_dashboard(
                store, workspace_id, include_capabilities=False, include_inventory=False
            )
            retried = _commit_browser_ops(
                store,
                settings,
                workspace_id,
                fresh["generation"],
                fresh["revision"],
                pending["ops"],
            )
            if retried.get("ok"):
                _clear_draft(workspace_id)
                st.rerun()
        if col_pending_b.button("Discard pending edit", key=f"discard_{workspace_id}"):
            st.session_state.pop(f"dash_pending_{workspace_id}", None)
            st.rerun()

    experiment_ids = sorted(snapshots)
    selection = state.get("selection") or {}
    scope = selection.get("scope") or {}
    selected_ids_state = list(selection.get("ids") or [])
    if selection.get("mode") == "query":
        selected_ids_state = list(resolution.get("ids") or [])
    selection_key = f"dash_selected_{workspace_id}"
    _sync_widget(selection_key, selected_ids_state, token)

    with st.expander("Tree controls", expanded=True):
        c1, c2, c3, c4 = st.columns([2, 1, 1, 1])
        with c1:
            root_options = ["(none)"] + experiment_ids
            current_root = scope.get("root") if scope.get("root") in experiment_ids else "(none)"
            root_key = f"dash_scope_root_{workspace_id}"
            _sync_widget(root_key, current_root, token)
            scope_root = st.selectbox("Scope root", root_options, key=root_key)
        with c2:
            depth_key = f"dash_scope_depth_{workspace_id}"
            _sync_widget(depth_key, int(scope.get("max_depth") or 2), token)
            depth_value = st.number_input(
                "Depth limit", min_value=0, max_value=20, step=1, key=depth_key
            )
        with c3:
            include_key = f"dash_scope_include_{workspace_id}"
            _sync_widget(include_key, bool(scope.get("include_root", True)), token)
            include_root = st.checkbox("Include root", key=include_key)
        with c4:
            query_mode = selection.get("mode") == "query"
            query_key = f"dash_query_mode_{workspace_id}"
            _sync_widget(query_key, query_mode, token)
            use_query = st.checkbox("Dynamic descendant query", key=query_key)
        b1, b2, b3 = st.columns(3)
        if b1.button("Select descendants", key=f"select_desc_{workspace_id}"):
            root_value = None if scope_root == "(none)" else scope_root
            new_selection = {
                **selection,
                "mode": "query",
                "scope": {
                    "root": root_value,
                    "include_root": include_root,
                    "max_depth": int(depth_value),
                },
            }
            _commit_browser_ops(
                store,
                settings,
                workspace_id,
                state["generation"],
                state["revision"],
                [{"op": "set_selection", "selection": new_selection}],
            )
            st.rerun()
        if b2.button("Clear selection", key=f"clear_selection_{workspace_id}"):
            new_selection = {
                **selection,
                "mode": "explicit",
                "ids": [],
            }
            _commit_browser_ops(
                store,
                settings,
                workspace_id,
                state["generation"],
                state["revision"],
                [{"op": "set_selection", "selection": new_selection}],
            )
            st.rerun()
        if b3.button("Apply scope / query mode", key=f"apply_scope_{workspace_id}"):
            root_value = None if scope_root == "(none)" else scope_root
            new_selection = {
                **selection,
                "mode": "query" if use_query else "explicit",
                "scope": {
                    "root": root_value,
                    "include_root": include_root,
                    "max_depth": int(depth_value),
                },
            }
            _commit_browser_ops(
                store,
                settings,
                workspace_id,
                state["generation"],
                state["revision"],
                [{"op": "set_selection", "selection": new_selection}],
            )
            st.rerun()
        st.multiselect(
            "Selected experiments",
            experiment_ids,
            key=selection_key,
            on_change=_on_selection_change,
        )
        selected_set = set(resolved_shown := resolution.get("ids") or [])
        counts_placeholder = st.empty()
        counts_placeholder.caption(
            f"Selected: {len(resolved_shown)} | "
            f"Excluded: {max(0, len(experiment_ids) - len(selected_set))}"
        )

    # Reference picker
    reference = state.get("reference") or {}
    with st.expander("Reference", expanded=True):
        mode_options = ["parent", "root", "baseline", "absolute"]
        current_mode = reference.get("mode") or "parent"
        if current_mode == "pinned":
            current_mode = "baseline"
        if current_mode not in mode_options:
            current_mode = "parent"
        mode_key = f"dash_ref_mode_{workspace_id}"
        _sync_widget(mode_key, current_mode, token)
        chosen_mode = st.selectbox(
            "Reference mode",
            mode_options,
            key=mode_key,
            on_change=_on_reference_mode_change,
        )
        if chosen_mode == "baseline":
            baseline_options = [""] + experiment_ids
            current_baseline = reference.get("id") or ""
            if current_baseline not in baseline_options:
                baseline_options.append(current_baseline)
            baseline_key = f"dash_ref_baseline_{workspace_id}"
            _sync_widget(baseline_key, current_baseline, token)
            st.selectbox(
                "Reference baseline",
                baseline_options,
                key=baseline_key,
                on_change=_on_reference_baseline_change,
            )
        if chosen_mode == "parent":
            parent_map = dict(reference.get("parent_by_child") or {})
            multi_parent_ids = [
                experiment_id
                for experiment_id in experiment_ids
                if len((snapshots.get(experiment_id) or {}).get("parents") or []) > 1
            ]
            for experiment_id in multi_parent_ids:
                parents = snapshots[experiment_id].get("parents") or []
                options = ["(choose parent)"] + parents
                current_parent = parent_map.get(experiment_id)
                default = current_parent if current_parent in parents else "(choose parent)"
                key = f"dash_parent_choice_{workspace_id}_{experiment_id}"
                _sync_widget(key, default, token)
                st.selectbox(
                    f"Parent reference for {experiment_id}",
                    options,
                    key=key,
                    on_change=_on_parent_choice_change,
                    args=(experiment_id,),
                )

    # Tree panel display controls
    panels = list(state.get("panels") or [])
    tree_panel = next(
        (item for item in panels if item.get("id") == tree_panel_id),
        panels[0] if panels else None,
    )
    if tree_panel is not None:
        preset_key = f"dash_tree_display_{workspace_id}"
        current_preset = _display_preset_name(tree_panel.get("display"))
        _sync_widget(preset_key, current_preset, token)
        st.session_state.setdefault(f"dash_preset_cache_{workspace_id}", {})
        cache = st.session_state[f"dash_preset_cache_{workspace_id}"]
        if tree_panel.get("id") not in cache:
            cache[tree_panel["id"]] = {current_preset: list(tree_panel.get("fields") or [])}
        else:
            cache[tree_panel["id"]][current_preset] = list(tree_panel.get("fields") or [])
        c1, c2 = st.columns([1, 3])
        with c1:
            st.selectbox(
                "Node display",
                ["Compact", "Configuration", "Metrics", "Changes", "Custom"],
                key=preset_key,
                on_change=_on_tree_display_change,
                args=(tree_panel["id"],),
            )
        with c2:
            fields_key = f"dash_tree_fields_{workspace_id}"
            _sync_widget(
                fields_key,
                list(tree_panel.get("fields") or []),
                token,
            )
            st.multiselect(
                "Node fields",
                available_fields,
                key=fields_key,
                on_change=_on_tree_fields_change,
                args=(tree_panel["id"],),
            )

    objective = result.get("objective")
    if objective:
        st.caption(
            "Metric objective: aggregation={aggregation}, games={games}, direction={direction}, "
            "require_full_coverage={coverage}".format(
                aggregation=objective.get("aggregation"),
                games=objective.get("games"),
                direction=objective.get("direction") or "max",
                coverage=objective.get("require_full_coverage", False),
            )
        )
    aggregation_required_metrics = sorted(
        {
            metric
            for snapshot in snapshots.values()
            for metric, metric_state in (snapshot.get("metric_status") or {}).items()
            if metric_state.get("status") == "aggregation_required"
        }
    )
    if aggregation_required_metrics:
        st.warning(
            "Aggregation required for multi-group metrics: "
            + ", ".join(aggregation_required_metrics)
            + ". Select a game/group or configure explicit aggregation."
        )

    # Render layout panels
    layout = list(state.get("layout") or [])
    collapsed_branches = set()
    rendered_ids = set()
    for row in layout:
        panel_ids = [item for item in row if item in {p["id"] for p in panels}]
        if not panel_ids:
            continue
        columns = st.columns(len(panel_ids)) if len(panel_ids) > 1 else [st.container()]
        for column, panel_id in zip(columns, panel_ids):
            panel = next(item for item in panels if item["id"] == panel_id)
            with column:
                with st.container(key=f"dash_panel_{workspace_id}_{panel_id}"):
                    st.subheader(panel_id)
                    kind = panel.get("kind")
                    if kind in {"lineage", "tree"}:
                        _render_tree_graph(
                            store,
                            workspace_id,
                            state,
                            snapshots,
                            resolution,
                            panel,
                            available_metrics_list,
                            metric_definitions,
                            collapsed_branches,
                        )
                    elif kind == "table":
                        _render_table_panel(
                            workspace_id,
                            state,
                            snapshots,
                            resolution,
                            panel,
                            metric_definitions,
                        )
                    elif kind == "radar":
                        _render_radar_panel(
                            workspace_id,
                            state,
                            snapshots,
                            resolution,
                            panel,
                            available_metrics_list,
                            metric_definitions,
                        )
                    elif kind == "heatmap":
                        _render_heatmap_panel(
                            workspace_id,
                            state,
                            snapshots,
                            resolution,
                            panel,
                            metric_definitions,
                        )
                    else:
                        _render_basic_panel(
                            workspace_id,
                            state,
                            snapshots,
                            resolution,
                            panel,
                            available_metrics_list,
                            metric_definitions,
                            store=store,
                        )
                    rendered_ids.add(panel_id)

    # Panel administration
    with st.expander("Panels and layout", expanded=False):
        panel_ids = [panel["id"] for panel in panels]
        if panel_ids:
            selected_panel_key = f"dash_manage_panel_{workspace_id}"
            _sync_widget(selected_panel_key, panel_ids[0], token)
            managed_panel_id = st.selectbox("Panel to edit", panel_ids, key=selected_panel_key)
            managed_panel = next(panel for panel in panels if panel["id"] == managed_panel_id)
            follow_key = f"dash_manage_follow_{workspace_id}_{managed_panel_id}"
            _sync_widget(follow_key, bool(managed_panel.get("follow_selection", True)), token)
            follow = st.checkbox(
                "Follow selection",
                key=follow_key,
                on_change=_mark_draft_widget,
                args=(workspace_id, follow_key),
            )
            pinned_key = f"dash_manage_pinned_{workspace_id}_{managed_panel_id}"
            _sync_widget(pinned_key, list(managed_panel.get("pinned_ids") or []), token)
            pinned_ids = st.multiselect(
                "Pinned cohort (optional)",
                experiment_ids,
                key=pinned_key,
                on_change=_mark_draft_widget,
                args=(workspace_id, pinned_key),
            )
            metrics_text_key = f"dash_manage_metrics_{workspace_id}_{managed_panel_id}"
            _sync_widget(
                metrics_text_key,
                ", ".join(managed_panel.get("metrics") or []),
                token,
            )
            metrics_text = st.text_input("Panel metrics (comma separated)", key=metrics_text_key)
            bounds_key = f"dash_manage_bounds_{workspace_id}_{managed_panel_id}"
            current_bounds = managed_panel.get("bounds")
            bounds_default = (
                ", ".join(str(item) for item in current_bounds)
                if isinstance(current_bounds, list)
                else ""
            )
            _sync_widget(bounds_key, bounds_default, token)
            bounds_text = st.text_input(
                "Panel bounds (low, high)",
                key=bounds_key,
                on_change=_mark_draft_widget,
                args=(workspace_id, bounds_key),
            )
            fields_key_manage = f"dash_manage_fields_{workspace_id}_{managed_panel_id}"
            _sync_widget(
                fields_key_manage,
                list(managed_panel.get("fields") or []),
                token,
            )
            managed_fields = st.multiselect(
                "Panel fields",
                available_fields,
                key=fields_key_manage,
                on_change=_mark_draft_widget,
                args=(workspace_id, fields_key_manage),
            )
            ch1, ch2 = st.columns(2)
            if ch1.button("Update panel", key=f"update_panel_{workspace_id}"):
                changes = {
                    "follow_selection": follow,
                    "fields": managed_fields,
                }
                if pinned_ids:
                    changes["pinned_ids"] = pinned_ids
                elif "pinned_ids" in managed_panel:
                    changes["pinned_ids"] = None
                if metrics_text.strip():
                    changes["metrics"] = [
                        item.strip() for item in metrics_text.split(",") if item.strip()
                    ]
                if bounds_text.strip():
                    try:
                        parsed_bounds = [
                            float(item.strip()) for item in bounds_text.split(",") if item.strip()
                        ]
                        if len(parsed_bounds) == 2:
                            changes["bounds"] = parsed_bounds
                    except ValueError:
                        st.error("Bounds must be two numbers")
                        parsed_bounds = None
                used_generation, used_revision = _draft_version(workspace_id, state)
                commit = _commit_browser_ops(
                    store,
                    settings,
                    workspace_id,
                    used_generation,
                    used_revision,
                    [{"op": "update_panel", "id": managed_panel_id, "panel": changes}],
                )
                if commit.get("ok"):
                    _clear_draft(workspace_id)
                st.rerun()
            if ch2.button("Remove panel", key=f"remove_panel_{workspace_id}"):
                if len(panels) > 1:
                    _commit_browser_ops(
                        store,
                        settings,
                        workspace_id,
                        state["generation"],
                        state["revision"],
                        [{"op": "remove_panel", "id": managed_panel_id}],
                    )
                    st.rerun()
                else:
                    st.error("Cannot remove the last panel")
            if st.button("Move panel up", key=f"move_up_{workspace_id}"):
                flat = [item for row in layout for item in row]
                if flat.index(managed_panel_id) > 0:
                    idx = flat.index(managed_panel_id)
                    flat[idx - 1], flat[idx] = flat[idx], flat[idx - 1]
                    _commit_browser_ops(
                        store,
                        settings,
                        workspace_id,
                        state["generation"],
                        state["revision"],
                        [{"op": "set_layout", "rows": [flat]}],
                    )
                    st.rerun()
            if st.button("Move panel down", key=f"move_down_{workspace_id}"):
                flat = [item for row in layout for item in row]
                idx = flat.index(managed_panel_id)
                if idx < len(flat) - 1:
                    flat[idx], flat[idx + 1] = flat[idx + 1], flat[idx]
                    _commit_browser_ops(
                        store,
                        settings,
                        workspace_id,
                        state["generation"],
                        state["revision"],
                        [{"op": "set_layout", "rows": [flat]}],
                    )
                    st.rerun()
        with st.form(f"add_panel_form_{workspace_id}"):
            form_keys = [
                f"dash_new_panel_id_{workspace_id}",
                f"dash_new_panel_fields_{workspace_id}",
                f"dash_new_panel_metrics_{workspace_id}",
                f"dash_new_panel_bounds_{workspace_id}",
            ]
            form_base_key = f"dash_add_form_base_{workspace_id}"
            if not any(st.session_state.get(key) for key in form_keys):
                st.session_state[form_base_key] = {
                    "generation": state["generation"],
                    "revision": state["revision"],
                }
            new_id = st.text_input("New panel ID", key=form_keys[0])
            new_kind = st.selectbox(
                "New panel kind",
                ["radar", "table", "heatmap", "line", "histogram", "frequency_bars", "lineage"],
            )
            new_fields = st.text_input("New panel fields (comma separated)", key=form_keys[1])
            new_metrics = st.text_input("New panel metrics (comma separated)", key=form_keys[2])
            new_bounds = st.text_input("New panel bounds (low, high)", key=form_keys[3])
            new_direction = st.selectbox("New panel direction", ["max", "min"])
            new_follow = st.checkbox("New panel follows selection", value=True)
            if st.form_submit_button("Add panel"):
                panel = {
                    "id": new_id.strip(),
                    "kind": new_kind,
                    "follow_selection": new_follow,
                    "fields": [item.strip() for item in new_fields.split(",") if item.strip()],
                }
                metrics = [item.strip() for item in new_metrics.split(",") if item.strip()]
                if metrics:
                    panel["metrics"] = metrics
                if new_kind == "radar":
                    panel["direction"] = new_direction
                    if new_bounds.strip():
                        try:
                            panel["bounds"] = [
                                float(item.strip())
                                for item in new_bounds.split(",")
                                if item.strip()
                            ]
                        except ValueError:
                            st.error("Bounds must be two numbers")
                base = st.session_state.get(form_base_key) or {
                    "generation": state["generation"],
                    "revision": state["revision"],
                }
                commit = _commit_browser_ops(
                    store,
                    settings,
                    workspace_id,
                    base["generation"],
                    base["revision"],
                    [{"op": "add_panel", "panel": panel}],
                )
                if commit.get("ok"):
                    for key in form_keys:
                        st.session_state.pop(key, None)
                    st.session_state.pop(form_base_key, None)
                st.rerun()

    # Saved views
    with st.expander("Saved views", expanded=False):
        saved = dashboard_state.manage_dashboard(store, "list", workspace_id=workspace_id)
        saved_names = [item["name"] for item in saved.get("items") or []]
        save_name = st.text_input("Save view as", key=f"dash_save_name_{workspace_id}")
        if st.button("Save current view", key=f"dash_save_button_{workspace_id}"):
            if not save_name.strip():
                st.error("Enter a view name")
            else:
                try:
                    dashboard_state.manage_dashboard(
                        store,
                        "save",
                        workspace_id=workspace_id,
                        name=save_name.strip(),
                        expected_generation=state["generation"],
                        expected_revision=state["revision"],
                    )
                    st.success(f"Saved view {save_name.strip()} from revision {state['revision']}")
                    st.rerun()
                except dashboard_state.DashboardError as exc:
                    st.error(f"{exc.code}: {exc.message}")
        if saved_names:
            view_key = f"dash_load_view_{workspace_id}"
            _sync_widget(view_key, saved_names[0], token)
            chosen_view = st.selectbox("Saved view", saved_names, key=view_key)
            lc1, lc2 = st.columns(2)
            if lc1.button("Load saved view", key=f"dash_load_button_{workspace_id}"):
                try:
                    dashboard_state.manage_dashboard(
                        store,
                        "load",
                        workspace_id=workspace_id,
                        name=chosen_view,
                        expected_generation=state["generation"],
                        expected_revision=state["revision"],
                    )
                    st.rerun()
                except dashboard_state.DashboardError as exc:
                    st.error(f"{exc.code}: {exc.message}")
            if lc2.button("Delete saved view", key=f"dash_delete_button_{workspace_id}"):
                dashboard_state.manage_dashboard(
                    store, "delete", workspace_id=workspace_id, name=chosen_view
                )
                st.rerun()


def _on_selection_change():
    settings, store = _ctx()
    workspace_id = st.session_state.get("dash_active_workspace", "main")
    meta = st.session_state.get(f"dash_meta_{workspace_id}") or {}
    selected = st.session_state.get(f"dash_selected_{workspace_id}", [])
    current = st.session_state.get(f"dash_current_selection_{workspace_id}") or {}
    new_selection = {**current, "mode": "explicit", "ids": list(selected)}
    _commit_browser_ops(
        store,
        settings,
        workspace_id,
        meta.get("generation"),
        meta.get("revision"),
        [{"op": "set_selection", "selection": new_selection}],
    )


def _on_reference_mode_change():
    settings, store = _ctx()
    workspace_id = st.session_state.get("dash_active_workspace", "main")
    meta = st.session_state.get(f"dash_meta_{workspace_id}") or {}
    mode = st.session_state.get(f"dash_ref_mode_{workspace_id}", "parent")
    reference = {"mode": mode, "parent_by_child": {}}
    if mode == "baseline":
        reference["id"] = st.session_state.get(f"dash_ref_baseline_{workspace_id}", "")
        if not reference["id"]:
            reference.pop("id")
    _commit_browser_ops(
        store,
        settings,
        workspace_id,
        meta.get("generation"),
        meta.get("revision"),
        [{"op": "set_reference", "reference": reference}],
    )


def _on_reference_baseline_change():
    settings, store = _ctx()
    workspace_id = st.session_state.get("dash_active_workspace", "main")
    meta = st.session_state.get(f"dash_meta_{workspace_id}") or {}
    baseline = st.session_state.get(f"dash_ref_baseline_{workspace_id}", "")
    reference = {"mode": "baseline", "parent_by_child": {}}
    if baseline:
        reference["id"] = baseline
    _commit_browser_ops(
        store,
        settings,
        workspace_id,
        meta.get("generation"),
        meta.get("revision"),
        [{"op": "set_reference", "reference": reference}],
    )


def _on_parent_choice_change(experiment_id):
    settings, store = _ctx()
    workspace_id = st.session_state.get("dash_active_workspace", "main")
    meta = st.session_state.get(f"dash_meta_{workspace_id}") or {}
    current_state = dashboard_state.read_state(settings, workspace_id, create=False, store=store)
    parent_map = dict((current_state.get("reference") or {}).get("parent_by_child") or {})
    choice = st.session_state.get(
        f"dash_parent_choice_{workspace_id}_{experiment_id}", "(choose parent)"
    )
    if choice == "(choose parent)":
        parent_map.pop(experiment_id, None)
    else:
        parent_map[experiment_id] = choice
    _commit_browser_ops(
        store,
        settings,
        workspace_id,
        meta.get("generation"),
        meta.get("revision"),
        [
            {
                "op": "set_reference",
                "reference": {"mode": "parent", "parent_by_child": parent_map},
            }
        ],
    )


def _on_tree_display_change(panel_id):
    settings, store = _ctx()
    workspace_id = st.session_state.get("dash_active_workspace", "main")
    meta = st.session_state.get(f"dash_meta_{workspace_id}") or {}
    preset_label = st.session_state.get(f"dash_tree_display_{workspace_id}", "Custom")
    display = {
        "Compact": "compact",
        "Configuration": "configuration",
        "Metrics": "metrics",
        "Changes": "changes",
        "Custom": "custom",
    }.get(preset_label, "custom")
    available_fields = st.session_state.get(f"dash_available_fields_{workspace_id}") or []
    current_state = dashboard_state.read_state(settings, workspace_id, create=False, store=store)
    panel = next(
        (item for item in current_state.get("panels") or [] if item["id"] == panel_id), None
    )
    current_fields = list((panel or {}).get("fields") or [])
    cache = st.session_state.setdefault(f"dash_preset_cache_{workspace_id}", {})
    fields = cache.get(panel_id, {}).get(preset_label)
    if fields is None:
        fields = _preset_fields(preset_label, current_fields, available_fields)
    cache.setdefault(panel_id, {})[preset_label] = list(fields)
    st.session_state[f"dash_tree_fields_{workspace_id}"] = list(fields)
    _commit_browser_ops(
        store,
        settings,
        workspace_id,
        meta.get("generation"),
        meta.get("revision"),
        [{"op": "update_panel", "id": panel_id, "panel": {"display": display, "fields": fields}}],
    )


def _on_tree_fields_change(panel_id):
    settings, store = _ctx()
    workspace_id = st.session_state.get("dash_active_workspace", "main")
    meta = st.session_state.get(f"dash_meta_{workspace_id}") or {}
    fields = list(st.session_state.get(f"dash_tree_fields_{workspace_id}", []))
    preset_label = st.session_state.get(f"dash_tree_display_{workspace_id}", "Custom")
    cache = st.session_state.setdefault(f"dash_preset_cache_{workspace_id}", {})
    cache.setdefault(panel_id, {})[preset_label] = list(fields)
    display = {
        "Compact": "compact",
        "Configuration": "configuration",
        "Metrics": "metrics",
        "Changes": "changes",
        "Custom": "custom",
    }.get(preset_label, "custom")
    _commit_browser_ops(
        store,
        settings,
        workspace_id,
        meta.get("generation"),
        meta.get("revision"),
        [{"op": "update_panel", "id": panel_id, "panel": {"display": display, "fields": fields}}],
    )


def _dashboard_page(settings, store):
    query_workspace = None
    try:
        query_workspace = st.query_params.get("workspace")
    except Exception:
        query_workspace = None
    default_workspace = query_workspace or "main"
    workspace_key = "dash_workspace_input"
    if workspace_key not in st.session_state:
        st.session_state[workspace_key] = default_workspace
    workspace_id = st.text_input("Workspace ID", key=workspace_key)
    try:
        workspace_id = dashboard_state.validate_workspace_id(workspace_id)
    except dashboard_state.DashboardError as exc:
        st.error(exc.message)
        return
    _dashboard_live(settings, store, workspace_id)


def main():
    settings, store = _ctx()
    st.sidebar.title("AutoResearcher")
    st.sidebar.caption(f"project: {settings.project}\n\n{settings.root}")
    page = st.sidebar.radio(
        "Page", ["Experiment tree", "Leaderboard", "Experiments", "Memory & tasks"]
    )
    if page == "Experiment tree":
        _dashboard_page(settings, store)
    elif page == "Leaderboard":
        _leaderboard_page(store)
    elif page == "Experiments":
        _experiments_page(store, settings)
    else:
        _memory_page(settings)


if __name__ == "__main__":
    main()
