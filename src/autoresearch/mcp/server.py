import os
from functools import lru_cache

from mcp.server.mcpserver import MCPServer

from .. import memory
from ..dashboard import state as dashboard_state
from ..experiments_tracker import artifacts, profiles, runner, service, stats, workspace
from ..config import Settings, load_settings
from ..db import Store

mcp = MCPServer(
    "autoresearch",
    instructions=(
        "Local research experiment graph. Use memory tools to read/update research state, "
        "graph tools to create and inspect experiments/runs/results, artifact tools to "
        "freeze code/logs/configs, and statistics tools before/after experiments."
    ),
)

PROFILE = (os.environ.get("AUTORESEARCH_MCP_PROFILE") or "full").strip().lower()
if PROFILE not in {"full", "research"}:
    raise ValueError(
        f"Unknown AUTORESEARCH_MCP_PROFILE={PROFILE!r}. Use 'full' or 'research'."
    )
RESEARCH_TOOL_NAMES = {
    "get_research_context",
    "read_memory",
    "write_memory",
    "search_experiments",
    "get_experiment",
    "get_lineage",
    "best_experiment",
    "checkout_experiment",
    "create_experiment",
    "update_experiment",
    "compare_source",
    "list_presets",
    "launch_run",
    "get_run_status",
    "get_run_logs",
    "stop_run",
    "compare_experiments",
    "query_parquet",
    "get_dashboard",
    "update_dashboard",
    "manage_dashboard",
}


def _tool(name: str):
    def decorator(func):
        if PROFILE == "full" or name in RESEARCH_TOOL_NAMES:
            return mcp.tool(name=name)(func)
        return func

    return decorator


@lru_cache(maxsize=1)
def _settings() -> Settings:
    settings = load_settings()
    settings.ensure_dirs()
    return settings


@lru_cache(maxsize=1)
def _store() -> Store:
    store = Store(_settings())
    store.init_schema()
    return store


@_tool("list_profiles")
def list_profiles() -> dict:
    """List latest versions of YAML profiles loaded for this project."""
    return {"items": profiles.list_profiles(_store())}


@_tool("load_profiles")
def load_profiles() -> dict:
    """Validate and load all YAML profiles from the external project workspace."""
    return {"items": profiles.load_profiles(_store())}


@_tool("get_profile")
def get_profile(profile_id: str, version: str | None = None) -> dict:
    """Get a profile by id (latest version unless version is given)."""
    return profiles.get_profile(_store(), profile_id, version)


@_tool("create_experiment")
def create_experiment(
    experiment_id: str,
    name: str = "",
    description: str = "",
    theme: str = "",
    status: str = "planned",
    hypothesis: str = "",
    motivation: str = "",
    parents: list[str] | None = None,
    profiles: list[str] | None = None,
    overrides: dict | None = None,
    observations: str = "",
    conclusion: str = "",
    limitations: str = "",
    next_steps: str = "",
    workspace_id: str | None = None,
) -> dict:
    """Create an experiment, inheriting resolved config from parents/profiles plus overrides."""
    return service.create_experiment(
        _store(),
        experiment_id=experiment_id,
        name=name,
        description=description,
        theme=theme,
        status=status,
        hypothesis=hypothesis,
        motivation=motivation,
        parents=parents,
        profiles=profiles,
        overrides=overrides,
        observations=observations,
        conclusion=conclusion,
        limitations=limitations,
        next_steps=next_steps,
        workspace_id=workspace_id,
    )


@_tool("get_experiment")
def get_experiment(experiment_id: str) -> dict:
    """Get experiment metadata, resolved config, parents, children, workspace and run summaries."""
    store = _store()
    experiment = service.get_experiment(store, experiment_id)
    runs = service.list_runs(store, experiment_id)
    summaries = []
    for run in runs[-20:]:
        full = service.get_run(store, run["id"])
        summaries.append(
            {
                "id": full["id"],
                "status": full.get("status"),
                "assessment": full.get("assessment"),
                "seed": full.get("seed"),
                "exit_code": full.get("exit_code"),
                "started_at": full.get("started_at"),
                "finished_at": full.get("finished_at"),
                "source_digest": full.get("source_digest"),
                "config_hash": full.get("config_hash"),
                "result_count": len(full.get("results") or []),
                "artifact_hashes": [
                    item.get("sha256") for item in (full.get("artifacts") or [])
                ][:20],
                "results": [
                    {
                        "metrics": item.get("metrics"),
                        "dataset": item.get("dataset"),
                        "split": item.get("split"),
                        "game": item.get("game"),
                        "measurement_id": item.get("measurement_id"),
                        "episode": item.get("episode"),
                    }
                    for item in (full.get("results") or [])[:20]
                ],
            }
        )
    experiment["runs"] = summaries
    return experiment


