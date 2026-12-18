"""Disk-management policy for tracked target images (design Decision E, requirement 15).

An image is kept when it is among the ``N`` most recently used tracked images or was used
within the last ``X`` days (15.2). The size on disk is never a criterion. Never removed:

* an image that any container references, in any state (15.4);
* the image of a Fixed_Attacker, and an image with no ``image_usage`` row (15.5). An untracked
  image never appears in the plan, because the plan starts from the tracked records;
* any image while a Run is in a non-terminal status (15.7).

A failed removal is recorded and never retried with force (15.8). The report lists the
removed, kept and failed images with a reason each (15.9).
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select

from app.models.domain import AgentRun
from app.services.containment.docker_engine_query import DockerUnavailable
from app.services.environment.compose_executor import LAB_IMAGES, LogLine
from app.services.environment.image_usage import ImageUsageRecord, ImageUsageStore
from app.services.environment.lab_teardown import TERMINAL_RUN_STATUSES
from app.services.environment.target_runtime import DockerCliTargetRuntime, TargetRuntime

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from app.core.config import Settings

__all__ = ["ImagePruner", "PruneItem", "PrunePolicy", "PruneReport", "run_prune_on_startup"]

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], "AbstractContextManager[Session]"]

KeepReason = Literal["top_n", "recent", "in_use", "exempt", "run_active"]
SkipReason = Literal["disabled", "run_active", "docker_unavailable"]


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)  # naive UTC, project convention


@dataclass(frozen=True)
class PrunePolicy:
    """``keep_last`` is N, ``keep_days`` is X. Both are non-negative (requirement 15.3)."""

    keep_last: int
    keep_days: int
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.keep_last < 0 or self.keep_days < 0:
            raise ValueError("keep_last and keep_days must not be negative")

    @classmethod
    def from_settings(cls, settings: Settings) -> PrunePolicy:
        return cls(
            keep_last=settings.target_image_keep_last,
            keep_days=settings.target_image_keep_days,
            enabled=settings.target_image_prune_enabled,
        )


@dataclass(frozen=True)
class PruneItem:
    """One image of the report with the reason it was kept, removed or failed."""

    image_id: str
    image_ref: str
    reason: str


@dataclass
class PruneReport:
    dry_run: bool
    removed: list[PruneItem] = field(default_factory=list)
    kept: list[PruneItem] = field(default_factory=list)
    failed: list[PruneItem] = field(default_factory=list)
    skipped_reason: SkipReason | None = None


class ImagePruner:
    """Plans and runs the image prune."""

    def __init__(
        self,
        *,
        usage: ImageUsageStore | None = None,
        runtime: TargetRuntime | None = None,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self._usage = usage or ImageUsageStore()
        self._runtime = runtime or DockerCliTargetRuntime()
        self._session_factory = session_factory

    # -- pure plan -----------------------------------------------------------------------

    def plan(
        self,
        policy: PrunePolicy,
        now: dt.datetime,
        in_use: set[str],
        *,
        records: list[ImageUsageRecord] | None = None,
        exempt_ids: set[str] | None = None,
        run_active: bool = False,
    ) -> PruneReport:
        """Decide for every tracked record. Pure: no Docker, no database, no clock."""
        tracked = self._usage.tracked() if records is None else records
        exempt_ids = exempt_ids or set()
        exempt_refs = set(LAB_IMAGES.values())
        report = PruneReport(dry_run=True)
        ordered = sorted(tracked, key=lambda r: (r.last_used_at, r.image_id), reverse=True)
        top_ids = {r.image_id for r in ordered[: policy.keep_last]}
        cutoff = now - dt.timedelta(days=policy.keep_days)
        for record in ordered:
            reason = self._keep_reason(record, in_use, exempt_ids, exempt_refs, top_ids, cutoff)
            if reason is None and run_active:
                reason = "run_active"
            item = PruneItem(record.image_id, record.image_ref, reason or "expired")
            (report.removed if reason is None else report.kept).append(item)
        if run_active:
            report.skipped_reason = "run_active"
        return report

    @staticmethod
    def _keep_reason(
        record: ImageUsageRecord,
        in_use: set[str],
        exempt_ids: set[str],
        exempt_refs: set[str],
        top_ids: set[str],
        cutoff: dt.datetime,
    ) -> KeepReason | None:
        if record.image_id in in_use:
            return "in_use"
        if record.kind == "lab" or record.image_id in exempt_ids or record.image_ref in exempt_refs:
            return "exempt"
        if record.image_id in top_ids:
            return "top_n"
        if record.last_used_at >= cutoff:
            return "recent"
        return None

    # -- run -----------------------------------------------------------------------------

    def run(self, policy: PrunePolicy, *, dry_run: bool) -> PruneReport:
        """Plan and, unless ``dry_run``, remove the planned images. Never raises on Docker."""
        if not policy.enabled:
            return PruneReport(dry_run=dry_run, skipped_reason="disabled")
        if self._any_run_active():
            report = self.plan(policy, _utcnow(), set(), run_active=True)
            report.dry_run = dry_run
            return report
        try:
            in_use = self._runtime.list_image_ids_in_use()
        except DockerUnavailable as exc:
            logger.warning("image prune skipped: the Docker Engine cannot be read (%s)", exc)
            return PruneReport(dry_run=dry_run, skipped_reason="docker_unavailable")
        report = self.plan(policy, _utcnow(), in_use, exempt_ids=self._attacker_image_ids())
        report.dry_run = dry_run
        if dry_run:
            return report
        planned, report.removed = report.removed, []
        for item in planned:
            result = self._runtime.remove_image(item.image_id, on_log=_discard)
            if result.code == 0:
                report.removed.append(item)
                self._forget(item.image_id)
            else:
                logger.warning("could not remove image %s (%s)", item.image_id, item.image_ref)
                report.failed.append(PruneItem(item.image_id, item.image_ref, "removal_failed"))
        return report

    # -- helpers -------------------------------------------------------------------------

    def _any_run_active(self) -> bool:
        """True when any Run is non-terminal. Fail-closed: an unreadable database counts."""
        try:
            with self._open_session() as session:
                found = session.scalars(
                    select(AgentRun.id)
                    .where(AgentRun.status.not_in(TERMINAL_RUN_STATUSES))
                    .limit(1)
                ).first()
            return found is not None
        except Exception:
            logger.exception("could not read the Run statuses; skipping the image prune")
            return True

    def _open_session(self) -> AbstractContextManager[Session]:
        if self._session_factory is not None:
            return self._session_factory()
        from app.db.session import SessionLocal

        return SessionLocal()

    def _attacker_image_ids(self) -> set[str]:
        """Local ids of the Fixed_Attacker images (best effort; refs are also exempt)."""
        reader = getattr(self._runtime, "image_id", None)
        if reader is None:
            return set()
        ids: set[str] = set()
        for ref in LAB_IMAGES.values():
            value = reader(ref)  # ``None`` when unreadable; never raises for a constant ref
            if value:
                ids.add(value)
        return ids

    def _forget(self, image_id: str) -> None:
        try:
            self._usage.forget(image_id)
        except Exception:
            logger.exception("could not forget the usage record of image %s", image_id)


def _discard(_line: LogLine) -> None:
    return None


def run_prune_on_startup(settings: Settings, session_factory: SessionFactory) -> PruneReport | None:
    """Startup hook: prune when enabled for startup. Never raises."""
    if not (settings.target_image_prune_enabled and settings.target_image_prune_on_startup):
        return None
    try:
        report = ImagePruner(session_factory=session_factory).run(
            PrunePolicy.from_settings(settings), dry_run=False
        )
    except Exception:
        logger.exception("startup image prune failed; continuing")
        return None
    logger.info(
        "startup image prune: removed=%d kept=%d failed=%d skipped=%s",
        len(report.removed),
        len(report.kept),
        len(report.failed),
        report.skipped_reason,
    )
    return report
