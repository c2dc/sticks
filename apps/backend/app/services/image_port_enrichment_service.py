"""Port enrichment of the ``image_catalog`` rows.

``PortEnricher`` fills ``image_catalog.ports`` from the curated static map and
from the Docker Hub registry image config, and ``record_inspected_ports`` caches
the ports read by a real image inspection.

Every function here flushes and never commits. The caller owns the transaction
(the ``checkpoint`` callback lets a long backfill commit its progress).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.domain import ImageCatalog
from app.services.docker_registry_client import (
    RegistryImageUnavailable,
    RegistryPortSource,
    RegistryRateLimited,
    RegistryTransientError,
)
from app.services.image_port_data import (
    CURATED_IMAGE_PORTS,
    CURATED_SEARCH_TERMS,
    SOURCE_RANK,
    derive_services,
    enrichment_priority,
    may_overwrite,
)

logger = logging.getLogger(__name__)

#: Rows processed between two flush-and-checkpoint calls.
CHECKPOINT_EVERY = 10
#: Consecutive transient failures that stop a backfill run.
MAX_CONSECUTIVE_TRANSIENT = 3


@dataclass(frozen=True)
class EnrichmentSummary:
    """Outcome counts of one registry backfill run."""

    curated_written: int = 0
    registry_written: int = 0
    unavailable: int = 0
    still_pending: int = 0
    rate_limited: bool = False
    registry_unreachable: bool = False
    retry_after: float | None = None


@dataclass(frozen=True)
class InspectionWriteResult:
    """Result of caching inspected ports on a catalog row.

    ``status`` is ``not_in_catalog``, ``curated_kept`` or ``written``.
    ``mismatch`` is true when a curated row keeps ports that differ from the
    inspected ones.
    """

    status: Literal["not_in_catalog", "curated_kept", "written"]
    mismatch: bool = False


def _now() -> dt.datetime:
    """Naive UTC timestamp, matching the project-wide column convention."""
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _existing_services(row: ImageCatalog) -> list[str]:
    return [str(s) for s in row.port_services] if isinstance(row.port_services, list) else []


class PortEnricher:
    """Applies the curated port map and runs the resumable registry backfill."""

    def __init__(
        self,
        session: Session,
        *,
        source: RegistryPortSource | None = None,
        checkpoint: Callable[[], None] | None = None,
        search_terms: Iterable[str] = CURATED_SEARCH_TERMS,
    ) -> None:
        self._session = session
        self._source = source
        self._checkpoint = checkpoint
        self._search_terms = tuple(search_terms)
        # Rows written by ``apply_curated`` on this instance, for the run summary.
        self._curated_written = 0

    def pending_count(self) -> int:
        """Return the number of rows whose enrichment state is ``pending``."""
        count = self._session.scalar(
            select(func.count())
            .select_from(ImageCatalog)
            .where(ImageCatalog.enrichment_state == "pending")
        )
        return int(count or 0)

    def apply_curated(self) -> int:
        """Write the curated map to matching rows and return how many changed.

        Makes no network call. A row that already holds the identical data is
        skipped.
        """
        rows = self._session.scalars(
            select(ImageCatalog).where(ImageCatalog.image.in_(list(CURATED_IMAGE_PORTS)))
        ).all()
        written = 0
        for row in rows:
            entry = CURATED_IMAGE_PORTS[row.image]
            ports = sorted(entry.ports)
            services = derive_services(ports, _existing_services(row), curated=entry.services)
            if (
                row.ports == ports
                and row.port_services == services
                and row.ports_source == "curated"
                and row.enrichment_state == "done"
            ):
                continue
            row.ports = ports
            row.port_services = services
            row.ports_source = "curated"
            row.ports_checked_at = _now()
            row.enrichment_state = "done"
            written += 1
        self._session.flush()
        self._curated_written += written
        return written

    def enrich_from_registry(self, *, max_rows: int) -> EnrichmentSummary:
        """Backfill up to ``max_rows`` pending rows from the registry config."""
        if self._source is None:
            raise ValueError("a registry source is required for the registry backfill")

        pending = self._session.scalars(
            select(ImageCatalog).where(ImageCatalog.enrichment_state == "pending")
        ).all()
        ordered = sorted(
            pending,
            key=lambda row: (*enrichment_priority(row.image, self._search_terms), row.id),
        )[: max(max_rows, 0)]

        registry_written = 0
        unavailable = 0
        rate_limited = False
        unreachable = False
        retry_after: float | None = None
        transient_streak = 0

        for processed, row in enumerate(ordered, start=1):
            try:
                result = self._source.exposed_ports(row.image)
            except RegistryRateLimited as exc:
                rate_limited = True
                retry_after = exc.retry_after
                break
            except RegistryImageUnavailable:
                row.enrichment_state = "unavailable"
                unavailable += 1
                transient_streak = 0
            except RegistryTransientError:
                transient_streak += 1
                if transient_streak >= MAX_CONSECUTIVE_TRANSIENT:
                    unreachable = True
                    break
            else:
                transient_streak = 0
                if may_overwrite(row.ports_source, "registry"):
                    ports = sorted(result.ports)
                    row.ports = ports
                    row.port_services = derive_services(ports, _existing_services(row))
                    row.ports_source = "registry"
                    row.ports_checked_at = _now()
                    registry_written += 1
                row.enrichment_state = "done"
            if processed % CHECKPOINT_EVERY == 0:
                self._flush_and_checkpoint()

        self._flush_and_checkpoint()
        summary = EnrichmentSummary(
            curated_written=self._curated_written,
            registry_written=registry_written,
            unavailable=unavailable,
            still_pending=self.pending_count(),
            rate_limited=rate_limited,
            registry_unreachable=unreachable,
            retry_after=retry_after,
        )
        logger.info(
            "image port enrichment: curated_written=%d registry_written=%d "
            "unavailable=%d still_pending=%d rate_limited=%s",
            summary.curated_written,
            summary.registry_written,
            summary.unavailable,
            summary.still_pending,
            summary.rate_limited,
        )
        return summary

    def _flush_and_checkpoint(self) -> None:
        self._session.flush()
        if self._checkpoint is not None:
            self._checkpoint()


#: Committed snapshot of the enriched catalog (written by ``app.cli.export_image_port_seed``).
IMAGE_PORT_SEED_PATH = (
    Path(__file__).resolve().parents[4] / "ops" / "database" / "seeds" / "image_catalog_ports.json"
)


class DockerCatalogSeedLoader:
    """Applies the committed port seed to catalog rows that are still ``pending``.

    Makes no network call. A missing or unreadable seed file changes nothing.
    """

    def __init__(self, session: Session, *, path: Path = IMAGE_PORT_SEED_PATH) -> None:
        self._session = session
        self._path = path

    def apply(self) -> int:
        """Write the seed to matching pending rows and return how many changed."""
        try:
            entries = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.info("image port seed not available at %s", self._path.name)
            return 0
        if not isinstance(entries, list):
            return 0

        seed: dict[tuple[str, str], dict[str, Any]] = {}
        for entry in entries:
            if isinstance(entry, dict) and "image" in entry and "target_os" in entry:
                seed[(str(entry["image"]), str(entry["target_os"]))] = entry

        pending = self._session.scalars(
            select(ImageCatalog).where(ImageCatalog.enrichment_state == "pending")
        ).all()
        written = 0
        for row in pending:
            entry = seed.get((row.image, row.target_os))
            if entry is None or entry.get("enrichment_state") not in ("done", "unavailable"):
                continue
            source = entry.get("ports_source")
            ports = entry.get("ports")
            if source is not None and (
                source not in SOURCE_RANK
                or not isinstance(ports, list)
                or not may_overwrite(row.ports_source, source)
            ):
                continue
            if source is not None:
                row.ports = sorted(int(p) for p in ports)
                row.ports_source = source
            checked_at = entry.get("ports_checked_at")
            row.ports_checked_at = dt.datetime.fromisoformat(checked_at) if checked_at else None
            services = entry.get("services")
            if isinstance(services, list):
                row.port_services = [str(s) for s in services]
            row.enrichment_state = entry["enrichment_state"]
            written += 1
        self._session.flush()
        return written


def record_inspected_ports(
    session: Session,
    image: str,
    target_os: str,
    ports: Iterable[int],
) -> InspectionWriteResult:
    """Cache the ports read by a real inspection on the matching catalog row."""
    row = session.scalar(
        select(ImageCatalog).where(ImageCatalog.image == image, ImageCatalog.target_os == target_os)
    )
    if row is None:
        return InspectionWriteResult(status="not_in_catalog")

    inspected = sorted(set(ports))
    if row.ports_source == "curated":
        mismatch = set(row.ports or ()) != set(inspected)
        return InspectionWriteResult(status="curated_kept", mismatch=mismatch)

    row.ports = inspected
    row.ports_source = "inspection"
    row.ports_checked_at = _now()
    row.enrichment_state = "done"
    row.port_services = derive_services(inspected, _existing_services(row))
    session.flush()
    return InspectionWriteResult(status="written")


__all__ = [
    "IMAGE_PORT_SEED_PATH",
    "DockerCatalogSeedLoader",
    "EnrichmentSummary",
    "InspectionWriteResult",
    "PortEnricher",
    "record_inspected_ports",
]
