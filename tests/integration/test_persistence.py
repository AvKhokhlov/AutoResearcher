import pytest

from autoresearch import artifacts, service
from autoresearch.config import Settings
from autoresearch.db import Store

pytestmark = pytest.mark.integration


def test_db_07_close_driver_and_reconnect_preserves_data(db_settings, tmp_path):
    first_store = Store(db_settings)
    first_store.init_schema()
    try:
        service.create_experiment(
            first_store,
            "db_persist",
            overrides={"prompt": "A"},
            name="Persisted",
        )
        run = service.create_run(first_store, "db_persist", seed=1, command=["toy"])
        service.add_result(first_store, run["id"], {"score": 4.5}, dataset="d")
        service.update_run(first_store, run["id"], status="completed", exit_code=0)
        source = tmp_path / "persist.txt"
        source.write_text("persist me", encoding="utf-8")
        artifact = artifacts.attach_artifact(
            first_store, run["id"], source, role="log", logical_path="persist.txt"
        )
    finally:
        first_store.close()

    second_store = Store(db_settings)
    second_store.init_schema()
    try:
        experiment = service.get_experiment(second_store, "db_persist")
        assert experiment["name"] == "Persisted"
        assert experiment["config"] == {"prompt": "A"}
        stored_run = service.get_run(second_store, run["id"])
        assert stored_run["status"] == "completed"
        assert stored_run["exit_code"] == 0
        assert len(stored_run["results"]) == 1
        assert stored_run["results"][0]["metrics"] == {"score": 4.5}
        logs = [
            item for item in stored_run["artifacts"] if item["role"] == "log"
        ]
        assert len(logs) == 1
        assert logs[0]["sha256"] == artifact["sha256"]
        assert logs[0]["abs_path"].endswith(artifact["sha256"])
    finally:
        second_store.close()


def test_db_11_unavailable_database_fails_explicitly(tmp_path):
    unavailable = Settings(
        home=tmp_path / "home",
        project="test_unavailable",
        neo4j_uri="bolt://127.0.0.1:1",
        neo4j_user="neo4j",
        neo4j_password="autoresearch",
    )
    unavailable.ensure_dirs()
    bad_store = Store(unavailable)
    try:
        with pytest.raises(Exception):
            bad_store.init_schema()
        with pytest.raises(Exception):
            service.create_experiment(bad_store, "should_fail")
    finally:
        bad_store.close()
