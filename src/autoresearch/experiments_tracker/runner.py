import fnmatch
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import artifacts, service, stats, workspace
from ..config import Settings
from ..db import Store, canonical_json, content_hash, now

DEFAULT_EXCLUDE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "logs",
    "wandb",
}
DEFAULT_EXCLUDE_PATTERNS = (
    "*.pt",
    "*.pth",
    "*.ckpt",
    "*.safetensors",
    "*.onnx",
    "*.pkl",
    "*.pickle",
    "*.log",
    "*.sqlite",
    "*.sqlite3",
    "*.pyc",
    "*.pyo",
    ".env*",
    "*.pem",
    "*.key",
)
SENSITIVE_ENV_RE = re.compile(
    r"(?i)(password|passwd|secret|token|api[_-]?key|credential|auth)"
)
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _sanitized_environment(extra: dict | None = None) -> dict:
    env = {}
    for key, value in os.environ.items():
        if SENSITIVE_ENV_RE.search(key):
            continue
        env[key] = value
    for key, value in (extra or {}).items():
        if isinstance(value, str):
            env[key] = value
    return env


def _run_dir(settings: Settings, run_id: str) -> Path:
    return settings.runs_dir / run_id


def _read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _git_revision(repo_root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    revision = result.stdout.strip()
    return revision or None


def _gitignore_patterns(repo_root: Path) -> list[str]:
    gitignore = repo_root / ".gitignore"
    if not gitignore.is_file():
        return []
    patterns = []
    try:
        lines = gitignore.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or text.startswith("!"):
            continue
        patterns.append(text.rstrip("/"))
    return patterns


def _should_exclude(rel_path: str, patterns: list[str]) -> bool:
    parts = rel_path.split("/")
    if any(
        part in DEFAULT_EXCLUDE_DIRS or part.startswith(".env") for part in parts
    ):
        return True
    for pattern in patterns:
        if fnmatch.fnmatch(rel_path, pattern):
            return True
        if fnmatch.fnmatch(rel_path, pattern + "/*"):
            return True
        if fnmatch.fnmatch(parts[-1], pattern):
            return True
    return False


def stage_source(
    repo_root: str | Path,
    destination: str | Path,
    exclude: list[str] | None = None,
) -> Path:
    repo = Path(repo_root).expanduser().resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"Repository root not found: {repo}")
    dest = Path(destination).expanduser().resolve()
    if dest == repo or repo in dest.parents:
        raise ValueError("Staged source destination must be outside the source tree")
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    patterns = (
        list(DEFAULT_EXCLUDE_PATTERNS)
        + _gitignore_patterns(repo)
        + list(exclude or [])
    )

    def ignore(directory: str, names: list[str]) -> set[str]:
        rel_dir = Path(directory).resolve().relative_to(repo)
        skipped = set()
        for name in names:
            rel = (rel_dir / name).as_posix()
            if _should_exclude(rel, patterns):
                skipped.add(name)
        return skipped

    shutil.copytree(repo, dest, symlinks=True, ignore=ignore, dirs_exist_ok=True)
    return dest


def load_preset(settings: Settings, preset: str | dict | None) -> dict:
    if preset is None:
        return {}
    if isinstance(preset, dict):
        return dict(preset)
    path = Path(preset).expanduser()
    if not path.exists():
        candidates = [
            settings.profiles_dir / "harnesses" / f"{preset}{suffix}"
            for suffix in (".json", ".yaml", ".yml")
        ]
        for candidate in candidates:
            if candidate.exists():
                path = candidate
                break
    if not path.exists():
        raise FileNotFoundError(f"Harness preset not found: {preset}")
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() in {".yaml", ".yml"}:
        import yaml

        data = yaml.safe_load(text) or {}
    else:
        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"Harness preset must be a mapping: {path}")
    return data


def list_presets(settings: Settings) -> list[dict]:
    directory = settings.profiles_dir / "harnesses"
    if not directory.is_dir():
        return []
    presets = []
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() not in {".json", ".yaml", ".yml"}:
            continue
        try:
            data = load_preset(settings, path)
        except Exception as exc:  # noqa: BLE001
            presets.append({"id": path.stem, "path": str(path), "error": str(exc)})
            continue
        presets.append(
            {
                "id": data.get("id") or path.stem,
                "path": str(path),
                **{k: v for k, v in data.items() if k not in {"id", "env"}},
            }
        )
    return presets


def _render_token(token: str, context: dict[str, str | None]) -> str:
    def replace(match):
        key = match.group(1)
        if key not in context:
            raise ValueError(f"Unknown command template placeholder: {{${key}}}")
        value = context[key]
        if value is None:
            raise ValueError(f"Command template placeholder requires a value: {key}")
        return str(value)

    return _PLACEHOLDER_RE.sub(replace, token)


def _build_command(
    preset: dict,
    command: list | str | None,
    context: dict[str, str | None],
    python_executable: str,
) -> list[str]:
    if command is not None:
        raw = shlex.split(command) if isinstance(command, str) else list(command)
        prefixed = False
    elif preset.get("command") is not None:
        raw = preset["command"]
        if isinstance(raw, str):
            raw = shlex.split(raw)
        raw = list(raw)
        prefixed = False
    elif preset.get("entry"):
        raw = [preset["entry"], *list(preset.get("args") or [])]
        prefixed = True
    else:
        raise ValueError(
            "launch_run requires either an explicit command or a preset with command/entry"
        )
    tokens = [str(token) for token in raw]
    tokens = [
        python_executable if token == "{python}" else token for token in tokens
    ]
    tokens = [_render_token(token, context) for token in tokens]
    if prefixed:
        tokens = [python_executable, *tokens]
    return tokens


