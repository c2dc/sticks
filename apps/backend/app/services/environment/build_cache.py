"""Build-context hash cache (Decision D, Requirement 13).

An image is reused only when its ``sticks.build_hash`` label equals the Build_Hash
computed from the current Build_Context. A missing image, a missing label or a
different hash rebuilds. The hash is computed **before** the build and is the value
stamped on the image, so an edit made during the build leaves the image marked stale.

Components:

``BuildContextHasher``
    Computes the Build_Hash. It walks the context in sorted relative-path order,
    applies ``.dockerignore`` with Docker's rules (last matching pattern wins, ``!``
    re-includes, ``**`` crosses directories, a match on a parent directory excludes
    the whole subtree) and hashes a length-prefixed stream of
    ``(relative path, executable bit, SHA-256 of content)`` entries, followed by the
    Dockerfile and the sorted build arguments. Modification times and directory
    iteration order never enter the hash. An optional stat cache
    ``(path, size, mtime_ns) -> sha256`` under ``<OS temp>/sticks/`` only speeds up
    re-hashing: a file whose size or mtime changed is always read again.

``ReuseDecision`` / ``BuildCachePolicy``
    The ``decideBuild`` algorithm of the design. Any failure to compute the hash
    or to read the label ends in a rebuild (Req. 13.9).

``DockerImageLabelReader``
    Reads one label of a local image with ``docker image inspect`` (argument list,
    no shell).

_Requirements: 13.1, 13.2, 13.3, 13.4, 13.5, 13.6, 13.7, 13.9_
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

#: Label stamped on every image built under this cache.
BUILD_HASH_LABEL: str = "sticks.build_hash"

#: Name of the stat-cache file under ``<OS temp>/sticks/``.
STAT_CACHE_FILENAME: str = "build_hash_stat_cache.json"

#: A file modified less than this many seconds ago is never served from the stat
#: cache: a second write within the filesystem's mtime resolution could keep
#: ``(size, mtime_ns)`` identical while changing the content.
_STAT_CACHE_SETTLE_SECONDS: float = 2.0

_CHUNK = 1024 * 1024


# ---------------------------------------------------------------------------
# .dockerignore
# ---------------------------------------------------------------------------


def _compile_pattern(pattern: str) -> re.Pattern[str]:
    """Translate one ``.dockerignore`` pattern into a full-match regex."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                while i < n and pattern[i] == "*":
                    i += 1
                if i < n and pattern[i] == "/":
                    i += 1
                    out.append("(?:.*/)?")
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            end = pattern.find("]", i + 2)
            if end == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1 : end]
                if body.startswith("^") or body.startswith("!"):
                    body = "^" + body[1:]
                body = body.replace("\\", "\\\\")
                out.append(f"[{body}]")
                i = end
        elif c == "\\" and i + 1 < n:
            i += 1
            out.append(re.escape(pattern[i]))
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out), re.DOTALL)


@dataclass(frozen=True)
class _IgnoreRule:
    pattern: str
    regex: re.Pattern[str]
    negated: bool


class DockerIgnore:
    """Evaluate ``.dockerignore`` rules with Docker's semantics."""

    def __init__(self, rules: list[_IgnoreRule]) -> None:
        self._rules = rules
        self._negations = [r.pattern for r in rules if r.negated]

    @classmethod
    def from_text(cls, text: str) -> DockerIgnore:
        rules: list[_IgnoreRule] = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            negated = line.startswith("!")
            if negated:
                line = line[1:].strip()
            while line.startswith("./"):
                line = line[2:]
            line = line.strip("/")
            if not line:
                continue
            rules.append(_IgnoreRule(line, _compile_pattern(line), negated))
        return cls(rules)

    @classmethod
    def from_file(cls, path: Path) -> DockerIgnore:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls([])
        return cls.from_text(text)

    def is_ignored(self, rel_path: str) -> bool:
        """Whether ``rel_path`` (POSIX separators) is excluded from the context."""
        parts = rel_path.split("/")
        candidates = ["/".join(parts[: k + 1]) for k in range(len(parts))]
        excluded = False
        for rule in self._rules:
            if any(rule.regex.fullmatch(c) for c in candidates):
                excluded = not rule.negated
        return excluded

    def can_prune(self, rel_dir: str) -> bool:
        """Whether an excluded directory may be skipped without walking it.

        Conservative: a negation whose first segment has a wildcard, or that points
        at or below ``rel_dir``, could re-include something underneath.
        """
        for neg in self._negations:
            first = neg.split("/", 1)[0]
            if any(ch in first for ch in "*?["):
                return False
            if neg == rel_dir or neg.startswith(rel_dir + "/"):
                return False
        return True


