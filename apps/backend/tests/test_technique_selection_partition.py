"""Property 6: selection partitions the input.

**Validates: Requirements 4.4, 4.5, 4.6**
"""

from __future__ import annotations

from typing import get_args

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.technique_selection import (
    ExclusionReason,
    select_techniques,
)

_ids = st.builds(
    lambda major, sub: f"T{major}" if sub is None else f"T{major}.{sub:03d}",
    st.integers(1000, 1010),
    st.one_of(st.none(), st.integers(1, 4)),
)


@settings(max_examples=10, deadline=None)
@given(
    ids=st.lists(_ids, max_size=20),
    pools=st.dictionaries(
        _ids,
        st.sampled_from([[], [{"platform": "linux"}], [{"platform": "windows"}]]),
    ),
    max_size=st.one_of(st.none(), st.integers(0, 8)),
)
def test_selection_partitions_input(ids, pools, max_size):
    selection = select_techniques(ids, lambda tid: pools.get(tid, []), "linux", max_size)
    unlimited = select_techniques(ids, lambda tid: pools.get(tid, []), "linux", None)

    selected = selection.technique_set
    excluded = [item.technique_id for item in selection.exclusions]

    assert len(selected) == len(set(selected))
    assert len(excluded) == len(set(excluded))
    assert not set(selected) & set(excluded)
    assert set(selected) | set(excluded) == set(ids)
    assert all(item.reason_code in get_args(ExclusionReason) for item in selection.exclusions)

    if max_size is not None:
        assert len(selected) <= max_size
    assert selected == unlimited.technique_set[: len(selected)]
    assert len(selected) == (
        len(unlimited.technique_set)
        if max_size is None
        else min(max_size, len(unlimited.technique_set))
    )
