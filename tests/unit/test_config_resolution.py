import pytest
from pydantic import ValidationError

from autoresearch import profiles, service
from autoresearch.db import canonical_json, content_hash


def test_cfg_01_base_config_without_parent(store):
    overrides = {
        "prompt": "A",
        "model": {"name": "M", "quantization": "int4"},
        "inference": {"temperature": 0.3},
    }
    experiment = service.create_experiment(
        store, "cfg_base", overrides=overrides
    )
    expected = overrides
    assert experiment["config"] == expected
    assert experiment["config_hash"] == content_hash(expected)
    assert service.get_experiment(store, "cfg_base")["config"] == expected


def test_cfg_02_single_parent_child_override_preserves_unrelated(store):
    service.create_experiment(
        store,
        "cfg_parent",
        overrides={
            "prompt": "A",
            "model": {"name": "M", "quantization": "int4"},
            "inference": {"temperature": 0.3, "max_tokens": 64},
        },
    )
    child = service.create_experiment(
        store,
        "cfg_child",
        parents=["cfg_parent"],
        overrides={"prompt": "B"},
    )
    assert child["config"] == {
        "prompt": "B",
        "model": {"name": "M", "quantization": "int4"},
        "inference": {"temperature": 0.3, "max_tokens": 64},
    }
    assert service.get_experiment(store, "cfg_parent")["config"]["prompt"] == "A"


def test_cfg_03_multi_level_inheritance(store):
    service.create_experiment(
        store,
        "cfg_root",
        overrides={
            "prompt": "A",
            "inference": {"temperature": 0.7, "max_tokens": 64},
            "memory": {"size": 8},
        },
    )
    service.create_experiment(
        store,
        "cfg_mid",
        parents=["cfg_root"],
        overrides={"inference": {"temperature": 0.5}, "memory": {"size": 16}},
    )
    leaf = service.create_experiment(
        store,
        "cfg_leaf",
        parents=["cfg_mid"],
        overrides={"inference": {"max_tokens": 128}},
    )
    assert leaf["config"] == {
        "prompt": "A",
        "inference": {"temperature": 0.5, "max_tokens": 128},
        "memory": {"size": 16},
    }


def test_cfg_04_multiple_parents_independent_fields(store):
    service.create_experiment(
        store, "cfg_parent_a", overrides={"a": 1, "shared": {"x": 1}}
    )
    service.create_experiment(
        store, "cfg_parent_b", overrides={"b": 2, "shared": {"y": 2}}
    )
    child = service.create_experiment(
        store, "cfg_multi", parents=["cfg_parent_a", "cfg_parent_b"]
    )
    assert child["config"] == {"a": 1, "b": 2, "shared": {"x": 1, "y": 2}}


def test_cfg_05_multiple_parents_conflict_requires_override(store):
    service.create_experiment(
        store, "cfg_conflict_a", overrides={"temperature": 0.3}
    )
    service.create_experiment(
        store, "cfg_conflict_b", overrides={"temperature": 0.5}
    )
    with pytest.raises(ValueError, match="Inheritance conflict"):
        service.create_experiment(
            store,
            "cfg_conflict_child",
            parents=["cfg_conflict_a", "cfg_conflict_b"],
        )
    with pytest.raises(KeyError):
        service.get_experiment(store, "cfg_conflict_child")
    child = service.create_experiment(
        store,
        "cfg_conflict_resolved",
        parents=["cfg_conflict_a", "cfg_conflict_b"],
        overrides={"temperature": 0.4},
    )
    assert child["config"] == {"temperature": 0.4}


def test_cfg_06_repeated_resolution_is_stable(store):
    first = service.create_experiment(
        store,
        "cfg_stable_a",
        overrides={"a": 1, "nested": {"c": 2, "d": 3}},
    )
    second = service.create_experiment(
        store,
        "cfg_stable_b",
        overrides={"nested": {"d": 3, "c": 2}, "a": 1},
    )
    assert first["config"] == second["config"]
    assert first["config_hash"] == second["config_hash"]
    reread = service.get_experiment(store, "cfg_stable_a")
    assert reread["config_hash"] == first["config_hash"]
    assert canonical_json(reread["config"]) == canonical_json(first["config"])


def test_cfg_07_child_resolution_does_not_change_parent_or_sibling(store):
    parent = service.create_experiment(
        store, "cfg_p", overrides={"prompt": "A", "temperature": 0.7}
    )
    sibling = service.create_experiment(
        store, "cfg_s1", parents=["cfg_p"], overrides={"prompt": "B"}
    )
    parent_before = service.get_experiment(store, "cfg_p")
    sibling_before = service.get_experiment(store, "cfg_s1")
    assert parent_before["config"] == parent["config"]
    service.create_experiment(
        store, "cfg_s2", parents=["cfg_p"], overrides={"temperature": 0.2}
    )
    parent_after = service.get_experiment(store, "cfg_p")
    for field in (
        "config",
        "config_hash",
        "overrides",
        "model_card",
        "name",
        "hypothesis",
        "updated_at",
    ):
        assert parent_after[field] == parent_before[field]
    assert parent_after["children"] == ["cfg_s1", "cfg_s2"]
    assert service.get_experiment(store, "cfg_s1") == sibling_before
    assert sibling["config"]["prompt"] == "B"


