"""Dependency_Graph: the ordering of attack flow steps, apart from their arguments.

The graph holds only step ids, technique ids and ordering edges. It is built
from the graph the flow LLM returned:

- an edge (or node) that names an unknown step id rejects the whole graph
  (:class:`DependencyGraphError`, which the flow agent maps to its single
  repair pass);
- back edges of a cycle are removed from ``edges`` and recorded in
  ``removed_edges`` and ``cycles``; the LLM is not called again;
- every edge carries its origin: ``modeling_relationship``,
  ``reference_flow`` or ``agent_inferred``;
- nodes are sorted topologically, ties broken by ``step_id``.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.services.attack_flow.cycles import analyze_cycles

EdgeOrigin = Literal["modeling_relationship", "reference_flow", "agent_inferred"]


class DependencyGraphError(ValueError):
    """The LLM graph is structurally invalid (unknown or duplicate step id, bad shape).

    ``rejected_edges`` lists the offending edges as ``{"source", "target"}``
    dicts so the caller can record them in the Phase_Log.
    """

    def __init__(self, message: str, rejected_edges: Sequence[Mapping[str, str]] = ()) -> None:
        super().__init__(message)
        self.rejected_edges: list[dict[str, str]] = [dict(e) for e in rejected_edges]


class GraphNode(BaseModel):
    step_id: str
    technique_id: str
    technique_name: str | None = None  # filled from STIX by the caller
    tactic: str | None = None  # filled from STIX by the caller
    depends_on: list[str] = Field(default_factory=list)


class GraphEdge(BaseModel):
    source: str
    target: str
    origin: EdgeOrigin


class DependencyGraph(BaseModel):
    nodes: list[GraphNode] = Field(default_factory=list)  # topological order
    edges: list[GraphEdge] = Field(default_factory=list)
    removed_edges: list[GraphEdge] = Field(default_factory=list)  # back edges of a cycle
    cycles: list[list[str]] = Field(default_factory=list)  # cyclic components (step ids)


def _get(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def _relationship_pairs(modeling: Any) -> set[tuple[str, str]]:
    relationships = _get(modeling, "relationships") or []
    pairs: set[tuple[str, str]] = set()
    for rel in relationships:
        src, dst = _get(rel, "source"), _get(rel, "target")
        if isinstance(src, str) and isinstance(dst, str):
            pairs.add((src, dst))
    return pairs


def _reference_pairs(reference_flows: Iterable[Mapping[str, Any]] | None) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for flow in reference_flows or []:
        for edge in _get(flow, "edges") or []:
            src = _get(edge, "de") or _get(edge, "source")
            dst = _get(edge, "para") or _get(edge, "target")
            if isinstance(src, str) and isinstance(dst, str):
                pairs.add((src, dst))
    return pairs


def _parse_nodes(raw_nodes: Any, technique_set: frozenset[str]) -> dict[str, GraphNode]:
    if not isinstance(raw_nodes, list):
        raise DependencyGraphError("'nodes' must be a list")
    nodes: dict[str, GraphNode] = {}
    for entry in raw_nodes:
        if not isinstance(entry, Mapping):
            raise DependencyGraphError("each node must be an object")
        technique = entry.get("technique_id")
        step = entry.get("node_id") or entry.get("step_id") or technique
        if not isinstance(step, str) or not step.strip():
            raise DependencyGraphError("each node must carry a non-empty 'node_id'")
        step = step.strip()
        if not isinstance(technique, str) or not technique.strip():
            technique = step
        technique = technique.strip()
        if technique_set and technique not in technique_set:
            raise DependencyGraphError(f"technique {technique!r} is not in the technique set")
        if step in nodes:
            raise DependencyGraphError(f"duplicate node_id {step!r}")
        name, tactic = entry.get("technique_name"), entry.get("tactic")
        nodes[step] = GraphNode(
            step_id=step,
            technique_id=technique,
            technique_name=name if isinstance(name, str) else None,
            tactic=tactic if isinstance(tactic, str) else None,
        )
    return nodes


def _parse_edges(raw_edges: Any, nodes: Mapping[str, GraphNode]) -> list[tuple[str, str]]:
    if not isinstance(raw_edges, list):
        raise DependencyGraphError("'edges' must be a list")
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    unknown: list[dict[str, str]] = []
    for entry in raw_edges:
        if not isinstance(entry, Mapping):
            raise DependencyGraphError("each edge must be an object")
        src = entry.get("de") or entry.get("source") or entry.get("from")
        dst = entry.get("para") or entry.get("target") or entry.get("to")
        if not isinstance(src, str) or not isinstance(dst, str):
            raise DependencyGraphError("each edge must have string 'de'/'para'")
        src, dst = src.strip(), dst.strip()
        if src not in nodes or dst not in nodes:
            unknown.append({"source": src, "target": dst})
            continue
        if (src, dst) not in seen:
            seen.add((src, dst))
            pairs.append((src, dst))
    if unknown:
        raise DependencyGraphError(
            "edges reference an unknown step id: "
            + ", ".join(f"{e['source']!r}->{e['target']!r}" for e in unknown),
            unknown,
        )
    return pairs


def _origin(
    pair: tuple[str, str],
    nodes: Mapping[str, GraphNode],
    modeling_pairs: set[tuple[str, str]],
    reference_pairs: set[tuple[str, str]],
) -> EdgeOrigin:
    src, dst = pair
    # The pair may be named by step id or by technique id in modeling/references.
    candidates = {
        (src, dst),
        (nodes[src].technique_id, nodes[dst].technique_id),
        (src, nodes[dst].technique_id),
        (nodes[src].technique_id, dst),
    }
    if candidates & modeling_pairs:
        return "modeling_relationship"
    if candidates & reference_pairs:
        return "reference_flow"
    return "agent_inferred"


def _sorted_nodes(nodes: Mapping[str, GraphNode], edges: Sequence[GraphEdge]) -> list[GraphNode]:
    """Kahn's algorithm; the ready set is a min-heap so ties go to the smallest step id."""
    indegree = dict.fromkeys(nodes, 0)
    children: dict[str, list[str]] = {step: [] for step in nodes}
    for edge in edges:
        indegree[edge.target] += 1
        children[edge.source].append(edge.target)
    ready = [step for step, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    ordered: list[GraphNode] = []
    while ready:
        step = heapq.heappop(ready)
        ordered.append(nodes[step])
        for child in children[step]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, child)
    return ordered


