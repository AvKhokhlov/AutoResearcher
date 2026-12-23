import fnmatch
import gzip
import hashlib
import mimetypes
import os
import shutil
import stat
import tarfile
import tempfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from ..db import Store, now

DEFAULT_EXCLUDES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
}


def _artifact_uid(project: str, sha256: str) -> str:
    return f"{project}:artifact:{sha256}"


def _artifact_path(store: Store, sha256: str) -> Path:
    return store.settings.store_dir / sha256[:2] / sha256


def _format_for(path: Path, fmt: str | None = None) -> str:
    if fmt:
        return fmt
    if path.name.endswith(".tar.gz"):
        return "tar.gz"
    return path.suffix.lstrip(".").lower() or "bin"


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _publish_staged(tmp_path: Path, dest: Path, sha256: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        actual_sha, actual_size = _file_digest(dest)
        if actual_sha != sha256:
            raise RuntimeError(
                f"Stored artifact {dest} does not match expected sha256 {sha256} "
                f"(found {actual_sha}, {actual_size} bytes); refusing to overwrite"
            )
        tmp_path.unlink()
        return
    os.replace(tmp_path, dest)


def _write_bytes_atomic(data: bytes, dest: Path, sha256: str | None = None) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = sha256 or hashlib.sha256(data).hexdigest()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f"ingest-{os.getpid()}-", dir=dest.parent, delete=False
        ) as staged:
            tmp_path = Path(staged.name)
            staged.write(data)
        _publish_staged(tmp_path, dest, digest)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


def _register(
    store: Store,
    sha256: str,
    size_bytes: int,
    fmt: str,
    original_path: str | None = None,
    *,
    tx=None,
) -> dict:
    settings = store.settings
    uid = _artifact_uid(settings.project, sha256)
    uri = f"store/{sha256[:2]}/{sha256}"
    rows = store.write(
        """
        MERGE (a:Artifact {uid: $uid})
        SET a.project = $project, a.sha256 = $sha256, a.size_bytes = $size,
            a.format = $format, a.uri = $uri,
            a.original_path = coalesce(a.original_path, $original_path),
            a.created_at = coalesce(a.created_at, $now)
        RETURN properties(a) AS a
        """,
        tx=tx,
        uid=uid,
        project=settings.project,
        sha256=sha256,
        size=size_bytes,
        format=fmt,
        uri=uri,
        original_path=original_path,
        now=now(),
    )
    return _artifact_dict(rows[0]["a"], store)


def _artifact_dict(props: dict, store: Store) -> dict:
    result = dict(props)
    if result.get("uri"):
        result["abs_path"] = str(store.settings.root / result["uri"])
    return result


def _find_owner(store: Store, owner_id: str, *, tx=None) -> tuple[str, str]:
    settings = store.settings
    for label in ("Experiment", "Run"):
        rows = store.read(
            f"MATCH (o:{label} {{project: $project, id: $id}}) RETURN o.uid AS uid LIMIT 1",
            tx=tx,
            project=settings.project,
            id=owner_id,
        )
        if rows:
            return label, rows[0]["uid"]
    raise KeyError(f"Experiment or Run not found: {owner_id}")


def _link_owner(
    store: Store,
    owner_id: str,
    sha256: str,
    role: str,
    logical_path: str | None = None,
    *,
    tx=None,
) -> None:
    settings = store.settings
    label, owner_uid = _find_owner(store, owner_id, tx=tx)
    artifact_uid = _artifact_uid(settings.project, sha256)
    resolved_path = logical_path if logical_path is not None else sha256
    store.write(
        f"""
        MATCH (o:{label} {{uid: $owner_uid}})
        MATCH (a:Artifact {{uid: $artifact_uid}})
        MERGE (o)-[r:HAS_ARTIFACT {{
            role: $role,
            logical_path: $resolved_path
        }}]->(a)
        """,
        tx=tx,
        owner_uid=owner_uid,
        artifact_uid=artifact_uid,
        role=role,
        resolved_path=resolved_path,
    )


def ingest_bytes(
    store: Store,
    data: bytes,
    fmt: str = "bin",
    owner_id: str | None = None,
    role: str | None = None,
    logical_path: str | None = None,
    original_path: str | None = None,
    *,
    tx=None,
) -> dict:
    sha256 = hashlib.sha256(data).hexdigest()
    _write_bytes_atomic(data, _artifact_path(store, sha256), sha256)
    artifact = _register(store, sha256, len(data), fmt, original_path, tx=tx)
    if owner_id:
        _link_owner(store, owner_id, sha256, role or "file", logical_path, tx=tx)
    return artifact


