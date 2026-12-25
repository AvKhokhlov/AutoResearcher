import os
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components

from autoresearch import dashboard_state, memory, service, stats
from autoresearch.config import load_settings
from autoresearch.dashboard import opencode_chat, tree_view
from autoresearch.db import Store

st.set_page_config(
    page_title="AutoResearcher",
    layout="wide",
    initial_sidebar_state="expanded",
)

PREFERRED_METRICS = (
    "score_game_award",
    "score",
    "turns",
    "game_seconds",
    "gameplay_seconds",
    "menu_seconds",
    "avg_commands_per_reply",
    "avg_cursor_x",
    "avg_cursor_y",
    "explored_operations",
    "median_reply_s",
    "reasoning_events",
)
METADATA_FIELDS = (
    "status",
    "theme",
    "model_name",
    "model_type",
    "quantization",
    "algorithm",
    "hypothesis",
    "description",
    "motivation",
    "observations",
    "conclusion",
    "limitations",
    "next_steps",
    "created_at",
    "updated_at",
)


@lru_cache(maxsize=1)
def _ctx():
    settings = load_settings()
    settings.ensure_dirs()
    store = Store(settings)
    store.init_schema()
    return settings, store


def _available_metric_names(snapshots):
    names = set()
    for snapshot in snapshots.values():
        names.update((snapshot.get("metric_observations") or {}).keys())
        names.update((snapshot.get("metrics") or {}).keys())
    return sorted(names)


def _tree_page(settings, store):
    st.title("Experiment Tree")
    base_snapshots = dashboard_state.load_snapshots(store)
    if not base_snapshots:
        st.info("No experiments yet.")
        return

    metric_names = _available_metric_names(base_snapshots)
    experiment_ids = sorted(base_snapshots)
    preferred = [name for name in PREFERRED_METRICS if name in metric_names]
    if not preferred:
        preferred = metric_names[:5]
    default_metadata = [
        field
        for field in ("status", "theme", "model_name", "quantization", "hypothesis")
        if field in METADATA_FIELDS
    ]

    with st.expander("Node content settings", expanded=False):
        settings_cols = st.columns([2, 2, 1])
        with settings_cols[0]:
            metrics = st.multiselect(
                "Metrics shown when a node is in metrics mode",
                metric_names,
                default=preferred,
                key="tree_metrics",
            )
        with settings_cols[1]:
            metadata_fields = st.multiselect(
                "Metadata shown when a node is in metadata mode",
                list(METADATA_FIELDS),
                default=default_metadata,
                key="tree_metadata_fields",
            )
        with settings_cols[2]:
            aggregation = st.selectbox(
                "Aggregation",
                ["macro_mean", "mean"],
                index=0,
                key="tree_aggregation",
            )
            show_delta = st.checkbox(
                "Parent deltas",
                value=True,
                key="tree_show_delta",
            )

    snapshots = dashboard_state.load_snapshots(
        store,
        objective={"aggregation": aggregation, "direction": "max"},
    )

    query_exp = st.query_params.get("exp")
    if isinstance(query_exp, list):
        query_exp = query_exp[0] if query_exp else None
    if query_exp in snapshots:
        st.session_state["tree_selected"] = query_exp
    if st.session_state.get("tree_selected") not in snapshots:
        roots = [
            experiment_id
            for experiment_id in experiment_ids
            if not (snapshots[experiment_id].get("parents") or [])
        ]
        st.session_state["tree_selected"] = (roots or experiment_ids)[0]
    selected_id = st.selectbox(
        "Selected experiment",
        experiment_ids,
        key="tree_selected",
    )

    tree_html, height_or_error = tree_view.build_tree_component(
        snapshots,
        selected_id=selected_id,
        metrics=metrics,
        metadata_fields=metadata_fields,
        show_delta=show_delta,
    )
    if tree_html is None:
        st.error(height_or_error)
    else:
        st.caption(
            "Click a node to select it. Right-click a node to switch metrics/metadata "
            "for that node, its subtree, or all nodes."
        )
        components.html(tree_html, height=height_or_error, scrolling=False)

    snapshot = snapshots.get(selected_id) or {}
    st.divider()
    st.subheader(snapshot.get("name") or selected_id)
    st.caption(
        f"{selected_id} | status: {snapshot.get('status') or '-'} | "
        f"theme: {snapshot.get('theme') or '-'} | "
        f"model: {snapshot.get('model_name') or '-'} | "
        f"quantization: {snapshot.get('quantization') or '-'}"
    )
    if snapshot.get("description"):
        st.write(snapshot["description"])

    overview_tab, metrics_tab, runs_tab = st.tabs(
        ["Overview", "Metrics", "Runs & results"]
    )
    with overview_tab:
        for field in (
            "hypothesis",
            "motivation",
            "observations",
            "conclusion",
            "limitations",
            "next_steps",
        ):
            if snapshot.get(field):
                st.markdown(f"**{field.replace('_', ' ').title()}:** {snapshot[field]}")
        parents = snapshot.get("parents") or []
        children = snapshot.get("children") or []
        st.caption(f"parents: {parents or '-'} | children: {children or '-'}")
    with metrics_tab:
        rows = []
        for metric in metric_names:
            value = tree_view.metric_value(snapshot, metric)
            if value is not None:
                rows.append({"metric": metric, "value": value})
        if rows:
            st.dataframe(rows, hide_index=True, width="stretch")
        else:
            st.caption("No metrics yet.")
    with runs_tab:
        runs = service.list_runs(store, selected_id)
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
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("No runs yet.")
        results = service.get_results(store, selected_id)
        if results:
            st.markdown("**Results**")
            table = []
            for result in results:
                row = {
                    "run_id": result["run_id"],
                    "game": result.get("game"),
                    "split": result.get("split"),
                }
                row.update(result.get("metrics") or {})
                table.append(row)
            st.dataframe(table, hide_index=True, width="stretch")


