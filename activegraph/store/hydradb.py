"""HydraDB-backed GraphStore.

Stores the materialized graph projection (objects, relations, and patches)
in a HydraDB graph instead of process memory. This is a
:class:`~activegraph.core.graph_store.GraphStore`, not an
:class:`~activegraph.store.base.EventStore`: it holds the current-state
view, not the durable event log. The event log remains the source of truth;
this store is rebuilt by replaying it.

Connection
----------
HydraDB speaks Neo4j Bolt. ``database=`` is the graph id (default
``"default"``). Auth is any username plus the bearer token as the
password. Connection settings come from explicit arguments, then
``HYDRADB_URI`` / ``HYDRADB_TOKEN`` / ``HYDRADB_GRAPH``. Tests and hosts
that already hold a driver may pass ``session=`` or ``driver=``.

Entity modeling
---------------
The layout matches :class:`~activegraph.store.falkordb.FalkorDBGraphStore`:
objects and placeholders are nodes, relations are native edges of a
fixed ``AGRelation`` type, and patches are standalone nodes. ``data``,
``provenance``, and the patch document are JSON-encoded strings.

HydraDB vertex ``id`` values must be caller-supplied non-negative
integers. Active Graph ids are strings, so each entity stores its string
id in ``ag_id`` and derives the integer ``id`` as::

    int.from_bytes(sha256(kind + "\\0" + ag_id).digest()[:8], "big")
    & 0x7FFF_FFFF_FFFF_FFFF

``kind`` is ``"node"``, ``"relation"``, or ``"patch"`` so the same string
id on two entity kinds cannot collide. Lookups by string id match on
``ag_id``.

HydraDB rejects a lone ``CREATE`` / ``MERGE`` of a node. Edgeless nodes
are written with ``UNWIND $rows AS row MERGE (n {id: row.id}) SET ...``.
``MERGE`` matches on ``id`` only; labels and other properties are applied
in ``SET``. Edges ``MERGE`` their endpoints first, then
``MERGE (s)-[r:AGRelation {id: row.rid}]->(t)``. Writes use auto-commit
``session.run``; HydraDB has no Bolt transactions. Batches are at most
1024 rows. There are no schema indexes.

Placeholder semantics match FalkorDB: a relation may name an object that
does not exist yet, the endpoint is a bare ``:AGNode``, and
placeholder-ness is derived (``:AGNode`` without ``:AGObject``).
``remove_object`` demotes a still-referenced node; ``remove_relation``
garbage-collects orphaned placeholders.

Query hooks that FalkorDB pushes into Cypher stay on the
:class:`~activegraph.core.graph_store.GraphStore` defaults here. Those
defaults scan ``all_objects`` / ``all_relations`` in Python, which keeps
conformance with the in-memory store without relying on Cypher forms
outside HydraDB's subset (undirected patterns, ``relationships(p)``,
``WITH`` that is not pass-through).
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from activegraph.core.graph import Object, Relation
from activegraph.core.graph_store import GraphStore
from activegraph.core.patch import Patch

_KIND_NODE = "node"
_KIND_RELATION = "relation"
_KIND_PATCH = "patch"
_BATCH_LIMIT = 1024
_DEFAULT_URI = "bolt://127.0.0.1:7687"
_DEFAULT_GRAPH = "default"
_DEFAULT_USERNAME = "neo4j"
_ID_MASK = 0x7FFF_FFFF_FFFF_FFFF

_UNWIND_NODE = (
    "UNWIND $rows AS row MERGE (n {id: row.id}) "
    "SET n:AGNode, n.ag_id = row.ag_id"
)
_UNWIND_OBJECT = (
    "UNWIND $rows AS row MERGE (n {id: row.id}) "
    "SET n:AGNode, n:AGObject, n.ag_id = row.ag_id, "
    "n.type = row.type, n.version = row.version, "
    "n.data = row.data, n.provenance = row.provenance"
)
_UNWIND_PATCH = (
    "UNWIND $rows AS row MERGE (n {id: row.id}) "
    "SET n:AGPatch, n.ag_id = row.ag_id, n.doc = row.doc"
)
_UNWIND_EDGE = (
    "UNWIND $rows AS row "
    "MATCH (s:AGNode {id: row.source_id}), (t:AGNode {id: row.target_id}) "
    "MERGE (s)-[r:AGRelation {id: row.rid}]->(t) "
    "SET r.ag_id = row.ag_id, r.type = row.type, "
    "r.data = row.data, r.provenance = row.provenance"
)


def vertex_id(kind: str, ag_id: str) -> int:
    """Return the HydraDB integer id for ``kind`` + Active Graph string id."""
    digest = hashlib.sha256(f"{kind}\0{ag_id}".encode("utf-8")).digest()[:8]
    return int.from_bytes(digest, "big") & _ID_MASK


def _require_neo4j() -> Any:
    """Import the Neo4j Bolt driver or raise a guided error."""
    try:
        from neo4j import GraphDatabase
    except ImportError as e:  # pragma: no cover — exercised only without dep
        from activegraph.errors import MissingOptionalDependency

        raise MissingOptionalDependency(
            package="neo4j",
            feature="HydraDBGraphStore",
            extras="hydradb",
        ) from e
    return GraphDatabase


def _chunks(
    rows: list[dict[str, Any]], size: int = _BATCH_LIMIT
) -> Iterable[list[dict[str, Any]]]:
    for start in range(0, len(rows), size):
        yield rows[start : start + size]


def _record_to_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, Mapping):
        return dict(record)
    data = getattr(record, "data", None)
    if callable(data):
        mapped = data()
        if isinstance(mapped, Mapping):
            return dict(mapped)
    keys = getattr(record, "keys", None)
    if callable(keys):
        return {str(key): record[key] for key in keys()}
    raise TypeError(f"unsupported HydraDB result row type: {type(record)!r}")


def _as_int(value: Any) -> int:
    return int(value)


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


class HydraDBGraphStore(GraphStore):
    """A :class:`GraphStore` backed by a HydraDB graph over Bolt.

    Parameters
    ----------
    uri:
        Bolt URI. Defaults to ``HYDRADB_URI``, then
        ``"bolt://127.0.0.1:7687"``. Ignored when ``session`` or
        ``driver`` is supplied.
    token:
        Bearer token, sent as the Bolt password. Defaults to
        ``HYDRADB_TOKEN``. Required unless ``session`` or ``driver``
        is supplied.
    graph:
        HydraDB graph id, passed to the driver as ``database=``.
        Defaults to ``HYDRADB_GRAPH``, then ``"default"``.
    username:
        Bolt username. HydraDB accepts any username; the default is
        ``"neo4j"``.
    session:
        An existing session-like object exposing ``run``. The store
        does not own its lifecycle.
    driver:
        An existing driver-like object exposing ``session``. The store
        opens a session with ``database=graph`` and closes that session
        on :meth:`close`, but does not close the driver.

    Install the Bolt driver with ``pip install 'activegraph[hydradb]'``.
    """

    def __init__(
        self,
        uri: Optional[str] = None,
        token: Optional[str] = None,
        graph: Optional[str] = None,
        *,
        username: Optional[str] = None,
        session: Any = None,
        driver: Any = None,
    ) -> None:
        self._graph = graph or os.environ.get("HYDRADB_GRAPH") or _DEFAULT_GRAPH
        self._driver: Any = None
        self._session: Any = None
        self._owns_driver = False
        self._owns_session = False

        if session is not None:
            self._session = session
            return
        if driver is not None:
            self._driver = driver
            self._session = driver.session(database=self._graph)
            self._owns_session = True
            return

        resolved_uri = uri or os.environ.get("HYDRADB_URI") or _DEFAULT_URI
        resolved_token = token if token is not None else os.environ.get("HYDRADB_TOKEN")
        if not resolved_token:
            raise ValueError(
                "HydraDBGraphStore requires a bearer token via token= or HYDRADB_TOKEN"
            )
        resolved_username = username or _DEFAULT_USERNAME
        GraphDatabase = _require_neo4j()
        self._driver = GraphDatabase.driver(
            resolved_uri, auth=(resolved_username, resolved_token)
        )
        self._owns_driver = True
        self._session = self._driver.session(database=self._graph)
        self._owns_session = True

    def _run(
        self, cypher: str, params: Optional[Mapping[str, Any]] = None
    ) -> list[dict[str, Any]]:
        result = self._session.run(cypher, dict(params or {}))
        rows = [_record_to_dict(record) for record in result]
        consume = getattr(result, "consume", None)
        if callable(consume):
            consume()
        return rows

    def _unwind(self, cypher: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        for batch in _chunks(rows):
            self._run(cypher, {"rows": batch})

    def _lookup_node_id(self, ag_id: str) -> Optional[int]:
        rows = self._run(
            "MATCH (n:AGNode) WHERE n.ag_id = $ag_id RETURN n.id AS id",
            {"ag_id": ag_id},
        )
        if not rows:
            return None
        return _as_int(rows[0]["id"])

    def _node_is_object(self, node_id: int) -> bool:
        rows = self._run(
            "MATCH (n:AGObject {id: $id}) RETURN n.id AS id",
            {"id": node_id},
        )
        return bool(rows)

    def _relation_degree(self, node_id: int) -> int:
        outgoing = self._run(
            "MATCH (n {id: $id})-[r:AGRelation]->() RETURN count(*) AS c",
            {"id": node_id},
        )
        incoming = self._run(
            "MATCH ()-[r:AGRelation]->(n {id: $id}) RETURN count(*) AS c",
            {"id": node_id},
        )
        out_count = _as_int(outgoing[0]["c"]) if outgoing else 0
        in_count = _as_int(incoming[0]["c"]) if incoming else 0
        return out_count + in_count

    def _delete_if_orphan_placeholder(self, node_id: int) -> None:
        if self._node_is_object(node_id):
            return
        if self._relation_degree(node_id) != 0:
            return
        self._run(
            "MATCH (n:AGNode {id: $id}) DETACH DELETE n",
            {"id": node_id},
        )

    @staticmethod
    def _object_from_row(row: Mapping[str, Any]) -> Object:
        return Object(
            id=_as_str(row["ag_id"]),
            type=_as_str(row["type"]),
            data=json.loads(_as_str(row["data"])),
            version=_as_int(row["version"]),
            provenance=json.loads(_as_str(row["provenance"])),
        )

    @staticmethod
    def _relation_from_row(row: Mapping[str, Any]) -> Relation:
        return Relation(
            id=_as_str(row["ag_id"]),
            source=_as_str(row["source"]),
            target=_as_str(row["target"]),
            type=_as_str(row["type"]),
            data=json.loads(_as_str(row["data"])),
            provenance=json.loads(_as_str(row["provenance"])),
        )

    # ---- objects ----

    def put_object(self, obj: Object) -> None:
        self._unwind(
            _UNWIND_OBJECT,
            [
                {
                    "id": vertex_id(_KIND_NODE, obj.id),
                    "ag_id": obj.id,
                    "type": obj.type,
                    "version": obj.version,
                    "data": json.dumps(obj.data),
                    "provenance": json.dumps(obj.provenance),
                }
            ],
        )

    def get_object(self, object_id: str) -> Optional[Object]:
        rows = self._run(
            "MATCH (o:AGObject) WHERE o.ag_id = $ag_id "
            "RETURN o.ag_id AS ag_id, o.type AS type, o.version AS version, "
            "o.data AS data, o.provenance AS provenance",
            {"ag_id": object_id},
        )
        if not rows:
            return None
        return self._object_from_row(rows[0])

    def remove_object(self, object_id: str) -> None:
        node_id = vertex_id(_KIND_NODE, object_id)
        existing = self._run(
            "MATCH (o:AGObject {id: $id}) RETURN o.id AS id",
            {"id": node_id},
        )
        if not existing:
            # Fall back to ag_id in case a stored id was written by another
            # hasher; lookups by string id match on ag_id.
            found = self.get_object(object_id)
            if found is None:
                return
            looked_up = self._lookup_node_id(object_id)
            if looked_up is None:
                return
            node_id = looked_up
        self._run(
            "MATCH (o:AGObject {id: $id}) "
            "REMOVE o:AGObject "
            "SET o.type = null, o.version = null, o.data = null, "
            "o.provenance = null",
            {"id": node_id},
        )
        self._delete_if_orphan_placeholder(node_id)

    def all_objects(self) -> list[Object]:
        rows = self._run(
            "MATCH (o:AGObject) "
            "RETURN o.ag_id AS ag_id, o.type AS type, o.version AS version, "
            "o.data AS data, o.provenance AS provenance"
        )
        return [self._object_from_row(row) for row in rows]

    # ---- relations ----

    def put_relation(self, rel: Relation) -> None:
        source_id = vertex_id(_KIND_NODE, rel.source)
        target_id = vertex_id(_KIND_NODE, rel.target)
        self._unwind(
            _UNWIND_NODE,
            [
                {"id": source_id, "ag_id": rel.source},
                {"id": target_id, "ag_id": rel.target},
            ],
        )
        self._unwind(
            _UNWIND_EDGE,
            [
                {
                    "source_id": source_id,
                    "target_id": target_id,
                    "rid": vertex_id(_KIND_RELATION, rel.id),
                    "ag_id": rel.id,
                    "type": rel.type,
                    "data": json.dumps(rel.data),
                    "provenance": json.dumps(rel.provenance),
                }
            ],
        )

    def get_relation(self, relation_id: str) -> Optional[Relation]:
        rows = self._run(
            "MATCH (s:AGNode)-[r:AGRelation]->(t:AGNode) "
            "WHERE r.ag_id = $ag_id "
            "RETURN r.ag_id AS ag_id, s.ag_id AS source, t.ag_id AS target, "
            "r.type AS type, r.data AS data, r.provenance AS provenance",
            {"ag_id": relation_id},
        )
        if not rows:
            return None
        return self._relation_from_row(rows[0])

    def remove_relation(self, relation_id: str) -> None:
        rows = self._run(
            "MATCH (s:AGNode)-[r:AGRelation]->(t:AGNode) "
            "WHERE r.ag_id = $ag_id "
            "RETURN s.id AS source_id, t.id AS target_id, r.id AS rid",
            {"ag_id": relation_id},
        )
        if not rows:
            return
        source_id = _as_int(rows[0]["source_id"])
        target_id = _as_int(rows[0]["target_id"])
        rid = _as_int(rows[0]["rid"])
        self._run(
            "MATCH (s:AGNode)-[r:AGRelation {id: $rid}]->(t:AGNode) DELETE r",
            {"rid": rid},
        )
        self._delete_if_orphan_placeholder(source_id)
        if target_id != source_id:
            self._delete_if_orphan_placeholder(target_id)

    def all_relations(self) -> list[Relation]:
        rows = self._run(
            "MATCH (s:AGNode)-[r:AGRelation]->(t:AGNode) "
            "RETURN r.ag_id AS ag_id, s.ag_id AS source, t.ag_id AS target, "
            "r.type AS type, r.data AS data, r.provenance AS provenance"
        )
        return [self._relation_from_row(row) for row in rows]

    # ---- patches ----

    def put_patch(self, patch: Patch) -> None:
        self._unwind(
            _UNWIND_PATCH,
            [
                {
                    "id": vertex_id(_KIND_PATCH, patch.id),
                    "ag_id": patch.id,
                    "doc": json.dumps(patch.to_dict()),
                }
            ],
        )

    def get_patch(self, patch_id: str) -> Optional[Patch]:
        rows = self._run(
            "MATCH (p:AGPatch) WHERE p.ag_id = $ag_id RETURN p.doc AS doc",
            {"ag_id": patch_id},
        )
        if not rows:
            return None
        return Patch(**json.loads(_as_str(rows[0]["doc"])))

    def all_patches(self) -> list[Patch]:
        rows = self._run("MATCH (p:AGPatch) RETURN p.doc AS doc")
        return [Patch(**json.loads(_as_str(row["doc"]))) for row in rows]

    def remove_patch(self, patch_id: str) -> None:
        self._run(
            "MATCH (p:AGPatch {id: $id}) DELETE p",
            {"id": vertex_id(_KIND_PATCH, patch_id)},
        )

    # ---- lifecycle ----

    def is_empty(self) -> bool:
        """True when this graph holds no projection entities.

        One existence query per node label :meth:`clear` deletes:
        ``:AGNode`` (objects and leftover placeholders) or ``:AGPatch``.
        Relations are edges on ``:AGNode``, so they are covered without a
        second scan. A lone placeholder counts even though
        :meth:`all_objects` does not list it.
        """
        nodes = self._run("MATCH (n:AGNode) RETURN n.id AS id LIMIT 1")
        if nodes:
            return False
        patches = self._run("MATCH (p:AGPatch) RETURN p.id AS id LIMIT 1")
        return not patches

    def clear(self) -> None:
        # Delete AGRelation edges first, then AGNode and AGPatch nodes.
        # DETACH DELETE after MATCH is supported; undirected MATCH is not.
        self._run("MATCH (s:AGNode)-[r:AGRelation]->(t:AGNode) DELETE r")
        self._run("MATCH (n:AGNode) DETACH DELETE n")
        self._run("MATCH (p:AGPatch) DETACH DELETE p")

    def close(self) -> None:
        if self._owns_session and self._session is not None:
            close = getattr(self._session, "close", None)
            if callable(close):
                close()
            self._session = None
        if self._owns_driver and self._driver is not None:
            close = getattr(self._driver, "close", None)
            if callable(close):
                close()
            self._driver = None