def ingest_path(
    store: Store,
    path: str | Path,
    owner_id: str | None = None,
    role: str | None = None,
    logical_path: str | None = None,
    fmt: str | None = None,
) -> dict:
    src = Path(path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Artifact file not found: {src}")
    store.settings.store_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f"ingest-{os.getpid()}-",
            dir=store.settings.store_dir,
            delete=False,
        ) as staged:
            tmp_path = Path(staged.name)
            with src.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
                    staged.write(chunk)
                    size += len(chunk)
        sha256 = digest.hexdigest()
        _publish_staged(tmp_path, _artifact_path(store, sha256), sha256)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
    fmt_val = fmt or _format_for(src)
    if not fmt_val or fmt_val == "bin":
        fmt_val = (mimetypes.guess_type(src.name)[0] or "bin").split("/")[-1]
    artifact = _register(store, sha256, size, fmt_val, str(src))
    if owner_id:
        _link_owner(store, owner_id, sha256, role or "file", logical_path or src.name)
    return artifact


def attach_artifact(
    store: Store,
    owner_id: str,
    path: str | Path,
    role: str = "file",
    logical_path: str | None = None,
) -> dict:
    return ingest_path(store, path, owner_id=owner_id, role=role, logical_path=logical_path)


def _snapshot_entry(rel: Path, entry_stat: os.stat_result) -> tarfile.TarInfo:
    info = tarfile.TarInfo(rel.as_posix())
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.pax_headers = {}
    if stat.S_ISLNK(entry_stat.st_mode):
        info.type = tarfile.SYMTYPE
        info.mode = 0o777
        info.size = 0
    elif stat.S_ISDIR(entry_stat.st_mode):
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        info.size = 0
        info.name = info.name.rstrip("/") + "/"
    else:
        info.type = tarfile.REGTYPE
        info.mode = 0o755 if entry_stat.st_mode & 0o111 else 0o644
        info.size = entry_stat.st_size
    return info