def _leaderboard_page(store):
    st.title("Leaderboard")
    metric_names = stats.list_metrics(store)
    if not metric_names:
        st.info("No results recorded yet.")
        return
    default = "score_game_award" if "score_game_award" in metric_names else metric_names[0]
    metric = st.selectbox(
        "Metric",
        metric_names,
        index=metric_names.index(default),
        key="leaderboard_metric",
    )
    aggregation = st.selectbox(
        "Aggregation across groups",
        ["macro_mean", "mean"],
        index=0,
        key="leaderboard_aggregation",
    )
    board = stats.leaderboard(
        store,
        metric=metric,
        aggregation=aggregation,
        direction="max",
    )
    if not board:
        st.info(f"No matching results for metric {metric!r}.")
        return
    rows = [
        {
            "experiment_id": row.get("experiment_id"),
            "name": row.get("name"),
            "score": row.get("score", row.get("mean")),
            "results": row.get("result_count"),
            "runs": row.get("run_count"),
        }
        for row in board
    ]
    st.dataframe(rows, hide_index=True, width="stretch")
    fig = go.Figure(
        go.Bar(
            x=[row["score"] for row in rows],
            y=[row["experiment_id"] for row in rows],
            orientation="h",
        )
    )
    fig.update_layout(
        xaxis_title=metric,
        yaxis=dict(autorange="reversed"),
        height=340,
        margin=dict(l=10, r=10, t=20, b=40),
    )
    st.plotly_chart(fig, width="stretch")


def _chat_env(settings):
    return {
        "AUTORESEARCH_HOME": str(settings.home),
        "AUTORESEARCH_PROJECT": settings.project,
        "NEO4J_URI": settings.neo4j_uri,
        "NEO4J_USER": settings.neo4j_user,
        "NEO4J_PASSWORD": settings.neo4j_password,
    }


@st.cache_data(ttl=120)
def _models():
    return opencode_chat.available_models()


def _render_message(message, reasoning_expanded=False):
    role = "user" if message["role"] == "user" else "assistant"
    with st.chat_message(role):
        if message.get("text"):
            st.markdown(message["text"])
        if message.get("error"):
            st.error(message["error"])
        if message.get("tool_errors"):
            st.error("\n".join(message["tool_errors"]))
        if message.get("reasoning"):
            with st.expander("Thinking", expanded=reasoning_expanded):
                st.markdown(message["reasoning"])
        if message.get("tools"):
            with st.expander(
                f"Tools used ({len(message['tools'])})",
                expanded=reasoning_expanded,
            ):
                st.code("\n".join(message["tools"]))


