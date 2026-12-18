"""Property 14: foreign addresses are rejected.

**Validates: Requirements 9.2**
"""

from __future__ import annotations

import ipaddress

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.command_checks import find_foreign_addresses

_ipv4 = st.ip_addresses(v=4).map(str)
_NEUTRAL = ["127.0.0.1", "127.0.0.5", "localhost"]
_forms = ["ping {}", "curl http://{}/x", "copy a \\\\{}\\share", "nc {} 80"]


@settings(max_examples=10, deadline=None)
@given(
    lab=st.sets(_ipv4, min_size=1, max_size=3),
    foreign=st.sets(_ipv4, max_size=3),
    neutral=st.lists(st.sampled_from(_NEUTRAL), max_size=2),
    forms=st.lists(st.sampled_from(_forms), min_size=1, max_size=3),
)
def test_only_foreign_addresses_are_reported(lab, foreign, neutral, forms):
    foreign = {a for a in foreign if a not in lab and not ipaddress.ip_address(a).is_loopback}
    lab = {a for a in lab if not ipaddress.ip_address(a).is_loopback} or {"10.0.0.1"}
    foreign -= lab

    parts = [forms[i % len(forms)].format(a) for i, a in enumerate(sorted(lab | foreign))]
    parts += [forms[0].format(n) for n in neutral]
    command = " && ".join(parts)

    result = find_foreign_addresses(command, lab)

    assert set(result) == foreign
    assert not (set(result) & lab)
    assert not any(n in result for n in _NEUTRAL)
