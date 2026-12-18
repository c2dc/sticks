"""Property 15: substitution is literal, single pass and reversible.

**Validates: Requirements 10.1, 10.2, 10.3, 10.4**
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.atomic_arguments import build_command

_NAMES = ["a", "b", "c", "d"]

_tricky = st.sampled_from(
    [
        "passw0rd",
        "P@ssw0rd1",
        "C:\\Users\\x\\1",
        "$1",
        "$&",
        "\\1\\g<0>",
        "a&b",
        "#{b}",
        "#{unknown}",
        "@",
        "0123456789",
    ]
)
_value = st.one_of(_tricky, st.text(alphabet="\\$&@#{}0123456789abc:/ ", max_size=12))
# Separators may be empty so placeholders can sit next to each other.
_separator = st.sampled_from(["", "", "/", ":", "@", " -p "])


@settings(max_examples=10, deadline=None)
@given(
    count=st.integers(min_value=1, max_value=4),
    values=st.lists(_value, min_size=4, max_size=4),
    seps=st.lists(_separator, min_size=5, max_size=5),
)
def test_substitution_is_literal_single_pass_and_reversible(count, values, seps):
    names = _NAMES[:count]
    chosen = dict(zip(names, values, strict=False))

    template = seps[0]
    expected = seps[0]
    for index, name in enumerate(names):
        template += "#{" + name + "}" + seps[index + 1]
        expected += chosen[name] + seps[index + 1]

    built = build_command(template, chosen, {})

    # Literal and single pass: equals plain concatenation, no rescanning.
    assert built.command == expected
    assert built.unresolved == []

    # Reversible: the reported values are exactly the inserted ones, and slicing
    # the command at the known boundaries returns them.
    assert {p.name: p.value for p in built.parameters} == chosen
    position = len(seps[0])
    for index, name in enumerate(names):
        value = chosen[name]
        assert built.command[position : position + len(value)] == value
        position += len(value) + len(seps[index + 1])
