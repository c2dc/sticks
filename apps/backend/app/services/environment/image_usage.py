"""Usage bookkeeping of tracked images (design Decision E, requirement 15).

``ImageUsageStore.touch`` records that an image was used by a run. The pruner reads
``tracked`` to decide which images to keep or remove.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models.domain import ImageUsage

ImageKind = Literal["pulled", "prepared", "lab"]


@dataclass(frozen=True)
class ImageUsageRecord:
    """One row of ``image_usage``."""

    image_id: str
    image_ref: str
    kind: str
    first_used_at: dt.datetime
    last_used_at: dt.datetime
    use_count: int
    last_run_id: int | None


def _default_session_factory() -> Session:
    from app.db.session import SessionLocal

    return SessionLocal()


class ImageUsageStore:
    """Persists per-image usage, keyed by image id."""

    def __init__(self, session_factory: Callable[[], Session] | None = None) -> None:
        self._session_factory = session_factory or _default_session_factory

    def touch(self, image_ref: str, image_id: str, kind: ImageKind, run_id: int | None) -> None:
        """Create the row for ``image_id`` or update it (atomic upsert).

        On update: ``last_used_at`` becomes now, ``use_count`` is incremented, and
        ``last_run_id`` is set. ``image_ref`` and ``kind`` are refreshed to the latest
        values (the same image id may be reached through a new tag).
        """
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        stmt = insert(ImageUsage).values(
            image_id=image_id,
            image_ref=image_ref,
            kind=kind,
            first_used_at=now,
            last_used_at=now,
            use_count=1,
            last_run_id=run_id,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ImageUsage.image_id],
            set_={
                "image_ref": stmt.excluded.image_ref,
                "kind": stmt.excluded.kind,
                "last_used_at": stmt.excluded.last_used_at,
                "use_count": ImageUsage.use_count + 1,
                "last_run_id": stmt.excluded.last_run_id,
            },
        )
        with self._session_factory() as session:
            session.execute(stmt)
            session.commit()

    def forget(self, image_id: str) -> None:
        """Delete the row of ``image_id`` (the pruner removed the image)."""
        with self._session_factory() as session:
            row = session.get(ImageUsage, image_id)
            if row is not None:
                session.delete(row)
                session.commit()

    def tracked(self) -> list[ImageUsageRecord]:
        """Return every tracked image, oldest first use first."""
        with self._session_factory() as session:
            rows = session.execute(
                select(ImageUsage).order_by(ImageUsage.first_used_at, ImageUsage.image_id)
            ).scalars()
            return [
                ImageUsageRecord(
                    image_id=r.image_id,
                    image_ref=r.image_ref,
                    kind=r.kind,
                    first_used_at=r.first_used_at,
                    last_used_at=r.last_used_at,
                    use_count=r.use_count,
                    last_run_id=r.last_run_id,
                )
                for r in rows
            ]
