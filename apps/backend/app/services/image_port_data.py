"""Static port data and pure helpers for the image catalog port enrichment.

This module does no I/O. It holds the curated port map, the port-to-service
names and the pure functions that the enrichment service and the resolver share.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from app.services.docker_catalog_ingest_service import CURATED_SEARCH_TERMS

PortsSource = Literal["curated", "inspection", "registry"]

#: Higher rank wins. A row is overwritten only by a source of equal or higher rank.
SOURCE_RANK: dict[str, int] = {"registry": 1, "inspection": 2, "curated": 3}

MIN_PORT = 1
MAX_PORT = 65535


@dataclass(frozen=True)
class CuratedImage:
    """Hand-reviewed ports (and optional extra services) of one catalog image."""

    ports: tuple[int, ...]
    services: tuple[str, ...] = ()


#: Only ports that are certain from the image documentation. Lab-specific images
#: are left out on purpose: the registry and the inspection supply their ports.
CURATED_IMAGE_PORTS: Mapping[str, CuratedImage] = {
    "nginx": CuratedImage(ports=(80,)),
    "httpd": CuratedImage(ports=(80,)),
    "redis": CuratedImage(ports=(6379,)),
    "mysql": CuratedImage(ports=(3306, 33060)),
    "mariadb": CuratedImage(ports=(3306,)),
    "postgres": CuratedImage(ports=(5432,)),
    "mongo": CuratedImage(ports=(27017,)),
    "memcached": CuratedImage(ports=(11211,)),
    "tomcat": CuratedImage(ports=(8080,)),
    "grafana/grafana": CuratedImage(ports=(3000,)),
    "elasticsearch": CuratedImage(ports=(9200, 9300)),
}

#: Well-known port to lower-case service name.
PORT_SERVICE_NAMES: Mapping[int, str] = {
    21: "ftp",
    22: "ssh",
    23: "telnet",
    25: "smtp",
    53: "dns",
    80: "http",
    110: "pop3",
    143: "imap",
    389: "ldap",
    443: "https",
    445: "smb",
    3306: "mysql",
    5432: "postgresql",
    6379: "redis",
    11211: "memcached",
    27017: "mongodb",
}


def parse_exposed_ports(exposed: Mapping[str, object] | None) -> tuple[int, ...]:
    """Return the sorted, unique valid ports of an ``ExposedPorts`` mapping.

    The numeric head of each key is used (``"8265/tcp"`` gives ``8265``). Keys
    with a non-numeric head or a value outside 1-65535 are dropped.
    """
    if not exposed:
        return ()
    found: set[int] = set()
    for key in exposed:
        head = str(key).split("/", 1)[0].strip()
        if not (head.isascii() and head.isdigit()):
            continue
        number = int(head)
        if MIN_PORT <= number <= MAX_PORT:
            found.add(number)
    return tuple(sorted(found))


def derive_services(
    ports: Iterable[int],
    *existing: Iterable[str],
    curated: Iterable[str] = (),
) -> list[str]:
    """Return a sorted, duplicate-free, lower-case list of service names.

    It merges the names mapped from ``ports``, every ``existing`` list and the
    ``curated`` names. A port without a mapping adds nothing.
    """
    names: set[str] = set()
    for port in ports:
        name = PORT_SERVICE_NAMES.get(port)
        if name:
            names.add(name)
    for group in (*existing, curated):
        for service in group:
            cleaned = str(service).strip().lower()
            if cleaned:
                names.add(cleaned)
    return sorted(names)


def may_overwrite(existing_source: str | None, new_source: str) -> bool:
    """Tell whether a write from ``new_source`` may replace ``existing_source`` data."""
    return SOURCE_RANK.get(existing_source or "", 0) <= SOURCE_RANK[new_source]


def enrichment_priority(image: str, search_terms: Iterable[str]) -> tuple[int, str]:
    """Sort key for the backfill: official images, then curated terms, then the rest."""
    if "/" not in image:
        return (0, image)
    if any(term in image for term in search_terms):
        return (1, image)
    return (2, image)


def validate_curated(entries: Mapping[str, CuratedImage]) -> None:
    """Raise ``ValueError`` naming the image when a curated entry holds a bad port."""
    for image, entry in entries.items():
        for port in entry.ports:
            if isinstance(port, bool) or not isinstance(port, int) or not (
                MIN_PORT <= port <= MAX_PORT
            ):
                raise ValueError(f"curated image {image!r} has an invalid port: {port!r}")


validate_curated(CURATED_IMAGE_PORTS)

__all__ = [
    "CURATED_IMAGE_PORTS",
    "CURATED_SEARCH_TERMS",
    "PORT_SERVICE_NAMES",
    "SOURCE_RANK",
    "CuratedImage",
    "PortsSource",
    "derive_services",
    "enrichment_priority",
    "may_overwrite",
    "parse_exposed_ports",
    "validate_curated",
]
