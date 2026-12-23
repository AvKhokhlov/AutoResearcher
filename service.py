import hashlib
import json
import math
import uuid

from . import artifacts
from . import profiles as profiles_api
from .db import (
    Store,
    canonical_json,
    content_hash,
    now,
    safe_metric_key,
    validate_id,
)

RESEARCH_FIELDS = {
    "name",
    "description",
    "theme",
    "status",
    "hypothesis",
    "motivation",
    "observations",
    "conclusion",
    "limitations",
    "next_steps",
}
RUN_STATUSES = {"pending", "running", "completed", "failed", "interrupted"}
TERMINAL_RUN_STATUSES = {"completed", "failed", "interrupted"}
ASSESSMENTS = {"unverified", "valid", "disputed", "invalid"}
_MISSING = object()


def _uid(store: Store, item_id: str) -> str:
    return f"{store.settings.project}:{item_id}"


def _experiment_uid(store: Store, experiment_id: str) -> str:
    return _uid(store, experiment_id)


def _run_uid(store: Store, run_id: str) -> str:
    return _uid(store, run_id)


def _decode_json_props(props: dict, mapping: dict[str, str]) -> dict:
    result = dict(props)
    for key, target in mapping.items():
        if key in result and isinstance(result[key], str):
            try:
                result[target] = json.loads(result[key])
            except json.JSONDecodeError:
                result[target] = result[key]
            result.pop(key, None)
    return result


def _decode_experiment(props: dict) -> dict:
    return _decode_json_props(
        props,
        {
            "config_json": "config",
            "overrides_json": "overrides",
            "model_card_json": "model_card",
            "profiles_json": "profiles",
            "workspace_json": "workspace",
        },
    )


def _decode_run(props: dict) -> dict:
    return _decode_json_props(
        props,
        {
            "command_json": "command",
            "hardware_json": "hardware",
            "metadata_json": "metadata",
            "assessment_history_json": "assessment_history",
        },
    )


def _decode_result(props: dict) -> dict:
    decoded = _decode_json_props(props, {"metrics_json": "metrics"})
    return decoded


def _experiment_summary(props: dict) -> dict:
    keys = [
        "id",
        "name",
        "description",
        "theme",
        "status",
        "hypothesis",
        "model_name",
        "model_type",
        "quantization",
        "algorithm",
        "config_hash",
        "created_at",
        "updated_at",
    ]
    return {key: props.get(key) for key in keys if props.get(key) not in (None, "", [])}


def _require_experiment(store: Store, experiment_id: str) -> dict:
    rows = store.read(
        "MATCH (e:Experiment {uid: $uid}) RETURN properties(e) AS e LIMIT 1",
        uid=_experiment_uid(store, experiment_id),
    )
    if not rows:
        raise KeyError(f"Experiment not found: {experiment_id}")
    return rows[0]["e"]


def _require_run(store: Store, run_id: str) -> dict:
    rows = store.read(
        "MATCH (r:Run {uid: $uid}) RETURN properties(r) AS r LIMIT 1",
        uid=_run_uid(store, run_id),
    )
    if not rows:
        raise KeyError(f"Run not found: {run_id}")
    return rows[0]["r"]


def _override_has_path(overrides: dict, path: list[str]) -> bool:
    current: object = overrides
    for index, key in enumerate(path):
        if not isinstance(current, dict) or key not in current:
            return False
        current = current[key]
        if index < len(path) - 1 and not isinstance(current, dict):
            return True
    return True


def _clone(value):
    if value is _MISSING:
        return _MISSING
    return json.loads(json.dumps(value, default=str))


def _same_value(left, right) -> bool:
    if left is _MISSING or right is _MISSING:
        return left is right
    return left == right


def _model_identity(model) -> object:
    if isinstance(model, dict):
        if model.get("name") not in (None, ""):
            return model.get("name")
        if model.get("model_name") not in (None, ""):
            return model.get("model_name")
    return _MISSING


def _merge_config(base: dict, override: dict, *, replace_model: bool = False) -> dict:
    result = _clone(base) if isinstance(base, dict) else {}
    for key, value in (override or {}).items():
        if not isinstance(value, dict) or key not in result or not isinstance(result[key], dict):
            result[key] = _clone(value)
            continue
        current = result[key]
        if key == "model":
            current_id = _model_identity(current)
            override_id = _model_identity(value)
            if replace_model or (
                override_id is not _MISSING
                and (current_id is _MISSING or override_id != current_id)
            ):
                result[key] = _clone(value)
                continue
        result[key] = _merge_config(current, value)
    return result