def test_cfg_08_invalid_profile_and_identifier_validation(store, db_settings, profile_writer):
    with pytest.raises(ValueError):
        service.create_experiment(store, "bad id!")
    with pytest.raises(ValueError, match="overrides must be a mapping"):
        service.create_experiment(store, "cfg_bad_overrides", overrides=["not", "mapping"])
    profile_writer(
        db_settings,
        "models",
        "missing_required",
        {"type": "model", "model": {"name": "M"}},
    )
    with pytest.raises(ValidationError):
        profiles.load_profiles(store)
    for path in db_settings.profiles_dir.rglob("*.yaml"):
        path.unlink()
    profile_writer(
        db_settings,
        "models",
        "bad_type",
        {"id": "bad_type", "type": "unknown", "model": {"name": "M"}},
    )
    with pytest.raises(ValidationError):
        profiles.load_profiles(store)


def test_cfg_09_missing_parent_and_cycle_attempts_rejected(store):
    with pytest.raises(KeyError):
        service.create_experiment(
            store, "cfg_missing_parent_child", parents=["does_not_exist"]
        )
    with pytest.raises(KeyError):
        service.get_experiment(store, "cfg_missing_parent_child")
    service.create_experiment(store, "cfg_cycle_root")
    with pytest.raises(ValueError):
        service.create_experiment(store, "cfg_cycle_root", parents=["cfg_cycle_root"])
    with pytest.raises(KeyError):
        service.create_experiment(
            store, "cfg_self_parent", parents=["cfg_self_parent"]
        )


def test_cfg_10_nested_lists_nulls_and_falsy_overrides(store):
    service.create_experiment(
        store,
        "cfg_types_parent",
        overrides={
            "nested": {"a": 1, "b": 2},
            "items": [1, 2],
            "flag": True,
            "count": 5,
            "text": "x",
            "nullable": "value",
        },
    )
    child = service.create_experiment(
        store,
        "cfg_types_child",
        parents=["cfg_types_parent"],
        overrides={
            "nested": {"b": 3, "c": 4},
            "items": [3],
            "flag": False,
            "count": 0,
            "text": "",
            "nullable": None,
        },
    )
    assert child["config"] == {
        "nested": {"a": 1, "b": 3, "c": 4},
        "items": [3],
        "flag": False,
        "count": 0,
        "text": "",
        "nullable": None,
    }


def test_cfg_11_diamond_inheritance_resolution(store):
    service.create_experiment(
        store,
        "cfg_diamond_root",
        overrides={
            "resolution": 512,
            "memory": {"size": 8},
            "temperature": 0.7,
            "shared": "base",
        },
    )
    service.create_experiment(
        store,
        "cfg_diamond_left",
        parents=["cfg_diamond_root"],
        overrides={"resolution": 1024, "temperature": 0.3},
    )
    service.create_experiment(
        store,
        "cfg_diamond_right",
        parents=["cfg_diamond_root"],
        overrides={"memory": {"size": 32}, "temperature": 0.5},
    )
    with pytest.raises(ValueError, match="temperature"):
        service.create_experiment(
            store,
            "cfg_diamond_blocked",
            parents=["cfg_diamond_left", "cfg_diamond_right"],
        )
    first = service.create_experiment(
        store,
        "cfg_diamond",
        parents=["cfg_diamond_left", "cfg_diamond_right"],
        overrides={"temperature": 0.4},
    )
    second = service.create_experiment(
        store,
        "cfg_diamond_reversed",
        parents=["cfg_diamond_right", "cfg_diamond_left"],
        overrides={"temperature": 0.4},
    )
    expected = {
        "resolution": 1024,
        "memory": {"size": 32},
        "temperature": 0.4,
        "shared": "base",
    }
    assert first["config"] == expected
    assert second["config"] == expected
    assert first["config_hash"] == second["config_hash"]


def test_cfg_12_equivalent_configs_have_canonical_hash(store):
    first = service.create_experiment(
        store, "cfg_order_a", overrides={"z": 1, "a": {"y": 2, "x": 1}}
    )
    second = service.create_experiment(
        store, "cfg_order_b", overrides={"a": {"x": 1, "y": 2}, "z": 1}
    )
    assert first["config_hash"] == second["config_hash"]
    assert canonical_json(first["config"]) == '{"a":{"x":1,"y":2},"z":1}'
