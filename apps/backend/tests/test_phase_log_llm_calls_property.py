"""Property 2: Phase_Log keeps every LLM call, in order.

**Validates: Requirements 2.3, 6.5**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.phase_log import PhaseLogRecorder

_text = st.text(max_size=30)
_step = st.one_of(st.none(), st.text(min_size=1, max_size=10))
_call = st.tuples(_step, _text, _text, st.sampled_from(["main", "retry"]))
# Calls interleaved with non-llm entries: None marks a validation entry.
_events = st.lists(st.one_of(_call, st.none()), max_size=20)


@settings(max_examples=10, deadline=None)
@given(events=_events)
def test_phase_log_keeps_every_llm_call_in_order(events):
    recorder = PhaseLogRecorder(run_id=1, phase="flow", attempt=1)
    expected = []
    for event in events:
        if event is None:
            recorder.validation("s", "ok")
        else:
            step_id, prompt, response, kind = event
            recorder.llm_call(step_id, prompt, response, kind=kind)
            expected.append(event)

    entries = recorder._entries
    seqs = [e["seq"] for e in entries]
    assert seqs == sorted(set(seqs))

    calls = [e for e in entries if e["type"] == "llm_call"]
    assert [(c["step_id"], c["prompt"], c["response"], c["kind"]) for c in calls] == expected
    call_seqs = [c["seq"] for c in calls]
    assert all(a < b for a, b in zip(call_seqs, call_seqs[1:]))
