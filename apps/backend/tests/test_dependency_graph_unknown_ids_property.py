"""Property 8: unknown step ids are rejected by the Dependency_Graph builder.

**Validates: Requirements 5.5, 5.6**
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.dependency_graph import DependencyGraphError, build_dependency_graph

_step_id = st.text(alphabet="abcdefgh", min_size=1, max_size=4)


@settings(max_examples=10, deadline=None)
@given(
    known=st.sets(_step_id, min_size=1, max_size=5),
    unknown=_step_id,
    unknown_is_source=st.booleans(),
    data=st.data(),
)
def test_edge_with_unknown_step_id_is_rejected(known, unknown, unknown_is_source, data):
    known = sorted(known)
    unknown_id = f"zz_{unknown}"  # never collides with the known ids
    other = data.draw(st.sampled_from(known))
    source, target = (unknown_id, other) if unknown_is_source else (other, unknown_id)
    graph = {
        "nodes": [{"node_id": s, "technique_id": "T1059"} for s in known],
        "edges": [{"source": source, "target": target}],
    }

    with pytest.raises(DependencyGraphError) as excinfo:
        build_dependency_graph(graph, None, None, None)

    assert {"source": source, "target": target} in excinfo.value.rejected_edges
    assert unknown_id in str(excinfo.value)
