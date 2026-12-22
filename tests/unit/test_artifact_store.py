import hashlib
import tarfile
from pathlib import Path

import pytest

from autoresearch import artifacts, service


def test_art_01_store_and_retrieve_bytes(store, tmp_path: Path):
    service.create_experiment(store, "art_base")
    source = tmp_path / "sample.bin"
    payload = bytes(range(256)) * 4
    source.write_bytes(payload)
    artifact = artifacts.attach_artifact(
        store, "art_base", source, role="sample", logical_path="data/sample.bin"
    )
    stored = Path(artifact["abs_path"])
    assert stored.read_bytes() == payload
    assert artifact["sha256"] == hashlib.sha256(payload).hexdigest()
    assert artifact["size_bytes"] == len(payload)
    listed = [
        item
        for item in artifacts.list_artifacts(store, "art_base")
        if item["role"] == "sample"
    ]
    assert len(listed) == 1
    assert listed[0]["logical_path"] == "data/sample.bin"
    assert listed[0]["sha256"] == artifact["sha256"]


def test_art_02_identical_content_dedup_preserves_references(store, tmp_path: Path):
    service.create_experiment(store, "art_dedup_a")
    service.create_experiment(store, "art_dedup_b")
    source = tmp_path / "shared.txt"
    payload = b"shared artifact bytes\n"
    source.write_bytes(payload)
    first = artifacts.attach_artifact(
        store, "art_dedup_a", source, role="input", logical_path="shared.txt"
    )
    second = artifacts.attach_artifact(
        store, "art_dedup_b", source, role="input", logical_path="shared.txt"
    )
    assert first["sha256"] == second["sha256"]
    assert Path(first["abs_path"]) == Path(second["abs_path"])
    assert Path(first["abs_path"]).read_bytes() == payload
    for owner in ("art_dedup_a", "art_dedup_b"):
        items = [
            item
            for item in artifacts.list_artifacts(store, owner)
            if item["role"] == "input"
        ]
        assert len(items) == 1
        assert Path(items[0]["abs_path"]).read_bytes() == payload
    nodes = store.read(
        """
        MATCH (a:Artifact {project: $project, sha256: $sha})
        OPTIONAL MATCH (o)-[r:HAS_ARTIFACT]->(a)
        RETURN count(DISTINCT a) AS artifacts, count(r) AS relationships
        """,
        project=store.settings.project,
        sha=first["sha256"],
    )
    assert nodes == [{"artifacts": 1, "relationships": 2}]


def test_art_03_same_filename_different_content_does_not_alias(store, tmp_path: Path):
    service.create_experiment(store, "art_same_name")
    first_dir = tmp_path / "one"
    second_dir = tmp_path / "two"
    first_dir.mkdir()
    second_dir.mkdir()
    first_file = first_dir / "report.txt"
    second_file = second_dir / "report.txt"
    first_file.write_bytes(b"first report")
    second_file.write_bytes(b"second report")
    first = artifacts.attach_artifact(
        store, "art_same_name", first_file, role="report", logical_path="report.txt"
    )
    second = artifacts.attach_artifact(
        store, "art_same_name", second_file, role="report", logical_path="report.txt"
    )
    assert first["sha256"] != second["sha256"]
    assert Path(first["abs_path"]).read_bytes() == b"first report"
    assert Path(second["abs_path"]).read_bytes() == b"second report"
    reports = {
        item["sha256"]: Path(item["abs_path"]).read_bytes()
        for item in artifacts.list_artifacts(store, "art_same_name")
        if item["role"] == "report"
    }
    assert reports == {
        first["sha256"]: b"first report",
        second["sha256"]: b"second report",
    }