def _new_chat():
    st.session_state.pop("chat_session_id", None)
    st.session_state.pop("chat_last", None)
    st.session_state["chat_open"] = True


def _open_chat_session(session_id):
    st.session_state["chat_session_id"] = session_id
    st.session_state["chat_open"] = True
    st.rerun()


def _toggle_chat():
    st.session_state["chat_open"] = not st.session_state.get("chat_open", True)


def _chat_registry_path(settings):
    return settings.root / "dashboards" / "chat_sessions.json"


@st.fragment(run_every=2.0)
def _chat_history_fragment(repo_root, active, registry_path):
    registered = opencode_chat.load_session_registry(registry_path)
    sessions = opencode_chat.list_sessions(repo_root, allowed_ids=registered)
    session_ids = [item["id"] for item in sessions]
    titles = {item["id"]: item["title"] for item in sessions}
    times = {
        item["id"]: item.get("updated") or item.get("created") for item in sessions
    }
    if not session_ids:
        st.caption("No chats yet.")
        return
    with st.container(height=260, border=False, gap="small"):
        for session_id in session_ids:
            title = str(titles.get(session_id) or session_id)
            timestamp = times.get(session_id)
            if timestamp:
                moment = datetime.fromtimestamp(float(timestamp) / 1000.0)
                time_label = moment.strftime("%H:%M")
                if moment.date() != datetime.now().date():
                    time_label = moment.strftime("%m-%d %H:%M")
            else:
                time_label = "--:--"
            label_prefix = f"{time_label}  "
            available = 44 - len(label_prefix)
            short_title = (
                title
                if len(title) <= available
                else title[: max(1, available - 1)].rstrip() + "…"
            )
            label = label_prefix + short_title
            full_help = f"{time_label} · {title}"
            st.button(
                label,
                key=f"chat_history_{session_id}",
                type="secondary" if session_id == active else "tertiary",
                width="stretch",
                wrap=False,
                help=full_help,
                on_click=_open_chat_session,
                args=(session_id,),
            )


def _chat_sidebar(settings):
    repo_root = Path(
        os.environ.get("AUTORESEARCH_CHAT_DIR")
        or Path(__file__).resolve().parents[3]
    ).resolve()
    models = _models()
    default_model = os.environ.get("AUTORESEARCH_CHAT_MODEL")
    if not default_model or (models and default_model not in models):
        if "deepseek/deepseek-flash" in models:
            default_model = "deepseek/deepseek-flash"
        elif models:
            default_model = models[0]
        else:
            default_model = "deepseek/deepseek-flash"
    active = st.session_state.get("chat_session_id")
    registry_path = _chat_registry_path(settings)
    registered = opencode_chat.load_session_registry(registry_path)
    if "chat_session_initialized" not in st.session_state:
        st.session_state["chat_session_initialized"] = True
        if not active and registered:
            recent = opencode_chat.list_sessions(
                repo_root, limit=1, allowed_ids=registered
            )
            if recent:
                active = recent[0]["id"]
                st.session_state["chat_session_id"] = active
    if active and active not in registered:
        st.session_state.pop("chat_session_id", None)
        active = None

    with st.sidebar:
        st.markdown("### AutoResearcher")
        st.caption(f"project: {settings.project}")
        with st.container(key="chat_sidebar"):
            st.button(
                "New chat",
                icon=":material/edit_square:",
                key="chat_new_session",
                type="tertiary",
                width="stretch",
                on_click=_new_chat,
            )
            if models:
                model = st.selectbox(
                    "Model",
                    models,
                    index=models.index(default_model) if default_model in models else 0,
                    key="chat_model",
                    label_visibility="collapsed",
                )
            else:
                model = st.text_input(
                    "Model",
                    value=default_model,
                    key="chat_model_text",
                    label_visibility="collapsed",
                )
            st.caption("Chats")
            _chat_history_fragment(repo_root, active, registry_path)
            if active:
                st.caption(
                    f"Session `{active}` · terminal: `cd {repo_root} && opencode -s {active}`"
                )
    return model


