import struct

from autoresearch import dashboard_adapters


def _varint(value):
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _field_varint(number, value):
    return _varint(number << 3) + _varint(value)


def _field_bytes(number, payload):
    return _varint((number << 3) | 2) + _varint(len(payload)) + payload


def _field_double(number, value):
    return _varint((number << 3) | 1) + struct.pack("<d", value)


def _field_float(number, value):
    return _varint((number << 3) | 5) + struct.pack("<f", value)


def _summary_value_scalar(tag, value):
    return _field_bytes(1, tag.encode()) + _field_float(2, value)


def _summary_value_tensor(tag, value):
    tensor = _field_varint(1, 1) + _field_bytes(6, struct.pack("<f", value))
    return _field_bytes(1, tag.encode()) + _field_bytes(8, tensor)


def _event(step, wall, values):
    summary = b"".join(_field_bytes(1, value) for value in values)
    return _field_double(1, wall) + _field_varint(2, step) + _field_bytes(5, summary)


def _record(payload):
    header = struct.pack("<Q", len(payload))
    return (
        header
        + struct.pack("<I", dashboard_adapters._masked_crc(header))
        + payload
        + struct.pack("<I", dashboard_adapters._masked_crc(payload))
    )


def test_import_tensorboard_counts_segments_and_idempotency(tmp_path, store):
    from autoresearch import service

    service.create_experiment(store, "tb_exp")
    event_one = tmp_path / "events.out.tfevents.1"
    event_two = tmp_path / "events.out.tfevents.2"
    first_payload = b"".join(
        _record(_event(step, float(step), [_summary_value_scalar("loss", float(step))]))
        for step in range(1, 12)
    )
    tensor_payload = b"".join(
        _record(_event(step, float(step), [_summary_value_tensor("tensor_loss", float(step))]))
        for step in (1, 2)
    )
    event_one.write_bytes(first_payload + tensor_payload)
    event_two.write_bytes(
        b"".join(
            _record(_event(step, float(step), [_summary_value_scalar("loss", float(step))]))
            for step in (1, 2, 2)
        )
    )
    result_one = dashboard_adapters.import_tensorboard(
        store, "tb_exp", [event_one, event_two]
    )
    assert result_one["tag_counts"]["loss"] == 14
    assert result_one["tag_counts"]["tensor_loss"] == 2
    assert result_one["segments"] == [0, 1]
    result_two = dashboard_adapters.import_tensorboard(
        store, "tb_exp", [event_one, event_two]
    )
    assert result_two["artifact_sha256"] == result_one["artifact_sha256"]
    rows = dashboard_adapters.load_history_table(store, result_one["artifact_sha256"])
    loss_rows = [row for row in rows if row["tag"] == "loss"]
    assert len(loss_rows) == 14
    assert {row["segment"] for row in loss_rows} == {0, 1}
    assert len([row for row in loss_rows if row["segment"] == 1]) == 3


def test_import_wandb_paginated_sparse_history(tmp_path, store):
    from autoresearch import service

    service.create_experiment(store, "wandb_exp")
    pages = [
        {
            "history": [
                {"step": 1, "train/loss": 1.0},
                {"step": 2, "val/loss": 2.0},
                {"step": 3, "train/loss": 1.5},
            ]
        },
        {
            "history": [
                {"step": 4, "val/loss": 2.5},
                {"step": 5, "train/loss": 1.2},
            ]
        },
    ]
    result = dashboard_adapters.import_wandb_history(
        store, "wandb_exp", pages, run_id="run_a"
    )
    assert result["tag_counts"] == {"train/loss": 3, "val/loss": 2}
    rows = dashboard_adapters.load_history_table(store, result["artifact_sha256"])
    by_tag = {}
    for row in rows:
        by_tag.setdefault(row["tag"], []).append(row)
    assert [row["step"] for row in by_tag["train/loss"]] == [1, 3, 5]
    assert [row["step"] for row in by_tag["val/loss"]] == [2, 4]
    assert all(row["value"] is not None for row in rows)
    chart = dashboard_adapters.chart_history(
        store, result["artifact_sha256"], "train/loss"
    )
    assert len(chart["rows"]) == 3
    repeated = dashboard_adapters.import_wandb_history(
        store, "wandb_exp", pages, run_id="run_a"
    )
    assert repeated["artifact_sha256"] == result["artifact_sha256"]
