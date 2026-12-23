import json
import shutil
import uuid
from pathlib import Path

from . import artifacts, service, stats
from ..db import Store, now


def _workspace_root(settings) -> Path:
    return settings.root / "workspaces"


def _manifest_path(settings, workspace_id: str) -> Path:
    return _workspace_root(settings) / workspace_id / "manifest.json"


def _default_tree_path(settings, workspace_id: str) -> Path:
    return _workspace_root(settings) / workspace_id / "tree"


def load_workspace(store: Store, workspace_id: str) -> dict:
    if not workspace_id or not isinstance(workspace_id, str):
        raise ValueError("workspace_id must be a non-empty string")
    path = _manifest_path(store.settings, workspace_id)
    if not path.is_file():
        raise KeyError(f"Workspace not found: {workspace_id}")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("project") != store.settings.project:
        raise ValueError(
            f"Workspace {workspace_id} belongs to project "
            f"{manifest.get('project')!r}, not {store.settings.project!r}"
        )
    tree = Path(manifest.get("path") or "")
    if not tree.is_dir():
        raise FileNotFoundError(f"Workspace directory is missing: {tree}")
    return {**manifest, "workspace_id": workspace_id, "path": str(tree.resolve())}


def _run_code_artifacts(store: Store, run_id: str) -> list[dict]:
    items = [
        item
        for item in artifacts.list_artifacts(store, run_id)
        if item.get("role") == "code"
    ]
    return sorted(items, key=lambda item: item.get("created_at") or "")


def _legacy_archive(store: Store, run: dict) -> tuple[dict, list[str]]:
    if run.get("source_digest"):
        raise KeyError(f"Run {run['id']} has no run-owned code archive")
    candidates: dict[str, dict] = {}
    for other in service.list_runs(store, run["experiment_id"]):
        for item in _run_code_artifacts(store, other["id"]):
            candidates.setdefault(item["sha256"], item)
    if len(candidates) != 1:
        raise KeyError(
            f"Run {run['id']} has no code archive and legacy candidates are ambiguous"
        )
    artifact = next(iter(candidates.values()))
    return artifact, [
        "legacy run without source_digest; using one unambiguous run-owned code archive"
    ]


def _resolve_run_archive(
    store: Store,
    run: dict,
    warnings: list[str],
) -> tuple[dict, str, str | None]:
    codes = _run_code_artifacts(store, run["id"])
    artifact = None
    if len(codes) == 1:
        artifact = codes[0]
    elif len(codes) > 1:
        recorded = run.get("source_digest")
        if recorded:
            matching = [item for item in codes if item["sha256"] == recorded]
            if len(matching) != 1:
                raise ValueError(
                    f"Run {run['id']} has multiple code archives and no unique match for {recorded}"
                )
            artifact = matching[0]
        else:
            raise ValueError(f"Run {run['id']} has ambiguous code archives")
    if artifact is None:
        artifact, legacy_warnings = _legacy_archive(store, run)
        warnings.extend(legacy_warnings)
    recorded_digest = run.get("source_digest")
    if recorded_digest and artifact["sha256"] != recorded_digest:
        raise ValueError(
            f"Run {run['id']} archive digest {artifact['sha256']} does not match "
            f"recorded source digest {recorded_digest}"
        )
    artifacts.verify_artifact(store, artifact["sha256"])
    warnings_list = list(warnings)
    if not recorded_digest:
        warnings_list.append(
            f"run {run['id']} has no recorded source_digest; using archive "
            f"{artifact['sha256']}"
        )
    return artifact, artifact["sha256"], recorded_digest