# ---------------------------------------------------------------------------
# Stat cache
# ---------------------------------------------------------------------------


def default_stat_cache_path() -> Path:
    """``<OS temp>/sticks/build_hash_stat_cache.json`` (outside the repository)."""
    return Path(tempfile.gettempdir()) / "sticks" / STAT_CACHE_FILENAME


class _StatCache:
    """``(path, size, mtime_ns) -> sha256``. Purely an accelerator; best effort."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._entries: dict[str, list] = {}
        self._dirty = False
        if path is not None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._entries = data
            except (OSError, ValueError):
                self._entries = {}

    def lookup(self, key: str, size: int, mtime_ns: int) -> str | None:
        entry = self._entries.get(key)
        if (
            isinstance(entry, list)
            and len(entry) == 3
            and entry[0] == size
            and entry[1] == mtime_ns
            and isinstance(entry[2], str)
            and (time.time_ns() - mtime_ns) > _STAT_CACHE_SETTLE_SECONDS * 1e9
        ):
            return entry[2]
        return None

    def store(self, key: str, size: int, mtime_ns: int, digest: str) -> None:
        if self._path is None:
            return
        self._entries[key] = [size, mtime_ns, digest]
        self._dirty = True

    def save(self, live_keys: set[str], prefix: str) -> None:
        if self._path is None or not self._dirty:
            return
        # Drop entries of this context that no longer exist; keep other contexts.
        self._entries = {
            k: v for k, v in self._entries.items() if not k.startswith(prefix) or k in live_keys
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(self._entries), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Hasher
# ---------------------------------------------------------------------------


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK):
            h.update(chunk)
    return h.hexdigest()


def _feed(h: hashlib._Hash, *fields: bytes) -> None:
    """Feed length-prefixed fields so field boundaries are unambiguous."""
    for f in fields:
        h.update(len(f).to_bytes(8, "big"))
        h.update(f)


class BuildContextHasher:
    """Compute the Build_Hash of a Build_Context (Req. 13.1, 13.6)."""

    def __init__(self, *, stat_cache_path: Path | None = None, use_stat_cache: bool = True) -> None:
        """Args:
        stat_cache_path: Where the optional stat cache lives. Default: under
            ``<OS temp>/sticks/``.
        use_stat_cache: ``False`` disables the stat cache (every file is read).
        """
        if not use_stat_cache:
            self._stat_cache_path: Path | None = None
        else:
            self._stat_cache_path = (
                stat_cache_path if stat_cache_path is not None else default_stat_cache_path()
            )

    def hash(self, context_dir: Path, dockerfile: Path, build_args: Mapping[str, str]) -> str:
        """SHA-256 hex of Dockerfile + ignored-filtered context files + build args.

        Raises:
            OSError: a file could not be read (the policy turns this into a rebuild).
        """
        context_dir = Path(context_dir)
        ignore = DockerIgnore.from_file(context_dir / ".dockerignore")
        cache = _StatCache(self._stat_cache_path)
        prefix = str(context_dir.resolve()) + os.sep
        live: set[str] = set()

        entries: list[tuple[str, Path]] = []
        for root, dirs, files in os.walk(context_dir, followlinks=False):
            root_path = Path(root)
            rel_root = root_path.relative_to(context_dir).as_posix()
            kept_dirs: list[str] = []
            for d in sorted(dirs):
                rel = d if rel_root == "." else f"{rel_root}/{d}"
                full = root_path / d
                if full.is_symlink():
                    # A symlinked directory is hashed as a link, not walked.
                    if not ignore.is_ignored(rel):
                        entries.append((rel, full))
                    continue
                if ignore.is_ignored(rel) and ignore.can_prune(rel):
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs
            for f in files:
                rel = f if rel_root == "." else f"{rel_root}/{f}"
                if not ignore.is_ignored(rel):
                    entries.append((rel, root_path / f))
        entries.sort(key=lambda e: e[0])

        h = hashlib.sha256()
        _feed(h, b"sticks.build_hash.v1")
        for rel, full in entries:
            if full.is_symlink():
                _feed(h, rel.encode(), b"L", os.readlink(full).encode())
                continue
            st = full.stat()
            executable = b"1" if st.st_mode & 0o111 else b"0"
            key = str(full.resolve())
            live.add(key)
            digest = cache.lookup(key, st.st_size, st.st_mtime_ns)
            if digest is None:
                digest = _file_sha256(full)
                cache.store(key, st.st_size, st.st_mtime_ns, digest)
            _feed(h, rel.encode(), executable, digest.encode())

        # The Dockerfile and the ignore rules are hashed by content, always read.
        _feed(h, b"dockerfile", Path(dockerfile).read_bytes())
        ignore_file = context_dir / ".dockerignore"
        _feed(h, b"dockerignore", ignore_file.read_bytes() if ignore_file.is_file() else b"")
        for name in sorted(build_args):
            _feed(h, b"arg", name.encode(), build_args[name].encode())

        cache.save(live, prefix)
        return h.hexdigest()


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------


class ImageNotFoundError(Exception):
    """The image does not exist in the local Docker Engine."""


class ImageLabelUnreadableError(Exception):
    """The label of the image could not be read (daemon error)."""


#: ``(image_ref, label_name) -> value | None``. Raises :class:`ImageNotFoundError`
#: when the image does not exist and :class:`ImageLabelUnreadableError` on a
#: daemon error; returns ``None`` when the image exists without the label.
ImageLabelReader = Callable[[str, str], str | None]


class DockerImageLabelReader:
    """Read an image label with ``docker image inspect`` (argument list, no shell)."""

    def __init__(self, docker_bin: str = "docker") -> None:
        self._docker_bin = docker_bin

    def __call__(self, image_ref: str, label: str) -> str | None:
        try:
            r = subprocess.run(  # noqa: S603 -- fixed list, no shell
                [
                    self._docker_bin,
                    "image",
                    "inspect",
                    "--format",
                    "{{json .Config.Labels}}",
                    image_ref,
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ImageLabelUnreadableError(str(exc)) from exc
        if r.returncode != 0:
            if "no such image" in (r.stderr or "").lower():
                raise ImageNotFoundError(image_ref)
            raise ImageLabelUnreadableError((r.stderr or "").strip())
        try:
            labels = json.loads(r.stdout.strip() or "null")
        except ValueError as exc:
            raise ImageLabelUnreadableError(str(exc)) from exc
        if not isinstance(labels, dict):
            return None
        value = labels.get(label)
        return value if isinstance(value, str) else None


@dataclass(frozen=True)
class ReuseDecision:
    """Outcome of the cache policy for one image (recorded in the Phase_Log, Req. 13.8)."""

    action: Literal["reuse", "rebuild"]
    reason: Literal[
        "hash_equal", "image_missing", "label_missing", "hash_mismatch", "hash_uncomputable"
    ]
    current_hash: str | None
    image_hash: str | None


class BuildCachePolicy:
    """The ``decideBuild`` algorithm of the design (Decision D)."""

    def __init__(
        self,
        *,
        hasher: BuildContextHasher | None = None,
        read_image_label: ImageLabelReader | None = None,
    ) -> None:
        self._hasher = hasher if hasher is not None else BuildContextHasher()
        self._read_label: ImageLabelReader = (
            read_image_label if read_image_label is not None else DockerImageLabelReader()
        )

    def decide(
        self,
        image_ref: str,
        context_dir: Path,
        dockerfile: Path,
        build_args: Mapping[str, str],
    ) -> ReuseDecision:
        try:
            current = self._hasher.hash(context_dir, dockerfile, build_args)
        except Exception:  # noqa: BLE001 -- design: CATCH ANY -> rebuild (Req. 13.9)
            return ReuseDecision("rebuild", "hash_uncomputable", None, None)
        try:
            label = self._read_label(image_ref, BUILD_HASH_LABEL)
        except ImageNotFoundError:
            return ReuseDecision("rebuild", "image_missing", current, None)
        except Exception:  # noqa: BLE001 -- unreadable label -> rebuild (Req. 13.9)
            # Unreadable (daemon error): equality cannot be proven.
            return ReuseDecision("rebuild", "image_missing", current, None)
        if label is None or label == "":
            return ReuseDecision("rebuild", "label_missing", current, None)
        if label == current:
            return ReuseDecision("reuse", "hash_equal", current, label)
        return ReuseDecision("rebuild", "hash_mismatch", current, label)


__all__ = [
    "BUILD_HASH_LABEL",
    "BuildCachePolicy",
    "BuildContextHasher",
    "DockerIgnore",
    "DockerImageLabelReader",
    "ImageLabelReader",
    "ImageLabelUnreadableError",
    "ImageNotFoundError",
    "ReuseDecision",
]