@_tool("update_experiment")
def update_experiment(
    experiment_id: str,
    name: str | None = None,
    description: str | None = None,
    theme: str | None = None,
    status: str | None = None,
    hypothesis: str | None = None,
    motivation: str | None = None,
    observations: str | None = None,
    conclusion: str | None = None,
    limitations: str | None = None,
    next_steps: str | None = None,
) -> dict:
    """Update editable research metadata of an experiment."""
    fields = {
        "name": name,
        "description": description,
        "theme": theme,
        "status": status,
        "hypothesis": hypothesis,
        "motivation": motivation,
        "observations": observations,
        "conclusion": conclusion,
        "limitations": limitations,
        "next_steps": next_steps,
    }
    return service.update_experiment(
        _store(), experiment_id, {k: v for k, v in fields.items() if v is not None}
    )


@_tool("search_experiments")
def search_experiments(
    filters: dict | None = None, q: str | None = None, limit: int = 50
) -> dict:
    """Search experiments by filters (status, theme, model_name, model_type,
    quantization, algorithm) or text."""
    return {"items": service.search_experiments(_store(), filters=filters, q=q, limit=limit)}


@_tool("get_lineage")
def get_lineage(experiment_id: str, depth: int = 5) -> dict:
    """Get ancestors, descendants and lineage edges for an experiment."""
    return service.get_lineage(_store(), experiment_id, depth)


@_tool("get_subtree")
def get_subtree(root_id: str, depth: int = 10) -> dict:
    """Get summaries of an experiment and all its descendants."""
    return {"items": service.get_subtree(_store(), root_id, depth)}


@_tool("get_config_diff")
def get_config_diff(id_a: str, id_b: str) -> dict:
    """Return resolved configuration differences between two experiments."""
    return {"items": service.get_config_diff(_store(), id_a, id_b)}


@_tool("create_run")
def create_run(
    experiment_id: str,
    command: list | str | None = None,
    seed: int | str | None = None,
    status: str = "running",
    git_commit: str | None = None,
    hardware: dict | None = None,
    metadata: dict | None = None,
    finished_at: str | None = None,
    exit_code: int | None = None,
    request_id: str | None = None,
    source_digest: str | None = None,
    config_hash: str | None = None,
) -> dict:
    """Register a run (execution) for an experiment before or after executing externally."""
    return service.create_run(
        _store(),
        experiment_id,
        command=command,
        seed=seed,
        status=status,
        git_commit=git_commit,
        hardware=hardware,
        metadata=metadata,
        finished_at=finished_at,
        exit_code=exit_code,
        request_id=request_id,
        source_digest=source_digest,
        config_hash=config_hash,
    )


@_tool("update_run")
def update_run(
    run_id: str,
    status: str | None = None,
    exit_code: int | None = None,
    finished_at: str | None = None,
    git_commit: str | None = None,
    hardware: dict | None = None,
    metadata: dict | None = None,
    command: list | str | None = None,
    source_digest: str | None = None,
    config_hash: str | None = None,
) -> dict:
    """Update execution data of a run (status, exit_code, environment, etc.)."""
    return service.update_run(
        _store(),
        run_id,
        status=status,
        exit_code=exit_code,
        finished_at=finished_at,
        git_commit=git_commit,
        hardware=hardware,
        metadata=metadata,
        command=command,
        source_digest=source_digest,
        config_hash=config_hash,
    )


