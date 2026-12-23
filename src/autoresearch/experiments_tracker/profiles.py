from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from ..db import Store, canonical_json, content_hash, now, validate_id


class ProfileDoc(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    type: Literal["model", "experiment"]


def _parse_profile(doc: ProfileDoc) -> tuple[str, str, dict]:
    data = doc.model_dump()
    profile_id = validate_id(data.pop("id"), "profile id")
    doc_type = data.pop("type")
    return profile_id, doc_type, data


def load_profiles(store: Store) -> list[dict]:
    settings = store.settings
    settings.ensure_dirs()
    files = sorted(
        list(settings.profiles_dir.rglob("*.yaml")) + list(settings.profiles_dir.rglob("*.yml"))
    )
    loaded = []
    for path in files:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        doc = ProfileDoc.model_validate(raw)
        profile_id, doc_type, config = _parse_profile(doc)
        canonical = {"id": profile_id, "type": doc_type, "config": config}
        doc_hash = content_hash(canonical)
        version = doc_hash[:12]
        uid = f"{settings.project}:profile:{profile_id}:{version}"
        store.write(
            """
            MERGE (p:Profile {uid: $uid})
            SET p.project = $project, p.id = $id, p.type = $type, p.version = $version,
                p.content_hash = $hash, p.config_json = $config_json, p.path = $path,
                p.created_at = coalesce(p.created_at, $now)
            """,
            uid=uid,
            project=settings.project,
            id=profile_id,
            type=doc_type,
            version=version,
            hash=doc_hash,
            config_json=canonical_json(config),
            path=str(path),
            now=now(),
        )
        loaded.append(
            {
                "id": profile_id,
                "type": doc_type,
                "version": version,
                "content_hash": doc_hash,
                "path": str(path),
                "config": config,
            }
        )
    return loaded


def _profile_dict(row: dict) -> dict:
    import json

    return {
        "id": row["id"],
        "type": row["type"],
        "version": row["version"],
        "content_hash": row["content_hash"],
        "path": row.get("path"),
        "config": json.loads(row["config_json"]),
    }


def list_profiles(store: Store) -> list[dict]:
    settings = store.settings
    rows = store.read(
        """
        MATCH (p:Profile {project: $project})
        RETURN properties(p) AS p
        ORDER BY p.created_at, p.version
        """,
        project=settings.project,
    )
    latest: dict[str, dict] = {}
    for row in rows:
        profile = _profile_dict(row["p"])
        latest[profile["id"]] = profile
    return sorted(latest.values(), key=lambda p: p["id"])


def get_profile(store: Store, profile_id: str, version: str | None = None) -> dict:
    settings = store.settings
    if version:
        rows = store.read(
            """
            MATCH (p:Profile {project: $project, id: $id, version: $version})
            RETURN properties(p) AS p LIMIT 1
            """,
            project=settings.project,
            id=profile_id,
            version=version,
        )
    else:
        rows = store.read(
            """
            MATCH (p:Profile {project: $project, id: $id})
            RETURN properties(p) AS p
            ORDER BY p.created_at DESC, p.version DESC LIMIT 1
            """,
            project=settings.project,
            id=profile_id,
        )
    if not rows:
        raise KeyError(f"Profile not found: {profile_id}" + (f"@{version}" if version else ""))
    return _profile_dict(rows[0]["p"])