def test_art_04_original_mutation_does_not_change_stored_artifact(store, tmp_path: Path):
    service.create_experiment(store, "art_immutable")
    tree = tmp_path / "code_tree"
    tree.mkdir()
    source = tree / "train.py"
    original = "print('original')\n"
    source.write_text(original, encoding="utf-8")
    artifact = artifacts.attach_artifact(
        store, "art_immutable", source, role="code", logical_path="train.py"
    )
    snapshot = artifacts.snapshot_code(store, "art_immutable", tree)
    snapshot_bytes = Path(snapshot["abs_path"]).read_bytes()
    source.write_text("print('mutated')\n", encoding="utf-8")
    assert Path(artifact["abs_path"]).read_text(encoding="utf-8") == original
    assert Path(snapshot["abs_path"]).read_bytes() == snapshot_bytes
    restore_dir = tmp_path / "restore"
    restore_dir.mkdir()
    with tarfile.open(snapshot["abs_path"], "r:gz") as tar:
        tar.extractall(restore_dir, filter="data")
    assert (restore_dir / "train.py").read_text(encoding="utf-8") == original


def test_art_05_missing_source_and_artifact_raise(store, tmp_path: Path):
    service.create_experiment(store, "art_missing")
    with pytest.raises(FileNotFoundError):
        artifacts.attach_artifact(
            store, "art_missing", tmp_path / "missing.bin", role="missing"
        )
    with pytest.raises(KeyError):
        artifacts.get_artifact_info(store, "0" * 64)
    assert [
        item
        for item in artifacts.list_artifacts(store, "art_missing")
        if item["role"] == "missing"
    ] == []


def test_art_06_corrupt_stored_content_is_detected(store, tmp_path: Path):
    service.create_experiment(store, "art_corrupt")
    source = tmp_path / "data.bin"
    source.write_bytes(b"original payload")
    artifact = artifacts.attach_artifact(store, "art_corrupt", source, role="data")
    stored = Path(artifact["abs_path"])
    stored.write_bytes(b"corrupted payload")
    with pytest.raises(RuntimeError, match="does not match"):
        artifacts.ingest_path(store, source)
    assert stored.read_bytes() == b"corrupted payload"


def test_art_08_failed_artifact_publish_leaves_no_reference(store, tmp_path: Path, monkeypatch):
    service.create_experiment(store, "art_failure")
    source = tmp_path / "broken.bin"
    payload = b"should not publish"
    source.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    before = len(artifacts.list_artifacts(store, "art_failure"))

    def fail_replace(src_path, dest_path):
        raise OSError("disk full")

    monkeypatch.setattr(artifacts.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        artifacts.attach_artifact(
            store, "art_failure", source, role="broken", logical_path="broken.bin"
        )
    assert not artifacts._artifact_path(store, sha).exists()
    assert not store.read(
        "MATCH (a:Artifact {project: $project, sha256: $sha}) RETURN a",
        project=store.settings.project,
        sha=sha,
    )
    assert len(artifacts.list_artifacts(store, "art_failure")) == before


def test_art_09_logical_path_and_symlink_targets_are_safely_handled(store, tmp_path: Path):
    service.create_experiment(store, "art_paths")
    source = tmp_path / "payload.txt"
    source.write_text("payload", encoding="utf-8")
    artifact = artifacts.attach_artifact(
        store,
        "art_paths",
        source,
        role="input",
        logical_path="../../outside.txt",
    )
    stored = Path(artifact["abs_path"]).resolve()
    assert store.settings.store_dir.resolve() in stored.parents
    assert not (tmp_path / "outside.txt").exists()
    assert source.read_text(encoding="utf-8") == "payload"

    tree = tmp_path / "tree"
    tree.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_VALUE", encoding="utf-8")
    (tree / "link.txt").symlink_to("../secret.txt")
    (tree / "safe.txt").write_text("safe", encoding="utf-8")
    snapshot = artifacts.snapshot_code(store, "art_paths", tree)
    with tarfile.open(snapshot["abs_path"], "r:gz") as tar:
        members = {member.name: member for member in tar.getmembers()}
        assert members["link.txt"].issym()
        assert members["link.txt"].linkname == "../secret.txt"
        assert members["link.txt"].isfile() is False
        for member in tar.getmembers():
            if member.isfile():
                data = tar.extractfile(member).read()
                assert b"TOP_SECRET_VALUE" not in data
