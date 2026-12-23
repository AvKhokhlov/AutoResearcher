import csv
import hashlib
import json
import math
import struct
import tempfile
from pathlib import Path

from ..experiments_tracker import artifacts
from ..db import Store, canonical_json, now

IMPORT_VERSION = "1"


def _make_crc32c_table():
    table = []
    polynomial = 0x82F63B78
    for index in range(256):
        crc = index
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ polynomial
            else:
                crc >>= 1
        table.append(crc & 0xFFFFFFFF)
    return table


_CRC32C_TABLE = _make_crc32c_table()


def crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc = _CRC32C_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def _masked_crc(data: bytes) -> int:
    crc = crc32c(data)
    return (((crc >> 15) | (crc << 17)) + 0xA282EAD8) & 0xFFFFFFFF


def _read_varint(buffer: bytes, offset: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if offset >= len(buffer):
            raise ValueError("truncated varint")
        byte = buffer[offset]
        offset += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, offset
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def _decode_fields(buffer: bytes):
    offset = 0
    fields = {}
    while offset < len(buffer):
        key, offset = _read_varint(buffer, offset)
        field_number = key >> 3
        wire_type = key & 0x7
        if wire_type == 0:
            value, offset = _read_varint(buffer, offset)
        elif wire_type == 1:
            value = struct.unpack_from("<d", buffer, offset)[0]
            offset += 8
        elif wire_type == 2:
            length, offset = _read_varint(buffer, offset)
            value = buffer[offset : offset + length]
            offset += length
        elif wire_type == 5:
            value = struct.unpack_from("<f", buffer, offset)[0]
            offset += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")
        fields.setdefault(field_number, []).append((wire_type, value))
    return fields


def _first(fields, number, default=None):
    values = fields.get(number)
    if not values:
        return default
    return values[0][1]


def _all(fields, number):
    return [value for _, value in fields.get(number, [])]


def _parse_tensor_shape(tensor_fields) -> list[int]:
    shape_bytes = _first(tensor_fields, 2)
    if not shape_bytes:
        return []
    shape_fields = _decode_fields(shape_bytes)
    dims = []
    for _, dim_bytes in shape_fields.get(2, []):
        if not isinstance(dim_bytes, bytes):
            continue
        dim_fields = _decode_fields(dim_bytes)
        size = _first(dim_fields, 1, 0)
        dims.append(int(size))
    return dims


def _decode_tensor(tensor_bytes: bytes) -> dict:
    fields = _decode_fields(tensor_bytes)
    dtype = _first(fields, 1, 0)
    shape = _parse_tensor_shape(fields)
    num_elements = 1
    for dim in shape:
        num_elements *= max(0, int(dim))
    if shape and num_elements != 1:
        return {
            "value": None,
            "shape": shape,
            "dtype": dtype,
            "reason": f"non-scalar tensor shape {shape}",
        }
    content = _first(fields, 4)
    if content:
        if dtype == 1 and len(content) >= 4:
            value = struct.unpack_from("<f", content, 0)[0]
        elif dtype == 2 and len(content) >= 8:
            value = struct.unpack_from("<d", content, 0)[0]
        elif dtype == 3 and len(content) >= 4:
            value = struct.unpack_from("<i", content, 0)[0]
        elif dtype == 9 and len(content) >= 8:
            value = struct.unpack_from("<q", content, 0)[0]
        elif dtype == 19 and len(content) >= 2:
            value = struct.unpack_from("<e", content, 0)[0]
        elif dtype == 17 and len(content) >= 8:
            value = struct.unpack_from("<Q", content, 0)[0]
        elif dtype == 16 and len(content) >= 4:
            value = struct.unpack_from("<I", content, 0)[0]
        else:
            value = None
        if value is not None:
            return {"value": float(value), "shape": shape, "dtype": dtype, "reason": None}

    def repeated_numeric(number, fmt, size):
        values = []
        for wire_type, value in fields.get(number, []):
            if wire_type == 2 and isinstance(value, bytes):
                for offset in range(0, len(value) - size + 1, size):
                    values.append(struct.unpack_from(fmt, value, offset)[0])
            else:
                values.append(value)
        return values

    for number, fmt, size in (
        (6, "<f", 4),
        (7, "<d", 8),
        (8, "<i", 4),
        (11, "<q", 8),
        (12, "<B", 1),
        (16, "<I", 4),
        (17, "<Q", 8),
    ):
        values = repeated_numeric(number, fmt, size)
        if len(values) > 1:
            return {
                "value": None,
                "shape": shape or [len(values)],
                "dtype": dtype,
                "reason": f"non-scalar tensor with {len(values)} values",
            }
        if values:
            return {"value": float(values[0]), "shape": shape, "dtype": dtype, "reason": None}
    return {"value": None, "shape": shape, "dtype": dtype, "reason": "unsupported tensor value"}


def _decode_tensor_scalar(tensor_bytes: bytes):
    return _decode_tensor(tensor_bytes).get("value")


def _read_tfrecords(path: Path, corruption_errors: list | None = None):
    data = path.read_bytes()
    offset = 0
    record_index = 0
    while offset < len(data):
        if offset + 12 > len(data):
            if corruption_errors is not None:
                corruption_errors.append(
                    {
                        "file": str(path),
                        "offset": offset,
                        "record": record_index,
                        "error": "truncated TFRecord header",
                    }
                )
            return
        header = data[offset : offset + 8]
        length = struct.unpack_from("<Q", header, 0)[0]
        expected_length_crc = struct.unpack_from("<I", data, offset + 8)[0]
        actual_length_crc = _masked_crc(header)
        if expected_length_crc != actual_length_crc:
            if corruption_errors is not None:
                corruption_errors.append(
                    {
                        "file": str(path),
                        "offset": offset,
                        "record": record_index,
                        "error": "TFRecord length checksum mismatch",
                    }
                )
            return
        payload_start = offset + 12
        payload_end = payload_start + length
        if payload_end + 4 > len(data):
            if corruption_errors is not None:
                corruption_errors.append(
                    {
                        "file": str(path),
                        "offset": offset,
                        "record": record_index,
                        "error": "truncated TFRecord payload",
                    }
                )
            return
        payload = data[payload_start:payload_end]
        expected_data_crc = struct.unpack_from("<I", data, payload_end)[0]
        if expected_data_crc != _masked_crc(payload):
            if corruption_errors is not None:
                corruption_errors.append(
                    {
                        "file": str(path),
                        "offset": offset,
                        "record": record_index,
                        "error": "TFRecord payload checksum mismatch",
                    }
                )
            return
        offset = payload_end + 4
        record_index += 1
        yield payload


def parse_tensorboard_events_detailed(paths) -> dict:
    if isinstance(paths, (str, Path)):
        first = Path(paths).expanduser().resolve()
        if first.is_dir():
            paths = sorted(path for path in first.iterdir() if "tfevents" in path.name)
        else:
            paths = [first]
    else:
        path_list = []
        for item in paths:
            item_path = Path(item).expanduser().resolve()
            if item_path.is_dir():
                path_list.extend(
                    sorted(path for path in item_path.iterdir() if "tfevents" in path.name)
                )
            else:
                path_list.append(item_path)
        paths = path_list
    observations = []
    skipped = []
    corruption_errors = []
    sequence = 0
    for segment, path_value in enumerate(paths):
        path = Path(path_value).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"TensorBoard event file not found: {path}")
        for payload in _read_tfrecords(path, corruption_errors):
            event = _decode_fields(payload)
            wall_time = _first(event, 1)
            step = _first(event, 2, 0)
            summaries = _all(event, 5)
            for summary_bytes in summaries:
                summary = _decode_fields(summary_bytes)
                for value_bytes in _all(summary, 1):
                    value = _decode_fields(value_bytes)
                    tag = _first(value, 1)
                    if not isinstance(tag, str):
                        tag = (
                            tag.decode("utf-8", errors="replace")
                            if isinstance(tag, bytes)
                            else str(tag)
                        )
                    scalar = _first(value, 2)
                    if scalar is None:
                        tensor_bytes = _first(value, 8)
                        if tensor_bytes is None:
                            continue
                        tensor = _decode_tensor(tensor_bytes)
                        if tensor.get("reason"):
                            skipped.append(
                                {
                                    "tag": tag,
                                    "step": int(step),
                                    "wall_time": float(wall_time)
                                    if wall_time is not None
                                    else None,
                                    "shape": tensor.get("shape"),
                                    "dtype": tensor.get("dtype"),
                                    "reason": tensor["reason"],
                                    "file": path.name,
                                    "segment": segment,
                                }
                            )
                            continue
                        scalar = tensor.get("value")
                    if scalar is None or not math.isfinite(float(scalar)):
                        continue
                    observations.append(
                        {
                            "source": "tensorboard",
                            "tag": tag,
                            "step": int(step),
                            "wall_time": float(wall_time) if wall_time is not None else None,
                            "value": float(scalar),
                            "axis": "step",
                            "segment": segment,
                            "sequence": sequence,
                            "source_file": path.name,
                            "axis_extra_json": "{}",
                        }
                    )
                    sequence += 1
    return {
        "observations": observations,
        "skipped_tensors": skipped,
        "corruption_errors": corruption_errors,
    }


