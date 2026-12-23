import importlib.util
import os
import sys
import uuid
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PACKAGE_ROOT = _REPO_ROOT / "src" / "autoresearch"
_SPEC = importlib.util.spec_from_file_location(
    "autoresearch",
    _PACKAGE_ROOT / "__init__.py",
    submodule_search_locations=[str(_PACKAGE_ROOT)],
)
_PACKAGE = importlib.util.module_from_spec(_SPEC)
sys.modules["autoresearch"] = _PACKAGE
_SPEC.loader.exec_module(_PACKAGE)

from autoresearch.config import Settings  # noqa: E402
from autoresearch.db import Store  # noqa: E402


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "integration: tests requiring a real Neo4j instance"
    )
    config.addinivalue_line(
        "markers", "e2e: end-to-end research workflow tests"
    )

NEO4J_URI = os.environ.get("AUTORESEARCH_TEST_NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.environ.get("AUTORESEARCH_TEST_NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.environ.get("AUTORESEARCH_TEST_NEO4J_PASSWORD", "autoresearch")


def make_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        home=tmp_path / "home",
        project="test_" + uuid.uuid4().hex[:12],
        neo4j_uri=NEO4J_URI,
        neo4j_user=NEO4J_USER,
        neo4j_password=NEO4J_PASSWORD,
    )
    settings.ensure_dirs()
    return settings


def cleanup_project(settings: Settings) -> None:
    if not settings.project.startswith("test_"):
        raise RuntimeError(
            f"Refusing to clean up non-test project: {settings.project!r}"
        )
    store = Store(settings)
    try:
        store.write(
            "MATCH (n {project: $project}) DETACH DELETE n",
            project=settings.project,
        )
    finally:
        store.close()


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture()
def db_settings(tmp_path: Path):
    settings = make_settings(tmp_path)
    yield settings
    cleanup_project(settings)


@pytest.fixture()
def store(db_settings: Settings):
    store = Store(db_settings)
    store.init_schema()
    try:
        yield store
    finally:
        store.close()


@pytest.fixture()
def profile_writer():
    def write(settings: Settings, kind: str, name: str, data: dict) -> None:
        path = settings.profiles_dir / kind / f"{name}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    return write


@pytest.fixture()
def dummy_experiment_script() -> Path:
    return Path(__file__).resolve().parent / "fixtures" / "dummy_experiment.py"
