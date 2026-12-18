"""Property 7: cycle removal gives a valid ordered graph.

**Validates: Requirements 5.4, 5.8**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.dependency_graph import build_dependency_graph, topological_order


@st.composite
def _llm_graphs(draw):
    ids = draw(st.lists(st.sampled_from(list("abcdefg")), min_size=1, max_size=6, unique=True))
    edges = draw(st.lists(st.tuples(st.sampled_from(ids), st.sampled_from(ids)), max_size=15))
    return {
        "nodes": [{"node_id": i, "technique_id": "T1"} for i in ids],
        "edges": [{"source": s, "target": t} for s, t in edges],
    }, ids, set(edges)


@settings(max_examples=10, deadline=None)
@given(data=_llm_graphs())
def test_cycle_removal_gives_valid_ordered_graph(data):
    llm_graph, ids, input_edges = data

    graph = build_dependency_graph(llm_graph, None, None, None)

    kept = [(e.source, e.target) for e in graph.edges]
    removed = [(e.source, e.target) for e in graph.removed_edges]

    # Edges plus removed edges equal the distinct input edges, with no overlap.
    assert len(kept) == len(set(kept))
    assert not (set(kept) & set(removed))
    assert set(kept) | set(removed) == input_edges

    # Order covers every node once, in step-id tie-break order, and respects every kept edge.
    order = topological_order(graph)
    assert sorted(order) == sorted(ids)
    assert order == [n.step_id for n in graph.nodes]
    position = {step: i for i, step in enumerate(order)}
    assert all(position[s] < position[t] for s, t in kept)

    # Tie-break: with no kept edges the order is the sorted step ids.
    if not kept:
        assert order == sorted(ids)
