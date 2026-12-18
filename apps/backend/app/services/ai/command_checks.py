"""Command checks: address detection and platform consistency.

Pure helpers used after the placeholder resolution of a command:

* ``find_addresses`` lists the IP addresses and the URL / UNC host names in a command.
* ``find_foreign_addresses`` keeps those that are neither lab addresses nor neutral values
  (loopback and ``localhost``). Atomic Red Team example addresses are foreign because
  they are not in the lab set.
* ``executor_matches_platform`` rejects an executor or a path style that does not match
  the campaign platform.

Host names are read only from URL authorities (``scheme://host``) and UNC paths
(``\\\\host``), so file names such as ``evil.exe`` are never treated as hosts.

Everything in this module is pure: no I/O, no database, no network.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable

__all__ = [
    "executor_matches_platform",
    "find_addresses",
    "find_foreign_addresses",
]

_LOCALHOST = "localhost"

_IPV4_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w]|\.\d)")
_IPV6_RE = re.compile(r"(?<![\w:])[0-9A-Fa-f:]*:[0-9A-Fa-f:]*:[0-9A-Fa-f:.]*(?![\w:])")
_URL_AUTHORITY_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://(?:[^/\s@'\"]*@)?(\[[0-9A-Fa-f:.]+\]|[^/\s:?#'\"\\]+)")
_UNC_HOST_RE = re.compile(r"\\\\+([A-Za-z0-9_\-][A-Za-z0-9_.\-]*)")

_LINUX_EXECUTORS = frozenset({"sh", "bash"})
_WINDOWS_EXECUTORS = frozenset({"powershell", "cmd", "command_prompt"})
_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![\w])[A-Za-z]:\\")
_POSIX_TOOL_PATH_RE = re.compile(r"(?<![\w.:/\\\-])/(?:tmp|bin|sbin|usr|etc|var|dev|opt|home|proc)/")


def _normalize(address: str) -> str:
    """Canonical form: compressed IP text, or the lower-cased host name."""
    text = address.strip().strip("[]")
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return text.lower()


def _is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def find_addresses(command: str) -> list[str]:
    """Return the IP addresses and URL / UNC host names found in ``command``.

    The result is in order of first appearance, without duplicates.
    """
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        key = _normalize(raw)
        if key and key not in seen:
            seen.add(key)
            found.append(key)

    candidates: list[tuple[int, str]] = []
    for match in _IPV4_RE.finditer(command):
        if _is_ip(match.group(0)):
            candidates.append((match.start(), match.group(0)))
    for match in _IPV6_RE.finditer(command):
        text = match.group(0)
        if any(ch.isdigit() or ch.lower() in "abcdef" for ch in text) and _is_ip(text):
            candidates.append((match.start(), text))
    for match in _URL_AUTHORITY_RE.finditer(command):
        candidates.append((match.start(1), match.group(1)))
    for match in _UNC_HOST_RE.finditer(command):
        candidates.append((match.start(1), match.group(1)))

    for _, raw in sorted(candidates, key=lambda item: item[0]):
        add(raw)
    return found


def _is_neutral(address: str) -> bool:
    if address == _LOCALHOST:
        return True
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def find_foreign_addresses(command: str, lab: Iterable[str]) -> list[str]:
    """Return the addresses in ``command`` that are not lab, loopback or ``localhost``."""
    allowed = {_normalize(item) for item in lab}
    return [
        address
        for address in find_addresses(command)
        if address not in allowed and not _is_neutral(address)
    ]


def executor_matches_platform(executor: str | None, command: str, platform: str | None) -> bool:
    """Tell whether the executor and the path style of ``command`` fit ``platform``.

    ``sh|bash`` belong to ``linux`` and ``powershell|cmd|command_prompt`` to ``windows``.
    A Windows drive path (``C:\\``) is rejected in a Linux campaign, and POSIX tool paths
    (``/tmp/``, ``/bin/``) are rejected in a Windows campaign. Unknown executors and
    platforms are not judged.
    """
    target = (platform or "").strip().lower()
    token = (executor or "").strip().lower()

    if target == "linux":
        if token in _WINDOWS_EXECUTORS:
            return False
        return not _WINDOWS_DRIVE_PATH_RE.search(command)
    if target == "windows":
        if token in _LINUX_EXECUTORS:
            return False
        return not _POSIX_TOOL_PATH_RE.search(command)
    return True