@_tool("launch_run")
def launch_run(
    experiment_id: str,
    preset: str | None = None,
    command: list | str | None = None,
    seed: int | str | None = None,
    request_id: str | None = None,
    repo_root: str | None = None,
    python_executable: str | None = None,
    exclude: list[str] | None = None,
    metrics_file: str | None = None,
    timeout: float | None = None,
    env: dict | None = None,
    metadata: dict | None = None,
    wait: bool = False,
    workspace_id: str | None = None,
    source_run_id: str | None = None,
) -> dict:
    """Launch a tracked harness run from a staged source copy and detached worker.
    Returns promptly unless wait=True. Retrying request_id returns prior run on identical retry."""
    return runner.launch_run(
        _store(),
        experiment_id,
        preset=preset,
        command=command,
        seed=seed,
        request_id=request_id,
        repo_root=repo_root,
        python_executable=python_executable,
        exclude=exclude,
        metrics_file=metrics_file,
        timeout=timeout,
        env=env,
        metadata=metadata,
        wait=wait,
        workspace_id=workspace_id,
        source_run_id=source_run_id,
    )


@_tool("get_run_status")
def get_run_status(run_id: str) -> dict:
    """Get run status, runtime heartbeat, log paths and output ingestion state."""
    return runner.get_run_status(_store(), run_id)


@_tool("get_run_logs")
def get_run_logs(run_id: str, tail: int = 100) -> dict:
    """Read a bounded tail of the run stdout and stderr logs."""
    return runner.get_run_logs(_store(), run_id, tail)


@_tool("stop_run")
def stop_run(run_id: str) -> dict:
    """Cancel a running harness process group and preserve partial diagnostics."""
    return runner.stop_run(_store(), run_id)


@_tool("update_assessment")
def update_assessment(run_id: str, assessment: str, reason: str | None = None) -> dict:
    """Set run validity assessment: unverified, valid, disputed or invalid (history kept)."""
    return service.update_assessment(_store(), run_id, assessment, reason)


@_tool("get_run")
def get_run(run_id: str) -> dict:
    """Get a run with its results and artifacts, reconciling a durable completion manifest."""
    runner.reconcile_run(_store(), run_id)
    return service.get_run(_store(), run_id)


@_tool("list_runs")
def list_runs(experiment_id: str) -> dict:
    """List runs registered for an experiment."""
    return {"items": service.list_runs(_store(), experiment_id)}


@_tool("add_result")
def add_result(
    run_id: str,
    metrics: dict,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    measurement_id: str | None = None,
    episode: int | str | None = None,
) -> dict:
    """Attach one immutable result (metrics) to a run; measurement_id makes replay idempotent."""
    return service.add_result(
        _store(),
        run_id,
        metrics,
        dataset=dataset,
        split=split,
        game=game,
        measurement_id=measurement_id,
        episode=episode,
    )


@_tool("get_results")
def get_results(experiment_id: str, include_descendants: bool = False) -> dict:
    """Get results for an experiment (optionally including its subtree)."""
    return {"items": service.get_results(_store(), experiment_id, include_descendants)}


@_tool("attach_artifact")
def attach_artifact(
    owner_id: str,
    path: str,
    role: str = "file",
    logical_path: str | None = None,
) -> dict:
    """Copy a file (log, parquet, config, output) into content-addressed storage
    and link it to an experiment or run."""
    return artifacts.attach_artifact(_store(), owner_id, path, role, logical_path)


@_tool("snapshot_code")
def snapshot_code(
    owner_id: str, path: str, exclude: list[str] | None = None
) -> dict:
    """Freeze a code directory as a tar.gz artifact linked to an experiment or run."""
    return artifacts.snapshot_code(_store(), owner_id, path, exclude)


@_tool("get_artifact_info")
def get_artifact_info(sha256: str) -> dict:
    """Get artifact metadata, storage path and owning experiments/runs."""
    return artifacts.get_artifact_info(_store(), sha256)


@_tool("list_artifacts")
def list_artifacts(owner_id: str) -> dict:
    """List artifacts linked to an experiment or run."""
    return {"items": artifacts.list_artifacts(_store(), owner_id)}


@_tool("query_parquet")
def query_parquet(sha256: str, sql: str, limit: int = 100) -> dict:
    """Run a read-only SELECT/WITH query on a parquet artifact; table is exposed as 'data'."""
    return artifacts.query_parquet(_store(), sha256, sql, limit)


