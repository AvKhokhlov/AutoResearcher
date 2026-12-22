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

This repository contains the tracker implementation:

- `config.py` — external workspace paths and environment settings
- `db.py` — Neo4j `Store`, schema, transactions and canonical helpers
- `profiles.py` — YAML model/experiment profiles
- `service.py` — experiments, inheritance, lineage, runs, results and assessments
- `artifacts.py` — content-addressed artifact store, code snapshots and parquet queries
- `stats.py` — leaderboards, comparisons, coverage and reports
- `memory.py` — research notes, journals and tasks
- `mcp_server.py` — MCP stdio server for OpenCode and other agents
- `cli.py` — `ar` CLI (`init`, `up`, `down`, `load-profiles`, `status`, `dashboard`, `mcp`)
- `tests/` — unit, Neo4j integration and end-to-end workflow tests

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

During/after execution (the developer agent runs the scripts itself):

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

## Consumer repository / OpenCode subagent setup

AutoResearcher can act as a tracking slave for a developer agent working in another repository
(for example, a harness-driven gaming-agent project). The target repository stays independent; its
agent executes commands and calls AutoResearcher MCP tools to record evidence.

1. Install this repository in a stable virtual environment:
   `pip install -e /path/to/AutoResearcher`.
2. Ensure Neo4j is running (`ar up`) and initialize the target project once with the desired
   `AUTORESEARCH_PROJECT` (`ar init`).
3. In the target repository, add an MCP server entry to its OpenCode configuration with an absolute
   command/interpreter, the target project name and external workspace path. The MCP server reads
   `AUTORESEARCH_PROJECT` at process start; use a separate entry or restart for a different
   project.
4. Copy `.opencode/agents/experiment-tracker.md` from this repository into the target repository's
   `.opencode/agents/` directory, or into `~/.config/opencode/agents/` for global use. OpenCode
   discovers project `.opencode` directories from the working directory upward, not from another
   nested repository, so placing it only in AutoResearcher does not make it visible when OpenCode
   runs in the target repository.
5. Optionally add a short recording rule to the target repository's `AGENTS.md` so the main agent
   delegates recording to the `experiment-tracker` subagent or calls the MCP tools directly.
6. Ask the developer agent naturally to record experiments/runs/results/artifacts, compare
   experiments and generate reports. The tracker subagent should only record via MCP; the main
   developer agent remains responsible for running the harness.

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