@st.fragment(run_every=1.0)
def _chat_messages_fragment(active):
    messages = opencode_chat.load_session_messages(active)
    last = st.session_state.get("chat_last")
    if last and (last.get("session_id") or None) == (active or None):
        already_shown = any(
            message.get("role") == "assistant"
            and (message.get("text") or "").strip()
            == (last.get("text") or "").strip()
            for message in messages
        )
        if already_shown:
            st.session_state.pop("chat_last", None)
        else:
            messages = [
                *messages,
                {"role": "user", "text": last.get("prompt") or "", "tools": []},
                {
                    "role": "assistant",
                    "text": last.get("text") or "",
                    "error": last.get("error"),
                    "reasoning": last.get("reasoning") or "",
                    "tools": last.get("tools") or [],
                    "tool_errors": last.get("tool_errors") or [],
                },
            ]
    working = opencode_chat.session_working(messages)
    if working:
        st.markdown("⏳ **OpenCode is working…**")
    if messages:
        for index, message in enumerate(messages):
            in_progress = message.get("role") == "assistant" and (
                message.get("in_progress")
                or (working and index == len(messages) - 1)
            )
            _render_message(message, reasoning_expanded=in_progress)
    else:
        st.caption(
            "Ask about an experiment, run, metric, "
            "or launch a new tracked experiment."
        )


def _chat_dock(settings, model):
    repo_root = Path(
        os.environ.get("AUTORESEARCH_CHAT_DIR")
        or Path(__file__).resolve().parents[3]
    ).resolve()
    active = st.session_state.get("chat_session_id")
    st.session_state.setdefault("chat_open", True)
    chat_open = bool(st.session_state.get("chat_open", True))

    with st.container(key="chat_dock"):
        head = st.columns([1, 6, 1])
        with head[0]:
            st.markdown("**AI chat**")
        with head[1]:
            if active:
                st.caption(f"session `{active}`")
            else:
                st.caption("new session")
        with head[2]:
            st.button(
                "Hide" if chat_open else "Open",
                key="chat_toggle",
                width="stretch",
                on_click=_toggle_chat,
            )

        if chat_open:
            with st.container(height=240, border=False, key="chat_message_list"):
                _chat_messages_fragment(active)

        live_area = st.container()
        prompt = st.chat_input(
            "Message the research assistant...",
            key="global_chat_input",
        )
        if prompt:
            state = {
                "texts": {},
                "reasoning": {},
                "tools": [],
                "tools_summary": [],
                "registered_session": active,
            }
            with live_area:
                with st.chat_message("user"):
                    st.markdown(prompt)
                with st.chat_message("assistant"):
                    status_ph = st.empty()
                    status_ph.markdown("⏳ **OpenCode is working…**")
                    thinking_ph = st.empty()
                    tools_ph = st.empty()
                    answer_ph = st.empty()

                    def on_event(event):
                        kind = event.get("type")
                        part = event.get("part") or {}
                        event_session = event.get("sessionID")
                        if (
                            event_session
                            and event_session != state.get("registered_session")
                        ):
                            opencode_chat.register_session(
                                _chat_registry_path(settings), event_session
                            )
                            state["registered_session"] = event_session
                        if kind == "reasoning" and part.get("text"):
                            event_key = part.get("id") or str(len(state["reasoning"]))
                            state["reasoning"][event_key] = str(part["text"])
                            text = "\n\n".join(state["reasoning"].values())
                            thinking_ph.markdown("**Thinking**\n\n" + text[-3500:])
                        elif kind == "tool_use":
                            tool_state = part.get("state") or {}
                            tool = part.get("tool") or "tool"
                            title = tool_state.get("title") or ""
                            status = tool_state.get("status") or ""
                            error = str(tool_state.get("error") or "").strip()
                            label = f"{tool}{': ' + title if title else ''}"
                            if status:
                                label += f" [{status}]"
                            if error:
                                label += f" — {error}"
                            state["tools_summary"].append(label)
                            tools_ph.markdown(
                                "**Tools**\n\n"
                                + "\n".join(
                                    f"- `{item}`"
                                    for item in state["tools_summary"][-8:]
                                )
                            )
                        elif kind == "text" and part.get("text"):
                            event_key = part.get("id") or str(len(state["texts"]))
                            state["texts"][event_key] = str(part["text"])
                            answer_ph.markdown("\n\n".join(state["texts"].values()))

                    with st.spinner("OpenCode is working..."):
                        result = opencode_chat.stream_message(
                            prompt,
                            session_id=active,
                            model=model,
                            directory=repo_root,
                            env=_chat_env(settings),
                            timeout=getattr(settings, "chat_timeout_s", 86400.0),
                            on_event=on_event,
                        )
                    if result.get("ok"):
                        status_ph.markdown("✅ **Done**")
                    else:
                        status_ph.markdown("⚠️ **OpenCode stopped working**")
                    if result.get("reasoning"):
                        thinking_ph.markdown(
                            "**Thinking**\n\n" + result["reasoning"][-3500:]
                        )
                    if result.get("tools"):
                        tools_ph.markdown(
                            "**Tools**\n\n"
                            + "\n".join(
                                f"- `{item}`" for item in result["tools"][-8:]
                            )
                        )
                    if result.get("text"):
                        answer_ph.markdown(result["text"])
                    elif result.get("ok"):
                        answer_ph.caption("Completed without text output.")
                    if result.get("error"):
                        st.error(result["error"])
                    if result.get("stderr"):
                        with st.expander("OpenCode stderr", expanded=False):
                            st.code(result["stderr"])

            session_id = result.get("session_id") or active
            if session_id:
                opencode_chat.register_session(_chat_registry_path(settings), session_id)
            st.session_state["chat_session_id"] = session_id
            st.session_state["chat_open"] = True
            st.session_state["chat_last"] = {
                "prompt": prompt,
                "text": result.get("text") or "",
                "reasoning": result.get("reasoning") or "",
                "tools": result.get("tools") or [],
                "tool_errors": result.get("tool_errors") or [],
                "error": result.get("error"),
                "stderr": result.get("stderr"),
                "session_id": session_id,
            }
            st.rerun()