@_tool("best_experiment")
def best_experiment(
    metric: str = "score",
    root_id: str | None = None,
    filters: dict | None = None,
    include_invalid: bool = False,
    include_incomplete: bool = False,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    games: list[str] | None = None,
    aggregation: str | None = None,
    direction: str = "max",
    require_full_coverage: bool = False,
) -> dict:
    """Return best experiment, source run/digest and candidates; multi-group needs objective."""
    return runner.best_experiment(
        _store(),
        metric=metric,
        root_id=root_id,
        filters=filters,
        include_invalid=include_invalid,
        include_incomplete=include_incomplete,
        dataset=dataset,
        split=split,
        game=game,
        games=games,
        aggregation=aggregation,
        direction=direction,
        require_full_coverage=require_full_coverage,
    )


@_tool("checkout_experiment")
def checkout_experiment(
    experiment_id: str | None = None,
    run_id: str | None = None,
    destination: str | None = None,
    metric: str = "score",
    aggregation: str | None = None,
    direction: str = "max",
    games: list[str] | None = None,
    require_full_coverage: bool = False,
) -> dict:
    """Checkout an eligible source run (or explicit run) into a fresh editable workspace."""
    return workspace.checkout_experiment(
        _store(),
        experiment_id=experiment_id,
        run_id=run_id,
        destination=destination,
        metric=metric,
        aggregation=aggregation,
        direction=direction,
        games=games,
        require_full_coverage=require_full_coverage,
    )


@_tool("export_code")
def export_code(
    experiment_id: str | None = None,
    run_id: str | None = None,
    destination: str | None = None,
) -> dict:
    """Extract a code snapshot for a specific experiment or run (or the latest completed run)."""
    return runner.export_code(
        _store(), experiment_id=experiment_id, run_id=run_id, destination=destination
    )


@_tool("compare_source")
def compare_source(
    experiment_id_a: str | None = None,
    run_id_a: str | None = None,
    experiment_id_b: str | None = None,
    run_id_b: str | None = None,
) -> dict:
    """Compare source snapshots of two experiments/runs: added, removed and changed files."""
    return runner.compare_source(
        _store(),
        experiment_id_a=experiment_id_a,
        run_id_a=run_id_a,
        experiment_id_b=experiment_id_b,
        run_id_b=run_id_b,
    )


@_tool("list_presets")
def list_presets() -> dict:
    """List target harness presets stored in the external workspace."""
    return {"items": runner.list_presets(_settings())}


@_tool("reconcile_runs")
def reconcile_runs(stale_seconds: float = 30.0) -> dict:
    """Reconcile stale tracked runs from durable manifests and heartbeats."""
    return {"items": runner.reconcile_runs(_store(), stale_seconds=stale_seconds)}


@_tool("get_dashboard")
def get_dashboard(
    workspace_id: str = "main",
    include_capabilities: bool = True,
    include_inventory: bool = True,
    offset: int = 0,
    limit: int = 100,
) -> dict:
    """Read shared dashboard state, resolved selection, version, references and capabilities."""
    return dashboard_state.get_dashboard(
        _store(),
        workspace_id=workspace_id,
        include_capabilities=include_capabilities,
        include_inventory=include_inventory,
        offset=offset,
        limit=limit,
    )


@_tool("update_dashboard")
def update_dashboard(
    workspace_id: str,
    expected_generation: str,
    expected_revision: int,
    operations: list[dict],
    dry_run: bool = False,
    expected_cohort_fingerprint: str | None = None,
) -> dict:
    """Validate and atomically apply a versioned batch of dashboard operations."""
    return dashboard_state.update_dashboard(
        _store(),
        workspace_id=workspace_id,
        expected_generation=expected_generation,
        expected_revision=expected_revision,
        operations=operations,
        dry_run=dry_run,
        writer="agent",
        expected_cohort_fingerprint=expected_cohort_fingerprint,
    )


@_tool("manage_dashboard")
def manage_dashboard(
    action: str,
    name: str | None = None,
    workspace_id: str = "main",
    expected_generation: str | None = None,
    expected_revision: int | None = None,
) -> dict:
    """List, save, load or delete named dashboard views."""
    return dashboard_state.manage_dashboard(
        _store(),
        action=action,
        name=name,
        workspace_id=workspace_id,
        expected_generation=expected_generation,
        expected_revision=expected_revision,
    )


