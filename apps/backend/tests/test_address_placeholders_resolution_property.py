"""Property 13: placeholder resolution is complete and idempotent."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.address_placeholders import (
    _TOKEN_RE,
    build_placeholder_table,
    resolve_address_placeholders,
)

_TABLE = build_placeholder_table()
_KNOWN = sorted(_TABLE.entries)
_UNKNOWN = ["{{NOPE_IP}}", "{{GHOST_IP_9}}"]

_filler = st.text(alphabet="abc -/\\$1.:", max_size=8)


@settings(max_examples=10, deadline=None)
@given(
    parts=st.lists(st.tuples(_filler, st.sampled_from(_KNOWN)), max_size=6),
    tail=_filler,
    unknown=st.one_of(st.none(), st.sampled_from(_UNKNOWN)),
)
def test_resolution_is_complete_and_idempotent(parts, tail, unknown):
    """**Property 13: Placeholder resolution is complete and idempotent**

    **Validates: Requirements 8.3, 8.4, 8.6**
    """
    text = "".join(f + t for f, t in parts) + tail
    expected = "".join(f + _TABLE.entries[t] for f, t in parts) + tail

    result = resolve_address_placeholders(text, _TABLE)
    assert result.text == expected
    assert result.unknown_tokens == []
    assert not _TOKEN_RE.search(result.text)

    again = resolve_address_placeholders(result.text, _TABLE)
    assert again.text == result.text

    if unknown is not None:
        bad = resolve_address_placeholders(text + unknown, _TABLE)
        assert bad.unknown_tokens == [unknown]
