# AutoResearcher

Local experiment tracking and research memory for coding agents. AutoResearcher records
experiments, configurations, runs, results, artifacts and research notes in a project-local Neo4j
graph plus an external workspace.

AutoResearcher is a **tracking ledger, not an execution harness**. The developer agent runs its
own harness/evaluation scripts and uses the `autoresearch` MCP tools to record what actually
happened. This makes it usable as a tracking slave for a developer agent working in another
repository.

- Neo4j Community in Docker for the experiment graph (`Experiment`, `Run`, `Result`, `Profile`, `Artifact`)
- Content-addressed artifact store (code snapshots, logs, configs, parquet) outside Git
- Markdown research memory, journals and task list outside Git
- Statistics (`leaderboard`, `compare_experiments`), markdown reports and a Streamlit dashboard
- Stdio MCP server for OpenCode and other agents
- Tracked harness launcher (`ar run` / `launch_run`) with staged source copies, detached workers,
  logs, metrics ingestion, cancellation and recovery
- Editable checkout workspaces bound to derived experiments (`checkout_experiment`,
  `workspace_id`), exact replay, source comparison and objective-aware ranking
- Reduced `research` MCP tool profile (21 tools) for OpenCode; `full` remains the unset default (46 tools)
- Interactive experiment-tree dashboard with shared local JSON state, selection/reference/cohort
  sync, linked panels, radar/heatmap/table views, saved layouts, and TensorBoard/W&B history adapters

## Requirements

- Python 3.11+
- Docker with Compose (for the local Neo4j service)
- An MCP-capable coding agent such as OpenCode

## Install and initialize

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

cp .env.example .env    # optional: edit or export these variables
export AUTORESEARCH_HOME=~/.autoresearch
export AUTORESEARCH_PROJECT=default
export NEO4J_PASSWORD=autoresearch