def snapshot_code(
    store: Store,
    owner_id: str,
    path: str | Path,
    exclude: list[str] | None = None,
) -> dict:
    src = Path(path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Code path not found: {src}")
    if src.is_file():
        return ingest_path(
            store, src, owner_id=owner_id, role="code", logical_path=src.name
        )
    exclude = exclude or []

    def skipped(rel: Path) -> bool:
        parts = rel.parts
        if any(
            part in DEFAULT_EXCLUDES or part.startswith(".env") for part in parts
        ):
            return True
        text = rel.as_posix()
        return any(fnmatch.fnmatch(text, pat) for pat in exclude)

    def add_entries(tar: tarfile.TarFile, directory: Path, rel_dir: Path) -> None:
        for entry in sorted(directory.iterdir(), key=lambda item: item.name):
            rel = rel_dir / entry.name
            if skipped(rel):
                continue
            entry_stat = entry.stat(follow_symlinks=False)
            info = _snapshot_entry(rel, entry_stat)
            if stat.S_ISLNK(entry_stat.st_mode):
                info.linkname = os.readlink(entry)
                tar.addfile(info)
            elif stat.S_ISDIR(entry_stat.st_mode):
                tar.addfile(info)
                add_entries(tar, entry, rel)
            else:
                with entry.open("rb") as handle:
                    tar.addfile(info, handle)

    tmp_fd, tmp_name = tempfile.mkstemp(prefix="autoresearch-code-", suffix=".tar.gz")
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        with tmp_path.open("wb") as output:
            with gzip.GzipFile(
                filename="", fileobj=output, mode="wb", mtime=0
            ) as compressed:
                with tarfile.open(
                    fileobj=compressed, mode="w", format=tarfile.GNU_FORMAT
                ) as tar:
                    add_entries(tar, src, Path())
        return ingest_path(
            store,
            tmp_path,
            owner_id=owner_id,
            role="code",
            logical_path="code.tar.gz",
            fmt="tar.gz",
        )
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def get_artifact_info(store: Store, sha256: str) -> dict:
    settings = store.settings
    uid = _artifact_uid(settings.project, sha256)
    rows = store.read(
        """
        MATCH (a:Artifact {uid: $uid})
        OPTIONAL MATCH (o)-[r:HAS_ARTIFACT]->(a)
        RETURN properties(a) AS a,
               collect(CASE WHEN o IS NULL THEN NULL ELSE {
                   owner_id: o.id, owner_kind: head(labels(o)),
                   role: r.role, logical_path: r.logical_path
               } END) AS owners
        """,
        uid=uid,
    )
    if not rows:
        raise KeyError(f"Artifact not found: {sha256}")
    artifact = _artifact_dict(rows[0]["a"], store)
    artifact["owners"] = [o for o in rows[0]["owners"] if o]
    return artifact


def list_artifacts(store: Store, owner_id: str) -> list[dict]:
    label, owner_uid = _find_owner(store, owner_id)
    rows = store.read(
        f"""
        MATCH (o:{label} {{uid: $owner_uid}})-[r:HAS_ARTIFACT]->(a:Artifact)
        RETURN properties(a) AS a, r.role AS role, r.logical_path AS logical_path
        ORDER BY a.created_at, r.logical_path, r.role
        """,
        owner_uid=owner_uid,
    )
    result = []
    for row in rows:
        item = _artifact_dict(row["a"], store)
        item["role"] = row["role"]
        item["logical_path"] = row["logical_path"]
        result.append(item)
    return result



def archive_manifest(store: Store, sha256: str) -> dict:
    info = get_artifact_info(store, sha256)
    path = Path(info["abs_path"])
    if not path.exists():
        raise FileNotFoundError(path)
    manifest = {}
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            name = member.name.rstrip("/")
            if not name or name == "." or member.isdir():
                continue
            if member.issym():
                manifest[name] = {"type": "symlink", "target": member.linkname}
            elif member.isfile():
                digest = hashlib.sha256()
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
                manifest[name] = {
                    "type": "file",
                    "size": member.size,
                    "sha256": digest.hexdigest(),
                }
    return manifest


def extract_archive(store: Store, sha256: str, destination: str | Path) -> dict:
    info = get_artifact_info(store, sha256)
    fmt = (info.get("format") or "").lower()
    if "tar" not in fmt:
        raise ValueError(f"Artifact is not a tar archive: {info.get('format')}")
    path = Path(info["abs_path"])
    if not path.exists():
        raise FileNotFoundError(path)
    dest = Path(destination).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    files = []
    with tarfile.open(path, "r:gz") as tar:
        for member in tar.getmembers():
            name = member.name.rstrip("/")
            if not name or name == ".":
                continue
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"Unsafe archive member path: {member.name!r}")
            target = dest / rel
            if dest != target.resolve() and dest not in target.resolve().parents:
                raise ValueError(f"Archive member escapes destination: {member.name!r}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if member.issym():
                link_name = member.linkname
                link_target = (target.parent / link_name).resolve()
                if Path(link_name).is_absolute() or (
                    dest != link_target and dest not in link_target.parents
                ):
                    raise ValueError(
                        f"Unsafe symlink target in archive: {member.name!r} -> {link_name!r}"
                    )
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(link_name, target)
                files.append(name)
            elif member.isfile():
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                with handle, target.open("wb") as output:
                    shutil.copyfileobj(handle, output)
                mode = member.mode & 0o777
                if mode:
                    os.chmod(target, mode)
                files.append(name)
    return {
        "sha256": sha256,
        "artifact": info,
        "destination": str(dest),
        "files": files,
    }


def verify_artifact(store: Store, sha256: str) -> dict:
    info = get_artifact_info(store, sha256)
    path = Path(info["abs_path"])
    if not path.is_file():
        raise FileNotFoundError(f"Stored artifact file not found: {path}")
    actual_sha, actual_size = _file_digest(path)
    if actual_sha != sha256:
        raise ValueError(
            f"Stored artifact {path} does not match recorded sha256 {sha256} "
            f"(found {actual_sha}, {actual_size} bytes)"
        )
    return info


def link_artifact(
    store: Store,
    owner_id: str,
    sha256: str,
    role: str = "file",
    logical_path: str | None = None,
) -> None:
    _link_owner(store, owner_id, sha256, role, logical_path)

def _jsonable(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    return str(value)


def query_parquet(store: Store, sha256: str, sql: str, limit: int = 100) -> dict:
    info = get_artifact_info(store, sha256)
    if "parquet" not in (info.get("format") or "").lower():
        raise ValueError(f"Artifact is not parquet: {info.get('format')}")
    path = Path(info["abs_path"])
    if not path.exists():
        raise FileNotFoundError(path)
    cleaned = sql.strip().rstrip(";").strip()
    if ";" in cleaned or not cleaned.lower().startswith(("select", "with")):
        raise ValueError("Only single read-only SELECT/WITH queries are allowed.")
    limit = max(1, min(int(limit), 1000))
    import duckdb

    con = duckdb.connect()
    try:
        con.from_parquet(str(path)).create_view("data")
        cursor = con.execute(cleaned)
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchmany(limit)
        payload = [
            {col: _jsonable(val) for col, val in zip(columns, row)}
            for row in rows
        ]
        return {
            "columns": columns,
            "rows": payload,
            "limit": limit,
            "artifact": info,
        }
    finally:
        con.close()
