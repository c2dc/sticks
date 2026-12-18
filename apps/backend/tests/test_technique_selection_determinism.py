"""Property 5: selection is deterministic and order independent."""

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.technique_selection import select_techniques

_ids = st.one_of(
    st.integers(1000, 1010).map(lambda n: f"T{n}"),
    st.tuples(st.integers(1000, 1010), st.integers(1, 3)).map(lambda t: f"T{t[0]}.{t[1]:03d}"),
)


@st.composite
def _scenario(draw):
    techniques = draw(st.lists(_ids, max_size=12))
    pool = {
        tid: [{"platform": p} for p in draw(st.lists(st.sampled_from(["linux", "windows"]), max_size=2))]
        for tid in set(techniques)
    }
    permuted = draw(st.permutations(techniques))
    platform = draw(st.sampled_from(["linux", "windows"]))
    max_size = draw(st.one_of(st.none(), st.integers(0, 8)))
    return techniques, permuted, pool, platform, max_size


@settings(max_examples=10)
@given(_scenario())
def test_selection_is_deterministic_and_order_independent(scenario):
    """**Validates: Requirements 4.1, 4.2**"""
    techniques, permuted, pool, platform, max_size = scenario
    lookup = lambda tid: pool.get(tid, [])  # noqa: E731
    first = select_techniques(techniques, lookup, platform, max_size)
    assert select_techniques(techniques, lookup, platform, max_size) == first
    assert select_techniques(permuted, lookup, platform, max_size) == first