def _memory_page(settings):
    st.title("Memory & tasks")
    files = memory.list_memory(settings)
    options = ["RESEARCH_STATE.md"] + [
        item for item in files if item != "RESEARCH_STATE.md"
    ]
    selected = st.selectbox("File", options, key="memory_file")
    content = memory.read_memory(settings, selected)
    st.markdown(content or "_Empty_")
    st.subheader("Tasks")
    tasks = memory.list_tasks(settings)
    if tasks:
        st.dataframe(tasks, hide_index=True, width="stretch")
    else:
        st.caption("No tasks yet.")


def main():
    settings, store = _ctx()
    model = _chat_sidebar(settings)
    chat_open = bool(st.session_state.get("chat_open", True))
    bottom_pad = 440 if chat_open else 90
    st.markdown(
        f"""
        <style>
          .stApp .block-container {{
            padding-bottom: {bottom_pad}px !important;
          }}
          [data-testid="stSidebar"] {{
            z-index: 100 !important;
          }}
          .st-key-chat_sidebar button {{
            justify-content: flex-start;
            text-align: left;
            border-radius: 0.5rem;
          }}
          .st-key-chat_sidebar button p {{
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
          }}
          .st-key-chat_dock {{
            position: fixed;
            left: 0;
            right: 0;
            bottom: 0;
            width: 100vw !important;
            max-width: 100vw;
            z-index: 999999 !important;
            background: #171717;
            color: #ececec;
            border-top: 1px solid #303030;
            border-radius: 16px 16px 0 0;
            box-shadow: 0 -10px 32px rgba(0, 0, 0, 0.38);
            padding: 10px 18px 12px;
          }}
          .st-key-chat_dock h1, .st-key-chat_dock h2, .st-key-chat_dock h3,
          .st-key-chat_dock h4, .st-key-chat_dock p, .st-key-chat_dock span,
          .st-key-chat_dock label, .st-key-chat_dock div {{
            color: #ececec;
          }}
          .st-key-chat_dock button {{
            background: #2f2f2f !important;
            color: #ececec !important;
            border: 1px solid #303030 !important;
            border-radius: 0.5rem !important;
            justify-content: flex-start;
            text-align: left;
          }}
          .st-key-chat_dock button:hover {{
            background: #3a3a3a !important;
          }}
          .st-key-chat_dock button p {{
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
          }}
          .st-key-chat_dock [data-testid="stChatInput"] {{
            background: #2f2f2f !important;
            border: 1px solid #303030 !important;
            border-radius: 12px !important;
          }}
          .st-key-chat_dock [data-testid="stChatInput"] div {{
            background-color: transparent !important;
            border-color: transparent !important;
          }}
          .st-key-chat_dock [data-testid="stChatInput"] > div {{
            background-color: #2f2f2f !important;
          }}
          .st-key-chat_dock [data-testid="stChatInput"] textarea,
          .st-key-chat_dock [data-testid="stChatInput"] input {{
            background: transparent !important;
            color: #ececec !important;
            caret-color: #ececec !important;
          }}
          .st-key-chat_dock [data-testid="stChatInput"] textarea::placeholder,
          .st-key-chat_dock [data-testid="stChatInput"] input::placeholder {{
            color: #9f9f9f !important;
            opacity: 1 !important;
          }}
          .st-key-chat_dock [data-testid="stChatInputSubmitButton"] {{
            background: transparent !important;
            border: none !important;
          }}
          .st-key-chat_dock [data-testid="stChatInputSubmitButton"] svg {{
            fill: #ececec !important;
          }}
          .st-key-chat_dock [data-testid="stExpander"] {{
            background: #2f2f2f;
            border: 1px solid #303030;
            border-radius: 8px;
          }}
          .st-key-chat_dock [data-testid="stCode"],
          .st-key-chat_dock pre {{
            background: #1f1f1f !important;
            border: 1px solid #3a3a3a !important;
            border-radius: 8px !important;
          }}
          .st-key-chat_dock pre code,
          .st-key-chat_dock [data-testid="stCode"] code {{
            background: transparent !important;
            color: #ececec !important;
          }}
          .st-key-chat_dock pre,
          .st-key-chat_dock pre *,
          .st-key-chat_dock [data-testid="stCode"] * {{
            color: #ececec !important;
          }}
          .st-key-chat_dock [data-testid="stMarkdownContainer"] code,
          .st-key-chat_dock code:not(pre code) {{
            background: #2f2f2f !important;
            color: #ececec !important;
            border: 1px solid #3a3a3a;
            border-radius: 5px;
            padding: 1px 5px;
          }}
          .st-key-chat_dock {{
            padding-top: 16px;
          }}
          .st-key-chat_message_list {{
            overflow-y: auto !important;
            scrollbar-width: thin;
            scrollbar-color: #5a5a5a #1f1f1f;
          }}
          .st-key-chat_message_list::-webkit-scrollbar {{
            width: 6px;
          }}
          .st-key-chat_message_list::-webkit-scrollbar-track {{
            background: #1f1f1f;
          }}
          .st-key-chat_message_list::-webkit-scrollbar-thumb {{
            background: #5a5a5a;
            border-radius: 999px;
          }}
          .st-key-chat_message_list::-webkit-scrollbar-thumb:hover {{
            background: #7a7a7a;
          }}
          .chat-resize-handle {{
            position: absolute;
            left: 0;
            right: 0;
            top: 0;
            height: 14px;
            cursor: ns-resize;
            z-index: 20;
            display: flex;
            align-items: center;
            justify-content: center;
          }}
          .chat-resize-handle::after {{
            content: "";
            width: 64px;
            height: 4px;
            border-radius: 999px;
            background: #4a4a4a;
          }}
          .chat-resize-handle:hover::after {{
            background: #7a7a7a;
          }}
        </style>
        """,
        unsafe_allow_html=True,
    )
    header = st.columns([4, 3])
    with header[0]:
        page = st.radio(
            "Page",
            ["Experiment tree", "Leaderboard", "Memory & tasks"],
            horizontal=True,
            label_visibility="collapsed",
            key="main_page",
        )
    with header[1]:
        st.caption(f"project: {settings.project}")
    if page == "Experiment tree":
        _tree_page(settings, store)
    elif page == "Leaderboard":
        _leaderboard_page(store)
    else:
        _memory_page(settings)
    _chat_dock(settings, model)
    components.html(
        """
        <script>
        (() => {
          const parent = window.parent;
          const doc = parent.document;
          const install = () => {
            if (parent.__arChatResize) return;
            const script = doc.createElement('script');
            script.textContent = `
              (() => {
                const doc = document;
                const storageKey = 'ar-chat-conv-height';
                const adjustPagePadding = () => {
                  const dock = doc.querySelector('.st-key-chat_dock');
                  const content = doc.querySelector('.stApp .block-container');
                  if (dock && content) {
                    content.style.setProperty(
                      'padding-bottom',
                      Math.round(dock.getBoundingClientRect().height + 24) + 'px',
                      'important'
                    );
                  }
                };
                const setBoxHeight = (box, height) => {
                  const value = Math.round(height) + 'px';
                  box.style.setProperty('height', value, 'important');
                  const wrap = box.parentElement;
                  if (wrap) {
                    wrap.style.setProperty('height', value, 'important');
                    wrap.style.setProperty('flex', '0 0 ' + value, 'important');
                  }
                };
                window.__arChatResize = () => {
                  const box = doc.querySelector('.st-key-chat_message_list');
                  const dock = doc.querySelector('.st-key-chat_dock');
                  if (box) {
                    let saved = NaN;
                    try {
                      saved = parseInt(localStorage.getItem(storageKey), 10);
                    } catch (err) {}
                    if (Number.isFinite(saved) && saved >= 80) {
                      setBoxHeight(box, saved);
                    }
                    requestAnimationFrame(() => {
                      box.scrollTop = box.scrollHeight;
                      box.__arScroll = {
                        height: box.scrollHeight,
                        top: box.scrollTop,
                        clientHeight: box.clientHeight,
                      };
                    });
                  }
                  if (!dock) return;
                  if (!dock.querySelector('.chat-resize-handle')) {
                    const handle = doc.createElement('div');
                    handle.className = 'chat-resize-handle';
                    handle.title = 'Drag to resize chat';
                    dock.appendChild(handle);
                      handle.addEventListener('mousedown', (event) => {
                      event.preventDefault();
                      const currentBox = doc.querySelector('.st-key-chat_message_list');
                      if (!currentBox) return;
                      const frames = Array.from(doc.querySelectorAll('iframe'));
                      const previousEvents = frames.map((frame) => frame.style.pointerEvents);
                      frames.forEach((frame) => { frame.style.pointerEvents = 'none'; });
                      const startY = event.clientY;
                      const startHeight = currentBox.getBoundingClientRect().height;
                      const onMove = (moveEvent) => {
                        const delta = startY - moveEvent.clientY;
                        const maxHeight = Math.max(120, window.innerHeight - 200);
                        const next = Math.min(Math.max(startHeight + delta, 80), maxHeight);
                        setBoxHeight(currentBox, next);
                        adjustPagePadding();
                      };
                      const onUp = () => {
                        const finalHeight = Math.round(currentBox.getBoundingClientRect().height);
                        try {
                          localStorage.setItem(storageKey, String(finalHeight));
                        } catch (err) {}
                        adjustPagePadding();
                        frames.forEach((frame, index) => {
                          frame.style.pointerEvents = previousEvents[index] || '';
                        });
                        doc.removeEventListener('mousemove', onMove);
                        doc.removeEventListener('mouseup', onUp);
                      };
                      doc.addEventListener('mousemove', onMove);
                      doc.addEventListener('mouseup', onUp);
                    });
                  }
                  adjustPagePadding();
                };
                if (!window.__arChatAutoScroll) {
                  window.__arChatAutoScroll = setInterval(() => {
                    const box = doc.querySelector('.st-key-chat_message_list');
                    if (!box) return;
                    const previous = box.__arScroll || {
                      height: box.scrollHeight,
                      top: box.scrollTop,
                      clientHeight: box.clientHeight,
                    };
                    const height = box.scrollHeight;
                    const wasNearBottom =
                      previous.top + previous.clientHeight >= previous.height - 80;
                    if (height !== previous.height && wasNearBottom && previous.height > 0) {
                      box.scrollTop = height;
                    }
                    box.__arScroll = {
                      height,
                      top: box.scrollTop,
                      clientHeight: box.clientHeight,
                    };
                  }, 500);
                }
                window.__arChatResize();
              })();
            `;
            doc.body.appendChild(script);
          };
          install();
          try { parent.__arChatResize && parent.__arChatResize(); } catch (err) {}
          setTimeout(() => {
            try { parent.__arChatResize && parent.__arChatResize(); } catch (err) {}
          }, 250);
        })();
        </script>
        """,
        height=0,
    )


if __name__ == "__main__":
    main()
