"""Properties 7 and 9: the information-gap router (graph.py ``router`` / ``_hop_aware``).

**Validates: Requirements 6.4, 6.5, 6.8, 6.9**

Compiles the real graph with an in-memory checkpointer and stub phase nodes (no
database, no LLM, no containers). The environment phase is the asker.

* Property 7: whatever sequence of needs (well-formed or malformed) the asker
  declares, the number of ``routing_hop`` entries never exceeds ``routing_budget``,
  a malformed need is cleared and the asker resumes, and the run terminates.
* Property 9: one hop replays only the invoked phase, needs no evaluation verdict
  and does not touch the refine-loop counters.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st
from langgraph.checkpoint.memory import MemorySaver

from app.services.ai import graph as graph_module
from app.services.ai.agents import env_agent, evaluator, flow_agent, intel_agent, op_agent

_ANSWERERS = ["intel", "operationalize", "flow"]


def _need(answerer: str) -> dict:
    return {
        "from_phase": answerer,
        "ask": "need more",
        "asked_by": "environment",
        "resume_to": "environment",
    }


_MALFORMED = [
    {**_need("intel"), "ask": "  "},
    {**_need("intel"), "from_phase": "nowhere"},
    {**_need("intel"), "ask": None},
    "not a dict",
]

_needs = st.one_of(st.sampled_from(_ANSWERERS).map(_need), st.sampled_from(_MALFORMED))


def _run(budget: int, needs: list, calls: list[str], seen: dict) -> dict:
    """Run the compiled graph with stub phases; the environment asks once per need."""
    env_calls = {"n": 0}

    def make_stub(name: str):
        def stub(state, **_kw):
            calls.append(name)
            if name != "environment":
                seen.setdefault(name, []).append(
                    (state.get("evaluation"), state.get("iteration"))
                )
                return {}
            idx = env_calls["n"]
            env_calls["n"] += 1
            return {"information_need": needs[idx]} if idx < len(needs) else {}

        return stub

    def orchestrate(state, **_kw):
        return {
            "information_need": None,
            "routing_hops": 0,
            "routing_budget": budget,
            "iteration": 0,
            "max_iterations": 3,
            "history": [],
        }

    def execute(state, **_kw):
        calls.append("execute")
        return {}

    def evaluate(state, **_kw):
        calls.append("evaluate")
        return {"evaluation": {"verdict_success": True}}

    with ExitStack() as stack:
        stack.enter_context(patch.object(graph_module, "orchestrate_node", orchestrate))
        stack.enter_context(patch.object(graph_module, "execute_node", execute))
        stack.enter_context(patch.object(intel_agent, "node", make_stub("intel")))
        stack.enter_context(patch.object(op_agent, "node", make_stub("operationalize")))
        stack.enter_context(patch.object(flow_agent, "node", make_stub("flow")))
        stack.enter_context(patch.object(env_agent, "node", make_stub("environment")))
        stack.enter_context(patch.object(evaluator, "node", evaluate))
        app = graph_module.build_graph(checkpointer=MemorySaver(), interrupt_after=[])
        return app.invoke(
            {"campaign_id": "c"},
            {"configurable": {"thread_id": "t"}, "recursion_limit": 200},
        )


@settings(max_examples=10, deadline=None)
@given(budget=st.integers(min_value=0, max_value=4), needs=st.lists(_needs, max_size=6))
def test_router_budget_bounds_every_run(budget: int, needs: list) -> None:
    """Property 7: hops never exceed the budget; malformed needs fail closed."""
    result = _run(budget, needs, [], {})

    hops = [h for h in result["history"] if h.get("event") == "routing_hop"]
    assert len(hops) <= budget
    refused = [h for h in result["history"] if h.get("event") == "routing_refused"]
    # Refusals count as hops too, so a repeatedly refused need cannot loop forever.
    assert result["routing_hops"] == len(hops) + len(refused)
    # The run finished normally: a malformed need resumed the asker, not an error.
    assert result.get("error") is None
    assert result["information_need"] is None
    assert result["evaluation"]["verdict_success"] is True
    assert len(hops) + len(refused) == len(needs)


@settings(max_examples=10, deadline=None)
@given(answerer=st.sampled_from(_ANSWERERS))
def test_router_hop_is_distinct_from_refine_loop(answerer: str) -> None:
    """Property 9: a hop replays only the invoked phase and needs no verdict."""
    calls: list[str] = []
    seen: dict = {}
    result = _run(2, [_need(answerer)], calls, seen)

    linear = ["intel", "operationalize", "flow", "environment", "execute", "evaluate"]
    # Linear path once, plus the answering phase and the resumed asker, nothing else.
    assert sorted(calls) == sorted([*linear, answerer, "environment"])
    assert calls.count("evaluate") == 1 and calls.count("execute") == 1
    # Every phase stub ran before any verdict existed, and the refine counter is untouched.
    assert all(ev is None and it == 0 for runs in seen.values() for ev, it in runs)
    assert result["iteration"] == 0
    assert result["routing_hops"] == 1
