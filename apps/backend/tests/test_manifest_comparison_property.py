"""Property 16: manifest comparison is faithful.

**Validates: Requirements 11.4**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.run_manifest import RunManifest, compare_manifests

_scalars = st.one_of(st.none(), st.integers(-5, 5), st.text(max_size=4))
_values = st.one_of(_scalars, st.lists(_scalars, max_size=3))
_extra_keys = st.sampled_from(["x_one", "x_two", "x_three"])

_manifests = st.builds(
    lambda profile, model, seed, platform, techniques, extras: {
        **RunManifest(
            llm_profile=profile,
            llm_model=model,
            seed=seed,
            campaign_platform=platform,
            technique_set=techniques,
        ).to_dict(),
        **extras,
    },
    st.sampled_from(["p1", "p2"]),
    st.sampled_from(["m1", "m2"]),
    st.one_of(st.none(), st.integers(0, 3)),
    st.one_of(st.none(), st.sampled_from(["linux", "windows"])),
    st.lists(st.sampled_from(["T1", "T2", "T3"]), max_size=3),
    st.dictionaries(_extra_keys, _values, max_size=3),
)


@settings(max_examples=10, deadline=None)
@given(a=_manifests, b=_manifests)
def test_comparison_reports_exactly_differing_fields(a, b):
    rows = compare_manifests(a, b)
    names = [r.field for r in rows]
    assert len(names) == len(set(names))
    assert set(names) == set(a) | set(b)
    for row in rows:
        assert row.a == a.get(row.field)
        assert row.b == b.get(row.field)
        assert row.equal == (a.get(row.field) == b.get(row.field))


@settings(max_examples=10, deadline=None)
@given(m=_manifests)
def test_identical_manifests_are_all_equal(m):
    assert all(r.equal for r in compare_manifests(m, dict(m)))
