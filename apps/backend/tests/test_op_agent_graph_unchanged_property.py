"""Property 9: operationalization does not change the graph.

**Validates: Requirements 5.7**

Runs ``AiOperationalizer.operationalize`` with a fake chat model, a fake command
source and a fake parser (no network, no database) and checks that the flow it
received is identical (deep copy comparison) afterwards, whatever the outcome.
"""

from __future__ import annotations

import copy
import json

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.agents.op_agent import AiOperationalizer
from app.services.flow.flow_view import FlowEdgeView, FlowNodeView, FlowView

_TECHNIQUES = ["T1059", "T1105", "T1082", "T1046"]


class _Reply:
    def __init__(self, content: str) -> None:
        self.content = content


class _FakeChat:
    """Replies according to ``mode``: valid JSON, garbage, or an error."""

    def __init__(self, mode: str) -> None:
        self._mode = mode

    def invoke(self, prompt: str) -> _Reply:
        if self._mode == "error":
            raise RuntimeError("fake llm failure")
        if self._mode == "garbage":
            return _Reply("not json")
        return _Reply(json.dumps([{"candidate": 1, "arguments": {}}]))


def _lookup(technique_id: str) -> list[dict]:
    if technique_id == "T1046":
        return []
    return [
        {
            "name": "test",
            "platform": "linux",
            "command": "echo hello",
            "command_ref": 1,
            "technique_id": technique_id,
        }
    ]


def _parser(command: str) -> dict:
    return {"destinations": []}


@st.composite
def _flows(draw):
    size = draw(st.integers(min_value=0, max_value=5))
    nodes = [
        FlowNodeView(
            node_id=f"s{i}",
            technique_id=draw(st.sampled_from(_TECHNIQUES)),
            technique_name=f"name {i}",
            tactic="execution",
        )
        for i in range(size)
    ]
    edges = [
        FlowEdgeView(source=f"s{i}", target=f"s{i + 1}")
        for i in range(size - 1)
        if draw(st.booleans())
    ]
    return FlowView(
        campaign_id="c1", name="c1", curated=False, can_advance=True, nodes=nodes, edges=edges
    )


@settings(max_examples=10, deadline=None)
@given(flow=_flows(), mode=st.sampled_from(["valid", "garbage", "error", "none"]))
def test_operationalize_leaves_flow_unchanged(flow: FlowView, mode: str) -> None:
    before = copy.deepcopy(flow)
    agent = AiOperationalizer(
        chat=None if mode == "none" else _FakeChat(mode),
        atomic_lookup=_lookup,
        parser=_parser,
    )
    try:
        agent.operationalize("c1", flow)
    except Exception:  # noqa: BLE001 -- failures must not change the graph either
        pass
    assert flow == before
    assert flow.model_dump() == before.model_dump()