def parse_tensorboard_events(paths) -> list[dict]:
    return parse_tensorboard_events_detailed(paths)["observations"]


def _write_parquet(rows: list[dict], columns: list[str]) -> Path:
    import duckdb

    temp_dir = Path(tempfile.mkdtemp(prefix="autoresearch-import-"))
    csv_path = temp_dir / "rows.csv"
    parquet_path = temp_dir / "data.parquet"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({column: row.get(column) for column in columns})
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT * FROM read_csv_auto(?, header=true)) TO ? (FORMAT PARQUET)",
            [str(csv_path), str(parquet_path)],
        )
    finally:
        con.close()
    return parquet_path


def _publish_history(
    store: Store,
    owner_id: str,
    rows: list[dict],
    *,
    source: str,
    source_hash: str,
    metadata: dict | None = None,
) -> dict:
    columns = [
        "source",
        "run_id",
        "tag",
        "step",
        "wall_time",
        "value",
        "axis",
        "segment",
        "sequence",
        "source_file",
        "axis_extra_json",
        "import_version",
    ]
    normalized = []
    for row in rows:
        normalized.append(
            {
                "source": source,
                "run_id": row.get("run_id"),
                "tag": row.get("tag"),
                "step": row.get("step"),
                "wall_time": row.get("wall_time"),
                "value": row.get("value"),
                "axis": row.get("axis") or "step",
                "segment": row.get("segment"),
                "sequence": row.get("sequence"),
                "source_file": row.get("source_file"),
                "axis_extra_json": row.get("axis_extra_json") or "{}",
                "import_version": IMPORT_VERSION,
            }
        )
    parquet_path = _write_parquet(normalized, columns)
    try:
        data_artifact = artifacts.attach_artifact(
            store,
            owner_id,
            parquet_path,
            role="scalar_history",
            logical_path=f"imports/{source}_history.parquet",
        )
    finally:
        parquet_path.unlink(missing_ok=True)
        try:
            parquet_path.parent.rmdir()
        except OSError:
            pass
    tag_counts = {}
    tag_ranges = {}
    segments = set()
    for row in normalized:
        tag = row["tag"]
        tag_counts[tag] = tag_counts.get(tag, 0) + 1
        value = row["value"]
        lower, upper = tag_ranges.get(tag, (value, value))
        tag_ranges[tag] = (min(lower, value), max(upper, value))
        segments.add(row["segment"])
    summary = {
        "source": source,
        "owner_id": owner_id,
        "source_hash": source_hash,
        "import_version": IMPORT_VERSION,
        "row_count": len(normalized),
        "tag_counts": tag_counts,
        "tag_ranges": {
            tag: {"min": range_pair[0], "max": range_pair[1]}
            for tag, range_pair in tag_ranges.items()
        },
        "segments": sorted(segments),
        "artifact_sha256": data_artifact["sha256"],
        "artifact": data_artifact,
        "imported_at": now(),
        "metadata": metadata or {},
    }
    manifest_payload = {k: v for k, v in summary.items() if k != "imported_at"}
    manifest_bytes = canonical_json(manifest_payload).encode("utf-8")
    manifest_artifact = artifacts.ingest_bytes(
        store,
        manifest_bytes,
        fmt="json",
        owner_id=owner_id,
        role="import_manifest",
        logical_path=f"imports/{source}_manifest.json",
    )
    summary["manifest_sha256"] = manifest_artifact["sha256"]
    return summary


