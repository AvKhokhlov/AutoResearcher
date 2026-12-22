import pytest

from autoresearch import service, stats
from autoresearch.config import Settings
from autoresearch.db import Store

pytestmark = pytest.mark.integration


def test_db_03_parent_child_direction_and_traversal(store):
    service.create_experiment(store, "db_parent_root", overrides={"prompt": "A"})
    service.create_experiment(
        store,
        "db_parent_child",
        parents=["db_parent_root"],
        overrides={"prompt": "B"},
    )
    upsert = store.read(
        """
        MATCH (c:Experiment {project: $project, id: 'db_parent_child'})
              -[r:DERIVED_FROM]->(p:Experiment {project: $project, id: 'db_parent_root'})
        RETURN count(r) AS forward
        """,
        project=store.settings.project,
    )
    reverse = store.read(
        """
        MATCH (p:Experiment {project: $project, id: 'db_parent_root'})
              -[r:DERIVED_FROM]->(c:Experiment {project: $project, id: 'db_parent_child'})
        RETURN count(r) AS reverse
        """,
        project=store.settings.project,
    )
    assert upsert == [{"forward": 1}]
    assert reverse == [{"reverse": 0}]
    parent_lineage = service.get_lineage(store, "db_parent_root")
    assert [item["id"] for item in parent_lineage["descendants"]] == [
        "db_parent_child"
    ]
    assert parent_lineage["ancestors"] == []
    child_lineage = service.get_lineage(store, "db_parent_child")
    assert [item["id"] for item in child_lineage["ancestors"]] == ["db_parent_root"]
    assert {item["id"] for item in service.get_subtree(store, "db_parent_root")} == {
        "db_parent_root",
        "db_parent_child",
    }
    assert service.get_experiment(store, "db_parent_root")["parents"] == []
    assert service.get_experiment(store, "db_parent_root")["children"] == [
        "db_parent_child"
    ]
    assert service.get_experiment(store, "db_parent_child")["children"] == []


def test_db_04_multiple_parents_and_diamond_graph(store):
    service.create_experiment(store, "db_root", overrides={"base": 1})
    service.create_experiment(
        store, "db_leaf_a", parents=["db_root"], overrides={"leaf_a": 2}
    )
    service.create_experiment(
        store, "db_leaf_b", parents=["db_root"], overrides={"leaf_b": 3}
    )
    service.create_experiment(
        store, "db_grandchild", parents=["db_leaf_a", "db_leaf_b"]
    )
    grandchild = service.get_experiment(store, "db_grandchild")
    assert grandchild["parents"] == ["db_leaf_a", "db_leaf_b"]
    assert grandchild["config"] == {"base": 1, "leaf_a": 2, "leaf_b": 3}
    lineage = service.get_lineage(store, "db_root", depth=5)
    assert {item["id"] for item in lineage["descendants"]} == {
        "db_leaf_a",
        "db_leaf_b",
        "db_grandchild",
    }
    assert len(lineage["descendants"]) == 3
    subtree = service.get_subtree(store, "db_root", depth=5)
    assert [item["id"] for item in subtree] == [
        "db_grandchild",
        "db_leaf_a",
        "db_leaf_b",
        "db_root",
    ]
    parent_edges = store.read(
        """
        MATCH (c:Experiment {project: $project, id: 'db_grandchild'})
              -[r:DERIVED_FROM]->(p:Experiment)
        RETURN collect(p.id) AS parents, count(r) AS count
        """,
        project=store.settings.project,
    )
    assert parent_edges[0]["count"] == 2
    assert set(parent_edges[0]["parents"]) == {"db_leaf_a", "db_leaf_b"}
    run = service.create_run(store, "db_grandchild")
    service.add_result(store, run["id"], {"score": 1500})
    service.update_run(store, run["id"], status="completed", exit_code=0)
    board = stats.leaderboard(store, root_id="db_root", metric="score")
    assert len(board) == 1
    assert board[0]["experiment_id"] == "db_grandchild"
    assert board[0]["count"] == 1
    assert board[0]["run_count"] == 1


def test_db_10_descendants_do_not_leak_across_branches_or_projects(store, db_settings):
    service.create_experiment(store, "db_branch_one")
    service.create_experiment(store, "db_child_one", parents=["db_branch_one"])
    service.create_experiment(store, "db_branch_two")
    service.create_experiment(store, "db_child_two", parents=["db_branch_two"])
    subtree = {item["id"] for item in service.get_subtree(store, "db_branch_one")}
    assert subtree == {"db_branch_one", "db_child_one"}
    lineage = service.get_lineage(store, "db_branch_one")
    assert {item["id"] for item in lineage["descendants"]} == {"db_child_one"}
    assert "db_branch_two" not in {item["id"] for item in lineage["descendants"]}
    assert "db_child_two" not in subtree

    other_settings = Settings(
        home=db_settings.home.parent / "other_home",
        project="test_" + db_settings.project[::-1] + "_other",
        neo4j_uri=db_settings.neo4j_uri,
        neo4j_user=db_settings.neo4j_user,
        neo4j_password=db_settings.neo4j_password,
    )
    other_settings.ensure_dirs()
    other_store = Store(other_settings)
    other_store.init_schema()
    try:
        service.create_experiment(other_store, "db_other_root")
        service.create_experiment(
            other_store, "db_other_child", parents=["db_other_root"]
        )
        assert {item["id"] for item in service.get_subtree(store, "db_branch_one")} == {
            "db_branch_one",
            "db_child_one",
        }
        assert service.get_experiment(store, "db_branch_one")["children"] == [
            "db_child_one"
        ]
        assert service.search_experiments(store)[0]["id"] in {
            "db_branch_one",
            "db_child_one",
            "db_branch_two",
            "db_child_two",
        }
    finally:
        other_store.write(
            "MATCH (n {project: $project}) DETACH DELETE n",
            project=other_settings.project,
        )
        other_store.close()
