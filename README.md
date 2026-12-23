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
          "NEO4J_URI": "bolt://localhost:7687",
          "NEO4J_USER": "neo4j",
          "NEO4J_PASSWORD": "autoresearch"
        }
      }
    }
  }
}
```

The MCP server reads `AUTORESEARCH_PROJECT` at process start. Use a separate server entry per
project or restart the agent after changing projects. Initialize that project once with
`AUTORESEARCH_PROJECT=my-project .venv/bin/ar init`.

Add a short rule to the target repository's `AGENTS.md`:

> For research tasks read the relevant AutoResearcher context and parent experiment before editing.
> Use normal development tools. When asked to evaluate, create or reuse the experiment, record a
> pending run or launch the tracked harness preset, snapshot source, and record the actual exit
> status, logs and per-game metrics. Report experiment and run IDs. Never treat record creation as
> proof of execution.

### Finding an experiment and getting its code

The primary agent workflow supports both the best ranked experiment and an explicitly specified
experiment/run:

1. `leaderboard` / `best_experiment(metric=...)` finds the best experiment and returns candidate
   rows, the best run and its code artifact.
2. To use another experiment or run directly, call
   `export_code(experiment_id="...")` or `export_code(run_id="...")`. The snapshot is extracted to
   `destination` or the external workspace and returns the extracted path and file list.
3. `compare_source(experiment_id_a=..., experiment_id_b=...)` (or `run_id_a/run_id_b`) reports added,
   removed and changed source files against another snapshot.
4. Edit the target repository with OpenCode's normal tools, create a derived experiment
   (`create_experiment` with `parents`, `overrides`, `hypothesis`, `motivation`) and launch the
   evaluation.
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

Example prompts to the developer agent:

- *“Take the best experiment by `score` on the four games, export its code, and implement a controller that thrusts between shots.”*
- *“Derive a child experiment from that experiment with the prompt override, launch the `four_games` preset with seed 42, and report the run ID.”*
- *“Wait for the run, compare measured scores on matched games against the baseline, and update research memory.”*
- *“Actually use experiment `exp_004`, not the best one — export its code and launch a rerun with request ID `exp_004_retry_1`.”*

Failed/interrupted runs are preserved, completed execution fields are immutable, and artifacts are
deduplicated by content hash.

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