def _model_was_replaced(base, values: list) -> bool:
    base_id = _model_identity(base) if isinstance(base, dict) else _MISSING
    if base_id is _MISSING:
        return any(
            isinstance(value, dict) and _model_identity(value) is not _MISSING
            for value in values
        )
    for value in values:
        if not isinstance(value, dict):
            continue
        value_id = _model_identity(value)
        if value_id is not _MISSING and value_id != base_id:
            return True
    return False


def _resolve_atomic(
    base, values: list, path: list[str], overrides: dict, conflicts: list[str]
):
    changes: list = []
    for value in values:
        if _same_value(value, base):
            continue
        if not any(_same_value(value, existing) for existing in changes):
            changes.append(value)
    if not changes:
        return _clone(base)
    if len(changes) == 1:
        return _clone(changes[0])
    if not _override_has_path(overrides, path):
        conflicts.append(".".join(path))
    ordered = sorted(
        changes,
        key=lambda value: "<missing>" if value is _MISSING else canonical_json(value),
    )
    return _clone(ordered[0])


def _resolve_three_way(base, values: list, path, overrides, conflicts):
    candidates = [value for value in [base, *values] if value is not _MISSING]
    if candidates and all(isinstance(value, dict) for value in candidates):
        if path and path[-1] == "model" and _model_was_replaced(base, values):
            return _resolve_atomic(base, values, path, overrides, conflicts)
        keys: set[str] = set()
        for item in [base, *values]:
            if isinstance(item, dict):
                keys.update(item.keys())
        result: dict = {}
        for key in sorted(keys):
            child_base = base.get(key, _MISSING) if isinstance(base, dict) else _MISSING
            child_values = [
                value.get(key, _MISSING) if isinstance(value, dict) else _MISSING
                for value in values
            ]
            child = _resolve_three_way(
                child_base, child_values, path + [key], overrides, conflicts
            )
            if child is not _MISSING:
                result[key] = child
        return result
    return _resolve_atomic(base, values, path, overrides, conflicts)


def _merge_sources(
    sources: list[dict], overrides: dict, base: dict | None = None
) -> tuple[dict, list[str]]:
    sources = [source or {} for source in sources]
    if not sources:
        return {}, []
    if base is not None:
        conflicts: list[str] = []
        merged = _resolve_three_way(base, sources, [], overrides or {}, conflicts)
        return (merged if isinstance(merged, dict) else {}), sorted(set(conflicts))
    merged: dict = {}
    conflicts: list[str] = []

    def merge(dst: dict, src: dict, path: list[str]) -> None:
        for key, value in src.items():
            next_path = path + [key]
            if key not in dst:
                dst[key] = _clone(value)
            elif isinstance(dst[key], dict) and isinstance(value, dict):
                merge(dst[key], value, next_path)
            elif dst[key] != value:
                if not _override_has_path(overrides or {}, next_path):
                    conflicts.append(".".join(next_path))

    for source in sources:
        merge(merged, source, [])
    return merged, sorted(set(conflicts))


def _nearest_common_ancestor_config(store: Store, parent_ids: list[str]) -> dict | None:
    if len(parent_ids) < 2:
        return None
    project = store.settings.project
    depths_per_parent: list[dict[str, int]] = []
    for parent_id in parent_ids:
        rows = store.read(
            """
            MATCH path = (p:Experiment {project: $project, id: $id})
                  -[:DERIVED_FROM*0..20]->(a:Experiment {project: $project})
            RETURN a.id AS id, min(length(path)) AS depth
            """,
            project=project,
            id=parent_id,
        )
        depths_per_parent.append({row["id"]: row["depth"] for row in rows})
    common = set(depths_per_parent[0])
    for depths in depths_per_parent[1:]:
        common &= set(depths)
    if not common:
        return None
    scored = sorted(
        (sum(depths[node_id] for depths in depths_per_parent), node_id)
        for node_id in common
    )
    best_score = scored[0][0]
    nearest = [node_id for score, node_id in scored if score == best_score]
    if len(nearest) != 1:
        return None
    return json.loads(_require_experiment(store, nearest[0])["config_json"])


