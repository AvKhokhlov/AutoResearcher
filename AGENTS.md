# AutoResearcher agent instructions

AutoResearcher is a local experiment tracking and research memory service for coding agents. It
records experiments, configurations, runs, results, artifacts and research notes in a project-local
Neo4j graph plus an external workspace.

AutoResearcher is **not** an execution harness. The developer agent runs its own harness or
evaluation scripts and uses the `autoresearch` MCP tools to record what actually happened. Both
manual registration after execution and pre-run registration followed by finalization are supported.

Use the `autoresearch` MCP tools for all research data. Do not write Cypher or edit runtime data
directly.

## Repository layout

Source lives under `src/autoresearch/`:

- `src/autoresearch/config.py`, `db.py`, `cli.py` — settings, Neo4j store/schema/transactions, `ar` CLI
- `src/autoresearch/experiments_tracker/` — `service.py`, `profiles.py`, `stats.py`, `artifacts.py`,
  `runner.py`, `worker.py`, `workspace.py`
- `src/autoresearch/memory/` — research notes, journals and tasks
- `src/autoresearch/mcp/` — MCP stdio server and research/full tool profiles
- `src/autoresearch/dashboard/` — Streamlit app, shared dashboard state, view/reference logic and
  history import adapters
- `src/autoresearch/visualisers/` — generic metric model/transforms, typed panel data resolver and
  pure Plotly figure builders
- `tests/` — unit, Neo4j integration and end-to-end workflow tests

Compatibility shim modules at `src/autoresearch/` keep legacy flat imports working. Reinstall
editable after layout changes. OpenCode is the chat client for research interaction; the dashboard
also provides a dark left chat-history sidebar and a collapsible bottom chat dock (above the sidebar
in z-order) with conversation/input and live thinking/tool streaming backed by the shared OpenCode
session store. Dashboard chat uses a per-message timeout from
`AUTORESEARCH_CHAT_TIMEOUT_SECONDS` (default `24h`), surfaces tool/permission failures explicitly,
and polls the shared OpenCode session store for live thinking/tool updates and recent-activity
history ordering; the sidebar shows only dashboard-owned sessions recorded in
`dashboards/chat_sessions.json`.

## Install and run

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
cp .env.example .env    # optional: edit or export these variables

export AUTORESEARCH_HOME=~/.autoresearch
export AUTORESEARCH_PROJECT=default
export NEO4J_PASSWORD=autoresearch