@_tool("list_metrics")
def list_metrics() -> dict:
    """List metric names present in stored results."""
    return {"items": stats.list_metrics(_store())}


@_tool("leaderboard")
def leaderboard(
    root_id: str | None = None,
    metric: str = "score",
    include_invalid: bool = False,
    filters: dict | None = None,
    limit: int = 100,
    include_incomplete: bool = False,
    include_all_statuses: bool = False,
    statuses: list[str] | None = None,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    games: list[str] | None = None,
    aggregation: str | None = None,
    direction: str = "max",
    require_full_coverage: bool = False,
) -> dict:
    """Aggregate a metric per experiment (root subtree or whole project), sorted descending.
    Defaults to completed runs; mixed games/datasets/splits are returned as separate groups.
    Use aggregation='macro_mean', games, direction and require_full_coverage for objectives."""
    return {
        "items": stats.leaderboard(
            _store(),
            root_id=root_id,
            metric=metric,
            include_invalid=include_invalid,
            filters=filters,
            limit=limit,
            include_incomplete=include_incomplete,
            include_all_statuses=include_all_statuses,
            statuses=statuses,
            dataset=dataset,
            split=split,
            game=game,
            games=games,
            aggregation=aggregation,
            direction=direction,
            require_full_coverage=require_full_coverage,
        )
    }


@_tool("compare_experiments")
def compare_experiments(
    experiment_ids: list[str],
    metrics: list[str],
    include_invalid: bool = False,
    include_incomplete: bool = False,
    include_all_statuses: bool = False,
    statuses: list[str] | None = None,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    games: list[str] | None = None,
    aggregation: str | None = None,
    direction: str = "max",
    require_full_coverage: bool = False,
) -> dict:
    """Compare direct results of several experiments for selected metrics.
    Mixed games/datasets/splits are reported per group with coverage; aggregation='macro_mean'
    computes objective scores and paired comparisons."""
    return stats.compare_experiments(
        _store(),
        experiment_ids,
        metrics,
        include_invalid=include_invalid,
        include_incomplete=include_incomplete,
        include_all_statuses=include_all_statuses,
        statuses=statuses,
        dataset=dataset,
        split=split,
        game=game,
        games=games,
        aggregation=aggregation,
        direction=direction,
        require_full_coverage=require_full_coverage,
    )


@_tool("generate_report")
def generate_report(root_id: str) -> dict:
    """Generate and save a markdown report for an experiment subtree."""
    return stats.generate_report(_store(), root_id)


@_tool("get_research_context")
def get_research_context(experiment_id: str | None = None, max_chars: int = 15000) -> str:
    """Read working memory, relevant experiment notes and open tasks."""
    return memory.get_research_context(_settings(), experiment_id, max_chars)


@_tool("list_memory")
def list_memory() -> dict:
    """List markdown/text memory files in the external workspace."""
    return {"items": memory.list_memory(_settings())}


@_tool("read_memory")
def read_memory(path: str = "RESEARCH_STATE.md") -> str:
    """Read a memory file (e.g. RESEARCH_STATE.md, experiments/<id>.md, knowledge/*.md)."""
    return memory.read_memory(_settings(), path)


@_tool("write_memory")
def write_memory(path: str, content: str) -> str:
    """Write a memory file (overwrites it)."""
    return memory.write_memory(_settings(), path, content)


@_tool("add_task")
def add_task(title: str, details: str = "", experiment_id: str | None = None) -> dict:
    """Add a task to the project's task list."""
    return memory.add_task(_settings(), title, details, experiment_id)


@_tool("list_tasks")
def list_tasks(status: str | None = None) -> dict:
    """List tasks, optionally filtered by status (todo, in_progress, done, cancelled)."""
    return {"items": memory.list_tasks(_settings(), status)}


@_tool("update_task")
def update_task(
    task_id: str,
    status: str | None = None,
    title: str | None = None,
    details: str | None = None,
) -> dict:
    """Update task status/title/details."""
    return memory.update_task(_settings(), task_id, status=status, title=title, details=details)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
