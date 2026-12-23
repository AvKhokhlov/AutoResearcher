import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import memory
from .experiments_tracker import profiles, runner, workspace
from .config import Settings, load_settings
from .db import Store


def _compose_env(settings: Settings) -> dict:
    env = os.environ.copy()
    env["AUTORESEARCH_NEO4J_DATA"] = str(settings.home / "neo4j")
    env["NEO4J_PASSWORD"] = settings.neo4j_password
    return env


def _repo_root() -> Path:
    configured = os.environ.get("AUTORESEARCH_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    module_dir = Path(__file__).resolve().parent
    for candidate in (module_dir, module_dir.parent, module_dir.parent.parent):
        if (candidate / "docker-compose.yml").is_file():
            return candidate
    return module_dir.parent


def _compose(settings: Settings, *args: str) -> None:
    root = _repo_root()
    subprocess.run(
        ["docker", "compose", "-f", str(root / "docker-compose.yml"), *args],
        env=_compose_env(settings),
        check=True,
    )


def _wait_for_db(store: Store, timeout: int = 90) -> None:
    deadline = time.time() + timeout
    last_error = None
    while time.time() < deadline:
        try:
            store.driver.verify_connectivity()
            return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(2)
    raise RuntimeError(f"Neo4j did not become ready: {last_error}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ar", description="AutoResearcher CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Create external workspace and Neo4j schema")
    sub.add_parser("up", help="Start Neo4j with Docker Compose")
    sub.add_parser("down", help="Stop Neo4j")
    sub.add_parser("load-profiles", help="Validate and load YAML profiles")
    sub.add_parser("dashboard", help="Run the Streamlit dashboard")
    sub.add_parser("mcp", help="Run the MCP stdio server")
    sub.add_parser("status", help="Show workspace and database status")
    run_parser = sub.add_parser("run", help="Launch a tracked harness run")
    run_parser.add_argument("experiment_id")
    run_parser.add_argument("--preset")
    run_parser.add_argument("--command-json")
    run_parser.add_argument("--seed")
    run_parser.add_argument("--request-id")
    run_parser.add_argument("--repo-root")
    run_parser.add_argument("--python")
    run_parser.add_argument("--timeout", type=float)
    run_parser.add_argument("--detach", action="store_true")
    run_parser.add_argument("--workspace-id")
    run_parser.add_argument("--source-run-id")
    checkout_parser = sub.add_parser(
        "checkout", help="Checkout an experiment/run source into an editable workspace"
    )
    checkout_parser.add_argument("experiment_id", nargs="?")
    checkout_parser.add_argument("--run-id")
    checkout_parser.add_argument("--destination")
    checkout_parser.add_argument("--metric", default="score")
    checkout_parser.add_argument("--aggregation")
    checkout_parser.add_argument("--direction", default="max")
    checkout_parser.add_argument("--games", nargs="*")
    checkout_parser.add_argument("--require-full-coverage", action="store_true")
    status_parser = sub.add_parser("run-status", help="Show run status and heartbeat")
    status_parser.add_argument("run_id")
    logs_parser = sub.add_parser("run-logs", help="Show bounded run log tails")
    logs_parser.add_argument("run_id")
    logs_parser.add_argument("--tail", type=int, default=100)
    stop_parser = sub.add_parser("stop", help="Stop a running harness process group")
    stop_parser.add_argument("run_id")

    args = parser.parse_args(argv)
    settings = load_settings()

    if args.command == "up":
        settings.ensure_dirs()
        _compose(settings, "up", "-d")
        with Store(settings) as store:
            _wait_for_db(store)
        print(f"Neo4j ready at {settings.neo4j_uri}")
        return

    if args.command == "down":
        _compose(settings, "down")
        return

    if args.command == "mcp":
        from .mcp.server import main as mcp_main

        mcp_main()
        return

    if args.command == "dashboard":
        env = os.environ.copy()
        app = Path(__file__).resolve().parent / "dashboard" / "app.py"
        subprocess.run(
            [sys.executable, "-m", "streamlit", "run", str(app)],
            env=env,
            check=True,
        )
        return

    if args.command == "run":
        command = json.loads(args.command_json) if args.command_json else None
        settings.ensure_dirs()
        with Store(settings) as store:
            store.init_schema()
            result = runner.launch_run(
                store,
                args.experiment_id,
                preset=args.preset,
                command=command,
                seed=args.seed,
                request_id=args.request_id,
                repo_root=args.repo_root,
                python_executable=args.python,
                timeout=args.timeout,
                wait=not args.detach,
                workspace_id=args.workspace_id,
                source_run_id=args.source_run_id,
            )
        print(json.dumps(result, indent=2, default=str))
        return

    if args.command == "checkout":
        with Store(settings) as store:
            store.init_schema()
            result = workspace.checkout_experiment(
                store,
                experiment_id=args.experiment_id,
                run_id=args.run_id,
                destination=args.destination,
                metric=args.metric,
                aggregation=args.aggregation,
                direction=args.direction,
                games=args.games,
                require_full_coverage=args.require_full_coverage,
            )
        print(json.dumps(result, indent=2, default=str))
        return

    if args.command == "run-status":
        with Store(settings) as store:
            store.init_schema()
            result = runner.get_run_status(store, args.run_id)
        print(json.dumps(result, indent=2, default=str))
        return

    if args.command == "run-logs":
        with Store(settings) as store:
            store.init_schema()
            result = runner.get_run_logs(store, args.run_id, args.tail)
        print(json.dumps(result, indent=2, default=str))
        return

    if args.command == "stop":
        with Store(settings) as store:
            store.init_schema()
            result = runner.stop_run(store, args.run_id)
        print(json.dumps(result, indent=2, default=str))
        return

    if args.command == "load-profiles":
        with Store(settings) as store:
            loaded = profiles.load_profiles(store)
        print(f"Loaded {len(loaded)} profile entries")
        for item in loaded:
            print(f"  {item['id']} ({item['type']}) v{item['version']}")
        return

    if args.command == "status":
        settings.ensure_dirs()
        print(f"home: {settings.home}")
        print(f"project: {settings.project}")
        print(f"workspace: {settings.root}")
        print(f"memory: {settings.memory_dir}")
        print(f"profiles: {settings.profiles_dir}")
        with Store(settings) as store:
            store.init_schema()
            counts = store.read(
                """
                MATCH (n) WHERE n.project = $project
                RETURN labels(n)[0] AS label, count(*) AS count
                ORDER BY label
                """,
                project=settings.project,
            )
        print("nodes:", counts)
        return

    if args.command == "init":
        settings.ensure_dirs()
        with Store(settings) as store:
            _wait_for_db(store, timeout=20)
            store.init_schema()
            loaded = profiles.load_profiles(store)
        print(f"Initialized workspace at {settings.root}")
        print(f"Loaded {len(loaded)} profile entries")
        print(memory.get_research_context(settings, max_chars=200))
        return
