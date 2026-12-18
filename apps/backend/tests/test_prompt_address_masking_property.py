"""Property test: prompts never contain lab addresses.

Feature: pipeline-v2-reproducible-runs-and-logs, Property 12: Prompts never
contain lab addresses.

**Validates: Requirements 8.1**
"""

from __future__ import annotations

import re

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.address_placeholders import build_placeholder_table, mask_addresses

_TABLE = build_placeholder_table()
_ADDRESS_TO_TOKEN = {address: token for token, address in _TABLE.entries.items()}
_ADDRESSES = sorted(_ADDRESS_TO_TOKEN)

# Filler without digits, dots or braces, so it never merges with an address.
_filler = st.text(alphabet="abc XYZ:/-=;,\n", min_size=1, max_size=10)


def _standalone(address: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\d.])" + re.escape(address) + r"(?![\d.]*\d)")


@settings(max_examples=10, deadline=None)
@given(
    chosen=st.lists(st.sampled_from(_ADDRESSES), min_size=1, max_size=6),
    fillers=st.lists(_filler, min_size=7, max_size=7),
)
def test_masked_prompt_has_no_lab_address_and_has_each_placeholder(chosen, fillers):
    parts: list[str] = []
    for index, address in enumerate(chosen):
        parts.append(fillers[index])
        parts.append(address)
    parts.append(fillers[len(chosen)])
    text = "".join(parts)

    masked = mask_addresses(text, _TABLE)

    for address in _ADDRESSES:
        assert not _standalone(address).search(masked), address
    for address in set(chosen):
        assert _ADDRESS_TO_TOKEN[address] in masked