.venv/bin/ar up         # start Neo4j with Docker Compose and wait for readiness
.venv/bin/ar init       # create external workspace dirs, schema and load profiles
.venv/bin/ar status
.venv/bin/ar mcp        # stdio MCP server, normally launched by OpenCode
```

`AUTORESEARCH_HOME` defaults to `~/.autoresearch`. Runtime data is outside Git at
`$AUTORESEARCH_HOME/projects/<AUTORESEARCH_PROJECT>/`. An editable install is the normal setup so
`ar` can locate `docker-compose.yml`; set `AUTORESEARCH_ROOT` if using a non-editable install.

### Tests

Tests use a disposable local Neo4j instance and unique `test_*` projects. Never point tests at real
research data.

```bash
docker run -d --rm --name ar-test-neo4j -p 7687:7687 \
  -e NEO4J_AUTH=neo4j/autoresearch neo4j:5.17.0
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest -m integration -q
.venv/bin/python -m pytest -m e2e -q
```

## External workspace

Runtime data lives outside the source repository by default:

- `profiles/models/*.yaml`, `profiles/experiments/*.yaml` — YAML profiles (external; run
  `load_profiles` after edits)
- `memory/RESEARCH_STATE.md` — compact working memory
- `memory/experiments/<experiment-id>.md` — per-experiment research journal
- `memory/knowledge/*.md` — cross-experiment findings
- `memory/tasks.json` — task list
- `store/` — content-addressed artifacts
- `reports/` — generated reports

Profiles are not inferred automatically. Before tracking a target repository, read that repository
and write relevant model/experiment profile YAML files in the external workspace, then call
`load_profiles`.

## Experiment model

- `Experiment` = a concrete configuration/hypothesis (not a single seed).
- `Run` = one execution of an Experiment (new seed, retry, extra games = new Run).
- `Result` = one evaluation measurement attached to a Run.
- New behavior (prompt, algorithm, model, quantization, inference params, behavior-changing bug fix)
  = new Experiment derived from parent(s) with explicit `overrides`.
- Inherit configuration/model card through `parents`/`profiles`; never copy configs manually.
  Precedence is inherited configuration, then explicitly selected profiles, then explicit overrides.
  Model profiles replace the inherited model card; overrides patch it. Equal-rank or competing
  changes require explicit overrides.
- Hypothesis, motivation, observations, conclusion, limitations and next_steps are editable
  research attributes on the Experiment.
- Run execution fields are frozen once the run reaches `completed`, `failed` or `interrupted`.
  Correct interpretation through `update_experiment` or `update_assessment`, not by rewriting
  history.

## Session start

1. Call `get_research_context()` and `list_tasks()`.
2. Call `search_experiments()` / `get_lineage()` to inspect the relevant branch before proposing
   work.
3. Read relevant experiment notes and `get_experiment()` for configs/results.

## Recording workflow

Before running a harness/evaluation:

1. Check for duplicate experiments with `search_experiments`.
2. `create_experiment(...)` with appropriate `parents`/`profiles`, `overrides`, `hypothesis`,
   `motivation`; add tasks with `add_task` if useful.
3. Record the planned/started execution with `create_run(experiment_id, command=..., seed=...)`.
4. Optionally `snapshot_code(run_id, repo_path)` before execution so the archived code matches the
   executed code.

Tracked launch path (recommended for repeatable evaluation):

1. Define or reuse a harness preset (`profiles/harnesses/<name>.json`) or pass an explicit command
   template with `{python}`, `{config}`, `{seed}`, `{out_dir}`, `{run_id}` placeholders.
2. Call `launch_run(experiment_id, preset=..., seed=..., request_id=...)`; retries with the same
   `request_id` return the existing run. Use a fresh `request_id` for a deliberate rerun.
3. Poll `get_run_status(run_id)` and `get_run_logs(run_id, tail=...)`; use `stop_run(run_id)` to
   cancel. The launcher executes from a staged source copy, archives that copy, records
   `source_digest`/`config_hash`, captures stdout/stderr, and ingests `metrics.json` records
   idempotently.
4. For externally executed runs, continue to use `create_run` / `update_run` / `add_result`
   manually as before.

Manual registration path (the developer agent runs the scripts itself):

1. Finalize the run with
   `update_run(run_id, status=..., exit_code=..., finished_at=..., metadata=...)`; failed and
   interrupted runs must be preserved.
2. `add_result(run_id, metrics, dataset=..., split=..., game=...)` once per evaluation result.
3. `snapshot_code(owner_id, path)` for the executed source tree and
   `attach_artifact(owner_id, path, role=..., logical_path=...)` for logs, prompts, parquet
   telemetry and important outputs. AutoResearcher already stores a config snapshot artifact.
4. Use `update_assessment(run_id, "valid"|"disputed"|"invalid", reason=...)` when validity is
   unclear or verified.
5. Compare against baselines with `compare_experiments` / `leaderboard`; record observations
   separately from conclusions via `update_experiment`.
6. Write the experiment journal (`write_memory("experiments/<id>.md", ...)`), update
   `RESEARCH_STATE.md` and task statuses, update relevant `knowledge/*.md`, and call
   `generate_report(root_id)` when a synthesis is needed.

## Consumer repository and primary OpenCode agent setup

AutoResearcher is designed to be used directly by OpenCode's primary coding agent in the target
repository. The agent edits code normally, uses AutoResearcher MCP tools directly, and launches
tracked runs through `launch_run` / `ar run`. No tracker subagent is required for the main loop.
An independent analysis subagent or OpenCode skill remains optional.

1. Install this repository in a stable virtual environment:
   `pip install -e /path/to/AutoResearcher`.
2. Ensure Neo4j is running (`ar up`) and initialize the target project once with the desired
   `AUTORESEARCH_PROJECT` (`ar init`).
3. In the target repository, add an MCP server entry to its OpenCode configuration with an absolute
   command (`/path/to/AutoResearcher/.venv/bin/autoresearch-mcp`), the target project name and
   external workspace path. Set `AUTORESEARCH_MCP_PROFILE=research` for the reduced 21-tool
   research profile; omit it (or use `full`) for all 46 tools. The MCP server reads
   `AUTORESEARCH_PROJECT` and the profile at process start; use separate entries or restart for a
   different project/profile. Check the installed OpenCode version's MCP schema (`mcp.servers` in
   newer versions; older configs use `mcp.<name>`). See `examples/opencode.json`.
4. Add a short rule to the target repository's `AGENTS.md`:
   > For research tasks read the relevant AutoResearcher context and parent experiment before
   > editing. Use normal development tools. When asked to evaluate, create or reuse the experiment,
   > launch the tracked preset/command, and report the experiment and run IDs. Never treat record
   > creation as proof of execution.
5. Put target harness presets in the external workspace at
   `profiles/harnesses/<name>.json` (or pass a preset path / explicit `command`). See
   `examples/harness.json` and the README.
6. The primary agent workflow is:
   - read context, lineage and results; find the best experiment with `best_experiment(metric=...,
     games=[...], aggregation="macro_mean", direction="max|min", require_full_coverage=...)` (or choose
     an explicit experiment/run specified by the researcher). If multi-group data has no objective,
     ask which aggregation/groups to use; if multiple source digests contribute, ask which run to edit.
   - materialize the exact source with `checkout_experiment(experiment_id=...)` or
     `checkout_experiment(run_id=...)` (full profile also has `export_code`); edit under the returned
     workspace `path`; optionally inspect changes with `compare_source(...)`
   - create a derived experiment with explicit `parents`, `overrides`, `hypothesis`, `motivation` and
     the checkout `workspace_id`. The workspace binding is provenance, not part of `config_hash`,
     and is recoverable through `get_experiment`.
   - call `launch_run(experiment_id, preset=..., seed=..., request_id=...)` (or `ar run`) — bound
     launches stage the workspace contents (preset default repo root must not override the binding),
     archive that staged tree, and execute from it in a detached worker. For multiple seeds of the
     same implementation pass `source_run_id` from the first run to replay its exact archive; reject
     digest mismatches before spawning.
   - poll with `get_run_status` / `get_run_logs`; compare with `leaderboard` / `compare_experiments`;
     update assessment, experiment notes and research memory
   - for shared browser analysis use `get_dashboard` / `update_dashboard` / `manage_dashboard`:
     read the current generation/revision and resolved selection, then submit an atomic operation
     batch (`set_selection`, `set_reference`, `add_panel`, `update_panel`, `remove_panel`,
     `set_layout`). Use `expected_cohort_fingerprint` for cohort-dependent operations; on
     `revision_conflict` re-read and recompute the patch instead of replaying a stale document.
     Dashboard state lives under `$PROJECT_ROOT/dashboards/live/<workspace>.json`; named layouts are
     saved under `dashboards/saved/`. Keep scalar metrics in results and histories/tables in
     artifacts.

## Experiment/code retrieval

- `best_experiment(metric=..., games=..., aggregation="macro_mean", direction="max"|"min",
  require_full_coverage=...)` uses eligible completed/valid measurements only (excluding disputed,
  invalid and tracked incomplete outputs), returns source/run provenance and asks for an objective
  when several groups are present without an explicit aggregation.
- `checkout_experiment(experiment_id=..., run_id=...)` verifies the run-owned archive and creates an
  independent editable checkout; a specific run/experiment takes precedence over the leaderboard.
  Missing run archives, corrupt digests, cross-project or missing workspaces are rejected; no
  experiment-level archive is silently substituted for a missing run archive.
- `compare_source(experiment_id_a=..., run_id_a=..., experiment_id_b=..., run_id_b=...)` reports
  added/removed/changed source files between snapshots; a single derived experiment infers its
  parent. Treat source changes as a reason to inspect behavior, not as automatic experiment forking.
- `export_code(...)` remains available in the full profile for direct snapshot extraction.

## Rules

- Never fabricate metrics or artifact paths; only record what was actually observed.
- Never overwrite historical execution evidence; correct interpretation through
  `update_experiment` or `update_assessment`.
- Keep large tables in parquet artifacts; use `query_parquet(sha, sql)` (table name `data`) for
  analysis.
- Prefer controlled comparisons with explicit parents; check confounders before claiming findings.
- Keep memory files compact and update them after meaningful iterations so a fresh session can
  resume.
- When changing the tracker itself, run the test suite and do not rewrite historical research data.