def import_tensorboard(
    store: Store, owner_id: str, event_paths, *, logical_prefix: str = "tensorboard"
) -> dict:
    if isinstance(event_paths, (str, Path)):
        first = Path(event_paths).expanduser().resolve()
        if first.is_dir():
            paths = sorted(path for path in first.iterdir() if "tfevents" in path.name)
        else:
            paths = [first]
    else:
        paths = []
        for item in event_paths:
            item_path = Path(item).expanduser().resolve()
            if item_path.is_dir():
                paths.extend(
                    sorted(path for path in item_path.iterdir() if "tfevents" in path.name)
                )
            else:
                paths.append(item_path)
    if not paths:
        raise ValueError("No TensorBoard event files provided")
    source_hash = hashlib.sha256()
    for path in paths:
        source_hash.update(path.name.encode("utf-8"))
        source_hash.update(path.read_bytes())
    source_hash_hex = source_hash.hexdigest()
    detailed = parse_tensorboard_events_detailed(paths)
    rows = detailed["observations"]
    for index, path in enumerate(paths):
        artifacts.attach_artifact(
            store,
            owner_id,
            path,
            role="tensorboard_event",
            logical_path=f"{logical_prefix}/{index}_{path.name}",
        )
    diagnostics = {
        "skipped_tensors": detailed["skipped_tensors"],
        "corruption_errors": detailed["corruption_errors"],
    }
    result = _publish_history(
        store,
        owner_id,
        rows,
        source="tensorboard",
        source_hash=source_hash_hex,
        metadata={"event_files": [str(path) for path in paths], **diagnostics},
    )
    result.update(diagnostics)
    result["excluded_tensors"] = detailed["skipped_tensors"]
    result["corrupted"] = bool(detailed["corruption_errors"])
    return result