def _parse_metrics_file(path: Path) -> tuple[list[dict], str | None]:
    if not path.exists():
        return [], "missing"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], f"malformed: {exc}"
    if isinstance(data, dict):
        if isinstance(data.get("records"), list):
            raw_records = data["records"]
        elif isinstance(data.get("metrics"), dict) and any(
            key in data
            for key in ("measurement_id", "game", "dataset", "split", "episode")
        ):
            raw_records = [data]
        else:
            raw_records = [{"metrics": data, "measurement_id": "default"}]
    elif isinstance(data, list):
        raw_records = data
    else:
        return [], "malformed: expected a JSON object or list"

    def valid_metrics(value) -> bool:
        if isinstance(value, bool) or value is None or isinstance(value, str):
            return True
        if isinstance(value, (int, float)):
            return math.isfinite(float(value))
        if isinstance(value, dict):
            return all(valid_metrics(nested) for nested in value.values())
        if isinstance(value, list):
            return all(valid_metrics(nested) for nested in value)
        return True

    if not raw_records:
        return [], "malformed: empty records"
    records = []
    seen_measurements = set()
    for index, item in enumerate(raw_records):
        if not isinstance(item, dict):
            return [], f"malformed: record {index} is not an object"
        metrics = item.get("metrics")
        if not isinstance(metrics, dict) or not metrics:
            return [], f"malformed: record {index} is missing metrics"
        if not valid_metrics(metrics):
            return [], f"malformed: record {index} contains non-finite metrics"
        measurement_id = item.get("measurement_id")
        if measurement_id is None:
            measurement_id = "default" if len(raw_records) == 1 else f"record-{index}"
        if not isinstance(measurement_id, str) or not measurement_id.strip():
            return [], f"malformed: record {index} has invalid measurement_id"
        if measurement_id in seen_measurements:
            return [], f"malformed: duplicate measurement_id {measurement_id!r}"
        seen_measurements.add(measurement_id)
        records.append(
            {
                "measurement_id": measurement_id,
                "metrics": metrics,
                "dataset": item.get("dataset"),
                "split": item.get("split"),
                "game": item.get("game"),
                "episode": item.get("episode"),
            }
        )
    return records, None


def _code_artifacts(store: Store, owner_id: str) -> list[dict]:
    items = [
        item for item in artifacts.list_artifacts(store, owner_id) if item.get("role") == "code"
    ]
    return sorted(items, key=lambda item: item.get("created_at") or "")


def _resolve_code_source(
    store: Store,
    experiment_id: str | None = None,
    run_id: str | None = None,
) -> tuple[dict, dict]:
    if experiment_id is None and run_id is None:
        raise ValueError("Specify experiment_id or run_id")
    if run_id is not None:
        run = service.get_run(store, run_id)
        experiment_id = run["experiment_id"]
        codes = _code_artifacts(store, run_id)
        if codes:
            return codes[-1], {"experiment_id": experiment_id, "run_id": run_id}
        codes = _code_artifacts(store, experiment_id)
        if codes:
            return codes[-1], {
                "experiment_id": experiment_id,
                "run_id": run_id,
                "fallback": "experiment",
            }
        raise KeyError(f"No code artifact found for run {run_id}")
    experiment = service.get_experiment(store, experiment_id)
    runs = service.list_runs(store, experiment_id)
    for run in sorted(
        runs, key=lambda item: item.get("created_at") or "", reverse=True
    ):
        if run.get("status") != "completed":
            continue
        codes = _code_artifacts(store, run["id"])
        if codes:
            return codes[-1], {"experiment_id": experiment_id, "run_id": run["id"]}
    for run in sorted(
        runs, key=lambda item: item.get("created_at") or "", reverse=True
    ):
        codes = _code_artifacts(store, run["id"])
        if codes:
            return codes[-1], {"experiment_id": experiment_id, "run_id": run["id"]}
    codes = _code_artifacts(store, experiment["id"])
    if codes:
        return codes[-1], {"experiment_id": experiment_id, "run_id": None}
    raise KeyError(f"No code artifact found for experiment {experiment_id}")


def export_code(
    store: Store,
    experiment_id: str | None = None,
    run_id: str | None = None,
    destination: str | Path | None = None,
) -> dict:
    artifact, context = _resolve_code_source(store, experiment_id, run_id)
    if destination is None:
        label = run_id or experiment_id
        destination = store.settings.runs_dir / f"code_export_{label}"
    result = artifacts.extract_archive(store, artifact["sha256"], destination)
    result.update(context)
    result["code_artifact"] = artifact
    result["file_count"] = len(result["files"])
    return result


