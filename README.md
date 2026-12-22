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

Keep the target repository independent. In the target repository, configure the AutoResearcher MCP
server with an absolute interpreter/entry point, the target project name and workspace path.

Example OpenCode configuration (match your OpenCode version's MCP schema; newer versions place
servers under `mcp.servers` and use `disabled`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "autoresearch": {
      "type": "local",
      "command": ["/path/to/AutoResearcher/.venv/bin/autoresearch-mcp"],
      "environment": {
        "AUTORESEARCH_HOME": "/path/to/external-workspace",
        "AUTORESEARCH_PROJECT": "my-project",
        "NEO4J_URI": "bolt://localhost:7687",
        "NEO4J_USER": "neo4j",
        "NEO4J_PASSWORD": "autoresearch"
      },
      "enabled": true
    }
  }
}
```

The MCP server reads `AUTORESEARCH_PROJECT` at process start. Use a separate server entry for each
project or restart the agent after changing projects. Initialize that project once with
`AUTORESEARCH_PROJECT=my-project .venv/bin/ar init`.

### Tracker subagent

This repository includes a recording subagent at `.opencode/agents/experiment-tracker.md`. OpenCode
discovers `.opencode/agents/` from the directory where it runs upward, so:

- When OpenCode runs in **AutoResearcher**, the subagent is discovered automatically.
- When OpenCode runs in your **developer/gaming repository**, copy it there or install it globally:

```bash
mkdir -p /path/to/target-repo/.opencode/agents
cp /path/to/AutoResearcher/.opencode/agents/experiment-tracker.md \
  /path/to/target-repo/.opencode/agents/

# or globally for all projects:
mkdir -p ~/.config/opencode/agents
cp /path/to/AutoResearcher/.opencode/agents/experiment-tracker.md \
  ~/.config/opencode/agents/
```

Optionally add a short delegation rule to the target repository's `AGENTS.md`:

> When running an experiment or evaluation, record it in AutoResearcher via MCP tools (or delegate
> recording to the `experiment-tracker` subagent): create/derive the experiment, create a run before
> launching the harness, finalize the run with status/exit code, add per-game results, attach logs
> and artifacts, and preserve failed runs.

Example prompts to the developer agent:

- *“Record this as a new derived experiment from `baseline` overriding the system prompt. Start a run with seed 42 and snapshot the repository code.”*
- *“Mark that run completed with exit code 0, add the per-game scores, attach the log and parquet telemetry, and update the experiment conclusions.”*
- *“Compare the last experiment against the baseline, generate a report, and update research memory.”*

The tracker subagent records evidence through MCP only; the main developer agent still executes
and reasons about the harness. Failed/interrupted runs are preserved, completed execution fields
are immutable, and artifacts are deduplicated by content hash.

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
