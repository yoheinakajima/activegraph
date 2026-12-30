"""HydraDBGraphStore — offline query-shape tests plus live conformance.

Offline tests inject a fake session that records Cypher and returns canned
rows. They do not need a HydraDB server or the ``neo4j`` package.

Live tests run :class:`GraphStoreConformance` against a real HydraDB only
when ``ACTIVEGRAPH_TEST_HYDRADB_URI`` is set. Optional companion env vars:
``ACTIVEGRAPH_TEST_HYDRADB_TOKEN`` (falls back to ``HYDRADB_TOKEN``) and
``ACTIVEGRAPH_TEST_HYDRADB_GRAPH`` (falls back to ``HYDRADB_GRAPH``, then
``default``).

To run locally against a container::

    docker run -d --rm -p 7687:7687 -p 8443:8443 ghcr.io/hydra-db/hydradb:latest
    ACTIVEGRAPH_TEST_HYDRADB_URI=bolt://127.0.0.1:7687 \\
      ACTIVEGRAPH_TEST_HYDRADB_TOKEN=local-development-token-32-bytes \\
      pytest tests/test_hydradb_store.py

Install the Bolt driver with ``pip install 'activegraph[hydradb]'``.
"""

from __future__ import annotations

import hashlib
import os
import sys
from typing import Any, Optional

import pytest

from activegraph.core.graph import Object, Relation
from activegraph.core.patch import Patch
from activegraph.errors import MissingOptionalDependency
from activegraph.store.graph_conformance import GraphStoreConformance
from activegraph.store.hydradb import HydraDBGraphStore, vertex_id