def import_tensorboard_events(store: Store, owner_id: str, event_paths, **kwargs) -> dict:
    return import_tensorboard(store, owner_id, event_paths, **kwargs)


def _flatten_wandb_pages(pages, run_id=None, run_mapping=None):
    if isinstance(pages, (str, Path)):
        data = json.loads(Path(pages).expanduser().read_text(encoding="utf-8"))
        pages = data.get("pages", data) if isinstance(data, dict) else data
    if isinstance(pages, dict) and "runs" in pages:
        collected = []
        for run_item in pages.get("runs") or []:
            if not isinstance(run_item, dict):
                continue
            run_name = run_item.get("run_id") or run_item.get("id") or run_item.get("name")
            mapped = (
                run_mapping.get(run_name, run_name)
                if run_mapping and run_name is not None
                else run_name
            )
            history = (
                run_item.get("history") or run_item.get("pages") or run_item.get("events") or []
            )
            if isinstance(history, dict):
                history = history.get("pages") or [history]
            if isinstance(history, list):
                for page in history:
                    collected.append(
                        {
                            "run_id": mapped,
                            "history": page.get("history", page)
                            if isinstance(page, dict)
                            else page,
                        }
                    )
        pages = collected
    elif isinstance(pages, dict):
        pages = pages.get("pages") or pages.get("history") or []
    rows = []
    sequence = 0
    if not isinstance(pages, list):
        raise ValueError("W&B history pages must be a list or export path")
    for page_index, page in enumerate(pages):
        page_rows = page
        page_run = run_id
        if isinstance(page, dict):
            if "run_id" in page:
                page_run = (
                    run_mapping.get(page["run_id"], page["run_id"])
                    if run_mapping
                    else page["run_id"]
                )
            page_rows = (
                page.get("history")
                or page.get("rows")
                or page.get("events")
                or page.get("data")
                or []
            )
            page_segment = page.get("segment", 0)
        else:
            page_segment = 0
        for row in page_rows:
            if not isinstance(row, dict):
                continue
            row_run = page_run
            raw_run = row.get("run_id") or row.get("run")
            if raw_run is not None:
                row_run = run_mapping.get(raw_run, raw_run) if run_mapping else raw_run
            step = row.get("step", row.get("_step"))
            wall_time = row.get("wall_time", row.get("_timestamp", row.get("timestamp")))
            row_segment = row.get("segment", page_segment)
            extra_axes = {}
            tags = []
            for key, value in row.items():
                if key in {
                    "step",
                    "_step",
                    "wall_time",
                    "_timestamp",
                    "timestamp",
                    "run_id",
                    "run",
                    "_runtime",
                }:
                    continue
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    if isinstance(value, (str, bool)) or value is None:
                        continue
                    continue
                if not math.isfinite(float(value)):
                    continue
                tags.append((key, float(value)))
            for tag, value in tags:
                rows.append(
                    {
                        "run_id": row_run,
                        "tag": tag,
                        "step": int(step)
                        if isinstance(step, (int, float)) and not isinstance(step, bool)
                        else step,
                        "wall_time": float(wall_time)
                        if isinstance(wall_time, (int, float)) and not isinstance(wall_time, bool)
                        else None,
                        "value": value,
                        "axis": "step",
                        "segment": row_segment,
                        "sequence": sequence,
                        "source_file": "wandb",
                        "axis_extra_json": json.dumps(extra_axes, sort_keys=True),
                    }
                )
                sequence += 1
    rows.sort(
        key=lambda item: (
            str(item.get("run_id")),
            str(item.get("tag")),
            str(item.get("segment")),
            str(item.get("step")),
            str(item.get("value")),
            str(item.get("sequence")),
        )
    )
    for index, item in enumerate(rows):
        item["sequence"] = index
    return rows


