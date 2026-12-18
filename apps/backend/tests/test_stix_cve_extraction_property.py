"""Property 2: CVE extraction is faithful.

**Validates: Requirements 1.2**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.stix.stix_service import StixService

_cve_ids = st.builds(
    lambda year, number: f"CVE-{year}-{number}",
    st.integers(1999, 2030),
    st.integers(1000, 9999999),
)
_noise_refs = st.lists(
    st.one_of(
        st.just({"source_name": "mitre-attack", "external_id": "T1190"}),
        st.just({"source_name": "x", "url": "https://example.test"}),
        st.just({"source_name": "x", "external_id": "NOT-A-CVE"}),
    ),
    max_size=3,
)


@settings(max_examples=10, deadline=None)
@given(cves=st.lists(_cve_ids, max_size=5), noise=_noise_refs, lower=st.booleans())
def test_cve_ids_match_references_exactly(cves, noise, lower):
    references = [
        {"source_name": "cve", "external_id": c.lower() if lower else c} for c in cves
    ] + noise
    bundle = {
        "type": "bundle",
        "objects": [
            {
                "type": "vulnerability",
                "id": "vulnerability--1",
                "name": "v",
                "external_references": references,
            }
        ],
    }

    vulnerabilities, _ = StixService._derive_vulnerabilities(bundle)

    assert len(vulnerabilities) == 1
    assert set(vulnerabilities[0]["cve_ids"]) == {c.upper() for c in cves}