class _FakeSession:
    """Records ``run`` calls and returns canned rows keyed by query text."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.managed: list[str] = []
        self._answers: list[tuple[str, list[dict[str, Any]]]] = []

    def when(self, needle: str, rows: list[dict[str, Any]]) -> None:
        self._answers.append((needle, rows))

    def run(
        self, cypher: str, parameters: Optional[dict[str, Any]] = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        params = dict(parameters or {})
        params.update(kwargs)
        self.calls.append((cypher, params))
        for needle, rows in self._answers:
            if needle in cypher:
                return list(rows)
        return []

    def execute_write(self, *args: Any, **kwargs: Any) -> None:
        self.managed.append("execute_write")
        raise AssertionError("HydraDBGraphStore must not use managed transactions")

    def execute_read(self, *args: Any, **kwargs: Any) -> None:
        self.managed.append("execute_read")
        raise AssertionError("HydraDBGraphStore must not use managed transactions")

    def begin_transaction(self, *args: Any, **kwargs: Any) -> None:
        self.managed.append("begin_transaction")
        raise AssertionError("HydraDBGraphStore must not use managed transactions")

    def close(self) -> None:
        return None


def _store(session: Optional[_FakeSession] = None) -> tuple[HydraDBGraphStore, _FakeSession]:
    fake = session or _FakeSession()
    return HydraDBGraphStore(session=fake), fake


def _queries(session: _FakeSession) -> list[str]:
    return [cypher for cypher, _params in session.calls]


# ---- id hashing ----


def test_vertex_id_is_deterministic_and_kind_separated() -> None:
    node_a = vertex_id("node", "obj_1")
    assert node_a == vertex_id("node", "obj_1")
    assert node_a != vertex_id("relation", "obj_1")
    assert node_a != vertex_id("patch", "obj_1")
    assert node_a != vertex_id("node", "obj_2")
    assert 0 <= node_a <= 0x7FFF_FFFF_FFFF_FFFF

    digest = hashlib.sha256(b"node\0obj_1").digest()[:8]
    expected = int.from_bytes(digest, "big") & 0x7FFF_FFFF_FFFF_FFFF
    assert node_a == expected


def test_put_object_uses_hashed_integer_id_and_string_ag_id() -> None:
    store, session = _store()
    store.put_object(
        Object(id="obj_1", type="memo", data={"n": 1}, version=1, provenance={})
    )
    cypher, params = session.calls[-1]
    row = params["rows"][0]
    assert row["ag_id"] == "obj_1"
    assert row["id"] == vertex_id("node", "obj_1")
    assert isinstance(row["id"], int)
    assert "UNWIND $rows AS row MERGE (n {id: row.id})" in cypher


# ---- write shape ----


def test_put_object_uses_unwind_lone_node_write() -> None:
    store, session = _store()
    store.put_object(
        Object(
            id="obj_1",
            type="memo",
            data={"text": "hello"},
            version=1,
            provenance={"created_by": "test"},
        )
    )
    assert len(session.calls) == 1
    cypher, params = session.calls[0]
    assert cypher.startswith("UNWIND $rows AS row MERGE (n {id: row.id})")
    assert "SET n:AGNode, n:AGObject" in cypher
    assert "CREATE INDEX" not in cypher
    row = params["rows"][0]
    assert row["type"] == "memo"
    assert row["data"] == '{"text": "hello"}'
    assert row["provenance"] == '{"created_by": "test"}'


def test_put_patch_uses_unwind_lone_node_write() -> None:
    store, session = _store()
    store.put_patch(
        Patch(
            id="patch_1",
            target="obj_1",
            op="update",
            value={"text": "new"},
            expected_version=1,
            proposed_by="test",
        )
    )
    cypher, params = session.calls[0]
    assert "UNWIND $rows AS row MERGE (n {id: row.id})" in cypher
    assert "SET n:AGPatch" in cypher
    assert params["rows"][0]["ag_id"] == "patch_1"
    assert params["rows"][0]["id"] == vertex_id("patch", "patch_1")


def test_put_relation_merges_endpoints_then_merge_edge() -> None:
    store, session = _store()
    store.put_relation(
        Relation(
            id="rel_1",
            source="a",
            target="b",
            type="links",
            data={},
            provenance={},
        )
    )
    assert len(session.calls) == 2
    endpoint_cypher, endpoint_params = session.calls[0]
    edge_cypher, edge_params = session.calls[1]
    assert "UNWIND $rows AS row MERGE (n {id: row.id}) SET n:AGNode" in endpoint_cypher
    assert {row["ag_id"] for row in endpoint_params["rows"]} == {"a", "b"}
    assert "MERGE (s)-[r:AGRelation {id: row.rid}]->(t)" in edge_cypher
    assert "CREATE (s)-[r:AGRelation" not in edge_cypher
    edge = edge_params["rows"][0]
    assert edge["ag_id"] == "rel_1"
    assert edge["rid"] == vertex_id("relation", "rel_1")
    assert edge["source_id"] == vertex_id("node", "a")
    assert edge["target_id"] == vertex_id("node", "b")


def test_constructor_does_not_create_indexes() -> None:
    _store_obj, session = _store()
    assert session.calls == []
    assert all("CREATE INDEX" not in cypher for cypher in _queries(session))


def test_writes_do_not_use_managed_transactions() -> None:
    store, session = _store()
    store.put_object(
        Object(id="obj_1", type="memo", data={}, version=1, provenance={})
    )
    store.put_relation(
        Relation(id="rel_1", source="obj_1", target="obj_2", type="links", data={}, provenance={})
    )
    store.put_patch(
        Patch(
            id="patch_1",
            target="obj_1",
            op="update",
            value={},
            expected_version=1,
            proposed_by="test",
        )
    )
    store.clear()
    assert session.managed == []
    assert session.calls
    assert all(isinstance(call[0], str) for call in session.calls)


def test_clear_deletes_edges_then_nodes() -> None:
    store, session = _store()
    store.clear()
    queries = _queries(session)
    assert queries[0] == "MATCH (s:AGNode)-[r:AGRelation]->(t:AGNode) DELETE r"
    assert queries[1] == "MATCH (n:AGNode) DETACH DELETE n"
    assert queries[2] == "MATCH (p:AGPatch) DETACH DELETE p"


def test_get_object_matches_on_ag_id() -> None:
    session = _FakeSession()
    session.when(
        "WHERE o.ag_id = $ag_id",
        [
            {
                "ag_id": "obj_1",
                "type": "memo",
                "version": 2,
                "data": '{"text": "hello"}',
                "provenance": '{"created_by": "test"}',
            }
        ],
    )
    store, _ = _store(session)
    got = store.get_object("obj_1")
    assert got is not None
    assert got.id == "obj_1"
    assert got.version == 2
    assert got.data == {"text": "hello"}
    cypher, params = session.calls[0]
    assert "o.ag_id = $ag_id" in cypher
    assert params["ag_id"] == "obj_1"


def test_missing_neo4j_raises_optional_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(
        name: str,
        globals: Any = None,
        locals: Any = None,
        fromlist: Any = (),
        level: int = 0,
    ) -> Any:
        if name == "neo4j" or name.startswith("neo4j."):
            raise ImportError("neo4j is not installed")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.delitem(sys.modules, "neo4j", raising=False)
    with pytest.raises(MissingOptionalDependency) as caught:
        HydraDBGraphStore(uri="bolt://127.0.0.1:7687", token="test-token")
    assert caught.value.package == "neo4j"
    assert caught.value.extras == "hydradb"


def test_injected_session_does_not_require_token() -> None:
    store, session = _store()
    assert store.is_empty() is True
    assert session.calls


# ---- live conformance ----

HYDRA_URI = os.environ.get("ACTIVEGRAPH_TEST_HYDRADB_URI")
HYDRA_TOKEN = os.environ.get("ACTIVEGRAPH_TEST_HYDRADB_TOKEN") or os.environ.get(
    "HYDRADB_TOKEN"
)
HYDRA_GRAPH = (
    os.environ.get("ACTIVEGRAPH_TEST_HYDRADB_GRAPH")
    or os.environ.get("HYDRADB_GRAPH")
    or "default"
)


def _live_store() -> HydraDBGraphStore:
    token = HYDRA_TOKEN or "local-development-token-32-bytes"
    store = HydraDBGraphStore(uri=HYDRA_URI, token=token, graph=HYDRA_GRAPH)
    store.clear()
    return store


@pytest.mark.skipif(
    HYDRA_URI is None,
    reason="set ACTIVEGRAPH_TEST_HYDRADB_URI to run HydraDB tests",
)
class TestHydraDBGraphStoreConformance(GraphStoreConformance):
    __test__ = True

    def setup_method(self, method: Any) -> None:
        self._store: Optional[HydraDBGraphStore] = None

    def make_store(self) -> HydraDBGraphStore:
        self._store = _live_store()
        return self._store

    def cleanup(self) -> None:
        if self._store is not None:
            self._store.clear()
            self._store.close()
            self._store = None


@pytest.mark.skipif(
    HYDRA_URI is None,
    reason="set ACTIVEGRAPH_TEST_HYDRADB_URI to run HydraDB tests",
)
def test_graph_runs_on_hydradb_backend() -> None:
    from activegraph.core.graph import Graph

    store = _live_store()
    try:
        g = Graph(graph_store=store)
        a = g.add_object("memo", {"text": "first"})
        b = g.add_object("memo", {"text": "second"})
        g.add_relation(a.id, b.id, "links")
        g.patch_object(a.id, {"text": "edited"})

        reread = g.get_object(a.id)
        assert reread.data["text"] == "edited"
        assert reread.version == 2
        assert {o.id for o in g.all_objects()} == {a.id, b.id}
        assert len(g.all_relations()) == 1

        g.remove_object(a.id)
        assert g.get_object(a.id) is None
        assert g.all_relations() == []
    finally:
        store.clear()
        store.close()
