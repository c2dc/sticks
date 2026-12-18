"""Property 10: Operationalizer steps are independent.

**Validates: Requirements 6.3, 6.4, 6.7**

Uses a fake chat model (no network, no database).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.agents.op_agent import AiOperationalizer
from app.services.flow.flow_view import FlowEdgeView, FlowNodeView, FlowView


def _technique(index: int) -> str:
    return f"T{1000 + index}"


def _name(index: int) -> str:
    return f"zqname{index:02d}zq"


class _FakeChat:
    """Answers per step; records prompts; one step may fail or answer invalidly."""

    def __init__(self, failing: int | None, mode: str) -> None:
        self.failing = failing
        self.mode = mode
        self.prompts: list[str] = []

    def invoke(self, prompt: str) -> SimpleNamespace:
        self.prompts.append(prompt)
        index = next(i for i in range(20) if f"Step: {_technique(i)} " in prompt)
        if index == self.failing:
            if self.mode == "raise":
                raise RuntimeError("llm down")
            return SimpleNamespace(content="not json at all")
        return SimpleNamespace(
            content=json.dumps([{"candidate": 1, "arguments": {"arg": f"value{index}"}}])
        )


def _lookup(technique_id: str) -> list[dict]:
    index = int(technique_id[1:]) - 1000
    return [
        {
            "command_ref": index + 1,
            "name": "sh",
            "platform": "linux",
            "command": f"echo step{index} #{{arg}}",
            "input_arguments": {"arg": {"description": "x", "type": "string", "default": None}},
        }
    ]


def _flow(count: int, edges: list[tuple[int, int]]) -> FlowView:
    return FlowView(
        campaign_id="camp",
        name="camp",
        curated=False,
        can_advance=True,
        nodes=[
            FlowNodeView(
                node_id=f"s{i}",
                technique_id=_technique(i),
                technique_name=_name(i),
                tactic="execution",
            )
            for i in range(count)
        ],
        edges=[FlowEdgeView(source=f"s{a}", target=f"s{b}") for a, b in edges],
    )


def _run(flow: FlowView, failing: int | None, mode: str):
    chat = _FakeChat(failing, mode)
    result = AiOperationalizer(
        chat=chat, atomic_lookup=_lookup, parser=lambda command: {}
    ).operationalize("camp", flow)
    commands: dict[str, list[str]] = {}
    if result.abilities is not None:
        for ability in result.abilities.abilities:
            commands[ability.technique_id] = [e.command for e in ability.executors]
    return chat, commands


@st.composite
def _scenarios(draw):
    count = draw(st.integers(min_value=2, max_value=5))
    pairs = [(a, b) for a in range(count) for b in range(a + 1, count)]
    edges = draw(st.lists(st.sampled_from(pairs), unique=True, max_size=len(pairs)))
    failing = draw(st.integers(min_value=0, max_value=count - 1))
    mode = draw(st.sampled_from(["raise", "invalid"]))
    return count, edges, failing, mode


@settings(max_examples=10, deadline=None)
@given(_scenarios())
def test_steps_are_independent(scenario) -> None:
    count, edges, failing, mode = scenario
    flow = _flow(count, edges)

    healthy_chat, healthy = _run(flow, None, mode)
    broken_chat, broken = _run(flow, failing, mode)

    # One LLM call per step, with and without the failure.
    assert len(healthy_chat.prompts) == count
    assert len(broken_chat.prompts) == count

    # The failed step is unresolved; every other step is unchanged.
    assert _technique(failing) not in broken
    assert {k: v for k, v in healthy.items() if k != _technique(failing)} == broken
    assert len(broken) == count - 1

    # Each prompt names only its own step and the steps it depends on.
    for prompt in healthy_chat.prompts:
        own = next(i for i in range(count) if f"Step: {_technique(i)} " in prompt)
        allowed = {own} | {a for a, b in edges if b == own}
        for other in range(count):
            present = _name(other) in prompt or _technique(other) in prompt
            assert present == (other in allowed)
