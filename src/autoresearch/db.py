import hashlib
import json
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from neo4j import GraphDatabase

from .config import Settings

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def safe_metric_key(name: str) -> str:
    return "metric_" + re.sub(r"[^A-Za-z0-9_]", "_", str(name).lower())


def validate_id(value: str, field: str = "id") -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ValueError(f"Invalid {field}: {value!r}. Use letters, digits, '.', '_' or '-'.")
    return value


def _uid(project: str, item_id: str) -> str:
    return f"{project}:{item_id}"


def deep_merge(base: dict, override: dict) -> dict:
    result = json.loads(json.dumps(base, default=str))
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = json.loads(json.dumps(value, default=str))
    return result


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.driver = GraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_user, settings.neo4j_password),
            notifications_min_severity="OFF",
        )

    def close(self) -> None:
        self.driver.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def read(self, cypher: str, *, tx=None, **params: Any) -> list[dict]:
        if tx is not None:
            return [record.data() for record in tx.run(cypher, **params)]
        with self.driver.session() as session:
            return [record.data() for record in session.run(cypher, **params)]

    def write(self, cypher: str, *, tx=None, **params: Any) -> list[dict]:
        return self.read(cypher, tx=tx, **params)

    @contextmanager
    def transaction(self):
        with self.driver.session() as session:
            tx = session.begin_transaction()
            try:
                yield tx
                tx.commit()
            except Exception:
                tx.rollback()
                raise

    def init_schema(self) -> None:
        constraints = []
        for label in ("Experiment", "Profile", "Run", "Result", "Artifact"):
            constraints.append(
                f"CREATE CONSTRAINT {label.lower()}_uid IF NOT EXISTS "
                f"FOR (n:{label}) REQUIRE n.uid IS UNIQUE"
            )
        constraints.extend(
            [
                "CREATE INDEX experiment_project IF NOT EXISTS "
                "FOR (n:Experiment) ON (n.project)",
                "CREATE INDEX run_project IF NOT EXISTS FOR (n:Run) ON (n.project)",
                "CREATE INDEX run_request IF NOT EXISTS FOR (n:Run) ON (n.request_id)",
            ]
        )
        for query in constraints:
            last_error = None
            for attempt in range(6):
                try:
                    with self.driver.session() as session:
                        session.run(query).consume()
                    last_error = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    time.sleep(0.1 * (attempt + 1))
            if last_error is not None:
                raise last_error