def compare_source(
    store: Store,
    experiment_id_a: str | None = None,
    run_id_a: str | None = None,
    experiment_id_b: str | None = None,
    run_id_b: str | None = None,
) -> dict:
    if experiment_id_b is None and run_id_b is None:
        if run_id_a is not None:
            experiment_id_a = service.get_run(store, run_id_a)["experiment_id"]
        if experiment_id_a is None:
            raise ValueError(
                "Specify a target and a comparison target (or a single derived experiment/run)"
            )
        experiment = service.get_experiment(store, experiment_id_a)
        parents = experiment.get("parents") or []
        if len(parents) != 1:
            raise ValueError(
                f"Experiment {experiment_id_a} needs an explicit comparison target; "
                f"parents={parents}"
            )
        experiment_id_b = parents[0]
    artifact_a, context_a = _resolve_code_source(
        store, experiment_id_a, run_id_a
    )
    artifact_b, context_b = _resolve_code_source(
        store, experiment_id_b, run_id_b
    )
    manifest_a = artifacts.archive_manifest(store, artifact_a["sha256"])
    manifest_b = artifacts.archive_manifest(store, artifact_b["sha256"])
    added = sorted(set(manifest_b) - set(manifest_a))
    removed = sorted(set(manifest_a) - set(manifest_b))
    changed = []
    for path in sorted(set(manifest_a) & set(manifest_b)):
        if manifest_a[path] != manifest_b[path]:
            changed.append(
                {
                    "path": path,
                    "a": manifest_a[path],
                    "b": manifest_b[path],
                }
            )
    return {
        "a": {**context_a, "artifact_sha256": artifact_a["sha256"]},
        "b": {**context_b, "artifact_sha256": artifact_b["sha256"]},
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": len(set(manifest_a) & set(manifest_b)) - len(changed),
    }


def _verified_run_archive(store: Store, run_id: str, digest: str | None) -> dict | None:
    codes = _code_artifacts(store, run_id)
    for item in reversed(codes):
        if digest is not None and item.get("sha256") != digest:
            continue
        try:
            artifacts.verify_artifact(store, item["sha256"])
        except (FileNotFoundError, ValueError, KeyError):
            continue
        return item
    return None