def import_wandb_history(
    store: Store,
    owner_id: str,
    pages,
    *,
    run_mapping: dict | None = None,
    run_id: str | None = None,
    source_name: str = "wandb",
) -> dict:
    rows = _flatten_wandb_pages(pages, run_id=run_id, run_mapping=run_mapping)
    source_payload = pages if isinstance(pages, (str, Path)) else pages
    try:
        if isinstance(source_payload, (str, Path)):
            raw_source = Path(source_payload).expanduser().read_bytes()
        else:
            raw_source = canonical_json(source_payload).encode("utf-8")
    except Exception:
        raw_source = canonical_json(str(source_payload)).encode("utf-8")
    artifacts.ingest_bytes(
        store,
        raw_source,
        fmt="json",
        owner_id=owner_id,
        role="wandb_export",
        logical_path=f"imports/{source_name}_export.json",
    )
    source_hash = hashlib.sha256(canonical_json(rows).encode("utf-8")).hexdigest()
    return _publish_history(
        store,
        owner_id,
        rows,
        source="wandb",
        source_hash=source_hash,
        metadata={"run_mapping": run_mapping or {}, "run_id": run_id},
    )


def import_wandb(store: Store, owner_id: str, pages, **kwargs) -> dict:
    return import_wandb_history(store, owner_id, pages, **kwargs)


def load_history_table(store: Store, artifact_sha256: str) -> list[dict]:
    info = artifacts.query_parquet(
        store,
        artifact_sha256,
        "SELECT source, run_id, tag, step, wall_time, value, axis, segment, sequence, "
        "source_file, axis_extra_json, import_version FROM data ORDER BY tag, step, sequence",
        limit=1000,
    )
    return info["rows"]


def chart_history(store: Store, artifact_sha256: str, tag: str | None = None) -> dict:
    escaped = (tag or "").replace("'", "''")
    where = f" WHERE tag = '{escaped}'" if tag is not None else ""
    result = artifacts.query_parquet(
        store,
        artifact_sha256,
        "SELECT tag, run_id, step, value FROM data" + where + " ORDER BY tag, step, sequence",
        limit=1000,
    )
    series = {}
    for row in result["rows"]:
        series.setdefault(row["tag"], []).append(
            {"step": row["step"], "value": row["value"], "run_id": row["run_id"]}
        )
    return {"tag": tag, "series": series, "rows": result["rows"]}