def create_experiment(
    store: Store,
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
    validate_id(experiment_id, "experiment id")
    uid = _experiment_uid(store, experiment_id)
    if store.read(
        "MATCH (e:Experiment {uid: $uid}) RETURN e.uid LIMIT 1", uid=uid
    ):
        raise ValueError(f"Experiment already exists: {experiment_id}")
    parents = list(dict.fromkeys(parents or []))
    profiles = list(dict.fromkeys(profiles or []))
    overrides = overrides or {}
    if not isinstance(overrides, dict):
        raise ValueError("overrides must be a mapping")

    profile_docs = []
    for profile_id in profiles:
        profile = profiles_api.get_profile(store, profile_id)
        profile_docs.append(profile)
    profile_configs = [p["config"] for p in profile_docs]

    parent_rows = []
    for parent_id in parents:
        parent_rows.append(_require_experiment(store, parent_id))
    parent_configs = [json.loads(row["config_json"]) for row in parent_rows]

    profile_merged, profile_conflicts = _merge_sources(profile_configs, overrides)
    base_config = _nearest_common_ancestor_config(store, parents)
    parent_merged, parent_conflicts = _merge_sources(
        parent_configs, overrides, base=base_config
    )
    conflicts = sorted(set(profile_conflicts + parent_conflicts))
    if conflicts:
        raise ValueError(
            "Inheritance conflict at: "
            + ", ".join(conflicts)
            + ". Provide explicit overrides for these keys."
        )
    resolved = _merge_config(
        parent_merged,
        profile_merged,
        replace_model=any(profile["type"] == "model" for profile in profile_docs),
    )
    resolved = _merge_config(resolved, overrides)
    config_hash = content_hash(resolved)
    workspace = None
    if workspace_id is not None:
        from . import workspace as workspace_api

        workspace = workspace_api.load_workspace(store, workspace_id)
        if workspace["source_experiment_id"] not in parents:
            raise ValueError(
                f"Workspace {workspace_id} source experiment "
                f"{workspace['source_experiment_id']!r} is not among parents {parents}"
            )

    model = resolved.get("model") if isinstance(resolved.get("model"), dict) else {}
    quantization = model.get("quantization")
    if isinstance(quantization, (dict, list)):
        quantization = canonical_json(quantization)
    algorithm_block = (
        resolved.get("algorithm") if isinstance(resolved.get("algorithm"), dict) else {}
    )
    materialized = {
        "model_name": model.get("name") or model.get("model_name"),
        "model_type": model.get("architecture") or model.get("type"),
        "quantization": quantization,
        "algorithm": algorithm_block.get("name"),
    }
    profile_refs = [
        {
            "id": p["id"],
            "type": p["type"],
            "version": p["version"],
            "content_hash": p["content_hash"],
            "uid": f"{store.settings.project}:profile:{p['id']}:{p['version']}",
        }
        for p in profile_docs
    ]
    created = now()
    with store.transaction() as tx:
        store.write(
            """
            CREATE (e:Experiment {
                uid: $uid, project: $project, id: $id, name: $name,
                description: $description, theme: $theme, status: $status,
                hypothesis: $hypothesis, motivation: $motivation,
                observations: $observations, conclusion: $conclusion,
                limitations: $limitations, next_steps: $next_steps,
                config_json: $config_json, config_hash: $config_hash,
                overrides_json: $overrides_json, model_card_json: $model_card_json,
                profiles_json: $profiles_json,
                model_name: $model_name, model_type: $model_type,
                quantization: $quantization, algorithm: $algorithm,
                workspace_id: $workspace_id, workspace_json: $workspace_json,
                created_at: $now, updated_at: $now
            })
            """,
            tx=tx,
            uid=uid,
            project=store.settings.project,
            id=experiment_id,
            name=name,
            description=description,
            theme=theme,
            status=status,
            hypothesis=hypothesis,
            motivation=motivation,
            observations=observations,
            conclusion=conclusion,
            limitations=limitations,
            next_steps=next_steps,
            config_json=canonical_json(resolved),
            config_hash=config_hash,
            overrides_json=canonical_json(overrides),
            model_card_json=canonical_json(model),
            profiles_json=canonical_json(profile_refs),
            workspace_id=workspace_id,
            workspace_json=canonical_json(workspace) if workspace else None,
            **{k: v for k, v in materialized.items()},
            now=created,
        )
        if parents:
            rows = store.write(
                """
                UNWIND $parent_ids AS parent_id
                MATCH (e:Experiment {uid: $uid})
                MATCH (p:Experiment {project: $project, id: parent_id})
                MERGE (e)-[:DERIVED_FROM]->(p)
                RETURN count(DISTINCT p.uid) AS matched
                """,
                tx=tx,
                parent_ids=parents,
                uid=uid,
                project=store.settings.project,
            )
            matched = rows[0]["matched"] if rows else 0
            if matched != len(parents):
                raise ValueError(
                    f"Missing parent reference for experiment {experiment_id}"
                )
        if profile_refs:
            rows = store.write(
                """
                UNWIND $uids AS profile_uid
                MATCH (e:Experiment {uid: $uid})
                MATCH (p:Profile {uid: profile_uid})
                MERGE (e)-[:BASED_ON]->(p)
                RETURN count(DISTINCT p.uid) AS matched
                """,
                tx=tx,
                uids=[p["uid"] for p in profile_refs],
                uid=uid,
            )
            matched = rows[0]["matched"] if rows else 0
            if matched != len(profile_refs):
                raise ValueError(
                    f"Missing profile reference for experiment {experiment_id}"
                )
        artifacts.ingest_bytes(
            store,
            canonical_json(resolved).encode("utf-8"),
            fmt="json",
            owner_id=experiment_id,
            role="config",
            logical_path="config.json",
            tx=tx,
        )
    return get_experiment(store, experiment_id)


def get_experiment(store: Store, experiment_id: str) -> dict:
    props = _require_experiment(store, experiment_id)
    uid = _experiment_uid(store, experiment_id)
    result = _decode_experiment(props)
    result["parents"] = [
        row["id"]
        for row in store.read(
            """
            MATCH (e:Experiment {uid: $uid})-[:DERIVED_FROM]->(p:Experiment)
            RETURN p.id AS id ORDER BY p.id
            """,
            uid=uid,
        )
    ]
    result["children"] = [
        row["id"]
        for row in store.read(
            """
            MATCH (c:Experiment)-[:DERIVED_FROM]->(e:Experiment {uid: $uid})
            RETURN c.id AS id ORDER BY c.id
            """,
            uid=uid,
        )
    ]
    return result


def update_experiment(store: Store, experiment_id: str, fields: dict) -> dict:
    _require_experiment(store, experiment_id)
    clean = {k: v for k, v in fields.items() if v is not None}
    unknown = sorted(set(clean) - RESEARCH_FIELDS)
    if unknown:
        raise ValueError(f"Unsupported research fields: {unknown}")
    if clean:
        store.write(
            "MATCH (e:Experiment {uid: $uid}) SET e += $props, e.updated_at = $now",
            uid=_experiment_uid(store, experiment_id),
            props=clean,
            now=now(),
        )
    return get_experiment(store, experiment_id)


def search_experiments(
    store: Store,
    filters: dict | None = None,
    q: str | None = None,
    limit: int = 50,
) -> list[dict]:
    filters = filters or {}
    params: dict = {
        "project": store.settings.project,
        "limit": max(1, min(int(limit), 500)),
    }
    clauses = ["e.project = $project"]
    allowed = {
        "status",
        "theme",
        "model_name",
        "model_type",
        "quantization",
        "algorithm",
        "config_hash",
    }
    for key in allowed:
        value = filters.get(key)
        if value is not None:
            clauses.append(f"e.{key} = ${key}")
            params[key] = value
    if q:
        clauses.append(
            "(toLower(coalesce(e.id,'') + ' ' + coalesce(e.name,'') + ' ' + "
            "coalesce(e.description,'') + ' ' + coalesce(e.hypothesis,'')) CONTAINS toLower($q))"
        )
        params["q"] = q
    rows = store.read(
        "MATCH (e:Experiment) WHERE "
        + " AND ".join(clauses)
        + " RETURN properties(e) AS e ORDER BY e.updated_at DESC LIMIT $limit",
        **params,
    )
    return [_decode_experiment(row["e"]) for row in rows]


def get_lineage(store: Store, experiment_id: str, depth: int = 5) -> dict:
    _require_experiment(store, experiment_id)
    depth = max(1, min(int(depth), 10))
    uid = _experiment_uid(store, experiment_id)
    project = store.settings.project
    ancestors = [
        _experiment_summary(row["e"])
        for row in store.read(
            f"""
            MATCH (e:Experiment {{uid: $uid}})
                  -[:DERIVED_FROM*1..{depth}]->(a:Experiment {{project: $project}})
            RETURN DISTINCT properties(a) AS e ORDER BY e.id
            """,
            uid=uid,
            project=project,
        )
    ]
    descendants = [
        _experiment_summary(row["e"])
        for row in store.read(
            f"""
            MATCH (e:Experiment {{uid: $uid}})
                  <-[:DERIVED_FROM*1..{depth}]-(d:Experiment {{project: $project}})
            RETURN DISTINCT properties(d) AS e ORDER BY e.id
            """,
            uid=uid,
            project=project,
        )
    ]
    all_ids = {experiment_id} | {x["id"] for x in ancestors} | {x["id"] for x in descendants}
    edges = [
        {"child": row["child"], "parent": row["parent"]}
        for row in store.read(
            """
            MATCH (c:Experiment {project: $project})
                  -[:DERIVED_FROM]->(p:Experiment {project: $project})
            RETURN c.id AS child, p.id AS parent
            """,
            project=project,
        )
        if row["child"] in all_ids and row["parent"] in all_ids
    ]
    return {
        "id": experiment_id,
        "ancestors": ancestors,
        "descendants": descendants,
        "edges": edges,
    }


def get_subtree(store: Store, root_id: str, depth: int = 10) -> list[dict]:
    _require_experiment(store, root_id)
    depth = max(1, min(int(depth), 20))
    rows = store.read(
        f"""
        MATCH (root:Experiment {{uid: $uid}})
              <-[:DERIVED_FROM*0..{depth}]-(d:Experiment {{project: $project}})
        RETURN DISTINCT properties(d) AS e ORDER BY e.id
        """,
        uid=_experiment_uid(store, root_id),
        project=store.settings.project,
    )
    return [_experiment_summary(row["e"]) for row in rows]


def get_config_diff(store: Store, id_a: str, id_b: str) -> list[dict]:
    a = json.loads(_require_experiment(store, id_a)["config_json"])
    b = json.loads(_require_experiment(store, id_b)["config_json"])
    changes: list[dict] = []

    def walk(left, right, path: str) -> None:
        if isinstance(left, dict) and isinstance(right, dict):
            for key in sorted(set(left) | set(right)):
                child_path = f"{path}.{key}" if path else key
                if key not in left:
                    changes.append({"path": child_path, "change": "added", "b": right[key]})
                elif key not in right:
                    changes.append({"path": child_path, "change": "removed", "a": left[key]})
                else:
                    walk(left[key], right[key], child_path)
        elif left != right:
            changes.append({"path": path, "change": "changed", "a": left, "b": right})

    walk(a, b, "")
    return changes


def get_run_by_request_id(store: Store, request_id: str) -> dict | None:
    rows = store.read(
        """
        MATCH (r:Run {project: $project, request_id: $request_id})
        RETURN r.id AS id ORDER BY r.created_at LIMIT 1
        """,
        project=store.settings.project,
        request_id=request_id,
    )
    if not rows:
        return None
    return get_run(store, rows[0]["id"])


def create_run(
    store: Store,
    experiment_id: str,
    command: list | str | None = None,
    seed: int | str | None = None,
    status: str = "running",
    git_commit: str | None = None,
    hardware: dict | None = None,
    metadata: dict | None = None,
    started_at: str | None = None,
    finished_at: str | None = None,
    exit_code: int | None = None,
    run_id: str | None = None,
    request_id: str | None = None,
    source_digest: str | None = None,
    config_hash: str | None = None,
) -> dict:
    if status not in RUN_STATUSES:
        raise ValueError(f"status must be one of {sorted(RUN_STATUSES)}")
    _require_experiment(store, experiment_id)
    if request_id is not None:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id must be a non-empty string")
        existing = get_run_by_request_id(store, request_id)
        if existing is not None:
            if existing["experiment_id"] != experiment_id:
                raise ValueError(
                    f"request_id {request_id!r} already belongs to experiment "
                    f"{existing['experiment_id']!r}"
                )
            return existing
        if run_id is None:
            digest = hashlib.sha256(
                f"{store.settings.project}:{request_id}".encode("utf-8")
            ).hexdigest()
            run_id = "run_" + digest[:12]
    run_id = validate_id(run_id, "run id") if run_id else "run_" + uuid.uuid4().hex[:8]
    uid = _run_uid(store, run_id)
    existing_by_uid = store.read(
        "MATCH (r:Run {uid: $uid}) RETURN properties(r) AS r LIMIT 1", uid=uid
    )
    if existing_by_uid:
        if request_id and existing_by_uid[0]["r"].get("request_id") == request_id:
            return get_run(store, run_id)
        raise ValueError(f"Run already exists: {run_id}")
    started = started_at if started_at is not None else (
        None if status == "pending" else now()
    )
    try:
        with store.transaction() as tx:
            store.write(
                """
                CREATE (r:Run {
                    uid: $uid, project: $project, id: $id, experiment_id: $experiment_id,
                    command_json: $command_json, seed: $seed, status: $status,
                    assessment: 'unverified', assessment_history_json: '[]',
                    git_commit: $git_commit, hardware_json: $hardware_json,
                    metadata_json: $metadata_json, started_at: $started_at,
                    finished_at: $finished_at, exit_code: $exit_code,
                    request_id: $request_id, source_digest: $source_digest,
                    config_hash: $config_hash,
                    created_at: $now, updated_at: $now
                })
                """,
                tx=tx,
                uid=uid,
                project=store.settings.project,
                id=run_id,
                experiment_id=experiment_id,
                command_json=canonical_json(command or []),
                seed=seed,
                status=status,
                git_commit=git_commit,
                hardware_json=canonical_json(hardware or {}),
                metadata_json=canonical_json(metadata or {}),
                started_at=started,
                finished_at=finished_at,
                exit_code=exit_code,
                request_id=request_id,
                source_digest=source_digest,
                config_hash=config_hash,
                now=now(),
            )
            rows = store.write(
                """
                MATCH (e:Experiment {uid: $experiment_uid})
                MATCH (r:Run {uid: $run_uid})
                MERGE (e)-[:HAS_RUN]->(r)
                RETURN count(DISTINCT e.uid) AS matched_owner,
                       count(DISTINCT r.uid) AS matched_run
                """,
                tx=tx,
                experiment_uid=_experiment_uid(store, experiment_id),
                run_uid=uid,
            )
            matched = rows[0] if rows else {}
            if matched.get("matched_owner") != 1 or matched.get("matched_run") != 1:
                raise ValueError(
                    f"Cannot link run {run_id} to missing experiment {experiment_id}"
                )
    except Exception:
        if request_id:
            existing = get_run_by_request_id(store, request_id)
            if existing is not None and existing["experiment_id"] == experiment_id:
                return existing
        raise
    return get_run(store, run_id)


def update_run(
    store: Store,
    run_id: str,
    status: str | None = None,
    exit_code: int | None = None,
    finished_at: str | None = None,
    started_at: str | None = None,
    git_commit: str | None = None,
    hardware: dict | None = None,
    metadata: dict | None = None,
    command: list | str | None = None,
    source_digest: str | None = None,
    config_hash: str | None = None,
    source_origin: str | None = None,
    source_run_id: str | None = None,
    workspace_id: str | None = None,
    base_digest: str | None = None,
    executed_digest: str | None = None,
) -> dict:
    if status is not None and status not in RUN_STATUSES:
        raise ValueError(f"status must be one of {sorted(RUN_STATUSES)}")
    props: dict = {}
    if status is not None:
        props["status"] = status
    if exit_code is not None:
        props["exit_code"] = exit_code
    if finished_at is not None:
        props["finished_at"] = finished_at
    elif status in TERMINAL_RUN_STATUSES:
        props["finished_at"] = now()
    if started_at is not None:
        props["started_at"] = started_at
    if git_commit is not None:
        props["git_commit"] = git_commit
    if hardware is not None:
        props["hardware_json"] = canonical_json(hardware)
    if metadata is not None:
        props["metadata_json"] = canonical_json(metadata)
    if command is not None:
        props["command_json"] = canonical_json(command)
    if source_digest is not None:
        props["source_digest"] = source_digest
    if config_hash is not None:
        props["config_hash"] = config_hash
    if source_origin is not None:
        props["source_origin"] = source_origin
    if source_run_id is not None:
        props["source_run_id"] = source_run_id
    if workspace_id is not None:
        props["workspace_id"] = workspace_id
    if base_digest is not None:
        props["base_digest"] = base_digest
    if executed_digest is not None:
        props["executed_digest"] = executed_digest
    uid = _run_uid(store, run_id)
    token = uuid.uuid4().hex
    with store.driver.session() as session:
        tx = session.begin_transaction()
        try:
            row = tx.run(
                """
                MATCH (r:Run {uid: $uid})
                SET r._mutation_lock = $token
                RETURN properties(r) AS r
                """,
                uid=uid,
                token=token,
            ).single()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            current_status = row["r"].get("status")
            if props:
                if current_status in TERMINAL_RUN_STATUSES:
                    raise ValueError(
                        f"Run {run_id} is {current_status} and its execution fields are frozen"
                    )
                tx.run(
                    """
                    MATCH (r:Run {uid: $uid})
                    SET r += $props, r.updated_at = $now
                    REMOVE r._mutation_lock
                    """,
                    uid=uid,
                    props=props,
                    now=now(),
                )
            else:
                tx.run(
                    "MATCH (r:Run {uid: $uid}) REMOVE r._mutation_lock",
                    uid=uid,
                )
            tx.commit()
        except Exception:
            tx.rollback()
            raise
    return get_run(store, run_id)


def update_assessment(
    store: Store, run_id: str, assessment: str, reason: str | None = None
) -> dict:
    if assessment not in ASSESSMENTS:
        raise ValueError(f"assessment must be one of {sorted(ASSESSMENTS)}")
    current = _require_run(store, run_id)
    previous = current.get("assessment", "unverified")
    try:
        history = json.loads(current.get("assessment_history_json") or "[]")
    except json.JSONDecodeError:
        history = []
    if previous != assessment or reason:
        history.append(
            {
                "timestamp": now(),
                "previous": previous,
                "current": assessment,
                "reason": reason,
            }
        )
    store.write(
        """
        MATCH (r:Run {uid: $uid})
        SET r.assessment = $assessment,
            r.assessment_history_json = $history,
            r.updated_at = $now
        """,
        uid=_run_uid(store, run_id),
        assessment=assessment,
        history=canonical_json(history),
        now=now(),
    )
    return get_run(store, run_id)


def get_run(store: Store, run_id: str) -> dict:
    props = _require_run(store, run_id)
    result = _decode_run(props)
    rows = store.read(
        """
        MATCH (r:Run {uid: $uid})-[:HAS_RESULT]->(s:Result)
        RETURN properties(s) AS s ORDER BY s.created_at
        """,
        uid=_run_uid(store, run_id),
    )
    result["results"] = [_decode_result(row["s"]) for row in rows]
    result["artifacts"] = artifacts.list_artifacts(store, run_id)
    return result


def list_runs(store: Store, experiment_id: str) -> list[dict]:
    _require_experiment(store, experiment_id)
    rows = store.read(
        """
        MATCH (e:Experiment {uid: $uid})-[:HAS_RUN]->(r:Run)
        RETURN properties(r) AS r ORDER BY r.created_at
        """,
        uid=_experiment_uid(store, experiment_id),
    )
    return [_decode_run(row["r"]) for row in rows]


def _validate_metrics_payload(value) -> None:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            raise ValueError("metrics must not contain non-finite values")
        return
    if isinstance(value, dict):
        for nested in value.values():
            _validate_metrics_payload(nested)
        return
    if isinstance(value, list):
        for nested in value:
            _validate_metrics_payload(nested)


def add_result(
    store: Store,
    run_id: str,
    metrics: dict,
    dataset: str | None = None,
    split: str | None = None,
    game: str | None = None,
    measurement_id: str | None = None,
    episode: int | str | None = None,
) -> dict:
    if not isinstance(metrics, dict) or not metrics:
        raise ValueError("metrics must be a non-empty mapping")
    _validate_metrics_payload(metrics)
    if measurement_id is not None:
        if not isinstance(measurement_id, str) or not measurement_id.strip():
            raise ValueError("measurement_id must be a non-empty string")
    _require_run(store, run_id)
    if measurement_id is not None:
        digest = hashlib.sha256(
            f"{run_id}:{measurement_id}".encode("utf-8")
        ).hexdigest()
        result_id = "res_" + digest[:12]
        uid = _uid(store, result_id)
        existing = store.read(
            "MATCH (s:Result {uid: $uid}) RETURN properties(s) AS s LIMIT 1", uid=uid
        )
        if existing:
            existing_props = existing[0]["s"]
            expected_payload = canonical_json(metrics)
            same = (
                existing_props.get("metrics_json") == expected_payload
                and existing_props.get("dataset") == dataset
                and existing_props.get("split") == split
                and existing_props.get("game") == game
                and existing_props.get("episode") == episode
                and existing_props.get("measurement_id") == measurement_id
            )
            if not same:
                raise ValueError(
                    f"Conflicting payload for measurement {measurement_id!r} on run {run_id}"
                )
            return _decode_result(existing_props)
        metric_props = {}
        for key, value in metrics.items():
            if isinstance(value, (bool, int, float, str)):
                metric_props[safe_metric_key(key)] = value
        store.write(
            """
            MATCH (r:Run {uid: $run_uid})
            MERGE (s:Result {uid: $uid})
            SET s.project = $project, s.id = $id, s.run_id = $run_id,
                s.dataset = $dataset, s.split = $split, s.game = $game,
                s.episode = $episode, s.measurement_id = $measurement_id,
                s.metrics_json = $metrics_json,
                s.created_at = coalesce(s.created_at, $now)
            SET s += $metric_props
            MERGE (r)-[:HAS_RESULT]->(s)
            """,
            run_uid=_run_uid(store, run_id),
            uid=uid,
            project=store.settings.project,
            id=result_id,
            run_id=run_id,
            dataset=dataset,
            split=split,
            game=game,
            episode=episode,
            measurement_id=measurement_id,
            metrics_json=canonical_json(metrics),
            metric_props=metric_props,
            now=now(),
        )
        rows = store.read(
            "MATCH (s:Result {uid: $uid}) RETURN properties(s) AS s LIMIT 1", uid=uid
        )
        return _decode_result(rows[0]["s"])
    result_id = "res_" + uuid.uuid4().hex[:8]
    metric_props = {}
    for key, value in metrics.items():
        if isinstance(value, (bool, int, float, str)):
            metric_props[safe_metric_key(key)] = value
    uid = _uid(store, result_id)
    store.write(
        """
        MATCH (r:Run {uid: $run_uid})
        CREATE (s:Result {
            uid: $uid, project: $project, id: $id, run_id: $run_id,
            dataset: $dataset, split: $split, game: $game, episode: $episode,
            metrics_json: $metrics_json, created_at: $now
        })
        SET s += $metric_props
        CREATE (r)-[:HAS_RESULT]->(s)
        """,
        run_uid=_run_uid(store, run_id),
        uid=uid,
        project=store.settings.project,
        id=result_id,
        run_id=run_id,
        dataset=dataset,
        split=split,
        game=game,
        episode=episode,
        metrics_json=canonical_json(metrics),
        metric_props=metric_props,
        now=now(),
    )
    rows = store.read(
        "MATCH (s:Result {uid: $uid}) RETURN properties(s) AS s LIMIT 1", uid=uid
    )
    return _decode_result(rows[0]["s"])


def get_results(
    store: Store, experiment_id: str, include_descendants: bool = False
) -> list[dict]:
    _require_experiment(store, experiment_id)
    uid = _experiment_uid(store, experiment_id)
    project = store.settings.project
    if include_descendants:
        match = (
            "MATCH (root:Experiment {uid: $uid})<-[:DERIVED_FROM*0..20]-"
            "(e:Experiment {project: $project})"
        )
    else:
        match = "MATCH (e:Experiment {uid: $uid})"
    rows = store.read(
        match
        + """
        MATCH (e)-[:HAS_RUN]->(r:Run)-[:HAS_RESULT]->(s:Result)
        RETURN e.id AS experiment_id, r.id AS run_id, r.status AS run_status,
               r.assessment AS assessment, properties(s) AS s
        ORDER BY e.id, r.created_at, s.created_at
        """,
        uid=uid,
        project=project,
    )
    result = []
    for row in rows:
        item = _decode_result(row["s"])
        item["experiment_id"] = row["experiment_id"]
        item["run_id"] = row["run_id"]
        item["run_status"] = row["run_status"]
        item["assessment"] = row["assessment"]
        result.append(item)
    return result
