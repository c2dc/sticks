"""Content-addressed store for the original STIX bundle bytes.

Each bundle is written as ``<sha256>.json`` under the store directory, so the
exact bytes a run was based on can be reopened and verified later.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.core.config import get_settings

VerifyResult = Literal["ok", "missing", "hash_mismatch"]

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class StoredBundle:
    """Result of ``BundleStore.save``: the SHA-256 and the file path."""

    sha256: str
    path: Path


class BundleStore:
    """Writes and reads STIX bundles named by the SHA-256 of their bytes."""

    def __init__(self, directory: Path) -> None:
        self._directory = Path(directory)

    @property
    def directory(self) -> Path:
        return self._directory

    def _path_for(self, sha256: str) -> Path:
        # The hash becomes a file name, so reject anything that is not a plain hex digest.
        if not _SHA256_RE.match(sha256):
            raise ValueError("sha256 must be 64 lowercase hex characters")
        return self._directory / f"{sha256}.json"

    def save(self, raw: bytes) -> StoredBundle:
        """Write ``raw`` as ``<sha256>.json`` atomically and return hash and path."""
        digest = hashlib.sha256(raw).hexdigest()
        target = self._path_for(digest)
        self._directory.mkdir(parents=True, exist_ok=True)
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            return StoredBundle(sha256=digest, path=target)
        fd, tmp_name = tempfile.mkstemp(dir=self._directory, prefix=".tmp-", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise
        return StoredBundle(sha256=digest, path=target)

    def open(self, sha256: str) -> bytes:
        """Return the stored bytes for ``sha256``; raise ``FileNotFoundError`` if absent."""
        return self._path_for(sha256).read_bytes()

    def verify(self, sha256: str) -> VerifyResult:
        """Return ``ok``, ``missing`` or ``hash_mismatch``. Never raises."""
        try:
            data = self._path_for(sha256).read_bytes()
        except (FileNotFoundError, IsADirectoryError, ValueError):
            return "missing"
        except OSError:
            return "missing"
        return "ok" if hashlib.sha256(data).hexdigest() == sha256 else "hash_mismatch"


def get_bundle_store() -> BundleStore:
    """Return a store rooted at the ``stix_bundle_dir`` setting."""
    return BundleStore(get_settings().stix_bundle_dir)