def best_experiment(
    store: Store,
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
    selection = stats.select_experiment_scores(
        store,
        metric=metric,
        root_id=root_id,
        include_invalid=include_invalid,
        filters=filters,
        include_incomplete=include_incomplete,
        dataset=dataset,
        split=split,
        game=game,
        games=games,
        aggregation=aggregation,
        direction=direction,
        require_full_coverage=require_full_coverage,
    )
    if selection.get("aggregation_required"):
        return {
            "found": False,
            "aggregation_required": True,
            "available_groups": selection.get("available_groups") or [],
            "available_games": sorted(
                {
                    item.get("game")
                    for item in selection.get("available_groups") or []
                    if item.get("game") is not None
                }
            ),
            "metric": metric,
            "direction": direction,
            "candidates": [],
        }
    if not selection.get("found") or selection.get("best") is None:
        return {
            "found": False,
            "aggregation_required": False,
            "metric": metric,
            "direction": direction,
            "candidates": selection.get("candidates") or [],
        }
    row = selection["best"]
    experiment = service.get_experiment(store, row["experiment_id"])
    contributing_run_ids = list(row.get("contributing_run_ids") or [])
    source_digests = list(row.get("source_digests") or [])
    candidate_runs = []
    for run_id in contributing_run_ids:
        run = service.get_run(store, run_id)
        candidate_runs.append(
            {
                "run_id": run_id,
                "status": run.get("status"),
                "assessment": run.get("assessment"),
                "seed": run.get("seed"),
                "source_digest": run.get("source_digest"),
            }
        )
    selected_run = None
    selected_artifact = None
    source_selection_required = False
    candidate_digests = sorted(source_digests)
    if len(source_digests) > 1:
        source_selection_required = True
    elif len(source_digests) == 1:
        digest = source_digests[0]
        for run_id in sorted(contributing_run_ids):
            run = service.get_run(store, run_id)
            if run.get("source_digest") != digest:
                continue
            artifact = _verified_run_archive(store, run_id, digest)
            if artifact is not None:
                selected_run = run
                selected_artifact = artifact
                break
        if selected_run is None:
            candidate_digests = [digest]
            source_selection_required = True
    else:
        for run_id in sorted(contributing_run_ids):
            artifact = _verified_run_archive(store, run_id, None)
            if artifact is not None:
                selected_run = service.get_run(store, run_id)
                selected_artifact = artifact
                break
    best_run = (
        service.get_run(store, selected_run["id"]) if selected_run is not None else None
    )
    result = {
        **row,
        "found": True,
        "aggregation_required": False,
        "metric": metric,
        "row": row,
        "experiment": experiment,
        "best_run": best_run,
        "source_run_id": selected_run["id"] if selected_run is not None else None,
        "source_digest": selected_artifact["sha256"] if selected_artifact else None,
        "source_selection_required": source_selection_required,
        "candidate_digests": candidate_digests,
        "candidate_runs": candidate_runs,
        "code_artifact": selected_artifact,
        "candidates": selection.get("candidates") or [],
    }
    return result

def collect_outputs(
    store: Store,
    run_id: str,
    manifest: dict,
    completion: dict | None = None,
) -> dict:
    run = service.get_run(store, run_id)
    run_dir = _run_dir(store.settings, run_id)
    output_artifacts = []
    for role, path_str in (
        ("config", manifest.get("config_path")),
        ("stdout", manifest.get("stdout_path")),
        ("stderr", manifest.get("stderr_path")),
        ("metrics", manifest.get("metrics_file")),
    ):
        if not path_str:
            continue
        path = Path(path_str)
        if not path.is_file():
            continue
        logical = path.name if role != "stdout" else "logs/stdout.log"
        if role == "stderr":
            logical = "logs/stderr.log"
        if role == "config":
            logical = "config.json"
        if role == "metrics":
            logical = path.name
        output_artifacts.append(
            artifacts.attach_artifact(
                store,
                run_id,
                path,
                role=role,
                logical_path=logical,
            )
        )
    metrics_info = completion.get("metrics") if completion else None
    records = []
    metrics_error = None
    if completion and completion.get("metrics"):
        metrics_info = completion["metrics"]
    if metrics_info is not None:
        records = metrics_info.get("records") or []
        metrics_error = metrics_info.get("error")
    else:
        metrics_path = Path(
            manifest.get("metrics_file") or (run_dir / "output" / "metrics.json")
        )
        records, metrics_error = _parse_metrics_file(metrics_path)
    results = []
    if not metrics_error:
        for record in records:
            results.append(
                service.add_result(
                    store,
                    run_id,
                    record["metrics"],
                    dataset=record.get("dataset"),
                    split=record.get("split"),
                    game=record.get("game"),
                    measurement_id=record.get("measurement_id"),
                    episode=record.get("episode"),
                )
            )
    return {
        "run": run,
        "artifacts": output_artifacts,
        "results": results,
        "metrics_error": metrics_error,
    }


def finalize_run(
    store: Store,
    run_id: str,
    manifest: dict,
    completion: dict,
) -> dict:
    current = service.get_run(store, run_id)
    completion_metadata = completion.get("metadata") or {}
    final_metadata = {**(current.get("metadata") or {}), **completion_metadata}
    if current.get("status") not in service.TERMINAL_RUN_STATUSES:
        try:
            service.update_run(
                store,
                run_id,
                status=completion.get("status") or "failed",
                exit_code=completion.get("exit_code"),
                started_at=completion.get("started_at"),
                finished_at=completion.get("finished_at") or now(),
                metadata=final_metadata,
            )
        except ValueError:
            refreshed = service.get_run(store, run_id)
            if refreshed.get("status") not in service.TERMINAL_RUN_STATUSES:
                raise
    collect_outputs(store, run_id, manifest, completion)
    return service.get_run(store, run_id)


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def reconcile_run(
    store: Store,
    run_id: str,
    stale_seconds: float = 30.0,
) -> dict:
    run = service.get_run(store, run_id)
    run_dir = _run_dir(store.settings, run_id)
    if not run_dir.exists():
        return run
    manifest = _read_json(run_dir / "manifest.json") or {}
    completion = _read_json(run_dir / "completion.json")
    if completion:
        if run.get("status") in service.TERMINAL_RUN_STATUSES:
            if manifest:
                collect_outputs(store, run_id, manifest, completion)
            return service.get_run(store, run_id)
        return finalize_run(store, run_id, manifest, completion)
    if run.get("status") in service.TERMINAL_RUN_STATUSES:
        return run
    runtime = _read_json(run_dir / "runtime.json") or {}
    worker_pid = runtime.get("worker_pid")
    heartbeat_path = run_dir / "heartbeat.json"
    heartbeat_age = None
    if heartbeat_path.exists():
        try:
            heartbeat_age = time.time() - heartbeat_path.stat().st_mtime
        except OSError:
            heartbeat_age = None
    if worker_pid and _pid_alive(worker_pid):
        if heartbeat_age is None or heartbeat_age <= stale_seconds:
            return run
    if heartbeat_age is not None and heartbeat_age <= stale_seconds:
        return run
    if heartbeat_age is None:
        try:
            dir_age = time.time() - run_dir.stat().st_mtime
        except OSError:
            dir_age = stale_seconds + 1
        if dir_age <= stale_seconds:
            return run
    metadata = {
        **(run.get("metadata") or {}),
        "termination_reason": "stale_worker",
        "last_runtime": runtime,
    }
    try:
        service.update_run(
            store,
            run_id,
            status="interrupted",
            finished_at=now(),
            metadata=metadata,
        )
    except ValueError:
        return service.get_run(store, run_id)
    if manifest:
        collect_outputs(store, run_id, manifest, None)
    return service.get_run(store, run_id)


def reconcile_runs(
    store: Store,
    stale_seconds: float = 30.0,
) -> list[dict]:
    rows = store.read(
        """
        MATCH (r:Run {project: $project})
        WHERE r.status IN ['pending', 'running']
        RETURN r.id AS id ORDER BY r.created_at
        """,
        project=store.settings.project,
    )
    return [
        reconcile_run(store, row["id"], stale_seconds=stale_seconds)
        for row in rows
    ]


def _runtime_path(run_dir: Path) -> Path:
    return run_dir / "runtime.json"


def stop_run(store: Store, run_id: str, grace_seconds: float = 5.0) -> dict:
    run = reconcile_run(store, run_id)
    if run.get("status") in service.TERMINAL_RUN_STATUSES:
        return get_run_status(store, run_id)
    run_dir = _run_dir(store.settings, run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "cancel").write_text(now(), encoding="utf-8")
    runtime = _read_json(_runtime_path(run_dir)) or {}
    target_pid = runtime.get("target_pid")
    worker_pid = runtime.get("worker_pid")
    if target_pid:
        try:
            os.killpg(int(target_pid), signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + grace_seconds
    while time.time() < deadline:
        run = reconcile_run(store, run_id)
        if run.get("status") in service.TERMINAL_RUN_STATUSES:
            return get_run_status(store, run_id)
        time.sleep(0.05)
    for pid in (target_pid, worker_pid):
        if pid:
            try:
                os.killpg(int(pid), signal.SIGKILL)
            except OSError:
                pass
    completion_path = run_dir / "completion.json"
    if completion_path.exists():
        manifest = _read_json(run_dir / "manifest.json") or {}
        completion = _read_json(completion_path) or {}
        finalize_run(store, run_id, manifest, completion)
    else:
        current = service.get_run(store, run_id)
        if current.get("status") not in service.TERMINAL_RUN_STATUSES:
            service.update_run(
                store,
                run_id,
                status="interrupted",
                finished_at=now(),
                metadata={
                    **(current.get("metadata") or {}),
                    "termination_reason": "cancelled",
                },
            )
    return get_run_status(store, run_id)


def get_run_logs(store: Store, run_id: str, tail: int = 100) -> dict:
    service.get_run(store, run_id)
    run_dir = _run_dir(store.settings, run_id)
    tail = max(1, min(int(tail), 2000))

    def read_tail(path: Path) -> str:
        if not path.is_file():
            return ""
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        return "\n".join(lines[-tail:])

    stdout_path = run_dir / "stdout.log"
    stderr_path = run_dir / "stderr.log"
    return {
        "run_id": run_id,
        "tail": tail,
        "stdout": read_tail(stdout_path),
        "stderr": read_tail(stderr_path),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
    }


def get_run_status(store: Store, run_id: str) -> dict:
    run = reconcile_run(store, run_id)
    run_dir = _run_dir(store.settings, run_id)
    runtime = _read_json(_runtime_path(run_dir))
    heartbeat = _read_json(run_dir / "heartbeat.json")
    results = run.get("results") or []
    artifacts = run.get("artifacts") or []
    return {
        **run,
        "run_id": run_id,
        "run_dir": str(run_dir),
        "results": results[:100],
        "result_count": len(results),
        "artifacts": artifacts[:50],
        "artifact_count": len(artifacts),
        "runtime": runtime,
        "heartbeat": heartbeat,
        "logs": {
            "stdout_path": str(run_dir / "stdout.log"),
            "stderr_path": str(run_dir / "stderr.log"),
        },
    }


def _worker_command(run_id: str) -> list[str]:
    package_root = Path(__file__).resolve().parent.parent
    bootstrap = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "root = Path(sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location(\n"
        "    'autoresearch', root / '__init__.py',\n"
        "    submodule_search_locations=[str(root)]\n"
        ")\n"
        "pkg = importlib.util.module_from_spec(spec)\n"
        "sys.modules['autoresearch'] = pkg\n"
        "spec.loader.exec_module(pkg)\n"
        "from autoresearch.worker import main\n"
        "sys.exit(main(sys.argv[2:]))\n"
    )
    return [sys.executable, "-c", bootstrap, str(package_root), run_id]


def _result_payload(
    store: Store,
    run_id: str,
    *,
    created: bool,
    accepted: bool = True,
) -> dict:
    run = service.get_run(store, run_id)
    run_dir = _run_dir(store.settings, run_id)
    metadata = run.get("metadata") or {}
    result = {
        **run,
        "run_id": run_id,
        "created": created,
        "accepted": accepted,
        "run_dir": str(run_dir),
        "stdout_path": str(run_dir / "stdout.log"),
        "stderr_path": str(run_dir / "stderr.log"),
    }
    for key in (
        "source_origin",
        "source_run_id",
        "workspace_id",
        "base_digest",
        "executed_digest",
    ):
        if key in metadata:
            result[key] = metadata[key]
    return result


def _check_editable_install(target_python: str, forbidden_roots: list[Path]) -> None:
    if not forbidden_roots:
        return
    roots = [str(Path(root).resolve()) for root in forbidden_roots]
    code = (
        "import site\n"
        "paths = []\n"
        "try:\n"
        "    paths.extend(site.getsitepackages())\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    paths.append(site.getusersitepackages())\n"
        "except Exception:\n"
        "    pass\n"
        "print('\\n'.join(dict.fromkeys(paths)))\n"
    )
    try:
        result = subprocess.run(
            [target_python, "-c", code],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return
    if result.returncode != 0:
        return
    for line in result.stdout.splitlines():
        site_dir = Path(line.strip())
        if not site_dir.is_dir():
            continue
        for path in list(site_dir.glob("*.pth")) + list(
            site_dir.glob("__editable__*")
        ):
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if any(root in text for root in roots):
                raise ValueError(
                    f"Target Python {target_python} has an editable install pointing at "
                    f"live source root via {path}; use a clean target interpreter"
                )


def _validate_preset_entry(preset_data: dict) -> None:
    entry = preset_data.get("entry")
    if entry is None:
        return
    entry_path = Path(str(entry))
    if entry_path.is_absolute() or ".." in entry_path.parts:
        raise ValueError(
            f"Preset entry point must be relative to the staged source tree: {entry}"
        )


def _validate_staged_tree(staged_dir: Path) -> None:
    root = staged_dir.resolve()
    for directory, dirs, files in os.walk(staged_dir, followlinks=False):
        directory_path = Path(directory)
        for name in list(dirs) + list(files):
            entry = directory_path / name
            if not entry.is_symlink():
                continue
            target = entry.resolve()
            if target != root and root not in target.parents:
                raise ValueError(
                    f"Staged source contains escaping symlink: {entry} -> {target}"
                )


def _validate_command_bypass(
    argv: list[str],
    target_python: str,
    allowed_paths: set[str],
    forbidden_roots: list[Path],
) -> None:
    if not forbidden_roots:
        return
    resolved_roots = [Path(root).resolve() for root in forbidden_roots]
    for token in argv:
        if token == target_python or token in allowed_paths:
            continue
        token_path = Path(token)
        if not token_path.is_absolute():
            continue
        resolved = token_path.resolve()
        if any(resolved == root or root in resolved.parents for root in resolved_roots):
            raise ValueError(
                f"Command token bypasses staged source tree: {token}"
            )


def _request_fingerprint(
    experiment_id: str,
    seed,
    preset_data: dict,
    preset_name,
    command,
    source_run_id,
    workspace_id,
) -> str:
    return content_hash(
        {
            "experiment_id": experiment_id,
            "seed": seed,
            "preset_name": preset_name,
            "preset": preset_data,
            "command": command,
            "source_run_id": source_run_id,
            "workspace_id": workspace_id,
        }
    )


def _check_existing_request(
    store: Store,
    request_id: str | None,
    experiment_id: str,
    fingerprint: str,
) -> dict | None:
    if not request_id:
        return None
    existing = service.get_run_by_request_id(store, request_id)
    if existing is None:
        return None
    if existing["experiment_id"] != experiment_id:
        raise ValueError(
            f"request_id {request_id!r} already belongs to experiment "
            f"{existing['experiment_id']!r}"
        )
    metadata = existing.get("metadata") or {}
    existing_fp = metadata.get("request_fingerprint")
    if existing_fp is not None and existing_fp != fingerprint:
        raise ValueError(
            f"request_id {request_id!r} was already used with different launch parameters"
        )
    return _result_payload(store, existing["id"], created=False)


def wait_for_run(
    store: Store,
    run_id: str,
    timeout: float | None = None,
) -> dict:
    deadline = None if timeout is None else time.time() + timeout
    while True:
        run = reconcile_run(store, run_id)
        if run.get("status") in service.TERMINAL_RUN_STATUSES:
            return _result_payload(store, run_id, created=True)
        if deadline is not None and time.time() >= deadline:
            raise TimeoutError(f"Timed out waiting for run {run_id}")
        time.sleep(0.05)


def launch_run(
    store: Store,
    experiment_id: str,
    *,
    command: list | str | None = None,
    preset: str | dict | None = None,
    seed: int | str | None = None,
    request_id: str | None = None,
    repo_root: str | Path | None = None,
    python_executable: str | None = None,
    exclude: list[str] | None = None,
    metrics_file: str | None = None,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    metadata: dict | None = None,
    wait: bool = False,
    run_id: str | None = None,
    workspace_id: str | None = None,
    source_run_id: str | None = None,
) -> dict:
    preset_data = load_preset(store.settings, preset)
    preset_name = (
        preset_data.get("id")
        or (preset if isinstance(preset, str) else None)
        or preset_data.get("name")
    )
    _validate_preset_entry(preset_data)
    experiment = service.get_experiment(store, experiment_id)
    fingerprint = _request_fingerprint(
        experiment_id,
        seed,
        preset_data,
        preset_name,
        command,
        source_run_id,
        workspace_id,
    )
    existing_payload = _check_existing_request(
        store, request_id, experiment_id, fingerprint
    )
    if existing_payload is not None:
        return existing_payload

    bound_workspace_id = experiment.get("workspace_id")
    effective_workspace_id = bound_workspace_id
    workspace_info = None
    if workspace_id is not None:
        if bound_workspace_id and workspace_id != bound_workspace_id:
            raise ValueError(
                f"Experiment {experiment_id} is bound to workspace "
                f"{bound_workspace_id!r}, not {workspace_id!r}"
            )
        effective_workspace_id = workspace_id
    if source_run_id is not None and workspace_id is not None:
        raise ValueError("Conflicting explicit workspace_id and source_run_id")

    source_run_selection = None
    source_run_artifact = None
    source_digest_override = None
    base_digest = None
    source_origin = None
    source_repo_root = None
    forbidden_roots: list[Path] = []

    if source_run_id is not None:
        source_run_selection = service.get_run(store, source_run_id)
        if source_run_selection["experiment_id"] != experiment_id:
            raise ValueError(
                f"source_run_id {source_run_id!r} belongs to a different experiment"
            )
        if repo_root is not None:
            raise ValueError("Explicit repo_root conflicts with source_run_id replay")
        warnings = []
        source_run_artifact, digest, recorded = workspace._resolve_run_archive(
            store, source_run_selection, warnings
        )
        source_digest_override = recorded or digest
        base_digest = digest
        source_origin = "source_run_archive"
        preset_root = preset_data.get("repo_root") or preset_data.get("repo")
        if preset_root:
            try:
                forbidden_roots.append(Path(str(preset_root)).expanduser().resolve())
            except OSError:
                pass
        if workspace_id is None and bound_workspace_id:
            effective_workspace_id = bound_workspace_id
        if source_run_selection.get("metadata", {}).get("workspace_id"):
            if effective_workspace_id is None:
                effective_workspace_id = source_run_selection["metadata"]["workspace_id"]
        if effective_workspace_id:
            workspace_info = workspace.load_workspace(store, effective_workspace_id)
            if workspace_info.get("base_digest"):
                try:
                    artifacts.verify_artifact(store, workspace_info["base_digest"])
                except (FileNotFoundError, KeyError, ValueError) as exc:
                    raise ValueError(
                        f"Workspace {effective_workspace_id} binding is stale: {exc}"
                    ) from exc
    elif effective_workspace_id is not None:
        workspace_info = workspace.load_workspace(store, effective_workspace_id)
        if bound_workspace_id != effective_workspace_id:
            if workspace_info["source_experiment_id"] not in (
                experiment.get("parents") or []
            ):
                raise ValueError(
                    f"Workspace {effective_workspace_id} source experiment is not a parent "
                    f"of {experiment_id}"
                )
        if workspace_info.get("base_digest"):
            try:
                artifacts.verify_artifact(store, workspace_info["base_digest"])
            except (FileNotFoundError, KeyError, ValueError) as exc:
                raise ValueError(
                    f"Workspace {effective_workspace_id} binding is stale: {exc}"
                ) from exc
        workspace_path = Path(workspace_info["path"]).resolve()
        if repo_root is not None:
            explicit_root = Path(repo_root).expanduser().resolve()
            if explicit_root != workspace_path:
                raise ValueError(
                    f"Conflicting repo_root {explicit_root} for workspace-bound launch "
                    f"{effective_workspace_id}"
                )
        source_repo_root = workspace_path
        source_origin = "workspace"
        base_digest = workspace_info.get("base_digest")
        forbidden_roots.append(workspace_path)
        preset_root = preset_data.get("repo_root") or preset_data.get("repo")
        if preset_root:
            try:
                forbidden_roots.append(Path(str(preset_root)).expanduser().resolve())
            except OSError:
                pass
    else:
        resolve_repo = repo_root or preset_data.get("repo_root") or preset_data.get("repo")
        if resolve_repo is None:
            raise ValueError(
                "Repository root is required (workspace binding, repo_root or preset repo_root)"
            )
        source_repo_root = Path(resolve_repo).expanduser().resolve()
        if not source_repo_root.is_dir():
            raise FileNotFoundError(f"Repository root not found: {source_repo_root}")
        source_origin = "repo_root"
        forbidden_roots.append(source_repo_root)

    target_python = str(
        python_executable or preset_data.get("python") or sys.executable
    )
    _check_editable_install(target_python, forbidden_roots)
    timeout_value = timeout if timeout is not None else preset_data.get("timeout")
    request_metadata = {
        "request_id": request_id,
        "request_fingerprint": fingerprint,
        "request_seed": seed,
        "request_preset": preset_name,
        "request_source_run_id": source_run_id,
        "request_workspace_id": workspace_id,
        "request_command": command,
    }
    initial_metadata = {
        **(metadata or {}),
        **request_metadata,
        "preset": preset_name,
        "tracked_launch": True,
        "source_origin": source_origin,
    }
    try:
        run = service.create_run(
            store,
            experiment_id,
            seed=seed,
            status="pending",
            metadata=initial_metadata,
            run_id=run_id,
            request_id=request_id,
            config_hash=experiment["config_hash"],
        )
    except ValueError as exc:
        if request_id:
            existing = service.get_run_by_request_id(store, request_id)
            if existing is not None and existing["experiment_id"] == experiment_id:
                return _check_existing_request(
                    store, request_id, experiment_id, fingerprint
                ) or _result_payload(store, existing["id"], created=False)
        raise exc
    if request_id and run.get("metadata", {}).get("request_fingerprint") not in (
        None,
        fingerprint,
    ):
        existing_existing = _check_existing_request(
            store, request_id, experiment_id, fingerprint
        )
        if existing_existing is not None:
            return existing_existing
    actual_run_id = run["id"]
    run_dir = _run_dir(store.settings, actual_run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / "launch.lock"
    try:
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return _result_payload(store, actual_run_id, created=False)
    else:
        os.close(lock_fd)

    used_workspace_id = effective_workspace_id
    resolved_source_run_id = source_run_id
    if source_run_id is None and workspace_info is not None:
        resolved_source_run_id = workspace_info.get("source_run_id")
    try:
        config_path = run_dir / "config.json"
        config_path.write_text(
            canonical_json(experiment["config"]), encoding="utf-8"
        )
        staged_dir = run_dir / "source"
        if source_run_id is not None:
            if staged_dir.exists():
                shutil.rmtree(staged_dir)
            staged_dir.mkdir(parents=True, exist_ok=True)
            artifacts.extract_archive(store, source_run_artifact["sha256"], staged_dir)
            artifacts.link_artifact(
                store,
                actual_run_id,
                source_run_artifact["sha256"],
                role="code",
                logical_path="code.tar.gz",
            )
            code_artifact = source_run_artifact
            source_digest = source_digest_override
        else:
            staged_dir = stage_source(
                source_repo_root,
                staged_dir,
                exclude=(
                    list(preset_data.get("exclude") or []) + list(exclude or [])
                ),
            )
            code_artifact = artifacts.snapshot_code(store, actual_run_id, staged_dir)
            source_digest = code_artifact["sha256"]
        _validate_staged_tree(staged_dir)
        output_dir = run_dir / "output"
        output_dir.mkdir(parents=True, exist_ok=True)
        metrics_template = (
            metrics_file
            or preset_data.get("metrics_file")
            or "{out_dir}/metrics.json"
        )
        repo_context = (
            str(source_repo_root)
            if source_repo_root is not None
            else str(staged_dir)
        )
        context = {
            "python": target_python,
            "repo": repo_context,
            "staged_repo": str(staged_dir),
            "config": str(config_path),
            "seed": None if seed is None else str(seed),
            "out_dir": str(output_dir),
            "run_id": actual_run_id,
            "experiment_id": experiment_id,
        }
        metrics_value = _render_token(str(metrics_template), context)
        metrics_path = Path(metrics_value)
        if not metrics_path.is_absolute():
            metrics_path = run_dir / metrics_path
        metrics_path.parent.mkdir(parents=True, exist_ok=True)
        context["metrics_file"] = str(metrics_path)
        effective_argv = _build_command(
            preset_data,
            command,
            context,
            target_python,
        )
        allowed_paths = {
            target_python,
            str(config_path),
            str(output_dir),
            str(metrics_path),
            str(staged_dir),
            str(staged_dir.resolve()),
        }
        _validate_command_bypass(
            effective_argv,
            target_python,
            allowed_paths,
            forbidden_roots,
        )
        git_revision = (
            _git_revision(source_repo_root)
            if source_repo_root is not None
            else None
        )
        if base_digest is None:
            base_digest = source_digest
        full_metadata = {
            **initial_metadata,
            "preset": preset_name,
            "repo_root": str(source_repo_root) if source_repo_root else None,
            "working_directory": str(staged_dir),
            "interpreter": target_python,
            "config_path": str(config_path),
            "output_dir": str(output_dir),
            "metrics_file": str(metrics_path),
            "source_digest": source_digest,
            "executed_digest": source_digest,
            "base_digest": base_digest,
            "source_origin": source_origin,
            "source_run_id": resolved_source_run_id,
            "workspace_id": used_workspace_id,
            "config_hash": experiment["config_hash"],
            "git_commit": git_revision,
            "staged_source": True,
            "timeout_seconds": timeout_value,
        }
        service.update_run(
            store,
            actual_run_id,
            command=effective_argv,
            git_commit=git_revision,
            source_digest=source_digest,
            config_hash=experiment["config_hash"],
            source_origin=source_origin,
            source_run_id=resolved_source_run_id,
            workspace_id=used_workspace_id,
            base_digest=base_digest,
            executed_digest=source_digest,
            metadata=full_metadata,
        )
        manifest = {
            "run_id": actual_run_id,
            "project": store.settings.project,
            "experiment_id": experiment_id,
            "argv": effective_argv,
            "cwd": str(staged_dir),
            "out_dir": str(output_dir),
            "config_path": str(config_path),
            "metrics_file": str(metrics_path),
            "stdout_path": str(run_dir / "stdout.log"),
            "stderr_path": str(run_dir / "stderr.log"),
            "heartbeat_path": str(run_dir / "heartbeat.json"),
            "completion_path": str(run_dir / "completion.json"),
            "runtime_path": str(run_dir / "runtime.json"),
            "cancel_path": str(run_dir / "cancel"),
            "timeout": timeout_value,
            "env_extra": {
                **(preset_data.get("env") or {}),
                **(env or {}),
            },
            "forbidden_import_roots": [
                str(Path(root).resolve()) for root in forbidden_roots
            ],
            "source_digest": source_digest,
            "config_hash": experiment["config_hash"],
            "metadata": full_metadata,
        }
        _write_json_atomic(run_dir / "manifest.json", manifest)
    except Exception as exc:
        current = service.get_run(store, actual_run_id)
        if current.get("status") not in service.TERMINAL_RUN_STATUSES:
            try:
                service.update_run(
                    store,
                    actual_run_id,
                    status="failed",
                    exit_code=1,
                    finished_at=now(),
                    metadata={
                        **(current.get("metadata") or {}),
                        "launch_error": str(exc),
                    },
                )
            except ValueError:
                pass
        raise

    worker_env = os.environ.copy()
    worker_env.update(
        {
            "AUTORESEARCH_HOME": str(store.settings.home),
            "AUTORESEARCH_PROJECT": store.settings.project,
            "NEO4J_URI": store.settings.neo4j_uri,
            "NEO4J_USER": store.settings.neo4j_user,
            "NEO4J_PASSWORD": store.settings.neo4j_password,
        }
    )
    worker_log = run_dir / "worker.log"
    with worker_log.open("ab") as log_handle:
        process = subprocess.Popen(
            _worker_command(actual_run_id),
            env=worker_env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=str(run_dir),
        )
    runtime_path = _runtime_path(run_dir)
    if not runtime_path.exists():
        _write_json_atomic(
            runtime_path,
            {
                "worker_pid": process.pid,
                "status": "spawned",
                "updated_at": now(),
            },
        )
    if wait:
        effective_timeout = (
            float(timeout_value) + 30.0 if timeout_value is not None else None
        )
        result = wait_for_run(store, actual_run_id, timeout=effective_timeout)
        result["created"] = True
        return result
    return _result_payload(store, actual_run_id, created=True)