.venv/bin/ar up         # start Neo4j and wait until ready
.venv/bin/ar init       # create external workspace dirs, schema and load profiles
.venv/bin/ar status
.venv/bin/ar dashboard  # optional Streamlit UI
```

Runtime data lives outside the repository at `~/.autoresearch/projects/<AUTORESEARCH_PROJECT>/` by
default. Set `AUTORESEARCH_HOME` to place it elsewhere. `ar up` uses the repository's
`docker-compose.yml`; set `AUTORESEARCH_ROOT` if running from a non-editable install.

## External workspace layout

```text
~/.autoresearch/projects/<project>/
├── store/                 # content-addressed artifacts
├── memory/RESEARCH_STATE.md
├── memory/experiments/<id>.md
├── memory/knowledge/*.md
├── memory/tasks.json
├── profiles/{models,experiments}/*.yaml
├── extensions/            # reserved for statistical extensions
└── reports/<root-id>.md
```

Neo4j data is stored at `~/.autoresearch/neo4j` by default. Profiles are external YAML files;
after editing them run `.venv/bin/ar load-profiles` or call the `load_profiles` MCP tool. Profiles
are not inferred automatically — read the target repository and author them explicitly.

## MCP server and CLI

The local MCP server uses stdio:

```bash
.venv/bin/ar mcp
# or
.venv/bin/autoresearch-mcp
```

CLI commands:

```bash
.venv/bin/ar status
.venv/bin/ar load-profiles
.venv/bin/ar dashboard   # http://localhost:8501
.venv/bin/ar down
```

Dashboard uses `AUTORESEARCH_PROJECT` from the environment.

## Using AutoResearcher from a developer repository

Keep the target repository independent. OpenCode's primary coding agent stays in that repository
and uses AutoResearcher MCP directly; editing code, choosing experiments and running the harness all
happen in the normal developer loop. A separate tracker subagent is optional for independent
analysis only.

Configure the AutoResearcher MCP server in the target repository with an absolute command and
explicit project environment. Match your installed OpenCode version's MCP schema (newer versions
place servers under `mcp.servers` and use `disabled`; older versions accept `mcp.<name>`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "autoresearch": {
        "type": "local",
        "command": ["/path/to/AutoResearcher/.venv/bin/autoresearch-mcp"],
        "environment": {
          "AUTORESEARCH_HOME": "/path/to/external-workspace",
          "AUTORESEARCH_PROJECT": "my-project",
          "AUTORESEARCH_MCP_PROFILE": "research",
          "NEO4J_URI": "bolt://localhost:7687",
          "NEO4J_USER": "neo4j",
          "NEO4J_PASSWORD": "autoresearch"
        }
      }
    }
  }
}
```

The MCP server reads `AUTORESEARCH_PROJECT` and `AUTORESEARCH_MCP_PROFILE` at process start. Use a
separate server entry per project or restart the agent after changing projects. Initialize that
project once with `AUTORESEARCH_PROJECT=my-project .venv/bin/ar init`. See `examples/opencode.json`.

`AUTORESEARCH_MCP_PROFILE=research` registers the 21-tool research profile
(`get_research_context`, `read_memory`, `write_memory`, `search_experiments`, `get_experiment`,
`get_lineage`, `best_experiment`, `checkout_experiment`, `create_experiment`, `update_experiment`,
`compare_source`, `list_presets`, `launch_run`, `get_run_status`, `get_run_logs`, `stop_run`,
`compare_experiments`, `query_parquet`, `get_dashboard`, `update_dashboard`, `manage_dashboard`).
Unset or `full` keeps all 46 tools available for manual registration, artifact administration,
profiles, tasks, reports and assessments. Unknown profile values are rejected at server startup.

Add a short rule to the target repository's `AGENTS.md`:

> For research tasks read the relevant AutoResearcher context and parent experiment before editing.
> Use normal development tools. When asked to evaluate, create or reuse the experiment, record a
> pending run or launch the tracked harness preset, snapshot source, and record the actual exit
> status, logs and per-game metrics. Report experiment and run IDs. Never treat record creation as
> proof of execution.

### Finding an experiment, checking out code and launching edits

The primary agent workflow supports both the best ranked experiment and an explicitly specified
experiment/run. Reported scores are tied to the exact archived source that produced them:

1. `best_experiment(metric=..., games=[...], aggregation="macro_mean", direction="max|min",
   require_full_coverage=True)` ranks eligible experiments and returns `score`, coverage,
   `contributing_run_ids`, `source_run_id`, `source_digest`, `source_selection_required`,
   `candidate_digests`, `best_run` and `candidates`. If several games/datasets/splits are present and
   no objective is specified, it returns a structured `aggregation_required` response with available
   groups. If contributing runs have multiple source digests, it returns the score with
   `source_selection_required` and candidates.
2. `checkout_experiment(experiment_id="...")` or `checkout_experiment(run_id="...")` verifies the
   archived SHA-256 and extracts a fresh editable workspace under
   `$AUTORESEARCH_HOME/projects/<project>/workspaces/<workspace_id>/tree` (manifest kept outside the
   tree). It returns `workspace_id`, absolute `path`, source experiment/run, base digest and
   warnings; repeated checkouts are independent and nonempty destinations are rejected. Full
   profile can also use `export_code(...)`.
3. Edit files under the checkout path with OpenCode's normal tools and create a derived experiment
   with `workspace_id=...`, `parents=[source_experiment]`, `overrides`, `hypothesis` and
   `motivation`. The workspace binding is persisted on the experiment and is separate from
   `config_hash`; `get_experiment` recovers it in a new session.
4. Launch the child with only the preset and seed (`launch_run(experiment_id=..., preset=...,
   seed=...)`); the bound workspace is staged, archived and executed even if the preset's default
   root points at the live repository. `repo_root` conflicts, missing/stale checkouts, escaping
   symlinks, live `PYTHONPATH`/editable roots and entry points bypassing the staged tree are
   rejected before spawn. For multiple seeds from identical code, pass
   `source_run_id=<first_run_id>` to replay the exact archived source with a new run ID; the digest
   must verify before spawn. `compare_source(...)` compares snapshots (and infers the single parent
   for a derived experiment).
5. Compare with `compare_experiments`, `leaderboard`, `generate_report` and update memory.

### Tracked harness runs

A harness preset belongs to the target project and describes how to execute it. Store presets in
the external workspace under `profiles/harnesses/<name>.json` (or pass a preset file path). See
`examples/harness.json`:

```json
{
  "id": "four_games",
  "repo_root": "/path/to/target/repo",
  "python": "/path/to/target/venv/bin/python",
  "entry": "evaluate.py",
  "args": ["--config", "{config}", "--seed", "{seed}", "--out-dir", "{out_dir}"],
  "metrics_file": "{out_dir}/metrics.json",
  "exclude": ["data/**", "models/**", "*.parquet"],
  "timeout": 3600
}
```

Command templates support `{python}`, `{config}`, `{seed}`, `{out_dir}`, `{run_id}`,
`{experiment_id}`, `{repo}`, `{staged_repo}` and `{metrics_file}` placeholders.

```bash
ar run <experiment-id> --preset four_games --seed 42 --request-id exp42_seed42_attempt1
ar run-status <run-id>
ar run-logs <run-id> --tail 100
ar stop <run-id>
```

MCP equivalents: `launch_run`, `get_run_status`, `get_run_logs`, `stop_run`, `list_presets`. A
tracked launch:

- reserves a pending run and records the resolved config, `config_hash`, git revision and
  `source_digest`
- stages a copy of the source tree (including uncommitted/new files, excluding caches, secrets,
  weights/logs and preset excludes), archives that staged copy and executes from it
- streams stdout/stderr to the run directory outside the source tree
- ingests `metrics.json` records (simple dict or records with `measurement_id`, `game`, `dataset`,
  `split`, `episode`, `metrics`) idempotently by run + measurement ID
- distinguishes process exit success from missing/malformed metrics (`metrics_status` and
  `evaluation_complete` metadata)
- preserves failed/interrupted runs and diagnostics
- uses a detached worker with heartbeat/completion manifest so status can be retrieved after
  reconnecting; retries with the same `request_id` return the existing run without launching again
  and reject a different experiment/seed/preset/source selection under that ID
- excludes invalid/disputed assessments and tracked incomplete outputs from default ranking;
  empty/duplicate measurement records, non-finite values and conflicting payloads for the same
  measurement ID are rejected; identical replay is a no-op
- defaults to max ranking and keeps grouped browsing; `aggregation="macro_mean"` averages episodes
  per run/game, runs per seed/game, seeds per game and requested games equally, reporting coverage
  and distinct seed counts

Example prompts to the developer agent:

- *“Take the best experiment by `score` on the four games, export its code, and implement a controller that thrusts between shots.”*
- *“Derive a child experiment from that experiment with the prompt override, launch the `four_games` preset with seed 42, and report the run ID.”*
- *“Wait for the run, compare measured scores on matched games against the baseline, and update research memory.”*
- *“Actually use experiment `exp_004`, not the best one — export its code and launch a rerun with request ID `exp_004_retry_1`.”*

Failed/interrupted runs are preserved, completed execution fields are immutable, and artifacts are
deduplicated by content hash.


## Interactive experiment-tree dashboard

Start the tracker and dashboard as independent local processes sharing the same project home:

```bash
export AUTORESEARCH_HOME=~/.autoresearch
export AUTORESEARCH_PROJECT=my-project
.venv/bin/ar up
.venv/bin/ar dashboard   # Streamlit UI; experiment tree is the home page
```

The browser and MCP server synchronize through one validated JSON document per project/workspace:

- `$PROJECT_ROOT/dashboards/live/main.json` — active workspace state (authoritative view definitions)
- `$PROJECT_ROOT/dashboards/live/main.lock` — stable advisory lock file
- `$PROJECT_ROOT/dashboards/live/main.previous.json` — last validated recovery copy
- `$PROJECT_ROOT/dashboards/saved/<name>.json` — immutable named layouts

The active workspace shows project, workspace and revision in the UI. Writes use optimistic
`expected_generation`/`expected_revision`, atomic write/fsync/replace, a bounded interprocess lock,
and rollback on validation errors. Malformed live state preserves the damaged file and offers the
last validated copy for explicit recovery. Query-mode selections return a cohort fingerprint;
pass `expected_cohort_fingerprint` to reject a cohort-dependent patch after the cohort changed.

MCP tools:

- `get_dashboard(workspace_id, include_capabilities, include_inventory, offset, limit)` — state,
  resolved selection, cohort fingerprint, version, references and capabilities.
- `update_dashboard(workspace_id, expected_generation, expected_revision, operations, dry_run=False)`
  — atomic batch of `set_selection`, `set_reference`, `add_panel`, `update_panel`, `remove_panel`,
  `set_layout`, `set_metric_definitions` operations. Errors identify the failing operation/metric.
- `manage_dashboard(action, name, workspace_id, expected_generation, expected_revision)` — list,
  save, load and delete named views. Saves refuse duplicate names; loading rotates generation and
  applies content as a fresh live revision.

Navigation sits in a compact top bar. The home page shows a Netron-style pan/zoom experiment
lineage tree with large nodes. Click a node to highlight it, or right-click to switch that node, its
subtree, or all nodes between metrics and metadata. Metrics mode supports selectable metrics,
parent deltas and group aggregation; metadata mode shows selectable fields such as status, theme,
model, quantization and hypothesis. Selecting a node shows its overview, metrics and runs/results
below the tree. The dark left sidebar holds OpenCode chat history with a new-chat action, model
selector and session list. A collapsible dark chat dock fixed to the bottom overlays it and holds
the chat itself: conversation view, chat input and live thinking/tool streaming. Dashboard chat
uses a per-message timeout configured by `AUTORESEARCH_CHAT_TIMEOUT_SECONDS` (or
`AUTORESEARCH_CHAT_TIMEOUT`, with `s`/`m`/`h`/`d` suffixes; default `24h`), so every new prompt gets
a fresh timeout. Tool and permission failures are surfaced explicitly in the chat with a
stopped-working status. The chat conversation and history poll the shared OpenCode session store so
terminal and dashboard sessions update live, with chat history ordered by most recent activity and
filtered to sessions created from the dashboard (`dashboards/chat_sessions.json`).
Project `opencode.json` allows external directory access for the AutoResearcher workspace,
`/home/alexander/kaggle`, and `/tmp`.

The shared JSON state API and named-view MCP tools remain available for programmatic dashboard
clients; comparison deltas use metric definitions (direction, tolerance, units, percentage points,
zero-denominator suppression, missing/incomparable markers). See
`AutoResearcher-dashboard-proposal.md` for the full state contract.

Independent history adapters are available in `dashboard_adapters.py`:
`import_tensorboard` / `import_tensorboard_events` preserve scalar and tensor-backed event counts,
segments and repeated steps; `import_wandb_history` / `import_wandb` preserve sparse keys and full
paginated history. Imported histories are normalized into parquet artifacts with original event
files/exports archived and re-imports idempotent.


## Source layout

The implementation now lives under `src/autoresearch/`:

```text
src/autoresearch/
├── config.py, db.py, cli.py
├── experiments_tracker/   # service, profiles, stats, artifacts, runner, worker, workspace
├── memory/                # markdown research memory and tasks
├── mcp/                   # MCP stdio server and profile registry
├── dashboard/             # Streamlit app, shared JSON state, comparison view, import adapters
└── visualisers/           # generic metric model, typed data resolver, pure Plotly builders
```

Legacy flat module imports (`autoresearch.dashboard_state`, `autoresearch.metric_model`,
`autoresearch.service`, etc.) remain available as compatibility shims. Run
`.venv/bin/pip install -e '.[dev]'` after pulling the src-layout change so entry points resolve
against `src/autoresearch`. OpenCode is the chat client for research interaction; the dashboard
provides a collapsible bottom chat dock backed by the shared OpenCode session store.

## Configuration inheritance

When creating an experiment, configuration is resolved with this precedence:

1. Inherited configuration from `parents` (including their profiles).
2. Explicitly selected `profiles` on the new experiment.
3. Explicit `overrides`.

Multiple parents are merged relative to their unique nearest common ancestor: identical or
one-sided changes merge automatically, competing changes require an explicit override, and
ambiguous ancestry falls back to conservative conflict detection. Lists are replaced atomically.
A selected model profile replaces the inherited model card rather than partially patching it;
overrides patch the resulting configuration. Inherited configuration is stored as canonical
JSON with a content hash, and parent experiments are never modified.

## Tests

Tests use an isolated local Neo4j instance and unique `test_*` projects; teardown only deletes the
test project nodes. Default connection settings are `bolt://localhost:7687` / `neo4j` /
`autoresearch`, overridable with `AUTORESEARCH_TEST_NEO4J_URI`,
`AUTORESEARCH_TEST_NEO4J_USER` and `AUTORESEARCH_TEST_NEO4J_PASSWORD`.

```bash
docker run -d --rm --name ar-test-neo4j -p 7687:7687 \
  -e NEO4J_AUTH=neo4j/autoresearch neo4j:5.17.0

.venv/bin/python -m pytest -q
.venv/bin/python -m pytest -m "not integration and not e2e" -q
.venv/bin/python -m pytest -m integration -q
.venv/bin/python -m pytest -m e2e -q
```

`tests/conftest.py` exposes the flat repository modules as the `autoresearch` package for tests and
registers the `integration`/`e2e` markers. E2E uses a deterministic stdlib fixture executable, not
real model inference.