def resolve_experiment_source_run(
    store: Store,
    experiment_id: str,
    *,
    metric: str = "score",
    aggregation: str | None = None,
    direction: str = "max",
    games: list[str] | None = None,
    require_full_coverage: bool = False,
) -> tuple[dict | None, dict | None]:
    service.get_experiment(store, experiment_id)
    selection = stats.select_experiment_scores(
        store,
        metric=metric,
        experiment_ids=[experiment_id],
        aggregation=aggregation,
        direction=direction,
        games=games,
        require_full_coverage=require_full_coverage,
    )
    if selection.get("aggregation_required"):
        return None, {
            "source_selection_required": True,
            "reason": "aggregation_required",
            "experiment_id": experiment_id,
            "available_groups": selection.get("available_groups") or [],
        }
    row = next(
        (
            item
            for item in selection.get("ranking", [])
            if item.get("experiment_id") == experiment_id
        ),
        None,
    )
    if row is not None and row.get("source_selection_required"):
        run_ids = row.get("contributing_run_ids") or []
        candidates = []
        digests = set()
        for run_id in run_ids:
            run = service.get_run(store, run_id)
            digest = run.get("source_digest")
            if digest:
                digests.add(digest)
                candidates.append(
                    {
                        "run_id": run_id,
                        "source_digest": digest,
                        "status": run.get("status"),
                        "assessment": run.get("assessment"),
                    }
                )
        return None, {
            "source_selection_required": True,
            "reason": "multiple_source_digests",
            "experiment_id": experiment_id,
            "candidate_runs": candidates,
            "candidate_digests": sorted(digests),
        }
    if row is not None and row.get("source_digest"):
        digest = row["source_digest"]
        run_ids = [
            run_id
            for run_id in row.get("contributing_run_ids") or []
            if service.get_run(store, run_id).get("source_digest") == digest
        ]
        for run_id in sorted(run_ids):
            run = service.get_run(store, run_id)
            codes = _run_code_artifacts(store, run_id)
            if any(item["sha256"] == digest for item in codes):
                return run, None
        if run_ids:
            return service.get_run(store, sorted(run_ids)[0]), None
    runs = service.list_runs(store, experiment_id)
    candidates: dict[str, list[str]] = {}
    for run in runs:
        candidates[run["id"]] = [
            item["sha256"] for item in _run_code_artifacts(store, run["id"])
        ]
    digests = sorted(
        {digest for values in candidates.values() for digest in values}
    )
    if len(digests) == 1:
        for run in runs:
            if digests[0] in candidates[run["id"]]:
                return run, None
    if len(digests) > 1:
        return None, {
            "source_selection_required": True,
            "reason": "multiple_source_digests",
            "experiment_id": experiment_id,
            "candidate_digests": digests,
            "candidate_runs": [
                {"run_id": run_id, "source_digests": values}
                for run_id, values in candidates.items()
                if values
            ],
        }
    raise KeyError(f"No run-owned code archive found for experiment {experiment_id}")


def checkout_experiment(
    store: Store,
    experiment_id: str | None = None,
    run_id: str | None = None,
    destination: str | Path | None = None,
    *,
    metric: str = "score",
    aggregation: str | None = None,
    direction: str = "max",
    games: list[str] | None = None,
    require_full_coverage: bool = False,
) -> dict:
    if experiment_id is None and run_id is None:
        raise ValueError("Specify experiment_id or run_id")
    warnings: list[str] = []
    if run_id is not None:
        run = service.get_run(store, run_id)
        source_experiment_id = run["experiment_id"]
    else:
        run, selection = resolve_experiment_source_run(
            store,
            experiment_id,
            metric=metric,
            aggregation=aggregation,
            direction=direction,
            games=games,
            require_full_coverage=require_full_coverage,
        )
        if selection is not None:
            return selection
        assert run is not None
        source_experiment_id = experiment_id
    artifact, digest, recorded_digest = _resolve_run_archive(store, run, warnings)
    workspace_id = "ws_" + uuid.uuid4().hex[:12]
    if destination is not None:
        tree = Path(destination).expanduser().resolve()
        if tree.exists():
            if not tree.is_dir():
                raise ValueError(f"Checkout destination is not a directory: {tree}")
            if any(tree.iterdir()):
                raise ValueError(f"Checkout destination is not empty: {tree}")
        else:
            tree.parent.mkdir(parents=True, exist_ok=True)
    else:
        tree = _default_tree_path(store.settings, workspace_id)
    created_dirs = []
    try:
        if not tree.exists():
            tree.mkdir(parents=True, exist_ok=True)
            created_dirs.append(tree)
        extraction = artifacts.extract_archive(store, digest, tree)
        manifest_path = _manifest_path(store.settings, workspace_id)
        manifest = {
            "workspace_id": workspace_id,
            "project": store.settings.project,
            "source_experiment_id": source_experiment_id,
            "source_run_id": run["id"],
            "base_digest": digest,
            "source_digest": recorded_digest,
            "artifact_sha256": digest,
            "created_at": now(),
            "path": str(tree.resolve()),
            "assessment": run.get("assessment"),
            "run_status": run.get("status"),
            "warnings": sorted(set(warnings)),
        }
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_manifest = manifest_path.with_name(
            manifest_path.name + f".tmp-{uuid.uuid4().hex[:8]}"
        )
        tmp_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        tmp_manifest.replace(manifest_path)
    except Exception:
        for directory in reversed(created_dirs):
            shutil.rmtree(directory, ignore_errors=True)
        raise
    return {
        **manifest,
        "workspace_id": workspace_id,
        "path": str(tree.resolve()),
        "files": extraction["files"],
        "file_count": len(extraction["files"]),
    }