def build_dependency_graph(
    llm_graph: Mapping[str, Any],
    modeling: Any,
    reference_flows: Iterable[Mapping[str, Any]] | None,
    technique_set: Iterable[str] | None,
) -> DependencyGraph:
    """Build the Dependency_Graph from the LLM ``{"nodes", "edges"}`` dict.

    Raises :class:`DependencyGraphError` for an unknown step id, a duplicate
    step id, a technique outside a non-empty ``technique_set`` or a bad shape.
    """
    allowed = frozenset(technique_set or ())
    nodes = _parse_nodes(llm_graph.get("nodes"), allowed)
    pairs = _parse_edges(llm_graph.get("edges", []), nodes)

    report = analyze_cycles(
        list(nodes),
        pairs,
        sorted(step for step in nodes if all(dst != step for _, dst in pairs)),
    )
    back = set(report.back_edges)

    modeling_pairs = _relationship_pairs(modeling)
    reference_pairs = _reference_pairs(reference_flows)

    def label(pair: tuple[str, str]) -> GraphEdge:
        return GraphEdge(
            source=pair[0],
            target=pair[1],
            origin=_origin(pair, nodes, modeling_pairs, reference_pairs),
        )

    edges = [label(p) for p in pairs if p not in back]
    removed = [label(p) for p in pairs if p in back]

    for edge in edges:
        nodes[edge.target].depends_on.append(edge.source)
    for node in nodes.values():
        node.depends_on = sorted(set(node.depends_on))

    return DependencyGraph(
        nodes=_sorted_nodes(nodes, edges),
        edges=edges,
        removed_edges=removed,
        cycles=report.components,
    )


def topological_order(graph: DependencyGraph) -> list[str]:
    """Step ids in topological order, ties broken by step id (self-computed, not trusted)."""
    nodes = {n.step_id: n for n in graph.nodes}
    edges = [e for e in graph.edges if e.source in nodes and e.target in nodes]
    return [n.step_id for n in _sorted_nodes(nodes, edges)]
