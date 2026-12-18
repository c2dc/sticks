"""Property 3: redaction removes configuration secrets.

**Validates: Requirements 2.5**
"""

from __future__ import annotations

import json

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.ai.phase_log import REDACTED, redact

_secret = st.text(alphabet="abcdef0123456789", min_size=8, max_size=16).map(lambda s: "zq9" + s)
_safe_key = st.text(alphabet="ghijklmn", min_size=1, max_size=6)
_sensitive_key = st.sampled_from(["api_key", "apikey", "token", "secret", "password", "X_API_KEY"])


def _tree(secrets: list[str]):
    leaf = st.one_of(
        st.none(),
        st.integers(),
        st.text(alphabet="ghijklmn ", max_size=10),
        st.tuples(st.text(alphabet="ghi ", max_size=5), st.sampled_from(secrets), st.text(alphabet="jkl ", max_size=5)).map(
            lambda t: "".join(t)
        ),
    )
    return st.recursive(
        leaf,
        lambda children: st.one_of(
            st.lists(children, max_size=3),
            st.dictionaries(st.one_of(_safe_key, _sensitive_key), children, max_size=3),
        ),
        max_leaves=8,
    )


@settings(max_examples=10, deadline=None)
@given(data=st.data(), secrets=st.lists(_secret, min_size=1, max_size=3, unique=True))
def test_redaction_removes_configuration_secrets(data, secrets):
    obj = data.draw(_tree(secrets))
    out = redact(obj, set(secrets))
    dumped = json.dumps(out, default=str)
    for secret in secrets:
        assert secret not in dumped

    # Values under sensitive keys are replaced, and the structure is preserved.
    def check(src, res):
        if isinstance(src, dict):
            assert set(src) == set(res)
            for key, value in src.items():
                if key in {"api_key", "apikey", "token", "secret", "password", "X_API_KEY"}:
                    assert res[key] == REDACTED
                else:
                    check(value, res[key])
        elif isinstance(src, list):
            assert len(src) == len(res)
            for a, b in zip(src, res, strict=True):
                check(a, b)

    check(obj, out)
