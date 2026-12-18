"""Property 4: bundle store round trip.

**Validates: Requirements 3.2**
"""

import hashlib
import tempfile
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from app.services.stix.bundle_store import BundleStore


@settings(max_examples=10, deadline=None)
@given(raw=st.binary(max_size=4096))
def test_bundle_store_round_trip(raw: bytes) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = BundleStore(Path(tmp))
        stored = store.save(raw)
        expected = hashlib.sha256(raw).hexdigest()

        assert stored.sha256 == expected
        assert stored.path.name == f"{expected}.json"
        assert store.open(stored.sha256) == raw
        assert hashlib.sha256(store.open(stored.sha256)).hexdigest() == stored.sha256
        assert store.verify(stored.sha256) == "ok"
